import os
import time
import secrets
from flask_mail import Message
from extensions import mail
from datetime import datetime, timedelta
from typing import Optional
import json

from database import close_db_connection, get_db_connection
from utils.security_utils import (
    encrypt_bytes,
    decrypt_bytes,
    generate_totp_secret,
    get_totp_provisioning_uri,
    generate_qr_code_image_bytes,
    generate_recovery_codes,
    hash_code,
    fingerprint_hash,
    geo_lookup_ip,
    check_vpn_ip,
    evaluate_risk,
)
from flask import current_app, render_template


def parse_browser_from_user_agent(user_agent: str) -> str:
    """
    Extract browser name from User-Agent string.
    Detects: Chrome, Firefox, Edge, Safari, Opera, Unknown
    """
    if not user_agent:
        return "Unknown"
    
    ua = user_agent.lower()
    
    # Order matters: check more specific patterns first to avoid false matches
    if "edg/" in ua:
        return "Edge"
    elif "firefox/" in ua:
        return "Firefox"
    elif "opr/" in ua or "opera/" in ua:
        return "Opera"
    elif "crios/" in ua or "chrome/" in ua and "chromium" not in ua:
        return "Chrome"
    elif "safari/" in ua and "chrome/" not in ua and "firefox/" not in ua and "crios/" not in ua:
        return "Safari"
    else:
        return "Unknown"


def parse_os_from_user_agent(user_agent: str) -> str:
    """
    Extract operating system from User-Agent string.
    Detects: Windows 11, Windows 10, macOS, Linux, Android, iOS, Unknown
    """
    if not user_agent:
        return "Unknown"
    
    ua = user_agent.lower()
    
    # Mobile platforms first (iOS UA contains "Mac OS X", so check before macOS)
    if "iphone" in ua or "ipad" in ua or "ipod" in ua:
        return "iOS"
    elif "android" in ua:
        return "Android"
    # Windows detection
    elif "windows nt 10.0" in ua:
        # Windows 10 and 11 both use "Windows NT 10.0" in UA string
        # Refined heuristic: Most users with recent browsers on Win64 x64 are Windows 11,
        # but we can't be 100% certain without version info. Default to Windows 10 for safety
        # unless we have very specific indicators of Windows 11.
        # For practical purposes: assume Windows 10 unless indicators suggest otherwise
        return "Windows 10"
    elif "windows nt 6.3" in ua:
        return "Windows 8.1"
    elif "windows nt 6.2" in ua:
        return "Windows 8"
    elif "windows nt 6" in ua:
        return "Windows 7"
    elif "windows" in ua:
        return "Windows 10"  # Default for other Windows versions
    # macOS
    elif "macintosh" in ua or "mac os x" in ua:
        return "macOS"
    # Linux
    elif "linux" in ua:
        return "Linux"
    else:
        return "Unknown"


def enable_mfa_for_user(user_id: int, user_email: str):
    secret = generate_totp_secret()
    encrypted = encrypt_bytes(secret.encode())
    provisioning_uri = get_totp_provisioning_uri(secret, user_email, issuer=current_app.config.get("APP_NAME", "LMS"))
    # store or upsert
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "INSERT INTO mfa_secrets (user_id, secret_encrypted, enabled, created_at) VALUES (%s, %s, %s, NOW()) ON DUPLICATE KEY UPDATE secret_encrypted = VALUES(secret_encrypted), enabled = VALUES(enabled), updated_at = NOW()",
            (user_id, encrypted, 0),
        )
        connection.commit()
    finally:
        close_db_connection(connection)
    qr_img = generate_qr_code_image_bytes(provisioning_uri)
    return {"provisioning_uri": provisioning_uri, "qr_image": qr_img}


def activate_mfa(user_id: int):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("UPDATE mfa_secrets SET enabled = 1, updated_at = NOW() WHERE user_id = %s", (user_id,))
        connection.commit()
    finally:
        close_db_connection(connection)


def disable_mfa(user_id: int):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("UPDATE mfa_secrets SET enabled = 0, updated_at = NOW() WHERE user_id = %s", (user_id,))
        cursor.execute("DELETE FROM recovery_codes WHERE user_id = %s", (user_id,))
        connection.commit()
    finally:
        close_db_connection(connection)


def generate_and_store_recovery_codes(user_id: int):
    codes = generate_recovery_codes(10)
    hashed = [(user_id, hash_code(c)) for c in codes]
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("DELETE FROM recovery_codes WHERE user_id = %s", (user_id,))
        cursor.executemany("INSERT INTO recovery_codes (user_id, code_hash, used, created_at) VALUES (%s, %s, 0, NOW())", hashed)
        connection.commit()
    finally:
        close_db_connection(connection)
    return codes


