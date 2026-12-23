"""The web app: a health check and the summary, as JSON and as text."""

import logging
import sqlite3
from datetime import UTC, datetime

from flask import Flask, Response, abort, jsonify, request

from . import db
from .auth import Gate
from .settings import Settings
from .summary import as_text, summary

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
}


def create_app(settings: Settings | None = None) -> Flask:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    settings = settings or Settings.from_env()
    gate = Gate(settings)
    app = Flask(__name__, static_folder=None)
    app.json.sort_keys = False

    @app.before_request
    def check_access():
        if request.endpoint != "healthz" and not gate.allows(request.headers, request.remote_addr):
            abort(403)

    @app.after_request
    def add_security_headers(response: Response) -> Response:
        response.headers.update(SECURITY_HEADERS)
        return response

    def current_summary() -> dict:
        with db.connect(settings.db_path) as conn:
            return summary(conn, settings, datetime.now(UTC))

    @app.get("/healthz")
    def healthz():
        try:
            with db.connect(settings.db_path):
                return {"status": "ok"}
        except (OSError, sqlite3.Error):
            app.logger.exception("the database does not open")
            return {"status": "error"}, 503

    @app.get("/api/summary")
    def api_summary():
        return jsonify(current_summary())

    @app.get("/")
    def index():
        return Response(as_text(current_summary()), mimetype="text/plain")

    return app
