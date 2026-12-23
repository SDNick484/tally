from datetime import UTC, datetime, timedelta

import pytest

from tally import db
from tally.admin_api import ApiKey, CostRow, CostSpan
from tally.summary import as_text, printable, summary, usd

START = datetime(2026, 11, 1, tzinfo=UTC)
NOW = datetime(2026, 11, 11, 6, tzinfo=UTC)
KEYS = [
    ApiKey("apikey_test_alpha", "logwatch", "active"),
    ApiKey("apikey_test_beta", "cookbooks", "active"),
    ApiKey("apikey_test_gamma", "cookbooks-ask", "archived"),
]


def cost(hour, key, model, micro, requests=1):
    return CostRow(hour, key, model, micro, micro, requests)


@pytest.fixture
def report(make_settings):
    """Summarize a ledger holding the given rows."""

    def make(*rows, now=NOW, refreshed=NOW, synced=NOW, error=None, **env):
        settings = make_settings(**env)
        with db.connect(settings.db_path) as conn:
            db.save_api_keys(conn, KEYS, now)
            db.replace_costs(conn, CostSpan(START, NOW, rows, refreshed))
            if synced:
                db.log_sync(conn, synced, synced, data_refreshed_at=refreshed)
            if error:
                db.log_sync(conn, now, now, error=error)
            return summary(conn, settings, now)

    return make


def test_totals(report):
    data = report(
        cost("2026-10-31T23:00:00Z", "apikey_test_alpha", "claude-haiku-5-5", 9_000_000),
        cost("2026-11-01T00:00:00Z", "apikey_test_alpha", "claude-haiku-5-5", 30_000_000, 4),
        cost("2026-11-02T00:00:00Z", "apikey_test_alpha", "", 10_004_999),
        ANTHROPIC_ADMIN_KEY="made-up",
        CREDIT_USD="25.50",
    )
    assert data["configured"] is True
    assert data["cycle_start"] == "2026-11-01T00:00:00+00:00"
    assert data["cycle_end"] == "2026-12-01T00:00:00+00:00"
    assert (data["credit_usd"], data["credit_micro_usd"]) == ("25.50", 25_500_000)
    assert (data["spent_usd"], data["spent_micro_usd"]) == ("40.00", 40_004_999)
    assert (data["remaining_usd"], data["remaining_micro_usd"]) == ("-14.50", -14_504_999)
    assert [(m["name"], m["requests"]) for m in data["by_model"]] == [
        ("claude-haiku-5-5", 4),
        ("(no model)", 1),
    ]


def test_apps(report):
    hour = "2026-11-01T00:00:00Z"
    data = report(
        cost(hour, "apikey_test_alpha", "a", 10_000),
        cost(hour, "apikey_test_beta", "a", 20_000, 2),
        cost(hour, "apikey_test_gamma", "a", 30_000, 3),
        cost(hour, "apikey_test_unknown", "a", 40_000),
        APP_ALIASES="cookbooks-ask=cookbooks, Logwatch=other",
    )
    assert data["by_app"] == [
        {
            "name": "cookbooks",
            "usd": "0.05",
            "micro_usd": 50_000,
            "requests": 5,
            "share": 0.5,
            "budget_usd": None,
            "budget_micro_usd": None,
            "budget_used": None,
            "kinds": [],
        },
        {
            "name": "apikey_test_unknown",
            "usd": "0.04",
            "micro_usd": 40_000,
            "requests": 1,
            "share": 0.4,
            "budget_usd": None,
            "budget_micro_usd": None,
            "budget_used": None,
            "kinds": [],
        },
        {
            "name": "logwatch",
            "usd": "0.01",
            "micro_usd": 10_000,
            "requests": 1,
            "share": 0.1,
            "budget_usd": None,
            "budget_micro_usd": None,
            "budget_used": None,
            "kinds": [],
        },
        {
            "name": "unattributed",
            "usd": "0.00",
            "micro_usd": 0,
            "requests": 0,
            "share": 0.0,
            "budget_usd": None,
            "budget_micro_usd": None,
            "budget_used": None,
            "kinds": [],
        },
    ]


