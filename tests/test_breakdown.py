"""What each app's money buys: the request, the table, the sync step, and the shares."""

import re
import sqlite3
from datetime import UTC, datetime, timedelta

import pytest
from conftest import fixture

from tally import admin_api, db, page, sync
from tally.admin_api import AdminApiError, ApiKey, CostRow, CostSpan, KindRow, cost_breakdown_rows
from tally.app import create_app
from tally.cycle import from_text, to_text
from tally.summary import shares, summary

NOW = datetime(2026, 11, 3, 5, 30, tzinfo=UTC)
TODAY = datetime(2026, 11, 3, tzinfo=UTC)
START = datetime(2026, 11, 1, tzinfo=UTC)
REFRESHED = "2026-11-03T04:02:11Z"
EMPTY = {"data": [], "data_refreshed_at": REFRESHED, "has_more": False, "next_page": None}
ROW = fixture("cost_breakdown.json")["data"][0]
ALPHA = "apikey_test_alpha"


class Api:
    """The stub's three answers. ``breakdown`` is a body, or a (status, body, headers) tuple."""

    def __init__(self, stub):
        self.breakdown = fixture("cost_breakdown.json")
        stub.answer = self.answer

    def answer(self, path, query):
        if path.endswith("/api_keys"):
            return fixture("api_keys.json")
        if query["time_bucket_width"] == ["1h"]:
            hourly = fixture("cost_page_2.json")
            return {**hourly, "data": [], "has_more": False}
        if isinstance(self.breakdown, tuple):
            return self.breakdown
        start, end = query["starting_at"][0], query["ending_at"][0]
        rows = [r for r in self.breakdown["data"] if start <= r["starting_at"] < end]
        return {**self.breakdown, "data": rows}


@pytest.fixture
def api(stub):
    return Api(stub)


def daily_queries(stub):
    return [q for q in stub.queries("/cost") if q["time_bucket_width"] == ["1d"]]


def ranges(stub):
    return [(q["starting_at"][0][:10], q["ending_at"][0][:10]) for q in daily_queries(stub)]


def stored(settings):
    with db.connect(settings.db_path) as conn:
        rows = conn.execute("SELECT * FROM cost_daily_kind ORDER BY day, api_key_id, kind")
        return [tuple(row) for row in rows]


def last_sync_ok(settings):
    with db.connect(settings.db_path) as conn:
        return conn.execute("SELECT ok FROM sync_log ORDER BY id DESC").fetchone()[0]


def test_the_request(stub, live):
    stub.script(EMPTY)
    [span] = cost_breakdown_rows(live(), START + timedelta(hours=4), NOW)
    # Both ends are whole UTC days, as the API rounds them.
    assert (span.starting_at, span.ending_at) == (START, TODAY)
    assert stub.queries("/analytics/cost") == [
        {
            "starting_at": ["2026-11-01T00:00:00Z"],
            "ending_at": ["2026-11-03T00:00:00Z"],
            "time_bucket_width": ["1d"],
            "group_by[]": ["api_key_id", "model", "cost_type", "token_type"],
            "order_by": ["time"],
            "limit": ["1000"],
        }
    ]


def test_each_kind_is_stored(api, live):
    settings = live()
    assert sync.run(settings, NOW) == 0
    kinds = {(key, kind): micro for _, key, _, kind, micro in stored(settings)}
    assert kinds == {
        (ALPHA, "uncached_input_tokens"): 4_000_000,
        (ALPHA, "cache_creation.ephemeral_5m_input_tokens"): 1_500_000,
        (ALPHA, "cache_creation.ephemeral_1h_input_tokens"): 500_000,
        (ALPHA, "cache_read_input_tokens"): 1_000_000,
        (ALPHA, "output_tokens"): 2_500_000,
        (ALPHA, "web_search"): 500_000,
        (ALPHA, "code_execution"): 123_457,
        ("", "session_usage"): 10_000,
        ("apikey_test_beta", "something_new"): 70_000,
    }


