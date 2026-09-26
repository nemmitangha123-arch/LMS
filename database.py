import logging
import os
import re

import mysql.connector
from flask import current_app, has_app_context
from config import Config

logger = logging.getLogger("lms.migrations")

_DATABASE_NAME_PATTERN = re.compile(r"^[A-Za-z0-9_$]{1,64}$")


class MigrationError(RuntimeError):
    """Raised when schema initialization or an _ensure_* migration fails."""


def _describe_sql(statement):
    """First meaningful line of a SQL statement, for error messages (never includes credentials)."""
    for line in statement.splitlines():
        line = line.strip()
        if line and not line.startswith("--"):
            return re.sub(r"\s+", " ", line)[:120]
    return "(empty statement)"


def _is_database_selection(statement):
    code = " ".join(l for l in statement.splitlines() if not l.strip().startswith("--")).strip().upper()
    return code.startswith("CREATE DATABASE") or code.startswith("USE ")


def _column_exists(cursor, table, column):
    cursor.execute(
        """
        SELECT COUNT(*) FROM information_schema.COLUMNS
        WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s AND COLUMN_NAME = %s
        """,
        (table, column),
    )
    return cursor.fetchone()[0] > 0


def _table_columns(cursor, table):
    cursor.execute(
        "SELECT COLUMN_NAME FROM information_schema.COLUMNS WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = %s",
        (table,),
    )
    return {row[0] for row in cursor.fetchall()}


def _run_migration(migration, connection):
    try:
        migration(connection)
    except MigrationError:
        raise
    except mysql.connector.Error as exc:
        try:
            connection.rollback()
        except mysql.connector.Error:
            pass
        raise MigrationError(f"Migration {migration.__name__} failed: [{exc.errno}] {exc.msg}") from exc


def get_db_config():
    env_host = os.getenv("MYSQL_HOST")
    env_port = os.getenv("MYSQL_PORT")
    env_user = os.getenv("MYSQL_USER")
    env_password = os.getenv("MYSQL_PASSWORD")
    env_database = os.getenv("MYSQL_DATABASE")

    if has_app_context():
        host = current_app.config.get("MYSQL_HOST") or env_host or Config.MYSQL_HOST
        port = current_app.config.get("MYSQL_PORT") or int(env_port or Config.MYSQL_PORT)
        user = current_app.config.get("MYSQL_USER") or env_user or Config.MYSQL_USER
        password = current_app.config.get("MYSQL_PASSWORD") or env_password or Config.MYSQL_PASSWORD
        database = current_app.config.get("MYSQL_DATABASE") or env_database or Config.MYSQL_DATABASE
    else:
        host = env_host or Config.MYSQL_HOST
        port = int(env_port or Config.MYSQL_PORT)
        user = env_user or Config.MYSQL_USER
        password = env_password or Config.MYSQL_PASSWORD
        database = env_database or Config.MYSQL_DATABASE

    return {
        "host": host,
        "port": int(port),
        "user": user,
        "password": password,
        "database": database,
    }


def get_server_connection():
    config = get_db_config().copy()
    config.pop("database", None)
    return mysql.connector.connect(
        host=config["host"],
        port=config["port"],
        user=config["user"],
        password=config["password"],
    )


