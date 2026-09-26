import hashlib
import os
import re
import time
from datetime import datetime
from io import BytesIO

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, send_from_directory, session, url_for
from mysql.connector import Error
from reportlab.lib.pagesizes import A4, landscape
from reportlab.pdfgen import canvas
from reportlab.lib.utils import ImageReader
try:
    from PIL import Image as PILImage
except Exception:
    PILImage = None
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.pdfmetrics import stringWidth
from werkzeug.utils import secure_filename

from database import close_db_connection, get_db_connection
from routes.auth import login_required, role_required
from services.note_summarizer import build_note_summary
from services import payments as payment_service

courses_bp = Blueprint("courses", __name__, url_prefix="/courses")

_YOUTUBE_ID_PATTERN = re.compile(
    r"(?:youtube\.com/(?:[^/]+/.+/|(?:v|e(?:mbed)?)/|.*[?&]v=)|youtu\.be/)([^\"&?/\s]{11})"
)


def _youtube_video_id(url):
    if not url:
        return None
    match = _YOUTUBE_ID_PATTERN.search(url)
    return match.group(1) if match else None


def _enrich_videos_with_embed_id(videos):
    for video in videos:
        video["youtube_embed_id"] = _youtube_video_id(video.get("youtube_url"))
    return videos


def _get_upload_folder():
    upload_folder = os.path.join(current_app.root_path, "static", "uploads")
    os.makedirs(upload_folder, exist_ok=True)
    return upload_folder


def _save_upload(file_storage, prefix):
    if not file_storage or not file_storage.filename:
        return None

    safe_name = secure_filename(file_storage.filename)
    if not safe_name:
        return None

    extension = os.path.splitext(safe_name)[1].lower()
    unique_name = f"{prefix}_{int(time.time())}_{safe_name}"
    upload_path = os.path.join(_get_upload_folder(), unique_name)
    file_storage.save(upload_path)

    return f"/static/uploads/{unique_name}", extension


def _allowed_note_file(filename):
    allowed_ext = {'.pdf', '.doc', '.docx', '.ppt', '.pptx'}
    if not filename:
        return False
    ext = os.path.splitext(filename)[1].lower()
    return ext in allowed_ext


def _is_enrolled(student_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT 1 FROM enrollments WHERE student_id = %s AND course_id = %s AND status IN ('active', 'completed')",
            (student_id, course_id),
        )
        return cursor.fetchone() is not None
    finally:
        close_db_connection(connection)


def _fetch_teachers():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, full_name, email
            FROM users
            WHERE role = 'teacher' AND status = 'active'
            ORDER BY full_name
            """
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _is_valid_teacher(teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT 1 FROM users WHERE id = %s AND role = 'teacher' AND status = 'active'",
            (teacher_id,),
        )
        return cursor.fetchone() is not None
    finally:
        close_db_connection(connection)


def _fetch_course_teachers(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT ct.teacher_id, ct.is_primary, ct.assigned_at,
                   u.full_name, u.email
            FROM course_teachers ct
            JOIN users u ON u.id = ct.teacher_id
            WHERE ct.course_id = %s
            ORDER BY ct.is_primary DESC, u.full_name ASC
            """,
            (course_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_available_teachers_for_course(course_id):
    all_teachers = _fetch_teachers()
    assigned_ids = {row["teacher_id"] for row in _fetch_course_teachers(course_id)}
    return [teacher for teacher in all_teachers if teacher["id"] not in assigned_ids]


def _set_primary_course_teacher(course_id, teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "UPDATE course_teachers SET is_primary = 0 WHERE course_id = %s",
            (course_id,),
        )
        cursor.execute(
            """
            UPDATE course_teachers
            SET is_primary = 1
            WHERE course_id = %s AND teacher_id = %s
            """,
            (course_id, teacher_id),
        )
        cursor.execute(
            "UPDATE courses SET instructor_id = %s WHERE id = %s",
            (teacher_id, course_id),
        )
        connection.commit()
    except Error:
        connection.rollback()
        raise
    finally:
        close_db_connection(connection)


def _add_course_teacher(course_id, teacher_id, set_primary=False):
    if not _is_valid_teacher(teacher_id):
        return False, "Selected user is not an active teacher."

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT 1 FROM course_teachers
            WHERE course_id = %s AND teacher_id = %s
            """,
            (course_id, teacher_id),
        )
        if cursor.fetchone():
            return False, "This teacher is already assigned to the course."

        cursor.execute(
            """
            SELECT COUNT(*) AS teacher_count
            FROM course_teachers
            WHERE course_id = %s
            """,
            (course_id,),
        )
        teacher_count = cursor.fetchone()["teacher_count"]
        is_primary = 1 if set_primary or teacher_count == 0 else 0

        cursor.execute(
            """
            INSERT INTO course_teachers (course_id, teacher_id, is_primary)
            VALUES (%s, %s, %s)
            """,
            (course_id, teacher_id, is_primary),
        )
        if is_primary:
            cursor.execute(
                "UPDATE courses SET instructor_id = %s WHERE id = %s",
                (teacher_id, course_id),
            )
        connection.commit()
        return True, None
    except Error as exc:
        connection.rollback()
        return False, str(exc)
    finally:
        close_db_connection(connection)


def _remove_course_teacher(course_id, teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT COUNT(*) AS teacher_count
            FROM course_teachers
            WHERE course_id = %s
            """,
            (course_id,),
        )
        if cursor.fetchone()["teacher_count"] <= 1:
            return False, "A course must have at least one assigned teacher."

        cursor.execute(
            """
            SELECT is_primary FROM course_teachers
            WHERE course_id = %s AND teacher_id = %s
            """,
            (course_id, teacher_id),
        )
        row = cursor.fetchone()
        if not row:
            return False, "Teacher is not assigned to this course."

        was_primary = row["is_primary"]
        cursor.execute(
            "DELETE FROM course_teachers WHERE course_id = %s AND teacher_id = %s",
            (course_id, teacher_id),
        )

        if was_primary:
            cursor.execute(
                """
                SELECT teacher_id FROM course_teachers
                WHERE course_id = %s
                ORDER BY assigned_at ASC
                LIMIT 1
                """,
                (course_id,),
            )
            next_teacher = cursor.fetchone()
            if next_teacher:
                cursor.execute(
                    "UPDATE course_teachers SET is_primary = 1 WHERE course_id = %s AND teacher_id = %s",
                    (course_id, next_teacher["teacher_id"]),
                )
                cursor.execute(
                    "UPDATE courses SET instructor_id = %s WHERE id = %s",
                    (next_teacher["teacher_id"], course_id),
                )

        connection.commit()
        return True, None
    except Error as exc:
        connection.rollback()
        return False, str(exc)
    finally:
        close_db_connection(connection)


