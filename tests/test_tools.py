"""The model's tools: confinement to the workspace, validation and output caps."""

from pathlib import Path

import pytest

from chaos_score import sandbox, tools
from chaos_score.plan import PlanError
from chaos_score.tools import ToolContext

PLAN_YAML = """
repo: notes
app: web
port: 8000
experiments: [crash-restart]
"""


@pytest.fixture
def ctx(tmp_path: Path) -> ToolContext:
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "app.py").write_text("import os\nURL = os.environ['REDIS_URL']\n")
    (workspace / "docker-compose.yml").write_text("services:\n  web: {}\n")
    (workspace / "node_modules").mkdir()
    (workspace / "node_modules" / "junk.js").write_text("REDIS_URL")
    (tmp_path / "secret.txt").write_text("REDIS_URL=outside")
    return ToolContext(workspace=workspace, check_plan=lambda plan: [])


def call(ctx, name, args, allowed=tools.RUN_TOOLS):
    return tools.call(ctx, allowed, name, args)


def test_read_file_numbers_lines_and_counts_reads(ctx):
    output, ok = call(ctx, "read_file", {"path": "src/app.py"})

    assert ok
    assert output == "1: import os\n2: URL = os.environ['REDIS_URL']"
    assert ctx.reads["src/app.py"] == 1


def test_read_file_caps_the_line_count(ctx):
    (ctx.workspace / "big.txt").write_text("\n".join(f"line {i}" for i in range(1000)))

    output, _ = call(ctx, "read_file", {"path": "big.txt", "start": 10})

    assert output.splitlines()[0] == "10: line 9"
    assert len(output.splitlines()) == tools.MAX_LINES + 1
    assert output.endswith("(1000 lines in total)")


@pytest.mark.parametrize("path", ["../secret.txt", "/etc/passwd", "src/../../secret.txt"])
def test_paths_outside_the_workspace_are_refused(ctx, path):
    output, ok = call(ctx, "read_file", {"path": path})

    assert not ok
    assert "outside the repo" in output


def test_symlinks_out_of_the_workspace_are_refused_and_skipped_by_grep(ctx):
    (ctx.workspace / "link.txt").symlink_to(ctx.workspace.parent / "secret.txt")

    output, ok = call(ctx, "read_file", {"path": "link.txt"})
    found, _ = call(ctx, "grep", {"pattern": "REDIS_URL"})

    assert not ok and "outside the repo" in output
    assert "outside" not in found
    assert found == "src/app.py:2: URL = os.environ['REDIS_URL']"


def test_list_files_skips_ignored_directories(ctx):
    output, _ = call(ctx, "list_files", {})

    assert output.splitlines() == ["docker-compose.yml", "src/", "src/app.py"]


def test_invalid_arguments_and_unknown_tools_are_errors_for_the_model(ctx):
    assert call(ctx, "read_file", {"file": "x"})[0].startswith("error: invalid arguments")
    assert call(ctx, "shell", {"cmd": "ls"})[0].startswith("error: unknown tool 'shell'")
    output, ok = call(ctx, "write_override", {"content": "x"}, allowed=tools.UNDERSTAND_TOOLS)
    assert not ok and "unknown tool" in output


def test_submit_plan_validates_and_keeps_the_plan(ctx):
    bad, ok = call(ctx, "submit_plan", {"plan_yaml": "repo: notes\nexperiments: []"})
    assert not ok and "invalid plan" in bad

    output, ok = call(ctx, "submit_plan", {"plan_yaml": PLAN_YAML})
    assert ok and output == "plan accepted"
    assert ctx.plan.app == "web"


def test_submit_plan_reports_compose_problems_and_warnings(ctx):
    def check(plan):
        if plan.port != 8000:
            raise PlanError("app service 'web' does not listen there")
        return ["env var REDIS_URL is not set on service 'web'"]

    ctx.check_plan = check

    output, ok = call(ctx, "submit_plan", {"plan_yaml": PLAN_YAML})
    assert ok and "warning: env var REDIS_URL" in output
    output, ok = call(ctx, "submit_plan", {"plan_yaml": PLAN_YAML.replace("8000", "9000")})
    assert not ok and "does not listen" in output


def test_write_override_writes_only_valid_compose_yaml_to_the_fix_file(ctx):
    assert not call(ctx, "write_override", {"content": "- a list"})[1]

    _, ok = call(ctx, "write_override", {"content": "services:\n  web: {command: run}\n"})

    assert ok
    assert (ctx.workspace / sandbox.FIX_FILE).read_text().startswith("services:")


def test_run_tools_need_a_failed_attempt(ctx):
    assert call(ctx, "logs", {"service": "web"})[0].startswith("error: there is no failed")
    assert call(ctx, "http_probe", {"path": "/health"})[0].startswith("error: the stack isn't")


def test_compose_up_asks_for_the_next_attempt(ctx):
    call(ctx, "compose_up", {})

    assert ctx.next_attempt is True


def test_output_is_capped(ctx):
    (ctx.workspace / "wide.txt").write_text("x" * 50_000)

    output, _ = call(ctx, "read_file", {"path": "wide.txt"})

    assert len(output) < tools.MAX_OUTPUT + 100


def test_tool_schemas_are_plain_objects():
    for spec in tools.specs(tools.RUN_TOOLS):
        assert spec.parameters["type"] == "object"
        assert "$defs" not in spec.parameters


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        ("services:\n  web: {network_mode: host}\n", "network_mode not allowed"),
        ("services:\n  web: {privileged: true}\n", "privileged not allowed"),
        ("services:\n  web: {ports: ['8000:8000']}\n", "ports not allowed"),
        ("services:\n  web: {volumes: ['/home:/host']}\n", "outside the repo"),
        ("services:\n  web: {volumes: ['../..:/up']}\n", "outside the repo"),
        ("services:\n  web: {volumes: ['~/.ssh:/k']}\n", "outside the repo"),
        (
            "services:\n  web:\n    volumes: [{type: bind, source: /etc, target: /e}]\n",
            "outside the repo",
        ),
        ("services:\n  web: {env_file: /etc/shadow}\n", "outside the repo"),
        ("services:\n  web: {volumes: ['${HOME}:/h']}\n", "variables are not allowed"),
        ("services:\n  web: {build: /}\n", "outside the repo"),
        ("services: {}\nnetworks: {x: {external: true}}\n", "only `services` and `volumes`"),
        ("services: {}\nvolumes: {d: {driver_opts: {device: /}}}\n", "plain named volumes"),
    ],
)
def test_fix_files_that_could_leave_the_sandbox_are_refused(ctx, content, reason):
    output, ok = call(ctx, "write_override", {"content": content})

    assert not ok
    assert reason in output
    assert not (ctx.workspace / sandbox.FIX_FILE).exists()


def test_fix_files_may_use_named_volumes_and_paths_inside_the_repo(ctx):
    content = (
        "services:\n  web:\n    build: .\n    env_file: [src/.env]\n"
        "    volumes: [data:/data, ./src:/src]\n  db: {image: postgres:16}\nvolumes: {data: {}}\n"
    )

    output, ok = call(ctx, "write_override", {"content": content})

    assert ok, output
