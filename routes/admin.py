import hashlib
import os
import re
import traceback
import uuid

from datetime import datetime
from werkzeug.utils import secure_filename

from flask import Blueprint, current_app, flash, redirect, render_template, request, session, url_for

from database import close_db_connection, get_db_connection
from routes.auth import login_required, role_required
from services.settings import get_passing_percentage, set_passing_percentage
from services import payments as payment_service


admin_bp = Blueprint("admin", __name__, url_prefix="/admin")

_ACTIVITY_LIMIT = 15


def _search_clause(search):
    if not search:
        return "", ()
    term = f"%{search.strip()}%"
    return " AND (u.full_name LIKE %s OR u.email LIKE %s)", (term, term)


def _allowed_certificate_template_filename(filename):
    if not filename:
        return False
    allowed_extensions = {"jpg", "jpeg", "png"}
    return "." in filename and filename.rsplit(".", 1)[1].lower() in allowed_extensions


def _certificate_template_upload_folder():
    upload_folder = os.path.join(current_app.root_path, "static", "uploads", "certificate_templates")
    os.makedirs(upload_folder, exist_ok=True)
    return upload_folder


def _fetch_latest_certificate_template_id(connection):
    cursor = connection.cursor()
    cursor.execute(
        "SELECT id FROM certificate_templates ORDER BY created_at DESC LIMIT 1"
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _generate_certificate_number(student_id, course_id, issue_date):
    digest = hashlib.sha1(f"{student_id}-{course_id}-{issue_date.isoformat()}".encode()).hexdigest()[:10].upper()
    date_key = issue_date.strftime("%Y%m%d")
    return f"CERT-{date_key}-{digest}"


@admin_bp.context_processor
def _admin_counts_context():
    """Provide small admin counts to templates (e.g., pending certificate requests)."""
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT SUM(status = 'pending') AS pending FROM certificate_requests"
        )
        row = cursor.fetchone()
        pending = int(row[0]) if row and row[0] is not None else 0
        try:
            cursor.execute("SELECT COUNT(*) FROM payments WHERE status = 'pending'")
            row = cursor.fetchone()
            pending_payments = int(row[0]) if row and row[0] is not None else 0
        except Exception:
            current_app.logger.exception("Unable to count pending payments")
            pending_payments = 0
    finally:
        close_db_connection(connection)
    return {"pending_certificate_requests": pending, "pending_payment_count": pending_payments}


@admin_bp.route("/students", methods=["GET"])
@login_required
@role_required("admin")
def students():
    search = request.args.get("search", "").strip()
    where_extra, params = _search_clause(search)

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            f"""
            SELECT u.id, u.full_name, u.email, u.phone, u.status, u.created_at, u.profile_photo,
                   COUNT(DISTINCT e.id) AS enrolled_courses
            FROM users u
            LEFT JOIN enrollments e ON e.student_id = u.id AND e.status = 'active'
            WHERE u.role = 'student'{where_extra}
            GROUP BY u.id, u.full_name, u.email, u.phone, u.status, u.created_at
            ORDER BY u.full_name ASC
            """,
            params,
        )
        students_list = cursor.fetchall()
    finally:
        close_db_connection(connection)

    return render_template(
        "admin/students.html",
        students=students_list,
        search=search,
    )


@admin_bp.route("/teachers", methods=["GET"])
@login_required
@role_required("admin")
def teachers():
    search = request.args.get("search", "").strip()
    where_extra, params = _search_clause(search)

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            f"""
            SELECT u.id, u.full_name, u.email, u.phone, u.status, u.created_at, u.profile_photo,
                   COUNT(DISTINCT c.id) AS assigned_courses
            FROM users u
            LEFT JOIN courses c ON c.instructor_id = u.id
            WHERE u.role = 'teacher'{where_extra}
            GROUP BY u.id, u.full_name, u.email, u.phone, u.status, u.created_at
            ORDER BY u.full_name ASC
            """,
            params,
        )
        teachers_list = cursor.fetchall()
    finally:
        close_db_connection(connection)

    return render_template(
        "admin/teachers.html",
        teachers=teachers_list,
        search=search,
    )


@admin_bp.route("/activity", methods=["GET"])
@login_required
@role_required("admin")
def activity():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)

        cursor.execute(
            """
            SELECT id, full_name, email, created_at
            FROM users
            WHERE role = 'student'
            ORDER BY created_at DESC
            LIMIT %s
            """,
            (_ACTIVITY_LIMIT,),
        )
        recent_registrations = cursor.fetchall()

        cursor.execute(
            """
            SELECT e.id, e.enrolled_at, e.status,
                   u.full_name AS student_name, u.email AS student_email,
                   c.title AS course_title
            FROM enrollments e
            JOIN users u ON u.id = e.student_id
            JOIN courses c ON c.id = e.course_id
            ORDER BY e.enrolled_at DESC
            LIMIT %s
            """,
            (_ACTIVITY_LIMIT,),
        )
        recent_enrollments = cursor.fetchall()

        cursor.execute(
            """
            SELECT s.id, s.submitted_at, s.status,
                   u.full_name AS student_name,
                   a.title AS assignment_title,
                   c.title AS course_title
            FROM submissions s
            JOIN users u ON u.id = s.student_id
            JOIN assignments a ON a.id = s.assignment_id
            JOIN courses c ON c.id = a.course_id
            ORDER BY s.submitted_at DESC
            LIMIT %s
            """,
            (_ACTIVITY_LIMIT,),
        )
        recent_submissions = cursor.fetchall()

        cursor.execute(
            """
            SELECT ea.id, ea.status, ea.started_at, ea.submitted_at,
                   u.full_name AS student_name,
                   ex.title AS exam_title,
                   c.title AS course_title
            FROM exam_attempts ea
            JOIN users u ON u.id = ea.student_id
            JOIN exams ex ON ex.id = ea.exam_id
            JOIN courses c ON c.id = ex.course_id
            ORDER BY COALESCE(ea.submitted_at, ea.started_at) DESC
            LIMIT %s
            """,
            (_ACTIVITY_LIMIT,),
        )
        recent_exam_attempts = cursor.fetchall()
    finally:
        close_db_connection(connection)

    return render_template(
        "admin/activity.html",
        recent_registrations=recent_registrations,
        recent_enrollments=recent_enrollments,
        recent_submissions=recent_submissions,
        recent_exam_attempts=recent_exam_attempts,
    )


