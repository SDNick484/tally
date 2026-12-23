"""Delivery through Home Assistant's notify service, from the outbox.

The token goes into one request header and nowhere else.
"""

import json
import logging
import sqlite3
import urllib.error
import urllib.request
from datetime import datetime

from . import __version__, db
from .cycle import to_text
from .settings import Settings

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib copies request headers, the token included, to wherever a redirect points."""

    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def send(settings: Settings, title: str, message: str) -> int:
    """Post one notification and return the HTTP status. Raises when there is no answer."""
    request = urllib.request.Request(
        f"{settings.ha_url}/api/services/notify/{settings.ha_notify_service}",
        data=json.dumps({"title": title, "message": message}).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {settings.ha_token}",
            "Content-Type": "application/json",
            "User-Agent": f"tally/{__version__}",
        },
    )
    try:
        with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code


def flush(conn: sqlite3.Connection, settings: Settings, now: datetime) -> None:
    """Send what waits, oldest first, and stop at the first failure.

    A row is marked only after Home Assistant has accepted it, and no transaction is open
    while the request runs. Call it under the sync lock, so that one sender runs at a time.
    """
    waiting = conn.execute(
        """SELECT outbox.id, alerts.title, alerts.message FROM outbox
           JOIN alerts ON alerts.key = outbox.alert_key
           WHERE outbox.delivered_at IS NULL ORDER BY outbox.id"""
    ).fetchall()
    if not waiting:
        return
    if not settings.notify_configured:
        log.info(
            "%d notifications wait: set HA_URL, HA_TOKEN, and HA_NOTIFY_SERVICE to send them",
            len(waiting),
        )
        return
    for row in waiting:
        try:
            status = send(settings, row["title"], row["message"])
        except Exception as exc:  # the type only: nothing that could quote the request
            log.warning("cannot reach Home Assistant (%s); will try again", type(exc).__name__)
            return
        if status >= 300:
            log.warning("Home Assistant answered HTTP %d; will try again", status)
            return
        with db.transaction(conn):
            conn.execute(
                "UPDATE outbox SET delivered_at = ? WHERE id = ?", (to_text(now), row["id"])
            )
        log.info("sent a notification: %s", row["title"])
