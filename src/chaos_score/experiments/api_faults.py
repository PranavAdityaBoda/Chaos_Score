"""Make an external API misbehave through its stub: 500s, 429 rate limits, broken JSON, an
unexpected shape, an 8 MB body. For each fault the app must degrade gracefully: answer within
bounds, no 500 of its own, no hang, no restart."""

from chaos_score.experiments import GRACEFUL, Context, graceful, not_tested
from chaos_score.plan import Experiment
from chaos_score.sandbox import STUB_MODES_DIR
from chaos_score.scoring import Check, Outcome

MODES = ("error", "rate-limit", "malformed", "wrong-shape", "huge")
CHECKS = {f"handles upstream {mode}": "dependencies" for mode in MODES}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params = experiment.params
    dependency = next(d for d in ctx.plan.dependencies if d.name == params.dependency)
    if not dependency.is_http:
        return not_tested(experiment, CHECKS, f"{dependency.name} is not an http dependency")
    mode_file = ctx.workspace / STUB_MODES_DIR / dependency.name / "mode"
    started_before = ctx.stack.started_at(ctx.plan.app)
    checks = []
    try:
        for mode in params.modes:
            ctx.trace("inject", dependency=dependency.name, fault=mode)
            mode_file.write_text(mode)
            # Cleared when the window closes, so a request still hanging then counts as held.
            results = ctx.prober.observe(
                ctx.plan.read_paths, params.seconds, at_end=lambda: mode_file.write_text("")
            )
            ctx.trace("revert", dependency=dependency.name, fault=mode)
            outcome, measurement = graceful(results)
            if ctx.stack.started_at(ctx.plan.app) != started_before:
                outcome, measurement = Outcome.FAIL, "the app container restarted"
            evidence = sorted(results, key=lambda r: (r.status != 500, -r.seconds))[:5]
            checks.append(
                Check(
                    experiment.label,
                    f"handles upstream {mode}",
                    "dependencies",
                    outcome,
                    measurement,
                    GRACEFUL,
                    [r.describe() for r in evidence],
                )
            )
    finally:
        mode_file.write_text("")
    return checks