@admin_bp.route("/reports", methods=["GET"])
@login_required
@role_required("admin")
def reports():
    return render_template("admin/reports.html")


@admin_bp.route("/reports/students", methods=["GET"])
@login_required
@role_required("admin")
def report_students():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT u.id, u.full_name, u.email, u.phone, u.status, u.created_at,
                   COUNT(DISTINCT e.id) AS total_enrollments,
                   SUM(e.status = 'active') AS active_enrollments,
                   SUM(e.status = 'completed') AS completed_enrollments
            FROM users u
            LEFT JOIN enrollments e ON e.student_id = u.id
            WHERE u.role = 'student'
            GROUP BY u.id, u.full_name, u.email, u.phone, u.status, u.created_at
            ORDER BY u.full_name ASC
            """
        )
        rows = cursor.fetchall()
    finally:
        close_db_connection(connection)

    return render_template("admin/report_students.html", rows=rows)


@admin_bp.route("/reports/attendance", methods=["GET"])
@login_required
@role_required("admin")
def report_attendance():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT a.id, a.class_date, a.status, a.marked_at,
                   u.full_name AS student_name, u.email AS student_email,
                   c.title AS course_title,
                   m.full_name AS marked_by_name
            FROM attendance a
            JOIN users u ON u.id = a.student_id
            JOIN courses c ON c.id = a.course_id
            JOIN users m ON m.id = a.marked_by
            ORDER BY a.class_date DESC, a.marked_at DESC
            """
        )
        rows = cursor.fetchall()
    finally:
        close_db_connection(connection)

    return render_template("admin/report_attendance.html", rows=rows)


@admin_bp.route("/reports/results", methods=["GET"])
@login_required
@role_required("admin")
def report_results():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT r.id, r.exam_title, r.total_marks, r.obtained_marks, r.grade,
                   r.published_at,
                   u.full_name AS student_name, u.email AS student_email,
                   c.title AS course_title,
                   p.full_name AS published_by_name
            FROM results r
            JOIN users u ON u.id = r.student_id
            JOIN courses c ON c.id = r.course_id
            JOIN users p ON p.id = r.published_by
            ORDER BY r.published_at DESC
            """
        )
        rows = cursor.fetchall()
    finally:
        close_db_connection(connection)

    return render_template("admin/report_results.html", rows=rows)


@admin_bp.route("/reports/courses", methods=["GET"])
@login_required
@role_required("admin")
def report_courses():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.title, c.category, c.status, c.created_at,
                   u.full_name AS instructor_name,
                   COUNT(DISTINCT e.id) AS total_enrollments,
                   SUM(e.status = 'active') AS active_enrollments,
                   COUNT(DISTINCT a.id) AS assignment_count,
                   COUNT(DISTINCT ex.id) AS exam_count
            FROM courses c
            LEFT JOIN users u ON u.id = c.instructor_id
            LEFT JOIN enrollments e ON e.course_id = c.id
            LEFT JOIN assignments a ON a.course_id = c.id
            LEFT JOIN exams ex ON ex.course_id = c.id
            GROUP BY c.id, c.title, c.category, c.status, c.created_at, u.full_name
            ORDER BY c.title ASC
            """
        )
        rows = cursor.fetchall()
    finally:
        close_db_connection(connection)

    return render_template("admin/report_courses.html", rows=rows)


@admin_bp.route("/certificate-requests", methods=["GET"])
@login_required
@role_required("admin")
def certificate_requests():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT cr.id, cr.status, cr.requested_at, cr.reviewed_at, cr.reviewed_by,
                   u.full_name AS student_name, u.email AS student_email,
                   c.title AS course_title,
                   reviewer.full_name AS reviewed_by_name
            FROM certificate_requests cr
            JOIN users u ON u.id = cr.student_id
            JOIN courses c ON c.id = cr.course_id
            LEFT JOIN users reviewer ON reviewer.id = cr.reviewed_by
            ORDER BY cr.requested_at DESC
            """
        )
        requests = cursor.fetchall()
        # counts by status
        cursor.execute(
            """
            SELECT
                SUM(cr.status = 'pending') AS pending_count,
                SUM(cr.status = 'approved') AS approved_count,
                SUM(cr.status = 'rejected') AS rejected_count
            FROM certificate_requests cr
            """
        )
        counts_row = cursor.fetchone() or {}
        counts = {
            'pending': int(counts_row.get('pending_count') or 0),
            'approved': int(counts_row.get('approved_count') or 0),
            'rejected': int(counts_row.get('rejected_count') or 0),
        }
    finally:
        close_db_connection(connection)

    return render_template("admin/certificate_requests.html", requests=requests, counts=counts)


@admin_bp.route("/certificate-templates", methods=["GET"])
@login_required
@role_required("admin")
def certificate_templates():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, template_name, template_image, created_at
            FROM certificate_templates
            ORDER BY created_at DESC
            """
        )
        templates = cursor.fetchall()
    finally:
        close_db_connection(connection)

    return render_template("admin/certificate_templates.html", templates=templates)


