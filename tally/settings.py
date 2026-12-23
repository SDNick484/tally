"""Settings, read from the environment.

On a host they live in /etc/conf.d/tally. Adding one means a field and a line in
``from_env`` here, a row in the README's table, and a line in ``settings_table``
in installer/setup-head.sh; a test fails when the three disagree.
"""

import ipaddress
import os
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, tzinfo
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

DEFAULT_LAN_CIDRS = "127.0.0.0/8,::1/128,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16"
MICRO_PER_USD = 1_000_000
MAX_BUDGET_USD = 1_000_000_000


class SettingsError(ValueError):
    """A setting has a value tally cannot use. The message never holds a secret."""


@dataclass(frozen=True)
class Settings:
    port: int
    bind: str
    data_dir: Path
    admin_key: str = field(repr=False)
    base_url: str
    credit_micro_usd: int
    cycle_day: int
    tz: tzinfo
    app_aliases: Mapping[str, str]
    app_budgets: Mapping[str, int]  # micro-USD by app name
    cf_team_domain: str
    cf_aud: str
    allowed_emails: frozenset[str]
    lan_cidrs: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]
    lan_hosts: frozenset[str]
    api_token: str = field(repr=False)
    mcp_tokens: tuple[str, ...] = field(repr=False)
    alert_thresholds: tuple[int, ...]
    anomaly_multiple_millionths: int
    anomaly_min_micro_usd: int
    alert_new_usage: bool
    ha_url: str
    ha_token: str = field(repr=False)
    ha_notify_service: str

    @property
    def configured(self) -> bool:
        return bool(self.admin_key)

    @property
    def notify_configured(self) -> bool:
        return bool(self.ha_url and self.ha_token and self.ha_notify_service)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "tally.db"

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env

        def get(name: str, default: str = "") -> str:
            # Set but empty means the default, as in a conf.d file.
            return (env.get(name) or "").strip() or default

        return cls(
            port=_integer("PORT", get("PORT", "8795"), 1, 65535),
            bind=get("BIND", "0.0.0.0"),
            data_dir=Path(get("DATA_DIR", "/var/lib/tally")),
            admin_key=_secret("ANTHROPIC_ADMIN_KEY", get("ANTHROPIC_ADMIN_KEY")),
            base_url=_base_url(get("ANTHROPIC_BASE_URL", "https://api.anthropic.com")),
            credit_micro_usd=_micro_usd("CREDIT_USD", get("CREDIT_USD", "100")),
            cycle_day=_integer("CYCLE_DAY", get("CYCLE_DAY", "1"), 1, 31),
            tz=_timezone(get("TZ", "UTC")),
            app_aliases=_aliases(get("APP_ALIASES")),
            app_budgets=_budgets(get("APP_BUDGETS")),
            cf_team_domain=_hostname("CF_TEAM_DOMAIN", get("CF_TEAM_DOMAIN")),
            cf_aud=get("CF_AUD"),
            allowed_emails=frozenset(_items("ALLOWED_EMAILS", get("ALLOWED_EMAILS").lower())),
            lan_cidrs=_networks(get("LAN_CIDRS", DEFAULT_LAN_CIDRS)),
            lan_hosts=frozenset(_items("LAN_HOSTS", get("LAN_HOSTS").lower())),
            api_token=_secret("API_TOKEN", get("API_TOKEN")),
            mcp_tokens=_tokens("MCP_TOKEN", get("MCP_TOKEN")),
            alert_thresholds=_percentages("ALERT_THRESHOLDS", get("ALERT_THRESHOLDS", "50,80,100")),
            anomaly_multiple_millionths=_multiple("ANOMALY_MULTIPLE", get("ANOMALY_MULTIPLE", "3")),
            anomaly_min_micro_usd=_micro_usd("ANOMALY_MIN_USD", get("ANOMALY_MIN_USD", "1.00")),
            alert_new_usage=_flag("ALERT_NEW_USAGE", get("ALERT_NEW_USAGE", "1")),
            ha_url=_ha_url(get("HA_URL")),
            ha_token=_secret("HA_TOKEN", get("HA_TOKEN")),
            ha_notify_service=_service("HA_NOTIFY_SERVICE", get("HA_NOTIFY_SERVICE")),
        )


def _integer(name: str, text: str, low: int, high: int) -> int:
    try:
        value = int(text)
    except ValueError:
        value = low - 1
    if not low <= value <= high:
        raise SettingsError(f"{name} must be a whole number from {low} to {high}")
    return value


def _flag(name: str, text: str) -> bool:
    if text not in ("0", "1"):
        raise SettingsError(f"{name} must be 1 (on) or 0 (off)")
    return text == "1"


def _micro_usd(name: str, text: str) -> int:
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal(-1)
    if not value.is_finite() or value < 0:
        raise SettingsError(f"{name} must be an amount in USD, such as 100 or 12.50")
    return int(value * MICRO_PER_USD)


