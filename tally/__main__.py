"""Command line entry point: ``python3 -m tally sync``."""

import argparse
import logging
import sys

from . import sync
from .settings import Settings, SettingsError


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="tally")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("sync", help="fetch cost data from Anthropic into the ledger")
    parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    try:
        settings = Settings.from_env()
    except SettingsError as exc:
        logging.getLogger("tally").error("bad setting: %s", exc)
        return 2
    return sync.run(settings)


if __name__ == "__main__":
    sys.exit(main())
