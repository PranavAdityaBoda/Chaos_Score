"""`verify`: apply a patch to a fresh copy of a run's workspace, rerun only the experiments it
targets, and set the measured score change beside the predicted one. No LLM.
"""

import json
import shutil
from pathlib import Path
from typing import Any

import yaml

from chaos_score import engine, report, suggest
from chaos_score.plan import PlanError, load_plan, parse_experiment
from chaos_score.scoring import Outcome, checks_from_result, gain, points_at_stake, score
from chaos_score.workspace import PLAN_FILE, WORKSPACE

VERIFY_FILE = "verify.json"
DOES_NOT_BUILD = "does not build"
MEASURED = "measured"


def _new_dir(run_dir: Path) -> Path:
    n = 1
    while (run_dir.parent / f"{run_dir.name}-verify-{n}").exists():
        n += 1
    path = run_dir.parent / f"{run_dir.name}-verify-{n}"
    path.mkdir()
    return path


def _subset_plan(plan_path: Path, targets: list[str]) -> str:
    raw = yaml.safe_load(plan_path.read_text())
    raw["experiments"] = [e for e in raw["experiments"] if parse_experiment(e).label in targets]
    return yaml.safe_dump(raw, sort_keys=False)


def verify(
    run_dir: Path,
    patch: Path,
    experiments: list[str] | None = None,
    timeout_minutes: float = 20,
) -> dict[str, Any]:
    """Raises PlanError for a run or patch that can't be verified."""
    run_dir = run_dir.resolve()
    result_path = run_dir / engine.RESULT_FILE
    if not result_path.is_file():
        raise PlanError(f"{run_dir} has no {engine.RESULT_FILE}; run exec or run first")
    result = json.loads(result_path.read_text())
    if result["status"] != report.COMPLETED:
        raise PlanError(f"{run_dir} could not run, so there is no score to compare with")
    try:
        diff = patch.read_text()
    except OSError as exc:
        raise PlanError(f"cannot read patch {patch}: {exc.strerror}") from None

    entry = next(
        (
            s
            for s in result.get("suggestions") or []
            if (run_dir / s["diff_file"]).resolve() == patch.resolve()
        ),
        None,
    )
    labels = [e["experiment"] for e in result["experiments"]]
    targets = experiments or (entry["targets"] if entry else labels)
    unknown = [t for t in targets if t not in labels]
    if unknown:
        raise PlanError(f"unknown experiments {unknown}; this run has {labels}")
    load_plan(run_dir / PLAN_FILE)  # fails early on a broken plan

    new_dir = _new_dir(run_dir)
    workspace = new_dir / WORKSPACE
    shutil.copytree(run_dir / WORKSPACE, workspace, symlinks=True)
    applied = suggest.git_apply(workspace, diff)
    if applied.returncode != 0:
        shutil.rmtree(new_dir)
        raise PlanError(f"the patch doesn't apply to the run's workspace: {applied.stderr.strip()}")
    (new_dir / PLAN_FILE).write_text(_subset_plan(run_dir / PLAN_FILE, targets))

    print(f"Verifying {patch.name}: rerunning {', '.join(targets)} in {new_dir}")
    outcome = engine.execute(workspace, new_dir / PLAN_FILE, timeout_minutes)
    before = checks_from_result(result)
    predicted = entry["points"] if entry else points_at_stake(before, set(targets))
    record: dict[str, Any] = {
        "patch": str(patch),
        "targets": targets,
        "predicted": predicted,
        "run_dir": str(new_dir),
        "score_before": result["score"],
    }
    if outcome.result["status"] != report.COMPLETED:
        record |= {"status": DOES_NOT_BUILD, "reason": outcome.result["reason"], "measured": None}
        print(f"Does not build: {outcome.result['reason']}")
    else:
        rerun = [c for c in checks_from_result(outcome.result) if c.experiment in targets]
        # A target the rerun couldn't test keeps its old checks: dropping them would raise the
        # score through lost coverage, not through the fix.
        tested = {c.experiment for c in rerun if c.outcome is not Outcome.NOT_TESTED}
        kept = [c for c in before if c.experiment not in tested]
        combined = kept + [c for c in rerun if c.experiment in tested]
        after = score(combined)
        measured = round(gain(before, combined), 1)
        record |= {
            "status": MEASURED,
            "measured": measured,
            "score_after": after.score,
            "not_tested": [t for t in targets if t not in tested],
        }
        print(
            f"Predicted gain {predicted:+g}, measured {measured:+g} "
            f"(score {result['score']} -> {after.score})"
        )
        if record["not_tested"]:
            print(f"Not tested in the rerun, so unchanged: {', '.join(record['not_tested'])}")

    (new_dir / VERIFY_FILE).write_text(json.dumps(record, indent=2) + "\n")
    if entry:
        entry["verified"] = record
        suggest.write_result(run_dir, result)
    return record
