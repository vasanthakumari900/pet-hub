"""Application routes for PET HUB."""

import logging
import re
import secrets
from functools import wraps
from datetime import date
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    current_app,
    abort,
    flash,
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
    boarding_capacity_available,
    login_is_throttled,
    record_login_attempt,
    valid_time,
)
from database.content import BREEDS, CARE_ARTICLES
from database.db import INTEGRITY_ERRORS, get_db, last_insert_id
from services.images import save_uploaded_image
from services.email import (
    send_welcome_email,
    send_booking_confirmation,
    send_order_confirmation,
    send_booking_cancellation,
)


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
        return None, False
    if not current_app.config.get("UPLOADS_ENABLED", True):
        return None, True
    filename = save_uploaded_image(image, current_app.config["PET_UPLOAD_FOLDER"])
    return filename, filename is None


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
        or (age_value is not None and not 0 <= age_value <= 100)
        or (weight_value is not None and not 0 < weight_value <= 1000)
        or (birth_date_value and birth_date_value > date.today())
    ):
        return None, "Enter valid pet details. Check the species, measurements and profile fields."

    image, invalid_image = pet_image_upload()
    if invalid_image:
        return None, "The pet photo must be a supported image under 5 MB."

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
    }, None


def safe_next_url(target):
    if not target or "\\" in target or any(ord(char) < 32 for char in target):
        return None
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or not parsed.path.startswith("/") or parsed.path.startswith("//"):
        return None
    return target


@main_bp.app_context_processor
def inject_globals():
    cart_count = 0
    if session.get("user_id"):
        cart_count = get_db().execute(
            "SELECT COALESCE(SUM(quantity), 0) FROM cart_items WHERE user_id = ?",
            (session["user_id"],),
        ).fetchone()[0]
    business_settings = get_db().execute(
        "SELECT * FROM business_settings WHERE id = 1"
    ).fetchone()
    return {
        "csrf_token": csrf_token(),
        "current_user": get_db().execute(
            "SELECT id, full_name, email, phone FROM users WHERE id = ?",
            (session.get("user_id"),),
        ).fetchone()
        if session.get("user_id")
        else None,
        "cart_count": cart_count,
        "business_settings": business_settings,
    }


@main_bp.route("/")
def home():
    featured = get_db().execute(
        "SELECT * FROM products WHERE is_featured = 1 AND is_active = 1 ORDER BY id LIMIT 6"
    ).fetchall()
    return render_template(
        "index.html",
        featured=featured,
        featured_breeds=[breed for breed in BREEDS if breed["category"] == "dogs"][:4]
        + [breed for breed in BREEDS if breed["category"] == "cats"][:2],
        featured_articles=CARE_ARTICLES[:3],
    )


@main_bp.route("/about")
def about():
    return render_template("about.html")


@main_bp.route("/pet-information")
def pet_information():
    query = request.args.get("q", "").strip().lower()
    category = request.args.get("category", "").strip().lower()
    sort = request.args.get("sort", "name")
    page = page_argument()
    per_page = 12
    pets = list(BREEDS) + [
        {"name": "Budgerigar", "category": "birds", "summary": "Social, intelligent small birds that thrive on interaction.", "care": "Spacious cage, varied diet, daily enrichment and safe flight time."},
        {"name": "Holland Lop Rabbit", "category": "rabbits", "summary": "Gentle companion rabbits that need a spacious habitat.", "care": "Unlimited hay, fresh greens, chew toys and regular nail care."},
        {"name": "Syrian Hamster", "category": "other", "summary": "Small, mostly nocturnal pets best housed individually.", "care": "Deep bedding, large enclosure, a balanced diet and a running wheel."},
    ]
    if category:
        pets = [pet for pet in pets if pet["category"] == category]
    if query:
        pets = [
            pet for pet in pets
            if query in " ".join(str(value) for value in pet.values()).lower()
        ]

    order_funcs = {
        "name": lambda p: p["name"].lower(),
        "category": lambda p: (p["category"], p["name"].lower()),
    }
    pets.sort(key=order_funcs.get(sort, order_funcs["name"]))

    total = len(pets)
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page
    pets = pets[offset:offset + per_page]

    return render_template("pet_information.html", pets=pets, query=query, category=category, sort=sort, page=page, total_pages=total_pages, total=total)


