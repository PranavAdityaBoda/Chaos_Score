"""The chaos engine: runs a plan end to end with no LLM in the loop.

workspace copy -> compose override -> stack up -> steady state -> experiments -> score -> report.
The stack is always torn down, including on errors and Ctrl+C.
"""

import json
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from chaos_score import experiments, report, review, sandbox
from chaos_score.experiments import RUN_ONCE, Context, failure_evidence, not_tested
from chaos_score.plan import Plan, PlanError, load_plan
from chaos_score.probes import Prober
from chaos_score.sandbox import ComposeError, Stack
from chaos_score.scoring import Check, Outcome
from chaos_score.toxiproxy import Toxiproxies, Toxiproxy
from chaos_score.workspace import WORKSPACE, resolve_run_dir

HEALTHY_LIMIT = 120.0  # getting healthy after `up`
STEADY_LIMIT = 60.0  # steady state before each experiment
AFTER_CHECK = "healthy after the experiment"
RESULT_FILE = "result.json"
REPORT_FILE = "chaos-report.md"
TRACE_FILE = "trace.jsonl"


class Trace:
    """Appends every chaos action to trace.jsonl as it happens."""

    def __init__(self, path: Path):
        self.path = path
        self.events: list[dict[str, Any]] = []

    def __call__(self, event: str, **details: Any) -> None:
        record = {"t": datetime.now().isoformat(timespec="milliseconds"), "event": event, **details}
        self.events.append(record)
        with self.path.open("a") as f:
            f.write(json.dumps(record, default=str) + "\n")


@dataclass
class RunOutcome:
    run_dir: Path
    result: dict[str, Any]
    report_path: Path

    @property
    def exit_code(self) -> int:
        return 0 if self.result["status"] == report.COMPLETED else 1


def steady_paths(plan: Plan) -> list[str]:
    return list(dict.fromkeys([plan.health, *plan.read_paths]))


def ensure_steady(ctx: Context) -> list[Any] | None:
    """Steady state, restarting the stack once if it fails. Returns the baseline or None."""
    paths = steady_paths(ctx.plan)
    baseline = ctx.prober.steady(paths, STEADY_LIMIT)
    if baseline is None:
        ctx.trace("restart", reason="steady state failed")
        ctx.stack.restart()
        baseline = ctx.prober.steady(paths, HEALTHY_LIMIT)
    return baseline


def after_check(ctx: Context, label: str, category: str) -> Check | None:
    """A failing check when steady state doesn't come back on its own, else None.

    Lasting damage fails the experiment, and the stack is restarted so it doesn't spill into the
    next one. A pass adds nothing: an extra passing check would dilute the experiment's own. The
    app gets as long as it had to start the first time, since some experiments restart it.
    """
    paths = steady_paths(ctx.plan)
    if ctx.prober.steady(paths, HEALTHY_LIMIT) is not None:
        return None
    evidence = failure_evidence(ctx, [ctx.prober.get(p) for p in paths])
    ctx.trace("restart", reason=f"not healthy after {label}")
    ctx.stack.restart()
    return Check(
        label,
        AFTER_CHECK,
        category,
        Outcome.FAIL,
        f"steady state not back {HEALTHY_LIMIT:g} s after the experiment",
        f"every probe 2xx three times in a row within {HEALTHY_LIMIT:g} s, without a restart",
        evidence,
    )


def _attempt(ctx: Context, experiment: Any, run: Any, names: dict[str, str]) -> list[Check]:
    """One run of one experiment: steady state, run, always clear the toxics, then check the
    app recovered on its own."""
    baseline = ensure_steady(ctx)
    if baseline is None:
        reason = "steady state failed before the experiment, even after a stack restart"
        return not_tested(experiment, names, reason)
    ctx.trace("experiment", name=experiment.label, baseline=[r.describe() for r in baseline])
    try:
        checks = run(ctx, experiment)
    except Exception as exc:  # one broken experiment must not lose the rest of the run
        ctx.trace("error", name=experiment.label, error=repr(exc))
        return not_tested(experiment, names, f"experiment error: {exc}")
    finally:
        try:
            ctx.toxiproxy.reset()
        except httpx.HTTPError as exc:
            ctx.trace("error", action="toxiproxy reset", error=repr(exc))
    tested = any(c.outcome is not Outcome.NOT_TESTED for c in checks)
    # Damage counts in the experiment's first declared category (security declares abuse first).
    damage = after_check(ctx, experiment.label, next(iter(names.values()))) if tested else None
    return [*checks, damage] if damage else checks


