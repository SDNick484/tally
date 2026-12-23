"""The only code that uses the Anthropic Admin key.

The key can manage the whole organization, so this module offers exactly three reads,
``list_api_keys``, ``cost_rows``, and ``cost_breakdown_rows``, all of them ``GET``, and
nothing that takes a path or a method. Keep it that way. The key goes into one
request header and nowhere else: not into a log record, an exception, or a return value.
"""

import http.client
import json
import logging
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from urllib.parse import urlencode

from . import __version__
from .cycle import floor_day, from_text, to_text
from .settings import Settings

__all__ = [
    "AdminApiError",
    "ApiKey",
    "CostRow",
    "CostSpan",
    "KindRow",
    "cost_breakdown_rows",
    "cost_rows",
    "list_api_keys",
]

log = logging.getLogger(__name__)

RETRY_DELAYS = (2, 8, 30)
MAX_RESTARTS = 3
MAX_SPAN = timedelta(days=31)
PAGE_LIMIT = 1000
TIMEOUT_SECONDS = 30

_API_KEYS_PATH = "/v1/organizations/api_keys"
_COST_PATH = "/v1/organizations/analytics/cost"

# What each cost read asks for, besides the range.
_HOURLY = (
    ("time_bucket_width", "1h"),
    ("group_by[]", "api_key_id"),
    ("group_by[]", "model"),
)
_DAILY_BY_KIND = (
    ("time_bucket_width", "1d"),
    ("group_by[]", "api_key_id"),
    ("group_by[]", "model"),
    ("group_by[]", "cost_type"),
    ("group_by[]", "token_type"),
)

_sleep = time.sleep


class AdminApiError(Exception):
    """A request failed for good. The message is safe to store and show."""


class _StaleCursor(Exception):
    """The data was refreshed in the middle of a pagination."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies request headers, the key included, to wherever a redirect points."""

    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


@dataclass(frozen=True)
class ApiKey:
    id: str
    name: str
    status: str


@dataclass(frozen=True)
class CostRow:
    hour: str
    api_key_id: str
    model: str
    micro_usd: int
    list_micro_usd: int
    requests: int

    @property
    def bucket(self) -> str:
        """The start of the row's time bucket."""
        return self.hour


@dataclass(frozen=True)
class KindRow:
    """One UTC day's cost of one kind: the token type, or else the cost type."""

    day: str
    api_key_id: str
    model: str
    kind: str
    micro_usd: int

    @property
    def bucket(self) -> str:
        return f"{self.day}T00:00:00Z"


@dataclass(frozen=True)
class CostSpan:
    """The answer for one range. No ``data_refreshed_at`` means Anthropic has no export
    for the range yet, so the empty ``rows`` say nothing about what was spent."""

    starting_at: datetime
    ending_at: datetime
    rows: tuple[CostRow, ...] | tuple[KindRow, ...]
    data_refreshed_at: datetime | None


def list_api_keys(settings: Settings) -> list[ApiKey]:
    """Every API key in the organization, archived and inactive ones included."""
    keys: list[ApiKey] = []
    cursor = None
    while True:
        params = [("limit", str(PAGE_LIMIT)), *_cursor("after_id", cursor)]
        page = _get(settings, _API_KEYS_PATH, params)
        try:
            keys.extend(ApiKey(k["id"], k["name"] or "", k["status"] or "") for k in page["data"])
            following = page["last_id"] if page["has_more"] else None
        except (KeyError, TypeError):
            raise AdminApiError("the API key list has an unexpected shape") from None
        if not page["has_more"]:
            return keys
        cursor = _advance(cursor, following)


def cost_rows(settings: Settings, starting_at: datetime, ending_at: datetime) -> list[CostSpan]:
    """Hourly cost by API key and model, one span per request range.

    A request may cover at most 31 days, and a 31-day cycle with an autumn clock change
    is an hour longer than that, so a long range becomes consecutive spans.
    """
    return _cost_spans(settings, starting_at, ending_at, _HOURLY, _cost_row)


def cost_breakdown_rows(
    settings: Settings, starting_at: datetime, ending_at: datetime
) -> list[CostSpan]:
    """Daily cost by API key, model, and kind, one span per request range.

    Both ends are rounded down to a UTC day, as the API does it, and the spans carry the
    rounded range. So a range that ends during a day does not include that day.
    """
    start, end = floor_day(starting_at), floor_day(ending_at)
    return _cost_spans(settings, start, end, _DAILY_BY_KIND, _kind_row)


def _cost_spans(
    settings: Settings,
    starting_at: datetime,
    ending_at: datetime,
    query: tuple[tuple[str, str], ...],
    parse: Callable[[dict], CostRow | KindRow],
) -> list[CostSpan]:
    spans = []
    while starting_at < ending_at:
        span_end = min(starting_at + MAX_SPAN, ending_at)
        spans.append(_cost_span(settings, starting_at, span_end, query, parse))
        starting_at = span_end
    return spans


