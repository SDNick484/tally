"""Cycle history, the CSV export, and the backfill."""

import csv
import io
import multiprocessing
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ADMIN_KEY, fixture

from tally import __main__, db, history, sync
from tally import app as app_module
from tally.admin_api import ApiKey, CostRow, CostSpan
from tally.app import create_app
from tally.cycle import from_text, to_text
from tally.summary import summary

NOW = datetime(2026, 11, 3, 5, 30, tzinfo=UTC)
REFRESHED = "2026-11-03T04:02:11Z"
ALPHA = "apikey_test_alpha"
LAN = {"headers": {"Host": "localhost"}, "environ_base": {"REMOTE_ADDR": "127.0.0.1"}}


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(app_module, "datetime", Clock)


class Api:
    """The stub's answers: ``costs`` maps an hour to cents, for both reports."""

    def __init__(self, stub):
        self.costs = {}
        self.exported = lambda start: True
        self.fail = lambda start, width: None
        stub.answer = self.answer

    def answer(self, path, query):
        if path.endswith("/api_keys"):
            return fixture("api_keys.json")
        start, end = query["starting_at"][0], query["ending_at"][0]
        width = query["time_bucket_width"][0]
        if status := self.fail(start, width):
            return (status, {}, {})
        exported = self.exported(start)
        rows = []
        for hour, cents in self.costs.items():
            if not (exported and start <= hour < end):
                continue
            row = {
                "starting_at": hour,
                "group": {"api_key_id": ALPHA, "model": "claude-haiku-5-5"},
                "cost": {"amount": cents, "list_amount": cents, "currency": "USD", "requests": 1},
            }
            if width == "1d":
                row["starting_at"] = f"{hour[:10]}T00:00:00Z"
                row["group"] |= {"cost_type": "tokens", "token_type": "output_tokens"}
            rows.append(row)
        return {
            "data": rows,
            "data_refreshed_at": REFRESHED if exported else None,
            "has_more": False,
            "next_page": None,
        }


@pytest.fixture
def api(stub):
    return Api(stub)


def ranges(stub, width="1h"):
    return [
        (q["starting_at"][0][:10], q["ending_at"][0][:10])
        for q in stub.queries("/cost")
        if q["time_bucket_width"] == [width]
    ]


def stored(settings, table="cost_hourly", column="hour"):
    with db.connect(settings.db_path) as conn:
        return [row[0] for row in conn.execute(f"SELECT {column} FROM {table} ORDER BY 1")]


def fill(settings, *rows, names=((ALPHA, "logwatch"),)):
    """``rows`` are (hour, key ID, model, micro-USD)."""
    with db.connect(settings.db_path) as conn:
        db.save_api_keys(conn, [ApiKey(key, name, "active") for key, name in names], NOW)
        costs = tuple(CostRow(h, key, model, micro, micro, 2) for h, key, model, micro in rows)
        with db.transaction(conn):
            db.replace_costs(conn, CostSpan(datetime(2020, 1, 1, tzinfo=UTC), NOW, costs, NOW))


def listed(settings, now=NOW):
    with db.connect(settings.db_path) as conn:
        return history.cycles(conn, settings, now)


def get(settings, path, **options):
    return create_app(settings).test_client().get(path, **(options or LAN))


def export(settings, query=""):
    response = get(settings, f"/api/export.csv{query}")
    assert response.status_code == 200
    return list(csv.reader(io.StringIO(response.text, newline="")))


# The backfill.


