"""HTTP probes against the app, through the Toxiproxy `app` gateway proxy."""

import asyncio
import json
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

import httpx

PROBE_TIMEOUT = 20.0  # longest a single request may take before it counts as a hang
INTERVAL = 1.0
HELD = 5.0  # a request open this long when the fault ends was held by it: a hang


@dataclass
class ProbeResult:
    path: str
    status: int | None  # None when no response arrived
    seconds: float
    error: str | None = None
    body: str = ""
    method: str = "GET"
    headers: dict[str, str] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    @property
    def accepted(self) -> bool:
        """A write the app took: 2xx, or the redirect a form handler answers with (3xx)."""
        return self.status is not None and 200 <= self.status < 400

    def describe(self) -> str:
        if self.status is None:
            return (
                f"{self.method} {self.path}: no response after {self.seconds:.1f} s ({self.error})"
            )
        return f"{self.method} {self.path}: {self.status} in {self.seconds:.2f} s"


def new_marker() -> str:
    return f"chaos-{uuid.uuid4().hex[:12]}"


def fill_marker(body: dict[str, Any], marker: str) -> dict[str, Any]:
    """Replace every `{marker}` in the body's strings (the marker is alphanumeric)."""
    return json.loads(json.dumps(body).replace("{marker}", marker))


class Prober:
    def __init__(
        self, base_url: str, timeout: float = PROBE_TIMEOUT, headers: dict[str, str] | None = None
    ):
        self.base_url = base_url
        self.timeout = timeout
        self.headers = headers or {}  # the plan's, such as an API key
        limits = httpx.Limits(max_connections=200, max_keepalive_connections=0)
        self.client = httpx.Client(base_url=base_url, timeout=timeout, limits=limits)
        self.reads: dict[str, Any] = {}  # `METHOD /path` -> the plan's ReadProbe

    def request(
        self,
        method: str,
        path: str,
        body: Any = None,
        form: dict | None = None,
        anonymous: bool = False,
        **options: Any,
    ) -> ProbeResult:
        """One request. `body` is sent as JSON, `form` form-encoded; `options` go to httpx.
        `anonymous` leaves out the plan's headers."""
        headers = {**({} if anonymous else self.headers), **options.pop("headers", {})}
        start = time.monotonic()
        try:
            response = self.client.request(
                method, path, json=body, data=form, headers=headers, **options
            )
        except httpx.HTTPError as exc:
            seconds = time.monotonic() - start
            return ProbeResult(path, None, seconds, error=type(exc).__name__, method=method)
        seconds = time.monotonic() - start
        return ProbeResult(
            path, response.status_code, seconds, body=response.text, method=method,
            headers=dict(response.headers),
        )  # fmt: skip

    def get(self, path: str) -> ProbeResult:
        """A GET, or for a read probe's `METHOD /path` that request with its body."""
        probe = self.reads.get(path)
        if probe is None:
            return self.request("GET", path)
        return self.request(probe.method, probe.path, **probe.payload(new_marker()))

    def steady(self, paths: list[str], limit: float, needed: int = 3) -> list[ProbeResult] | None:
        """Every path 2xx in `needed` consecutive rounds within `limit` seconds.

        Returns the last round (the baseline), or None if the app never got there.
        """
        deadline = time.monotonic() + limit
        streak = 0
        while time.monotonic() < deadline:
            results = [self.get(p) for p in paths]
            streak = streak + 1 if all(r.ok for r in results) else 0
            if streak >= needed:
                return results
            time.sleep(INTERVAL)
        return None

    def wait_ok(self, paths: list[str], limit: float) -> tuple[float | None, list[ProbeResult]]:
        """Seconds until every path answers 2xx in the same round (None after `limit`).

        Also returns the last round of results, which is the evidence when it never got there.
        """
        start = time.monotonic()
        results: list[ProbeResult] = []
        while (elapsed := time.monotonic() - start) <= limit:
            results = [self.get(p) for p in paths]
            if all(r.ok for r in results):
                return elapsed, results
            time.sleep(INTERVAL)
        return None, results

    def observe(
        self,
        paths: list[str],
        seconds: float,
        at_end: Callable[[], None] = lambda: None,
        send: Callable[[str], ProbeResult] | None = None,
    ) -> list[ProbeResult]:
        """Start one request every second, cycling through `paths`, for `seconds`. `send` makes
        each request (a GET by default).

        Requests run concurrently, like real traffic, so a hung request doesn't delay the next
        one. `at_end` (the revert) runs when the window closes, even if a request is still
        hanging; then this waits for every request to finish or time out. A request that had
        been open HELD seconds or more when the window closed only answered because the fault
        ended, so it counts as no response: otherwise a short window would cap the hang.
        """
        count = max(1, int(seconds / INTERVAL))
        start = time.monotonic()

        def timed(path: str) -> tuple[ProbeResult, float]:
            result = (send or self.get)(path)
            return result, time.monotonic()

        with ThreadPoolExecutor(max_workers=min(count, 64)) as pool:
            futures = []
            try:
                for i in range(count):
                    _sleep_until(start + i * INTERVAL)
                    futures.append(pool.submit(timed, paths[i % len(paths)]))
                _sleep_until(start + seconds)
            finally:
                closed = time.monotonic()
                at_end()
            results = []
            for future in futures:
                result, finished = future.result()
                opened = finished - result.seconds
                if result.status is not None and finished > closed and closed - opened >= HELD:
                    error = "held until the fault ended"
                    result = ProbeResult(result.path, None, result.seconds, error=error)
                results.append(result)
            return results

    def load(self, paths: list[str], users: int, seconds: float) -> tuple[int, list[ProbeResult]]:
        """`users` concurrent clients, each requesting `paths` in turn with no pause, for
        `seconds`. Returns the number of requests and the ones that failed (non-2xx or none)."""
        return asyncio.run(self._load(paths, users, seconds))

    async def _load(
        self, paths: list[str], users: int, seconds: float
    ) -> tuple[int, list[ProbeResult]]:
        deadline = time.monotonic() + seconds
        total = 0
        failed: list[ProbeResult] = []
        limits = httpx.Limits(max_connections=users)
        async with httpx.AsyncClient(
            base_url=self.base_url, timeout=self.timeout, limits=limits, headers=self.headers
        ) as client:

            async def user(offset: int) -> None:
                nonlocal total
                i = offset
                while time.monotonic() < deadline:
                    path = paths[i % len(paths)]
                    i += 1
                    start = time.monotonic()
                    probe = self.reads.get(path)
                    try:
                        if probe is None:
                            response = await client.get(path)
                        else:
                            sent = probe.payload(new_marker())
                            body, form = sent.get("body"), sent.get("form")
                            response = await client.request(
                                probe.method, probe.path, json=body, data=form
                            )
                        result = ProbeResult(path, response.status_code, time.monotonic() - start)
                    except httpx.HTTPError as exc:
                        seconds = time.monotonic() - start
                        result = ProbeResult(path, None, seconds, error=type(exc).__name__)
                    total += 1
                    if not result.ok:
                        failed.append(result)

            await asyncio.gather(*(user(i) for i in range(users)))
        return total, failed


def _sleep_until(moment: float) -> None:
    delay = moment - time.monotonic()
    if delay > 0:
        time.sleep(delay)
