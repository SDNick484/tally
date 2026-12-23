"""Spend in the current credit cycle, computed from the ledger alone."""

import sqlite3
from collections import defaultdict
from collections.abc import Callable
from datetime import UTC, datetime, timedelta, tzinfo

from .cycle import (
    cycle_bounds,
    floor_day,
    floor_hour,
    from_text,
    previous_cycle_bounds,
    to_text,
)
from .settings import Settings

UNATTRIBUTED = "unattributed"
NO_MODEL = "(no model)"
STALE_AFTER = timedelta(hours=3)
PROJECT_AFTER = timedelta(hours=48)
# The percentages of an app's soft budget that warn and then alert.
BUDGET_PERCENTS = (80, 100)
# The order kinds are listed in. One that is not here comes after them, by name.
KINDS = (
    "uncached_input_tokens",
    "cache_creation.ephemeral_5m_input_tokens",
    "cache_creation.ephemeral_1h_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
    "web_search",
    "code_execution",
    "session_usage",
)


def summary(
    conn: sqlite3.Connection, settings: Settings, now: datetime, period: str = "cycle"
) -> dict:
    """A cycle as JSON-ready values: the current one, or with ``period="previous"`` the one
    before it, which has no projection. The credit and the budgets are today's for either.
    Each amount appears twice: ``*usd`` is a string with two decimals, and ``*micro_usd`` is
    the exact integer."""
    previous = period == "previous"
    bounds = previous_cycle_bounds if previous else cycle_bounds
    start, end = bounds(now, settings.cycle_day, settings.tz)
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
        **_money("projected", None if previous else _projection(spent, start, end, refreshed_at)),
        "by_app": _by_app(conn, settings, rows, spent, _kinds(conn, settings, start, end)),
        "by_model": _groups(rows, lambda row: row["model"] or NO_MODEL, spent),
        "by_day": _by_day(rows, start, min(now, end - timedelta(seconds=1)), settings),
        "alerts": _alerts(conn, start, end),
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