@main_bp.route("/pet-information/<slug>")
def breed_detail(slug):
    breed = next((item for item in BREEDS if item["slug"] == slug), None)
    if not breed:
        abort(404)
    related = [
        item for item in BREEDS
        if item["category"] == breed["category"] and item["slug"] != slug
    ][:3]
    return render_template("breed_detail.html", breed=breed, related=related)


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
    return render_template(
        "service.html", service="clinic", services=services,
        query=query, sort=sort, page=page, total_pages=total_pages, total=total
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
        base_sql += " AND (p.name LIKE ? OR p.description LIKE ?)"
        params += [f"%{query}%", f"%{query}%"]
    if category:
        base_sql += " AND c.name = ?"
        params.append(category)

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
    return render_template("product_detail.html", product=product)


@main_bp.route("/contact", methods=["GET", "POST"])
def contact():
    if request.method == "POST":
        if not validate_csrf():
            abort(403)
        name = request.form.get("name", "").strip()
        email = request.form.get("email", "").strip()
        phone = request.form.get("phone", "").strip()
        subject = request.form.get("subject", "").strip()
        message = request.form.get("message", "").strip()
        if len(name) < 2 or not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email) or len(message) < 10:
            flash("Please enter your name, a valid email, and a message of at least 10 characters.", "error")
        else:
            get_db().execute(
                "INSERT INTO contact_messages (name, email, phone, subject, message) VALUES (?, ?, ?, ?, ?)",
                (name, email, phone, subject, message),
            )
            get_db().commit()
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
        if len(full_name) < 2:
            flash("Enter your full name.", "error")
        elif not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", email):
            flash("Enter a valid email address.", "error")
        elif len(phone) < 7:
            flash("Enter a valid phone number.", "error")
        elif len(password) < 8 or len(password) > 128:
            flash("Password must contain between 8 and 128 characters.", "error")
        elif not re.search(r"[A-Z]", password):
            flash("Password must contain at least one uppercase letter.", "error")
        elif not re.search(r"[a-z]", password):
            flash("Password must contain at least one lowercase letter.", "error")
        elif not re.search(r"\d", password):
            flash("Password must contain at least one number.", "error")
        elif not re.search(r"[!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>\/?]", password):
            flash("Password must contain at least one special character.", "error")
        elif password != confirm:
            flash("Passwords do not match.", "error")
        elif db.execute("SELECT id FROM users WHERE email = ?", (email,)).fetchone():
            flash("An account with this email already exists.", "error")
        else:
            try:
                cursor = db.execute(
                    "INSERT INTO users (full_name, email, phone, password_hash) VALUES (?, ?, ?, ?)",
                    (full_name, email, phone, generate_password_hash(password)),
                )
                user_id = last_insert_id(db, cursor)
                db.commit()
            except INTEGRITY_ERRORS:
                db.rollback()
                flash("An account with this email already exists.", "error")
                return render_template("auth.html", mode="register")
            session.clear()
            session["user_id"] = user_id
            session["csrf_token"] = csrf_token()
            flash("Welcome to PET HUB. Your account is ready.", "success")
            # Send welcome email (non-blocking)
            try:
                send_welcome_email(email, full_name)
            except Exception:
                pass  # Don't fail registration if email fails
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


