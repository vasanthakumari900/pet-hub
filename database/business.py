"""Shared scheduling, capacity, and login-throttling operations."""

from datetime import date, datetime, time, timedelta
import re


def valid_time(value):
    return bool(re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", value or ""))


def available_doctor_slots(
    db, doctor_id, appointment_day, exclude_appointment_id=None
):
    try:
        day = date.fromisoformat(appointment_day)
        doctor_id = int(doctor_id)
    except (TypeError, ValueError):
        return []
    if day < date.today():
        return []

    schedules = db.execute(
        """
        SELECT opens_at, closes_at, slot_minutes
        FROM doctor_availability
        WHERE doctor_id = ? AND weekday = ? AND is_active = 1
        """,
        (doctor_id, day.weekday()),
    ).fetchall()
    booked_query = """
        SELECT appointment_time FROM appointments
        WHERE doctor_id = ? AND appointment_date = ? AND status != 'Cancelled'
    """
    booked_params = [doctor_id, day.isoformat()]
    if exclude_appointment_id is not None:
        booked_query += " AND id != ?"
        booked_params.append(exclude_appointment_id)
    booked = {
        row["appointment_time"]
        for row in db.execute(booked_query, booked_params).fetchall()
    }

    slots = set()
    for schedule in schedules:
        try:
            opening = time.fromisoformat(schedule["opens_at"])
            closing = time.fromisoformat(schedule["closes_at"])
        except ValueError:
            continue
        start = datetime.combine(day, opening)
        end = datetime.combine(day, closing)
        step = timedelta(minutes=schedule["slot_minutes"])
        while start + step <= end:
            slot = start.strftime("%H:%M")
            if slot not in booked:
                slots.add(slot)
            start += step
    return sorted(slots)


def _minutes(value):
    try:
        hours, minutes = value.split(":")
        return int(hours) * 60 + int(minutes)
    except (AttributeError, ValueError):
        return None


def _time_label(total_minutes):
    return f"{total_minutes // 60:02d}:{total_minutes % 60:02d}"


def grooming_slot_available(
    db, provider_id, booking_day, start_time, duration_minutes, exclude_booking_id=None
):
    """Return True if a provider has no overlapping active booking."""
    try:
        day = date.fromisoformat(booking_day)
        provider_id = int(provider_id)
    except (TypeError, ValueError):
        return False
    if day < date.today():
        return False
    start = _minutes(start_time)
    if start is None or not duration_minutes or duration_minutes < 10:
        return False
    end = start + int(duration_minutes)
    schedules = db.execute(
        """
        SELECT opens_at, closes_at FROM grooming_provider_availability
        WHERE provider_id = ? AND weekday = ? AND is_active = 1
        """,
        (provider_id, day.weekday()),
    ).fetchall()
    inside_schedule = False
    for schedule in schedules:
        opens = _minutes(schedule["opens_at"])
        closes = _minutes(schedule["closes_at"])
        if opens is not None and closes is not None and opens <= start and end <= closes:
            inside_schedule = True
            break
    if not inside_schedule:
        return False
    query = """
        SELECT id FROM grooming_bookings
        WHERE provider_id = ? AND booking_date = ? AND status != 'Cancelled'
          AND booking_time < ?
          AND COALESCE(booking_end_time, booking_time) > ?
    """
    params = [provider_id, day.isoformat(), _time_label(end), start_time]
    if exclude_booking_id is not None:
        query += " AND id != ?"
        params.append(exclude_booking_id)
    return db.execute(query, params).fetchone() is None


def available_grooming_slots(db, provider_id, booking_day, duration_minutes, exclude_booking_id=None):
    try:
        day = date.fromisoformat(booking_day)
        provider_id = int(provider_id)
        duration = int(duration_minutes)
    except (TypeError, ValueError):
        return []
    if day < date.today() or duration < 10:
        return []
    schedules = db.execute(
        """
        SELECT opens_at, closes_at, slot_minutes FROM grooming_provider_availability
        WHERE provider_id = ? AND weekday = ? AND is_active = 1
        """,
        (provider_id, day.weekday()),
    ).fetchall()
    slots = set()
    for schedule in schedules:
        opens = _minutes(schedule["opens_at"])
        closes = _minutes(schedule["closes_at"])
        step = schedule["slot_minutes"] or 30
        if opens is None or closes is None:
            continue
        current = opens
        while current + duration <= closes:
            label = _time_label(current)
            if grooming_slot_available(
                db, provider_id, day.isoformat(), label, duration, exclude_booking_id
            ):
                slots.add(label)
            current += step
    return sorted(slots)


def split_vaccinations(value):
    return [part.strip() for part in (value or "").split(",") if part.strip()]


def pet_vaccination_status(db, pet_id, required_vaccinations, check_in_date, default_required=False):
    """Check required vaccine records for a pet against a boarding check-in date."""
    names = split_vaccinations(required_vaccinations)
    if not names and default_required:
        names = ["Rabies"]
    if not names:
        return {"required": [], "missing": [], "verified": True}
    if not pet_id:
        return {"required": names, "missing": names, "verified": False}
    records = db.execute(
        "SELECT vaccine_name, next_due_on FROM pet_vaccinations WHERE pet_id = ?",
        (pet_id,),
    ).fetchall()
    missing = []
    for required in names:
        matched = False
        for record in records:
            record_name = (record["vaccine_name"] or "").lower()
            wanted = required.lower()
            if wanted in record_name or record_name in wanted:
                due = record["next_due_on"]
                if due and due >= check_in_date:
                    matched = True
                    break
        if not matched:
            missing.append(required)
    return {"required": names, "missing": missing, "verified": not missing}


def create_notification(db, user_id, title, message, link=None):
    """Insert an in-app notification without committing the transaction."""
    db.execute(
        "INSERT INTO notifications (user_id, title, message, link) VALUES (?, ?, ?, ?)",
        (user_id, title, message, link),
    )


def upcoming_vaccinations(db, user_id, within_days=60):
    """Return vaccination records that are overdue or due soon for a user."""
    limit_date = (date.today() + timedelta(days=within_days)).isoformat()
    return db.execute(
        """
        SELECT v.*, p.name AS pet_name
        FROM pet_vaccinations v
        JOIN pets p ON p.id = v.pet_id
        WHERE p.user_id = ? AND v.next_due_on IS NOT NULL AND v.next_due_on != ''
          AND v.next_due_on <= ?
        ORDER BY v.next_due_on
        """,
        (user_id, limit_date),
    ).fetchall()


def boarding_capacity_available(
    db, facility_id, check_in, check_out, exclude_reservation_id=None, capacity=None
):
    try:
        first_day = date.fromisoformat(check_in)
        last_day = date.fromisoformat(check_out)
        facility_id = int(facility_id)
    except (TypeError, ValueError):
        return False
    nights = (last_day - first_day).days
    if nights < 1 or nights > 365:
        return False

    if capacity is None:
        facility = db.execute(
            "SELECT capacity, is_active FROM boarding_facilities WHERE id = ?",
            (facility_id,),
        ).fetchone()
        if not facility or not facility["is_active"]:
            return False
        capacity = facility["capacity"]
    if capacity < 1:
        return False

    day = first_day
    while day < last_day:
        query = """
            SELECT COUNT(*) FROM boarding_reservations
            WHERE facility_id = ?
              AND check_in <= ? AND check_out > ?
              AND status IN ('Pending', 'Confirmed', 'Checked in')
        """
        params = [facility_id, day.isoformat(), day.isoformat()]
        if exclude_reservation_id is not None:
            query += " AND id != ?"
            params.append(exclude_reservation_id)
        occupied = db.execute(query, params).fetchone()[0]
        if occupied >= capacity:
            return False
        day += timedelta(days=1)
    return True


def login_is_throttled(db, login_type, email, remote_addr):
    cutoff = (
        "attempted_at::timestamptz >= CURRENT_TIMESTAMP - INTERVAL '15 minutes'"
        if getattr(db, "is_postgres", False)
        else "attempted_at >= datetime('now', '-15 minutes')"
    )
    failures = db.execute(
        f"""
        SELECT COUNT(*) FROM login_attempts
        WHERE login_type = ? AND email = ? AND remote_addr = ?
          AND succeeded = 0
          AND {cutoff}
        """,
        (login_type, email, remote_addr),
    ).fetchone()[0]
    return failures >= 5


def record_login_attempt(db, login_type, email, remote_addr, succeeded):
    stale_attempts = (
        "attempted_at::timestamptz < CURRENT_TIMESTAMP - INTERVAL '1 day'"
        if getattr(db, "is_postgres", False)
        else "attempted_at < datetime('now', '-1 day')"
    )
    db.execute(
        f"DELETE FROM login_attempts WHERE {stale_attempts}"
    )
    if succeeded:
        db.execute(
            """
            DELETE FROM login_attempts
            WHERE login_type = ? AND email = ? AND remote_addr = ? AND succeeded = 0
            """,
            (login_type, email, remote_addr),
        )
    db.execute(
        """
        INSERT INTO login_attempts (login_type, email, remote_addr, succeeded)
        VALUES (?, ?, ?, ?)
        """,
        (login_type, email, remote_addr, int(succeeded)),
    )
    db.commit()