def verify_recovery_code(user_id: int, provided_code: str) -> bool:
    provided_hash = hash_code(provided_code)
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT id, used FROM recovery_codes WHERE user_id = %s AND code_hash = %s", (user_id, provided_hash))
        row = cursor.fetchone()
        if not row:
            return False
        if row["used"]:
            return False
        cursor.execute("UPDATE recovery_codes SET used = 1 WHERE id = %s", (row["id"],))
        connection.commit()
        return True
    finally:
        close_db_connection(connection)


def verify_totp_for_user(user_id: int, code: str) -> bool:
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT secret_encrypted, enabled FROM mfa_secrets WHERE user_id = %s", (user_id,))
        row = cursor.fetchone()
        if not row or not row.get("enabled"):
            return False
        secret_encrypted = row["secret_encrypted"]
        return bool(secret_encrypted) and __verify_encrypted_totp(secret_encrypted, code)
    finally:
        close_db_connection(connection)


def __verify_encrypted_totp(secret_encrypted: bytes, code: str) -> bool:
    try:
        decrypted = decrypt_bytes(secret_encrypted)
        import pyotp

        totp = pyotp.TOTP(decrypted.decode())
        return totp.verify(code, valid_window=1)
    except Exception:
        return False


def log_login_attempt(user_id: Optional[int], ip: str, user_agent: str, status: str, device_fp: Optional[str] = None, geo: Optional[dict] = None, risk_score: float = 0.0, additional: Optional[dict] = None, browser: Optional[str] = None, operating_system: Optional[str] = None):
    """
    Log login attempt to audit table.
    If browser/os not provided, they will be extracted from user_agent.
    """
    # Auto-detect browser and OS if not provided
    if not browser:
        browser = parse_browser_from_user_agent(user_agent)
    if not operating_system:
        operating_system = parse_os_from_user_agent(user_agent)
    
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        print(f"LOGIN AUDIT INSERT START - Browser: {browser}, OS: {operating_system}")
        try:
            cursor.execute(
                "INSERT INTO login_audit_logs (user_id, occurred_at, ip_address, user_agent, browser, operating_system, status, risk_score, country, city, latitude, longitude, device_fingerprint_hash, additional_info) VALUES (%s, NOW(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
                (
                    user_id,
                    ip,
                    user_agent,
                    browser,
                    operating_system,
                    status,
                    risk_score,
                    (geo or {}).get("country"),
                    (geo or {}).get("city"),
                    (geo or {}).get("latitude"),
                    (geo or {}).get("longitude"),
                    device_fp,
                    json.dumps(additional) if additional else None,
                ),
            )
            connection.commit()
            print(f"LOGIN AUDIT INSERT SUCCESS - User: {user_id}, Status: {status}, IP: {ip}")
        except Exception as e:
            print(f"LOGIN AUDIT INSERT FAILED: {e}")
            connection.rollback()
            raise
    finally:
        close_db_connection(connection)


def send_security_email(user_id: int, subject: str, body: str, template_name: str = None, template_ctx: dict = None) -> bool:
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT email, full_name FROM users WHERE id = %s", (user_id,))
        user = cursor.fetchone()
        if not user or not user.get("email"):
            return False
        context = {
            "full_name": user.get("full_name"),
            "subject": subject,
            "body": body,
            "app_name": current_app.config.get("APP_NAME", "LMS"),
            "website_url": current_app.config.get("APP_URL", ""),
            "support_email": current_app.config.get("MAIL_DEFAULT_SENDER", ""),
            "login_time": datetime.utcnow().strftime("%B %d, %Y %H:%M UTC"),
        }
        if template_ctx:
            context.update(template_ctx)
        html = None
        if template_name:
            try:
                html = render_template(f"emails/security/{template_name}", **context)
            except Exception:
                html = None
        msg = Message(subject=subject, recipients=[user["email"]], body=body, sender=current_app.config.get("MAIL_DEFAULT_SENDER"))
        if html:
            msg.html = html
        mail.send(msg)
        return True
    except Exception:
        return False
    finally:
        close_db_connection(connection)


def generate_session_token() -> str:
    return secrets.token_urlsafe(32)


def update_session_activity(session_token: str):
    if not session_token:
        return
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("UPDATE user_sessions SET last_active_at = NOW() WHERE session_token = %s AND revoked_at IS NULL", (session_token,))
        connection.commit()
    finally:
        close_db_connection(connection)


def create_risk_alert_if_needed(user_id: Optional[int], risk: dict):
    try:
        score = float(risk.get("score", 0))
    except Exception:
        score = 0.0

    print("RISK DATA:", risk)
    print("RISK SCORE:", score)

    threshold = current_app.config.get("SECURITY_RISK_ALERT_THRESHOLD", 70.0)
    print("THRESHOLD:", threshold)

    if score >= threshold and user_id:
        print("INSERTING RISK ALERT")

        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                "INSERT INTO risk_alerts (user_id, alert_type, description, metadata, score, created_at) VALUES (%s, %s, %s, %s, %s, NOW())",
                (
                    user_id,
                    'high_risk_login',
                    'High risk login detected',
                    json.dumps(risk),
                    score
                )
            )
            connection.commit()
            print("RISK ALERT INSERTED")
        finally:
            close_db_connection(connection)