def _sync_primary_teacher_on_course(course_id, teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO course_teachers (course_id, teacher_id, is_primary)
            VALUES (%s, %s, 1)
            ON DUPLICATE KEY UPDATE is_primary = 1
            """,
            (course_id, teacher_id),
        )
        cursor.execute(
            """
            UPDATE course_teachers
            SET is_primary = 0
            WHERE course_id = %s AND teacher_id != %s
            """,
            (course_id, teacher_id),
        )
        connection.commit()
    except Error:
        connection.rollback()
        raise
    finally:
        close_db_connection(connection)


def _fetch_course(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.title, c.description, c.category, c.status, c.thumbnail_url,
                   c.instructor_id, c.certificate_template_id, c.price, c.currency,
                   c.created_at, c.updated_at,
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


def _fetch_teacher_courses(teacher_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.title, c.description, c.category, c.status, c.thumbnail_url,
                   c.created_at, c.updated_at
            FROM courses c
            WHERE c.instructor_id = %s
            ORDER BY c.created_at DESC
            """,
            (teacher_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_course_subjects(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, course_id, title, description, created_at
            FROM subjects
            WHERE course_id = %s
            ORDER BY created_at ASC
            """,
            (course_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_chapters_for_subjects(subject_ids):
    if not subject_ids:
        return {}

    placeholders = ",".join(["%s"] * len(subject_ids))
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            f"""
            SELECT id, subject_id, title, description, chapter_order, created_at
            FROM chapters
            WHERE subject_id IN ({placeholders})
            ORDER BY chapter_order ASC, created_at ASC
            """,
            tuple(subject_ids),
        )
        chapters = cursor.fetchall()
        grouped = {}
        for chapter in chapters:
            grouped.setdefault(chapter["subject_id"], []).append(chapter)
        return grouped
    finally:
        close_db_connection(connection)


def _fetch_chapter_for_course(chapter_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT ch.id, ch.subject_id, ch.title, ch.description, ch.chapter_order, ch.created_at
            FROM chapters ch
            JOIN subjects s ON s.id = ch.subject_id
            WHERE ch.id = %s AND s.course_id = %s
            """,
            (chapter_id, course_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_chapter_notes(chapter_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, title, description, file_path, file_type, uploaded_at,
                   summary, summary_source, summary_generated_at, chapter_id
            FROM notes
            WHERE chapter_id = %s
            ORDER BY uploaded_at DESC
            """,
            (chapter_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_chapter_videos(chapter_id, active_only=False):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        active_clause = " AND is_active = 1" if active_only else ""
        cursor.execute(
            f"""
            SELECT id, title, description, youtube_url, duration_seconds, created_at, chapter_id
            FROM videos
            WHERE chapter_id = %s{active_clause}
            ORDER BY created_at ASC
            """,
            (chapter_id,),
        )
        return _enrich_videos_with_embed_id(cursor.fetchall())
    finally:
        close_db_connection(connection)


def _fetch_chapter_videos_for_student(chapter_id, student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT v.id, v.title, v.description, v.youtube_url, v.duration_seconds,
                   v.created_at, v.chapter_id,
                   COALESCE(vp.completed, 0) AS completed,
                   vp.completed_at
            FROM videos v
            LEFT JOIN video_progress vp
                ON vp.video_id = v.id AND vp.student_id = %s
            WHERE v.chapter_id = %s AND v.is_active = 1
            ORDER BY v.created_at ASC
            """,
            (student_id, chapter_id),
        )
        return _enrich_videos_with_embed_id(cursor.fetchall())
    finally:
        close_db_connection(connection)


def _fetch_chapter_video_analytics(chapter_id, course_id):
    total_students = _fetch_course_student_count(course_id)
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT v.id, v.title,
                   COUNT(DISTINCT CASE WHEN vp.completed = 1 THEN vp.student_id END) AS students_completed
            FROM videos v
            LEFT JOIN video_progress vp ON vp.video_id = v.id
            WHERE v.chapter_id = %s AND v.is_active = 1
            GROUP BY v.id, v.title
            ORDER BY v.created_at ASC
            """,
            (chapter_id,),
        )
        rows = cursor.fetchall()
        for row in rows:
            completed = int(row.get("students_completed") or 0)
            row["total_students"] = total_students
            row["completion_percentage"] = (
                round((completed / total_students) * 100, 1) if total_students else 0.0
            )
        return rows
    finally:
        close_db_connection(connection)


def _fetch_video_for_course(video_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT v.id, v.course_id, v.chapter_id, ch.subject_id
            FROM videos v
            LEFT JOIN chapters ch ON ch.id = v.chapter_id
            WHERE v.id = %s AND v.is_active = 1
            """,
            (video_id,),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _require_teacher_course(course_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return None
    return course


def _fetch_subject_for_course(subject_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, course_id, title, description, created_at
            FROM subjects
            WHERE id = %s AND course_id = %s
            """,
            (subject_id, course_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _teacher_subject_url(course_id, subject_id):
    return url_for("courses.teacher_subject_detail", course_id=course_id, subject_id=subject_id)


def _teacher_chapter_url(course_id, subject_id, chapter_id):
    return url_for(
        "courses.teacher_chapter_detail",
        course_id=course_id,
        subject_id=subject_id,
        chapter_id=chapter_id,
    )


def _build_teacher_course_context(course_id, error=None, success=None):
    course = _fetch_course(course_id)
    if not course:
        return None

    subjects = _fetch_course_subjects(course_id)
    subject_ids = [subject["id"] for subject in subjects]
    chapters_by_subject = _fetch_chapters_for_subjects(subject_ids)
    schedule_search = request.args.get("schedule_search", "").strip()
    schedule_date = request.args.get("schedule_date", "").strip()
    schedules = _fetch_course_schedules(
        course_id,
        search=schedule_search or None,
        class_date=schedule_date or None,
    )
    students = _fetch_course_students(course_id)
    all_notes = _fetch_course_notes(course_id)
    all_videos = _fetch_course_videos(course_id)

    return {
        "course": course,
        "subjects": subjects,
        "chapters_by_subject": chapters_by_subject,
        "schedules": schedules,
        "students": students,
        "subject_count": len(subjects),
        "chapter_count": sum(len(chapters_by_subject.get(subject["id"], [])) for subject in subjects),
        "schedule_count": len(schedules),
        "note_count": len(all_notes),
        "video_count": len(all_videos),
        "student_count": len(students),
        "schedule_search": schedule_search,
        "schedule_date": schedule_date,
        "error": error,
        "success": success,
    }


def _build_teacher_subject_context(course_id, subject_id, error=None, success=None):
    course = _fetch_course(course_id)
    subject = _fetch_subject_for_course(subject_id, course_id)
    if not course or not subject:
        return None

    chapters = _fetch_chapters_for_subjects([subject_id]).get(subject_id, [])
    return {
        "course": course,
        "subject": subject,
        "chapters": chapters,
        "error": error,
        "success": success,
    }


def _build_teacher_chapter_context(course_id, subject_id, chapter_id, error=None, success=None):
    course = _fetch_course(course_id)
    subject = _fetch_subject_for_course(subject_id, course_id)
    chapter = _fetch_chapter_for_course(chapter_id, course_id)
    if not course or not subject or not chapter or chapter["subject_id"] != subject_id:
        return None

    return {
        "course": course,
        "subject": subject,
        "chapter": chapter,
        "notes": _fetch_chapter_notes(chapter_id),
        "videos": _fetch_chapter_videos(chapter_id),
        "video_analytics": _fetch_chapter_video_analytics(chapter_id, course_id),
        "error": error,
        "success": success,
    }


def _build_student_subject_context(course_id, subject_id):
    course = _fetch_course(course_id)
    subject = _fetch_subject_for_course(subject_id, course_id)
    if not course or not subject:
        return None

    chapters = _fetch_chapters_for_subjects([subject_id]).get(subject_id, [])
    return {
        "course": course,
        "subject": subject,
        "chapters": chapters,
    }


def _build_student_chapter_context(course_id, subject_id, chapter_id):
    course = _fetch_course(course_id)
    subject = _fetch_subject_for_course(subject_id, course_id)
    chapter = _fetch_chapter_for_course(chapter_id, course_id)
    if not course or not subject or not chapter or chapter["subject_id"] != subject_id:
        return None

    student_id = session.get("user_id")
    return {
        "course": course,
        "subject": subject,
        "chapter": chapter,
        "notes": _fetch_chapter_notes(chapter_id),
        "videos": _fetch_chapter_videos_for_student(chapter_id, student_id),
    }


def _fetch_course_batches(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, course_id, name, start_date, end_date, status, created_at
            FROM batches
            WHERE course_id = %s
            ORDER BY created_at DESC
            """,
            (course_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_course_schedules(course_id, search=None, class_date=None):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        query = [
            "SELECT cs.id, cs.title, cs.class_date, cs.start_time, cs.end_time,",
            "       cs.location, cs.meeting_link, cs.description, b.id AS batch_id",
            "FROM class_schedules cs",
            "JOIN batches b ON b.id = cs.batch_id",
            "WHERE b.course_id = %s",
        ]
        params = [course_id]

        if search:
            query.append("AND (cs.title LIKE %s OR cs.description LIKE %s)")
            params.extend([f"%{search}%", f"%{search}%"])

        if class_date:
            query.append("AND cs.class_date = %s")
            params.append(class_date)

        query.append("ORDER BY cs.class_date ASC, cs.start_time ASC")
        cursor.execute("\n".join(query), tuple(params))
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_course_schedule(course_id, schedule_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT cs.id, cs.title, cs.class_date, cs.start_time, cs.end_time,
                   cs.location, cs.meeting_link, cs.description, b.id AS batch_id
            FROM class_schedules cs
            JOIN batches b ON b.id = cs.batch_id
            WHERE cs.id = %s AND b.course_id = %s
            """,
            (schedule_id, course_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _update_course_schedule(schedule_id, title, class_date, start_time, end_time, location, meeting_link, description):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            UPDATE class_schedules
            SET title = %s,
                class_date = %s,
                start_time = %s,
                end_time = %s,
                location = %s,
                meeting_link = %s,
                description = %s
            WHERE id = %s
            """,
            (
                title,
                class_date,
                start_time or None,
                end_time or None,
                location or None,
                meeting_link,
                description or None,
                schedule_id,
            ),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)


def _delete_course_schedule(schedule_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("DELETE FROM class_schedules WHERE id = %s", (schedule_id,))
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)


def _parse_optional_meeting_link(raw_value):
    value = (raw_value or "").strip()
    if not value:
        return None, None
    if not value.lower().startswith("https://"):
        return None, "Meeting link must be a valid HTTPS URL (e.g. Google Meet, Zoom, or Teams)."
    return value, None


def _get_or_create_schedule_batch(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id FROM batches WHERE course_id = %s ORDER BY id LIMIT 1",
            (course_id,),
        )
        batch = cursor.fetchone()
        if batch:
            return batch["id"]

        cursor.execute(
            """
            INSERT INTO batches (course_id, name, status)
            VALUES (%s, %s, %s)
            """,
            (course_id, "Default Schedule", "active"),
        )
        connection.commit()
        return cursor.lastrowid
    except Error:
        connection.rollback()
        raise
    finally:
        close_db_connection(connection)


def _save_thumbnail_upload(file_storage, course_id=None):
    if not file_storage or not file_storage.filename:
        return None

    safe_name = secure_filename(file_storage.filename)
    if not safe_name:
        return None

    prefix = f"course_{course_id}" if course_id else f"course"
    extension = os.path.splitext(safe_name)[1].lower()
    unique_name = f"{prefix}_{int(time.time())}_{safe_name}"
    upload_path = os.path.join(_get_upload_folder(), unique_name)
    file_storage.save(upload_path)
    return f"/static/uploads/{unique_name}"


def _fetch_admin_courses():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.title, c.description, c.category, c.status, c.thumbnail_url,
                   c.certificate_template_id,
                   ct.template_name AS certificate_template_name,
                   c.created_at, c.updated_at,
                   u.full_name AS instructor_name
            FROM courses c
            LEFT JOIN users u ON u.id = c.instructor_id
            LEFT JOIN certificate_templates ct ON ct.id = c.certificate_template_id
            ORDER BY c.created_at DESC
            """
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_certificate_templates():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, template_name FROM certificate_templates ORDER BY template_name ASC"
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_course_counts():
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'published' THEN 1 ELSE 0 END) AS active,
                SUM(CASE WHEN status = 'draft' THEN 1 ELSE 0 END) AS draft,
                SUM(CASE WHEN status = 'archived' THEN 1 ELSE 0 END) AS archived
            FROM courses
            """
        )
        row = cursor.fetchone()
        return {
            "total": row[0] or 0,
            "active": row[1] or 0,
            "draft": row[2] or 0,
            "archived": row[3] or 0,
        }
    finally:
        close_db_connection(connection)


def _fetch_course_categories():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT category AS name, COUNT(*) AS count
            FROM courses
            WHERE category IS NOT NULL AND category != ''
            GROUP BY category
            ORDER BY count DESC
            """
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_course_student_count(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM enrollments WHERE course_id = %s AND status = 'active'",
            (course_id,),
        )
        row = cursor.fetchone()
        return row[0] if row else 0
    finally:
        close_db_connection(connection)


def _fetch_course_assignments_count(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "SELECT COUNT(*) FROM assignments WHERE course_id = %s",
            (course_id,),
        )
        row = cursor.fetchone()
        return row[0] if row else 0
    finally:
        close_db_connection(connection)


def _fetch_recent_courses(search_term=None, category_filter=None, limit=8):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        query = [
            "SELECT c.id, c.title, c.description, c.category, c.status, c.thumbnail_url,",
            "       c.created_at, u.full_name AS instructor_name",
            "FROM courses c",
            "LEFT JOIN users u ON u.id = c.instructor_id",
            "WHERE 1 = 1",
        ]
        params = []

        if search_term:
            query.append("AND (c.title LIKE %s OR c.description LIKE %s)")
            params.extend([f"%{search_term}%", f"%{search_term}%"])
        if category_filter:
            query.append("AND c.category = %s")
            params.append(category_filter)

        query.append("ORDER BY c.created_at DESC")
        query.append("LIMIT %s")
        params.append(limit)

        cursor.execute("\n".join(query), tuple(params))
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_course_notes(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, title, description, file_path, file_type, uploaded_at,
                   summary, summary_source, summary_generated_at
            FROM notes
            WHERE course_id = %s
            ORDER BY uploaded_at DESC
            """,
            (course_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_note_by_id(note_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, course_id, chapter_id, title, description, file_path, file_type, uploaded_at,
                   summary, summary_source, summary_generated_at
            FROM notes
            WHERE id = %s
            """,
            (note_id,),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _fetch_course_videos(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, title, description, youtube_url, duration_seconds, created_at
            FROM videos
            WHERE course_id = %s
            ORDER BY created_at DESC
            """,
            (course_id,),
        )
        return _enrich_videos_with_embed_id(cursor.fetchall())
    finally:
        close_db_connection(connection)


def _fetch_available_courses(student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.title, c.description, c.category, c.thumbnail_url, c.status,
                   c.price, c.currency,
                   u.full_name AS instructor_name,
                   p.id AS pending_payment_id
            FROM courses c
            JOIN users u ON u.id = c.instructor_id
            LEFT JOIN payments p
                   ON p.course_id = c.id AND p.student_id = %s AND p.status = 'pending'
            WHERE c.status = 'published'
              AND c.id NOT IN (
                  SELECT course_id
                  FROM enrollments
                  WHERE student_id = %s
              )
            ORDER BY c.created_at DESC
            """,
            (student_id, student_id),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_enrolled_courses(student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.title, c.description, c.category, c.thumbnail_url, e.status,
                   e.enrolled_at, u.full_name AS instructor_name, c.price, c.currency
            FROM enrollments e
            JOIN courses c ON c.id = e.course_id
            JOIN users u ON u.id = c.instructor_id
            WHERE e.student_id = %s
            ORDER BY e.enrolled_at DESC
            """,
            (student_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_certificate_requests_for_student(student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, course_id, status, requested_at, reviewed_at, reviewed_by "
            "FROM certificate_requests WHERE student_id = %s",
            (student_id,),
        )
        requests = cursor.fetchall()
        return {row["course_id"]: row for row in requests}
    finally:
        close_db_connection(connection)


def _fetch_certificate_request(student_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, student_id, course_id, status, requested_at, reviewed_at, reviewed_by "
            "FROM certificate_requests WHERE student_id = %s AND course_id = %s",
            (student_id, course_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _certificate_request_exists(student_id, course_id):
    return _fetch_certificate_request(student_id, course_id) is not None


def _fetch_certificates_for_student(student_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.course_id, c.certificate_number, c.issue_date,
                   co.title AS course_title,
                   ct.template_name
            FROM certificates c
            JOIN courses co ON co.id = c.course_id
            LEFT JOIN certificate_templates ct ON ct.id = c.template_id
            WHERE c.student_id = %s
            ORDER BY c.issue_date DESC
            """,
            (student_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _fetch_certificate_for_student_course(student_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.course_id, c.certificate_number, c.issue_date,
                   ct.template_name,
                   co.title AS course_title,
                   u.full_name AS student_name,
                   c.student_id
            FROM certificates c
            JOIN courses co ON co.id = c.course_id
            JOIN users u ON u.id = c.student_id
            LEFT JOIN certificate_templates ct ON ct.id = c.template_id
            WHERE c.student_id = %s AND c.course_id = %s
            """,
            (student_id, course_id),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def _certificate_pdf_folder():
    folder = os.path.join(current_app.root_path, "uploads", "certificates")
    os.makedirs(folder, exist_ok=True)
    return folder


def _certificate_pdf_path(certificate_number):
    safe_name = secure_filename(f"{certificate_number}.pdf")
    return os.path.join(_certificate_pdf_folder(), safe_name)


def _generate_certificate_pdf(student_name, course_title, certificate_number, issue_date, template_filename=None, instructor_name=None):
    """Generate a professional A4 landscape certificate PDF.

    Uses designer settings stored in the certificate_templates table.
    """
    print(f"[CERT-PDF] Generating certificate PDF: {certificate_number} template={template_filename}")
    buffer = BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=landscape(A4))
    width, height = landscape(A4)

    template = None
    if template_filename:
        connection = get_db_connection()
        try:
            cursor = connection.cursor(dictionary=True)
            cursor.execute(
                "SELECT * FROM certificate_templates WHERE template_image = %s",
                (template_filename,),
            )
            template = cursor.fetchone()
        finally:
            close_db_connection(connection)

    background_filename = None
    logo_filename = None
    director_filename = None
    instructor_filename = None
    student_name_x = 400
    student_name_y = 350
    student_name_size = 28
    student_name_font_family = "Helvetica-Bold"
    student_name_color = "#111111"
    student_name_alignment = "center"
    course_name_x = 400
    course_name_y = 300
    course_name_size = 20
    course_name_font_family = "Helvetica"
    course_name_color = "#333333"
    course_name_alignment = "center"
    issue_date_x = 250
    issue_date_y = 180
    issue_date_font_size = 14
    issue_date_font_family = "Helvetica"
    issue_date_color = "#333333"
    issue_date_alignment = "center"
    certificate_number_x = 550
    certificate_number_y = 180
    certificate_number_font_size = 14
    certificate_number_font_family = "Helvetica"
    certificate_number_color = "#333333"
    certificate_number_alignment = "center"
    title_x = 400
    title_y = 500
    title_font_size = 22
    title_font_family = "Helvetica-Bold"
    title_color = "#222222"
    title_alignment = "center"
    logo_x = 100
    logo_y = 525
    director_signature_x = 230
    director_signature_y = 85
    instructor_signature_x = 620
    instructor_signature_y = 85
    logo_width = 120
    logo_height = 40
    director_signature_width = 150
    director_signature_height = 50
    instructor_signature_width = 150
    instructor_signature_height = 50
    show_logo = True
    show_issue_date = True
    show_certificate_number = True
    show_director_signature = True
    show_instructor_signature = True

    if template:
        background_filename = template.get("template_image") or template.get("background_image") or template_filename
        logo_filename = template.get("logo_image")
        director_filename = template.get("director_signature_image") or template.get("director_signature")
        instructor_filename = template.get("instructor_signature_image") or template.get("instructor_signature")
        student_name_x = template.get("student_name_x") if template.get("student_name_x") is not None else student_name_x
        student_name_y = template.get("student_name_y") if template.get("student_name_y") is not None else student_name_y
        student_name_size = template.get("student_name_size") if template.get("student_name_size") is not None else template.get("student_name_font_size") if template.get("student_name_font_size") is not None else student_name_size
        student_name_font_family = template.get("student_name_font_family") or student_name_font_family
        student_name_color = template.get("student_name_color") or student_name_color
        student_name_alignment = template.get("student_name_alignment") or student_name_alignment
        course_name_x = template.get("course_name_x") if template.get("course_name_x") is not None else course_name_x
        course_name_y = template.get("course_name_y") if template.get("course_name_y") is not None else course_name_y
        course_name_size = template.get("course_name_size") if template.get("course_name_size") is not None else template.get("course_name_font_size") if template.get("course_name_font_size") is not None else course_name_size
        course_name_font_family = template.get("course_name_font_family") or course_name_font_family
        course_name_color = template.get("course_name_color") or course_name_color
        course_name_alignment = template.get("course_name_alignment") or course_name_alignment
        issue_date_x = template.get("issue_date_x") if template.get("issue_date_x") is not None else issue_date_x
        issue_date_y = template.get("issue_date_y") if template.get("issue_date_y") is not None else issue_date_y
        issue_date_font_size = template.get("issue_date_font_size") if template.get("issue_date_font_size") is not None else issue_date_font_size
        issue_date_font_family = template.get("issue_date_font_family") or issue_date_font_family
        issue_date_color = template.get("issue_date_color") or issue_date_color
        issue_date_alignment = template.get("issue_date_alignment") or issue_date_alignment
        certificate_number_x = template.get("certificate_number_x") if template.get("certificate_number_x") is not None else certificate_number_x
        certificate_number_y = template.get("certificate_number_y") if template.get("certificate_number_y") is not None else certificate_number_y
        certificate_number_font_size = template.get("certificate_number_font_size") if template.get("certificate_number_font_size") is not None else certificate_number_font_size
        certificate_number_font_family = template.get("certificate_number_font_family") or certificate_number_font_family
        certificate_number_color = template.get("certificate_number_color") or certificate_number_color
        certificate_number_alignment = template.get("certificate_number_alignment") or certificate_number_alignment
        title_x = template.get("title_x") if template.get("title_x") is not None else title_x
        title_y = template.get("title_y") if template.get("title_y") is not None else title_y
        title_font_size = template.get("title_font_size") if template.get("title_font_size") is not None else title_font_size
        title_font_family = template.get("title_font_family") or title_font_family
        title_color = template.get("title_color") or title_color
        title_alignment = template.get("title_alignment") or title_alignment
        logo_x = template.get("logo_x") if template.get("logo_x") is not None else logo_x
        logo_y = template.get("logo_y") if template.get("logo_y") is not None else logo_y
        logo_width = template.get("logo_width") if template.get("logo_width") is not None else logo_width
        logo_height = template.get("logo_height") if template.get("logo_height") is not None else logo_height
        director_signature_x = template.get("director_signature_x") if template.get("director_signature_x") is not None else director_signature_x
        director_signature_y = template.get("director_signature_y") if template.get("director_signature_y") is not None else director_signature_y
        director_signature_width = template.get("director_signature_width") if template.get("director_signature_width") is not None else director_signature_width
        director_signature_height = template.get("director_signature_height") if template.get("director_signature_height") is not None else director_signature_height
        instructor_signature_x = template.get("instructor_signature_x") if template.get("instructor_signature_x") is not None else instructor_signature_x
        instructor_signature_y = template.get("instructor_signature_y") if template.get("instructor_signature_y") is not None else instructor_signature_y
        instructor_signature_width = template.get("instructor_signature_width") if template.get("instructor_signature_width") is not None else instructor_signature_width
        instructor_signature_height = template.get("instructor_signature_height") if template.get("instructor_signature_height") is not None else instructor_signature_height
        show_logo = bool(template.get("show_logo")) if template.get("show_logo") is not None else show_logo
        show_issue_date = bool(template.get("show_issue_date")) if template.get("show_issue_date") is not None else show_issue_date
        show_certificate_number = bool(template.get("show_certificate_number")) if template.get("show_certificate_number") is not None else show_certificate_number
        show_director_signature = bool(template.get("show_director_signature")) if template.get("show_director_signature") is not None else show_director_signature
        show_instructor_signature = bool(template.get("show_instructor_signature")) if template.get("show_instructor_signature") is not None else show_instructor_signature

    current_app.logger.debug(
        "Certificate PDF coordinates: student_name=(%s,%s,size=%s), course_name=(%s,%s,size=%s), issue_date=(%s,%s), certificate_number=(%s,%s), title=(%s,%s)",
        student_name_x,
        student_name_y,
        student_name_size,
        course_name_x,
        course_name_y,
        course_name_size,
        issue_date_x,
        issue_date_y,
        certificate_number_x,
        certificate_number_y,
        title_x,
        title_y,
    )
    current_app.logger.debug(
        "Certificate PDF images: background=%s, logo=%s, director_signature=%s, instructor_signature=%s, fallback_template=%s",
        background_filename,
        logo_filename,
        director_filename,
        instructor_filename,
        template_filename,
    )

    def designer_to_pdf_y(y, element_height=0, element_name=None):
        pdf_y = height - y - element_height
        if element_name:
            print("DESIGNER:", element_name, "x", None, "y", y)
            print("PDF:", element_name, "x", None, "y", pdf_y)
        else:
            print("DESIGNER:", "y", y, "element_height", element_height)
            print("PDF:", "y", pdf_y)
        return pdf_y

    def _draw_image(filename, x, y, width=None, height=None, preserve_aspect=True):
        if not filename:
            return False
        image_path = os.path.join(current_app.root_path, "static", "uploads", "certificate_templates", filename)
        if not os.path.exists(image_path):
            current_app.logger.debug("Certificate PDF image missing: %s", image_path)
            return False
        print("DRAW IMAGE:", filename, x, y, width, height)
        try:
            img = ImageReader(image_path)
            kwargs = {"preserveAspectRatio": preserve_aspect, "mask": 'auto'} if preserve_aspect else {}
            pdf_y = designer_to_pdf_y(y, height or 0, element_name=filename)
            if width is None and height is None:
                pdf.drawImage(img, x, pdf_y, **kwargs)
            else:
                pdf.drawImage(img, x, pdf_y, width=width, height=height, **kwargs)
            return True
        except Exception as exc:
            current_app.logger.exception("Unable to draw certificate PDF image %s: %s", image_path, exc)
            return False

    if background_filename:
        _draw_image(background_filename, 0, 0, width=width, height=height, preserve_aspect=False)
    else:
        pdf.setStrokeColorRGB(0.2, 0.2, 0.2)
        pdf.setLineWidth(4)
        pdf.rect(20, 20, width - 40, height - 40)
        pdf.setLineWidth(1)
        pdf.rect(40, 40, width - 80, height - 80)

    logo_drawn = False
    if show_logo:
        if logo_filename:
            logo_drawn = _draw_image(logo_filename, logo_x, logo_y, width=logo_width, height=logo_height)
        if not logo_drawn:
            logo_path = os.path.join(current_app.root_path, "static", "images", "logo.png")
            if os.path.exists(logo_path):
                try:
                    logo = ImageReader(logo_path)
                    pdf_y = designer_to_pdf_y(logo_y, logo_height)
                    print("DESIGNER:", "logo", logo_x, logo_y)
                    print("PDF:", "logo", logo_x, pdf_y)
                    pdf.drawImage(logo, logo_x, pdf_y, width=logo_width, height=logo_height, preserveAspectRatio=True, mask='auto')
                except Exception:
                    pass
    else:
        logo_drawn = True


    def _parse_hex_color(color_value, fallback=(0, 0, 0)):
        if not color_value:
            return fallback
        value = color_value.strip()
        if value.startswith("#"):
            value = value[1:]
        if len(value) == 3:
            value = ''.join(ch * 2 for ch in value)
        if len(value) != 6:
            return fallback
        try:
            return tuple(int(value[i:i + 2], 16) / 255.0 for i in (0, 2, 4))
        except ValueError:
            return fallback

    def _draw_text(text, x, y, font_name, font_size, alignment, color):
        pdf.setFillColorRGB(*_parse_hex_color(color, text_color))
        pdf.setFont(font_name, font_size)
        pdf_y = designer_to_pdf_y(y, font_size)
        print("DESIGNER:", text, x, y)
        print("PDF:", text, x, pdf_y)
        if alignment == "left":
            pdf.drawString(x, pdf_y, text)
        elif alignment == "right":
            pdf.drawRightString(x, pdf_y, text)
        else:
            pdf.drawCentredString(x, pdf_y, text)

    text_color = (0, 0, 0)
    if not template:
        text_color = (0, 0, 0)
    else:
        text_color = _parse_hex_color(title_color, text_color)

    if background_filename and PILImage is not None:
        template_path = os.path.join(current_app.root_path, "static", "uploads", "certificate_templates", background_filename)
        if os.path.exists(template_path):
            try:
                img = PILImage.open(template_path).convert("RGB")
                img = img.resize((50, 50))
                pixels = list(img.getdata())
                lum = sum((0.2126 * r + 0.7152 * g + 0.0722 * b) for (r, g, b) in pixels) / len(pixels)
                if lum < 120:
                    text_color = (1, 1, 1)
            except Exception:
                pass

    render_title = True
    if template:
        if template.get("template_image") or template.get("background_image"):
            render_title = template.get("render_title", False)
        else:
            render_title = template.get("render_title", True)

    if render_title:
        _draw_text("CERTIFICATE OF COMPLETION", title_x, title_y, title_font_family, title_font_size, title_alignment, title_color)
    _draw_text(student_name, student_name_x, student_name_y, student_name_font_family, student_name_size, student_name_alignment, student_name_color)
    _draw_text(course_title, course_name_x, course_name_y, course_name_font_family, course_name_size, course_name_alignment, course_name_color)
    if show_issue_date:
        _draw_text(f"Issue Date: {issue_date}", issue_date_x, issue_date_y, issue_date_font_family, issue_date_font_size, issue_date_alignment, issue_date_color)
    if show_certificate_number:
        _draw_text(f"Certificate Number: {certificate_number}", certificate_number_x, certificate_number_y, certificate_number_font_family, certificate_number_font_size, certificate_number_alignment, certificate_number_color)

    if show_director_signature and director_filename:
        _draw_image(director_filename, director_signature_x, director_signature_y, width=director_signature_width, height=director_signature_height)
        pdf.setFont("Helvetica", 10)
        label_y = designer_to_pdf_y(director_signature_y - 10, 10)
        print("DESIGNER:", "Director label", director_signature_x + director_signature_width / 2, director_signature_y - 10)
        print("PDF:", "Director label", director_signature_x + director_signature_width / 2, label_y)
        pdf.drawCentredString(director_signature_x + director_signature_width / 2, label_y, "Director")

    if show_instructor_signature and instructor_filename:
        _draw_image(instructor_filename, instructor_signature_x, instructor_signature_y, width=instructor_signature_width, height=instructor_signature_height)
        pdf.setFont("Helvetica", 10)
        label_y = designer_to_pdf_y(instructor_signature_y - 10, 10)
        print("DESIGNER:", "Instructor label", instructor_signature_x + instructor_signature_width / 2, instructor_signature_y - 10)
        print("PDF:", "Instructor label", instructor_signature_x + instructor_signature_width / 2, label_y)
        pdf.drawCentredString(instructor_signature_x + instructor_signature_width / 2, label_y, instructor_name or "Instructor")

    pdf.showPage()
    pdf.save()

    buffer.seek(0)
    return buffer

    # Course title - auto-scale
    course_max_width = width - 200
    course_size = 22
    while course_size > 10 and stringWidth(course_title, "Helvetica-Bold", course_size) > course_max_width:
        course_size -= 1
    pdf.setFont("Helvetica-Bold", course_size)
    y_course = y_name - 50
    pdf.drawCentredString(width / 2, y_course, course_title)

    # Issue date and certificate number
    pdf.setFont("Helvetica", 12)
    y_meta = y_course - 40
    pdf.drawCentredString(width / 2, y_meta, f"Issue Date: {issue_date}")
    pdf.drawCentredString(width / 2, y_meta - 20, f"Certificate Number: {certificate_number}")

    # Signature placeholders at bottom
    sig_width = 220
    sig_height = 0
    left_x = width * 0.2 - sig_width / 2
    right_x = width * 0.8 - sig_width / 2
    sig_y = 80
    # draw lines
    pdf.setLineWidth(1)
    pdf.setStrokeColorRGB(*line_color)
    pdf.line(left_x, sig_y + 20, left_x + sig_width, sig_y + 20)
    pdf.line(right_x, sig_y + 20, right_x + sig_width, sig_y + 20)
    pdf.setFont("Helvetica", 10)
    pdf.drawCentredString(left_x + sig_width / 2, sig_y + 5, instructor_name or "Instructor")
    pdf.drawCentredString(right_x + sig_width / 2, sig_y + 5, "Director")

    pdf.setFont("Helvetica-Oblique", 9)
    pdf.drawCentredString(width / 2, 40, "This certificate is issued by the Digital Learning Platform.")

    pdf.showPage()
    pdf.save()

    buffer.seek(0)
    return buffer


def _fetch_course_assignment_progress(student_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT COUNT(*) AS total_assignments,
                   COALESCE(SUM(s.status IN ('submitted', 'reviewed', 'graded')), 0) AS submitted_assignments
            FROM assignments a
            JOIN enrollments e ON e.course_id = a.course_id AND e.student_id = %s
            LEFT JOIN submissions s ON s.assignment_id = a.id AND s.student_id = e.student_id
            WHERE e.course_id = %s AND e.student_id = %s AND e.status != 'dropped'
            """,
            (student_id, course_id, student_id),
        )
        row = cursor.fetchone()
        total_assignments = row["total_assignments"] or 0
        submitted_assignments = row["submitted_assignments"] or 0
        completion_pct = round((submitted_assignments / total_assignments) * 100, 2) if total_assignments else 0.0
        return {
            "assignment_percentage": float(completion_pct),
            "total_assignments": int(total_assignments),
            "submitted_assignments": int(submitted_assignments),
            "all_assignments_submitted": bool(total_assignments > 0 and submitted_assignments >= total_assignments),
        }
    finally:
        close_db_connection(connection)


def _fetch_course_attendance_progress(student_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT COUNT(*) AS total_records,
                   COALESCE(SUM(a.status IN ('present', 'late')), 0) AS attended_records
            FROM attendance a
            WHERE a.student_id = %s AND a.course_id = %s
            """,
            (student_id, course_id),
        )
        row = cursor.fetchone()
        total_records = row["total_records"] or 0
        attended_records = row["attended_records"] or 0
        attendance_pct = round((attended_records / total_records) * 100, 2) if total_records else 0.0
        return {
            "attendance_percentage": float(attendance_pct),
            "attendance_total_classes": int(total_records),
            "attendance_present_count": int(attended_records),
        }
    finally:
        close_db_connection(connection)


def _fetch_course_exam_progress(student_id, course_id):
    """Fetch exam scores (used for grades and results display, not eligibility)."""
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT COALESCE(SUM(obtained_marks), 0) AS obtained_marks,
                   COALESCE(SUM(total_marks), 0) AS total_marks,
                   COUNT(*) AS exam_count
            FROM results
            WHERE student_id = %s AND course_id = %s
            """,
            (student_id, course_id),
        )
        row = cursor.fetchone()
        obtained_marks = row["obtained_marks"] or 0.0
        total_marks = row["total_marks"] or 0.0
        exam_pct = round((obtained_marks / total_marks) * 100, 2) if total_marks else 0.0
        # Ensure returned percentage is a Python float (avoid Decimal from DB)
        return {
            "exam_percentage": float(exam_pct),
            "exam_count": int(row["exam_count"] or 0),
        }
    finally:
        close_db_connection(connection)


def _fetch_course_exam_completion(student_id, course_id):
    """Fetch exam completion status (used for certificate eligibility)."""
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        # Total exams in the course
        cursor.execute(
            """
            SELECT COUNT(*) AS total_exams
            FROM exams
            WHERE course_id = %s
            """,
            (course_id,),
        )
        total_row = cursor.fetchone()
        total_exams = total_row["total_exams"] or 0

        # Exams submitted by student
        cursor.execute(
            """
            SELECT COUNT(DISTINCT ea.exam_id) AS submitted_exams
            FROM exam_attempts ea
            JOIN exams e ON e.id = ea.exam_id
            WHERE ea.student_id = %s AND e.course_id = %s AND ea.status = 'submitted'
            """,
            (student_id, course_id),
        )
        submitted_row = cursor.fetchone()
        submitted_exams = submitted_row["submitted_exams"] or 0

        # Calculate completion percentage
        completion_pct = round((submitted_exams / total_exams) * 100, 2) if total_exams else 100.0
        # Return Python types
        return {
            "total_exams": int(total_exams),
            "submitted_exams": int(submitted_exams),
            "exam_completion_percentage": float(completion_pct),
        }
    finally:
        close_db_connection(connection)


def _set_enrollment_completed(student_id, course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            UPDATE enrollments
            SET status = 'completed'
            WHERE student_id = %s AND course_id = %s AND status = 'active'
            """,
            (student_id, course_id),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)


def _calculate_course_progress(student_id, course_id):
    assignment_data = _fetch_course_assignment_progress(student_id, course_id)
    attendance_data = _fetch_course_attendance_progress(student_id, course_id)
    exam_data = _fetch_course_exam_progress(student_id, course_id)
    exam_completion_data = _fetch_course_exam_completion(student_id, course_id)

    # Calculate overall progress (for display only, not eligibility)
    final_percentage = round(
        float(assignment_data["assignment_percentage"]) * 0.4
        + float(attendance_data["attendance_percentage"]) * 0.3
        + float(exam_data["exam_percentage"]) * 0.3,
        2,
    )
    
    if final_percentage >= 100:
        _set_enrollment_completed(student_id, course_id)
        completion_status = "Completed"
    else:
        completion_status = "In progress"

    # Certificate eligibility: completion-based (not score-based)
    certificate_eligible = (
        attendance_data["attendance_percentage"] >= 75.0
        and assignment_data["all_assignments_submitted"]
        and exam_completion_data["exam_completion_percentage"] == 100.0
    )
    
    completion_date = datetime.utcnow().strftime("%B %d, %Y")
    certificate_id = _generate_certificate_id(student_id, course_id, completion_date)

    return {
        "assignment_percentage": assignment_data["assignment_percentage"],
        "total_assignments": assignment_data["total_assignments"],
        "submitted_assignments": assignment_data["submitted_assignments"],
        "all_assignments_submitted": assignment_data["all_assignments_submitted"],
        "attendance_percentage": attendance_data["attendance_percentage"],
        "exam_percentage": exam_data["exam_percentage"],
        "total_exams": exam_completion_data["total_exams"],
        "submitted_exams": exam_completion_data["submitted_exams"],
        "exam_completion_percentage": exam_completion_data["exam_completion_percentage"],
        "progress_percentage": min(final_percentage, 100.0),
        "completion_status": completion_status,
        "certificate_eligible": certificate_eligible,
        "certificate_id": certificate_id,
        "completion_date": completion_date,
    }


def _fetch_enrolled_courses_with_progress(student_id):
    courses = _fetch_enrolled_courses(student_id)
    for course in courses:
        progress = _calculate_course_progress(student_id, course["id"])
        course.update(progress)
        if progress["progress_percentage"] >= 100:
            course["status"] = "completed"
            course["completion_status"] = "Completed"
        else:
            course["completion_status"] = course.get("status", "active").title().replace("_", " ")
    return courses


def _fetch_recommended_courses(student_id, limit=4):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT DISTINCT c.category
            FROM courses c
            JOIN enrollments e ON e.course_id = c.id
            WHERE e.student_id = %s AND e.status IN ('active', 'completed')
              AND c.category IS NOT NULL
            """,
            (student_id,),
        )
        categories = [row["category"] for row in cursor.fetchall() if row["category"]]

        excluded_course_ids = []
        cursor.execute(
            """
            SELECT course_id
            FROM enrollments
            WHERE student_id = %s
            """,
            (student_id,),
        )
        excluded_course_ids = [row["course_id"] for row in cursor.fetchall()]

        if categories:
            placeholders = ",".join(["%s"] * len(categories))
            query = f"""
                SELECT c.id, c.title, c.category, c.description, c.thumbnail_url,
                       u.full_name AS instructor_name
                FROM courses c
                JOIN users u ON u.id = c.instructor_id
                WHERE c.status = 'published'
                  AND c.id NOT IN ({','.join(['%s'] * len(excluded_course_ids))})
                  AND c.category IN ({placeholders})
                ORDER BY c.created_at DESC
                LIMIT %s
            """
            params = excluded_course_ids + categories + [limit]
            cursor.execute(query, tuple(params))
            recommendations = cursor.fetchall()
            if recommendations:
                return recommendations

        fallback_query = """
            SELECT c.id, c.title, c.category, c.description, c.thumbnail_url,
                   u.full_name AS instructor_name
            FROM courses c
            JOIN users u ON u.id = c.instructor_id
            WHERE c.status = 'published'
              AND c.id NOT IN (%s)
            ORDER BY c.created_at DESC
            LIMIT %s
        """ % (",".join(["%s"] * len(excluded_course_ids)), "%s")
        params = excluded_course_ids + [limit]
        cursor.execute(fallback_query, tuple(params))
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _generate_certificate_id(student_id, course_id, completion_date):
    digest = hashlib.sha1(f"{student_id}-{course_id}-{completion_date}".encode()).hexdigest()[:10].upper()
    date_key = datetime.utcnow().strftime("%Y%m%d")
    return f"CERT-{date_key}-{digest}"


def _fetch_all_enrollments():
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT e.id AS enrollment_id,
                   c.id AS course_id,
                   c.title AS course_title,
                   u_student.full_name AS student_name,
                   u_student.email AS student_email,
                   u_teacher.full_name AS teacher_name,
                   e.status,
                   e.enrolled_at,
                   p.id AS payment_id,
                   p.amount AS paid_amount,
                   p.currency AS paid_currency,
                   p.utr_number AS paid_utr
            FROM enrollments e
            JOIN courses c ON c.id = e.course_id
            JOIN users u_student ON u_student.id = e.student_id
            LEFT JOIN users u_teacher ON u_teacher.id = c.instructor_id
            LEFT JOIN payments p ON p.id = (
                SELECT MAX(p2.id) FROM payments p2
                WHERE p2.student_id = e.student_id AND p2.course_id = e.course_id AND p2.status = 'approved'
            )
            ORDER BY e.enrolled_at DESC
            """,
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


def _validate_course_data(title, description, category, status, thumbnail_url):
    if not title or not description:
        return "Course title and description are required."

    if status not in {"draft", "published", "archived"}:
        return "Please select a valid course status."

    return None


def _parse_course_pricing(form):
    """Server-side price/currency validation for admin course forms. Returns (price, currency, error)."""
    price, error = payment_service.parse_price(form.get("price", ""))
    if error:
        return None, None, error
    currency, error = payment_service.parse_currency(form.get("currency", payment_service.DEFAULT_CURRENCY))
    if error:
        return None, None, error
    return price, currency, None


@courses_bp.route("/admin", methods=["GET"])
@login_required
@role_required("admin")
def admin_courses():
    search = request.args.get("search", "").strip()
    category_filter = request.args.get("category", "").strip()
    stats = _fetch_course_counts()
    categories = _fetch_course_categories()
    recent_courses = _fetch_recent_courses(search, category_filter)
    return render_template(
        "courses/admin_dashboard.html",
        stats=stats,
        categories=categories,
        recent_courses=recent_courses,
        search=search,
        category_filter=category_filter,
    )


@courses_bp.route("/admin/courses", methods=["GET"])
@login_required
@role_required("admin")
def admin_course_list():
    courses = _fetch_admin_courses()
    return render_template("courses/admin_course_list.html", courses=courses)


@courses_bp.route("/admin/<int:course_id>", methods=["GET"])
@login_required
@role_required("admin")
def admin_course_detail(course_id):
    course = _fetch_course(course_id)
    if not course:
        return redirect(url_for("courses.admin_course_list"))

    subjects = _fetch_course_subjects(course_id)
    subject_ids = [subject["id"] for subject in subjects]
    chapters_by_subject = _fetch_chapters_for_subjects(subject_ids)
    schedules = _fetch_course_schedules(course_id)
    students = _fetch_course_students(course_id)
    course_teachers = _fetch_course_teachers(course_id)
    available_teachers = _fetch_available_teachers_for_course(course_id)
    notes = _fetch_course_notes(course_id)
    videos = _fetch_course_videos(course_id)
    student_count = _fetch_course_student_count(course_id)
    assignment_count = _fetch_course_assignments_count(course_id)
    chapter_count = sum(len(chapters) for chapters in chapters_by_subject.values())

    return render_template(
        "courses/admin_course_detail.html",
        course=course,
        subjects=subjects,
        chapters_by_subject=chapters_by_subject,
        schedules=schedules,
        students=students,
        course_teachers=course_teachers,
        available_teachers=available_teachers,
        notes=notes,
        videos=videos,
        student_count=student_count,
        assignment_count=assignment_count,
        chapter_count=chapter_count,
    )


@courses_bp.route("/admin/create", methods=["GET", "POST"])
@login_required
@role_required("admin")
def create_course():
    teachers = _fetch_teachers()

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "").strip()
        status = request.form.get("status", "draft").strip()
        thumbnail_url = request.form.get("thumbnail_url", "").strip()
        instructor_id = request.form.get("instructor_id", "").strip()
        certificate_template_id = request.form.get("certificate_template_id", "").strip()

        error = _validate_course_data(title, description, category, status, thumbnail_url)
        price, currency, pricing_error = _parse_course_pricing(request.form)
        error = error or pricing_error
        if error:
            return render_template(
                "courses/course_form.html",
                course=None,
                teachers=teachers,
                certificate_templates=_fetch_certificate_templates(),
                error=error,
                action_url=url_for("courses.create_course"),
                form_title="Create Course",
                submit_label="Create Course",
            )

        if not instructor_id:
            return render_template(
                "courses/course_form.html",
                course=None,
                teachers=teachers,
                certificate_templates=_fetch_certificate_templates(),
                error="Please select a teacher for this course.",
                action_url=url_for("courses.create_course"),
                form_title="Create Course",
                submit_label="Create Course",
            )

        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                INSERT INTO courses (title, description, category, instructor_id, thumbnail_url, certificate_template_id, price, currency, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    title,
                    description,
                    category or None,
                    int(instructor_id),
                    thumbnail_url or None,
                    int(certificate_template_id) if certificate_template_id else None,
                    price,
                    currency,
                    status,
                ),
            )
            new_course_id = cursor.lastrowid
            connection.commit()
            _sync_primary_teacher_on_course(new_course_id, int(instructor_id))
            return redirect(url_for("courses.admin_courses"))
        except Error as exc:
            connection.rollback()
            return render_template(
                "courses/course_form.html",
                course=None,
                teachers=teachers,
                error=str(exc),
                action_url=url_for("courses.create_course"),
                form_title="Create Course",
                submit_label="Create Course",
            )
        finally:
            close_db_connection(connection)

    return render_template(
        "courses/course_form.html",
        course=None,
        teachers=teachers,
        certificate_templates=_fetch_certificate_templates(),
        error=None,
        action_url=url_for("courses.create_course"),
        form_title="Create Course",
        submit_label="Create Course",
    )


@courses_bp.route("/admin/<int:course_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("admin")
def edit_course(course_id):
    course = _fetch_course(course_id)
    teachers = _fetch_teachers()

    if not course:
        return redirect(url_for("courses.admin_courses"))

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "").strip()
        status = request.form.get("status", "draft").strip()
        thumbnail_url = request.form.get("thumbnail_url", "").strip()
        instructor_id = request.form.get("instructor_id", "").strip()
        certificate_template_id = request.form.get("certificate_template_id", "").strip()

        error = _validate_course_data(title, description, category, status, thumbnail_url)
        price, currency, pricing_error = _parse_course_pricing(request.form)
        error = error or pricing_error
        if error:
            return render_template(
                "courses/course_form.html",
                course=course,
                teachers=teachers,
                certificate_templates=_fetch_certificate_templates(),
                error=error,
                action_url=url_for("courses.edit_course", course_id=course_id),
                form_title="Edit Course",
                submit_label="Update Course",
            )

        if not instructor_id:
            return render_template(
                "courses/course_form.html",
                course=course,
                teachers=teachers,
                certificate_templates=_fetch_certificate_templates(),
                error="Please select a teacher for this course.",
                action_url=url_for("courses.edit_course", course_id=course_id),
                form_title="Edit Course",
                submit_label="Update Course",
            )

        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE courses
                SET title = %s,
                    description = %s,
                    category = %s,
                    thumbnail_url = %s,
                    certificate_template_id = %s,
                    price = %s,
                    currency = %s,
                    status = %s,
                    instructor_id = %s
                WHERE id = %s
                """,
                (
                    title,
                    description,
                    category or None,
                    thumbnail_url or None,
                    int(certificate_template_id) if certificate_template_id else None,
                    price,
                    currency,
                    status,
                    int(instructor_id),
                    course_id,
                ),
            )
            connection.commit()
            _sync_primary_teacher_on_course(course_id, int(instructor_id))
            return redirect(url_for("courses.admin_courses"))
        except Error as exc:
            connection.rollback()
            return render_template(
                "courses/course_form.html",
                course=course,
                teachers=teachers,
                error=str(exc),
                action_url=url_for("courses.edit_course", course_id=course_id),
                form_title="Edit Course",
                submit_label="Update Course",
            )
        finally:
            close_db_connection(connection)

    return render_template(
        "courses/course_form.html",
        course=course,
        teachers=teachers,
        certificate_templates=_fetch_certificate_templates(),
        error=None,
        action_url=url_for("courses.edit_course", course_id=course_id),
        form_title="Edit Course",
        submit_label="Update Course",
    )


@courses_bp.route("/admin/<int:course_id>/delete", methods=["POST"])
@login_required
@role_required("admin")
def delete_course(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("DELETE FROM courses WHERE id = %s", (course_id,))
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(url_for("courses.admin_courses"))


@courses_bp.route("/admin/<int:course_id>/assign-teacher", methods=["GET", "POST"])
@login_required
@role_required("admin")
def assign_teacher(course_id):
    course = _fetch_course(course_id)

    if not course:
        return redirect(url_for("courses.admin_courses"))

    course_teachers = _fetch_course_teachers(course_id)
    available_teachers = _fetch_available_teachers_for_course(course_id)

    if request.method == "POST":
        action = request.form.get("action", "add").strip()
        teacher_id_raw = request.form.get("teacher_id", "").strip()

        if action == "set_primary":
            if not teacher_id_raw:
                flash("Please select a teacher to set as primary.", "danger")
            else:
                teacher_id = int(teacher_id_raw)
                if any(row["teacher_id"] == teacher_id for row in course_teachers):
                    _set_primary_course_teacher(course_id, teacher_id)
                    flash("Primary instructor updated.", "success")
                else:
                    flash("Teacher must be assigned to the course first.", "danger")
            return redirect(url_for("courses.assign_teacher", course_id=course_id))

        if not teacher_id_raw:
            return render_template(
                "courses/assign_teacher.html",
                course=course,
                course_teachers=course_teachers,
                available_teachers=available_teachers,
                error="Please select a teacher.",
            )

        success, error = _add_course_teacher(course_id, int(teacher_id_raw))
        if success:
            flash("Teacher assigned to the course.", "success")
            return redirect(url_for("courses.admin_course_detail", course_id=course_id))

        return render_template(
            "courses/assign_teacher.html",
            course=course,
            course_teachers=course_teachers,
            available_teachers=available_teachers,
            error=error,
        )

    return render_template(
        "courses/assign_teacher.html",
        course=course,
        course_teachers=course_teachers,
        available_teachers=available_teachers,
        error=None,
    )


@courses_bp.route("/admin/<int:course_id>/teachers/add", methods=["POST"])
@login_required
@role_required("admin")
def admin_add_course_teacher(course_id):
    course = _fetch_course(course_id)
    if not course:
        return redirect(url_for("courses.admin_course_list"))

    teacher_id_raw = request.form.get("teacher_id", "").strip()
    if not teacher_id_raw:
        flash("Please select a teacher.", "danger")
        return redirect(url_for("courses.admin_course_detail", course_id=course_id))

    success, error = _add_course_teacher(course_id, int(teacher_id_raw))
    if success:
        flash("Teacher assigned to the course.", "success")
    else:
        flash(error or "Could not assign teacher.", "danger")

    return redirect(url_for("courses.admin_course_detail", course_id=course_id))


@courses_bp.route("/admin/<int:course_id>/teachers/<int:teacher_id>/remove", methods=["POST"])
@login_required
@role_required("admin")
def admin_remove_course_teacher(course_id, teacher_id):
    course = _fetch_course(course_id)
    if not course:
        return redirect(url_for("courses.admin_course_list"))

    success, error = _remove_course_teacher(course_id, teacher_id)
    if success:
        flash("Teacher removed from the course.", "success")
    else:
        flash(error or "Could not remove teacher.", "danger")

    redirect_to = request.form.get("redirect_to", "").strip()
    if redirect_to == "assign_teacher":
        return redirect(url_for("courses.assign_teacher", course_id=course_id))
    return redirect(url_for("courses.admin_course_detail", course_id=course_id))


@courses_bp.route("/admin/<int:course_id>/students/<int:student_id>/remove", methods=["POST"])
@login_required
@role_required("admin")
def admin_remove_course_student(course_id, student_id):
    course = _fetch_course(course_id)
    if not course:
        return redirect(url_for("courses.admin_course_list"))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "DELETE FROM enrollments WHERE course_id = %s AND student_id = %s",
            (course_id, student_id),
        )
        if cursor.rowcount:
            connection.commit()
            flash("Student removed from the course. Course access has been revoked.", "success")
        else:
            flash("Student is not enrolled in this course.", "warning")
    except Error:
        connection.rollback()
        flash("Could not remove student from the course.", "danger")
    finally:
        close_db_connection(connection)

    return redirect(url_for("courses.admin_course_detail", course_id=course_id))


@courses_bp.route("/teacher/create", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def create_teacher_course():
    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "").strip()
        status = request.form.get("status", "draft").strip()
        thumbnail_url = request.form.get("thumbnail_url", "").strip()
        thumbnail_file = request.files.get("thumbnail_file")

        error = _validate_course_data(title, description, category, status, thumbnail_url)
        if error:
            return render_template(
                "courses/course_form.html",
                course=None,
                teachers=None,
                error=error,
                action_url=url_for("courses.create_teacher_course"),
                form_title="Create Course",
                submit_label="Create Course",
                is_teacher=True,
            )

        thumbnail_path = None
        if thumbnail_file and thumbnail_file.filename:
            thumbnail_path = _save_thumbnail_upload(thumbnail_file)
        elif thumbnail_url:
            thumbnail_path = thumbnail_url

        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                INSERT INTO courses (title, description, category, instructor_id, thumbnail_url, status)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (title, description, category or None, session["user_id"], thumbnail_path or None, status),
            )
            connection.commit()
            return redirect(url_for("courses.list_courses"))
        except Error as exc:
            connection.rollback()
            return render_template(
                "courses/course_form.html",
                course=None,
                teachers=None,
                error=str(exc),
                action_url=url_for("courses.create_teacher_course"),
                form_title="Create Course",
                submit_label="Create Course",
                is_teacher=True,
            )
        finally:
            close_db_connection(connection)

    return render_template(
        "courses/course_form.html",
        course=None,
        teachers=None,
        error=None,
        action_url=url_for("courses.create_teacher_course"),
        form_title="Create Course",
        submit_label="Create Course",
        is_teacher=True,
    )


@courses_bp.route("/teacher/<int:course_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def edit_teacher_course(course_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    if request.method == "POST":
        title = request.form.get("title", "").strip()
        description = request.form.get("description", "").strip()
        category = request.form.get("category", "").strip()
        status = request.form.get("status", "draft").strip()
        thumbnail_url = request.form.get("thumbnail_url", "").strip()
        thumbnail_file = request.files.get("thumbnail_file")

        error = _validate_course_data(title, description, category, status, thumbnail_url)
        if error:
            return render_template(
                "courses/course_form.html",
                course=course,
                teachers=None,
                error=error,
                action_url=url_for("courses.edit_teacher_course", course_id=course_id),
                form_title="Edit Course",
                submit_label="Update Course",
                is_teacher=True,
            )

        thumbnail_path = course.get("thumbnail_url")
        if thumbnail_file and thumbnail_file.filename:
            saved = _save_thumbnail_upload(thumbnail_file, course_id)
            thumbnail_path = saved or thumbnail_path
        elif thumbnail_url:
            thumbnail_path = thumbnail_url

        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE courses
                SET title = %s,
                    description = %s,
                    category = %s,
                    thumbnail_url = %s,
                    status = %s
                WHERE id = %s
                """,
                (
                    title,
                    description,
                    category or None,
                    thumbnail_path or None,
                    status,
                    course_id,
                ),
            )
            connection.commit()
            return redirect(url_for("courses.manage_course_content", course_id=course_id))
        except Error as exc:
            connection.rollback()
            return render_template(
                "courses/course_form.html",
                course=course,
                teachers=None,
                error=str(exc),
                action_url=url_for("courses.edit_teacher_course", course_id=course_id),
                form_title="Edit Course",
                submit_label="Update Course",
                is_teacher=True,
            )
        finally:
            close_db_connection(connection)

    return render_template(
        "courses/course_form.html",
        course=course,
        teachers=None,
        error=None,
        action_url=url_for("courses.edit_teacher_course", course_id=course_id),
        form_title="Edit Course",
        submit_label="Update Course",
        is_teacher=True,
    )


@courses_bp.route("/teacher", methods=["GET"])
@login_required
@role_required("teacher")
def list_courses():
    courses = _fetch_teacher_courses(session["user_id"])
    return render_template("courses/teacher_courses.html", courses=courses)


@courses_bp.route("/teacher/<int:course_id>/manage", methods=["GET"])
@login_required
@role_required("teacher")
def manage_course_content(course_id):
    if not _require_teacher_course(course_id):
        return redirect(url_for("courses.list_courses"))

    context = _build_teacher_course_context(course_id)
    return render_template("courses/teacher_course_detail.html", **context)


@courses_bp.route("/teacher/<int:course_id>/subjects/<int:subject_id>", methods=["GET"])
@login_required
@role_required("teacher")
def teacher_subject_detail(course_id, subject_id):
    if not _require_teacher_course(course_id):
        return redirect(url_for("courses.list_courses"))

    context = _build_teacher_subject_context(course_id, subject_id)
    if not context:
        return redirect(url_for("courses.manage_course_content", course_id=course_id))

    return render_template("courses/teacher_subject_detail.html", **context)


@courses_bp.route(
    "/teacher/<int:course_id>/subjects/<int:subject_id>/chapters/<int:chapter_id>",
    methods=["GET"],
)
@login_required
@role_required("teacher")
def teacher_chapter_detail(course_id, subject_id, chapter_id):
    if not _require_teacher_course(course_id):
        return redirect(url_for("courses.list_courses"))

    context = _build_teacher_chapter_context(course_id, subject_id, chapter_id)
    if not context:
        return redirect(_teacher_subject_url(course_id, subject_id))

    return render_template("courses/teacher_chapter_detail.html", **context)


@courses_bp.route("/teacher/<int:course_id>/subjects/add", methods=["POST"])
@login_required
@role_required("teacher")
def add_course_subject(course_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    title = request.form.get("subject_title", "").strip()
    description = request.form.get("subject_description", "").strip()
    if not title:
        return redirect(url_for("courses.manage_course_content", course_id=course_id))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO subjects (course_id, title, description)
            VALUES (%s, %s, %s)
            """,
            (course_id, title, description or None),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(url_for("courses.manage_course_content", course_id=course_id))


@courses_bp.route("/admin/<int:course_id>/subjects/add", methods=["POST"])
@login_required
@role_required("admin")
def admin_add_course_subject(course_id):
    course = _fetch_course(course_id)
    if not course:
        return redirect(url_for("courses.admin_courses"))

    title = request.form.get("subject_title", "").strip()
    description = request.form.get("subject_description", "").strip()
    if not title:
        return redirect(url_for("courses.admin_course_detail", course_id=course_id))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO subjects (course_id, title, description)
            VALUES (%s, %s, %s)
            """,
            (course_id, title, description or None),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(url_for("courses.admin_course_detail", course_id=course_id))


@courses_bp.route("/admin/<int:course_id>/subjects/<int:subject_id>/chapters/add", methods=["POST"])
@login_required
@role_required("admin")
def admin_add_subject_chapter(course_id, subject_id):
    course = _fetch_course(course_id)
    if not course:
        return redirect(url_for("courses.admin_courses"))

    title = request.form.get("chapter_title", "").strip()
    description = request.form.get("chapter_description", "").strip()
    chapter_order = request.form.get("chapter_order", "0").strip()

    if not title:
        return redirect(url_for("courses.admin_course_detail", course_id=course_id))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO chapters (subject_id, title, description, chapter_order)
            VALUES (%s, %s, %s, %s)
            """,
            (subject_id, title, description or None, int(chapter_order) if chapter_order.isdigit() else 0),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(url_for("courses.admin_course_detail", course_id=course_id))


@courses_bp.route("/teacher/<int:course_id>/subjects/<int:subject_id>/chapters/add", methods=["POST"])
@login_required
@role_required("teacher")
def add_subject_chapter(course_id, subject_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    if not _fetch_subject_for_course(subject_id, course_id):
        return redirect(url_for("courses.manage_course_content", course_id=course_id))

    title = request.form.get("chapter_title", "").strip()
    description = request.form.get("chapter_description", "").strip()
    chapter_order = request.form.get("chapter_order", "0").strip()

    if not title:
        return redirect(_teacher_subject_url(course_id, subject_id))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO chapters (subject_id, title, description, chapter_order)
            VALUES (%s, %s, %s, %s)
            """,
            (subject_id, title, description or None, int(chapter_order) if chapter_order.isdigit() else 0),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(_teacher_subject_url(course_id, subject_id))


@courses_bp.route("/teacher/<int:course_id>/schedule/add", methods=["POST"])
@login_required
@role_required("teacher")
def add_course_schedule(course_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    title = request.form.get("schedule_title", "").strip()
    class_date = request.form.get("schedule_date", "").strip()
    start_time = request.form.get("schedule_start_time", "").strip()
    end_time = request.form.get("schedule_end_time", "").strip()
    location = request.form.get("schedule_location", "").strip()
    meeting_link, meeting_link_error = _parse_optional_meeting_link(
        request.form.get("schedule_meeting_link", "")
    )
    description = request.form.get("schedule_description", "").strip()

    if not title or not class_date:
        return redirect(url_for("courses.manage_course_content", course_id=course_id))

    if meeting_link_error:
        flash(meeting_link_error, "danger")
        return redirect(url_for("courses.manage_course_content", course_id=course_id) + "#schedule")

    batch_id = _get_or_create_schedule_batch(course_id)
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO class_schedules (batch_id, title, class_date, start_time, end_time, location, meeting_link, description)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (
                batch_id,
                title,
                class_date,
                start_time or None,
                end_time or None,
                location or None,
                meeting_link,
                description or None,
            ),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(url_for("courses.manage_course_content", course_id=course_id) + "#schedule")


@courses_bp.route("/teacher/<int:course_id>/schedule/<int:schedule_id>/edit", methods=["GET", "POST"])
@login_required
@role_required("teacher")
def edit_course_schedule(course_id, schedule_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    schedule = _fetch_course_schedule(course_id, schedule_id)
    if not schedule:
        return redirect(url_for("courses.manage_course_content", course_id=course_id) + "#schedule")

    if request.method == "POST":
        title = request.form.get("schedule_title", "").strip()
        class_date = request.form.get("schedule_date", "").strip()
        start_time = request.form.get("schedule_start_time", "").strip()
        end_time = request.form.get("schedule_end_time", "").strip()
        location = request.form.get("schedule_location", "").strip()
        meeting_link, meeting_link_error = _parse_optional_meeting_link(
            request.form.get("schedule_meeting_link", "")
        )
        description = request.form.get("schedule_description", "").strip()

        if not title or not class_date:
            flash("Class title and date are required.", "danger")
            return render_template(
                "courses/teacher_schedule_form.html",
                course=course,
                schedule=schedule,
                error="Class title and date are required.",
            )

        if meeting_link_error:
            flash(meeting_link_error, "danger")
            return render_template(
                "courses/teacher_schedule_form.html",
                course=course,
                schedule=schedule,
                error=meeting_link_error,
            )

        _update_course_schedule(
            schedule_id,
            title,
            class_date,
            start_time,
            end_time,
            location,
            meeting_link,
            description,
        )
        flash("Class schedule updated successfully.", "success")
        return redirect(url_for("courses.manage_course_content", course_id=course_id) + "#schedule")

    return render_template(
        "courses/teacher_schedule_form.html",
        course=course,
        schedule=schedule,
        error=None,
        success=None,
    )


@courses_bp.route("/teacher/<int:course_id>/schedule/<int:schedule_id>/delete", methods=["POST"])
@login_required
@role_required("teacher")
def delete_course_schedule(course_id, schedule_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    schedule = _fetch_course_schedule(course_id, schedule_id)
    if schedule:
        _delete_course_schedule(schedule_id)
        flash("Class schedule deleted successfully.", "success")
    else:
        flash("Class schedule not found.", "warning")

    return redirect(url_for("courses.manage_course_content", course_id=course_id) + "#schedule")


@courses_bp.route("/teacher/<int:course_id>/schedule/bulk-delete", methods=["POST"])
@login_required
@role_required("teacher")
def bulk_delete_course_schedule(course_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    schedule_ids = request.form.getlist("schedule_ids[]")
    if not schedule_ids:
        flash("Please select at least one schedule to delete.", "warning")
        return redirect(url_for("courses.manage_course_content", course_id=course_id) + "#schedule")

    deleted = 0
    for schedule_id in schedule_ids:
        schedule = _fetch_course_schedule(course_id, schedule_id)
        if schedule:
            _delete_course_schedule(schedule_id)
            deleted += 1

    flash(f"{deleted} selected schedule(s) deleted successfully.", "success" if deleted else "warning")
    return redirect(url_for("courses.manage_course_content", course_id=course_id) + "#schedule")


def _fetch_course_students(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT u.id AS student_id, u.full_name, u.email, e.status, e.enrolled_at
            FROM enrollments e
            JOIN users u ON u.id = e.student_id
            WHERE e.course_id = %s
            ORDER BY e.enrolled_at DESC
            """,
            (course_id,),
        )
        return cursor.fetchall()
    finally:
        close_db_connection(connection)


@courses_bp.route("/teacher/<int:course_id>/students", methods=["GET"])
@login_required
@role_required("teacher")
def teacher_course_students(course_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    students = _fetch_course_students(course_id)
    return render_template(
        "courses/teacher_course_students.html",
        course=course,
        students=students,
    )


@courses_bp.route("/teacher/<int:course_id>/notes/upload", methods=["POST"])
@login_required
@role_required("teacher")
def upload_note(course_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    chapter_id = request.form.get("chapter_id", type=int)
    subject_id = request.form.get("subject_id", type=int)
    chapter = _fetch_chapter_for_course(chapter_id, course_id) if chapter_id else None
    if not chapter or not subject_id:
        return redirect(url_for("courses.manage_course_content", course_id=course_id))

    subject_id = chapter["subject_id"]
    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    note_file = request.files.get("file")

    def _render_upload_error(message):
        context = _build_teacher_chapter_context(course_id, subject_id, chapter_id, error=message)
        return render_template("courses/teacher_chapter_detail.html", **context)

    if not title or not note_file or not note_file.filename:
        return _render_upload_error("Please provide a title and select a note file.")

    if not _allowed_note_file(note_file.filename):
        return _render_upload_error("Unsupported file type. Allowed: PDF, DOCX, DOC, PPT, PPTX.")

    try:
        note_file.stream.seek(0, os.SEEK_END)
        size = note_file.stream.tell()
        note_file.stream.seek(0)
        if size > 20 * 1024 * 1024:
            return _render_upload_error("File is too large (max 20MB).")
    except Exception:
        pass

    file_path, file_type = _save_upload(note_file, f"note_{course_id}")
    if not file_path:
        return _render_upload_error("The upload failed. Please try again.")

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO notes (course_id, chapter_id, uploaded_by, title, description, file_path, file_type)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                course_id,
                chapter_id,
                session["user_id"],
                title,
                description or None,
                file_path,
                file_type or "document",
            ),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(_teacher_chapter_url(course_id, subject_id, chapter_id))


@courses_bp.route("/notes/<int:note_id>/generate-summary", methods=["POST"])
@login_required
@role_required("teacher")
def generate_note_summary(note_id):
    note = _fetch_note_by_id(note_id)
    if not note:
        abort(404)

    course = _fetch_course(note["course_id"])
    if not course or course.get("instructor_id") != session["user_id"]:
        abort(403)

    api_key = current_app.config.get("GEMINI_API_KEY")
    summary, source = build_note_summary(current_app.root_path, note, api_key=api_key)

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            UPDATE notes
            SET summary = %s, summary_source = %s, summary_generated_at = %s
            WHERE id = %s
            """,
            (summary, source, datetime.now(), note_id),
        )
        connection.commit()
    except Error:
        connection.rollback()
        flash("Failed to save note summary.", "danger")
    else:
        source_label = "Gemini" if source == "gemini" else "local extractive"
        flash(f"Summary generated ({source_label}) and saved for students.", "success")
    finally:
        close_db_connection(connection)

    chapter_id = note.get("chapter_id")
    if chapter_id:
        chapter = _fetch_chapter_for_course(chapter_id, note["course_id"])
        if chapter:
            return redirect(
                _teacher_chapter_url(note["course_id"], chapter["subject_id"], chapter_id)
            )
    return redirect(url_for("courses.manage_course_content", course_id=note["course_id"]))


@courses_bp.route('/notes/<int:note_id>/edit', methods=['GET', 'POST'])
@login_required
@role_required('teacher', 'admin')
def edit_note(note_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, course_id, chapter_id, uploaded_by, title, description, file_path, file_type FROM notes WHERE id = %s",
            (note_id,),
        )
        note = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not note:
        abort(404)

    course = _fetch_course(note['course_id'])
    if not course:
        abort(404)

    # permission: admin can edit any; teacher must be course instructor and uploader
    if session.get('role') != 'admin':
        if not (session.get('role') == 'teacher' and course.get('instructor_id') == session.get('user_id') and note.get('uploaded_by') == session.get('user_id')):
            abort(403)

    # prepare chapter options
    subjects = _fetch_course_subjects(course['id'])
    subject_ids = [s['id'] for s in subjects]
    chapters_by_subject = _fetch_chapters_for_subjects(subject_ids)

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()
        chapter_id = request.form.get('chapter_id')
        chapter_id_val = int(chapter_id) if chapter_id and chapter_id.isdigit() else None

        # validate chapter belongs to course if provided
        if chapter_id_val and not _fetch_chapter_for_course(chapter_id_val, course['id']):
            flash('Selected chapter is invalid for this course.', 'danger')
            return render_template('courses/note_form.html', course=course, note=note, subjects=subjects, chapters_by_subject=chapters_by_subject)

        file = request.files.get('file')
        new_file_path = note.get('file_path')
        new_file_type = note.get('file_type')
        if file and file.filename:
            if not _allowed_note_file(file.filename):
                flash('Unsupported file type.', 'danger')
                return render_template('courses/note_form.html', course=course, note=note, subjects=subjects, chapters_by_subject=chapters_by_subject)
            saved_path, file_type = _save_upload(file, f"note_{course['id']}")
            if saved_path:
                # remove old file if it was in uploads
                old_path = note.get('file_path')
                try:
                    if old_path and '/static/uploads/' in old_path:
                        fname = os.path.basename(old_path)
                        fp = os.path.join(_get_upload_folder(), fname)
                        if os.path.exists(fp):
                            os.remove(fp)
                except Exception:
                    pass
                new_file_path = saved_path
                new_file_type = file_type or 'document'

        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE notes
                SET title = %s, description = %s, chapter_id = %s, file_path = %s, file_type = %s
                WHERE id = %s
                """,
                (title, description or None, chapter_id_val, new_file_path, new_file_type, note_id),
            )
            connection.commit()
            flash('Note updated.', 'success')
        except Error:
            connection.rollback()
            flash('Failed to update note.', 'danger')
        finally:
            close_db_connection(connection)

        # redirect back to teacher chapter view if teacher, else admin course detail
        if session.get('role') == 'admin':
            return redirect(url_for('courses.admin_course_detail', course_id=course['id']))
        chapter = note.get('chapter_id') or chapter_id_val
        if chapter:
            ch = _fetch_chapter_for_course(chapter, course['id'])
            if ch:
                return redirect(_teacher_chapter_url(course['id'], ch['subject_id'], chapter))
        return redirect(url_for('courses.manage_course_content', course_id=course['id']))

    return render_template('courses/note_form.html', course=course, note=note, subjects=subjects, chapters_by_subject=chapters_by_subject)


@courses_bp.route('/notes/<int:note_id>/delete', methods=['POST'])
@login_required
@role_required('teacher', 'admin')
def delete_note(note_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute('SELECT id, course_id, uploaded_by, file_path, chapter_id FROM notes WHERE id = %s', (note_id,))
        note = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not note:
        abort(404)

    course = _fetch_course(note['course_id'])
    if not course:
        abort(404)

    if session.get('role') != 'admin':
        if not (session.get('role') == 'teacher' and course.get('instructor_id') == session.get('user_id') and note.get('uploaded_by') == session.get('user_id')):
            abort(403)

    # delete DB row and remove file if in uploads
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        # remove file
        try:
            old_path = note.get('file_path')
            if old_path and '/static/uploads/' in old_path:
                fname = os.path.basename(old_path)
                fp = os.path.join(_get_upload_folder(), fname)
                if os.path.exists(fp):
                    os.remove(fp)
        except Exception:
            pass

        cursor.execute('DELETE FROM notes WHERE id = %s', (note_id,))
        connection.commit()
        flash('Note deleted.', 'success')
    except Error:
        connection.rollback()
        flash('Could not delete note.', 'danger')
    finally:
        close_db_connection(connection)

    if session.get('role') == 'admin':
        return redirect(url_for('courses.admin_course_detail', course_id=course['id']))
    chapter = note.get('chapter_id')
    if chapter:
        ch = _fetch_chapter_for_course(chapter, course['id'])
        if ch:
            return redirect(_teacher_chapter_url(course['id'], ch['subject_id'], chapter))
    return redirect(url_for('courses.manage_course_content', course_id=course['id']))


@courses_bp.route("/notes/<int:note_id>/delete-summary", methods=["POST"])
@login_required
@role_required("teacher")
def delete_note_summary(note_id):
    note = _fetch_note_by_id(note_id)
    if not note:
        abort(404)

    course = _fetch_course(note["course_id"])
    if not course or course.get("instructor_id") != session["user_id"]:
        abort(403)

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            UPDATE notes
            SET summary = NULL, summary_source = NULL, summary_generated_at = NULL
            WHERE id = %s
            """,
            (note_id,),
        )
        connection.commit()
    except Error:
        connection.rollback()
        flash("Failed to delete note summary.", "danger")
    else:
        flash("Summary removed.", "success")
    finally:
        close_db_connection(connection)

    chapter_id = note.get("chapter_id")
    if chapter_id:
        chapter = _fetch_chapter_for_course(chapter_id, note["course_id"])
        if chapter:
            return redirect(
                _teacher_chapter_url(note["course_id"], chapter["subject_id"], chapter_id)
            )
    return redirect(url_for("courses.manage_course_content", course_id=note["course_id"]))


@courses_bp.route('/<int:course_id>/notes', methods=['GET'])
@login_required
@role_required('student', 'teacher', 'admin')
def course_notes(course_id):
    course = _fetch_course(course_id)
    if not course:
        return redirect(url_for('courses.list_courses'))

    # restrict students to enrolled courses
    if session.get('role') == 'student' and not _is_enrolled(session['user_id'], course_id):
        return redirect(url_for('courses.available_courses'))

    notes = _fetch_course_notes(course_id)
    return render_template('courses/notes_list.html', course=course, notes=notes)


@courses_bp.route('/notes/<int:note_id>/download', methods=['GET'])
@login_required
def download_note(note_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute('SELECT id, course_id, file_path, file_type, title FROM notes WHERE id = %s', (note_id,))
        note = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not note:
        abort(404)

    # If the requester is a student, ensure they're enrolled in the course
    if session.get('role') == 'student' and not _is_enrolled(session['user_id'], note['course_id']):
        abort(403)

    filename = os.path.basename(note['file_path'])
    folder = _get_upload_folder()
    return send_from_directory(folder, filename, as_attachment=True)


@courses_bp.route('/<int:course_id>', methods=['GET'])
@login_required
@role_required('student', 'teacher', 'admin')
def course_detail(course_id):
    course = _fetch_course(course_id)
    if not course:
        return redirect(url_for('courses.available_courses'))

    # Students must be enrolled to view course contents
    if session.get('role') == 'student' and not _is_enrolled(session['user_id'], course_id):
        return redirect(url_for('courses.available_courses'))

    is_instructor = session.get('role') == 'teacher' and course.get('instructor_id') == session.get('user_id')
    is_student = session.get('role') == 'student'

    notes = [] if is_student else _fetch_course_notes(course_id)
    upcoming_classes = _fetch_course_schedules(course_id)

    subjects = []
    chapters_by_subject = {}
    course_progress = {}
    certificate_request = None
    if is_student:
        subjects = _fetch_course_subjects(course_id)
        subject_ids = [subject["id"] for subject in subjects]
        chapters_by_subject = _fetch_chapters_for_subjects(subject_ids)
        course_progress = _calculate_course_progress(session["user_id"], course_id)
        certificate_request = _fetch_certificate_request(session["user_id"], course_id)
        certificate_record = _fetch_certificate_for_student_course(session["user_id"], course_id)
    else:
        subjects = []
        chapters_by_subject = {}
        certificate_record = None

    return render_template(
        'courses/course_detail.html',
        course=course,
        notes=notes,
        upcoming_classes=upcoming_classes,
        is_instructor=is_instructor,
        is_student=is_student,
        subjects=subjects,
        chapters_by_subject=chapters_by_subject,
        course_progress=course_progress,
        certificate_request=certificate_request,
        certificate_record=certificate_record,
    )


@courses_bp.route("/teacher/<int:course_id>/videos/upload", methods=["POST"])
@login_required
@role_required("teacher")
def upload_video(course_id):
    course = _fetch_course(course_id)
    if not course or course.get("instructor_id") != session["user_id"]:
        return redirect(url_for("courses.list_courses"))

    chapter_id = request.form.get("chapter_id", type=int)
    subject_id = request.form.get("subject_id", type=int)
    chapter = _fetch_chapter_for_course(chapter_id, course_id) if chapter_id else None
    if not chapter:
        return redirect(url_for("courses.manage_course_content", course_id=course_id))

    title = request.form.get("title", "").strip()
    description = request.form.get("description", "").strip()
    youtube_url = request.form.get("youtube_url", "").strip()
    duration_seconds = request.form.get("duration_seconds", "").strip()
    subject_id = chapter["subject_id"]

    if not title or not youtube_url:
        context = _build_teacher_chapter_context(
            course_id,
            subject_id,
            chapter_id,
            error="Please provide a title and YouTube URL.",
        )
        return render_template("courses/teacher_chapter_detail.html", **context)

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO videos (course_id, chapter_id, uploaded_by, title, description, youtube_url, duration_seconds)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (
                course_id,
                chapter_id,
                session["user_id"],
                title,
                description or None,
                youtube_url,
                int(duration_seconds) if duration_seconds.isdigit() else None,
            ),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(_teacher_chapter_url(course_id, subject_id, chapter_id))


@courses_bp.route('/videos/<int:video_id>/edit', methods=['GET', 'POST'])
@login_required
@role_required('teacher', 'admin')
def edit_video(video_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute('SELECT id, course_id, chapter_id, uploaded_by, title, description, youtube_url, duration_seconds FROM videos WHERE id = %s', (video_id,))
        video = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not video:
        abort(404)

    course = _fetch_course(video['course_id'])
    if not course:
        abort(404)

    if session.get('role') != 'admin':
        if not (session.get('role') == 'teacher' and course.get('instructor_id') == session.get('user_id') and video.get('uploaded_by') == session.get('user_id')):
            abort(403)

    subjects = _fetch_course_subjects(course['id'])
    subject_ids = [s['id'] for s in subjects]
    chapters_by_subject = _fetch_chapters_for_subjects(subject_ids)

    if request.method == 'POST':
        title = request.form.get('title', '').strip()
        description = request.form.get('description', '').strip()
        youtube_url = request.form.get('youtube_url', '').strip()
        duration_seconds = request.form.get('duration_seconds', '').strip()
        chapter_id = request.form.get('chapter_id')
        chapter_id_val = int(chapter_id) if chapter_id and chapter_id.isdigit() else None

        if chapter_id_val and not _fetch_chapter_for_course(chapter_id_val, course['id']):
            flash('Selected chapter is invalid for this course.', 'danger')
            return render_template('courses/video_form.html', course=course, video=video, subjects=subjects, chapters_by_subject=chapters_by_subject)

        connection = get_db_connection()
        try:
            cursor = connection.cursor()
            cursor.execute(
                """
                UPDATE videos
                SET title = %s, description = %s, youtube_url = %s, duration_seconds = %s, chapter_id = %s
                WHERE id = %s
                """,
                (
                    title,
                    description or None,
                    youtube_url or None,
                    int(duration_seconds) if duration_seconds.isdigit() else None,
                    chapter_id_val,
                    video_id,
                ),
            )
            connection.commit()
            flash('Video updated.', 'success')
        except Error:
            connection.rollback()
            flash('Failed to update video.', 'danger')
        finally:
            close_db_connection(connection)

        if session.get('role') == 'admin':
            return redirect(url_for('courses.admin_course_detail', course_id=course['id']))
        chapter = chapter_id_val or video.get('chapter_id')
        if chapter:
            ch = _fetch_chapter_for_course(chapter, course['id'])
            if ch:
                return redirect(_teacher_chapter_url(course['id'], ch['subject_id'], chapter))
        return redirect(url_for('courses.manage_course_content', course_id=course['id']))

    return render_template('courses/video_form.html', course=course, video=video, subjects=subjects, chapters_by_subject=chapters_by_subject)


@courses_bp.route('/videos/<int:video_id>/delete', methods=['POST'])
@login_required
@role_required('teacher', 'admin')
def delete_video(video_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute('SELECT id, course_id, uploaded_by, chapter_id FROM videos WHERE id = %s', (video_id,))
        video = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not video:
        abort(404)

    course = _fetch_course(video['course_id'])
    if not course:
        abort(404)

    if session.get('role') != 'admin':
        if not (session.get('role') == 'teacher' and course.get('instructor_id') == session.get('user_id') and video.get('uploaded_by') == session.get('user_id')):
            abort(403)

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        # delete related progress rows
        try:
            cursor.execute('DELETE FROM video_progress WHERE video_id = %s', (video_id,))
        except Exception:
            pass
        cursor.execute('DELETE FROM videos WHERE id = %s', (video_id,))
        connection.commit()
        flash('Video deleted.', 'success')
    except Error:
        connection.rollback()
        flash('Could not delete video.', 'danger')
    finally:
        close_db_connection(connection)

    if session.get('role') == 'admin':
        return redirect(url_for('courses.admin_course_detail', course_id=course['id']))
    chapter = video.get('chapter_id')
    if chapter:
        ch = _fetch_chapter_for_course(chapter, course['id'])
        if ch:
            return redirect(_teacher_chapter_url(course['id'], ch['subject_id'], chapter))
    return redirect(url_for('courses.manage_course_content', course_id=course['id']))


@courses_bp.route("/student/<int:course_id>/subjects/<int:subject_id>", methods=["GET"])
@login_required
@role_required("student")
def student_subject_detail(course_id, subject_id):
    if not _is_enrolled(session["user_id"], course_id):
        return redirect(url_for("courses.enrolled_courses"))

    context = _build_student_subject_context(course_id, subject_id)
    if not context:
        return redirect(url_for("courses.course_detail", course_id=course_id))

    return render_template("courses/student_subject_detail.html", **context)


@courses_bp.route(
    "/student/<int:course_id>/subjects/<int:subject_id>/chapters/<int:chapter_id>",
    methods=["GET"],
)
@login_required
@role_required("student")
def student_chapter_detail(course_id, subject_id, chapter_id):
    if not _is_enrolled(session["user_id"], course_id):
        return redirect(url_for("courses.enrolled_courses"))

    context = _build_student_chapter_context(course_id, subject_id, chapter_id)
    if not context:
        return redirect(
            url_for("courses.student_subject_detail", course_id=course_id, subject_id=subject_id)
        )

    return render_template("courses/student_chapter_detail.html", **context)


@courses_bp.route("/student/videos/<int:video_id>/complete", methods=["POST"])
@login_required
@role_required("student")
def mark_video_complete(video_id):
    video = _fetch_video_for_course(video_id)
    if not video or not _is_enrolled(session["user_id"], video["course_id"]):
        flash("Unable to mark video as completed.", "danger")
        return redirect(url_for("courses.enrolled_courses"))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO video_progress (student_id, video_id, completed, completed_at)
            VALUES (%s, %s, 1, NOW())
            ON DUPLICATE KEY UPDATE completed = 1, completed_at = NOW()
            """,
            (session["user_id"], video_id),
        )
        connection.commit()
        flash("Video marked as completed.", "success")
    except Error:
        connection.rollback()
        flash("Could not save progress.", "danger")
    finally:
        close_db_connection(connection)

    chapter_id = video.get("chapter_id")
    subject_id = video.get("subject_id")
    course_id = video["course_id"]
    if chapter_id and subject_id:
        return redirect(
            url_for(
                "courses.student_chapter_detail",
                course_id=course_id,
                subject_id=subject_id,
                chapter_id=chapter_id,
            )
        )
    return redirect(url_for("courses.course_detail", course_id=course_id))


@courses_bp.route("/student/available", methods=["GET"])
@login_required
@role_required("student")
def available_courses():
    courses = _fetch_available_courses(session["user_id"])
    return render_template(
        "courses/student_available.html",
        courses=courses,
        available_course_count=len(courses),
    )


@courses_bp.route("/student/<int:course_id>/enroll", methods=["POST"])
@login_required
@role_required("student")
def enroll_course(course_id):
    student_id = session["user_id"]
    course = _fetch_course(course_id)
    if not course or course.get("status") != "published":
        flash("This course is not available for enrollment.", "warning")
        return redirect(url_for("courses.available_courses"))

    if _is_enrolled(student_id, course_id):
        flash("You are already enrolled in this course.", "info")
        return redirect(url_for("courses.enrolled_courses"))

    # Paid courses never create an enrollment here: the student is sent to the
    # manual UPI checkout and access is granted only after admin approval.
    if payment_service.is_paid(course.get("price")):
        pending = payment_service.fetch_pending_payment(student_id, course_id)
        if pending:
            flash("Your payment for this course is awaiting admin verification.", "info")
            return redirect(url_for("courses.payment_status", payment_id=pending["id"]))
        return redirect(url_for("courses.checkout", course_id=course_id))

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "INSERT INTO enrollments (student_id, course_id, status) VALUES (%s, %s, 'active')",
            (student_id, course_id),
        )
        connection.commit()
        flash(f"You are now enrolled in {course['title']}.", "success")
    except Error as exc:
        connection.rollback()
        if getattr(exc, "errno", None) == 1062:
            flash("You already have an enrollment record for this course.", "info")
        else:
            current_app.logger.exception("Enrollment failed for student %s course %s", student_id, course_id)
            flash("We could not enroll you right now. Please try again.", "danger")
            return redirect(url_for("courses.available_courses"))
    finally:
        close_db_connection(connection)

    return redirect(url_for("courses.enrolled_courses"))


@courses_bp.route("/student/<int:course_id>/checkout", methods=["GET", "POST"])
@login_required
@role_required("student")
def checkout(course_id):
    student_id = session["user_id"]
    course = _fetch_course(course_id)
    if not course or course.get("status") != "published":
        flash("This course is not available for purchase.", "warning")
        return redirect(url_for("courses.available_courses"))

    if not payment_service.is_paid(course.get("price")):
        flash("This course is free. You can enroll directly.", "info")
        return redirect(url_for("courses.available_courses"))

    if _is_enrolled(student_id, course_id):
        flash("You are already enrolled in this course.", "info")
        return redirect(url_for("courses.course_detail", course_id=course_id))

    pending = payment_service.fetch_pending_payment(student_id, course_id)
    if pending:
        flash("You already submitted a payment for this course. It is awaiting admin verification.", "info")
        return redirect(url_for("courses.payment_status", payment_id=pending["id"]))

    settings = payment_service.get_payment_settings()
    payment_configured = payment_service.is_payment_configured(settings)
    last_rejection = payment_service.fetch_latest_rejected_payment(student_id, course_id)

    def _render(error=None, utr_value=""):
        return render_template(
            "payments/checkout.html",
            course=course,
            settings=settings,
            payment_configured=payment_configured,
            default_instructions=payment_service.DEFAULT_PAYMENT_INSTRUCTIONS,
            amount_display=payment_service.format_money(course["price"], course.get("currency")),
            last_rejection=last_rejection,
            max_screenshot_mb=current_app.config.get("PAYMENT_SCREENSHOT_MAX_BYTES", 5 * 1024 * 1024) // (1024 * 1024),
            error=error,
            utr_value=utr_value,
        )

    if request.method == "GET":
        return _render()

    if not payment_configured:
        return _render(error="Online payment is not configured yet. Please contact the administrator.")

    # Amount is never read from the form: create_payment() takes it from the course row.
    utr_number, utr_error = payment_service.normalize_utr(request.form.get("utr_number"))
    if utr_error:
        return _render(error=utr_error, utr_value=request.form.get("utr_number", "")[:40])

    screenshot_name, file_error = payment_service.save_payment_screenshot(request.files.get("screenshot"))
    if file_error:
        return _render(error=file_error, utr_value=utr_number)

    payment_id, create_error = payment_service.create_payment(student_id, course_id, utr_number, screenshot_name)
    if create_error:
        payment_service.delete_file_quietly(payment_service.screenshot_folder(), screenshot_name)
        return _render(error=create_error, utr_value=utr_number)

    payment_service.notify_user(
        student_id,
        "Payment submitted",
        "Payment submitted and awaiting verification.",
        course_id,
    )
    flash("Payment submitted successfully. Your payment is pending admin verification.", "success")
    return redirect(url_for("courses.payment_submitted", payment_id=payment_id))


def _fetch_own_payment_or_404(payment_id):
    payment = payment_service.fetch_payment(payment_id)
    if not payment or payment["student_id"] != session.get("user_id"):
        abort(404)
    return payment


@courses_bp.route("/student/payments/<int:payment_id>/submitted", methods=["GET"])
@login_required
@role_required("student")
def payment_submitted(payment_id):
    payment = _fetch_own_payment_or_404(payment_id)
    if payment["status"] != "pending":
        return redirect(url_for("courses.payment_status", payment_id=payment_id))
    return render_template(
        "payments/success.html",
        payment=payment,
        amount_display=payment_service.format_money(payment["amount"], payment["currency"]),
    )


@courses_bp.route("/student/payments/<int:payment_id>", methods=["GET"])
@login_required
@role_required("student")
def payment_status(payment_id):
    payment = _fetch_own_payment_or_404(payment_id)
    amount_display = payment_service.format_money(payment["amount"], payment["currency"])
    if payment["status"] == "approved":
        if _is_enrolled(session["user_id"], payment["course_id"]):
            flash("Payment approved. Your course is now available.", "success")
            return redirect(url_for("courses.course_detail", course_id=payment["course_id"]))
        flash("Payment approved, but you are no longer enrolled in this course. Contact the administrator.", "warning")
        return redirect(url_for("courses.student_payments"))
    if payment["status"] == "rejected":
        return render_template("payments/rejected.html", payment=payment, amount_display=amount_display)
    return render_template("payments/pending.html", payment=payment, amount_display=amount_display)


@courses_bp.route("/student/payments", methods=["GET"])
@login_required
@role_required("student")
def student_payments():
    payments = payment_service.fetch_student_payments(session["user_id"])
    for payment in payments:
        payment["amount_display"] = payment_service.format_money(payment["amount"], payment["currency"])
    return render_template("payments/student_payments.html", payments=payments)


@courses_bp.route("/payments/<int:payment_id>/screenshot", methods=["GET"])
@login_required
@role_required("student", "admin")
def payment_screenshot(payment_id):
    payment = payment_service.fetch_payment(payment_id)
    if not payment:
        abort(404)
    # Admins may view any screenshot; students only their own.
    if session.get("role") != "admin" and payment["student_id"] != session.get("user_id"):
        abort(404)

    filename = os.path.basename(payment.get("screenshot_path") or "")
    folder = payment_service.screenshot_folder()
    if not filename or not os.path.isfile(os.path.join(folder, filename)):
        abort(404)

    response = send_from_directory(folder, filename, as_attachment=False)
    response.headers["Cache-Control"] = "private, no-store, max-age=0"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@courses_bp.route("/student/<int:course_id>/unenroll", methods=["POST"])
@login_required
@role_required("student")
def unenroll_course(course_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "DELETE FROM enrollments WHERE student_id = %s AND course_id = %s",
            (session["user_id"], course_id),
        )
        connection.commit()
    except Error:
        connection.rollback()
    finally:
        close_db_connection(connection)

    return redirect(url_for("courses.enrolled_courses"))


@courses_bp.route("/student/enrolled", methods=["GET"])
@login_required
@role_required("student")
def enrolled_courses():
    courses = _fetch_enrolled_courses_with_progress(session["user_id"])
    certificate_requests = _fetch_certificate_requests_for_student(session["user_id"])
    certificates = _fetch_certificates_for_student(session["user_id"])
    certificate_map = {cert["course_id"]: cert for cert in certificates}
    for course in courses:
        course["certificate_request"] = certificate_requests.get(course["id"])
        course["certificate_record"] = certificate_map.get(course["id"])
    return render_template("courses/student_enrolled.html", courses=courses)


@courses_bp.route("/student/certificates", methods=["GET"])
@login_required
@role_required("student")
def student_certificates():
    certificates = _fetch_certificates_for_student(session["user_id"])
    return render_template(
        "courses/student_certificates.html",
        certificates=certificates,
        certificate_count=len(certificates),
    )


@courses_bp.route("/student/certificates/<int:certificate_id>", methods=["GET"])
@login_required
@role_required("student")
def certificate_detail(certificate_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.certificate_number, c.issue_date, c.course_id,
                   co.title AS course_title, u.full_name AS student_name,
                   ct.template_name
            FROM certificates c
            JOIN courses co ON co.id = c.course_id
            JOIN users u ON u.id = c.student_id
            LEFT JOIN certificate_templates ct ON ct.id = c.template_id
            WHERE c.id = %s AND c.student_id = %s
            """,
            (certificate_id, session["user_id"]),
        )
        certificate = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not certificate:
        abort(404)

    return render_template("courses/certificate_detail.html", certificate=certificate)


@courses_bp.route("/student/certificates/<int:certificate_id>/download", methods=["GET"])
@login_required
@role_required("student")
def download_certificate(certificate_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.certificate_number, c.issue_date, c.course_id,
                   c.student_id, co.title AS course_title, u.full_name AS student_name,
                   ct.template_image, instr.full_name AS instructor_name
            FROM certificates c
            JOIN courses co ON co.id = c.course_id
            JOIN users u ON u.id = c.student_id
            LEFT JOIN certificate_templates ct ON ct.id = c.template_id
            LEFT JOIN users instr ON instr.id = co.instructor_id
            WHERE c.id = %s
            """,
            (certificate_id,),
        )
        certificate = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not certificate:
        abort(404)

    if session.get("user_id") != certificate.get("student_id"):
        abort(403)

    pdf_folder = _certificate_pdf_folder()
    pdf_path = os.path.join(pdf_folder, secure_filename(f"{certificate['certificate_number']}.pdf"))
    regenerate_pdf = current_app.debug

    if regenerate_pdf:
        print("DEVELOPMENT MODE: REGENERATING PDF")
    elif not os.path.exists(pdf_path):
        print(f"[CERT-DOWNLOAD] No cached PDF found for {certificate['certificate_number']}, generating new file.")
        regenerate_pdf = True
    else:
        print(f"[CERT-DOWNLOAD] Serving cached PDF for {certificate['certificate_number']} from disk.")

    if regenerate_pdf:
        pdf_buffer = _generate_certificate_pdf(
            certificate["student_name"],
            certificate["course_title"],
            certificate["certificate_number"],
            certificate["issue_date"].strftime("%B %d, %Y") if hasattr(certificate["issue_date"], "strftime") else certificate["issue_date"],
            template_filename=certificate.get("template_image"),
            instructor_name=certificate.get("instructor_name"),
        )
        with open(pdf_path, "wb") as pdf_file:
            pdf_file.write(pdf_buffer.getvalue())

    response = send_from_directory(pdf_folder, os.path.basename(pdf_path), as_attachment=True)
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@courses_bp.route("/student/certificates/<int:certificate_id>/file", methods=["GET"])
@login_required
@role_required("student")
def certificate_file(certificate_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT c.id, c.certificate_number, c.issue_date, c.course_id,
                   c.student_id, co.title AS course_title, u.full_name AS student_name,
                   ct.template_image, instr.full_name AS instructor_name
            FROM certificates c
            JOIN courses co ON co.id = c.course_id
            JOIN users u ON u.id = c.student_id
            LEFT JOIN certificate_templates ct ON ct.id = c.template_id
            LEFT JOIN users instr ON instr.id = co.instructor_id
            WHERE c.id = %s
            """,
            (certificate_id,),
        )
        certificate = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not certificate:
        abort(404)

    if session.get("user_id") != certificate.get("student_id"):
        abort(403)

    pdf_folder = _certificate_pdf_folder()
    pdf_path = os.path.join(pdf_folder, secure_filename(f"{certificate['certificate_number']}.pdf"))
    regenerate_pdf = current_app.debug

    if regenerate_pdf:
        print("DEVELOPMENT MODE: REGENERATING PDF")
    elif not os.path.exists(pdf_path):
        print(f"[CERT-PREVIEW] No cached PDF found for {certificate['certificate_number']}, generating new file.")
        regenerate_pdf = True
    else:
        print(f"[CERT-PREVIEW] Serving cached PDF for {certificate['certificate_number']} from disk.")

    if regenerate_pdf:
        pdf_buffer = _generate_certificate_pdf(
            certificate["student_name"],
            certificate["course_title"],
            certificate["certificate_number"],
            certificate["issue_date"].strftime("%B %d, %Y") if hasattr(certificate["issue_date"], "strftime") else certificate["issue_date"],
            template_filename=certificate.get("template_image"),
            instructor_name=certificate.get("instructor_name"),
        )
        with open(pdf_path, "wb") as pdf_file:
            pdf_file.write(pdf_buffer.getvalue())

    response = send_from_directory(pdf_folder, os.path.basename(pdf_path), as_attachment=False, mimetype="application/pdf")
    response.headers["Content-Disposition"] = f'inline; filename="{os.path.basename(pdf_path)}"'
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return response


@courses_bp.route("/student/<int:course_id>/certificate-request", methods=["POST"])
@login_required
@role_required("student")
def request_certificate(course_id):
    student_id = session["user_id"]
    print(f"[CERT-REQ] Student {student_id} requesting certificate for course {course_id}")
    
    # Step 1: Check enrollment
    if not _is_enrolled(student_id, course_id):
        print(f"[CERT-REQ] Student {student_id} not enrolled in course {course_id}")
        flash("You must be enrolled in the course to request a certificate.", "danger")
        return redirect(url_for("courses.enrolled_courses"))

    # Step 2: Verify enrollment record exists
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT status FROM enrollments WHERE student_id = %s AND course_id = %s",
            (student_id, course_id),
        )
        enrollment = cursor.fetchone()
    finally:
        close_db_connection(connection)

    if not enrollment:
        print(f"[CERT-REQ] No enrollment record for student {student_id} in course {course_id}")
        flash("You must be enrolled in the course to request a certificate.", "warning")
        return redirect(url_for("courses.course_detail", course_id=course_id))

    # Step 3: Calculate course progress and check certificate eligibility
    print(f"[CERT-REQ] Calculating course progress for student {student_id}, course {course_id}")
    course_progress = _calculate_course_progress(student_id, course_id)
    
    print(f"[CERT-REQ] Certificate eligibility: {course_progress['certificate_eligible']}")
    print(f"[CERT-REQ] Attendance: {course_progress['attendance_percentage']}%")
    print(f"[CERT-REQ] Assignments: {course_progress['submitted_assignments']}/{course_progress['total_assignments']}")
    print(f"[CERT-REQ] Exams: {course_progress['submitted_exams']}/{course_progress['total_exams']}")
    
    if not course_progress["certificate_eligible"]:
        print(f"[CERT-REQ] Student {student_id} is NOT eligible for certificate")
        flash(
            "You do not yet meet the certificate requirements.",
            "warning"
        )
        return redirect(url_for("courses.course_detail", course_id=course_id))

    # Step 4: Check for existing certificate request
    print(f"[CERT-REQ] Checking for existing certificate request")
    if _certificate_request_exists(student_id, course_id):
        print(f"[CERT-REQ] Certificate request already exists for student {student_id}, course {course_id}")
        flash("A certificate request already exists for this course.", "info")
        return redirect(url_for("courses.course_detail", course_id=course_id))

    # Step 5: Insert certificate request
    print(f"[CERT-REQ] Inserting certificate request for student {student_id}, course {course_id}")
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            "INSERT INTO certificate_requests (student_id, course_id) VALUES (%s, %s)",
            (student_id, course_id),
        )
        connection.commit()
        print(f"[CERT-REQ] INSERT successful - student {student_id}, course {course_id}")
    except Error as e:
        connection.rollback()
        print(f"[CERT-REQ] INSERT failed: {str(e)}")
        flash("Unable to submit certificate request at this time.", "danger")
        return redirect(url_for("courses.course_detail", course_id=course_id))
    finally:
        close_db_connection(connection)

    print(f"[CERT-REQ] Certificate request completed successfully")
    flash("Certificate request submitted successfully.", "success")
    return redirect(url_for("courses.course_detail", course_id=course_id))


@courses_bp.route("/admin/enrollments", methods=["GET"])
@login_required
@role_required("admin")
def admin_enrollments():
    enrollments = _fetch_all_enrollments()
    return render_template("courses/admin_enrollments.html", enrollments=enrollments)