@admin_bp.route("/certificate-designer", methods=["GET"])
@login_required
@role_required("admin")
def certificate_designer():
    template_id = request.args.get("template_id")
    template = None
    if template_id:
        try:
            template_id = int(template_id)
        except (TypeError, ValueError):
            template_id = None
    if template_id:
        connection = get_db_connection()
        try:
            cursor = connection.cursor(dictionary=True)
            cursor.execute(
                "SELECT * FROM certificate_templates WHERE id = %s",
                (template_id,),
            )
            template = cursor.fetchone()
            if template is not None:
                current_app.logger.info(
                    "DESIGNER LOAD student_name coords from DB: student_name_x=%s, student_name_y=%s",
                    template.get('student_name_x'),
                    template.get('student_name_y'),
                )
        finally:
            close_db_connection(connection)

    return render_template("admin/certificate_designer.html", template=template)


def _save_certificate_template_file(file_storage):
    if not file_storage or not file_storage.filename:
        return None

    safe_original = secure_filename(file_storage.filename)
    if not _allowed_certificate_template_filename(safe_original):
        return None

    _, ext = os.path.splitext(safe_original)
    ext = ext.lower() or ''
    filename = f"{uuid.uuid4().hex}{ext}"
    upload_folder = _certificate_template_upload_folder()
    file_path = os.path.join(upload_folder, filename)

    try:
        file_storage.save(file_path)
        if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
            return None
    except Exception:
        return None

    return filename


