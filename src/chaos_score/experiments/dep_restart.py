"""SIGKILL a dependency's container and start it again: the app must reconnect without being
restarted itself, and writes made before the crash must still be there. Finds connection pools
that never reconnect, and stores that lose acknowledged writes (Redis without AOF, say)."""

import time

from chaos_score.experiments import Context, find_markers, not_tested, recovery_check, write_markers
from chaos_score.plan import Experiment
from chaos_score.scoring import RECOVERY, Check, Outcome

CHECKS = {
    "reconnects after the dependency restarts": "dependencies",
    "data survives a dependency crash": "data",
}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params = experiment.params
    dependency = next(d for d in ctx.plan.dependencies if d.name == params.dependency)
    if dependency.service is None:
        return not_tested(experiment, CHECKS, f"{dependency.name} has no compose service to kill")

    before = write_markers(ctx)
    started_before = ctx.stack.started_at(ctx.plan.app)
    ctx.trace("inject", action="SIGKILL", service=dependency.service)
    ctx.stack.kill(dependency.service)
    time.sleep(params.seconds)
    ctx.stack.start(dependency.service)
    ctx.trace("revert", action="start", service=dependency.service)

    name, category = next(iter(CHECKS.items()))
    reconnect = recovery_check(ctx, experiment, name, category, RECOVERY, started_before)
    return [reconnect, _data_check(ctx, experiment, before, reconnect.outcome)]


def _data_check(ctx: Context, experiment: Experiment, before: list, reconnected: Outcome) -> Check:
    def check(outcome: Outcome, measurement: str, lines: list[str]) -> Check:
        return Check(
            experiment.label,
            "data survives a dependency crash",
            "data",
            outcome,
            measurement,
            "every write acknowledged before the crash is readable afterwards",
            lines,
        )

    if not before:
        return check(Outcome.NOT_TESTED, "no write probes in the plan", [])
    if not all(result.accepted for _, _, result in before):
        lines = [result.describe() for _, _, result in before]
        return check(Outcome.NOT_TESTED, "a write probe failed before the crash", lines)
    if reconnected is Outcome.FAIL:
        return check(Outcome.NOT_TESTED, "the app did not reconnect, so nothing could be read", [])
    lost, lines = find_markers(ctx, before)
    if lost:
        return check(Outcome.FAIL, f"{lost} of {len(before)} acknowledged writes lost", lines)
    return check(Outcome.PASS, f"all {len(before)} writes survived", lines)
