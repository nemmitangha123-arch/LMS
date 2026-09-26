from functools import wraps
import hashlib
import secrets
from datetime import datetime, timedelta

from flask import Blueprint, abort, current_app, flash, g, get_flashed_messages, make_response, redirect, render_template, request, session, url_for
from flask_mail import Message
from mysql.connector import Error
from werkzeug.security import check_password_hash, generate_password_hash

from database import close_db_connection, get_db_connection
from extensions import mail
from services import security as security_service
from utils.security_utils import validate_password_strength


auth_bp = Blueprint("auth", __name__, url_prefix="/auth")

_auth_schema_ready = False
RESET_TOKEN_HOURS = 1
ACTIVE_STATUS = "active"
INACTIVE_STATUS = "inactive"
PENDING_VERIFICATION_STATUS = "pending_verification"
VALID_USER_STATUSES = {ACTIVE_STATUS, PENDING_VERIFICATION_STATUS}


def _normalize_user_status(status):
    if not isinstance(status, str):
        return status
    status_lower = status.strip().lower()
    if status_lower not in VALID_USER_STATUSES:
        raise ValueError(f"Invalid user status: {status}")
    return status_lower


INACTIVE_ACCOUNT_MESSAGE = "This account is not active. Please contact the administrator."
_INACTIVE_FLASH_CATEGORY = "account_inactive"


def _session_account_is_active():
    """Re-read the logged-in account's status from the database (once per request),
    so a deactivated or deleted account loses access even with a valid session cookie."""
    if "_session_account_active" in g:
        return g._session_account_active

    active = False
    user_id = session.get("user_id")
    if user_id:
        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute("SELECT status FROM users WHERE id = %s", (user_id,))
            row = cursor.fetchone()
            active = bool(row) and row[0] == ACTIVE_STATUS
        finally:
            close_db_connection(connection)

    g._session_account_active = active
    return active


