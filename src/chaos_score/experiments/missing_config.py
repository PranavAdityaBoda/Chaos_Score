"""Start the app without each listed env var in turn and check it fails fast with a clear message.

Failing at startup is what we want: an app that starts and then fails on the first request hides
the problem until traffic arrives. An app that runs fine without the variable passes too, since
the variable wasn't required.
"""

import time
from typing import Any

from chaos_score.experiments import Context, all_paths
from chaos_score.plan import Experiment
from chaos_score.sandbox import OverrideMap, dump_yaml
from chaos_score.scoring import FAIL_FAST, VALUE, Check, Outcome, describe, grade

CHECKS = {"fails fast without required config": "startup"}
MISSING_FILE = "docker-compose.missing.yml"


def _exited(info: dict[str, Any]) -> bool:
    state = info["State"]
    return state["Status"] in ("exited", "dead") or state["Restarting"] or info["RestartCount"] > 0


def without(ctx: Context, env: dict[str, Any], var: str) -> tuple[Outcome, str, list[str]]:
    """Recreate the app without `var` and grade what happens."""
    app = ctx.plan.app
    file = ctx.stack.cwd / MISSING_FILE
    remaining = OverrideMap({k: v for k, v in env.items() if k != var})
    file.write_text(dump_yaml({"services": {app: {"environment": remaining}}}))
    ctx.trace("inject", action="unset env", service=app, var=var)
    ctx.stack.recreate(app, extra=[file])

    start = time.monotonic()
    exited_after = None
    while time.monotonic() - start <= FAIL_FAST[1]:
        if _exited(ctx.stack.inspect(app)):
            exited_after = time.monotonic() - start
            break
        time.sleep(1)

    if exited_after is None:
        results = [ctx.prober.get(path) for path in all_paths(ctx.plan)]
        lines = [r.describe() for r in results]
        if all(r.ok for r in results):
            return Outcome.PASS, f"without {var}: runs and answers 2xx (not required)", lines
        return Outcome.FAIL, f"without {var}: started, then failed requests", lines

    logs = ctx.stack.logs(app, tail=50).splitlines()
    named = [line for line in logs if var in line]
    outcome = grade(exited_after, FAIL_FAST)
    if not named:
        outcome = Outcome.PARTIAL if outcome is Outcome.PASS else Outcome.FAIL
    clear = "naming it in the logs" if named else "without naming it in the logs"
    measurement = f"without {var}: exited after {exited_after:.1f} s, {clear}"
    return outcome, measurement, [f"log: {line}" for line in (named or logs)[-3:]]


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    app = ctx.plan.app
    env = ctx.stack.config()["services"][app].get("environment") or {}
    graded: list[tuple[Outcome, str, list[str]]] = []
    try:
        for var in experiment.params.env:
            if var not in env:
                reason = f"{var} is not set in the compose environment of {app}"
                graded.append((Outcome.NOT_TESTED, reason, []))
            else:
                graded.append(without(ctx, env, var))
    finally:
        ctx.stack.recreate(app)
        ctx.trace("revert", action="recreate", service=app)

    tested = [g for g in graded if g[0] is not Outcome.NOT_TESTED]
    outcome = min((g[0] for g in tested), key=VALUE.get) if tested else Outcome.NOT_TESTED
    return [
        Check(
            experiment.label,
            "fails fast without required config",
            "startup",
            outcome,
            "; ".join(g[1] for g in graded),
            describe(FAIL_FAST) + " to exit, and the logs name the variable",
            [line for g in graded for line in g[2]],
        )
    ]
