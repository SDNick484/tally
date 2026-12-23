"""The hourly sync and the backfill: ask Anthropic what was spent and make the ledger
agree."""

import logging
import sqlite3
from datetime import UTC, datetime, timedelta

from . import admin_api, alerts, db, notify
from .cycle import (
    API_EARLIEST,
    HOUR,
    cycle_bounds,
    floor_day,
    floor_hour,
    previous_cycle_bounds,
    to_text,
)
from .settings import Settings
from .summary import usd

log = logging.getLogger(__name__)

# How far back the cost report can be asked to start: the guide says 365 days.
MAX_AGE_DAYS = 365


def run(settings: Settings, now: datetime | None = None) -> int:
    """Run one sync and return the process exit code."""
    if not settings.configured:
        log.error("not configured: set ANTHROPIC_ADMIN_KEY in /etc/conf.d/tally")
        return 1
    try:
        with db.file_lock(settings.data_dir / "sync.lock", wait=False):
            return _sync(settings, now or datetime.now(UTC))
    except BlockingIOError:
        log.info("another sync is running; nothing to do")
        return 0
    except (OSError, sqlite3.Error) as exc:
        log.error("cannot use the ledger in %s: %s", settings.data_dir, exc)
        return 1


def backfill(settings: Settings, cycles: int, now: datetime | None = None) -> int:
    """Read the ``cycles`` cycles before the current one, oldest first, and return the
    process exit code. It logs no sync and raises no alert: the hourly sync does both, and
    a success logged here would hide that it had stopped."""
    if not settings.configured:
        print("Not configured: set ANTHROPIC_ADMIN_KEY in /etc/conf.d/tally.")
        return 1
    try:
        with db.file_lock(settings.data_dir / "sync.lock", wait=False):
            return _backfill(settings, cycles, now or datetime.now(UTC))
    except BlockingIOError:
        print("Another sync is running; try again in a few minutes.")
        return 1
    except (OSError, sqlite3.Error) as exc:
        print(f"Cannot use the ledger in {settings.data_dir}: {exc}")
        return 1


def _backfill(settings: Settings, cycles: int, now: datetime) -> int:
    bounds = []
    start, _ = cycle_bounds(now, settings.cycle_day, settings.tz)
    for _ in range(cycles):
        start, end = cycle_bounds(start - HOUR, settings.cycle_day, settings.tz)
        bounds.insert(0, (start, end))
    # A whole UTC day, and one inside the limit whatever the time is now.
    oldest = floor_day(now) - timedelta(days=MAX_AGE_DAYS - 1)
    earliest = max(API_EARLIEST, oldest)
    reason = f"the API starts no earlier than {to_text(earliest)[:10]}"

    status = 0
    with db.connect(settings.db_path) as conn:
        try:
            keys = admin_api.list_api_keys(settings)
        except admin_api.AdminApiError as exc:
            print(f"Backfill failed: {exc}")
            return 1
        with db.transaction(conn):
            db.save_api_keys(conn, keys, now)
        for start, end in bounds:
            first_day = start.astimezone(settings.tz).date()
            last_day = end.astimezone(settings.tz).date() - timedelta(days=1)
            name = f"{first_day} to {last_day}"
            if end <= earliest:
                print(f"{name}: left out, {reason}.")
                continue
            cut = ""
            if start < earliest:
                cut = f" Cut: nothing before {to_text(earliest)[:10]} was read, as {reason}."
                start = earliest
            try:
                spans = admin_api.cost_rows(settings, floor_hour(start), floor_hour(end))
            except admin_api.AdminApiError as exc:
                print(f"{name}: failed: {exc}. Stopped; the cycles above are stored.")
                return 1
            # As in the sync: without a refresh time, a span says nothing.
            covered = [span for span in spans if span.data_refreshed_at]
            with db.transaction(conn):
                for span in covered:
                    db.replace_costs(conn, span)
            rows = [row for span in covered for row in span.rows]
            if not covered:
                line = "no data from Anthropic; what is stored stays."
            else:
                line = f"{len(rows)} cost rows, {usd(sum(r.micro_usd for r in rows))} USD."
                if len(covered) < len(spans):
                    line += " No data for part of it; what is stored there stays."
            try:
                _store_kinds(conn, settings, [(start, end)])
            except admin_api.AdminApiError as exc:
                line += f" The cost breakdown failed: {exc}."
                status = 1
            print(f"{name}: {line}{cut}")
    return status


