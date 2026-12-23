import base64
import io
import os
import sqlite3
import tempfile
from datetime import date, timedelta

import pytest
from werkzeug.security import check_password_hash, generate_password_hash


# Importing app creates the module-level WSGI app; keep even that initialization
# away from the developer's configured SQLite database during test collection.
_import_db_dir = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = os.path.join(_import_db_dir.name, "import.db")
os.environ.pop("DATABASE_URL", None)
os.environ.pop("VERCEL", None)
os.environ["FLASK_ENV"] = "development"
from app import create_app  # noqa: E402


@pytest.fixture
def app(tmp_path):
    database_path = tmp_path / "test.db"
    application = create_app(
        "development",
        {
            "TESTING": True,
            "SECRET_KEY": "test-key-not-for-production",
            "DATABASE_PATH": str(database_path),
            "DATABASE_URL": None,
            "UPLOAD_ROOT": str(tmp_path / "uploads"),
            "PET_UPLOAD_FOLDER": str(tmp_path / "uploads" / "pets"),
            "PRODUCT_UPLOAD_FOLDER": str(tmp_path / "uploads" / "products"),
            "UPLOADS_ENABLED": True,
            "SESSION_COOKIE_SECURE": False,
        },
    )
    with application.app_context():
        from database.db import get_db

        db = get_db()
        doctor = db.execute(
            """
            INSERT INTO doctors (full_name, email, phone, specialty)
            VALUES ('Dr Test', 'doctor@example.test', '9876543210', 'General care')
            """
        )
        doctor_id = doctor.lastrowid
        db.executemany(
            """
            INSERT INTO doctor_availability
                (doctor_id, weekday, opens_at, closes_at, slot_minutes)
            VALUES (?, ?, '09:00', '17:00', 30)
            """,
            [(doctor_id, weekday) for weekday in range(7)],
        )
        db.execute(
            """
            INSERT INTO boarding_facilities
                (name, accommodation_type, daily_rate, capacity)
            VALUES ('Test suite', 'Standard suite', 1200, 4)
            """
        )
        db.commit()
    yield application


@pytest.fixture
def client(app):
    return app.test_client()


def set_csrf(client):
    with client.session_transaction() as session:
        session["csrf_token"] = "test-csrf-token"
    return "test-csrf-token"


def register(client, email="pet.parent@example.test", password="SecurePass123!"):
    token = set_csrf(client)
    return client.post(
        "/register",
        data={
            "csrf_token": token,
            "full_name": "Pet Parent",
            "email": email,
            "phone": "9876543210",
            "password": password,
            "confirm_password": password,
        },
    )


def authenticated_client(app, email="pet.parent@example.test"):
    client = app.test_client()
    register(client, email=email)
    return client


def create_admin(app, email="admin@example.test", password="test-admin-password"):
    with app.app_context():
        from database.db import get_db

        cursor = get_db().execute(
            "INSERT INTO admins (email, full_name, password_hash) VALUES (?, ?, ?)",
            (email, "Test Administrator", generate_password_hash(password)),
        )
        get_db().commit()
        return cursor.lastrowid


def authenticated_admin(app, admin_id=None):
    if admin_id is None:
        admin_id = create_admin(app)
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin_id"] = admin_id
        session["csrf_token"] = "test-admin-csrf-token"
    return client


def admin_post(client, url, data):
    data["csrf_token"] = "test-admin-csrf-token"
    return client.post(url, data=data)


def test_app_initializes_routes_templates_and_static_files(client):
    paths = [
        "/", "/about", "/pet-information", "/pet-care-tips", "/clinic",
        "/grooming", "/boarding", "/shop", "/contact", "/login", "/register",
    ]
    for path in paths:
        assert client.get(path).status_code == 200
    assert client.get("/static/css/style.css").status_code == 200
    assert client.get("/static/css/admin.css").status_code == 200
    assert client.get("/static/js/main.js").status_code == 200
    assert client.get("/static/js/booking.js").status_code == 200
    assert client.get("/products/1").status_code == 200
    assert client.get("/products/999999").status_code == 404


def test_breed_and_care_editorial_pages_and_images(client):
    from database.content import BREEDS, CARE_ARTICLES

    assert client.get("/pet-information/labrador-retriever").status_code == 200
    assert client.get("/pet-information/not-a-breed").status_code == 404
    assert client.get("/pet-care-tips/dog-care-basics").status_code == 200
    assert client.get("/pet-care-tips/not-an-article").status_code == 404
    assert client.get("/pet-information?page=invalid").status_code == 200
    assert client.get("/pet-care-tips?category=seasonal-care").status_code == 200

    for image in {breed["image"] for breed in BREEDS} | {
        article["image"] for article in CARE_ARTICLES
    }:
        response = client.get("/static/" + image)
        assert response.status_code == 200, image
        assert response.mimetype in {"image/jpeg", "image/webp"}


def test_production_requires_secret_and_unknown_config_rejected(monkeypatch):
    with pytest.raises(RuntimeError):
        create_app("production", {"SECRET_KEY": None})
    with pytest.raises(ValueError):
        create_app("prodution")
    monkeypatch.setenv("VERCEL", "1")
    monkeypatch.delenv("FLASK_ENV", raising=False)
    with pytest.raises(RuntimeError):
        create_app(None, {"SECRET_KEY": None})
    monkeypatch.delenv("VERCEL")
    with pytest.raises(RuntimeError):
        create_app(None, {"SECRET_KEY": None})


