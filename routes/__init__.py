"""Application routes for PET HUB."""

import hashlib
import logging
import re
import secrets
from functools import wraps
from datetime import date, datetime, timedelta
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    Response,
    current_app,
    abort,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from werkzeug.security import check_password_hash, generate_password_hash

from database.business import (
    available_doctor_slots,
    available_grooming_slots,
    boarding_capacity_available,
    create_notification,
    grooming_slot_available,
    login_is_throttled,
    pet_vaccination_status,
    record_login_attempt,
    split_vaccinations,
    upcoming_vaccinations,
    valid_time,
)
from database.content import BREEDS, BREED_BY_SLUG, CARE_ARTICLES, PLACEHOLDER_IMAGE
from database.db import INTEGRITY_ERRORS, get_db, last_insert_id
from services.email import (
    send_email,
    send_welcome_email,
    send_booking_confirmation,
    send_order_confirmation,
    send_booking_cancellation,
)
from services.reminders import business_today, run_reminders
from services.storage import StorageError, upload_pet_image, uploads_available


def effective_price(product):
    """Return the selling price after an optional percentage discount."""
    price = float(product["price"])
    discount = int(product["discount_percent"] or 0) if "discount_percent" in product.keys() else 0
    if discount > 0:
        return round(price * (100 - discount) / 100.0, 2)
    return price


main_bp = Blueprint("main", __name__)

