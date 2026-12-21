"""Cut every dependency connection after a few bytes (Toxiproxy `limit_data`): truncated replies
and connections dropped mid-response. The app must answer within bounds and recover."""

from chaos_score.experiments import Context, not_tested, toxic_window
from chaos_score.plan import Experiment
from chaos_score.scoring import Check

CHECKS = {
    "answers when replies are cut short": "dependencies",
    "recovers after the cuts": "dependencies",
}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    wiring = ctx.wirings[experiment.params.dependency]
    if not wiring.wired:
        return not_tested(experiment, CHECKS, wiring.reason)
    cut = {"bytes": experiment.params.bytes}
    return toxic_window(ctx, experiment, [wiring.dependency], "limit_data", cut, tuple(CHECKS))
