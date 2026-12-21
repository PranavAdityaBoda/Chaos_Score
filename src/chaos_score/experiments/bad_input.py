"""Send malformed requests and check none of them gets a 5xx or no answer.

Cases are generated from the plan's probed routes, plus the routes in the OpenAPI document when
the plan names one. Routes with path parameters are skipped, and so is a route that already fails
on a valid request (an upstream it needs is unreachable): its 5xx isn't caused by the bad input.
With an OpenAPI document, Schemathesis also runs, in a container on the stack's network, and adds
its own check.
"""

import json
import xml.etree.ElementTree as ET
from typing import Any

from chaos_score.experiments import Context, all_paths
from chaos_score.plan import Experiment, Plan
from chaos_score.probes import fill_marker
from chaos_score.sandbox import (
    APP_PROXY_PORT,
    SCHEMATHESIS,
    SCHEMATHESIS_DIR,
    TOOLS_PROFILE,
    TOXIPROXY,
    ComposeError,
)
from chaos_score.scoring import BAD_INPUT_ERRORS, Check, Outcome, describe_rate, grade

SCHEMATHESIS_CHECK = "no server errors on generated requests (Schemathesis)"
CHECKS = {"no 5xx on invalid input": "input", SCHEMATHESIS_CHECK: "input"}
JUNIT = "junit.xml"
JSON = {"Content-Type": "application/json"}
NOT_OBJECTS = [[], [1], "x", 1, None]
BAD_VALUES = [None, 1, [], {}, "x" * 100_000]
QUERIES = ["?page=-1&limit=abc", "?id=%27%22%3Cscript%3E", "?q=%00%ff"]

Case = tuple[str, str, str, dict[str, Any]]  # label, method, path, httpx options


def _schema_fields(schema: dict[str, Any], spec: dict[str, Any]) -> list[str]:
    ref = schema.get("$ref", "")
    if ref.startswith("#/components/schemas/"):
        schema = spec.get("components", {}).get("schemas", {}).get(ref.rsplit("/", 1)[1], {})
    return list(schema.get("properties", {}))


def targets(
    plan: Plan, spec: dict[str, Any] | None
) -> tuple[dict[tuple[str, str], tuple[dict[str, Any], list[str]]], list[str]]:
    """{(method, path): (valid body, field names, is a form)} for writes and read probes with a
    body, and the GET paths."""
    writes = {
        (p.method, p.path): (
            fill_marker(p.fields, "chaos-bad-input"),
            list(p.fields),
            p.form is not None,
        )
        for p in [*plan.probes.write, *plan.body_reads]
    }
    reads = [p for p in all_paths(plan) if p[0] == "/"]
    for path, operations in (spec or {}).get("paths", {}).items():
        if "{" in path or not isinstance(operations, dict):
            continue
        for method, operation in operations.items():
            if method == "get" and path not in reads:
                reads.append(path)
            elif (
                method in ("post", "put", "patch")
                and isinstance(operation, dict)
                and (method.upper(), path) not in writes
            ):
                body = operation.get("requestBody", {}).get("content", {})
                schema = body.get("application/json", {}).get("schema", {})
                writes[(method.upper(), path)] = ({}, _schema_fields(schema, spec), False)
    return writes, reads


def broken_routes(
    ctx: Context, spec: dict[str, Any] | None
) -> tuple[set[tuple[str, str]], list[str]]:
    """Routes that fail on a valid request: every GET route, and each write probe with its body.

    Routes from the OpenAPI document have no known valid body, so they aren't checked."""
    writes, reads = targets(ctx.plan, spec)
    valid = [("GET", path, {}) for path in reads]
    for p in [*ctx.plan.probes.write, *ctx.plan.body_reads]:
        body, _, form = writes[(p.method, p.path)]
        valid.append((p.method, p.path, {"form": body} if form else {"body": body}))
    broken, notes = set(), []
    for method, path, options in valid:
        result = ctx.prober.request(method, path, **options)
        if result.status is None or result.status >= 500:
            broken.add((method, path))
            notes.append(f"{result.describe()} on a valid request, so its cases were skipped")
    return broken, notes


def cases(
    plan: Plan, spec: dict[str, Any] | None, skip: set[tuple[str, str]] = frozenset()
) -> list[Case]:
    writes, reads = targets(plan, spec)
    reads = [path for path in reads if ("GET", path) not in skip]
    out: list[Case] = []
    for (method, path), (body, fields, form) in writes.items():
        if (method, path) in skip:
            continue
        if form:
            out.append(("no form fields", method, path, {"form": {}}))
            for field in fields:
                for value in BAD_VALUES:
                    text = value if isinstance(value, str) else json.dumps(value)
                    data = {**body, field: text}
                    out.append((f"{field}={text[:20]}", method, path, {"form": data}))
            continue
        out.append(("no body", method, path, {}))
        out.append(("a body that is not JSON", method, path, {"content": "{oops", "headers": JSON}))
        for value in [*NOT_OBJECTS, {}]:
            out.append((f"body {json.dumps(value)}", method, path, _json(value)))
        for field in fields:
            for value in BAD_VALUES:
                shown = json.dumps(value)[:20]
                out.append((f"{field}={shown}", method, path, _json({**body, field: value})))
    for path in reads:
        out += [(f"query {q}", "GET", path + q, {}) for q in QUERIES]
    return out


