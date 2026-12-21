"""The understand and run loops, budgets and resume, with a scripted model. No API or Docker."""

import json
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

import pytest

from chaos_score import agent, engine, report, sandbox, suggest, verify
from chaos_score.llm import LLM, Reply
from chaos_score.scoring import Check, Outcome

FIXTURE = Path(__file__).parent / "fixtures" / "resilient"
PLAN_YAML = (FIXTURE / "chaos-plan.yaml").read_text()


def reply(*calls: tuple[str, dict], text: str = "", dollars: float = 0.001) -> Reply:
    tool_calls = [{"id": f"call-{i}", "name": n, "args": a} for i, (n, a) in enumerate(calls)]
    message = {"text": text, "tool_calls": tool_calls}
    return Reply(text, tool_calls, {"provider": "script", "data": message}, 100, 10, "end", dollars)


class ScriptedLLM:
    """Returns the scripted replies in order and records what it was sent."""

    def __init__(self, replies: list[Reply]):
        self.replies = list(replies)
        self.sent: list[list[dict]] = []

    def __call__(self, system, messages, tools):
        self.sent.append(json.loads(json.dumps(messages)))
        if not self.replies:
            raise AssertionError("the script ran out of replies")
        next_reply = self.replies.pop(0)
        if isinstance(next_reply, BaseException):
            raise next_reply
        return next_reply

    def llm(self) -> LLM:
        return LLM("script", "scripted-model", self)


class FakeAttempts:
    """Stands in for docker_attempt: returns the scripted errors in order (None = healthy)."""

    def __init__(self, errors: list[str | None]):
        self.errors = list(errors)
        self.plans: list = []
        self.fix_files: list[bool] = []

    @contextmanager
    def __call__(self, plan, workspace, project, trace):
        self.plans.append(plan)
        self.fix_files.append((workspace / sandbox.FIX_FILE).is_file())
        yield self.errors.pop(0), "web-1 | Traceback: boom", None, None


@pytest.fixture(autouse=True)
def no_docker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CHAOS_SCORE_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(sandbox, "check_compose_version", lambda cwd: None)
    monkeypatch.setattr(engine, "check_plan", lambda plan, workspace: [])


def start(script: ScriptedLLM, attempts: FakeAttempts, command: str = "plan", **kwargs) -> int:
    return agent.start(FIXTURE, command, script.llm(), attempt=attempts, **kwargs)


def run_dir(tmp_path: Path) -> Path:
    [only] = list((tmp_path / "home" / "runs").iterdir())
    return only


def events(run: Path, kind: str) -> list[dict]:
    return [e for e in engine.read_trace(run / engine.TRACE_FILE) if e["event"] == kind]


def test_plan_reads_the_repo_fixes_an_invalid_plan_and_gets_healthy(tmp_path):
    script = ScriptedLLM(
        [
            reply(("read_file", {"path": "docker-compose.yml"})),
            reply(("submit_plan", {"plan_yaml": "repo: x\nexperiments: []"})),
            reply(("submit_plan", {"plan_yaml": PLAN_YAML})),
        ]
    )

    code = start(script, FakeAttempts([None]))

    run = run_dir(tmp_path)
    assert code == 0
    assert (run / "chaos-plan.yaml").read_text() == PLAN_YAML
    assert json.loads((run / agent.STATE_FILE).read_text())["stage"] == "done"
    assert "docker-compose.yml" in script.sent[0][0]["text"]  # the listing comes first
    tool_events = events(run, "tool")
    assert [e["ok"] for e in tool_events] == [True, False, True]
    assert "invalid plan" in tool_events[1]["result"]
    assert len(events(run, "model")) == 3


def test_reading_the_same_file_three_times_is_stuck(tmp_path):
    read = reply(("read_file", {"path": "app.py"}))
    code = start(ScriptedLLM([read, read, read]), FakeAttempts([]))

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert code == 1
    assert result["status"] == "could not run"
    assert result["reason"].startswith("stuck: read app.py 3 times")


