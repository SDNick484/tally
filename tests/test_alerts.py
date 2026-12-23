import logging
import sqlite3
from datetime import UTC, date, datetime, timedelta

import pytest

from tally import __main__, alerts, db, sync
from tally.admin_api import ApiKey, CostRow, CostSpan
from tally.cycle import to_text
from tally.summary import as_text, summary

NOW = datetime(2026, 11, 20, 12, tzinfo=UTC)
YESTERDAY = date(2026, 11, 19)
USD = 1_000_000
KEYS = [
    ApiKey("apikey_test_alpha", "cookbooks", "active"),
    ApiKey("apikey_test_beta", "woodshed", "active"),
    ApiKey("apikey_test_gamma", "cookbooks-ask", "active"),
]


class Ledger:
    def __init__(self, settings, conn):
        self.settings, self.conn = settings, conn
        db.save_api_keys(conn, KEYS, NOW)

    def cost(self, day, micro, key="apikey_test_alpha"):
        self.conn.execute(
            "INSERT OR REPLACE INTO cost_hourly VALUES (?, ?, 'claude-haiku-5-5', ?, 0, 1)",
            (f"{day}T12:00:00Z", key, micro),
        )

    def synced(self, when=NOW, refreshed=None, error=None):
        db.log_sync(self.conn, when, when, data_refreshed_at=refreshed, error=error)

    def record(self, now=NOW):
        return alerts.record(self.conn, self.settings, now)

    def keys(self, now=NOW):
        """The keys that are new, and those among them that are sent."""
        # Every new key and model is recorded too: test_new_usage.py is about those.
        found = [a for a in self.record(now) if not a.key.startswith("new_")]
        return [a.key for a in found], [a.key for a in found if a.send]

    def count(self, table):
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


@pytest.fixture
def ledger(make_settings):
    """A function from settings to an open ledger."""
    contexts = []

    def make(**env):
        settings = make_settings(**env)
        context = db.connect(settings.db_path)
        contexts.append(context)
        return Ledger(settings, context.__enter__())

    yield make
    for context in contexts:
        context.__exit__(None, None, None)


def test_thresholds_once_per_cycle(ledger):
    book = ledger()
    book.cost("2026-11-02", 49_999_999)
    assert book.keys() == ([], [])
    book.cost("2026-11-03", 1)
    assert book.keys() == (["threshold:2026-11-01:50"],) * 2
    assert book.keys() == ([], [])
    book.cost("2026-11-04", 30 * USD)
    assert book.keys() == (["threshold:2026-11-01:80"],) * 2

    december = datetime(2026, 12, 5, tzinfo=UTC)
    book.cost("2026-12-02", 55 * USD)
    assert book.keys(december) == (["threshold:2026-12-01:50"],) * 2


def test_crossing_two_thresholds_sends_the_highest(ledger):
    book = ledger()
    book.cost("2026-11-02", 81_400_000)
    assert book.keys() == (
        ["threshold:2026-11-01:50", "threshold:2026-11-01:80"],
        ["threshold:2026-11-01:80"],
    )
    assert book.count("alerts WHERE key LIKE 'threshold:%'") == 2
    assert book.count("outbox") == 1
    (listed,) = summary(book.conn, book.settings, NOW)["alerts"]
    assert listed == {
        "created_at": "2026-11-20T12:00:00Z",
        "title": "API credit at 80 percent",
        "message": "81.40 of 100.00 USD spent, 11 days left in the cycle. Top: cookbooks 81.40.",
        "severity": "warning",
    }


def test_a_raised_credit_does_not_resend(ledger, make_settings):
    book = ledger()
    book.cost("2026-11-02", 60 * USD)
    book.record()
    book.settings = make_settings(CREDIT_USD="200")
    book.cost("2026-11-03", 45 * USD)
    assert book.keys() == ([], [])


def test_no_credit(ledger):
    book = ledger(CREDIT_USD="0")
    assert book.keys() == ([], [])
    book.cost("2026-11-02", 1)
    assert book.keys()[1] == ["threshold:2026-11-01:100"]


def test_projection(ledger):
    book = ledger(ALERT_THRESHOLDS="1000")
    book.cost("2026-11-02", 40 * USD)
    book.synced(refreshed=datetime(2026, 11, 16, tzinfo=UTC))  # half the cycle
    assert book.keys() == ([], [])
    book.cost("2026-11-03", 10 * USD)
    assert book.keys() == ([], [])  # exactly the credit
    book.cost("2026-11-04", 1)
    assert book.keys() == (["projection:2026-11-01"],) * 2
    assert book.keys() == ([], [])


def baseline(book, daily, last, days=14, key="apikey_test_alpha"):
    for n in range(1, days + 1):
        book.cost(YESTERDAY - timedelta(days=n), daily, key)
    book.cost(YESTERDAY, last, key)
    book.synced(refreshed=NOW)


def flagged(book, now=NOW):
    return [a for a in alerts.evaluate(book.conn, book.settings, now) if "anomaly" in a.key]