def test_it_follows_pages_and_restarts_on_an_expired_cursor(stub, live):
    one = {**EMPTY, "data": [ROW], "has_more": True, "next_page": "two"}
    two = {**EMPTY, "data": [ROW]}
    stub.script(one, (410, {}, {}), one, two)
    [span] = cost_breakdown_rows(live(), START, TODAY)
    assert len(span.rows) == 2


def test_a_cycle_of_32_utc_days_is_split(api, live, stub):
    """In London, 15 October to 15 November starts an hour before a UTC midnight and ends
    on one."""
    settings = live(TZ="Europe/London", CYCLE_DAY="15")
    api.breakdown = EMPTY
    assert sync.run(settings, datetime(2026, 11, 16, 12, tzinfo=UTC)) == 0
    assert ranges(stub) == [
        ("2026-11-15", "2026-11-16"),
        ("2026-10-14", "2026-11-14"),
        ("2026-11-14", "2026-11-15"),
    ]
    for query in daily_queries(stub):
        length = from_text(query["ending_at"][0]) - from_text(query["starting_at"][0])
        assert length <= timedelta(days=31)


def test_complete_days_only_and_the_previous_cycle_once_a_day(api, live, stub):
    settings = live()

    def run(now):
        stub.requests.clear()
        assert sync.run(settings, now) == 0
        return ranges(stub)

    previous = ("2026-10-01", "2026-11-01")
    assert run(NOW) == [("2026-11-01", "2026-11-03"), previous]
    assert run(NOW + timedelta(hours=1)) == [("2026-11-01", "2026-11-03")]
    # On a cycle's first day there is no complete day of it yet.
    assert run(datetime(2026, 12, 1, 9, tzinfo=UTC)) == [("2026-11-01", "2026-12-01")]


def test_replaces_the_range_and_keeps_it_without_an_export(api, live):
    settings = live()
    sync.run(settings, NOW)
    before = stored(settings)
    api.breakdown = {**EMPTY, "data_refreshed_at": None}
    assert sync.run(settings, NOW) == 0
    assert stored(settings) == before
    api.breakdown = {**EMPTY, "data": [ROW]}
    assert sync.run(settings, NOW) == 0
    assert stored(settings) == [
        ("2026-11-02", ALPHA, "claude-haiku-5-5", "uncached_input_tokens", 4_000_000)
    ]


@pytest.mark.parametrize(
    "answer",
    [
        (500, {}, {}),
        {**EMPTY, "data": [{**ROW, "cost": {**ROW["cost"], "currency": "EUR"}}]},
        {**EMPTY, "data": [{**ROW, "group": {}}]},
        {**EMPTY, "data": [ROW, ROW]},  # the same day, key, model, and kind twice
    ],
)
def test_a_failure_leaves_the_sync_successful(api, live, caplog, answer):
    settings = live()
    sync.run(settings, NOW)
    before = stored(settings)
    with db.connect(settings.db_path) as conn:
        hourly = CostRow(to_text(START), ALPHA, "claude-haiku-5-5", 5, 5, 1)
        db.replace_costs(conn, CostSpan(START, NOW, (hourly,), NOW))
    if isinstance(answer, dict):
        answer = (200, answer, {})
    api.breakdown = answer
    caplog.clear()
    # The hourly answer is empty, so this empties cost_hourly by the main sync's own rule.
    assert sync.run(settings, NOW) == 0
    assert last_sync_ok(settings) == 1
    assert stored(settings) == before
    assert "the cost breakdown failed" in caplog.text


def test_alerts_come_before_the_breakdown(api, live, monkeypatch, caplog):
    order = []
    monkeypatch.setattr(sync, "_alert", lambda *args: order.append("alerts"))

    def broken(*args):
        order.append("breakdown")
        raise sqlite3.OperationalError("made up")

    monkeypatch.setattr(admin_api, "cost_breakdown_rows", broken)
    assert sync.run(live(), NOW) == 0
    assert order == ["alerts", "breakdown"]
    assert "the cost breakdown failed" in caplog.text


