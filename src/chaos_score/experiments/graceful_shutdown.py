"""Stop the app with SIGTERM while clients are mid-request. Requests already in flight must
finish, and the app must exit within the grace period (exit code 137 means it ignored SIGTERM
and was killed). The app is started again afterwards."""

import threading
import time

from chaos_score.experiments import Context
from chaos_score.plan import Experiment
from chaos_score.probes import ProbeResult
from chaos_score.scoring import DRAIN_ERRORS, Check, Outcome, describe_rate, grade

CHECKS = {
    "in-flight requests finish on SIGTERM": "recovery",
    "exits on SIGTERM within the grace period": "recovery",
}
WARMUP = 3.0  # seconds of traffic before the SIGTERM

Timed = tuple[float, float, ProbeResult]  # start, end, result


def traffic(ctx: Context, users: int, stop: threading.Event) -> tuple[list[Timed], list]:
    """`users` threads requesting the read probes in turn until `stop` is set."""
    timed: list[Timed] = []
    paths = ctx.plan.read_paths

    def user(offset: int) -> None:
        i = offset
        while not stop.is_set():
            start = time.monotonic()
            result = ctx.prober.get(paths[i % len(paths)])
            timed.append((start, time.monotonic(), result))
            i += 1
            if not result.ok:
                time.sleep(0.05)  # the app is going away: don't spin

    threads = [threading.Thread(target=user, args=(i,), daemon=True) for i in range(users)]
    for thread in threads:
        thread.start()
    return timed, threads


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params, app = experiment.params, ctx.plan.app
    stop = threading.Event()
    timed, threads = traffic(ctx, params.users, stop)
    time.sleep(WARMUP)
    ctx.trace("inject", action="SIGTERM", service=app, grace=params.grace)
    sigterm = time.monotonic()
    try:
        ctx.stack.stop(app, params.grace)
        stopped_after = time.monotonic() - sigterm
        exit_code = ctx.stack.inspect(app)["State"]["ExitCode"]  # gone once it starts again
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=30)
        ctx.stack.start(app)
        ctx.trace("revert", action="start", service=app)

    in_flight = [r for start, end, r in timed if start < sigterm < end]
    failed = [r for r in in_flight if not r.ok]
    ctx.trace("observe", in_flight=len(in_flight), failed=len(failed), exit_code=exit_code)
    if in_flight:
        rate = len(failed) / len(in_flight)
        drained = Check(
            experiment.label, "in-flight requests finish on SIGTERM", "recovery",
            grade(rate, DRAIN_ERRORS),
            f"{len(failed)} of {len(in_flight)} requests in flight at SIGTERM failed",
            describe_rate(DRAIN_ERRORS), [r.describe() for r in failed[:5]],
        )  # fmt: skip
    else:
        drained = Check(
            experiment.label, "in-flight requests finish on SIGTERM", "recovery",
            Outcome.NOT_TESTED, "no request was in flight at SIGTERM",
        )  # fmt: skip
    killed = exit_code == 137
    exited = Check(
        experiment.label,
        "exits on SIGTERM within the grace period",
        "recovery",
        Outcome.FAIL if killed else Outcome.PASS,
        f"killed after the {params.grace} s grace period (exit 137): SIGTERM was ignored"
        if killed
        else f"exited with code {exit_code} after {stopped_after:.1f} s",
        f"exits before the {params.grace} s grace period ends",
    )
    return [drained, exited]