def _outcomes(checks: list[Check]) -> list[tuple[str, Outcome]]:
    return [(c.name, c.outcome) for c in checks]


def run_experiments(
    ctx: Context, deadline: float, registry: dict[str, Any] | None = None
) -> tuple[list[Check], bool]:
    """Run every planned experiment. Returns the checks and whether the wall clock was hit.

    Each experiment runs twice. If the runs disagree, a third run decides and its checks are
    marked flaky. A first run that tested nothing isn't repeated: its reasons don't change.
    Neither is one in RUN_ONCE, whose result doesn't depend on timing.
    """
    registry = registry or experiments.registry()
    checks: list[Check] = []
    wall_clock_hit = False
    for experiment in ctx.plan.experiments:
        run, names = registry[experiment.name]
        if time.monotonic() >= deadline:
            wall_clock_hit = True
            checks += not_tested(experiment, names, "wall-clock limit reached before it started")
            continue
        runs = [_attempt(ctx, experiment, run, names)]
        if experiment.name in RUN_ONCE or all(c.outcome is Outcome.NOT_TESTED for c in runs[0]):
            checks += runs[0]
            continue
        while len(runs) < 3 and (len(runs) == 1 or _outcomes(runs[0]) != _outcomes(runs[1])):
            if time.monotonic() >= deadline:
                wall_clock_hit = True
                break
            runs.append(_attempt(ctx, experiment, run, names))
        flaky = len(runs) > 1 and _outcomes(runs[0]) != _outcomes(runs[1])
        decided = runs[0] if not flaky else runs[-1]
        for check in decided:
            check.flaky = flaky
        ctx.trace("decided", name=experiment.label, runs=len(runs), flaky=flaky)
        checks += decided
    return checks, wall_clock_hit


def _base_compose(plan: Plan, workspace: Path) -> Path:
    if sandbox.is_dockerfile(plan.compose):
        if not (workspace / plan.compose).is_file():
            raise PlanError(f"Dockerfile {plan.compose} not found in the repo")
        path = workspace / sandbox.DOCKERFILE_COMPOSE_FILE
        path.write_text(sandbox.dump_yaml(sandbox.dockerfile_compose(plan)))
        return path
    path = workspace / plan.compose
    if not path.is_file():
        raise PlanError(f"compose file {plan.compose} not found in the repo")
    return path


def check_plan(plan: Plan, workspace: Path) -> list[str]:
    """Check a plan against the repo's compose file without starting anything.

    Raises PlanError for a plan that can't run; returns warnings for dependencies that can't be
    wired (their experiments would be "not tested").
    """
    base = _base_compose(plan, workspace)
    try:
        config = Stack("chaos-score-check", [base], base.parent).config()
    except ComposeError as exc:
        raise PlanError(str(exc)) from None
    wirings = sandbox.plan_wiring(plan, config)
    sandbox.build_override(config, plan, wirings, workspace)
    return [f"dependency {w.dependency}: {w.reason}" for w in wirings if not w.wired]


def prepare_stack(plan: Plan, workspace: Path, project: str) -> tuple[Stack, list[sandbox.Wiring]]:
    """Write the sandbox files for a plan and return the stack to start (nothing runs yet)."""
    base = _base_compose(plan, workspace)
    base_config = Stack(project, [base], base.parent).config()
    wirings = sandbox.plan_wiring(plan, base_config)
    sandbox.write_sandbox_files(workspace, plan, base_config, wirings)
    files = [base, workspace / sandbox.OVERRIDE_FILE]
    if (workspace / sandbox.FIX_FILE).is_file():
        files.append(workspace / sandbox.FIX_FILE)
    return Stack(project, files, base.parent), wirings


