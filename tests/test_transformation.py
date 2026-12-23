import os
import re
import tempfile
from datetime import date, timedelta

import pytest
from werkzeug.security import generate_password_hash

_import_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("DATABASE_PATH", os.path.join(_import_dir.name, "import_t.db"))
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


@pytest.fixture
def client(app):
    return app.test_client()


def set_csrf(client, token="test-csrf-token"):
    with client.session_transaction() as session:
        session["csrf_token"] = token
    return token


def register(app, email="new.parent@example.test", password="SecurePass123!"):
    client = app.test_client()
    token = set_csrf(client)
    response = client.post(
        "/register",
        data={
            "csrf_token": token, "full_name": "New Parent", "email": email,
            "phone": "9876543210", "password": password,
            "confirm_password": password,
        },
    )
    assert response.status_code == 302
    return client


def admin_client(app):
    with app.app_context():
        from database.db import get_db
        db = get_db()
        cursor = db.execute(
            "INSERT INTO admins (email, full_name, password_hash) VALUES (?, ?, ?)",
            ("admin@example.test", "Test Admin", generate_password_hash("AdminPass123!")),
        )
        db.commit()
        admin_id = cursor.lastrowid
    client = app.test_client()
    with client.session_transaction() as session:
        session["admin_id"] = admin_id
        session["csrf_token"] = "admin-token"
    return client


def admin_post(client, url, data):
    data["csrf_token"] = "admin-token"
    return client.post(url, data=data)


# --- Breed images and directory ---

def test_every_breed_has_unique_verified_webp_image_and_attribution(client):
    import json
    from pathlib import Path
    from database.content import BREEDS

    root = Path(__file__).resolve().parent.parent
    assert len([b for b in BREEDS if b["category"] == "dogs"]) == 20
    assert len([b for b in BREEDS if b["category"] == "cats"]) == 8
    images = [breed["image"] for breed in BREEDS]
    assert len(images) == len(set(images))
    for breed in BREEDS:
        assert breed["image"].startswith(("images/breeds/dogs/", "images/breeds/cats/"))
        assert breed["image"].endswith(".webp")
        assert breed["slug"] in breed["image"]
        assert breed["image"] not in {"images/features/dog-care.jpg"}
        assert breed["alt"] and breed["name"] in breed["alt"]
        response = client.get("/static/" + breed["image"])
        assert response.status_code == 200, breed["image"]
        assert response.mimetype == "image/webp"
        assert (root / "static" / breed["image"]).stat().st_size < 300_000
    records = json.loads((root / "static/images/breeds/attribution.json").read_text(encoding="utf-8"))
    assert len(records) == 28
    for record in records:
        assert record["status"] == "ok"
        assert record["source"].startswith("https://commons.wikimedia.org/")
        assert record["author"]
        assert record["licence"]
        assert record["download_date"]
    assert (root / "static/images/breeds/placeholder.svg").exists()
    assert not list((root / "static/images/breeds").glob("dog-*.jpg"))
    assert not list((root / "static/images/breeds").glob("cat-*.jpg"))
    for article in __import__("database.content", fromlist=["CARE_ARTICLES"]).CARE_ARTICLES:
        assert client.get("/static/" + article["image"]).status_code == 200, article["image"]


def test_breed_detail_filters_favourites_and_compare(app, client):
    detail = client.get("/pet-information/siamese-cat")
    assert detail.status_code == 200
    assert b"Weight" in detail.data and b"Training" in detail.data and b"Siamese" in detail.data
    filtered = client.get("/pet-information?category=cats&size=medium")
    assert filtered.status_code == 200
    assert b"Persian" in filtered.data
    token = set_csrf(client)
    assert client.post("/pet-information/beagle/favourite", data={"csrf_token": token}).status_code == 302
    fav = client.get("/pet-information?favourites=1")
    assert b"Beagle" in fav.data and b"Pug" not in fav.data
    compare = client.get("/pet-information-compare?breed=beagle&breed=pug&breed=beagle")
    assert compare.status_code == 200
    assert b"Compare selected" not in compare.data or b"Beagle" in compare.data


