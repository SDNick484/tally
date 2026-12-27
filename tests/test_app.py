import pytest

from tally.app import create_app

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
}


@pytest.fixture
def client(make_settings):
    return create_app(make_settings()).test_client()


def get(client, path, host="localhost", peer="127.0.0.1"):
    response = client.get(path, headers={"Host": host}, environ_base={"REMOTE_ADDR": peer})
    for name, value in SECURITY_HEADERS.items():
        assert response.headers[name] == value
    return response


def test_healthz_needs_no_login(client):
    response = get(client, "/healthz", "tally.example.com", "192.0.2.10")
    assert response.status_code == 200
    # No commit: only ha-deploy writes the file that names it.
    assert response.json == {"status": "ok", "commit": None, "repo": None}


def test_healthz_reports_a_broken_database(make_settings, tmp_path):
    client = create_app(make_settings(DATA_DIR=str(tmp_path / "missing"))).test_client()
    assert get(client, "/healthz").status_code == 503


@pytest.mark.parametrize("path", ["/", "/api/summary", "/no-such-page"])
def test_everything_else_needs_access(client, path):
    # What a tunnelled request without the Access header looks like.
    assert get(client, path, "tally.example.com", "127.0.0.1").status_code == 403
    assert get(client, path, "localhost", "192.0.2.10").status_code == 403


def test_api_summary(client):
    data = get(client, "/api/summary").json
    assert set(data) == {
        "configured",
        "cycle_start",
        "cycle_end",
        "credit_usd",
        "credit_micro_usd",
        "spent_usd",
        "spent_micro_usd",
        "remaining_usd",
        "remaining_micro_usd",
        "projected_usd",
        "projected_micro_usd",
        "by_app",
        "by_model",
        "by_day",
        "last_sync_at",
        "last_sync_ok",
        "last_sync_error",
        "data_refreshed_at",
        "stale",
        "alerts",
    }
    assert data["credit_usd"] == "100.00"
    assert data["credit_micro_usd"] == 100_000_000
    assert data["configured"] is False


def test_index_is_a_page(client):
    response = get(client, "/")
    assert response.mimetype == "text/html"
    assert "not configured" in response.text
