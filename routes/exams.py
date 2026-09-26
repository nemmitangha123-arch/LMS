from datetime import datetime, timedelta

from flask import Blueprint, redirect, render_template, request, session, url_for
from mysql.connector import Error

from database import close_db_connection, get_db_connection
from routes.auth import login_required, role_required
from services.grading import get_grade_by_percentage
from services.settings import get_passing_percentage

exams_bp = Blueprint("exams", __name__, url_prefix="/exams")


def _calculate_grade(obtained_marks, total_marks):
    if total_marks <= 0:
        return None
    percentage = (obtained_marks / total_marks) * 100
    return get_grade_by_percentage(percentage)


def _has_pending_grading(exam_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM exam_attempts ea
            JOIN exam_responses er ON er.attempt_id = ea.id
            JOIN exam_questions eq ON eq.id = er.question_id
            WHERE ea.exam_id = %s AND ea.status = 'submitted'
              AND eq.question_type = 'subjective' AND er.marks_awarded IS NULL
            """,
            (exam_id,),
        )
        return cursor.fetchone()[0] > 0
    finally:
        close_db_connection(connection)


def _publish_exam_results(exam_id, teacher_id):
    student_scores = _fetch_exam_score_stats(exam_id)
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, course_id, title, total_marks
            FROM exams
            WHERE id = %s AND teacher_id = %s
            """,
            (exam_id, teacher_id),
        )
        exam = cursor.fetchone()
        if not exam:
            return False

        for row in student_scores:
            obtained = float(row["total_score"])
            total = float(exam["total_marks"])
            grade = _calculate_grade(obtained, total)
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
                    published_at = CURRENT_TIMESTAMP
                """,
                (
                    row["student_id"],
                    exam["course_id"],
                    exam["title"],
                    total,
                    obtained,
                    grade,
                    teacher_id,
                ),
            )

        cursor.execute(
            """
            UPDATE exams
            SET results_published = 1, results_published_at = CURRENT_TIMESTAMP
            WHERE id = %s AND teacher_id = %s
            """,
            (exam_id, teacher_id),
        )
        connection.commit()
        return True
    except Error:
        connection.rollback()
        raise
    finally:
        close_db_connection(connection)


def _fetch_student_attempt_score(attempt_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT COALESCE(SUM(
                CASE
                    WHEN eq.question_type = 'mcq' THEN
                        CASE WHEN er.mcq_answer = eq.correct_option THEN eq.marks ELSE 0 END
                    ELSE COALESCE(er.marks_awarded, 0)
                END
            ), 0) AS total_score
            FROM exam_responses er
            JOIN exam_questions eq ON eq.id = er.question_id
            WHERE er.attempt_id = %s
            """,
            (attempt_id,),
        )
        row = cursor.fetchone()
        return float(row["total_score"]) if row else 0.0
    finally:
        close_db_connection(connection)


def _remaining_seconds(attempt, exam):
    started_at = attempt["started_at"]
    if isinstance(started_at, str):
        started_at = datetime.strptime(str(started_at)[:19], "%Y-%m-%d %H:%M:%S")
    end_time = started_at + timedelta(minutes=int(exam["duration_minutes"]))
    return max(0, int((end_time - datetime.now()).total_seconds()))


def _is_exam_expired(attempt, exam):
    return _remaining_seconds(attempt, exam) <= 0


def _grade_mcq_responses(attempt_id, exam_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            UPDATE exam_responses er
            JOIN exam_questions eq ON eq.id = er.question_id
            SET er.marks_awarded = CASE
                WHEN er.mcq_answer = eq.correct_option THEN eq.marks
                ELSE 0
            END
            WHERE er.attempt_id = %s AND eq.exam_id = %s AND eq.question_type = 'mcq'
            """,
            (attempt_id, exam_id),
        )
        connection.commit()
    except Error:
        connection.rollback()
        raise
    finally:
        close_db_connection(connection)


def _submit_exam_attempt(attempt_id, student_id, exam_id):
    _grade_mcq_responses(attempt_id, exam_id)
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            UPDATE exam_attempts
            SET status = 'submitted', submitted_at = CURRENT_TIMESTAMP
            WHERE id = %s AND student_id = %s AND status = 'in_progress'
            """,
            (attempt_id, student_id),
        )
        connection.commit()
    except Error:
        connection.rollback()
        raise
    finally:
        close_db_connection(connection)


