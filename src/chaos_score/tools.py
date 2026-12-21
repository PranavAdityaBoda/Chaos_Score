"""The tools the model may call. Nothing else reaches the host.

Reads stay inside the workspace copy, the only writes are `docker-compose.fix.yml` and, for a repo
with no Docker setup, `Dockerfile.chaos`. Every call's
arguments are validated before it runs. A failed or invalid call returns an error string to the
model, which then costs it a step.
"""

import os
import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from chaos_score import sandbox
from chaos_score.llm import ToolSpec
from chaos_score.plan import Plan, PlanError, parse_plan
from chaos_score.probes import Prober
from chaos_score.workspace import IGNORED

MAX_OUTPUT = 20_000
MAX_LINES = 400
MAX_ENTRIES = 300
MAX_MATCHES = 100
MAX_GREP_FILE = 1_000_000


class ToolError(Exception):
    """A tool call that can't be done. The message goes back to the model."""


@dataclass
class ToolContext:
    workspace: Path
    # Checks a parsed plan against the compose file; returns warnings, raises PlanError.
    check_plan: Callable[[Plan], list[str]]
    plan: Plan | None = None
    plan_yaml: str | None = None  # the accepted plan as the model wrote it
    stack: sandbox.Stack | None = None  # the failed attempt's stack, during the run loop
    gateway: Prober | None = None
    reads: Counter[str] = field(default_factory=Counter)
    next_attempt: bool = False
    # The suggest loop: grounding checks for a proposal, and what the last step decided.
    ground: Callable[[Any], dict[str, Any]] | None = None
    proposal: dict[str, Any] | None = None
    no_fix: str | None = None
    proposed: Counter[str] = field(default_factory=Counter)  # diffs seen, for stuck detection
    dropped: int = 0  # proposals that failed grounding


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListFiles(_Args):
    path: str = Field(".", description="Directory relative to the repo root")


class ReadFile(_Args):
    path: str = Field(description="File relative to the repo root")
    start: int = Field(1, ge=1, description="First line, from 1")
    end: int | None = Field(None, ge=1, description=f"Last line; at most {MAX_LINES} lines")


class Grep(_Args):
    pattern: str = Field(description="Python regular expression")
    path: str = Field(".", description="Directory or file relative to the repo root")


class SubmitPlan(_Args):
    plan_yaml: str = Field(description="The whole plan as YAML, in the plan file format")


class WriteOverride(_Args):
    content: str = Field(description="YAML for docker-compose.fix.yml, with a `services` mapping")


class WriteDockerfile(_Args):
    content: str = Field(max_length=20_000, description="The whole Dockerfile")


class Logs(_Args):
    service: str
    tail: int = Field(100, ge=1, le=500)


class HttpProbe(_Args):
    path: str = Field(description="URL path on the app, starting with /")


class ComposeUp(_Args):
    pass


def _inside(ctx: ToolContext, path: str) -> Path:
    root = ctx.workspace.resolve()
    target = (root / path).resolve()
    if not target.is_relative_to(root):
        raise ToolError(f"{path} is outside the repo")
    return target


def _relative(ctx: ToolContext, path: Path) -> str:
    return str(path.relative_to(ctx.workspace.resolve()))


def list_files(ctx: ToolContext, args: ListFiles) -> str:
    root = _inside(ctx, args.path)
    if not root.is_dir():
        raise ToolError(f"{args.path} is not a directory")
    entries = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORED)
        base = Path(dirpath)
        entries += [_relative(ctx, base / d) + "/" for d in dirnames]
        entries += [_relative(ctx, base / f) for f in sorted(filenames)]
        if len(entries) >= MAX_ENTRIES:
            return "\n".join(entries[:MAX_ENTRIES]) + f"\n... (stopped at {MAX_ENTRIES} entries)"
    return "\n".join(sorted(entries)) or "(empty)"


def read_file(ctx: ToolContext, args: ReadFile) -> str:
    target = _inside(ctx, args.path)
    if not target.is_file():
        raise ToolError(f"{args.path} is not a file")
    ctx.reads[_relative(ctx, target)] += 1
    lines = target.read_text(errors="replace").splitlines()
    end = min(args.end or len(lines), args.start + MAX_LINES - 1, len(lines))
    body = "\n".join(f"{n}: {lines[n - 1]}" for n in range(args.start, end + 1))
    more = f"\n... ({len(lines)} lines in total)" if end < len(lines) else ""
    return (body or "(empty file)") + more


def grep(ctx: ToolContext, args: Grep) -> str:
    try:
        pattern = re.compile(args.pattern)
    except re.error as exc:
        raise ToolError(f"bad pattern: {exc}") from None
    root = _inside(ctx, args.path)
    files = [root] if root.is_file() else []
    if root.is_dir():
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORED)
            files += [Path(dirpath) / f for f in sorted(filenames)]
    matches = []
    for file in files:
        resolved = file.resolve()
        if not resolved.is_relative_to(ctx.workspace.resolve()) or not resolved.is_file():
            continue  # a symlink pointing outside the repo
        if resolved.stat().st_size > MAX_GREP_FILE:
            continue
        for n, line in enumerate(resolved.read_text(errors="replace").splitlines(), 1):
            if pattern.search(line):
                matches.append(f"{_relative(ctx, file.absolute())}:{n}: {line.strip()[:200]}")
                if len(matches) >= MAX_MATCHES:
                    return "\n".join(matches) + f"\n... (stopped at {MAX_MATCHES} matches)"
    return "\n".join(matches) or "no matches"