def _json(value: Any) -> dict[str, Any]:
    return {"content": json.dumps(value), "headers": JSON}


def schemathesis_command(
    openapi: str, skip: set[tuple[str, str]] = frozenset(), headers: dict[str, str] | None = None
) -> list[str]:
    """Routes that fail on a valid request are left out, every method on that path. DELETE is
    left out too: deleting the probes' own data would fail the experiments after this one."""
    base = f"http://{TOXIPROXY}:{APP_PROXY_PORT}"
    excluded = [arg for path in sorted({p for _, p in skip}) for arg in ("--exclude-path", path)]
    sent = [arg for name, value in (headers or {}).items() for arg in ("-H", f"{name}: {value}")]
    return [
        *("--profile", TOOLS_PROFILE, "run", "--rm", SCHEMATHESIS, "run", base + openapi),
        *("--url", base, "--checks", "not_a_server_error", "--mode", "all"),
        *("--max-examples", "20", "--seed", "1", "--generation-database", "none"),
        *("--request-timeout", "5"),  # a slow route mustn't use up the whole time limit
        *("--report", "junit", "--report-junit-path", f"/reports/{JUNIT}"),
        *("--exclude-method", "DELETE"),
        *sent,
        *excluded,
    ]


def parse_junit(text: str) -> tuple[int, list[str]]:
    """(operations tested, operations that failed) from a Schemathesis JUnit report."""
    cases = list(ET.fromstring(text).iter("testcase"))
    failed = [
        case.get("name", "?")
        for case in cases
        if case.find("failure") is not None or case.find("error") is not None
    ]
    return len(cases), failed


def schemathesis_check(
    ctx: Context, experiment: Experiment, skip: set[tuple[str, str]] = frozenset()
) -> Check:
    report = ctx.stack.cwd / SCHEMATHESIS_DIR / JUNIT
    report.unlink(missing_ok=True)
    ctx.trace("inject", action="schemathesis", openapi=experiment.params.openapi)
    threshold = describe_rate(BAD_INPUT_ERRORS) + " of operations"
    try:
        done = ctx.stack.compose(
            *schemathesis_command(experiment.params.openapi, skip, ctx.plan.probes.headers),
            check=False,
        )
        output = (done.stdout + done.stderr).strip().splitlines()[-5:]
    except ComposeError as exc:  # a timeout: the generated-input check still stands
        output = [str(exc)]
    if not report.is_file():
        return Check(
            experiment.label, SCHEMATHESIS_CHECK, "input", Outcome.NOT_TESTED,
            "Schemathesis did not produce a report", threshold, output,
        )  # fmt: skip
    total, failed = parse_junit(report.read_text())
    ctx.trace("observe", action="schemathesis", operations=total, failed=len(failed))
    if total == 0:
        return Check(
            experiment.label, SCHEMATHESIS_CHECK, "input", Outcome.NOT_TESTED,
            "Schemathesis found no operations in the OpenAPI document", threshold,
        )  # fmt: skip
    return Check(
        experiment.label,
        SCHEMATHESIS_CHECK,
        "input",
        grade(len(failed) / total, BAD_INPUT_ERRORS),
        f"{len(failed)} of {total} operations got a server error",
        threshold,
        failed[:5],
    )


def read_openapi(ctx: Context, path: str | None) -> tuple[dict[str, Any] | None, list[str]]:
    """The app's OpenAPI document, or None with a note saying why it couldn't be read."""
    if not path:
        return None, []
    result = ctx.prober.get(path)
    try:
        spec = json.loads(result.body) if result.ok else None
    except ValueError:
        spec = None
    if not isinstance(spec, dict):
        return None, [f"could not read {path} ({result.describe()})"]
    return spec, []


def run(ctx: Context, experiment: Experiment) -> list[Check]:
    spec, notes = read_openapi(ctx, experiment.params.openapi)

    skip, skipped = broken_routes(ctx, spec)
    notes += skipped
    bad = []
    planned = cases(ctx.plan, spec, skip)
    if not planned:
        return [
            Check(
                experiment.label, "no 5xx on invalid input", "input", Outcome.NOT_TESTED,
                "every route fails on a valid request too", describe_rate(BAD_INPUT_ERRORS), notes,
            ),
            *([schemathesis_check(ctx, experiment, skip)] if spec is not None else []),
        ]  # fmt: skip
    ctx.trace("inject", action="bad input", cases=len(planned))
    for label, method, path, options in planned:
        result = ctx.prober.request(method, path, **options)
        if result.status is None or result.status >= 500:
            bad.append(f"{result.describe()} with {label}")
    rate = len(bad) / len(planned)
    ctx.trace("observe", cases=len(planned), failed=len(bad))
    extra = [schemathesis_check(ctx, experiment, skip)] if spec is not None else []
    return [
        Check(
            experiment.label,
            "no 5xx on invalid input",
            "input",
            grade(rate, BAD_INPUT_ERRORS),
            f"{len(bad)} of {len(planned)} invalid requests got a 5xx or no answer",
            describe_rate(BAD_INPUT_ERRORS),
            notes + bad[:5],
        ),
        *extra,
    ]
