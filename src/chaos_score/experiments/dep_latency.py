"""Slow a dependency down, then check health stays fast and requests are bounded by a timeout."""

from chaos_score.experiments import Context, describe_worst, evidence, not_tested, slowest
from chaos_score.plan import Experiment
from chaos_score.scoring import BOUNDED_SHARE, LATENCY_ANSWER, Check, describe, grade

CHECKS = {"health stays fast": "dependencies", "requests are bounded": "dependencies"}
TOXIC = "chaos-dep-latency"


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params = experiment.params
    wiring = ctx.wirings[params.dependency]
    if not wiring.wired:
        return not_tested(experiment, CHECKS, wiring.reason)

    health = ctx.plan.health
    reads = ctx.plan.read_paths

    def revert() -> None:
        ctx.toxiproxy.remove_toxic(params.dependency, TOXIC)
        ctx.trace("revert", dependency=params.dependency, toxic="latency")

    ctx.trace("inject", dependency=params.dependency, toxic="latency", ms=params.ms)
    ctx.toxiproxy.add_toxic(params.dependency, TOXIC, "latency", {"latency": params.ms})
    try:
        # Alternate health and read requests so both see the slow dependency.
        paths = [p for read in reads for p in (health, read)]
        results = ctx.prober.observe(paths, params.seconds, at_end=revert)
    finally:
        revert()

    # An app that gives up before the slow dependency answers is bounded, even past 2 s.
    pass_at = max(LATENCY_ANSWER[0], BOUNDED_SHARE * params.ms / 1000)
    bounded = (pass_at, max(LATENCY_ANSWER[1], pass_at))
    checks = []
    for name, selected, limits in (
        ("health stays fast", [r for r in results if r.path == health], LATENCY_ANSWER),
        ("requests are bounded", [r for r in results if r.path in reads] or results, bounded),
    ):
        worst = slowest(selected)
        checks.append(
            Check(
                experiment.label,
                name,
                "dependencies",
                grade(worst, limits),
                describe_worst(selected, worst, ctx.prober.timeout),
                describe(limits) + f" with +{params.ms} ms on {params.dependency}",
                evidence(selected),
            )
        )
    ctx.trace("observe", requests=len(results))
    return checks