def create_session(user_id: int, session_token: str, jwt_token: Optional[str], ip: str, user_agent: str, device_fp_hash: Optional[str], remember: bool = False, duration_days: int = 30):
    expires = None
    if remember:
        expires = datetime.utcnow() + timedelta(days=duration_days)
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "INSERT INTO user_sessions (user_id, session_token, jwt_token, created_at, last_active_at, expires_at, ip_address, user_agent, device_fingerprint_hash, is_remembered) VALUES (%s, %s, %s, NOW(), NOW(), %s, %s, %s, %s, %s)",
            (user_id, session_token, jwt_token, expires, ip, user_agent, device_fp_hash, 1 if remember else 0),
        )
        connection.commit()
    finally:
        close_db_connection(connection)


def get_active_sessions_for_user(user_id: int):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT id, session_token, created_at, last_active_at, expires_at, ip_address, user_agent, device_fingerprint_hash, is_remembered, revoked_at FROM user_sessions WHERE user_id = %s AND revoked_at IS NULL ORDER BY last_active_at DESC", (user_id,))
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def revoke_session(session_token: str, user_id: Optional[int] = None):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        if user_id:
            cursor.execute("UPDATE user_sessions SET revoked_at = NOW() WHERE session_token = %s AND user_id = %s", (session_token, user_id))
        else:
            cursor.execute("UPDATE user_sessions SET revoked_at = NOW() WHERE session_token = %s", (session_token,))
        connection.commit()
    finally:
        close_db_connection(connection)


def revoke_all_sessions_for_user(user_id: int):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("UPDATE user_sessions SET revoked_at = NOW() WHERE user_id = %s AND revoked_at IS NULL", (user_id,))
        connection.commit()
    finally:
        close_db_connection(connection)


def record_device_fingerprint(user_id: Optional[int], user_agent: str, screen_size: str, time_zone: str, platform: str):
    fp = fingerprint_hash(user_agent, screen_size or "", time_zone or "", platform or "")
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("INSERT INTO device_fingerprints (user_id, fingerprint_hash, user_agent, screen_size, time_zone, platform, created_at) VALUES (%s, %s, %s, %s, %s, %s, NOW()) ON DUPLICATE KEY UPDATE created_at = NOW()", (user_id, fp, user_agent, screen_size, time_zone, platform))
        connection.commit()
    finally:
        close_db_connection(connection)
    return fp


def process_login_event(user_id: Optional[int], ip: str, user_agent: str, screen_size: str, time_zone: str, platform: str, status: str):
    # gather geo
    geo = geo_lookup_ip(ip)
    # fingerprint
    fp = fingerprint_hash(user_agent, screen_size or "", time_zone or "", platform or "")
    # check vpn
    vpn_result = check_vpn_ip(ip)
    is_vpn = vpn_result.get("is_vpn") if vpn_result.get("success") else False
    # fetch previous login for user
    previous = None
    if user_id:
        connection = get_db_connection()
        try:
            cursor = connection.cursor(dictionary=True)
            cursor.execute("SELECT * FROM login_audit_logs WHERE user_id = %s ORDER BY occurred_at DESC LIMIT 1", (user_id,))
            previous = cursor.fetchone()
        finally:
            close_db_connection(connection)
    # failed login count
    failed_count = 0
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT COUNT(*) FROM failed_logins WHERE ip_address = %s AND attempted_at > DATE_SUB(NOW(), INTERVAL 1 HOUR)", (ip,))
        row = cursor.fetchone()
        failed_count = row[0] if row else 0
    finally:
        close_db_connection(connection)

    # evaluate risk
    risk = evaluate_risk(user_id=user_id, ip=ip, device_fp_hash=fp, geo=geo, is_vpn=is_vpn, failed_login_count=failed_count, previous_login=previous)

    # log
    log_login_attempt(user_id=user_id, ip=ip, user_agent=user_agent, status=status, device_fp=fp, geo=geo, risk_score=risk.get("score"), additional={"vpn_check": vpn_result})
    create_risk_alert_if_needed(user_id, risk)

    # if failed and user exists, insert into failed_logins
    if status.lower() != "success":
        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute("INSERT INTO failed_logins (user_id, ip_address, attempted_at) VALUES (%s, %s, NOW())", (user_id, ip))
            connection.commit()
        finally:
            close_db_connection(connection)

    return {"risk": risk, "fingerprint": fp, "geo": geo, "vpn": vpn_result}
