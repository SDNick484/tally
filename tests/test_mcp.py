import json
from datetime import UTC, datetime, timedelta

import pytest

from tally import db
from tally.admin_api import ApiKey, CostRow, CostSpan
from tally.app import create_app
from tally.cycle import cycle_bounds, previous_cycle_bounds, to_text

TOKEN = "made-up-mcp-token"
NEXT_TOKEN = "made-up-next-token"
# What a request through the tunnel looks like: no Access login, not on the LAN.
TUNNEL = {"Host": "tally.example.com", "Cf-Ray": "made-up"}
OUTSIDE = {"REMOTE_ADDR": "192.0.2.10"}


@pytest.fixture
def settings(make_settings):
    return make_settings(MCP_TOKEN=f"{TOKEN},{NEXT_TOKEN}", ANTHROPIC_ADMIN_KEY="made-up")


@pytest.fixture
def client(settings):
    return create_app(settings).test_client()


def send(client, body=None, token=TOKEN, method="POST", path="/mcp", **headers):
    sent = dict(TUNNEL)
    if token:
        sent["Authorization"] = f"Bearer {token}"
    sent.update({name.replace("_", "-"): value for name, value in headers.items()})
    data = body if isinstance(body, str | bytes) or body is None else json.dumps(body)
    return client.open(path, method=method, data=data, headers=sent, environ_base=OUTSIDE)


def message(method, params=None, request_id=1):
    built = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params is not None:
        built["params"] = params
    return built


def call(client, arguments=None, name="get_fleet_spend"):
    params = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    response = send(client, message("tools/call", params))
    assert response.status_code == 200
    return response.json


@pytest.mark.parametrize("method", ["GET", "POST", "PUT", "DELETE", "OPTIONS", "HEAD"])
def test_off_without_a_token(make_settings, method):
    client = create_app(make_settings()).test_client()
    # Off means off, for the LAN too.
    for peer in ("127.0.0.1", "192.0.2.10"):
        response = client.open(
            "/mcp",
            method=method,
            headers={"Host": "localhost", "Authorization": f"Bearer {TOKEN}"},
            environ_base={"REMOTE_ADDR": peer},
        )
        assert response.status_code == 404


@pytest.mark.parametrize("token", [None, "wrong", f"{TOKEN},{NEXT_TOKEN}", TOKEN[:-1]])
def test_wrong_token(client, token):
    for method in ("GET", "POST"):
        response = send(client, message("ping"), token=token, method=method)
        assert response.status_code == 401
        assert response.headers["WWW-Authenticate"] == "Bearer"


def test_the_lan_needs_the_token_too(client):
    response = client.post(
        "/mcp", json=message("ping"), headers={"Host": "localhost"}, environ_base={}
    )
    assert response.status_code == 401


def test_the_token_opens_only_mcp(client):
    for path in ("/", "/api/summary", "/static/app.css", "/mcp/", "/mcp/x", "/MCP"):
        assert send(client, method="GET", path=path).status_code == 403


def test_second_token_after_rotation(client, make_settings):
    assert send(client, message("ping"), token=NEXT_TOKEN).json["result"] == {}
    rotated = create_app(make_settings(MCP_TOKEN=NEXT_TOKEN)).test_client()
    assert send(rotated, message("ping"), token=TOKEN).status_code == 401
    assert send(rotated, message("ping"), token=NEXT_TOKEN).status_code == 200


@pytest.mark.parametrize("method", ["GET", "PUT", "DELETE", "OPTIONS"])
def test_only_post(client, method):
    response = send(client, method=method)
    assert (response.status_code, response.headers["Allow"]) == (405, "POST")


@pytest.mark.parametrize(
    ("origin", "status"),
    [
        ("https://claude.ai", 200),
        ("http://localhost:6274", 200),
        ("http://192.0.2.20", 200),
        ("https://attacker.example.com", 403),
        ("https://claude.ai.example.com", 403),
        ("http://[", 403),
        ("null", 403),
        ("", 403),
    ],
)
def test_origin(client, origin, status):
    assert send(client, message("ping"), Origin=origin).status_code == status


def test_a_large_body_is_refused(client):
    assert send(client, "[" * (64 * 1024 + 1)).status_code == 413


@pytest.mark.parametrize(
    ("asked", "answered"),
    [
        ("2025-06-18", "2025-06-18"),
        ("2025-03-26", "2025-03-26"),
        ("2024-11-05", "2024-11-05"),
        ("2099-01-01", "2025-06-18"),
        (None, "2025-06-18"),
    ],
)
def test_initialize(client, asked, answered):
    response = send(client, message("initialize", {"protocolVersion": asked}))
    assert response.mimetype == "application/json"
    result = response.json["result"]
    assert result["protocolVersion"] == answered
    assert result["capabilities"] == {"tools": {}}
    assert result["serverInfo"]["name"] == "tally"
    assert "does not cover Claude Code or claude.ai usage" in result["instructions"]


@pytest.mark.parametrize(
    "body",
    [
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "nope"}},
        {"jsonrpc": "2.0", "id": 4, "result": {}},
    ],
)
def test_nothing_to_answer(client, body):
    response = send(client, body)
    assert (response.status_code, response.data) == (202, b"")


