"""Switch a database to read-only while the app runs. Writes must fail cleanly (an answer within
bounds, no 500, no hang), reads must keep working, and writes must work again afterwards.

Postgres: `default_transaction_read_only` through `ALTER SYSTEM` and a config reload. Redis:
`min-replicas-to-write 1`, which refuses writes with NOREPLICAS while there are no replicas.
"""

import time

from chaos_score.experiments import (
    GRACEFUL,
    Context,
    find_markers,
    graceful,
    not_tested,
    write_markers,
)
from chaos_score.plan import Experiment
from chaos_score.scoring import RECOVERY, Check, Outcome

CHECKS = {
    "refuses writes cleanly": "data",
    "reads keep working": "dependencies",
    "writes work again afterwards": "data",
}
PSQL = 'psql -v ON_ERROR_STOP=1 -U "${POSTGRES_USER:-postgres}" -d postgres'
COMMANDS = {  # kind -> (switch on, switch off, output that means it worked), run with `sh -c`
    "postgres": (
        f'{PSQL} -c "ALTER SYSTEM SET default_transaction_read_only = on" '
        '-c "SELECT pg_reload_conf()"',
        f'{PSQL} -c "ALTER SYSTEM RESET default_transaction_read_only" '
        '-c "SELECT pg_reload_conf()"',
        "ALTER SYSTEM",
    ),
    # redis-cli can exit 0 on an error (NOAUTH, ERR), so only "OK" counts.
    "redis": (
        "redis-cli CONFIG SET min-replicas-to-write 1",
        "redis-cli CONFIG SET min-replicas-to-write 0",
        "OK",
    ),
}
COMMANDS["postgresql"] = COMMANDS["postgres"]


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params = experiment.params
    dependency = next(d for d in ctx.plan.dependencies if d.name == params.dependency)
    if dependency.kind not in COMMANDS or dependency.service is None:
        reason = (
            f"read-only mode is supported for {', '.join(sorted(COMMANDS))}, not {dependency.kind}"
        )
        return not_tested(experiment, CHECKS, reason)
    if not ctx.plan.probes.write:
        return not_tested(experiment, CHECKS, "no write probes in the plan")

    on, off, worked = COMMANDS[dependency.kind]
    started_before = ctx.stack.started_at(ctx.plan.app)
    ctx.trace("inject", action="read-only", service=dependency.service)
    switched = ctx.stack.exec(dependency.service, "sh", "-c", on)
    try:
        if switched.returncode != 0 or worked not in switched.stdout:
            output = (switched.stderr or switched.stdout).strip().splitlines()[-1:] or ["no output"]
            return not_tested(experiment, CHECKS, f"could not switch to read-only: {output[0]}")
        writes = write_markers(ctx)
        reads = ctx.prober.observe(ctx.plan.read_paths, params.seconds)
    finally:
        ctx.stack.exec(dependency.service, "sh", "-c", off)
        ctx.trace("revert", action="read-write", service=dependency.service)
    restarted = ctx.stack.started_at(ctx.plan.app) != started_before

    write_results = [result for _, _, result in writes]
    reached = not all(r.accepted for r in write_results)
    if not reached:
        refused = Check(
            experiment.label, "refuses writes cleanly", "data", Outcome.NOT_TESTED,
            "writes still succeeded, so the read-only switch didn't reach the app", GRACEFUL,
            [r.describe() for r in write_results],
        )  # fmt: skip
    else:
        outcome, measurement = graceful(write_results)
        if restarted:
            outcome, measurement = Outcome.FAIL, "the app container restarted"
        refused = Check(
            experiment.label, "refuses writes cleanly", "data", outcome, measurement, GRACEFUL,
            [r.describe() for r in write_results],
        )  # fmt: skip

    failing = [r for r in reads if not r.ok]
    reads_check = Check(
        experiment.label,
        "reads keep working",
        "dependencies",
        Outcome.PASS if not failing else Outcome.FAIL,
        f"{len(reads) - len(failing)} of {len(reads)} reads answered 2xx",
        "every read 2xx while writes are refused",
        [r.describe() for r in failing[:5]],
    )
    if not reached:
        again = Check(
            experiment.label, "writes work again afterwards", "data", Outcome.NOT_TESTED,
            "the read-only switch didn't reach the app",
        )  # fmt: skip
        return [refused, reads_check, again]
    return [refused, reads_check, _writes_again(ctx, experiment)]


def _writes_again(ctx: Context, experiment: Experiment) -> Check:
    """A fresh write, retried every 2 s, must be stored and readable within the recovery limit."""
    deadline = time.monotonic() + RECOVERY[0]
    while True:
        written = write_markers(ctx)
        lost, lines = find_markers(ctx, written)
        if not lost or time.monotonic() >= deadline:
            break
        time.sleep(2)
    return Check(
        experiment.label,
        "writes work again afterwards",
        "data",
        Outcome.PASS if not lost else Outcome.FAIL,
        "a write after read-write was restored is readable"
        if not lost
        else f"writes still failing {RECOVERY[0]:g} s after read-write was restored",
        f"within {RECOVERY[0]:g} s",
        lines,
    )
