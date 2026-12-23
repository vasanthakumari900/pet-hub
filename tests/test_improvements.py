import io
import os
import tempfile
from pathlib import Path

import pytest
from werkzeug.security import generate_password_hash

_import_dir = tempfile.TemporaryDirectory()
os.environ.setdefault("DATABASE_PATH", os.path.join(_import_dir.name, "import_i.db"))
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


def test_business_settings_currency_timezone_footer_and_policy(app):
    from database.db import get_db
    admin = admin_client(app)
    admin_post(admin, "/admin/business-settings", {
        "business_name": "PET HUB", "business_email": "help@pethub.test",
        "contact_phone": "9999999999", "currency": "USD", "time_zone": "Asia/Kolkata",
        "service_policy": "Vaccination records are required for all boarding stays.",
        "working_days": "Monday-Friday", "opening_hours": "09:00", "closing_hours": "18:00",
    })
    with app.app_context():
        row = get_db().execute("SELECT * FROM business_settings WHERE id = 1").fetchone()
        assert row["currency"] == "USD" and row["time_zone"] == "Asia/Kolkata"
        assert row["service_policy"].startswith("Vaccination records")
    client = app.test_client()
    home = client.get("/").get_data(as_text=True)
    assert "$" in home and "help@pethub.test" in home
    assert "Business contact details will appear" not in home
    policy = client.get("/refund-cancellation-policy").get_data(as_text=True)
    assert "Vaccination records are required for all boarding stays." in policy
    assert "Legal review required" in policy
    # Invalid currency and time zone are rejected.
    admin_post(admin, "/admin/business-settings", {
        "business_name": "PET HUB", "currency": "XYZ", "time_zone": "Mars/Olympus",
    })
    with app.app_context():
        assert get_db().execute("SELECT currency FROM business_settings WHERE id = 1").fetchone()[0] == "USD"


def test_review_targets_verified_duplicates_and_moderation(app):
    from database.db import get_db
    client = register(app, "targetreview@example.test")
    with app.app_context():
        db = get_db()
        user_id = db.execute("SELECT id FROM users WHERE email = 'targetreview@example.test'").fetchone()["id"]
        product = db.execute("SELECT * FROM products ORDER BY id LIMIT 1").fetchone()
        product_id = product["id"]
        order_id = db.execute(
            "INSERT INTO orders (user_id, total, status, delivery_address) VALUES (?, 100, 'Completed', 'Test address here')",
            (user_id,),
        ).lastrowid
        db.execute(
            "INSERT INTO order_items (order_id, product_id, product_name, quantity, unit_price) VALUES (?, ?, ?, 1, 100)",
            (order_id, product_id, product["name"]),
        )
        db.commit()
    # Before completion verification, an unowned target is rejected.
    token = set_csrf(client)
    client.post("/reviews", data={
        "csrf_token": token, "rating": "5", "title": "Fake", "body": "Trying to review without owning it.",
        "target_type": "clinic", "target_id": "9999",
    })
    with app.app_context():
        assert get_db().execute("SELECT COUNT(*) FROM reviews").fetchone()[0] == 0
    page = client.get(f"/reviews?target_type=product&target_id={product_id}")
    assert b"Reviewing:" in page.data and product["name"].encode() in page.data
    token = set_csrf(client)
    client.post("/reviews", data={
        "csrf_token": token, "rating": "4", "title": "Good collar", "body": "Sturdy collar and quick delivery.",
        "target_type": "product", "target_id": str(product_id),
    })
    token = set_csrf(client)
    client.post("/reviews", data={
        "csrf_token": token, "rating": "5", "title": "Duplicate", "body": "Trying to post a second review here.",
        "target_type": "product", "target_id": str(product_id),
    })
    with app.app_context():
        db = get_db()
        rows = db.execute("SELECT * FROM reviews").fetchall()
        assert len(rows) == 1
        assert rows[0]["target_type"] == "product" and rows[0]["target_id"] == product_id
        assert rows[0]["status"] == "Pending"
    admin = admin_client(app)
    page = admin.get("/admin/reviews").get_data(as_text=True)
    assert "Target: product" in page


