"""The home page: the summary, worded and measured for the template.

The Content-Security-Policy forbids inline styles, so a bar's length is one of the
classes ``w-0`` to ``w-100`` in static/app.css, chosen here.
"""

from collections.abc import Set
from datetime import date, datetime, timedelta

from flask import render_template

from .cycle import from_text
from .settings import Settings
from .summary import UNATTRIBUTED, usd

WARN_PERCENT = 80
SHOWN_ALERTS = 5


def render(data: dict, settings: Settings, now: datetime, raw_ids: Set[str]) -> str:
    """The page for ``data``. ``raw_ids`` are the key IDs that have no name."""
    if not data["configured"]:
        return render_template("index.html", configured=False)
    return render_template(
        "index.html",
        configured=True,
        data=data,
        banner=_banner(data),
        alerts=_alerts(data["alerts"], settings),
        more_alerts=max(0, len(data["alerts"]) - SHOWN_ALERTS),
        cycle=_cycle(data, settings, now),
        projection=_projection(data),
        by_app=_groups(data["by_app"], raw_ids, last=UNATTRIBUTED),
        by_model=_groups(data["by_model"], frozenset()),
        by_day=_days(data["by_day"]),
        freshness=_freshness(data, settings, now),
    )


def _width(part: int, whole: int) -> int:
    """A bar's length in percent. Rounded down, so it looks full only when it is, but
    anything above zero still shows."""
    if part <= 0:
        return 0
    if whole <= 0:
        return 100
    return max(1, min(100, part * 100 // whole))


def _day_name(day: date) -> str:
    return f"{day.day} {day:%B}"


def _banner(data: dict) -> dict | None:
    failed = data["last_sync_ok"] is False
    if not (failed or data["stale"]):
        return None
    problems = []
    if failed:
        problems.append("The last sync failed.")
    if data["stale"]:
        problems.append("No sync has succeeded in the last 3 hours, so these figures may be old.")
    return {"text": " ".join(problems), "error": data["last_sync_error"] if failed else None}


def _alerts(alerts: list[dict], settings: Settings) -> list[dict]:
    return [
        {**alert, "day": _day_name(from_text(alert["created_at"]).astimezone(settings.tz).date())}
        for alert in alerts[:SHOWN_ALERTS]
    ]


def _cycle(data: dict, settings: Settings, now: datetime) -> dict:
    start = datetime.fromisoformat(data["cycle_start"])
    end = datetime.fromisoformat(data["cycle_end"])
    spent, credit = data["spent_micro_usd"], data["credit_micro_usd"]

    level, note = "", None
    if spent > 0 and spent >= credit:
        level, note = "alert", "Alert: the whole credit is spent."
    elif spent > 0 and spent * 100 >= credit * WARN_PERCENT:
        level, note = "warning", f"Warning: {WARN_PERCENT} percent or more of the credit is spent."

    pace = None
    if data["data_refreshed_at"]:
        covered = min(from_text(data["data_refreshed_at"]), end) - start
        if covered > timedelta(0):
            pace = int(100 * (covered / (end - start)))

    return {
        "width": _width(spent, credit),
        "level": level,
        "note": note,
        "pace": pace,
        "first_day": _day_name(start.date()),
        "last_day": _day_name(end.date() - timedelta(days=1)),
        "days_left": (end.date() - now.astimezone(settings.tz).date()).days,
    }


def _projection(data: dict) -> str:
    if data["projected_usd"] is None:
        return "Not enough of the cycle has passed to project."
    end = _day_name(datetime.fromisoformat(data["cycle_end"]).date())
    over = data["projected_micro_usd"] - data["credit_micro_usd"]
    if over > 0:
        outcome = f"{usd(over)} over the credit"
    else:
        outcome = f"under the credit by {usd(-over)}"
    return f"On pace for {data['projected_usd']} USD by {end}, {outcome}."


def _groups(groups: list[dict], raw_ids: Set[str], last: str | None = None) -> list[dict]:
    total = sum(group["micro_usd"] for group in groups)
    return [
        {
            **group,
            "percent": f"{group['share']:.1%}",
            "width": _width(group["micro_usd"], total),
            "raw": group["name"] in raw_ids,
        }
        # sorted() is stable: the order by spend stays, and `last` moves to the end.
        for group in sorted(groups, key=lambda group: group["name"] == last)
    ]


def _days(days: list[dict]) -> list[dict]:
    largest = max((day["micro_usd"] for day in days), default=0)
    return [
        {
            "date": day["date"],
            "name": _day_name(date.fromisoformat(day["date"])),
            "usd": day["usd"],
            "width": _width(day["micro_usd"], largest),
        }
        for day in reversed(days)
    ]


def _freshness(data: dict, settings: Settings, now: datetime) -> str:
    today = now.astimezone(settings.tz).date()

    def when(text: str) -> str:
        local = from_text(text).astimezone(settings.tz)
        clock = f"{local:%H:%M}"
        return clock if local.date() == today else f"{clock} on {_day_name(local.date())}"

    if data["last_sync_at"] is None:
        sync = "No sync has run yet."
    else:
        outcome = "succeeded" if data["last_sync_ok"] else "failed"
        sync = f"Last sync {when(data['last_sync_at'])}, {outcome}."
    if data["data_refreshed_at"] is None:
        covered = "There is no cost data from Anthropic for this cycle yet."
    else:
        covered = f"Anthropic data is complete up to {when(data['data_refreshed_at'])}."
    return f"{sync} {covered} Times are in {settings.tz}."
