"""Throttle a dependency to a trickle (Toxiproxy `bandwidth`), then check the app still answers
within bounds and recovers. Finds clients with a connect timeout but no read timeout."""

from chaos_score.experiments import Context, not_tested, toxic_window
from chaos_score.plan import Experiment
from chaos_score.scoring import Check

CHECKS = {
    "answers while the dependency trickles": "dependencies",
    "recovers after the trickle": "dependencies",
}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    wiring = ctx.wirings[experiment.params.dependency]
    if not wiring.wired:
        return not_tested(experiment, CHECKS, wiring.reason)
    rate = {"rate": experiment.params.kbps}  # KB/s
    return toxic_window(ctx, experiment, [wiring.dependency], "bandwidth", rate, tuple(CHECKS))
