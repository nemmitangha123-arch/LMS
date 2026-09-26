from io import BytesIO

from flask import Blueprint, redirect, render_template, request, send_file, session, url_for
from mysql.connector import Error
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from database import close_db_connection, get_db_connection
from routes.auth import login_required, role_required
from services.grading import get_grade_by_percentage
from services.settings import get_passing_percentage

results_bp = Blueprint("results", __name__, url_prefix="/results")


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
            SELECT c.id, c.title, c.category, c.status, c.instructor_id
            FROM courses c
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


def _fetch_teacher_results_by_course(teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id AS course_id, c.title AS course_title,
                   r.id, r.exam_title, r.total_marks, r.obtained_marks, r.grade,
                   r.published_at, u.full_name AS student_name
            FROM results r
            JOIN courses c ON c.id = r.course_id
            JOIN users u ON u.id = r.student_id
            WHERE c.instructor_id = %s
            ORDER BY c.title, r.exam_title, u.full_name
            """,
            (teacher_id,),
        )
        rows = cursor.fetchall()
    finally:
        close_db_connection(connection)

    grouped = {}
    for row in rows:
        course_id = row["course_id"]
        if course_id not in grouped:
            grouped[course_id] = {
                "course_id": course_id,
                "course_title": row["course_title"],
                "results": [],
            }
        grouped[course_id]["results"].append(row)
    return list(grouped.values())


def _fetch_course_results(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT r.id, r.student_id, r.exam_title, r.total_marks, r.obtained_marks,
                   r.grade, r.published_at, u.full_name AS student_name, u.email
            FROM results r
            JOIN users u ON u.id = r.student_id
            WHERE r.course_id = %s
            ORDER BY r.exam_title, u.full_name
            """,
            (course_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_existing_marks(course_id, exam_title):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT student_id, obtained_marks, total_marks
            FROM results
            WHERE course_id = %s AND exam_title = %s
            """,
            (course_id, exam_title),
        )
        return {row["student_id"]: row for row in cursor.fetchall()}
    finally:
        close_db_connection(connection)


def _fetch_course_subjects(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, title
            FROM subjects
            WHERE course_id = %s
            ORDER BY title
            """,
            (course_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_existing_subject_marks(course_id, exam_title):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT r.student_id, rsm.subject_id, rsm.obtained_marks, rsm.total_marks
            FROM results r
            JOIN result_subject_marks rsm ON rsm.result_id = r.id
            WHERE r.course_id = %s AND r.exam_title = %s
            """,
            (course_id, exam_title),
        )
        rows = cursor.fetchall()
    finally:
        close_db_connection(connection)

    marks = {}
    subject_totals = {}
    for row in rows:
        marks.setdefault(row["student_id"], {})[row["subject_id"]] = row["obtained_marks"]
        subject_totals[row["subject_id"]] = row["total_marks"]
    return marks, subject_totals


def _fetch_result(result_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT r.id, r.student_id, r.course_id, r.exam_title, r.total_marks,
                   r.obtained_marks, r.grade, r.published_at,
                   u.full_name AS student_name, u.email AS student_email,
                   c.title AS course_title
            FROM results r
            JOIN users u ON u.id = r.student_id
            JOIN courses c ON c.id = r.course_id
            WHERE r.id = %s
            """,
            (result_id,),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_student_results(student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT r.id, r.exam_title, r.total_marks, r.obtained_marks, r.grade,
                   r.published_at, c.title AS course_title, c.id AS course_id
            FROM results r
            JOIN courses c ON c.id = r.course_id
            JOIN enrollments e ON e.course_id = r.course_id AND e.student_id = r.student_id
            WHERE r.student_id = %s AND e.status = 'active'
            ORDER BY r.published_at DESC
            """,
            (student_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_result_subject_marks(result_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT rsm.obtained_marks, rsm.total_marks, s.title AS subject_title
            FROM result_subject_marks rsm
            JOIN subjects s ON s.id = rsm.subject_id
            WHERE rsm.result_id = %s
            ORDER BY s.title
            """,
            (result_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_result_question_breakdown(result):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT ea.id AS attempt_id, ea.exam_id
            FROM exam_attempts ea
            JOIN exams e ON e.id = ea.exam_id
            WHERE ea.student_id = %s
              AND e.course_id = %s
              AND e.title = %s
              AND ea.status = 'submitted'
            ORDER BY ea.submitted_at DESC
            LIMIT 1
            """,
            (result["student_id"], result["course_id"], result["exam_title"]),
        )
        attempt = cursor.fetchone()
        if not attempt:
            return []

        cursor.execute(
            """
            SELECT eq.question_order, eq.question_text, eq.question_type,
                   eq.option_a, eq.option_b, eq.option_c, eq.option_d, eq.correct_option,
                   er.mcq_answer, er.subjective_answer, er.marks_awarded, eq.marks AS total_marks
            FROM exam_questions eq
            LEFT JOIN exam_responses er
                ON er.question_id = eq.id AND er.attempt_id = %s
            WHERE eq.exam_id = %s
            ORDER BY eq.question_order ASC
            """,
            (attempt["attempt_id"], attempt["exam_id"]),
        )
        question_rows = cursor.fetchall()
    finally:
        close_db_connection(connection)

    breakdown = []
    for row in question_rows:
        if row["question_type"] == "mcq":
            selected = row["mcq_answer"]
            if selected:
                option_text = row.get(f"option_{selected}") or ""
                answer = f"{selected.upper()}{' - ' + option_text if option_text else ''}"
            else:
                answer = "No answer"
        else:
            answer = row["subjective_answer"] or "No answer"

        breakdown.append(
            {
                "question_order": row["question_order"] or len(breakdown) + 1,
                "question_text": row["question_text"],
                "question_type": row["question_type"],
                "answer": answer,
                "marks_awarded": float(row["marks_awarded"]) if row["marks_awarded"] is not None else 0.0,
                "total_marks": float(row["total_marks"]) if row["total_marks"] is not None else 0.0,
            }
        )

    return breakdown


def _calculate_grade(obtained_marks, total_marks):
    if total_marks <= 0:
        return None
    percentage = (obtained_marks / total_marks) * 100
    return get_grade_by_percentage(percentage)


def _calculate_percentage(obtained_marks, total_marks):
    if total_marks <= 0:
        return 0.0
    return round((obtained_marks / total_marks) * 100, 2)


def _build_marksheet(result):
    subject_rows = _fetch_result_subject_marks(result["id"])
    if not subject_rows:
        subject_rows = [
            {
                "subject_title": result["exam_title"],
                "obtained_marks": float(result["obtained_marks"]),
                "total_marks": float(result["total_marks"]),
            }
        ]
    else:
        subject_rows = [
            {
                "subject_title": row["subject_title"],
                "obtained_marks": float(row["obtained_marks"]),
                "total_marks": float(row["total_marks"]),
            }
            for row in subject_rows
        ]

    question_breakdown = _fetch_result_question_breakdown(result)

    total_obtained = round(sum(row["obtained_marks"] for row in subject_rows), 2)
    total_marks = round(sum(row["total_marks"] for row in subject_rows), 2)
    percentage = _calculate_percentage(total_obtained, total_marks)
    grade = result["grade"] or _calculate_grade(total_obtained, total_marks)

    passing_percentage = get_passing_percentage()
    status = "PASS" if percentage >= passing_percentage else "FAIL"

    return {
        "student_name": result["student_name"],
        "student_email": result["student_email"],
        "course_title": result["course_title"],
        "exam_title": result["exam_title"],
        "published_at": result["published_at"],
        "subject_rows": subject_rows,
        "question_breakdown": question_breakdown,
        "total_obtained": total_obtained,
        "total_marks": total_marks,
        "percentage": percentage,
        "grade": grade,
        "passing_percentage": passing_percentage,
        "result_status": status,
    }


def _save_subject_marks(cursor, result_id, student_id, subjects, subject_totals):
    for subject in subjects:
        subject_id = subject["id"]
        total_value = subject_totals.get(subject_id, 0)
        if total_value <= 0:
            continue
        obtained_raw = request.form.get(f"subject_{student_id}_{subject_id}", "").strip()
        if obtained_raw == "":
            continue
        obtained_marks = float(obtained_raw)
        if obtained_marks < 0 or obtained_marks > total_value:
            continue
        cursor.execute(
            """
            INSERT INTO result_subject_marks (result_id, subject_id, obtained_marks, total_marks)
            VALUES (%s, %s, %s, %s)
            ON DUPLICATE KEY UPDATE
                obtained_marks = VALUES(obtained_marks),
                total_marks = VALUES(total_marks)
            """,
            (result_id, subject_id, obtained_marks, total_value),
        )


def _get_result_id(cursor, student_id, course_id, exam_title):
    cursor.execute(
        """
        SELECT id FROM results
        WHERE student_id = %s AND course_id = %s AND exam_title = %s
        """,
        (student_id, course_id, exam_title),
    )
    row = cursor.fetchone()
    return row[0] if row else None


def _generate_marksheet_pdf(marksheet):
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    width, height = A4
    y = height - 50

    pdf.setFont("Helvetica-Bold", 18)
    pdf.drawCentredString(width / 2, y, "ProvatSoft LMS Marksheet")
    y -= 30

    pdf.setFont("Helvetica", 11)
    pdf.drawString(50, y, f"Student: {marksheet['student_name']}")
    y -= 16
    pdf.drawString(50, y, f"Email: {marksheet['student_email']}")
    y -= 16
    pdf.drawString(50, y, f"Course: {marksheet['course_title']}")
    y -= 16
    pdf.drawString(50, y, f"Exam: {marksheet['exam_title']}")
    y -= 16
    pdf.drawString(50, y, f"Published: {marksheet['published_at']}")
    y -= 28

    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(50, y, "Subject")
    pdf.drawString(280, y, "Obtained")
    pdf.drawString(380, y, "Total")
    y -= 14
    pdf.line(50, y, width - 50, y)
    y -= 18

    pdf.setFont("Helvetica", 11)
    for row in marksheet["subject_rows"]:
        if y < 120:
            pdf.showPage()
            y = height - 50
            pdf.setFont("Helvetica", 11)
        pdf.drawString(50, y, str(row["subject_title"])[:40])
        pdf.drawString(280, y, str(row["obtained_marks"]))
        pdf.drawString(380, y, str(row["total_marks"]))
        y -= 18

    y -= 10
    pdf.line(50, y, width - 50, y)
    y -= 22
    pdf.setFont("Helvetica-Bold", 11)
    pdf.drawString(50, y, "Total Score")
    pdf.drawString(280, y, str(marksheet["total_obtained"]))
    pdf.drawString(380, y, str(marksheet["total_marks"]))
    y -= 22
    pdf.drawString(50, y, f"Percentage: {marksheet['percentage']}%")
    y -= 18
    pdf.drawString(50, y, f"Grade: {marksheet['grade']}")
    y -= 18
    pdf.drawString(50, y, f"Status: {marksheet['result_status']}")

    if marksheet.get("question_breakdown"):
        y -= 28
        if y < 140:
            pdf.showPage()
            y = height - 50
        pdf.setFont("Helvetica-Bold", 12)
        pdf.drawString(50, y, "Question-wise Performance")
        y -= 20
        pdf.setFont("Helvetica-Bold", 10)
        pdf.drawString(50, y, "#")
        pdf.drawString(80, y, "Question")
        pdf.drawString(320, y, "Answer")
        pdf.drawString(470, y, "Score")
        pdf.drawString(520, y, "Max")
        y -= 14
        pdf.line(50, y, width - 50, y)
        y -= 18
        pdf.setFont("Helvetica", 10)

        for question in marksheet["question_breakdown"]:
            if y < 80:
                pdf.showPage()
                y = height - 50
                pdf.setFont("Helvetica-Bold", 12)
                pdf.drawString(50, y, "Question-wise Performance")
                y -= 20
                pdf.setFont("Helvetica-Bold", 10)
                pdf.drawString(50, y, "#")
                pdf.drawString(80, y, "Question")
                pdf.drawString(320, y, "Answer")
                pdf.drawString(470, y, "Score")
                pdf.drawString(520, y, "Max")
                y -= 14
                pdf.line(50, y, width - 50, y)
                y -= 18
                pdf.setFont("Helvetica", 10)
            question_text = question["question_text"] or ""
            answer_text = question["answer"] or ""
            truncated_question = (
                question_text[:55] + "..." if len(question_text) > 55 else question_text
            )
            truncated_answer = (
                answer_text[:30] + "..." if len(answer_text) > 30 else answer_text
            )
            pdf.drawString(50, y, str(question["question_order"]))
            pdf.drawString(80, y, truncated_question)
            pdf.drawString(320, y, truncated_answer)
            pdf.drawString(470, y, str(question["marks_awarded"]))
            pdf.drawString(520, y, str(question["total_marks"]))
            y -= 16
    elif y < 100:
        pdf.showPage()
        y = height - 50

    pdf.save()
    buffer.seek(0)
    return buffer


@results_bp.route("/teacher", methods=["GET"])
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
                 FROM results r
                 JOIN courses c ON c.id = r.course_id
                 WHERE c.instructor_id = %s) AS results_published
            """,
            (teacher_id, teacher_id, teacher_id),
        )
        stats = cursor.fetchone() or {}
    finally:
        close_db_connection(connection)

    courses = _fetch_teacher_courses(teacher_id)
    results_by_course = _fetch_teacher_results_by_course(teacher_id)

    return render_template(
        "results/teacher_results.html",
        full_name=session["full_name"],
        stats=stats,
        courses=courses,
        results_by_course=results_by_course,
        active_nav="results",
    )


@results_bp.route("/teacher/<int:course_id>", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def teacher_course_results(course_id):
    course = _fetch_course(course_id)
    if not course or course["instructor_id"] != session["user_id"]:
        return redirect(url_for("results.teacher_dashboard"))

    students = _fetch_course_students(course_id)
    course_results = _fetch_course_results(course_id)
    subjects = _fetch_course_subjects(course_id)
    exam_title = request.args.get("exam") or request.form.get("exam_title", "").strip() or "Course Assessment"
    total_marks = request.form.get("total_marks", "100").strip()
    existing_marks = _fetch_existing_marks(course_id, exam_title)
    existing_subject_marks, subject_totals = _fetch_existing_subject_marks(course_id, exam_title)
    message = None
    error = None

    if request.method == "POST":
        connection = None
        try:
            if subjects:
                subject_totals = {}
                for subject in subjects:
                    total_raw = request.form.get(f"subject_total_{subject['id']}", "").strip()
                    if total_raw:
                        subject_totals[subject["id"]] = float(total_raw)
                total_marks_value = sum(subject_totals.values())
            else:
                total_marks_value = float(total_marks) if total_marks else 100.0

            if total_marks_value <= 0:
                error = "Total marks must be greater than zero."
            elif not exam_title:
                error = "Exam title is required."
            else:
                connection = get_db_connection()
                cursor = connection.cursor()
                saved_count = 0
                for student in students:
                    student_id = student["student_id"]
                    if subjects:
                        obtained_marks = 0.0
                        has_subject_marks = False
                        for subject in subjects:
                            subject_id = subject["id"]
                            obtained_raw = request.form.get(f"subject_{student_id}_{subject_id}", "").strip()
                            if obtained_raw == "":
                                continue
                            subject_total = subject_totals.get(subject_id, 0)
                            subject_obtained = float(obtained_raw)
                            if subject_obtained < 0 or subject_obtained > subject_total:
                                continue
                            obtained_marks += subject_obtained
                            has_subject_marks = True
                        if not has_subject_marks:
                            continue
                    else:
                        obtained_raw = request.form.get(f"obtained_{student_id}", "").strip()
                        if obtained_raw == "":
                            continue
                        obtained_marks = float(obtained_raw)

                    if obtained_marks < 0 or obtained_marks > total_marks_value:
                        continue
                    grade = _calculate_grade(obtained_marks, total_marks_value)
                    cursor.execute(
                        """
                        INSERT INTO results (
                            student_id, course_id, exam_title, total_marks,
                            obtained_marks, grade, published_by
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        ON DUPLICATE KEY UPDATE
                            total_marks = VALUES(total_marks),
                            obtained_marks = VALUES(obtained_marks),
                            grade = VALUES(grade),
                            published_by = VALUES(published_by),
                            published_at = NOW()
                        """,
                        (
                            student_id,
                            course_id,
                            exam_title,
                            total_marks_value,
                            obtained_marks,
                            grade,
                            session["user_id"],
                        ),
                    )
                    result_id = _get_result_id(cursor, student_id, course_id, exam_title)
                    if result_id and subjects:
                        _save_subject_marks(cursor, result_id, student_id, subjects, subject_totals)
                    saved_count += 1
                connection.commit()
                message = f"Marks saved for {saved_count} student(s)."
                existing_marks = _fetch_existing_marks(course_id, exam_title)
                existing_subject_marks, subject_totals = _fetch_existing_subject_marks(course_id, exam_title)
                course_results = _fetch_course_results(course_id)
                if subjects:
                    total_marks = str(total_marks_value)
        except (Error, ValueError):
            if connection:
                connection.rollback()
            error = "An error occurred while saving marks. Please check your entries and try again."
        finally:
            if connection:
                close_db_connection(connection)

    return render_template(
        "results/teacher_course_results.html",
        full_name=session["full_name"],
        course=course,
        students=students,
        subjects=subjects,
        course_results=course_results,
        exam_title=exam_title,
        total_marks=total_marks,
        existing_marks=existing_marks,
        existing_subject_marks=existing_subject_marks,
        subject_totals=subject_totals,
        message=message,
        error=error,
        active_nav="results",
    )


@results_bp.route("/student", methods=["GET"])
@login_required
@role_required("student")
def student_marksheets():
    results = _fetch_student_results(session["user_id"])
    passing_percentage = get_passing_percentage()
    for row in results:
        try:
            percentage = (float(row["obtained_marks"]) / float(row["total_marks"])) * 100 if float(row["total_marks"]) > 0 else 0.0
        except (TypeError, ValueError, ZeroDivisionError):
            percentage = 0.0
        row["result_status"] = "PASS" if percentage >= passing_percentage else "FAIL"
    return render_template(
        "results/student_marksheets.html",
        results=results,
        passing_percentage=passing_percentage,
    )


@results_bp.route("/student/marksheet/<int:result_id>", methods=["GET"])
@login_required
@role_required("student")
def view_marksheet(result_id):
    result = _fetch_result(result_id)
    if not result or result["student_id"] != session["user_id"]:
        return redirect(url_for("results.student_marksheets"))

    marksheet = _build_marksheet(result)
    return render_template("results/marksheet.html", marksheet=marksheet, result_id=result_id)


@results_bp.route("/student/marksheet/<int:result_id>/pdf", methods=["GET"])
@login_required
@role_required("student")
def download_marksheet_pdf(result_id):
    result = _fetch_result(result_id)
    if not result or result["student_id"] != session["user_id"]:
        return redirect(url_for("results.student_marksheets"))

    marksheet = _build_marksheet(result)
    pdf_buffer = _generate_marksheet_pdf(marksheet)
    filename = f"marksheet_{result_id}.pdf"
    return send_file(
        pdf_buffer,
        mimetype="application/pdf",
        as_attachment=True,
        download_name=filename,
    )
