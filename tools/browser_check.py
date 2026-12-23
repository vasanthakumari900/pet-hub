"""Browser verification and screenshot capture for PET HUB.

Run after installing playwright: python tools/browser_check.py
Uses the locally installed Chrome (no browser download needed).
"""
import os
import tempfile
import threading
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ARTIFACTS = ROOT / "artifacts" / "screenshots"
ARTIFACTS.mkdir(parents=True, exist_ok=True)
TMP = Path(tempfile.mkdtemp(prefix="pethub-browser-"))
os.environ.update({
    "SECRET_KEY": "browser-check-secret-not-production",
    "DATABASE_PATH": str(TMP / "browser.db"),
    "PET_UPLOAD_FOLDER": str(TMP / "uploads" / "pets"),
    "PRODUCT_UPLOAD_FOLDER": str(TMP / "uploads" / "products"),
    "FLASK_ENV": "development",
})
os.environ.pop("DATABASE_URL", None)
os.environ.pop("VERCEL", None)

from werkzeug.security import generate_password_hash  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402

from app import create_app  # noqa: E402
from database.db import get_db  # noqa: E402

app = create_app("development", {
    "TESTING": False,
    "PROPAGATE_EXCEPTIONS": False,
    "SECRET_KEY": os.environ["SECRET_KEY"],
    "DATABASE_PATH": os.environ["DATABASE_PATH"],
    "DATABASE_URL": None,
    "PET_UPLOAD_FOLDER": os.environ["PET_UPLOAD_FOLDER"],
    "PRODUCT_UPLOAD_FOLDER": os.environ["PRODUCT_UPLOAD_FOLDER"],
    "UPLOAD_ROOT": str(TMP / "uploads"),
    "UPLOADS_ENABLED": True,
    "SESSION_COOKIE_SECURE": False,
})

TODAY = date.today()
BOOKING_DAY = TODAY + timedelta(days=(7 - TODAY.weekday()) % 7 or 7)
while BOOKING_DAY <= TODAY:
    BOOKING_DAY += timedelta(days=7)

with app.app_context():
    db = get_db()
    db.execute(
        "INSERT INTO admins (email, full_name, password_hash) VALUES (?, ?, ?)",
        ("admin@pethub.test", "Browser Admin", generate_password_hash("AdminPass123!")),
    )
    provider_id = db.execute(
        "INSERT INTO grooming_providers (full_name, bio) VALUES (?, ?)",
        ("Nisha Rao", "Certified groomer, 8 years experience"),
    ).lastrowid
    db.execute(
        "INSERT INTO grooming_provider_availability (provider_id, weekday, opens_at, closes_at, slot_minutes) VALUES (?, ?, '09:00', '12:00', 60)",
        (provider_id, 0),
    )
    db.commit()

server = make_server("127.0.0.1", 5099, app, threaded=True)
thread = threading.Thread(target=server.serve_forever, daemon=True)
thread.start()
BASE = "http://127.0.0.1:5099"

from playwright.sync_api import sync_playwright  # noqa: E402

