"""Chaos experiments. Each one injects a fault, measures, reverts and returns graded checks.

Experiments only measure; every threshold lives in `scoring.py`.
"""

import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from chaos_score.plan import Experiment, Plan, WriteProbe
from chaos_score.probes import Prober, ProbeResult, new_marker
from chaos_score.sandbox import Stack, Wiring
from chaos_score.scoring import BOUNDED_RESPONSE, RECOVERY, Check, Outcome, describe, grade
from chaos_score.toxiproxy import Toxiproxies


@dataclass
class Context:
    plan: Plan
    stack: Stack
    toxiproxy: Toxiproxies
    prober: Prober
    wirings: dict[str, Wiring]
    trace: Callable[..., None]  # trace(event, **details)
    workspace: Path = Path(".")


Run = Callable[[Context, Experiment], list[Check]]

# Experiments whose result doesn't depend on timing: one run, no flaky detection.
RUN_ONCE = {"bad-input", "security", "llm-security", "frontend"}


def not_tested(experiment: Experiment, names: dict[str, str], reason: str) -> list[Check]:
    """One "not tested" check per {check name: category}, all with the same reason."""
    return [
        Check(experiment.label, name, category, Outcome.NOT_TESTED, reason)
        for name, category in names.items()
    ]


def registry() -> dict[str, tuple[Run, dict[str, str]]]:
    """Experiment name -> (run function, {check name: category})."""
    from chaos_score.experiments import (
        api_faults,
        bad_input,
        cpu_throttle,
        crash_restart,
        db_readonly,
        dep_cut,
        dep_down,
        dep_latency,
        dep_reset,
        dep_restart,
        dep_throttle,
        deps_down,
        disk_full,
        frontend,
        graceful_shutdown,
        llm_faults,
        llm_security,
        load_spike,
        mem_pressure,
        missing_config,
        security,
    )

    modules = {
        "crash-restart": crash_restart,
        "dep-down": dep_down,
        "dep-latency": dep_latency,
        "dep-reset": dep_reset,
        "cpu-throttle": cpu_throttle,
        "mem-pressure": mem_pressure,
        "disk-full": disk_full,
        "bad-input": bad_input,
        "load-spike": load_spike,
        "missing-config": missing_config,
        "dep-throttle": dep_throttle,
        "dep-cut": dep_cut,
        "deps-down": deps_down,
        "dep-restart": dep_restart,
        "db-readonly": db_readonly,
        "api-faults": api_faults,
        "graceful-shutdown": graceful_shutdown,
        "security": security,
        "llm-faults": llm_faults,
        "llm-security": llm_security,
        "frontend": frontend,
    }
    return {name: (module.run, module.CHECKS) for name, module in modules.items()}


def all_paths(plan: Plan) -> list[str]:
    """Health plus the read probes, without duplicates."""
    return list(dict.fromkeys([plan.health, *plan.read_paths]))


def slowest(results: list[Any]) -> float | None:
    """Slowest response time, or None if any request got no response at all."""
    if any(r.status is None for r in results):
        return None
    return max(r.seconds for r in results)


def describe_worst(results: list[Any], worst: float | None, timeout: float) -> str:
    if worst is None:
        hung = sum(r.status is None for r in results)
        return f"{hung} of {len(results)} requests got no response within {timeout:g} s"
    return f"slowest response {worst:.1f} s"


def evidence(results: list[Any]) -> list[str]:
    """The slowest few requests, slowest first."""
    ranked = sorted(results, key=lambda r: (r.status is not None, -r.seconds))
    return [r.describe() for r in ranked[:5]]


def failure_evidence(ctx: Context, last: list[Any]) -> list[str]:
    """The last probe results and the app's last log lines, for a check that didn't recover."""
    logs = ctx.stack.logs(ctx.plan.app, tail=10).strip().splitlines()
    return [r.describe() for r in last] + [f"log: {line}" for line in logs]


Written = list[tuple[WriteProbe, str, ProbeResult]]


def write_markers(ctx: Context) -> Written:
    """Send every write probe with a fresh marker."""
    written = []
    for probe in ctx.plan.probes.write:
        marker = new_marker()
        result = ctx.prober.request(probe.method, probe.path, **probe.payload(marker))
        ctx.trace("write", path=probe.path, status=result.status, marker=marker)
        written.append((probe, marker, result))
    return written