def test_vercel_requires_a_persistent_database_url():
    with pytest.raises(RuntimeError, match="DATABASE_URL"):
        create_app(
            "production",
            {"SECRET_KEY": "test-key", "VERCEL": True, "DATABASE_URL": None},
        )


def test_postgres_sql_compatibility_helpers():
    from database.db import (
        HybridRow,
        PostgresConnection,
        _POSTGRES_TRANSACTION_LOCK,
        _postgres_placeholders,
        _postgres_schema,
    )

    assert _postgres_placeholders(
        "SELECT ? AS value, '?' AS literal, \"?\" AS identifier -- ?\n"
        "WHERE id = ? AND name LIKE ? /* ? */"
    ) == (
        "SELECT %s AS value, '?' AS literal, \"?\" AS identifier -- ?\n"
        "WHERE id = %s AND name ILIKE %s /* ? */"
    )
    schema = _postgres_schema(
        "id INTEGER PRIMARY KEY AUTOINCREMENT, amount REAL, created_at TEXT "
        "DEFAULT CURRENT_TIMESTAMP"
    )
    assert "GENERATED BY DEFAULT AS IDENTITY" in schema
    assert "amount DOUBLE PRECISION" in schema
    assert "DEFAULT (CURRENT_TIMESTAMP::text)" in schema
    assert "AUTOINCREMENT" not in schema

    row = HybridRow(("id", "name"), (3, "Milo"))
    assert row["id"] == row[0] == 3
    assert row[1] == "Milo"

    class FakeConnection:
        def __init__(self):
            self.calls = []

        def execute(self, statement, parameters=()):
            self.calls.append((statement, parameters))

    raw_connection = FakeConnection()
    db = PostgresConnection(raw_connection)
    db.execute("SELECT * FROM users WHERE email = ?", ("parent@example.test",))
    db.execute("BEGIN IMMEDIATE")
    assert raw_connection.calls == [
        ("SELECT * FROM users WHERE email = %s", ("parent@example.test",)),
        (
            "SELECT pg_advisory_xact_lock(%s)",
            (_POSTGRES_TRANSACTION_LOCK,),
        ),
    ]


def test_auth_registration_duplicate_validation_hash_login_logout(client, app):
    response = register(client)
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db

        user = get_db().execute(
            "SELECT * FROM users WHERE email = ?", ("pet.parent@example.test",)
        ).fetchone()
        assert user["password_hash"] != "SecurePass123!"
        assert check_password_hash(user["password_hash"], "SecurePass123!")

    duplicate = app.test_client()
    assert register(duplicate).status_code == 200
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT COUNT(*) FROM users WHERE email = ?",
            ("pet.parent@example.test",),
        ).fetchone()[0] == 1

    invalid = app.test_client()
    token = set_csrf(invalid)
    invalid.post(
        "/register",
        data={
            "csrf_token": token,
            "full_name": "A",
            "email": "not-an-email",
            "phone": "1",
            "password": "short",
            "confirm_password": "different",
        },
    )
    with app.app_context():
        from database.db import get_db

        assert get_db().execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1

    logout_token = set_csrf(client)
    logout = client.post("/logout", data={"csrf_token": logout_token})
    assert logout.status_code == 302
    with client.session_transaction() as session:
        assert "user_id" not in session

    login_client = app.test_client()
    token = set_csrf(login_client)
    wrong = login_client.post(
        "/login",
        data={"csrf_token": token, "email": "pet.parent@example.test", "password": "wrong"},
    )
    assert wrong.status_code == 200
    token = set_csrf(login_client)
    right = login_client.post(
        "/login",
        data={
            "csrf_token": token,
            "email": "pet.parent@example.test",
            "password": "SecurePass123!",
        },
    )
    assert right.status_code == 302
    assert login_client.get("/dashboard").status_code == 200


def test_auth_protected_routes_and_safe_login_redirect(app):
    client = app.test_client()
    for path in [
        "/dashboard", "/profile", "/pets", "/clinic-appointments",
        "/grooming-bookings", "/boarding-reservations", "/cart", "/orders",
    ]:
        assert client.get(path).status_code == 302

    client = authenticated_client(app)
    for path in [
        "/dashboard", "/profile", "/pets", "/clinic-appointments",
        "/grooming-bookings", "/boarding-reservations", "/cart", "/orders",
    ]:
        assert client.get(path).status_code == 200
    token = set_csrf(client)
    client.post("/logout", data={"csrf_token": token})
    token = set_csrf(client)
    response = client.post(
        "/login?next=//attacker.example",
        data={
            "csrf_token": token,
            "email": "pet.parent@example.test",
            "password": "SecurePass123!",
        },
    )
    assert response.headers["Location"].startswith("/dashboard")