def test_product_discount_quantity_gallery_related_and_wishlist_labels(app):
    from database.db import get_db
    admin = admin_client(app)
    with app.app_context():
        db = get_db()
        category_id = db.execute("SELECT id FROM product_categories WHERE name = 'Collars'").fetchone()["id"]
    admin_post(admin, "/admin/products", {
        "action": "save", "name": "Test discounted collar", "category_id": str(category_id),
        "brand": "TestBrand", "sku": "SKU-TEST-1", "description": "Test collar", "price": "100",
        "discount_percent": "10", "stock": "5", "low_stock_threshold": "1",
    })
    admin_post(admin, "/admin/products", {
        "action": "save", "name": "Related collar", "category_id": str(category_id),
        "description": "Another collar", "price": "50", "stock": "3", "low_stock_threshold": "1",
    })
    with app.app_context():
        db = get_db()
        product = db.execute("SELECT * FROM products WHERE sku = 'SKU-TEST-1'").fetchone()
        product_id = product["id"]
        assert product["discount_percent"] == 10
    # Upload a gallery photo (valid WebP file from the breed assets).
    webp = (Path(__file__).resolve().parent.parent / "static/images/breeds/dogs/beagle.webp").read_bytes()
    response = admin.post("/admin/products", data={
        "csrf_token": "admin-token", "action": "add_image", "product_id": str(product_id),
        "gallery_upload": (io.BytesIO(webp), "extra.webp"),
    }, content_type="multipart/form-data")
    assert response.status_code == 302
    client = register(app, "catalogbuyer@example.test")
    detail = client.get(f"/products/{product_id}").get_data(as_text=True)
    assert "SKU-TEST-1" in detail and "10% off" in detail and "Related collar" in detail
    assert "product-gallery-thumbs" in detail
    assert "No product photo yet" in detail
    shop = client.get("/shop").get_data(as_text=True)
    assert "Add to wishlist" in shop and "Toggle wishlist" not in shop
    token = set_csrf(client)
    client.post("/wishlist/toggle", data={"csrf_token": token, "product_id": str(product_id)})
    assert "Remove from wishlist" in client.get("/shop").get_data(as_text=True)
    # Quantity selector and stock validation.
    token = set_csrf(client)
    client.post("/cart/add", data={"csrf_token": token, "product_id": str(product_id), "quantity": "4"})
    with app.app_context():
        assert get_db().execute("SELECT quantity FROM cart_items WHERE product_id = ?", (product_id,)).fetchone()[0] == 4
    token = set_csrf(client)
    client.post("/cart/add", data={"csrf_token": token, "product_id": str(product_id), "quantity": "2"})
    with app.app_context():
        assert get_db().execute("SELECT quantity FROM cart_items WHERE product_id = ?", (product_id,)).fetchone()[0] == 4
    token = set_csrf(client)
    client.post("/cart/update", data={"csrf_token": token, "product_id": str(product_id), "action": "set", "quantity": "2"})
    cart = client.get("/cart").get_data(as_text=True)
    assert "180.00" in cart  # 2 x discounted 90.00
    token = set_csrf(client)
    client.post("/checkout", data={"csrf_token": token, "delivery_address": "24 Green Paws Avenue, Test City"})
    with app.app_context():
        order = get_db().execute("SELECT * FROM orders ORDER BY id DESC LIMIT 1").fetchone()
        assert order["total"] == pytest.approx(180.0)


def test_error_pages_seo_robots_sitemap_and_meta(app):
    client = app.test_client()
    missing = client.get("/this-page-does-not-exist")
    assert missing.status_code == 404
    assert b"We could not find that page" in missing.data
    assert b"Traceback" not in missing.data and b"sqlite" not in missing.data.lower()
    robots = client.get("/robots.txt")
    assert robots.status_code == 200 and b"Disallow: /admin" in robots.data and b"Sitemap:" in robots.data
    sitemap = client.get("/sitemap.xml")
    assert sitemap.status_code == 200
    assert b"/pet-information/beagle" in sitemap.data and b"/admin" not in sitemap.data
    home = client.get("/").get_data(as_text=True)
    assert 'rel="canonical"' in home and 'property="og:title"' in home and 'name="description"' in home
    from database.db import get_db
    with app.app_context():
        product_id = get_db().execute("SELECT id FROM products ORDER BY id LIMIT 1").fetchone()["id"]
    detail = client.get(f"/products/{product_id}").get_data(as_text=True)
    assert "application/ld+json" in detail and '"@type": "Product"' in detail


def test_nav_dropdowns_breed_finder_and_email_log(app):
    client = app.test_client()
    home = client.get("/").get_data(as_text=True)
    assert "nav-drop-btn" in home and "Breed Finder" in home and "Pet Services" in home and "Account" in home
    finder = client.get("/find-a-pet?species=dogs&size=large").get_data(as_text=True)
    assert "Breed finder" in finder and "Labrador Retriever" in finder
    assert "Beagle" not in finder
    assert "Beagle" in client.get("/find-a-pet?q=beagle").get_data(as_text=True)
    assert "invented adoption listings" in finder
    with app.app_context():
        from services.email import send_email
        assert send_email("someone@example.test", "Test", "Body", purpose="unit_test") is False
        from database.db import get_db
        row = get_db().execute(
            "SELECT * FROM email_log WHERE purpose = 'unit_test' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row and row["status"] == "suppressed"


def test_facility_and_service_photo_uploads(app):
    from database.db import get_db
    admin = admin_client(app)
    webp = (Path(__file__).resolve().parent.parent / "static/images/breeds/dogs/beagle.webp").read_bytes()
    response = admin.post("/admin/boarding-facilities", data={
        "csrf_token": "admin-token", "action": "save", "name": "Photo suite",
        "accommodation_type": "Suite", "daily_rate": "900", "capacity": "2",
        "checkin_time": "14:00", "checkout_time": "11:00",
        "photo_upload": (io.BytesIO(webp), "facility.webp"),
    }, content_type="multipart/form-data")
    assert response.status_code == 302
    response = admin.post("/admin/grooming-services", data={
        "csrf_token": "admin-token", "action": "save", "name": "Photo bath",
        "description": "Test bath package", "price": "500", "duration_minutes": "45",
        "size_class": "All sizes",
        "photo_upload": (io.BytesIO(webp), "service.webp"),
    }, content_type="multipart/form-data")
    assert response.status_code == 302
    with app.app_context():
        db = get_db()
        facility = db.execute("SELECT photo_url FROM boarding_facilities WHERE name = 'Photo suite'").fetchone()
        service = db.execute("SELECT photo_url FROM grooming_services WHERE name = 'Photo bath'").fetchone()
        assert facility["photo_url"].startswith("/static/uploads/")
        assert service["photo_url"].startswith("/static/uploads/")