def test_replies_without_tool_calls_get_a_nudge_and_count_against_the_step_limit(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(agent, "UNDERSTAND_STEPS", 2)
    script = ScriptedLLM([reply(text="Thinking about it."), reply(text="Still thinking.")])

    code = start(script, FakeAttempts([]))

    assert code == 1
    assert "use the tools" in script.sent[1][-1]["text"].lower()
    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert result["reason"] == "no valid plan after 2 steps"


def test_run_loop_lets_the_model_fix_the_build_between_attempts(tmp_path):
    attempts = FakeAttempts(["docker compose up failed: missing SECRET_KEY", None])
    script = ScriptedLLM(
        [
            reply(("submit_plan", {"plan_yaml": PLAN_YAML})),
            reply(("logs", {"service": "web"})),
            reply(
                (
                    "write_override",
                    {"content": "services:\n  web:\n    environment: {SECRET_KEY: x}\n"},
                ),
                ("compose_up", {}),
            ),
        ]
    )

    code = start(script, attempts)

    assert code == 0
    assert attempts.fix_files == [False, True]
    failure_message = script.sent[1][-1]["text"]
    assert "missing SECRET_KEY" in failure_message and "Traceback: boom" in failure_message


def test_the_same_error_twice_in_a_row_is_could_not_run(tmp_path):
    attempts = FakeAttempts(
        [
            "build failed at step 3/9 (id 9f8e7d6c5b4a3f2e)",
            "build failed at step 4/9 (id 0a1b2c3d4e5f6a7b)",
        ]
    )
    script = ScriptedLLM(
        [reply(("submit_plan", {"plan_yaml": PLAN_YAML})), reply(("compose_up", {}))]
    )

    code = start(script, attempts)

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert code == 1
    assert "the same error twice in a row" in result["reason"]


def test_the_dollar_cap_stops_the_loop_and_is_named_in_the_result(tmp_path):
    read = reply(("list_files", {}), dollars=3.0)
    code = start(ScriptedLLM([read, read, read]), FakeAttempts([]), max_dollars=5.0)

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert code == 1
    assert result["agent"]["limit_hit"] == "dollar cap ($5.00)"
    assert result["agent"]["dollars"] == 6.0
    assert result["agent"]["provider"] == "script"


def test_the_dollar_cap_still_applies_after_an_unpriced_call(tmp_path):
    unpriced = reply(("list_files", {}), dollars=None)
    priced = reply(("list_files", {}), dollars=6.0)
    start(ScriptedLLM([unpriced, priced, priced]), FakeAttempts([]), max_dollars=5.0)

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert result["agent"]["limit_hit"] == "dollar cap ($5.00)"


def test_resume_continues_from_the_last_checkpoint(tmp_path):
    first = ScriptedLLM([reply(("read_file", {"path": "app.py"})), KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        start(first, FakeAttempts([]))
    run = run_dir(tmp_path)
    assert json.loads((run / agent.STATE_FILE).read_text())["steps"] == 1

    second = ScriptedLLM([reply(("submit_plan", {"plan_yaml": PLAN_YAML}))])
    code = agent.drive(agent.State.load(run), second.llm(), 20, FakeAttempts([None]))

    assert code == 0
    sent = second.sent[0]
    assert sent[1]["tool_calls"][0]["args"] == {"path": "app.py"}  # history kept, not redone
    assert sent[2]["role"] == "tool"
    assert len(second.sent) == 1


def fake_execute(checks: list[Check], seen: dict | None = None):
    """Stands in for engine.execute: writes a real result.json for these checks."""

    def execute(repo, plan_path, minutes, agent=None):
        if seen is not None:
            seen.update(plan=plan_path, agent=agent)
        run = plan_path.parent
        now = datetime.now()
        result = report.build_result(
            repo="resilient", run_dir=run, started=now, finished=now, planned=2,
            checks=checks, agent=agent,
        )  # fmt: skip
        (run / engine.RESULT_FILE).write_text(json.dumps(result))
        return engine.RunOutcome(run, result, run / engine.REPORT_FILE)

    return execute


STARTUP = Check(report.STARTUP_LABEL, "starts", "startup", Outcome.PASS, "healthy")
ALL_PASS = [STARTUP, Check("crash-restart", "recovers", "recovery", Outcome.PASS, "8 s")]
TWO_FINDINGS = [
    STARTUP,
    Check("dep-down (redis)", "bounded", "dependencies", Outcome.FAIL, "hung 30 s", "<= 5 s"),
    Check("bad-input", "no 5xx", "input", Outcome.FAIL, "4 of 19 cases", "0%", ["POST /notes 500"]),
]
FIX = """\
--- a/app.py
+++ b/app.py
@@ -18,3 +18,3 @@
 def health():
-    db.ping()
+    db.ping(timeout=1)
     return {"status": "ok"}
"""


def propose(target: str, line: int = 19, diff: str = FIX, dollars: float = 0.001) -> Reply:
    args = {
        "targets": [target],
        "file": "app.py",
        "line": line,
        "title": "bound ping",
        "diff": diff,
    }
    return reply(("propose_suggestion", args), dollars=dollars)


def plan_reply() -> Reply:
    return reply(("submit_plan", {"plan_yaml": PLAN_YAML}))


def test_run_continues_into_exec_with_the_model_usage(tmp_path, monkeypatch):
    seen = {}
    monkeypatch.setattr(engine, "execute", fake_execute(ALL_PASS, seen))

    code = start(ScriptedLLM([plan_reply()]), FakeAttempts([None]), command="run")

    assert code == 0
    assert seen["plan"].name == "chaos-plan.yaml"
    assert seen["agent"]["model"] == "scripted-model"
    assert json.loads((run_dir(tmp_path) / agent.STATE_FILE).read_text())["stage"] == "done"


def test_run_suggests_a_grounded_fix_per_finding_and_ranks_them(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS))
    script = ScriptedLLM(
        [
            plan_reply(),
            reply(("read_file", {"path": "app.py"})),
            propose("dep-down (redis)"),  # the finding with most points at stake comes first
            reply(("no_fix", {"reason": "needs a schema library"})),
        ]
    )

    code = start(script, FakeAttempts([None]), command="run")

    run = run_dir(tmp_path)
    result = json.loads((run / engine.RESULT_FILE).read_text())
    assert code == 0
    [suggestion] = result["suggestions"]
    assert suggestion["targets"] == ["dep-down (redis)"]
    assert suggestion["points"] == 50.0  # 10 of 50 testable points -> 35 of 50
    assert suggestion["effort"] == "S" and suggestion["verified"] is None
    assert (run / "suggestions" / "1.diff").read_text() == FIX
    assert result["no_fix"] == [{"finding": "bad-input", "reason": "needs a schema library"}]
    assert "## Suggestions" in (run / engine.REPORT_FILE).read_text()
    assert "bound ping" in capsys.readouterr().out
    assert "Finding `dep-down (redis)`" in script.sent[1][0]["text"]  # a fresh conversation
    assert "Finding `bad-input`" in script.sent[3][0]["text"]
    assert "POST /notes 500" in script.sent[3][0]["text"]


def test_a_proposal_failing_grounding_is_dropped_and_the_model_can_retry(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS[:2]))
    script = ScriptedLLM(
        [plan_reply(), propose("dep-down (redis)", line=99), propose("dep-down (redis)")]
    )

    start(script, FakeAttempts([None]), command="run")

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert len(result["suggestions"]) == 1
    assert result["dropped"] == 1
    assert "outside app.py" in script.sent[2][-1]["results"][0]["content"]


def test_the_same_diff_twice_is_stuck(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS[:2]))
    broken = FIX.replace(" def health", " def wealth")
    script = ScriptedLLM(
        [
            plan_reply(),
            propose("dep-down (redis)", diff=broken),
            propose("dep-down (redis)", diff=broken),
        ]
    )

    start(script, FakeAttempts([None]), command="run")

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert result["suggestions"] == []
    assert result["no_fix"] == [
        {"finding": "dep-down (redis)", "reason": "stuck: the same diff twice"}
    ]


