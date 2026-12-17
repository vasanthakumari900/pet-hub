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
