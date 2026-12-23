import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from werkzeug.datastructures import Headers

from tally import auth
from tally.auth import Gate

TEAM = "team.example.com"
AUD = "made-up-audience"
LOOPBACK = "127.0.0.1"
LAN = "10.1.2.3"
PUBLIC = "192.0.2.10"  # a documentation address, outside the default LAN_CIDRS
ACCESS = {"CF_TEAM_DOMAIN": TEAM, "CF_AUD": AUD}


@pytest.fixture(scope="module")
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def certs(signing_key, monkeypatch):
    """Serve the team's certs, and count how often they are fetched."""
    jwk = jwt.algorithms.RSAAlgorithm.to_jwk(signing_key.public_key(), as_dict=True)
    fetched = []

    def fetch(url):
        fetched.append(url)
        return {"keys": [{**jwk, "kid": "one", "alg": "RS256", "use": "sig"}]}

    monkeypatch.setattr(auth, "_fetch_json", fetch)
    return fetched


@pytest.fixture
def token(signing_key):
    def make(key=signing_key, kid="one", algorithm="RS256", **changes):
        now = int(time.time())
        claims = {
            "aud": [AUD],
            "iss": f"https://{TEAM}",
            "email": "alex@example.com",
            "iat": now,
            "exp": now + 60,
            **changes,
        }
        claims = {name: value for name, value in claims.items() if value is not None}
        return jwt.encode(claims, key, algorithm=algorithm, headers={"kid": kid})

    return make


@pytest.fixture
def allows(make_settings):
    def check(peer, host="tally.example.com", settings=None, **headers):
        gate = Gate(make_settings(**(settings or {})))
        sent = Headers([("Host", host)])
        for name, value in headers.items():
            sent[name.replace("_", "-")] = value
        return gate.allows(sent, peer)

    return check


def test_valid_access_token(allows, certs, token):
    assert allows(PUBLIC, settings=ACCESS, Cf_Access_Jwt_Assertion=token())
    assert certs == [f"https://{TEAM}/cdn-cgi/access/certs"]


@pytest.mark.parametrize(
    "changes",
    [
        {"aud": ["another-app"]},
        {"iss": "https://other.example.com"},
        {"exp": int(time.time()) - 3600},
        {"exp": None},
        {"aud": None},
        {"kid": "unknown"},
        {"key": rsa.generate_private_key(public_exponent=65537, key_size=2048)},
        {"key": "a-shared-secret-that-is-long-enough", "algorithm": "HS256"},
    ],
)
def test_bad_access_token(allows, certs, token, changes):
    assert not allows(PUBLIC, settings=ACCESS, Cf_Access_Jwt_Assertion=token(**changes))


def test_allowed_emails(allows, certs, token):
    settings = {**ACCESS, "ALLOWED_EMAILS": "Alex@example.com, sam@example.com"}
    assert allows(PUBLIC, settings=settings, Cf_Access_Jwt_Assertion=token())
    for email in ("bob@example.com", None):
        other = token(email=email)
        assert not allows(PUBLIC, settings=settings, Cf_Access_Jwt_Assertion=other)


def test_access_token_without_access_settings(allows, certs, token):
    assert not allows(PUBLIC, Cf_Access_Jwt_Assertion=token())


@pytest.mark.parametrize("value", ["", "garbage"])
def test_bad_token_is_refused_even_from_the_lan(allows, certs, value):
    assert allows(LAN, host="10.0.0.5:8795", settings=ACCESS)
    assert not allows(LAN, host="10.0.0.5:8795", settings=ACCESS, Cf_Access_Jwt_Assertion=value)


def test_certs_are_cached(make_settings, certs, token):
    gate = Gate(make_settings(**ACCESS))
    for kid in ("one", "one", "made-up", "made-up"):
        gate.allows(Headers({"Cf-Access-Jwt-Assertion": token(kid=kid)}), PUBLIC)
    assert len(certs) == 1


def test_certs_unreachable(allows, monkeypatch, token):
    def fail(url):
        raise OSError

    monkeypatch.setattr(auth, "_fetch_json", fail)
    assert not allows(LOOPBACK, "localhost", ACCESS, Cf_Access_Jwt_Assertion=token())


@pytest.mark.parametrize("peer", [LOOPBACK, "::1", LAN, "::ffff:10.1.2.3"])
@pytest.mark.parametrize("host", ["10.0.0.5:8795", "localhost", "LOCALHOST:8795", "[::1]:8795"])
def test_lan(allows, peer, host):
    assert allows(peer, host)


def test_lan_hosts(allows):
    assert not allows(LAN, "tally.example.com:8795")
    assert allows(LAN, "Tally.example.com:8795", {"LAN_HOSTS": "tally.example.com"})


@pytest.mark.parametrize("host", ["rebound.example.com", "", "localhost.example.com"])
def test_lan_peer_with_foreign_host(allows, host):
    assert not allows(LAN, host)


def test_tunnelled_request_without_access_header(allows):
    """cloudflared connects from loopback, so only the Host shows it is not local."""
    assert not allows(LOOPBACK, "tally.example.com")
    # Even a tunnel set up to rewrite Host is refused, by the headers Cloudflare adds.
    assert not allows(LOOPBACK, "localhost", Cf_Ray="made-up")
    assert not allows(LOOPBACK, "localhost", Cf_Connecting_Ip=PUBLIC)


@pytest.mark.parametrize("peer", [PUBLIC, None, "garbage"])
def test_public_peer(allows, peer):
    assert not allows(peer, "10.0.0.5")
    assert not allows(peer, "localhost")


def test_lan_cidrs(allows):
    settings = {"LAN_CIDRS": "192.0.2.0/24"}
    assert allows(PUBLIC, "192.0.2.1", settings)
    assert not allows(LAN, "192.0.2.1", settings)


def test_bearer_token(allows):
    settings = {"API_TOKEN": "made-up-token"}
    assert allows(PUBLIC, settings=settings, Authorization="Bearer made-up-token")
    for wrong in ("Bearer nope", "Bearer ", "Bearer \u00e9", "Basic made-up-token"):
        assert not allows(PUBLIC, settings=settings, Authorization=wrong)
    assert not allows(PUBLIC, Authorization="Bearer ")
