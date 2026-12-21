"""Blackhole every wired dependency at once: the app must still answer within bounds and come
back. Finds fallbacks that lean on a second dependency that is down too."""

from chaos_score.experiments import Context, not_tested, toxic_window
from chaos_score.plan import Experiment
from chaos_score.scoring import Check

CHECKS = {
    "answers with every dependency down": "dependencies",
    "recovers when they come back": "dependencies",
}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    wired = [w.dependency for w in ctx.wirings.values() if w.wired]
    if len(wired) < 2:
        return not_tested(experiment, CHECKS, "fewer than two wired dependencies; use dep-down")
    return toxic_window(ctx, experiment, wired, "timeout", {"timeout": 0}, tuple(CHECKS))
