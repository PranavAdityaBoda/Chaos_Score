import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from chaos_score import __version__, agent, engine, otlp
from chaos_score.cli import main


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAOS_SCORE_HOME", str(tmp_path / "home"))


def test_version(capsys: pytest.CaptureFixture[str]):
    with pytest.raises(SystemExit) as exit_info:
        main(["--version"])

    assert exit_info.value.code == 0
    assert __version__ in capsys.readouterr().out


def test_plan_skeleton_prints_the_run_dir(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "docker-compose.yml").write_text("services: {}\n")

    code = main(["plan", str(repo), "--skeleton"])

    run_dir = Path(capsys.readouterr().out.strip())
    assert code == 0
    assert (run_dir / "chaos-plan.yaml").is_file()
    assert (run_dir / "workspace" / "docker-compose.yml").is_file()


def test_plan_without_any_api_key_is_a_usage_error_naming_the_keys(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    for name in ("ANTHROPIC_API_KEY", "GEMINI_API_KEY", "GROQ_API_KEY", "CHAOS_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here

    code = main(["plan", str(tmp_path)])

    assert code == 2
    assert "GEMINI_API_KEY" in capsys.readouterr().err


def test_plan_skeleton_on_a_missing_path_is_a_usage_error(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
):
    code = main(["plan", str(tmp_path / "nope"), "--skeleton"])

    assert code == 2
    assert "not a directory" in capsys.readouterr().err


def test_exec_with_an_invalid_plan_exits_2_before_touching_docker(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
):
    plan = tmp_path / "chaos-plan.yaml"
    plan.write_text("repo: x\napp: web\nexperiments: [crash-restart]\n")  # no port
    monkeypatch.setattr(
        "chaos_score.sandbox.check_compose_version",
        lambda _: pytest.fail("Docker was touched"),
    )

    code = main(["exec", str(tmp_path), "--plan", str(plan)])

    assert code == 2
    assert "port" in capsys.readouterr().err


def test_run_passes_verify_and_the_suggest_model_to_the_agent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    seen = {}
    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.setattr(agent, "start", lambda *args, **kwargs: seen.update(kwargs) or 0)

    code = main(["run", str(tmp_path), "--provider", "groq", "--verify", "--suggest-model", "x"])

    assert code == 0
    assert seen["verify"] is True
    assert (seen["suggest_llm"].provider, seen["suggest_llm"].model) == ("groq", "x")


def fake_exec(score):
    """engine.execute standing in for a run that completed with this score."""

    def execute(path, plan, timeout_minutes):
        result = {"status": "completed", "score": score, "repo": "r"}
        return SimpleNamespace(result=result, report_path=Path("report.md"), exit_code=0)

    return execute


@pytest.mark.parametrize(("score", "code"), [(85, 0), (79, 3), (None, 3)])
def test_exec_fail_under_exits_3_below_the_threshold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys, score, code
):
    monkeypatch.setattr(engine, "execute", fake_exec(score))

    exit_code = main(["exec", str(tmp_path), "--plan", "p.yaml", "--fail-under", "80", "--json"])

    assert exit_code == code
    assert json.loads(capsys.readouterr().out)["score"] == score


def test_export_trace_sends_one_span_per_event_under_a_run_span(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    run = tmp_path / "notes-20261219-100000"
    run.mkdir()
    (run / "trace.jsonl").write_text(
        '{"t": "2026-12-19T10:00:00.000", "event": "up", "project": "p"}\n'
        '{"t": "2026-12-19T10:00:02.500", "event": "tool", "name": "read_file", "ok": true}\n'
    )
    sent = {}

    def post(url, json, headers, timeout):
        sent.update(url=url, body=json)
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)

    assert main(["export-trace", str(run), "--endpoint", "http://collector:4318/"]) == 0

    assert sent["url"] == "http://collector:4318/v1/traces"
    root, up, tool = sent["body"]["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert root["name"] == "chaos-score notes-20261219-100000" and "parentSpanId" not in root
    assert up["parentSpanId"] == tool["parentSpanId"] == root["spanId"]
    assert tool["name"] == "tool read_file"
    assert int(up["endTimeUnixNano"]) - int(up["startTimeUnixNano"]) == 2_500_000_000
    assert {"key": "chaos.ok", "value": {"stringValue": "true"}} in tool["attributes"]
    assert sent["body"] == otlp.payload(run)  # same ids every time


def test_export_trace_without_a_collector_exits_1(tmp_path: Path, capsys):
    run = tmp_path / "r"
    run.mkdir()
    (run / "trace.jsonl").write_text('{"t": "2026-12-19T10:00:00.000", "event": "up"}\n')

    assert main(["export-trace", str(run), "--endpoint", "http://127.0.0.1:9"]) == 1
    assert "cannot send the trace" in capsys.readouterr().err


def test_export_trace_redacts_secrets_and_sends_otel_headers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    run = tmp_path / "r"
    run.mkdir()
    (run / "trace.jsonl").write_text(
        '{"t": "2026-12-19T10:00:00.000", "event": "tool", "result": "OPENAI_API_KEY=sk-live-1"}\n'
    )
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Basic abc, x-team = t1")
    sent = {}

    def post(url, json, headers, timeout):
        sent.update(body=json, headers=headers)
        return httpx.Response(200, request=httpx.Request("POST", url))

    monkeypatch.setattr(httpx, "post", post)

    assert main(["export-trace", str(run)]) == 0
    assert "sk-live-1" not in str(sent["body"])
    assert sent["headers"] == {"Authorization": "Basic abc", "x-team": "t1"}
