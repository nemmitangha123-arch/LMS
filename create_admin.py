import os
import sys
import getpass

from mysql.connector import Error
from werkzeug.security import generate_password_hash

from database import close_db_connection, get_db_connection


DEFAULT_ADMIN_FULL_NAME = os.getenv("ADMIN_FULL_NAME", "Default Admin")
DEFAULT_ADMIN_EMAIL = os.getenv("ADMIN_EMAIL", "admin@example.com")
DEFAULT_ADMIN_PASSWORD = os.getenv("ADMIN_PASSWORD")


def get_mysql_config():
    host = os.getenv("MYSQL_HOST") or input("MySQL host [localhost]: ") or "localhost"
    user = os.getenv("MYSQL_USER") or input("MySQL user [root]: ") or "root"
    password = os.getenv("MYSQL_PASSWORD") or getpass.getpass("MySQL password: ")
    database = os.getenv("MYSQL_DATABASE") or input("MySQL database [lms_db]: ") or "lms_db"
    return dict(host=host, user=user, password=password, database=database)


def get_db_connection():
    config = get_mysql_config()
    import mysql.connector

    return mysql.connector.connect(
        host=config["host"],
        user=config["user"],
        password=config["password"],
        database=config["database"],
    )


def get_or_create_connection():
    return get_db_connection()


def admin_exists(connection):
    cursor = connection.cursor(dictionary=True)
    cursor.execute("SELECT id FROM users WHERE role = %s LIMIT 1", ("admin",))
    return cursor.fetchone() is not None


ACTIVE_STATUS = "active"


def create_admin(connection, full_name, email, password):
    password_hash = generate_password_hash(password)
    cursor = connection.cursor()
    cursor.execute(
        """
        INSERT INTO users (full_name, email, password_hash, role, status, is_verified)
        VALUES (%s, %s, %s, 'admin', %s, 1)
        """,
        (full_name, email, password_hash, ACTIVE_STATUS),
    )
    connection.commit()
    return cursor.lastrowid


def main():
    full_name = DEFAULT_ADMIN_FULL_NAME
    email = DEFAULT_ADMIN_EMAIL
    password = DEFAULT_ADMIN_PASSWORD

    if not email:
        print("ADMIN_EMAIL is required.", file=sys.stderr)
        return 1

    if not password:
        print("ADMIN_PASSWORD is required.", file=sys.stderr)
        return 1

    connection = get_or_create_connection()
    try:
        if admin_exists(connection):
            print("Admin account already exists. Skipping creation.")
            return 0

        user_id = create_admin(connection, full_name, email, password)
        print(f"Admin account created successfully. User ID: {user_id}")
        print(f"Email: {email}")
        print("Password: [hidden]")
        return 0
    except Error as exc:
        connection.rollback()
        print(f"Database error: {exc}", file=sys.stderr)
        return 1
    finally:
        close_db_connection(connection)


if __name__ == "__main__":
    raise SystemExit(main())