@admin_bp.route("/certificate-designer/save", methods=["POST"])
@login_required
@role_required("admin")
def save_certificate_designer():
    template_name = request.form.get("template_name", "").strip()
    if not template_name:
        flash("Template name is required.", "danger")
        return redirect(url_for("admin.certificate_designer"))

    logo_file = request.files.get("logo_image")
    director_file = request.files.get("director_signature")
    instructor_file = request.files.get("instructor_signature")

    def save_file(file_obj, field_label):
        if not file_obj or not file_obj.filename:
            return None, None
        filename = _save_certificate_template_file(file_obj)
        if not filename:
            return None, f"Unable to save {field_label}. Please use a JPG or PNG image."
        return filename, None

    logo_filename, logo_error = save_file(logo_file, "LMS logo")
    if logo_error:
        flash(logo_error, "danger")
        return redirect(url_for("admin.certificate_designer"))

    director_filename, director_error = save_file(director_file, "director signature")
    if director_error:
        flash(director_error, "danger")
        return redirect(url_for("admin.certificate_designer"))

    instructor_filename, instructor_error = save_file(instructor_file, "instructor signature")
    if instructor_error:
        flash(instructor_error, "danger")
        return redirect(url_for("admin.certificate_designer"))

    template_id = request.form.get("template_id")
    existing_template = None
    if template_id:
        try:
            template_id = int(template_id)
        except (TypeError, ValueError):
            template_id = None
    if template_id:
        connection = get_db_connection()
        try:
            cursor = connection.cursor(dictionary=True)
            cursor.execute(
                "SELECT * FROM certificate_templates WHERE id = %s",
                (template_id,),
            )
            existing_template = cursor.fetchone()
        finally:
            close_db_connection(connection)
        if not existing_template:
            flash("Certificate template not found for editing.", "danger")
            return redirect(url_for("admin.certificate_designer"))

    def int_field(name, default):
        try:
            return int(request.form.get(name, default))
        except (TypeError, ValueError):
            return default

    def text_field(name, default):
        value = request.form.get(name, default)
        if value is None:
            return default
        return value.strip() or default

    def color_field(name, default):
        value = request.form.get(name, default)
        if not value:
            return default
        value = value.strip()
        if value.startswith("#"):
            return value.lower()
        return f"#{value.lower()}" if len(value) == 6 else default

    def bool_field(name, default=True):
        if request.form.get(name) is None:
            return default
        return request.form.get(name) in ("on", "1", "true", "True")

    student_name_x = int_field("student_name_x", 400)
    student_name_y = int_field("student_name_y", 350)
    current_app.logger.info(
        "DESIGNER SAVE request.form student_name coords: student_name_x=%s, student_name_y=%s",
        request.form.get("student_name_x"),
        request.form.get("student_name_y"),
    )
    student_name_font_size = int_field("student_name_font_size", 28)
    student_name_font_family = text_field("student_name_font_family", "Helvetica-Bold")
    student_name_color = color_field("student_name_color", "#111111")
    student_name_alignment = text_field("student_name_alignment", "center")
    course_name_x = int_field("course_name_x", 400)
    course_name_y = int_field("course_name_y", 300)
    course_name_font_size = int_field("course_name_font_size", 20)
    course_name_font_family = text_field("course_name_font_family", "Helvetica")
    course_name_color = color_field("course_name_color", "#333333")
    course_name_alignment = text_field("course_name_alignment", "center")
    issue_date_x = int_field("issue_date_x", 250)
    issue_date_y = int_field("issue_date_y", 180)
    issue_date_font_size = int_field("issue_date_font_size", 14)
    issue_date_font_family = text_field("issue_date_font_family", "Helvetica")
    issue_date_color = color_field("issue_date_color", "#333333")
    issue_date_alignment = text_field("issue_date_alignment", "center")
    certificate_number_x = int_field("certificate_number_x", 550)
    certificate_number_y = int_field("certificate_number_y", 180)
    certificate_number_font_size = int_field("certificate_number_font_size", 14)
    certificate_number_font_family = text_field("certificate_number_font_family", "Helvetica")
    certificate_number_color = color_field("certificate_number_color", "#333333")
    certificate_number_alignment = text_field("certificate_number_alignment", "center")
    title_x = int_field("title_x", 400)
    title_y = int_field("title_y", 500)
    title_font_size = int_field("title_font_size", 22)
    title_font_family = text_field("title_font_family", "Helvetica-Bold")
    title_color = color_field("title_color", "#222222")
    title_alignment = text_field("title_alignment", "center")
    logo_x = int_field("logo_x", 100)
    logo_y = int_field("logo_y", 525)
    logo_width = int_field("logo_width", 120)
    logo_height = int_field("logo_height", 40)
    director_signature_x = int_field("director_signature_x", 230)
    director_signature_y = int_field("director_signature_y", 85)
    director_signature_width = int_field("director_signature_width", 150)
    director_signature_height = int_field("director_signature_height", 50)
    instructor_signature_x = int_field("instructor_signature_x", 620)
    instructor_signature_y = int_field("instructor_signature_y", 85)
    instructor_signature_width = int_field("instructor_signature_width", 150)
    instructor_signature_height = int_field("instructor_signature_height", 50)
    show_logo = bool_field("show_logo", True)
    show_issue_date = bool_field("show_issue_date", True)
    show_certificate_number = bool_field("show_certificate_number", True)
    show_director_signature = bool_field("show_director_signature", True)
    show_instructor_signature = bool_field("show_instructor_signature", True)

    if existing_template:
        logo_filename = logo_filename or existing_template.get("logo_image")
        director_filename = director_filename or existing_template.get("director_signature_image") or existing_template.get("director_signature")
        instructor_filename = instructor_filename or existing_template.get("instructor_signature_image") or existing_template.get("instructor_signature")
        logo_width = int_field("logo_width", existing_template.get("logo_width") or 120)
        logo_height = int_field("logo_height", existing_template.get("logo_height") or 40)
        director_signature_width = int_field("director_signature_width", existing_template.get("director_signature_width") or 150)
        director_signature_height = int_field("director_signature_height", existing_template.get("director_signature_height") or 50)
        instructor_signature_width = int_field("instructor_signature_width", existing_template.get("instructor_signature_width") or 150)
        instructor_signature_height = int_field("instructor_signature_height", existing_template.get("instructor_signature_height") or 50)
        show_logo = bool_field("show_logo", existing_template.get("show_logo") is not None and bool(existing_template.get("show_logo")))
        show_issue_date = bool_field("show_issue_date", existing_template.get("show_issue_date") is not None and bool(existing_template.get("show_issue_date")))
        show_certificate_number = bool_field("show_certificate_number", existing_template.get("show_certificate_number") is not None and bool(existing_template.get("show_certificate_number")))
        show_director_signature = bool_field("show_director_signature", existing_template.get("show_director_signature") is not None and bool(existing_template.get("show_director_signature")))
        show_instructor_signature = bool_field("show_instructor_signature", existing_template.get("show_instructor_signature") is not None and bool(existing_template.get("show_instructor_signature")))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        print("student_name_font_size =", student_name_font_size)
        print("course_name_font_size =", course_name_font_size)
        if existing_template:
            cursor.execute(
                """
                UPDATE certificate_templates SET
                    template_name = %s,
                    template_image = %s,
                    logo_image = %s,
                    director_signature_image = %s,
                    instructor_signature_image = %s,
                    student_name_x = %s,
                    student_name_y = %s,
                    student_name_font_size = %s,
                    student_name_font_family = %s,
                    student_name_color = %s,
                    student_name_alignment = %s,
                    course_name_x = %s,
                    course_name_y = %s,
                    course_name_font_size = %s,
                    course_name_font_family = %s,
                    course_name_color = %s,
                    course_name_alignment = %s,
                    issue_date_x = %s,
                    issue_date_y = %s,
                    issue_date_font_size = %s,
                    issue_date_font_family = %s,
                    issue_date_color = %s,
                    issue_date_alignment = %s,
                    certificate_number_x = %s,
                    certificate_number_y = %s,
                    certificate_number_font_size = %s,
                    certificate_number_font_family = %s,
                    certificate_number_color = %s,
                    certificate_number_alignment = %s,
                    title_x = %s,
                    title_y = %s,
                    title_font_size = %s,
                    title_font_family = %s,
                    title_color = %s,
                    title_alignment = %s,
                    logo_x = %s,
                    logo_y = %s,
                    logo_width = %s,
                    logo_height = %s,
                    director_signature_x = %s,
                    director_signature_y = %s,
                    director_signature_width = %s,
                    director_signature_height = %s,
                    instructor_signature_x = %s,
                    instructor_signature_y = %s,
                    instructor_signature_width = %s,
                    instructor_signature_height = %s,
                    show_logo = %s,
                    show_issue_date = %s,
                    show_certificate_number = %s,
                    show_director_signature = %s,
                    show_instructor_signature = %s
                WHERE id = %s
                """,
                (
                    template_name,
                    existing_template.get("template_image"),
                    logo_filename,
                    director_filename,
                    instructor_filename,
                    student_name_x,
                    student_name_y,
                    student_name_font_size,
                    student_name_font_family,
                    student_name_color,
                    student_name_alignment,
                    course_name_x,
                    course_name_y,
                    course_name_font_size,
                    course_name_font_family,
                    course_name_color,
                    course_name_alignment,
                    issue_date_x,
                    issue_date_y,
                    issue_date_font_size,
                    issue_date_font_family,
                    issue_date_color,
                    issue_date_alignment,
                    certificate_number_x,
                    certificate_number_y,
                    certificate_number_font_size,
                    certificate_number_font_family,
                    certificate_number_color,
                    certificate_number_alignment,
                    title_x,
                    title_y,
                    title_font_size,
                    title_font_family,
                    title_color,
                    title_alignment,
                    logo_x,
                    logo_y,
                    logo_width,
                    logo_height,
                    director_signature_x,
                    director_signature_y,
                    director_signature_width,
                    director_signature_height,
                    instructor_signature_x,
                    instructor_signature_y,
                    instructor_signature_width,
                    instructor_signature_height,
                    int(show_logo),
                    int(show_issue_date),
                    int(show_certificate_number),
                    int(show_director_signature),
                    int(show_instructor_signature),
                    existing_template["id"],
                ),
            )
            current_app.logger.info(
                "DESIGNER UPDATE student_name write values: student_name_x=%s, student_name_y=%s",
                student_name_x,
                student_name_y,
            )
        else:
            print("student_name_font_size =", student_name_font_size)
            print("course_name_font_size =", course_name_font_size)
            cursor.execute(
                """
                INSERT INTO certificate_templates (
                    template_name,
                    template_image,
                    logo_image,
                    director_signature_image,
                    instructor_signature_image,
                    student_name_x,
                    student_name_y,
                    student_name_font_size,
                    student_name_font_family,
                    student_name_color,
                    student_name_alignment,
                    course_name_x,
                    course_name_y,
                    course_name_font_size,
                    course_name_font_family,
                    course_name_color,
                    course_name_alignment,
                    issue_date_x,
                    issue_date_y,
                    issue_date_font_size,
                    issue_date_font_family,
                    issue_date_color,
                    issue_date_alignment,
                    certificate_number_x,
                    certificate_number_y,
                    certificate_number_font_size,
                    certificate_number_font_family,
                    certificate_number_color,
                    certificate_number_alignment,
                    title_x,
                    title_y,
                    title_font_size,
                    title_font_family,
                    title_color,
                    title_alignment,
                    logo_x,
                    logo_y,
                    logo_width,
                    logo_height,
                    director_signature_x,
                    director_signature_y,
                    director_signature_width,
                    director_signature_height,
                    instructor_signature_x,
                    instructor_signature_y,
                    instructor_signature_width,
                    instructor_signature_height,
                    show_logo,
                    show_issue_date,
                    show_certificate_number,
                    show_director_signature,
                    show_instructor_signature
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    template_name,
                    None,
                    logo_filename,
                    director_filename,
                    instructor_filename,
                    student_name_x,
                    student_name_y,
                    student_name_font_size,
                    student_name_font_family,
                    student_name_color,
                    student_name_alignment,
                    course_name_x,
                    course_name_y,
                    course_name_font_size,
                    course_name_font_family,
                    course_name_color,
                    course_name_alignment,
                    issue_date_x,
                    issue_date_y,
                    issue_date_font_size,
                    issue_date_font_family,
                    issue_date_color,
                    issue_date_alignment,
                    certificate_number_x,
                    certificate_number_y,
                    certificate_number_font_size,
                    certificate_number_font_family,
                    certificate_number_color,
                    certificate_number_alignment,
                    title_x,
                    title_y,
                    title_font_size,
                    title_font_family,
                    title_color,
                    title_alignment,
                    logo_x,
                    logo_y,
                    logo_width,
                    logo_height,
                    director_signature_x,
                    director_signature_y,
                    director_signature_width,
                    director_signature_height,
                    instructor_signature_x,
                    instructor_signature_y,
                    instructor_signature_width,
                    instructor_signature_height,
                    int(show_logo),
                    int(show_issue_date),
                    int(show_certificate_number),
                    int(show_director_signature),
                    int(show_instructor_signature),
                ),
            )
        connection.commit()
        flash("Certificate designer settings saved successfully.", "success")
    except Exception as exc:
        connection.rollback()
        current_app.logger.exception("Unable to save certificate designer settings: %s", exc)
        flash(f"Unable to save certificate designer settings: {str(exc)}", "danger")
    finally:
        close_db_connection(connection)

    if existing_template:
        return redirect(url_for("admin.certificate_designer", template_id=existing_template["id"]))
    return redirect(url_for("admin.certificate_designer"))


@admin_bp.route("/certificate-templates/upload", methods=["POST"])
@login_required
@role_required("admin")
def upload_certificate_template():
    template_name = request.form.get("template_name", "").strip()
    file = request.files.get("template_image")

    current_app.logger.info("upload_certificate_template invoked")
    current_app.logger.debug("form keys: %s", list(request.form.keys()))
    current_app.logger.debug("files keys: %s", list(request.files.keys()))
    current_app.logger.debug("template_name provided: %s", template_name)

    if not template_name:
        flash("Template name is required.", "danger")
        current_app.logger.warning("Upload failed: missing template_name")
        return redirect(url_for("admin.certificate_templates"))

    if not file or file.filename == "":
        flash("Please upload a JPG or PNG image for the certificate template.", "danger")
        current_app.logger.warning("Upload failed: missing file object or filename. file: %s", getattr(file, 'filename', None))
        return redirect(url_for("admin.certificate_templates"))

    # Validate extension using secure filename
    original_filename = file.filename
    safe_original = secure_filename(original_filename)
    if not _allowed_certificate_template_filename(safe_original):
        flash("Please upload a JPG or PNG image for the certificate template.", "danger")
        current_app.logger.warning("Upload failed: invalid file extension. original: %s safe: %s", original_filename, safe_original)
        return redirect(url_for("admin.certificate_templates"))

    # generate a UUID filename while preserving extension
    upload_folder = _certificate_template_upload_folder()
    current_app.logger.debug("Upload folder: %s", upload_folder)
    # verify upload folder writable
    try:
        if not os.access(upload_folder, os.W_OK):
            current_app.logger.error("Upload folder not writable: %s", upload_folder)
            flash(f"Upload directory is not writable: {upload_folder}", "danger")
            return redirect(url_for("admin.certificate_templates"))
    except Exception:
        current_app.logger.exception("Error checking upload folder access")

    _, ext = os.path.splitext(safe_original)
    ext = ext.lower() or ''
    generated_name = f"{uuid.uuid4().hex}{ext}"
    filename = generated_name
    file_path = os.path.join(upload_folder, filename)
    current_app.logger.info("Original filename: %s", original_filename)
    current_app.logger.info("Generated filename: %s", filename)
    current_app.logger.info("Final save path: %s", file_path)

    try:
        current_app.logger.info("Saving uploaded file to %s", file_path)
        file.save(file_path)
        # explicit debug prints for filesystem verification
        print("SAVE PATH:", file_path)
        print("FILE EXISTS:", os.path.exists(file_path))
        try:
            print("FILE SIZE:", os.path.getsize(file_path))
        except Exception:
            print("FILE SIZE: unknown")
        # verify file saved
        if not os.path.exists(file_path) or os.path.getsize(file_path) == 0:
            current_app.logger.error("Saved file missing or empty: %s", file_path)
            flash("Uploaded file could not be saved or was empty.", "danger")
            return redirect(url_for("admin.certificate_templates"))
    except Exception as exc:
        current_app.logger.exception("Unable to save certificate template image: %s", exc)
        traceback.print_exc()
        flash(f"Unable to save certificate template image: {str(exc)}", "danger")
        return redirect(url_for("admin.certificate_templates"))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        current_app.logger.debug("Inserting DB record: %s, %s", template_name, filename)
        cursor.execute(
            """
            INSERT INTO certificate_templates (template_name, template_image)
            VALUES (%s, %s)
            """,
            (template_name, filename),
        )
        affected = cursor.rowcount if hasattr(cursor, 'rowcount') else None
        connection.commit()
        current_app.logger.info("DB insert committed, cursor.rowcount=%s", affected)
        flash("Certificate template uploaded successfully.", "success")
    except Exception as exc:
        connection.rollback()
        current_app.logger.exception("Unable to save certificate template record: %s", exc)
        traceback.print_exc()
        flash(f"Unable to save certificate template record: {str(exc)}", "danger")
    finally:
        close_db_connection(connection)

    return redirect(url_for("admin.certificate_templates"))


@admin_bp.route("/certificate-templates/delete/<int:template_id>", methods=["POST"])
@login_required
@role_required("admin")
def delete_certificate_template(template_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT template_image FROM certificate_templates WHERE id = %s",
            (template_id,),
        )
        template = cursor.fetchone()
        if not template:
            flash("Certificate template not found.", "danger")
            return redirect(url_for("admin.certificate_templates"))

        upload_folder = _certificate_template_upload_folder()
        image_path = os.path.join(upload_folder, template["template_image"])
        if os.path.exists(image_path):
            try:
                os.remove(image_path)
            except Exception:
                pass

        cursor.execute(
            "DELETE FROM certificate_templates WHERE id = %s",
            (template_id,),
        )
        connection.commit()
        flash("Certificate template deleted.", "success")
    except Exception as exc:
        connection.rollback()
        flash(f"Unable to delete certificate template: {str(exc)}", "danger")
    finally:
        close_db_connection(connection)

    return redirect(url_for("admin.certificate_templates"))


@admin_bp.route("/certificate-requests/<int:request_id>/review", methods=["POST"])
@login_required
@role_required("admin")
def review_certificate_request(request_id):
    action = request.form.get("action")
    if action not in {"approve", "reject"}:
        flash("Invalid action for certificate request review.", "danger")
        return redirect(url_for("admin.certificate_requests"))

    status = "approved" if action == "approve" else "rejected"
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT student_id, course_id FROM certificate_requests WHERE id = %s AND status = 'pending'",
            (request_id,),
        )
        certificate_request = cursor.fetchone()

        if not certificate_request:
            flash("Certificate request could not be reviewed or has already been processed.", "warning")
            return redirect(url_for("admin.certificate_requests"))

        if status == "approved":
            issue_date = datetime.utcnow()
            certificate_number = _generate_certificate_number(
                certificate_request["student_id"],
                certificate_request["course_id"],
                issue_date,
            )
            cursor.execute(
                "SELECT certificate_template_id FROM courses WHERE id = %s",
                (certificate_request["course_id"],),
            )
            course_row = cursor.fetchone()
            course_template_id = course_row["certificate_template_id"] if course_row else None
            cursor.execute(
                """
                INSERT INTO certificates (student_id, course_id, template_id, certificate_number, issue_date)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    certificate_request["student_id"],
                    certificate_request["course_id"],
                    course_template_id,
                    certificate_number,
                    issue_date,
                ),
            )

        cursor.execute(
            """
            UPDATE certificate_requests
            SET status = %s, reviewed_at = NOW(), reviewed_by = %s
            WHERE id = %s AND status = 'pending'
            """,
            (status, session["user_id"], request_id),
        )

        connection.commit()
        flash(f"Certificate request {status}.", "success")
    except Exception as exc:
        connection.rollback()
        flash(f"Unable to update certificate request: {str(exc)}", "danger")
    finally:
        close_db_connection(connection)

    return redirect(url_for("admin.certificate_requests"))