def shares(amounts: list[int], whole: int) -> list[int]:
    """``whole`` split in proportion to ``amounts``, none of them negative, in integers that
    add up to it exactly (the largest remainder method). All zeros when there is nothing."""
    total = sum(amounts)
    if not total:
        return [0] * len(amounts)
    parts = [amount * whole // total for amount in amounts]
    by_remainder = sorted(range(len(amounts)), key=lambda i: -(amounts[i] * whole % total))
    for i in by_remainder[: whole - sum(parts)]:
        parts[i] += 1
    return parts


def unnamed_keys(conn: sqlite3.Connection) -> set[str]:
    """The IDs in the ledger that have no key name, so they are shown as they are."""
    rows = conn.execute(
        """SELECT DISTINCT api_key_id FROM cost_hourly WHERE api_key_id != '' AND api_key_id
           NOT IN (SELECT id FROM api_keys WHERE name IS NOT NULL AND name != '')"""
    )
    return {row["api_key_id"] for row in rows}


def printable(text: str) -> str:
    """Text from outside, on one line and without control or formatting characters."""
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def reached(spent: int, budget: int, percent: int) -> bool:
    """Whether spend has come to ``percent`` of a budget, in exact integers. Any spend at all
    has reached every percentage of a budget of zero."""
    return spent > 0 and spent * 100 >= budget * percent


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


def app_namer(conn: sqlite3.Connection, settings: Settings) -> Callable[[str], str]:
    """A function from an API key ID to the app its spend belongs to."""
    names = {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM api_keys")}

    def app(key_id: str) -> str:
        if not key_id:
            return UNATTRIBUTED
        name = names.get(key_id) or key_id
        return settings.app_aliases.get(name, name)

    return app


def _by_app(
    conn: sqlite3.Connection, settings: Settings, rows: list, spent: int, kinds: dict
) -> list[dict]:
    app = app_namer(conn, settings)
    # An app with a budget is listed even before it has spent anything.
    always = (UNATTRIBUTED, *settings.app_budgets)
    groups = _groups(rows, lambda row: app(row["api_key_id"]), spent, always=always)
    return [
        {
            **group,
            **_budget(group["micro_usd"], settings.app_budgets.get(group["name"])),
            "kinds": kinds.get(group["name"], []),
        }
        for group in groups
    ]


def _budget(spent: int, budget: int | None) -> dict:
    """``budget_used`` is null without a budget, and for a budget of zero, which has no share."""
    return {
        **_money("budget", budget),
        "budget_used": round(spent / budget, 4) if budget else None,
    }


def _kinds(
    conn: sqlite3.Connection, settings: Settings, start: datetime, end: datetime
) -> dict[str, list[dict]]:
    """Each app's shares of money by kind, over the cycle's UTC days. The days do not line
    up with a cycle in local time, so only shares come out of this table, never amounts."""
    app = app_namer(conn, settings)
    micro: defaultdict = defaultdict(lambda: defaultdict(int))
    for row in conn.execute(
        """SELECT api_key_id, kind, micro_usd FROM cost_daily_kind
           WHERE day >= ? AND day < ?""",
        (to_text(floor_day(start))[:10], to_text(floor_day(end))[:10]),
    ):
        micro[app(row["api_key_id"])][row["kind"]] += row["micro_usd"]

    def place(kind: str) -> tuple[int, str]:
        return (KINDS.index(kind) if kind in KINDS else len(KINDS), kind)

    result = {}
    for name, by_kind in micro.items():
        listed = sorted((kind for kind in by_kind if by_kind[kind] > 0), key=place)
        parts = shares([by_kind[kind] for kind in listed], 10_000)
        result[name] = [
            {"kind": kind, "share": part / 10_000} for kind, part in zip(listed, parts, strict=True)
        ]
    return result


def _alerts(conn: sqlite3.Connection, start: datetime, end: datetime) -> list[dict]:
    """The alerts of a cycle that were queued for sending, newest first. One with no outbox
    row was only recorded, because a higher threshold spoke for it."""
    rows = conn.execute(
        """SELECT created_at, title, message, severity FROM alerts
           WHERE created_at >= ? AND created_at < ?
             AND key IN (SELECT alert_key FROM outbox)
           ORDER BY created_at DESC, rowid DESC""",
        (to_text(start), to_text(end)),
    )
    return [dict(row) for row in rows]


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


def _by_day(rows: list, start: datetime, last: datetime, settings: Settings) -> list[dict]:
    first = start.astimezone(settings.tz).date()
    micro = defaultdict(int)
    for row in rows:
        # In a zone with a half-hour offset, the first bucket begins just before the cycle.
        day = max(first, from_text(row["hour"]).astimezone(settings.tz).date())
        micro[day] += row["micro_usd"]
    days = (last.astimezone(settings.tz).date() - first).days + 1
    return [
        {"date": day.isoformat(), "usd": usd(micro[day]), "micro_usd": micro[day]}
        for day in (first + timedelta(days=n) for n in range(days))
    ]


def as_text(data: dict, tz: tzinfo = UTC, period: str = "cycle") -> str:
    """The summary as a short text block, for the MCP tool. Times are in ``tz``."""
    title = "previous" if period == "previous" else "current"
    last_day = from_text(data["cycle_end"]) - timedelta(seconds=1)
    lines = [
        f"Claude API spend, {title} credit cycle "
        f"({data['cycle_start'][:10]} to {last_day.astimezone(tz).date()})",
    ]
    if not data["configured"]:
        lines.append("The ledger is not configured: ANTHROPIC_ADMIN_KEY is not set.")
    lines += [
        f"Spent {data['spent_usd']} USD of {data['credit_usd']} USD credit. "
        f"Remaining {data['remaining_usd']} USD.",
        _projection_line(data, period),
    ]
    # An app that is listed only for its budget has no place among the top ones.
    apps = [
        group
        for group in data["by_app"]
        if group["name"] != UNATTRIBUTED and (group["micro_usd"] or group["requests"])
    ]
    for label, groups in (("Top apps", apps[:5]), ("Top models", data["by_model"][:3])):
        listed = ", ".join(f"{printable(g['name'])} {g['usd']} USD" for g in groups)
        lines.append(f"{label}: {listed or 'none'}")
    lines.append(
        "Unattributed (no API key): "
        + next((g["usd"] for g in data["by_app"] if g["name"] == UNATTRIBUTED), usd(0))
        + " USD"
    )
    over = ", ".join(
        f"{printable(g['name'])} {g['usd']} of {g['budget_usd']} USD"
        for g in data["by_app"]
        if g["budget_micro_usd"] is not None
        and g["micro_usd"] > 0
        and g["micro_usd"] > g["budget_micro_usd"]
    )
    if over:
        label = "Over today's budget" if period == "previous" else "Over budget"
        lines.append(f"{label}: {over}")
    if data["alerts"]:
        count = len(data["alerts"])
        lines.append(
            f"Alerts this cycle: {count}. Latest: {printable(data['alerts'][0]['title'])}."
        )
    lines.append(_freshness_line(data, tz))
    return "\n".join(lines)


def _projection_line(data: dict, period: str) -> str:
    if period == "previous":
        return "Projection: none for a finished cycle."
    if data["projected_usd"] is None:
        return "Projection: not enough of the cycle has passed to project."
    over = data["projected_micro_usd"] - data["credit_micro_usd"]
    side = "over" if over > 0 else "under"
    return (
        f"Projection: on pace for {data['projected_usd']} USD by {data['cycle_end'][:10]}, "
        f"{usd(abs(over))} USD {side} the credit."
    )


def _freshness_line(data: dict, tz: tzinfo) -> str:
    def local(text: str) -> str:
        return from_text(text).astimezone(tz).isoformat(sep=" ", timespec="minutes")

    if data["last_sync_at"] is None:
        sync = "Last sync never."
    else:
        outcome = "succeeded"
        if not data["last_sync_ok"]:
            outcome = f"failed ({printable(data['last_sync_error'] or '')})"
        sync = f"Last sync {local(data['last_sync_at'])}, {outcome}."
    refreshed = data["data_refreshed_at"]
    complete = f"complete up to {local(refreshed)}" if refreshed else "not there yet"
    stale = " STALE: no successful sync in the last 3 hours." if data["stale"] else ""
    return f"{sync} Anthropic data is {complete}.{stale}"