def test_search_and_static_pages(client):
    for path in ["/search?q=labrador", "/find-a-pet", "/privacy-policy",
                 "/terms-and-conditions", "/refund-cancellation-policy"]:
        assert client.get(path).status_code == 200, path
    home = client.get("/")
    assert b"Everything Your Pet Needs" in home.data
    assert b"images/breeds/dogs/golden-retriever.webp" in home.data
    assert b"images/breeds/cats/maine-coon.webp" in home.data
    assert b"Customer Reviews" in home.data


# --- Pet health and vaccination records ---

def test_pet_health_fields_vaccinations_notifications_and_isolation(app):
    first = register(app, "health1@example.test")
    second = register(app, "health2@example.test")
    token = set_csrf(first)
    response = first.post(
        "/pets",
        data={
            "csrf_token": token, "name": "Milo", "species": "Dog",
            "breed": "Beagle", "allergies": "Chicken", "current_medication": "None",
            "vet_name": "Dr Real", "vet_phone": "9999999999", "vet_clinic": "City Vet",
            "medical_notes": "Healthy", "vaccination_info": "",
        },
        content_type="multipart/form-data",
    )
    assert response.status_code == 200
    with app.app_context():
        from database.db import get_db
        db = get_db()
        pet = db.execute("SELECT * FROM pets WHERE name = 'Milo'").fetchone()
        assert pet["allergies"] == "Chicken"
        assert pet["vet_clinic"] == "City Vet"
        pet_id = pet["id"]
        due = (date.today() + timedelta(days=10)).isoformat()
        token = set_csrf(first)
        first.post(
            f"/pets/{pet_id}/vaccinations",
            data={
                "csrf_token": token, "action": "add", "vaccine_name": "Rabies",
                "administered_on": date.today().isoformat(), "next_due_on": due,
                "notes": "Annual booster",
            },
        )
        row = db.execute("SELECT * FROM pet_vaccinations WHERE pet_id = ?", (pet_id,)).fetchone()
        assert row["vaccine_name"] == "Rabies"
    health = first.get("/pet-health")
    assert health.status_code == 200
    assert b"Rabies" in health.data and b"Milo" in health.data
    dashboard = first.get("/dashboard")
    assert b"Vaccination reminders" in dashboard.data
    # Other customer cannot see or add to the pet
    token = set_csrf(second)
    assert second.post(
        f"/pets/{pet_id}/vaccinations",
        data={"csrf_token": token, "action": "add", "vaccine_name": "Hack"},
    ).status_code == 404
    assert b"Milo" not in second.get("/pet-health").data


# --- Authentication extras ---

def test_password_reset_flow(app):
    register(app, "reset@example.test", "OldPass123!")
    client = app.test_client()
    token = set_csrf(client)
    response = client.post(
        "/forgot-password", data={"csrf_token": token, "email": "reset@example.test"},
        follow_redirects=True,
    )
    assert response.status_code == 200
    match = re.search(rb"/reset-password/([A-Za-z0-9_\-]+)", response.data)
    assert match, "testing mode should expose the reset link"
    reset_token = match.group(1).decode()
    page = client.get(f"/reset-password/{reset_token}")
    assert page.status_code == 200
    token = set_csrf(client)
    response = client.post(
        f"/reset-password/{reset_token}",
        data={"csrf_token": token, "password": "NewPass456!", "confirm_password": "NewPass456!"},
    )
    assert response.status_code == 302
    # Reuse is blocked
    assert client.get(f"/reset-password/{reset_token}").status_code == 302
    token = set_csrf(client)
    old_login = client.post("/login", data={"csrf_token": token, "email": "reset@example.test", "password": "OldPass123!"})
    assert b"incorrect" in old_login.data.lower()
    token = set_csrf(client)
    new_login = client.post("/login", data={"csrf_token": token, "email": "reset@example.test", "password": "NewPass456!"})
    assert new_login.status_code == 302
    assert new_login.headers["Location"].endswith("/dashboard")


# --- Grooming slots and double booking ---