def _cost_span(
    settings: Settings,
    starting_at: datetime,
    ending_at: datetime,
    query: tuple[tuple[str, str], ...],
    parse: Callable[[dict], CostRow | KindRow],
) -> CostSpan:
    for _ in range(MAX_RESTARTS + 1):
        try:
            return _cost_pages(settings, starting_at, ending_at, query, parse)
        except _StaleCursor:
            log.info("cost data was refreshed while it was being read; reading it again")
    raise AdminApiError(
        f"the cost data kept changing while it was being read ({MAX_RESTARTS} restarts)"
    )


def _cost_pages(
    settings: Settings,
    starting_at: datetime,
    ending_at: datetime,
    query: tuple[tuple[str, str], ...],
    parse: Callable[[dict], CostRow | KindRow],
) -> CostSpan:
    params = [
        ("starting_at", to_text(starting_at)),
        ("ending_at", to_text(ending_at)),
        *query,
        ("order_by", "time"),
        ("limit", str(PAGE_LIMIT)),
    ]
    rows: list = []
    refreshed = cursor = None
    while True:
        page = _get(settings, _COST_PATH, params + _cursor("page", cursor))
        try:
            page_refreshed = page["data_refreshed_at"]
            if cursor is None:
                refreshed = page_refreshed
            elif page_refreshed != refreshed:
                raise _StaleCursor  # pages of two exports do not add up
            rows.extend(parse(row) for row in page["data"])
            following = page["next_page"] if page["has_more"] else None
            refreshed_at = None if refreshed is None else from_text(refreshed)
        except (KeyError, TypeError, ValueError, ArithmeticError):
            raise AdminApiError("the cost report has an unexpected shape") from None
        if not page["has_more"]:
            break
        cursor = _advance(cursor, following)

    first, last = to_text(starting_at), to_text(ending_at)
    if any(not first <= row.bucket < last for row in rows):
        raise AdminApiError("the cost report has rows outside the requested range")
    return CostSpan(starting_at, ending_at, tuple(rows), refreshed_at)


def _cost_row(row: dict) -> CostRow:
    cost, group = row["cost"], row["group"]
    if cost["currency"] != "USD":
        raise AdminApiError("the cost report is not in USD")
    return CostRow(
        hour=to_text(from_text(row["starting_at"])),
        api_key_id=group["api_key_id"] or "",
        model=group["model"] or "",
        micro_usd=_micro_usd(cost["amount"]),
        list_micro_usd=_micro_usd(cost["list_amount"]),
        requests=int(cost["requests"] or 0),
    )


def _kind_row(row: dict) -> KindRow:
    cost, group = row["cost"], row["group"]
    if cost["currency"] != "USD":
        raise AdminApiError("the cost report is not in USD")
    # ``requests`` is null on these rows, so it is not read.
    return KindRow(
        day=to_text(from_text(row["starting_at"]))[:10],
        api_key_id=group["api_key_id"] or "",
        model=group["model"] or "",
        kind=str(group["token_type"] or group["cost_type"] or ""),
        micro_usd=_micro_usd(cost["amount"]),
    )


def _micro_usd(cents: str) -> int:
    """Decimal cents to whole micro-USD: "41280.000000" is 412800000."""
    return int((Decimal(cents) * 10_000).to_integral_value(rounding=ROUND_HALF_EVEN))


def _cursor(name: str, value: str | None) -> list[tuple[str, str]]:
    return [] if value is None else [(name, value)]


def _advance(cursor: str | None, following: str | None) -> str:
    if not following or following == cursor:
        raise AdminApiError("the API reported another page but gave no way to reach it")
    return following


def _get(settings: Settings, path: str, params: list[tuple[str, str]]) -> dict:
    request = urllib.request.Request(
        f"{settings.base_url}{path}?{urlencode(params)}",
        method="GET",
        headers={
            "x-api-key": settings.admin_key,
            "anthropic-version": "2026-10-21",
            "anthropic-beta": "analytics-usage-cost-2026-08-24",
            "User-Agent": f"tally/{__version__}",
        },
    )
    for delay in (*RETRY_DELAYS, None):
        try:
            with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                body = response.read()
            break
        except urllib.error.HTTPError as exc:
            exc.close()
            problem = f"HTTP {exc.code}"
            if exc.code in (401, 403):
                raise AdminApiError(
                    f"{problem}: the Admin key is wrong or expired, "
                    "or the account is not an organization"
                ) from None
            if exc.code == 410 and path == _COST_PATH:
                raise _StaleCursor from None
            if exc.code != 429 and exc.code < 500:
                raise AdminApiError(f"{problem} from {path}") from None
        except (OSError, http.client.HTTPException) as exc:
            problem = f"no usable answer ({type(exc).__name__})"
        if delay is None:
            raise AdminApiError(f"{problem} from {path} after {len(RETRY_DELAYS)} retries")
        log.warning("%s from %s; trying again in %d seconds", problem, path, delay)
        _sleep(delay)
    try:
        page = json.loads(body)
    except ValueError:
        page = None
    if not isinstance(page, dict):
        raise AdminApiError(f"the answer from {path} is not a JSON object")
    return page
