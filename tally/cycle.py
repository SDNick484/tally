"""The credit cycle, and the UTC hour buckets that belong to it."""

import calendar
from datetime import UTC, date, datetime, timedelta, tzinfo

HOUR = timedelta(hours=1)
# The cost report has nothing before this.
API_EARLIEST = datetime(2026, 1, 1, tzinfo=UTC)


def _start_in_month(year: int, month: int, cycle_day: int) -> date:
    return date(year, month, min(cycle_day, calendar.monthrange(year, month)[1]))


def _next_month(day: date) -> tuple[int, int]:
    return (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)


def _previous_month(day: date) -> tuple[int, int]:
    return (day.year - 1, 12) if day.month == 1 else (day.year, day.month - 1)


def cycle_bounds(now: datetime, cycle_day: int, tz: tzinfo) -> tuple[datetime, datetime]:
    """The cycle containing ``now``, as UTC instants: start inclusive, end exclusive."""
    today = now.astimezone(tz).date()
    start = _start_in_month(today.year, today.month, cycle_day)
    if today < start:
        start = _start_in_month(*_previous_month(today), cycle_day)
    end = _start_in_month(*_next_month(start), cycle_day)
    return _midnight(start, tz), _midnight(end, tz)


def previous_cycle_bounds(now: datetime, cycle_day: int, tz: tzinfo) -> tuple[datetime, datetime]:
    start, _ = cycle_bounds(now, cycle_day, tz)
    return cycle_bounds(start - HOUR, cycle_day, tz)


def _midnight(day: date, tz: tzinfo) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=tz).astimezone(UTC)


def floor_hour(moment: datetime) -> datetime:
    """The start of the UTC hour bucket holding ``moment``.

    The API rounds both ends of a range down to a bucket, so the ledger does too. It
    matters in time zones whose offset is not a whole number of hours.
    """
    return moment.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def floor_day(moment: datetime) -> datetime:
    """The start of the UTC day holding ``moment``, which is where the API puts the ends of
    a range with daily buckets."""
    return floor_hour(moment).replace(hour=0)


def to_text(moment: datetime) -> str:
    """The one UTC format used in storage and requests, so text order is time order."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def from_text(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        raise ValueError("timestamp has no UTC offset")
    return moment.astimezone(UTC)
