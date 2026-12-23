"""Configuration settings for the PET HUB Flask application.

Separates shared base settings from development and production settings so
sensitive production options (like DEBUG=False and secure cookies) stay safe.
"""

import os
import secrets
import tempfile
from datetime import timedelta

# Absolute path to the project root folder (d:\Pet_Hub)
BASE_DIR = os.path.abspath(os.path.dirname(__file__))


def resolve_database_path():
    """Return the SQLite file path that works on this host.

    Order: DATABASE_PATH env var, then a writable temp file on Vercel, then
    the normal database/ folder for local machines.
    """
    env_path = os.environ.get("DATABASE_PATH")
    if env_path:
        return env_path

    # Vercel Functions have a read-only filesystem except for /tmp.
    if os.environ.get("VERCEL"):
        return os.path.join(tempfile.gettempdir(), "pet_hub.db")

    return os.path.join(BASE_DIR, "database", "pet_hub.db")


class Config:
    """Shared default settings inherited by all environments."""

    DATABASE_URL = os.environ.get("DATABASE_URL")
    VERCEL = bool(os.environ.get("VERCEL"))
    # SQLite database file: writable path for the current host
    DATABASE_PATH = resolve_database_path()
    # True when the database lives on a temporary disk (serverless hosting)
    DATABASE_IS_TEMPORARY = bool(VERCEL and not DATABASE_URL)
    MAX_CONTENT_LENGTH = 6 * 1024 * 1024
    BLOB_READ_WRITE_TOKEN = os.environ.get("BLOB_READ_WRITE_TOKEN")
    UPLOADS_ENABLED = bool(os.environ.get("BLOB_READ_WRITE_TOKEN")) or not bool(
        os.environ.get("VERCEL")
    )
    UPLOAD_ROOT = os.environ.get(
        "UPLOAD_ROOT", os.path.join(BASE_DIR, "instance", "uploads")
    )
    PET_UPLOAD_FOLDER = os.path.join(UPLOAD_ROOT, "pets")
    PRODUCT_UPLOAD_FOLDER = os.environ.get(
        "PRODUCT_UPLOAD_FOLDER",
        os.path.join(BASE_DIR, "static", "uploads", "products"),
    )

    # Safe session cookie settings
    SESSION_COOKIE_NAME = "pet_hub_session"
    SESSION_COOKIE_HTTPONLY = True  # Prevents JavaScript from reading the session cookie
    SESSION_COOKIE_SAMESITE = "Lax"  # Helps protect against CSRF
    PERMANENT_SESSION_LIFETIME = timedelta(days=7)

    # Email configuration (all optional - app works without SMTP)
    MAIL_SERVER = os.environ.get("MAIL_SERVER")
    MAIL_PORT = int(os.environ.get("MAIL_PORT", 587))
    MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "true").lower() == "true"
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD")
    MAIL_DEFAULT_SENDER = os.environ.get("MAIL_DEFAULT_SENDER", "noreply@pethub.local")
    MAIL_SUPPRESS_SEND = os.environ.get("MAIL_SUPPRESS_SEND", "false").lower() == "true"
    ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL")

    # Shared secret for the scheduled reminders endpoint (/tasks/reminders).
    CRON_SECRET = os.environ.get("CRON_SECRET", "")

    # Optional privacy-friendly analytics (Plausible site ID). Empty disables it.
    ANALYTICS_SITE_ID = os.environ.get("ANALYTICS_SITE_ID", "")

class DevelopmentConfig(Config):
    """Settings used during local development and testing."""

    DEBUG = True
    TESTING = False
    # Use a process-specific key only for local development without an env key.
    SECRET_KEY = os.environ.get("SECRET_KEY") or secrets.token_hex(32)
    SESSION_COOKIE_SECURE = False  # Allows cookies over http://localhost


class ProductionConfig(Config):
    """Settings used when deploying PET HUB to a live HTTPS server."""

    DEBUG = False
    TESTING = False
    # In production, SECRET_KEY must come from an environment variable
    SECRET_KEY = os.environ.get("SECRET_KEY")
    SESSION_COOKIE_SECURE = True  # Requires HTTPS for session cookies


# Helper mapping so app.py can select a configuration by name
config_by_name = {
    "development": DevelopmentConfig,
    "production": ProductionConfig,
}
