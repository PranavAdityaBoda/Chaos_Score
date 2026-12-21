"""Points at stake, grounding checks, effort and ranking. No model, no Docker."""

import shutil
from pathlib import Path

import pytest

from chaos_score import suggest, tools
from chaos_score.scoring import Check, Outcome, points_at_stake, score

FIXTURE = Path(__file__).parent / "fixtures" / "resilient"

GOOD_DIFF = """\
--- a/app.py
+++ b/app.py
@@ -18,3 +18,3 @@
 def health():
-    db.ping()
+    db.ping(timeout=1)
     return {"status": "ok"}
"""

CHECKS = [
    Check("crash-restart", "recovers", "recovery", Outcome.PASS, "8 s"),
    Check("dep-down (redis)", "bounded", "dependencies", Outcome.FAIL, "hung 30 s"),
    Check("dep-latency (redis)", "health", "dependencies", Outcome.PARTIAL, "3 s"),
    Check("bad-input", "no 5xx", "input", Outcome.FAIL, "4 of 19 cases"),
    Check("load-spike", "errors", "load", Outcome.NOT_TESTED, "skipped"),
]


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    shutil.copytree(FIXTURE, tmp_path / "workspace")
    return tmp_path / "workspace"


def propose(**overrides) -> tools.ProposeSuggestion:
    args = {
        "targets": ["dep-down (redis)"],
        "file": "app.py",
        "line": 19,
        "title": "longer socket timeout",
        "diff": GOOD_DIFF,
    }
    return tools.ProposeSuggestion(**(args | overrides))


def ground(workspace: Path, args: tools.ProposeSuggestion) -> dict:
    labels = ["dep-down (redis)", "dep-latency (redis)", "bad-input"]
    return suggest.ground(workspace, CHECKS, labels, "dep-down (redis)", args)


def test_points_at_stake_is_the_exact_score_rise_if_those_experiments_passed():
    before = score(CHECKS).exact  # (25 + 25 * 0.25 + 0) / 65 * 100

    stake = points_at_stake(CHECKS, {"dep-down (redis)"})

    after = (25 + 25 * 0.75 + 0) / 65 * 100
    assert stake == round(after - before, 1)
    assert points_at_stake(CHECKS, {"crash-restart"}) == 0.0
    assert points_at_stake(CHECKS, {"load-spike"}) == 0.0  # not tested stays out of the score


def test_findings_are_failed_or_partial_experiments_by_points_at_stake():
    result = {
        "experiments": [
            {"experiment": "a", "outcome": "pass", "points_at_stake": 0},
            {"experiment": "b", "outcome": "partial", "points_at_stake": 4.0},
            {"experiment": "c", "outcome": "fail", "points_at_stake": 9.5},
            {"experiment": "d", "outcome": "not tested", "points_at_stake": 0},
        ]
    }

    assert [f["experiment"] for f in suggest.findings(result)] == ["c", "b"]


def test_a_grounded_suggestion_gets_effort_and_points(workspace):
    record = ground(workspace, propose())

    assert record["effort"] == "S"
    assert record["points"] == points_at_stake(CHECKS, {"dep-down (redis)"})
    assert (workspace / "app.py").read_text() == (FIXTURE / "app.py").read_text()  # only checked


@pytest.mark.parametrize(
    ("overrides", "problem"),
    [
        ({"targets": ["bad-input"]}, "must include the current finding"),
        ({"targets": ["dep-down (redis)", "nope"]}, "unknown targets"),
        ({"file": "missing.py"}, "not a file in the repo"),
        ({"file": "../etc/passwd"}, "not a file in the repo"),
        ({"line": 99}, "outside app.py"),
        ({"diff": "just words"}, "names no files"),
        ({"diff": GOOD_DIFF.replace("app.py", "../outside.py")}, "outside the repo"),
        ({"diff": GOOD_DIFF.replace("app.py", "docker-compose.fix.yml")}, "generates"),
        ({"file": "Dockerfile", "line": 1}, "doesn't change the cited file"),
        ({"diff": GOOD_DIFF.replace(" def health", " def wealth")}, "apply"),
        (
            {"diff": GOOD_DIFF.replace("a/app.py", "app.py").replace("b/app.py", "app.py")},
            "a/ and b/",
        ),
        (
            {"diff": "diff --git a/app.py b/x\nrename from app.py\nrename to x\n" + GOOD_DIFF},
            "rename",
        ),
        ({"diff": "new file mode 120000\n" + GOOD_DIFF}, "only edit text files"),
        ({"diff": GOOD_DIFF + "GIT binary patch\nliteral 0\n"}, "only edit text files"),
    ],
)
def test_proposals_failing_a_grounding_check_are_refused(workspace, overrides, problem):
    with pytest.raises(suggest.GroundingError, match=problem):
        ground(workspace, propose(**overrides))


def test_wrong_hunk_line_counts_from_a_model_still_apply(workspace):
    assert (
        suggest.apply_problem(
            workspace, GOOD_DIFF.replace("@@ -18,3 +18,3 @@", "@@ -18,9 +18,2 @@")
        )
        is None
    )


def test_git_apply_ignores_a_repository_the_workspace_sits_in(tmp_path, workspace):
    (tmp_path / ".git").mkdir()  # a broken repo above the workspace must not be used

    assert suggest.apply_problem(workspace, GOOD_DIFF) is None


def _diff(files: int, lines: int) -> str:
    out = []
    for n in range(files):
        out += [f"--- a/f{n}.py", f"+++ b/f{n}.py", "@@ -1 +1 @@"]
        out += ["+x"] * (lines // files)
    return "\n".join(out)


@pytest.mark.parametrize(
    ("files", "lines", "expected"),
    [(1, 19, "S"), (1, 20, "M"), (3, 80, "M"), (4, 8, "L"), (2, 82, "L")],
)
def test_effort_from_files_and_changed_lines(files, lines, expected):
    assert suggest.effort(_diff(files, lines)) == expected


def test_rank_is_points_per_effort_and_numbers_the_diff_files():
    ranked = suggest.rank(
        [
            {"title": "big", "points": 12.0, "effort": "L"},  # 4 per effort
            {"title": "small", "points": 5.0, "effort": "S"},  # 5
            {"title": "medium", "points": 9.0, "effort": "M"},  # 4.5
        ]
    )

    assert [(s["rank"], s["title"], s["diff_file"]) for s in ranked] == [
        (1, "small", "suggestions/1.diff"),
        (2, "medium", "suggestions/2.diff"),
        (3, "big", "suggestions/3.diff"),
    ]