@pytest.mark.parametrize(
    ("daily", "last", "raised"),
    [
        (USD, 3 * USD, False),
        (USD, 3 * USD + 1, True),
        (100_000, 999_999, False),  # ten times the median, but under the floor
        (100_000, USD, True),
    ],
)
def test_anomaly(ledger, daily, last, raised):
    book = ledger()
    baseline(book, daily, last)
    assert [a.key for a in flagged(book)] == (["anomaly:cookbooks:2026-11-19"] if raised else [])


def test_anomaly_settings_and_message(ledger):
    book = ledger(ANOMALY_MULTIPLE="2.5", ANOMALY_MIN_USD="5", APP_ALIASES="cookbooks=kitchen")
    baseline(book, 2 * USD, 5 * USD + 1)
    (alert,) = flagged(book)
    assert alert.title == "Unusual API spend: kitchen"
    assert alert.message == (
        "kitchen spent 5.00 USD on 2026-11-19 (UTC). "
        "Its median day in the 14 days before was 2.00 USD."
    )


@pytest.mark.parametrize(("days", "raised"), [(6, False), (7, True)])
def test_anomaly_needs_history(ledger, days, raised):
    book = ledger()
    baseline(book, 100_000, 5 * USD, days=days)
    assert bool(flagged(book)) is raised


@pytest.mark.parametrize(("spending_days", "raised"), [(7, True), (8, False)])
def test_days_without_spend_count_in_the_median(ledger, spending_days, raised):
    """With 7 days of 2 USD the median is 1 USD; with 8 it is 2 USD."""
    book = ledger()
    book.cost(YESTERDAY - timedelta(days=30), 1)
    baseline(book, 2 * USD, 5 * USD, days=spending_days)
    assert bool(flagged(book)) is raised


def test_unattributed_and_merged_keys(ledger):
    book = ledger(APP_ALIASES="cookbooks-ask=cookbooks")
    baseline(book, USD, 2 * USD, key="")
    baseline(book, USD, 2 * USD)
    assert flagged(book) == []
    book.cost(YESTERDAY, 2 * USD, "apikey_test_gamma")
    book.cost(YESTERDAY, 4 * USD, "")
    assert [a.key.split(":")[1] for a in flagged(book)] == ["cookbooks", "unattributed"]


@pytest.mark.parametrize(
    ("refreshed", "raised"),
    [
        (datetime(2026, 11, 20, 5, 59, tzinfo=UTC), False),
        (datetime(2026, 11, 20, 6, tzinfo=UTC), True),
        (datetime(2026, 11, 21, 5, 59, tzinfo=UTC), True),  # late, still the same day
    ],
)
def test_anomaly_waits_for_the_data(ledger, refreshed, raised):
    book = ledger()
    baseline(book, USD, 9 * USD)
    book.synced(refreshed=refreshed)
    assert bool(flagged(book, datetime(2026, 11, 21, 12, tzinfo=UTC))) is raised


def test_stale_and_recovered(ledger):
    book = ledger()
    start = datetime(2026, 11, 2, tzinfo=UTC)
    book.synced(start)

    def fail(hours):
        when = start + timedelta(hours=hours)
        book.synced(when, error="HTTP 401: made up")
        return book.keys(when)[1]

    assert fail(1) == []
    assert fail(23) == []
    assert fail(24) == ["stale:2026-11-02T01:00:00Z"]
    message = book.conn.execute("SELECT message FROM alerts").fetchone()[0]
    assert message == (
        "No sync has succeeded for 24 hours. The first failure was at 2026-11-02 01:00 UTC. "
        "Last error: HTTP 401: made up"
    )
    # A long outage trims the log past the success and the first failure.
    for hours in range(25, 25 + db.SYNC_LOG_ROWS + 2):
        book.synced(start + timedelta(hours=hours), error="HTTP 401: made up")
    later = start + timedelta(hours=600)
    assert book.keys(later) == ([], [])

    book.synced(later)
    assert book.keys(later)[1] == ["recovered:2026-11-02T01:00:00Z"]
    assert book.keys(later) == ([], [])
    book.synced(later + timedelta(hours=25), error="again")
    assert book.keys(later + timedelta(hours=25))[1] == ["stale:2026-11-28T01:00:00Z"]


def test_stale_without_any_success(ledger):
    book = ledger()
    start = datetime(2026, 11, 2, tzinfo=UTC)
    book.synced(start, error="no")
    assert book.keys(start + timedelta(hours=23)) == ([], [])
    assert book.keys(start + timedelta(hours=24))[1] == ["stale:2026-11-02T00:00:00Z"]


def test_a_gap_that_ends_in_success_is_quiet(ledger):
    book = ledger()
    book.synced(NOW - timedelta(days=3))
    book.synced(NOW)
    assert book.keys() == ([], [])


def test_text_is_cleaned_and_limited(ledger):
    book = ledger()
    name = "evil\n\x1b[31m\u2028" + "x" * 2000
    db.save_api_keys(book.conn, [ApiKey("apikey_test_alpha", name, "active")], NOW)
    baseline(book, USD, 60 * USD)
    for alert in book.record():
        assert alert.title.isprintable() and alert.message.isprintable()
        assert len(alert.title) <= 120 and len(alert.message) <= 1000
    assert book.count("alerts") >= 2


