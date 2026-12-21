from datetime import datetime
from pathlib import Path

from chaos_score import report
from chaos_score.scoring import Check, Outcome

STARTED = datetime(2026, 12, 13, 14, 12, 0)
FINISHED = datetime(2026, 12, 13, 14, 15, 30)
RUN_DIR = Path("/runs/notes-20261213-141200")

CHECKS = [
    Check(report.STARTUP_LABEL, "starts with no manual steps", "startup", Outcome.PASS, "ok"),
    Check("crash-restart", "recovery time", "recovery", Outcome.PASS, "healthy 3.1 s after"),
    Check("crash-restart", "data survives the crash", "data", Outcome.FAIL, "1 of 1 writes lost"),
    Check(
        "dep-down (redis)",
        "answers during the outage",
        "dependencies",
        Outcome.FAIL,
        "4 of 10 requests got no response within 20 s",
        "pass <= 5 s, partial <= 15 s",
        ["GET /notes: no response after 20.0 s (ReadTimeout)"],
    ),
    Check("dep-down (redis)", "recovers afterwards", "dependencies", Outcome.PASS, "2.0 s"),
]


def result(**overrides):
    args = {
        "repo": "notes",
        "run_dir": RUN_DIR,
        "started": STARTED,
        "finished": FINISHED,
        "planned": 2,
        "checks": CHECKS,
        **overrides,
    }
    return report.build_result(**args)


def test_result_groups_checks_by_experiment_with_worst_outcome():
    data = result()

    assert [(e["experiment"], e["outcome"]) for e in data["experiments"]] == [
        ("crash-restart", Outcome.FAIL),
        ("dep-down (redis)", Outcome.FAIL),
    ]
    assert data["experiments_ran"] == 2
    assert data["score"] == 68  # 25 + 12.5 + 0 + 10 = 47.5 of 70
    assert data["coverage"] == 70


def test_summary_has_the_readme_shape():
    text = report.summary(result(), RUN_DIR / "chaos-report.md")

    assert text.splitlines()[0] == "Resilience 68/100  (coverage 70%, 2 of 2 experiments ran)"
    assert "Dependency failures  12/25   dep-down (redis): 4 of 10 requests" in text
    assert "Input handling          -    not tested" in text
    assert text.endswith(f"Report: {RUN_DIR / 'chaos-report.md'}")


def test_markdown_lists_categories_evidence_and_timeline():
    trace = [{"t": "2026-12-13T14:12:05.120", "event": "inject", "dependency": "redis"}]

    text = report.render_markdown(result(), trace)

    assert "| Dependency failures | 12.5/25 | dep-down (redis): 4 of 10" in text
    assert "- `GET /notes: no response after 20.0 s (ReadTimeout)`" in text
    assert "14:12:05  inject     dependency=redis" in text


def test_timeline_masks_secrets_in_trace_details():
    trace = [{"t": "2026-12-13T14:12:05.120", "event": "tool", "args": "api_key=abc123SECRET"}]

    assert "abc123SECRET" not in report.render_markdown(result(), trace)


def test_could_not_run_has_reason_logs_and_no_score():
    data = result(checks=[], status=report.COULD_NOT_RUN, reason="build failed", logs="boom\n")

    text = report.render_markdown(data, [])

    assert data["score"] is None
    assert "## Could not run" in text
    assert "boom" in text
    assert report.summary(data, Path("r.md")).startswith("Could not run: build failed")


def test_flaky_experiments_are_marked_everywhere():
    flaky = Check("dep-reset (redis)", "recovers", "recovery", Outcome.PASS, "2 s", flaky=True)
    data = result(checks=[*CHECKS, flaky])

    assert [e["flaky"] for e in data["experiments"]] == [False, False, True]
    assert "Flaky (runs disagreed, a third run decided): dep-reset (redis)" in report.summary(
        data, Path("r.md")
    )
    assert "### dep-reset (redis): pass (flaky" in report.render_markdown(data, [])


def test_credentials_in_evidence_and_logs_are_masked_before_writing(tmp_path):
    from datetime import datetime

    from chaos_score.report import build_result
    from chaos_score.scoring import Check, Outcome

    line = "log: HTTP Request: GET https://api.nasa.gov/planetary/apod?api_key=abc123SECRET&date=x"
    check = Check("crash-restart", "recovery time", "recovery", Outcome.FAIL, "m", "t", [line])
    now = datetime(2026, 12, 17)

    result = build_result(
        repo="r", run_dir=tmp_path, started=now, finished=now, planned=1, checks=[check],
        logs="Authorization: Bearer eyJhbGciOi.x.y\nGROQ_API_KEY=gsk_live_123",
    )  # fmt: skip

    text = str(result)
    assert "abc123SECRET" not in text and "eyJhbGciOi" not in text and "gsk_live_123" not in text
    assert "api_key=[redacted]&date=x" in result["experiments"][0]["checks"][0]["evidence"][0]


def test_redact_keeps_evidence_for_routes_named_like_secrets():
    line = "POST /api/v1/login/access-token: no response after 20.0 s"
    assert report.redact(line) == line
    assert report.redact("X-Api-Key: abc123") == "X-Api-Key: [redacted]"
    assert report.redact("token: abc123") == "token: [redacted]"