def test_grooming_provider_slots_and_double_booking(app):
    admin = admin_client(app)
    admin_post(admin, "/admin/grooming-providers", {"action": "save", "full_name": "Provider One", "bio": "Groomer", "photo_url": ""})
    admin_post(admin, "/admin/grooming-providers", {"action": "save", "full_name": "Provider One", "bio": "Groomer"})
    with app.app_context():
        from database.db import get_db
        db = get_db()
        provider = db.execute("SELECT id FROM grooming_providers WHERE full_name = 'Provider One'").fetchone()
        assert provider
        provider_id = provider["id"]
    admin_post(admin, "/admin/grooming-providers", {
        "action": "add_availability", "provider_id": str(provider_id),
        "weekday": "0", "opens_at": "09:00", "closes_at": "12:00", "slot_minutes": "60",
    })
    admin_post(admin, "/admin/grooming-services", {
        "action": "save", "name": "Slot groom", "price": "500", "duration_minutes": "60",
        "size_class": "Medium", "photo_url": "", "description": "Test",
    })
    with app.app_context():
        from database.db import get_db
        service_id = get_db().execute("SELECT id FROM grooming_services WHERE name = 'Slot groom'").fetchone()["id"]
    # Find next Monday
    today = date.today()
    day = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
    first = register(app, "groom1@example.test")
    with app.app_context():
        from database.db import get_db
        db = get_db()
        user_id = db.execute("SELECT id FROM users WHERE email = 'groom1@example.test'").fetchone()["id"]
        first_pet = db.execute("INSERT INTO pets (user_id, name, species, breed) VALUES (?, 'Groom Pet', 'Dog', 'Beagle')", (user_id,)).lastrowid
        db.commit()
    token = set_csrf(first)
    slots = first.get(f"/grooming-availability?provider_id={provider_id}&service_id={service_id}&date={day.isoformat()}")
    assert slots.status_code == 200
    assert "09:00" in slots.get_json()["slots"] and "11:00" in slots.get_json()["slots"]
    response = first.post("/grooming-bookings", data={
        "csrf_token": token, "grooming_service_id": str(service_id), "provider_id": str(provider_id),
        "pet_id": str(first_pet), "booking_date": day.isoformat(), "booking_time": "09:00", "pet_size": "Medium",
    })
    assert response.status_code == 200
    with app.app_context():
        from database.db import get_db
        row = get_db().execute("SELECT * FROM grooming_bookings WHERE package = 'Slot groom'").fetchone()
        assert row["booking_end_time"] == "10:00"
        assert row["provider_id"] == provider_id
    # Same slot from another customer is rejected
    second = register(app, "groom2@example.test")
    with app.app_context():
        from database.db import get_db
        db = get_db()
        user_id = db.execute("SELECT id FROM users WHERE email = 'groom2@example.test'").fetchone()["id"]
        second_pet = db.execute("INSERT INTO pets (user_id, name, species, breed) VALUES (?, 'Other Pet', 'Cat', 'Persian')", (user_id,)).lastrowid
        db.commit()
    token = set_csrf(second)
    second.post("/grooming-bookings", data={
        "csrf_token": token, "grooming_service_id": str(service_id), "provider_id": str(provider_id),
        "pet_id": str(second_pet), "booking_date": day.isoformat(), "booking_time": "09:00", "pet_size": "Medium",
    })
    # Overlapping start is also rejected (60 minute booking 09:00-10:00 blocks 09:30)
    token = set_csrf(second)
    second.post("/grooming-bookings", data={
        "csrf_token": token, "grooming_service_id": str(service_id), "provider_id": str(provider_id),
        "pet_id": str(second_pet), "booking_date": day.isoformat(), "booking_time": "09:30", "pet_size": "Medium",
    })
    with app.app_context():
        from database.db import get_db
        assert get_db().execute("SELECT COUNT(*) FROM grooming_bookings WHERE package = 'Slot groom'").fetchone()[0] == 1


# --- Boarding requirements ---

