import threading
import time

from chaos_score.probes import Prober, ProbeResult, fill_marker, new_marker


def test_fill_marker_replaces_nested_strings():
    body = {"text": "note {marker}", "tags": ["{marker}"], "n": 1}

    assert fill_marker(body, "chaos-abc") == {
        "text": "note chaos-abc",
        "tags": ["chaos-abc"],
        "n": 1,
    }


def test_markers_are_unique():
    assert new_marker() != new_marker()


class HangingProber(Prober):
    """The first request hangs until the revert; later ones answer at once."""

    def __init__(self):
        super().__init__("http://unused")
        self.released = threading.Event()
        self.calls = 0

    def get(self, path):
        self.calls += 1
        if self.calls == 1:
            self.released.wait(timeout=5)
            return ProbeResult(path, None, 5.0, error="ReadTimeout")
        return ProbeResult(path, 200, 0.01)


def test_observe_reverts_on_time_even_while_a_request_hangs():
    prober = HangingProber()
    reverted_at = []

    def revert():
        reverted_at.append(time.monotonic())
        prober.released.set()

    start = time.monotonic()
    results = prober.observe(["/notes"], seconds=2, at_end=revert)

    assert reverted_at[0] - start < 2.5
    assert len(results) == 2
    assert results[0].status is None


def test_load_counts_requests_and_keeps_only_failures():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(500 if self.path == "/broken" else 200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        prober = Prober(f"http://127.0.0.1:{server.server_port}")
        total, failed = prober.load(["/ok", "/broken"], users=4, seconds=0.5)
    finally:
        server.shutdown()

    assert total > 8
    assert failed
    assert all(r.path == "/broken" and r.status == 500 for r in failed)


class HeldProber(Prober):
    """The first request answers 200 only once the fault is reverted, like a held connection."""

    def __init__(self):
        super().__init__("http://unused")
        self.released = threading.Event()
        self.calls = 0

    def get(self, path):
        self.calls += 1
        if self.calls == 1:
            start = time.monotonic()
            self.released.wait(timeout=10)
            return ProbeResult(path, 200, time.monotonic() - start)
        return ProbeResult(path, 200, 0.01)


def test_a_request_held_until_the_fault_ends_counts_as_no_response(monkeypatch):
    monkeypatch.setattr("chaos_score.probes.HELD", 1.0)
    prober = HeldProber()

    results = prober.observe(["/notes"], seconds=2, at_end=prober.released.set)

    assert (results[0].status, results[0].error) == (None, "held until the fault ended")
    assert results[1].status == 200


def test_a_read_probe_with_a_form_is_sent_as_a_form_post_in_get_and_load():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    from chaos_score.plan import ReadProbe

    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers["Content-Length"])
            seen.append((self.headers["Content-Type"], self.rfile.read(length).decode()))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        prober = Prober(f"http://127.0.0.1:{server.server_port}")
        probe = ReadProbe(path="/", form={"vote": "a"})
        prober.reads = {probe.key: probe}
        result = prober.get("POST /")
        total, failed = prober.load(["POST /"], users=2, seconds=0.3)
    finally:
        server.shutdown()

    assert result.status == 200 and result.method == "POST"
    assert total > 2 and not failed
    assert set(seen) == {("application/x-www-form-urlencoded", "vote=a")}


def test_plan_headers_go_on_every_request_except_anonymous_ones():
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    keys = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            keys.append(self.headers.get("X-API-Key"))
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        prober = Prober(f"http://127.0.0.1:{server.server_port}", headers={"X-API-Key": "k"})
        prober.get("/a")
        prober.request("GET", "/admin", anonymous=True)
        prober.load(["/a"], users=1, seconds=0.1)
    finally:
        server.shutdown()

    assert keys[:2] == ["k", None]
    assert set(keys[2:]) == {"k"}