def test_empty_ledger(report):
    data = report(synced=None)
    assert [app["name"] for app in data["by_app"]] == ["unattributed"]
    assert data["spent_usd"] == "0.00"
    assert data["last_sync_at"] is data["last_sync_ok"] is data["last_sync_error"] is None
    assert data["data_refreshed_at"] is data["projected_usd"] is None
    assert data["stale"] is True
    assert data["configured"] is False
    text = as_text(data)
    assert "not configured" in text
    assert "never" in text


def test_days_are_local_and_zero_filled(report):
    data = report(
        cost("2026-11-01T05:00:00Z", "", "a", 10_000),  # 00:00 EST, after the clock change
        cost("2026-11-03T04:00:00Z", "", "a", 20_000),  # 23:00 on the 2nd
        cost("2026-11-03T05:00:00Z", "", "a", 30_000),  # 00:00 on the 3rd
        now=datetime(2026, 11, 5, 4, tzinfo=UTC),  # 23:00 on the 4th
        TZ="America/New_York",
    )
    assert [(day["date"], day["micro_usd"]) for day in data["by_day"]] == [
        ("2026-11-01", 10_000),
        ("2026-11-02", 20_000),
        ("2026-11-03", 30_000),
        ("2026-11-04", 0),
    ]


def test_half_hour_time_zone(report):
    """The cycle starts at 18:30 UTC, inside a bucket. The bucket counts whole."""
    data = report(
        cost("2026-11-01T18:00:00Z", "", "a", 10_000),
        now=datetime(2026, 11, 2, 6, tzinfo=UTC),
        TZ="Asia/Kolkata",
        CYCLE_DAY="2",
    )
    assert [(day["date"], day["micro_usd"]) for day in data["by_day"]] == [("2026-11-02", 10_000)]
    assert data["spent_micro_usd"] == 10_000


def test_projection(report):
    row = cost("2026-11-01T00:00:00Z", "", "a", 10_000_000)
    after = START + timedelta(hours=48)
    assert report(row, refreshed=after - timedelta(seconds=1))["projected_usd"] is None
    assert report(row, refreshed=None)["projected_usd"] is None
    # Two of 30 days, by the data's own clock, although ten have passed.
    assert report(row, refreshed=after)["projected_usd"] == "150.00"


def test_stale_and_errors(report):
    assert report(synced=NOW - timedelta(hours=3))["stale"] is False
    data = report(synced=NOW - timedelta(hours=3, seconds=1), error="HTTP 500")
    assert data["stale"] is True
    assert (data["last_sync_ok"], data["last_sync_error"]) == (False, "HTTP 500")
    assert "HTTP 500" in as_text(data)


@pytest.mark.parametrize(
    ("micro", "text"),
    [
        (412_800_000, "412.80"),
        (4_999, "0.00"),
        (5_000, "0.01"),
        (-4_999, "0.00"),
        (-1_234_567, "-1.23"),
    ],
)
def test_usd(micro, text):
    assert usd(micro) == text


def test_previous_cycle(make_settings):
    settings = make_settings()
    rows = (cost("2026-10-31T23:00:00Z", "", "a", 10_000_000),)
    with db.connect(settings.db_path) as conn:
        before = datetime(2026, 10, 1, tzinfo=UTC)
        db.replace_costs(conn, CostSpan(before, START, rows, NOW))
        db.log_sync(conn, NOW, NOW, data_refreshed_at=NOW)
        data = summary(conn, settings, NOW, "previous")
        current = summary(conn, settings, NOW)
    assert data["cycle_start"] == "2026-10-01T00:00:00+00:00"
    assert data["cycle_end"] == "2026-11-01T00:00:00+00:00"
    assert (data["spent_usd"], current["spent_usd"]) == ("10.00", "0.00")
    assert data["projected_usd"] is data["projected_micro_usd"] is None
    dates = [day["date"] for day in data["by_day"]]
    assert (len(dates), dates[0], dates[-1]) == (31, "2026-10-01", "2026-10-31")
    assert data["by_day"][-1]["usd"] == "10.00"


def test_printable():
    assert printable("a\nb\r\tc\x1b[0m\u202ed\u2028e") == "a b c [0m d e"
