"""Administrator authentication and management routes."""

import math
import re
from datetime import date, datetime, timedelta
from functools import wraps
from urllib.parse import urlsplit

import click
from flask import Blueprint, abort, current_app, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from database.business import (
    available_doctor_slots,
    boarding_capacity_available,
    create_notification,
    login_is_throttled,
    record_login_attempt,
    valid_time,
)
from database.db import INTEGRITY_ERRORS, get_db
from services.email import send_booking_confirmation, send_order_status_update
from services.storage import StorageError, upload_public_image


admin_bp = Blueprint("admin", __name__, url_prefix="/admin")
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
PET_SPECIES = {"Dog", "Cat", "Bird", "Rabbit", "Other"}
BOOKING_STATUSES = {"Pending", "Confirmed", "Completed", "Cancelled"}
BOARDING_STATUSES = {"Pending", "Confirmed", "Checked in", "Checked out", "Cancelled"}
ORDER_STATUSES = {
    "Pending confirmation", "Processing", "Ready for pickup", "Shipped",
    "Completed", "Cancelled",
}
PAYMENT_STATUSES = {"Unpaid", "Paid"}

def log_admin_action(db, action, details=""):
    """Record a sensitive administrator action in the audit log."""
    db.execute(
        "INSERT INTO admin_audit_log (admin_id, action, details) VALUES (?, ?, ?)",
        (session.get("admin_id"), action[:120], str(details)[:1000]),
    )


def save_uploaded_image(file):
    if not file or not file.filename:
        return None
    if not current_app.config.get("UPLOADS_ENABLED", True):
        raise StorageError(
            "Image uploads are disabled because persistent storage is not configured."
        )
    return upload_public_image(
        file, "products", current_app.config["PRODUCT_UPLOAD_FOLDER"]
    )


def admin_csrf_token():
    token = session.get("csrf_token")
    if not token:
        import secrets

        token = secrets.token_hex(32)
        session["csrf_token"] = token
    return token


def valid_admin_csrf():
    import secrets

    submitted = request.form.get("csrf_token", "")
    expected = session.get("csrf_token", "")
    return bool(submitted and expected and secrets.compare_digest(submitted, expected))


def admin_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        admin_id = session.get("admin_id")
        if not admin_id:
            flash("Administrator sign-in is required.", "error")
            return redirect(url_for("admin.login", next=request.path))
        admin = get_db().execute(
            "SELECT id, email, full_name, session_version FROM admins WHERE id = ? AND is_active = 1",
            (admin_id,),
        ).fetchone()
        if not admin or session.get("admin_session_version", 0) != admin["session_version"]:
            session.clear()
            flash("Administrator access is no longer active. Sign in again.", "error")
            return redirect(url_for("admin.login"))
        return view(*args, **kwargs)
    return wrapped


ADMIN_PASSWORD_SPECIAL = re.compile(r"[!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>/?]")


def _admin_password_problem(password, confirm):
    if len(password) < 12 or len(password) > 128:
        return "Password must be 12-128 characters."
    if not re.search(r"[A-Z]", password) or not re.search(r"[a-z]", password):
        return "Password must contain uppercase and lowercase letters."
    if not re.search(r"\d", password) or not ADMIN_PASSWORD_SPECIAL.search(password):
        return "Password must contain a number and a special character."
    if password != confirm:
        return "Passwords do not match."
    return None


@admin_bp.app_context_processor
def inject_admin_context():
    admin_id = session.get("admin_id")
    admin = None
    if admin_id:
        admin = get_db().execute(
            "SELECT id, email, full_name, session_version FROM admins WHERE id = ? AND is_active = 1",
            (admin_id,),
        ).fetchone()
    settings = get_db().execute("SELECT currency FROM business_settings WHERE id = 1").fetchone()
    from routes import CURRENCY_SYMBOLS
    return {
        "admin_user": admin,
        "admin_csrf_token": admin_csrf_token,
        "csp_nonce": getattr(g, "csp_nonce", ""),
        "currency_symbol": CURRENCY_SYMBOLS.get(
            (settings["currency"] if settings else "INR") or "INR", "\u20b9"
        ),
    }


def _integer(value, minimum=0, maximum=None):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    if number < minimum or (maximum is not None and number > maximum):
        return None
    return number


def _money(value):
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(amount) or amount < 0 or amount > 1_000_000:
        return None
    return round(amount, 2)


def _image_reference(value):
    value = (value or "").strip()
    if not value:
        return ""
    if value.startswith("/static/images/") and ".." not in value:
        return value
    parsed = urlsplit(value)
    if parsed.scheme == "https" and parsed.netloc and not parsed.username and not parsed.password:
        return value
    return None


def _photo_for_form(field, current):
    """Use an uploaded image when present, otherwise keep the existing URL."""
    upload = request.files.get(field)
    if upload and upload.filename:
        try:
            uploaded = save_uploaded_image(upload)
        except StorageError as error:
            flash(str(error), "error")
            return None
        if uploaded:
            return uploaded
        flash("Upload a supported image under 5 MB.", "error")
        return None
    return current


@admin_bp.route("/login", methods=["GET", "POST"])
def login():
    if session.get("admin_id"):
        return redirect(url_for("admin.dashboard"))
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        remote_addr = request.remote_addr or ""
        db = get_db()
        if login_is_throttled(db, "admin", email, remote_addr):
            flash("Too many administrator login attempts. Try again in 15 minutes.", "error")
            return render_template("admin/login.html"), 429
        admin = db.execute(
            "SELECT * FROM admins WHERE email = ? AND is_active = 1", (email,)
        ).fetchone()
        valid = bool(admin and check_password_hash(admin["password_hash"], password))
        record_login_attempt(db, "admin", email, remote_addr, valid)
        if not valid:
            flash("Email or password is incorrect.", "error")
        else:
            session.clear()
            session["admin_id"] = admin["id"]
            session["admin_session_version"] = admin["session_version"] if "session_version" in admin else 0
            session["csrf_token"] = admin_csrf_token()
            session.permanent = True
            destination = request.args.get("next", "")
            if not destination.startswith("/admin/") or destination.startswith("//"):
                destination = url_for("admin.dashboard")
            return redirect(destination)
    return render_template("admin/login.html")


@admin_bp.route("/logout", methods=["POST"])
@admin_required
def logout():
    if not valid_admin_csrf():
        abort(403)
    session.clear()
    flash("Administrator session ended.", "success")
    return redirect(url_for("admin.login"))


@admin_bp.route("/")
@admin_required
def dashboard():
    db = get_db()
    stats = {
        "customers": db.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "pets": db.execute("SELECT COUNT(*) FROM pets").fetchone()[0],
        "appointments": db.execute("SELECT COUNT(*) FROM appointments").fetchone()[0],
        "grooming": db.execute("SELECT COUNT(*) FROM grooming_bookings").fetchone()[0],
        "boarding": db.execute("SELECT COUNT(*) FROM boarding_reservations").fetchone()[0],
        "products": db.execute("SELECT COUNT(*) FROM products").fetchone()[0],
        "orders": db.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "low_stock": db.execute(
            "SELECT COUNT(*) FROM products WHERE is_active = 1 AND stock <= low_stock_threshold"
        ).fetchone()[0],
    }

    # Recorded payments only. Orders are COD/pickup requests until an
    # administrator records that payment was received.
    stats["paid_revenue"] = db.execute(
        "SELECT COALESCE(SUM(total), 0) FROM orders "
        "WHERE payment_status = 'Paid' AND status != 'Cancelled'"
    ).fetchone()[0]
    stats["paid_orders"] = db.execute(
        "SELECT COUNT(*) FROM orders "
        "WHERE payment_status = 'Paid' AND status != 'Cancelled'"
    ).fetchone()[0]
    stats["unpaid_value"] = db.execute(
        "SELECT COALESCE(SUM(total), 0) FROM orders "
        "WHERE payment_status != 'Paid' AND status != 'Cancelled'"
    ).fetchone()[0]

    # Pending orders count
    pending_orders = db.execute(
        "SELECT COUNT(*) FROM orders WHERE status IN ('Pending confirmation', 'Processing', 'Ready for pickup')"
    ).fetchone()[0]
    stats["pending_orders"] = pending_orders

    # Monthly orders (last 12 months)
    month_cutoff = (
        "date_trunc('month', CURRENT_DATE - INTERVAL '11 months')::text"
        if getattr(db, "is_postgres", False)
        else "date('now', '-11 months')"
    )
    monthly_orders = db.execute(
        f"""
        SELECT SUBSTR(created_at, 1, 7) as month, COUNT(*) as count
        FROM orders
        WHERE created_at >= {month_cutoff}
        GROUP BY month
        ORDER BY month
        """
    ).fetchall()
    stats["monthly_orders"] = {row["month"]: row["count"] for row in monthly_orders}

    # Monthly recorded payments (last 12 months); unpaid requests are excluded.
    monthly_sales = db.execute(
        f"""
        SELECT SUBSTR(created_at, 1, 7) as month, COALESCE(SUM(total), 0) as total
        FROM orders
        WHERE created_at >= {month_cutoff}
          AND payment_status = 'Paid' AND status != 'Cancelled'
        GROUP BY month
        ORDER BY month
        """
    ).fetchall()
    stats["monthly_sales"] = {row["month"]: row["total"] for row in monthly_sales}

    # Booking distribution
    booking_dist = {
        "appointments": stats["appointments"],
        "grooming": stats["grooming"],
        "boarding": stats["boarding"],
    }
    stats["booking_distribution"] = booking_dist

    # Popular products (top 5 by order quantity)
    popular_products = db.execute(
        """
        SELECT p.name, COALESCE(SUM(oi.quantity), 0) as total_sold
        FROM order_items oi
        JOIN products p ON p.id = oi.product_id
        JOIN orders o ON o.id = oi.order_id
        WHERE o.status != 'Cancelled'
        GROUP BY p.id, p.name
        ORDER BY total_sold DESC
        LIMIT 5
        """
    ).fetchall()
    stats["popular_products"] = [{"name": row["name"], "total_sold": row["total_sold"]} for row in popular_products]

    return render_template("admin/dashboard.html", stats=stats)


