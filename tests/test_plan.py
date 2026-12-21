from pathlib import Path

import pytest

from chaos_score.plan import PlanError, load_plan, parse_plan

VALID = {
    "repo": "notes",
    "compose": "docker-compose.yml",
    "app": "web",
    "port": 8000,
    "health": "/health",
    "probes": {
        "read": ["/notes"],
        "write": [{"path": "/notes", "json": {"text": "{marker}"}, "check": "/notes"}],
    },
    "dependencies": [
        {"name": "redis", "kind": "redis", "env": "REDIS_URL", "service": "redis", "port": 6379},
        {"name": "nasa-api", "kind": "http", "env": "NASA_BASE_URL"},
    ],
    "experiments": [
        "crash-restart",
        {"dep-down": {"dependency": "redis", "seconds": 10}},
        {"dep-latency": {"dependency": "nasa-api", "ms": 3000}},
    ],
}


def test_valid_plan_parses_into_typed_experiments():
    plan = parse_plan(VALID)

    assert plan.app == "web"
    assert [e.name for e in plan.experiments] == ["crash-restart", "dep-down", "dep-latency"]
    assert plan.experiments[1].params.seconds == 10
    assert plan.experiments[2].params.seconds == 30  # default


def test_unknown_experiment_is_rejected():
    data = {**VALID, "experiments": ["teleport"]}

    with pytest.raises(PlanError, match="teleport"):
        parse_plan(data)


def test_milestone_3_experiments_parse_with_defaults():
    data = {
        **VALID,
        "experiments": [
            {"dep-reset": {"dependency": "redis"}},
            "cpu-throttle",
            "mem-pressure",
            {"disk-full": {"service": "redis", "path": "/data"}},
            "bad-input",
            "load-spike",
            {"missing-config": {"env": ["REDIS_URL"]}},
        ],
    }

    params = [e.params for e in parse_plan(data).experiments]

    assert params[0].seconds == 10
    assert params[1].cpus == 0.25
    assert params[2].factor == 1.2
    assert params[3].mb == 128
    assert params[4].openapi is None
    assert (params[5].users, params[5].seconds) == (200, 60)
    assert params[6].env == ["REDIS_URL"]


def test_missing_config_needs_at_least_one_variable():
    data = {**VALID, "experiments": [{"missing-config": {"env": []}}]}

    with pytest.raises(PlanError, match="env"):
        parse_plan(data)


def test_disk_full_on_the_app_service_is_refused():
    data = {**VALID, "experiments": [{"disk-full": {"service": "web", "path": "/data"}}]}

    with pytest.raises(PlanError, match="app service"):
        parse_plan(data)


def test_missing_port_names_the_field():
    data = {k: v for k, v in VALID.items() if k != "port"}

    with pytest.raises(PlanError, match="port"):
        parse_plan(data)


def test_non_http_dependency_needs_service_and_port():
    data = {**VALID, "dependencies": [{"name": "db", "kind": "postgres", "env": "DATABASE_URL"}]}

    with pytest.raises(PlanError, match="service"):
        parse_plan(data)


def test_experiment_must_reference_a_known_dependency():
    data = {**VALID, "experiments": [{"dep-down": {"dependency": "kafka"}}]}

    with pytest.raises(PlanError, match="kafka"):
        parse_plan(data)


def test_unknown_experiment_parameter_is_rejected():
    data = {**VALID, "experiments": [{"dep-down": {"dependency": "redis", "secs": 5}}]}

    with pytest.raises(PlanError, match="secs"):
        parse_plan(data)


def test_load_plan_reports_yaml_errors(tmp_path: Path):
    path = tmp_path / "chaos-plan.yaml"
    path.write_text("repo: [unclosed\n")

    with pytest.raises(PlanError, match="YAML"):
        load_plan(path)


def test_load_plan_rejects_non_mapping(tmp_path: Path):
    path = tmp_path / "chaos-plan.yaml"
    path.write_text("- just a list\n")

    with pytest.raises(PlanError, match="mapping"):
        load_plan(path)


def test_a_read_probe_can_be_a_form_post():
    raw = {**VALID, "probes": {"read": ["/", {"path": "/", "form": {"vote": "a"}}]}}

    plan = parse_plan(raw)

    assert plan.read_paths == ["/", "POST /"]
    assert plan.body_reads[0].payload("m") == {"form": {"vote": "a"}}


def test_a_probe_with_both_json_and_form_is_rejected():
    raw = {**VALID, "probes": {"read": [{"path": "/", "json": {"a": 1}, "form": {"b": "2"}}]}}

    with pytest.raises(PlanError, match="not both"):
        parse_plan(raw)


def test_disk_full_on_a_dependency_that_dep_restart_restarts_is_refused():
    raw = {
        **VALID,
        "experiments": [
            {"dep-restart": {"dependency": "redis"}},
            {"disk-full": {"service": "redis", "path": "/data"}},
        ],
    }

    with pytest.raises(PlanError, match="wipes its data"):
        parse_plan(raw)