def test_boarding_vaccination_requirement_and_care_fields(app):
    admin = admin_client(app)
    admin_post(admin, "/admin/boarding-facilities", {
        "action": "save", "name": "Care suite", "accommodation_type": "Suite",
        "daily_rate": "900", "capacity": "2", "vaccination_required": "1",
        "required_vaccinations": "Rabies",
        "checkin_time": "14:00", "checkout_time": "11:00",
    })
    client = register(app, "board@example.test")
    with app.app_context():
        from database.db import get_db
        db = get_db()
        facility_id = db.execute("SELECT id FROM boarding_facilities WHERE name = 'Care suite'").fetchone()["id"]
        assert db.execute("SELECT required_vaccinations FROM boarding_facilities WHERE id = ?", (facility_id,)).fetchone()[0] == "Rabies"
        user_id = db.execute("SELECT id FROM users WHERE email = 'board@example.test'").fetchone()["id"]
        pet_id = db.execute(
            "INSERT INTO pets (user_id, name, species, breed) VALUES (?, 'Rex', 'Dog', 'Beagle')",
            (user_id,),
        ).lastrowid
        db.commit()
    start = date.today() + timedelta(days=3)
    end = start + timedelta(days=2)
    form = {
        "facility_id": str(facility_id), "pet_id": str(pet_id),
        "check_in": start.isoformat(), "check_out": end.isoformat(),
        "feeding_instructions": "Two meals a day", "emergency_contact_name": "Alex",
        "emergency_contact_phone": "9999999999",
    }
    # A booking without a pet is rejected when records are required.
    token = set_csrf(client)
    client.post("/boarding-reservations", data=dict(form, pet_id="", csrf_token=token))
    with app.app_context():
        from database.db import get_db
        assert get_db().execute("SELECT COUNT(*) FROM boarding_reservations WHERE facility_id = ?", (facility_id,)).fetchone()[0] == 0
    # A pet with no vaccination record is accepted as Pending for admin review.
    token = set_csrf(client)
    client.post("/boarding-reservations", data=dict(form, csrf_token=token))
    with app.app_context():
        from database.db import get_db
        row = get_db().execute("SELECT * FROM boarding_reservations WHERE facility_id = ?", (facility_id,)).fetchone()
        assert row["status"] == "Pending" and row["vaccination_confirmed"] == 0
        assert row["feeding_instructions"] == "Two meals a day"
        assert row["emergency_contact_phone"] == "9999999999"
        pet_id = row["pet_id"]
        due = (start + timedelta(days=30)).isoformat()
        get_db().execute(
            "INSERT INTO pet_vaccinations (pet_id, vaccine_name, administered_on, next_due_on) VALUES (?, 'Rabies', ?, ?)",
            (pet_id, date.today().isoformat(), due),
        )
        get_db().commit()
    # With a valid record the booking is marked as vaccination verified.
    token = set_csrf(client)
    other_start = start + timedelta(days=10)
    other_end = other_start + timedelta(days=2)
    client.post("/boarding-reservations", data=dict(
        form, csrf_token=token, check_in=other_start.isoformat(), check_out=other_end.isoformat(),
    ))
    with app.app_context():
        from database.db import get_db
        rows = get_db().execute(
            "SELECT * FROM boarding_reservations WHERE facility_id = ? ORDER BY id", (facility_id,)
        ).fetchall()
        assert len(rows) == 2 and rows[1]["vaccination_confirmed"] == 1
        assert rows[1]["status"] == "Pending"


# --- Shop extras ---

def test_wishlist_order_detail_and_timeline(app):
    client = register(app, "shop@example.test")
    with app.app_context():
        from database.db import get_db
        product = get_db().execute("SELECT * FROM products ORDER BY id LIMIT 1").fetchone()
        product_id = product["id"]
    token = set_csrf(client)
    assert client.post("/wishlist/toggle", data={"csrf_token": token, "product_id": str(product_id)}).status_code == 302
    page = client.get("/wishlist")
    assert page.status_code == 200 and product["name"].encode() in page.data
    token = set_csrf(client)
    client.post("/cart/add", data={"csrf_token": token, "product_id": str(product_id)})
    token = set_csrf(client)
    response = client.post("/checkout", data={"csrf_token": token, "delivery_address": "24 Green Paws Avenue, Test City"})
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db
        db = get_db()
        order = db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone()
        order_id = order["id"]
        assert db.execute("SELECT COUNT(*) FROM order_events WHERE order_id = ?", (order_id,)).fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ?", (order["user_id"],)).fetchone()[0] >= 1
    detail = client.get(f"/orders/{order_id}")
    assert detail.status_code == 200
    assert b"Order status timeline" in detail.data and product["name"].encode() in detail.data
    # Admin status update adds timeline event and notification
    admin = admin_client(app)
    admin_post(admin, "/admin/orders", {"order_id": str(order_id), "status": "Processing"})
    with app.app_context():
        from database.db import get_db
        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM order_events WHERE order_id = ?", (order_id,)).fetchone()[0] == 2
        assert db.execute("SELECT COUNT(*) FROM notifications WHERE user_id = ? AND title LIKE 'Order #% updated'", (order["user_id"],)).fetchone()[0] == 1
    assert b"Processing" in client.get(f"/orders/{order_id}").data