def bring_up(
    stack: Stack,
    plan: Plan,
    trace: Any,
    wirings: list[sandbox.Wiring] = (),
    workspace: Path | None = None,
) -> tuple[Prober, Toxiproxies, list[Any] | None]:
    """`up`, then wait for steady state. Returns the clients and the baseline (None if never
    healthy). Stubs that record stop recording once that first steady state is decided. Raises
    ComposeError when compose fails; the caller tears the stack down."""
    trace("up", project=stack.project)
    stack.up()
    gateway = stack.port(sandbox.TOXIPROXY, sandbox.APP_PROXY_PORT)
    prober = Prober(f"http://127.0.0.1:{gateway}", headers=plan.probes.headers)
    prober.reads = {p.key: p for p in plan.body_reads}

    def client(service: str) -> Toxiproxy:
        return Toxiproxy(f"http://127.0.0.1:{stack.port(service, sandbox.API_PORT)}")

    extra = {w.dependency: client(w.service) for w in wirings if w.wired and w.external}
    toxiproxy = Toxiproxies(client(sandbox.TOXIPROXY), extra)
    baseline = prober.steady(steady_paths(plan), HEALTHY_LIMIT)
    if workspace is not None and any(d.record for d in plan.dependencies):
        trace("recorded", dependencies=sandbox.save_recordings(workspace, plan))
    return prober, toxiproxy, baseline


def startup_check(plan: Plan) -> Check:
    name = "starts with no manual steps"
    if plan.compose == sandbox.GENERATED_DOCKERFILE:
        measurement = f"healthy only with a generated {sandbox.GENERATED_DOCKERFILE}"
        return Check(report.STARTUP_LABEL, name, "startup", Outcome.PARTIAL, measurement)
    return Check(
        report.STARTUP_LABEL, name, "startup", Outcome.PASS, "healthy after `docker compose up`"
    )


def never_healthy(plan: Plan) -> str:
    return (
        f"the app never answered 2xx on {', '.join(steady_paths(plan))} "
        f"three times in a row within {HEALTHY_LIMIT:g} s of starting"
    )


def read_trace(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def execute(
    repo: Path,
    plan_path: Path,
    timeout_minutes: float = 20,
    agent: dict[str, Any] | None = None,
) -> RunOutcome:
    """Run a plan. Raises PlanError for a bad plan and ComposeError when Docker is unusable.

    `agent` is the model usage of the `plan` stage when `run` drives this, for result.json.
    """
    plan = load_plan(plan_path)
    repo = repo.resolve()
    if not repo.is_dir():
        raise PlanError(f"{repo} is not a directory")
    sandbox.check_compose_version(repo)

    run_dir = resolve_run_dir(repo, plan_path.resolve(), plan.repo)
    workspace = run_dir / WORKSPACE
    project = f"chaos-score-{run_dir.name}"
    trace = Trace(run_dir / TRACE_FILE)
    started = datetime.now()

    checks: list[Check] = []
    status, reason, logs, wall_clock_hit = report.COMPLETED, None, None, False
    stack: Stack | None = None
    prober: Prober | None = None
    toxiproxy: Toxiproxies | None = None
    try:
        stack, wirings = prepare_stack(plan, workspace, project)
        prober, toxiproxy, baseline = bring_up(stack, plan, trace, wirings, workspace)
        if baseline is None:
            status, reason = report.COULD_NOT_RUN, never_healthy(plan)
            logs = stack.logs()
        else:
            trace("healthy", baseline=[r.describe() for r in baseline])
            checks.append(startup_check(plan))
            wired = {w.dependency: w for w in wirings}
            ctx = Context(plan, stack, toxiproxy, prober, wired, trace, workspace)
            # The clock starts once the stack is healthy: a slow build mustn't eat the experiments.
            deadline = time.monotonic() + timeout_minutes * 60
            more, wall_clock_hit = run_experiments(ctx, deadline)
            checks += more
    except ComposeError as exc:
        status, reason = report.COULD_NOT_RUN, str(exc)
        logs = stack.logs() if stack else None
    finally:
        if prober:
            prober.client.close()
        if toxiproxy:
            toxiproxy.close()
        if stack:
            trace("down", project=project)
            stack.down()

    findings = review.static_review(workspace) if status == report.COULD_NOT_RUN else None
    result = report.build_result(
        repo=plan.repo,
        run_dir=run_dir,
        started=started,
        finished=datetime.now(),
        planned=len(plan.experiments),
        checks=checks,
        status=status,
        reason=reason,
        logs=logs,
        wall_clock_hit=wall_clock_hit,
        agent=agent,
        static_review=findings,
    )
    (run_dir / RESULT_FILE).write_text(json.dumps(result, indent=2) + "\n")
    report_path = run_dir / REPORT_FILE
    report_path.write_text(report.render_markdown(result, read_trace(run_dir / TRACE_FILE)))
    return RunOutcome(run_dir, result, report_path)
