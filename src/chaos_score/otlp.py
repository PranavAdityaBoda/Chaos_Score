"""A run's trace.jsonl as OpenTelemetry spans, sent as OTLP/JSON over HTTP to Jaeger, Langfuse or
an OpenTelemetry Collector. One root span for the run; each trace event is a child span lasting
until the next event. Ids come from the run dir name, so exporting twice gives the same trace."""

import hashlib
import json
import os
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx

from chaos_score import engine
from chaos_score.plan import PlanError
from chaos_score.report import redact

DEFAULT_ENDPOINT = "http://localhost:4318"
MAX_ATTRIBUTE = 1000


def _id(text: str, length: int) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:length]


def _nanos(t: str) -> str:
    return str(int(datetime.fromisoformat(t).timestamp() * 1_000_000_000))


def _attributes(event: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for key, value in event.items():
        if key not in ("t", "event"):
            text = value if isinstance(value, str) else json.dumps(value, default=str)
            text = redact(text)[:MAX_ATTRIBUTE]  # tool results can hold what the repo's files do
            out.append({"key": f"chaos.{key}", "value": {"stringValue": text}})
    return out


def payload(run_dir: Path) -> dict[str, Any]:
    events = engine.read_trace(run_dir / engine.TRACE_FILE)
    if not events:
        raise PlanError(f"{run_dir} has no {engine.TRACE_FILE} to export")
    trace_id, root = _id(run_dir.name, 32), _id(run_dir.name, 16)
    times = [_nanos(e["t"]) for e in events]

    def span(span_id: str, name: str, start: str, end: str, **extra: Any) -> dict[str, Any]:
        return {"traceId": trace_id, "spanId": span_id, "name": name, "kind": 1,
                "startTimeUnixNano": start, "endTimeUnixNano": end, **extra}  # fmt: skip

    spans = [span(root, f"chaos-score {run_dir.name}", times[0], times[-1])]
    for i, event in enumerate(events):
        name = event["event"] + (f" {event['name']}" if isinstance(event.get("name"), str) else "")
        end = times[min(i + 1, len(events) - 1)]
        spans.append(
            span(_id(f"{run_dir.name}:{i}", 16), name, times[i], end, parentSpanId=root,
                 attributes=_attributes(event))
        )  # fmt: skip
    resource = {"attributes": [{"key": "service.name", "value": {"stringValue": "chaos-score"}}]}
    return {
        "resourceSpans": [
            {
                "resource": resource,
                "scopeSpans": [{"scope": {"name": "chaos-score"}, "spans": spans}],
            }
        ]
    }


def headers() -> dict[str, str]:
    """OTEL_EXPORTER_OTLP_HEADERS, the standard `key=value,key=value` (Langfuse needs auth)."""
    pairs = (p.partition("=") for p in os.environ.get("OTEL_EXPORTER_OTLP_HEADERS", "").split(","))
    return {k.strip(): v.strip() for k, eq, v in pairs if eq and k.strip()}


def export(run_dir: Path, endpoint: str = DEFAULT_ENDPOINT) -> int:
    """POST the spans to `<endpoint>/v1/traces`. Returns how many were sent; raises httpx errors."""
    body = payload(run_dir.resolve())
    url = endpoint.rstrip("/") + "/v1/traces"
    response = httpx.post(url, json=body, headers=headers(), timeout=30)
    response.raise_for_status()
    return len(body["resourceSpans"][0]["scopeSpans"][0]["spans"])