# Health check endpoint for deployment monitoring
@main_bp.route("/health")
def health_check():
    """Health check endpoint for load balancers and monitoring."""
    try:
        # Check database connectivity
        db = get_db()
        db.execute("SELECT 1").fetchone()
        return jsonify({"status": "healthy", "database": "connected"}), 200
    except Exception as e:
        logging.getLogger(__name__).error("Health check failed: %s", e)
        return jsonify({"status": "unhealthy", "database": "disconnected"}), 503


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not session.get("user_id"):
            flash("Please log in to access your account.", "error")
            return redirect(url_for("main.login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def csrf_token():
    token = session.get("csrf_token")
    if not token:
        token = secrets.token_hex(32)
        session["csrf_token"] = token
    return token


def validate_csrf():
    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    return bool(submitted and expected and secrets.compare_digest(submitted, expected))


def owned_pet_id(db, pet_id, user_id):
    if not pet_id:
        return None
    try:
        pet_id = int(pet_id)
    except (TypeError, ValueError):
        return False
    row = db.execute(
        "SELECT id FROM pets WHERE id = ? AND user_id = ?", (pet_id, user_id)
    ).fetchone()
    return pet_id if row else False


def page_argument():
    return max(1, request.args.get("page", 1, type=int) or 1)


def pet_image_upload():
    image = request.files.get("profile_image")
    if not image or not image.filename:
        return None, False, None
    try:
        stored = upload_pet_image(image, current_app.config["PET_UPLOAD_FOLDER"])
    except StorageError as error:
        return None, True, str(error)
    return stored, stored is None, None


def pet_profile_from_form(existing_image=None):
    name = request.form.get("name", "").strip()
    species = request.form.get("species", "").strip().title()
    breed = request.form.get("breed", "").strip()
    age = request.form.get("age_years", "").strip()
    weight = request.form.get("weight_kg", "").strip()
    gender = request.form.get("gender", "").strip().title()
    date_of_birth = request.form.get("date_of_birth", "").strip()
    color = request.form.get("color", "").strip()
    vaccination_info = request.form.get("vaccination_info", "").strip()
    medical_notes = request.form.get("medical_notes", "").strip()
    allergies = request.form.get("allergies", "").strip()
    current_medication = request.form.get("current_medication", "").strip()
    vet_name = request.form.get("vet_name", "").strip()
    vet_phone = request.form.get("vet_phone", "").strip()
    vet_clinic = request.form.get("vet_clinic", "").strip()

    try:
        age_value = int(age) if age else None
        weight_value = float(weight) if weight else None
        birth_date_value = date.fromisoformat(date_of_birth) if date_of_birth else None
    except (TypeError, ValueError):
        return None, "Enter a valid age, weight and date of birth."

    if (
        not name or len(name) > 100 or species not in {"Dog", "Cat", "Bird", "Rabbit", "Other"}
        or gender not in {"", "Female", "Male", "Unknown"}
        or len(breed) > 100 or len(color) > 80
        or len(vaccination_info) > 3000 or len(medical_notes) > 3000
        or len(allergies) > 1000 or len(current_medication) > 1000
        or len(vet_name) > 120 or len(vet_phone) > 40 or len(vet_clinic) > 160
        or (age_value is not None and not 0 <= age_value <= 100)
        or (weight_value is not None and not 0 < weight_value <= 1000)
        or (birth_date_value and birth_date_value > date.today())
    ):
        return None, "Enter valid pet details. Check the species, measurements and profile fields."

    image, invalid_image, storage_error = pet_image_upload()
    if invalid_image:
        return None, storage_error or "The pet photo must be a supported image under 5 MB."

    return {
        "name": name,
        "species": species,
        "breed": breed or None,
        "age_years": age_value,
        "weight_kg": weight_value,
        "gender": gender,
        "date_of_birth": date_of_birth or None,
        "color": color,
        "profile_image": image or existing_image,
        "vaccination_info": vaccination_info,
        "medical_notes": medical_notes,
        "allergies": allergies,
        "current_medication": current_medication,
        "vet_name": vet_name,
        "vet_phone": vet_phone,
        "vet_clinic": vet_clinic,
    }, None


def rate_limit_public(db, action, email=""):
    """Limit public forms to 10 submissions per IP per 15 minutes."""
    remote = request.remote_addr or ""
    cutoff = (
        "attempted_at::timestamptz >= CURRENT_TIMESTAMP - INTERVAL '15 minutes'"
        if getattr(db, "is_postgres", False)
        else "attempted_at >= datetime('now', '-15 minutes')"
    )
    count = db.execute(
        f"SELECT COUNT(*) FROM login_attempts WHERE login_type = ? AND remote_addr = ? AND {cutoff}",
        (f"form:{action}", remote),
    ).fetchone()[0]
    if count >= 10:
        return True
    db.execute(
        "INSERT INTO login_attempts (login_type, email, remote_addr, succeeded) VALUES (?, ?, ?, 0)",
        (f"form:{action}", email[:200], remote),
    )
    db.commit()
    return False


def token_hash(raw):
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def create_auth_token(db, user_id, purpose, hours=24):
    raw = secrets.token_urlsafe(32)
    expires = (datetime.now() + timedelta(hours=hours)).isoformat()
    db.execute(
        "INSERT INTO auth_tokens (user_id, purpose, token_hash, expires_at) VALUES (?, ?, ?, ?)",
        (user_id, purpose, token_hash(raw), expires),
    )
    return raw


def password_problem(password, confirm):
    if len(password) < 8 or len(password) > 128:
        return "Password must contain between 8 and 128 characters."
    if not re.search(r"[A-Z]", password):
        return "Password must contain at least one uppercase letter."
    if not re.search(r"[a-z]", password):
        return "Password must contain at least one lowercase letter."
    if not re.search(r"\d", password):
        return "Password must contain at least one number."
    if not re.search(r"[!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>\/?]", password):
        return "Password must contain at least one special character."
    if password != confirm:
        return "Passwords do not match."
    return None


def safe_next_url(target):
    if not target or "\\" in target or any(ord(char) < 32 for char in target):
        return None
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return None
    return target


CURRENCY_SYMBOLS = {"INR": "\u20b9", "USD": "$", "EUR": "\u20ac", "GBP": "\u00a3", "AUD": "A$", "CAD": "C$"}


def inject_globals():
    cart_count = 0
    wishlist_count = 0
    unread_notifications = 0
    wishlist_ids = set()
    if session.get("user_id"):
        db = get_db()
        cart_count = db.execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM cart_items WHERE user_id = ?",
            (session["user_id"],),
        ).fetchone()[0]
        wishlist_rows = db.execute(
            "SELECT product_id FROM wishlist_items WHERE user_id = ?",
            (session["user_id"],),
        ).fetchall()
        wishlist_ids = {row["product_id"] for row in wishlist_rows}
        wishlist_count = len(wishlist_ids)
        unread_notifications = db.execute(
            "SELECT COUNT(*) FROM notifications WHERE user_id = ? AND is_read = 0",
            (session["user_id"],),
        ).fetchone()[0]
    business_settings = get_db().execute(
        "SELECT * FROM business_settings WHERE id = 1"
    ).fetchone()
    return {
        "csrf_token": csrf_token(),
        "current_user": get_db().execute(
            "SELECT id, full_name, email, phone, email_verified FROM users WHERE id = ?",
            (session.get("user_id"),),
        ).fetchone()
        if session.get("user_id")
        else None,
        "cart_count": cart_count,
        "wishlist_count": wishlist_count,
        "unread_notifications": unread_notifications,
        "business_settings": business_settings,
        "placeholder_image": PLACEHOLDER_IMAGE,
        "csp_nonce": getattr(g, "csp_nonce", ""),
        "wishlist_ids": wishlist_ids,
        "effective_price": effective_price,
        "analytics_site_id": current_app.config.get("ANALYTICS_SITE_ID", ""),
        "currency_symbol": CURRENCY_SYMBOLS.get(
            (business_settings["currency"] if business_settings else "INR") or "INR", "\u20b9"
        ),
    }


@main_bp.route("/")
def home():
    db = get_db()
    featured = db.execute(
        "SELECT p.*, c.name AS category_name FROM products p "
        "LEFT JOIN product_categories c ON c.id = p.category_id "
        "WHERE p.is_featured = 1 AND p.is_active = 1 ORDER BY p.id LIMIT 6"
    ).fetchall()
    categories = db.execute(
        "SELECT name FROM product_categories WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    doctors = db.execute(
        "SELECT * FROM doctors WHERE is_active = 1 ORDER BY full_name LIMIT 4"
    ).fetchall()
    clinic_services = db.execute(
        "SELECT * FROM clinic_services WHERE is_active = 1 ORDER BY name LIMIT 4"
    ).fetchall()
    grooming_services = db.execute(
        "SELECT * FROM grooming_services WHERE is_active = 1 ORDER BY price LIMIT 3"
    ).fetchall()
    facilities = db.execute(
        "SELECT * FROM boarding_facilities WHERE is_active = 1 ORDER BY daily_rate LIMIT 3"
    ).fetchall()
    reviews = db.execute(
        "SELECT r.*, u.full_name AS reviewer FROM reviews r JOIN users u ON u.id = r.user_id "
        "WHERE r.status = 'Approved' ORDER BY r.created_at DESC LIMIT 3"
    ).fetchall()
    return render_template(
        "index.html",
        featured=featured,
        categories=categories,
        doctors=doctors,
        clinic_services=clinic_services,
        grooming_services=grooming_services,
        facilities=facilities,
        reviews=reviews,
        featured_breeds=[breed for breed in BREEDS if breed["category"] == "dogs"][:4]
        + [breed for breed in BREEDS if breed["category"] == "cats"][:4],
        featured_articles=CARE_ARTICLES[:3],
    )


@main_bp.route("/search")
def search():
    query = request.args.get("q", "").strip()
    lowered = query.lower()
    breeds = [
        breed for breed in BREEDS
        if not lowered or lowered in " ".join(
            str(breed.get(key, "")) for key in (
                "name", "category", "origin", "size", "summary", "temperament"
            )
        ).lower()
    ][:6]
    articles = [
        article for article in CARE_ARTICLES
        if not lowered or lowered in (article["title"] + article["summary"] + " ".join(article["paragraphs"])).lower()
    ][:4]
    db = get_db()
    products = []
    if query:
        products = db.execute(
            "SELECT * FROM products WHERE is_active = 1 AND (name LIKE ? OR description LIKE ?) ORDER BY name LIMIT 6",
            (f"%{query}%", f"%{query}%"),
        ).fetchall()
    terms = f"%{query}%" if query else "%"
    clinic_services = db.execute(
        "SELECT * FROM clinic_services WHERE is_active = 1 AND (name LIKE ? OR description LIKE ?) LIMIT 4",
        (terms, terms),
    ).fetchall()
    grooming_services = db.execute(
        "SELECT * FROM grooming_services WHERE is_active = 1 AND (name LIKE ? OR description LIKE ?) LIMIT 4",
        (terms, terms),
    ).fetchall()
    facilities = db.execute(
        "SELECT * FROM boarding_facilities WHERE is_active = 1 AND (name LIKE ? OR description LIKE ?) LIMIT 4",
        (terms, terms),
    ).fetchall()
    return render_template(
        "search.html", query=query, breeds=breeds, articles=articles,
        products=products, clinic_services=clinic_services,
        grooming_services=grooming_services, facilities=facilities,
    )


@main_bp.route("/about")
def about():
    return render_template("about.html")


@main_bp.route("/pet-information")
def pet_information():
    query = request.args.get("q", "").strip().lower()
    category = request.args.get("category", "").strip().lower()
    size = request.args.get("size", "").strip().lower()
    origin = request.args.get("origin", "").strip().lower()
    sort = request.args.get("sort", "name")
    only_favourites = request.args.get("favourites") == "1"
    page = page_argument()
    per_page = 12
    favourites = session.get("favourite_breeds", [])
    pets = list(BREEDS)
    if category:
        pets = [pet for pet in pets if pet["category"] == category]
    if size:
        pets = [pet for pet in pets if pet["size"].lower() == size]
    if origin:
        pets = [pet for pet in pets if pet["origin"].lower() == origin]
    if only_favourites:
        pets = [pet for pet in pets if pet["slug"] in favourites]
    if query:
        pets = [
            pet for pet in pets
            if query in " ".join(str(value) for value in pet.values()).lower()
        ]

    order_funcs = {
        "name": lambda p: p["name"].lower(),
        "category": lambda p: (p["category"], p["name"].lower()),
        "size": lambda p: (p["size"], p["name"].lower()),
        "lifespan": lambda p: (p["lifespan"], p["name"].lower()),
    }
    pets.sort(key=order_funcs.get(sort, order_funcs["name"]))

    total = len(pets)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page
    pets = pets[offset:offset + per_page]
    sizes = sorted({breed["size"] for breed in BREEDS})
    origins = sorted({breed["origin"] for breed in BREEDS})
    return render_template(
        "pet_information.html", pets=pets, query=query, category=category,
        size=size, origin=origin, sort=sort, page=page,
        total_pages=total_pages, total=total, sizes=sizes, origins=origins,
        favourites=favourites, only_favourites=only_favourites,
    )


@main_bp.route("/pet-information/<slug>")
def breed_detail(slug):
    breed = BREED_BY_SLUG.get(slug)
    if not breed:
        abort(404)
    related = [
        item for item in BREEDS
        if item["category"] == breed["category"] and item["slug"] != slug
    ][:3]
    favourites = session.get("favourite_breeds", [])
    return render_template(
        "breed_detail.html", breed=breed, related=related,
        is_favourite=slug in favourites,
    )


@main_bp.route("/pet-information/<slug>/favourite", methods=["POST"])
def toggle_favourite(slug):
    if not validate_csrf():
        abort(403)
    if slug not in BREED_BY_SLUG:
        abort(404)
    favourites = list(session.get("favourite_breeds", []))
    if slug in favourites:
        favourites.remove(slug)
        flash("Breed removed from favourites.", "success")
    else:
        favourites.append(slug)
        flash("Breed added to favourites.", "success")
    session["favourite_breeds"] = favourites
    return redirect(request.form.get("next") or url_for("main.breed_detail", slug=slug))


@main_bp.route("/pet-information-compare")
def compare_breeds():
    slugs = request.args.getlist("breed")
    if len(slugs) > 4:
        slugs = slugs[:4]
    selected = [BREED_BY_SLUG[slug] for slug in slugs if slug in BREED_BY_SLUG]
    return render_template(
        "breed_compare.html", selected=selected, all_breeds=BREEDS,
    )


@main_bp.route("/pet-care-tips")
def care_tips():
    query = request.args.get("q", "").strip().lower()
    category = request.args.get("category", "").strip().lower()
    sort = request.args.get("sort", "title")
    page = page_argument()
    per_page = 12
    tips = list(CARE_ARTICLES)
    categories = sorted({
        tip["category"].lower().replace(" ", "-") for tip in CARE_ARTICLES
    })
    if category:
        tips = [tip for tip in tips if tip["category"].lower().replace(" ", "-") == category]
    if query:
        tips = [
            tip for tip in tips
            if query in (tip["title"] + tip["summary"] + " ".join(tip["paragraphs"])).lower()
        ]

    order_funcs = {
        "title": lambda t: t["title"].lower(),
        "category": lambda t: (t["category"], t["title"].lower()),
    }
    tips.sort(key=order_funcs.get(sort, order_funcs["title"]))

    total = len(tips)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page
    tips = tips[offset:offset + per_page]

    return render_template(
        "care_tips.html", tips=tips, categories=categories, query=query,
        category=category, sort=sort, page=page,
        total_pages=total_pages, total=total
    )


@main_bp.route("/pet-care-tips/<slug>")
def care_article(slug):
    article = next((item for item in CARE_ARTICLES if item["slug"] == slug), None)
    if not article:
        abort(404)
    related = [item for item in CARE_ARTICLES if item["slug"] != slug][:3]
    return render_template("care_article.html", article=article, related=related)


@main_bp.route("/clinic")
def clinic():
    query = request.args.get("q", "").strip().lower()
    sort = request.args.get("sort", "name")
    page = page_argument()
    per_page = 12
    db = get_db()
    base_sql = "FROM clinic_services WHERE is_active = 1"
    params = []
    if query:
        base_sql += " AND (name LIKE ? OR description LIKE ?)"
        params += [f"%{query}%", f"%{query}%"]
    order_clauses = {
        "name": "name ASC",
        "price_asc": "consultation_fee ASC",
        "price_desc": "consultation_fee DESC",
    }
    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT * " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["name"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    services = db.execute(sql, params).fetchall()
    doctors = db.execute(
        "SELECT * FROM doctors WHERE is_active = 1 ORDER BY full_name"
    ).fetchall() if not query else []
    return render_template(
        "service.html", service="clinic", services=services, doctors=doctors,
        query=query, sort=sort, page=page, total_pages=total_pages, total=total
    )


@main_bp.route("/clinic/doctors/<int:doctor_id>")
def doctor_profile(doctor_id):
    db = get_db()
    doctor = db.execute(
        "SELECT * FROM doctors WHERE id = ? AND is_active = 1", (doctor_id,)
    ).fetchone()
    if not doctor:
        abort(404)
    availability = db.execute(
        "SELECT * FROM doctor_availability WHERE doctor_id = ? AND is_active = 1 "
        "ORDER BY weekday, opens_at",
        (doctor_id,),
    ).fetchall()
    weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    services = db.execute(
        "SELECT * FROM clinic_services WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    return render_template(
        "doctor_profile.html", doctor=doctor, availability=availability,
        weekdays=weekdays, services=services,
    )


@main_bp.route("/grooming")
def grooming():
    query = request.args.get("q", "").strip().lower()
    sort = request.args.get("sort", "name")
    page = page_argument()
    per_page = 12
    db = get_db()
    base_sql = "FROM grooming_services WHERE is_active = 1"
    params = []
    if query:
        base_sql += " AND (name LIKE ? OR description LIKE ?)"
        params += [f"%{query}%", f"%{query}%"]
    order_clauses = {
        "name": "name ASC",
        "price_asc": "price ASC",
        "price_desc": "price DESC",
        "duration": "duration_minutes ASC",
    }
    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT * " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["name"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    services = db.execute(sql, params).fetchall()
    return render_template(
        "service.html", service="grooming", services=services,
        query=query, sort=sort, page=page, total_pages=total_pages, total=total
    )


@main_bp.route("/boarding")
def boarding():
    query = request.args.get("q", "").strip().lower()
    sort = request.args.get("sort", "name")
    page = page_argument()
    per_page = 12
    db = get_db()
    base_sql = "FROM boarding_facilities WHERE is_active = 1"
    params = []
    if query:
        base_sql += " AND (name LIKE ? OR accommodation_type LIKE ? OR description LIKE ?)"
        params += [f"%{query}%", f"%{query}%", f"%{query}%"]
    order_clauses = {
        "name": "name ASC",
        "price_asc": "daily_rate ASC",
        "price_desc": "daily_rate DESC",
        "capacity": "capacity DESC",
    }
    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT * " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["name"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    facilities = db.execute(sql, params).fetchall()
    return render_template(
        "service.html", service="boarding", facilities=facilities,
        query=query, sort=sort, page=page, total_pages=total_pages, total=total
    )


@main_bp.route("/shop")
def shop():
    query = request.args.get("q", "").strip()
    category = request.args.get("category", "").strip()
    sort = request.args.get("sort", "featured")
    min_price = request.args.get("min_price", "").strip()
    max_price = request.args.get("max_price", "").strip()
    page = page_argument()
    per_page = 12
    db = get_db()

    base_sql = """
        FROM products p
        JOIN product_categories c ON c.id = p.category_id
        WHERE p.is_active = 1 AND c.is_active = 1
    """
    params = []
    if query:
        base_sql += " AND (p.name LIKE ? OR p.description LIKE ? OR p.brand LIKE ?)"
        params += [f"%{query}%", f"%{query}%", f"%{query}%"]
    if category:
        base_sql += " AND c.name = ?"
        params.append(category)
    try:
        if min_price:
            base_sql += " AND p.price >= ?"
            params.append(float(min_price))
    except ValueError:
        min_price = ""
    try:
        if max_price:
            base_sql += " AND p.price <= ?"
            params.append(float(max_price))
    except ValueError:
        max_price = ""

    order_clauses = {
        "featured": "p.is_featured DESC, p.name",
        "name_asc": "p.name ASC",
        "name_desc": "p.name DESC",
        "price_asc": "p.price ASC",
        "price_desc": "p.price DESC",
        "newest": "p.id DESC",
    }

    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT p.* " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["featured"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    products = db.execute(sql, params).fetchall()

    categories = db.execute(
        "SELECT name AS category FROM product_categories WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    return render_template(
        "shop.html",
        products=products,
        categories=categories,
        query=query,
        category=category,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
        min_price=min_price,
        max_price=max_price,
    )


@main_bp.route("/products/<int:product_id>")
def product_detail(product_id):
    product = get_db().execute(
        """
        SELECT p.* FROM products p
        JOIN product_categories c ON c.id = p.category_id
        WHERE p.id = ? AND p.is_active = 1 AND c.is_active = 1
        """,
        (product_id,),
    ).fetchone()
    if not product:
        abort(404)
    in_wishlist = False
    if session.get("user_id"):
        in_wishlist = get_db().execute(
            "SELECT 1 FROM wishlist_items WHERE user_id = ? AND product_id = ?",
            (session["user_id"], product_id),
        ).fetchone() is not None
    gallery = get_db().execute(
        "SELECT * FROM product_images WHERE product_id = ? ORDER BY id", (product_id,)
    ).fetchall()
    related = get_db().execute(
        """
        SELECT p.* FROM products p JOIN product_categories c ON c.id = p.category_id
        WHERE p.category_id = ? AND p.id != ? AND p.is_active = 1 AND c.is_active = 1
        ORDER BY p.is_featured DESC, p.name LIMIT 4
        """,
        (product["category_id"], product_id),
    ).fetchall()
    return render_template(
        "product_detail.html", product=product, in_wishlist=in_wishlist,
        gallery=gallery, related=related,
    )


@main_bp.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        # Honeypot: real users leave this field empty.
        if request.form.get("website", "").strip():
            flash("Thank you. Your message has been received.", "success")
            return redirect(url_for("main.contact"))
        db = get_db()
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        subject = request.form.get("subject", "").strip()
        message = request.form.get("message", "").strip()
        if rate_limit_public(db, "contact", email):
            flash("Too many messages. Please wait a few minutes and try again.", "error")
            return render_template("contact.html"), 429
        if (
            len(name) < 2 or len(name) > 120
            or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email) or len(email) > 200
            or len(phone) > 40 or len(subject) > 160
            or len(message) < 10 or len(message) > 5000
        ):
            flash("Please enter your name, a valid email, and a message of at least 10 characters.", "error")
        else:
            db.execute(
                "INSERT INTO contact_messages (name, email, phone, subject, message) VALUES (?, ?, ?, ?, ?)",
                (name, email, phone, subject, message),
            )
            db.commit()
            flash("Thank you. Your message has been received.", "success")
            return redirect(url_for("main.contact"))
    return render_template("contact.html")