def test_one_broken_rule_leaves_the_others(ledger, monkeypatch, caplog):
    def broken(context):
        raise RuntimeError("made up")

    monkeypatch.setattr(alerts, "RULES", (broken, *alerts.RULES))
    book = ledger()
    book.cost("2026-11-02", 60 * USD)
    assert book.keys()[1] == ["threshold:2026-11-01:50"]
    assert "the broken rule failed" in caplog.text


def test_alert_and_outbox_are_stored_together(ledger):
    book = ledger()
    book.cost("2026-11-02", 60 * USD)
    book.conn.execute(
        "CREATE TRIGGER broken BEFORE INSERT ON outbox BEGIN SELECT RAISE(ABORT, 'made up'); END"
    )
    with pytest.raises(sqlite3.Error, match="made up"):
        book.record()
    assert book.count("alerts") == 0


def test_mcp_text_has_a_line_only_when_there_is_an_alert(ledger):
    book = ledger()
    assert "Alerts" not in as_text(summary(book.conn, book.settings, NOW))
    book.cost("2026-11-02", 60 * USD)
    book.record()
    text = as_text(summary(book.conn, book.settings, NOW))
    assert "\nAlerts this cycle: 1. Latest: API credit at 50 percent.\n" in text


def seed_today(make_settings, monkeypatch, tmp_path):
    """A ledger with spend at the real time, and the environment that points at it."""
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    now = datetime.now(UTC)
    with db.connect(make_settings().db_path) as conn:
        row = CostRow(to_text(now.replace(minute=0, second=0)), "", "m", 90 * USD, 0, 1)
        db.replace_costs(conn, CostSpan(now - timedelta(hours=2), now, (row,), now))


def test_dry_run_writes_nothing(make_settings, monkeypatch, tmp_path, capsys):
    seed_today(make_settings, monkeypatch, tmp_path)
    assert __main__.main(["alerts", "--dry-run"]) == 0
    out = capsys.readouterr().out
    assert "API credit at 80 percent [threshold:" in out
    assert "at 50 percent" not in out
    with db.connect(make_settings().db_path) as conn:
        for table in ("alerts", "outbox"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_alerts_needs_dry_run(capsys):
    with pytest.raises(SystemExit):
        __main__.main(["alerts"])


def test_dry_run_with_nothing(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    assert __main__.main(["alerts", "--dry-run"]) == 0
    assert capsys.readouterr().out == "Nothing would fire now.\n"


def test_sync_raises_alerts_after_success_and_failure(live, stub, caplog):
    caplog.set_level(logging.INFO)
    settings = live()
    stub.answer = lambda path, query: (401, {}, {})
    assert sync.run(settings, NOW) == 1
    assert sync.run(settings, NOW + timedelta(hours=24)) == 1

    def ok(path, query):
        if path.endswith("/api_keys"):
            return {"data": [], "has_more": False, "last_id": None}
        return {"data": [], "data_refreshed_at": None, "has_more": False, "next_page": None}

    stub.answer = ok
    assert sync.run(settings, NOW + timedelta(hours=25)) == 0
    with db.connect(settings.db_path) as conn:
        keys = [r[0] for r in conn.execute("SELECT alert_key FROM outbox ORDER BY id")]
    assert keys == ["stale:2026-11-20T12:00:00Z", "recovered:2026-11-20T12:00:00Z"]
    assert "2 notifications wait" in caplog.text


@pytest.mark.parametrize(("status", "code"), [(200, 0), (401, 1)])
def test_a_failure_in_alerts_leaves_the_sync_alone(live, stub, monkeypatch, caplog, status, code):
    def broken(*args):
        raise RuntimeError("made up")

    monkeypatch.setattr(alerts, "record", broken)

    def answer(path, query):
        if status != 200:
            return (status, {}, {})
        if path.endswith("/api_keys"):
            return {"data": [], "has_more": False, "last_id": None}
        return {"data": [], "data_refreshed_at": None, "has_more": False, "next_page": None}

    stub.answer = answer
    settings = live()
    assert sync.run(settings, NOW) == code
    assert "alerts failed" in caplog.text
    with db.connect(settings.db_path) as conn:
        assert conn.execute("SELECT ok FROM sync_log").fetchone()[0] == (status == 200)


def test_version_1_database_is_upgraded(make_settings, monkeypatch):
    path = make_settings().db_path
    with monkeypatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:1])
        with db.connect(path) as conn:
            conn.executemany(  # as the first schema had it
                "INSERT INTO api_keys VALUES (?, ?, ?, '2026-11-20T12:00:00Z')",
                [(key.id, key.name, key.status) for key in KEYS],
            )
            db.log_sync(conn, NOW, NOW)
            conn.execute("INSERT INTO cost_hourly VALUES ('2026-11-02T00:00:00Z','','m',5,5,1)")
    with db.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        for table, rows in (("api_keys", 3), ("sync_log", 1), ("cost_hourly", 1), ("alerts", 0)):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == rows
        assert conn.execute("SELECT count(*) FROM outbox").fetchone()[0] == 0
