"""Throttle the app to a fraction of a CPU, then check the health endpoint stays fast."""

from chaos_score.experiments import Context, describe_worst, evidence, slowest
from chaos_score.plan import Experiment
from chaos_score.scoring import LATENCY_ANSWER, Check, describe, grade

CHECKS = {"health stays fast": "load"}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params, app = experiment.params, ctx.plan.app
    ctx.trace("inject", action="cpus", service=app, cpus=params.cpus)
    try:
        ctx.stack.update(app, "--cpus", str(params.cpus))
        results = ctx.prober.observe([ctx.plan.health], params.seconds)
    finally:
        # `docker update` can't put back "no limit", so recreating applies the compose limits.
        ctx.stack.recreate(app)
        ctx.trace("revert", action="recreate", service=app)

    worst = slowest(results)
    ctx.trace("observe", requests=len(results), slowest=worst)
    return [
        Check(
            experiment.label,
            "health stays fast",
            "load",
            grade(worst, LATENCY_ANSWER),
            describe_worst(results, worst, ctx.prober.timeout),
            describe(LATENCY_ANSWER) + f" at {params.cpus:g} CPU",
            evidence(results),
        )
    ]
