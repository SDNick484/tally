"""Past cycles side by side, and a cycle's spend as CSV, both from the ledger alone."""

import csv
import io
import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta

from .cycle import API_EARLIEST, HOUR, cycle_bounds, floor_hour, from_text, to_text
from .settings import Settings
from .summary import NO_MODEL, app_namer, usd

TOP_APPS = 3
# Far from the ends of what a date can hold, where cycle arithmetic overflows.
YEARS = range(2000, 9999)
# A spreadsheet runs a cell that starts with one of these as a formula.
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def cycles(conn: sqlite3.Connection, settings: Settings, now: datetime) -> list[dict]:
    """One entry per cycle, newest first, back to the cycle of the earliest stored row.

    Rows exist only where there was spend, so nothing says how far back the ledger was
    read. Before the earliest row no cycle is listed, and after it a cycle without rows
    counts as one without spend.
    """
    earliest = conn.execute("SELECT min(hour) FROM cost_hourly").fetchone()[0]
    if earliest is None:
        return []
    app = app_namer(conn, settings)
    found = []
    start, end = cycle_bounds(now, settings.cycle_day, settings.tz)
    while True:
        apps: defaultdict[str, int] = defaultdict(int)
        rows = _rows(conn, start, end)
        for row in rows:
            apps[app(row["api_key_id"])] += row["micro_usd"]
        spent = sum(apps.values())
        top = sorted((name for name in apps if apps[name] > 0), key=lambda n: (-apps[n], n))
        found.append(
            {
                "first_day": start.astimezone(settings.tz).date(),
                "last_day": end.astimezone(settings.tz).date() - timedelta(days=1),
                "current": not found,
                "stored": bool(rows),
                "spent": spent,
                "top": [{"name": name, "usd": usd(apps[name])} for name in top[:TOP_APPS]],
            }
        )
        if to_text(floor_hour(start)) <= earliest:
            break
        start, end = cycle_bounds(start - HOUR, settings.cycle_day, settings.tz)

    first_stored = from_text(earliest).astimezone(settings.tz).date()
    for entry, before in zip(found, [*found[1:], None], strict=True):
        entry["note"] = _note(entry, before is None, start, first_stored)
        entry["change"] = None
        if before and not entry["current"]:
            entry["change"] = entry["spent"] - before["spent"]
    return found


def page(found: list[dict], settings: Settings, raw_ids) -> dict:
    """What the template shows for ``cycles()``."""
    credit = settings.credit_micro_usd
    rows = []
    for entry in found:
        left = credit - entry["spent"]
        against = f"{usd(left)} unused" if left >= 0 else f"{usd(-left)} over"
        change = entry["change"]
        if change is not None:
            text = usd(change)
            change = f"+{text}" if change > 0 and text != usd(0) else text
        rows.append(
            {
                "start": entry["first_day"].isoformat(),
                "first_day": _day_name(entry["first_day"]),
                "last_day": _day_name(entry["last_day"]),
                "note": entry["note"],
                "spent": usd(entry["spent"]),
                "credit": usd(credit),
                "against": against + (" so far" if entry["current"] else ""),
                "change": change,
                "top": [{**a, "raw": a["name"] in raw_ids} for a in entry["top"]],
            }
        )
    return {"cycles": rows}


def cycle_of(text: str, settings: Settings) -> tuple[datetime, datetime]:
    """The cycle that contains the date ``text``, written YYYY-MM-DD. Raises ValueError."""
    if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", text):
        raise ValueError("not a date written YYYY-MM-DD")
    day = date.fromisoformat(text)
    if day.year not in YEARS:
        raise ValueError("the year is out of range")
    noon = datetime(day.year, day.month, day.day, 12, tzinfo=settings.tz)
    return cycle_bounds(noon, settings.cycle_day, settings.tz)


def export_csv(conn: sqlite3.Connection, settings: Settings, start: datetime, end: datetime) -> str:
    """A cycle's spend: one line per local day, app, and model."""
    app = app_namer(conn, settings)
    first = start.astimezone(settings.tz).date()
    totals: defaultdict[tuple[date, str, str], list[int]] = defaultdict(lambda: [0, 0])
    for row in _rows(conn, start, end):
        # As in the summary: a half-hour offset puts the first bucket just before the cycle.
        day = max(first, from_text(row["hour"]).astimezone(settings.tz).date())
        total = totals[day, app(row["api_key_id"]), row["model"] or NO_MODEL]
        total[0] += row["micro_usd"]
        total[1] += row["requests"]
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(("date", "app", "model", "usd", "requests"))
    for (day, name, model), (micro, requests) in sorted(totals.items()):
        writer.writerow((day.isoformat(), _text(name), _text(model), _exact_usd(micro), requests))
    return out.getvalue()


def _rows(conn: sqlite3.Connection, start: datetime, end: datetime) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT hour, api_key_id, model, micro_usd, requests FROM cost_hourly
           WHERE hour >= ? AND hour < ?""",
        (to_text(floor_hour(start)), to_text(floor_hour(end))),
    ).fetchall()


def _note(entry: dict, oldest: bool, start: datetime, first_stored: date) -> str | None:
    """What limits an entry's figures. ``start`` is the oldest entry's."""
    if entry["current"]:
        return "Current cycle, partial."
    if oldest and start < API_EARLIEST:
        return f"Partial: there is no cost data before {_day_name(API_EARLIEST.date())}."
    if oldest and first_stored > entry["first_day"]:
        return f"May be partial: the stored spend starts on {_day_name(first_stored)}."
    if not entry["stored"]:
        return "No stored spend."
    return None


def _day_name(day: date) -> str:
    return f"{day.day} {day:%B %Y}"


def _text(cell: str) -> str:
    """A text cell from outside, kept from running as a formula."""
    return f"'{cell}" if cell.startswith(FORMULA_STARTS) else cell


def _exact_usd(micro: int) -> str:
    """Micro-USD as dollars with every digit: a day's cost is often less than a cent."""
    dollars, rest = divmod(abs(micro), 1_000_000)
    return f"{'-' if micro < 0 else ''}{dollars}.{rest:06d}"
