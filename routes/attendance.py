import datetime

from flask import Blueprint, redirect, render_template, request, session, url_for
from mysql.connector import Error

from database import close_db_connection, get_db_connection
from routes.auth import login_required, role_required

attendance_bp = Blueprint("attendance", __name__, url_prefix="/attendance")


def _fetch_teacher_courses(teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.title, c.category, c.status, c.created_at,
                   COUNT(DISTINCT e.student_id) AS enrolled_students
            FROM courses c
            LEFT JOIN enrollments e ON e.course_id = c.id AND e.status = 'active'
            WHERE c.instructor_id = %s
            GROUP BY c.id
            ORDER BY c.created_at DESC
            """,
            (teacher_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_course(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.title, c.category, c.status, c.created_at, c.instructor_id,
                   u.full_name AS instructor_name
            FROM courses c
            LEFT JOIN users u ON u.id = c.instructor_id
            WHERE c.id = %s
            """,
            (course_id,),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_course_students(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT u.id AS student_id, u.full_name, u.email
            FROM enrollments e
            JOIN users u ON u.id = e.student_id
            WHERE e.course_id = %s AND e.status = 'active'
            ORDER BY u.full_name
            """,
            (course_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_attendance_for_date(course_id, class_date):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT student_id, status
            FROM attendance
            WHERE course_id = %s AND class_date = %s
            """,
            (course_id, class_date),
        )
        return {row["student_id"]: row["status"] for row in cursor.fetchall()}
    finally:
        close_db_connection(connection)


def _fetch_course_records(course_id, limit=20):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT a.class_date, u.full_name AS student_name, a.status, a.marked_at
            FROM attendance a
            JOIN users u ON u.id = a.student_id
            WHERE a.course_id = %s
            ORDER BY a.class_date DESC, u.full_name ASC
            LIMIT %s
            """,
            (course_id, limit),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _parse_class_date(date_str):
    try:
        return datetime.datetime.strptime(date_str, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return datetime.date.today()


def _compute_class_day_summary(students, existing_attendance):
    total = len(students)
    present = sum(
        1 for s in students if existing_attendance.get(s["student_id"]) == "present"
    )
    absent = total - present
    rate = round((present / total) * 100, 2) if total else 0
    return {
        "total_students": total,
        "present_today": present,
        "absent_today": absent,
        "attendance_rate": rate,
    }


def _fetch_teacher_attendance_reports(teacher_id, course_id=None):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        params = [teacher_id]
        course_filter = ""
        if course_id:
            course_filter = "AND a.course_id = %s"
            params.append(course_id)
        cursor.execute(
            f"""
            SELECT u.id AS student_id, u.full_name AS student_name,
                   SUM(a.status = 'present') AS present_count,
                   SUM(a.status = 'absent') AS absent_count,
                   COUNT(*) AS total_records,
                   ROUND(
                       IFNULL(SUM(a.status = 'present') / NULLIF(COUNT(*), 0), 0) * 100,
                       2
                   ) AS attendance_percentage
            FROM attendance a
            JOIN users u ON u.id = a.student_id
            JOIN courses c ON c.id = a.course_id
            WHERE c.instructor_id = %s {course_filter}
            GROUP BY u.id, u.full_name
            ORDER BY u.full_name
            """,
            tuple(params),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


@attendance_bp.route("/teacher", methods=["GET"])
@login_required
@role_required("teacher")
def teacher_dashboard():
    teacher_id = session["user_id"]
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM courses WHERE instructor_id = %s) AS courses_managed,
                (SELECT COUNT(DISTINCT e.student_id)
                 FROM enrollments e
                 JOIN courses c ON c.id = e.course_id
                 WHERE c.instructor_id = %s AND e.status = 'active') AS students_enrolled,
                (SELECT COUNT(*)
                 FROM attendance a
                 JOIN courses c ON c.id = a.course_id
                 WHERE c.instructor_id = %s) AS attendance_records,
                (SELECT COUNT(DISTINCT a.course_id, a.class_date)
                 FROM attendance a
                 JOIN courses c ON c.id = a.course_id
                 WHERE c.instructor_id = %s) AS class_sessions,
                (SELECT ROUND(
                    IFNULL(SUM(a.status = 'present') / NULLIF(COUNT(*), 0), 0) * 100,
                    2
                 )
                 FROM attendance a
                 JOIN courses c ON c.id = a.course_id
                 WHERE c.instructor_id = %s) AS average_attendance_percentage
            """,
            (teacher_id, teacher_id, teacher_id, teacher_id, teacher_id),
        )
        stats = cursor.fetchone() or {}

        courses = _fetch_teacher_courses(teacher_id)

        return render_template(
            "attendance/teacher_attendance.html",
            full_name=session["full_name"],
            stats=stats,
            courses=courses,
        )
    finally:
        close_db_connection(connection)