@admin_bp.route("/payments", methods=["GET"])
@login_required
@role_required("admin")
def payments():
    status_filter = request.args.get("status", "all").strip().lower()
    if status_filter not in payment_service.PAYMENT_STATUSES:
        status_filter = "all"

    payment_rows = payment_service.fetch_payments(None if status_filter == "all" else status_filter)
    for payment in payment_rows:
        payment["amount_display"] = payment_service.format_money(payment["amount"], payment["currency"])
        payment["price_changed"] = (
            payment["status"] == "pending"
            and (payment["current_price"] != payment["amount"] or payment["current_currency"] != payment["currency"])
        )
    stats = payment_service.get_payment_stats()
    return render_template(
        "admin/payments.html",
        payments=payment_rows,
        counts=stats,
        revenue_display=payment_service.format_money(stats["revenue"]),
        status_filter=status_filter,
    )


@admin_bp.route("/payments/<int:payment_id>/review", methods=["POST"])
@login_required
@role_required("admin")
def review_payment(payment_id):
    action = request.form.get("action")
    status_filter = request.form.get("status_filter", "all")
    if status_filter not in payment_service.PAYMENT_STATUSES:
        status_filter = "all"

    if action == "approve":
        _, message, category = payment_service.approve_payment(payment_id, session["user_id"])
    elif action == "reject":
        _, message, category = payment_service.reject_payment(
            payment_id, session["user_id"], request.form.get("admin_note", "")
        )
    else:
        message, category = "Invalid action for payment review.", "danger"

    flash(message, category)
    return redirect(url_for("admin.payments", status=status_filter))


