"""Run directories and the scratch copy of the repo. The original repo is only ever read."""

import os
import re
import shutil
from datetime import datetime
from pathlib import Path

IGNORED = (".git", ".venv", "node_modules", "__pycache__")
PLAN_FILE = "chaos-plan.yaml"
WORKSPACE = "workspace"

SKELETON = """\
# chaos-score plan. Fill in the empty fields; chaos-score's docs/plan-file.md has the format.
repo: {repo}
compose: docker-compose.yml   # or a Dockerfile
app:                          # the compose service to test
port:                         # the app's container port
health: /health               # or any cheap GET route
probes:
  read: []                    # GET routes that should keep working
  write: []                   # writes that must survive a crash, see docs/plan-file.md
dependencies: []              # each: {{name, kind, env}}; non-http kinds also {{service, port}}
experiments: []               # e.g. [crash-restart, {{dep-down: {{dependency: redis}}}}]
"""


def home() -> Path:
    return Path(os.environ.get("CHAOS_SCORE_HOME") or Path.home() / ".cache" / "chaos-score")


def slug(name: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "repo"


def new_run_dir(name: str, now: datetime | None = None) -> Path:
    stamp = (now or datetime.now()).strftime("%Y%m%d-%H%M%S")
    base = home() / "runs" / f"{slug(name)}-{stamp}"
    run_dir, n = base, 1
    while True:
        try:
            run_dir.mkdir(parents=True)
            return run_dir
        except FileExistsError:
            n += 1
            run_dir = base.with_name(f"{base.name}-{n}")


def copy_repo(repo: Path, run_dir: Path) -> Path:
    """Copy the repo into the run dir. Symlinks are copied as links, never followed."""
    target = run_dir / WORKSPACE
    shutil.copytree(repo, target, symlinks=True, ignore=shutil.ignore_patterns(*IGNORED))
    return target


def create_skeleton(repo: Path) -> Path:
    run_dir = new_run_dir(repo.name)
    copy_repo(repo, run_dir)
    (run_dir / PLAN_FILE).write_text(SKELETON.format(repo=slug(repo.name)))
    return run_dir


def resolve_run_dir(repo: Path, plan_path: Path, name: str) -> Path:
    """Reuse the run dir a plan sits in (the `plan --skeleton` layout), or make a new one."""
    if (plan_path.parent / WORKSPACE).is_dir():
        return plan_path.parent
    run_dir = new_run_dir(name)
    copy_repo(repo, run_dir)
    shutil.copyfile(plan_path, run_dir / PLAN_FILE)
    return run_dir