@main_bp.route("/dashboard")
@login_required
def dashboard():
    user_id = session["user_id"]
    db = get_db()
    pet_count = db.execute("SELECT COUNT(*) FROM pets WHERE user_id = ?", (user_id,)).fetchone()[0]
    appointments = db.execute("SELECT * FROM appointments WHERE user_id = ? ORDER BY appointment_date DESC LIMIT 3", (user_id,)).fetchall()
    grooming = db.execute("SELECT * FROM grooming_bookings WHERE user_id = ? ORDER BY booking_date DESC LIMIT 3", (user_id,)).fetchall()
    boarding = db.execute("SELECT * FROM boarding_reservations WHERE user_id = ? ORDER BY check_in DESC LIMIT 3", (user_id,)).fetchall()
    orders = db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC LIMIT 3", (user_id,)).fetchall()
    return render_template("dashboard.html", pet_count=pet_count, appointments=appointments, grooming=grooming, boarding=boarding, orders=orders)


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
                            profile_image = ?, vaccination_info = ?, medical_notes = ?
                        WHERE id = ? AND user_id = ?
                        """,
                        (
                            profile["name"], profile["species"], profile["breed"],
                            profile["age_years"], profile["weight_kg"], profile["gender"],
                            profile["date_of_birth"], profile["color"], profile["profile_image"],
                            profile["vaccination_info"], profile["medical_notes"],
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
                        date_of_birth, color, profile_image, vaccination_info, medical_notes
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session["user_id"], profile["name"], profile["species"],
                        profile["breed"], profile["age_years"], profile["weight_kg"],
                        profile["gender"], profile["date_of_birth"], profile["color"],
                        profile["profile_image"], profile["vaccination_info"],
                        profile["medical_notes"],
                    ),
                )
                db.commit()
                flash("Pet added to your profile.", "success")
    pets_list = db.execute("SELECT * FROM pets WHERE user_id = ? ORDER BY name", (session["user_id"],)).fetchall()
    return render_template("pets.html", pets=pets_list)


@main_bp.route("/pets/<int:pet_id>/photo")
@login_required
def pet_photo(pet_id):
    pet = get_db().execute(
        "SELECT profile_image FROM pets WHERE id = ? AND user_id = ?",
        (pet_id, session["user_id"]),
    ).fetchone()
    if not pet or not pet["profile_image"]:
        abort(404)
    response = send_from_directory(
        current_app.config["PET_UPLOAD_FOLDER"], pet["profile_image"]
    )
    response.headers["Cache-Control"] = "private, no-store"
    return response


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
                SELECT d.id AS doctor_id, s.id AS service_id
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
        try:
            service_id = int(service_id)
        except ValueError:
            service_id = 0
        service = db.execute(
            "SELECT * FROM grooming_services WHERE id = ? AND is_active = 1",
            (service_id,),
        ).fetchone()
        try:
            valid_date = date.fromisoformat(booking_date) >= date.today()
        except ValueError:
            valid_date = False
        if pet_id is False:
            flash("Select one of your own pets.", "error")
        elif not service:
            flash("Select an available grooming package.", "error")
        elif not valid_date or not valid_time(booking_time):
            flash("Choose a future date and valid booking time.", "error")
        else:
            db.execute("BEGIN IMMEDIATE")
            service = db.execute(
                "SELECT * FROM grooming_services WHERE id = ? AND is_active = 1",
                (service_id,),
            ).fetchone()
            if not service:
                db.rollback()
                flash("That grooming package is no longer available.", "error")
            else:
                db.execute(
                    """
                    INSERT INTO grooming_bookings
                        (user_id, pet_id, package, booking_date, booking_time,
                         grooming_service_id, price_at_booking)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session["user_id"], pet_id, service["name"], booking_date,
                        booking_time, service_id, service["price"],
                    ),
                )
                db.commit()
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
        "SELECT id, name, price, duration_minutes FROM grooming_services WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    return render_template(
        "grooming_bookings.html", pets=pets_list, bookings=bookings, services=services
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
        try:
            facility_id = int(facility_id)
        except ValueError:
            facility_id = 0
        facility = db.execute(
            "SELECT * FROM boarding_facilities WHERE id = ? AND is_active = 1",
            (facility_id,),
        ).fetchone()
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
                         special_notes, facility_id, estimated_charge)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        session["user_id"], pet_id, facility["accommodation_type"],
                        check_in, check_out, special_notes, facility_id, total,
                    ),
                )
                db.commit()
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
        "SELECT id, name, accommodation_type, daily_rate, capacity FROM boarding_facilities WHERE is_active = 1 ORDER BY name"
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
    cursor = get_db().execute(
        f"UPDATE {table} SET status = 'Cancelled' WHERE {id_column} = ? AND user_id = ? AND status = 'Pending'",
        (booking_id, session["user_id"]),
    )
    get_db().commit()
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
    total = sum(item["quantity"] * item["price"] for item in items)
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
        elif action == "increase" and item["quantity"] < item["stock"]:
            db.execute("UPDATE cart_items SET quantity = quantity + 1 WHERE id = ?", (item["id"],))
        elif action == "decrease":
            db.execute("UPDATE cart_items SET quantity = quantity - 1 WHERE id = ?", (item["id"],))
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
    if not product or product["stock"] < 1:
        flash("This product is currently unavailable.", "error")
    else:
        existing = db.execute(
            "SELECT * FROM cart_items WHERE user_id = ? AND product_id = ?",
            (session["user_id"], product_id),
        ).fetchone()
        if existing:
            if existing["quantity"] < product["stock"]:
                db.execute("UPDATE cart_items SET quantity = quantity + 1 WHERE id = ?", (existing["id"],))
        else:
            db.execute("INSERT INTO cart_items (user_id, product_id, quantity) VALUES (?, ?, 1)", (session["user_id"], product_id))
        db.commit()
        flash("Added to your shopping cart.", "success")
    return redirect(url_for("main.shop"))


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

    total = sum(item["quantity"] * item["price"] for item in items)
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
                item["price"],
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
    db.commit()
    flash("Order request submitted. No payment was processed.", "success")
    # Send order confirmation email (non-blocking)
    try:
        user = db.execute("SELECT full_name, email FROM users WHERE id = ?", (session["user_id"],)).fetchone()
        if user:
            order_items = [
                {"product_name": item["name"], "quantity": item["quantity"], "unit_price": item["price"]}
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
    return redirect(url_for("main.order_history"))


@main_bp.route("/orders")
@login_required
def order_history():
    db = get_db()
    orders = db.execute("SELECT * FROM orders WHERE user_id = ? ORDER BY created_at DESC", (session["user_id"],)).fetchall()
    return render_template("orders.html", orders=orders)


def register_routes(app):
    app.register_blueprint(main_bp)
    from routes.admin import admin_bp, register_admin_cli

    app.register_blueprint(admin_bp)
    register_admin_cli(app)