# --- Contact, reviews and admin moderation ---

def test_contact_spam_protection_admin_messages_and_reviews(app):
    client = register(app, "review@example.test")
    anon = app.test_client()
    token = set_csrf(anon)
    # Honeypot submission is accepted silently but not stored
    response = anon.post("/contact", data={
        "csrf_token": token, "name": "Bot", "email": "bot@example.test",
        "message": "Spam message here", "website": "http://spam.test",
    })
    assert response.status_code == 302
    token = set_csrf(anon)
    response = anon.post("/contact", data={
        "csrf_token": token, "name": "Real Person", "email": "real@example.test",
        "message": "I have a question about grooming.", "website": "",
    })
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db
        messages = get_db().execute("SELECT * FROM contact_messages").fetchall()
        assert len(messages) == 1 and messages[0]["status"] == "New"
    admin = admin_client(app)
    assert admin.get("/admin/messages").status_code == 200
    admin_post(admin, "/admin/messages", {"message_id": str(messages[0]["id"]), "status": "Resolved"})
    # Review submitted, hidden until approved
    token = set_csrf(client)
    client.post("/reviews", data={"csrf_token": token, "rating": "5", "title": "Great", "body": "Very helpful service and staff."})
    assert b"Very helpful service and staff." not in app.test_client().get("/").data
    with app.app_context():
        from database.db import get_db
        review = get_db().execute("SELECT * FROM reviews").fetchone()
        assert review["status"] == "Pending"
    admin_post(admin, "/admin/reviews", {"review_id": str(review["id"]), "action": "approve"})
    assert b"Very helpful service and staff." in app.test_client().get("/").data
    assert admin.get("/admin/audit-log").status_code == 200
    assert b"review.approve" in admin.get("/admin/audit-log").data
    assert admin.get("/admin/reports").status_code == 200


# --- Email and storage safety ---

def test_suppressed_email_is_not_reported_as_sent(app):
    with app.app_context():
        from services.email import send_email
        assert send_email("someone@example.test", "Test", "Body") is False


def test_storage_module_reports_unconfigured_blob_storage(monkeypatch):
    import io
    from services import storage
    monkeypatch.delenv("BLOB_READ_WRITE_TOKEN", raising=False)
    monkeypatch.setenv("VERCEL", "1")
    from werkzeug.datastructures import FileStorage
    jpeg = b"\xff\xd8\xff" + b"0" * 20 + b"\xff\xd9"
    file = FileStorage(stream=io.BytesIO(jpeg), filename="pet.jpg")
    with pytest.raises(storage.StorageError):
        storage.upload_public_image(file, "products", "/tmp/nowhere")
    monkeypatch.delenv("VERCEL", raising=False)


def test_checkout_redirect_payment_status_and_paid_revenue(app):
    client = register(app, "payments@example.test")
    with app.app_context():
        from database.db import get_db
        product = get_db().execute("SELECT * FROM products ORDER BY id LIMIT 1").fetchone()
        product_id, price = product["id"], product["price"]
    token = set_csrf(client)
    client.post("/cart/add", data={"csrf_token": token, "product_id": str(product_id)})
    token = set_csrf(client)
    response = client.post(
        "/checkout",
        data={"csrf_token": token, "delivery_address": "24 Green Paws Avenue, Test City"},
    )
    assert response.status_code == 302
    with app.app_context():
        from database.db import get_db
        order = get_db().execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone()
        assert response.headers["Location"].endswith(f"/orders/{order['id']}")
        assert order["payment_status"] == "Unpaid" and order["paid_at"] is None
        order_id = order["id"]
    admin = admin_client(app)
    dashboard = admin.get("/admin/").get_data(as_text=True)
    assert "Unpaid order request value" in dashboard
    assert "No recorded payments yet" in dashboard
    admin_post(admin, "/admin/orders", {
        "order_id": str(order_id), "status": "Completed", "payment_status": "Paid",
    })
    with app.app_context():
        from database.db import get_db
        row = get_db().execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        assert row["payment_status"] == "Paid" and row["paid_at"]
    assert f"\u20b9{price:.2f}" in admin.get("/admin/reports").get_data(as_text=True)
    detail = client.get(f"/orders/{order_id}").get_data(as_text=True)
    assert "Payment status:" in detail and "Paid" in detail
    # Invalid payment status is rejected and keeps the recorded payment.
    admin_post(admin, "/admin/orders", {
        "order_id": str(order_id), "status": "Completed", "payment_status": "Lost",
    })
    with app.app_context():
        from database.db import get_db
        assert get_db().execute(
            "SELECT payment_status FROM orders WHERE id = ?", (order_id,)
        ).fetchone()["payment_status"] == "Paid"


