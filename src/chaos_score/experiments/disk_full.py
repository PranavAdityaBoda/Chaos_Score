"""Fill a service's disk, then check the app answers clearly, recovers and keeps its data.

The path is a size-limited tmpfs for the whole run (see sandbox._bounded_disk), so filling it
can't fill the host's disk.
"""

import shlex
import time

from chaos_score.experiments import (
    Context,
    all_paths,
    describe_worst,
    evidence,
    failure_evidence,
    find_markers,
    not_tested,
    slowest,
    write_markers,
)
from chaos_score.plan import Experiment
from chaos_score.scoring import BOUNDED_RESPONSE, RECOVERY, Check, Outcome, describe, grade

CHECKS = {
    "answers while the disk is full": "data",
    "recovers after space is freed": "data",
    "data intact after space is freed": "data",
}
FILL_FILE = ".chaos-fill"


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params = experiment.params
    fill = f"{params.path.rstrip('/')}/{FILL_FILE}"
    paths = all_paths(ctx.plan)
    before = write_markers(ctx)

    def free() -> None:
        ctx.stack.exec(params.service, "rm", "-f", fill)
        ctx.trace("revert", action="free disk", service=params.service, path=params.path)

    ctx.trace("inject", action="fill disk", service=params.service, path=params.path)
    try:
        filled = ctx.stack.exec(
            params.service,
            "sh",
            "-c",
            f"dd if=/dev/zero of={shlex.quote(fill)} bs=1M; test -s {shlex.quote(fill)}",
        )
        if filled.returncode != 0:
            reason = filled.stderr.strip().splitlines()[-1:] or ["no sh or dd in the container"]
            return not_tested(
                experiment, CHECKS, f"could not fill {params.path} on {params.service}: {reason[0]}"
            )
        during = [r for _, _, r in write_markers(ctx)]
        during += ctx.prober.observe(paths, params.seconds, at_end=free)
    finally:
        free()

    worst = slowest(during)
    answered = Check(
        experiment.label,
        "answers while the disk is full",
        "data",
        grade(worst, BOUNDED_RESPONSE),
        describe_worst(during, worst, ctx.prober.timeout),
        describe(BOUNDED_RESPONSE),
        evidence(during),
    )

    start = time.monotonic()
    recovered, last = ctx.prober.wait_ok(paths, limit=RECOVERY[1])
    seconds = time.monotonic() - start if recovered is not None else None
    ctx.trace("observe", recovered_after=seconds)
    recovery = Check(
        experiment.label,
        "recovers after space is freed",
        "data",
        grade(seconds, RECOVERY),
        f"health and reads 2xx {seconds:.1f} s after space was freed"
        if seconds is not None
        else f"still failing {RECOVERY[1]:g} s after space was freed",
        describe(RECOVERY),
        [] if seconds is not None else failure_evidence(ctx, last),
    )
    return [answered, recovery, _data_check(ctx, experiment, before, seconds is not None)]


def _data_check(ctx: Context, experiment: Experiment, before: list, recovered: bool) -> Check:
    def check(outcome: Outcome, measurement: str, lines: list[str]) -> Check:
        return Check(
            experiment.label,
            "data intact after space is freed",
            "data",
            outcome,
            measurement,
            "writes from before the fill, and a write after recovery, are readable",
            lines,
        )

    if not before:
        return check(Outcome.NOT_TESTED, "no write probes in the plan", [])
    if not all(result.accepted for _, _, result in before):
        lines = [result.describe() for _, _, result in before]
        return check(Outcome.NOT_TESTED, "a write probe failed before the fill", lines)
    if not recovered:
        return check(Outcome.NOT_TESTED, "the app did not recover, so nothing could be read", [])

    written = before + write_markers(ctx)
    lost, lines = find_markers(ctx, written)
    if lost:
        return check(Outcome.FAIL, f"{lost} of {len(written)} writes missing", lines)
    return check(Outcome.PASS, f"all {len(written)} writes readable", lines)