def test_pet_create_validation_and_customer_isolation(app):
    owner = authenticated_client(app, "owner@example.test")
    other = authenticated_client(app, "other@example.test")
    token = set_csrf(owner)
    owner.post(
        "/pets",
        data={
            "csrf_token": token,
            "name": "Milo",
            "species": "Dog",
            "breed": "Mixed",
            "age_years": "3",
            "weight_kg": "12.5",
        },
    )
    token = set_csrf(owner)
    owner.post(
        "/pets",
        data={"csrf_token": token, "name": "Luna", "species": "Cat"},
    )
    with owner.application.app_context():
        from database.db import get_db

        pets = get_db().execute(
            "SELECT id, name FROM pets WHERE user_id = "
            "(SELECT id FROM users WHERE email = ?) ORDER BY name",
            ("owner@example.test",),
        ).fetchall()
    assert [pet["name"] for pet in pets] == ["Luna", "Milo"]
    assert b"Milo" in owner.get("/pets").data
    assert b"Milo" not in other.get("/pets").data

    token = set_csrf(owner)
    owner.post(
        "/pets",
        data={
            "csrf_token": token, "action": "edit", "pet_id": str(pets[0]["id"]),
            "name": "Luna Updated", "species": "Cat", "breed": "Tabby",
            "age_years": "4", "weight_kg": "5.2",
        },
    )
    assert b"Luna Updated" in owner.get("/pets").data

    token = set_csrf(owner)
    invalid = owner.post(
        "/pets",
        data={
            "csrf_token": token, "name": "Bad", "species": "Dragon",
            "age_years": "abc", "weight_kg": "-1",
        },
    )
    assert invalid.status_code == 200
    with owner.application.app_context():
        from database.db import get_db

        assert get_db().execute("SELECT COUNT(*) FROM pets").fetchone()[0] == 2

    token = set_csrf(owner)
    owner.post(
        "/pets",
        data={"csrf_token": token, "action": "delete", "pet_id": str(pets[0]["id"])},
    )
    with owner.application.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT COUNT(*) FROM pets WHERE id = ?", (pets[0]["id"],)
        ).fetchone()[0] == 0

    token = set_csrf(other)
    other.post(
        "/clinic-appointments",
        data={
            "csrf_token": token,
            "pet_id": str(pets[0]["id"]),
            "service_type": "Wellness exam",
            "appointment_date": (date.today() + timedelta(days=1)).isoformat(),
            "appointment_time": "10:00",
        },
    )
    with owner.application.app_context():
        from database.db import get_db

        assert get_db().execute("SELECT COUNT(*) FROM appointments").fetchone()[0] == 0


def test_pet_profile_fields_image_validation_and_private_photo_access(app):
    owner = authenticated_client(app, "photo-owner@example.test")
    other = authenticated_client(app, "photo-other@example.test")
    token = set_csrf(owner)
    png = base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/r9sAAAAASUVORK5CYII="
    )
    response = owner.post(
        "/pets",
        data={
            "csrf_token": token,
            "name": "Milo",
            "species": "Dog",
            "gender": "Male",
            "date_of_birth": (date.today() - timedelta(days=365)).isoformat(),
            "color": "Golden",
            "vaccination_info": "Core vaccinations recorded",
            "medical_notes": "Prefers quiet handling",
            "profile_image": (io.BytesIO(png), "milo.png"),
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200

    with app.app_context():
        from database.db import get_db

        pet = get_db().execute(
            "SELECT * FROM pets WHERE name = 'Milo'"
        ).fetchone()
        assert pet["gender"] == "Male"
        assert pet["color"] == "Golden"
        assert pet["vaccination_info"] == "Core vaccinations recorded"
        assert pet["medical_notes"] == "Prefers quiet handling"
        pet_id = pet["id"]
        photo_filename = pet["profile_image"]

    photo = owner.get(f"/pets/{pet_id}/photo")
    assert photo.status_code == 200
    assert photo.mimetype == "image/png"
    assert photo.headers["Cache-Control"] == "private, no-store"
    assert other.get(f"/pets/{pet_id}/photo").status_code == 404
    assert app.test_client().get(f"/pets/{pet_id}/photo").status_code == 302

    token = set_csrf(owner)
    owner.post(
        "/pets",
        data={
            "csrf_token": token,
            "action": "edit",
            "pet_id": str(pet_id),
            "name": "Milo",
            "species": "Dog",
            "profile_image": (io.BytesIO(b"<html>not an image</html>"), "bad.jpg"),
        },
        content_type="multipart/form-data",
    )
    with app.app_context():
        from database.db import get_db

        updated = get_db().execute(
            "SELECT name, profile_image FROM pets WHERE id = ?", (pet_id,)
        ).fetchone()
        assert updated["name"] == "Milo"
        assert updated["profile_image"] == photo_filename


def test_booking_date_validation_and_valid_customer_booking(app):
    client = authenticated_client(app)
    with app.app_context():
        from database.db import get_db

        db = get_db()
        doctor_id = db.execute(
            "SELECT id FROM doctors WHERE email = 'doctor@example.test'"
        ).fetchone()["id"]
        service_id = db.execute(
            "SELECT id FROM clinic_services WHERE name = 'Wellness exam'"
        ).fetchone()["id"]
        grooming_id = db.execute(
            "SELECT id FROM grooming_services WHERE name = 'Essential bath'"
        ).fetchone()["id"]
        facility_id = db.execute(
            "SELECT id FROM boarding_facilities WHERE name = 'Test suite'"
        ).fetchone()["id"]
    token = set_csrf(client)
    client.post(
        "/clinic-appointments",
        data={
            "csrf_token": token, "clinic_service_id": str(service_id),
            "doctor_id": str(doctor_id),
            "appointment_date": "not-a-date", "appointment_time": "10:00",
        },
    )
    token = set_csrf(client)
    client.post(
        "/clinic-appointments",
        data={
            "csrf_token": token, "clinic_service_id": str(service_id),
            "doctor_id": str(doctor_id),
            "appointment_date": (date.today() + timedelta(days=1)).isoformat(),
            "appointment_time": "10:00",
        },
    )
    token = set_csrf(client)
    client.post(
        "/clinic-appointments",
        data={
            "csrf_token": token, "clinic_service_id": str(service_id),
            "doctor_id": str(doctor_id),
            "appointment_date": (date.today() + timedelta(days=1)).isoformat(),
            "appointment_time": "10:00",
        },
    )
    token = set_csrf(client)
    client.post(
        "/boarding-reservations",
        data={
            "csrf_token": token, "room_type": "Standard suite",
            "facility_id": str(facility_id),
            "check_in": (date.today() + timedelta(days=2)).isoformat(),
            "check_out": (date.today() + timedelta(days=1)).isoformat(),
        },
    )
    token = set_csrf(client)
    client.post(
        "/grooming-bookings",
        data={
            "csrf_token": token,
            "grooming_service_id": str(grooming_id),
            "booking_date": (date.today() + timedelta(days=1)).isoformat(),
            "booking_time": "11:30",
        },
    )
    token = set_csrf(client)
    client.post(
        "/boarding-reservations",
        data={
            "csrf_token": token,
            "facility_id": str(facility_id),
            "check_in": (date.today() + timedelta(days=3)).isoformat(),
            "check_out": (date.today() + timedelta(days=5)).isoformat(),
        },
    )
    with app.app_context():
        from database.db import get_db

        assert get_db().execute("SELECT COUNT(*) FROM appointments").fetchone()[0] == 1
        assert get_db().execute(
            "SELECT COUNT(*) FROM boarding_reservations"
        ).fetchone()[0] == 1
        grooming_id = get_db().execute(
            "SELECT id FROM grooming_bookings"
        ).fetchone()["id"]
        boarding_id = get_db().execute(
            "SELECT id FROM boarding_reservations"
        ).fetchone()["id"]

    assert client.get("/clinic-appointments").status_code == 200
    assert client.get("/grooming-bookings").status_code == 200
    assert client.get("/boarding-reservations").status_code == 200
    with app.app_context():
        from database.db import get_db

        appointment_id = get_db().execute(
            "SELECT id FROM appointments"
        ).fetchone()["id"]
    other_customer = authenticated_client(app, "another@example.test")
    token = set_csrf(other_customer)
    other_customer.post(
        f"/bookings/appointment/{appointment_id}/cancel",
        data={"csrf_token": token},
    )
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT status FROM appointments WHERE id = ?", (appointment_id,)
        ).fetchone()["status"] == "Pending"
    token = set_csrf(client)
    client.post(
        f"/bookings/appointment/{appointment_id}/cancel",
        data={"csrf_token": token},
    )
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT status FROM appointments WHERE id = ?", (appointment_id,)
        ).fetchone()["status"] == "Cancelled"
    for kind, booking_id in [("grooming", grooming_id), ("boarding", boarding_id)]:
        token = set_csrf(client)
        client.post(
            f"/bookings/{kind}/{booking_id}/cancel",
            data={"csrf_token": token},
        )
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT status FROM grooming_bookings WHERE id = ?", (grooming_id,)
        ).fetchone()["status"] == "Cancelled"
        assert get_db().execute(
            "SELECT status FROM boarding_reservations WHERE id = ?", (boarding_id,)
        ).fetchone()["status"] == "Cancelled"


