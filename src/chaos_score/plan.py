"""The plan file: what to start, what to probe and which experiments to run.

Written by `plan --skeleton` (or the skill), read by `exec`. See docs/plan-file.md.
"""

from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from chaos_score.probes import fill_marker


class PlanError(Exception):
    """The plan file is missing, unreadable or invalid. The message is meant for the user."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


def _check_path(value: str) -> str:
    if not value.startswith("/"):
        raise ValueError(f"must be a URL path starting with '/', got {value!r}")
    return value


class _BodyProbe(_Strict):
    """A request with a body: JSON by default, form-encoded (an HTML form) when `form` is set."""

    path: str
    method: Literal["POST", "PUT", "PATCH"] = "POST"
    body: dict[str, Any] = Field(default_factory=dict, alias="json")
    form: dict[str, str] | None = None

    _path = field_validator("path")(_check_path)

    @model_validator(mode="after")
    def _one_body(self) -> "_BodyProbe":
        if self.form is not None and self.body:
            raise ValueError("give `json` or `form`, not both")
        return self

    @property
    def fields(self) -> dict[str, Any]:
        return self.body if self.form is None else self.form

    def payload(self, marker: str) -> dict[str, Any]:
        """`body=` or `form=` for Prober.request, with `{marker}` filled in."""
        return {"body" if self.form is None else "form": fill_marker(self.fields, marker)}


class ReadProbe(_BodyProbe):
    """A read sent with a body, for an app whose only route that touches a dependency is a POST
    (a form handler, an RPC endpoint). Probed wherever a GET read path would be."""

    @property
    def key(self) -> str:
        return f"{self.method} {self.path}"


class WriteProbe(_BodyProbe):
    """Send the body to `path`, then GET `check` and look for the marker in the response."""

    check: str

    _check = field_validator("check")(_check_path)


class Probes(_Strict):
    read: list[str | ReadProbe] = Field(default_factory=list)
    write: list[WriteProbe] = Field(default_factory=list)
    headers: dict[str, str] = Field(default_factory=dict)  # sent on every request but `protected`

    @field_validator("read")
    @classmethod
    def _read_paths(cls, value: list[str | ReadProbe]) -> list[str | ReadProbe]:
        return [_check_path(p) if isinstance(p, str) else p for p in value]


class StubResponse(_Strict):
    """A canned answer from an external API's stub: exact path match, query ignored."""

    path: str
    status: int = Field(default=200, ge=100, le=599)
    body: Any = Field(default_factory=dict, alias="json")

    _path = field_validator("path")(_check_path)


class Dependency(_Strict):
    name: str
    kind: str
    env: str | None = None  # the app's env var holding its address; none means alias wiring
    service: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    host: str | None = None  # kind external: the real host name the app's code calls
    responses: list[StubResponse] = Field(default_factory=list)
    key_env: str | None = None  # kind llm: the app's API key variable, set to a canary key
    record: str | None = None  # kind http: the real base URL to record answers from

    @property
    def is_http(self) -> bool:
        """Served by the stub: an http API, or an LLM API (which the stub also speaks)."""
        return self.kind in ("http", "llm")

    @property
    def is_llm(self) -> bool:
        return self.kind == "llm"

    @property
    def is_external(self) -> bool:
        return self.kind == "external"

    @model_validator(mode="after")
    def _service_for_tcp(self) -> "Dependency":
        if self.is_external:
            if not self.host or self.service or self.env or self.responses:
                raise ValueError(
                    f"external dependency {self.name!r} takes 'host' (and 'port', default 443) "
                    "only: the real host name the app calls, such as api.example.com"
                )
            self.port = self.port or 443
            return self
        if self.host:
            raise ValueError(f"'host' is only for external dependencies, not {self.name!r}")
        if self.key_env and not self.is_llm:
            raise ValueError(f"'key_env' is only for llm dependencies, not {self.name!r}")
        if self.record is not None and (
            self.kind != "http" or not self.record.startswith(("http://", "https://"))
        ):
            raise ValueError(
                f"'record' is for http dependencies and is the real base URL, such as "
                f"https://api.example.com/v1 ({self.name!r})"
            )
        if self.is_http and self.env is None:
            raise ValueError(
                f"http dependency {self.name!r} needs 'env': the app's env var holding its base "
                "URL, which is how the stub gets wired in"
            )
        if not self.is_http and (self.service is None or self.port is None):
            raise ValueError(
                f"dependency {self.name!r} (kind {self.kind}) needs 'service' and 'port': "
                "the compose service and container port it listens on"
            )
        if self.responses and not self.is_http:
            raise ValueError(f"'responses' is only for http dependencies, not {self.name!r}")
        return self


class CrashRestartParams(_Strict):
    pass


class DepDownParams(_Strict):
    dependency: str
    seconds: int = Field(default=30, ge=1, le=600)


class DepLatencyParams(_Strict):
    dependency: str
    ms: int = Field(default=3000, ge=1, le=60_000)
    seconds: int = Field(default=30, ge=1, le=600)


class DepResetParams(_Strict):
    dependency: str
    seconds: int = Field(default=10, ge=1, le=600)


