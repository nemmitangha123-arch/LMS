from datetime import date, timedelta

from flask import Blueprint, redirect, render_template, request, session, url_for
from mysql.connector import Error

from database import close_db_connection, get_db_connection
from routes.auth import login_required, role_required
from services.payments import format_money


dashboard_bp = Blueprint("dashboard", __name__, url_prefix="/dashboard")


@dashboard_bp.route("/overview", methods=["GET"])
@login_required
def overview():
    role = session.get("role")
    if role == "admin":
        return redirect(url_for("dashboard.admin_dashboard"))
    if role == "teacher":
        return redirect(url_for("dashboard.teacher_dashboard"))
    if role == "student":
        return redirect(url_for("dashboard.student_dashboard"))
    return redirect(url_for("auth.login"))


@dashboard_bp.route("/admin", methods=["GET"])
@login_required
@role_required("admin")
def admin_dashboard():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT COUNT(*) AS total_courses FROM courses")
        total_courses = cursor.fetchone() or {}
        cursor.execute("SELECT COUNT(*) AS total_teachers FROM users WHERE role = 'teacher'")
        total_teachers = cursor.fetchone() or {}
        cursor.execute("SELECT COUNT(*) AS total_students FROM users WHERE role = 'student'")
        total_students = cursor.fetchone() or {}
        cursor.execute("SELECT COUNT(*) AS total_enrollments FROM enrollments")
        total_enrollments = cursor.fetchone() or {}

        cursor.execute("SELECT COUNT(*) AS total_certificates FROM certificates")
        total_certificates = cursor.fetchone() or {}

        cursor.execute(
            "SELECT COUNT(*) AS pending_certificate_requests FROM certificate_requests WHERE status = 'pending'"
        )
        pending_certificate_requests = cursor.fetchone() or {}

        # Only approved payments count as revenue.
        cursor.execute(
            """
            SELECT
                COALESCE(SUM(status = 'pending'), 0) AS pending_payments,
                COALESCE(SUM(status = 'approved'), 0) AS approved_payments,
                COALESCE(SUM(status = 'rejected'), 0) AS rejected_payments,
                COALESCE(SUM(CASE WHEN status = 'approved' THEN amount ELSE 0 END), 0) AS approved_revenue
            FROM payments
            """
        )
        payment_stats = cursor.fetchone() or {}

        start_date = date.today() - timedelta(days=6)
        cursor.execute(
            """
            SELECT DATE(enrolled_at) AS day, COUNT(*) AS total
            FROM enrollments
            WHERE enrolled_at >= %s
            GROUP BY DATE(enrolled_at)
            ORDER BY DATE(enrolled_at)
            """,
            (start_date,),
        )
        enrollment_rows = cursor.fetchall()

        cursor.execute(
            """
            SELECT DATE(issue_date) AS day, COUNT(*) AS total
            FROM certificates
            WHERE issue_date >= %s
            GROUP BY DATE(issue_date)
            ORDER BY DATE(issue_date)
            """,
            (start_date,),
        )
        certificate_rows = cursor.fetchall()

        cursor.execute(
            """
            SELECT DATE(created_at) AS day, COUNT(*) AS total
            FROM users
            WHERE created_at >= %s
            GROUP BY DATE(created_at)
            ORDER BY DATE(created_at)
            """,
            (start_date,),
        )
        registration_rows = cursor.fetchall()

        dates = [(start_date + timedelta(days=i)).strftime("%Y-%m-%d") for i in range(7)]

        def build_trend(rows):
            row_map = {
                row["day"].strftime("%Y-%m-%d") if hasattr(row["day"], "strftime") else str(row["day"]): row["total"]
                for row in rows
            }
            return [row_map.get(day, 0) for day in dates]

        enrollment_trend = build_trend(enrollment_rows)
        certificate_trend = build_trend(certificate_rows)
        registration_trend = build_trend(registration_rows)

        cursor.execute(
            """
            SELECT c.id, c.title, c.status, c.created_at, u.full_name AS instructor_name
            FROM courses c
            LEFT JOIN users u ON u.id = c.instructor_id
            ORDER BY c.created_at DESC
            LIMIT 5
            """
        )
        recent_courses = cursor.fetchall()

        return render_template(
            "dashboard/admin.html",
            full_name=session["full_name"],
            stats={
                "total_courses": total_courses.get("total_courses", 0),
                "total_teachers": total_teachers.get("total_teachers", 0),
                "total_students": total_students.get("total_students", 0),
                "total_enrollments": total_enrollments.get("total_enrollments", 0),
                "total_certificates": total_certificates.get("total_certificates", 0),
                "pending_certificate_requests": pending_certificate_requests.get("pending_certificate_requests", 0),
                "pending_payments": int(payment_stats.get("pending_payments") or 0),
                "approved_payments": int(payment_stats.get("approved_payments") or 0),
                "rejected_payments": int(payment_stats.get("rejected_payments") or 0),
                "approved_revenue": format_money(payment_stats.get("approved_revenue") or 0),
            },
            recent_courses=recent_courses,
            trend_labels=dates,
            enrollment_trend=enrollment_trend,
            certificate_trend=certificate_trend,
            registration_trend=registration_trend,
        )
    finally:
        close_db_connection(connection)


