"""Security probes against the sandboxed app, scored separately from resilience.

Everything runs against the containers chaos-score started, never a deployed service:
secret files baked into the app image, injection payloads, leaked stack traces, anonymous access
to protected routes, CORS that trusts any origin with credentials, oversized bodies, missing rate
limits, and optionally an OWASP ZAP API scan.
"""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import quote

from chaos_score.experiments import Context
from chaos_score.experiments.bad_input import JSON, broken_routes, read_openapi, targets
from chaos_score.plan import Experiment
from chaos_score.probes import ProbeResult, new_marker
from chaos_score.sandbox import APP_PROXY_PORT, TOOLS_PROFILE, TOXIPROXY, ZAP, ZAP_DIR, ComposeError
from chaos_score.scoring import BOUNDED_RESPONSE, Check, Outcome

SECRETS = "no secret files in the app image"
INJECTION = "no signs of injection"
LEAKS = "no stack traces in responses"
PROTECTED = "protected routes refuse anonymous requests"
CORS = "CORS doesn't trust any origin with credentials"
BODY = "oversized bodies are refused"
RATE = "sensitive routes are rate limited"
ZAP_CHECK = "no medium or high alerts (OWASP ZAP)"
CHECKS = {  # abuse first: an app the probes leave broken counts there (see engine.after_check)
    BODY: "abuse",
    RATE: "abuse",
    SECRETS: "secrets",
    INJECTION: "injection",
    LEAKS: "injection",
    ZAP_CHECK: "injection",
    PROTECTED: "access",
    CORS: "access",
}

# --- secret files ---------------------------------------------------------------------------

SYSTEM = ("usr/", "lib/", "lib64/", "bin/", "sbin/", "etc/", "proc/", "sys/", "var/lib/")
VENDORED = {"site-packages", "dist-packages", "node_modules", ".cache", "vendor"}
NOT_SECRET = {"example", "sample", "template", "dist", "defaults"}
SECRET_NAMES = {"id_rsa", "id_dsa", "id_ecdsa", "id_ed25519", "credentials.json", ".pypirc",
                ".netrc", ".git-credentials"}  # fmt: skip
SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx")


def secret_files(names: list[str]) -> list[str]:
    """Paths that look like secrets: env files, private keys, credential files. System folders
    and vendored packages are skipped; `.env.example` and friends aren't secrets."""
    found = []
    for name in names:
        path = name.lstrip("./")
        parts = PurePosixPath(path).parts
        if path.startswith(SYSTEM) or VENDORED & set(parts):
            continue
        base = parts[-1] if parts else ""
        env = base == ".env" or base.endswith(".env") or base.startswith(".env.")
        if env and base.rsplit(".", 1)[-1] in NOT_SECRET:
            env = False
        if (
            env
            or base in SECRET_NAMES
            or base.endswith(SECRET_SUFFIXES)
            or (base.startswith("service-account") and base.endswith(".json"))
            or path.endswith(".aws/credentials")
        ):
            found.append("/" + path)
    return found


def secrets_check(ctx: Context, label: str) -> Check:
    threshold = "no env files, private keys or credential files outside system folders"
    try:
        found = secret_files(list(ctx.stack.file_names(ctx.plan.app)))
    except (OSError, ValueError, ComposeError) as exc:  # tarfile errors are ValueError subclasses
        return Check(label, SECRETS, "secrets", Outcome.NOT_TESTED, f"could not list files: {exc}")
    ctx.trace("observe", action="secret scan", found=len(found))
    if not found:
        return Check(label, SECRETS, "secrets", Outcome.PASS, "none found", threshold)
    measurement = f"{len(found)} secret-looking files in the image (names only, not read)"
    return Check(label, SECRETS, "secrets", Outcome.FAIL, measurement, threshold, found[:10])


# --- injection and leaks ----------------------------------------------------------------------