def test_csp_nonce_and_no_inline_handlers(app):
    admin = admin_client(app)
    response = admin.get("/admin/")
    csp = response.headers["Content-Security-Policy"]
    match = re.search(r"'nonce-([^']+)'", csp)
    assert match, csp
    assert f'nonce="{match.group(1)}"' in response.get_data(as_text=True)
    client = register(app, "csp-check@example.test")
    for path in ("/pets", "/pet-health"):
        html = client.get(path).get_data(as_text=True)
        assert "onsubmit=" not in html and "onclick=" not in html


def test_check_database_cli_and_product_placeholder(app):
    result = app.test_cli_runner().invoke(args=["check-database"])
    assert result.exit_code == 0
    assert "Database connection OK: SQLite" in result.output
    shop_html = app.test_client().get("/shop").get_data(as_text=True)
    assert "No product photo yet" in shop_html
    assert "placeholder.svg" not in shop_html


# --- Final improvement phase tests ---

def test_reminders_cron_auth_idempotency_and_notifications(app):
    from database.db import get_db
    app.config["CRON_SECRET"] = "test-cron-secret"
    client = register(app, "remind@example.test")
    with app.app_context():
        db = get_db()
        user_id = db.execute("SELECT id FROM users WHERE email = 'remind@example.test'").fetchone()["id"]
        pet_id = db.execute(
            "INSERT INTO pets (user_id, name, species, breed) VALUES (?, 'Remy', 'Dog', 'Beagle')",
            (user_id,),
        ).lastrowid
        due = (date.today() + timedelta(days=2)).isoformat()
        db.execute(
            "INSERT INTO pet_vaccinations (pet_id, vaccine_name, administered_on, next_due_on) VALUES (?, 'Rabies', ?, ?)",
            (pet_id, date.today().isoformat(), due),
        )
        tomorrow = (date.today() + timedelta(days=1)).isoformat()
        db.execute(
            "INSERT INTO appointments (user_id, pet_id, service_type, appointment_date, appointment_time, status) "
            "VALUES (?, ?, 'Wellness exam', ?, '10:00', 'Confirmed')",
            (user_id, pet_id, tomorrow),
        )
        db.commit()
    assert client.get("/tasks/reminders").status_code == 401
    assert client.get("/tasks/reminders", headers={"X-Cron-Secret": "wrong"}).status_code == 401
    first = client.post("/tasks/reminders", headers={"X-Cron-Secret": "test-cron-secret"})
    assert first.status_code == 200
    data = first.get_json()
    assert data["vaccinations"] == 1 and data["appointments"] == 1
    second = client.post("/tasks/reminders", headers={"Authorization": "Bearer test-cron-secret"})
    assert second.get_json()["vaccinations"] == 0 and second.get_json()["appointments"] == 0
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT COUNT(*) FROM reminder_log").fetchone()[0] == 2
        titles = [row[0] for row in db.execute("SELECT title FROM notifications WHERE user_id = ?", (user_id,)).fetchall()]
        assert any("Vaccination due for Remy" in title for title in titles)
        assert any("Clinic appointment tomorrow" in title for title in titles)
    app.config["CRON_SECRET"] = ""
    assert client.get("/tasks/reminders").status_code == 503