@admin_bp.route("/payment-settings", methods=["GET", "POST"])
@login_required
@role_required("admin")
def payment_settings():
    if request.method == "POST":
        upi_id = request.form.get("upi_id", "").strip()
        account_name = request.form.get("account_name", "").strip()
        instructions = request.form.get("payment_instructions", "").strip()
        qr_file = request.files.get("qr_code")

        errors = []
        if upi_id and (len(upi_id) > 100 or not re.match(r"^[A-Za-z0-9._-]{2,256}@[A-Za-z][A-Za-z0-9.-]{1,63}$", upi_id)):
            errors.append("Please enter a valid UPI ID (for example: name@bank).")
        if len(account_name) > 150:
            errors.append("Account name must be 150 characters or fewer.")
        if len(instructions) > 2000:
            errors.append("Payment instructions must be 2000 characters or fewer.")

        new_qr_path = None
        if not errors and qr_file and qr_file.filename:
            new_qr_path, qr_error = payment_service.save_qr_code(qr_file)
            if qr_error:
                errors.append(qr_error)

        current = payment_service.get_payment_settings()
        if not errors and not upi_id and not new_qr_path and not (current and current.get("qr_code_path")):
            errors.append("Provide at least a UPI ID or a QR code so students can pay.")

        if errors:
            for error in errors:
                flash(error, "danger")
            if new_qr_path:
                payment_service.delete_static_qr(new_qr_path)
            return redirect(url_for("admin.payment_settings"))

        try:
            old_qr_path = payment_service.save_payment_settings(
                session["user_id"], upi_id, account_name, instructions, new_qr_path
            )
        except Exception:
            current_app.logger.exception("Unable to save payment settings")
            if new_qr_path:
                payment_service.delete_static_qr(new_qr_path)
            flash("Unable to save payment settings. Please try again.", "danger")
            return redirect(url_for("admin.payment_settings"))

        # Old QR is removed only after the new one is saved and committed.
        if old_qr_path:
            payment_service.delete_static_qr(old_qr_path)
        flash("Payment settings saved.", "success")
        return redirect(url_for("admin.payment_settings"))

    return render_template(
        "admin/payment_settings.html",
        settings=payment_service.get_payment_settings(),
        default_instructions=payment_service.DEFAULT_PAYMENT_INSTRUCTIONS,
        max_qr_mb=current_app.config.get("PAYMENT_QR_MAX_BYTES", 2 * 1024 * 1024) // (1024 * 1024),
    )