def find_browser():
    """Return an installed Chrome/Chromium path, or None to let Playwright pick."""
    candidates = [
        os.environ.get("CHROME_PATH"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return candidate
    return None


CHROME = find_browser()
report = {"overflow": [], "console_errors": [], "page_errors": [], "checks": [], "screenshots": []}


def check(name, condition, detail=""):
    report["checks"].append({"name": name, "ok": bool(condition), "detail": str(detail)[:300]})
    print(("PASS " if condition else "FAIL ") + name + (f" :: {detail}" if detail and not condition else ""))


def attach(page):
    page.on("console", lambda msg: report["console_errors"].append(f"{page.url} :: {msg.text}") if msg.type == "error" else None)
    page.on("pageerror", lambda error: report["page_errors"].append(f"{page.url} :: {error}"))


def overflow(page, label):
    values = page.evaluate("() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
    if values["sw"] > values["iw"] + 1:
        report["overflow"].append({"page": label, "width": values["iw"], "scrollWidth": values["sw"]})


def shot(page, name):
    path = ARTIFACTS / f"{name}.png"
    page.screenshot(path=str(path), full_page=False)
    report["screenshots"].append(str(path))


PUBLIC = [
    "/", "/pet-information", "/pet-information/labrador-retriever",
    "/pet-information-compare?breed=beagle&breed=pug", "/find-a-pet", "/pet-care-tips",
    "/clinic", "/grooming", "/boarding", "/shop", "/contact", "/login", "/register", "/reviews",
]

with sync_playwright() as p:
    launch_options = {"headless": True, "args": ["--no-sandbox"]}
    if CHROME:
        launch_options["executable_path"] = CHROME
    browser = p.chromium.launch(**launch_options)
    context = browser.new_context(viewport={"width": 1440, "height": 900})
    page = context.new_page()
    attach(page)
    for width in [360, 390, 768, 1024, 1440]:
        page.set_viewport_size({"width": width, "height": 900})
        for path in PUBLIC:
            response = page.goto(BASE + path, wait_until="networkidle")
            if response and response.status >= 400:
                report["checks"].append({"name": f"status {path} @{width}", "ok": False, "detail": response.status})
            if path in {"/", "/pet-information", "/shop"}:
                overflow(page, f"{path} @{width}")
        if width in {390, 1440}:
            page.goto(BASE + "/", wait_until="networkidle")
            shot(page, f"home-{width}")
    # Desktop dropdown navigation opens from the keyboard/click
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(BASE + "/", wait_until="networkidle")
    drop_button = page.locator(".nav-drop-btn").first
    drop_button.click()
    check("desktop navigation dropdown opens", drop_button.get_attribute("aria-expanded") == "true")
    shot(page, "home-dropdown-1440")
    # Mobile menu and dropdown work
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(BASE + "/", wait_until="networkidle")
    page.click(".nav-toggle")
    check("mobile navigation opens", page.locator(".main-nav.open").count() == 1)
    page.locator(".nav-drop-btn").first.click()
    check("mobile navigation dropdown opens", page.locator(".nav-drop-btn").first.get_attribute("aria-expanded") == "true")
    check("mobile dropdown does not overflow", page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1"))
    # Homepage images load
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(BASE + "/", wait_until="networkidle")
    broken = page.evaluate("() => Array.from(document.images).filter(i => i.complete && i.naturalWidth === 0).map(i => i.src)")
    check("homepage has no broken images", len(broken) == 0, broken)
    check("homepage shows breed photo and featured products", page.locator(".hero-photo img").count() >= 2)
    # Breed detail and compare
    page.goto(BASE + "/pet-information/beagle", wait_until="networkidle")
    shot(page, "breed-detail-1440")
    page.goto(BASE + "/pet-information-compare?breed=beagle&breed=pug", wait_until="networkidle")
    shot(page, "breed-compare-1440")
    page.goto(BASE + "/pet-information", wait_until="networkidle")
    shot(page, "breeds-1440")
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(BASE + "/pet-information", wait_until="networkidle")
    shot(page, "breeds-390")

    # Registration
    page.set_viewport_size({"width": 1440, "height": 900})
    page.goto(BASE + "/register", wait_until="networkidle")
    page.fill('input[name="full_name"]', "Browser Tester")
    page.fill('input[name="email"]', "browser.tester@example.test")
    page.fill('input[name="phone"]', "9876543210")
    page.fill('input[name="password"]', "BrowserPass123!")
    page.fill('input[name="confirm_password"]', "BrowserPass123!")
    page.click('form button[type="submit"]')
    page.wait_for_url("**/dashboard")
    check("customer registration reaches dashboard", page.url.endswith("/dashboard"))
    check("welcome notification exists", "Welcome to PET HUB" in page.goto(BASE + "/notifications", wait_until="networkidle").text())

    # Add a pet
    page.goto(BASE + "/pets", wait_until="networkidle")
    form = page.locator('form.form-card').last
    form.locator('input[name="name"]').fill("Milo")
    form.locator('select[name="species"]').select_option("Dog")
    form.locator('input[name="breed"]').fill("Beagle")
    form.locator('input[name="weight_kg"]').fill("11.5")
    form.locator('textarea[name="allergies"]').fill("Chicken")
    form.locator('textarea[name="medical_notes"]').fill("Healthy and active")
    form.locator('button[type="submit"]').click()
    page.wait_for_load_state("networkidle")
    check("pet added with health fields", "Milo" in page.content() and "Chicken" in page.content())

    # Add vaccination record
    page.goto(BASE + "/pet-health", wait_until="networkidle")
    page.fill('#vaccination-form input[name="vaccine_name"]', "Rabies")
    page.fill('#vaccination-form input[name="administered_on"]', TODAY.isoformat())
    page.fill('#vaccination-form input[name="next_due_on"]', (TODAY + timedelta(days=20)).isoformat())
    page.click('#vaccination-form button[type="submit"]')
    page.wait_for_load_state("networkidle")
    check("vaccination record appears on health dashboard", "Rabies" in page.content())
    shot(page, "pet-health-1440")

    # Shop: add to cart, wishlist, checkout
    page.goto(BASE + "/shop", wait_until="networkidle")
    shot(page, "shop-1440")
    product_link = page.locator(".product-card a").first.get_attribute("href")
    if product_link:
        page.goto(BASE + product_link, wait_until="networkidle")
        check("product detail image loads", page.evaluate("() => Array.from(document.querySelectorAll('.product-detail-art img')).every(i => i.complete && i.naturalWidth > 0)"))
        shot(page, "product-detail-1440")
        page.goto(BASE + "/shop", wait_until="networkidle")
    first_card = page.locator(".product-card").first
    product_name = first_card.locator("h3").inner_text().strip()
    first_card.locator('form[action="/wishlist/toggle"] button').click()
    page.wait_for_load_state("networkidle")
    check("wishlist toggle shows in header", page.locator(".nav-count").count() >= 1)
    page.locator(".product-card").first.locator('form[action="/cart/add"] button').click()
    page.wait_for_load_state("networkidle")
    page.goto(BASE + "/cart", wait_until="networkidle")
    page.fill('textarea[name="delivery_address"], input[name="delivery_address"]', "24 Green Paws Avenue, Test City")
    page.locator('form[action="/checkout"] button[type="submit"]').click()
    page.wait_for_load_state("networkidle")
    check("checkout leads to order detail", "/orders/" in page.url, page.url)
    check("order detail shows product and timeline", product_name in page.content() and "Order status timeline" in page.content())
    shot(page, "order-detail-1440")
    check("customer can start order cancellation", page.locator(".cancel-order-form button").count() == 1)
    page.fill(".cancel-order-form textarea[name=\"reason\"]", "Browser check cancellation")
    page.once("dialog", lambda dialog: dialog.accept())
    page.locator(".cancel-order-form button").click()
    page.wait_for_load_state("networkidle")
    check("order cancellation updates detail page", "Cancelled" in page.content() and "Browser check cancellation" in page.content())
    page.goto(BASE + "/orders", wait_until="networkidle")
    shot(page, "orders-1440")

    # General review submission
    page.goto(BASE + "/reviews", wait_until="networkidle")
    review_form = page.locator(".form-card form").last
    review_form.locator('select[name="rating"]').select_option("5")
    review_form.locator('input[name="title"]').fill("Browser check review")
    review_form.locator('textarea[name="body"]').fill("Friendly service and a clear booking process.")
    review_form.locator('button[type="submit"]').click()
    page.wait_for_load_state("networkidle")
    check("review submission shows pending status", "Pending" in page.content())
    shot(page, "reviews-1440")

    # Grooming booking with live slot lookup
    page.goto(BASE + "/grooming-bookings", wait_until="networkidle")
    page.select_option('select[name="pet_id"]', label="Milo")
    page.select_option("#grooming-service", index=1)
    page.select_option('select[name="pet_size"]', "Medium")
    page.select_option("#grooming-provider", index=1)
    page.fill("#grooming-date", BOOKING_DAY.isoformat())
    page.dispatch_event("#grooming-date", "change")
    page.wait_for_function("() => !document.getElementById('grooming-time').disabled", timeout=8000)
    slot_count = page.locator("#grooming-time option").count()
    check("grooming availability API returns slots", slot_count >= 4, slot_count)
    page.select_option("#grooming-time", "09:00")
    page.click('form.form-card button[type="submit"]')
    page.wait_for_load_state("networkidle")
    check("grooming booking created", "09:00" in page.content() and "Pending" in page.content())
    shot(page, "grooming-bookings-1440")

    # Contact form
    page.goto(BASE + "/contact", wait_until="networkidle")
    page.fill('input[name="name"]', "Browser Tester")
    page.fill('input[name="email"]', "browser.tester@example.test")
    page.fill('textarea[name="message"]', "Question about boarding vaccination rules.")
    page.click('form button[type="submit"]')
    page.wait_for_load_state("networkidle")
    check("contact message submitted", "Thank you" in page.content() or "message" in page.content().lower())

    # Admin login and pages
    admin_context = browser.new_context(viewport={"width": 1440, "height": 900})
    admin_page = admin_context.new_page()
    attach(admin_page)
    admin_page.goto(BASE + "/admin/login", wait_until="networkidle")
    admin_page.fill('input[name="email"]', "admin@pethub.test")
    admin_page.fill('input[name="password"]', "AdminPass123!")
    admin_page.click('button[type="submit"]')
    admin_page.wait_for_url("**/admin/**")
    admin_page.goto(BASE + "/admin/", wait_until="networkidle")
    check("admin dashboard charts load", admin_page.evaluate("() => typeof Chart !== 'undefined' && !!document.querySelector('#monthlyOrdersChart')"))
    check("admin dashboard chart renders", admin_page.evaluate("() => { const c = document.getElementById('monthlyOrdersChart'); return !!c && c.width > 0 && c.height > 0; }"))
    shot(admin_page, "admin-dashboard-1440")
    for path in ["/admin/", "/admin/reports", "/admin/messages", "/admin/reviews", "/admin/audit-log",
                 "/admin/products", "/admin/grooming-providers", "/admin/customers", "/admin/orders",
                 "/admin/doctors", "/admin/boarding-facilities", "/admin/business-settings", "/admin/account"]:
        response = admin_page.goto(BASE + path, wait_until="networkidle")
        check(f"admin page {path} loads", response is not None and response.status == 200,
              response.status if response else "no response")
    admin_page.goto(BASE + "/admin/reports", wait_until="networkidle")
    overflow(admin_page, "/admin/reports @1440")
    shot(admin_page, "admin-reports-1440")
    admin_page.set_viewport_size({"width": 390, "height": 844})
    admin_page.goto(BASE + "/admin/", wait_until="networkidle")
    overflow(admin_page, "/admin/ @390")
    shot(admin_page, "admin-dashboard-390")
    admin_page.set_viewport_size({"width": 1440, "height": 900})
    admin_page.goto(BASE + "/admin/messages", wait_until="networkidle")
    check("admin sees contact message", "Question about boarding vaccination rules." in admin_page.content())
    shot(admin_page, "admin-messages-1440")
    admin_page.goto(BASE + "/admin/products", wait_until="networkidle")
    check("admin product form has brand and specifications fields",
          admin_page.locator('input[name="brand"]').count() >= 1 and admin_page.locator('textarea[name="specifications"], input[name="specifications"]').count() >= 1)
    check("admin product form has SKU and discount fields",
          admin_page.locator('input[name="sku"]').count() >= 1 and admin_page.locator('input[name="discount_percent"]').count() >= 1)
    shot(admin_page, "admin-products-1440")
    admin_page.goto(BASE + "/admin/business-settings", wait_until="networkidle")
    check("admin settings has currency and time zone fields",
          admin_page.locator('select[name="currency"]').count() >= 1 and admin_page.locator('input[name="time_zone"]').count() >= 1)
    shot(admin_page, "admin-settings-1440")
    admin_page.goto(BASE + "/admin/reviews", wait_until="networkidle")
    check("admin sees browser review", "Browser check review" in admin_page.content())
    browser.close()

server.shutdown()

import json  # noqa: E402
failed = [item for item in report["checks"] if not item["ok"]]
summary = {
    "checks_total": len(report["checks"]),
    "checks_failed": failed,
    "overflow": report["overflow"],
    "console_errors": report["console_errors"],
    "page_errors": report["page_errors"],
    "screenshots": report["screenshots"],
}
(ROOT / "artifacts" / "browser-report.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
print(json.dumps({k: v for k, v in summary.items() if k != "screenshots"}, indent=2))
print(f"Screenshots: {len(report['screenshots'])} saved to artifacts/screenshots")