def _percentages(name: str, text: str) -> tuple[int, ...]:
    return tuple(sorted({_integer(name, item, 1, 1000) for item in _items(name, text)}))


def _multiple(name: str, text: str) -> int:
    """A factor from 1 to 1000, in millionths, so that comparing with it stays exact."""
    try:
        value = Decimal(text)
    except InvalidOperation:
        value = Decimal(0)
    if not value.is_finite() or not 1 <= value <= 1000:
        raise SettingsError(f"{name} must be a number from 1 to 1000, such as 3 or 2.5")
    return int(value * 1_000_000)


def _ha_url(text: str) -> str:
    # The message leaves the value out: a URL can carry a password.
    problem = SettingsError("HA_URL must be an http or https URL, without a login or a query")
    if not text:
        return ""
    if not re.fullmatch(r"[\x21-\x7e]+", text) or "?" in text or "#" in text:
        raise problem
    try:
        parts = urlsplit(text)
        _ = parts.port  # raises when the port is not a number
    except ValueError:
        raise problem from None
    if parts.scheme not in ("http", "https") or not parts.hostname or "@" in parts.netloc:
        raise problem
    return text.rstrip("/")


def _service(name: str, text: str) -> str:
    # It goes into the request's path.
    if text and not re.fullmatch(r"[A-Za-z0-9_]+", text):
        raise SettingsError(
            f"{name} must be letters, digits, and underscores, such as mobile_app_phone "
            '(without "notify.")'
        )
    return text


def _secret(name: str, text: str) -> str:
    # http.client quotes a header value it rejects, so a malformed key has to be
    # caught here, where the message can leave it out.
    if text and not re.fullmatch(r"[\x21-\x7e]+", text):
        raise SettingsError(f"{name} contains spaces or characters that are not plain ASCII")
    return text


def _tokens(name: str, text: str) -> tuple[str, ...]:
    """Comma-separated secrets, so that one can be rotated. Empty entries are dropped."""
    return tuple(_secret(name, item.strip()) for item in text.split(",") if item.strip())


def _base_url(text: str) -> str:
    parts = urlsplit(text)
    loopback = parts.hostname in ("127.0.0.1", "localhost", "::1")
    if not parts.hostname or not (parts.scheme == "https" or (parts.scheme == "http" and loopback)):
        raise SettingsError("ANTHROPIC_BASE_URL must be an https URL")
    return text.rstrip("/")


def _timezone(text: str) -> tzinfo:
    if text == "UTC":
        return UTC  # works on a host without tzdata
    try:
        return ZoneInfo(text)
    except (OSError, ValueError, KeyError):
        raise SettingsError(
            "TZ must be a time zone name such as America/New_York (is tzdata installed?)"
        ) from None


def _items(name: str, text: str) -> list[str]:
    items = [item.strip() for item in text.split(",") if item.strip()]
    if text and not items:
        # Reading "," as unset would turn a restriction off.
        raise SettingsError(f"{name} is set but lists nothing")
    return items


def _pairs(name: str, text: str, shape: str) -> Iterator[tuple[str, str, str]]:
    """Each entry of a comma-separated list, as ``(entry, left, right)``. It is split at the
    last "=", because a key's name may contain one."""
    for item in _items(name, text):
        left, _, right = item.rpartition("=")
        if not left.strip() or not right.strip():
            raise SettingsError(f"{name} must be comma-separated {shape} pairs, not {item!r}")
        yield item, left.strip(), right.strip()


def _aliases(text: str) -> dict[str, str]:
    return {key_name: app for _, key_name, app in _pairs("APP_ALIASES", text, "key-name=app")}


def _budgets(text: str) -> dict[str, int]:
    budgets = {}
    for item, app, amount in _pairs("APP_BUDGETS", text, "app=usd"):
        try:
            value = Decimal(amount)
        except InvalidOperation:
            value = Decimal(-1)
        # The upper limit keeps something like 1e999999999 from overflowing.
        if not value.is_finite() or not 0 <= value <= MAX_BUDGET_USD:
            raise SettingsError(f"APP_BUDGETS: {item!r} needs an amount in USD, such as 30 or 7.50")
        if app in budgets:
            raise SettingsError(f"APP_BUDGETS lists {app!r} twice; the second entry is {item!r}")
        budgets[app] = int(value * MICRO_PER_USD)
    return budgets


def _hostname(name: str, text: str) -> str:
    if text and not re.fullmatch(r"[A-Za-z0-9.-]+", text):
        raise SettingsError(f"{name} must be a bare hostname, without https:// or a path")
    return text.lower()


def _networks(text: str) -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    try:
        return tuple(ipaddress.ip_network(item) for item in _items("LAN_CIDRS", text))
    except ValueError as exc:
        raise SettingsError(f"LAN_CIDRS: {exc}") from None
