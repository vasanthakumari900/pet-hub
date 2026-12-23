from pathlib import Path

path = Path('routes/admin.py')
source = path.read_text(encoding='utf-8')
marker = '\ndef register_admin_cli(app):'
new_routes = r'''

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
        "SELECT status, COUNT(*) AS count, COALESCE(SUM(total), 0) AS value FROM orders GROUP BY status ORDER BY status"
    ).fetchall()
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
            photo_url = _image_reference(request.form.get("photo_url")) or None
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

'''
if '@admin_bp.route("/messages"' not in source:
    source = source.replace(marker, new_routes + marker, 1)
    path.write_text(source, encoding='utf-8')
    print('appended')
else:
    print('already appended')