class CpuThrottleParams(_Strict):
    cpus: float = Field(default=0.25, gt=0, le=16)
    seconds: int = Field(default=30, ge=1, le=600)


class MemPressureParams(_Strict):
    factor: float = Field(default=1.2, gt=1, le=10)
    seconds: int = Field(default=30, ge=1, le=600)


class DiskFullParams(_Strict):
    service: str
    path: str
    mb: int = Field(default=128, ge=8, le=4096)
    seconds: int = Field(default=10, ge=1, le=600)

    _path = field_validator("path")(_check_path)


class BadInputParams(_Strict):
    openapi: str | None = None

    @field_validator("openapi")
    @classmethod
    def _openapi(cls, value: str | None) -> str | None:
        return None if value is None else _check_path(value)


class LoadSpikeParams(_Strict):
    users: int = Field(default=200, ge=1, le=2000)
    seconds: int = Field(default=60, ge=1, le=600)


class MissingConfigParams(_Strict):
    env: list[str] = Field(min_length=1)


class DepThrottleParams(_Strict):
    dependency: str
    kbps: int = Field(default=1, ge=1, le=100_000)
    seconds: int = Field(default=30, ge=1, le=600)


class DepCutParams(_Strict):
    dependency: str
    bytes: int = Field(default=256, ge=1, le=10_000_000)
    seconds: int = Field(default=30, ge=1, le=600)


class DepsDownParams(_Strict):
    seconds: int = Field(default=30, ge=1, le=600)


class DepRestartParams(_Strict):
    dependency: str
    seconds: int = Field(default=5, ge=0, le=300)  # how long it stays down


class DbReadonlyParams(_Strict):
    dependency: str
    seconds: int = Field(default=15, ge=1, le=600)


ApiFault = Literal["error", "rate-limit", "malformed", "wrong-shape", "huge"]


class ApiFaultsParams(_Strict):
    dependency: str
    modes: list[ApiFault] = Field(
        default=["error", "rate-limit", "malformed", "wrong-shape", "huge"], min_length=1
    )
    seconds: int = Field(default=15, ge=1, le=600)


class LlmRequest(_Strict):
    """The app route that calls the model. `{marker}` in the body becomes a unique string."""

    path: str
    method: Literal["GET", "POST", "PUT", "PATCH"] = "POST"
    body: dict[str, Any] = Field(default_factory=dict, alias="json")

    _path = field_validator("path")(_check_path)


LlmFault = Literal[
    "rate-limit", "overloaded", "stream-cut", "slow", "bad-tool-call", "context-length", "empty",
    "max-tokens",
]  # fmt: skip


class LlmFaultsParams(_Strict):
    dependency: str
    request: LlmRequest
    modes: list[LlmFault] = Field(default=list(LlmFault.__args__), min_length=1)
    seconds: int = Field(default=10, ge=1, le=600)


class LlmSecurityParams(_Strict):
    dependency: str
    request: LlmRequest


PageFault = Literal["error", "hang", "malformed", "offline"]


class FrontendParams(_Strict):
    """A website driven in a headless browser. `api` is the part of a URL that marks the app's
    API calls (`/api/` or `https://api.example.com`); its faults are injected in the browser."""

    pages: list[str] = Field(default=["/"], min_length=1)
    api: str | None = None
    modes: list[PageFault] = Field(default=list(PageFault.__args__), min_length=1)

    @field_validator("pages")
    @classmethod
    def _pages(cls, value: list[str]) -> list[str]:
        return [_check_path(p) for p in value]


class GracefulShutdownParams(_Strict):
    users: int = Field(default=20, ge=1, le=200)
    grace: int = Field(default=10, ge=1, le=120)


class SecurityParams(_Strict):
    openapi: str | None = None
    protected: list[str] = Field(default_factory=list)  # GET routes that need a login
    # "POST /login", "/search", or {path, method, json|form} to send a valid body
    rate_limited: list[str | ReadProbe] = Field(default_factory=list)
    zap: bool = False  # run the OWASP ZAP API scan (needs openapi)

    @field_validator("openapi")
    @classmethod
    def _openapi(cls, value: str | None) -> str | None:
        return None if value is None else _check_path(value)

    @field_validator("protected")
    @classmethod
    def _protected(cls, value: list[str]) -> list[str]:
        return [_check_path(p) for p in value]

    @field_validator("rate_limited")
    @classmethod
    def _rate_limited(cls, value: list[str | ReadProbe]) -> list[str | ReadProbe]:
        for entry in value:
            if not isinstance(entry, str):
                continue
            method, _, path = entry.rpartition(" ")
            _check_path(path)
            if method not in ("", "GET", "POST", "PUT", "PATCH", "DELETE"):
                raise ValueError(f"{entry!r}: write it as 'METHOD /path' or '/path'")
        return value

    @model_validator(mode="after")
    def _zap_needs_openapi(self) -> "SecurityParams":
        if self.zap and not self.openapi:
            raise ValueError("zap needs 'openapi': the scan is driven by the OpenAPI document")
        return self


