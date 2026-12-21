"""Reset every connection to a dependency, then check requests succeed again without a restart.

Toxiproxy's `reset_peer` toxic (timeout 0) answers traffic with a TCP RST, so pooled connections
die the next time they're used. An app with a stuck connection pool keeps failing afterwards.
"""

from chaos_score.experiments import Context, not_tested, recovery_check
from chaos_score.plan import Experiment
from chaos_score.scoring import RESET_RECOVERY, Check

CHECKS = {"recovers after the resets": "recovery"}
TOXIC = "chaos-dep-reset"


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params = experiment.params
    wiring = ctx.wirings[params.dependency]
    if not wiring.wired:
        return not_tested(experiment, CHECKS, wiring.reason)

    started_before = ctx.stack.started_at(ctx.plan.app)

    def revert() -> None:
        ctx.toxiproxy.remove_toxic(params.dependency, TOXIC)
        ctx.trace("revert", dependency=params.dependency, toxic="reset_peer")

    ctx.trace("inject", dependency=params.dependency, toxic="reset_peer", seconds=params.seconds)
    ctx.toxiproxy.add_toxic(params.dependency, TOXIC, "reset_peer", {"timeout": 0})
    try:
        during = ctx.prober.observe(ctx.plan.read_paths, params.seconds, at_end=revert)
    finally:
        revert()
    ctx.trace("observe", requests=len(during), failed=sum(not r.ok for r in during))

    name = "recovers after the resets"
    return [recovery_check(ctx, experiment, name, "recovery", RESET_RECOVERY, started_before)]