def submit_plan(ctx: ToolContext, args: SubmitPlan) -> str:
    try:
        data = yaml.safe_load(args.plan_yaml)
    except yaml.YAMLError as exc:
        raise ToolError(f"the plan is not valid YAML: {exc}") from None
    try:
        plan = parse_plan(data)
        warnings = ctx.check_plan(plan)
    except PlanError as exc:
        raise ToolError(str(exc)) from None
    ctx.plan, ctx.plan_yaml = plan, args.plan_yaml
    note = "".join(f"\nwarning: {w}" for w in warnings)
    return "plan accepted" + note


# What a model-written fix file may set. Anything else (network_mode, privileged, cap_add,
# devices, ports, pid, ...) could take a service out of the sandbox, so it is refused.
FIX_SERVICE_KEYS = {
    "image", "build", "command", "entrypoint", "environment", "env_file", "depends_on",
    "healthcheck", "working_dir", "user", "restart", "tmpfs", "volumes", "labels", "init",
    "stop_grace_period",
}  # fmt: skip


def _host_path_inside(ctx: ToolContext, path: str, base: Path, what: str) -> None:
    """Compose expands `~` and `$VARS` in host paths, so those count as outside too."""
    if "$" in path:
        raise ToolError(f"{what} {path!r}: variables are not allowed in host paths")
    if not (base / Path(path).expanduser()).resolve().is_relative_to(ctx.workspace.resolve()):
        raise ToolError(f"{what} {path!r} is outside the repo")


def _check_fix(ctx: ToolContext, data: Any, base: Path) -> None:
    """Refuse fix files that could reach outside the sandbox. `base` is the compose file's dir."""
    if not isinstance(data, dict) or not isinstance(data.get("services"), dict):
        raise ToolError("the override must be a mapping with a `services` mapping")
    if set(data) - {"services", "volumes"}:
        raise ToolError("only `services` and `volumes` may be set")
    for name, spec in (data.get("volumes") or {}).items():
        if spec and set(spec) - {"labels"}:
            raise ToolError(f"volume {name!r}: only plain named volumes are allowed")
    for name, service in data["services"].items():
        if not isinstance(service, dict):
            raise ToolError(f"service {name!r} must be a mapping")
        refused = set(service) - FIX_SERVICE_KEYS
        if refused:
            raise ToolError(f"service {name!r}: {', '.join(sorted(refused))} not allowed")
        build = service.get("build")
        context = build.get("context", ".") if isinstance(build, dict) else build
        if context:
            _host_path_inside(ctx, str(context), base, "build context")
        env_files = service.get("env_file") or []
        for env_file in [env_files] if isinstance(env_files, str) else env_files:
            path = env_file.get("path") if isinstance(env_file, dict) else env_file
            _host_path_inside(ctx, str(path), base, "env_file")
        for volume in service.get("volumes") or []:
            if isinstance(volume, dict):
                kind, source = volume.get("type", "volume"), str(volume.get("source", ""))
            else:
                source = str(volume).split(":")[0]
                looks_like_path = source.startswith((".", "/", "~")) or "$" in source
                kind = "bind" if looks_like_path else "volume"
            if kind not in ("volume", "bind", "tmpfs"):
                raise ToolError(f"service {name!r}: volume type {kind!r} not allowed")
            if kind == "bind" or source.startswith("~") or "$" in source:
                _host_path_inside(ctx, source, base, "bind mount")


def write_override(ctx: ToolContext, args: WriteOverride) -> str:
    try:
        data = yaml.safe_load(args.content)
    except yaml.YAMLError as exc:
        raise ToolError(f"not valid YAML: {exc}") from None
    compose_dir = ctx.workspace
    if ctx.plan is not None and not sandbox.is_dockerfile(ctx.plan.compose):
        compose_dir = (ctx.workspace / ctx.plan.compose).parent
    _check_fix(ctx, data, compose_dir)
    (ctx.workspace / sandbox.FIX_FILE).write_text(args.content)
    return f"wrote {sandbox.FIX_FILE}; it is applied last on the next attempt"


def write_dockerfile(ctx: ToolContext, args: WriteDockerfile) -> str:
    if not re.search(r"^\s*FROM\s+\S", args.content, re.MULTILINE | re.IGNORECASE):
        raise ToolError("a Dockerfile needs a FROM line")
    (ctx.workspace / sandbox.GENERATED_DOCKERFILE).write_text(args.content)
    name = sandbox.GENERATED_DOCKERFILE
    return f"wrote {name} at the repo root; use `compose: {name}` in the plan"


