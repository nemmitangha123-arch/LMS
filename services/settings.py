from database import close_db_connection, get_db_connection
from config import Config

DEFAULT_PASSING_PERCENTAGE = 40.0


def _fetch_setting(name: str):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            "SELECT id, name, value FROM settings WHERE name = %s",
            (name,),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


def get_setting(name: str, default=None):
    row = _fetch_setting(name)
    if not row or row.get("value") is None:
        return default
    return row["value"]


def set_setting(name: str, value):
    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        cursor.execute(
            """
            INSERT INTO settings (name, value)
            VALUES (%s, %s)
            ON DUPLICATE KEY UPDATE value = VALUES(value)
            """,
            (name, str(value)),
        )
        connection.commit()
    finally:
        close_db_connection(connection)


def get_passing_percentage():
    raw_value = get_setting("passing_percentage")
    if raw_value is None:
        return float(Config.PASSING_PERCENTAGE)
    try:
        return float(raw_value)
    except (TypeError, ValueError):
        return float(Config.PASSING_PERCENTAGE)


def set_passing_percentage(value):
    try:
        passing_percentage = float(value)
    except (TypeError, ValueError):
        raise ValueError("Passing percentage must be a numeric value.")

    if passing_percentage < 0 or passing_percentage > 100:
        raise ValueError("Passing percentage must be between 0 and 100.")

    set_setting("passing_percentage", passing_percentage)


def is_passing_percentage(percentage):
    try:
        return float(percentage) >= get_passing_percentage()
    except (TypeError, ValueError):
        return False
