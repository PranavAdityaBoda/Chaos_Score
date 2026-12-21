import json
from pathlib import Path

import pytest
import yaml

from chaos_score import sandbox
from chaos_score.plan import PlanError, parse_plan

GOLDEN = Path(__file__).parent / "golden"
WORKSPACE = Path("/runs/notes-20261213-141205/workspace")

# What `docker compose config --format json` returns for tests/fixtures/resilient (trimmed).
BASE_CONFIG = {
    "name": "resilient",
    "services": {
        "web": {
            "build": {"context": "/src/resilient", "dockerfile": "Dockerfile"},
            "environment": {"REDIS_URL": "redis://redis:6379/0"},
            "networks": {"default": None},
            "ports": [{"target": 8000, "published": "8000", "protocol": "tcp"}],
            "depends_on": {"redis": {"condition": "service_started", "required": True}},
        },
        "redis": {"image": "redis:7-alpine", "networks": {"default": None}},
    },
    "networks": {"default": {"name": "resilient_default"}},
}

PLAN = {
    "repo": "notes",
    "app": "web",
    "port": 8000,
    "probes": {"read": ["/notes"]},
    "dependencies": [
        {"name": "redis", "kind": "redis", "env": "REDIS_URL", "service": "redis", "port": 6379}
    ],
    "experiments": [{"dep-down": {"dependency": "redis"}}],
}


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("redis://redis:6379/0", "redis://toxiproxy:20000/0"),
        ("redis://redis/0", "redis://toxiproxy:20000/0"),
        (
            "postgresql://app:s3cret@redis:6379/app?sslmode=disable",
            "postgresql://app:s3cret@toxiproxy:20000/app?sslmode=disable",
        ),
        ("redis:6379", "toxiproxy:20000"),
        ("redis", "toxiproxy:20000"),
        ("redis://cache:6379/0", None),
        ("redis-replica:6379", None),
    ],
)
def test_rewrite_env(value, expected):
    assert sandbox.rewrite_env(value, "redis", "toxiproxy:20000") == expected


def test_override_matches_golden_file():
    plan = parse_plan(PLAN)
    wirings = sandbox.plan_wiring(plan, BASE_CONFIG)

    override = sandbox.build_override(BASE_CONFIG, plan, wirings, WORKSPACE)

    assert sandbox.dump_yaml(override) == (GOLDEN / "override_resilient.yml").read_text()


def test_toxiproxy_config_has_app_gateway_and_dependency_proxies():
    plan = parse_plan(PLAN)
    wirings = sandbox.plan_wiring(plan, BASE_CONFIG)

    config = sandbox.build_toxiproxy_config(plan, wirings)

    assert config == [
        {"name": "app", "listen": "0.0.0.0:18000", "upstream": "web:8000", "enabled": True},
        {"name": "redis", "listen": "0.0.0.0:20000", "upstream": "redis:6379", "enabled": True},
    ]


def test_http_dependency_gets_a_stub_and_a_base_url():
    plan = parse_plan(
        {
            **PLAN,
            "dependencies": [{"name": "nasa-api", "kind": "http", "env": "NASA_BASE_URL"}],
            "experiments": [{"dep-down": {"dependency": "nasa-api"}}],
        }
    )
    wirings = sandbox.plan_wiring(plan, BASE_CONFIG)

    override = sandbox.build_override(BASE_CONFIG, plan, wirings, WORKSPACE)

    assert wirings[0].upstream == "chaos-stub-nasa-api:8080"
    assert override["services"]["web"]["environment"] == {"NASA_BASE_URL": "http://toxiproxy:20000"}
    assert override["services"]["chaos-stub-nasa-api"]["image"] == sandbox.STUB_IMAGE


def _without_env(config: dict) -> dict:
    config = {**config, "services": {**config["services"]}}
    config["services"]["web"] = {**config["services"]["web"], "environment": {}}
    return config


def test_a_dependency_with_no_env_var_gets_alias_wiring():
    plan = parse_plan(PLAN)
    config = _without_env(BASE_CONFIG)

    [wiring] = sandbox.plan_wiring(plan, config)
    override = sandbox.build_override(config, plan, [wiring], WORKSPACE)

    assert wiring.wired and wiring.alias == "redis"
    assert sandbox.build_toxiproxy_config(plan, [wiring])[1] == {
        "name": "redis",
        "listen": "0.0.0.0:6379",
        "upstream": "chaos-real-redis:6379",
        "enabled": True,
    }
    services = override["services"]
    assert "environment" not in services["web"]
    assert services["redis"]["networks"] == {"chaos_hide_redis": {"aliases": ["chaos-real-redis"]}}
    assert isinstance(services["redis"]["networks"], sandbox.OverrideMap)
    assert services["toxiproxy"]["networks"] == {
        "default": {"aliases": ["redis"]},
        "chaos_hide_redis": {},
        "chaos_edge": {},
    }
    assert override["networks"]["chaos_hide_redis"]["internal"] is True