def test_the_step_limit_marks_no_fix_found(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS[:2]))
    monkeypatch.setattr(suggest, "MAX_STEPS", 2)
    read = reply(("read_file", {"path": "app.py"}))

    start(ScriptedLLM([plan_reply(), read, read]), FakeAttempts([None]), command="run")

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert result["no_fix"][0]["reason"] == "no fix found in 2 steps"


def test_a_budget_hit_while_suggesting_keeps_the_exec_result(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS))
    script = ScriptedLLM([plan_reply(), propose("dep-down (redis)", dollars=9.0)])

    code = start(script, FakeAttempts([None]), command="run", max_dollars=5.0)

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert code == 0
    assert result["status"] == "completed"
    assert len(result["suggestions"]) == 1
    assert result["agent"]["limit_hit"] == "dollar cap ($5.00)"


def test_resume_continues_the_suggest_stage_mid_finding(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS[:2]))
    first = ScriptedLLM(
        [plan_reply(), reply(("read_file", {"path": "app.py"})), KeyboardInterrupt()]
    )
    with pytest.raises(KeyboardInterrupt):
        start(first, FakeAttempts([None]), command="run")
    run = run_dir(tmp_path)
    assert json.loads((run / agent.STATE_FILE).read_text())["stage"] == "suggest"

    second = ScriptedLLM([propose("dep-down (redis)")])
    code = agent.drive(agent.State.load(run), second.llm(), 20)

    assert code == 0
    assert second.sent[0][1]["tool_calls"][0]["name"] == "read_file"  # history kept
    assert len(json.loads((run / engine.RESULT_FILE).read_text())["suggestions"]) == 1