def test_backfill_reads_oldest_first_and_repeats_safely(api, live, stub, capsys):
    settings = live()
    api.costs = {"2026-09-02T03:00:00Z": "100", "2026-10-05T00:00:00Z": "250"}
    assert sync.backfill(settings, 3, NOW) == 0
    months = [("2026-08-01", "2026-09-01"), ("2026-09-01", "2026-10-01")]
    months.append(("2026-10-01", "2026-11-01"))
    assert ranges(stub) == months
    assert ranges(stub, "1d") == months
    assert capsys.readouterr().out.splitlines() == [
        "2026-08-01 to 2026-08-31: 0 cost rows, 0.00 USD.",
        "2026-09-01 to 2026-09-30: 1 cost rows, 1.00 USD.",
        "2026-10-01 to 2026-10-31: 1 cost rows, 2.50 USD.",
    ]
    rows = stored(settings)
    assert sync.backfill(settings, 3, NOW) == 0
    assert stored(settings) == rows == ["2026-09-02T03:00:00Z", "2026-10-05T00:00:00Z"]
    assert stored(settings, "cost_daily_kind", "day") == ["2026-09-02", "2026-10-05"]
    assert stored(settings, "api_keys", "name")
    assert stored(settings, "sync_log", "id") == []


def test_backfill_leaves_stale_and_alerts_alone(api, live):
    """Old days with a spike raise nothing, neither now nor at the next sync."""
    settings = live(ANOMALY_MIN_USD="0.01", ALERT_THRESHOLDS="1")
    api.costs = {f"2026-10-{day:02d}T00:00:00Z": "10" for day in range(1, 25)}
    api.costs["2026-10-20T00:00:00Z"] = "90000"
    assert sync.backfill(settings, 1, NOW) == 0
    with db.connect(settings.db_path) as conn:
        assert summary(conn, settings, NOW)["stale"] is True
    assert stored(settings, "alerts", "key") == []
    assert sync.run(settings, NOW) == 0
    # The key and its model are remembered, and nothing is raised or queued.
    assert all(key.startswith("new_") for key in stored(settings, "alerts", "key"))
    assert stored(settings, "outbox", "alert_key") == []


@pytest.mark.parametrize(
    ("now", "cycles", "first_range", "left_out"),
    [
        # Before the API's first day.
        (datetime(2026, 3, 10, tzinfo=UTC), 4, ("2026-01-01", "2026-01-15"), 2),
        # More than 365 days back.
        (datetime(2027, 3, 10, 12, tzinfo=UTC), 12, ("2026-03-11", "2026-03-15"), 0),
    ],
)
def test_backfill_clamps(api, live, stub, capsys, now, cycles, first_range, left_out):
    assert sync.backfill(live(CYCLE_DAY="15"), cycles, now) == 0
    assert ranges(stub)[0] == first_range
    assert ranges(stub, "1d")[0] == first_range
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == cycles
    assert sum("left out" in line for line in lines) == left_out
    assert f"Cut: nothing before {first_range[0]} was read" in lines[left_out]
    for query in stub.queries("/cost"):
        assert from_text(query["starting_at"][0]) >= now - timedelta(days=365)


def test_backfill_cycle_day_31(api, live, stub):
    assert sync.backfill(live(CYCLE_DAY="31"), 3, datetime(2026, 5, 2, tzinfo=UTC)) == 0
    assert ranges(stub) == [
        ("2026-01-31", "2026-02-28"),
        ("2026-02-28", "2026-03-31"),
        ("2026-03-31", "2026-04-30"),
    ]


def test_backfill_without_an_export_keeps_rows(api, live, capsys):
    settings = live()
    fill(settings, ("2026-10-05T00:00:00Z", ALPHA, "m", 5))
    api.exported = lambda start: False
    assert sync.backfill(settings, 1, NOW) == 0
    assert "no data from Anthropic" in capsys.readouterr().out
    assert stored(settings) == ["2026-10-05T00:00:00Z"]


def test_backfill_stops_at_the_first_error(api, live, stub, capsys):
    settings = live()
    api.costs = {"2026-08-02T00:00:00Z": "100"}
    api.fail = lambda start, width: 400 if start.startswith("2026-09") else None
    assert sync.backfill(settings, 3, NOW) == 1
    out = capsys.readouterr().out
    assert "2026-09-01 to 2026-09-30: failed: HTTP 400" in out
    assert ADMIN_KEY not in out
    assert [start for start, _ in ranges(stub)] == ["2026-08-01", "2026-09-01"]
    assert stored(settings) == ["2026-08-02T00:00:00Z"]