def test_an_env_var_holding_only_the_host_gets_alias_wiring():
    plan = parse_plan(PLAN)
    env = plan.dependencies[0].env
    config = _without_env(BASE_CONFIG)
    config["services"]["web"]["environment"] = {env: "redis"}  # the port is in another variable

    [wiring] = sandbox.plan_wiring(plan, config)
    override = sandbox.build_override(config, plan, [wiring], WORKSPACE)

    assert wiring.wired and wiring.alias == "redis" and wiring.listen_port == 6379
    assert "environment" not in override["services"]["web"]


def test_plan_dependencies_may_leave_env_out_for_alias_wiring():
    plan = parse_plan({**PLAN, "dependencies": [{**PLAN["dependencies"][0], "env": None}]})

    [wiring] = sandbox.plan_wiring(plan, BASE_CONFIG)  # REDIS_URL is set but not named

    assert wiring.alias == "redis"


def test_an_env_wired_dependency_on_a_hidden_service_uses_its_hidden_name():
    deps = [
        {"name": "cache", "kind": "redis", "service": "redis", "port": 6379},
        {"name": "queue", "kind": "redis", "env": "REDIS_URL", "service": "redis", "port": 6379},
    ]
    plan = parse_plan({**PLAN, "dependencies": deps, "experiments": ["crash-restart"]})

    cache, queue = sandbox.plan_wiring(plan, BASE_CONFIG)

    assert cache.upstream == queue.upstream == "chaos-real-redis:6379"
    assert queue.env_value == "redis://toxiproxy:20001/0"


@pytest.mark.parametrize(
    ("redis", "port", "reason"),
    [
        ({"network_mode": "host"}, 6379, "network_mode"),
        ({"networks": {"default": {"ipv4_address": "10.0.0.5"}}}, 6379, "static IP"),
        ({}, 8474, "port 8474 is already used"),
        ({}, 20000, "port 20000 is already used"),
    ],
)
def test_alias_wiring_refuses_what_it_cannot_route(redis, port, reason):
    config = _without_env(BASE_CONFIG)
    config["services"]["redis"] = {**config["services"]["redis"], **redis}
    plan = parse_plan({**PLAN, "dependencies": [{**PLAN["dependencies"][0], "port": port}]})

    [wiring] = sandbox.plan_wiring(plan, config)

    assert not wiring.wired
    assert reason in wiring.reason


def test_stub_script_answers_canned_paths_and_200_with_empty_json_otherwise(tmp_path):
    import json
    import socket
    import subprocess
    import sys
    import time

    import httpx

    script = tmp_path / "stub.py"
    script.write_text(sandbox.STUB_SCRIPT)
    responses = tmp_path / "responses.json"
    responses.write_text(json.dumps([{"path": "/apod", "status": 404, "json": {"e": "none"}}]))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    env = {"STUB_PORT": str(port), "STUB_RESPONSES": str(responses), "PATH": ""}
    stub = subprocess.Popen([sys.executable, str(script)], env=env)
    try:
        for _ in range(50):
            try:
                canned = httpx.get(f"http://127.0.0.1:{port}/apod?date=today")
                break
            except httpx.ConnectError:
                time.sleep(0.1)
        other = httpx.post(f"http://127.0.0.1:{port}/anything", json={"a": 1})
    finally:
        stub.kill()
        stub.wait()

    assert (canned.status_code, canned.json()) == (404, {"e": "none"})
    assert (other.status_code, other.json()) == (200, {})


def test_stub_responses_are_written_per_http_dependency(tmp_path):
    dep = {"name": "nasa", "kind": "http", "env": "NASA_URL"}
    dep["responses"] = [{"path": "/apod", "json": {"title": "x"}}]
    plan = parse_plan({**PLAN, "dependencies": [dep], "experiments": ["crash-restart"]})

    sandbox.write_sandbox_files(tmp_path, plan, BASE_CONFIG, sandbox.plan_wiring(plan, BASE_CONFIG))

    written = (tmp_path / "chaos-stub-responses" / "nasa.json").read_text()
    assert json.loads(written) == [{"path": "/apod", "status": 200, "json": {"title": "x"}}]


def test_env_var_pointing_elsewhere_is_a_not_tested_reason():
    config = {**BASE_CONFIG, "services": {**BASE_CONFIG["services"]}}
    config["services"]["web"] = {
        **config["services"]["web"],
        "environment": {"REDIS_URL": "redis://cache:6379/0"},
    }

    wiring = sandbox.plan_wiring(parse_plan(PLAN), config)[0]

    assert "does not point at redis" in wiring.reason


