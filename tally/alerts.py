"""The alert rules, run after each sync.

A rule is a function of a ``Context`` that yields ``Alert`` values; adding one is the
function and its line in ``RULES``. An alert's key is stored, so it is raised once.
Nothing here sends anything: ``record`` queues, and notify.py delivers.
"""

import logging
import sqlite3
from collections import defaultdict
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from typing import NamedTuple

from . import db
from .cycle import HOUR, cycle_bounds, from_text, to_text
from .settings import Settings
from .summary import BUDGET_PERCENTS, app_namer, printable, reached, summary, usd

log = logging.getLogger(__name__)

TITLE_LIMIT = 120
MESSAGE_LIMIT = 1000
STALE_ALERT_AFTER = timedelta(hours=24)
DAY_SETTLES_AFTER = timedelta(hours=6)
BASELINE_DAYS = 14
HISTORY_DAYS = 7
# A key, or an app and a model, is news while its earliest cost is this recent, and the
# ledger had already been going this long before it.
NEW_WITHIN = timedelta(days=7)
QUIET_AFTER_START = timedelta(days=7)
# How long after tally first saw a key inactive its spend may still be old, late data.
STATUS_GRACE = timedelta(hours=24)


class Alert(NamedTuple):
    key: str
    title: str
    message: str
    severity: str  # "info", "warning", or "alert"
    send: bool = True  # False: remember the key, but another alert speaks for it


class Context(NamedTuple):
    conn: sqlite3.Connection
    settings: Settings
    now: datetime
    data: dict  # the current cycle's summary()
    seen: frozenset[str]  # the keys of the alerts already raised


def thresholds(context: Context) -> Iterator[Alert]:
    data = context.data
    spent, credit = data["spent_micro_usd"], data["credit_micro_usd"]
    crossed = [
        percent
        for percent in context.settings.alert_thresholds  # ascending
        if spent > 0 and spent * 100 >= credit * percent
    ]
    apps = sorted(data["by_app"], key=lambda group: -group["micro_usd"])
    top = ", ".join(f"{g['name']} {g['usd']}" for g in apps[:3] if g["micro_usd"] > 0)
    for percent in crossed:
        yield Alert(
            f"threshold:{data['cycle_start'][:10]}:{percent}",
            f"API credit at {percent} percent",
            f"{data['spent_usd']} of {data['credit_usd']} USD spent, {_days_left(context)} "
            f"in the cycle." + (f" Top: {top}." if top else ""),
            "alert" if percent >= 100 else "warning",
            send=percent == crossed[-1],
        )


def projection(context: Context) -> Iterator[Alert]:
    data = context.data
    projected, credit = data["projected_micro_usd"], data["credit_micro_usd"]
    if projected is None or projected <= credit:
        return
    yield Alert(
        f"projection:{data['cycle_start'][:10]}",
        "API credit on pace to run out",
        f"On pace for {data['projected_usd']} USD by {data['cycle_end'][:10]}, "
        f"{usd(projected - credit)} over the {data['credit_usd']} USD credit. "
        f"{data['spent_usd']} USD spent so far, {_days_left(context)} in the cycle.",
        "warning",
    )


