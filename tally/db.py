"""SQLite storage. The web process and the hourly sync open the same file as the same
user; WAL lets a page load read while a sync writes."""

import fcntl
import os
import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from .admin_api import ApiKey, CostSpan
from .cycle import to_text

SYNC_LOG_ROWS = 500

# Each entry moves the schema up one version, and PRAGMA user_version counts how many
# have run. Add new ones at the end; never edit one that has shipped.
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    # 1: the ledger
    (
        """CREATE TABLE api_keys (
            id TEXT PRIMARY KEY,
            name TEXT,
            status TEXT,
            seen_at TEXT
        )""",
        """CREATE TABLE cost_hourly (
            hour TEXT,
            api_key_id TEXT,
            model TEXT,
            micro_usd INTEGER,
            list_micro_usd INTEGER,
            requests INTEGER,
            PRIMARY KEY (hour, api_key_id, model)
        )""",
        """CREATE TABLE sync_log (
            id INTEGER PRIMARY KEY,
            started_at TEXT,
            finished_at TEXT,
            ok INTEGER,
            error TEXT,
            data_refreshed_at TEXT,
            rows INTEGER
        )""",
    ),
    # 2: alerts, and the notifications still to be delivered
    (
        """CREATE TABLE alerts (
            key TEXT PRIMARY KEY,
            created_at TEXT,
            title TEXT,
            message TEXT,
            severity TEXT
        )""",
        """CREATE TABLE outbox (
            id INTEGER PRIMARY KEY,
            alert_key TEXT,
            created_at TEXT,
            delivered_at TEXT
        )""",
    ),
    # 3: each UTC day's cost by kind of token or charge
    (
        """CREATE TABLE cost_daily_kind (
            day TEXT,
            api_key_id TEXT,
            model TEXT,
            kind TEXT,
            micro_usd INTEGER,
            PRIMARY KEY (day, api_key_id, model, kind)
        )""",
    ),
    # 4: when the present status of a key was first seen. Null until the next save, since
    # an earlier time is not known.
    ("ALTER TABLE api_keys ADD COLUMN status_since TEXT",),
)


@contextmanager
def connect(path: Path) -> Iterator[sqlite3.Connection]:
    """Open the ledger, creating or upgrading it first when needed."""
    # Creating the file here keeps it private under any umask; SQLite gives its -wal and
    # -shm files the same mode.
    os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
    conn = sqlite3.connect(path, timeout=10, isolation_level=None)
    try:
        conn.row_factory = sqlite3.Row
        if _version(conn) != len(MIGRATIONS):
            _migrate(conn, path)
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def _version(conn: sqlite3.Connection) -> int:
    return conn.execute("PRAGMA user_version").fetchone()[0]


def _migrate(conn: sqlite3.Connection, path: Path) -> None:
    # The web process and a sync can both be first to open a new database, and the
    # switch to WAL does not wait for a busy one, so take turns.
    with file_lock(path.with_name("migrate.lock")):
        conn.execute("PRAGMA journal_mode = WAL")
        with transaction(conn):
            version = _version(conn)
            if version > len(MIGRATIONS):
                raise sqlite3.DatabaseError(
                    f"the database has schema version {version}, newer than this tally"
                )
            for statements in MIGRATIONS[version:]:
                for statement in statements:
                    conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {len(MIGRATIONS)}")


@contextmanager
def file_lock(path: Path, wait: bool = True) -> Iterator[None]:
    """An exclusive lock, released even when the process dies. With ``wait=False``, raises
    BlockingIOError when another process holds it."""
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def save_api_keys(conn: sqlite3.Connection, keys: Iterable[ApiKey], seen_at: datetime) -> None:
    """Add and update keys. One that is no longer listed stays, so old spend keeps its name.
    ``status_since`` is when the present status was first seen."""
    seen = to_text(seen_at)
    conn.executemany(
        """INSERT INTO api_keys (id, name, status, seen_at, status_since)
           VALUES (?, ?, ?, ?, ?)
           ON CONFLICT (id) DO UPDATE SET
               name = excluded.name, status = excluded.status, seen_at = excluded.seen_at,
               status_since = CASE WHEN api_keys.status IS excluded.status
                   THEN coalesce(api_keys.status_since, excluded.status_since)
                   ELSE excluded.status_since END""",
        [(key.id, key.name, key.status, seen, seen) for key in keys],
    )


def replace_costs(conn: sqlite3.Connection, span: CostSpan) -> None:
    """Make the stored rows of the span's range exactly the span's rows."""
    conn.execute(
        "DELETE FROM cost_hourly WHERE hour >= ? AND hour < ?",
        (to_text(span.starting_at), to_text(span.ending_at)),
    )
    conn.executemany(
        """INSERT INTO cost_hourly
               (hour, api_key_id, model, micro_usd, list_micro_usd, requests)
           VALUES (?, ?, ?, ?, ?, ?)""",
        [
            (r.hour, r.api_key_id, r.model, r.micro_usd, r.list_micro_usd, r.requests)
            for r in span.rows
        ],
    )


def replace_kinds(conn: sqlite3.Connection, span: CostSpan) -> None:
    """``replace_costs`` for the daily breakdown. The span's ends are UTC midnights."""
    conn.execute(
        "DELETE FROM cost_daily_kind WHERE day >= ? AND day < ?",
        (to_text(span.starting_at)[:10], to_text(span.ending_at)[:10]),
    )
    conn.executemany(
        """INSERT INTO cost_daily_kind (day, api_key_id, model, kind, micro_usd)
           VALUES (?, ?, ?, ?, ?)""",
        [(r.day, r.api_key_id, r.model, r.kind, r.micro_usd) for r in span.rows],
    )


def log_sync(
    conn: sqlite3.Connection,
    started_at: datetime,
    finished_at: datetime,
    *,
    error: str | None = None,
    data_refreshed_at: datetime | None = None,
    rows: int = 0,
) -> None:
    conn.execute(
        """INSERT INTO sync_log (started_at, finished_at, ok, error, data_refreshed_at, rows)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (
            to_text(started_at),
            to_text(finished_at),
            int(error is None),
            error,
            to_text(data_refreshed_at) if data_refreshed_at else None,
            rows,
        ),
    )
    conn.execute(
        "DELETE FROM sync_log WHERE id NOT IN (SELECT id FROM sync_log ORDER BY id DESC LIMIT ?)",
        (SYNC_LOG_ROWS,),
    )
