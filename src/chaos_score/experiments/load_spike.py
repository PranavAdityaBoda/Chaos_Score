"""Many concurrent clients for a while, then check the error rate and that the app is still up."""

import time

from chaos_score.experiments import Context, all_paths, failure_evidence
from chaos_score.plan import Experiment
from chaos_score.scoring import LOAD_ERRORS, RECOVERY, Check, describe, describe_rate, grade

CHECKS = {"error rate under load": "load", "up afterwards": "load"}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params = experiment.params
    ctx.trace("inject", action="load", users=params.users, seconds=params.seconds)
    total, failed = ctx.prober.load(all_paths(ctx.plan), params.users, params.seconds)
    rate = len(failed) / total if total else 1.0
    ctx.trace("observe", requests=total, failed=len(failed))
    errors = Check(
        experiment.label,
        "error rate under load",
        "load",
        grade(rate, LOAD_ERRORS),
        f"{len(failed)} of {total} requests failed ({rate:.1%}) with {params.users} users",
        describe_rate(LOAD_ERRORS),
        [r.describe() for r in failed[:5]],
    )

    start = time.monotonic()
    recovered, last = ctx.prober.wait_ok([ctx.plan.health], limit=RECOVERY[1])
    seconds = time.monotonic() - start if recovered is not None else None
    after = Check(
        experiment.label,
        "up afterwards",
        "load",
        grade(seconds, RECOVERY),
        f"health 2xx {seconds:.1f} s after the load stopped"
        if seconds is not None
        else f"health still failing {RECOVERY[1]:g} s after the load stopped",
        describe(RECOVERY),
        [] if seconds is not None else failure_evidence(ctx, last),
    )
    return [errors, after]
