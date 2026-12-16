"""Flask Application Factory for Online Student Election.

Enforces:
- Strict Content Security Policy (self only, no third party scripts or styles)
- Cache-Control: no-store on voter and administrative pages
- Generic error handlers that never leak parameter values or traces
- HTTP security headers
"""

import logging
from flask import Flask, render_template, request, Response
from werkzeug.exceptions import HTTPException
from app.config import Config, load_config
from app.db import init_db_pools, close_db_pools
from app.security import CSRFManager
from app.voter.routes import voter_bp

logger = logging.getLogger(__name__)


def create_app(config: Config = None) -> Flask:
    if config is None:
        config = load_config()

    app = Flask(__name__, static_folder="static", template_folder="templates")
    app.config["SECRET_KEY"] = config.secret_key
    app.config["VOTING_CONFIG"] = config
    app.config.update(
        SESSION_COOKIE_NAME="v_meta",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SECURE=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_PATH="/",
    )

    # Initialize connection pools
    init_db_pools(config)

    # Initialize CSRF manager
    app.csrf_manager = CSRFManager(config.secret_key)

    # Register voter and admin blueprints
    app.register_blueprint(voter_bp)
    from app.admin.routes import admin_bp
    app.register_blueprint(admin_bp)

    @app.context_processor
    def election_time_context():
        return {
            "election_timezone": config.election_timezone,
            "demo_banner": config.demo_banner,
        }

    import atexit
    atexit.register(close_db_pools)

    @app.teardown_appcontext
    def teardown_pools(exception=None):
        pass

    @app.after_request
    def set_security_headers(response: Response) -> Response:
        # Strict CSP: self only, no external origins or inline scripts
        csp = (
            "default-src 'self'; "
            "script-src 'self'; "
            "style-src 'self'; "
            "img-src 'self'; "
            "form-action 'self'; "
            "frame-ancestors 'none'; "
            "base-uri 'none'; "
            "object-src 'none'"
        )
        response.headers["Content-Security-Policy"] = csp
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Permissions-Policy"] = "geolocation=(), camera=(), microphone=()"

        # Cache-Control: versioned font files (name carries a content hash) are cached for a year; only
        # a successful response gets this, so a missing font is never cached as immutable. Every other
        # static path keeps Flask's own headers and every application page stays no-store.
        if request.path.startswith("/static/fonts/") and response.status_code in (200, 304):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        elif not request.path.startswith("/static/") and request.path not in ("/favicon.ico", "/apple-touch-icon.png"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"

        return response

    @app.errorhandler(400)
    def bad_request_error(e):
        return render_template("base.html", page_error="Reload the page and try again."), 400

    @app.errorhandler(404)
    def not_found_error(e):
        return render_template("base.html", page_error="Page not found."), 404

    @app.errorhandler(HTTPException)
    def http_error(e):
        # HTTP errors such as 405 keep their own status code and the generic page; the page never
        # echoes request data. Allow is kept so a refused method still names the permitted ones.
        response = Response(
            render_template("base.html", page_error="That request failed."),
            status=e.code,
        )
        allow = dict(e.get_headers()).get("Allow")
        if allow:
            response.headers["Allow"] = allow
        return response

    @app.errorhandler(500)
    @app.errorhandler(Exception)
    def internal_error(e):
        # Unexpected exceptions: generic page only. Never leak exception or parameters in log or response.
        # T339: the log gets the exception type and the endpoint name and nothing else (Constitution IV):
        # not the message, form, query string, cookies, path parameters or traceback.
        logger.error("Unhandled %s at endpoint %s", type(e).__name__, request.endpoint)
        return render_template("base.html", page_error="Something went wrong. Contact the commission."), 500

    @app.route("/favicon.ico")
    def favicon():
        return app.send_static_file("favicon.ico")

    @app.route("/apple-touch-icon.png")
    def apple_touch_icon():
        return app.send_static_file("apple-touch-icon.png")

    @app.route("/health")
    def health():
        return "ok", 200

    return app