@main_bp.route("/register", methods=["GET", "POST"])
def register():
    if session.get("user_id"):
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        phone = request.form.get("phone", "").strip()
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        db = get_db()
        mail_configured = bool(
            current_app.config.get("MAIL_SERVER")
            and not current_app.config.get("MAIL_SUPPRESS_SEND")
        )
        problem = password_problem(password, confirm)
        if len(full_name) < 2 or len(full_name) > 120:
            flash("Enter your full name.", "error")
        elif not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email) or len(email) > 200:
            flash("Enter a valid email address.", "error")
        elif len(phone) < 7 or len(phone) > 40:
            flash("Enter a valid phone number.", "error")
        elif problem:
            flash(problem, "error")
        elif db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
            flash("An account with this email already exists.", "error")
        elif rate_limit_public(db, "register", email):
            flash("Too many registration attempts. Please wait a few minutes and try again.", "error")
        else:
            try:
                cursor = db.execute(
                    "INSERT INTO users (full_name, email, phone, password_hash, email_verified) VALUES (?, ?, ?, ?, ?)",
                    (full_name, email, phone, generate_password_hash(password), 0 if mail_configured else 1),
                )
                user_id = last_insert_id(db, cursor)
                create_notification(
                    db, user_id, "Welcome to PET HUB",
                    "Your account is ready. Add a pet profile to keep health records organised.",
                    "/pets",
                )
                verification = None
                if mail_configured:
                    verification = create_auth_token(db, user_id, "verify", hours=48)
                db.commit()
            except INTEGRITY_ERRORS:
                db.rollback()
                flash("An account with this email already exists.", "error")
                return render_template("auth.html", mode="register")
            if verification:
                link = url_for("main.verify_email", token=verification, _external=True)
                send_email(email, "Verify your PET HUB email", f"Confirm your email: {link}")
            session.clear()
            session["user_id"] = user_id
            session["csrf_token"] = csrf_token()
            session.permanent = True
            flash("Welcome to PET HUB. Your account is ready.", "success")
            try:
                send_welcome_email(email, full_name)
            except Exception:
                pass
            return redirect(url_for("main.dashboard"))
    return render_template("auth.html", mode="register")


@main_bp.route("/login", methods=["GET", "POST"])
def login():
    if session.get("user_id"):
        return redirect(url_for("main.dashboard"))
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        db = get_db()
        remote_addr = request.remote_addr or ""
        if login_is_throttled(db, "customer", email, remote_addr):
            flash("Too many login attempts. Try again in 15 minutes.", "error")
            return render_template("auth.html", mode="login"), 429
        user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
        valid_credentials = bool(
            user and check_password_hash(user["password_hash"], password)
        )
        record_login_attempt(db, "customer", email, remote_addr, valid_credentials)
        if not valid_credentials:
            flash("Email or password is incorrect.", "error")
        else:
            session.clear()
            session["user_id"] = user["id"]
            session["csrf_token"] = csrf_token()
            session.permanent = True
            flash("You are now logged in.", "success")
            next_url = safe_next_url(request.args.get("next"))
            return redirect(next_url or url_for("main.dashboard"))
    return render_template("auth.html", mode="login")


@main_bp.route("/logout", methods=["POST"])
@login_required
def logout():
    if not validate_csrf():
        abort(403)
    session.clear()
    flash("You have been logged out.", "success")
    return redirect(url_for("main.home"))


@main_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        email = request.form.get("email", "").strip().lower()
        db = get_db()
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            flash("Enter a valid email address.", "error")
        elif rate_limit_public(db, "forgot", email):
            flash("Too many requests. Try again later.", "error")
            return render_template("auth.html", mode="forgot"), 429
        else:
            user = db.execute("SELECT id, full_name FROM users WHERE email = ?", (email,)).fetchone()
            if user:
                raw = create_auth_token(db, user["id"], "reset", hours=1)
                db.commit()
                link = url_for("main.reset_password", token=raw, _external=True)
                send_email(email, "Reset your PET HUB password", f"Reset your password using this link (valid for 1 hour): {link}")
                if current_app.testing:
                    flash(f"Test reset link: {link}", "info")
            flash("If that email is registered, a password reset link has been sent.", "success")
            return redirect(url_for("main.login"))
    return render_template("auth.html", mode="forgot")


@main_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    db = get_db()
    record = db.execute(
        """
        SELECT * FROM auth_tokens
        WHERE token_hash = ? AND purpose = 'reset' AND used = 0 AND expires_at >= ?
        """,
        (token_hash(token), datetime.now().isoformat()),
    ).fetchone()
    if not record:
        flash("That reset link is invalid or has expired.", "error")
        return redirect(url_for("main.forgot_password"))
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        password = request.form.get("password", "")
        confirm = request.form.get("confirm_password", "")
        problem = password_problem(password, confirm)
        if problem:
            flash(problem, "error")
        else:
            db.execute(
                "UPDATE users SET password_hash = ? WHERE id = ?",
                (generate_password_hash(password), record["user_id"]),
            )
            db.execute("UPDATE auth_tokens SET used = 1 WHERE id = ?", (record["id"],))
            create_notification(
                db, record["user_id"], "Password changed",
                "Your PET HUB password was reset. Contact support if this was not you.",
                "/profile",
            )
            db.commit()
            flash("Your password has been reset. Please log in.", "success")
            return redirect(url_for("main.login"))
    return render_template("auth.html", mode="reset", reset_token=token)


@main_bp.route("/verify-email/<token>")
def verify_email(token):
    db = get_db()
    record = db.execute(
        """
        SELECT * FROM auth_tokens
        WHERE token_hash = ? AND purpose = 'verify' AND used = 0 AND expires_at >= ?
        """,
        (token_hash(token), datetime.now().isoformat()),
    ).fetchone()
    if not record:
        flash("That verification link is invalid or has expired.", "error")
    else:
        db.execute("UPDATE users SET email_verified = 1 WHERE id = ?", (record["user_id"],))
        db.execute("UPDATE auth_tokens SET used = 1 WHERE id = ?", (record["id"],))
        db.commit()
        flash("Your email address is verified.", "success")
    return redirect(url_for("main.dashboard") if session.get("user_id") else url_for("main.login"))


