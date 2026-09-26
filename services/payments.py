"""Manual UPI payments: validation, secure file storage, and admin review.

Payment state (pending/approved/rejected) lives only in the ``payments`` table.
An ``enrollments`` row is created solely by ``approve_payment`` so every existing
enrollment query keeps meaning "this student really has course access".
"""

import os
import re
import uuid
from decimal import Decimal, InvalidOperation
from io import BytesIO

from flask import current_app
from mysql.connector import Error
from PIL import Image

from database import close_db_connection, get_db_connection

PAYMENT_METHOD_UPI_MANUAL = "upi_manual"
PAYMENT_STATUSES = ("pending", "approved", "rejected")

# UPI settles in INR only, so INR is the only currency accepted for paid courses.
SUPPORTED_CURRENCIES = ("INR",)
DEFAULT_CURRENCY = "INR"
CURRENCY_SYMBOLS = {"INR": "₹"}

MAX_PRICE = Decimal("99999999.99")

# Detected Pillow format -> canonical extension written to disk.
_IMAGE_FORMATS = {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}
_ALLOWED_EXTENSIONS = {".png": "PNG", ".jpg": "JPEG", ".jpeg": "JPEG", ".webp": "WEBP"}
_ALLOWED_MIMETYPES = {"image/png", "image/jpeg", "image/jpg", "image/pjpeg", "image/webp"}

QR_STATIC_SUBDIR = "uploads/payment_qr"

_UTR_PATTERN = re.compile(r"^[A-Z0-9][A-Z0-9-]{5,39}$")

DEFAULT_PAYMENT_INSTRUCTIONS = (
    "Scan the QR code using your UPI app and pay the exact amount shown. "
    "After payment, enter the UTR/Transaction ID and upload your payment screenshot."
)


# ---------------------------------------------------------------------------
# Formatting and validation helpers
# ---------------------------------------------------------------------------

def format_money(amount, currency=DEFAULT_CURRENCY):
    try:
        value = Decimal(str(amount if amount is not None else 0))
    except (InvalidOperation, ValueError):
        value = Decimal("0")
    symbol = CURRENCY_SYMBOLS.get((currency or DEFAULT_CURRENCY).upper(), f"{currency} ")
    text = f"{value:,.2f}"
    if text.endswith(".00"):
        text = text[:-3]
    return f"{symbol}{text}"


def is_paid(price):
    try:
        return Decimal(str(price or 0)) > 0
    except (InvalidOperation, ValueError):
        return False


def parse_price(raw_value):
    """Return (Decimal price, error). Blank means free (0.00)."""
    raw = (raw_value or "").strip().replace(",", "")
    if raw == "":
        return Decimal("0.00"), None
    try:
        price = Decimal(raw)
    except (InvalidOperation, ValueError):
        return None, "Price must be a valid number."
    if not price.is_finite():
        return None, "Price must be a valid number."
    if price < 0:
        return None, "Price cannot be negative."
    if price > MAX_PRICE:
        return None, "Price is too large."
    if price != price.quantize(Decimal("0.01")):
        return None, "Price can have at most two decimal places."
    return price.quantize(Decimal("0.01")), None


def parse_currency(raw_value):
    currency = (raw_value or DEFAULT_CURRENCY).strip().upper()
    if currency not in SUPPORTED_CURRENCIES:
        return None, "Please select a supported currency (UPI payments support INR only)."
    return currency, None


def normalize_utr(raw_value):
    """Basic sanity checks only. Format validity does NOT prove the payment happened."""
    utr = re.sub(r"\s+", "", (raw_value or "")).upper()
    if not utr:
        return None, "UTR / Transaction ID is required."
    if len(utr) > 40:
        return None, "UTR / Transaction ID is too long (maximum 40 characters)."
    if len(utr) < 6:
        return None, "UTR / Transaction ID is too short."
    if not _UTR_PATTERN.match(utr):
        return None, "UTR / Transaction ID may only contain letters, digits and hyphens."
    if len(set(utr.replace("-", ""))) <= 1:
        return None, "Please enter the real UTR / Transaction ID from your payment app."
    return utr, None


# ---------------------------------------------------------------------------
# Secure image storage
# ---------------------------------------------------------------------------