def test_unwired_dependency_is_left_out_of_the_override():
    config = _without_env(BASE_CONFIG)
    config["services"]["redis"] = {**config["services"]["redis"], "network_mode": "bridge"}
    plan = parse_plan(PLAN)
    wirings = sandbox.plan_wiring(plan, config)

    assert [p["name"] for p in sandbox.build_toxiproxy_config(plan, wirings)] == ["app"]
    assert "environment" not in wirings[0].reason


def test_unknown_app_service_is_a_plan_error():
    plan = parse_plan({**PLAN, "app": "api"})

    with pytest.raises(PlanError, match="api"):
        sandbox.plan_wiring(plan, BASE_CONFIG)


def test_host_network_mode_is_refused():
    config = {**BASE_CONFIG, "services": {**BASE_CONFIG["services"]}}
    config["services"]["web"] = {**config["services"]["web"], "network_mode": "host"}
    plan = parse_plan(PLAN)

    with pytest.raises(PlanError, match="network_mode"):
        sandbox.build_override(config, plan, sandbox.plan_wiring(plan, config), WORKSPACE)


def test_existing_resource_limits_are_kept():
    config = {**BASE_CONFIG, "services": {**BASE_CONFIG["services"]}}
    config["services"]["redis"] = {**config["services"]["redis"], "mem_limit": "256m"}
    plan = parse_plan(PLAN)

    override = sandbox.build_override(config, plan, sandbox.plan_wiring(plan, config), WORKSPACE)

    assert "mem_limit" not in override["services"]["redis"]


def test_dockerfile_only_repo_gets_a_single_service_compose_file():
    plan = parse_plan({**PLAN, "compose": "docker/Dockerfile", "app": "web"})

    compose = sandbox.dockerfile_compose(plan)

    assert compose == {
        "services": {"web": {"build": {"context": ".", "dockerfile": "docker/Dockerfile"}}}
    }


def test_reset_tag_round_trips_through_compose_syntax():
    text = sandbox.dump_yaml({"services": {"web": {"ports": sandbox.RESET}}})

    assert "ports: !reset []" in text
    assert yaml.safe_load(text.replace("!reset ", "")) == {"services": {"web": {"ports": []}}}


def test_compose_version_parsing():
    assert sandbox.parse_compose_version("2.28.1-desktop.1") == (2, 28, 1)
    assert sandbox.parse_compose_version("v2.24.0") == (2, 24, 0)
    assert sandbox.parse_compose_version("2.30") == (2, 30, 0)
    assert sandbox.parse_compose_version("v2.24.3") < sandbox.MIN_COMPOSE


def test_fixed_container_names_are_cleared_so_runs_do_not_clash():
    config = {**BASE_CONFIG, "services": {**BASE_CONFIG["services"]}}
    config["services"]["redis"] = {**config["services"]["redis"], "container_name": "cache"}
    plan = parse_plan(PLAN)

    override = sandbox.build_override(config, plan, sandbox.plan_wiring(plan, config), WORKSPACE)

    assert override["services"]["redis"]["container_name"] is sandbox.RESET_VALUE
    assert "container_name: !reset" in sandbox.dump_yaml(override)


def test_disk_full_replaces_the_volume_at_its_path_with_a_bounded_tmpfs():
    config = {**BASE_CONFIG, "services": dict(BASE_CONFIG["services"])}
    config["services"]["redis"] = {
        **config["services"]["redis"],
        "volumes": [
            {"type": "volume", "source": "data", "target": "/data"},
            {"type": "bind", "source": "/src/redis.conf", "target": "/etc/redis.conf"},
        ],
    }
    plan = parse_plan(
        {**PLAN, "experiments": [{"disk-full": {"service": "redis", "path": "/data", "mb": 64}}]}
    )

    override = sandbox.build_override(config, plan, [], WORKSPACE)

    volumes = override["services"]["redis"]["volumes"]
    assert isinstance(volumes, sandbox.Override)
    assert volumes == [
        {"type": "bind", "source": "/src/redis.conf", "target": "/etc/redis.conf"},
        {"type": "tmpfs", "target": "/data", "tmpfs": {"size": 64 * 1024 * 1024}},
    ]
    assert "volumes: !override" in sandbox.dump_yaml(override)


def test_disk_full_on_an_unknown_service_is_a_plan_error():
    plan = parse_plan(
        {**PLAN, "experiments": [{"disk-full": {"service": "postgres", "path": "/data"}}]}
    )

    with pytest.raises(PlanError, match="postgres"):
        sandbox.build_override(BASE_CONFIG, plan, [], WORKSPACE)


