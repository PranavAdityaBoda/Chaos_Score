"""Make a dependency unreachable, then check the app answers without hanging and recovers.

The dependency is blackholed with a Toxiproxy `timeout` toxic (timeout 0): connections stay open
and no data flows, like a network partition. A disabled proxy would refuse connections instantly,
which every app handles quickly, so it wouldn't find missing timeouts.
"""

from chaos_score.experiments import Context, not_tested, toxic_window
from chaos_score.plan import Experiment
from chaos_score.scoring import Check

CHECKS = {"answers during the outage": "dependencies", "recovers afterwards": "dependencies"}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    wiring = ctx.wirings[experiment.params.dependency]
    if not wiring.wired:
        return not_tested(experiment, CHECKS, wiring.reason)
    return toxic_window(
        ctx, experiment, [wiring.dependency], "timeout", {"timeout": 0}, tuple(CHECKS)
    )
