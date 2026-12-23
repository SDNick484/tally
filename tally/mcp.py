"""The MCP endpoint: Streamable HTTP, stateless, JSON answers only, and one read-only tool.

The JSON-RPC is written out here so that tally needs no MCP library. Who may call it is
decided by ``refusal``, before any of the request's body is read.
"""

import json
import logging
import sqlite3
from collections.abc import Callable

from flask import Flask, Response, jsonify, request

from . import __version__
from .auth import Gate
from .settings import Settings
from .summary import as_text, printable

log = logging.getLogger(__name__)

ENDPOINT = "mcp"
# Newest first.
PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
NO_BATCHES = PROTOCOL_VERSIONS[0]
MAX_BATCH = 20
METHODS = ["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602

INSTRUCTIONS = (
    "Tally reports Anthropic API spend for a set of self-hosted apps, by app and model, for "
    "the current credit cycle. Figures lag real usage by 4 to 24 hours. It does not cover "
    "Claude Code or claude.ai usage."
)
PERIODS = ("cycle", "previous")
TOOL = {
    "name": "get_fleet_spend",
    "title": "Fleet spend",
    "description": (
        "Anthropic API spend of the self-hosted apps in a credit cycle: spent, credit, "
        "remaining, projection, and the split by app (with soft budgets), model, and day."
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "period": {
                "type": "string",
                "enum": list(PERIODS),
                "default": "cycle",
                "description": "The current credit cycle, or the previous one.",
            }
        },
        "additionalProperties": False,
    },
    "annotations": {"readOnlyHint": True, "openWorldHint": False},
}


class _RpcError(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def refusal(settings: Settings, gate: Gate) -> Response | None:
    """The answer to a request that may not reach the endpoint, or None when it may."""
    if not settings.mcp_tokens:
        return Response("Not found\n", 404, mimetype="text/plain")
    if not gate.mcp_token_ok(request.headers):
        return Response(
            "Unauthorized\n", 401, {"WWW-Authenticate": "Bearer"}, mimetype="text/plain"
        )
    if not gate.origin_ok(request.headers.get("Origin")):
        return Response("Forbidden origin\n", 403, mimetype="text/plain")
    return None


def register(app: Flask, settings: Settings, report: Callable[[str], dict]) -> None:
    """Add ``/mcp``. ``report`` returns the summary for a period."""

    def call_tool(params: dict) -> dict:
        if params.get("name") != TOOL["name"]:
            raise _RpcError(INVALID_PARAMS, "Unknown tool")
        arguments = params.get("arguments")
        arguments = {} if arguments is None else arguments
        if not isinstance(arguments, dict) or set(arguments) - {"period"}:
            raise _RpcError(INVALID_PARAMS, "The only argument is period")
        period = arguments.get("period", "cycle")
        if period not in PERIODS:
            raise _RpcError(INVALID_PARAMS, 'period must be "cycle" or "previous"')
        try:
            data = report(period)
        except (OSError, sqlite3.Error):
            log.exception("the ledger cannot be read")
            text = "The ledger cannot be read."
            return {"content": [{"type": "text", "text": text}], "isError": True}
        for group in data["by_app"] + data["by_model"]:
            group["name"] = printable(group["name"])
        for group in data["by_app"]:
            for entry in group["kinds"]:
                entry["kind"] = printable(entry["kind"])
        return {
            "content": [{"type": "text", "text": as_text(data, settings.tz, period)}],
            "structuredContent": data,
            "isError": False,
        }

    def result(method: str, params: dict) -> dict:
        if method == "initialize":
            asked = params.get("protocolVersion")
            return {
                "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "tally", "version": __version__},
                "instructions": INSTRUCTIONS,
            }
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [TOOL]}
        if method == "tools/call":
            return call_tool(params)
        raise _RpcError(METHOD_NOT_FOUND, "Method not found")

    def answer(message: object) -> dict | None:
        """The response to one message, or None when it takes none."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error(None, INVALID_REQUEST, "Not a JSON-RPC 2.0 message")
        if "method" not in message and ("result" in message or "error" in message):
            return None  # a response from the client; tally asks nothing, so drop it
        method = message.get("method")
        if not isinstance(method, str):
            return _error(None, INVALID_REQUEST, "method must be a string")
        if "id" not in message:
            return None  # a notification
        request_id = message["id"]
        if type(request_id) not in (str, int):
            return _error(None, INVALID_REQUEST, "id must be a string or a whole number")
        params = message.get("params", {})
        try:
            if not isinstance(params, dict):
                raise _RpcError(INVALID_PARAMS, "params must be an object")
            return {"jsonrpc": "2.0", "id": request_id, "result": result(method, params)}
        except _RpcError as exc:
            return _error(request_id, exc.code, str(exc))

    @app.route("/mcp", endpoint=ENDPOINT, methods=METHODS, provide_automatic_options=False)
    def mcp():
        if request.method != "POST":
            return Response("Method not allowed\n", 405, {"Allow": "POST"}, mimetype="text/plain")
        body = request.get_data()
        try:
            message = json.loads(body)
        except (ValueError, RecursionError):
            return jsonify(_error(None, PARSE_ERROR, "Parse error")), 400

        version = request.headers.get("MCP-Protocol-Version")
        initializing = isinstance(message, dict) and message.get("method") == "initialize"
        if version is not None and version not in PROTOCOL_VERSIONS and not initializing:
            return jsonify(_error(None, INVALID_REQUEST, "Unsupported protocol version")), 400

        if isinstance(message, list):
            # 2025-06-18 removed batches; the older versions require taking them, and a
            # client of those sends no version header or its own.
            if version == NO_BATCHES or not 0 < len(message) <= MAX_BATCH:
                return jsonify(_error(None, INVALID_REQUEST, "Batch not accepted")), 400
            answers = [a for a in map(answer, message) if a is not None]
            return jsonify(answers) if answers else Response(status=202)

        response = answer(message)
        if response is None:
            return Response(status=202)
        invalid = response.get("error", {}).get("code") == INVALID_REQUEST
        return jsonify(response), 400 if invalid else 200


def _error(request_id: str | int | None, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}