def find_markers(ctx: Context, written: Written) -> tuple[int, list[str]]:
    """Read each write probe's `check` route. Returns how many markers are missing, and evidence."""
    lost, evidence = 0, []
    for probe, marker, _ in written:
        result = ctx.prober.get(probe.check)
        found = result.ok and marker in result.body
        evidence.append(f"{result.describe()}: marker {marker} {'found' if found else 'missing'}")
        lost += not found
    return lost, evidence


def recovery_check(
    ctx: Context,
    experiment: Experiment,
    name: str,
    category: str,
    limits: tuple[float, float],
    started_before: str,
) -> Check:
    """Time until the read probes answer 2xx again, failing if the app restarted meanwhile."""
    start = time.monotonic()
    recovered, last = ctx.prober.wait_ok(ctx.plan.read_paths, limit=limits[1])
    seconds = time.monotonic() - start if recovered is not None else None
    restarted = ctx.stack.started_at(ctx.plan.app) != started_before
    ctx.trace("observe", recovered_after=seconds, app_restarted=restarted)

    if restarted:
        outcome, measurement = Outcome.FAIL, "the app container restarted during the experiment"
    elif seconds is None:
        outcome = Outcome.FAIL
        measurement = f"read probes still failing {limits[1]:g} s after the fault ended"
    else:
        outcome = grade(seconds, limits)
        measurement = f"read probes 2xx {seconds:.1f} s after the fault ended"
    return Check(
        experiment.label,
        name,
        category,
        outcome,
        measurement,
        describe(limits) + ", without an app restart",
        failure_evidence(ctx, last) if outcome is not Outcome.PASS else [],
    )


def toxic_window(
    ctx: Context,
    experiment: Experiment,
    dependencies: list[str],
    kind: str,
    attributes: dict[str, Any],
    names: tuple[str, str],
) -> list[Check]:
    """Put one Toxiproxy toxic on each dependency for the experiment's `seconds` while probing,
    then grade: every read answered within bounds, and reads recover without an app restart."""
    params = experiment.params
    paths = ctx.plan.read_paths
    started_before = ctx.stack.started_at(ctx.plan.app)
    toxic = f"chaos-{experiment.name}"

    def revert() -> None:
        for dependency in dependencies:
            ctx.toxiproxy.remove_toxic(dependency, toxic)
            ctx.trace("revert", dependency=dependency, toxic=kind)

    for dependency in dependencies:
        ctx.trace("inject", dependency=dependency, toxic=kind, seconds=params.seconds)
        ctx.toxiproxy.add_toxic(dependency, toxic, kind, attributes)
    try:
        results = ctx.prober.observe(paths, params.seconds, at_end=revert)
    finally:
        revert()  # idempotent; covers an error before observe got going

    worst = slowest(results)
    ctx.trace("observe", requests=len(results), slowest=worst)
    answered = Check(
        experiment.label,
        names[0],
        "dependencies",
        grade(worst, BOUNDED_RESPONSE),
        describe_worst(results, worst, ctx.prober.timeout),
        describe(BOUNDED_RESPONSE),
        evidence(results),
    )
    recovery = recovery_check(ctx, experiment, names[1], "dependencies", RECOVERY, started_before)
    return [answered, recovery]


def graceful(results: list[ProbeResult]) -> tuple[Outcome, str]:
    """Graceful degradation: every request answered within bounds and none is a 500. A 502, 503,
    504, 4xx or 2xx all count as handled; a 500 means an unhandled error."""
    worst = slowest(results)
    errors = [r for r in results if r.status == 500]
    if worst is None or worst > BOUNDED_RESPONSE[1]:
        return Outcome.FAIL, describe_worst(results, worst, 20.0)
    if errors or worst > BOUNDED_RESPONSE[0]:
        return Outcome.PARTIAL, (
            f"{len(errors)} of {len(results)} requests got a 500, slowest {worst:.1f} s"
        )
    statuses = sorted({str(r.status) for r in results})
    return Outcome.PASS, f"all {len(results)} answered within {worst:.1f} s ({', '.join(statuses)})"


GRACEFUL = f"every answer within {BOUNDED_RESPONSE[0]:g} s and none a 500 (502, 503, 4xx are fine)"
