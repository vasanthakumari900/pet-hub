"""PostgreSQL integration checks.

These tests run only when TEST_DATABASE_URL points to a disposable test
database. They never run against production data.
"""
import os

import pytest

pytestmark = pytest.mark.skipif(
    not os.environ.get("TEST_DATABASE_URL"),
    reason="Set TEST_DATABASE_URL to a test PostgreSQL database to run these tests.",
)


def test_postgres_schema_and_basic_flow():
    os.environ.setdefault("FLASK_ENV", "production")
    from app import create_app  # imported here so the skip check runs first

    application = create_app(
        "production",
        {
            "TESTING": True,
            "SECRET_KEY": "postgres-test-key-not-production",
            "DATABASE_URL": os.environ["TEST_DATABASE_URL"],
            "DATABASE_PATH": None,
            "SESSION_COOKIE_SECURE": False,
            "UPLOADS_ENABLED": False,
        },
    )
    with application.app_context():
        from database.db import get_db
        db = get_db()
        assert db.execute("SELECT 1 AS ok").fetchone()["ok"] == 1
        # Additive columns and tables exist.
        tables = {
            row["table_name"] if "table_name" in row.keys() else row[0]
            for row in db.execute(
                "SELECT table_name FROM information_schema.tables WHERE table_schema = current_schema()"
            ).fetchall()
        }
        for table in ("business_settings", "product_images", "reminder_log", "email_log"):
            assert table in tables
        db.execute(
            "INSERT INTO reminder_log (reminder_type, ref_id, due_date, channel) "
            "VALUES ('postgres_test', 1, '2026-01-01', 'in_app')"
        )
        db.commit()
        db.execute("DELETE FROM reminder_log WHERE reminder_type = 'postgres_test'")
        db.commit()
    client = application.test_client()
    response = client.get("/")
    assert response.status_code == 200
