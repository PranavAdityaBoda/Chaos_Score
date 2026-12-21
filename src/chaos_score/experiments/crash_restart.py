"""SIGKILL the app, restart it, and check it comes back healthy with its data."""

import time

from chaos_score.experiments import (
    Context,
    Written,
    failure_evidence,
    find_markers,
    write_markers,
)
from chaos_score.plan import Experiment
from chaos_score.scoring import RECOVERY, Check, Outcome, describe, grade

CHECKS = {"recovery time": "recovery", "data survives the crash": "data"}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    plan, prober = ctx.plan, ctx.prober

    written = write_markers(ctx)

    ctx.trace("inject", action="SIGKILL", service=plan.app)
    start = time.monotonic()
    ctx.stack.kill(plan.app)
    ctx.stack.start(plan.app)
    ctx.trace("revert", action="start", service=plan.app)
    remaining = max(RECOVERY[1] - (time.monotonic() - start), 0)
    waited, last = prober.wait_ok([plan.health], limit=remaining)
    seconds = time.monotonic() - start if waited is not None else None
    ctx.trace("observe", healthy_after=seconds)

    measurement = (
        f"healthy {seconds:.1f} s after SIGKILL"
        if seconds is not None
        else f"not healthy {RECOVERY[1]:g} s after SIGKILL"
    )
    checks = [
        Check(
            experiment.label,
            "recovery time",
            "recovery",
            grade(seconds, RECOVERY),
            measurement,
            describe(RECOVERY),
            [] if seconds is not None else failure_evidence(ctx, last),
        )
    ]
    checks.append(_data_check(ctx, experiment, written, healthy=seconds is not None))
    return checks


def _data_check(ctx: Context, experiment: Experiment, written: Written, healthy: bool) -> Check:
    def check(outcome: Outcome, measurement: str, evidence: list[str]) -> Check:
        return Check(
            experiment.label,
            "data survives the crash",
            "data",
            outcome,
            measurement,
            "every write made before the kill is readable after the restart",
            evidence,
        )

    if not written:
        return check(Outcome.NOT_TESTED, "no write probes in the plan", [])
    if not all(result.accepted for _, _, result in written):
        evidence = [f"{p.method} {p.path}: {r.status or r.error}" for p, _, r in written]
        return check(Outcome.NOT_TESTED, "a write probe failed before the crash", evidence)
    if not healthy:
        return check(Outcome.NOT_TESTED, "the app did not come back, so nothing could be read", [])

    lost, evidence = find_markers(ctx, written)
    if lost:
        return check(Outcome.FAIL, f"{lost} of {len(written)} writes lost", evidence)
    return check(Outcome.PASS, f"all {len(written)} writes survived", evidence)