def logs(ctx: ToolContext, args: Logs) -> str:
    if ctx.stack is None:
        raise ToolError("there is no failed attempt to read logs from")
    return ctx.stack.logs(args.service, tail=args.tail) or "(no output)"


def http_probe(ctx: ToolContext, args: HttpProbe) -> str:
    if ctx.gateway is None:
        raise ToolError("the stack isn't up, so there is nothing to probe")
    if not args.path.startswith("/"):
        raise ToolError("the path must start with /")
    result = ctx.gateway.get(args.path)
    return f"{result.describe()}\n{result.body[:2000]}"


def compose_up(ctx: ToolContext, args: ComposeUp) -> str:
    ctx.next_attempt = True
    return "starting the next attempt"


class ProposeSuggestion(_Args):
    targets: list[str] = Field(
        min_length=1, description="Experiment labels this fixes, including the current finding"
    )
    file: str = Field(description="The main file the fix changes, relative to the repo root")
    line: int = Field(ge=1, description="The line in `file` where the problem is")
    title: str = Field(max_length=120, description="One line: what the change does")
    diff: str = Field(description="A minimal unified diff (---/+++ headers, @@ hunks) to apply")


class NoFix(_Args):
    reason: str = Field(description="Why no code change in this repo would fix the finding")


def propose_suggestion(ctx: ToolContext, args: ProposeSuggestion) -> str:
    from chaos_score.suggest import GroundingError  # suggest imports this module

    ctx.proposed[args.diff.strip()] += 1
    try:
        ctx.proposal = ctx.ground(args) if ctx.ground else None
    except GroundingError as exc:
        ctx.dropped += 1
        raise ToolError(f"{exc}. The suggestion was dropped; fix it and propose again.") from None
    return "Accepted."


def no_fix(ctx: ToolContext, args: NoFix) -> str:
    ctx.no_fix = args.reason
    return "Noted."


@dataclass
class Tool:
    args: type[_Args]
    run: Callable[[ToolContext, Any], str]
    description: str

    def spec(self, name: str) -> ToolSpec:
        return ToolSpec(name, self.description, self.args.model_json_schema())


TOOLS: dict[str, Tool] = {
    "list_files": Tool(ListFiles, list_files, "List files and directories in the repo."),
    "read_file": Tool(ReadFile, read_file, "Read a text file from the repo, with line numbers."),
    "grep": Tool(Grep, grep, "Search repo files for a regular expression."),
    "submit_plan": Tool(
        SubmitPlan,
        submit_plan,
        "Submit the chaos plan as YAML. It is validated against the schema and the compose "
        "file; errors come back so you can fix them.",
    ),
    "write_override": Tool(
        WriteOverride,
        write_override,
        "Write docker-compose.fix.yml, a compose override applied after the repo's own files, "
        "to fix the build or startup. It replaces any earlier version.",
    ),
    "write_dockerfile": Tool(
        WriteDockerfile,
        write_dockerfile,
        "Only for a repo with no Dockerfile or compose file: write Dockerfile.chaos at the repo "
        "root to build and start the app, then plan with `compose: Dockerfile.chaos`. It "
        "replaces any earlier version.",
    ),
    "logs": Tool(Logs, logs, "Recent logs of a compose service from the failed attempt."),
    "http_probe": Tool(HttpProbe, http_probe, "GET a path on the app from the failed attempt."),
    "compose_up": Tool(ComposeUp, compose_up, "Start the next attempt with the current plan."),
    "propose_suggestion": Tool(
        ProposeSuggestion,
        propose_suggestion,
        "Propose one code change that fixes the current finding. It is checked: the file and "
        "line must exist and the diff must apply cleanly.",
    ),
    "no_fix": Tool(NoFix, no_fix, "Say that no change in this repo would fix the finding."),
}
UNDERSTAND_TOOLS = ["list_files", "read_file", "grep", "write_dockerfile", "submit_plan"]
RUN_TOOLS = [*UNDERSTAND_TOOLS, "write_override", "logs", "http_probe", "compose_up"]
SUGGEST_TOOLS = ["list_files", "read_file", "grep", "propose_suggestion", "no_fix"]


def specs(names: list[str]) -> list[ToolSpec]:
    return [TOOLS[name].spec(name) for name in names]


def call(ctx: ToolContext, allowed: list[str], name: str, args: Any) -> tuple[str, bool]:
    """Run one tool call. Returns (output, ok). Errors are output too, for the model."""
    if name not in allowed:
        return f"error: unknown tool {name!r}; available: {', '.join(allowed)}", False
    tool = TOOLS[name]
    try:
        parsed = tool.args.model_validate(args if isinstance(args, dict) else {})
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(map(str, e['loc'])) or name}: {e['msg']}" for e in exc.errors()
        )
        return f"error: invalid arguments for {name}: {problems}", False
    try:
        output = tool.run(ctx, parsed)
    except ToolError as exc:
        return f"error: {exc}", False
    except sandbox.ComposeError as exc:
        return f"error: {exc}", False
    if len(output) > MAX_OUTPUT:
        output = output[:MAX_OUTPUT] + f"\n... (cut at {MAX_OUTPUT} characters)"
    return output, True
