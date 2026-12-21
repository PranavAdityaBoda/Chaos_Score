import hashlib
import os
from datetime import datetime
from pathlib import Path

import pytest
import yaml

from chaos_score import workspace
from chaos_score.plan import parse_plan


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    monkeypatch.setenv("CHAOS_SCORE_HOME", str(home))
    return home


def make_repo(root: Path) -> Path:
    repo = root / "My Repo"
    (repo / "app").mkdir(parents=True)
    (repo / "app" / "main.py").write_text("print('hi')\n")
    (repo / ".git").mkdir()
    (repo / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (repo / "node_modules" / "left-pad").mkdir(parents=True)
    (repo / "node_modules" / "left-pad" / "index.js").write_text("module.exports = 1\n")
    os.symlink("/etc/hostname", repo / "outside-link")
    return repo


def tree_digest(root: Path) -> dict[str, str]:
    digest = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            digest[str(path.relative_to(root))] = "link:" + os.readlink(path)
        elif path.is_file():
            digest[str(path.relative_to(root))] = hashlib.sha256(path.read_bytes()).hexdigest()
    return digest


def test_run_dir_name_is_slug_and_timestamp(isolated_home: Path):
    run_dir = workspace.new_run_dir("My Repo!", now=datetime(2026, 12, 13, 14, 12, 5))

    assert run_dir == isolated_home / "runs" / "my-repo-20261213-141205"
    assert run_dir.is_dir()


def test_run_dir_names_never_collide():
    now = datetime(2026, 12, 13, 14, 12, 5)

    first = workspace.new_run_dir("repo", now=now)
    second = workspace.new_run_dir("repo", now=now)

    assert first != second


def test_copy_skips_ignored_dirs_and_keeps_symlinks_as_links(tmp_path: Path):
    repo = make_repo(tmp_path)
    run_dir = workspace.new_run_dir("repo")

    copy = workspace.copy_repo(repo, run_dir)

    assert (copy / "app" / "main.py").read_text() == "print('hi')\n"
    assert not (copy / ".git").exists()
    assert not (copy / "node_modules").exists()
    assert (copy / "outside-link").is_symlink()


def test_copy_leaves_the_source_untouched(tmp_path: Path):
    repo = make_repo(tmp_path)
    before = tree_digest(repo)

    workspace.copy_repo(repo, workspace.new_run_dir("repo"))

    assert tree_digest(repo) == before


def test_skeleton_creates_workspace_and_template_plan(tmp_path: Path):
    repo = make_repo(tmp_path)

    run_dir = workspace.create_skeleton(repo)

    assert (run_dir / "workspace" / "app" / "main.py").exists()
    template = yaml.safe_load((run_dir / "chaos-plan.yaml").read_text())
    assert template["repo"] == "my-repo"


def test_skeleton_template_loads_once_filled_in(tmp_path: Path):
    run_dir = workspace.create_skeleton(make_repo(tmp_path))
    template = yaml.safe_load((run_dir / "chaos-plan.yaml").read_text())

    template.update(app="web", port=8000, experiments=["crash-restart"])

    assert parse_plan(template).app == "web"


def test_exec_reuses_a_skeleton_run_dir(tmp_path: Path):
    repo = make_repo(tmp_path)
    run_dir = workspace.create_skeleton(repo)

    resolved = workspace.resolve_run_dir(repo, run_dir / "chaos-plan.yaml", "my-repo")

    assert resolved == run_dir


def test_exec_with_a_plan_elsewhere_creates_a_run_dir_and_copies_the_plan(tmp_path: Path):
    repo = make_repo(tmp_path)
    plan_path = tmp_path / "plan.yaml"
    plan_path.write_text("repo: x\n")

    run_dir = workspace.resolve_run_dir(repo, plan_path, "my-repo")

    assert (run_dir / "workspace" / "app" / "main.py").exists()
    assert (run_dir / "chaos-plan.yaml").read_text() == "repo: x\n"
