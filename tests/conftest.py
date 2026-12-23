import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from tally import admin_api
from tally.settings import Settings

FIXTURES = Path(__file__).parent / "fixtures"
ADMIN_KEY = "sk-ant-admin01-made-up-for-tests"


def fixture(name):
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture(autouse=True)
def loopback_only(monkeypatch):
    """No test may reach the network."""
    connect = socket.socket.connect

    def guarded(self, address):
        if self.family != socket.AF_UNIX and address[0] not in ("127.0.0.1", "::1"):
            raise AssertionError(f"a test tried to reach {address}")
        return connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", guarded)


@pytest.fixture
def make_settings(tmp_path):
    def make(**env):
        return Settings.from_env({"DATA_DIR": str(tmp_path), **env})

    return make


class Stub:
    """A stand-in for the Admin API. ``answer`` takes a path and the query's parameters
    and returns a body, or a (status, body, headers) tuple."""

    def __init__(self):
        self.requests = []
        self.answer = lambda path, query: (500, {}, {})

    def script(self, *answers):
        """Give these answers in order, whatever is asked."""
        remaining = iter(answers)
        self.answer = lambda path, query: next(remaining)

    def queries(self, path_end):
        return [query for path, query, _ in self.requests if path.endswith(path_end)]


@pytest.fixture
def stub():
    api = Stub()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            parts = urlsplit(self.path)
            query = parse_qs(parts.query)
            api.requests.append((parts.path, query, dict(self.headers)))
            answer = api.answer(parts.path, query)
            status, body, headers = answer if isinstance(answer, tuple) else (200, answer, {})
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            for name, value in headers.items():
                self.send_header(name, value)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}).start()
    api.url = f"http://127.0.0.1:{server.server_port}"
    yield api
    server.shutdown()
    server.server_close()


@pytest.fixture
def live(stub, make_settings):
    """Settings that point at the stub."""

    def make(**env):
        return make_settings(ANTHROPIC_ADMIN_KEY=ADMIN_KEY, ANTHROPIC_BASE_URL=stub.url, **env)

    return make


@pytest.fixture(autouse=True)
def sleeps(monkeypatch):
    waited = []
    monkeypatch.setattr(admin_api, "_sleep", waited.append)
    return waited