def test_a_failed_breakdown_keeps_the_hourly_rows(api, live, capsys):
    settings = live()
    api.costs = {"2026-09-02T00:00:00Z": "100", "2026-10-02T00:00:00Z": "100"}
    api.fail = lambda start, width: 400 if width == "1d" and start < "2026-10" else None
    assert sync.backfill(settings, 2, NOW) == 1
    first, second = capsys.readouterr().out.splitlines()
    assert "The cost breakdown failed: HTTP 400" in first
    assert "failed" not in second
    assert len(stored(settings)) == 2
    assert stored(settings, "cost_daily_kind", "day") == ["2026-10-02"]


def test_backfill_with_a_bad_key(live, stub, capsys):
    stub.answer = lambda path, query: (401, {}, {})
    assert sync.backfill(live(), 1, NOW) == 1
    assert "Admin key" in capsys.readouterr().out


def _hold_lock(path, held, release):
    with db.file_lock(path):
        held.set()
        release.wait(30)


def test_backfill_does_not_run_beside_a_sync(live, stub, capsys):
    settings = live()
    context = multiprocessing.get_context("spawn")
    held, release = context.Event(), context.Event()
    holder = context.Process(
        target=_hold_lock, args=(settings.data_dir / "sync.lock", held, release)
    )
    holder.start()
    try:
        assert held.wait(30)
        assert sync.backfill(settings, 1, NOW) == 1
        assert capsys.readouterr().out == "Another sync is running; try again in a few minutes.\n"
        assert stub.requests == []
    finally:
        release.set()
        holder.join()


def test_backfill_not_configured(make_settings, capsys):
    assert sync.backfill(make_settings(), 1, NOW) == 1
    assert "ANTHROPIC_ADMIN_KEY" in capsys.readouterr().out