def _fetch_exam_score_stats(exam_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT ea.id AS attempt_id, ea.student_id, ea.submitted_at,
                   u.full_name AS student_name, u.email AS student_email,
                   COALESCE(SUM(
                       CASE
                           WHEN eq.question_type = 'mcq' THEN
                               CASE WHEN er.mcq_answer = eq.correct_option THEN eq.marks ELSE 0 END
                           ELSE COALESCE(er.marks_awarded, 0)
                       END
                   ), 0) AS total_score,
                   SUM(CASE WHEN eq.question_type = 'subjective' AND er.marks_awarded IS NULL THEN 1 ELSE 0 END) AS pending_subjective
            FROM exam_attempts ea
            JOIN users u ON u.id = ea.student_id
            LEFT JOIN exam_responses er ON er.attempt_id = ea.id
            LEFT JOIN exam_questions eq ON eq.id = er.question_id
            WHERE ea.exam_id = %s AND ea.status = 'submitted'
            GROUP BY ea.id, ea.student_id, ea.submitted_at, u.full_name, u.email
            ORDER BY u.full_name
            """,
            (exam_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_attempt_for_review(attempt_id, exam_id, teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT ea.id, ea.student_id, ea.status, ea.submitted_at,
                   u.full_name AS student_name,
                   e.id AS exam_id, e.title AS exam_title, e.total_marks
            FROM exam_attempts ea
            JOIN users u ON u.id = ea.student_id
            JOIN exams e ON e.id = ea.exam_id
            WHERE ea.id = %s AND ea.exam_id = %s AND e.teacher_id = %s AND ea.status = 'submitted'
            """,
            (attempt_id, exam_id, teacher_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_subjective_responses(attempt_id, exam_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT er.id AS response_id, er.subjective_answer, er.marks_awarded,
                   eq.id AS question_id, eq.question_text, eq.marks AS max_marks
            FROM exam_responses er
            JOIN exam_questions eq ON eq.id = er.question_id
            WHERE er.attempt_id = %s AND eq.exam_id = %s AND eq.question_type = 'subjective'
            ORDER BY eq.question_order ASC, eq.id ASC
            """,
            (attempt_id, exam_id),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_teacher_courses(teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, title
            FROM courses
            WHERE instructor_id = %s
            ORDER BY title
            """,
            (teacher_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_teacher_exams(teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT e.id, e.title, e.description, e.duration_minutes, e.total_marks,
                   e.exam_datetime, e.created_at,
                   c.title AS course_title, c.id AS course_id,
                   COALESCE(es.submitted_attempts, 0) AS submitted_attempts,
                   COALESCE(es.graded_attempts, 0) AS graded_attempts,
                   COALESCE(es.pending_attempts, 0) AS pending_attempts
            FROM exams e
            JOIN courses c ON c.id = e.course_id
            LEFT JOIN (
                SELECT attempt_stats.exam_id,
                       COUNT(*) AS submitted_attempts,
                       SUM(CASE WHEN attempt_stats.pending_subjective = 0 THEN 1 ELSE 0 END) AS graded_attempts,
                       SUM(CASE WHEN attempt_stats.pending_subjective > 0 THEN 1 ELSE 0 END) AS pending_attempts
                FROM (
                    SELECT ea.id AS attempt_id,
                           ea.exam_id,
                           SUM(CASE WHEN eq.question_type = 'subjective' AND er.marks_awarded IS NULL THEN 1 ELSE 0 END) AS pending_subjective
                    FROM exam_attempts ea
                    LEFT JOIN exam_responses er ON er.attempt_id = ea.id
                    LEFT JOIN exam_questions eq ON eq.id = er.question_id
                    WHERE ea.status = 'submitted'
                    GROUP BY ea.id, ea.exam_id
                ) AS attempt_stats
                GROUP BY attempt_stats.exam_id
            ) AS es ON es.exam_id = e.id
            WHERE e.teacher_id = %s
            ORDER BY e.exam_datetime ASC
            """,
            (teacher_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_exam(exam_id, teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT e.id, e.title, e.course_id, e.teacher_id,
                   e.total_marks,
                   c.title AS course_title
            FROM exams e
            JOIN courses c ON c.id = e.course_id
            WHERE e.id = %s AND e.teacher_id = %s
            """,
            (exam_id, teacher_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_exam_question_marks_total(exam_id, exclude_question_id=None):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        if exclude_question_id is not None:
            cursor.execute(
                """
                SELECT COALESCE(SUM(marks), 0)
                FROM exam_questions
                WHERE exam_id = %s AND id != %s
                """,
                (exam_id, exclude_question_id),
            )
        else:
            cursor.execute(
                """
                SELECT COALESCE(SUM(marks), 0)
                FROM exam_questions
                WHERE exam_id = %s
                """,
                (exam_id,),
            )
        return float(cursor.fetchone()[0] or 0)
    finally:
        close_db_connection(connection)


def _fetch_exam_questions(exam_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, question_type, question_text, marks, question_order,
                   option_a, option_b, option_c, option_d, correct_option
            FROM exam_questions
            WHERE exam_id = %s
            ORDER BY question_order ASC, id ASC
            """,
            (exam_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_question(question_id, exam_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, exam_id, question_type, question_text, marks, question_order,
                   option_a, option_b, option_c, option_d, correct_option
            FROM exam_questions
            WHERE id = %s AND exam_id = %s
            """,
            (question_id, exam_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _next_question_order(exam_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            SELECT COALESCE(MAX(question_order), 0) + 1
            FROM exam_questions
            WHERE exam_id = %s
            """,
            (exam_id,),
        )
        return cursor.fetchone()[0]
    finally:
        close_db_connection(connection)


@exams_bp.route("/teacher", methods=["GET"])
@login_required
@role_required("teacher")
def teacher_exams():
    exams = _fetch_teacher_exams(session["user_id"])
    return render_template("exams/teacher_exams.html", exams=exams)


@exams_bp.route("/teacher/create", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def create_exam():
    courses = _fetch_teacher_courses(session["user_id"])
    error = None

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        duration_minutes = request.form.get("duration_minutes", "").strip()
        total_marks = request.form.get("total_marks", "").strip()
        exam_datetime = request.form.get("exam_datetime", "").strip()
        course_id = request.form.get("course_id", "").strip()

        if not title or not description or not duration_minutes or not exam_datetime or not course_id:
            error = "Please complete all required fields."
        elif not course_id.isdigit():
            error = "Please select a valid course."
        elif not duration_minutes.isdigit() or int(duration_minutes) <= 0:
            error = "Duration must be a positive number of minutes."
        else:
            connection = get_db_connection()
            try:
                cursor = connection.cursor(dictionary=True)
                cursor.execute(
                    """
                    SELECT id FROM courses
                    WHERE id = %s AND instructor_id = %s
                    """,
                    (int(course_id), session["user_id"]),
                )
                if not cursor.fetchone():
                    error = "Please select one of your courses."
                else:
                    cursor.execute(
                        """
                        INSERT INTO exams (
                            course_id, teacher_id, title, description,
                            duration_minutes, total_marks, exam_datetime
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s)
                        """,
                        (
                            int(course_id),
                            session["user_id"],
                            title,
                            description,
                            int(duration_minutes),
                            float(total_marks) if total_marks else 100.0,
                            exam_datetime,
                        ),
                    )
                    connection.commit()
                    return redirect(url_for("exams.teacher_exams"))
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template(
        "exams/exam_form.html",
        courses=courses,
        error=error,
    )


@exams_bp.route("/teacher/<int:exam_id>/questions", methods=["GET"])
@login_required
@role_required("teacher")
def manage_questions(exam_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    questions = _fetch_exam_questions(exam_id)
    marks_used = _fetch_exam_question_marks_total(exam_id)
    remaining_marks = max(0.0, float(exam["total_marks"]) - marks_used)

    return render_template(
        "exams/exam_questions.html",
        exam=exam,
        questions=questions,
        marks_used=marks_used,
        remaining_marks=remaining_marks,
    )


@exams_bp.route("/teacher/<int:exam_id>/questions/mcq/create", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def create_mcq_question(exam_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    error = None
    marks_used = _fetch_exam_question_marks_total(exam_id)
    remaining_marks = max(0.0, float(exam["total_marks"]) - marks_used)

    if request.method == "POST":
        question_text = request.form.get("question_text", "").strip()
        marks = request.form.get("marks", "").strip()
        option_a = request.form.get("option_a", "").strip()
        option_b = request.form.get("option_b", "").strip()
        option_c = request.form.get("option_c", "").strip()
        option_d = request.form.get("option_d", "").strip()
        correct_option = request.form.get("correct_option", "").strip().lower()

        if not question_text or not marks or not option_a or not option_b or not option_c or not option_d:
            error = "Please complete all required fields."
        elif correct_option not in {"a", "b", "c", "d"}:
            error = "Please select the correct option."
        else:
            try:
                marks_value = float(marks)
            except ValueError:
                error = "Marks must be a valid number."
            else:
                if marks_value <= 0:
                    error = "Marks must be greater than zero."
                elif marks_used + marks_value > float(exam["total_marks"]):
                    error = (
                        f"This question would exceed the exam's total marks. "
                        f"Only {remaining_marks:.1f} mark(s) remain."
                    )

        if error is None:
            connection = get_db_connection()
            try:
                cursor = connection.cursor()
                cursor.execute(
                    """
                    INSERT INTO exam_questions (
                        exam_id, question_type, question_text, marks, question_order,
                        option_a, option_b, option_c, option_d, correct_option
                    )
                    VALUES (%s, 'mcq', %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        exam_id,
                        question_text,
                        marks_value,
                        _next_question_order(exam_id),
                        option_a,
                        option_b,
                        option_c,
                        option_d,
                        correct_option,
                    ),
                )
                connection.commit()
                return redirect(url_for("exams.manage_questions", exam_id=exam_id))
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template(
        "exams/question_mcq_form.html",
        exam=exam,
        question=None,
        error=error,
        form_title="Add MCQ Question",
        submit_label="Add Question",
        marks_used=marks_used,
        remaining_marks=remaining_marks,
    )


@exams_bp.route("/teacher/<int:exam_id>/questions/subjective/create", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def create_subjective_question(exam_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    error = None
    marks_used = _fetch_exam_question_marks_total(exam_id)
    remaining_marks = max(0.0, float(exam["total_marks"]) - marks_used)

    if request.method == "POST":
        question_text = request.form.get("question_text", "").strip()
        marks = request.form.get("marks", "").strip()

        if not question_text or not marks:
            error = "Please complete all required fields."
        else:
            try:
                marks_value = float(marks)
            except ValueError:
                error = "Marks must be a valid number."
            else:
                if marks_value <= 0:
                    error = "Marks must be greater than zero."
                elif marks_used + marks_value > float(exam["total_marks"]):
                    error = (
                        f"This question would exceed the exam's total marks. "
                        f"Only {remaining_marks:.1f} mark(s) remain."
                    )

        if error is None:
            connection = get_db_connection()
            try:
                cursor = connection.cursor()
                cursor.execute(
                    """
                    INSERT INTO exam_questions (
                        exam_id, question_type, question_text, marks, question_order
                    )
                    VALUES (%s, 'subjective', %s, %s, %s)
                    """,
                    (
                        exam_id,
                        question_text,
                        marks_value,
                        _next_question_order(exam_id),
                    ),
                )
                connection.commit()
                return redirect(url_for("exams.manage_questions", exam_id=exam_id))
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template(
        "exams/question_subjective_form.html",
        exam=exam,
        question=None,
        error=error,
        form_title="Add Subjective Question",
        submit_label="Add Question",
        marks_used=marks_used,
        remaining_marks=remaining_marks,
    )


@exams_bp.route("/teacher/<int:exam_id>/questions/<int:question_id>/mcq/edit", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def edit_mcq_question(exam_id, question_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    question = _fetch_question(question_id, exam_id)
    if not question or question["question_type"] != "mcq":
        return redirect(url_for("exams.manage_questions", exam_id=exam_id))

    error = None
    marks_used = _fetch_exam_question_marks_total(exam_id, exclude_question_id=question_id)
    remaining_marks = max(0.0, float(exam["total_marks"]) - marks_used)

    if request.method == "POST":
        question_text = request.form.get("question_text", "").strip()
        marks = request.form.get("marks", "").strip()
        option_a = request.form.get("option_a", "").strip()
        option_b = request.form.get("option_b", "").strip()
        option_c = request.form.get("option_c", "").strip()
        option_d = request.form.get("option_d", "").strip()
        correct_option = request.form.get("correct_option", "").strip().lower()

        if not question_text or not marks or not option_a or not option_b or not option_c or not option_d:
            error = "Please complete all required fields."
        elif correct_option not in {"a", "b", "c", "d"}:
            error = "Please select the correct option."
        else:
            try:
                marks_value = float(marks)
            except ValueError:
                error = "Marks must be a valid number."
            else:
                if marks_value <= 0:
                    error = "Marks must be greater than zero."
                elif marks_used + marks_value > float(exam["total_marks"]):
                    error = (
                        f"This question would exceed the exam's total marks. "
                        f"Only {remaining_marks:.1f} mark(s) remain."
                    )

        if error is None:
            connection = get_db_connection()
            try:
                cursor = connection.cursor()
                cursor.execute(
                    """
                    UPDATE exam_questions
                    SET question_text = %s, marks = %s,
                        option_a = %s, option_b = %s, option_c = %s, option_d = %s,
                        correct_option = %s
                    WHERE id = %s AND exam_id = %s
                    """,
                    (
                        question_text,
                        marks_value,
                        option_a,
                        option_b,
                        option_c,
                        option_d,
                        correct_option,
                        question_id,
                        exam_id,
                    ),
                )
                connection.commit()
                return redirect(url_for("exams.manage_questions", exam_id=exam_id))
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template(
        "exams/question_mcq_form.html",
        exam=exam,
        question=question,
        error=error,
        form_title="Edit MCQ Question",
        submit_label="Save Changes",
        marks_used=marks_used,
        remaining_marks=remaining_marks,
    )


@exams_bp.route("/teacher/<int:exam_id>/questions/<int:question_id>/subjective/edit", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def edit_subjective_question(exam_id, question_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    question = _fetch_question(question_id, exam_id)
    if not question or question["question_type"] != "subjective":
        return redirect(url_for("exams.manage_questions", exam_id=exam_id))

    error = None
    marks_used = _fetch_exam_question_marks_total(exam_id, exclude_question_id=question_id)
    remaining_marks = max(0.0, float(exam["total_marks"]) - marks_used)

    if request.method == "POST":
        question_text = request.form.get("question_text", "").strip()
        marks = request.form.get("marks", "").strip()

        if not question_text or not marks:
            error = "Please complete all required fields."
        else:
            try:
                marks_value = float(marks)
            except ValueError:
                error = "Marks must be a valid number."
            else:
                if marks_value <= 0:
                    error = "Marks must be greater than zero."
                elif marks_used + marks_value > float(exam["total_marks"]):
                    error = (
                        f"This question would exceed the exam's total marks. "
                        f"Only {remaining_marks:.1f} mark(s) remain."
                    )

        if error is None:
            connection = get_db_connection()
            try:
                cursor = connection.cursor()
                cursor.execute(
                    """
                    UPDATE exam_questions
                    SET question_text = %s, marks = %s
                    WHERE id = %s AND exam_id = %s
                    """,
                    (question_text, marks_value, question_id, exam_id),
                )
                connection.commit()
                return redirect(url_for("exams.manage_questions", exam_id=exam_id))
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template(
        "exams/question_subjective_form.html",
        exam=exam,
        question=question,
        error=error,
        form_title="Edit Subjective Question",
        submit_label="Save Changes",
        marks_used=marks_used,
        remaining_marks=remaining_marks,
    )


@exams_bp.route("/teacher/<int:exam_id>/questions/<int:question_id>/delete", methods=["POST"])
@login_required
@role_required("teacher")
def delete_question(exam_id, question_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            DELETE FROM exam_questions
            WHERE id = %s AND exam_id = %s
            """,
            (question_id, exam_id),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(url_for("exams.manage_questions", exam_id=exam_id))


def _fetch_student_exams(student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT e.id, e.title, e.description, e.duration_minutes, e.total_marks,
                   e.exam_datetime, e.results_published, e.results_published_at,
                   c.title AS course_title,
                   a.id AS attempt_id, a.status AS attempt_status,
                   a.started_at, a.submitted_at
            FROM enrollments en
            JOIN exams e ON e.course_id = en.course_id
            JOIN courses c ON c.id = e.course_id
            LEFT JOIN exam_attempts a ON a.exam_id = e.id AND a.student_id = en.student_id
            WHERE en.student_id = %s AND en.status = 'active'
            ORDER BY e.exam_datetime ASC
            """,
            (student_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_student_exam(exam_id, student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT e.id, e.title, e.description, e.duration_minutes, e.total_marks,
                   e.exam_datetime, e.course_id, c.title AS course_title
            FROM exams e
            JOIN courses c ON c.id = e.course_id
            JOIN enrollments en ON en.course_id = e.course_id
            WHERE e.id = %s AND en.student_id = %s AND en.status = 'active'
            """,
            (exam_id, student_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_exam_attempt(exam_id, student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, exam_id, student_id, status, started_at, submitted_at
            FROM exam_attempts
            WHERE exam_id = %s AND student_id = %s
            """,
            (exam_id, student_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_exam_questions_for_student(exam_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, question_type, question_text, marks, question_order,
                   option_a, option_b, option_c, option_d
            FROM exam_questions
            WHERE exam_id = %s
            ORDER BY question_order ASC, id ASC
            """,
            (exam_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_attempt_responses(attempt_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT question_id, mcq_answer, subjective_answer
            FROM exam_responses
            WHERE attempt_id = %s
            """,
            (attempt_id,),
        )
        rows = cursor.fetchall()
        return {row["question_id"]: row for row in rows}
    finally:
        close_db_connection(connection)


def _save_exam_responses(attempt_id, questions):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        for question in questions:
            question_id = question["id"]
            if question["question_type"] == "mcq":
                mcq_answer = request.form.get(f"answer_{question_id}", "").strip().lower()
                if mcq_answer not in {"a", "b", "c", "d"}:
                    mcq_answer = None
                subjective_answer = None
            else:
                mcq_answer = None
                subjective_answer = request.form.get(f"answer_{question_id}", "").strip() or None

            cursor.execute(
                """
                INSERT INTO exam_responses (attempt_id, question_id, mcq_answer, subjective_answer)
                VALUES (%s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    mcq_answer = VALUES(mcq_answer),
                    subjective_answer = VALUES(subjective_answer),
                    updated_at = CURRENT_TIMESTAMP
                """,
                (attempt_id, question_id, mcq_answer, subjective_answer),
            )
        connection.commit()
    except Error:
        connection.rollback()
        raise
    finally:
        close_db_connection(connection)


@exams_bp.route("/student", methods=["GET"])
@login_required
@role_required("student")
def student_exams():
    exams = _fetch_student_exams(session["user_id"])
    return render_template("exams/student_exams.html", exams=exams)


@exams_bp.route("/student/<int:exam_id>/start", methods=["POST"])
@login_required
@role_required("student")
def start_exam(exam_id):
    exam = _fetch_student_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.student_exams"))

    attempt = _fetch_exam_attempt(exam_id, session["user_id"])
    if attempt and attempt["status"] == "submitted":
        return redirect(url_for("exams.student_exams"))

    if not attempt:
        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                INSERT INTO exam_attempts (exam_id, student_id, status)
                VALUES (%s, %s, 'in_progress')
                """,
                (exam_id, session["user_id"]),
            )
            connection.commit()
        except Error:
            connection.rollback()
        finally:
            close_db_connection(connection)

    return redirect(url_for("exams.exam_attempt", exam_id=exam_id))


@exams_bp.route("/student/<int:exam_id>/attempt", methods=["GET", "POST"])
@login_required
@role_required("student")
def exam_attempt(exam_id):
    exam = _fetch_student_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.student_exams"))

    attempt = _fetch_exam_attempt(exam_id, session["user_id"])
    if not attempt:
        return redirect(url_for("exams.student_exams"))
    if attempt["status"] == "submitted":
        return redirect(url_for("exams.student_exams"))

    questions = _fetch_exam_questions_for_student(exam_id)
    error = None
    message = None

    if request.method == "POST":
        action = request.form.get("action", "").strip()
        expired = _is_exam_expired(attempt, exam)
        if expired and action != "submit" and action != "auto_submit":
            action = "auto_submit"

        if action not in {"save", "submit", "auto_submit"}:
            error = "Invalid action."
        elif expired and action == "save":
            action = "auto_submit"
        elif not questions:
            error = "This exam has no questions yet."
        else:
            try:
                _save_exam_responses(attempt["id"], questions)
                if action in {"submit", "auto_submit"}:
                    _submit_exam_attempt(attempt["id"], session["user_id"], exam_id)
                    return redirect(url_for("exams.student_exams"))
                message = "Your responses have been saved."
            except Error as exc:
                error = str(exc)
    elif _is_exam_expired(attempt, exam) and questions:
        try:
            _submit_exam_attempt(attempt["id"], session["user_id"], exam_id)
            return redirect(url_for("exams.student_exams"))
        except Error as exc:
            error = str(exc)

    responses = _fetch_attempt_responses(attempt["id"])
    remaining_seconds = _remaining_seconds(attempt, exam)
    return render_template(
        "exams/exam_attempt.html",
        exam=exam,
        attempt=attempt,
        questions=questions,
        responses=responses,
        error=error,
        message=message,
        remaining_seconds=remaining_seconds,
    )


@exams_bp.route("/teacher/<int:exam_id>/scores", methods=["GET"])
@login_required
@role_required("teacher")
def exam_scores(exam_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT title, description, duration_minutes, total_marks, exam_datetime,
                   results_published, results_published_at
            FROM exams WHERE id = %s
            """,
            (exam_id,),
        )
        exam_details = cursor.fetchone()
    finally:
        close_db_connection(connection)

    student_scores = _fetch_exam_score_stats(exam_id)
    total_marks = float(exam_details["total_marks"])
    passing_percentage = get_passing_percentage()
    pass_mark = total_marks * passing_percentage / 100
    pending_grading = _has_pending_grading(exam_id)
    can_publish = (
        not exam_details["results_published"]
        and student_scores
        and not pending_grading
    )

    scores = [float(row["total_score"]) for row in student_scores]
    submitted_count = len(scores)
    avg_score = round(sum(scores) / submitted_count, 2) if submitted_count else 0
    highest_score = max(scores) if scores else 0
    lowest_score = min(scores) if scores else 0
    passed_count = sum(1 for s in scores if s >= pass_mark)
    pass_percentage = round(passed_count / submitted_count * 100, 1) if submitted_count else 0

    stats = {
        "average": avg_score,
        "highest": highest_score,
        "lowest": lowest_score,
        "pass_percentage": pass_percentage,
        "submitted_count": submitted_count,
        "pass_mark": round(pass_mark, 2),
    }

    return render_template(
        "exams/exam_scores.html",
        exam=exam,
        exam_details=exam_details,
        student_scores=student_scores,
        stats=stats,
        total_marks=total_marks,
        can_publish=can_publish,
        pending_grading=pending_grading,
        publish_message=request.args.get("publish_message"),
        publish_error=request.args.get("publish_error"),
    )


@exams_bp.route("/teacher/<int:exam_id>/publish", methods=["POST"])
@login_required
@role_required("teacher")
def publish_results(exam_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT results_published FROM exams WHERE id = %s",
            (exam_id,),
        )
        exam_row = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if exam_row and exam_row["results_published"]:
        return redirect(url_for(
            "exams.exam_scores",
            exam_id=exam_id,
            publish_error="Results are already published.",
        ))

    if _has_pending_grading(exam_id):
        return redirect(url_for(
            "exams.exam_scores",
            exam_id=exam_id,
            publish_error="Complete subjective grading before publishing.",
        ))

    student_scores = _fetch_exam_score_stats(exam_id)
    if not student_scores:
        return redirect(url_for(
            "exams.exam_scores",
            exam_id=exam_id,
            publish_error="No submitted attempts to publish.",
        ))

    try:
        _publish_exam_results(exam_id, session["user_id"])
    except Error as exc:
        return redirect(url_for(
            "exams.exam_scores",
            exam_id=exam_id,
            publish_error=str(exc),
        ))

    return redirect(url_for(
        "exams.exam_scores",
        exam_id=exam_id,
        publish_message="Results published successfully.",
    ))


@exams_bp.route("/student/<int:exam_id>/result", methods=["GET"])
@login_required
@role_required("student")
def student_exam_result(exam_id):
    exam = _fetch_student_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.student_exams"))

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT results_published, results_published_at, total_marks
            FROM exams WHERE id = %s
            """,
            (exam_id,),
        )
        exam_meta = cursor.fetchone()
    finally:
        close_db_connection(connection)

    attempt = _fetch_exam_attempt(exam_id, session["user_id"])
    if not attempt or attempt["status"] != "submitted":
        return redirect(url_for("exams.student_exams"))

    question_results = []
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT eq.question_text, eq.question_type, eq.marks, eq.option_a, eq.option_b,
                   eq.option_c, eq.option_d, eq.correct_option,
                   er.mcq_answer, er.subjective_answer, er.marks_awarded, eq.question_order
            FROM exam_questions eq
            LEFT JOIN exam_responses er
                ON er.question_id = eq.id AND er.attempt_id = %s
            WHERE eq.exam_id = %s
            ORDER BY eq.question_order ASC
            """,
            (attempt["id"], exam_id),
        )
        question_results = cursor.fetchall()
    finally:
        close_db_connection(connection)

    published = bool(exam_meta and exam_meta["results_published"])
    score = None
    grade = None
    percentage = None
    result_status = None
    passing_percentage = get_passing_percentage()
    if published:
        score = _fetch_student_attempt_score(attempt["id"])
        grade = _calculate_grade(score, float(exam_meta["total_marks"]))
        total_marks = float(exam_meta["total_marks"]) if exam_meta else float(exam["total_marks"])
        percentage = round((score / total_marks) * 100, 2) if total_marks > 0 else 0.0
        result_status = "PASS" if percentage >= passing_percentage else "FAIL"

    return render_template(
        "exams/exam_result.html",
        exam=exam,
        attempt=attempt,
        published=published,
        published_at=exam_meta["results_published_at"] if exam_meta else None,
        total_marks=float(exam_meta["total_marks"]) if exam_meta else exam["total_marks"],
        score=score,
        grade=grade,
        percentage=percentage,
        result_status=result_status,
        passing_percentage=passing_percentage,
        question_results=question_results,
    )


@exams_bp.route("/teacher/<int:exam_id>/attempts/<int:attempt_id>/grade", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def grade_attempt(exam_id, attempt_id):
    exam = _fetch_exam(exam_id, session["user_id"])
    if not exam:
        return redirect(url_for("exams.teacher_exams"))

    attempt = _fetch_attempt_for_review(attempt_id, exam_id, session["user_id"])
    if not attempt:
        return redirect(url_for("exams.exam_scores", exam_id=exam_id))

    subjective_responses = _fetch_subjective_responses(attempt_id, exam_id)
    error = None
    message = None

    if request.method == "POST":
        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            for response in subjective_responses:
                marks_key = f"marks_{response['response_id']}"
                marks_raw = request.form.get(marks_key, "").strip()
                if not marks_raw:
                    continue
                try:
                    marks_value = float(marks_raw)
                except ValueError:
                    error = "Please enter valid marks for all graded questions."
                    break
                if marks_value < 0 or marks_value > float(response["max_marks"]):
                    error = f"Marks must be between 0 and {response['max_marks']}."
                    break
                cursor.execute(
                    """
                    UPDATE exam_responses
                    SET marks_awarded = %s
                    WHERE id = %s AND attempt_id = %s
                    """,
                    (marks_value, response["response_id"], attempt_id),
                )
            if not error:
                connection.commit()
                message = "Subjective marks saved."
                subjective_responses = _fetch_subjective_responses(attempt_id, exam_id)
            else:
                connection.rollback()
        except Error as exc:
            connection.rollback()
            error = str(exc)
        finally:
            close_db_connection(connection)

    return render_template(
        "exams/exam_review.html",
        exam=exam,
        attempt=attempt,
        subjective_responses=subjective_responses,
        error=error,
        message=message,
    )
