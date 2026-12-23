import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from tally import app as app_module
from tally import db
from tally.admin_api import ApiKey, CostRow, CostSpan
from tally.app import create_app
from tally.cycle import to_text

START = datetime(2026, 11, 1, tzinfo=UTC)
NOW = datetime(2026, 11, 11, 14, 5, tzinfo=UTC)
REFRESHED = datetime(2026, 11, 11, 11, tzinfo=UTC)
CSS = Path(__file__).parent.parent / "tally/static/app.css"
KEY = {"ANTHROPIC_ADMIN_KEY": "made-up"}
LAN = {"headers": {"Host": "localhost"}, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(app_module, "datetime", Clock)


@pytest.fixture
def page(make_settings):
    """Render the page over a ledger holding the given amounts, in micro-USD by key ID."""

    def make(spend=None, refreshed=REFRESHED, synced=NOW, error=None, names=("logwatch",), env=KEY):
        settings = make_settings(**env)
        with db.connect(settings.db_path) as conn:
            keys = [ApiKey(f"apikey_test_{n}", name, "active") for n, name in enumerate(names)]
            db.save_api_keys(conn, keys, NOW)
            rows = tuple(
                CostRow(to_text(START), key, "claude-haiku-5-5", micro, micro, 3)
                for key, micro in (spend or {}).items()
            )
            db.replace_costs(conn, CostSpan(START, NOW, rows, refreshed))
            if synced:
                db.log_sync(conn, synced, synced, data_refreshed_at=refreshed)
            if error:
                db.log_sync(conn, NOW, NOW, error=error)
        response = create_app(settings).test_client().get("/", **LAN)
        assert response.status_code == 200
        assert response.mimetype == "text/html"
        text = response.text
        # The policy forbids all of these.
        assert not re.search(r"<script|<style|\sstyle=|\son\w+=|https?://|//[a-z]+\.", text)
        return " ".join(text.split())

    return make


def test_full_page(page):
    text = page(
        {"apikey_test_0": 30_000_000, "apikey_test_gone": 7_200_000, "": 0},
        names=("logwatch",),
    )
    assert "<strong>37.20</strong> of 100.00 USD" in text
    assert "<strong>62.80 USD</strong> remaining" in text
    assert "1 November to 30 November, 20 days left counting today" in text
    assert 'class="fill w-37 "' in text
    assert 'class="tick w-34"' in text
    # 37.20 in 10 days and 11 hours of 30 days.
    assert "On pace for 106.71 USD by 1 December, 6.71 over the credit." in text
    assert "<code>apikey_test_gone</code>" in text
    assert "80.7%" in text
    assert text.index("logwatch") < text.index("apikey_test_gone") < text.index(">unattributed")
    assert "Unattributed is usage with no API key, such as the Console playground." in text
    assert "claude-haiku-5-5" in text
    assert text.index('datetime="2026-11-11"') < text.index('datetime="2026-11-01"')
    assert "Last sync 14:05, succeeded. Anthropic data is complete up to 11:00." in text
    assert 'http-equiv="refresh" content="900"' in text
    assert 'role="alert"' not in text
    assert "Warning:" not in text


@pytest.mark.parametrize(
    ("micro", "width", "level", "words"),
    [
        (79_999_999, 79, "", None),
        (80_000_000, 80, "warning", "Warning: 80 percent or more"),
        (100_000_000, 100, "alert", "Alert: the whole credit is spent."),
        (140_000_000, 100, "alert", "Alert: the whole credit is spent."),
    ],
)
def test_bar_levels(page, micro, width, level, words):
    text = page({"apikey_test_0": micro})
    assert f'class="fill w-{width} {level}"' in text
    assert words is None or words in text


def test_under_the_credit(page):
    text = page({"apikey_test_0": 10_000_000})
    assert "under the credit by 71.31." in text


def test_empty_ledger(page):
    text = page(synced=None, refreshed=None)
    assert ">unattributed" in text
    assert "No spend yet." in text
    assert "No sync has run yet." in text
    assert 'class="tick' not in text
    assert 'role="alert"' in text


def test_null_projection(page):
    text = page({"apikey_test_0": 1}, refreshed=START + timedelta(hours=47))
    assert "Not enough of the cycle has passed to project." in text


def test_stale(page):
    text = page(synced=NOW - timedelta(days=1))
    assert "No sync has succeeded in the last 3 hours" in text
    assert "Last sync 14:05 on 10 November, succeeded." in text


def test_failed_sync_shows_its_error(page):
    text = page(error="HTTP 500 from <somewhere>")
    assert 'role="alert"' in text
    assert "The last sync failed." in text
    assert "HTTP 500 from &lt;somewhere&gt;" in text
    assert "Last sync 14:05, failed." in text


def test_times_are_local(page):
    text = page(env={**KEY, "TZ": "America/New_York"})
    assert "Last sync 09:05, succeeded." in text
    assert "Times are in America/New_York." in text


def test_key_names_are_escaped(page):
    text = page({"apikey_test_0": 1_000_000}, names=("<script>alert(1)</script>",))
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in text


def test_not_configured_shows_only_the_setup_steps(page):
    text = page({"apikey_test_0": 1_000_000}, error="HTTP 500", env={})
    assert "ANTHROPIC_ADMIN_KEY" in text
    assert "/etc/periodic/hourly/tally-sync" in text
    for absent in ("<table", 'class="meter"', "Last sync", 'role="alert"'):
        assert absent not in text


def test_stylesheet(make_settings):
    client = create_app(make_settings()).test_client()
    response = client.get("/static/app.css", **LAN)
    assert response.status_code == 200
    assert response.mimetype == "text/css"
    assert "default-src 'self'" in response.headers["Content-Security-Policy"]
    widths = re.findall(r"^\.w-(\d+) \{ width: (\d+)%; \}$", CSS.read_text(), re.M)
    assert widths == [(str(n), str(n)) for n in range(101)]
    assert "@import" not in response.text and "url(" not in response.text
    response.close()


@pytest.mark.parametrize("path", ["/", "/static/app.css"])
def test_access_rule_applies(make_settings, path):
    client = create_app(make_settings(MCP_TOKEN="made-up-token")).test_client()
    outside = {"Host": "tally.example.com", "Authorization": "Bearer made-up-token"}
    assert client.get(path, headers=outside).status_code == 403


def test_alerts_are_listed_in_the_banner_area(make_settings):
    settings = make_settings(**KEY)
    with db.connect(settings.db_path) as conn:
        for n in range(7):
            conn.execute(
                "INSERT INTO alerts VALUES (?, ?, ?, 'some <numbers>', 'warning')",
                (f"k{n}", to_text(NOW), f"Title {n}"),
            )
            conn.execute("INSERT INTO outbox (alert_key) VALUES (?)", (f"k{n}",))
    text = create_app(settings).test_client().get("/", **LAN).text
    assert text.index("Alerts this cycle") < text.index("This cycle</h2>")
    assert "Title 6" in text and "Title 2" in text and "Title 1" not in text
    assert "some &lt;numbers&gt;" in text
    assert "And 2 older." in text


def test_no_alerts_no_list(page):
    assert "Alerts this cycle" not in page()