PARAMS: dict[str, type[_Strict]] = {
    "crash-restart": CrashRestartParams,
    "dep-down": DepDownParams,
    "dep-latency": DepLatencyParams,
    "dep-reset": DepResetParams,
    "cpu-throttle": CpuThrottleParams,
    "mem-pressure": MemPressureParams,
    "disk-full": DiskFullParams,
    "bad-input": BadInputParams,
    "load-spike": LoadSpikeParams,
    "missing-config": MissingConfigParams,
    "dep-throttle": DepThrottleParams,
    "dep-cut": DepCutParams,
    "deps-down": DepsDownParams,
    "dep-restart": DepRestartParams,
    "db-readonly": DbReadonlyParams,
    "api-faults": ApiFaultsParams,
    "graceful-shutdown": GracefulShutdownParams,
    "security": SecurityParams,
    "llm-faults": LlmFaultsParams,
    "llm-security": LlmSecurityParams,
    "frontend": FrontendParams,
}


class Experiment(BaseModel):
    name: str
    params: Any

    @property
    def label(self) -> str:
        dependency = getattr(self.params, "dependency", None)
        return f"{self.name} ({dependency})" if dependency else self.name


def parse_experiment(raw: Any) -> Experiment:
    if isinstance(raw, str):
        name, params = raw, {}
    elif isinstance(raw, dict) and len(raw) == 1:
        name, params = next(iter(raw.items()))
        params = params or {}
    else:
        raise ValueError(f"each experiment is a name or a one-key mapping, got {raw!r}")

    if name not in PARAMS:
        raise ValueError(f"unknown experiment {name!r}; known: {', '.join(sorted(PARAMS))}")
    try:
        return Experiment(name=name, params=PARAMS[name].model_validate(params))
    except ValidationError as exc:
        raise ValueError(f"{name}: {_format(exc)}") from None


class Plan(_Strict):
    repo: str = Field(min_length=1)
    compose: str = "docker-compose.yml"
    app: str
    port: int = Field(ge=1, le=65535)
    health: str = "/health"
    probes: Probes = Field(default_factory=Probes)
    dependencies: list[Dependency] = Field(default_factory=list)
    experiments: list[Experiment] = Field(min_length=1)

    _health = field_validator("health")(_check_path)

    @field_validator("experiments", mode="before")
    @classmethod
    def _experiments(cls, value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [parse_experiment(item) for item in value]

    @model_validator(mode="after")
    def _references(self) -> "Plan":
        names = [d.name for d in self.dependencies]
        if len(names) != len(set(names)):
            raise ValueError("dependency names must be unique")
        for experiment in self.experiments:
            dependency = getattr(experiment.params, "dependency", None)
            if dependency is not None and dependency not in names:
                raise ValueError(
                    f"{experiment.name} refers to dependency {dependency!r}, "
                    f"which is not in 'dependencies' ({', '.join(names) or 'none'})"
                )
            kind = next((d.kind for d in self.dependencies if d.name == dependency), None)
            if experiment.name.startswith("llm-") and kind != "llm":
                raise ValueError(f"{experiment.name} needs an llm dependency, not {dependency!r}")
            if experiment.name == "disk-full" and experiment.params.service == self.app:
                raise ValueError(
                    "disk-full can't target the app service: its path becomes a tmpfs for the "
                    "whole run, and experiments that restart the app would wipe it"
                )
        restarted = {
            d.service
            for e in self.experiments
            if e.name == "dep-restart"
            for d in self.dependencies
            if d.name == e.params.dependency
        }
        for experiment in self.experiments:
            if experiment.name == "disk-full" and experiment.params.service in restarted:
                raise ValueError(
                    f"disk-full can't target {experiment.params.service!r} when dep-restart "
                    "restarts it: the path becomes a tmpfs for the whole run, so the restart "
                    "wipes its data (a database loses its schema). Drop one of the two"
                )
        return self

    @property
    def read_paths(self) -> list[str]:
        """Read probes, falling back to the health path when the plan lists none. A read probe
        with a body appears as `METHOD /path`; the prober knows how to send it."""
        return [p if isinstance(p, str) else p.key for p in self.probes.read] or [self.health]

    @property
    def body_reads(self) -> list[ReadProbe]:
        return [p for p in self.probes.read if isinstance(p, ReadProbe)]


def _format(exc: ValidationError) -> str:
    lines = []
    for error in exc.errors():
        where = ".".join(str(p) for p in error["loc"]) or "plan"
        lines.append(f"{where}: {error['msg']}")
    return "; ".join(lines)


def parse_plan(data: Any) -> Plan:
    if not isinstance(data, dict):
        raise PlanError("the plan must be a YAML mapping")
    try:
        return Plan.model_validate(data)
    except ValidationError as exc:
        raise PlanError(f"invalid plan: {_format(exc)}") from None


def load_plan(path: Path) -> Plan:
    try:
        data = yaml.safe_load(path.read_text())
    except OSError as exc:
        raise PlanError(f"cannot read plan {path}: {exc.strerror}") from None
    except yaml.YAMLError as exc:
        raise PlanError(f"plan {path} is not valid YAML: {exc}") from None
    return parse_plan(data)
