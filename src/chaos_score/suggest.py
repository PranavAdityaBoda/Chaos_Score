"""Suggestions: which findings to fix, the grounding checks, effort, ranking and the suggest loop.

The model proposes; this module decides what counts. A suggestion must cite a real file and line,
touch only workspace files, and apply cleanly. Points at stake come from the scores, never from
the model.
"""

import json
import os
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

from chaos_score import engine, prompts, report, sandbox, tools
from chaos_score.experiments.missing_config import MISSING_FILE
from chaos_score.scoring import Check, Outcome, checks_from_result, points_at_stake

MAX_STEPS = 6
MAX_REVISIONS = 2  # refine: further diffs for a suggestion whose verified gain falls short
SUGGESTIONS_DIR = "suggestions"
GENERATED = {
    sandbox.OVERRIDE_FILE,
    sandbox.FIX_FILE,
    sandbox.TOXIPROXY_FILE,
    sandbox.STUB_FILE,
    sandbox.STUB_RESPONSES_DIR,
    sandbox.SCHEMATHESIS_DIR,
    sandbox.DOCKERFILE_COMPOSE_FILE,
    MISSING_FILE,
    sandbox.STUB_MODES_DIR,
}
EFFORT_DIVISOR = {"S": 1, "M": 2, "L": 3}
# Diff features a code suggestion never needs, and that can reach past the files it names.
REFUSED_LINES = (
    *("rename ", "copy ", "old mode", "new mode", "deleted file mode 12", "new file mode 12"),
    *("GIT binary patch", "Binary files"),
)


class GroundingError(Exception):
    """A proposal that fails a grounding check. The message goes back to the model."""


def findings(result: dict[str, Any]) -> list[dict[str, Any]]:
    """Failed or partial experiments, the most points at stake first."""
    found = [e for e in result["experiments"] if e["outcome"] in (Outcome.FAIL, Outcome.PARTIAL)]
    return sorted(found, key=lambda e: -e["points_at_stake"])


def _headers(diff: str) -> list[str]:
    """The paths on a diff's ---/+++ lines, /dev/null left out."""
    paths = [line[4:].split("\t")[0].strip() for line in diff.splitlines()
             if line.startswith(("--- ", "+++ "))]  # fmt: skip
    return [p for p in paths if p != "/dev/null"]


def diff_files(diff: str) -> list[str]:
    """The files a unified diff touches, without `a/` and `b/` prefixes."""
    stripped = [p[2:] if p.startswith(("a/", "b/")) else p for p in _headers(diff)]
    return list(dict.fromkeys(stripped))


def changed_lines(diff: str) -> int:
    return sum(
        1
        for line in diff.splitlines()
        if line[:1] in "+-" and not line.startswith(("+++ ", "--- "))
    )


def effort(diff: str) -> str:
    """S: one file, under 20 changed lines. M: up to 3 files and 80 lines. L: anything bigger."""
    files, lines = len(diff_files(diff)), changed_lines(diff)
    if files == 1 and lines < 20:
        return "S"
    if files <= 3 and lines <= 80:
        return "M"
    return "L"


def _inside(workspace: Path, path: str) -> bool:
    if not path or Path(path).is_absolute():
        return False
    return (workspace / path).resolve().is_relative_to(workspace.resolve())