@admin_bp.route("/grading-system", methods=["GET"])
@login_required
@role_required("admin")
def grading_system():
    """View all grades in the grading system."""
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, grade, min_percentage, max_percentage
            FROM grading_system
            ORDER BY min_percentage DESC
            """
        )
        grades = cursor.fetchall()
    finally:
        close_db_connection(connection)

    passing_percentage = get_passing_percentage()
    return render_template("admin/grading_system.html", grades=grades, passing_percentage=passing_percentage)


@admin_bp.route("/grading-system/passing-percentage", methods=["POST"])
@login_required
@role_required("admin")
def update_passing_percentage():
    try:
        passing_percentage = float(request.form.get("passing_percentage", "").strip())
    except (ValueError, TypeError):
        flash("Please enter a valid passing percentage between 0 and 100.", "danger")
        return redirect(url_for("admin.grading_system"))

    if passing_percentage < 0 or passing_percentage > 100:
        flash("Passing percentage must be between 0 and 100.", "danger")
        return redirect(url_for("admin.grading_system"))

    set_passing_percentage(passing_percentage)
    flash(f"Passing percentage updated to {passing_percentage}%.", "success")
    return redirect(url_for("admin.grading_system"))


@admin_bp.route("/grading-system/add", methods=["POST"])
@login_required
@role_required("admin")
def add_grade():
    """Add a new grade to the grading system."""
    grade_name = request.form.get("grade", "").strip().upper()
    try:
        min_pct = float(request.form.get("min_percentage", 0))
        max_pct = float(request.form.get("max_percentage", 100))
    except (ValueError, TypeError):
        flash("Invalid percentage values.", "danger")
        return redirect(url_for("admin.grading_system"))

    # Validation
    if not grade_name or len(grade_name) > 5:
        flash("Grade name must be 1-5 characters.", "danger")
        return redirect(url_for("admin.grading_system"))

    if min_pct < 0 or max_pct > 100:
        flash("Percentages must be between 0 and 100.", "danger")
        return redirect(url_for("admin.grading_system"))

    if min_pct > max_pct:
        flash("Minimum percentage cannot exceed maximum percentage.", "danger")
        return redirect(url_for("admin.grading_system"))

    # Check for overlapping ranges
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)

        # Check if grade already exists
        cursor.execute(
            "SELECT id FROM grading_system WHERE grade = %s",
            (grade_name,),
        )
        if cursor.fetchone():
            flash(f"Grade '{grade_name}' already exists.", "warning")
            return redirect(url_for("admin.grading_system"))

        # Check for overlapping ranges
        cursor.execute(
            """
            SELECT id, grade, min_percentage, max_percentage
            FROM grading_system
            WHERE NOT (max_percentage < %s OR min_percentage > %s)
            """,
            (min_pct, max_pct),
        )
        overlapping = cursor.fetchall()
        if overlapping:
            overlap_list = ", ".join([f"{g['grade']} ({g['min_percentage']}-{g['max_percentage']})" for g in overlapping])
            flash(f"Range overlaps with: {overlap_list}", "danger")
            return redirect(url_for("admin.grading_system"))

        # Insert new grade
        cursor.execute(
            """
            INSERT INTO grading_system (grade, min_percentage, max_percentage)
            VALUES (%s, %s, %s)
            """,
            (grade_name, min_pct, max_pct),
        )
        connection.commit()
        flash(f"Grade '{grade_name}' added successfully.", "success")
    except Exception as e:
        flash(f"Error adding grade: {str(e)}", "danger")
    finally:
        close_db_connection(connection)

    return redirect(url_for("admin.grading_system"))


@admin_bp.route("/grading-system/edit/<int:grade_id>", methods=["POST"])
@login_required
@role_required("admin")
def edit_grade(grade_id):
    """Edit an existing grade."""
    grade_name = request.form.get("grade", "").strip().upper()
    try:
        min_pct = float(request.form.get("min_percentage", 0))
        max_pct = float(request.form.get("max_percentage", 100))
    except (ValueError, TypeError):
        flash("Invalid percentage values.", "danger")
        return redirect(url_for("admin.grading_system"))

    # Validation
    if not grade_name or len(grade_name) > 5:
        flash("Grade name must be 1-5 characters.", "danger")
        return redirect(url_for("admin.grading_system"))

    if min_pct < 0 or max_pct > 100:
        flash("Percentages must be between 0 and 100.", "danger")
        return redirect(url_for("admin.grading_system"))

    if min_pct > max_pct:
        flash("Minimum percentage cannot exceed maximum percentage.", "danger")
        return redirect(url_for("admin.grading_system"))

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)

        # Get current grade
        cursor.execute(
            "SELECT grade FROM grading_system WHERE id = %s",
            (grade_id,),
        )
        current = cursor.fetchone()
        if not current:
            flash("Grade not found.", "danger")
            return redirect(url_for("admin.grading_system"))

        # Check if new grade name already exists (for a different grade)
        if grade_name != current["grade"]:
            cursor.execute(
                "SELECT id FROM grading_system WHERE grade = %s",
                (grade_name,),
            )
            if cursor.fetchone():
                flash(f"Grade '{grade_name}' already exists.", "warning")
                return redirect(url_for("admin.grading_system"))

        # Check for overlapping ranges (excluding current grade)
        cursor.execute(
            """
            SELECT id, grade, min_percentage, max_percentage
            FROM grading_system
            WHERE id != %s AND NOT (max_percentage < %s OR min_percentage > %s)
            """,
            (grade_id, min_pct, max_pct),
        )
        overlapping = cursor.fetchall()
        if overlapping:
            overlap_list = ", ".join([f"{g['grade']} ({g['min_percentage']}-{g['max_percentage']})" for g in overlapping])
            flash(f"Range overlaps with: {overlap_list}", "danger")
            return redirect(url_for("admin.grading_system"))

        # Update grade
        cursor.execute(
            """
            UPDATE grading_system
            SET grade = %s, min_percentage = %s, max_percentage = %s
            WHERE id = %s
            """,
            (grade_name, min_pct, max_pct, grade_id),
        )
        connection.commit()
        flash(f"Grade updated successfully.", "success")
    except Exception as e:
        flash(f"Error updating grade: {str(e)}", "danger")
    finally:
        close_db_connection(connection)

    return redirect(url_for("admin.grading_system"))


@admin_bp.route("/grading-system/delete/<int:grade_id>", methods=["POST"])
@login_required
@role_required("admin")
def delete_grade(grade_id):
    """Delete a grade from the grading system."""
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)

        # Get grade info before deletion
        cursor.execute(
            "SELECT grade FROM grading_system WHERE id = %s",
            (grade_id,),
        )
        grade = cursor.fetchone()
        if not grade:
            flash("Grade not found.", "danger")
            return redirect(url_for("admin.grading_system"))

        # Delete the grade
        cursor.execute(
            "DELETE FROM grading_system WHERE id = %s",
            (grade_id,),
        )
        connection.commit()
        flash(f"Grade '{grade['grade']}' deleted successfully.", "success")
    except Exception as e:
        flash(f"Error deleting grade: {str(e)}", "danger")
    finally:
        close_db_connection(connection)

    return redirect(url_for("admin.grading_system"))