def test_not_asked_for_when_the_sync_failed(stub, live):
    stub.answer = lambda path, query: (401, {}, {})
    assert sync.run(live(), NOW) == 1
    assert daily_queries(stub) == []


def test_a_bad_answer_is_an_admin_api_error(stub, live):
    stub.script({**EMPTY, "data": [{**ROW, "starting_at": "2026-10-31T00:00:00Z"}]})
    with pytest.raises(AdminApiError, match="outside the requested range"):
        cost_breakdown_rows(live(), START, TODAY)


def test_version_2_database_is_upgraded(make_settings, monkeypatch):
    path = make_settings().db_path
    with monkeypatch.context() as patch:
        patch.setattr(db, "MIGRATIONS", db.MIGRATIONS[:2])
        with db.connect(path) as conn:
            db.log_sync(conn, NOW, NOW)
    with db.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == len(db.MIGRATIONS)
        assert conn.execute("SELECT count(*) FROM cost_daily_kind").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM sync_log").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("amounts", "whole", "parts"),
    [
        ([1, 1, 1], 100, [34, 33, 33]),
        ([1, 1, 1], 10_000, [3334, 3333, 3333]),
        ([995, 4, 1], 100, [100, 0, 0]),
        ([1] * 7, 100, [15, 15, 14, 14, 14, 14, 14]),
        ([0, 0], 100, [0, 0]),
        ([], 100, []),
    ],
)
def test_shares_add_up(amounts, whole, parts):
    assert shares(amounts, whole) == parts


def fill(settings, kinds, spend=(("apikey_test_alpha", 9_000_000),)):
    """``kinds`` maps (key, kind) to micro-USD, all on 2 November."""
    with db.connect(settings.db_path) as conn:
        keys = [
            ApiKey(ALPHA, "logwatch", "active"),
            ApiKey("apikey_test_beta", "matinee", "active"),
        ]
        db.save_api_keys(conn, keys, NOW)
        hourly = tuple(CostRow(to_text(START), key, "m", micro, micro, 1) for key, micro in spend)
        db.replace_costs(conn, CostSpan(START, NOW, hourly, NOW))
        rows = tuple(
            KindRow("2026-11-02", key, "m", kind, micro) for (key, kind), micro in kinds.items()
        )
        db.replace_kinds(conn, CostSpan(START, TODAY, rows, NOW))
        db.log_sync(conn, NOW, NOW, data_refreshed_at=NOW)
        return summary(conn, settings, NOW)


def test_summary_shares(make_settings):
    data = fill(
        make_settings(),
        {
            (ALPHA, "something_new"): 1,
            (ALPHA, "output_tokens"): 1,
            (ALPHA, "uncached_input_tokens"): 1,
            (ALPHA, "cache_read_input_tokens"): 0,
        },
        spend=(("apikey_test_alpha", 9_000_000), ("apikey_test_beta", 1_000_000)),
    )
    apps = {group["name"]: group for group in data["by_app"]}
    assert apps["logwatch"]["kinds"] == [
        {"kind": "uncached_input_tokens", "share": 0.3334},
        {"kind": "output_tokens", "share": 0.3333},
        {"kind": "something_new", "share": 0.3333},
    ]
    assert apps["matinee"]["kinds"] == apps["unattributed"]["kinds"] == []
    # The cycle's spend comes from the hourly ledger alone.
    assert data["spent_micro_usd"] == 10_000_000


