import multiprocessing
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest
from conftest import ADMIN_KEY, fixture

from tally import __main__, db, sync
from tally.cycle import cycle_bounds, from_text, previous_cycle_bounds, to_text

NOW = datetime(2026, 11, 3, 5, 30, tzinfo=UTC)
REFRESHED = "2026-11-03T04:02:11Z"


class Ledger:
    """What the stub API currently holds: hour -> cents, or None for "no export yet"."""

    def __init__(self, stub):
        self.costs = {}
        self.refreshed = lambda start: REFRESHED
        self.fail = None
        stub.answer = self.answer

    def answer(self, path, query):
        if path.endswith("/api_keys"):
            return fixture("api_keys.json")
        if self.fail:
            return (self.fail, {}, {})
        start, end = query["starting_at"][0], query["ending_at"][0]
        if query["time_bucket_width"] == ["1d"]:  # the breakdown: see test_breakdown.py
            return {"data": [], "data_refreshed_at": None, "has_more": False}
        refreshed = self.refreshed(start)
        rows = [
            {
                "starting_at": hour,
                "group": {"api_key_id": "apikey_test_alpha", "model": "claude-haiku-5-5"},
                "cost": {
                    "amount": cents,
                    "list_amount": cents,
                    "currency": "USD",
                    "requests": 1,
                },
            }
            for hour, cents in self.costs.items()
            if refreshed and start <= hour < end
        ]
        return {"data": rows, "data_refreshed_at": refreshed, "has_more": False, "next_page": None}


@pytest.fixture
def ledger(stub):
    return Ledger(stub)


def stored(settings):
    with db.connect(settings.db_path) as conn:
        rows = conn.execute("SELECT hour, micro_usd FROM cost_hourly ORDER BY hour")
        return {row["hour"]: row["micro_usd"] for row in rows}


def sync_log(settings):
    with db.connect(settings.db_path) as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM sync_log ORDER BY id")]


def hourly_starts(stub):
    return [
        query["starting_at"][0][:10]
        for query in stub.queries("/cost")
        if query["time_bucket_width"] == ["1h"]
    ]


def test_replaces_the_range(ledger, live):
    settings = live()
    ledger.costs = {"2026-11-01T00:00:00Z": "100", "2026-11-02T00:00:00Z": "200"}
    assert sync.run(settings, NOW) == 0
    ledger.costs = {"2026-11-02T00:00:00Z": "300", "2026-11-03T00:00:00Z": "1"}
    assert sync.run(settings, NOW) == 0
    assert stored(settings) == {"2026-11-02T00:00:00Z": 3_000_000, "2026-11-03T00:00:00Z": 10_000}

    entry = sync_log(settings)[-1]
    assert (entry["ok"], entry["error"], entry["rows"]) == (1, None, 2)
    assert entry["data_refreshed_at"] == REFRESHED
    with db.connect(settings.db_path) as conn:
        names = dict(conn.execute("SELECT name, status FROM api_keys").fetchall())
    assert names["shared"] == "archived"


def test_failed_sync_keeps_costs(ledger, live):
    settings = live()
    ledger.costs = {"2026-11-01T00:00:00Z": "100"}
    sync.run(settings, NOW)
    ledger.fail = 401
    assert sync.run(settings, NOW) == 1
    assert stored(settings) == {"2026-11-01T00:00:00Z": 1_000_000}
    entry = sync_log(settings)[-1]
    assert entry["ok"] == 0
    assert "Admin key" in entry["error"]
    assert ADMIN_KEY not in entry["error"]


def test_no_export_keeps_costs(ledger, live):
    settings = live()
    ledger.costs = {"2026-11-01T00:00:00Z": "100"}
    sync.run(settings, NOW)
    ledger.refreshed = lambda start: None
    assert sync.run(settings, NOW) == 0
    assert stored(settings) == {"2026-11-01T00:00:00Z": 1_000_000}
    assert sync_log(settings)[-1]["data_refreshed_at"] is None


def test_cycle_longer_than_31_days(ledger, live, stub):
    """15 October to 15 November holds the extra hour of the autumn clock change."""
    settings = live(TZ="America/New_York", CYCLE_DAY="15")
    now = datetime(2026, 11, 15, 4, 59, tzinfo=UTC)  # the cycle's last hour
    ledger.costs = {"2026-10-15T04:00:00Z": "100", "2026-11-15T04:00:00Z": "200"}
    assert sync.run(settings, now) == 0
    later = datetime(2026, 11, 15, 5, 30, tzinfo=UTC)  # the next cycle has begun
    with db.connect(settings.db_path) as conn:
        conn.execute("DELETE FROM sync_log")  # so the previous cycle is read again
    assert sync.run(settings, later) == 0
    assert stored(settings) == {
        "2026-10-15T04:00:00Z": 1_000_000,
        "2026-11-15T04:00:00Z": 2_000_000,
    }

    # Only the first part has an export: the second part's stored rows stay.
    ledger.costs = {}
    ledger.refreshed = lambda start: REFRESHED if start < "2026-11-15" else None
    with db.connect(settings.db_path) as conn:
        conn.execute("DELETE FROM sync_log")
    assert sync.run(settings, later) == 0
    assert stored(settings) == {"2026-11-15T04:00:00Z": 2_000_000}

    for query in stub.queries("/cost"):
        length = from_text(query["ending_at"][0]) - from_text(query["starting_at"][0])
        assert length.total_seconds() <= 31 * 86400


