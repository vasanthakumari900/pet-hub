"""Main entry point for the PET HUB Flask web application."""

import logging
import os
import secrets
import sys
from flask import Flask, g, render_template, request
from config import config_by_name
from database import db
from routes import register_routes


def create_app(config_name=None, test_config=None):
    """Create and configure the Flask application instance.

    Args:
        config_name: 'development' or 'production'. Defaults to FLASK_ENV,
            otherwise production for imported WSGI apps and development when run
            directly as a local script.
    """
    if config_name is None:
        config_name = os.environ.get("FLASK_ENV")
        if config_name is None:
            config_name = (
                "production"
                if os.environ.get("VERCEL") or __name__ != "__main__"
                else "development"
            )
        config_name = config_name.lower()

    if config_name not in config_by_name:
        raise ValueError(f"Unknown configuration: {config_name}")

    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config.from_object(config_by_name[config_name])
    if test_config:
        app.config.update(test_config)

    # Guard against running production without a real SECRET_KEY
    if config_name == "production" and not app.config.get("SECRET_KEY"):
        raise RuntimeError(
            "SECRET_KEY environment variable must be set in production mode."
        )
    if app.config.get("VERCEL") and not app.config.get("DATABASE_URL"):
        raise RuntimeError(
            "DATABASE_URL must point to a persistent PostgreSQL database on Vercel."
        )

    # Configure logging
    log_level = logging.DEBUG if config_name == "development" else logging.INFO
    logging.basicConfig(
        level=log_level,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        handlers=[
            logging.StreamHandler(sys.stdout),
        ],
    )
    app.logger.setLevel(log_level)

    # Initialize the configured database foundation and request teardown
    db.init_app(app)

    # Register route blueprints
    register_routes(app)

    # Per-request nonce for the few inline scripts that need template data.
    @app.before_request
    def set_csp_nonce():
        g.csp_nonce = secrets.token_urlsafe(16)

    # Security headers middleware
    @app.after_request
    def add_security_headers(response):
        """Add security headers to all responses."""
        # Prevent clickjacking
        response.headers["X-Frame-Options"] = "DENY"
        # Prevent MIME type sniffing
        response.headers["X-Content-Type-Options"] = "nosniff"
        # Enable XSS protection (legacy but still useful)
        response.headers["X-XSS-Protection"] = "1; mode=block"
        # Referrer policy
        response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
        # Permissions policy
        response.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"

        # HSTS only in production with HTTPS
        if config_name == "production":
            response.headers["Strict-Transport-Security"] = "max-age=31536000; includeSubDomains"

        # Content Security Policy. Inline scripts must carry the request nonce.
        nonce = getattr(g, "csp_nonce", "")
        script_src = "script-src 'self'"
        if nonce:
            script_src += f" 'nonce-{nonce}'"
        if app.config.get("ANALYTICS_SITE_ID"):
            script_src += " https://plausible.io"
        csp = (
            "default-src 'self'; "
            f"{script_src}; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src 'self' https://fonts.gstatic.com; "
            "img-src 'self' data: https:; "
            "connect-src 'self'; "
            "frame-ancestors 'none'; "
            "form-action 'self'; "
            "base-uri 'self';"
        )
        response.headers["Content-Security-Policy"] = csp

        # Long cache for static assets (images, CSS, JS, vendored libraries).
        if request.path.startswith("/static/") and response.status_code == 200:
            response.headers.setdefault("Cache-Control", "public, max-age=604800")

        return response

    @app.errorhandler(403)
    def forbidden(error):
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(error):
        return render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def server_error(error):
        app.logger.exception("Unhandled server error")
        return render_template("errors/500.html"), 500

    @app.errorhandler(503)
    def service_unavailable(error):
        return render_template("errors/503.html"), 503

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
        host="127.0.0.1",
        port=5000,
        debug=app.config.get("DEBUG", False),
    )
