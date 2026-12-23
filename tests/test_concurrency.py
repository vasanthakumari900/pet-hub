"""Concurrency checks for stock and booking integrity."""
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor

import pytest

_import_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("DATABASE_PATH", os.path.join(_import_dir.name, "import_c.db"))
os.environ.pop("DATABASE_URL", None)
os.environ.pop("VERCEL", None)
os.environ["FLASK_ENV"] = "development"

from app import create_app  # noqa: E402


@pytest.fixture
def app(tmp_path):
    application = create_app(
        "development",
        {
            "TESTING": True,
            "SECRET_KEY": "test-key-not-for-production",
            "DATABASE_PATH": str(tmp_path / "test.db"),
            "DATABASE_URL": None,
            "UPLOAD_ROOT": str(tmp_path / "uploads"),
            "PET_UPLOAD_FOLDER": str(tmp_path / "uploads" / "pets"),
            "PRODUCT_UPLOAD_FOLDER": str(tmp_path / "uploads" / "products"),
            "UPLOADS_ENABLED": True,
            "SESSION_COOKIE_SECURE": False,
        },
    )
    yield application


def _register_client(app, email):
    client = app.test_client()
    with client.session_transaction() as session:
        session["csrf_token"] = "csrf-" + email
    response = client.post(
        "/register",
        data={
            "csrf_token": "csrf-" + email, "full_name": "Race Tester",
            "email": email, "phone": "9876543210",
            "password": "SecurePass123!", "confirm_password": "SecurePass123!",
        },
    )
    assert response.status_code == 302
    return client


def _post(client, email, url, data):
    payload = dict(data, csrf_token="csrf-" + email)
    return client.post(url, data=payload)


def test_parallel_checkout_cannot_oversell_stock(app):
    from database.db import get_db
    clients = []
    with app.app_context():
        db = get_db()
        row = db.execute("SELECT * FROM products WHERE stock >= 1 ORDER BY id LIMIT 1").fetchone()
        product_id, original_stock = row["id"], row["stock"]
        # Make the test deterministic: exactly one unit is available and two
        # customers already hold one unit each in their carts.
        db.execute("UPDATE products SET stock = 2 WHERE id = ?", (product_id,))
        db.commit()
    emails = ["race-one@example.test", "race-two@example.test"]
    for email in emails:
        client = _register_client(app, email)
        _post(client, email, "/cart/add", {"product_id": str(product_id), "quantity": "1"})
        clients.append((email, client))
    with app.app_context():
        db = get_db()
        db.execute("UPDATE products SET stock = 1 WHERE id = ?", (product_id,))
        db.commit()
    start = __import__("threading").Barrier(2)

    def checkout(entry):
        email, client = entry
        start.wait(timeout=10)
        try:
            response = _post(client, email, "/checkout", {"delivery_address": "24 Green Paws Avenue, Test City"})
            return response.status_code
        except Exception as exc:  # database lock errors are possible in SQLite
            return str(exc)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(checkout, clients))
    with app.app_context():
        db = get_db()
        stock = db.execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()[0]
        orders = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        assert stock >= 0, results
        assert orders <= 1, results
        assert stock == 1 - orders
        # Restore stock for isolation from other tests.
        db.execute("UPDATE products SET stock = ? WHERE id = ?", (original_stock, product_id))
        db.commit()


def test_parallel_same_slot_booking_creates_at_most_one_active_booking(app):
    """The unique index must block duplicate active doctor slots."""
    import threading
    from datetime import date, timedelta
    from database.db import get_db

    day = (date.today() + timedelta(days=20)).isoformat()
    with app.app_context():
        db = get_db()
        doctor_id = db.execute(
            "INSERT INTO doctors (full_name, email, phone, specialty) VALUES ('Race Doctor', 'race.doctor@example.test', '9999999999', 'General')"
        ).lastrowid
        db.execute(
            "INSERT INTO doctor_availability (doctor_id, weekday, opens_at, closes_at, slot_minutes) "
            "VALUES (?, ?, '09:00', '10:00', 60)",
            (doctor_id, (date.fromisoformat(day).weekday())),
        )
        user_ids = []
        for index in range(2):
            user_ids.append(db.execute(
                "INSERT INTO users (full_name, email, phone, password_hash) VALUES (?, ?, '9876543210', 'x')",
                (f"slot{index}@example.test", f"slot{index}@example.test"),
            ).lastrowid)
        db.commit()
    barrier = threading.Barrier(2)
    results = []

    def book(user_id):
        barrier.wait(timeout=10)
        try:
            with app.app_context():
                db = get_db()
                db.execute(
                    "INSERT INTO appointments (user_id, doctor_id, service_type, appointment_date, appointment_time, status) "
                    "VALUES (?, ?, 'Wellness exam', ?, '09:00', 'Confirmed')",
                    (user_id, doctor_id, day),
                )
                db.commit()
                return "booked"
        except Exception:
            return "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(book, user_ids))
    with app.app_context():
        count = get_db().execute(
            "SELECT COUNT(*) FROM appointments WHERE doctor_id = ? AND appointment_date = ? AND appointment_time = '09:00'",
            (doctor_id, day),
        ).fetchone()[0]
    assert count == 1 and results.count("booked") <= 1