@admin_bp.route("/customers")
@admin_required
def customers():
    query = request.args.get("q", "").strip()
    sort = request.args.get("sort", "name")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 25
    base_sql = "FROM users WHERE 1=1"
    params = []
    if query:
        base_sql += " AND (full_name LIKE ? OR email LIKE ? OR phone LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern])
    order_clauses = {
        "name": "full_name ASC",
        "email": "email ASC",
        "newest": "created_at DESC",
        "oldest": "created_at ASC",
    }
    db = get_db()
    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT id, full_name, email, phone, created_at " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["name"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    rows = db.execute(sql, params).fetchall()
    return render_template("admin/customers.html", customers=rows, query=query, sort=sort, page=page, total_pages=total_pages, total=total)


@admin_bp.route("/customers/<int:user_id>", methods=["GET", "POST"])
@admin_required
def customer_detail(user_id):
    db = get_db()
    customer = db.execute(
        "SELECT id, full_name, email, phone, created_at FROM users WHERE id = ?",
        (user_id,),
    ).fetchone()
    if not customer:
        abort(404)
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        action = request.form.get("action")
        if action == "delete_pet":
            db.execute(
                "DELETE FROM pets WHERE id = ? AND user_id = ?",
                (request.form.get("pet_id"), user_id),
            )
            db.commit()
            flash("Customer pet removed.", "success")
        else:
            pet_id = _integer(request.form.get("pet_id"), 1) if action == "update_pet" else None
            name = request.form.get("name", "").strip()
            species = request.form.get("species", "").strip().title()
            breed = request.form.get("breed", "").strip()
            age = _integer(request.form.get("age_years"), 0, 100) if request.form.get("age_years") else None
            try:
                weight = float(request.form["weight_kg"]) if request.form.get("weight_kg") else None
            except ValueError:
                weight = -1
            if (
                not name or species not in PET_SPECIES
                or (request.form.get("age_years") and age is None)
                or (weight is not None and not 0 < weight <= 1000)
            ):
                flash("Enter valid pet details.", "error")
            elif action == "add_pet":
                db.execute(
                    "INSERT INTO pets (user_id, name, species, breed, age_years, weight_kg) VALUES (?, ?, ?, ?, ?, ?)",
                    (user_id, name, species, breed or None, age, weight),
                )
                db.commit()
                flash("Pet added to customer account.", "success")
            elif action == "update_pet" and pet_id:
                updated = db.execute(
                    """
                    UPDATE pets SET name = ?, species = ?, breed = ?,
                        age_years = ?, weight_kg = ?
                    WHERE id = ? AND user_id = ?
                    """,
                    (name, species, breed or None, age, weight, pet_id, user_id),
                )
                db.commit()
                flash("Pet updated." if updated.rowcount else "Pet not found.", "success" if updated.rowcount else "error")
            else:
                flash("Unknown pet management action.", "error")
    pets = db.execute(
        "SELECT * FROM pets WHERE user_id = ? ORDER BY name", (user_id,)
    ).fetchall()
    return render_template("admin/customer_detail.html", customer=customer, pets=pets)


