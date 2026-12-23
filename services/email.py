"""Email notification service for PET HUB.

Provides a simple interface for sending transactional emails.
All configuration is optional - if SMTP is not configured, emails are logged instead.
"""

import html
import logging
import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from typing import Optional, List
from flask import current_app

logger = logging.getLogger(__name__)


def _mask_email(address):
    """Mask a recipient address so logs and the email log do not store full addresses."""
    if not address or "@" not in address:
        return "***"
    local, domain = address.split("@", 1)
    return (local[:1] or "*") + "***@" + domain


def _record_email_log(app, purpose, status):
    """Store a delivery status row without recipient addresses or message content."""
    try:
        from database.db import get_db
        db = get_db()
        db.execute(
            "INSERT INTO email_log (purpose, status) VALUES (?, ?)",
            ((purpose or "general")[:40], status),
        )
        db.commit()
    except Exception:
        logger.debug("Could not write email_log row")


def _currency_symbol():
    try:
        from database.db import get_db
        row = get_db().execute("SELECT currency FROM business_settings WHERE id = 1").fetchone()
        symbols = {"INR": "\u20b9", "USD": "$", "EUR": "\u20ac", "GBP": "\u00a3", "AUD": "A$", "CAD": "C$"}
        return symbols.get(row["currency"] if row else "INR", "\u20b9")
    except Exception:
        return "\u20b9"


def _build_smtp_connection(app):
    """Create and return an SMTP connection if configured."""
    server = app.config.get("MAIL_SERVER")
    if not server:
        return None

    port = app.config.get("MAIL_PORT", 587)
    use_tls = app.config.get("MAIL_USE_TLS", True)
    username = app.config.get("MAIL_USERNAME")
    password = app.config.get("MAIL_PASSWORD")

    try:
        conn = smtplib.SMTP(server, port, timeout=10)
        if use_tls:
            conn.starttls()
        if username and password:
            conn.login(username, password)
        return conn
    except Exception as e:
        logger.warning("Failed to connect to SMTP server %s:%s: %s", server, port, e)
        return None


def send_email(
    to: str,
    subject: str,
    body_text: str,
    body_html: Optional[str] = None,
    cc: Optional[List[str]] = None,
    bcc: Optional[List[str]] = None,
    purpose: str = "general",
) -> bool:
    """Send an email via SMTP or log it if not configured.

    Args:
        to: Recipient email address
        subject: Email subject line
        body_text: Plain text body
        body_html: Optional HTML body
        cc: Optional list of CC recipients
        bcc: Optional list of BCC recipients

    Returns:
        True if email was sent, False when suppressed or on error.
    """
    app = current_app._get_current_object()
    suppress = app.config.get("MAIL_SUPPRESS_SEND", False)
    sender = app.config.get("MAIL_DEFAULT_SENDER", "noreply@pethub.local")

    recipients = [to]
    if cc:
        recipients.extend(cc)
    if bcc:
        recipients.extend(bcc)

    # Build message
    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = to
    if cc:
        msg["Cc"] = ", ".join(cc)

    msg.attach(MIMEText(body_text, "plain"))
    if body_html:
        msg.attach(MIMEText(body_html, "html"))

    masked = _mask_email(to)
    if suppress or not app.config.get("MAIL_SERVER"):
        logger.info("EMAIL NOT SENT (SMTP not configured or suppressed): To=%s, Subject=%s", masked, subject)
        _record_email_log(app, purpose, "suppressed")
        return False

    conn = _build_smtp_connection(app)
    if not conn:
        logger.error("SMTP connection failed; email not sent: To=%s, Subject=%s", masked, subject)
        _record_email_log(app, purpose, "failed")
        return False

    try:
        conn.sendmail(sender, recipients, msg.as_string())
        conn.quit()
        logger.info("Email sent: To=%s, Subject=%s", masked, subject)
        _record_email_log(app, purpose, "sent")
        return True
    except Exception as e:
        logger.error("Failed to send email to %s: %s", masked, e)
        _record_email_log(app, purpose, "failed")
        return False


def send_welcome_email(user_email: str, user_name: str) -> bool:
    """Send welcome email after user registration."""
    subject = "Welcome to PET HUB"
    body_text = f"""Dear {user_name},

Welcome to PET HUB! Your account has been successfully created.

You can now:
- Book clinic appointments
- Schedule grooming sessions
- Reserve boarding stays
- Shop for pet supplies

Visit our website to get started.

Best regards,
The PET HUB Team
"""
    body_html = f"""<html>
<body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
    <h2 style="color: #173F35;">Welcome to PET HUB!</h2>
    <p>Dear {html.escape(user_name)},</p>
    <p>Welcome to PET HUB! Your account has been successfully created.</p>
    <p>You can now:</p>
    <ul>
        <li>Book clinic appointments</li>
        <li>Schedule grooming sessions</li>
        <li>Reserve boarding stays</li>
        <li>Shop for pet supplies</li>
    </ul>
    <p>Visit our website to get started.</p>
    <p>Best regards,<br>The PET HUB Team</p>
</body>
</html>"""
    return send_email(user_email, subject, body_text, body_html, purpose="welcome")


