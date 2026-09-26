import os

print("ADMIN_SECURITY FILE:")
print(__file__)

import csv
import io
from flask import Blueprint, render_template, request, redirect, url_for, flash, Response, current_app
from routes.auth import role_required
from services import security as security_service

admin_security_bp = Blueprint("admin_security", __name__, url_prefix="/admin/security")


def _csv_response(rows, fieldnames, filename):
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(fieldnames)
    for row in rows:
        writer.writerow([row.get(col, '') for col in fieldnames])
    return Response(buf.getvalue(), mimetype="text/csv", headers={"Content-Disposition": f"attachment; filename={filename}"})


def _parse_int(value, default=1):
    try:
        return max(int(value), 1)
    except Exception:
        return default


def _build_pagination_context(page, total_pages):
    return {
        "page": page,
        "total_pages": total_pages,
        "prev_page": page - 1 if page > 1 else None,
        "next_page": page + 1 if page < total_pages else None,
    }


@admin_security_bp.route("/")
@admin_security_bp.route("/overview")
@role_required("admin")
def overview():
    from database import get_db_connection, close_db_connection
    threshold = current_app.config.get("SECURITY_RISK_ALERT_THRESHOLD", 70.0)
    conn = get_db_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute("SELECT COUNT(*) AS total_events FROM login_audit_logs")
        total_events = cursor.fetchone()["total_events"]
        cursor.execute("SELECT COUNT(*) AS failed_today FROM failed_logins WHERE attempted_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR)")
        failed_today = cursor.fetchone()["failed_today"]
        cursor.execute("SELECT COUNT(*) AS high_risk_today FROM login_audit_logs WHERE occurred_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR) AND risk_score >= %s", (threshold,))
        high_risk_today = cursor.fetchone()["high_risk_today"]
        cursor.execute("SELECT COUNT(*) AS vpn_today FROM login_audit_logs WHERE occurred_at >= DATE_SUB(NOW(), INTERVAL 24 HOUR) AND JSON_EXTRACT(additional_info, '$.vpn_check.is_vpn') = true")
        vpn_today = cursor.fetchone()["vpn_today"]
        cursor.execute("SELECT COUNT(*) AS unresolved_alerts FROM risk_alerts WHERE resolved = 0")
        unresolved_alerts = cursor.fetchone()["unresolved_alerts"]
        cursor.execute("SELECT DATE(attempted_at) AS day, COUNT(*) AS count FROM failed_logins WHERE attempted_at >= DATE_SUB(CURDATE(), INTERVAL 14 DAY) GROUP BY day ORDER BY day")
        failed_by_day = cursor.fetchall()
        cursor.execute("SELECT DATE(occurred_at) AS day, COUNT(*) AS count FROM login_audit_logs WHERE occurred_at >= DATE_SUB(CURDATE(), INTERVAL 14 DAY) AND risk_score >= %s GROUP BY day ORDER BY day", (threshold,))
        high_risk_by_day = cursor.fetchall()
        cursor.execute("SELECT DATE(occurred_at) AS day, COUNT(*) AS count FROM login_audit_logs WHERE occurred_at >= DATE_SUB(CURDATE(), INTERVAL 14 DAY) AND JSON_EXTRACT(additional_info, '$.vpn_check.is_vpn') = true GROUP BY day ORDER BY day")
        vpn_by_day = cursor.fetchall()
    finally:
        close_db_connection(conn)

    def build_chart(series):
        labels = [row["day"].strftime("%Y-%m-%d") for row in series]
        values = [row["count"] for row in series]
        return {"labels": labels, "values": values}

    context = {
        "total_events": total_events,
        "failed_today": failed_today,
        "high_risk_today": high_risk_today,
        "vpn_today": vpn_today,
        "unresolved_alerts": unresolved_alerts,
        "failed_chart": build_chart(failed_by_day),
        "high_risk_chart": build_chart(high_risk_by_day),
        "vpn_chart": build_chart(vpn_by_day),
    }
    print("overview route reached")
    print(context)
    return render_template("admin/security/overview.html", **context)