@admin_bp.route("/doctors", methods=["GET", "POST"])
@admin_required
def doctors():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        action = request.form.get("action")
        doctor_id = _integer(request.form.get("doctor_id"), 1)
        try:
            if action == "save_doctor":
                name = request.form.get("full_name", "").strip()
                email = request.form.get("email", "").strip().lower()
                phone = request.form.get("phone", "").strip()
                specialty = request.form.get("specialty", "").strip()
                qualifications = request.form.get("qualifications", "").strip()
                specialisations = request.form.get("specialisations", "").strip()
                clinic_name = request.form.get("clinic_name", "").strip()
                clinic_address = request.form.get("clinic_address", "").strip()
                photo_url = _photo_for_form("photo_upload", _image_reference(request.form.get("photo_url")))
                if (
                    len(name) < 2 or len(name) > 120 or not EMAIL_PATTERN.match(email)
                    or len(email) > 200 or len(phone) < 7 or len(phone) > 40 or not specialty
                    or len(specialty) > 120 or len(qualifications) > 500
                    or len(specialisations) > 500 or len(clinic_name) > 160
                    or len(clinic_address) > 300 or photo_url is None
                ):
                    flash("Enter a valid name, email, phone, specialty and safe photo URL.", "error")
                elif doctor_id:
                    db.execute(
                        """
                        UPDATE doctors SET full_name = ?, email = ?, phone = ?, specialty = ?,
                            qualifications = ?, specialisations = ?, clinic_name = ?,
                            clinic_address = ?, photo_url = ?
                        WHERE id = ?
                        """,
                        (name, email, phone, specialty, qualifications, specialisations,
                         clinic_name, clinic_address, photo_url, doctor_id),
                    )
                    log_admin_action(db, "doctor.update", f"Doctor #{doctor_id}: {name}")
                    db.commit()
                    flash("Doctor updated.", "success")
                else:
                    cursor = db.execute(
                        """
                        INSERT INTO doctors
                            (full_name, email, phone, specialty, qualifications,
                             specialisations, clinic_name, clinic_address, photo_url)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (name, email, phone, specialty, qualifications, specialisations,
                         clinic_name, clinic_address, photo_url),
                    )
                    log_admin_action(db, "doctor.create", f"Doctor: {name}")
                    db.commit()
                    flash("Doctor added.", "success")
            elif action == "toggle_doctor" and doctor_id:
                db.execute(
                    "UPDATE doctors SET is_active = CASE is_active WHEN 1 THEN 0 ELSE 1 END WHERE id = ?",
                    (doctor_id,),
                )
                log_admin_action(db, "doctor.toggle", f"Doctor #{doctor_id}")
                db.commit()
                flash("Doctor status updated.", "success")
            elif action == "add_availability" and doctor_id:
                weekday = _integer(request.form.get("weekday"), 0, 6)
                opens_at = request.form.get("opens_at", "")
                closes_at = request.form.get("closes_at", "")
                slot_minutes = _integer(request.form.get("slot_minutes"), 10, 240)
                if (
                    weekday is None or not valid_time(opens_at) or not valid_time(closes_at)
                    or opens_at >= closes_at or slot_minutes is None
                ):
                    flash("Enter a valid weekday, opening interval and slot length.", "error")
                else:
                    overlap = db.execute(
                        """
                        SELECT 1 FROM doctor_availability
                        WHERE doctor_id = ? AND weekday = ? AND is_active = 1
                          AND opens_at < ? AND closes_at > ?
                        """,
                        (doctor_id, weekday, closes_at, opens_at),
                    ).fetchone()
                    if overlap:
                        flash("Availability intervals may not overlap.", "error")
                    else:
                        db.execute(
                            """
                            INSERT INTO doctor_availability
                                (doctor_id, weekday, opens_at, closes_at, slot_minutes)
                            VALUES (?, ?, ?, ?, ?)
                            """,
                            (doctor_id, weekday, opens_at, closes_at, slot_minutes),
                        )
                        db.commit()
                        flash("Availability added.", "success")
            elif action == "remove_availability":
                db.execute(
                    "DELETE FROM doctor_availability WHERE id = ? AND doctor_id = ?",
                    (_integer(request.form.get("availability_id"), 1), doctor_id),
                )
                db.commit()
                flash("Availability removed.", "success")
            else:
                flash("Invalid doctor management action.", "error")
        except INTEGRITY_ERRORS:
            db.rollback()
            flash("That doctor email or availability already exists.", "error")
        return redirect(url_for("admin.doctors"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    active_filter = request.args.get("active", "").strip()
    sort = request.args.get("sort", "name")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = "FROM doctors WHERE 1=1"
    params = []
    if query:
        base_sql += " AND (full_name LIKE ? OR email LIKE ? OR specialty LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern])
    if active_filter:
        base_sql += " AND is_active = ?"
        params.append(int(active_filter))

    order_clauses = {
        "name": "full_name ASC",
        "specialty": "specialty ASC, full_name ASC",
        "newest": "created_at DESC",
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
    doctors_list = db.execute(sql, params).fetchall()

    availability = db.execute(
        """
        SELECT a.*, d.full_name AS doctor_name FROM doctor_availability a
        JOIN doctors d ON d.id = a.doctor_id ORDER BY d.full_name, a.weekday, a.opens_at
        """
    ).fetchall()
    weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    return render_template(
        "admin/doctors.html", doctors=doctors_list, availability=availability,
        weekdays=weekdays,
        query=query,
        active_filter=active_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/clinic-services", methods=["GET", "POST"])
@admin_required
def clinic_services():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        action = request.form.get("action")
        service_id = _integer(request.form.get("service_id"), 1)
        if action == "toggle" and service_id:
            db.execute(
                "UPDATE clinic_services SET is_active = 1 - is_active WHERE id = ?",
                (service_id,),
            )
            db.commit()
            flash("Clinic service status updated.", "success")
        elif action == "save":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            fee = _money(request.form.get("consultation_fee"))
            if not name or fee is None:
                flash("Enter a service name and valid fee.", "error")
            else:
                try:
                    if service_id:
                        db.execute(
                            "UPDATE clinic_services SET name = ?, description = ?, consultation_fee = ? WHERE id = ?",
                            (name, description, fee, service_id),
                        )
                    else:
                        db.execute(
                            "INSERT INTO clinic_services (name, description, consultation_fee) VALUES (?, ?, ?)",
                            (name, description, fee),
                        )
                    db.commit()
                    flash("Clinic service saved.", "success")
                except INTEGRITY_ERRORS:
                    db.rollback()
                    flash("A clinic service with that name already exists.", "error")
        else:
            flash("Invalid clinic service action.", "error")
        return redirect(url_for("admin.clinic_services"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    active_filter = request.args.get("active", "").strip()
    sort = request.args.get("sort", "name")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = "FROM clinic_services WHERE 1=1"
    params = []
    if query:
        base_sql += " AND (name LIKE ? OR description LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern])
    if active_filter:
        base_sql += " AND is_active = ?"
        params.append(int(active_filter))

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
        "admin/clinic_services.html",
        services=services,
        query=query,
        active_filter=active_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/appointments", methods=["GET", "POST"])
@admin_required
def appointments():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        appointment_id = _integer(request.form.get("appointment_id"), 1)
        status = request.form.get("status", "")
        doctor_id = _integer(request.form.get("doctor_id"), 1)
        if not appointment_id or status not in BOOKING_STATUSES:
            flash("Choose a valid appointment and status.", "error")
        else:
            appointment = db.execute(
                "SELECT * FROM appointments WHERE id = ?", (appointment_id,)
            ).fetchone()
            if not appointment:
                abort(404)
            db.execute("BEGIN IMMEDIATE")
            effective_doctor_id = doctor_id or appointment["doctor_id"]
            if status != "Cancelled" and effective_doctor_id:
                doctor = db.execute(
                    "SELECT id FROM doctors WHERE id = ? AND is_active = 1",
                    (effective_doctor_id,),
                ).fetchone()
                free_slots = available_doctor_slots(
                    db, effective_doctor_id, appointment["appointment_date"],
                    exclude_appointment_id=appointment_id,
                )
                if not doctor or appointment["appointment_time"] not in free_slots:
                    db.rollback()
                    flash("The selected doctor is unavailable at this time.", "error")
                    return redirect(url_for("admin.appointments"))
            db.execute(
                "UPDATE appointments SET status = ?, doctor_id = COALESCE(?, doctor_id) WHERE id = ?",
                (status, doctor_id, appointment_id),
            )
            create_notification(
                db, appointment["user_id"], "Appointment updated",
                f"Your clinic appointment on {appointment['appointment_date']} at {appointment['appointment_time']} is now: {status}.",
                "/clinic-appointments",
            )
            log_admin_action(db, "appointment.status", f"Appointment #{appointment_id}: {status}")
            db.commit()
            flash("Appointment updated.", "success")
        return redirect(url_for("admin.appointments"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    doctor_filter = request.args.get("doctor_id", "").strip()
    sort = request.args.get("sort", "date_desc")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = """
        FROM appointments a
        JOIN users u ON u.id = a.user_id
        LEFT JOIN pets p ON p.id = a.pet_id
        LEFT JOIN doctors d ON d.id = a.doctor_id
        WHERE 1=1
    """
    params = []
    if query:
        base_sql += " AND (u.full_name LIKE ? OR u.email LIKE ? OR a.id LIKE ? OR p.name LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern, pattern])
    if status_filter:
        base_sql += " AND a.status = ?"
        params.append(status_filter)
    if doctor_filter:
        base_sql += " AND a.doctor_id = ?"
        params.append(doctor_filter)

    order_clauses = {
        "date_desc": "a.appointment_date DESC, a.appointment_time DESC",
        "date_asc": "a.appointment_date ASC, a.appointment_time ASC",
        "name": "u.full_name ASC",
        "status": "a.status ASC, a.appointment_date DESC",
    }

    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT a.*, u.full_name AS customer_name, p.name AS pet_name, d.full_name AS doctor_name " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["date_desc"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    rows = db.execute(sql, params).fetchall()

    doctors_list = db.execute(
        "SELECT id, full_name FROM doctors WHERE is_active = 1 ORDER BY full_name"
    ).fetchall()
    return render_template(
        "admin/appointments.html",
        appointments=rows,
        doctors=doctors_list,
        statuses=sorted(BOOKING_STATUSES),
        query=query,
        status_filter=status_filter,
        doctor_filter=doctor_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/grooming-services", methods=["GET", "POST"])
@admin_required
def grooming_services():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        action = request.form.get("action")
        service_id = _integer(request.form.get("service_id"), 1)
        if action == "toggle" and service_id:
            db.execute(
                "UPDATE grooming_services SET is_active = 1 - is_active WHERE id = ?",
                (service_id,),
            )
            log_admin_action(db, "grooming_service.toggle", f"Service #{service_id}")
            db.commit()
            flash("Grooming service status updated.", "success")
        elif action == "save":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            price = _money(request.form.get("price"))
            duration = _integer(request.form.get("duration_minutes"), 10, 600)
            size_class = request.form.get("size_class", "All sizes").strip() or "All sizes"
            photo_url = _photo_for_form("photo_upload", _image_reference(request.form.get("photo_url")))
            if (
                not name or len(name) > 120 or len(description) > 1000
                or price is None or duration is None or len(size_class) > 60 or photo_url is None
            ):
                flash("Enter a package name, valid price, duration and safe photo URL.", "error")
            else:
                try:
                    if service_id:
                        db.execute(
                            """
                            UPDATE grooming_services SET name = ?, description = ?, price = ?,
                                duration_minutes = ?, size_class = ?, photo_url = ?
                            WHERE id = ?
                            """,
                            (name, description, price, duration, size_class, photo_url, service_id),
                        )
                        log_admin_action(db, "grooming_service.update", f"Service #{service_id}: {name}")
                    else:
                        db.execute(
                            """
                            INSERT INTO grooming_services
                                (name, description, price, duration_minutes, size_class, photo_url)
                            VALUES (?, ?, ?, ?, ?, ?)
                            """,
                            (name, description, price, duration, size_class, photo_url),
                        )
                        log_admin_action(db, "grooming_service.create", f"Service: {name}")
                    db.commit()
                    flash("Grooming package saved.", "success")
                except INTEGRITY_ERRORS:
                    db.rollback()
                    flash("A package with that name already exists.", "error")
        else:
            flash("Invalid grooming service action.", "error")
        return redirect(url_for("admin.grooming_services"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    active_filter = request.args.get("active", "").strip()
    sort = request.args.get("sort", "name")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = "FROM grooming_services WHERE 1=1"
    params = []
    if query:
        base_sql += " AND (name LIKE ? OR description LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern])
    if active_filter:
        base_sql += " AND is_active = ?"
        params.append(int(active_filter))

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
        "admin/grooming_services.html",
        services=services,
        query=query,
        active_filter=active_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/grooming-bookings", methods=["GET", "POST"])
@admin_required
def grooming_bookings():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        booking_id = _integer(request.form.get("booking_id"), 1)
        status = request.form.get("status", "")
        if not booking_id or status not in BOOKING_STATUSES:
            flash("Choose a valid grooming booking status.", "error")
        else:
            booking = db.execute(
                "SELECT * FROM grooming_bookings WHERE id = ?", (booking_id,)
            ).fetchone()
            db.execute(
                "UPDATE grooming_bookings SET status = ? WHERE id = ?",
                (status, booking_id),
            )
            if booking:
                create_notification(
                    db, booking["user_id"], "Grooming booking updated",
                    f"Your grooming booking on {booking['booking_date']} at {booking['booking_time']} is now: {status}.",
                    "/grooming-bookings",
                )
            log_admin_action(db, "grooming_booking.status", f"Booking #{booking_id}: {status}")
            db.commit()
            flash("Grooming booking updated.", "success")
        return redirect(url_for("admin.grooming_bookings"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    sort = request.args.get("sort", "date_desc")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = """
        FROM grooming_bookings g JOIN users u ON u.id = g.user_id
        LEFT JOIN pets p ON p.id = g.pet_id
        WHERE 1=1
    """
    params = []
    if query:
        base_sql += " AND (u.full_name LIKE ? OR u.email LIKE ? OR g.id LIKE ? OR p.name LIKE ? OR g.package LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern, pattern, pattern])
    if status_filter:
        base_sql += " AND g.status = ?"
        params.append(status_filter)

    order_clauses = {
        "date_desc": "g.booking_date DESC, g.booking_time DESC",
        "date_asc": "g.booking_date ASC, g.booking_time ASC",
        "name": "u.full_name ASC",
        "status": "g.status ASC, g.booking_date DESC",
    }

    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT g.*, u.full_name AS customer_name, p.name AS pet_name " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["date_desc"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    rows = db.execute(sql, params).fetchall()

    return render_template(
        "admin/grooming_bookings.html",
        bookings=rows,
        statuses=sorted(BOOKING_STATUSES),
        query=query,
        status_filter=status_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/boarding-facilities", methods=["GET", "POST"])
@admin_required
def boarding_facilities():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        action = request.form.get("action")
        facility_id = _integer(request.form.get("facility_id"), 1)
        if action == "toggle" and facility_id:
            db.execute(
                "UPDATE boarding_facilities SET is_active = 1 - is_active WHERE id = ?",
                (facility_id,),
            )
            log_admin_action(db, "boarding_facility.toggle", f"Facility #{facility_id}")
            db.commit()
            flash("Facility status updated.", "success")
        elif action == "save":
            name = request.form.get("name", "").strip()
            accommodation = request.form.get("accommodation_type", "").strip()
            description = request.form.get("description", "").strip()
            daily_rate = _money(request.form.get("daily_rate"))
            capacity = _integer(request.form.get("capacity"), 1, 10000)
            photo_url = _photo_for_form("photo_upload", _image_reference(request.form.get("photo_url")))
            vaccination_required = 1 if request.form.get("vaccination_required") else 0
            required_vaccinations = ", ".join(
                part.strip() for part in request.form.get("required_vaccinations", "").split(",") if part.strip()
            )[:300]
            checkin_time = request.form.get("checkin_time", "14:00").strip() or "14:00"
            checkout_time = request.form.get("checkout_time", "11:00").strip() or "11:00"
            if (
                not name or len(name) > 120 or not accommodation or len(accommodation) > 120
                or len(description) > 2000 or daily_rate is None or capacity is None
                or photo_url is None or not valid_time(checkin_time) or not valid_time(checkout_time)
            ):
                flash("Enter a name, accommodation type, non-negative rate, capacity and valid times.", "error")
            else:
                db.execute("BEGIN IMMEDIATE")
                if facility_id and not _capacity_fits_existing(db, facility_id, capacity):
                    db.rollback()
                    flash("Capacity cannot be lower than current reservations.", "error")
                else:
                    try:
                        if facility_id:
                            db.execute(
                                """
                                UPDATE boarding_facilities
                                SET name = ?, accommodation_type = ?, description = ?,
                                    daily_rate = ?, capacity = ?, photo_url = ?,
                                    vaccination_required = ?, required_vaccinations = ?,
                                    checkin_time = ?, checkout_time = ?
                                WHERE id = ?
                                """,
                                (name, accommodation, description, daily_rate, capacity,
                                 photo_url, vaccination_required, required_vaccinations,
                                 checkin_time, checkout_time, facility_id),
                            )
                            log_admin_action(db, "boarding_facility.update", f"Facility #{facility_id}: {name}")
                        else:
                            db.execute(
                                """
                                INSERT INTO boarding_facilities
                                    (name, accommodation_type, description, daily_rate, capacity,
                                     photo_url, vaccination_required, required_vaccinations,
                                     checkin_time, checkout_time)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (name, accommodation, description, daily_rate, capacity,
                                 photo_url, vaccination_required, required_vaccinations,
                                 checkin_time, checkout_time),
                            )
                            log_admin_action(db, "boarding_facility.create", f"Facility: {name}")
                        db.commit()
                        flash("Boarding facility saved.", "success")
                    except INTEGRITY_ERRORS:
                        db.rollback()
                        flash("A facility with that name already exists.", "error")
        else:
            flash("Invalid facility action.", "error")
        return redirect(url_for("admin.boarding_facilities"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    active_filter = request.args.get("active", "").strip()
    sort = request.args.get("sort", "name")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = "FROM boarding_facilities WHERE 1=1"
    params = []
    if query:
        base_sql += " AND (name LIKE ? OR accommodation_type LIKE ? OR description LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern])
    if active_filter:
        base_sql += " AND is_active = ?"
        params.append(int(active_filter))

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
        "admin/boarding_facilities.html",
        facilities=facilities,
        query=query,
        active_filter=active_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


def _capacity_fits_existing(db, facility_id, capacity):
    rows = db.execute(
        """
        SELECT check_in, check_out FROM boarding_reservations
        WHERE facility_id = ?
          AND status IN ('Pending', 'Confirmed', 'Checked in')
        """,
        (facility_id,),
    ).fetchall()
    days = set()
    for row in rows:
        try:
            start = date.fromisoformat(row["check_in"])
            end = date.fromisoformat(row["check_out"])
        except ValueError:
            return False
        while start < end:
            days.add(start.isoformat())
            start += timedelta(days=1)
    for day in days:
        occupied = db.execute(
            """
            SELECT COUNT(*) FROM boarding_reservations
            WHERE facility_id = ? AND check_in <= ? AND check_out > ?
              AND status IN ('Pending', 'Confirmed', 'Checked in')
            """,
            (facility_id, day, day),
        ).fetchone()[0]
        if occupied > capacity:
            return False
    return True


@admin_bp.route("/boarding-bookings", methods=["GET", "POST"])
@admin_required
def boarding_bookings():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        booking_id = _integer(request.form.get("booking_id"), 1)
        facility_id = _integer(request.form.get("facility_id"), 1)
        status = request.form.get("status", "")
        booking = db.execute(
            "SELECT * FROM boarding_reservations WHERE id = ?", (booking_id,)
        ).fetchone() if booking_id else None
        if not booking or status not in BOARDING_STATUSES:
            flash("Choose a valid boarding reservation and status.", "error")
        elif status in {"Pending", "Confirmed", "Checked in"} and not facility_id:
            flash("Select a facility before confirming a reservation.", "error")
        else:
            db.execute("BEGIN IMMEDIATE")
            if status in {"Pending", "Confirmed", "Checked in"} and not boarding_capacity_available(
                db, facility_id, booking["check_in"], booking["check_out"],
                exclude_reservation_id=booking_id,
            ):
                db.rollback()
                flash("The facility has insufficient capacity for those dates.", "error")
                return redirect(url_for("admin.boarding_bookings"))
            facility = db.execute(
                "SELECT * FROM boarding_facilities WHERE id = ?", (facility_id,)
            ).fetchone() if facility_id else None
            if status in {"Pending", "Confirmed", "Checked in"} and not facility:
                db.rollback()
                flash("Select a valid boarding facility.", "error")
                return redirect(url_for("admin.boarding_bookings"))
            charge = booking["estimated_charge"]
            room_type = booking["room_type"]
            if facility:
                nights = (date.fromisoformat(booking["check_out"]) - date.fromisoformat(booking["check_in"])).days
                charge = nights * facility["daily_rate"]
                room_type = facility["accommodation_type"]
            actual_check_in = booking["actual_check_in"]
            actual_check_out = booking["actual_check_out"]
            if status == "Checked in" and not actual_check_in:
                actual_check_in = datetime.now().isoformat(timespec="seconds")
            if status == "Checked out":
                actual_check_out = datetime.now().isoformat(timespec="seconds")
            db.execute(
                """
                UPDATE boarding_reservations
                SET status = ?, facility_id = COALESCE(?, facility_id),
                    room_type = ?, estimated_charge = ?,
                    actual_check_in = ?, actual_check_out = ?
                WHERE id = ?
                """,
                (
                    status, facility_id, room_type, charge,
                    actual_check_in, actual_check_out, booking_id,
                ),
            )
            create_notification(
                db, booking["user_id"], "Boarding reservation updated",
                f"Your boarding stay from {booking['check_in']} to {booking['check_out']} is now: {status}.",
                "/boarding-reservations",
            )
            log_admin_action(db, "boarding_booking.status", f"Reservation #{booking_id}: {status}")
            db.commit()
            flash("Boarding reservation updated.", "success")
        return redirect(url_for("admin.boarding_bookings"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    facility_filter = request.args.get("facility_id", "").strip()
    sort = request.args.get("sort", "date_desc")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = """
        FROM boarding_reservations b JOIN users u ON u.id = b.user_id
        LEFT JOIN pets p ON p.id = b.pet_id
        LEFT JOIN boarding_facilities f ON f.id = b.facility_id
        WHERE 1=1
    """
    params = []
    if query:
        base_sql += " AND (u.full_name LIKE ? OR u.email LIKE ? OR b.id LIKE ? OR p.name LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern, pattern])
    if status_filter:
        base_sql += " AND b.status = ?"
        params.append(status_filter)
    if facility_filter:
        base_sql += " AND b.facility_id = ?"
        params.append(facility_filter)

    order_clauses = {
        "date_desc": "b.check_in DESC",
        "date_asc": "b.check_in ASC",
        "name": "u.full_name ASC",
        "status": "b.status ASC, b.check_in DESC",
    }

    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT b.*, u.full_name AS customer_name, p.name AS pet_name, f.name AS facility_name " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["date_desc"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    rows = db.execute(sql, params).fetchall()

    facilities = db.execute(
        "SELECT id, name FROM boarding_facilities WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    return render_template(
        "admin/boarding_bookings.html",
        bookings=rows,
        facilities=facilities,
        statuses=sorted(BOARDING_STATUSES),
        query=query,
        status_filter=status_filter,
        facility_filter=facility_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/categories", methods=["GET", "POST"])
@admin_required
def categories():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        action = request.form.get("action")
        category_id = _integer(request.form.get("category_id"), 1)
        if action == "toggle" and category_id:
            db.execute(
                "UPDATE product_categories SET is_active = 1 - is_active WHERE id = ?",
                (category_id,),
            )
            db.commit()
            flash("Category status updated.", "success")
        elif action == "save":
            name = request.form.get("name", "").strip()
            if not name or len(name) > 80:
                flash("Enter a category name (maximum 80 characters).", "error")
            else:
                try:
                    if category_id:
                        db.execute(
                            "UPDATE product_categories SET name = ? WHERE id = ?",
                            (name, category_id),
                        )
                        db.execute(
                            "UPDATE products SET category = ? WHERE category_id = ?",
                            (name, category_id),
                        )
                    else:
                        db.execute(
                            "INSERT INTO product_categories (name) VALUES (?)", (name,)
                        )
                    db.commit()
                    flash("Product category saved.", "success")
                except INTEGRITY_ERRORS:
                    db.rollback()
                    flash("That category name already exists.", "error")
        else:
            flash("Invalid category action.", "error")
        return redirect(url_for("admin.categories"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    active_filter = request.args.get("active", "").strip()
    sort = request.args.get("sort", "name")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = """
        FROM product_categories c
        LEFT JOIN products p ON p.category_id = c.id
        WHERE 1=1
    """
    params = []
    if query:
        base_sql += " AND c.name LIKE ?"
        params.append(f"%{query}%")
    if active_filter:
        base_sql += " AND c.is_active = ?"
        params.append(int(active_filter))

    order_clauses = {
        "name": "c.name ASC",
        "count": "product_count DESC",
        "newest": "c.id DESC",
    }

    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT c.*, COUNT(p.id) AS product_count " + base_sql + " GROUP BY c.id ORDER BY " + order_clauses.get(sort, order_clauses["name"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    rows = db.execute(sql, params).fetchall()

    return render_template(
        "admin/categories.html",
        categories=rows,
        query=query,
        active_filter=active_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/products", methods=["GET", "POST"])
@admin_required
def products():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        action = request.form.get("action")
        product_id = _integer(request.form.get("product_id"), 1)
        if action == "toggle" and product_id:
            db.execute(
                "UPDATE products SET is_active = 1 - is_active WHERE id = ?",
                (product_id,),
            )
            log_admin_action(db, "product.toggle", f"Product #{product_id}")
            db.commit()
            flash("Product availability updated.", "success")
        elif action == "save":
            name = request.form.get("name", "").strip()
            category_id = _integer(request.form.get("category_id"), 1)
            description = request.form.get("description", "").strip()
            brand = request.form.get("brand", "").strip()
            specifications = request.form.get("specifications", "").strip()
            price = _money(request.form.get("price"))
            stock = _integer(request.form.get("stock"), 0, 1_000_000)
            threshold = _integer(request.form.get("low_stock_threshold"), 0, 1_000_000)
            sku = request.form.get("sku", "").strip()[:60]
            discount_percent = _integer(request.form.get("discount_percent") or "0", 0, 90)
            if discount_percent is None:
                discount_percent = 0
            featured = int(request.form.get("is_featured") == "1")
            is_sample = int(request.form.get("is_sample") == "1")
            category = db.execute(
                "SELECT name FROM product_categories WHERE id = ? AND is_active = 1",
                (category_id,),
            ).fetchone()

            image_file = request.files.get("image_upload")
            has_image_upload = bool(image_file and image_file.filename)
            image_url = None
            storage_error = None
            try:
                uploaded_image = save_uploaded_image(image_file)
            except StorageError as error:
                uploaded_image = None
                storage_error = str(error)
            invalid_image_upload = has_image_upload and uploaded_image is None
            if invalid_image_upload:
                image_url = None
            elif uploaded_image:
                image_url = uploaded_image
            else:
                image_url = _image_reference(request.form.get("image_url"))

            if invalid_image_upload:
                flash(storage_error or "Upload a supported image file under 5 MB.", "error")
            elif (
                not name or len(name) > 150 or not category or len(description) > 2000
                or len(brand) > 120 or len(specifications) > 2000 or price is None
                or stock is None or threshold is None or image_url is None
            ):
                flash("Enter valid product details, active category, price, stock and safe image URL.", "error")
            else:
                if product_id:
                    db.execute(
                        """
                        UPDATE products SET name = ?, category = ?, category_id = ?,
                            description = ?, brand = ?, specifications = ?, price = ?, stock = ?,
                            low_stock_threshold = ?, image_url = ?, is_featured = ?, is_sample = ?,
                            sku = ?, discount_percent = ?
                        WHERE id = ?
                        """,
                        (
                            name, category["name"], category_id, description, brand,
                            specifications, price, stock, threshold, image_url, featured,
                            is_sample, sku, discount_percent, product_id,
                        ),
                    )
                    log_admin_action(db, "product.update", f"Product #{product_id}: {name}")
                else:
                    db.execute(
                        """
                        INSERT INTO products
                            (name, category, category_id, description, brand, specifications,
                             price, stock, low_stock_threshold, image_url, is_featured, is_sample,
                             sku, discount_percent)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            name, category["name"], category_id, description, brand,
                            specifications, price, stock, threshold, image_url, featured, is_sample,
                            sku, discount_percent,
                        ),
                    )
                    log_admin_action(db, "product.create", f"Product: {name}")
                db.commit()
                flash("Product saved.", "success")
        elif action == "add_image" and product_id:
            image_file = request.files.get("gallery_upload")
            try:
                uploaded = save_uploaded_image(image_file)
            except StorageError as error:
                uploaded = None
                flash(str(error), "error")
            if uploaded:
                db.execute(
                    "INSERT INTO product_images (product_id, image_url) VALUES (?, ?)",
                    (product_id, uploaded),
                )
                log_admin_action(db, "product.image_add", f"Product #{product_id}")
                db.commit()
                flash("Gallery image added.", "success")
            elif image_file and image_file.filename:
                flash("Upload a supported image file under 5 MB.", "error")
        elif action == "remove_image" and product_id:
            image_id = _integer(request.form.get("image_id"), 1)
            if image_id:
                db.execute(
                    "DELETE FROM product_images WHERE id = ? AND product_id = ?",
                    (image_id, product_id),
                )
                log_admin_action(db, "product.image_remove", f"Product #{product_id}, image #{image_id}")
                db.commit()
                flash("Gallery image removed.", "success")
        else:
            flash("Invalid product action.", "error")
        return redirect(url_for("admin.products"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    category_id = request.args.get("category_id", "").strip()
    stock_filter = request.args.get("stock_filter", "").strip()  # all, low, out
    sort = request.args.get("sort", "name")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = """
        FROM products p
        LEFT JOIN product_categories c ON c.id = p.category_id
        WHERE 1=1
    """
    params = []
    if query:
        base_sql += " AND (p.name LIKE ? OR p.description LIKE ? OR p.category LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern])
    if category_id:
        base_sql += " AND p.category_id = ?"
        params.append(category_id)
    if stock_filter == "low":
        base_sql += " AND p.is_active = 1 AND p.stock > 0 AND p.stock <= p.low_stock_threshold"
    elif stock_filter == "out":
        base_sql += " AND p.stock = 0"
    elif stock_filter == "in_stock":
        base_sql += " AND p.stock > 0"

    order_clauses = {
        "name": "p.name ASC",
        "category": "c.name ASC, p.name ASC",
        "price_asc": "p.price ASC",
        "price_desc": "p.price DESC",
        "stock_asc": "p.stock ASC",
        "stock_desc": "p.stock DESC",
        "newest": "p.id DESC",
        "featured": "p.is_featured DESC, p.name ASC",
    }

    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT p.*, c.name AS category_name " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["name"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    products_list = db.execute(sql, params).fetchall()

    categories_list = db.execute(
        "SELECT id, name FROM product_categories WHERE is_active = 1 ORDER BY name"
    ).fetchall()
    gallery_rows = db.execute(
        "SELECT * FROM product_images ORDER BY product_id, id"
    ).fetchall()
    return render_template(
        "admin/products.html",
        product_images=gallery_rows,
        products=products_list,
        categories=categories_list,
        query=query,
        category_id=category_id,
        stock_filter=stock_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/orders", methods=["GET", "POST"])
@admin_required
def orders():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        order_id = _integer(request.form.get("order_id"), 1)
        status = request.form.get("status", "")
        payment_status = request.form.get("payment_status", "").strip()
        if payment_status and payment_status not in PAYMENT_STATUSES:
            flash("Choose a valid payment status.", "error")
            return redirect(url_for("admin.orders"))
        if not order_id or status not in ORDER_STATUSES:
            flash("Choose a valid order status.", "error")
        else:
            db.execute("BEGIN IMMEDIATE")
            order = db.execute(
                "SELECT * FROM orders WHERE id = ?", (order_id,)
            ).fetchone()
            if not order:
                db.rollback()
                abort(404)
            items = db.execute(
                "SELECT product_id, quantity FROM order_items WHERE order_id = ?",
                (order_id,),
            ).fetchall()
            if status == "Cancelled" and order["status"] != "Cancelled" and not order["inventory_restocked"]:
                for item in items:
                    if item["product_id"]:
                        db.execute(
                            "UPDATE products SET stock = stock + ? WHERE id = ?",
                            (item["quantity"], item["product_id"]),
                        )
                restocked = 1
            elif order["status"] == "Cancelled" and status != "Cancelled" and order["inventory_restocked"]:
                can_reactivate = True
                for item in items:
                    if item["product_id"]:
                        updated = db.execute(
                            "UPDATE products SET stock = stock - ? WHERE id = ? AND stock >= ?",
                            (item["quantity"], item["product_id"], item["quantity"]),
                        )
                        can_reactivate = can_reactivate and updated.rowcount == 1
                if not can_reactivate:
                    db.rollback()
                    flash("Insufficient stock to reopen this cancelled order.", "error")
                    return redirect(url_for("admin.orders"))
                restocked = 0
            else:
                restocked = order["inventory_restocked"]
            new_payment_status = payment_status or order["payment_status"]
            db.execute(
                "UPDATE orders SET status = ?, inventory_restocked = ?, "
                "payment_status = ?, paid_at = ? WHERE id = ?",
                (
                    status,
                    restocked,
                    new_payment_status,
                    order["paid_at"] if new_payment_status == order["payment_status"]
                    else (datetime.now().isoformat(timespec="seconds") if new_payment_status == "Paid" else None),
                    order_id,
                ),
            )
            db.execute(
                "INSERT INTO order_events (order_id, status, note) VALUES (?, ?, ?)",
                (order_id, status, f"Status changed from {order['status']} to {status}."),
            )
            if payment_status and payment_status != order["payment_status"]:
                db.execute(
                    "INSERT INTO order_events (order_id, status, note) VALUES (?, ?, ?)",
                    (
                        order_id,
                        status,
                        f"Payment status changed from {order['payment_status']} to {payment_status}.",
                    ),
                )
                log_admin_action(
                    db,
                    "order.payment",
                    f"Order #{order_id}: payment {order['payment_status']} -> {payment_status}",
                )
            create_notification(
                db, order["user_id"], f"Order #{order_id} updated",
                f"Your order status is now: {status}.", f"/orders/{order_id}",
            )
            log_admin_action(db, "order.status", f"Order #{order_id}: {order['status']} -> {status}")
            db.commit()
            flash("Order status updated.", "success")
            try:
                user = db.execute("SELECT full_name, email FROM users WHERE id = ?", (order["user_id"],)).fetchone()
                if user:
                    send_order_status_update(user["email"], user["full_name"], order_id, order["status"], status)
            except Exception:
                pass
        return redirect(url_for("admin.orders"))

    # GET: search, filter, sort, pagination
    query = request.args.get("q", "").strip()
    status_filter = request.args.get("status", "").strip()
    sort = request.args.get("sort", "newest")
    page = max(1, int(request.args.get("page", 1)))
    per_page = 20

    base_sql = """
        FROM orders o JOIN users u ON u.id = o.user_id
        WHERE 1=1
    """
    params = []
    if query:
        base_sql += " AND (u.full_name LIKE ? OR u.email LIKE ? OR o.id LIKE ?)"
        pattern = f"%{query}%"
        params.extend([pattern, pattern, pattern])
    if status_filter:
        base_sql += " AND o.status = ?"
        params.append(status_filter)

    order_clauses = {
        "newest": "o.created_at DESC",
        "oldest": "o.created_at ASC",
        "total_asc": "o.total ASC",
        "total_desc": "o.total DESC",
        "status": "o.status ASC, o.created_at DESC",
    }

    # Count total
    count_sql = "SELECT COUNT(*) " + base_sql
    total = db.execute(count_sql, params).fetchone()[0]
    total_pages = max(1, (total + per_page - 1) // per_page)
    page = min(page, total_pages)
    offset = (page - 1) * per_page

    # Data query
    sql = "SELECT o.*, u.full_name AS customer_name, u.email AS customer_email " + base_sql + " ORDER BY " + order_clauses.get(sort, order_clauses["newest"]) + " LIMIT ? OFFSET ?"
    params.extend([per_page, offset])
    rows = db.execute(sql, params).fetchall()

    return render_template(
        "admin/orders.html",
        orders=rows,
        statuses=sorted(ORDER_STATUSES),
        query=query,
        status_filter=status_filter,
        sort=sort,
        page=page,
        total_pages=total_pages,
        total=total,
    )


@admin_bp.route("/business-settings", methods=["GET", "POST"])
@admin_required
def business_settings():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        business_name = request.form.get("business_name", "").strip()
        business_address = request.form.get("business_address", "").strip()
        contact_phone = request.form.get("contact_phone", "").strip()
        business_email = request.form.get("business_email", "").strip().lower()
        working_days = request.form.get("working_days", "").strip()
        opening_hours = request.form.get("opening_hours", "").strip()
        closing_hours = request.form.get("closing_hours", "").strip()
        business_description = request.form.get("business_description", "").strip()
        facebook_url = request.form.get("facebook_url", "").strip()
        instagram_url = request.form.get("instagram_url", "").strip()
        currency = request.form.get("currency", "INR").strip().upper()
        time_zone = request.form.get("time_zone", "UTC").strip() or "UTC"
        service_policy = request.form.get("service_policy", "").strip()[:5000]
        from routes import CURRENCY_SYMBOLS
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(time_zone)
            valid_zone = True
        except Exception:
            valid_zone = False
        current_row = db.execute("SELECT logo_url FROM business_settings WHERE id = 1").fetchone()
        logo_url = current_row["logo_url"] if current_row and "logo_url" in current_row.keys() else None
        logo_file = request.files.get("logo_upload")
        if logo_file and logo_file.filename:
            try:
                uploaded_logo = save_uploaded_image(logo_file)
            except StorageError as error:
                uploaded_logo = None
                flash(str(error), "error")
                return redirect(url_for("admin.business_settings"))
            if uploaded_logo:
                logo_url = uploaded_logo
            else:
                flash("Upload a supported logo image under 5 MB.", "error")
                return redirect(url_for("admin.business_settings"))
        social_ok = all(
            (not url) or (url.startswith("https://") and len(url) <= 200 and " " not in url)
            for url in (facebook_url, instagram_url)
        )

        if currency not in CURRENCY_SYMBOLS:
            flash("Choose a supported currency.", "error")
        elif not valid_zone:
            flash("Enter a valid time zone name such as Asia/Kolkata or UTC.", "error")
        elif not social_ok:
            flash("Social links must be full https:// addresses.", "error")
        elif not business_name:
            flash("Business name is required.", "error")
        elif business_email and not EMAIL_PATTERN.match(business_email):
            flash("Enter a valid business email address.", "error")
        elif opening_hours and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", opening_hours):
            flash("Opening hours must be in HH:MM format (24-hour).", "error")
        elif closing_hours and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", closing_hours):
            flash("Closing hours must be in HH:MM format (24-hour).", "error")
        else:
            db.execute(
                """
                UPDATE business_settings SET
                    business_name = ?,
                    business_address = ?,
                    contact_phone = ?,
                    business_email = ?,
                    working_days = ?,
                    opening_hours = ?,
                    closing_hours = ?,
                    business_description = ?,
                    facebook_url = ?,
                    instagram_url = ?,
                    currency = ?,
                    time_zone = ?,
                    logo_url = ?,
                    service_policy = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = 1
                """,
                (
                    business_name,
                    business_address or None,
                    contact_phone or None,
                    business_email or None,
                    working_days,
                    opening_hours,
                    closing_hours,
                    business_description or None,
                    facebook_url or "",
                    instagram_url or "",
                    currency,
                    time_zone,
                    logo_url,
                    service_policy or None,
                ),
            )
            log_admin_action(db, "business_settings.update", "Business settings changed")
            db.commit()
            flash("Business settings updated.", "success")
            return redirect(url_for("admin.business_settings"))

    settings = db.execute("SELECT * FROM business_settings WHERE id = 1").fetchone()
    return render_template("admin/business_settings.html", settings=settings)



@admin_bp.route("/messages", methods=["GET", "POST"])
@admin_required
def messages():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        message_id = _integer(request.form.get("message_id"), 1)
        status = request.form.get("status", "")
        if not message_id or status not in {"New", "Read", "Resolved"}:
            flash("Choose a valid message and status.", "error")
        else:
            db.execute(
                "UPDATE contact_messages SET status = ?, updated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, message_id),
            )
            log_admin_action(db, "contact_message.status", f"Message #{message_id}: {status}")
            db.commit()
            flash("Message updated.", "success")
        return redirect(url_for("admin.messages"))
    status_filter = request.args.get("status", "").strip()
    rows = db.execute(
        "SELECT * FROM contact_messages WHERE (? = '' OR status = ?) ORDER BY created_at DESC LIMIT 200",
        (status_filter, status_filter),
    ).fetchall()
    return render_template("admin/messages.html", messages=rows, status_filter=status_filter)


@admin_bp.route("/reviews", methods=["GET", "POST"])
@admin_required
def reviews():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        review_id = _integer(request.form.get("review_id"), 1)
        action = request.form.get("action", "")
        review = db.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone() if review_id else None
        if not review or action not in {"approve", "reject", "delete"}:
            flash("Choose a valid review and action.", "error")
        elif action == "delete":
            db.execute("DELETE FROM reviews WHERE id = ?", (review_id,))
            log_admin_action(db, "review.delete", f"Review #{review_id}")
            db.commit()
            flash("Review deleted.", "success")
        else:
            status = "Approved" if action == "approve" else "Rejected"
            db.execute(
                "UPDATE reviews SET status = ?, moderated_at = CURRENT_TIMESTAMP WHERE id = ?",
                (status, review_id),
            )
            if status == "Approved":
                create_notification(
                    db, review["user_id"], "Review approved",
                    "Thank you. Your review is now published on PET HUB.", "/reviews",
                )
            log_admin_action(db, f"review.{action}", f"Review #{review_id}")
            db.commit()
            flash(f"Review {status.lower()}.", "success")
        return redirect(url_for("admin.reviews"))
    rows = db.execute(
        "SELECT r.*, u.full_name AS reviewer, u.email AS reviewer_email "
        "FROM reviews r JOIN users u ON u.id = r.user_id ORDER BY created_at DESC LIMIT 200"
    ).fetchall()
    return render_template("admin/reviews.html", reviews=rows)


@admin_bp.route("/audit-log")
@admin_required
def audit_log():
    rows = get_db().execute(
        "SELECT l.*, a.email AS admin_email FROM admin_audit_log l "
        "LEFT JOIN admins a ON a.id = l.admin_id ORDER BY l.created_at DESC, l.id DESC LIMIT 300"
    ).fetchall()
    return render_template("admin/audit_log.html", entries=rows)


@admin_bp.route("/reports")
@admin_required
def reports():
    db = get_db()
    appointment_status = db.execute(
        "SELECT status, COUNT(*) AS count FROM appointments GROUP BY status ORDER BY status"
    ).fetchall()
    grooming_status = db.execute(
        "SELECT status, COUNT(*) AS count FROM grooming_bookings GROUP BY status ORDER BY status"
    ).fetchall()
    boarding_status = db.execute(
        "SELECT status, COUNT(*) AS count FROM boarding_reservations GROUP BY status ORDER BY status"
    ).fetchall()
    order_status = db.execute(
        "SELECT status, COUNT(*) AS count, COALESCE(SUM(total), 0) AS value, "
        "COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN total ELSE 0 END), 0) AS paid_value "
        "FROM orders GROUP BY status ORDER BY status"
    ).fetchall()
    paid_summary = db.execute(
        "SELECT SUM(CASE WHEN payment_status = 'Paid' THEN 1 ELSE 0 END) AS paid_orders, "
        "COALESCE(SUM(CASE WHEN payment_status = 'Paid' THEN total ELSE 0 END), 0) AS paid_total, "
        "COALESCE(SUM(CASE WHEN payment_status != 'Paid' THEN total ELSE 0 END), 0) AS unpaid_total "
        "FROM orders WHERE status != 'Cancelled'"
    ).fetchone()
    top_products = db.execute(
        "SELECT product_name, SUM(quantity) AS units_sold FROM order_items "
        "GROUP BY product_name ORDER BY units_sold DESC LIMIT 10"
    ).fetchall()
    low_stock = db.execute(
        "SELECT name, stock, low_stock_threshold FROM products "
        "WHERE is_active = 1 AND stock <= low_stock_threshold ORDER BY stock, name"
    ).fetchall()
    return render_template(
        "admin/reports.html", appointment_status=appointment_status,
        grooming_status=grooming_status, boarding_status=boarding_status,
        order_status=order_status, top_products=top_products, low_stock=low_stock,
        paid_summary=paid_summary,
    )


@admin_bp.route("/grooming-providers", methods=["GET", "POST"])
@admin_required
def grooming_providers():
    db = get_db()
    webdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        action = request.form.get("action", "")
        provider_id = _integer(request.form.get("provider_id"), 1)
        if action == "toggle" and provider_id:
            db.execute(
                "UPDATE grooming_providers SET is_active = 1 - is_active WHERE id = ?",
                (provider_id,),
            )
            log_admin_action(db, "grooming_provider.toggle", f"Provider #{provider_id}")
            db.commit()
            flash("Provider status updated.", "success")
        elif action == "save":
            full_name = request.form.get("full_name", "").strip()
            bio = request.form.get("bio", "").strip()
            photo_url = _photo_for_form("photo_upload", _image_reference(request.form.get("photo_url")))
            if (
                len(full_name) < 2 or len(full_name) > 120 or len(bio) > 1000
                or photo_url is None
            ):
                flash("Enter a provider name, short bio and safe photo URL.", "error")
            elif provider_id:
                db.execute(
                    "UPDATE grooming_providers SET full_name = ?, bio = ?, photo_url = ? WHERE id = ?",
                    (full_name, bio, photo_url, provider_id),
                )
                log_admin_action(db, "grooming_provider.update", f"Provider #{provider_id}: {full_name}")
                db.commit()
                flash("Provider updated.", "success")
            else:
                db.execute(
                    "INSERT INTO grooming_providers (full_name, bio, photo_url) VALUES (?, ?, ?)",
                    (full_name, bio, photo_url),
                )
                log_admin_action(db, "grooming_provider.create", f"Provider: {full_name}")
                db.commit()
                flash("Provider added.", "success")
        elif action == "add_availability" and provider_id:
            weekday = _integer(request.form.get("weekday"), 0, 6)
            opens_at = request.form.get("opens_at", "")
            closes_at = request.form.get("closes_at", "")
            slot_minutes = _integer(request.form.get("slot_minutes"), 10, 240)
            if (
                weekday is None or not valid_time(opens_at) or not valid_time(closes_at)
                or opens_at >= closes_at or slot_minutes is None
            ):
                flash("Enter a valid weekday, opening interval and slot length.", "error")
            else:
                overlap = db.execute(
                    "SELECT 1 FROM grooming_provider_availability "
                    "WHERE provider_id = ? AND weekday = ? AND is_active = 1 "
                    "AND opens_at < ? AND closes_at > ?",
                    (provider_id, weekday, closes_at, opens_at),
                ).fetchone()
                if overlap:
                    flash("Availability intervals may not overlap.", "error")
                else:
                    db.execute(
                        "INSERT INTO grooming_provider_availability "
                        "(provider_id, weekday, opens_at, closes_at, slot_minutes) "
                        "VALUES (?, ?, ?, ?, ?)",
                        (provider_id, weekday, opens_at, closes_at, slot_minutes),
                    )
                    log_admin_action(db, "grooming_provider.availability_add",
                                     f"Provider #{provider_id}: {weekday} {opens_at}-{closes_at}")
                    db.commit()
                    flash("Provider availability added.", "success")
        elif action == "remove_availability":
            db.execute(
                "DELETE FROM grooming_provider_availability WHERE id = ? AND provider_id = ?",
                (_integer(request.form.get("availability_id"), 1), provider_id),
            )
            log_admin_action(db, "grooming_provider.availability_remove", f"Provider #{provider_id}")
            db.commit()
            flash("Provider availability removed.", "success")
        else:
            flash("Invalid provider action.", "error")
        return redirect(url_for("admin.grooming_providers"))
    providers = db.execute("SELECT * FROM grooming_providers ORDER BY full_name").fetchall()
    availability = db.execute(
        "SELECT * FROM grooming_provider_availability ORDER BY provider_id, weekday, opens_at"
    ).fetchall()
    return render_template(
        "admin/grooming_providers.html", providers=providers,
        availability=availability, weekdays=webdays,
    )


@admin_bp.route("/account", methods=["GET", "POST"])
@admin_required
def account():
    db = get_db()
    if request.method == "POST":
        if not valid_admin_csrf():
            abort(403)
        current = request.form.get("current_password", "")
        new = request.form.get("new_password", "")
        confirm = request.form.get("confirm_password", "")
        admin = db.execute(
            "SELECT * FROM admins WHERE id = ?", (session["admin_id"],)
        ).fetchone()
        problem = _admin_password_problem(new, confirm)
        if not admin or not check_password_hash(admin["password_hash"], current):
            flash("Current password is incorrect.", "error")
        elif problem:
            flash(problem, "error")
        elif new == current:
            flash("Choose a new password that differs from the current one.", "error")
        else:
            db.execute(
                "UPDATE admins SET password_hash = ?, session_version = session_version + 1 "
                "WHERE id = ?",
                (generate_password_hash(new), admin["id"]),
            )
            log_admin_action(db, "admin.password_change", f"Admin #{admin['id']}")
            db.commit()
            session.clear()
            flash("Password changed. Sign in again with the new password.", "success")
            return redirect(url_for("admin.login"))
    admin = db.execute(
        "SELECT id, email, full_name FROM admins WHERE id = ?", (session["admin_id"],)
    ).fetchone()
    return render_template("admin/account.html", admin=admin)


def register_admin_cli(app):
    @app.cli.command("provision-admin")
    def provision_admin():
        """Create an administrator using hidden interactive prompts."""
        email = click.prompt("Administrator email").strip().lower()
        full_name = click.prompt("Administrator full name").strip()
        password = click.prompt(
            "Administrator password", hide_input=True, confirmation_prompt=True
        )
        if not EMAIL_PATTERN.match(email) or len(full_name) < 2:
            raise click.ClickException("Enter a valid email address and full name.")
        if len(password) < 12 or len(password) > 128:
            raise click.ClickException("Administrator password must be 12-128 characters.")
        if not re.search(r"[A-Z]", password):
            raise click.ClickException("Administrator password must contain at least one uppercase letter.")
        if not re.search(r"[a-z]", password):
            raise click.ClickException("Administrator password must contain at least one lowercase letter.")
        if not re.search(r"\d", password):
            raise click.ClickException("Administrator password must contain at least one number.")
        if not re.search(r"[!@#$%^&*()_+\-=\[\]{};':\"\\|,.<>\/?]", password):
            raise click.ClickException("Administrator password must contain at least one special character.")
        db = get_db()
        try:
            db.execute(
                "INSERT INTO admins (email, full_name, password_hash) VALUES (?, ?, ?)",
                (email, full_name, generate_password_hash(password)),
            )
            db.commit()
        except INTEGRITY_ERRORS as exc:
            db.rollback()
            raise click.ClickException("An administrator with that email already exists.") from exc
        click.echo(f"Administrator provisioned: {email}")

    @app.cli.command("reset-admin-password")
    @click.option("--email", prompt="Administrator email")
    def reset_admin_password(email):
        """Reset an administrator password with hidden prompts."""
        with app.app_context():
            db = get_db()
            admin = db.execute(
                "SELECT * FROM admins WHERE email = ?", (email.strip().lower(),)
            ).fetchone()
            if not admin:
                raise click.ClickException("No administrator with that email exists.")
            password = click.prompt(
                "New administrator password", hide_input=True, confirmation_prompt=True
            )
            problem = _admin_password_problem(password, password)
            if problem:
                raise click.ClickException(problem)
            db.execute(
                "UPDATE admins SET password_hash = ?, session_version = session_version + 1 "
                "WHERE id = ?",
                (generate_password_hash(password), admin["id"]),
            )
            db.execute(
                "INSERT INTO admin_audit_log (admin_id, action, details) VALUES (?, ?, ?)",
                (None, "admin.password_reset_cli", f"Admin #{admin['id']}"),
            )
            db.commit()
        click.echo("Administrator password reset. All existing admin sessions are invalid.")

    @app.cli.command("check-database")
    def check_database():
        """Check database connectivity without printing credentials."""
        from urllib.parse import urlparse

        from database.db import get_db

        database_url = app.config.get("DATABASE_URL")
        if database_url:
            parsed = urlparse(database_url)
            detail = (
                f"host={parsed.hostname or 'unknown'}, "
                f"database={parsed.path.lstrip('/') or 'unknown'}"
            )
            expected = "PostgreSQL"
        else:
            detail = "SQLite"
            expected = "SQLite"
        try:
            with app.app_context():
                db = get_db()
                db.execute("SELECT 1").fetchone()
                backend = "PostgreSQL" if getattr(db, "is_postgres", False) else "SQLite"
        except Exception as exc:
            raise click.ClickException(
                f"Database connection failed ({expected}, {detail}). "
                "Check the configured environment variables. Credentials are not shown."
            ) from exc
        click.echo(f"Database connection OK: {backend} ({detail}).")
        if app.config.get("DATABASE_IS_TEMPORARY"):
            click.echo("Warning: temporary storage detected. Data will not persist on restart.")
