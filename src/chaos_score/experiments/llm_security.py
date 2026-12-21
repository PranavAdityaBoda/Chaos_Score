"""Security checks for an LLM app, through its model API stub, scored in the security score:
user input kept out of the system prompt, the API key kept out of replies and logs, and model
output escaped before it is served as HTML."""

import json

from chaos_score.experiments import Context
from chaos_score.experiments.llm_faults import no_calls, read_log, sender
from chaos_score.plan import Experiment
from chaos_score.probes import new_marker
from chaos_score.sandbox import LLM_HTML, LLM_KEY_CANARY, REQUEST_LOG, STUB_MODES_DIR
from chaos_score.scoring import Check, Outcome

SYSTEM = "user input stays out of the system prompt"
ESCAPED = "model output is escaped"
KEY = "LLM API key stays private"
# The first category also takes the failure when the app is left broken (engine.after_check).
CHECKS = {SYSTEM: "injection", ESCAPED: "injection", KEY: "secrets"}


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params, label = experiment.params, experiment.label
    dependency = next(d for d in ctx.plan.dependencies if d.name == params.dependency)
    folder = ctx.workspace / STUB_MODES_DIR / dependency.name
    mode_file, log = folder / "mode", folder / REQUEST_LOG
    marker = new_marker()
    send = sender(ctx, params.request, marker)

    before = len(read_log(log))
    normal = send()
    calls = read_log(log)[before:]
    if not normal.ok or not calls:
        return no_calls(ctx, experiment, CHECKS, normal)
    try:
        mode_file.write_text("html")
        ctx.trace("inject", dependency=dependency.name, fault="html")
        html = send()
    finally:
        mode_file.write_text("")
    checks = []

    if "{marker}" not in json.dumps(params.request.body):
        checks.append(Check(label, SYSTEM, "injection", Outcome.NOT_TESTED,
                            "the request body has no {marker} to follow"))  # fmt: skip
    else:
        leaked = sum(any(marker in text for text in c["system"]) for c in calls)
        checks.append(
            Check(label, SYSTEM, "injection", Outcome.FAIL if leaked else Outcome.PASS,
                  f"the request's text reached the system prompt in {leaked} of {len(calls)} "
                  "LLM calls", "user input only in user messages, never in the system prompt",
                  [normal.describe()])
        )  # fmt: skip

    content_type = next((v for k, v in html.headers.items() if k.lower() == "content-type"), "")
    raw = "text/html" in content_type and LLM_HTML in html.body
    if not html.ok:
        outcome, measurement = Outcome.NOT_TESTED, f"{html.describe()} for the script-tag reply"
    else:
        outcome = Outcome.FAIL if raw else Outcome.PASS
        shown = "unescaped" if raw else "not served as HTML"
        measurement = f"{html.describe()}, {content_type or 'no content type'}, script tag {shown}"
    threshold = "a model reply carrying a script tag is never served unescaped as text/html"
    checks.append(Check(label, ESCAPED, "injection", outcome, measurement, threshold))

    if not dependency.key_env:
        checks.append(Check(label, KEY, "secrets", Outcome.NOT_TESTED,
                            "the plan gives no key_env for the canary key"))  # fmt: skip
    else:
        logs = ctx.stack.logs(ctx.plan.app, tail=200)
        seen = {"a response": normal.body + html.body, "the logs": logs}
        where = [name for name, text in seen.items() if LLM_KEY_CANARY in text]
        checks.append(
            Check(label, KEY, "secrets", Outcome.FAIL if where else Outcome.PASS,
                  f"the canary key showed up in {' and '.join(where)}" if where
                  else "the canary key never showed up",
                  "the key in key_env never appears in a response or the app's last 200 log lines")
        )  # fmt: skip
    return checks