def test_only_the_cycles_utc_days_count(make_settings):
    settings = make_settings()
    with db.connect(settings.db_path) as conn:
        rows = tuple(
            KindRow(day, ALPHA, "m", kind, 5)
            for day, kind in (("2026-10-31", "web_search"), ("2026-11-01", "output_tokens"))
        )
        db.replace_kinds(conn, CostSpan(START - timedelta(days=1), TODAY, rows, NOW))
        db.replace_costs(
            conn, CostSpan(START, NOW, (CostRow(to_text(START), ALPHA, "m", 5, 5, 1),), NOW)
        )
        current = summary(conn, settings, NOW)["by_app"][0]["kinds"]
        previous = summary(conn, settings, NOW, "previous")["by_app"]
    assert current == [{"kind": "output_tokens", "share": 1.0}]
    assert [group["kinds"] for group in previous] == [[]]  # no hourly spend then


def render(settings, data):
    with create_app(settings).test_request_context():
        text = " ".join(page.render(data, settings, NOW, set()).split())
    section = text.split("What the money buys</h2>")[1].split("</section>")[0]
    assert "style=" not in section
    return section


def test_page(make_settings):
    settings = make_settings(ANTHROPIC_ADMIN_KEY="made-up")
    data = fill(
        settings,
        {
            (ALPHA, "uncached_input_tokens"): 3_000,
            (ALPHA, "cache_creation.ephemeral_5m_input_tokens"): 1_500,
            (ALPHA, "cache_creation.ephemeral_1h_input_tokens"): 1_500,
            (ALPHA, "output_tokens"): 3_980,
            (ALPHA, "code_execution"): 10,
            (ALPHA, "<new>"): 10,
        },
        spend=(("apikey_test_alpha", 9_000_000), ("apikey_test_beta", 1_000_000)),
    )
    section = render(settings, data)
    assert "complete UTC days before today" in section
    # The two cache write lifetimes are one segment, and the two unlisted kinds another.
    assert "fresh input 30%, cache writes 30%, output 40%, other less than 1%" in section
    assert re.findall(r'class="w-(\d+) kind-([a-z-]+)"', section) == [
        ("30", "input"),
        ("30", "cache-write"),
        ("40", "output"),
    ]
    legend = section.split('class="legend">')[1].split("</ul>")[0]
    assert re.findall(r"swatch kind-([a-z-]+)", legend) == [
        "input",
        "cache-write",
        "output",
        "other",
    ]
    assert re.search(r"<h3>matinee</h3> <p class=\"muted\">No breakdown yet.</p>", section)
    assert "unattributed" not in section  # nothing spent and nothing to show


def test_page_widths_never_pass_100(make_settings):
    settings = make_settings(ANTHROPIC_ADMIN_KEY="made-up")
    kinds = ("uncached_input_tokens", "cache_read_input_tokens", "output_tokens")
    section = render(settings, fill(settings, {(ALPHA, kind): 1 for kind in kinds}))
    assert sum(int(w) for w in re.findall(r'class="w-(\d+) kind-', section)) == 100


def test_page_with_nothing_yet(make_settings):
    settings = make_settings(ANTHROPIC_ADMIN_KEY="made-up")
    section = render(settings, fill(settings, {}, spend=()))
    assert "No breakdown yet." in section and 'class="legend"' not in section


def test_the_mcp_tool_includes_kinds(make_settings):
    settings = make_settings(MCP_TOKEN="made-up-token")
    now = datetime.now(UTC)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    start = today.replace(day=1)
    with db.connect(settings.db_path) as conn:
        hourly = CostRow(to_text(start), ALPHA, "m", 5, 5, 1)
        db.replace_costs(conn, CostSpan(start, now, (hourly,), now))
        kind = KindRow(to_text(start)[:10], ALPHA, "m", "odd\nkind", 5)
        db.replace_kinds(conn, CostSpan(start, start + timedelta(days=1), (kind,), now))
    call = {"jsonrpc": "2.0", "id": 1, "method": "tools/call"}
    response = (
        create_app(settings)
        .test_client()
        .post(
            "/mcp",
            json={**call, "params": {"name": "get_fleet_spend"}},
            headers={"Authorization": "Bearer made-up-token"},
        )
    )
    apps = response.json["result"]["structuredContent"]["by_app"]
    assert apps[0]["kinds"] == [{"kind": "odd kind", "share": 1.0}]