def test_a_recorded_trace_replays_to_the_same_plan(tmp_path, monkeypatch):
    script = ScriptedLLM(
        [
            reply(("read_file", {"path": "docker-compose.yml"})),
            reply(("submit_plan", {"plan_yaml": PLAN_YAML})),
        ]
    )
    start(script, FakeAttempts([None]))
    recorded = events(run_dir(tmp_path), "model")

    replayed = ScriptedLLM(
        [
            Reply(
                e["reply"]["text"],
                e["reply"]["tool_calls"],
                {},
                e["tokens_in"],
                e["tokens_out"],
                e["stop"],
            )
            for e in recorded
        ]
    )
    monkeypatch.setenv("CHAOS_SCORE_HOME", str(tmp_path / "replay"))
    code = agent.start(FIXTURE, "plan", replayed.llm(), attempt=FakeAttempts([None]))

    [run] = list((tmp_path / "replay" / "runs").iterdir())
    assert code == 0
    assert (run / "chaos-plan.yaml").read_text() == PLAN_YAML


# --- version 2: context management, model routing, the refine loop --------------------------


def test_compact_clears_old_tool_results_once_they_pass_the_limit():
    big = "x" * (agent.CONTEXT_CHARS // 4)
    messages = [{"role": "user", "text": "go"}]
    for i in range(5):
        messages.append({"role": "assistant", "text": "", "tool_calls": []})
        messages.append({"role": "tool", "results": [{"id": str(i), "name": "t", "content": big}]})

    freed = agent.compact(messages)

    contents = [m["results"][0]["content"] for m in messages if m["role"] == "tool"]
    assert contents[:2] == [agent.CLEARED, agent.CLEARED]
    assert contents[2:] == [big] * agent.KEEP_RESULTS
    assert freed == 2 * (len(big) - len(agent.CLEARED))
    assert agent.compact(messages) == 0  # under the limit now


def test_a_long_conversation_is_compacted_before_the_model_call(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "CONTEXT_CHARS", 10)
    monkeypatch.setattr(agent, "KEEP_RESULTS", 1)
    read = reply(("read_file", {"path": "app.py"}))
    script = ScriptedLLM([read, read, plan_reply()])

    start(script, FakeAttempts([None]))

    last = script.sent[-1]
    tool_turns = [m for m in last if m["role"] == "tool"]
    assert tool_turns[0]["results"][0]["content"] == agent.CLEARED
    assert tool_turns[-1]["results"][0]["content"] != agent.CLEARED
    assert events(run_dir(tmp_path), "compact")


def test_suggestions_use_the_suggest_model(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS[:2]))
    planner = ScriptedLLM([plan_reply()])
    suggester = ScriptedLLM([propose("dep-down (redis)")])

    agent.start(
        FIXTURE, "run", planner.llm(), attempt=FakeAttempts([None]),
        suggest_llm=LLM("script", "big-model", suggester),
    )  # fmt: skip

    result = json.loads((run_dir(tmp_path) / engine.RESULT_FILE).read_text())
    assert len(suggester.sent) == 1 and "Finding `dep-down (redis)`" in suggester.sent[0][0]["text"]
    assert result["agent"]["suggest_model"] == "big-model"
    assert len(result["suggestions"]) == 1