def test_command_line(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ANTHROPIC_ADMIN_KEY", raising=False)
    assert __main__.main(["backfill", "--cycles", "12"]) == 1
    for bad in ([], ["--cycles", "0"], ["--cycles", "13"], ["--cycles", "x"]):
        with pytest.raises(SystemExit):
            __main__.main(["backfill", *bad])


# The history.


def test_history(make_settings):
    settings = make_settings(CREDIT_USD="10")
    fill(
        settings,
        ("2026-08-20T00:00:00Z", ALPHA, "m", 4_000_000),
        ("2026-10-01T00:00:00Z", ALPHA, "m", 12_000_000),
        ("2026-10-02T00:00:00Z", "apikey_test_b", "m", 3_000_000),
        ("2026-10-02T00:00:00Z", "apikey_test_c", "m", 2_000_000),
        ("2026-10-02T00:00:00Z", "", "m", 1_000_000),
        ("2026-11-01T00:00:00Z", ALPHA, "m", 1_000_000),
    )
    current, october, september, august = listed(settings)
    assert (current["current"], current["change"], current["spent"]) == (True, None, 1_000_000)
    assert (october["change"], october["spent"], october["note"]) == (18_000_000, 18_000_000, None)
    assert [a["name"] for a in october["top"]] == ["logwatch", "apikey_test_b", "apikey_test_c"]
    assert (september["spent"], september["note"]) == (0, "No stored spend.")
    assert september["change"] == -4_000_000
    assert august["change"] is None
    assert august["note"] == "May be partial: the stored spend starts on 20 August 2026."

    text = " ".join(get(settings, "/history").text.split())
    assert "Current cycle, partial." in text
    assert "Current credit" in text
    assert "may have been different in the past" in text
    assert "9.00 unused so far" in text
    assert "8.00 over" in text
    assert "+18.00" in text
    assert "-4.00" in text
    assert "<code>apikey_test_b</code> 3.00" in text
    assert 'href="api/export.csv?cycle=2026-10-01"' in text
    assert "<script" not in text
    assert " style=" not in text
    assert text.index("1 November 2026") < text.index("1 August 2026")


def test_a_cycle_from_before_the_api_is_partial(make_settings):
    settings = make_settings(CYCLE_DAY="15")
    fill(settings, ("2026-01-01T00:00:00Z", ALPHA, "m", 1))
    oldest = listed(settings, datetime(2026, 1, 2, tzinfo=UTC))[-1]
    assert oldest["note"] == "Current cycle, partial."
    oldest = listed(settings, datetime(2026, 2, 1, tzinfo=UTC))[-1]
    assert oldest["note"] == "Partial: there is no cost data before 1 January 2026."


def test_history_cycle_day_31(make_settings):
    settings = make_settings(CYCLE_DAY="31")
    fill(settings, ("2026-01-31T00:00:00Z", ALPHA, "m", 1))
    found = listed(settings, datetime(2026, 4, 30, tzinfo=UTC))
    assert [(str(c["first_day"]), str(c["last_day"])) for c in found] == [
        ("2026-04-30", "2026-05-30"),
        ("2026-03-31", "2026-04-29"),
        ("2026-02-28", "2026-03-30"),
        ("2026-01-31", "2026-02-27"),
    ]
    assert found[-1]["note"] is None


def test_empty_history(make_settings):
    settings = make_settings()
    assert listed(settings) == []
    response = get(settings, "/history")
    assert response.status_code == 200
    assert "No spend is stored yet." in response.text


@pytest.mark.parametrize("path", ["/history", "/api/export.csv"])
def test_access(make_settings, path):
    outside = {"headers": {"Host": "tally.example.com"}, "environ_base": LAN["environ_base"]}
    assert get(make_settings(), path, **outside).status_code == 403
    assert get(make_settings(), path).status_code == 200


def test_the_main_page_links_to_it(make_settings):
    assert 'href="history"' in get(make_settings(ANTHROPIC_ADMIN_KEY="made-up"), "/").text


# The export.


def test_export(make_settings):
    settings = make_settings(TZ="America/New_York")
    fill(
        settings,
        ("2026-10-02T03:00:00Z", ALPHA, "m", 1),
        ("2026-10-02T03:00:00Z", "apikey_test_b", "", 2_500_000),
        ("2026-10-01T05:00:00Z", ALPHA, "m", 2),
        ("2026-11-02T06:00:00Z", ALPHA, "m", 7),
    )
    assert export(settings, "?cycle=2026-10-17") == [
        ["date", "app", "model", "usd", "requests"],
        ["2026-10-01", "apikey_test_b", "(no model)", "2.500000", "2"],
        ["2026-10-01", "logwatch", "m", "0.000003", "4"],
    ]
    assert export(settings)[1:] == [["2026-11-02", "logwatch", "m", "0.000007", "2"]]

    response = get(settings, "/api/export.csv?cycle=2026-10-31")
    assert response.headers["Content-Type"] == "text/csv; charset=utf-8"
    assert response.headers["Content-Disposition"] == 'attachment; filename="tally-2026-10-01.csv"'
    assert response.headers["X-Content-Type-Options"] == "nosniff"


@pytest.mark.parametrize(
    "query",
    [
        "cycle=",
        "cycle=2026-10",
        "cycle=20261001",
        "cycle=2026-W40-1",
        "cycle=2026-02-30",
        "cycle=2026-10-01T00:00",
        "cycle=2026-10-01%0A",
        "cycle=0001-01-01",
        "cycle=9999-12-31",
        "cycle=%D9%A2%D9%A0%D9%A2%D9%A6-10-01",
        "cycle=2026-10-01&cycle=2026-09-01",
    ],
)
def test_a_bad_cycle_is_refused(make_settings, query):
    for tz in ("UTC", "Pacific/Auckland"):
        assert get(make_settings(TZ=tz), f"/api/export.csv?{query}").status_code == 400


@pytest.mark.parametrize("start", ["=", "+", "-", "@", "\t", "\r"])
def test_formulas_are_escaped(make_settings, start):
    settings = make_settings()
    name = f'{start}cmd("a,b")'
    hour = to_text(datetime(2026, 11, 1, tzinfo=UTC))
    fill(settings, (hour, ALPHA, name, -1), names=((ALPHA, name),))
    assert export(settings)[1] == ["2026-11-01", f"'{name}", f"'{name}", "-0.000001", "2"]