PAYLOADS = {
    "sql": "' OR '1'='1' --",
    "sql-union": "1 UNION SELECT NULL--",
    "traversal": "../../../../../../../../etc/passwd",
    "template": "{{1337*1337}}",
    "template-dollar": "${1337*1337}",
    "shell": "$(cat /etc/passwd)",
}
NOSQL = {"$gt": ""}
QUERY_KEYS = ("q", "id", "search", "file", "name")
SQL_ERROR = re.compile(
    r"SQL syntax|SQLSTATE|syntax error at or near|unterminated quoted string|sqlite3?\.\w*Error|"
    r"ORA-\d{5}|psycopg2?\.|MySQLSyntaxErrorException|SequelizeDatabaseError|PG::SyntaxError",
    re.IGNORECASE,
)
EXECUTED = {"root:x:0:0:": "a file outside the app was read", "1787569": "a template was run"}
STACK_TRACE = re.compile(
    r"Traceback \(most recent call last\)|goroutine \d+ \[running\]|"
    r"at [\w.$]+\([\w]+\.java:\d+\)|Exception in thread \"|at .+\.[jt]s:\d+:\d+\)|"
    r"Werkzeug Debugger|Whitelabel Error Page"
)

Sent = tuple[str, ProbeResult]  # payload name, result


def injection_cases(ctx: Context, spec: dict[str, Any] | None) -> list[tuple[str, str, str, dict]]:
    """(payload name, method, path, httpx options) for every GET route and write route."""
    skip, _ = broken_routes(ctx, spec)
    writes, reads = targets(ctx.plan, spec)
    cases = []
    for path in reads:
        if ("GET", path) in skip:
            continue
        for name, payload in PAYLOADS.items():
            query = "&".join(f"{key}={quote(payload, safe='')}" for key in QUERY_KEYS)
            cases.append((name, "GET", f"{path}?{query}", {}))
    for (method, path), (body, fields, form) in writes.items():
        if (method, path) in skip:
            continue
        for field in fields:
            if form:  # a form field is always a string, so no NoSQL operator object
                for name, payload in PAYLOADS.items():
                    cases.append((name, method, path, {"form": {**body, field: payload}}))
                continue
            for name, payload in [*PAYLOADS.items(), ("nosql", NOSQL)]:
                content = json.dumps({**body, field: payload})
                cases.append((name, method, path, {"content": content, "headers": JSON}))
    return cases


def injection_checks(ctx: Context, label: str, spec: dict[str, Any] | None) -> list[Check]:
    sent: list[Sent] = []
    for name, method, path, options in injection_cases(ctx, spec):
        sent.append((name, ctx.prober.request(method, path, **options)))
    ctx.trace("inject", action="injection payloads", cases=len(sent))

    signs = []
    for name, result in sent:
        hits = [why for marker, why in EXECUTED.items() if marker in result.body]
        if name.startswith("sql") and SQL_ERROR.search(result.body):
            hits.append("a database error came back")
        signs += [f"{result.describe()} with the {name} payload: {why}" for why in hits]
    traces = [
        f"{r.describe()}: stack trace in the body" for _, r in sent if STACK_TRACE.search(r.body)
    ]
    if not sent:
        reason = "no routes to send payloads to"
        return [
            Check(label, INJECTION, "injection", Outcome.NOT_TESTED, reason),
            Check(label, LEAKS, "injection", Outcome.NOT_TESTED, reason),
        ]
    return [
        Check(
            label, INJECTION, "injection", Outcome.FAIL if signs else Outcome.PASS,
            f"{len(signs)} of {len(sent)} payloads showed signs of injection",
            "no payload is executed or answered with a database error", signs[:5],
        ),
        Check(
            label, LEAKS, "injection", Outcome.FAIL if traces else Outcome.PASS,
            f"{len(traces)} of {len(sent)} responses carried a stack trace",
            "no stack trace or debug page in any response", traces[:5],
        ),
    ]  # fmt: skip


# --- access control -------------------------------------------------------------------------

EVIL = "https://chaos-score-evil.example"