@main_bp.route("/dashboard")
@login_required
def dashboard():
    user_id = session["user_id"]
    db = get_db()
    pet_count = db.execute("SELECT COUNT(*) FROM pets WHERE user_id = ?", (user_id,)).fetchone()[0]
    appointments = db.execute(
        "SELECT a.*, p.name AS pet_name, d.full_name AS doctor_name FROM appointments a "
        "LEFT JOIN pets p ON p.id = a.pet_id LEFT JOIN doctors d ON d.id = a.doctor_id "
        "WHERE a.user_id = ? ORDER BY a.appointment_date DESC, a.appointment_time DESC LIMIT 5",
        (user_id,),
    ).fetchall()
    upcoming_appointments = db.execute(
        """
        SELECT a.*, p.name AS pet_name, d.full_name AS doctor_name FROM appointments a
        LEFT JOIN pets p ON p.id = a.pet_id LEFT JOIN doctors d ON d.id = a.doctor_id
        WHERE a.user_id = ? AND a.appointment_date >= ? AND a.status IN ('Pending', 'Confirmed')
        ORDER BY a.appointment_date, a.appointment_time
        """,
        (user_id, date.today().isoformat()),
    ).fetchall()
    grooming = db.execute(
        "SELECT g.*, p.name AS pet_name, pr.full_name AS provider_name FROM grooming_bookings g "
        "LEFT JOIN pets p ON p.id = g.pet_id LEFT JOIN grooming_providers pr ON pr.id = g.provider_id "
        "WHERE g.user_id = ? ORDER BY g.booking_date DESC LIMIT 5",
        (user_id,),
    ).fetchall()
    boarding = db.execute(
        "SELECT b.*, p.name AS pet_name, f.name AS facility_name FROM boarding_reservations b "
        "LEFT JOIN pets p ON p.id = b.pet_id LEFT JOIN boarding_facilities f ON f.id = b.facility_id "
        "WHERE b.user_id = ? ORDER BY b.check_in DESC LIMIT 5",
        (user_id,),
    ).fetchall()
    orders = db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC LIMIT 5", (user_id,)).fetchall()
    notifications = db.execute(
        "SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at DESC LIMIT 5",
        (user_id,),
    ).fetchall()
    vaccinations = upcoming_vaccinations(db, user_id)
    wishlist_count = db.execute(
        "SELECT COUNT(*) FROM wishlist_items WHERE user_id = ?", (user_id,)
    ).fetchone()[0]
    return render_template(
        "dashboard.html", pet_count=pet_count, appointments=appointments,
        upcoming_appointments=upcoming_appointments, grooming=grooming,
        boarding=boarding, orders=orders, notifications=notifications,
        vaccinations=vaccinations, wishlist_count=wishlist_count,
    )


@main_bp.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    db = get_db()
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        full_name = request.form.get("full_name", "").strip()
        phone = request.form.get("phone", "").strip()
        email = request.form.get("email", "").strip().lower()
        if len(full_name) < 2 or len(phone) < 7 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            flash("Please provide a valid name, email and phone number.", "error")
        else:
            try:
                db.execute("UPDATE users SET full_name = ?, email = ?, phone = ? WHERE id = ?", (full_name, email, phone, session["user_id"]))
                db.commit()
                flash("Profile updated.", "success")
            except INTEGRITY_ERRORS:
                db.rollback()
                flash("That email address is already in use.", "error")
    user = db.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    return render_template("profile.html", user=user)


@main_bp.route("/pets", methods=["GET", "POST"])
@login_required
def pets():
    db = get_db()
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        action = request.form.get("action")
        if action == "delete":
            db.execute("DELETE FROM pets WHERE id = ? AND user_id = ?", (request.form.get("pet_id"), session["user_id"]))
            db.commit()
            flash("Pet removed.", "success")
        elif action == "edit":
            pet_id = owned_pet_id(db, request.form.get("pet_id"), session["user_id"])
            if pet_id is False:
                flash("Pet not found in your account.", "error")
            else:
                existing = db.execute(
                    "SELECT profile_image FROM pets WHERE id = ? AND user_id = ?",
                    (pet_id, session["user_id"]),
                ).fetchone()
                profile, error = pet_profile_from_form(existing["profile_image"])
                if error:
                    flash(error, "error")
                else:
                    db.execute(
                        """
                        UPDATE pets SET name = ?, species = ?, breed = ?, age_years = ?,
                            weight_kg = ?, gender = ?, date_of_birth = ?, color = ?,
                            profile_image = ?, vaccination_info = ?, medical_notes = ?,
                            allergies = ?, current_medication = ?, vet_name = ?,
                            vet_phone = ?, vet_clinic = ?
                        WHERE id = ? AND user_id = ?
                        """,
                        (
                            profile["name"], profile["species"], profile["breed"],
                            profile["age_years"], profile["weight_kg"], profile["gender"],
                            profile["date_of_birth"], profile["color"], profile["profile_image"],
                            profile["vaccination_info"], profile["medical_notes"],
                            profile["allergies"], profile["current_medication"],
                            profile["vet_name"], profile["vet_phone"], profile["vet_clinic"],
                            pet_id, session["user_id"],
                        ),
                    )
                    db.commit()
                    flash("Pet profile updated.", "success")
        else:
            profile, error = pet_profile_from_form()
            if error:
                flash(error, "error")
            else:
                db.execute(
                    """
                    INSERT INTO pets (
                        user_id, name, species, breed, age_years, weight_kg, gender,
                        date_of_birth, color, profile_image, vaccination_info, medical_notes,
                        allergies, current_medication, vet_name, vet_phone, vet_clinic
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session["user_id"], profile["name"], profile["species"],
                        profile["breed"], profile["age_years"], profile["weight_kg"],
                        profile["gender"], profile["date_of_birth"], profile["color"],
                        profile["profile_image"], profile["vaccination_info"],
                        profile["medical_notes"], profile["allergies"],
                        profile["current_medication"], profile["vet_name"],
                        profile["vet_phone"], profile["vet_clinic"],
                    ),
                )
                db.commit()
                flash("Pet added to your profile.", "success")
    pets_list = db.execute("SELECT * FROM pets WHERE user_id = ? ORDER BY name", (session["user_id"],)).fetchall()
    vaccination_rows = {}
    if pets_list:
        for row in get_db().execute(
            """
            SELECT v.* FROM pet_vaccinations v JOIN pets p ON p.id = v.pet_id
            WHERE p.user_id = ? ORDER BY v.next_due_on
            """,
            (session["user_id"],),
        ).fetchall():
            vaccination_rows.setdefault(row["pet_id"], []).append(row)
    return render_template(
        "pets.html", pets=pets_list, vaccination_rows=vaccination_rows,
        uploads_available=uploads_available(),
    )


@main_bp.route("/pets/<int:pet_id>/photo")
@login_required
def pet_photo(pet_id):
    pet = get_db().execute(
        "SELECT profile_image FROM pets WHERE id = ? AND user_id = ?",
        (pet_id, session["user_id"]),
    ).fetchone()
    if not pet or not pet["profile_image"]:
        abort(404)
    if pet["profile_image"].startswith("https://"):
        return redirect(pet["profile_image"])
    response = send_from_directory(
        current_app.config["PET_UPLOAD_FOLDER"], pet["profile_image"]
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


@main_bp.route("/pet-health")
@login_required
def pet_health():
    db = get_db()
    user_id = session["user_id"]
    pets = db.execute("SELECT * FROM pets WHERE user_id = ? ORDER BY name", (user_id,)).fetchall()
    vaccinations = db.execute(
        """
        SELECT v.*, p.name AS pet_name FROM pet_vaccinations v
        JOIN pets p ON p.id = v.pet_id WHERE p.user_id = ?
        ORDER BY (v.next_due_on IS NULL), v.next_due_on, p.name
        """,
        (user_id,),
    ).fetchall()
    reminders = upcoming_vaccinations(db, user_id)
    appointments = db.execute(
        """
        SELECT a.*, p.name AS pet_name, d.full_name AS doctor_name FROM appointments a
        LEFT JOIN pets p ON p.id = a.pet_id LEFT JOIN doctors d ON d.id = a.doctor_id
        WHERE a.user_id = ? AND a.appointment_date >= ? AND a.status IN ('Pending', 'Confirmed')
        ORDER BY a.appointment_date, a.appointment_time
        """,
        (user_id, date.today().isoformat()),
    ).fetchall()
    return render_template(
        "pet_health.html", pets=pets, vaccinations=vaccinations,
        reminders=reminders, appointments=appointments, today=date.today().isoformat(),
    )


@main_bp.route("/pets/<int:pet_id>/vaccinations", methods=["POST"])
@login_required
def pet_vaccinations(pet_id):
    if not validate_csrf():
        abort(403)
    db = get_db()
    pet = db.execute(
        "SELECT id FROM pets WHERE id = ? AND user_id = ?", (pet_id, session["user_id"])
    ).fetchone()
    if not pet:
        abort(404)
    action = request.form.get("action", "add")
    if action == "delete":
        try:
            vaccination_id = int(request.form.get("vaccination_id", ""))
        except ValueError:
            vaccination_id = 0
        db.execute(
            "DELETE FROM pet_vaccinations WHERE id = ? AND pet_id = ?",
            (vaccination_id, pet_id),
        )
        db.commit()
        flash("Vaccination record removed.", "success")
    else:
        name = request.form.get("vaccine_name", "").strip()
        administered = request.form.get("administered_on", "").strip()
        next_due = request.form.get("next_due_on", "").strip()
        notes = request.form.get("notes", "").strip()
        try:
            if administered:
                date.fromisoformat(administered)
            if next_due:
                date.fromisoformat(next_due)
        except ValueError:
            flash("Enter valid vaccination dates.", "error")
            return redirect(url_for("main.pet_health"))
        if not name or len(name) > 120 or len(notes) > 1000:
            flash("Enter a vaccine name and keep notes under 1000 characters.", "error")
        else:
            db.execute(
                """
                INSERT INTO pet_vaccinations
                    (pet_id, vaccine_name, administered_on, next_due_on, notes)
                VALUES (?, ?, ?, ?, ?)
                """,
                (pet_id, name, administered or None, next_due or None, notes),
            )
            db.commit()
            flash("Vaccination record added.", "success")
    return redirect(url_for("main.pet_health"))


@main_bp.route("/clinic-appointments", methods=["GET", "POST"])
@login_required
def clinic_appointments():
    db = get_db()
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        pet_id = owned_pet_id(db, request.form.get("pet_id"), session["user_id"])
        doctor_id = request.form.get("doctor_id", "").strip()
        service_id = request.form.get("clinic_service_id", "").strip()
        appointment_date = request.form.get("appointment_date", "").strip()
        appointment_time = request.form.get("appointment_time", "").strip()
        notes = request.form.get("notes", "").strip()
        try:
            doctor_id = int(doctor_id)
            service_id = int(service_id)
        except ValueError:
            doctor_id = service_id = 0
        try:
            valid_date = date.fromisoformat(appointment_date) >= date.today()
        except ValueError:
            valid_date = False
        doctor = db.execute(
            "SELECT id FROM doctors WHERE id = ? AND is_active = 1", (doctor_id,)
        ).fetchone()
        service = db.execute(
            "SELECT * FROM clinic_services WHERE id = ? AND is_active = 1",
            (service_id,),
        ).fetchone()
        if pet_id is False:
            flash("Select one of your own pets.", "error")
        elif not doctor or not service:
            flash("Select an available doctor and clinic service.", "error")
        elif not valid_date or not valid_time(appointment_time):
            flash("Choose a future date and valid appointment time.", "error")
        else:
            db.execute("BEGIN IMMEDIATE")
            current_selection = db.execute(
                """
                SELECT d.id AS doctor_id, d.full_name AS doctor_name, s.id AS service_id
                FROM doctors d CROSS JOIN clinic_services s
                WHERE d.id = ? AND d.is_active = 1
                  AND s.id = ? AND s.is_active = 1
                """,
                (doctor_id, service_id),
            ).fetchone()
            slots = available_doctor_slots(db, doctor_id, appointment_date)
            if not current_selection:
                db.rollback()
                flash("That doctor or clinic service is no longer available.", "error")
            elif appointment_time not in slots:
                db.rollback()
                flash("That doctor is unavailable at the selected time.", "error")
            else:
                service = db.execute(
                    "SELECT * FROM clinic_services WHERE id = ?", (service_id,)
                ).fetchone()
                try:
                    db.execute(
                        """
                        INSERT INTO appointments
                            (user_id, pet_id, service_type, appointment_date,
                             appointment_time, notes, doctor_id, clinic_service_id,
                             fee_at_booking)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session["user_id"], pet_id, service["name"],
                            appointment_date, appointment_time, notes, doctor_id,
                            service_id, service["consultation_fee"],
                        ),
                    )
                    create_notification(
                        db, session["user_id"], "Clinic appointment requested",
                        f"{service['name']} on {appointment_date} at {appointment_time} with {current_selection['doctor_name']}.",
                        "/clinic-appointments",
                    )
                    db.commit()
                    flash("Clinic appointment requested.", "success")
                    # Send booking confirmation email (non-blocking)
                    try:
                        user = db.execute("SELECT full_name, email FROM users WHERE id = ?", (session["user_id"],)).fetchone()
                        if user:
                            send_booking_confirmation(
                                user["email"],
                                user["full_name"],
                                "appointment",
                                {
                                    "Service": service["name"],
                                    "Date": appointment_date,
                                    "Time": appointment_time,
                                    "Doctor": doctor["full_name"] if doctor else "To be assigned",
                                    "Pet": pet_id,
                                }
                            )
                    except Exception:
                        pass
                except INTEGRITY_ERRORS:
                    db.rollback()
                    flash("That doctor’s time slot was just booked. Select another.", "error")
    pets_list = db.execute("SELECT * FROM pets WHERE user_id = ?", (session["user_id"],)).fetchall()
    appointments = db.execute(
        """
        SELECT a.*, p.name AS pet_name, d.full_name AS doctor_name
        FROM appointments a
        LEFT JOIN pets p ON p.id = a.pet_id
        LEFT JOIN doctors d ON d.id = a.doctor_id
        WHERE a.user_id = ? ORDER BY a.appointment_date DESC, a.appointment_time
        """,
        (session["user_id"],),
    ).fetchall()
    doctors = db.execute(
        "SELECT id, full_name, specialty FROM doctors WHERE is_active = 1 ORDER BY full_name"
    ).fetchall()
    services = db.execute(
        "SELECT id, name, consultation_fee FROM clinic_services WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    return render_template(
        "appointments.html", pets=pets_list, appointments=appointments,
        doctors=doctors, services=services,
    )