def send_booking_confirmation(
    user_email: str,
    user_name: str,
    booking_type: str,
    details: dict,
) -> bool:
    """Send booking confirmation email for appointments, grooming, or boarding."""
    type_labels = {
        "appointment": "Clinic Appointment",
        "grooming": "Grooming Booking",
        "boarding": "Boarding Reservation",
    }
    label = type_labels.get(booking_type, "Booking")
    subject = f"Your {label} is Confirmed - PET HUB"

    details_text = "\n".join(f"{k}: {v}" for k, v in details.items())
    body_text = f"""Dear {user_name},

Your {label.lower()} has been confirmed.

Details:
{details_text}

We look forward to serving you and your pet!

Best regards,
The PET HUB Team
"""
    body_html = f"""<html>
<body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
    <h2 style="color: #173F35;">Your {html.escape(label)} is Confirmed</h2>
    <p>Dear {html.escape(user_name)},</p>
    <p>Your {html.escape(label.lower())} has been confirmed.</p>
    <h3>Details:</h3>
    <ul>
        {''.join(f'<li><strong>{html.escape(str(k))}:</strong> {html.escape(str(v))}</li>' for k, v in details.items())}
    </ul>
    <p>We look forward to serving you and your pet!</p>
    <p>Best regards,<br>The PET HUB Team</p>
</body>
</html>"""
    return send_email(user_email, subject, body_text, body_html, purpose="booking_confirmation")


def send_order_confirmation(
    user_email: str,
    user_name: str,
    order_id: int,
    total: float,
    items: list,
    delivery_address: str,
    payment_method: str,
) -> bool:
    """Send order confirmation email."""
    subject = f"Order #{order_id} Confirmed - PET HUB"
    symbol = _currency_symbol()
    items_text = "\n".join(f"- {item['quantity']}x {item['product_name']} @ {symbol}{item['unit_price']:.2f}" for item in items)
    body_text = f"""Dear {user_name},

Thank you for your order! Your order has been received and is being processed.

Order ID: #{order_id}
Payment Method: {payment_method}
Delivery: {delivery_address}

Items:
{items_text}

Total: {symbol}{total:.2f}

No payment was processed online. Payment will be collected per your selected method.

Best regards,
The PET HUB Team
"""
    items_html = "".join(f"<li>{item['quantity']}x {html.escape(item['product_name'])} @ {symbol}{item['unit_price']:.2f}</li>" for item in items)
    body_html = f"""<html>
<body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
    <h2 style="color: #173F35;">Order #{order_id} Confirmed</h2>
    <p>Dear {html.escape(user_name)},</p>
    <p>Thank you for your order! Your order has been received and is being processed.</p>
    <p><strong>Order ID:</strong> #{order_id}<br>
    <strong>Payment Method:</strong> {html.escape(payment_method)}<br>
    <strong>Delivery:</strong> {html.escape(delivery_address)}</p>
    <h3>Items:</h3>
    <ul>{items_html}</ul>
    <p><strong>Total: {symbol}{total:.2f}</strong></p>
    <p><em>No payment was processed online. Payment will be collected per your selected method.</em></p>
    <p>Best regards,<br>The PET HUB Team</p>
</body>
</html>"""
    return send_email(user_email, subject, body_text, body_html, purpose="order_confirmation")


def send_order_status_update(
    user_email: str,
    user_name: str,
    order_id: int,
    old_status: str,
    new_status: str,
) -> bool:
    """Send order status update notification."""
    subject = f"Order #{order_id} Status Updated - PET HUB"
    body_text = f"""Dear {user_name},

Your order status has been updated.

Order ID: #{order_id}
Previous Status: {old_status}
New Status: {new_status}

You can view your order details in your account.

Best regards,
The PET HUB Team
"""
    body_html = f"""<html>
<body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
    <h2 style="color: #173F35;">Order #{order_id} Status Updated</h2>
    <p>Dear {html.escape(user_name)},</p>
    <p>Your order status has been updated.</p>
    <p><strong>Order ID:</strong> #{order_id}<br>
    <strong>Previous Status:</strong> {html.escape(old_status)}<br>
    <strong>New Status:</strong> {html.escape(new_status)}</p>
    <p>You can view your order details in your account.</p>
    <p>Best regards,<br>The PET HUB Team</p>
</body>
</html>"""
    return send_email(user_email, subject, body_text, body_html, purpose="order_status")


def send_booking_cancellation(
    user_email: str,
    user_name: str,
    booking_type: str,
    details: dict,
) -> bool:
    """Send booking cancellation notification."""
    type_labels = {
        "appointment": "Clinic Appointment",
        "grooming": "Grooming Booking",
        "boarding": "Boarding Reservation",
    }
    label = type_labels.get(booking_type, "Booking")
    subject = f"Your {label} was Cancelled - PET HUB"

    details_text = "\n".join(f"{k}: {v}" for k, v in details.items())
    body_text = f"""Dear {user_name},

Your {label.lower()} has been cancelled.

Details:
{details_text}

If you did not request this cancellation, please contact us.

Best regards,
The PET HUB Team
"""
    body_html = f"""<html>
<body style="font-family: Arial, sans-serif; line-height: 1.6; color: #333;">
    <h2 style="color: #173F35;">Your {html.escape(label)} was Cancelled</h2>
    <p>Dear {html.escape(user_name)},</p>
    <p>Your {html.escape(label.lower())} has been cancelled.</p>
    <h3>Details:</h3>
    <ul>
        {''.join(f'<li><strong>{html.escape(str(k))}:</strong> {html.escape(str(v))}</li>' for k, v in details.items())}
    </ul>
    <p>If you did not request this cancellation, please contact us.</p>
    <p>Best regards,<br>The PET HUB Team</p>
</body>
</html>"""
    return send_email(user_email, subject, body_text, body_html, purpose="booking_cancellation")


def send_admin_notification(
    subject: str,
    message: str,
) -> bool:
    """Send notification to admin email address."""
    admin_email = current_app.config.get("ADMIN_EMAIL")
    if not admin_email:
        logger.debug("ADMIN_EMAIL not configured; skipping admin notification")
        return True
    return send_email(admin_email, f"[PET HUB Admin] {subject}", message, purpose="admin_notification")