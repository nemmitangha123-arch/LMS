import base64
import hashlib
import hmac
import json
import math
import os
import re
from datetime import datetime
from io import BytesIO

import pyotp
import qrcode
import requests
from cryptography.fernet import Fernet

from flask import current_app


def _derive_fernet_key():
    key = current_app.config.get("FERNET_KEY")
    if key:
        return base64.urlsafe_b64encode(key.encode()[:32])
    secret = current_app.config.get("SECRET_KEY", "")
    digest = hashlib.sha256(secret.encode()).digest()
    return base64.urlsafe_b64encode(digest)


def encrypt_bytes(plaintext: bytes) -> bytes:
    f = Fernet(_derive_fernet_key())
    return f.encrypt(plaintext)


def decrypt_bytes(token: bytes) -> bytes:
    f = Fernet(_derive_fernet_key())
    return f.decrypt(token)


# TOTP helpers
def generate_totp_secret() -> str:
    return pyotp.random_base32()


def get_totp_provisioning_uri(secret: str, email: str, issuer: str = "LMS") -> str:
    return pyotp.totp.TOTP(secret).provisioning_uri(name=email, issuer_name=issuer)


def generate_qr_code_image_bytes(data: str) -> BytesIO:
    img = qrcode.make(data)
    buf = BytesIO()
    img.save(buf, format="PNG")
    buf.seek(0)
    return buf


def verify_totp(secret_encrypted: bytes, code: str, window: int = 1) -> bool:
    try:
        secret = decrypt_bytes(secret_encrypted).decode()
        totp = pyotp.TOTP(secret)
        return totp.verify(code, valid_window=window)
    except Exception:
        return False


# Recovery codes
def generate_recovery_codes(count: int = 10) -> list:
    codes = []
    for _ in range(count):
        raw = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip("=")[:12]
        codes.append(raw)
    return codes


def hash_code(code: str) -> str:
    salt = current_app.config.get("RECOVERY_CODE_SALT", current_app.config.get("SECRET_KEY", ""))
    dk = hashlib.pbkdf2_hmac("sha256", code.encode(), salt.encode(), 100000)
    return dk.hex()


# Fingerprinting
def fingerprint_hash(user_agent: str, screen_size: str, time_zone: str, platform: str) -> str:
    payload = f"{user_agent}|{screen_size}|{time_zone}|{platform}"
    return hashlib.sha256(payload.encode()).hexdigest()


# Geo lookup (uses ip-api.com free API)
def geo_lookup_ip(ip: str) -> dict:
    if not ip:
        return {}
    try:
        url = f"http://ip-api.com/json/{ip}?fields=status,country,city,lat,lon,isp,query"
        r = requests.get(url, timeout=5)
        data = r.json()
        if data.get("status") == "success":
            return {
                "ip": data.get("query"),
                "country": data.get("country"),
                "city": data.get("city"),
                "latitude": data.get("lat"),
                "longitude": data.get("lon"),
                "provider": data.get("isp"),
            }
    except Exception:
        return {}
    return {}


# VPN/Proxy detection using IPQualityScore if API key provided
def check_vpn_ip(ip: str) -> dict:
    api_key = current_app.config.get("IPQUALITYSCORE_API_KEY")
    if not api_key:
        return {"success": False, "is_vpn": False, "is_proxy": False, "is_tor": False}
    try:
        url = f"https://ipqualityscore.com/api/json/ip/{api_key}/{ip}"
        r = requests.get(url, timeout=6)
        data = r.json()
        return {
            "success": True,
            "is_vpn": data.get("vpn", False) or data.get("proxy", False),
            "is_proxy": data.get("proxy", False),
            "is_tor": data.get("tor", False),
            "fraud_score": data.get("fraud_score", 0),
        }
    except Exception:
        return {"success": False, "is_vpn": False, "is_proxy": False, "is_tor": False}


