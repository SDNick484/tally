import json
import logging
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tally import __main__, db, notify
from tally.settings import Settings, SettingsError

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
TOKEN = "made-up-ha-token"


class HomeAssistant:
    def __init__(self):
        self.requests = []
        self.statuses = []  # used in order, then 200

    @property
    def titles(self):
        return [body["title"] for _, _, body in self.requests]


@pytest.fixture
def ha():
    server_state = HomeAssistant()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            server_state.requests.append((self.path, dict(self.headers), body))
            status = server_state.statuses.pop(0) if server_state.statuses else 200
            self.send_response(status)
            if 300 <= status < 400:
                self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}).start()
    server_state.url = f"http://127.0.0.1:{server.server_port}"
    yield server_state
    server.shutdown()
    server.server_close()


@pytest.fixture
def env(ha):
    return {"HA_URL": ha.url + "/", "HA_TOKEN": TOKEN, "HA_NOTIFY_SERVICE": "mobile_app_phone"}


@pytest.fixture
def conn(make_settings):
    with db.connect(make_settings().db_path) as connection:
        for name in ("first", "second", "third"):
            connection.execute(
                "INSERT INTO alerts VALUES (?, '2026-11-20T00:00:00Z', ?, 'text', 'info')",
                (name, name),
            )
            connection.execute(
                "INSERT INTO outbox (alert_key, created_at) VALUES (?, '2026-11-20T00:00:00Z')",
                (name,),
            )
        yield connection


def waiting(conn):
    rows = conn.execute("SELECT alert_key FROM outbox WHERE delivered_at IS NULL ORDER BY id")
    return [row[0] for row in rows]


def test_request(ha, env, make_settings):
    assert notify.send(make_settings(**env), "A title", "A message") == 200
    ((path, headers, body),) = ha.requests
    assert path == "/api/services/notify/mobile_app_phone"
    assert headers["Authorization"] == f"Bearer {TOKEN}"
    assert headers["Content-Type"] == "application/json"
    assert body == {"title": "A title", "message": "A message"}


def test_in_order_and_once(ha, env, make_settings, conn):
    notify.flush(conn, make_settings(**env), NOW)
    notify.flush(conn, make_settings(**env), NOW)
    assert ha.titles == ["first", "second", "third"]
    assert waiting(conn) == []


@pytest.mark.parametrize("status", [302, 401, 500])
def test_a_failure_stops_and_the_next_flush_resumes(ha, env, make_settings, conn, status):
    ha.statuses = [201, status]
    notify.flush(conn, make_settings(**env), NOW)
    assert ha.titles == ["first", "second"]  # a redirect is not followed
    assert waiting(conn) == ["second", "third"]
    notify.flush(conn, make_settings(**env), NOW)
    assert ha.titles == ["first", "second", "second", "third"]
    assert waiting(conn) == []


def test_no_transaction_is_open_while_sending(env, make_settings, conn, monkeypatch):
    open_during = []
    monkeypatch.setattr(
        notify, "send", lambda *args: open_during.append(conn.in_transaction) or 200
    )
    notify.flush(conn, make_settings(**env), NOW)
    assert open_during == [False, False, False]


def test_a_raising_notifier_loses_nothing(env, make_settings, conn, monkeypatch, caplog):
    def raising(*args):
        raise RuntimeError(f"made up {TOKEN}")

    monkeypatch.setattr(notify, "send", raising)
    notify.flush(conn, make_settings(**env), NOW)
    assert waiting(conn) == ["first", "second", "third"]
    assert "RuntimeError" in caplog.text
    assert TOKEN not in caplog.text


@pytest.mark.parametrize("missing", ["HA_URL", "HA_TOKEN", "HA_NOTIFY_SERVICE"])
def test_a_missing_setting_skips_delivery(ha, env, make_settings, conn, caplog, missing):
    caplog.set_level(logging.INFO)
    notify.flush(conn, make_settings(**{**env, missing: ""}), NOW)
    assert ha.requests == []
    assert len(waiting(conn)) == 3
    assert len(caplog.records) == 1


def test_the_token_is_never_logged(ha, env, make_settings, conn, caplog):
    caplog.set_level(logging.DEBUG)
    settings = make_settings(**env)
    ha.statuses = [200, 401]
    notify.flush(conn, settings, NOW)
    notify.flush(conn, make_settings(**{**env, "HA_URL": "http://127.0.0.1:1"}), NOW)
    assert caplog.records
    assert TOKEN not in caplog.text
    assert TOKEN not in repr(settings)


@pytest.mark.parametrize(("status", "code"), [(200, 0), (401, 1)])
def test_notify_test(ha, env, monkeypatch, capsys, status, code):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    ha.statuses = [status]
    assert __main__.main(["notify-test"]) == code
    assert capsys.readouterr().out == f"Home Assistant answered HTTP {status}.\n"
    assert ha.titles == ["tally test"]


def test_notify_test_without_an_answer_or_settings(env, monkeypatch, capsys):
    for name in env:
        monkeypatch.delenv(name, raising=False)
    assert __main__.main(["notify-test"]) == 1
    for name, value in {**env, "HA_URL": "http://127.0.0.1:1"}.items():
        monkeypatch.setenv(name, value)
    assert __main__.main(["notify-test"]) == 1
    out = capsys.readouterr().out
    assert "first" in out and "URLError" in out
    assert TOKEN not in out


@pytest.mark.parametrize(
    "url", ["http://homeassistant.example:8123", "https://homeassistant.example/ha/"]
)
def test_good_urls(url):
    assert Settings.from_env({"HA_URL": url}).ha_url == url.rstrip("/")


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("HA_URL", "homeassistant.example:8123"),
        ("HA_URL", "ftp://homeassistant.example"),
        ("HA_URL", "http://alex:made-up@homeassistant.example"),
        ("HA_URL", "http://homeassistant.example:port"),
        ("HA_URL", "http://homeassistant.example/?a=1"),
        ("HA_URL", "http://home assistant.example"),
        ("HA_TOKEN", "made-up token"),
        ("HA_NOTIFY_SERVICE", "notify.mobile_app_phone"),
        ("HA_NOTIFY_SERVICE", "../light/turn_on"),
        ("ALERT_THRESHOLDS", "50,eighty"),
        ("ALERT_THRESHOLDS", "0"),
        ("ALERT_THRESHOLDS", ","),
        ("ANOMALY_MULTIPLE", "0.5"),
        ("ANOMALY_MULTIPLE", "NaN"),
        ("ANOMALY_MIN_USD", "-1"),
    ],
)
def test_bad_settings(name, value):
    with pytest.raises(SettingsError, match=name) as caught:
        Settings.from_env({name: value})
    assert "made-up" not in str(caught.value)


def test_thresholds_are_sorted():
    assert Settings.from_env({"ALERT_THRESHOLDS": "90, 50,90"}).alert_thresholds == (50, 90)