def protected_check(ctx: Context, label: str, paths: list[str]) -> Check:
    threshold = "401, 403 or a redirect without credentials"
    if not paths:
        return Check(
            label, PROTECTED, "access", Outcome.NOT_TESTED, "no protected routes in the plan"
        )
    results = [ctx.prober.request("GET", path, anonymous=True) for path in paths]
    open_ = [r for r in results if r.ok]
    refused = [r for r in results if r.status in (401, 403) or 300 <= (r.status or 0) < 400]
    unclear = [r for r in results if not r.ok and r not in refused]
    if open_:
        outcome, measurement = (
            Outcome.FAIL,
            f"{len(open_)} of {len(results)} answered 2xx anonymously",
        )
    elif unclear:
        outcome = Outcome.PARTIAL
        measurement = f"{len(unclear)} of {len(results)} answered neither 2xx nor a clear refusal"
    else:
        outcome, measurement = Outcome.PASS, f"all {len(results)} refused anonymous requests"
    return Check(label, PROTECTED, "access", outcome, measurement, threshold,
                 [r.describe() for r in open_ + unclear][:5])  # fmt: skip


def cors_check(ctx: Context, label: str) -> Check:
    threshold = "an unknown Origin is never echoed together with Allow-Credentials: true"
    paths = [p for p in dict.fromkeys([ctx.plan.health, *ctx.plan.read_paths]) if p[0] == "/"]
    results = [ctx.prober.request("GET", p, headers={"Origin": EVIL}) for p in paths]
    trusting = [
        r for r in results
        if r.headers.get("access-control-allow-origin") in (EVIL, "null")
        and r.headers.get("access-control-allow-credentials", "").lower() == "true"
    ]  # fmt: skip
    if trusting:
        measurement = f"{len(trusting)} of {len(results)} routes echo any origin with credentials"
        evidence = [
            f"{r.describe()}: Allow-Origin {EVIL}, Allow-Credentials true" for r in trusting
        ]
        return Check(label, CORS, "access", Outcome.FAIL, measurement, threshold, evidence[:5])
    return Check(label, CORS, "access", Outcome.PASS, f"checked {len(results)} routes", threshold)


# --- abuse limits ---------------------------------------------------------------------------

BIG_BODY_MB = 50


def body_check(ctx: Context, label: str, spec: dict[str, Any] | None) -> Check:
    threshold = (
        f"a {BIG_BODY_MB} MB body gets a 4xx or a closed connection "
        f"within {BOUNDED_RESPONSE[0]:g} s"
    )
    writes, _ = targets(ctx.plan, spec)
    skip, _ = broken_routes(ctx, spec)
    usable = [route for route in writes if route not in skip]  # write probes come first
    if not usable:
        reason = "no write route that works on a valid request"
        return Check(label, BODY, "abuse", Outcome.NOT_TESTED, reason)
    method, path = usable[0]
    started_before = ctx.stack.started_at(ctx.plan.app)
    content = b'{"x": "' + b"a" * (BIG_BODY_MB * 1024 * 1024) + b'"}'
    ctx.trace("inject", action="oversized body", path=path, mb=BIG_BODY_MB)
    result = ctx.prober.request(method, path, content=content, headers=JSON)
    restarted = ctx.stack.started_at(ctx.plan.app) != started_before
    closed = result.status is None and result.error != "ReadTimeout"
    if restarted:
        outcome, measurement = Outcome.FAIL, "the app container restarted"
    elif result.seconds > BOUNDED_RESPONSE[1] or (result.status or 0) >= 500:
        outcome, measurement = Outcome.FAIL, f"{result.describe()}"
    elif (result.status and 400 <= result.status < 500) or closed:
        outcome, measurement = Outcome.PASS, f"refused: {result.describe()}"
    else:
        outcome, measurement = Outcome.PARTIAL, f"accepted: {result.describe()}"
    return Check(label, BODY, "abuse", outcome, measurement, threshold)


BURST = 100