def save_validated_image(file_storage, dest_folder, max_bytes, prefix):
    """Validate an uploaded PNG/JPEG/WEBP and store it under a random name.

    Returns (stored_filename, error). The original filename is only used to
    check the extension; it never becomes part of the stored path.
    """
    if not file_storage or not file_storage.filename:
        return None, "Please choose an image file to upload."

    extension = os.path.splitext(file_storage.filename)[1].lower()
    if extension not in _ALLOWED_EXTENSIONS:
        return None, "Only PNG, JPG/JPEG or WEBP images are allowed."

    mimetype = (file_storage.mimetype or "").lower()
    if mimetype and mimetype not in _ALLOWED_MIMETYPES:
        return None, "Only PNG, JPG/JPEG or WEBP images are allowed."

    stream = file_storage.stream
    stream.seek(0, os.SEEK_END)
    size = stream.tell()
    stream.seek(0)
    if size == 0:
        return None, "The uploaded image is empty."
    if size > max_bytes:
        return None, f"Image is too large. Maximum size is {max_bytes // (1024 * 1024)} MB."

    data = stream.read(max_bytes + 1)
    if len(data) > max_bytes:
        return None, f"Image is too large. Maximum size is {max_bytes // (1024 * 1024)} MB."

    try:
        with Image.open(BytesIO(data)) as image:
            detected_format = image.format
            image.verify()
    except Exception:
        return None, "The uploaded file is not a valid image."

    if detected_format not in _IMAGE_FORMATS or _ALLOWED_EXTENSIONS[extension] != detected_format:
        return None, "The image content does not match its file type. Upload a PNG, JPG or WEBP image."

    os.makedirs(dest_folder, exist_ok=True)
    stored_name = f"{prefix}_{uuid.uuid4().hex}{_IMAGE_FORMATS[detected_format]}"
    destination = os.path.join(dest_folder, stored_name)
    with open(destination, "xb") as handle:
        handle.write(data)
    return stored_name, None


def screenshot_folder():
    return current_app.config.get("PAYMENT_SCREENSHOT_FOLDER") or os.path.join(
        current_app.root_path, "private_uploads", "payment_screenshots"
    )


def qr_folder():
    return os.path.join(current_app.root_path, "static", *QR_STATIC_SUBDIR.split("/"))


def delete_file_quietly(folder, filename):
    if not filename:
        return
    safe_name = os.path.basename(filename)
    path = os.path.join(folder, safe_name)
    try:
        if os.path.isfile(path):
            os.remove(path)
    except OSError:
        current_app.logger.warning("Could not delete payment file %s", path)


def save_payment_screenshot(file_storage):
    return save_validated_image(
        file_storage,
        screenshot_folder(),
        current_app.config.get("PAYMENT_SCREENSHOT_MAX_BYTES", 5 * 1024 * 1024),
        "payment",
    )


def save_qr_code(file_storage):
    """Returns (static-relative path such as 'uploads/payment_qr/x.png', error)."""
    stored_name, error = save_validated_image(
        file_storage,
        qr_folder(),
        current_app.config.get("PAYMENT_QR_MAX_BYTES", 2 * 1024 * 1024),
        "upi_qr",
    )
    if error:
        return None, error
    return f"{QR_STATIC_SUBDIR}/{stored_name}", None


# ---------------------------------------------------------------------------
# Payment settings (single current configuration)
# ---------------------------------------------------------------------------

def get_payment_settings():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT ps.id, ps.upi_id, ps.account_name, ps.qr_code_path, ps.payment_instructions,
                   ps.updated_at, ps.updated_by, u.full_name AS updated_by_name
            FROM payment_settings ps
            LEFT JOIN users u ON u.id = ps.updated_by
            ORDER BY ps.id ASC
            LIMIT 1
            """
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def is_payment_configured(settings):
    return bool(settings and (settings.get("upi_id") or settings.get("qr_code_path")))


def save_payment_settings(admin_id, upi_id, account_name, instructions, new_qr_path=None):
    """Upsert the current configuration. Returns the previous QR path if it was replaced."""
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT id, qr_code_path FROM payment_settings ORDER BY id ASC LIMIT 1 FOR UPDATE")
        existing = cursor.fetchone()
        if existing:
            cursor.execute(
                """
                UPDATE payment_settings
                SET upi_id = %s, account_name = %s, payment_instructions = %s,
                    qr_code_path = COALESCE(%s, qr_code_path), updated_by = %s
                WHERE id = %s
                """,
                (upi_id or None, account_name or None, instructions or None, new_qr_path, admin_id, existing["id"]),
            )
        else:
            cursor.execute(
                """
                INSERT INTO payment_settings (upi_id, account_name, qr_code_path, payment_instructions, updated_by)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (upi_id or None, account_name or None, new_qr_path, instructions or None, admin_id),
            )
        connection.commit()
    except Error:
        connection.rollback()
        raise
    finally:
        close_db_connection(connection)

    if existing and new_qr_path and existing.get("qr_code_path") != new_qr_path:
        return existing.get("qr_code_path")
    return None


