"""Break an LLM app's model API through its stub: rate limits, overloads, cut streams, a slow
first token, broken tool calls, context-length errors, empty and cut-off replies. For each fault
the app must degrade gracefully. The stub's request log also shows what a probe from outside
can't: whether the app backs off on 429s, stops a tool-call loop and caps its output tokens."""

import json
from pathlib import Path
from typing import Any

from chaos_score.experiments import GRACEFUL, Context, graceful, not_tested
from chaos_score.plan import Experiment, LlmFault, LlmRequest
from chaos_score.probes import ProbeResult, fill_marker, new_marker
from chaos_score.sandbox import REQUEST_LOG, STUB_MODES_DIR
from chaos_score.scoring import (
    LLM_CALLS_PER_REQUEST,
    TOOL_LOOP_CALLS,
    Check,
    Outcome,
    grade,
)

BACKOFF = "backs off on rate limits"
LOOP = "stops a tool-call loop"
CAP = "caps output tokens"
CHECKS = {
    **{f"handles llm {mode}": "dependencies" for mode in LlmFault.__args__},
    BACKOFF: "dependencies",
    LOOP: "dependencies",
    CAP: "dependencies",
}


def read_log(path: Path) -> list[dict[str, Any]]:
    """The stub's log of LLM calls, oldest first."""
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def sender(ctx: Context, request: LlmRequest, marker: str | None = None):
    """Sends the app's LLM route, with a fresh `{marker}` each time unless one is given."""

    def send(_path: str = "") -> ProbeResult:
        body = fill_marker(request.body, marker or new_marker())
        return ctx.prober.request(request.method, request.path, body)

    return send


def no_calls(ctx: Context, experiment: Experiment, names: dict[str, str], first: ProbeResult):
    """Not tested when the route fails with a normal reply, or never reaches the stub."""
    if not first.ok:
        reason = f"{first.describe()} with the stub's normal reply, so it can't be broken further"
    else:
        reason = "the request made no call to the LLM stub: does `env` point the app at it?"
    return not_tested(experiment, names, reason)


def _count_check(label: str, name: str, value: float | None, limits, measurement: str) -> Check:
    threshold = f"pass <= {limits[0]:g}, partial <= {limits[1]:g}"
    return Check(label, name, "dependencies", grade(value, limits), measurement, threshold)


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params, label = experiment.params, experiment.label
    folder = ctx.workspace / STUB_MODES_DIR / params.dependency
    mode_file, log = folder / "mode", folder / REQUEST_LOG
    send = sender(ctx, params.request)
    before = len(read_log(log))
    first = send()
    if not first.ok or len(read_log(log)) == before:
        return no_calls(ctx, experiment, CHECKS, first)

    started_before = ctx.stack.started_at(ctx.plan.app)
    checks, per_request = [], None
    try:
        for mode in params.modes:
            before = len(read_log(log))
            ctx.trace("inject", dependency=params.dependency, fault=mode)
            mode_file.write_text(mode)

            def revert(mode: str = mode) -> None:
                mode_file.write_text("")
                ctx.trace("revert", dependency=params.dependency, fault=mode)

            path = params.request.path
            results = ctx.prober.observe([path], params.seconds, at_end=revert, send=send)
            if mode == "rate-limit":
                per_request = (len(read_log(log)) - before) / len(results)
            outcome, measurement = graceful(results)
            if ctx.stack.started_at(ctx.plan.app) != started_before:
                outcome, measurement = Outcome.FAIL, "the app container restarted"
            evidence = sorted(results, key=lambda r: (r.status != 500, -r.seconds))[:5]
            checks.append(
                Check(label, f"handles llm {mode}", "dependencies", outcome, measurement,
                      GRACEFUL, [r.describe() for r in evidence])
            )  # fmt: skip

        before = len(read_log(log))
        ctx.trace("inject", dependency=params.dependency, fault="tool-loop")
        mode_file.write_text("tool-loop")
        looped = send()
        mode_file.write_text("")
        ctx.trace("revert", dependency=params.dependency, fault="tool-loop")
        loop_calls = len(read_log(log)) - before
    finally:
        mode_file.write_text("")

    if per_request is None:
        checks.append(
            Check(label, BACKOFF, "dependencies", Outcome.NOT_TESTED, "no rate-limit mode")
        )
    else:
        checks.append(_count_check(
            label, BACKOFF, per_request, LLM_CALLS_PER_REQUEST,
            f"{per_request:.1f} LLM calls per app request while the API answered 429",
        ))  # fmt: skip
    checks.append(_count_check(
        label, LOOP, loop_calls, TOOL_LOOP_CALLS,
        f"{loop_calls} LLM calls for one request ({looped.describe()})",
    ))  # fmt: skip
    calls = read_log(log)
    uncapped = sum(not c["max_tokens"] for c in calls)
    checks.append(
        Check(label, CAP, "dependencies", Outcome.FAIL if uncapped else Outcome.PASS,
              f"{uncapped} of {len(calls)} LLM calls set no token limit",
              "every call sets max_tokens (or max_completion_tokens)")
    )  # fmt: skip
    return checks