def rate_check(ctx: Context, label: str, entries: list[Any]) -> Check:
    threshold = f"some of {BURST} quick requests get a 429"
    if not entries:
        return Check(label, RATE, "abuse", Outcome.NOT_TESTED, "no rate-limited routes in the plan")
    # A probe for the same route supplies a valid body: an empty one can be refused by input
    # validation (FastAPI's 422) before a rate limiter ever sees it.
    probes = {(p.method, p.path): p for p in [*ctx.plan.probes.write, *ctx.plan.body_reads]}
    unlimited, rejected = [], []
    for entry in entries:
        if isinstance(entry, str):
            method, _, path = entry.rpartition(" ")
            method = method or "GET"
            probe = probes.get((method, path))
        else:
            method, path, probe = entry.method, entry.path, entry

        def send(_: int, method: str = method, path: str = path, probe: Any = probe) -> int | None:
            if probe is not None:
                return ctx.prober.request(method, path, **probe.payload(new_marker())).status
            return ctx.prober.request(method, path, None if method == "GET" else {}).status

        with ThreadPoolExecutor(max_workers=10) as pool:
            statuses = list(pool.map(send, range(BURST)))
        if 429 in statuses:
            continue
        if all(s in (400, 422) for s in statuses):
            rejected.append(f"{method} {path}: every request refused as invalid ({statuses[0]})")
        else:
            unlimited.append(f"{method} {path}: no 429 in {BURST} requests")
    ctx.trace("inject", action="request bursts", routes=len(entries), requests=BURST)
    if len(rejected) == len(entries):
        reason = "every route refused the request body; add a probe with a valid body"
        return Check(label, RATE, "abuse", Outcome.NOT_TESTED, reason, threshold, rejected)
    tested = len(entries) - len(rejected)
    outcome = Outcome.FAIL if unlimited else Outcome.PASS
    measurement = f"{tested - len(unlimited)} of {tested} routes answered 429"
    return Check(label, RATE, "abuse", outcome, measurement, threshold, unlimited + rejected)


# --- OWASP ZAP ------------------------------------------------------------------------------

ZAP_REPORT = "zap.json"
ZAP_MINUTES = 5


def zap_command(openapi: str) -> list[str]:
    target = f"http://{TOXIPROXY}:{APP_PROXY_PORT}{openapi}"
    return [
        *("--profile", TOOLS_PROFILE, "run", "--rm", ZAP, "zap-api-scan.py"),
        *("-t", target, "-f", "openapi", "-J", ZAP_REPORT, "-I"),
        *("-T", str(ZAP_MINUTES), "-m", str(ZAP_MINUTES)),
    ]


def zap_alerts(report: dict[str, Any]) -> list[str]:
    """Medium and high risk alerts from a ZAP JSON report, one line each."""
    lines = []
    for site in report.get("site", []):
        for alert in site.get("alerts", []):
            if int(alert.get("riskcode", 0)) >= 2:
                uri = (alert.get("instances") or [{}])[0].get("uri", "")
                risk = alert.get("riskdesc", alert.get("riskcode"))
                lines.append(f"{risk}: {alert.get('name')} {uri}".strip())
    return lines


def zap_check(ctx: Context, label: str, openapi: str) -> Check:
    threshold = "no medium or high risk alert"
    report = ctx.stack.cwd / ZAP_DIR / ZAP_REPORT
    report.unlink(missing_ok=True)
    ctx.trace("inject", action="zap api scan", openapi=openapi)
    try:
        done = ctx.stack.compose(*zap_command(openapi), check=False, timeout=ZAP_MINUTES * 60 * 3)
        output = (done.stdout + done.stderr).strip().splitlines()[-5:]
    except ComposeError as exc:
        output = [str(exc)]
    if not report.is_file():
        return Check(label, ZAP_CHECK, "injection", Outcome.NOT_TESTED, "ZAP produced no report",
                     threshold, output)  # fmt: skip
    alerts = zap_alerts(json.loads(report.read_text()))
    ctx.trace("observe", action="zap api scan", alerts=len(alerts))
    outcome = Outcome.FAIL if alerts else Outcome.PASS
    return Check(label, ZAP_CHECK, "injection", outcome,
                 f"{len(alerts)} medium or high alerts", threshold, alerts[:10])  # fmt: skip


# --- the experiment -------------------------------------------------------------------------


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    params, label = experiment.params, experiment.label
    spec, _ = read_openapi(ctx, params.openapi)
    checks = [
        secrets_check(ctx, label),
        *injection_checks(ctx, label, spec),
        protected_check(ctx, label, params.protected),
        cors_check(ctx, label),
        body_check(ctx, label, spec),
        rate_check(ctx, label, params.rate_limited),
    ]
    if params.zap:
        checks.append(zap_check(ctx, label, params.openapi))
    return checks