@main_bp.route("/clinic-availability")
@login_required
def clinic_availability():
    doctor_id = request.args.get("doctor_id", "")
    appointment_date = request.args.get("date", "")
    doctor = get_db().execute(
        "SELECT id FROM doctors WHERE id = ? AND is_active = 1", (doctor_id,)
    ).fetchone()
    if not doctor or not appointment_date:
        return {"slots": []}
    return {"slots": available_doctor_slots(get_db(), doctor["id"], appointment_date)}


@main_bp.route("/grooming-bookings", methods=["GET", "POST"])
@login_required
def grooming_bookings():
    db = get_db()
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        pet_id = owned_pet_id(db, request.form.get("pet_id"), session["user_id"])
        service_id = request.form.get("grooming_service_id", "").strip()
        booking_date = request.form.get("booking_date", "").strip()
        booking_time = request.form.get("booking_time", "").strip()
        provider_raw = request.form.get("provider_id", "").strip()
        pet_size = request.form.get("pet_size", "").strip()
        try:
            service_id = int(service_id)
            provider_id = int(provider_raw) if provider_raw else None
        except ValueError:
            service_id = 0
            provider_id = None
        service = db.execute(
            "SELECT * FROM grooming_services WHERE id = ? AND is_active = 1",
            (service_id,),
        ).fetchone()
        try:
            valid_date = date.fromisoformat(booking_date) >= date.today()
        except ValueError:
            valid_date = False
        active_provider_count = db.execute(
            "SELECT COUNT(*) FROM grooming_providers WHERE is_active = 1"
        ).fetchone()[0]
        if pet_id is False:
            flash("Select one of your own pets.", "error")
        elif not service:
            flash("Select an available grooming package.", "error")
        elif not valid_date or not valid_time(booking_time):
            flash("Choose a future date and valid booking time.", "error")
        elif active_provider_count and not provider_id:
            flash("Select an available grooming provider.", "error")
        else:
            db.execute("BEGIN IMMEDIATE")
            service = db.execute(
                "SELECT * FROM grooming_services WHERE id = ? AND is_active = 1",
                (service_id,),
            ).fetchone()
            provider = None
            if provider_id:
                provider = db.execute(
                    "SELECT * FROM grooming_providers WHERE id = ? AND is_active = 1",
                    (provider_id,),
                ).fetchone()
            if not service:
                db.rollback()
                flash("That grooming package is no longer available.", "error")
            elif provider_id and not provider:
                db.rollback()
                flash("That grooming provider is not available.", "error")
            elif provider and not grooming_slot_available(
                db, provider_id, booking_date, booking_time, service["duration_minutes"]
            ):
                db.rollback()
                flash("That grooming time slot is not available. Choose another slot.", "error")
            else:
                start_minutes = int(booking_time[:2]) * 60 + int(booking_time[3:5])
                end_minutes = start_minutes + service["duration_minutes"]
                end_time = f"{end_minutes // 60:02d}:{end_minutes % 60:02d}"
                try:
                    db.execute(
                        """
                        INSERT INTO grooming_bookings
                            (user_id, pet_id, package, booking_date, booking_time,
                             grooming_service_id, price_at_booking, provider_id,
                             pet_size, booking_end_time)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            session["user_id"], pet_id, service["name"], booking_date,
                            booking_time, service_id, service["price"], provider_id,
                            pet_size[:40], end_time,
                        ),
                    )
                    create_notification(
                        db, session["user_id"], "Grooming booking requested",
                        f"{service['name']} on {booking_date} at {booking_time}.",
                        "/grooming-bookings",
                    )
                    db.commit()
                except INTEGRITY_ERRORS:
                    db.rollback()
                    flash("That grooming time slot was just booked. Choose another slot.", "error")
                    return redirect(url_for("main.grooming_bookings"))
                flash("Grooming booking requested.", "success")
                # Send booking confirmation email (non-blocking)
                try:
                    user = db.execute("SELECT full_name, email FROM users WHERE id = ?", (session["user_id"],)).fetchone()
                    if user:
                        send_booking_confirmation(
                            user["email"],
                            user["full_name"],
                            "grooming",
                            {
                                "Package": service["name"],
                                "Date": booking_date,
                                "Time": booking_time,
                                "Duration": f"{service['duration_minutes']} minutes",
                                "Price": f"₹{service['price']:.2f}",
                                "Pet": pet_id,
                            }
                        )
                except Exception:
                    pass
    pets_list = db.execute("SELECT * FROM pets WHERE user_id = ?", (session["user_id"],)).fetchall()
    bookings = db.execute(
        "SELECT g.*, p.name AS pet_name FROM grooming_bookings g LEFT JOIN pets p ON p.id = g.pet_id WHERE g.user_id = ? ORDER BY g.booking_date DESC",
        (session["user_id"],),
    ).fetchall()
    services = db.execute(
        "SELECT id, name, price, duration_minutes, size_class FROM grooming_services WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    providers = db.execute(
        "SELECT id, full_name, bio FROM grooming_providers WHERE is_active = 1 ORDER BY full_name"
    ).fetchall()
    return render_template(
        "grooming_bookings.html", pets=pets_list, bookings=bookings,
        services=services, providers=providers,
    )


@main_bp.route("/boarding-reservations", methods=["GET", "POST"])
@login_required
def boarding_reservations():
    db = get_db()
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        pet_id = owned_pet_id(db, request.form.get("pet_id"), session["user_id"])
        facility_id = request.form.get("facility_id", "").strip()
        check_in = request.form.get("check_in", "").strip()
        check_out = request.form.get("check_out", "").strip()
        special_notes = request.form.get("special_notes", "").strip()
        feeding_instructions = request.form.get("feeding_instructions", "").strip()
        emergency_contact_name = request.form.get("emergency_contact_name", "").strip()
        emergency_contact_phone = request.form.get("emergency_contact_phone", "").strip()
        try:
            facility_id = int(facility_id)
        except ValueError:
            facility_id = 0
        facility = db.execute(
            "SELECT * FROM boarding_facilities WHERE id = ? AND is_active = 1",
            (facility_id,),
        ).fetchone()
        required_vax = (
            split_vaccinations(facility["required_vaccinations"])
            if facility and "required_vaccinations" in facility.keys() else []
        )
        needs_vax = bool(facility and (facility["vaccination_required"] or required_vax))
        vaccination_status = {"required": [], "missing": [], "verified": True}
        if needs_vax and pet_id:
            vaccination_status = pet_vaccination_status(
                db, pet_id, facility["required_vaccinations"], check_in,
                default_required=bool(facility["vaccination_required"]),
            )
        elif needs_vax:
            names = required_vax or ["Rabies"]
            vaccination_status = {"required": names, "missing": names, "verified": False}
        vaccination_verified = 1 if vaccination_status["verified"] else 0
        try:
            nights = (date.fromisoformat(check_out) - date.fromisoformat(check_in)).days
            valid_dates = date.fromisoformat(check_in) >= date.today() and 1 <= nights <= 365
        except ValueError:
            valid_dates = False
            nights = 0
        if pet_id is False:
            flash("Select one of your own pets.", "error")
        elif not facility:
            flash("Select an available boarding facility.", "error")
        elif not valid_dates:
            flash("Select a valid stay between 1 and 365 nights.", "error")
        elif needs_vax and not pet_id:
            flash("Select your pet so vaccination records can be checked for this facility.", "error")
        elif len(feeding_instructions) > 2000 or len(special_notes) > 2000:
            flash("Keep care instructions under 2000 characters.", "error")
        elif len(emergency_contact_name) > 120 or len(emergency_contact_phone) > 40:
            flash("Enter valid emergency contact details.", "error")
        else:
            db.execute("BEGIN IMMEDIATE")
            facility = db.execute(
                "SELECT * FROM boarding_facilities WHERE id = ? AND is_active = 1",
                (facility_id,),
            ).fetchone()
            if not facility:
                db.rollback()
                flash("That boarding facility is no longer available.", "error")
            elif not boarding_capacity_available(db, facility_id, check_in, check_out):
                db.rollback()
                flash("That facility is full for one or more requested dates.", "error")
            else:
                total = nights * facility["daily_rate"]
                db.execute(
                    """
                    INSERT INTO boarding_reservations
                        (user_id, pet_id, room_type, check_in, check_out,
                         special_notes, facility_id, estimated_charge,
                         feeding_instructions, emergency_contact_name,
                         emergency_contact_phone, vaccination_confirmed)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session["user_id"], pet_id, facility["accommodation_type"],
                        check_in, check_out, special_notes, facility_id, total,
                        feeding_instructions, emergency_contact_name,
                        emergency_contact_phone, vaccination_verified,
                    ),
                )
                create_notification(
                    db, session["user_id"], "Boarding reservation requested",
                    f"{facility['name']} from {check_in} to {check_out}. Estimated total: ₹{total:.2f}.",
                    "/boarding-reservations",
                )
                db.commit()
                if needs_vax and not vaccination_verified:
                    flash(
                        "Reservation requested and pending review. Missing or expired vaccination records: "
                        + ", ".join(vaccination_status["missing"])
                        + ". An administrator will review this booking.",
                        "error",
                    )
                else:
                    flash(f"Boarding reservation requested. Estimated total: ₹{total:.2f}.", "success")
                # Send booking confirmation email (non-blocking)
                try:
                    user = db.execute("SELECT full_name, email FROM users WHERE id = ?", (session["user_id"],)).fetchone()
                    if user:
                        send_booking_confirmation(
                            user["email"],
                            user["full_name"],
                            "boarding",
                            {
                                "Facility": facility["name"],
                                "Room Type": facility["accommodation_type"],
                                "Check-in": check_in,
                                "Check-out": check_out,
                                "Nights": nights,
                                "Daily Rate": f"₹{facility['daily_rate']:.2f}",
                                "Estimated Total": f"₹{total:.2f}",
                                "Pet": pet_id,
                            }
                        )
                except Exception:
                    pass
    pets_list = db.execute("SELECT * FROM pets WHERE user_id = ?", (session["user_id"],)).fetchall()
    reservations = db.execute(
        """
        SELECT b.*, p.name AS pet_name, f.name AS facility_name
        FROM boarding_reservations b
        LEFT JOIN pets p ON p.id = b.pet_id
        LEFT JOIN boarding_facilities f ON f.id = b.facility_id
        WHERE b.user_id = ? ORDER BY b.check_in DESC
        """,
        (session["user_id"],),
    ).fetchall()
    facilities = db.execute(
        "SELECT id, name, accommodation_type, daily_rate, capacity, photo_url, vaccination_required, required_vaccinations, checkin_time, checkout_time FROM boarding_facilities WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    return render_template(
        "boarding_reservations.html", pets=pets_list,
        reservations=reservations, facilities=facilities,
    )