@dashboard_bp.route("/teacher", methods=["GET"])
@login_required
@role_required("teacher")
def teacher_dashboard():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT
                (SELECT COUNT(*) FROM courses WHERE instructor_id = %s) AS courses_managed,
                (SELECT COUNT(DISTINCT e.student_id) FROM enrollments e
                    JOIN courses c ON c.id = e.course_id
                    WHERE c.instructor_id = %s AND e.status = 'active') AS students_enrolled,
                (SELECT COUNT(*) FROM attendance a
                    JOIN courses c ON c.id = a.course_id
                    WHERE c.instructor_id = %s) AS attendance_records,
                (SELECT ROUND(
                    IFNULL(SUM(a.status = 'present') / NULLIF(COUNT(*), 0), 0) * 100,
                    2
                 )
                 FROM attendance a
                 JOIN courses c ON c.id = a.course_id
                 WHERE c.instructor_id = %s) AS average_attendance_percentage,
                (SELECT COUNT(*) FROM notes n
                    JOIN courses c ON c.id = n.course_id
                    WHERE c.instructor_id = %s) AS notes_uploaded,
                (SELECT COUNT(*) FROM videos v
                    JOIN courses c ON c.id = v.course_id
                    WHERE c.instructor_id = %s AND v.is_active = 1) AS videos_uploaded,
                (SELECT COUNT(*) FROM assignments WHERE teacher_id = %s) AS assignments_created,
                (SELECT COUNT(*) FROM submissions s
                    JOIN assignments a ON a.id = s.assignment_id
                    WHERE a.teacher_id = %s AND s.status = 'submitted') AS pending_submissions
            """,
            (
                session["user_id"],
                session["user_id"],
                session["user_id"],
                session["user_id"],
                session["user_id"],
                session["user_id"],
                session["user_id"],
                session["user_id"],
            ),
        )
        stats = cursor.fetchone() or {}

        cursor.execute(
            """
            SELECT c.id, c.title, c.category, c.status, c.created_at,
                   COUNT(DISTINCT e.student_id) AS enrolled_students
            FROM courses c
            LEFT JOIN enrollments e ON e.course_id = c.id AND e.status = 'active'
            WHERE c.instructor_id = %s
            GROUP BY c.id
            ORDER BY c.created_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        recent_courses = cursor.fetchall()

        cursor.execute(
            """
            SELECT s.id, s.assignment_id, s.student_id, s.submitted_at, s.status,
                   a.title AS assignment_title, c.title AS course_title, u.full_name AS student_name
            FROM submissions s
            JOIN assignments a ON a.id = s.assignment_id
            JOIN courses c ON c.id = a.course_id
            JOIN users u ON u.id = s.student_id
            WHERE a.teacher_id = %s
            ORDER BY s.submitted_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        recent_submissions = cursor.fetchall()

        cursor.execute(
            """
            SELECT u.full_name AS student_name, u.email, c.title AS course_title, e.enrolled_at
            FROM enrollments e
            JOIN courses c ON c.id = e.course_id
            JOIN users u ON u.id = e.student_id
            WHERE c.instructor_id = %s AND e.status = 'active'
            ORDER BY e.enrolled_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        recent_enrollments = cursor.fetchall()

        cursor.execute(
            """
            SELECT n.id, n.title, c.title AS course_title, n.uploaded_at
            FROM notes n
            JOIN courses c ON c.id = n.course_id
            WHERE c.instructor_id = %s
            ORDER BY n.uploaded_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        recent_notes = cursor.fetchall()

        cursor.execute(
            """
            SELECT v.id, v.title, c.title AS course_title, v.created_at
            FROM videos v
            JOIN courses c ON c.id = v.course_id
            WHERE c.instructor_id = %s AND v.is_active = 1
            ORDER BY v.created_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        recent_videos = cursor.fetchall()

        cursor.execute(
            """
            SELECT cs.id, cs.title, cs.class_date, cs.start_time, cs.end_time,
                   cs.location, cs.meeting_link, c.title AS course_title
            FROM class_schedules cs
            JOIN batches b ON b.id = cs.batch_id
            JOIN courses c ON c.id = b.course_id
            WHERE c.instructor_id = %s AND cs.class_date >= CURDATE()
            ORDER BY cs.class_date ASC, cs.start_time ASC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        upcoming_schedule = cursor.fetchall()

        return render_template(
            "dashboard/teacher.html",
            full_name=session["full_name"],
            role=session["role"],
            stats=stats,
            recent_courses=recent_courses,
            recent_submissions=recent_submissions,
            recent_enrollments=recent_enrollments,
            recent_notes=recent_notes,
            recent_videos=recent_videos,
            upcoming_schedule=upcoming_schedule,
        )
    finally:
        close_db_connection(connection)


@dashboard_bp.route("/student", methods=["GET"])
@login_required
@role_required("student")
def student_dashboard():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT COUNT(*) AS courses_enrolled
            FROM enrollments
            WHERE student_id = %s AND status = 'active'
            """,
            (session["user_id"],),
        )
        stats = cursor.fetchone() or {}

        cursor.execute(
            """
            SELECT COUNT(*) AS notes_uploaded
            FROM notes n
            JOIN enrollments e ON e.course_id = n.course_id
            WHERE e.student_id = %s AND e.status = 'active'
            """,
            (session["user_id"],),
        )
        notes_count = cursor.fetchone() or {"notes_uploaded": 0}
        stats["notes_uploaded"] = notes_count.get("notes_uploaded", 0)

        cursor.execute(
            """
            SELECT COUNT(*) AS videos_available
            FROM videos v
            JOIN enrollments e ON e.course_id = v.course_id
            WHERE e.student_id = %s AND e.status = 'active' AND v.is_active = 1
            """,
            (session["user_id"],),
        )
        video_count = cursor.fetchone() or {"videos_available": 0}
        stats["videos_available"] = video_count.get("videos_available", 0)

        cursor.execute(
            """
            SELECT COUNT(*) AS assignments_due
            FROM assignments a
            JOIN enrollments e ON e.course_id = a.course_id
            WHERE e.student_id = %s AND e.status = 'active' AND a.due_date >= NOW()
            """,
            (session["user_id"],),
        )
        assignments_count = cursor.fetchone() or {"assignments_due": 0}
        stats["assignments_due"] = assignments_count.get("assignments_due", 0)

        cursor.execute(
            """
            SELECT COUNT(*) AS total_classes,
                   SUM(a.status = 'present') AS present_count,
                   ROUND(IFNULL(SUM(a.status = 'present') / NULLIF(COUNT(*), 0), 0) * 100, 2) AS attendance_percentage
            FROM attendance a
            WHERE a.student_id = %s
            """,
            (session["user_id"],),
        )
        attendance_stats = cursor.fetchone() or {
            "total_classes": 0,
            "present_count": 0,
            "attendance_percentage": 0,
        }
        stats["attendance_percentage"] = attendance_stats.get("attendance_percentage", 0)
        stats["attendance_total_classes"] = attendance_stats.get("total_classes", 0)
        stats["attendance_present"] = attendance_stats.get("present_count", 0)

        cursor.execute(
            """
            SELECT c.id, c.title, c.category, e.enrolled_at, e.status
            FROM enrollments e
            JOIN courses c ON c.id = e.course_id
            WHERE e.student_id = %s AND e.status = 'active'
            ORDER BY e.enrolled_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        enrolled_courses = cursor.fetchall()

        cursor.execute(
            """
            SELECT cs.id, cs.title, cs.class_date, cs.start_time, cs.end_time,
                   cs.location, cs.meeting_link, c.title AS course_title
            FROM class_schedules cs
            JOIN batches b ON b.id = cs.batch_id
            JOIN courses c ON c.id = b.course_id
            JOIN enrollments e ON e.course_id = c.id
            WHERE e.student_id = %s AND e.status = 'active' AND cs.class_date >= CURDATE()
            ORDER BY cs.class_date ASC, cs.start_time ASC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        upcoming_classes = cursor.fetchall()
        stats["upcoming_classes"] = len(upcoming_classes)

        cursor.execute(
            """
            SELECT n.id, n.title, c.title AS course_title, n.uploaded_at
            FROM notes n
            JOIN courses c ON c.id = n.course_id
            JOIN enrollments e ON e.course_id = n.course_id
            WHERE e.student_id = %s AND e.status = 'active'
            ORDER BY n.uploaded_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        recent_notes = cursor.fetchall()

        cursor.execute(
            """
            SELECT v.id, v.title, c.title AS course_title, v.created_at
            FROM videos v
            JOIN courses c ON c.id = v.course_id
            JOIN enrollments e ON e.course_id = v.course_id
            WHERE e.student_id = %s AND e.status = 'active' AND v.is_active = 1
            ORDER BY v.created_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        recent_videos = cursor.fetchall()

        cursor.execute(
            """
            SELECT a.id, a.title, a.due_date, a.course_id, c.title AS course_title,
                   s.status AS submission_status, s.marks_obtained, a.max_marks
            FROM assignments a
            JOIN courses c ON c.id = a.course_id
            JOIN enrollments e ON e.course_id = a.course_id
            LEFT JOIN submissions s ON s.assignment_id = a.id AND s.student_id = e.student_id
            WHERE e.student_id = %s AND e.status = 'active'
            ORDER BY a.due_date ASC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        upcoming_assignments = cursor.fetchall()

        cursor.execute(
            """
            SELECT s.id, a.title AS assignment_title, c.title AS course_title,
                   s.status, s.marks_obtained, a.max_marks, s.submitted_at
            FROM submissions s
            JOIN assignments a ON a.id = s.assignment_id
            JOIN courses c ON c.id = a.course_id
            WHERE s.student_id = %s
            ORDER BY s.submitted_at DESC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        recent_results = cursor.fetchall()

        cursor.execute(
            """
            SELECT COUNT(*) AS total_assignments,
                   SUM(s.status = 'submitted') AS submitted_assignments
            FROM assignments a
            JOIN enrollments e ON e.course_id = a.course_id
            LEFT JOIN submissions s ON s.assignment_id = a.id AND s.student_id = e.student_id
            WHERE e.student_id = %s AND e.status = 'active'
            """,
            (session["user_id"],),
        )
        assignment_progress = cursor.fetchone() or {"total_assignments": 0, "submitted_assignments": 0}
        total_assignments = assignment_progress.get("total_assignments", 0)
        submitted_assignments = assignment_progress.get("submitted_assignments", 0)
        submitted_assignments = submitted_assignments or 0
        total_assignments = total_assignments or 0

        progress_percentage = (
            round((submitted_assignments / total_assignments) * 100, 2)
            if total_assignments > 0
            else 0
        )


        notifications = []
        if stats.get("assignments_due", 0) > 0:
            notifications.append({"type": "assignment", "message": f"You have {stats['assignments_due']} assignment(s) due soon."})
        if stats.get("attendance_percentage", 0) < 75:
            notifications.append({"type": "attendance", "message": "Your attendance is below 75%. Attend upcoming classes to improve it."})
        for cls in upcoming_classes:
            if len(notifications) >= 5:
                break
            notifications.append({"type": "class", "message": f"Upcoming class: {cls['title']} on {cls['class_date']}"})

        suggestions = []
        for assignment in upcoming_assignments:
            if assignment.get("submission_status") != "submitted":
                due_date = assignment.get("due_date")
                formatted_date = due_date.strftime("%b %d") if due_date else "soon"
                suggestions.append(
                    f"Study for {assignment['title']} due {formatted_date}."
                )
                if len(suggestions) >= 3:
                    break

        for cls in upcoming_classes:
            if len(suggestions) >= 5:
                break
            suggestions.append(
                f"Prepare for {cls['title']} on {cls['class_date']} before class."
            )

        if not suggestions:
            suggestions.extend([
                "Review recent notes to reinforce your learning.",
                "Watch the latest video lectures for your enrolled courses.",
            ])

        cursor.execute(
            """
            SELECT id, task_title, status, due_date
            FROM study_planner_tasks
            WHERE user_id = %s
            ORDER BY FIELD(status, 'pending', 'in_progress', 'completed'),
                     due_date IS NULL, due_date ASC, created_at DESC
            LIMIT 3
            """,
            (session["user_id"],),
        )
        planner_tasks = cursor.fetchall()

        cursor.execute(
            """
            SELECT COUNT(*) AS total_tasks,
                   SUM(status = 'completed') AS completed_tasks
            FROM study_planner_tasks
            WHERE user_id = %s
            """,
            (session["user_id"],),
        )
        planner_counts = cursor.fetchone() or {"total_tasks": 0, "completed_tasks": 0}
        total_tasks = planner_counts.get("total_tasks", 0)
        completed_tasks = planner_counts.get("completed_tasks", 0)
        planner_completion_percentage = (
            round((completed_tasks / total_tasks) * 100, 2) if total_tasks else 0
        )

        return render_template(
            "dashboard/student.html",
            full_name=session["full_name"],
            role=session["role"],
            stats=stats,
            enrolled_courses=enrolled_courses,
            upcoming_classes=upcoming_classes,
            recent_notes=recent_notes,
            recent_videos=recent_videos,
            upcoming_assignments=upcoming_assignments,
            recent_results=recent_results,
            progress_percentage=progress_percentage,
            submitted_assignments=submitted_assignments,
            notifications=notifications,
            suggestions=suggestions,
            planner_tasks=planner_tasks,
            planner_total_tasks=total_tasks,
            planner_completed_tasks=completed_tasks,
            planner_completion_percentage=planner_completion_percentage,
        )
    finally:
        close_db_connection(connection)


def _get_study_planner_suggestions(assignments, classes):
    suggestions = []
    for assignment in assignments:
        if assignment.get("submission_status") != "submitted":
            due_date = assignment.get("due_date")
            formatted_date = due_date.strftime("%b %d") if due_date else "soon"
            suggestions.append({
                "text": f"Study for {assignment['title']} due {formatted_date}.",
                "type": "assignment",
            })
            if len(suggestions) >= 3:
                break

    for cls in classes:
        if len(suggestions) >= 5:
            break
        suggestions.append({
            "text": f"Prepare for {cls['title']} on {cls['class_date']}.",
            "type": "class",
        })

    if not suggestions:
        suggestions.extend([
            {"text": "Review recent notes to reinforce your learning.", "type": "general"},
            {"text": "Watch the latest video lectures for your enrolled courses.", "type": "general"},
        ])

    return suggestions


@dashboard_bp.route("/study-planner", methods=["GET"])
@login_required
@role_required("student")
def study_planner():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, task_title, status, due_date, created_at
            FROM study_planner_tasks
            WHERE user_id = %s
            ORDER BY FIELD(status, 'pending', 'in_progress', 'completed'),
                     due_date IS NULL, due_date ASC, created_at DESC
            """,
            (session["user_id"],),
        )
        study_tasks = cursor.fetchall()

        cursor.execute(
            """
            SELECT COUNT(*) AS total_tasks,
                   SUM(status = 'completed') AS completed_tasks
            FROM study_planner_tasks
            WHERE user_id = %s
            """,
            (session["user_id"],),
        )
        summary = cursor.fetchone() or {"total_tasks": 0, "completed_tasks": 0}
        total_tasks = summary.get("total_tasks", 0)
        completed_tasks = summary.get("completed_tasks", 0)
        completion_percentage = (
            round((completed_tasks / total_tasks) * 100, 2) if total_tasks else 0
        )

        cursor.execute(
            """
            SELECT a.title, a.due_date, c.title AS course_title, s.status AS submission_status
            FROM assignments a
            JOIN courses c ON c.id = a.course_id
            JOIN enrollments e ON e.course_id = a.course_id
            LEFT JOIN submissions s ON s.assignment_id = a.id AND s.student_id = e.student_id
            WHERE e.student_id = %s AND e.status = 'active' AND a.due_date >= CURDATE()
            ORDER BY a.due_date ASC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        assignment_suggestions = cursor.fetchall()

        cursor.execute(
            """
            SELECT cs.title, cs.class_date, c.title AS course_title
            FROM class_schedules cs
            JOIN batches b ON b.id = cs.batch_id
            JOIN courses c ON c.id = b.course_id
            JOIN enrollments e ON e.course_id = c.id
            WHERE e.student_id = %s AND e.status = 'active' AND cs.class_date >= CURDATE()
            ORDER BY cs.class_date ASC, cs.start_time ASC
            LIMIT 5
            """,
            (session["user_id"],),
        )
        class_suggestions = cursor.fetchall()

        suggestions = _get_study_planner_suggestions(assignment_suggestions, class_suggestions)

        return render_template(
            "dashboard/study_planner.html",
            full_name=session["full_name"],
            study_tasks=study_tasks,
            total_tasks=total_tasks,
            completed_tasks=completed_tasks,
            completion_percentage=completion_percentage,
            suggestions=suggestions,
            error=request.args.get("error"),
            success=request.args.get("success"),
        )
    finally:
        close_db_connection(connection)


@dashboard_bp.route("/study-planner/add", methods=["POST"])
@login_required
@role_required("student")
def study_planner_add():
    task_title = request.form.get("task_title", "").strip()
    due_date = request.form.get("due_date") or None

    if not task_title:
        return redirect(url_for("dashboard.study_planner", error="Task title is required."))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO study_planner_tasks (user_id, task_title, due_date)
            VALUES (%s, %s, %s)
            """,
            (session["user_id"], task_title, due_date),
        )
        connection.commit()
        return redirect(url_for("dashboard.study_planner", success="Task created successfully."))
    except Error:
        return redirect(url_for("dashboard.study_planner", error="Could not save the task."))
    finally:
        close_db_connection(connection)


@dashboard_bp.route("/study-planner/<int:task_id>/update", methods=["POST"])
@login_required
@role_required("student")
def study_planner_update(task_id):
    task_title = request.form.get("task_title", "").strip()
    due_date = request.form.get("due_date") or None
    status = request.form.get("status", "pending")
    if status not in {"pending", "in_progress", "completed"}:
        status = "pending"

    if not task_title:
        return redirect(url_for("dashboard.study_planner", error="Task title is required."))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            UPDATE study_planner_tasks
            SET task_title = %s, due_date = %s, status = %s
            WHERE id = %s AND user_id = %s
            """,
            (task_title, due_date, status, task_id, session["user_id"]),
        )
        connection.commit()
        if cursor.rowcount == 0:
            return redirect(url_for("dashboard.study_planner", error="Task not found."))
        return redirect(url_for("dashboard.study_planner", success="Task updated successfully."))
    except Error:
        return redirect(url_for("dashboard.study_planner", error="Could not update the task."))
    finally:
        close_db_connection(connection)


@dashboard_bp.route("/study-planner/<int:task_id>/delete", methods=["POST"])
@login_required
@role_required("student")
def study_planner_delete(task_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "DELETE FROM study_planner_tasks WHERE id = %s AND user_id = %s",
            (task_id, session["user_id"]),
        )
        connection.commit()
        if cursor.rowcount == 0:
            return redirect(url_for("dashboard.study_planner", error="Task not found."))
        return redirect(url_for("dashboard.study_planner", success="Task deleted successfully."))
    except Error:
        return redirect(url_for("dashboard.study_planner", error="Could not delete the task."))
    finally:
        close_db_connection(connection)


@dashboard_bp.route("/study-planner/<int:task_id>/toggle", methods=["POST"])
@login_required
@role_required("student")
def study_planner_toggle(task_id):
    action = request.form.get("action", "complete")
    new_status = "completed" if action == "complete" else "pending"

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "UPDATE study_planner_tasks SET status = %s WHERE id = %s AND user_id = %s",
            (new_status, task_id, session["user_id"]),
        )
        connection.commit()
        if cursor.rowcount == 0:
            return redirect(url_for("dashboard.study_planner", error="Task not found."))
        return redirect(url_for("dashboard.study_planner", success="Task status updated."))
    except Error:
        return redirect(url_for("dashboard.study_planner", error="Could not update task status."))
    finally:
        close_db_connection(connection)