def test_cart_checkout_inventory_and_order_history(app):
    client = authenticated_client(app)
    token = set_csrf(client)
    with app.app_context():
        from database.db import get_db

        product = get_db().execute(
            "SELECT * FROM products ORDER BY id LIMIT 1"
        ).fetchone()
        original_stock = product["stock"]
        product_id = product["id"]
        price = product["price"]
    client.post(
        "/cart/add", data={"csrf_token": token, "product_id": str(product_id)}
    )
    token = set_csrf(client)
    client.post(
        "/cart/update",
        data={"csrf_token": token, "product_id": str(product_id), "action": "increase"},
    )
    assert b"1798" in client.get("/cart").data

    token = set_csrf(client)
    response = client.post(
        "/checkout",
        data={
            "csrf_token": token,
            "delivery_address": "24 Green Paws Avenue, Test City",
        },
    )
    assert response.status_code == 302
    assert client.get("/orders").status_code == 200
    with app.app_context():
        from database.db import get_db

        db = get_db()
        assert db.execute(
            "SELECT stock FROM products WHERE id = ?", (product_id,)
        ).fetchone()[0] == original_stock - 2
        order = db.execute("SELECT * FROM orders").fetchone()
        assert order["total"] == pytest.approx(price * 2)

    token = set_csrf(client)
    client.post(
        "/cart/add", data={"csrf_token": token, "product_id": str(product_id)}
    )
    with app.app_context():
        from database.db import get_db

        get_db().execute("UPDATE products SET stock = 0 WHERE id = ?", (product_id,))
        get_db().commit()
    token = set_csrf(client)
    failed_checkout = client.post(
        "/checkout",
        data={
            "csrf_token": token,
            "delivery_address": "24 Green Paws Avenue, Test City",
        },
    )
    assert failed_checkout.status_code == 302
    with app.app_context():
        from database.db import get_db

        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM orders").fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM cart_items WHERE user_id = "
            "(SELECT id FROM users WHERE email = ?)",
            ("pet.parent@example.test",),
        ).fetchone()[0] == 1
    token = set_csrf(client)
    client.post(
        "/cart/update",
        data={
            "csrf_token": token,
            "product_id": str(product_id),
            "action": "remove",
        },
    )
    assert b"Your cart is empty" in client.get("/cart").data