@admin_security_bp.route("/events")
@role_required("admin")
def events():
    # Login audit events can contain entries for deleted users.
    # This is expected behavior: when a user is deleted, their audit logs are preserved
    # for compliance and historical analysis purposes. The LEFT JOIN ensures we display
    # "Deleted User (ID: X)" for records where the user no longer exists in the system.
    
    # filtering and pagination
    user_id = request.args.get("user_id")
    ip = request.args.get("ip")
    search = request.args.get("search")
    date_from = request.args.get("date_from")
    date_to = request.args.get("date_to")
    export = request.args.get("export") == "csv"
    page = _parse_int(request.args.get("page"), 1)
    per_page = 50
    where = []
    params = []
    if user_id:
        where.append("l.user_id = %s")
        params.append(user_id)
    if ip:
        where.append("l.ip_address = %s")
        params.append(ip)
    if date_from:
        where.append("l.occurred_at >= %s")
        params.append(date_from)
    if date_to:
        where.append("l.occurred_at <= %s")
        params.append(date_to)
    if search:
        where.append("(l.ip_address LIKE %s OR l.user_agent LIKE %s OR l.browser LIKE %s OR l.operating_system LIKE %s OR u.full_name LIKE %s OR u.email LIKE %s)")
        params.extend([f"%{search}%"] * 6)

    where_sql = "WHERE " + " AND ".join(where) if where else ""
    offset = (page - 1) * per_page
    from database import get_db_connection, close_db_connection
    conn = get_db_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        cursor.execute(f"SELECT SQL_CALC_FOUND_ROWS l.id, l.user_id, l.ip_address, l.occurred_at, COALESCE(l.country, 'Unknown') as country, COALESCE(l.city, 'Unknown') as city, l.risk_score, l.status, l.browser, l.operating_system, l.user_agent, u.full_name, u.email FROM login_audit_logs l LEFT JOIN users u ON l.user_id = u.id {where_sql} ORDER BY l.occurred_at DESC LIMIT %s OFFSET %s", tuple(params + [per_page, offset]))
        rows = cursor.fetchall()
        print("ROWS:", rows)
        print("COUNT:", len(rows))

        if export:
            return _csv_response(rows, ["id", "user_id", "full_name", "email", "occurred_at", "ip_address", "browser", "operating_system", "status", "risk_score", "country", "city"], "login_audit_events.csv")
        cursor.execute("SELECT FOUND_ROWS() AS total")
        total = cursor.fetchone()["total"]
    finally:
        close_db_connection(conn)

    total_pages = (total + per_page - 1) // per_page if total else 1
    pagination = _build_pagination_context(page, total_pages)
    return render_template("admin/security/events.html", events=rows, search=search, page=page, total_pages=total_pages, pagination=pagination)


@admin_security_bp.route("/failed_logins")
@role_required("admin")
def failed_logins():
    search = request.args.get("search")
    export = request.args.get("export") == "csv"
    page = _parse_int(request.args.get("page"), 1)
    per_page = 50
    offset = (page - 1) * per_page
    from database import get_db_connection, close_db_connection
    conn = get_db_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        where_sql = ""
        params = []
        if search:
            where_sql = "WHERE f.ip_address LIKE %s OR u.full_name LIKE %s OR u.email LIKE %s"
            params.extend([f"%{search}%", f"%{search}%", f"%{search}%"])
        cursor.execute(f"SELECT SQL_CALC_FOUND_ROWS f.id, f.user_id, f.ip_address, f.attempted_at, u.full_name, u.email FROM failed_logins f LEFT JOIN users u ON f.user_id = u.id {where_sql} ORDER BY f.attempted_at DESC LIMIT %s OFFSET %s", tuple(params + [per_page, offset]))
        rows = cursor.fetchall()
        if export:
            return _csv_response(rows, ["id", "user_id", "full_name", "email", "ip_address", "attempted_at"], "failed_logins.csv")
        cursor.execute("SELECT FOUND_ROWS() AS total")
        total = cursor.fetchone()["total"]
    finally:
        close_db_connection(conn)
    total_pages = (total + per_page - 1) // per_page if total else 1
    pagination = _build_pagination_context(page, total_pages)
    return render_template("admin/security/failed_logins.html", failed=rows, search=search, page=page, total_pages=total_pages, pagination=pagination)


@admin_security_bp.route("/alerts")
@role_required("admin")
def alerts():
    search = request.args.get("search")
    export = request.args.get("export") == "csv"
    page = _parse_int(request.args.get("page"), 1)
    per_page = 50
    offset = (page - 1) * per_page
    from database import get_db_connection, close_db_connection
    conn = get_db_connection()
    try:
        cursor = conn.cursor(dictionary=True)
        where_sql = ""
        params = []
        if search:
            where_sql = "WHERE r.alert_type LIKE %s OR r.description LIKE %s"
            params.extend([f"%{search}%", f"%{search}%"])
        cursor.execute(
            f"SELECT SQL_CALC_FOUND_ROWS r.id, r.user_id, r.alert_type, r.description, r.score, r.resolved, r.created_at, u.full_name, u.email "
            f"FROM risk_alerts r LEFT JOIN users u ON r.user_id = u.id {where_sql} "
            f"ORDER BY r.created_at DESC LIMIT %s OFFSET %s",
            tuple(params + [per_page, offset])
        )
        rows = cursor.fetchall()
        if export:
            return _csv_response(rows, ["id", "user_id", "full_name", "email", "alert_type", "description", "score", "resolved", "created_at"], "risk_alerts.csv")
        cursor.execute("SELECT FOUND_ROWS() AS total")
        total = cursor.fetchone()["total"]
    finally:
        close_db_connection(conn)
    total_pages = (total + per_page - 1) // per_page if total else 1
    pagination = _build_pagination_context(page, total_pages)
    return render_template("admin/security/alerts.html", alerts=rows, search=search, page=page, total_pages=total_pages, pagination=pagination)



@admin_security_bp.route("/alerts/resolve", methods=["POST"])
@role_required("admin")
def resolve_alert():
    alert_id = request.form.get("alert_id")
    if not alert_id:
        flash("No alert specified.", "danger")
        return redirect(url_for("admin_security.alerts"))
    from database import get_db_connection, close_db_connection
    conn = get_db_connection()
    try:
        cursor = conn.cursor()
        cursor.execute("UPDATE risk_alerts SET resolved = 1 WHERE id = %s", (alert_id,))
        conn.commit()
    finally:
        close_db_connection(conn)
    flash("Alert resolved.", "success")
    return redirect(url_for("admin_security.alerts"))