# Haversine distance
def _haversine_km(lat1, lon1, lat2, lon2):
    R = 6371.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return R * 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def travel_speed_kmh(prev_lat, prev_lon, prev_time, curr_lat, curr_lon, curr_time):
    try:
        dist_km = _haversine_km(prev_lat, prev_lon, curr_lat, curr_lon)
        secs = (curr_time - prev_time).total_seconds()
        hours = secs / 3600.0 if secs > 0 else 0.0
        return dist_km / hours if hours > 0 else float('inf')
    except Exception:
        return float('inf')


# Risk scoring
def evaluate_risk(
    user_id: int,
    ip: str,
    device_fp_hash: str,
    geo: dict,
    is_vpn: bool = False,
    failed_login_count: int = 0,
    previous_login: dict = None,
) -> dict:
    score = 0.0
    reasons = []

    # New device
    if previous_login is None or previous_login.get("device_fingerprint_hash") != device_fp_hash:
        score += 30
        reasons.append("new_device")

    # New location
    if previous_login is None or (previous_login.get("country") and geo.get("country") and previous_login.get("country") != geo.get("country")):
        score += 25
        reasons.append("new_location")

    # VPN/proxy
    if is_vpn:
        score += 40
        reasons.append("vpn_proxy_detected")

    # Multiple failed logins
    if failed_login_count >= 3:
        added = min(30, failed_login_count * 10)
        score += added
        reasons.append("multiple_failed_logins")

    # Impossible travel
    if previous_login and previous_login.get("latitude") and previous_login.get("longitude") and geo.get("latitude") and geo.get("longitude"):
        prev_time = previous_login.get("occurred_at")
        if isinstance(prev_time, str):
            try:
                prev_time = datetime.fromisoformat(prev_time)
            except Exception:
                prev_time = None
        if prev_time:
            speed = travel_speed_kmh(
                float(previous_login.get("latitude")),
                float(previous_login.get("longitude")),
                prev_time,
                float(geo.get("latitude")),
                float(geo.get("longitude")),
                datetime.utcnow(),
            )
            if speed != float('inf') and speed > 900.0:  # >900 km/h improbable for normal travel
                score += 50
                reasons.append("impossible_travel")

    score = min(score, 100.0)
    return {"score": round(score, 2), "reasons": reasons}


# Password Strength Validation
def validate_password_strength(password: str) -> dict:
    """
    Validate password strength against security requirements.
    
    Returns:
        dict: {
            'valid': bool,
            'strength': str ('weak', 'medium', 'strong'),
            'errors': list of error messages,
            'requirements_met': {
                'length': bool,
                'uppercase': bool,
                'lowercase': bool,
                'number': bool,
                'special_char': bool
            }
        }
    """
    errors = []
    requirements_met = {
        'length': False,
        'uppercase': False,
        'lowercase': False,
        'number': False,
        'special_char': False
    }
    
    # Check minimum length (8 characters)
    if len(password) >= 8:
        requirements_met['length'] = True
    else:
        errors.append("Password must be at least 8 characters long.")
    
    # Check for uppercase letter (A-Z)
    if re.search(r'[A-Z]', password):
        requirements_met['uppercase'] = True
    else:
        errors.append("Password must contain at least one uppercase letter (A-Z).")
    
    # Check for lowercase letter (a-z)
    if re.search(r'[a-z]', password):
        requirements_met['lowercase'] = True
    else:
        errors.append("Password must contain at least one lowercase letter (a-z).")
    
    # Check for number (0-9)
    if re.search(r'[0-9]', password):
        requirements_met['number'] = True
    else:
        errors.append("Password must contain at least one number (0-9).")
    
    # Check for special character
    if re.search(r'[!@#$%^&*()_+\-=\[\]{}|;:,.<>?]', password):
        requirements_met['special_char'] = True
    else:
        errors.append("Password must contain at least one special character (!@#$%^&*()_+-=[]{}|;:,.<>?).")
    
    # Determine strength based on requirements met
    requirements_count = sum(1 for v in requirements_met.values() if v)
    if requirements_count < 3:
        strength = 'weak'
    elif requirements_count < 5:
        strength = 'medium'
    else:
        strength = 'strong'
    
    valid = len(errors) == 0
    
    return {
        'valid': valid,
        'strength': strength,
        'errors': errors,
        'requirements_met': requirements_met
    }