def test_database_constraints_persistence_and_foreign_keys(app):
    db_path = app.config["DATABASE_PATH"]
    with app.app_context():
        from database.db import get_db

        assert get_db().execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with sqlite3.connect(db_path) as connection:
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }
        assert {
            "users", "pets", "appointments", "grooming_bookings",
            "boarding_reservations", "products", "cart_items", "orders",
            "order_items", "contact_messages",
        } <= tables
        assert connection.execute("SELECT COUNT(*) FROM products").fetchone()[0] >= 1
        connection.execute("UPDATE products SET stock = 9 WHERE id = 1")
        connection.commit()
        with pytest.raises(sqlite3.IntegrityError):
            connection.execute(
                "INSERT INTO users (full_name, email, phone, password_hash) "
                "VALUES ('A', 'duplicate@example.test', '1234567', 'hash')"
            )
            connection.execute(
                "INSERT INTO users (full_name, email, phone, password_hash) "
                "VALUES ('B', 'duplicate@example.test', '1234567', 'hash')"
            )
    app_again = create_app(
        "development",
        {
            "TESTING": True,
            "SECRET_KEY": "test-key-not-for-production",
            "DATABASE_PATH": db_path,
        },
    )
    with app_again.app_context():
        from database.db import get_db

        assert get_db().execute("SELECT COUNT(*) FROM products").fetchone()[0] >= 1
        assert get_db().execute(
            "SELECT stock FROM products WHERE id = 1"
        ).fetchone()[0] == 9