def ground(
    workspace: Path,
    checks: list[Check],
    labels: list[str],
    current: str,
    args: tools.ProposeSuggestion,
) -> dict[str, Any]:
    """Run the grounding checks; returns the suggestion record or raises GroundingError."""
    unknown = [t for t in args.targets if t not in labels]
    if unknown:
        raise GroundingError(f"unknown targets {unknown}; findings are {labels}")
    if current not in args.targets:
        raise GroundingError(f"targets must include the current finding {current!r}")
    if not _inside(workspace, args.file) or not (workspace / args.file).is_file():
        raise GroundingError(f"{args.file} is not a file in the repo")
    lines = len((workspace / args.file).read_text(errors="replace").splitlines())
    if not 1 <= args.line <= lines:
        raise GroundingError(f"line {args.line} is outside {args.file} (1 to {lines})")

    lines_of_diff = args.diff.splitlines()
    refused = next((line for line in lines_of_diff if line.startswith(REFUSED_LINES)), None)
    if refused:
        raise GroundingError(f"the diff may only edit text files, not {refused.strip()!r}")
    # git apply strips the first path component, so a/ and b/ must be there to strip.
    unprefixed = [h for h in _headers(args.diff) if not h.startswith(("a/", "b/"))]
    if unprefixed:
        raise GroundingError(f"diff paths must start with a/ and b/, got {unprefixed[0]!r}")
    files = diff_files(args.diff)
    if not files:
        raise GroundingError("the diff names no files; send a unified diff with ---/+++ lines")
    for path in files:
        if not _inside(workspace, path):
            raise GroundingError(f"the diff touches {path}, which is outside the repo")
        if any(part in GENERATED for part in Path(path).parts):
            raise GroundingError(f"the diff touches {path}, a file chaos-score generates")
    if args.file not in files:
        raise GroundingError(f"the diff doesn't change the cited file {args.file}")
    problem = apply_problem(workspace, args.diff)
    if problem:
        raise GroundingError(f"the diff doesn't apply cleanly: {problem}")

    return {
        "targets": args.targets,
        "file": args.file,
        "line": args.line,
        "title": args.title,
        "diff": args.diff if args.diff.endswith("\n") else args.diff + "\n",
        "effort": effort(args.diff),
        "points": points_at_stake(checks, set(args.targets)),
    }


def git_apply(workspace: Path, diff: str, *flags: str) -> subprocess.CompletedProcess[str]:
    """`git apply` in the workspace, never in a repository it happens to sit inside."""
    env = {**os.environ, "GIT_CEILING_DIRECTORIES": str(workspace.resolve().parent)}
    text = diff if diff.endswith("\n") else diff + "\n"
    return subprocess.run(
        ["git", "apply", "--recount", *flags, "-"],  # models often miscount hunk lines
        input=text,
        cwd=workspace,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )


def apply_problem(workspace: Path, diff: str) -> str | None:
    done = git_apply(workspace, diff, "--check")
    return None if done.returncode == 0 else (done.stderr.strip() or "git apply failed")