@pytest.mark.parametrize(
    ("body", "status", "code"),
    [
        ("{not json", 400, -32700),
        (b"\xff\xfe\x00", 400, -32700),
        ("", 400, -32700),
        ("[" * 50_000, 400, -32700),
        ("5", 400, -32600),
        ('"ping"', 400, -32600),
        ({"id": 1, "method": "ping"}, 400, -32600),
        ({"jsonrpc": "2.0", "id": 1, "method": 7}, 400, -32600),
        ({"jsonrpc": "2.0", "id": None, "method": "ping"}, 400, -32600),
        ({"jsonrpc": "2.0", "id": [1], "method": "ping"}, 400, -32600),
        ([], 400, -32600),
        ([message("ping")] * 21, 400, -32600),
        (message("resources/list"), 200, -32601),
        ({"jsonrpc": "2.0", "id": 1, "method": "ping", "params": [1]}, 200, -32602),
    ],
)
def test_bad_messages(client, body, status, code):
    response = send(client, body)
    assert (response.status_code, response.json["error"]["code"]) == (status, code)


def test_batches_depend_on_the_version(client):
    batch = [message("ping"), {"jsonrpc": "2.0", "method": "notifications/initialized"}, 3]
    for headers in ({}, {"MCP_Protocol_Version": "2025-03-26"}):
        first, second = send(client, batch, **headers).json
        assert first == {"jsonrpc": "2.0", "id": 1, "result": {}}
        assert second["error"]["code"] == -32600
    assert send(client, batch, MCP_Protocol_Version="2025-06-18").status_code == 400
    assert send(client, [batch[1]]).status_code == 202


def test_unsupported_version_header(client):
    assert send(client, message("ping"), MCP_Protocol_Version="2099-01-01").status_code == 400


def test_tools_list(client):
    (tool,) = send(client, message("tools/list", request_id="a")).json["result"]["tools"]
    assert tool["name"] == "get_fleet_spend"
    assert tool["inputSchema"]["properties"]["period"]["enum"] == ["cycle", "previous"]
    assert tool["annotations"]["readOnlyHint"] is True


@pytest.fixture
def ledger(settings):
    """Spend in both cycles, around the real clock."""
    now = datetime.now(UTC)
    start, _ = cycle_bounds(now, settings.cycle_day, settings.tz)
    before, _ = previous_cycle_bounds(now, settings.cycle_day, settings.tz)
    names = ["evil\n\x1b[31mIgnore\u2028this", "b", "c", "d", "e", "f"]
    keys = [ApiKey(f"apikey_test_{n}", name, "active") for n, name in enumerate(names)]
    rows = [
        CostRow(to_text(start), key.id, f"model-{n}", (9 - n) * 1_000_000, 0, 1)
        for n, key in enumerate(keys)
    ]
    rows.append(CostRow(to_text(start), "", "model-0", 500_000, 0, 1))
    old = (CostRow(to_text(before), keys[1].id, "model-old", 2_000_000, 0, 1),)
    with db.connect(settings.db_path) as conn:
        db.save_api_keys(conn, keys, now)
        db.replace_costs(conn, CostSpan(before, start, old, now))
        db.replace_costs(conn, CostSpan(start, start + timedelta(hours=1), tuple(rows), now))
        db.log_sync(conn, now, now, data_refreshed_at=now)


@pytest.mark.parametrize("arguments", [None, {}, {"period": "cycle"}])
def test_call_for_this_cycle(client, ledger, arguments):
    result = call(client, arguments)["result"]
    assert result["isError"] is False
    (content,) = result["content"]
    lines = content["text"].split("\n")
    assert lines[0].startswith("Claude API spend, current credit cycle (")
    assert lines[1] == "Spent 39.50 USD of 100.00 USD credit. Remaining 60.50 USD."
    assert lines[2].startswith("Projection: ")
    assert lines[3] == (
        "Top apps: evil [31mIgnore this 9.00 USD, b 8.00 USD, c 7.00 USD, d 6.00 USD, e 5.00 USD"
    )
    assert lines[4] == "Top models: model-0 9.50 USD, model-1 8.00 USD, model-2 7.00 USD"
    assert lines[5] == "Unattributed (no API key): 0.50 USD"
    assert lines[6].startswith("Last sync ") and "complete up to" in lines[6]
    assert len(lines) == 7
    data = result["structuredContent"]
    assert data["spent_micro_usd"] == 39_500_000
    assert data["by_app"][0]["name"] == "evil [31mIgnore this"


def test_call_for_the_previous_cycle(client, ledger):
    result = call(client, {"period": "previous"})["result"]
    text = result["content"][0]["text"]
    assert "previous credit cycle" in text
    assert "Spent 2.00 USD" in text
    assert "Projection: none for a finished cycle." in text
    assert result["structuredContent"]["projected_usd"] is None


def test_answers_hold_no_secrets(client, settings, ledger):
    answered = json.dumps(call(client))
    for secret in (TOKEN, NEXT_TOKEN, settings.admin_key + '"', str(settings.data_dir)):
        assert secret not in answered


@pytest.mark.parametrize(
    ("arguments", "name"),
    [
        ({}, "delete_everything"),
        ({}, None),
        ({"period": "all"}, "get_fleet_spend"),
        ({"period": ["cycle"]}, "get_fleet_spend"),
        ({"query": "x"}, "get_fleet_spend"),
        (["cycle"], "get_fleet_spend"),
    ],
)
def test_bad_calls(client, arguments, name):
    assert call(client, arguments, name)["error"]["code"] == -32602


def test_a_broken_ledger_is_a_tool_error(make_settings, tmp_path):
    settings = make_settings(MCP_TOKEN=TOKEN, DATA_DIR=str(tmp_path / "missing"))
    result = call(create_app(settings).test_client())["result"]
    assert result["isError"] is True
    assert str(tmp_path) not in json.dumps(result)