def _account_is_active(user_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT status FROM users WHERE id = %s", (user_id,))
        row = cursor.fetchone()
        return bool(row) and row[0] == ACTIVE_STATUS
    finally:
        close_db_connection(connection)


def _end_inactive_session():
    session.clear()
    flash(INACTIVE_ACCOUNT_MESSAGE, _INACTIVE_FLASH_CATEGORY)
    return redirect(url_for("auth.login"))


def login_required(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("auth.login"))
        if not _session_account_is_active():
            return _end_inactive_session()
        return view_func(*args, **kwargs)

    return wrapper


def role_required(*allowed_roles):
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(*args, **kwargs):
            # Some routes (e.g. admin_security) use role_required without login_required.
            if "user_id" in session and not _session_account_is_active():
                return _end_inactive_session()
            current_role = session.get("role")
            if current_role not in allowed_roles:
                abort(403)
            return view_func(*args, **kwargs)

        return wrapper

    return decorator


def current_user():
    """Return current logged in user record as a dict or None."""
    user_id = session.get("user_id")
    if not user_id:
        return None
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT id, full_name, email, role, status FROM users WHERE id = %s", (user_id,))
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _generate_token(length=48):
    return secrets.token_urlsafe(length)


def _ensure_verification_schema():
    global _auth_schema_ready
    if _auth_schema_ready:
        return

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("SHOW COLUMNS FROM users LIKE 'is_verified'")
        if not cursor.fetchone():
            cursor.execute("SHOW COLUMNS FROM users LIKE 'email_verified'")
            if cursor.fetchone():
                cursor.execute(
                    """
                    ALTER TABLE users
                    CHANGE email_verified is_verified TINYINT NOT NULL DEFAULT 0
                    """
                )
            else:
                cursor.execute(
                    "ALTER TABLE users ADD COLUMN is_verified TINYINT NOT NULL DEFAULT 0"
                )

        for statement in (
            "ALTER TABLE users ADD COLUMN verification_token VARCHAR(255) DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN verification_sent_at DATETIME DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN reset_token VARCHAR(255) DEFAULT NULL",
            "ALTER TABLE users ADD COLUMN reset_token_expires_at DATETIME DEFAULT NULL",
        ):
            try:
                cursor.execute(statement)
            except Error as exc:
                if exc.errno != 1060:
                    raise

        cursor.execute("SHOW COLUMNS FROM users LIKE 'status'")
        status_column = cursor.fetchone()
        if not status_column:
            cursor.execute(
                "ALTER TABLE users ADD COLUMN status ENUM('active', 'inactive', 'pending_verification') NOT NULL DEFAULT 'pending_verification'"
            )
        else:
            status_type = status_column[1]
            if "pending_verification" not in status_type or "inactive" not in status_type:
                cursor.execute(
                    "ALTER TABLE users MODIFY COLUMN status ENUM('active', 'inactive', 'pending_verification') NOT NULL DEFAULT 'pending_verification'"
                )

        # Normalize accounts to verification-driven status values. 'inactive' is an
        # explicit administrative block (it prevents login), so it is never overwritten.
        cursor.execute(
            "UPDATE users SET status = %s WHERE is_verified = 0 AND status <> %s",
            (PENDING_VERIFICATION_STATUS, INACTIVE_STATUS),
        )
        cursor.execute(
            "UPDATE users SET status = %s WHERE is_verified = 1 AND status <> %s",
            (ACTIVE_STATUS, INACTIVE_STATUS),
        )
        connection.commit()
        _auth_schema_ready = True
    finally:
        close_db_connection(connection)


OTP_EXPIRY_MINUTES = 5
TRUSTED_DEVICE_COOKIE_NAME = "trusted_device_token"
# Rolling window: a trusted device skips the e-mail OTP for exactly this many hours
# after the OTP was verified (not "until midnight"). Enforced in SQL, not by the cookie.
TRUSTED_DEVICE_EXPIRY_HOURS = 24
OTP_RATE_LIMIT_COUNT = 3
OTP_RATE_LIMIT_MINUTES = 10


def _hash_token(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _generate_login_otp() -> str:
    return str(secrets.randbelow(10 ** 6)).zfill(6)


def _invalidate_previous_otps(cursor, user_id):
    cursor.execute(
        "UPDATE login_otps SET is_used = 1 WHERE user_id = %s AND is_used = 0",
        (user_id,),
    )


def _create_login_otp(cursor, user_id):
    _invalidate_previous_otps(cursor, user_id)
    otp = _generate_login_otp()
    expires_at = datetime.utcnow() + timedelta(minutes=OTP_EXPIRY_MINUTES)
    cursor.execute(
        "INSERT INTO login_otps (user_id, otp, expires_at, is_used, created_at) VALUES (%s, %s, %s, 0, NOW())",
        (user_id, otp, expires_at),
    )
    return otp, expires_at


def _send_login_otp_email(email: str, otp: str) -> bool:
    mail_password = current_app.config.get("MAIL_PASSWORD")
    if not mail_password:
        return False

    try:
        message = Message(
            subject="Your LMS Login Verification Code",
            sender=current_app.config.get("MAIL_DEFAULT_SENDER"),
            recipients=[email],
            body=(
                "Hello,\n\n"
                "Your verification code is:\n\n"
                f"{otp}\n\n"
                "This code will expire in 5 minutes.\n\n"
                "If you did not request this login, please ignore this email.\n\n"
                "ProvatSoft LMS"
            ),
        )
    except Exception as exc:
        current_app.logger.exception("Failed to construct login OTP email message")
        return False

    try:
        mail.send(message)
        return True
    except Exception as exc:
        current_app.logger.exception("Failed to send login OTP email")
        return False


def _find_valid_trusted_device(cursor, user_id, token_hash):
    # Server-side validity: the row must belong to this user, be unexpired, and have been
    # granted within the last TRUSTED_DEVICE_EXPIRY_HOURS. The cookie's own lifetime is
    # never trusted. Both checks use the database clock (NOW()).
    cursor.execute(
        """
        SELECT id, expires_at FROM trusted_devices
        WHERE user_id = %s AND token_hash = %s
          AND expires_at > NOW()
          AND created_at > NOW() - INTERVAL %s HOUR
        """,
        (user_id, token_hash, TRUSTED_DEVICE_EXPIRY_HOURS),
    )
    return cursor.fetchone()


def _create_trusted_device(cursor, user_id, token_hash, device_name):
    # created_at and expires_at come from the same NOW(), so the window is exactly 24 hours.
    cursor.execute(
        """
        INSERT INTO trusted_devices
        (user_id, token_hash, device_name, created_at, expires_at)
        VALUES (%s, %s, %s, NOW(), NOW() + INTERVAL %s HOUR)
        """,
        (user_id, token_hash, (device_name or "")[:255] or None, TRUSTED_DEVICE_EXPIRY_HOURS),
    )
    cursor.execute("SELECT expires_at FROM trusted_devices WHERE id = %s", (cursor.lastrowid,))
    row = cursor.fetchone()
    return row["expires_at"] if isinstance(row, dict) else row[0]


def _retire_trusted_device(cursor, user_id, token_hash):
    """Expire one browser's previous token for this user (token rotation on renewal)."""
    cursor.execute(
        "UPDATE trusted_devices SET expires_at = NOW() WHERE user_id = %s AND token_hash = %s AND expires_at > NOW()",
        (user_id, token_hash),
    )


def revoke_trusted_devices(cursor, user_id):
    """Stop every trusted device of a user from skipping the OTP (e.g. after a password change).
    Rows are kept for history; only their expiry is moved to now."""
    cursor.execute(
        "UPDATE trusted_devices SET expires_at = NOW() WHERE user_id = %s AND expires_at > NOW()",
        (user_id,),
    )


def _set_trusted_device_cookie(response, token):
    # Opaque random token only (the DB stores its SHA-256 hash); no account data, password or OTP.
    response.set_cookie(
        TRUSTED_DEVICE_COOKIE_NAME,
        token,
        max_age=TRUSTED_DEVICE_EXPIRY_HOURS * 3600,
        httponly=True,
        secure=current_app.config.get("SESSION_COOKIE_SECURE", False),
        samesite="Strict",
        path="/",
    )
    return response


def _clear_trusted_device_cookie(response):
    response.set_cookie(
        TRUSTED_DEVICE_COOKIE_NAME,
        "",
        expires=0,
        httponly=True,
        secure=current_app.config.get("SESSION_COOKIE_SECURE", False),
        samesite="Strict",
        path="/",
    )
    return response


def _otp_request_count(cursor, user_id):
    cursor.execute(
        "SELECT COUNT(*) AS count FROM login_otps WHERE user_id = %s AND created_at >= DATE_SUB(NOW(), INTERVAL %s MINUTE)",
        (user_id, OTP_RATE_LIMIT_MINUTES),
    )
    row = cursor.fetchone()
    print("OTP COUNT ROW:", row)
    return int(row["count"]) if row else 0


def _get_latest_otp(cursor, user_id):
    cursor.execute(
        "SELECT id, otp, expires_at, is_used FROM login_otps WHERE user_id = %s ORDER BY created_at DESC LIMIT 1",
        (user_id,),
    )
    return cursor.fetchone()


def _mark_login_otp_used(cursor, otp_id):
    cursor.execute(
        "UPDATE login_otps SET is_used = 1 WHERE id = %s",
        (otp_id,),
    )


def _verify_login_otp(cursor, user_id, otp):
    latest = _get_latest_otp(cursor, user_id)
    if not latest:
        return False
    if latest["is_used"]:
        return False
    if latest["expires_at"] < datetime.utcnow():
        return False
    if latest["otp"] != otp:
        return False
    _mark_login_otp_used(cursor, latest["id"])
    return True


@auth_bp.before_request
def _prepare_verification_schema():
    _ensure_verification_schema()


def _send_verification_email(email, token):
    mail_password = current_app.config.get("MAIL_PASSWORD")
    if not mail_password:
        return False

    try:
        link = url_for("auth.verify_email", token=token, _external=True)
    except Exception as exc:
        current_app.logger.exception("Failed to build verification URL")
        return False

    try:
        message = Message(
            subject="Verify your LMS account",
            sender=current_app.config.get("MAIL_DEFAULT_SENDER"),
            recipients=[email],
            body=(
                "Hi,\n\n"
                "Thank you for registering. Please verify your email by clicking the link below:\n\n"
                f"{link}\n\n"
                "If you did not register, please ignore this message.\n\n"
                "The link will expire in 24 hours."
            ),
        )
    except Exception as exc:
        current_app.logger.exception("Failed to construct verification email message")
        return False

    try:
        mail.send(message)
        return True
    except Exception as exc:
        current_app.logger.exception("Failed to send verification email")
        return False


def _set_verification_token(cursor, user_id, token):
    cursor.execute(
        """
        UPDATE users
        SET verification_token = %s, verification_sent_at = %s
        WHERE id = %s
        """,
        (token, datetime.utcnow(), user_id),
    )


def _send_password_reset_email(email, token):
    if not current_app.config.get("MAIL_PASSWORD"):
        return False

    link = url_for("auth.reset_password", token=token, _external=True)
    message = Message(
        subject="Reset your LMS password",
        sender=current_app.config.get("MAIL_DEFAULT_SENDER"),
        recipients=[email],
        body=(
            "Hi,\n\n"
            "We received a request to reset your password. Use the link below to choose a new password:\n\n"
            f"{link}\n\n"
            f"This link expires in {RESET_TOKEN_HOURS} hour(s).\n\n"
            "If you did not request a password reset, you can ignore this email.\n"
        ),
    )

    try:
        mail.send(message)
        return True
    except Exception as exc:
        current_app.logger.exception("Failed to send password reset email")
        return False


def _set_reset_token(cursor, user_id, token):
    expires_at = datetime.utcnow() + timedelta(hours=RESET_TOKEN_HOURS)
    cursor.execute(
        """
        UPDATE users
        SET reset_token = %s, reset_token_expires_at = %s
        WHERE id = %s
        """,
        (token, expires_at, user_id),
    )


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    error = None
    success = None

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        role = request.form.get("role", "").strip()

        if not all([full_name, email, password, confirm_password, role]):
            error = "Please complete all fields."
        elif password != confirm_password:
            error = "Passwords do not match."
        elif role not in {"student", "teacher"}:
            error = "Only student and teacher registrations are allowed."
        else:
            pwd_validation = validate_password_strength(password)
            if not pwd_validation['valid']:
                error = " ".join(pwd_validation['errors'])
                return render_template("auth/register.html", error=error, success=None)

            connection = get_db_connection()
            try:
                cursor = connection.cursor(dictionary=True)
                cursor.execute("SELECT id, is_verified FROM users WHERE email = %s", (email,))
                existing_user = cursor.fetchone()
                if existing_user:
                    if not existing_user["is_verified"]:
                        password_hash = generate_password_hash(password)
                        token = _generate_token()
                        cursor.execute(
                            """
                            UPDATE users
                            SET full_name = %s,
                                password_hash = %s,
                                role = %s,
                                status = %s,
                                is_verified = 0
                            WHERE id = %s
                            """,
                            (full_name, password_hash, role, PENDING_VERIFICATION_STATUS, existing_user["id"]),
                        )
                        _set_verification_token(cursor, existing_user["id"], token)
                        connection.commit()
                        if _send_verification_email(email, token):
                            success = (
                                "An unverified account already exists. A new verification email has been sent."
                            )
                        else:
                            success = (
                                "An unverified account already exists. We could not send the verification email right now. "
                                "Please request a new verification link from the login page."
                            )
                        return render_template("auth/register.html", error=None, success=success)
                    else:
                        error = "This email is already registered."
                else:
                    password_hash = generate_password_hash(password)
                    cursor.execute(
                        """
                        INSERT INTO users (full_name, email, password_hash, role, status, is_verified)
                        VALUES (%s, %s, %s, %s, %s, 0)
                        """,
                        (full_name, email, password_hash, role, PENDING_VERIFICATION_STATUS),
                    )
                    user_id = cursor.lastrowid
                    token = _generate_token()
                    _set_verification_token(cursor, user_id, token)
                    connection.commit()
                    if _send_verification_email(email, token):
                        success = "Registration successful. A verification email has been sent to your address."
                    else:
                        success = (
                            "Registration successful. We could not send the verification email right now. "
                            "Please request a new verification link from the login page."
                        )
                    return render_template("auth/register.html", error=None, success=success)
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template("auth/register.html", error=error, success=success)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    error = None
    inactive_messages = get_flashed_messages(category_filter=[_INACTIVE_FLASH_CATEGORY])
    if inactive_messages:
        error = inactive_messages[0]

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        screen_size = request.form.get("screen_size")
        time_zone = request.form.get("time_zone")
        platform = request.form.get("platform")

        if not email or not password:
            error = "Email and password are required."
        else:
            ip = request.headers.get("X-Forwarded-For", request.remote_addr)
            user_agent = request.headers.get("User-Agent")
            connection = get_db_connection()
            try:
                cursor = connection.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id, full_name, email, role, status, password_hash, is_verified, profile_photo FROM users WHERE email = %s",
                    (email,),
                )
                user = cursor.fetchone()

                if not user:
                    security_service.process_login_event(
                        user_id=None,
                        ip=ip,
                        user_agent=user_agent,
                        screen_size=screen_size,
                        time_zone=time_zone,
                        platform=platform,
                        status="failure",
                    )
                    error = "Invalid email or password."
                elif not user["is_verified"]:
                    security_service.process_login_event(
                        user_id=user["id"],
                        ip=ip,
                        user_agent=user_agent,
                        screen_size=screen_size,
                        time_zone=time_zone,
                        platform=platform,
                        status="failure",
                    )
                    error = "Your email address is not verified."
                elif user["status"] != ACTIVE_STATUS:
                    # Deactivated accounts are refused before password and trusted-device handling.
                    security_service.process_login_event(
                        user_id=user["id"],
                        ip=ip,
                        user_agent=user_agent,
                        screen_size=screen_size,
                        time_zone=time_zone,
                        platform=platform,
                        status="failure",
                    )
                    error = INACTIVE_ACCOUNT_MESSAGE
                elif not check_password_hash(user["password_hash"], password):
                    security_service.process_login_event(
                        user_id=user["id"],
                        ip=ip,
                        user_agent=user_agent,
                        screen_size=screen_size,
                        time_zone=time_zone,
                        platform=platform,
                        status="failure",
                    )
                    error = "Invalid email or password."
                else:
                    token_cookie = request.cookies.get(TRUSTED_DEVICE_COOKIE_NAME)
                    trusted_device_valid = False
                    if token_cookie:
                        token_hash = _hash_token(token_cookie)
                        trusted_device = _find_valid_trusted_device(cursor, user["id"], token_hash)
                        trusted_device_valid = bool(trusted_device)
                        if not trusted_device_valid:
                            # The cookie is about to be cleared; make sure its row can never be used again.
                            _retire_trusted_device(cursor, user["id"], token_hash)
                            security_service.log_login_attempt(
                                user_id=user["id"],
                                ip=ip,
                                user_agent=user_agent,
                                status="failure",
                                additional={"event": "trusted_device_login_failure"},
                            )

                    if trusted_device_valid:
                        current_app.logger.debug("Trusted device login success for user %s", user["id"])
                        proc = security_service.process_login_event(
                            user_id=user["id"],
                            ip=ip,
                            user_agent=user_agent,
                            screen_size=screen_size,
                            time_zone=time_zone,
                            platform=platform,
                            status="success",
                        )
                        token = security_service.generate_session_token()
                        security_service.create_session(
                            user_id=user["id"],
                            session_token=token,
                            jwt_token=None,
                            ip=ip,
                            user_agent=user_agent,
                            device_fp_hash=proc.get("fingerprint"),
                        )
                        session.clear()
                        session["user_id"] = user["id"]
                        session["full_name"] = user["full_name"]
                        session["role"] = user["role"]
                        session["profile_photo"] = user.get("profile_photo")
                        session["session_token"] = token

                        risk = proc.get("risk", {})
                        reasons = risk.get("reasons", []) if isinstance(risk, dict) else []
                        if "new_device" in reasons:
                            security_service.send_security_email(
                                user["id"],
                                "New device login",
                                f"A new device logged into your account from IP {ip}.",
                                template_name="new_device_login.html",
                                template_ctx={
                                    "ip_address": ip,
                                    "user_agent": user_agent,
                                    "location": proc.get("geo"),
                                    "risk_score": risk.get("score"),
                                },
                            )
                        if "new_location" in reasons:
                            security_service.send_security_email(
                                user["id"],
                                "New location login",
                                f"A login from a new location was detected: {proc.get('geo')}",
                                template_name="new_location_login.html",
                                template_ctx={
                                    "ip_address": ip,
                                    "user_agent": user_agent,
                                    "location": proc.get("geo"),
                                    "risk_score": risk.get("score"),
                                },
                            )
                        if risk.get("score", 0) >= current_app.config.get("SECURITY_RISK_ALERT_THRESHOLD", 70.0):
                            security_service.send_security_email(
                                user["id"],
                                "High risk login detected",
                                f"A high-risk login was detected for your account. Score: {risk.get('score')}",
                                template_name="high_risk_login.html",
                                template_ctx={
                                    "ip_address": ip,
                                    "location": proc.get("geo"),
                                    "risk_score": risk.get("score"),
                                    "reasons": risk.get("reasons", []),
                                },
                            )
                        return redirect(url_for("dashboard.overview"))

                    if token_cookie and not trusted_device_valid:
                        current_app.logger.debug("Trusted device login failure for user %s", user["id"])
                        response = make_response(redirect(url_for("auth.otp_verify")))
                        _clear_trusted_device_cookie(response)
                    else:
                        response = make_response(redirect(url_for("auth.otp_verify")))

                    try:
                        if _otp_request_count(cursor, user["id"]) >= OTP_RATE_LIMIT_COUNT:
                            error = "Too many OTP requests. Please try again later."
                            return render_template("auth/login.html", error=error, success=None)

                        otp, expires_at = _create_login_otp(cursor, user["id"])
                        connection.commit()
                    except Error as exc:
                        connection.rollback()
                        error = str(exc)
                        return render_template("auth/login.html", error=error, success=None)

                    if not _send_login_otp_email(user["email"], otp):
                        error = "We could not send the verification code right now. Please try again later."
                        return render_template("auth/login.html", error=error, success=None)

                    session.clear()
                    session["otp_user_id"] = user["id"]
                    session["pending_login"] = {
                        "screen_size": screen_size,
                        "time_zone": time_zone,
                        "platform": platform,
                    }

                    security_service.log_login_attempt(
                        user_id=user["id"],
                        ip=ip,
                        user_agent=user_agent,
                        status="otp_sent",
                        additional={"event": "otp_sent"},
                    )
                    return response
            except Error as exc:
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template("auth/login.html", error=error, success=None)



@auth_bp.route("/otp-verify", methods=["GET", "POST"])
def otp_verify():
    error = None
    if "otp_user_id" not in session:
        return redirect(url_for("auth.login"))

    if request.method == "POST":
        otp_code = request.form.get("otp_code", "").strip()
        print("FORM:", dict(request.form))
        print("OTP CODE:", repr(otp_code))
        print("REMEMBER DEVICE:", request.form.get("remember_device"))
        remember_device = True if request.form.get("remember_device") else False
        user_id = session.get("otp_user_id")
        ip = request.headers.get("X-Forwarded-For", request.remote_addr)
        user_agent = request.headers.get("User-Agent")
        pending_login = session.get("pending_login") or {}
        trusted_device_token = None

        connection = get_db_connection()
        try:
            cursor = connection.cursor(dictionary=True)
            verified = _verify_login_otp(cursor, user_id, otp_code)
            if verified:
                connection.commit()
            else:
                connection.rollback()
        finally:
            close_db_connection(connection)

        if not verified:
            security_service.log_login_attempt(
                user_id=user_id,
                ip=ip,
                user_agent=user_agent,
                status="failure",
                additional={"event": "otp_verification_failed"},
            )
            error = "Invalid or expired verification code."
        elif not _account_is_active(user_id):
            # Account was deactivated between the password step and the OTP step:
            # no session and no trusted device.
            session.clear()
            return render_template("auth/login.html", error=INACTIVE_ACCOUNT_MESSAGE, success=None)
        else:
            trusted_device_token = None
            if remember_device:
                td_connection = get_db_connection()
                try:
                    td_cursor = td_connection.cursor(dictionary=True)
                    previous_cookie = request.cookies.get(TRUSTED_DEVICE_COOKIE_NAME)
                    if previous_cookie:
                        _retire_trusted_device(td_cursor, user_id, _hash_token(previous_cookie))
                    trusted_device_token = _generate_token()
                    token_hash = _hash_token(trusted_device_token)
                    expires_at = _create_trusted_device(td_cursor, user_id, token_hash, user_agent)
                    td_connection.commit()
                    current_app.logger.debug(
                        "Trusted device created for user %s, expires_at=%s",
                        user_id,
                        expires_at,
                    )
                except Error:
                    td_connection.rollback()
                    current_app.logger.exception(
                        "Trusted device creation failed for user %s",
                        user_id,
                    )
                    trusted_device_token = None
                finally:
                    close_db_connection(td_connection)

            proc = security_service.process_login_event(
                user_id=user_id,
                ip=ip,
                user_agent=user_agent,
                screen_size=pending_login.get("screen_size"),
                time_zone=pending_login.get("time_zone"),
                platform=pending_login.get("platform"),
                status="success",
            )
            token = security_service.generate_session_token()
            security_service.create_session(
                user_id=user_id,
                session_token=token,
                jwt_token=None,
                ip=ip,
                user_agent=user_agent,
                device_fp_hash=proc.get("fingerprint"),
            )

            connection = get_db_connection()
            try:
                cursor = connection.cursor(dictionary=True)
                cursor.execute("SELECT id, full_name, role, profile_photo FROM users WHERE id = %s", (user_id,))
                user = cursor.fetchone()
            finally:
                close_db_connection(connection)

            session.clear()
            session["user_id"] = user["id"]
            session["full_name"] = user["full_name"]
            session["role"] = user["role"]
            session["profile_photo"] = user.get("profile_photo")
            session["session_token"] = token

            security_service.create_risk_alert_if_needed(user_id, proc.get("risk", {}))
            reasons = proc.get("risk", {}).get("reasons", []) if isinstance(proc.get("risk", {}), dict) else []
            if "new_device" in reasons:
                security_service.send_security_email(
                    user_id,
                    "New device login",
                    f"A new device logged into your account from IP {ip}.",
                    template_name="new_device_login.html",
                    template_ctx={
                        "ip_address": ip,
                        "user_agent": user_agent,
                        "location": proc.get("geo"),
                        "risk_score": proc.get("risk", {}).get("score"),
                    },
                )
            if "new_location" in reasons:
                security_service.send_security_email(
                    user_id,
                    "New location login",
                    f"A login from a new location was detected: {proc.get('geo')}",
                    template_name="new_location_login.html",
                    template_ctx={
                        "ip_address": ip,
                        "user_agent": user_agent,
                        "location": proc.get("geo"),
                        "risk_score": proc.get("risk", {}).get("score"),
                    },
                )
            if proc.get("risk", {}).get("score", 0) >= current_app.config.get("SECURITY_RISK_ALERT_THRESHOLD", 70.0):
                security_service.send_security_email(
                    user_id,
                    "High risk login detected",
                    f"A high-risk login was detected for your account. Score: {proc.get('risk', {}).get('score')}",
                    template_name="high_risk_login.html",
                    template_ctx={
                        "ip_address": ip,
                        "location": proc.get("geo"),
                        "risk_score": proc.get("risk", {}).get("score"),
                        "reasons": proc.get("risk", {}).get("reasons", []),
                    },
                )
            response = make_response(redirect(url_for("dashboard.overview")))
            if trusted_device_token:
                response = _set_trusted_device_cookie(response, trusted_device_token)
                current_app.logger.debug("Trusted device cookie set for user %s", user_id)
            return response

    # "Remember this device" is opt-in on this page; after a failed attempt keep the user's choice.
    remember_default = request.method == "POST" and bool(request.form.get("remember_device"))
    return render_template(
        "auth/otp_verify.html",
        error=error,
        remember_default=remember_default,
        trusted_device_hours=TRUSTED_DEVICE_EXPIRY_HOURS,
    )


@auth_bp.route("/otp-resend", methods=["POST"])
def otp_resend():
    if "otp_user_id" not in session:
        return redirect(url_for("auth.login"))

    user_id = session.get("otp_user_id")
    ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    user_agent = request.headers.get("User-Agent")

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        if _otp_request_count(cursor, user_id) >= OTP_RATE_LIMIT_COUNT:
            flash("Too many OTP requests. Please try again later.", "danger")
            return redirect(url_for("auth.otp_verify"))

        cursor.execute("SELECT email FROM users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
        if not user:
            return redirect(url_for("auth.login"))

        otp, expires_at = _create_login_otp(cursor, user_id)
        connection.commit()
    except Error:
        connection.rollback()
        flash("Unable to resend verification code right now.", "danger")
        return redirect(url_for("auth.otp_verify"))
    finally:
        close_db_connection(connection)

    if _send_login_otp_email(user["email"], otp):
        security_service.log_login_attempt(
            user_id=user_id,
            ip=ip,
            user_agent=user_agent,
            status="otp_resent",
            additional={"event": "otp_resent"},
        )
        flash("A new verification code has been sent to your email.", "success")
    else:
        flash("We could not send the verification code right now. Please try again later.", "danger")

    return redirect(url_for("auth.otp_verify"))


@auth_bp.route("/mfa-prompt", methods=["GET"]) 
def mfa_prompt():
    # show form to enter TOTP or recovery code
    if "preauth_user_id" not in session:
        return redirect(url_for("auth.login"))
    return render_template("auth/mfa_prompt.html")


@auth_bp.route("/mfa-verify", methods=["POST"])
def mfa_verify():
    if "preauth_user_id" not in session:
        flash("No pending MFA verification.", "danger")
        return redirect(url_for("auth.login"))
    user_id = session.get("preauth_user_id")
    code = request.form.get("code", "").strip()
    recovery = request.form.get("recovery_code", "").strip()

    verified = False
    if code:
        verified = security_service.verify_totp_for_user(user_id, code)
    elif recovery:
        verified = security_service.verify_recovery_code(user_id, recovery)

    if not verified:
        pending = session.get("pending_login") or {}
        ip = request.headers.get("X-Forwarded-For", request.remote_addr)
        user_agent = request.headers.get("User-Agent")
        security_service.process_login_event(
            user_id=user_id,
            ip=ip,
            user_agent=user_agent,
            screen_size=pending.get("screen_size"),
            time_zone=pending.get("time_zone"),
            platform=pending.get("platform"),
            status="failure",
        )
        flash("Invalid code or recovery code.", "danger")
        return redirect(url_for("auth.mfa_prompt"))

    # create session now
    pending = session.get("pending_login") or {}
    ip = request.headers.get("X-Forwarded-For", request.remote_addr)
    user_agent = request.headers.get("User-Agent")
    remember = True if session.get("preauth_remember") else False
    proc = security_service.process_login_event(
        user_id=user_id,
        ip=ip,
        user_agent=user_agent,
        screen_size=pending.get("screen_size"),
        time_zone=pending.get("time_zone"),
        platform=pending.get("platform"),
        status="success",
    )
    token = security_service.generate_session_token()
    security_service.create_session(user_id=user_id, session_token=token, jwt_token=None, ip=ip, user_agent=user_agent, device_fp_hash=proc.get("fingerprint"), remember=remember)

    # finalize flask session
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT id, full_name, role, profile_photo FROM users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
    finally:
        close_db_connection(connection)

    session.clear()
    session["user_id"] = user["id"]
    session["full_name"] = user["full_name"]
    session["role"] = user["role"]
    session["profile_photo"] = user.get("profile_photo")
    session["session_token"] = token

    # send emails for new device/location/high-risk as above
    risk = proc.get("risk", {})
    security_service.create_risk_alert_if_needed(user_id, risk)
    reasons = risk.get("reasons", []) if isinstance(risk, dict) else []
    if "new_device" in reasons:
        security_service.send_security_email(
            user_id,
            "New device login",
            f"A new device logged into your account from IP {ip}.",
            template_name="new_device_login.html",
            template_ctx={
                "ip_address": ip,
                "user_agent": user_agent,
                "location": proc.get("geo"),
                "risk_score": risk.get("score"),
            },
        )
    if "new_location" in reasons:
        security_service.send_security_email(
            user_id,
            "New location login",
            f"A login from a new location was detected: {proc.get('geo')}",
            template_name="new_location_login.html",
            template_ctx={
                "ip_address": ip,
                "user_agent": user_agent,
                "location": proc.get("geo"),
                "risk_score": risk.get("score"),
            },
        )
    if risk.get("score", 0) >= current_app.config.get("SECURITY_RISK_ALERT_THRESHOLD", 70.0):
        security_service.send_security_email(
            user_id,
            "High risk login detected",
            f"A high-risk login was detected for your account. Score: {risk.get('score')}",
            template_name="high_risk_login.html",
            template_ctx={
                "ip_address": ip,
                "location": proc.get("geo"),
                "risk_score": risk.get("score"),
                "reasons": risk.get("reasons", []),
            },
        )

    # cleanup
    session.pop("pending_login", None)
    session.pop("preauth_user_id", None)
    session.pop("preauth_remember", None)

    return redirect(url_for("dashboard.overview"))




@auth_bp.route("/verify-email/<token>")
def verify_email(token):
    error = None
    success = None
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, verification_sent_at, is_verified FROM users WHERE verification_token = %s",
            (token,),
        )
        user = cursor.fetchone()
        if not user:
            error = "Invalid or expired verification link."
        elif user["is_verified"]:
            if user.get("status") != ACTIVE_STATUS:
                cursor.execute(
                    """
                    UPDATE users
                    SET status = %s, verification_token = NULL, verification_sent_at = NULL
                    WHERE id = %s
                    """,
                    (ACTIVE_STATUS, user["id"]),
                )
                connection.commit()
            success = "Email already verified. Please log in."
        else:
            valid_until = (
                user["verification_sent_at"] + timedelta(hours=24)
                if user["verification_sent_at"]
                else None
            )
            if valid_until and datetime.utcnow() > valid_until:
                error = (
                    "Verification link has expired. Please request a new verification link "
                    "from the login page."
                )
            else:
                cursor.execute(
                    """
                    UPDATE users
                    SET is_verified = 1, status = %s, verification_token = NULL, verification_sent_at = NULL
                    WHERE id = %s
                    """,
                    (ACTIVE_STATUS, user["id"]),
                )
                connection.commit()
                success = "Your email has been verified. You may now log in."
    except Error as exc:
        connection.rollback()
        error = str(exc)
    finally:
        close_db_connection(connection)

    return render_template("auth/verify_email.html", error=error, success=success)


@auth_bp.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    error = None
    success = None

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not email:
            error = "Email address is required."
        else:
            connection = get_db_connection()
            try:
                cursor = connection.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id, status FROM users WHERE email = %s",
                    (email,),
                )
                user = cursor.fetchone()
                if user and user["status"] == "active":
                    token = _generate_token()
                    _set_reset_token(cursor, user["id"], token)
                    connection.commit()
                    _send_password_reset_email(email, token)
                success = (
                    "If an account with that email exists, a password reset link has been sent."
                )
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template("auth/forgot_password.html", error=error, success=success)