def rank(suggestions: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Points per effort, highest first; numbered from 1 with their diff file names."""
    ordered = sorted(suggestions, key=lambda s: -s["points"] / EFFORT_DIVISOR[s["effort"]])
    return [
        {"rank": n, **s, "diff_file": f"{SUGGESTIONS_DIR}/{n}.diff"}
        for n, s in enumerate(ordered, 1)
    ]


def finish(run_dir: Path, suggestions: list, no_fix: list, dropped: int, agent: dict) -> dict:
    """Write the diffs, add the suggestions to result.json and re-render the report."""
    result_path = run_dir / engine.RESULT_FILE
    result = json.loads(result_path.read_text())
    ranked = rank(suggestions)
    folder = run_dir / SUGGESTIONS_DIR
    folder.mkdir(exist_ok=True)
    for old in folder.glob("*.diff"):
        old.unlink()
    for s in ranked:
        (run_dir / s["diff_file"]).write_text(s["diff"])
    result.update(
        suggestions=[
            {k: v for k, v in s.items() if k != "diff"} | {"verified": None} for s in ranked
        ],
        no_fix=no_fix,
        dropped=dropped,
        agent=agent,
    )
    write_result(run_dir, result)
    return result


def write_result(run_dir: Path, result: dict[str, Any]) -> None:
    (run_dir / engine.RESULT_FILE).write_text(json.dumps(result, indent=2) + "\n")
    events = engine.read_trace(run_dir / engine.TRACE_FILE)
    (run_dir / engine.REPORT_FILE).write_text(report.render_markdown(result, events))


def suggest(h: Any) -> None:
    """One short conversation per finding until it has a grounded suggestion or none is found.

    `h` is an `agent.Harness`. Progress is in `h.state`, so `resume` continues mid-finding.
    """
    state, ctx = h.state, h.ctx
    run_dir = Path(state.run_dir)
    result = json.loads((run_dir / engine.RESULT_FILE).read_text())
    checks = checks_from_result(result)
    found = findings(result)
    labels = [f["experiment"] for f in found]
    listing, _ = tools.call(ctx, ["list_files"], "list_files", {})

    while state.finding < len(found):
        finding = found[state.finding]
        label = finding["experiment"]
        ctx.ground = lambda args, label=label: ground(ctx.workspace, checks, labels, label, args)
        ctx.proposal = ctx.no_fix = None
        ctx.proposed = Counter(state.proposed)
        if not state.messages:
            state.steps = 0
            first = prompts.suggest_first(finding, labels, state.plan_yaml or "", listing)
            state.messages = [{"role": "user", "text": first}]
        while state.steps < MAX_STEPS:
            h.step(tools.SUGGEST_TOOLS, prompts.SUGGEST_NUDGE, prompts.SUGGEST_SYSTEM)
            state.proposed = list(ctx.proposed.elements())
            state.dropped += ctx.dropped
            ctx.dropped = 0
            if ctx.proposal:
                state.suggestions.append(ctx.proposal)
                break
            if ctx.no_fix:
                state.no_fix.append({"finding": label, "reason": ctx.no_fix})
                break
            if any(count >= 2 for count in ctx.proposed.values()):
                state.no_fix.append({"finding": label, "reason": "stuck: the same diff twice"})
                break
        else:
            state.no_fix.append({"finding": label, "reason": f"no fix found in {MAX_STEPS} steps"})
        h.trace("suggested", finding=label, found=bool(ctx.proposal))
        state.finding += 1
        state.messages, state.steps, state.proposed = [], 0, []
        state.save()


def load_result(run_dir: Path) -> dict[str, Any]:
    return json.loads((run_dir / engine.RESULT_FILE).read_text())


def short_of(suggestion: dict[str, Any]) -> bool:
    """Verified, fell short of its prediction (or didn't build), and has revisions left."""
    record = suggestion["verified"]
    if record is None or len(suggestion.get("revisions", [])) >= MAX_REVISIONS:
        return False
    return record["measured"] is None or record["measured"] < record["predicted"]


def _rerun_failures(record: dict[str, Any]) -> list[dict[str, Any]]:
    """The failed and partial checks of a verify rerun."""
    path = Path(record["run_dir"]) / engine.RESULT_FILE
    if not path.is_file():
        return []
    rerun = json.loads(path.read_text())
    return [
        c
        for e in rerun["experiments"]
        for c in e["checks"]
        if c["outcome"] in (Outcome.FAIL, Outcome.PARTIAL)
    ]


def refine(h: Any, rank: int) -> bool:
    """One conversation to revise a suggestion that fell short, given its verify record.

    An accepted revision replaces the suggestion's diff and fields (it keeps its rank), the old
    attempt goes under `revisions`, and `verified` is cleared so the caller verifies it again.
    Returns whether there was a revision. `h` is an `agent.Harness`.
    """
    state, ctx = h.state, h.ctx
    run_dir = Path(state.run_dir)
    result = load_result(run_dir)
    current = next(s for s in result["suggestions"] if s["rank"] == rank)
    record = current["verified"]
    diff = (run_dir / current["diff_file"]).read_text()
    checks = checks_from_result(result)
    labels = [f["experiment"] for f in findings(result)]
    target = current["targets"][0]
    ctx.ground = lambda args: ground(ctx.workspace, checks, labels, target, args)
    ctx.proposal = ctx.no_fix = None
    ctx.proposed = Counter([diff.strip()])  # the same diff again counts as stuck
    first = prompts.refine_first(current, diff, record, _rerun_failures(record))
    state.messages, state.steps = [{"role": "user", "text": first}], 0
    while state.steps < MAX_STEPS:
        h.step(tools.SUGGEST_TOOLS, prompts.SUGGEST_NUDGE, prompts.SUGGEST_SYSTEM)
        state.dropped += ctx.dropped
        ctx.dropped = 0
        if ctx.no_fix or ctx.proposal or any(n >= 2 for n in ctx.proposed.values()):
            break
    revised = ctx.proposal if not any(n >= 2 for n in ctx.proposed.values()) else None
    h.trace("refined", rank=rank, revised=bool(revised))
    state.messages, state.steps = [], 0
    state.save()
    if revised is None:
        return False
    current.setdefault("revisions", []).append({"title": current["title"], "verified": record})
    current.update({k: v for k, v in revised.items() if k != "diff"}, verified=None)
    (run_dir / current["diff_file"]).write_text(revised["diff"])
    write_result(run_dir, result)
    return True
