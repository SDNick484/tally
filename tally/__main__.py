"""Command line entry point: ``python3 -m tally sync``, ``backfill --cycles N``,
``alerts --dry-run``, or ``notify-test``."""

import argparse
import logging
import sqlite3
import sys
from datetime import UTC, datetime

from . import alerts, db, notify, sync
from .settings import Settings, SettingsError


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tally")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", help="fetch cost data from Anthropic into the ledger")
    back = commands.add_parser("backfill", help="fetch earlier cycles into the ledger")
    back.add_argument(
        "--cycles",
        type=int,
        choices=range(1, 13),
        metavar="N",
        required=True,
        help="how many cycles before the current one, 1 to 12",
    )
    dry = commands.add_parser("alerts", help="show the alerts that would fire now")
    # Raising and sending alerts is the sync's work, under its lock.
    dry.add_argument(
        "--dry-run", action="store_true", required=True, help="print them and write nothing"
    )
    commands.add_parser("notify-test", help="send one test notification to Home Assistant")
    args = parser.parse_args(argv)
    command = args.command

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        logging.getLogger("tally").error("bad setting: %s", exc)
        return 2
    if command == "alerts":
        return _dry_run(settings)
    if command == "notify-test":
        return _notify_test(settings)
    if command == "backfill":
        return sync.backfill(settings, args.cycles)
    return sync.run(settings)


def _dry_run(settings: Settings) -> int:
    try:
        with db.connect(settings.db_path) as conn:
            found = [a for a in alerts.evaluate(conn, settings, datetime.now(UTC)) if a.send]
    except (OSError, sqlite3.Error) as exc:
        logging.getLogger("tally").error("cannot use the ledger in %s: %s", settings.data_dir, exc)
        return 1
    for alert in found:
        print(f"{alert.severity}: {alert.title} [{alert.key}]\n  {alert.message}")
    if not found:
        print("Nothing would fire now.")
    return 0


def _notify_test(settings: Settings) -> int:
    if not settings.notify_configured:
        print("Set HA_URL, HA_TOKEN, and HA_NOTIFY_SERVICE first.")
        return 1
    try:
        status = notify.send(settings, "tally test", "A test notification from tally.")
    except Exception as exc:  # the type only: nothing that could quote the request
        print(f"No answer from Home Assistant ({type(exc).__name__}).")
        return 1
    print(f"Home Assistant answered HTTP {status}.")
    return 0 if status < 300 else 1


if __name__ == "__main__":
    sys.exit(main())