@main_bp.route("/bookings/<booking_type>/<int:booking_id>/cancel", methods=["POST"])
@login_required
def cancel_booking(booking_type, booking_id):
    if not validate_csrf():
        abort(403)
    tables = {
        "appointment": ("appointments", "id"),
        "grooming": ("grooming_bookings", "id"),
        "boarding": ("boarding_reservations", "id"),
    }
    if booking_type not in tables:
        abort(404)
    table, id_column = tables[booking_type]
    db = get_db()
    cursor = db.execute(
        f"UPDATE {table} SET status = 'Cancelled' WHERE {id_column} = ? AND user_id = ? AND status IN ('Pending', 'Confirmed')",
        (booking_id, session["user_id"]),
    )
    if cursor.rowcount:
        create_notification(
            db, session["user_id"], "Booking cancelled",
            f"Your {booking_type} booking #{booking_id} was cancelled.",
            "/dashboard",
        )
    db.commit()
    if cursor.rowcount:
        flash("Booking cancelled.", "success")
        # Send cancellation email (non-blocking)
        try:
            db = get_db()
            if booking_type == "appointment":
                booking = db.execute("""
                    SELECT a.*, d.full_name AS doctor_name
                    FROM appointments a
                    LEFT JOIN doctors d ON d.id = a.doctor_id
                    WHERE a.id = ?
                """, (booking_id,)).fetchone()
                if booking:
                    details = {
                        "Service": booking["service_type"],
                        "Date": booking["appointment_date"],
                        "Time": booking["appointment_time"],
                        "Doctor": booking["doctor_name"] or "To be assigned",
                    }
            elif booking_type == "grooming":
                booking = db.execute("SELECT * FROM grooming_bookings WHERE id = ?", (booking_id,)).fetchone()
                if booking:
                    details = {
                        "Package": booking["package"],
                        "Date": booking["booking_date"],
                        "Time": booking["booking_time"],
                    }
            elif booking_type == "boarding":
                booking = db.execute("""
                    SELECT b.*, f.name AS facility_name
                    FROM boarding_reservations b
                    LEFT JOIN boarding_facilities f ON f.id = b.facility_id
                    WHERE b.id = ?
                """, (booking_id,)).fetchone()
                if booking:
                    details = {
                        "Facility": booking["facility_name"] or "To be assigned",
                        "Room Type": booking["room_type"],
                        "Check-in": booking["check_in"],
                        "Check-out": booking["check_out"],
                    }
            if booking:
                user = db.execute("SELECT full_name, email FROM users WHERE id = ?", (session["user_id"],)).fetchone()
                if user:
                    send_booking_cancellation(user["email"], user["full_name"], booking_type, details)
        except Exception:
            pass
    else:
        flash("Booking could not be cancelled.", "error")
    endpoints = {
        "appointment": "main.clinic_appointments",
        "grooming": "main.grooming_bookings",
        "boarding": "main.boarding_reservations",
    }
    return redirect(url_for(endpoints[booking_type]))


@main_bp.route("/cart")
@login_required
def cart():
    db = get_db()
    items = db.execute(
        "SELECT c.id, c.quantity, p.* FROM cart_items c JOIN products p ON p.id = c.product_id WHERE c.user_id = ?",
        (session["user_id"],),
    ).fetchall()
    total = sum(item["quantity"] * effective_price(item) for item in items)
    return render_template("cart.html", items=items, total=total)


@main_bp.route("/cart/update", methods=["POST"])
@login_required
def update_cart():
    if not validate_csrf():
        abort(403)
    db = get_db()
    product_id = request.form.get("product_id")
    action = request.form.get("action")
    item = db.execute(
        "SELECT c.*, p.stock FROM cart_items c JOIN products p ON p.id = c.product_id WHERE c.user_id = ? AND c.product_id = ?",
        (session["user_id"], product_id),
    ).fetchone()
    if item:
        if action == "remove" or item["quantity"] <= 1 and action == "decrease":
            db.execute("DELETE FROM cart_items WHERE id = ?", (item["id"],))
        elif action == "increase":
            if item["quantity"] < item["stock"]:
                db.execute("UPDATE cart_items SET quantity = quantity + 1 WHERE id = ?", (item["id"],))
            else:
                flash("That is all the stock available for this product.", "error")
        elif action == "decrease":
            db.execute("UPDATE cart_items SET quantity = quantity - 1 WHERE id = ?", (item["id"],))
        elif action == "set":
            try:
                wanted = int(request.form.get("quantity", "0"))
            except ValueError:
                wanted = 0
            if wanted < 1:
                db.execute("DELETE FROM cart_items WHERE id = ?", (item["id"],))
            elif wanted <= item["stock"]:
                db.execute("UPDATE cart_items SET quantity = ? WHERE id = ?", (wanted, item["id"]))
            else:
                flash("Only available stock can be added to the cart.", "error")
        db.commit()
    return redirect(url_for("main.cart"))


