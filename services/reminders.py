"""Scheduled reminder processing for vaccinations, appointments and stays."""

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from database.business import create_notification
from services.email import send_email


def business_today(db, now=None):
    """Return today's date in the configured business time zone."""
    row = db.execute("SELECT time_zone FROM business_settings WHERE id = 1").fetchone()
    zone_name = (row["time_zone"] if row and row["time_zone"] else "UTC") or "UTC"
    try:
        zone = ZoneInfo(zone_name)
    except Exception:
        zone = ZoneInfo("UTC")
    reference = now or datetime.now(timezone.utc)
    if reference.tzinfo is None:
        reference = reference.replace(tzinfo=ZoneInfo("UTC"))
    return reference.astimezone(zone).date()


def _already_logged(db, reminder_type, ref_id, due_date):
    return db.execute(
        "SELECT 1 FROM reminder_log WHERE reminder_type = ? AND ref_id = ? AND due_date = ?",
        (reminder_type, ref_id, due_date),
    ).fetchone() is not None


def _deliver(db, reminder_type, ref_id, due_date, user_id, email, title, message, link, subject):
    if _already_logged(db, reminder_type, ref_id, due_date):
        return False
    create_notification(db, user_id, title, message, link)
    channel = "in_app"
    if email:
        try:
            if send_email(email, subject, message, purpose="reminder"):
                channel = "in_app+email"
        except Exception:
            channel = "in_app"
    db.execute(
        "INSERT INTO reminder_log (reminder_type, ref_id, due_date, channel) VALUES (?, ?, ?, ?)",
        (reminder_type, ref_id, due_date, channel),
    )
    return True


def run_reminders(db, today=None):
    """Create reminders once per item and due date. Returns counts by type."""
    today = today or business_today(db)
    tomorrow = (today + timedelta(days=1)).isoformat()
    soon = (today + timedelta(days=7)).isoformat()
    recent = (today - timedelta(days=7)).isoformat()
    counts = {"vaccinations": 0, "appointments": 0, "grooming": 0, "boarding": 0}

    vaccination_rows = db.execute(
        """
        SELECT v.id, v.vaccine_name, v.next_due_on, p.name AS pet_name,
               u.id AS user_id, u.email
        FROM pet_vaccinations v
        JOIN pets p ON p.id = v.pet_id
        JOIN users u ON u.id = p.user_id
        WHERE v.next_due_on IS NOT NULL AND v.next_due_on != ''
          AND v.next_due_on >= ? AND v.next_due_on <= ?
        """,
        (recent, soon),
    ).fetchall()
    for row in vaccination_rows:
        title = f"Vaccination due for {row['pet_name']}"
        message = (
            f"{row['vaccine_name']} for {row['pet_name']} is due on {row['next_due_on']}. "
            "Review the health record and contact your veterinarian."
        )
        if _deliver(
            db, "vaccination", row["id"], row["next_due_on"], row["user_id"], row["email"],
            title, message, "/pet-health", title,
        ):
            counts["vaccinations"] += 1

    appointment_rows = db.execute(
        """
        SELECT a.id, a.appointment_date, a.appointment_time, p.name AS pet_name,
               d.full_name AS doctor_name, u.id AS user_id, u.email
        FROM appointments a
        JOIN users u ON u.id = a.user_id
        LEFT JOIN pets p ON p.id = a.pet_id
        LEFT JOIN doctors d ON d.id = a.doctor_id
        WHERE a.appointment_date = ? AND a.status IN ('Pending', 'Confirmed')
        """,
        (tomorrow,),
    ).fetchall()
    for row in appointment_rows:
        title = f"Clinic appointment tomorrow for {row['pet_name'] or 'your pet'}"
        doctor = f" with {row['doctor_name']}" if row["doctor_name"] else ""
        message = f"Your clinic appointment is on {row['appointment_date']} at {row['appointment_time']}{doctor}."
        if _deliver(
            db, "appointment", row["id"], row["appointment_date"], row["user_id"], row["email"],
            title, message, "/clinic-appointments", title,
        ):
            counts["appointments"] += 1

    grooming_rows = db.execute(
        """
        SELECT g.id, g.booking_date, g.booking_time, g.package, p.name AS pet_name,
               u.id AS user_id, u.email
        FROM grooming_bookings g
        JOIN users u ON u.id = g.user_id
        LEFT JOIN pets p ON p.id = g.pet_id
        WHERE g.booking_date = ? AND g.status IN ('Pending', 'Confirmed')
        """,
        (tomorrow,),
    ).fetchall()
    for row in grooming_rows:
        title = f"Grooming appointment tomorrow for {row['pet_name'] or 'your pet'}"
        message = f"{row['package']} is booked on {row['booking_date']} at {row['booking_time']}."
        if _deliver(
            db, "grooming", row["id"], row["booking_date"], row["user_id"], row["email"],
            title, message, "/grooming-bookings", title,
        ):
            counts["grooming"] += 1

    boarding_rows = db.execute(
        """
        SELECT b.id, b.check_in, p.name AS pet_name, f.name AS facility_name,
               u.id AS user_id, u.email
        FROM boarding_reservations b
        JOIN users u ON u.id = b.user_id
        LEFT JOIN pets p ON p.id = b.pet_id
        LEFT JOIN boarding_facilities f ON f.id = b.facility_id
        WHERE b.check_in = ? AND b.status IN ('Pending', 'Confirmed')
        """,
        (tomorrow,),
    ).fetchall()
    for row in boarding_rows:
        title = f"Boarding check-in tomorrow for {row['pet_name'] or 'your pet'}"
        message = f"Your stay at {row['facility_name'] or 'the boarding facility'} starts on {row['check_in']}."
        if _deliver(
            db, "boarding", row["id"], row["check_in"], row["user_id"], row["email"],
            title, message, "/boarding-reservations", title,
        ):
            counts["boarding"] += 1

    db.commit()
    return counts