def anomaly(context: Context) -> Iterator[Alert]:
    """An app's last complete UTC day against its median day before that."""
    refreshed = context.data["data_refreshed_at"]
    if refreshed is None:
        return
    # The last day that the data has passed by long enough.
    day = (from_text(refreshed) - DAY_SETTLES_AFTER).date() - timedelta(days=1)
    conn, settings = context.conn, context.settings
    app_of = app_namer(conn, settings)

    first: dict[str, date] = {}
    for row in conn.execute(
        "SELECT api_key_id, min(hour) AS hour FROM cost_hourly GROUP BY api_key_id"
    ):
        app, seen = app_of(row["api_key_id"]), date.fromisoformat(row["hour"][:10])
        first[app] = min(seen, first.get(app, seen))

    spent: defaultdict[tuple[str, date], int] = defaultdict(int)
    for row in conn.execute(
        """SELECT api_key_id, substr(hour, 1, 10) AS day, sum(micro_usd) AS micro
           FROM cost_hourly WHERE hour >= ? AND hour < ? GROUP BY api_key_id, day""",
        (
            f"{day - timedelta(days=BASELINE_DAYS)}T00:00:00Z",
            f"{day + timedelta(days=1)}T00:00:00Z",
        ),
    ):
        spent[app_of(row["api_key_id"]), date.fromisoformat(row["day"])] += row["micro"]

    for app in sorted(first):
        if (day - first[app]).days < HISTORY_DAYS:
            continue
        before = sorted(spent[app, day - timedelta(days=n)] for n in range(1, BASELINE_DAYS + 1))
        # Twice the median of an even count, which keeps it a whole number.
        twice_median = before[BASELINE_DAYS // 2 - 1] + before[BASELINE_DAYS // 2]
        amount = spent[app, day]
        if (
            amount >= settings.anomaly_min_micro_usd
            and amount * 2 * 1_000_000 > settings.anomaly_multiple_millionths * twice_median
        ):
            yield Alert(
                f"anomaly:{app}:{day}",
                f"Unusual API spend: {app}",
                f"{app} spent {usd(amount)} USD on {day} (UTC). Its median day in the "
                f"{BASELINE_DAYS} days before was {usd(twice_median // 2)} USD.",
                "warning",
            )


def recovered(context: Context) -> Iterator[Alert]:
    for first in _open_outages(context.conn):
        if context.conn.execute(
            "SELECT 1 FROM sync_log WHERE ok = 1 AND started_at > ? LIMIT 1", (first,)
        ).fetchone():
            yield Alert(
                f"recovered:{first}",
                "tally sync recovered",
                f"A sync succeeded again. The first failure was at {_clock(first)}.",
                "info",
            )


def stale(context: Context) -> Iterator[Alert]:
    conn = context.conn
    # One alert per outage. This also holds when the log, which is trimmed, no longer
    # reaches back to where the outage began.
    if _open_outages(conn):
        return
    success = conn.execute(
        "SELECT id, started_at FROM sync_log WHERE ok = 1 ORDER BY id DESC LIMIT 1"
    ).fetchone()
    failure = conn.execute(
        "SELECT started_at FROM sync_log WHERE ok = 0 AND id > ? ORDER BY id LIMIT 1",
        (success["id"] if success else 0,),
    ).fetchone()
    if failure is None:
        return
    # With no success to measure from, the first failure has to do.
    since = (success or failure)["started_at"]
    quiet = context.now - from_text(since)
    if quiet < STALE_ALERT_AFTER:
        return
    hours = quiet // timedelta(hours=1)
    error = context.data["last_sync_error"]
    yield Alert(
        f"stale:{failure['started_at']}",
        "tally sync is failing",
        f"No sync has succeeded for {hours} hours. The first failure was at "
        f"{_clock(failure['started_at'])}." + (f" Last error: {error}" if error else ""),
        "alert",
    )


def app_budgets(context: Context) -> Iterator[Alert]:
    """An app reaching 80 or 100 percent of its soft budget, once each per cycle."""
    data = context.data
    cycle = data["cycle_start"][:10]
    for app in data["by_app"]:
        budget = app["budget_micro_usd"]
        if budget is None:
            continue
        crossed = [p for p in BUDGET_PERCENTS if reached(app["micro_usd"], budget, p)]
        for percent in crossed:
            yield Alert(
                # An app's name may hold ":". The key stays unique, since the date before it
                # has a fixed form and the number after it has no ":". Nothing takes it apart.
                f"app_budget:{cycle}:{app['name']}:{percent}",
                f"Budget at {percent} percent: {app['name']}",
                f"{app['name']} has spent {app['usd']} USD of its {app['budget_usd']} USD "
                f"budget, {_days_left(context)} in the cycle.",
                "alert" if percent >= 100 else "warning",
                send=percent == crossed[-1],
            )


def new_usage(context: Context) -> Iterator[Alert]:
    """A key, or an app's model, that has cost for the first time.

    Every one is recorded, and only news is sent, so that old usage never alerts later:
    not after an upgrade, a backfill, an alias, or a renamed key.
    """
    conn = context.conn
    rows = conn.execute(
        """SELECT api_key_id, model, min(hour) AS first, sum(micro_usd) AS micro
           FROM cost_hourly WHERE micro_usd > 0 GROUP BY api_key_id, model"""
    ).fetchall()
    if not rows:
        return
    ledger_first = min(row["first"] for row in rows)
    recent = to_text(context.now - NEW_WITHIN)

    def news(first: str) -> bool:
        return (
            context.settings.alert_new_usage
            and first >= recent
            and ledger_first <= to_text(from_text(first) - QUIET_AFTER_START)
        )

    app_of = app_namer(conn, context.settings)
    keys: defaultdict[str, list] = defaultdict(list)  # rows by key ID
    pairs: defaultdict[tuple[str, str], list] = defaultdict(list)  # rows by app and model
    for row in rows:
        if row["api_key_id"]:
            keys[row["api_key_id"]].append(row)
        if row["model"]:
            pairs[app_of(row["api_key_id"]), row["model"]].append(row)

    names = _key_names(conn)
    new = sorted(
        (key for key in keys if f"new_key:{key}" not in context.seen),
        key=lambda key: (names.get(key) or key, key),
    )
    spent = {key: usd(sum(row["micro"] for row in keys[key])) for key in new}
    announced = [key for key in new if news(min(row["first"] for row in keys[key]))]
    for key in new:
        name = names.get(key) or key
        models = ", ".join(sorted(row["model"] for row in keys[key] if row["model"]))
        title = f"New API key: {name}"
        message = f"The API key {name} has spent for the first time: {spent[key]} USD so far" + (
            f", on {models}." if models else "."
        )
        # Several at once share one notification, which the first one's alert carries.
        if len(announced) > 1 and key == announced[0]:
            title = f"{len(announced)} new API keys"
            listed = ", ".join(f"{names.get(k) or k} ({spent[k]} USD)" for k in announced)
            message = f"These API keys have spent for the first time: {listed}."
        yield Alert(
            f"new_key:{key}",
            title,
            message,
            "warning",
            send=bool(announced) and key == announced[0],
        )

    first_of = {pair: min(row["first"] for row in found) for pair, found in pairs.items()}
    for (app, model), first in sorted(first_of.items()):
        before = sorted(
            (since, other) for (a, other), since in first_of.items() if a == app and since < first
        )
        # A new key's own alert names its models, so it speaks for them.
        by_new_keys = {row["api_key_id"] for row in pairs[app, model]} <= set(announced)
        used = ", ".join(other for _, other in before)
        yield Alert(
            # Both names come from outside. With no ":" left in the app's, no two pairs
            # can give the same key.
            f"new_model:{app.replace('%', '%25').replace(':', '%3A')}:{model}",
            f"New model for {app}: {model}",
            f"{app} has spent on {model} for the first time. Before, it used: {used}.",
            "warning",
            # An app with no earlier model is a new app, not a changed one.
            send=news(first) and bool(before) and not by_new_keys,
        )


def inactive_keys(context: Context) -> Iterator[Alert]:
    """Cost on a key in an hour well after tally first saw it inactive or archived."""
    settings = context.settings
    rows = context.conn.execute(
        """SELECT api_key_id, name, status, status_since, hour, micro_usd
           FROM cost_hourly JOIN api_keys ON api_keys.id = cost_hourly.api_key_id
           WHERE status IN ('inactive', 'archived') AND status_since IS NOT NULL
             AND micro_usd > 0 AND hour >= ?
           ORDER BY hour""",
        (to_text(context.now - NEW_WITHIN),),
    )
    found: dict[tuple[date, str], list] = {}
    for row in rows:
        if row["hour"] < to_text(from_text(row["status_since"]) + STATUS_GRACE):
            continue
        # The hour's own cycle, since late data can arrive after the next one has begun.
        last_minute = from_text(row["hour"]) + HOUR - timedelta(minutes=1)
        start, _ = cycle_bounds(last_minute, settings.cycle_day, settings.tz)
        cycle = start.astimezone(settings.tz).date()
        found.setdefault((cycle, row["api_key_id"]), []).append(row)
    for (cycle, key), spend in found.items():
        status, name = spend[0]["status"], spend[0]["name"] or key
        yield Alert(
            f"inactive_key:{cycle}:{key}",
            f"Spend on an {status} API key: {name}",
            f"tally has seen the API key {name} as {status} since "
            f"{_clock(spend[0]['status_since'])}, yet it has spent "
            f"{usd(sum(row['micro_usd'] for row in spend))} USD in hours from "
            f"{_clock(spend[0]['hour'])}.",
            "alert",
            send=settings.alert_new_usage,
        )


RULES = (
    thresholds,
    projection,
    anomaly,
    recovered,
    stale,
    app_budgets,
    new_usage,
    inactive_keys,
)


def evaluate(conn: sqlite3.Connection, settings: Settings, now: datetime) -> list[Alert]:
    """The alerts that are new now. Reads only."""
    seen = {row["key"] for row in conn.execute("SELECT key FROM alerts")}
    context = Context(conn, settings, now, summary(conn, settings, now), frozenset(seen))
    found = []
    for rule in RULES:
        try:
            raised = list(rule(context))
        except Exception:
            log.exception("the %s rule failed", rule.__name__)
            continue
        for alert in raised:
            if alert.key not in seen:
                seen.add(alert.key)
                found.append(
                    alert._replace(
                        # App names come from outside.
                        title=printable(alert.title)[:TITLE_LIMIT],
                        message=printable(alert.message)[:MESSAGE_LIMIT],
                    )
                )
    return found


def record(conn: sqlite3.Connection, settings: Settings, now: datetime) -> list[Alert]:
    """Store the new alerts and queue those to be sent, in one transaction."""
    created = to_text(now)
    with db.transaction(conn):
        found = evaluate(conn, settings, now)
        for alert in found:
            conn.execute(
                """INSERT INTO alerts (key, created_at, title, message, severity)
                   VALUES (?, ?, ?, ?, ?)""",
                (alert.key, created, alert.title, alert.message, alert.severity),
            )
            if alert.send:
                conn.execute(
                    "INSERT INTO outbox (alert_key, created_at) VALUES (?, ?)",
                    (alert.key, created),
                )
    return found


def _open_outages(conn: sqlite3.Connection) -> list[str]:
    """The first-failure times of the stale alerts that have no recovery yet."""
    rows = conn.execute(
        """SELECT substr(key, 7) AS first FROM alerts WHERE key LIKE 'stale:%'
           AND 'recovered:' || substr(key, 7) NOT IN (SELECT key FROM alerts) ORDER BY key"""
    )
    return [row["first"] for row in rows]


def _key_names(conn: sqlite3.Connection) -> dict[str, str | None]:
    return {row["id"]: row["name"] for row in conn.execute("SELECT id, name FROM api_keys")}


def _days_left(context: Context) -> str:
    """Days to the cycle's end, counting today, as on the page."""
    end = datetime.fromisoformat(context.data["cycle_end"]).date()
    days = (end - context.now.astimezone(context.settings.tz).date()).days
    return f"{days} {'day' if days == 1 else 'days'} left"


def _clock(text: str) -> str:
    return f"{from_text(text):%Y-%m-%d %H:%M} UTC"