@auth_bp.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    error = None
    success = None
    token_valid = False

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, reset_token_expires_at
            FROM users
            WHERE reset_token = %s
            """,
            (token,),
        )
        user = cursor.fetchone()

        if not user:
            error = "Invalid or expired password reset link."
        elif not user["reset_token_expires_at"] or datetime.utcnow() > user["reset_token_expires_at"]:
            error = "This password reset link has expired. Please request a new one."
        else:
            token_valid = True

            if request.method == "POST":
                password = request.form.get("password", "")
                confirm_password = request.form.get("confirm_password", "")

                if not password or not confirm_password:
                    error = "Please enter and confirm your new password."
                elif password != confirm_password:
                    error = "Passwords do not match."
                else:
                    pwd_validation = validate_password_strength(password)
                    if not pwd_validation['valid']:
                        error = " ".join(pwd_validation['errors'])
                    else:
                        password_hash = generate_password_hash(password)
                        cursor.execute(
                        """
                        UPDATE users
                        SET password_hash = %s, reset_token = NULL, reset_token_expires_at = NULL
                        WHERE id = %s
                        """,
                        (password_hash, user["id"]),
                    )
                        # A password reset ends every remembered device: the next login needs a fresh OTP.
                        revoke_trusted_devices(cursor, user["id"])
                        connection.commit()
                        success = "Your password has been updated. You may now log in."
                        token_valid = False
    except Error as exc:
        connection.rollback()
        error = str(exc)
    finally:
        close_db_connection(connection)

    return render_template(
        "auth/reset_password.html",
        error=error,
        success=success,
        token_valid=token_valid,
        token=token,
    )


@auth_bp.route("/logout", methods=["POST"])
def logout():
    token = session.get("session_token")
    user_id = session.get("user_id")
    if token:
        security_service.revoke_session(token, user_id=user_id)
    session.clear()
    return redirect(url_for("auth.login"))


@auth_bp.route("/logout_all", methods=["POST"])
def logout_all():
    user_id = session.get("user_id")
    if user_id:
        security_service.revoke_all_sessions_for_user(user_id)
    session.clear()
    return redirect(url_for("auth.login"))