@main_bp.route("/cart/add", methods=["POST"])
@login_required
def add_to_cart():
    if not validate_csrf():
        abort(403)
    product_id = request.form.get("product_id")
    db = get_db()
    product = db.execute(
        "SELECT * FROM products WHERE id = ? AND is_active = 1", (product_id,)
    ).fetchone()
    try:
        wanted = int(request.form.get("quantity", "1"))
    except (TypeError, ValueError):
        wanted = 0
    if wanted < 1:
        flash("Choose a quantity of at least 1.", "error")
    elif not product or product["stock"] < 1:
        flash("This product is currently unavailable.", "error")
    elif wanted > product["stock"]:
        flash("Only available stock can be added to the cart.", "error")
    else:
        cameto = 0
        existing = db.execute(
            "SELECT * FROM cart_items WHERE user_id = ? AND product_id = ?",
            (session["user_id"], product_id),
        ).fetchone()
        if existing:
            if existing["quantity"] + wanted <= product["stock"]:
                db.execute(
                    "UPDATE cart_items SET quantity = quantity + ? WHERE id = ?",
                    (wanted, existing["id"]),
                )
                cameto = 1
            else:
                flash("Only available stock can be added to the cart.", "error")
        else:
            db.execute(
                "INSERT INTO cart_items (user_id, product_id, quantity) VALUES (?, ?, ?)",
                (session["user_id"], product_id, wanted),
            )
            cameto = 1
        db.commit()
        if cameto:
            flash("Added to your shopping cart.", "success")
    next_url = safe_next_url(request.form.get("next"))
    return redirect(next_url or url_for("main.shop"))