FIX_2 = FIX.replace("timeout=1", "timeout=0.5")
FIX_3 = FIX.replace("timeout=1", "timeout=0.25")


def fake_verify(measured: list[float | None], seen: list[str]):
    """Stands in for verify.verify: records the diff and a measured gain on the suggestion."""

    def run(run_dir, patch, experiments, minutes):
        seen.append(patch.read_text())
        result = suggest.load_result(run_dir)
        entry = next(s for s in result["suggestions"] if run_dir / s["diff_file"] == patch)
        gain = measured.pop(0)
        status = "measured" if gain is not None else "does not build"
        entry["verified"] = {
            "status": status, "measured": gain, "predicted": entry["points"],
            "run_dir": str(run_dir / "nowhere"), "reason": "build failed",
        }  # fmt: skip
        suggest.write_result(run_dir, result)
        return entry["verified"]

    return run


def test_a_suggestion_that_measures_short_is_revised_and_verified_again(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS[:2]))
    seen: list[str] = []
    monkeypatch.setattr(verify, "verify", fake_verify([10.0, 71.4], seen))
    script = ScriptedLLM(
        [plan_reply(), propose("dep-down (redis)"), propose("dep-down (redis)", diff=FIX_2)]
    )

    code = start(script, FakeAttempts([None]), command="run", verify=True)

    run = run_dir(tmp_path)
    [suggestion] = suggest.load_result(run)["suggestions"]
    assert code == 0
    assert seen == [FIX, FIX_2]
    assert (run / "suggestions" / "1.diff").read_text() == FIX_2
    assert suggestion["verified"]["measured"] == 71.4
    assert [r["verified"]["measured"] for r in suggestion["revisions"]] == [10.0]
    refine_prompt = script.sent[2][0]["text"]
    assert "measured +10" in refine_prompt and "timeout=1" in refine_prompt
    assert "1 revision" in (run / engine.REPORT_FILE).read_text()
    assert suggest.load_result(run)["agent"]["tokens"] == 3 * 110  # the refine call counts too


def test_refining_stops_after_the_revision_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS[:2]))
    seen: list[str] = []
    monkeypatch.setattr(verify, "verify", fake_verify([None, 5.0, 5.0], seen))
    script = ScriptedLLM(
        [
            plan_reply(),
            propose("dep-down (redis)"),
            propose("dep-down (redis)", diff=FIX_2),
            propose("dep-down (redis)", diff=FIX_3),
        ]
    )

    start(script, FakeAttempts([None]), command="run", verify=True)

    [suggestion] = suggest.load_result(run_dir(tmp_path))["suggestions"]
    assert seen == [FIX, FIX_2, FIX_3]
    assert len(suggestion["revisions"]) == suggest.MAX_REVISIONS
    assert "did not build" in script.sent[2][0]["text"]


def test_the_same_diff_again_is_no_revision(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute(TWO_FINDINGS[:2]))
    seen: list[str] = []
    monkeypatch.setattr(verify, "verify", fake_verify([10.0], seen))
    script = ScriptedLLM([plan_reply(), propose("dep-down (redis)"), propose("dep-down (redis)")])

    start(script, FakeAttempts([None]), command="run", verify=True)

    [suggestion] = suggest.load_result(run_dir(tmp_path))["suggestions"]
    assert seen == [FIX] and "revisions" not in suggestion
