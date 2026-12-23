"""Who may read the ledger: a verified Cloudflare Access user, a holder of the API token,
or a device on the LAN."""

import hmac
import ipaddress
import json
import logging
import threading
import time
import urllib.request
from collections.abc import Mapping
from urllib.parse import urlsplit

import jwt

from . import __version__
from .settings import Settings

log = logging.getLogger(__name__)

CERTS_MAX_AGE = 3600
CERTS_MIN_AGE = 60
CLOCK_SKEW = 30
CLAUDE_ORIGINS = ("https://claude.ai", "https://claude.com")


class Gate:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._certs = _Certs(f"https://{settings.cf_team_domain}/cdn-cgi/access/certs")

    def allows(self, headers: Mapping[str, str], peer: str | None) -> bool:
        """Decide one request from its headers and the address it really came from."""
        token = headers.get("Cf-Access-Jwt-Assertion")
        if token is not None:
            # A token that fails is refused outright, even from the LAN.
            return self._access_token_ok(token)
        return self._bearer_ok(headers) or self._lan_ok(headers, peer)

    def mcp_token_ok(self, headers: Mapping[str, str]) -> bool:
        scheme, _, token = headers.get("Authorization", "").partition(" ")
        sent = token.strip().encode()
        # A list, not any() over a generator: every entry is compared, match or not.
        matches = [hmac.compare_digest(sent, t.encode()) for t in self._settings.mcp_tokens]
        return scheme.lower() == "bearer" and any(matches)

    def origin_ok(self, origin: str | None) -> bool:
        """Against DNS rebinding: a browser names the page's site in Origin, so only local
        names and Claude's own sites pass. Other clients send none."""
        if origin is None or origin in CLAUDE_ORIGINS:
            return True
        try:
            parts = urlsplit(origin)
        except ValueError:
            return False
        return parts.scheme in ("http", "https") and self._local_host(parts.netloc)

    def _access_token_ok(self, token: str) -> bool:
        settings = self._settings
        if not (settings.cf_team_domain and settings.cf_aud):
            log.warning("refused an Access token: CF_TEAM_DOMAIN and CF_AUD are not both set")
            return False
        try:
            claims = jwt.decode(
                token,
                self._certs.key(jwt.get_unverified_header(token).get("kid")),
                algorithms=["RS256"],
                audience=settings.cf_aud,
                issuer=f"https://{settings.cf_team_domain}",
                leeway=CLOCK_SKEW,
                options={"require": ["exp", "aud", "iss"]},
            )
        except (jwt.PyJWTError, OSError, ValueError) as exc:
            log.warning("refused an Access token: %s", type(exc).__name__)
            return False
        if not settings.allowed_emails:
            return True
        return str(claims.get("email", "")).lower() in settings.allowed_emails

    def _bearer_ok(self, headers: Mapping[str, str]) -> bool:
        scheme, _, token = headers.get("Authorization", "").partition(" ")
        expected = self._settings.api_token
        return (
            bool(expected)
            and scheme.lower() == "bearer"
            and hmac.compare_digest(token.strip().encode(), expected.encode())
        )

    def _lan_ok(self, headers: Mapping[str, str], peer: str | None) -> bool:
        # cloudflared connects from this host or the LAN, so the peer address alone does
        # not tell a tunnelled request from a local one. Cloudflare marks the ones it
        # forwards, and the Host rule catches those as well as DNS rebinding.
        if "Cf-Ray" in headers or "Cf-Connecting-Ip" in headers:
            return False
        address = _address(peer or "")
        return (
            address is not None
            and any(address in network for network in self._settings.lan_cidrs)
            and self._local_host(headers.get("Host", ""))
        )

    def _local_host(self, host: str) -> bool:
        if host.startswith("["):
            name = host[1:].partition("]")[0]
        else:
            name = host.partition(":")[0].lower()
        return name == "localhost" or name in self._settings.lan_hosts or _address(name) is not None


def _address(text: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


class _Certs:
    """The team's signing keys, kept for an hour. An unknown key ID fetches them early,
    but at most once a minute, so that made-up IDs cannot cause a stream of requests."""

    def __init__(self, url: str):
        self._url = url
        self._lock = threading.Lock()
        self._keys: dict = {}
        self._fetched_at: float | None = None

    def key(self, key_id: str | None):
        with self._lock:
            age = None if self._fetched_at is None else time.monotonic() - self._fetched_at
            if (
                age is None
                or age > CERTS_MAX_AGE
                or (key_id not in self._keys and age > CERTS_MIN_AGE)
            ):
                key_set = jwt.PyJWKSet.from_dict(_fetch_json(self._url))
                self._keys = {key.key_id: key.key for key in key_set.keys}
                self._fetched_at = time.monotonic()
            if key_id not in self._keys:
                raise jwt.InvalidKeyError("unknown key ID")
            return self._keys[key_id]


def _fetch_json(url: str) -> dict:
    request = urllib.request.Request(url, headers={"User-Agent": f"tally/{__version__}"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.load(response)
