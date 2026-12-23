import inspect
import logging
import traceback
from datetime import UTC, datetime, timedelta

import pytest
from conftest import ADMIN_KEY, fixture

from tally import admin_api
from tally.admin_api import AdminApiError, ApiKey, cost_rows, list_api_keys

START = datetime(2026, 11, 1, tzinfo=UTC)
END = datetime(2026, 11, 3, 5, tzinfo=UTC)
EMPTY = {"data": [], "data_refreshed_at": "2026-11-03T04:02:11Z", "has_more": False}


def test_exposes_three_reads_only():
    functions = {
        name
        for name, value in vars(admin_api).items()
        if inspect.isfunction(value)
        and value.__module__ == admin_api.__name__
        and not name.startswith("_")
    }
    assert functions == {"list_api_keys", "cost_rows", "cost_breakdown_rows"}


def test_cost_rows_follows_pages(stub, live):
    stub.script(fixture("cost_page_1.json"), fixture("cost_page_2.json"))
    [span] = cost_rows(live(), START, END)

    assert [(r.hour, r.api_key_id, r.model, r.micro_usd, r.requests) for r in span.rows] == [
        ("2026-11-02T10:00:00Z", "apikey_test_beta", "claude-sonnet-5-5", 412_800_000, 128),
        ("2026-11-02T10:00:00Z", "apikey_test_alpha", "claude-haiku-5-5", 123_457, 3),
        ("2026-11-01T09:00:00Z", "", "claude-opus-5-5", 2_500_000, 2),
        ("2026-11-01T09:00:00Z", "apikey_test_beta", "", 50_000, 0),
    ]
    assert span.rows[0].list_micro_usd == 516_000_000
    assert span.data_refreshed_at == datetime(2026, 11, 3, 4, 2, 11, tzinfo=UTC)

    first, second = stub.queries("/analytics/cost")
    assert first == {
        "starting_at": ["2026-11-01T00:00:00Z"],
        "ending_at": ["2026-11-03T05:00:00Z"],
        "time_bucket_width": ["1h"],
        "group_by[]": ["api_key_id", "model"],
        "order_by": ["time"],
        "limit": ["1000"],
    }
    assert second == {**first, "page": ["cursor-two"]}


def test_request_headers(stub, live):
    stub.script(EMPTY)
    cost_rows(live(), START, END)
    headers = {name.lower(): value for name, value in stub.requests[0][2].items()}
    assert headers["x-api-key"] == ADMIN_KEY
    assert headers["anthropic-version"] == "2026-10-21"
    assert headers["anthropic-beta"] == "analytics-usage-cost-2026-08-24"
    assert headers["user-agent"].startswith("tally/")


def test_list_api_keys_follows_pages(stub, live):
    page = fixture("api_keys.json")
    stub.script(
        {"data": page["data"][:2], "has_more": True, "last_id": "apikey_test_beta"},
        {"data": page["data"][2:], "has_more": False, "last_id": "apikey_test_old"},
    )
    keys = list_api_keys(live())
    assert len(keys) == 4
    assert keys[-1] == ApiKey("apikey_test_old", "shared", "archived")
    assert stub.queries("/api_keys") == [
        {"limit": ["1000"]},
        {"limit": ["1000"], "after_id": ["apikey_test_beta"]},
    ]


def test_long_range_is_split(stub, live):
    stub.answer = lambda path, query: EMPTY
    end = START + timedelta(days=31, hours=1)
    spans = cost_rows(live(), START, end)
    middle = START + timedelta(days=31)
    assert [(s.starting_at, s.ending_at) for s in spans] == [(START, middle), (middle, end)]
    assert len(stub.requests) == 2


def test_empty_range_asks_nothing(stub, live):
    assert cost_rows(live(), START, START) == []
    assert stub.requests == []


def test_expired_cursor_restarts_and_drops_collected_rows(stub, live):
    one, two = fixture("cost_page_1.json"), fixture("cost_page_2.json")
    stub.script(one, (410, {}, {}), one, two)
    [span] = cost_rows(live(), START, END)
    assert len(span.rows) == 4
    assert ["page" in query for query in stub.queries("/cost")] == [False, True, False, True]


