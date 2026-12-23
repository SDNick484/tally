"""Spend in the current credit cycle, computed from the ledger alone."""

import sqlite3
from collections import defaultdict
from datetime import datetime, timedelta

from .cycle import cycle_bounds, floor_hour, from_text, to_text
from .settings import Settings

UNATTRIBUTED = "unattributed"
NO_MODEL = "(no model)"
STALE_AFTER = timedelta(hours=3)
PROJECT_AFTER = timedelta(hours=48)


def summary(conn: sqlite3.Connection, settings: Settings, now: datetime) -> dict:
    """The current cycle as JSON-ready values. Each amount appears twice: ``*usd`` is a
    string with two decimals, and ``*micro_usd`` is the exact integer."""
    start, end = cycle_bounds(now, settings.cycle_day, settings.tz)
    rows = conn.execute(
        """SELECT hour, api_key_id, model, micro_usd, requests FROM cost_hourly
           WHERE hour >= ? AND hour < ?""",
        (to_text(floor_hour(start)), to_text(floor_hour(end))),
    ).fetchall()
    spent = sum(row["micro_usd"] for row in rows)
    last = _last_sync(conn)
    last_success = _last_sync(conn, "WHERE ok = 1")
    refreshed = _last_sync(conn, "WHERE ok = 1 AND data_refreshed_at IS NOT NULL")
    refreshed_at = refreshed["data_refreshed_at"] if refreshed else None

    return {
        "configured": settings.configured,
        "cycle_start": start.astimezone(settings.tz).isoformat(),
        "cycle_end": end.astimezone(settings.tz).isoformat(),
        **_money("credit", settings.credit_micro_usd),
        **_money("spent", spent),
        **_money("remaining", settings.credit_micro_usd - spent),
        **_money("projected", _projection(spent, start, end, refreshed_at)),
        "by_app": _by_app(conn, settings, rows, spent),
        "by_model": _groups(rows, lambda row: row["model"] or NO_MODEL, spent),
        "by_day": _by_day(rows, start, now, settings),
        "last_sync_at": last["finished_at"] if last else None,
        "last_sync_ok": bool(last["ok"]) if last else None,
        "last_sync_error": last["error"] if last else None,
        "data_refreshed_at": refreshed_at,
        "stale": last_success is None or now - from_text(last_success["finished_at"]) > STALE_AFTER,
    }


def usd(micro: int) -> str:
    """Micro-USD as dollars and cents, rounded half away from zero."""
    cents = (abs(micro) + 5_000) // 10_000
    sign = "-" if micro < 0 and cents else ""
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def _money(name: str, micro: int | None) -> dict:
    return {
        f"{name}_usd": None if micro is None else usd(micro),
        f"{name}_micro_usd": micro,
    }


def _last_sync(conn: sqlite3.Connection, where: str = "") -> sqlite3.Row | None:
    return conn.execute(f"SELECT * FROM sync_log {where} ORDER BY id DESC LIMIT 1").fetchone()


def _projection(spent: int, start: datetime, end: datetime, refreshed_at: str | None) -> int | None:
    """Spend at the cycle's end at the pace so far. The pace is measured up to the time the
    data covers, not to now: the data lags by hours, which would understate it."""
    if refreshed_at is None:
        return None
    elapsed = min(from_text(refreshed_at), end) - start
    if elapsed < PROJECT_AFTER:
        return None
    second = timedelta(seconds=1)
    return spent * ((end - start) // second) // (elapsed // second)


def _by_app(conn: sqlite3.Connection, settings: Settings, rows: list, spent: int) -> list[dict]:
    names = {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM api_keys")}

    def app(row: sqlite3.Row) -> str:
        key_id = row["api_key_id"]
        if not key_id:
            return UNATTRIBUTED
        name = names.get(key_id) or key_id
        return settings.app_aliases.get(name, name)

    return _groups(rows, app, spent, always=(UNATTRIBUTED,))


def _groups(rows: list, name_of, spent: int, always: tuple[str, ...] = ()) -> list[dict]:
    micro = dict.fromkeys(always, 0)
    requests = dict.fromkeys(always, 0)
    for row in rows:
        name = name_of(row)
        micro[name] = micro.get(name, 0) + row["micro_usd"]
        requests[name] = requests.get(name, 0) + row["requests"]
    return [
        {
            "name": name,
            "usd": usd(micro[name]),
            "micro_usd": micro[name],
            "requests": requests[name],
            "share": round(micro[name] / spent, 4) if spent else 0.0,
        }
        for name in sorted(micro, key=lambda name: (-micro[name], name))
    ]


def _by_day(rows: list, start: datetime, now: datetime, settings: Settings) -> list[dict]:
    first = start.astimezone(settings.tz).date()
    micro = defaultdict(int)
    for row in rows:
        # In a zone with a half-hour offset, the first bucket begins just before the cycle.
        day = max(first, from_text(row["hour"]).astimezone(settings.tz).date())
        micro[day] += row["micro_usd"]
    days = (now.astimezone(settings.tz).date() - first).days + 1
    return [
        {"date": day.isoformat(), "usd": usd(micro[day]), "micro_usd": micro[day]}
        for day in (first + timedelta(days=n) for n in range(days))
    ]


def as_text(data: dict) -> str:
    """The summary as plain text."""
    lines = ["tally: Claude API spend this credit cycle", ""]
    if not data["configured"]:
        lines += ["The ledger is not configured: ANTHROPIC_ADMIN_KEY is not set.", ""]
    projected = data["projected_usd"]
    lines += [
        f"Cycle      {data['cycle_start']} to {data['cycle_end']}",
        f"Credit     {data['credit_usd']:>10} USD",
        f"Spent      {data['spent_usd']:>10} USD",
        f"Remaining  {data['remaining_usd']:>10} USD (credit setting minus spent)",
        f"Projected  {projected:>10} USD" if projected else "Projected  not enough data yet",
    ]
    for title, key in (("By app", "by_app"), ("By model", "by_model")):
        lines += ["", title]
        lines += [
            f"  {g['usd']:>10}  {g['share']:>6.1%}  {g['requests']:>8} requests  {g['name']}"
            for g in data[key]
        ]
    lines += ["", "By day"]
    lines += [f"  {day['usd']:>10}  {day['date']}" for day in data["by_day"]]
    lines += ["", f"Data as of  {data['data_refreshed_at'] or 'no data yet'}"]
    if data["last_sync_at"] is None:
        lines.append("Last sync   never")
    else:
        outcome = "ok" if data["last_sync_ok"] else f"failed: {data['last_sync_error']}"
        lines.append(f"Last sync   {data['last_sync_at']} {outcome}")
    if data["stale"]:
        lines.append("STALE: no successful sync in the last 3 hours")
    return "\n".join(lines) + "\n"