def test_order_cancellation_eligibility_stock_reason_and_notifications(app):
    from database.db import get_db
    client = register(app, "cancel@example.test")
    with app.app_context():
        db = get_db()
        product = db.execute("SELECT * FROM products ORDER BY id LIMIT 1").fetchone()
        product_id, stock = product["id"], product["stock"]
    token = set_csrf(client)
    client.post("/cart/add", data={"csrf_token": token, "product_id": str(product_id), "quantity": "2"})
    token = set_csrf(client)
    client.post("/checkout", data={"csrf_token": token, "delivery_address": "24 Green Paws Avenue, Test City"})
    with app.app_context():
        db = get_db()
        order = db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone()
        order_id = order["id"]
        assert db.execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()[0] == stock - 2
    token = set_csrf(client)
    response = client.post(f"/orders/{order_id}/cancel", data={"csrf_token": token, "reason": "Ordered by mistake"})
    assert response.status_code == 302
    with app.app_context():
        db = get_db()
        row = db.execute("SELECT * FROM orders WHERE id = ?", (order_id,)).fetchone()
        assert row["status"] == "Cancelled" and row["cancel_reason"] == "Ordered by mistake"
        assert row["inventory_restocked"] == 1
        assert db.execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()[0] == stock
        assert db.execute(
            "SELECT COUNT(*) FROM order_events WHERE order_id = ? AND status = 'Cancelled'", (order_id,)
        ).fetchone()[0] == 1
    # A second cancellation request must not restore stock again.
    token = set_csrf(client)
    client.post(f"/orders/{order_id}/cancel", data={"csrf_token": token, "reason": "Again"})
    with app.app_context():
        db = get_db()
        assert db.execute("SELECT stock FROM products WHERE id = ?", (product_id,)).fetchone()[0] == stock
        assert db.execute("SELECT COUNT(*) FROM order_events WHERE order_id = ? AND status = 'Cancelled'", (order_id,)).fetchone()[0] == 1
    # Orders already in processing cannot be cancelled by the customer.
    token = set_csrf(client)
    client.post("/cart/add", data={"csrf_token": token, "product_id": str(product_id), "quantity": "1"})
    token = set_csrf(client)
    client.post("/checkout", data={"csrf_token": token, "delivery_address": "24 Green Paws Avenue, Test City"})
    with app.app_context():
        db = get_db()
        second_order = db.execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone()
        second_id = second_order["id"]
        db.execute("UPDATE orders SET status = 'Processing' WHERE id = ?", (second_id,))
        db.commit()
    token = set_csrf(client)
    client.post(f"/orders/{second_id}/cancel", data={"csrf_token": token, "reason": "Too late"})
    with app.app_context():
        from database.db import get_db as gdb
        assert gdb().execute("SELECT status FROM orders WHERE id = ?", (second_id,)).fetchone()[0] == "Processing"


def test_admin_password_change_session_invalidation_and_cli_reset(app):
    from database.db import get_db
    admin = admin_client(app)
    token = "admin-token"
    wrong = admin.post("/admin/account", data={
        "csrf_token": token, "current_password": "wrong-password",
        "new_password": "NewAdminPass456!", "confirm_password": "NewAdminPass456!",
    })
    assert wrong.status_code == 200 and b"Current password is incorrect" in wrong.data
    assert admin.post("/admin/account", data={
        "csrf_token": token, "current_password": "AdminPass123!",
        "new_password": "weakpass", "confirm_password": "weakpass",
    }).status_code == 200
    response = admin.post("/admin/account", data={
        "csrf_token": token, "current_password": "AdminPass123!",
        "new_password": "NewAdminPass456!", "confirm_password": "NewAdminPass456!",
    })
    assert response.status_code == 302 and response.headers["Location"].endswith("/admin/login")
    # The old session is invalid now.
    assert admin.get("/admin/").status_code == 302
    fresh = app.test_client()
    token = set_csrf(fresh, "login-token")
    old_login = fresh.post("/admin/login", data={"csrf_token": "login-token", "email": "admin@example.test", "password": "AdminPass123!"})
    assert b"incorrect" in old_login.data.lower()
    token = set_csrf(fresh, "login-token-2")
    new_login = fresh.post("/admin/login", data={"csrf_token": "login-token-2", "email": "admin@example.test", "password": "NewAdminPass456!"})
    assert new_login.status_code == 302 and new_login.headers["Location"].endswith("/admin/")
    # CLI reset changes the password and invalidates existing sessions.
    result = app.test_cli_runner().invoke(args=[
        "reset-admin-password", "--email", "admin@example.test",
    ], input="CliResetPass789!\nCliResetPass789!\n")
    assert result.exit_code == 0, result.output
    assert fresh.get("/admin/").status_code == 302
    with app.app_context():
        actions = [row[0] for row in get_db().execute("SELECT action FROM admin_audit_log").fetchall()]
        assert "admin.password_change" in actions and "admin.password_reset_cli" in actions
