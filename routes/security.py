from flask import Blueprint, flash, redirect, render_template, request, send_file, url_for
from routes.auth import login_required, current_user
from services import security as security_service
from io import BytesIO

security_bp = Blueprint("security", __name__, url_prefix="/security")


@security_bp.route("/dashboard")
@login_required
def dashboard():
    user = current_user()
    sessions = security_service.get_active_sessions_for_user(user["id"])
    # recent logins: fetch last 10
    connection = None
    from database import get_db_connection, close_db_connection
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT * FROM login_audit_logs WHERE user_id = %s ORDER BY occurred_at DESC LIMIT 10", (user["id"],))
        recent_logins = cursor.fetchall()
    finally:
        close_db_connection(connection)

    # mfa status
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT enabled FROM mfa_secrets WHERE user_id = %s", (user["id"],))
        row = cursor.fetchone()
        mfa_enabled = bool(row and row.get("enabled"))
    finally:
        close_db_connection(connection)

    # security score: latest risk from last login
    latest_score = None
    if recent_logins:
        latest_score = recent_logins[0].get("risk_score")

    return render_template("security/dashboard.html", sessions=sessions, recent_logins=recent_logins, mfa_enabled=mfa_enabled, security_score=latest_score)


@security_bp.route("/mfa/setup")
@login_required
def mfa_setup():
    user = current_user()
    result = security_service.enable_mfa_for_user(user["id"], user["email"])
    # result contains provisioning_uri and qr_image (BytesIO)
    qr = result["qr_image"]
    return send_file(qr, mimetype="image/png", as_attachment=False)


@security_bp.route("/mfa/activate", methods=["POST"])
@login_required
def mfa_activate():
    user = current_user()
    code = request.form.get("code")
    if not code:
        flash("Please provide the code from your authenticator app.", "danger")
        return redirect(url_for("security.dashboard"))
    ok = security_service.verify_totp_for_user(user["id"], code)
    if ok:
        security_service.activate_mfa(user["id"])
        security_service.generate_and_store_recovery_codes(user["id"])
        security_service.send_security_email(
            user["id"],
            "MFA enabled",
            "Multi-factor authentication has been enabled on your account.",
            template_name="mfa_enabled.html",
            template_ctx={
                "ip_address": request.headers.get("X-Forwarded-For", request.remote_addr),
                "user_agent": request.headers.get("User-Agent"),
            },
        )
        flash("MFA activated.", "success")
    else:
        flash("Invalid code. Try again.", "danger")
    return redirect(url_for("security.dashboard"))


@security_bp.route("/mfa/disable", methods=["POST"])
@login_required
def mfa_disable():
    user = current_user()
    security_service.disable_mfa(user["id"])
    security_service.send_security_email(
        user["id"],
        "MFA disabled",
        "Multi-factor authentication has been disabled on your account.",
        template_name="mfa_disabled.html",
        template_ctx={
            "ip_address": request.headers.get("X-Forwarded-For", request.remote_addr),
            "user_agent": request.headers.get("User-Agent"),
        },
    )
    flash("MFA disabled and recovery codes removed.", "warning")
    return redirect(url_for("security.dashboard"))


@security_bp.route("/recovery/regenerate", methods=["POST"])
@login_required
def recovery_regenerate():
    user = current_user()
    codes = security_service.generate_and_store_recovery_codes(user["id"])
    security_service.send_security_email(
        user["id"],
        "Recovery codes regenerated",
        "Your one-time recovery codes have been regenerated.",
        template_name="recovery_codes_regenerated.html",
        template_ctx={"codes": codes},
    )
    return render_template("security/recovery_codes.html", codes=codes)


@security_bp.route("/sessions")
@login_required
def sessions():
    user = current_user()
    sessions = security_service.get_active_sessions_for_user(user["id"])
    return render_template("security/sessions.html", sessions=sessions)


@security_bp.route("/sessions/revoke", methods=["POST"])
@login_required
def sessions_revoke():
    token = request.form.get("session_token")
    user = current_user()
    if token:
        security_service.revoke_session(token, user_id=user["id"])
        flash("Session revoked.", "success")
    return redirect(url_for("security.sessions"))


@security_bp.route("/sessions/revoke_all", methods=["POST"])
@login_required
def sessions_revoke_all():
    user = current_user()
    security_service.revoke_all_sessions_for_user(user["id"])
    flash("All other sessions revoked.", "success")
    return redirect(url_for("security.sessions"))