@main_bp.route("/checkout", methods=["POST"])
@login_required
def checkout():
    if not validate_csrf():
        abort(403)
    db = get_db()
    address = request.form.get("delivery_address", "").strip()
    payment_method = request.form.get("payment_method", "Cash on Delivery")
    if payment_method not in {"Cash on Delivery", "Pay at Shop/Clinic"}:
        flash("Choose a supported payment method.", "error")
        return redirect(url_for("main.cart"))
    if payment_method == "Cash on Delivery" and len(address) < 10:
        flash("Enter a complete delivery address.", "error")
        return redirect(url_for("main.cart"))
    if payment_method == "Pay at Shop/Clinic":
        address = "Pickup at shop/clinic"

    db.execute("BEGIN IMMEDIATE")
    items = db.execute(
        "SELECT c.quantity, p.* FROM cart_items c JOIN products p ON p.id = c.product_id WHERE c.user_id = ?",
        (session["user_id"],),
    ).fetchall()
    if not items:
        db.rollback()
        flash("Your cart is empty.", "error")
        return redirect(url_for("main.cart"))
    if any(
        item["quantity"] < 1 or item["quantity"] > item["stock"]
        or not item["is_active"]
        for item in items
    ):
        db.rollback()
        flash("One or more cart quantities exceed available stock. Review your cart.", "error")
        return redirect(url_for("main.cart"))

    total = sum(item["quantity"] * effective_price(item) for item in items)
    cursor = db.execute(
        "INSERT INTO orders (user_id, total, status, delivery_address, payment_method) VALUES (?, ?, ?, ?, ?)",
        (
            session["user_id"], total, "Pending confirmation", address,
            payment_method,
        ),
    )
    order_id = last_insert_id(db, cursor)
    for item in items:
        db.execute(
            "INSERT INTO order_items (order_id, product_id, product_name, quantity, unit_price) VALUES (?, ?, ?, ?, ?)",
            (
                order_id, item["id"], item["name"], item["quantity"],
                effective_price(item),
            ),
        )
        updated = db.execute(
            "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
            (item["quantity"], item["id"], item["quantity"]),
        )
        if updated.rowcount != 1:
            db.rollback()
            flash("Product stock changed. Review your cart and try again.", "error")
            return redirect(url_for("main.cart"))
    db.execute("DELETE FROM cart_items WHERE user_id = ?", (session["user_id"],))
    db.execute(
        "INSERT INTO order_events (order_id, status, note) VALUES (?, ?, ?)",
        (order_id, "Pending confirmation", "Order request received. No online payment was processed."),
    )
    create_notification(
        db, session["user_id"], f"Order #{order_id} received",
        "Your order request was received. No online payment was processed.",
        f"/orders/{order_id}",
    )
    db.commit()
    flash("Order request submitted. No payment was processed.", "success")
    # Send order confirmation email (non-blocking)
    try:
        user = db.execute("SELECT full_name, email FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if user:
            order_items = [
                {"product_name": item["name"], "quantity": item["quantity"], "unit_price": effective_price(item)}
                for item in items
            ]
            send_order_confirmation(
                user["email"],
                user["full_name"],
                order_id,
                total,
                order_items,
                address,
                payment_method,
            )
    except Exception:
        pass
    return redirect(url_for("main.order_detail", order_id=order_id))


@main_bp.route("/orders/<int:order_id>/cancel", methods=["POST"])
@login_required
def cancel_order(order_id):
    if not validate_csrf():
        abort(403)
    reason = request.form.get("reason", "").strip()
    if len(reason) > 500:
        flash("Keep the cancellation reason under 500 characters.", "error")
        return redirect(url_for("main.order_detail", order_id=order_id))
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    order = db.execute(
        "SELECT * FROM orders WHERE id = ? AND user_id = ?",
        (order_id, session["user_id"]),
    ).fetchone()
    if not order:
        db.rollback()
        abort(404)
    if order["status"] != "Pending confirmation":
        db.rollback()
        flash("This order can no longer be cancelled because processing has started.", "error")
        return redirect(url_for("main.order_detail", order_id=order_id))
    restocked = order["inventory_restocked"]
    if not restocked:
        items = db.execute(
            "SELECT product_id, quantity FROM order_items WHERE order_id = ?", (order_id,)
        ).fetchall()
        for item in items:
            if item["product_id"]:
                db.execute(
                    "UPDATE products SET stock = stock + ? WHERE id = ?",
                    (item["quantity"], item["product_id"]),
                )
        restocked = 1
    note = "Cancelled by customer." + (f" Reason: {reason}" if reason else "")
    db.execute(
        "UPDATE orders SET status = 'Cancelled', cancel_reason = ?, inventory_restocked = ? WHERE id = ?",
        (reason, restocked, order_id),
    )
    db.execute(
        "INSERT INTO order_events (order_id, status, note) VALUES (?, ?, ?)",
        (order_id, "Cancelled", note),
    )
    create_notification(
        db, session["user_id"], f"Order #{order_id} cancelled",
        "Your order request was cancelled and stock was restored.", f"/orders/{order_id}",
    )
    db.commit()
    try:
        from services.email import send_email
        settings_row = db.execute("SELECT business_email FROM business_settings WHERE id = 1").fetchone()
        if settings_row and settings_row["business_email"]:
            send_email(
                settings_row["business_email"],
                f"[PET HUB] Order #{order_id} cancelled by customer",
                f"Order #{order_id} was cancelled by the customer. Reason: {reason or 'not provided'}",
                purpose="order_cancelled_admin",
            )
    except Exception:
        pass
    flash("Order cancelled and stock restored.", "success")
    return redirect(url_for("main.order_detail", order_id=order_id))


@main_bp.route("/orders")
@login_required
def order_history():
    db = get_db()
    orders = db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC", (session["user_id"],)).fetchall()
    return render_template("orders.html", orders=orders)


@main_bp.route("/orders/<int:order_id>")
@login_required
def order_detail(order_id):
    db = get_db()
    order = db.execute(
        "SELECT * FROM orders WHERE id = ? AND user_id = ?", (order_id, session["user_id"])
    ).fetchone()
    if not order:
        abort(404)
    items = db.execute(
        "SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order_id,)
    ).fetchall()
    events = db.execute(
        "SELECT * FROM order_events WHERE order_id = ? ORDER BY created_at, id", (order_id,)
    ).fetchall()
    return render_template("order_detail.html", order=order, items=items, events=events)


@main_bp.route("/wishlist")
@login_required
def wishlist():
    items = get_db().execute(
        "SELECT p.*, c.name AS category_name FROM wishlist_items w "
        "JOIN products p ON p.id = w.product_id "
        "LEFT JOIN product_categories c ON c.id = p.category_id "
        "WHERE w.user_id = ? AND p.is_active = 1 ORDER BY w.created_at DESC",
        (session["user_id"],),
    ).fetchall()
    return render_template("wishlist.html", items=items)


@main_bp.route("/wishlist/toggle", methods=["POST"])
@login_required
def toggle_wishlist():
    if not validate_csrf():
        abort(403)
    try:
        product_id = int(request.form.get("product_id", ""))
    except ValueError:
        abort(404)
    db = get_db()
    product = db.execute(
        "SELECT id FROM products WHERE id = ? AND is_active = 1", (product_id,)
    ).fetchone()
    if not product:
        abort(404)
    existing = db.execute(
        "SELECT id FROM wishlist_items WHERE user_id = ? AND product_id = ?",
        (session["user_id"], product_id),
    ).fetchone()
    if existing:
        db.execute("DELETE FROM wishlist_items WHERE id = ?", (existing["id"],))
        flash("Removed from wishlist.", "success")
    else:
        db.execute(
            "INSERT INTO wishlist_items (user_id, product_id) VALUES (?, ?)",
            (session["user_id"], product_id),
        )
        flash("Added to wishlist.", "success")
    db.commit()
    return redirect(request.form.get("next") or url_for("main.shop"))


@main_bp.route("/notifications")
@login_required
def notifications():
    rows = get_db().execute(
        "SELECT * FROM notifications WHERE user_id = ? ORDER BY created_at DESC, id DESC LIMIT 100",
        (session["user_id"],),
    ).fetchall()
    return render_template("notifications.html", notifications=rows)


@main_bp.route("/notifications/<int:notification_id>/read", methods=["POST"])
@login_required
def read_notification(notification_id):
    if not validate_csrf():
        abort(403)
    db = get_db()
    row = db.execute(
        "SELECT * FROM notifications WHERE id = ? AND user_id = ?",
        (notification_id, session["user_id"]),
    ).fetchone()
    if not row:
        abort(404)
    db.execute("UPDATE notifications SET is_read = 1 WHERE id = ?", (notification_id,))
    db.commit()
    link = safe_next_url(row["link"])
    return redirect(link or url_for("main.notifications"))


@main_bp.route("/notifications/read-all", methods=["POST"])
@login_required
def read_all_notifications():
    if not validate_csrf():
        abort(403)
    db = get_db()
    db.execute("UPDATE notifications SET is_read = 1 WHERE user_id = ?", (session["user_id"],))
    db.commit()
    flash("All notifications marked as read.", "success")
    return redirect(url_for("main.notifications"))


@main_bp.route("/grooming-availability")
@login_required
def grooming_availability():
    db = get_db()
    try:
        provider_id = int(request.args.get("provider_id", ""))
        service_id = int(request.args.get("service_id", ""))
    except ValueError:
        return {"slots": []}
    day = request.args.get("date", "")
    provider = db.execute(
        "SELECT id FROM grooming_providers WHERE id = ? AND is_active = 1", (provider_id,)
    ).fetchone()
    service = db.execute(
        "SELECT duration_minutes FROM grooming_services WHERE id = ? AND is_active = 1",
        (service_id,),
    ).fetchone()
    if not provider or not service:
        return {"slots": []}
    return {
        "slots": available_grooming_slots(db, provider_id, day, service["duration_minutes"])
    }


REVIEW_TARGET_TYPES = {"general", "product", "clinic", "grooming", "boarding"}
REVIEW_TARGET_LABELS = {
    "general": "PET HUB", "product": "product", "clinic": "clinic appointment",
    "grooming": "grooming booking", "boarding": "boarding stay",
}


def _review_target_problem(db, user_id, target_type, target_id):
    if target_type == "general":
        return None
    if not target_id:
        return "Choose a completed booking or purchase to review."
    if target_type == "product":
        row = db.execute(
            "SELECT 1 FROM order_items oi JOIN orders o ON o.id = oi.order_id "
            "WHERE oi.product_id = ? AND o.user_id = ? AND o.status = 'Completed'",
            (target_id, user_id),
        ).fetchone()
        return None if row else "You can review a product after a completed order."
    if target_type == "clinic":
        row = db.execute(
            "SELECT 1 FROM appointments WHERE id = ? AND user_id = ? AND status = 'Completed'",
            (target_id, user_id),
        ).fetchone()
        return None if row else "You can review this clinic visit after it is completed."
    if target_type == "grooming":
        row = db.execute(
            "SELECT 1 FROM grooming_bookings WHERE id = ? AND user_id = ? AND status = 'Completed'",
            (target_id, user_id),
        ).fetchone()
        return None if row else "You can review this grooming visit after it is completed."
    if target_type == "boarding":
        row = db.execute(
            "SELECT 1 FROM boarding_reservations WHERE id = ? AND user_id = ? AND status = 'Checked out'",
            (target_id, user_id),
        ).fetchone()
        return None if row else "You can review this boarding stay after check-out."
    return "Choose a valid review type."


def _review_target_name(db, target_type, target_id):
    if target_type == "product" and target_id:
        row = db.execute("SELECT name FROM products WHERE id = ?", (target_id,)).fetchone()
        return row["name"] if row else "Product"
    if target_type == "clinic":
        return "Clinic appointment"
    if target_type == "grooming":
        return "Grooming booking"
    if target_type == "boarding":
        return "Boarding stay"
    return "General review"


@main_bp.route("/reviews", methods=["GET", "POST"])
@login_required
def reviews():
    db = get_db()
    target_type = request.form.get("target_type", request.args.get("target_type", "general")) or "general"
    try:
        target_id = int(request.form.get("target_id", request.args.get("target_id", "0")) or 0) or None
    except ValueError:
        target_id = None
    if target_type not in REVIEW_TARGET_TYPES:
        target_type = "general"
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        try:
            rating = int(request.form.get("rating", "0"))
        except ValueError:
            rating = 0
        title = request.form.get("title", "").strip()
        body = request.form.get("body", "").strip()
        target_problem = _review_target_problem(db, session["user_id"], target_type, target_id)
        duplicate = False
        if target_type != "general" and target_id:
            duplicate = db.execute(
                "SELECT 1 FROM reviews WHERE user_id = ? AND target_type = ? AND target_id = ? "
                "AND status != 'Rejected'",
                (session["user_id"], target_type, target_id),
            ).fetchone() is not None
        if rating not in range(1, 6) or len(body) < 10 or len(body) > 2000 or len(title) > 120:
            flash("Choose a rating from 1 to 5 and write at least 10 characters.", "error")
        elif target_problem:
            flash(target_problem, "error")
        elif duplicate:
            flash("You already reviewed this item.", "error")
        else:
            try:
                db.execute(
                    "INSERT INTO reviews (user_id, rating, title, body, target_type, target_id) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (session["user_id"], rating, title, body, target_type, target_id),
                )
                db.commit()
                flash("Thank you. Your review will appear after moderation.", "success")
                return redirect(url_for("main.reviews"))
            except INTEGRITY_ERRORS:
                db.rollback()
                flash("You already reviewed this item.", "error")
    my_reviews = [dict(row) for row in db.execute(
        "SELECT * FROM reviews WHERE user_id = ? ORDER BY created_at DESC",
        (session["user_id"],),
    ).fetchall()]
    approved = [dict(row) for row in db.execute(
        "SELECT r.*, u.full_name AS reviewer FROM reviews r JOIN users u ON u.id = r.user_id "
        "WHERE r.status = 'Approved' ORDER BY r.created_at DESC LIMIT 30"
    ).fetchall()]
    for row in my_reviews:
        row["target_name"] = _review_target_name(db, row["target_type"], row["target_id"])
    for row in approved:
        row["target_name"] = _review_target_name(db, row["target_type"], row["target_id"])
    review_target = None
    if target_type != "general" and target_id:
        problem = _review_target_problem(db, session["user_id"], target_type, target_id)
        if not problem:
            review_target = {
                "type": target_type, "id": target_id,
                "name": _review_target_name(db, target_type, target_id),
            }
    return render_template(
        "reviews.html", my_reviews=my_reviews, approved=approved,
        review_target=review_target, target_type=target_type, target_id=target_id,
    )


@main_bp.route("/find-a-pet")
def find_a_pet():
    """Breed finder. No adoption listings exist, so none are shown."""
    species = request.args.get("species", "").strip().lower()
    size = request.args.get("size", "").strip().lower()
    query = request.args.get("q", "").strip().lower()
    breeds = list(BREEDS)
    if species in {"dogs", "cats"}:
        breeds = [item for item in breeds if item["category"] == species]
    if size:
        breeds = [item for item in breeds if item["size"].lower() == size]
    if query:
        breeds = [
            item for item in breeds
            if query in (item["name"] + " " + item["origin"] + " " + item["temperament"] + " " + item["summary"]).lower()
        ]
    sizes = sorted({item["size"] for item in BREEDS})
    return render_template(
        "find_a_pet.html", breeds=breeds, sizes=sizes,
        species=species, size=size, query=query,
    )


@main_bp.route("/resend-verification", methods=["POST"])
@login_required
def resend_verification():
    if not validate_csrf():
        abort(403)
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE id = ?", (session["user_id"],)).fetchone()
    mail_configured = bool(
        current_app.config.get("MAIL_SERVER")
        and not current_app.config.get("MAIL_SUPPRESS_SEND")
    )
    if not mail_configured:
        flash("Email delivery is not configured on this site.", "error")
    elif user and user["email_verified"]:
        flash("Your email address is already verified.", "success")
    else:
        raw = create_auth_token(db, user["id"], "verify", hours=48)
        db.commit()
        link = url_for("main.verify_email", token=raw, _external=True)
        send_email(user["email"], "Verify your PET HUB email", f"Confirm your email: {link}")
        flash("Verification email sent.", "success")
    return redirect(url_for("main.profile"))


@main_bp.route("/privacy-policy")
def privacy_policy():
    return render_template("policy.html", policy="privacy")


@main_bp.route("/terms-and-conditions")
def terms():
    return render_template("policy.html", policy="terms")


@main_bp.route("/refund-cancellation-policy")
def refund_policy():
    return render_template("policy.html", policy="refund")


@main_bp.route("/tasks/reminders", methods=["GET", "POST"])
def reminder_task():
    """Run scheduled reminders. Requires X-Cron-Secret or Bearer CRON_SECRET."""
    configured = current_app.config.get("CRON_SECRET") or ""
    if not configured:
        return jsonify({"error": "Reminder task is not configured."}), 503
    provided = request.headers.get("X-Cron-Secret", "")
    auth = request.headers.get("Authorization", "")
    if not provided and auth.startswith("Bearer "):
        provided = auth[7:]
    if not provided or not secrets.compare_digest(provided, configured):
        return jsonify({"error": "Unauthorized."}), 401
    db = get_db()
    today = business_today(db)
    counts = run_reminders(db, today)
    return jsonify({"status": "ok", "date": today.isoformat(), **counts})


@main_bp.route("/robots.txt")
def robots_txt():
    lines = [
        "User-agent: *", "Allow: /", "Disallow: /admin", "Disallow: /dashboard",
        "Disallow: /pets", "Disallow: /pet-health", "Disallow: /cart",
        "Disallow: /checkout", "Disallow: /orders", "Disallow: /wishlist",
        "Disallow: /notifications", "Disallow: /profile", "Disallow: /reviews",
        "Disallow: /clinic-appointments", "Disallow: /grooming-bookings",
        "Disallow: /boarding-reservations", "Disallow: /tasks/",
        f"Sitemap: {url_for('main.sitemap', _external=True)}",
    ]
    return Response("\n".join(lines) + "\n", mimetype="text/plain")


@main_bp.route("/sitemap.xml")
def sitemap():
    paths = [
        "main.home", "main.pet_information", "main.find_a_pet", "main.care_tips",
        "main.clinic", "main.grooming", "main.boarding", "main.shop",
        "main.about", "main.contact", "main.privacy_policy", "main.terms",
        "main.refund_policy",
    ]
    urls = [url_for(name, _external=True) for name in paths]
    urls += [url_for("main.breed_detail", slug=item["slug"], _external=True) for item in BREEDS]
    urls += [url_for("main.care_article", slug=item["slug"], _external=True) for item in CARE_ARTICLES]
    items = "".join(f"<url><loc>{url}</loc></url>" for url in urls)
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"{items}</urlset>"
    )
    return Response(xml, mimetype="application/xml")


def register_routes(app):
    app.context_processor(inject_globals)
    app.register_blueprint(main_bp)
    from routes.admin import admin_bp, register_admin_cli

    app.register_blueprint(admin_bp)
    register_admin_cli(app)