def test_legacy_database_migration_is_additive_and_idempotent(tmp_path):
    database_path = tmp_path / "legacy.db"
    with sqlite3.connect(database_path) as db:
        db.executescript(
            """
            CREATE TABLE users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                full_name TEXT NOT NULL, email TEXT NOT NULL UNIQUE,
                phone TEXT NOT NULL, password_hash TEXT NOT NULL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL, category TEXT NOT NULL, description TEXT,
                price REAL NOT NULL, image_url TEXT, stock INTEGER NOT NULL DEFAULT 0,
                is_featured INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE boarding_reservations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL, pet_id INTEGER, room_type TEXT NOT NULL,
                check_in TEXT NOT NULL, check_out TEXT NOT NULL, special_notes TEXT,
                status TEXT NOT NULL DEFAULT 'Pending',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO users (full_name, email, phone, password_hash)
            VALUES ('Legacy Customer', 'legacy@example.test', '1234567890', 'hash');
            INSERT INTO products (name, category, price, stock)
            VALUES ('Legacy food', 'Food', 99, 7);
            INSERT INTO boarding_reservations
                (user_id, room_type, check_in, check_out)
            VALUES (1, 'Standard', '2030-01-01', '2030-01-02');
            """
        )

    from database.db import init_db

    init_db(str(database_path))
    init_db(str(database_path))
    with sqlite3.connect(database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1
        product = db.execute(
            "SELECT name, stock, category_id FROM products WHERE id = 1"
        ).fetchone()
        assert product[0:2] == ("Legacy food", 7)
        assert product[2] is not None
        assert db.execute(
            "SELECT COUNT(*) FROM boarding_reservations"
        ).fetchone()[0] == 1
        assert db.execute("SELECT type FROM sqlite_master WHERE name = 'boarding_bookings'").fetchone()[0] == "view"
        assert db.execute("SELECT COUNT(*) FROM boarding_bookings").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []


def test_admin_authentication_role_separation_and_management_pages(app):
    customer = authenticated_client(app)
    assert customer.get("/admin/").status_code == 302
    with customer.session_transaction() as session:
        assert "admin_id" not in session

    admin_id = create_admin(app)
    admin = app.test_client()
    token = set_csrf(admin)
    response = admin.post(
        "/admin/login",
        data={
            "csrf_token": token,
            "email": "admin@example.test",
            "password": "test-admin-password",
        },
    )
    assert response.status_code == 302
    with admin.session_transaction() as session:
        assert session.get("admin_id") == admin_id
        assert "user_id" not in session

    paths = [
        "/admin/", "/admin/customers", "/admin/customers/1", "/admin/doctors",
        "/admin/clinic-services", "/admin/appointments",
        "/admin/grooming-services", "/admin/grooming-bookings",
        "/admin/boarding-facilities", "/admin/boarding-bookings",
        "/admin/categories", "/admin/products", "/admin/orders",
    ]
    for path in paths:
        assert admin.get(path).status_code == 200, path

    token = set_csrf(admin)
    assert admin.post("/admin/logout", data={"csrf_token": token}).status_code == 302
    with admin.session_transaction() as session:
        assert "admin_id" not in session
        assert "csrf_token" not in session

    inactive_admin = authenticated_admin(app, admin_id)
    with app.app_context():
        from database.db import get_db

        get_db().execute("UPDATE admins SET is_active = 0 WHERE id = ?", (admin_id,))
        get_db().commit()
    response = inactive_admin.get("/admin/")
    assert response.status_code == 302
    assert "/admin/login" in response.headers["Location"]


def test_admin_login_rejects_customer_and_throttles_failures(app):
    customer = authenticated_client(app)
    token = set_csrf(customer)
    response = customer.post(
        "/admin/login",
        data={
            "csrf_token": token,
            "email": "pet.parent@example.test",
            "password": "secure-pass-123",
        },
    )
    assert response.status_code == 200
    with customer.session_transaction() as session:
        assert "admin_id" not in session

    create_admin(app)
    client = app.test_client()
    for attempt in range(5):
        token = set_csrf(client)
        response = client.post(
            "/admin/login",
            data={
                "csrf_token": token,
                "email": "admin@example.test",
                "password": "incorrect",
            },
        )
        assert response.status_code == 200
    token = set_csrf(client)
    response = client.post(
        "/admin/login",
        data={
            "csrf_token": token,
            "email": "admin@example.test",
            "password": "test-admin-password",
        },
    )
    assert response.status_code == 429


def test_admin_provisioning_cli_creates_hashed_separate_account(app):
    runner = app.test_cli_runner()
    result = runner.invoke(
        args=["provision-admin"],
        input="provisioned@example.test\nProvisioned Admin\nStrongTest123!\nStrongTest123!\n",
    )
    assert result.exit_code == 0, result.output
    with app.app_context():
        from database.db import get_db

        admin = get_db().execute(
            "SELECT password_hash FROM admins WHERE email = ?",
            ("provisioned@example.test",),
        ).fetchone()
        assert admin
        assert admin["password_hash"] != "StrongTest123!"
        assert check_password_hash(admin["password_hash"], "StrongTest123!")
        assert get_db().execute(
            "SELECT COUNT(*) FROM users WHERE email = ?",
            ("provisioned@example.test",),
        ).fetchone()[0] == 0


def test_doctor_availability_and_cross_customer_double_booking_prevention(app):
    first = authenticated_client(app, "first@example.test")
    second = authenticated_client(app, "second@example.test")
    with app.app_context():
        from database.db import get_db

        db = get_db()
        doctor_id = db.execute(
            "SELECT id FROM doctors WHERE email = 'doctor@example.test'"
        ).fetchone()["id"]
        service_id = db.execute(
            "SELECT id FROM clinic_services WHERE name = 'Wellness exam'"
        ).fetchone()["id"]
    appointment_date = date.today() + timedelta(days=1)
    availability_url = (
        f"/clinic-availability?doctor_id={doctor_id}&date={appointment_date.isoformat()}"
    )
    first_slots = first.get(availability_url).get_json()["slots"]
    assert "10:00" in first_slots
    token = set_csrf(first)
    first.post(
        "/clinic-appointments",
        data={
            "csrf_token": token,
            "doctor_id": str(doctor_id),
            "clinic_service_id": str(service_id),
            "appointment_date": appointment_date.isoformat(),
            "appointment_time": "10:00",
        },
    )
    assert "10:00" not in second.get(availability_url).get_json()["slots"]
    token = set_csrf(second)
    second.post(
        "/clinic-appointments",
        data={
            "csrf_token": token,
            "doctor_id": str(doctor_id),
            "clinic_service_id": str(service_id),
            "appointment_date": appointment_date.isoformat(),
            "appointment_time": "10:00",
        },
    )
    with app.app_context():
        from database.db import get_db

        appointments = get_db().execute(
            "SELECT * FROM appointments WHERE doctor_id = ?", (doctor_id,)
        ).fetchall()
        assert len(appointments) == 1
        assert appointments[0]["fee_at_booking"] == pytest.approx(599)

    admin = authenticated_admin(app)
    response = admin_post(
        admin,
        "/admin/clinic-services",
        {
            "action": "save",
            "name": "Dental review",
            "description": "Routine dental check.",
            "consultation_fee": "850",
        },
    )
    assert response.status_code == 302
    response = admin_post(
        admin,
        "/admin/doctors",
        {
            "action": "save_doctor",
            "full_name": "Dr Available",
            "email": "available@example.test",
            "phone": "9876543210",
            "specialty": "Dental",
        },
    )
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT consultation_fee FROM clinic_services WHERE name = 'Dental review'"
        ).fetchone()["consultation_fee"] == pytest.approx(850)
        appointment_id = get_db().execute(
            "SELECT id FROM appointments"
        ).fetchone()["id"]
    response = admin_post(
        admin,
        "/admin/appointments",
        {
            "appointment_id": str(appointment_id),
            "doctor_id": str(doctor_id),
            "status": "Confirmed",
        },
    )
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT status FROM appointments WHERE id = ?", (appointment_id,)
        ).fetchone()["status"] == "Confirmed"
    with app.app_context():
        from database.db import get_db

        doctor = get_db().execute(
            "SELECT id FROM doctors WHERE email = 'available@example.test'"
        ).fetchone()
        assert doctor
    response = admin_post(
        admin,
        "/admin/doctors",
        {
            "action": "add_availability",
            "doctor_id": str(doctor["id"]),
            "weekday": str(appointment_date.weekday()),
            "opens_at": "09:00",
            "closes_at": "12:00",
            "slot_minutes": "30",
        },
    )
    assert response.status_code == 302


