from typing import List, Dict

from database import close_db_connection, get_db_connection

DEFAULT_GRADING_SYSTEM = [
    {"grade": "A+", "min_percentage": 90.00, "max_percentage": 100.00},
    {"grade": "A", "min_percentage": 80.00, "max_percentage": 89.99},
    {"grade": "B", "min_percentage": 70.00, "max_percentage": 79.99},
    {"grade": "C", "min_percentage": 60.00, "max_percentage": 69.99},
    {"grade": "D", "min_percentage": 50.00, "max_percentage": 59.99},
    {"grade": "F", "min_percentage": 0.00, "max_percentage": 49.99},
]


def _fetch_grading_rows() -> List[Dict]:
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, grade, min_percentage, max_percentage
            FROM grading_system
            ORDER BY min_percentage DESC, max_percentage DESC
            """
        )
        rows = cursor.fetchall()
        return [
            {
                "id": row["id"],
                "grade": row["grade"],
                "min_percentage": float(row["min_percentage"]),
                "max_percentage": float(row["max_percentage"]),
            }
            for row in rows
        ]
    except Exception:
        return []
    finally:
        close_db_connection(connection)


def get_grading_system() -> List[Dict]:
    grading_rows = _fetch_grading_rows()
    return grading_rows if grading_rows else DEFAULT_GRADING_SYSTEM


def get_grade_by_percentage(percentage: float) -> str:
    try:
        percentage_value = float(percentage)
    except (TypeError, ValueError):
        return "F"

    grading_system = get_grading_system()
    for grade_row in grading_system:
        if percentage_value >= grade_row["min_percentage"] and percentage_value <= grade_row["max_percentage"]:
            return grade_row["grade"]
    return "F"


def insert_default_grading_system() -> None:
    grading_system = get_grading_system()
    if grading_system and grading_system != DEFAULT_GRADING_SYSTEM:
        return

    connection = get_db_connection()
    try:
        cursor = connection.cursor()
        for entry in DEFAULT_GRADING_SYSTEM:
            cursor.execute(
                """
                INSERT IGNORE INTO grading_system (grade, min_percentage, max_percentage)
                VALUES (%s, %s, %s)
                """,
                (entry["grade"], entry["min_percentage"], entry["max_percentage"]),
            )
        connection.commit()
    finally:
        close_db_connection(connection)