@attendance_bp.route("/teacher/<int:course_id>", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def teacher_mark_attendance(course_id):
    course = _fetch_course(course_id)
    if not course or course["instructor_id"] != session["user_id"]:
        return redirect(url_for("attendance.teacher_dashboard"))

    selected_date = request.args.get("date") or request.form.get("class_date") or datetime.date.today().isoformat()
    class_date = _parse_class_date(selected_date)
    students = _fetch_course_students(course_id)
    existing_attendance = _fetch_attendance_for_date(course_id, class_date)
    message = None

    if request.method == "POST":
        try:
            connection = get_db_connection()
            cursor = connection.cursor()
            for student in students:
                student_id = student["student_id"]
                status = request.form.get(f"attendance_{student_id}", "absent")
                cursor.execute(
                    """
                    INSERT INTO attendance (course_id, student_id, class_date, status, marked_by)
                    VALUES (%s, %s, %s, %s, %s)
                    ON DUPLICATE KEY UPDATE
                        status = VALUES(status),
                        marked_by = VALUES(marked_by),
                        marked_at = NOW()
                    """,
                    (course_id, student_id, class_date, status, session["user_id"]),
                )
            connection.commit()
            message = "Attendance has been recorded successfully."
            existing_attendance = _fetch_attendance_for_date(course_id, class_date)
        except Error:
            connection.rollback()
            message = "An error occurred while saving attendance. Please try again."
        finally:
            close_db_connection(connection)

    recent_records = _fetch_course_records(course_id)
    course_summary = _compute_class_day_summary(students, existing_attendance)
    return render_template(
        "attendance/teacher_attendance_mark.html",
        full_name=session["full_name"],
        course=course,
        students=students,
        selected_date=class_date,
        existing_attendance=existing_attendance,
        recent_records=recent_records,
        course_summary=course_summary,
        message=message,
    )


@attendance_bp.route("/teacher/reports", methods=["GET"])
@login_required
@role_required("teacher")
def teacher_attendance_reports():
    teacher_id = session["user_id"]
    course_id = request.args.get("course_id", type=int)
    courses = _fetch_teacher_courses(teacher_id)
    if course_id and not any(c["id"] == course_id for c in courses):
        course_id = None
    report_rows = _fetch_teacher_attendance_reports(teacher_id, course_id)
    selected_course = next((c for c in courses if c["id"] == course_id), None) if course_id else None
    return render_template(
        "attendance/teacher_attendance_reports.html",
        full_name=session["full_name"],
        courses=courses,
        report_rows=report_rows,
        selected_course_id=course_id,
        selected_course=selected_course,
    )


@attendance_bp.route("/student", methods=["GET"])
@login_required
@role_required("student")
def student_attendance():
    student_id = session["user_id"]
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT
                COUNT(*) AS total_classes,
                SUM(status = 'present') AS present_count,
                SUM(status = 'absent') AS absent_count,
                SUM(status = 'late') AS late_count,
                ROUND(
                    IFNULL(SUM(status = 'present') / NULLIF(COUNT(*), 0), 0) * 100,
                    2
                ) AS attendance_percentage
            FROM attendance
            WHERE student_id = %s
            """,
            (student_id,),
        )
        stats = cursor.fetchone() or {}

        cursor.execute(
            """
            SELECT c.id AS course_id, c.title AS course_title,
                   COUNT(*) AS total_classes,
                   SUM(a.status = 'present') AS present_count,
                   ROUND(
                       IFNULL(SUM(a.status = 'present') / NULLIF(COUNT(*), 0), 0) * 100,
                       2
                   ) AS attendance_percentage
            FROM attendance a
            JOIN courses c ON c.id = a.course_id
            WHERE a.student_id = %s
            GROUP BY c.id
            ORDER BY attendance_percentage DESC
            """,
            (student_id,),
        )
        course_summary = cursor.fetchall()

        cursor.execute(
            """
            SELECT a.class_date, c.title AS course_title, a.status, a.marked_at
            FROM attendance a
            JOIN courses c ON c.id = a.course_id
            WHERE a.student_id = %s
            ORDER BY a.class_date DESC, c.title ASC
            """,
            (student_id,),
        )
        attendance_history = cursor.fetchall()

        return render_template(
            "attendance/student_attendance.html",
            full_name=session["full_name"],
            stats=stats,
            course_summary=course_summary,
            attendance_history=attendance_history,
        )
    finally:
        close_db_connection(connection)
