"""The web app: a health check, the pages, the summary as JSON, a CSV export, and the MCP
endpoint."""

import logging
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

from flask import (
    Flask,
    Response,
    abort,
    jsonify,
    render_template,
    request,
    send_from_directory,
)

from . import db, history, mcp, page
from .auth import Gate
from .cycle import cycle_bounds
from .settings import Settings
from .summary import summary, unnamed_keys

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
    # Only /mcp takes a body, and its messages are tiny.
    app.config["MAX_CONTENT_LENGTH"] = 64 * 1024

    @app.before_request
    def check_access():
        if request.endpoint == "healthz":
            return None
        # A Claude connector cannot pass an Access login, so /mcp has its own rule. Only
        # its one URL rule has this endpoint.
        if request.endpoint == mcp.ENDPOINT:
            return mcp.refusal(settings, gate)
        if not gate.allows(request.headers, request.remote_addr):
            abort(403)

    @app.after_request
    def add_security_headers(response: Response) -> Response:
        response.headers.update(SECURITY_HEADERS)
        return response

    def current_summary(period: str = "cycle") -> dict:
        with db.connect(settings.db_path) as conn:
            return summary(conn, settings, datetime.now(UTC), period)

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
        now = datetime.now(UTC)
        with db.connect(settings.db_path) as conn:
            data = summary(conn, settings, now)
            raw_ids = unnamed_keys(conn)
        return page.render(data, settings, now, raw_ids)

    @app.get("/history")
    def history_page():
        with db.connect(settings.db_path) as conn:
            found = history.cycles(conn, settings, datetime.now(UTC))
            raw_ids = unnamed_keys(conn)
        return render_template("history.html", **history.page(found, settings, raw_ids))

    @app.get("/api/export.csv")
    def export():
        given = request.args.getlist("cycle")
        if not given:
            start, end = cycle_bounds(datetime.now(UTC), settings.cycle_day, settings.tz)
        else:
            try:
                [text] = given
                start, end = history.cycle_of(text, settings)
            except ValueError:
                abort(400, "cycle must be one date, written YYYY-MM-DD")
        with db.connect(settings.db_path) as conn:
            body = history.export_csv(conn, settings, start, end)
        response = Response(body, mimetype="text/csv")
        filename = f"tally-{start.astimezone(settings.tz).date().isoformat()}.csv"
        response.headers["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response

    @app.get("/static/app.css")
    def stylesheet():
        return send_from_directory(Path(__file__).parent / "static", "app.css")

    mcp.register(app, settings, current_summary)

    return app