def test_grooming_management_and_booking_status(app):
    admin = authenticated_admin(app)
    response = admin_post(
        admin,
        "/admin/grooming-services",
        {
            "action": "save",
            "name": "Puppy tidy",
            "description": "Gentle first groom.",
            "price": "425.50",
            "duration_minutes": "45",
        },
    )
    assert response.status_code == 302
    client = authenticated_client(app)
    with app.app_context():
        from database.db import get_db

        service_id = get_db().execute(
            "SELECT id FROM grooming_services WHERE name = 'Puppy tidy'"
        ).fetchone()["id"]
    token = set_csrf(client)
    client.post(
        "/grooming-bookings",
        data={
            "csrf_token": token,
            "grooming_service_id": str(service_id),
            "booking_date": (date.today() + timedelta(days=1)).isoformat(),
            "booking_time": "11:30",
        },
    )
    with app.app_context():
        from database.db import get_db

        booking = get_db().execute(
            "SELECT id, price_at_booking FROM grooming_bookings"
        ).fetchone()
        assert booking["price_at_booking"] == pytest.approx(425.5)
    response = admin_post(
        admin,
        "/admin/grooming-bookings",
        {"booking_id": str(booking["id"]), "status": "Confirmed"},
    )
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT status FROM grooming_bookings WHERE id = ?", (booking["id"],)
        ).fetchone()["status"] == "Confirmed"


def test_boarding_capacity_overlap_and_daily_charge(app):
    with app.app_context():
        from database.db import get_db

        db = get_db()
        db.execute(
            """
            INSERT INTO boarding_facilities
                (name, accommodation_type, daily_rate, capacity)
            VALUES ('Single occupancy', 'Private room', 1500, 1)
            """
        )
        facility_id = db.execute(
            "SELECT id FROM boarding_facilities WHERE name = 'Single occupancy'"
        ).fetchone()["id"]
        db.commit()
    first = authenticated_client(app, "boarding1@example.test")
    second = authenticated_client(app, "boarding2@example.test")
    start = date.today() + timedelta(days=2)
    end = start + timedelta(days=3)
    form = {
        "facility_id": str(facility_id),
        "check_in": start.isoformat(),
        "check_out": end.isoformat(),
    }
    token = set_csrf(first)
    first.post("/boarding-reservations", data=dict(form, csrf_token=token))
    token = set_csrf(second)
    second.post("/boarding-reservations", data=dict(form, csrf_token=token))
    with app.app_context():
        from database.db import get_db

        rows = get_db().execute(
            "SELECT id, estimated_charge FROM boarding_reservations WHERE facility_id = ?",
            (facility_id,),
        ).fetchall()
        assert len(rows) == 1
        assert rows[0]["estimated_charge"] == pytest.approx(4500)

    admin = authenticated_admin(app)
    response = admin_post(
        admin,
        "/admin/boarding-bookings",
        {"booking_id": str(rows[0]["id"]), "facility_id": str(facility_id), "status": "Confirmed"},
    )
    assert response.status_code == 302
    response = admin_post(
        admin,
        "/admin/boarding-facilities",
        {
            "action": "save",
            "facility_id": str(facility_id),
            "name": "Single occupancy",
            "accommodation_type": "Private room",
            "daily_rate": "1700",
            "capacity": "0",
        },
    )
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT capacity FROM boarding_facilities WHERE id = ?", (facility_id,)
        ).fetchone()["capacity"] == 1


def test_product_inventory_order_status_and_pickup_payment(app):
    admin = authenticated_admin(app)
    response = admin_post(
        admin,
        "/admin/categories",
        {"action": "save", "name": "Test supplies"},
    )
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db

        category_id = get_db().execute(
            "SELECT id FROM product_categories WHERE name = 'Test supplies'"
        ).fetchone()["id"]
    response = admin_post(
        admin,
        "/admin/products",
        {
            "action": "save",
            "name": "Test chew toy",
            "category_id": str(category_id),
            "price": "250",
            "stock": "3",
            "low_stock_threshold": "2",
            "image_url": "",
            "description": "A test product.",
        },
    )
    assert response.status_code == 302
    client = authenticated_client(app)
    with app.app_context():
        from database.db import get_db

        product = get_db().execute(
            "SELECT id, stock FROM products WHERE name = 'Test chew toy'"
        ).fetchone()
    token = set_csrf(client)
    client.post(
        "/cart/add",
        data={"csrf_token": token, "product_id": str(product["id"])},
    )
    token = set_csrf(client)
    response = client.post(
        "/checkout",
        data={
            "csrf_token": token,
            "payment_method": "Pay at Shop/Clinic",
            "delivery_address": "",
        },
    )
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db

        db = get_db()
        order = db.execute("SELECT * FROM orders").fetchone()
        assert order["payment_method"] == "Pay at Shop/Clinic"
        assert order["delivery_address"] == "Pickup at shop/clinic"
        assert db.execute(
            "SELECT stock FROM products WHERE id = ?", (product["id"],)
        ).fetchone()["stock"] == 2
    response = admin_post(
        admin,
        "/admin/orders",
        {"order_id": str(order["id"]), "status": "Cancelled"},
    )
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db

        assert get_db().execute(
            "SELECT stock FROM products WHERE id = ?", (product["id"],)
        ).fetchone()["stock"] == 3


def test_health_check_endpoint(client):
    """Test health check endpoint returns healthy status."""
    response = client.get("/health")
    assert response.status_code == 200
    data = response.get_json()
    assert data["status"] == "healthy"
    assert data["database"] == "connected"


def test_security_headers_present(client):
    """Test that security headers are present on responses."""
    response = client.get("/")
    assert response.headers.get("X-Frame-Options") == "DENY"
    assert response.headers.get("X-Content-Type-Options") == "nosniff"
    assert response.headers.get("X-XSS-Protection") == "1; mode=block"
    assert response.headers.get("Referrer-Policy") == "strict-origin-when-cross-origin"
    assert "Content-Security-Policy" in response.headers
    csp = response.headers.get("Content-Security-Policy", "")
    assert "default-src 'self'" in csp
    assert "script-src 'self'" in csp