def _store_kinds(
    conn: sqlite3.Connection, settings: Settings, bounds: list[tuple[datetime, datetime]]
) -> None:
    spans = []
    for start, end in bounds:
        spans += admin_api.cost_breakdown_rows(settings, start, end)
    with db.transaction(conn):
        for span in spans:
            if span.data_refreshed_at:
                db.replace_kinds(conn, span)


def _sync(settings: Settings, now: datetime) -> int:
    with db.connect(settings.db_path) as conn:
        # Asked before this sync is logged, and shared with the breakdown.
        daily = _first_success_today(conn, now)
        try:
            keys, current, previous = _fetch(settings, now, daily)
        except admin_api.AdminApiError as exc:
            log.error("sync failed: %s", exc)
            with db.transaction(conn):
                db.log_sync(conn, now, datetime.now(UTC), error=str(exc))
            _alert(conn, settings, now)
            return 1

        # A span without a refresh time carries no data at all, which is not the same as
        # "nothing was spent": keep what is stored for it.
        covered = [span for span in current + previous if span.data_refreshed_at]
        rows = sum(len(span.rows) for span in covered)
        # Spans can come from different exports. The earliest is the time up to which the
        # whole cycle is known.
        refreshed = min((s.data_refreshed_at for s in current if s.data_refreshed_at), default=None)
        with db.transaction(conn):
            db.save_api_keys(conn, keys, now)
            for span in covered:
                db.replace_costs(conn, span)
            db.log_sync(conn, now, datetime.now(UTC), data_refreshed_at=refreshed, rows=rows)
        log.info(
            "synced %d cost rows and %d API keys; data as of %s",
            rows,
            len(keys),
            to_text(refreshed) if refreshed else "unknown (no export for this cycle yet)",
        )
        _alert(conn, settings, now)
        # Last, so that its requests and retries do not delay an alert.
        _breakdown(conn, settings, now, daily)
        return 0


def _breakdown(conn: sqlite3.Connection, settings: Settings, now: datetime, daily: bool) -> None:
    """Store what the money bought, by UTC day. It only explains the ledger, so a failure
    here is logged and changes nothing else."""
    try:
        bounds = [cycle_bounds(now, settings.cycle_day, settings.tz)]
        if daily:
            bounds.append(previous_cycle_bounds(now, settings.cycle_day, settings.tz))
        # Complete days only: the API reference does not say that a range may end in the
        # future, which taking today's bucket would need.
        _store_kinds(conn, settings, [(start, min(end, floor_day(now))) for start, end in bounds])
    except admin_api.AdminApiError as exc:
        log.error("the cost breakdown failed: %s", exc)
    except Exception:
        log.exception("the cost breakdown failed")


def _alert(conn: sqlite3.Connection, settings: Settings, now: datetime) -> None:
    """Raise new alerts and send what waits. The sync is already stored, so a failure
    here is logged and changes nothing about it."""
    # Separately, so that a fault in the rules does not hold back what is already queued.
    for step in (alerts.record, notify.flush):
        try:
            step(conn, settings, now)
        except Exception:
            log.exception("alerts failed")


def _fetch(
    settings: Settings, now: datetime, daily: bool
) -> tuple[list[admin_api.ApiKey], list[admin_api.CostSpan], list[admin_api.CostSpan]]:
    keys = admin_api.list_api_keys(settings)
    start, _ = cycle_bounds(now, settings.cycle_day, settings.tz)
    current = admin_api.cost_rows(settings, floor_hour(start), floor_hour(now))
    previous = []
    if daily:
        start, end = previous_cycle_bounds(now, settings.cycle_day, settings.tz)
        previous = admin_api.cost_rows(settings, floor_hour(start), floor_hour(end))
    return keys, current, previous


def _first_success_today(conn: sqlite3.Connection, now: datetime) -> bool:
    midnight = now.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    done = conn.execute(
        "SELECT 1 FROM sync_log WHERE ok = 1 AND started_at >= ? LIMIT 1", (to_text(midnight),)
    ).fetchone()
    return done is None