def initialize_database(schema_file_path=None):
    if schema_file_path is None:
        schema_file_path = os.path.join(os.path.dirname(__file__), "database", "schema.sql")

    with open(schema_file_path, "r", encoding="utf-8") as schema_file:
        schema_sql = schema_file.read()

    schema_sql = schema_sql.replace("CREATE TABLE ", "CREATE TABLE IF NOT EXISTS ")

    # Always initialize the database the application is configured to use.
    # schema.sql hard-codes `CREATE DATABASE lms_db; USE lms_db;`, which previously
    # sent every statement and migration to lms_db instead of MYSQL_DATABASE.
    database_name = get_db_config()["database"]
    if not database_name or not _DATABASE_NAME_PATTERN.match(database_name):
        raise MigrationError("MYSQL_DATABASE must contain only letters, digits, '_' or '$'.")

    connection = get_server_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(f"CREATE DATABASE IF NOT EXISTS `{database_name}`")
        cursor.execute(f"USE `{database_name}`")

        # schema.sql defines some tables before the tables they reference (e.g.
        # study_planner_tasks -> users). Foreign key checks are disabled for this
        # session only while the CREATE TABLE IF NOT EXISTS statements run.
        cursor.execute("SET FOREIGN_KEY_CHECKS = 0")
        try:
            for statement in schema_sql.split(";"):
                statement = statement.strip()
                if not statement or _is_database_selection(statement):
                    continue
                try:
                    cursor.execute(statement)
                except mysql.connector.Error as exc:
                    if exc.errno == 1061:
                        # Duplicate index name on re-run of schema initialization
                        continue
                    raise MigrationError(
                        f"schema.sql statement failed ({_describe_sql(statement)}): [{exc.errno}] {exc.msg}"
                    ) from exc
            connection.commit()
        finally:
            cursor.execute("SET FOREIGN_KEY_CHECKS = 1")

        for migration in (
            _ensure_note_summary_columns,
            _ensure_chapter_content_columns,
            _ensure_meeting_link_column,
            _ensure_video_progress_table,
            _ensure_course_teachers_table,
            _ensure_settings_table,
            _ensure_grading_system_table,
            _ensure_certificate_requests_table,
            _ensure_certificate_templates_table,
            _ensure_certificate_template_fields,
            _ensure_course_certificate_template_column,
            _ensure_certificates_table,
            _ensure_default_passing_percentage_setting,
            _ensure_course_price_columns,
            _ensure_payment_settings_table,
            _ensure_payments_table,
            _verify_payment_schema,
        ):
            _run_migration(migration, connection)
        logger.info("Database '%s' initialized; all migrations applied.", database_name)
    finally:
        close_db_connection(connection)


def _ensure_course_certificate_template_column(connection):
    cursor = connection.cursor()
    if not _column_exists(cursor, "courses", "certificate_template_id"):
        cursor.execute(
            "ALTER TABLE courses ADD COLUMN certificate_template_id BIGINT UNSIGNED DEFAULT NULL"
        )

    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.STATISTICS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'courses' AND INDEX_NAME = 'idx_courses_certificate_template_id'"
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute(
            "ALTER TABLE courses ADD INDEX idx_courses_certificate_template_id (certificate_template_id)"
        )

    # Checked explicitly: MySQL 8 reports a duplicate FK name as 1826, not 1061.
    cursor.execute(
        "SELECT COUNT(*) FROM information_schema.TABLE_CONSTRAINTS "
        "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'courses' "
        "AND CONSTRAINT_NAME = 'fk_courses_certificate_template' AND CONSTRAINT_TYPE = 'FOREIGN KEY'"
    )
    if cursor.fetchone()[0] == 0:
        cursor.execute(
            "ALTER TABLE courses ADD CONSTRAINT fk_courses_certificate_template "
            "FOREIGN KEY (certificate_template_id) REFERENCES certificate_templates(id) "
            "ON UPDATE CASCADE ON DELETE SET NULL"
        )

    connection.commit()


def _ensure_note_summary_columns(connection):
    alterations = [
        "ALTER TABLE notes ADD COLUMN summary TEXT DEFAULT NULL",
        "ALTER TABLE notes ADD COLUMN summary_source VARCHAR(20) DEFAULT NULL",
        "ALTER TABLE notes ADD COLUMN summary_generated_at DATETIME DEFAULT NULL",
    ]
    cursor = connection.cursor()
    for statement in alterations:
        try:
            cursor.execute(statement)
        except mysql.connector.Error as exc:
            if exc.errno == 1060:
                continue
            raise
    connection.commit()


