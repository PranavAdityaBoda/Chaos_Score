"""Cap the app's memory just above what it uses, then check it isn't OOM-killed."""

from chaos_score.experiments import Context, all_paths, evidence, failure_evidence
from chaos_score.plan import Experiment
from chaos_score.scoring import RECOVERY, Check, Outcome

CHECKS = {"stays up under the limit": "load"}
MIB = 1024 * 1024
MIN_MEMORY = 6 * MIB  # Docker refuses smaller limits
MIN_HEADROOM = 64 * MIB  # room for one request's allocations: 1.2x of a 44 MiB app is only 8


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params, app = experiment.params, ctx.plan.app
    usage = ctx.stack.memory_usage(app)
    limit = max(int(usage * params.factor), usage + MIN_HEADROOM, MIN_MEMORY)
    started_before = ctx.stack.started_at(app)

    ctx.trace("inject", action="memory", service=app, baseline=usage, limit=limit)
    try:
        ctx.stack.update(app, "--memory", str(limit), "--memory-swap", str(limit))
        results = ctx.prober.observe(all_paths(ctx.plan), params.seconds)
        state = ctx.stack.inspect(app)["State"]
    finally:
        # `docker update` can't put back "no limit", so recreating applies the compose limits.
        ctx.stack.recreate(app)
        ctx.trace("revert", action="recreate", service=app)

    killed = (
        state["OOMKilled"] or state["Status"] != "running" or state["StartedAt"] != started_before
    )
    lines = [
        f"memory use {usage / MIB:.0f} MiB, limit {limit / MIB:.0f} MiB "
        f"({params.factor:g}x, at least {MIN_HEADROOM // MIB} MiB of headroom)",
        f"state: {state['Status']}, OOMKilled={state['OOMKilled']}",
        *evidence(results),
    ]
    ctx.trace("observe", killed=killed, requests=len(results))

    if not killed:
        outcome, measurement = Outcome.PASS, "stayed up, not OOM-killed or restarted"
    else:
        recovered, last = ctx.prober.wait_ok([ctx.plan.health], limit=RECOVERY[1])
        if recovered is not None:
            outcome = Outcome.PARTIAL
            measurement = f"killed under the limit, healthy {recovered:.1f} s after a start"
        else:
            outcome = Outcome.FAIL
            measurement = f"killed under the limit, not healthy {RECOVERY[1]:g} s after a start"
            lines += failure_evidence(ctx, last)
    return [
        Check(
            experiment.label,
            "stays up under the limit",
            "load",
            outcome,
            measurement,
            "pass: not killed; partial: killed but healthy again within 120 s",
            lines,
        )
    ]