def test_previous_cycle_once_a_day(ledger, live, stub):
    settings = live()

    def starts(now):
        stub.requests.clear()
        sync.run(settings, now)
        return hourly_starts(stub)

    ledger.fail = 401
    starts(datetime(2026, 11, 3, 0, 5, tzinfo=UTC))
    ledger.fail = None
    both = ["2026-11-01", "2026-10-01"]
    assert starts(datetime(2026, 11, 3, 1, 5, tzinfo=UTC)) == both  # the first to succeed
    assert starts(datetime(2026, 11, 3, 2, 5, tzinfo=UTC)) == ["2026-11-01"]
    assert starts(datetime(2026, 11, 4, 0, 5, tzinfo=UTC)) == both


def test_first_hour_of_a_cycle(ledger, live, stub):
    """There is no complete hour to ask for yet, only the previous cycle."""
    assert sync.run(live(), datetime(2026, 11, 1, 0, 5, tzinfo=UTC)) == 0
    assert hourly_starts(stub) == ["2026-10-01"]


def _hold_lock(path, held, release):
    with db.file_lock(path):
        held.set()
        release.wait(30)


def test_second_sync_steps_aside(ledger, live, stub, caplog):
    caplog.set_level("INFO")
    settings = live()
    context = multiprocessing.get_context("spawn")
    held, release = context.Event(), context.Event()
    holder = context.Process(
        target=_hold_lock, args=(settings.data_dir / "sync.lock", held, release)
    )
    holder.start()
    try:
        assert held.wait(30)
        assert sync.run(settings, NOW) == 0
        assert "another sync is running" in caplog.text
        assert stub.requests == []
    finally:
        release.set()
        holder.join()
    assert sync.run(settings, NOW) == 0
    assert stub.requests


def test_not_configured(make_settings, caplog):
    assert sync.run(make_settings()) != 0
    assert len(caplog.records) == 1
    assert "ANTHROPIC_ADMIN_KEY" in caplog.text


def test_command_line(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_ADMIN_KEY", raising=False)
    assert __main__.main(["sync"]) == 1
    monkeypatch.setenv("CYCLE_DAY", "32")
    assert __main__.main(["sync"]) == 2


def test_sync_log_is_trimmed(make_settings):
    with db.connect(make_settings().db_path) as conn:
        for _ in range(db.SYNC_LOG_ROWS + 5):
            db.log_sync(conn, NOW, NOW)
        count, oldest = conn.execute("SELECT count(*), min(id) FROM sync_log").fetchone()
    assert (count, oldest) == (500, 6)


def test_database_files(make_settings):
    path = make_settings().db_path
    with db.connect(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        db.log_sync(conn, NOW, NOW)
        for suffix in ("", "-wal", "-shm"):
            assert path.with_name(path.name + suffix).stat().st_mode & 0o777 == 0o600
        # A page load can read while a sync is writing.
        with db.transaction(conn), db.connect(path) as reader:
            assert reader.execute("SELECT count(*) FROM sync_log").fetchone()[0] == 1


def test_migrations_run_from_the_stored_version(make_settings, monkeypatch):
    path = make_settings().db_path
    with db.connect(path) as conn:
        db.log_sync(conn, NOW, NOW)
    monkeypatch.setattr(db, "MIGRATIONS", (*db.MIGRATIONS, ("CREATE TABLE added (id INTEGER)",)))
    with db.connect(path) as conn:
        assert conn.execute("SELECT count(*) FROM added").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sync_log").fetchone()[0] == 1


def utc(*parts):
    return datetime(*parts, tzinfo=UTC)


@pytest.mark.parametrize(
    ("day", "now", "start", "end"),
    [
        (1, utc(2027, 2, 10), utc(2027, 2, 1), utc(2027, 3, 1)),
        (1, utc(2027, 1, 1), utc(2027, 1, 1), utc(2027, 2, 1)),
        (15, utc(2027, 2, 14, 23, 59), utc(2027, 1, 15), utc(2027, 2, 15)),
        (15, utc(2027, 2, 15), utc(2027, 2, 15), utc(2027, 3, 15)),
        (31, utc(2027, 2, 27), utc(2027, 1, 31), utc(2027, 2, 28)),
        (31, utc(2027, 2, 28), utc(2027, 2, 28), utc(2027, 3, 31)),
        (31, utc(2027, 3, 30), utc(2027, 2, 28), utc(2027, 3, 31)),
        (31, utc(2028, 2, 29), utc(2028, 2, 29), utc(2028, 3, 31)),
        (31, utc(2026, 12, 31), utc(2026, 12, 31), utc(2027, 1, 31)),
    ],
)
def test_cycle_bounds(day, now, start, end):
    assert cycle_bounds(now, day, UTC) == (start, end)


def test_cycle_bounds_follow_the_time_zone():
    zone = ZoneInfo("America/New_York")
    assert cycle_bounds(utc(2026, 11, 1, 3), 1, zone) == (utc(2026, 10, 1, 4), utc(2026, 11, 1, 4))
    assert cycle_bounds(utc(2026, 11, 1, 4), 1, zone) == (utc(2026, 11, 1, 4), utc(2026, 12, 1, 5))


def test_previous_cycle_bounds():
    assert previous_cycle_bounds(utc(2027, 3, 1), 31, UTC) == (utc(2027, 1, 31), utc(2027, 2, 28))


def test_text_form_sorts_by_time():
    assert to_text(from_text("2026-11-01T01:00:00+01:00")) == "2026-11-01T00:00:00Z"