def test_password_strength_validation(client):
    """Test password strength requirements during registration."""
    token = set_csrf(client)

    # Test missing uppercase
    response = client.post(
        "/register",
        data={
            "csrf_token": token,
            "full_name": "Test User",
            "email": "test1@example.test",
            "phone": "9876543210",
            "password": "securepass123!",
            "confirm_password": "securepass123!",
        },
    )
    assert response.status_code == 200
    assert b"uppercase" in response.data

    # Test missing lowercase
    token = set_csrf(client)
    response = client.post(
        "/register",
        data={
            "csrf_token": token,
            "full_name": "Test User",
            "email": "test2@example.test",
            "phone": "9876543210",
            "password": "SECUREPASS123!",
            "confirm_password": "SECUREPASS123!",
        },
    )
    assert response.status_code == 200
    assert b"lowercase" in response.data

    # Test missing number
    token = set_csrf(client)
    response = client.post(
        "/register",
        data={
            "csrf_token": token,
            "full_name": "Test User",
            "email": "test3@example.test",
            "phone": "9876543210",
            "password": "SecurePass!",
            "confirm_password": "SecurePass!",
        },
    )
    assert response.status_code == 200
    assert b"number" in response.data

    # Test missing special character
    token = set_csrf(client)
    response = client.post(
        "/register",
        data={
            "csrf_token": token,
            "full_name": "Test User",
            "email": "test4@example.test",
            "phone": "9876543210",
            "password": "SecurePass123",
            "confirm_password": "SecurePass123",
        },
    )
    assert response.status_code == 200
    assert b"special character" in response.data

    # Test valid password
    token = set_csrf(client)
    response = client.post(
        "/register",
        data={
            "csrf_token": token,
            "full_name": "Test User",
            "email": "test5@example.test",
            "phone": "9876543210",
            "password": "SecurePass123!",
            "confirm_password": "SecurePass123!",
        },
    )
    assert response.status_code == 302


def test_product_search_functionality(client):
    """Test product search with filters and pagination."""
    # Basic search
    response = client.get("/shop?q=dog")
    assert response.status_code == 200
    assert b"dog" in response.data.lower() or b"Dog" in response.data

    # Category filter
    response = client.get("/shop?category=Food")
    assert response.status_code == 200

    # Sort options
    response = client.get("/shop?sort=price_asc")
    assert response.status_code == 200
    response = client.get("/shop?sort=price_desc")
    assert response.status_code == 200
    response = client.get("/shop?sort=name_asc")
    assert response.status_code == 200

    # Pagination
    response = client.get("/shop?page=1")
    assert response.status_code == 200


def test_admin_provisioning_password_strength(app):
    """Test admin provisioning CLI enforces password strength."""
    runner = app.test_cli_runner()

    # Test weak password (no uppercase)
    result = runner.invoke(
        args=["provision-admin"],
        input="admin1@example.test\nAdmin One\nweakpass123!\nweakpass123!\n",
    )
    assert result.exit_code != 0
    assert "uppercase" in result.output.lower()

    # Test weak password (no number) - length >= 12 but no digit
    result = runner.invoke(
        args=["provision-admin"],
        input="admin2@example.test\nAdmin Two\nWeakPassWord!\nWeakPassWord!\n",
    )
    assert result.exit_code != 0
    assert "number" in result.output.lower()

    # Test strong password
    result = runner.invoke(
        args=["provision-admin"],
        input="admin3@example.test\nAdmin Three\nStrongPass123!\nStrongPass123!\n",
    )
    assert result.exit_code == 0
    assert "Administrator provisioned" in result.output


def test_accessibility_features(client):
    """Test accessibility features in templates."""
    response = client.get("/")
    assert response.status_code == 200

    # Check for skip link
    assert b'skip-link' in response.data or b'skip to main' in response.data.lower()

    # Check for proper heading structure
    assert b'<h1' in response.data

    # Check for ARIA labels on forms
    response = client.get("/register")
    assert response.status_code == 200
    assert b'aria-' in response.data or b'label' in response.data.lower()


def test_search_across_services(client):
    """Test search functionality across clinic, grooming, boarding."""
    # Clinic search
    response = client.get("/clinic?q=wellness")
    assert response.status_code == 200

    # Grooming search
    response = client.get("/grooming?q=bath")
    assert response.status_code == 200

    # Boarding search
    response = client.get("/boarding?q=suite")
    assert response.status_code == 200

    # Pet information search
    response = client.get("/pet-information?q=dog")
    assert response.status_code == 200

    # Care tips search
    response = client.get("/pet-care-tips?q=food")
    assert response.status_code == 200


def test_csrf_protection_on_forms(client):
    """Test CSRF protection is enforced on state-changing forms."""
    # Test login without CSRF token
    response = client.post(
        "/login",
        data={"email": "test@example.test", "password": "SecurePass123!"},
    )
    assert response.status_code == 403

    # Test registration without CSRF token
    response = client.post(
        "/register",
        data={
            "full_name": "Test",
            "email": "test@example.test",
            "phone": "9876543210",
            "password": "SecurePass123!",
            "confirm_password": "SecurePass123!",
        },
    )
    assert response.status_code == 403