@pytest.mark.parametrize(
    ("text", "expected"),
    [("3.434MiB ", 3_600_809), ("1GiB", 2**30), ("512KiB", 524_288), ("12.5MB", 12_500_000)],
)
def test_parse_size(text, expected):
    assert sandbox.parse_size(text) == expected


def test_kill_waits_until_the_container_has_stopped(monkeypatch):
    stack = sandbox.Stack("p", [], Path("."))
    states = iter([True, True, False])
    monkeypatch.setattr(stack, "compose", lambda *args, **kwargs: None)
    monkeypatch.setattr(stack, "inspect", lambda service: {"State": {"Running": next(states)}})

    stack.kill("web")

    assert next(states, "drained") == "drained"


def test_kill_gives_up_when_the_container_never_stops(monkeypatch):
    stack = sandbox.Stack("p", [], Path("."))
    monkeypatch.setattr(stack, "compose", lambda *args, **kwargs: None)
    monkeypatch.setattr(stack, "inspect", lambda service: {"State": {"Running": True}})

    with pytest.raises(sandbox.ComposeError, match="still running"):
        stack.kill("web", wait=0.1)


def test_schemathesis_service_is_added_only_for_bad_input_with_openapi(tmp_path):
    with_openapi = parse_plan(
        {**PLAN, "experiments": [{"bad-input": {"openapi": "/openapi.json"}}]}
    )
    without = parse_plan({**PLAN, "experiments": ["bad-input"]})

    on = sandbox.build_override(BASE_CONFIG, with_openapi, [], WORKSPACE)["services"]
    off = sandbox.build_override(BASE_CONFIG, without, [], WORKSPACE)["services"]
    sandbox.write_sandbox_files(tmp_path, with_openapi, BASE_CONFIG, [])

    tool = on["chaos-schemathesis"]
    assert tool["image"] == sandbox.SCHEMATHESIS_IMAGE
    assert tool["profiles"] == ["chaos-tools"]  # `up` doesn't start it
    assert tool["networks"] == ["default"]
    assert tool["volumes"] == ["./chaos-schemathesis:/reports"]
    assert "chaos-schemathesis" not in off
    assert (tmp_path / "chaos-schemathesis").is_dir()


def external_plan():
    plan = json.loads(json.dumps(PLAN))
    plan["dependencies"].append({"name": "nasa", "kind": "external", "host": "api.nasa.gov"})
    return parse_plan(plan)


def test_an_external_dependency_gets_its_own_proxy_answering_to_the_real_host(monkeypatch):
    monkeypatch.setattr(sandbox, "resolve", lambda host, port: "203.0.113.7")
    plan = external_plan()

    wirings = sandbox.plan_wiring(plan, BASE_CONFIG)
    override = sandbox.build_override(BASE_CONFIG, plan, wirings, WORKSPACE)

    nasa = next(w for w in wirings if w.dependency == "nasa")
    assert (nasa.wired, nasa.service, nasa.upstream) == (True, "chaos-ext-nasa", "203.0.113.7:443")
    proxy = override["services"]["chaos-ext-nasa"]
    assert proxy["networks"] == {"default": {"aliases": ["api.nasa.gov"]}, "chaos_edge": {}}
    # The main Toxiproxy doesn't take the host's name or proxy it.
    assert override["services"]["toxiproxy"]["networks"]["default"] == {}
    names = [p["name"] for p in sandbox.build_toxiproxy_config(plan, wirings)]
    assert "nasa" not in names
    assert sandbox.external_proxy_config(nasa)[0]["listen"] == "0.0.0.0:443"


def test_an_external_host_that_does_not_resolve_is_not_tested(monkeypatch):
    monkeypatch.setattr(sandbox, "resolve", lambda host, port: None)
    plan = external_plan()

    wirings = sandbox.plan_wiring(plan, BASE_CONFIG)

    nasa = next(w for w in wirings if w.dependency == "nasa")
    assert nasa.reason == "could not resolve api.nasa.gov on this machine"
    assert (
        "chaos-ext-nasa"
        not in sandbox.build_override(BASE_CONFIG, plan, wirings, WORKSPACE)["services"]
    )


@pytest.mark.parametrize(
    "dependency",
    [
        {"name": "nasa", "kind": "external"},
        {"name": "nasa", "kind": "external", "host": "api.nasa.gov", "env": "NASA_URL"},
        {"name": "db", "kind": "postgres", "service": "db", "port": 5432, "host": "db.example"},
    ],
)
def test_external_dependencies_take_a_host_and_only_external_ones_do(dependency):
    plan = json.loads(json.dumps(PLAN))
    plan["dependencies"].append(dependency)
    with pytest.raises(PlanError, match="host"):
        parse_plan(plan)
