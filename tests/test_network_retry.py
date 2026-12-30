"""Tests for repeating a read when the connection to Plane drops, with no real Plane.

Background: on 2026-12-29 a single "Connection reset by peer" from Plane's API made a whole tool
call fail, seconds after the same call had worked. The most likely cause is an idle connection
that Plane closed just as this server reused it.

The rules being tested (rest.py):
  * a read (GET) is tried again up to twice, after 0.5 s and 1.5 s;
  * a write (POST, PATCH, PUT, DELETE) is never tried again: when its connection drops, nobody
    knows whether Plane already did it;
  * a timeout is not tried again: the caller already waited long enough.

The "fake HTTP layer" is httpx's MockTransport: a function that answers each request as we
script it. ``sleep`` only records how long it was asked to wait, so the tests run instantly.
"""

import httpx
import pytest

from plane_pages_mcp.rest import PlaneREST, RestError

RESET = httpx.ReadError("[Errno 104] Connection reset by peer")


class FlakyPlane:
    """Raises the given errors, one per request, then answers normally."""

    def __init__(self, *errors: Exception):
        self.errors = list(errors)
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request.method)
        if self.errors:
            raise self.errors.pop(0)
        return httpx.Response(200, json={"ok": True})


def _client(plane: FlakyPlane):
    waits: list[float] = []
    rest = PlaneREST("http://plane.test", "key", transport=httpx.MockTransport(plane),
                     sleep=waits.append)
    return rest, waits


def test_a_read_whose_connection_drops_once_is_repeated_and_succeeds():
    # Checks: the caller gets the answer and never hears about the dropped connection.
    # Why: this is what happened on 2026-12-29.
    plane = FlakyPlane(RESET)
    rest, waits = _client(plane)
    assert rest.get("x/") == {"ok": True}
    assert plane.requests == ["GET", "GET"] and waits == [0.5]


def test_a_read_gives_up_after_three_attempts():
    # Checks: two repeats, then the error reaches the caller.
    # Why: when Plane is really down, the caller should know within seconds.
    plane = FlakyPlane(RESET, RESET, RESET, RESET)
    rest, waits = _client(plane)
    with pytest.raises(RestError, match="Connection reset by peer"):
        rest.get("x/")
    assert plane.requests == ["GET"] * 3 and waits == [0.5, 1.5]


@pytest.mark.parametrize("method", ["POST", "PATCH", "PUT", "DELETE"])
def test_a_write_is_never_repeated(method):
    # Checks: one attempt only, then the error.
    # Why: the change may already be made. Repeating a create would make a second task.
    plane = FlakyPlane(RESET)
    rest, waits = _client(plane)
    with pytest.raises(RestError):
        rest._request(method, "x/")
    assert plane.requests == [method] and waits == []


def test_a_timeout_is_not_repeated():
    # Checks: a request that already waited the full timeout fails at once.
    # Why: three timeouts in a row would keep the caller waiting for a minute and a half.
    plane = FlakyPlane(httpx.ReadTimeout("timed out"))
    rest, waits = _client(plane)
    with pytest.raises(RestError):
        rest.get("x/")
    assert plane.requests == ["GET"] and waits == []


def test_two_requests_never_share_a_connection():
    # Checks: a tiny real web server on this machine sees two requests arrive over two
    # different connections (each has its own port number on our side).
    # Why: reusing an idle connection is what risks the reset, and for a write that cannot be
    # repeated, not reusing one is the only protection.
    import http.server
    import threading

    ports: list[int] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"  # the version that would keep connections open

        def do_GET(self):
            ports.append(self.client_address[1])
            self.send_response(200)
            self.send_header("Content-Length", "2")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass  # keep the test output quiet

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        rest = PlaneREST(f"http://127.0.0.1:{server.server_port}", "key")
        rest.get("x/")
        rest.get("x/")
        rest.close()
    finally:
        server.shutdown()
    assert len(ports) == 2 and ports[0] != ports[1]
