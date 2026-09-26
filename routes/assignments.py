import os
import time

from flask import Blueprint, current_app, redirect, render_template, request, session, url_for, abort, send_from_directory
from mysql.connector import Error
from werkzeug.utils import secure_filename

from database import close_db_connection, get_db_connection
from routes.auth import login_required, role_required

assignments_bp = Blueprint("assignments", __name__, url_prefix="/assignments")


def _get_upload_folder():
    upload_folder = os.path.join(current_app.root_path, "static", "uploads")
    os.makedirs(upload_folder, exist_ok=True)
    return upload_folder


def _save_submission(file_storage, prefix):
    if not file_storage or not file_storage.filename:
        return None

    safe_name = secure_filename(file_storage.filename)
    if not safe_name:
        return None

    unique_name = f"{prefix}_{int(time.time())}_{safe_name}"
    upload_path = os.path.join(_get_upload_folder(), unique_name)
    file_storage.save(upload_path)
    return f"/static/uploads/{unique_name}"


def _allowed_submission_file(filename):
    allowed_ext = {'.pdf', '.doc', '.docx', '.ppt', '.pptx', '.zip'}
    ext = os.path.splitext(filename)[1].lower()
    return ext in allowed_ext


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


def _fetch_teacher_assignments(teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT a.id, a.title, a.due_date, a.max_marks, a.created_at,
                   c.title AS course_title, c.id AS course_id
            FROM assignments a
            JOIN courses c ON c.id = a.course_id
            WHERE a.teacher_id = %s
            ORDER BY a.due_date ASC
            """,
            (teacher_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_assignment(assignment_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT a.id, a.title, a.instructions, a.due_date, a.max_marks,
                   a.course_id, a.teacher_id, c.title AS course_title
            FROM assignments a
            JOIN courses c ON c.id = a.course_id
            WHERE a.id = %s
            """,
            (assignment_id,),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_assignment_submissions(assignment_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT s.id, s.student_id, s.file_path, s.submitted_at, s.status,
                   s.marks_obtained, s.feedback, u.full_name AS student_name, u.email AS student_email
            FROM submissions s
            JOIN users u ON u.id = s.student_id
            WHERE s.assignment_id = %s
            ORDER BY s.submitted_at DESC
            """,
            (assignment_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_student_assignments(student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT a.id, a.title, a.instructions, a.due_date, a.max_marks,
                   a.course_id, c.title AS course_title,
                   s.id AS submission_id, s.status AS submission_status,
                   s.submitted_at, s.marks_obtained, s.feedback, s.file_path
            FROM enrollments e
            JOIN assignments a ON a.course_id = e.course_id
            JOIN courses c ON c.id = a.course_id
            LEFT JOIN submissions s ON s.assignment_id = a.id AND s.student_id = e.student_id
            WHERE e.student_id = %s AND e.status = 'active'
            ORDER BY a.due_date ASC
            """,
            (student_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_submission(submission_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT s.id, s.assignment_id, s.student_id, s.file_path, s.status,
                   s.marks_obtained, s.feedback, s.submitted_at,
                   a.teacher_id
            FROM submissions s
            JOIN assignments a ON a.id = s.assignment_id
            WHERE s.id = %s
            """,
            (submission_id,),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


@assignments_bp.route('/teacher', methods=['GET'])
@login_required
@role_required('teacher')
def teacher_assignments():
    assignments = _fetch_teacher_assignments(session['user_id'])
    return render_template('assignments/teacher_assignments.html', assignments=assignments)


@assignments_bp.route('/teacher/create', methods=['GET', 'POST'])
@login_required
@role_required('teacher')
def create_assignment():
    courses = _fetch_teacher_courses(session['user_id'])
    error = None

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        instructions = request.form.get('instructions', '').strip()
        due_date = request.form.get('due_date', '').strip()
        max_marks = request.form.get('max_marks', '').strip()
        course_id = request.form.get('course_id', '').strip()

        if not title or not instructions or not due_date or not course_id:
            error = 'Please complete all required fields.'
        elif not course_id.isdigit():
            error = 'Please select a valid course.'
        else:
            connection = get_db_connection()
            try:
                cursor = connection.cursor()
                cursor.execute(
                    """
                    INSERT INTO assignments (course_id, teacher_id, title, instructions, due_date, max_marks)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    """,
                    (
                        int(course_id),
                        session['user_id'],
                        title,
                        instructions,
                        due_date,
                        float(max_marks) if max_marks else 100.0,
                    ),
                )
                connection.commit()
                return redirect(url_for('assignments.teacher_assignments'))
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template(
        'assignments/assignment_form.html',
        courses=courses,
        error=error,
    )


@assignments_bp.route('/teacher/<int:assignment_id>/submissions', methods=['GET', 'POST'])
@login_required
@role_required('teacher')
def view_submissions(assignment_id):
    assignment = _fetch_assignment(assignment_id)
    if not assignment or assignment['teacher_id'] != session['user_id']:
        return redirect(url_for('assignments.teacher_assignments'))

    error = None
    if request.method == 'POST':
        submission_id = request.form.get('submission_id')
        marks_obtained = request.form.get('marks_obtained', '').strip()
        feedback = request.form.get('feedback', '').strip()
        status = request.form.get('status', 'graded').strip()

        if not submission_id or not submission_id.isdigit():
            error = 'Invalid submission selected.'
        else:
            connection = get_db_connection()
            try:
                cursor = connection.cursor()
                cursor.execute(
                    """
                    UPDATE submissions
                    SET marks_obtained = %s, feedback = %s, status = %s
                    WHERE id = %s
                    """,
                    (
                        float(marks_obtained) if marks_obtained else None,
                        feedback or None,
                        status,
                        int(submission_id),
                    ),
                )
                connection.commit()
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    submissions = _fetch_assignment_submissions(assignment_id)
    return render_template(
        'assignments/assignment_submissions.html',
        assignment=assignment,
        submissions=submissions,
        error=error,
    )


@assignments_bp.route('/teacher/submissions/<int:submission_id>/download', methods=['GET'])
@login_required
@role_required('teacher')
def download_submission(submission_id):
    submission = _fetch_submission(submission_id)
    if not submission or submission['teacher_id'] != session['user_id']:
        abort(404)

    filename = os.path.basename(submission['file_path'])
    folder = _get_upload_folder()
    return send_from_directory(folder, filename, as_attachment=True)


@assignments_bp.route('/student', methods=['GET'])
@login_required
@role_required('student')
def student_assignments():
    assignments = _fetch_student_assignments(session['user_id'])
    return render_template('assignments/student_assignments.html', assignments=assignments)


@assignments_bp.route('/student/<int:assignment_id>/submit', methods=['POST'])
@login_required
@role_required('student')
def submit_assignment(assignment_id):
    assignment = _fetch_assignment(assignment_id)
    if not assignment:
        return redirect(url_for('assignments.student_assignments'))

    upload_file = request.files.get('submission_file')
    if not upload_file or not upload_file.filename:
        return redirect(url_for('assignments.student_assignments'))
    if not _allowed_submission_file(upload_file.filename):
        return redirect(url_for('assignments.student_assignments'))

    file_path = _save_submission(upload_file, f'submission_{assignment_id}_{session["user_id"]}')
    if not file_path:
        return redirect(url_for('assignments.student_assignments'))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO submissions (assignment_id, student_id, file_path, status)
            VALUES (%s, %s, %s, 'submitted')
            ON DUPLICATE KEY UPDATE file_path = VALUES(file_path), submitted_at = CURRENT_TIMESTAMP, status = 'submitted'
            """,
            (assignment_id, session['user_id'], file_path),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(url_for('assignments.student_assignments'))


@assignments_bp.route('/student/submissions/<int:submission_id>/download', methods=['GET'])
@login_required
@role_required('student')
def student_download_submission(submission_id):
    submission = _fetch_submission(submission_id)
    if not submission or submission['student_id'] != session['user_id']:
        abort(404)

    filename = os.path.basename(submission['file_path'])
    folder = _get_upload_folder()
    return send_from_directory(folder, filename, as_attachment=True)