def delete_static_qr(relative_path):
    if not relative_path or not relative_path.startswith(QR_STATIC_SUBDIR + "/"):
        return
    delete_file_quietly(qr_folder(), relative_path)


# ---------------------------------------------------------------------------
# Notifications (best effort; uses the existing notifications table)
# ---------------------------------------------------------------------------

def notify_user(user_id, title, message, course_id=None):
    connection = None
    try:
        connection = get_db_connection()
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO notifications (user_id, title, message, type, related_course_id)
            VALUES (%s, %s, %s, 'system', %s)
            """,
            (user_id, title, message, course_id),
        )
        connection.commit()
    except Exception:
        current_app.logger.exception("Could not store payment notification for user %s", user_id)
    finally:
        close_db_connection(connection)


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------

_PAYMENT_SELECT = """
    SELECT p.id, p.student_id, p.course_id, p.amount, p.currency, p.payment_method,
           p.utr_number, p.screenshot_path, p.status, p.admin_note,
           p.verified_by, p.verified_at, p.created_at, p.updated_at,
           c.title AS course_title, c.price AS current_price, c.currency AS current_currency,
           s.full_name AS student_name, s.email AS student_email,
           v.full_name AS verified_by_name
    FROM payments p
    JOIN courses c ON c.id = p.course_id
    JOIN users s ON s.id = p.student_id
    LEFT JOIN users v ON v.id = p.verified_by
"""


def fetch_payment(payment_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(_PAYMENT_SELECT + " WHERE p.id = %s", (payment_id,))
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def fetch_payments(status=None):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        if status in PAYMENT_STATUSES:
            cursor.execute(_PAYMENT_SELECT + " WHERE p.status = %s ORDER BY p.created_at DESC", (status,))
        else:
            cursor.execute(
                _PAYMENT_SELECT
                + " ORDER BY FIELD(p.status, 'pending', 'approved', 'rejected'), p.created_at DESC"
            )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def fetch_student_payments(student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(_PAYMENT_SELECT + " WHERE p.student_id = %s ORDER BY p.created_at DESC", (student_id,))
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def fetch_pending_payment(student_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, amount, currency, utr_number, created_at FROM payments "
            "WHERE student_id = %s AND course_id = %s AND status = 'pending' LIMIT 1",
            (student_id, course_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def fetch_latest_rejected_payment(student_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, admin_note, verified_at FROM payments "
            "WHERE student_id = %s AND course_id = %s AND status = 'rejected' "
            "ORDER BY created_at DESC LIMIT 1",
            (student_id, course_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def get_payment_stats():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT
                COALESCE(SUM(status = 'pending'), 0) AS pending,
                COALESCE(SUM(status = 'approved'), 0) AS approved,
                COALESCE(SUM(status = 'rejected'), 0) AS rejected,
                COALESCE(SUM(CASE WHEN status = 'approved' THEN amount ELSE 0 END), 0) AS revenue
            FROM payments
            """
        )
        row = cursor.fetchone() or {}
        return {
            "pending": int(row.get("pending") or 0),
            "approved": int(row.get("approved") or 0),
            "rejected": int(row.get("rejected") or 0),
            "revenue": Decimal(str(row.get("revenue") or 0)),
        }
    finally:
        close_db_connection(connection)


def count_pending_payments():
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT COUNT(*) FROM payments WHERE status = 'pending'")
        row = cursor.fetchone()
        return int(row[0]) if row and row[0] is not None else 0
    finally:
        close_db_connection(connection)


# ---------------------------------------------------------------------------
# Payment lifecycle
# ---------------------------------------------------------------------------

def _pending_key(student_id, course_id):
    """Value for payments.pending_key: unique while pending, NULL once reviewed."""
    return f"{int(student_id)}-{int(course_id)}"


def create_payment(student_id, course_id, utr_number, screenshot_name):
    """Create a pending payment. Amount and currency are read from the course row.

    Returns (payment_id, error_message).
    """
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, status, price, currency FROM courses WHERE id = %s",
            (course_id,),
        )
        course = cursor.fetchone()
        if not course or course["status"] != "published":
            connection.rollback()
            return None, "This course is not available for purchase."
        if not is_paid(course["price"]):
            connection.rollback()
            return None, "This course is free. Please enroll directly from Available Courses."

        cursor.execute(
            "SELECT 1 FROM enrollments WHERE student_id = %s AND course_id = %s AND status IN ('active', 'completed')",
            (student_id, course_id),
        )
        if cursor.fetchone():
            connection.rollback()
            return None, "You are already enrolled in this course."

        cursor.execute(
            """
            INSERT INTO payments (student_id, course_id, amount, currency, payment_method, utr_number,
                                  screenshot_path, status, pending_key)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'pending', %s)
            """,
            (
                student_id,
                course_id,
                course["price"],
                course["currency"] or DEFAULT_CURRENCY,
                PAYMENT_METHOD_UPI_MANUAL,
                utr_number,
                screenshot_name,
                _pending_key(student_id, course_id),
            ),
        )
        payment_id = cursor.lastrowid
        connection.commit()
        return payment_id, None
    except Error as exc:
        connection.rollback()
        if getattr(exc, "errno", None) == 1062:
            if "active_utr" in str(exc):
                return None, "This UTR / Transaction ID has already been submitted. Please check the number."
            return None, "You already have a payment awaiting verification for this course."
        current_app.logger.exception("Failed to create payment for student %s course %s", student_id, course_id)
        return None, "We could not submit your payment right now. Please try again."
    finally:
        close_db_connection(connection)