def _ensure_chapter_content_columns(connection):
    alterations = [
        "ALTER TABLE notes ADD COLUMN chapter_id BIGINT UNSIGNED DEFAULT NULL",
        "ALTER TABLE videos ADD COLUMN chapter_id BIGINT UNSIGNED DEFAULT NULL",
        "CREATE INDEX idx_notes_chapter_id ON notes (chapter_id)",
        "CREATE INDEX idx_videos_chapter_id ON videos (chapter_id)",
    ]
    cursor = connection.cursor()
    for statement in alterations:
        try:
            cursor.execute(statement)
        except mysql.connector.Error as exc:
            if exc.errno in (1060, 1061):
                continue
            raise
    connection.commit()


def _ensure_meeting_link_column(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            "ALTER TABLE class_schedules ADD COLUMN meeting_link VARCHAR(512) DEFAULT NULL"
        )
    except mysql.connector.Error as exc:
        if exc.errno != 1060:
            raise
    connection.commit()


def _ensure_video_progress_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS video_progress (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                student_id BIGINT UNSIGNED NOT NULL,
                video_id BIGINT UNSIGNED NOT NULL,
                completed TINYINT(1) NOT NULL DEFAULT 0,
                completed_at DATETIME DEFAULT NULL,
                PRIMARY KEY (id),
                UNIQUE KEY uk_video_progress_student_video (student_id, video_id),
                KEY idx_video_progress_video_id (video_id),
                KEY idx_video_progress_student_id (student_id),
                CONSTRAINT fk_video_progress_student
                    FOREIGN KEY (student_id) REFERENCES users(id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
                CONSTRAINT fk_video_progress_video
                    FOREIGN KEY (video_id) REFERENCES videos(id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
    except mysql.connector.Error:
        raise
    connection.commit()


def _ensure_course_teachers_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS course_teachers (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                course_id BIGINT UNSIGNED NOT NULL,
                teacher_id BIGINT UNSIGNED NOT NULL,
                is_primary TINYINT(1) NOT NULL DEFAULT 0,
                assigned_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                UNIQUE KEY uq_course_teachers_course_teacher (course_id, teacher_id),
                KEY idx_course_teachers_course_id (course_id),
                KEY idx_course_teachers_teacher_id (teacher_id),
                CONSTRAINT fk_course_teachers_course
                    FOREIGN KEY (course_id) REFERENCES courses(id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
                CONSTRAINT fk_course_teachers_teacher
                    FOREIGN KEY (teacher_id) REFERENCES users(id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        cursor.execute(
            """
            INSERT INTO course_teachers (course_id, teacher_id, is_primary)
            SELECT c.id, c.instructor_id, 1
            FROM courses c
            WHERE NOT EXISTS (
                SELECT 1 FROM course_teachers ct
                WHERE ct.course_id = c.id AND ct.teacher_id = c.instructor_id
            )
            """
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_settings_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                name VARCHAR(100) NOT NULL,
                value VARCHAR(255) DEFAULT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                UNIQUE KEY uq_settings_name (name)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_grading_system_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS grading_system (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                grade VARCHAR(5) NOT NULL,
                min_percentage DECIMAL(5,2) NOT NULL,
                max_percentage DECIMAL(5,2) NOT NULL,
                PRIMARY KEY (id),
                UNIQUE KEY uq_grading_system_grade (grade)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        cursor.execute("SELECT COUNT(*) FROM grading_system")
        row = cursor.fetchone()
        if not row or row[0] == 0:
            cursor.executemany(
                "INSERT INTO grading_system (grade, min_percentage, max_percentage) VALUES (%s, %s, %s)",
                [
                    ("A+", 90.00, 100.00),
                    ("A", 80.00, 89.99),
                    ("B", 70.00, 79.99),
                    ("C", 60.00, 69.99),
                    ("D", 50.00, 59.99),
                    ("F", 0.00, 49.99),
                ],
            )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_certificate_requests_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS certificate_requests (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                student_id BIGINT UNSIGNED NOT NULL,
                course_id BIGINT UNSIGNED NOT NULL,
                status ENUM('pending','approved','rejected') NOT NULL DEFAULT 'pending',
                requested_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                reviewed_at DATETIME DEFAULT NULL,
                reviewed_by BIGINT UNSIGNED DEFAULT NULL,
                PRIMARY KEY (id),
                UNIQUE KEY uq_certificate_requests_student_course (student_id, course_id),
                KEY idx_certificate_requests_student_id (student_id),
                KEY idx_certificate_requests_course_id (course_id),
                KEY idx_certificate_requests_reviewed_by (reviewed_by),
                CONSTRAINT fk_certificate_requests_student FOREIGN KEY (student_id) REFERENCES users(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT fk_certificate_requests_course FOREIGN KEY (course_id) REFERENCES courses(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT fk_certificate_requests_reviewed_by FOREIGN KEY (reviewed_by) REFERENCES users(id)
                    ON UPDATE CASCADE ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_certificate_templates_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS certificate_templates (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                template_name VARCHAR(255) NOT NULL,
                template_image VARCHAR(255) DEFAULT NULL,
                background_image VARCHAR(255) DEFAULT NULL,
                logo_image VARCHAR(255) DEFAULT NULL,
                director_signature_image VARCHAR(255) DEFAULT NULL,
                instructor_signature_image VARCHAR(255) DEFAULT NULL,
                student_name_x INT NOT NULL DEFAULT 400,
                student_name_y INT NOT NULL DEFAULT 350,
                student_name_size INT NOT NULL DEFAULT 28,
                student_name_font_size INT NOT NULL DEFAULT 28,
                student_name_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica-Bold',
                student_name_color VARCHAR(20) NOT NULL DEFAULT '#111111',
                student_name_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center',
                course_name_x INT NOT NULL DEFAULT 400,
                course_name_y INT NOT NULL DEFAULT 300,
                course_name_size INT NOT NULL DEFAULT 20,
                course_name_font_size INT NOT NULL DEFAULT 20,
                course_name_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica',
                course_name_color VARCHAR(20) NOT NULL DEFAULT '#333333',
                course_name_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center',
                issue_date_x INT NOT NULL DEFAULT 250,
                issue_date_y INT NOT NULL DEFAULT 180,
                issue_date_font_size INT NOT NULL DEFAULT 14,
                issue_date_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica',
                issue_date_color VARCHAR(20) NOT NULL DEFAULT '#333333',
                issue_date_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center',
                certificate_number_x INT NOT NULL DEFAULT 550,
                certificate_number_y INT NOT NULL DEFAULT 180,
                certificate_number_font_size INT NOT NULL DEFAULT 14,
                certificate_number_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica',
                certificate_number_color VARCHAR(20) NOT NULL DEFAULT '#333333',
                certificate_number_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center',
                title_x INT NOT NULL DEFAULT 400,
                title_y INT NOT NULL DEFAULT 500,
                title_font_size INT NOT NULL DEFAULT 22,
                title_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica-Bold',
                title_color VARCHAR(20) NOT NULL DEFAULT '#222222',
                title_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center',
                logo_x INT NOT NULL DEFAULT 100,
                logo_y INT NOT NULL DEFAULT 525,
                logo_width INT NOT NULL DEFAULT 120,
                logo_height INT NOT NULL DEFAULT 40,
                director_signature_image VARCHAR(255) DEFAULT NULL,
                director_signature_x INT NOT NULL DEFAULT 230,
                director_signature_y INT NOT NULL DEFAULT 85,
                director_signature_width INT NOT NULL DEFAULT 150,
                director_signature_height INT NOT NULL DEFAULT 50,
                instructor_signature_image VARCHAR(255) DEFAULT NULL,
                instructor_signature_x INT NOT NULL DEFAULT 620,
                instructor_signature_y INT NOT NULL DEFAULT 85,
                instructor_signature_width INT NOT NULL DEFAULT 150,
                instructor_signature_height INT NOT NULL DEFAULT 50,
                show_logo TINYINT(1) NOT NULL DEFAULT 1,
                show_issue_date TINYINT(1) NOT NULL DEFAULT 1,
                show_certificate_number TINYINT(1) NOT NULL DEFAULT 1,
                show_director_signature TINYINT(1) NOT NULL DEFAULT 1,
                show_instructor_signature TINYINT(1) NOT NULL DEFAULT 1,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_certificate_template_fields(connection):
    alterations = [
        "ALTER TABLE certificate_templates ADD COLUMN student_name_font_size INT NOT NULL DEFAULT 28",
        "ALTER TABLE certificate_templates ADD COLUMN student_name_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica-Bold'",
        "ALTER TABLE certificate_templates ADD COLUMN student_name_color VARCHAR(20) NOT NULL DEFAULT '#111111'",
        "ALTER TABLE certificate_templates ADD COLUMN student_name_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center'",
        "ALTER TABLE certificate_templates ADD COLUMN course_name_font_size INT NOT NULL DEFAULT 20",
        "ALTER TABLE certificate_templates ADD COLUMN course_name_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica'",
        "ALTER TABLE certificate_templates ADD COLUMN course_name_color VARCHAR(20) NOT NULL DEFAULT '#333333'",
        "ALTER TABLE certificate_templates ADD COLUMN course_name_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center'",
        "ALTER TABLE certificate_templates ADD COLUMN issue_date_font_size INT NOT NULL DEFAULT 14",
        "ALTER TABLE certificate_templates ADD COLUMN issue_date_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica'",
        "ALTER TABLE certificate_templates ADD COLUMN issue_date_color VARCHAR(20) NOT NULL DEFAULT '#333333'",
        "ALTER TABLE certificate_templates ADD COLUMN issue_date_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center'",
        "ALTER TABLE certificate_templates ADD COLUMN certificate_number_font_size INT NOT NULL DEFAULT 14",
        "ALTER TABLE certificate_templates ADD COLUMN certificate_number_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica'",
        "ALTER TABLE certificate_templates ADD COLUMN certificate_number_color VARCHAR(20) NOT NULL DEFAULT '#333333'",
        "ALTER TABLE certificate_templates ADD COLUMN certificate_number_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center'",
        "ALTER TABLE certificate_templates ADD COLUMN title_font_size INT NOT NULL DEFAULT 22",
        "ALTER TABLE certificate_templates ADD COLUMN title_font_family VARCHAR(100) NOT NULL DEFAULT 'Helvetica-Bold'",
        "ALTER TABLE certificate_templates ADD COLUMN title_color VARCHAR(20) NOT NULL DEFAULT '#222222'",
        "ALTER TABLE certificate_templates ADD COLUMN title_alignment ENUM('left','center','right') NOT NULL DEFAULT 'center'",
        "ALTER TABLE certificate_templates ADD COLUMN logo_x INT NOT NULL DEFAULT 100",
        "ALTER TABLE certificate_templates ADD COLUMN logo_y INT NOT NULL DEFAULT 525",
        "ALTER TABLE certificate_templates ADD COLUMN logo_width INT NOT NULL DEFAULT 120",
        "ALTER TABLE certificate_templates ADD COLUMN logo_height INT NOT NULL DEFAULT 40",
        "ALTER TABLE certificate_templates ADD COLUMN director_signature_image VARCHAR(255) DEFAULT NULL",
        "ALTER TABLE certificate_templates ADD COLUMN director_signature_x INT NOT NULL DEFAULT 230",
        "ALTER TABLE certificate_templates ADD COLUMN director_signature_y INT NOT NULL DEFAULT 85",
        "ALTER TABLE certificate_templates ADD COLUMN director_signature_width INT NOT NULL DEFAULT 150",
        "ALTER TABLE certificate_templates ADD COLUMN director_signature_height INT NOT NULL DEFAULT 50",
        "ALTER TABLE certificate_templates ADD COLUMN instructor_signature_image VARCHAR(255) DEFAULT NULL",
        "ALTER TABLE certificate_templates ADD COLUMN instructor_signature_x INT NOT NULL DEFAULT 620",
        "ALTER TABLE certificate_templates ADD COLUMN instructor_signature_y INT NOT NULL DEFAULT 85",
        "ALTER TABLE certificate_templates ADD COLUMN instructor_signature_width INT NOT NULL DEFAULT 150",
        "ALTER TABLE certificate_templates ADD COLUMN instructor_signature_height INT NOT NULL DEFAULT 50",
        "ALTER TABLE certificate_templates ADD COLUMN show_logo TINYINT(1) NOT NULL DEFAULT 1",
        "ALTER TABLE certificate_templates ADD COLUMN show_issue_date TINYINT(1) NOT NULL DEFAULT 1",
        "ALTER TABLE certificate_templates ADD COLUMN show_certificate_number TINYINT(1) NOT NULL DEFAULT 1",
        "ALTER TABLE certificate_templates ADD COLUMN show_director_signature TINYINT(1) NOT NULL DEFAULT 1",
        "ALTER TABLE certificate_templates ADD COLUMN show_instructor_signature TINYINT(1) NOT NULL DEFAULT 1",
    ]
    cursor = connection.cursor()
    for statement in alterations:
        try:
            cursor.execute(statement)
        except mysql.connector.Error as exc:
            if exc.errno in (1060, 1061):
                continue
            raise
    connection.commit()


def _ensure_certificates_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS certificates (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                student_id BIGINT UNSIGNED NOT NULL,
                course_id BIGINT UNSIGNED NOT NULL,
                template_id BIGINT UNSIGNED DEFAULT NULL,
                certificate_number VARCHAR(100) NOT NULL,
                issue_date DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                UNIQUE KEY uq_certificates_number (certificate_number),
                UNIQUE KEY uq_certificates_student_course (student_id, course_id),
                KEY idx_certificates_student_id (student_id),
                KEY idx_certificates_course_id (course_id),
                KEY idx_certificates_template_id (template_id),
                CONSTRAINT fk_certificates_student FOREIGN KEY (student_id) REFERENCES users(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT fk_certificates_course FOREIGN KEY (course_id) REFERENCES courses(id)
                    ON UPDATE CASCADE ON DELETE CASCADE,
                CONSTRAINT fk_certificates_template FOREIGN KEY (template_id) REFERENCES certificate_templates(id)
                    ON UPDATE CASCADE ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_default_passing_percentage_setting(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            INSERT INTO settings (name, value)
            SELECT %s, %s FROM DUAL
            WHERE NOT EXISTS (SELECT 1 FROM settings WHERE name = %s)
            """,
            ("passing_percentage", str(Config.PASSING_PERCENTAGE), "passing_percentage"),
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_course_price_columns(connection):
    # Existing courses default to 0.00, so they stay free until an admin sets a price.
    alterations = [
        ("price", "ALTER TABLE courses ADD COLUMN price DECIMAL(10,2) NOT NULL DEFAULT 0.00"),
        ("currency", "ALTER TABLE courses ADD COLUMN currency CHAR(3) NOT NULL DEFAULT 'INR'"),
    ]
    cursor = connection.cursor()
    for column, statement in alterations:
        if _column_exists(cursor, "courses", column):
            continue
        try:
            cursor.execute(statement)
        except mysql.connector.Error as exc:
            raise MigrationError(
                f"Migration _ensure_course_price_columns failed ({statement}): [{exc.errno}] {exc.msg}"
            ) from exc
        logger.info("Migration _ensure_course_price_columns: added courses.%s", column)
    connection.commit()


_REQUIRED_PAYMENT_COLUMNS = {
    "courses": {"price", "currency"},
    "payment_settings": {"id", "upi_id", "account_name", "qr_code_path", "payment_instructions", "updated_at", "updated_by"},
    "payments": {
        "id", "student_id", "course_id", "amount", "currency", "payment_method", "utr_number", "screenshot_path",
        "status", "admin_note", "verified_by", "verified_at", "created_at", "updated_at", "pending_key", "active_utr",
    },
}


def _verify_payment_schema(connection):
    """Fail loudly if the payment feature's schema is not actually present after migration."""
    cursor = connection.cursor()
    problems = []
    for table, required in _REQUIRED_PAYMENT_COLUMNS.items():
        missing = sorted(required - _table_columns(cursor, table))
        if missing:
            problems.append(f"{table} missing {', '.join(missing)}")
    if problems:
        raise MigrationError("Payment schema verification failed: " + "; ".join(problems))


def _ensure_payment_settings_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS payment_settings (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                upi_id VARCHAR(100) DEFAULT NULL,
                account_name VARCHAR(150) DEFAULT NULL,
                qr_code_path VARCHAR(255) DEFAULT NULL,
                payment_instructions TEXT DEFAULT NULL,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                updated_by BIGINT UNSIGNED DEFAULT NULL,
                PRIMARY KEY (id),
                CONSTRAINT fk_payment_settings_updated_by
                    FOREIGN KEY (updated_by) REFERENCES users(id)
                    ON UPDATE CASCADE
                    ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_payments_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS payments (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                student_id BIGINT UNSIGNED NOT NULL,
                course_id BIGINT UNSIGNED NOT NULL,
                amount DECIMAL(10,2) NOT NULL,
                currency CHAR(3) NOT NULL DEFAULT 'INR',
                payment_method VARCHAR(30) NOT NULL DEFAULT 'upi_manual',
                utr_number VARCHAR(40) NOT NULL,
                screenshot_path VARCHAR(255) NOT NULL,
                status ENUM('pending', 'approved', 'rejected') NOT NULL DEFAULT 'pending',
                admin_note VARCHAR(500) DEFAULT NULL,
                verified_by BIGINT UNSIGNED DEFAULT NULL,
                verified_at DATETIME DEFAULT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                pending_key VARCHAR(50) DEFAULT NULL,
                active_utr VARCHAR(40) GENERATED ALWAYS AS (
                    CASE WHEN status IN ('pending', 'approved') THEN utr_number ELSE NULL END
                ) STORED,
                PRIMARY KEY (id),
                UNIQUE KEY uq_payments_pending_student_course (pending_key),
                UNIQUE KEY uq_payments_active_utr (active_utr),
                KEY idx_payments_student_id (student_id),
                KEY idx_payments_course_id (course_id),
                KEY idx_payments_status (status),
                KEY idx_payments_utr_number (utr_number),
                KEY idx_payments_verified_by (verified_by),
                CONSTRAINT fk_payments_student
                    FOREIGN KEY (student_id) REFERENCES users(id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
                CONSTRAINT fk_payments_course
                    FOREIGN KEY (course_id) REFERENCES courses(id)
                    ON UPDATE CASCADE
                    ON DELETE CASCADE,
                CONSTRAINT fk_payments_verified_by
                    FOREIGN KEY (verified_by) REFERENCES users(id)
                    ON UPDATE CASCADE
                    ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def _ensure_study_planner_tasks_table(connection):
    cursor = connection.cursor()
    try:
        cursor.execute(
            """
            CREATE TABLE IF NOT EXISTS study_planner_tasks (
                id BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
                user_id BIGINT UNSIGNED NOT NULL,
                task_title VARCHAR(255) NOT NULL,
                status ENUM('pending','in_progress','completed') NOT NULL DEFAULT 'pending',
                due_date DATE DEFAULT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                KEY idx_study_planner_user_id (user_id),
                CONSTRAINT fk_study_planner_user
                    FOREIGN KEY (user_id) REFERENCES users(id)
                    ON DELETE CASCADE
                    ON UPDATE CASCADE
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
            """
        )
        connection.commit()
    except mysql.connector.Error:
        raise


def get_db_connection():
    config = get_db_config()
    connection = mysql.connector.connect(
        host=config["host"],
        port=config["port"],
        user=config["user"],
        password=config["password"],
        database=config["database"],
    )
    return connection


def close_db_connection(connection):
    if connection is not None:
        connection.close()


def test_database_connection():
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute("SELECT 1")
        result = cursor.fetchone()
        return result is not None and result[0] == 1
    finally:
        close_db_connection(connection)