def test_refresh_between_pages_restarts(stub, live):
    one, two = fixture("cost_page_1.json"), fixture("cost_page_2.json")
    newer = "2026-11-03T08:00:00Z"
    stub.script(
        one,
        {**two, "data_refreshed_at": newer},
        {**one, "data_refreshed_at": newer},
        {**two, "data_refreshed_at": newer},
    )
    [span] = cost_rows(live(), START, END)
    assert len(span.rows) == 4
    assert span.data_refreshed_at == datetime(2026, 11, 3, 8, tzinfo=UTC)


def test_restarts_are_bounded(stub, live):
    stub.answer = lambda path, query: (
        (410, {}, {}) if "page" in query else fixture("cost_page_1.json")
    )
    with pytest.raises(AdminApiError, match="kept changing"):
        cost_rows(live(), START, END)
    assert len(stub.requests) == 2 * (admin_api.MAX_RESTARTS + 1)


@pytest.mark.parametrize("status", [401, 403])
def test_refused_key(stub, live, sleeps, status):
    stub.script((status, {"error": {"message": "invalid x-api-key"}}, {}))
    with pytest.raises(AdminApiError, match="Admin key is wrong or expired"):
        list_api_keys(live())
    assert sleeps == []


def test_retries_then_succeeds(stub, live, sleeps):
    stub.script((429, {}, {}), (503, {}, {}), fixture("api_keys.json"))
    assert len(list_api_keys(live())) == 4
    assert sleeps == [2, 8]


def test_gives_up_after_three_retries(stub, live, sleeps):
    stub.answer = lambda path, query: (429, {}, {})
    with pytest.raises(AdminApiError, match="HTTP 429"):
        list_api_keys(live())
    assert sleeps == [2, 8, 30]
    assert len(stub.requests) == 4


def test_unreachable_api(live, stub, sleeps, monkeypatch):
    def refuse(*args, **kwargs):
        raise ConnectionRefusedError

    monkeypatch.setattr(admin_api._opener, "open", refuse)
    with pytest.raises(AdminApiError, match="ConnectionRefusedError"):
        list_api_keys(live())
    assert sleeps == [2, 8, 30]


def test_redirect_is_not_followed(stub, live):
    stub.script((302, {}, {"Location": f"{stub.url}/elsewhere"}), EMPTY)
    with pytest.raises(AdminApiError, match="HTTP 302"):
        list_api_keys(live())
    assert len(stub.requests) == 1


ROW = fixture("cost_page_2.json")["data"][0]


@pytest.mark.parametrize(
    "answer",
    [
        b"<html>not json</html>",
        [],
        {},
        {**EMPTY, "has_more": True, "next_page": None},
        {**EMPTY, "data": [{**ROW, "cost": {**ROW["cost"], "amount": "NaN"}}]},
        {**EMPTY, "data": [{**ROW, "cost": {**ROW["cost"], "amount": "Infinity"}}]},
        {**EMPTY, "data": [{**ROW, "cost": {**ROW["cost"], "currency": "EUR"}}]},
        {**EMPTY, "data": [{**ROW, "starting_at": "2026-10-31T23:00:00Z"}]},
    ],
)
def test_bad_answers_are_errors(stub, live, answer):
    stub.script(answer)
    with pytest.raises(AdminApiError):
        cost_rows(live(), START, END)


def test_key_never_leaks(stub, live, caplog):
    caplog.set_level(logging.DEBUG)
    settings = live()
    assert ADMIN_KEY not in repr(settings)
    echo = {"error": {"message": f"bad key {ADMIN_KEY}"}}
    for status in (400, 401, 429, 500):
        stub.answer = lambda path, query, status=status: (status, echo, {})
        with pytest.raises(AdminApiError) as caught:
            list_api_keys(settings)
        assert ADMIN_KEY not in "".join(traceback.format_exception(caught.value))
    assert caplog.records
    assert ADMIN_KEY not in caplog.text
