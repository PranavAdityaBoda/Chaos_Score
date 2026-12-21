"""verify: patch a copy, rerun the targets, combine the scores. Docker is faked here."""

import json
import shutil
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from chaos_score import engine, report, suggest, verify
from chaos_score.plan import PlanError
from chaos_score.scoring import Check, Outcome

FIXTURE = Path(__file__).parent / "fixtures" / "resilient"
FIX = """\
--- a/app.py
+++ b/app.py
@@ -18,3 +18,3 @@
 def health():
-    db.ping()
+    db.ping(timeout=1)
     return {"status": "ok"}
"""
STARTUP = Check(report.STARTUP_LABEL, "starts", "startup", Outcome.PASS, "healthy")
BEFORE = [
    STARTUP,
    Check("dep-down (redis)", "bounded", "dependencies", Outcome.FAIL, "hung 30 s"),
    Check("bad-input", "no 5xx", "input", Outcome.FAIL, "4 of 19"),
]


@pytest.fixture
def run(tmp_path: Path) -> Path:
    run = tmp_path / "runs" / "resilient-1"
    shutil.copytree(FIXTURE, run / "workspace")
    shutil.copy(FIXTURE / "chaos-plan.yaml", run / "chaos-plan.yaml")
    now = datetime.now()
    result = report.build_result(
        repo="resilient", run_dir=run, started=now, finished=now, planned=2, checks=BEFORE
    )
    (run / engine.RESULT_FILE).write_text(json.dumps(result))
    suggest.finish(
        run,
        [{"targets": ["bad-input"], "file": "app.py", "line": 19, "title": "t", "diff": FIX,
          "effort": "S", "points": 30.0}],
        [], 0, None,
    )  # fmt: skip
    return run


def fake_execute(rerun: list[Check], status: str = report.COMPLETED, seen: dict | None = None):
    def execute(repo, plan_path, minutes, agent=None):
        if seen is not None:
            seen["plan"] = yaml.safe_load(plan_path.read_text())
            seen["app"] = (plan_path.parent / "workspace" / "app.py").read_text()
        now = datetime.now()
        result = report.build_result(
            repo="resilient", run_dir=plan_path.parent, started=now, finished=now, planned=1,
            checks=[STARTUP, *rerun], status=status, reason="build failed",
        )  # fmt: skip
        return engine.RunOutcome(plan_path.parent, result, plan_path)

    return execute


def test_verify_reruns_only_the_targets_on_a_patched_copy_and_records_the_gain(run, monkeypatch):
    seen = {}
    fixed = Check("bad-input", "no 5xx", "input", Outcome.PASS, "0 of 19")
    monkeypatch.setattr(engine, "execute", fake_execute([fixed], seen=seen))

    record = verify.verify(run, run / "suggestions" / "1.diff")

    assert seen["plan"]["experiments"] == [{"bad-input": {"openapi": "/openapi.json"}}]
    assert "db.ping(timeout=1)" in seen["app"]
    assert "db.ping(timeout=1)" not in (run / "workspace" / "app.py").read_text()
    assert record["status"] == "measured"
    assert record["predicted"] == 30.0
    assert record["measured"] == 30.0  # 10 of 50 -> 25 of 50
    assert record["score_after"] == 50
    result = json.loads((run / engine.RESULT_FILE).read_text())
    assert result["suggestions"][0]["verified"]["measured"] == 30.0
    assert "measured +30" in (run / engine.REPORT_FILE).read_text()
    assert json.loads((run.parent / "resilient-1-verify-1" / "verify.json").read_text()) == record


def test_a_patch_that_does_not_build_is_reported_as_such(run, monkeypatch):
    monkeypatch.setattr(engine, "execute", fake_execute([], status=report.COULD_NOT_RUN))

    record = verify.verify(run, run / "suggestions" / "1.diff")

    assert record["status"] == "does not build"
    assert record["measured"] is None


def test_any_patch_can_name_its_experiments_and_gets_a_computed_prediction(
    run, tmp_path, monkeypatch
):
    patch = tmp_path / "mine.diff"
    patch.write_text(FIX)
    seen = {}
    monkeypatch.setattr(engine, "execute", fake_execute([], seen=seen))

    record = verify.verify(run, patch, ["dep-down (redis)"])

    assert seen["plan"]["experiments"] == [{"dep-down": {"dependency": "redis", "seconds": 20}}]
    assert record["predicted"] == 50.0
    assert record["measured"] == 0.0  # the rerun didn't test it, so its old check stays
    assert record["not_tested"] == ["dep-down (redis)"]


def test_unknown_experiments_and_patches_that_do_not_apply_are_refused(run, tmp_path):
    with pytest.raises(PlanError, match="unknown experiments"):
        verify.verify(run, run / "suggestions" / "1.diff", ["nope"])
    patch = tmp_path / "bad.diff"
    patch.write_text(FIX.replace(" def health", " def wealth"))
    with pytest.raises(PlanError, match="doesn't apply"):
        verify.verify(run, patch)
    assert not (run.parent / "resilient-1-verify-1").exists()