def approve_payment(payment_id, admin_id):
    """Approve a pending payment and grant an active enrollment atomically.

    Returns (success, message, category).
    """
    connection = get_db_connection()
    payment = None
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, student_id, course_id, status FROM payments WHERE id = %s FOR UPDATE",
            (payment_id,),
        )
        payment = cursor.fetchone()
        if not payment:
            connection.rollback()
            return False, "Payment not found.", "danger"
        if payment["status"] == "approved":
            connection.rollback()
            return False, "This payment has already been approved.", "info"
        if payment["status"] != "pending":
            connection.rollback()
            return False, "Only pending payments can be approved.", "warning"

        cursor.execute(
            "SELECT id FROM users WHERE id = %s AND role = 'student'",
            (payment["student_id"],),
        )
        if not cursor.fetchone():
            connection.rollback()
            return False, "The student account for this payment no longer exists or is not a student.", "danger"

        cursor.execute("SELECT id FROM courses WHERE id = %s", (payment["course_id"],))
        if not cursor.fetchone():
            connection.rollback()
            return False, "The course for this payment no longer exists.", "danger"

        cursor.execute(
            """
            UPDATE payments
            SET status = 'approved', pending_key = NULL, verified_by = %s, verified_at = NOW()
            WHERE id = %s AND status = 'pending'
            """,
            (admin_id, payment_id),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "Payment could not be approved because it was already processed.", "warning"

        # Idempotent: the (student_id, course_id) unique key prevents duplicates.
        # A 'dropped' enrollment is re-activated; 'active'/'completed' are left untouched.
        cursor.execute(
            """
            INSERT INTO enrollments (student_id, course_id, status)
            VALUES (%s, %s, 'active')
            ON DUPLICATE KEY UPDATE status = IF(status = 'dropped', 'active', status)
            """,
            (payment["student_id"], payment["course_id"]),
        )
        enrollment_created = cursor.rowcount == 1
        connection.commit()
    except Error:
        connection.rollback()
        current_app.logger.exception("Failed to approve payment %s", payment_id)
        return False, "Unable to approve the payment due to a database error.", "danger"
    finally:
        close_db_connection(connection)

    notify_user(
        payment["student_id"],
        "Payment approved",
        "Your payment has been approved. You can now access the course.",
        payment["course_id"],
    )
    if enrollment_created:
        return True, "Payment approved and the student has been enrolled.", "success"
    return True, "Payment approved. The student already had an enrollment for this course.", "success"


def reject_payment(payment_id, admin_id, admin_note=None):
    """Reject a pending payment. Never creates or removes enrollments."""
    note = (admin_note or "").strip()[:500] or None
    connection = get_db_connection()
    payment = None
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, student_id, course_id, status FROM payments WHERE id = %s FOR UPDATE",
            (payment_id,),
        )
        payment = cursor.fetchone()
        if not payment:
            connection.rollback()
            return False, "Payment not found.", "danger"
        if payment["status"] != "pending":
            connection.rollback()
            return False, "Only pending payments can be rejected.", "warning"

        cursor.execute(
            """
            UPDATE payments
            SET status = 'rejected', pending_key = NULL, admin_note = %s, verified_by = %s, verified_at = NOW()
            WHERE id = %s AND status = 'pending'
            """,
            (note, admin_id, payment_id),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            return False, "Payment could not be rejected because it was already processed.", "warning"
        connection.commit()
    except Error:
        connection.rollback()
        current_app.logger.exception("Failed to reject payment %s", payment_id)
        return False, "Unable to reject the payment due to a database error.", "danger"
    finally:
        close_db_connection(connection)

    message = "Your payment was rejected. Please check the payment details."
    if note:
        message = f"{message} Reason: {note}"
    notify_user(payment["student_id"], "Payment rejected", message, payment["course_id"])
    return True, "Payment rejected. No enrollment was created.", "success"
