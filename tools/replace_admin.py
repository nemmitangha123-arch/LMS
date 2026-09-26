"""Safely replace the LMS administrator account.

Usage (from the project root):
    py tools\\replace_admin.py create                 # interactive; password is typed hidden
    py tools\\replace_admin.py show --new-id N        # side-by-side view of admin accounts (read-only)
    py tools\\replace_admin.py deactivate --old-id O --new-id N --yes
    py tools\\replace_admin.py verify                 # final admin listing (read-only)

The password is hashed with the same Werkzeug generate_password_hash() used by
registration/login. It is never printed, logged, or written to any file.
The old admin is never deleted: 'deactivate' sets only users.status = 'inactive'.
"""

import argparse
import getpass
import os
import re
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
os.chdir(PROJECT_ROOT)

from dotenv import load_dotenv

load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

from flask import Flask, session
from mysql.connector import Error
from werkzeug.security import check_password_hash, generate_password_hash

from config import Config
from database import close_db_connection, get_db_connection
from utils.security_utils import validate_password_strength

_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
# Tables whose history must survive the switch (counts are compared before/after).
_HISTORY_REFERENCES = (
    ("certificate_requests", "reviewed_by"),
    ("payments", "verified_by"),
    ("payment_settings", "updated_by"),
    ("login_otps", "user_id"),
    ("trusted_devices", "user_id"),
    ("login_audit_logs", "user_id"),
    ("user_sessions", "user_id"),
    ("notifications", "user_id"),
)


def _fetch_user(cursor, user_id):
    cursor.execute(
        """
        SELECT id, full_name, email, role, phone, status, is_verified, created_at, updated_at,
               SUBSTRING_INDEX(password_hash, '$', 1) AS hash_method
        FROM users WHERE id = %s
        """,
        (user_id,),
    )
    return cursor.fetchone()


def _reference_counts(cursor, user_id):
    counts = {}
    for table, column in _HISTORY_REFERENCES:
        try:
            cursor.execute(f"SELECT COUNT(*) AS n FROM `{table}` WHERE `{column}` = %s", (user_id,))
            counts[f"{table}.{column}"] = cursor.fetchone()["n"]
        except Error:
            counts[f"{table}.{column}"] = "n/a"
    return counts


def _print_admins(cursor):
    cursor.execute(
        "SELECT id, full_name, email, role, status, is_verified FROM users WHERE role = 'admin' ORDER BY id"
    )
    rows = cursor.fetchall()
    print("\nSELECT id, full_name, email, role, status, is_verified FROM users WHERE role = 'admin';")
    print(f"{'id':>4}  {'full_name':<24} {'email':<34} {'role':<6} {'status':<22} is_verified")
    for row in rows:
        print(
            f"{row['id']:>4}  {row['full_name'][:24]:<24} {row['email'][:34]:<34} {row['role']:<6} "
            f"{row['status']:<22} {row['is_verified']}"
        )


def _check_admin_authorization(user_id):
    """Run the application's real login_required + role_required('admin') decorators
    (including the database status re-check) against this user id."""
    from routes.auth import auth_bp, login_required, role_required

    app = Flask(__name__, root_path=PROJECT_ROOT, template_folder=os.path.join(PROJECT_ROOT, "templates"))
    app.config.from_object(Config)
    app.register_blueprint(auth_bp)

    @login_required
    @role_required("admin")
    def _protected_admin_view():
        return "ADMIN_OK"

    with app.test_request_context("/admin/probe"):
        session["user_id"] = user_id
        session["role"] = "admin"
        result = _protected_admin_view()
    return result == "ADMIN_OK"


def cmd_create(_args):
    print("Create a new administrator (nothing is changed until you confirm at the end).\n")
    full_name = input("New admin full name: ").strip()
    email = input("New admin email (must receive login codes): ").strip().lower()
    phone = input("New admin phone (optional, press Enter to skip): ").strip() or None

    if not full_name or len(full_name) > 150:
        print("Full name is required (max 150 characters).")
        return 1
    if not _EMAIL_PATTERN.match(email) or len(email) > 150:
        print("Please enter a valid email address (max 150 characters).")
        return 1
    if phone and len(phone) > 20:
        print("Phone must be 20 characters or fewer.")
        return 1

    password = getpass.getpass("New admin password (hidden): ")
    confirm = getpass.getpass("Confirm password (hidden): ")
    if password != confirm:
        print("Passwords do not match. Nothing was changed.")
        return 1
    strength = validate_password_strength(password)
    if not strength["valid"]:
        print("Password rejected by the LMS password policy: " + " ".join(strength["errors"]))
        return 1

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT id, role FROM users WHERE LOWER(email) = %s", (email,))
        existing = cursor.fetchone()
        if existing:
            print(f"A user with this email already exists (id={existing['id']}, role={existing['role']}). Nothing was changed.")
            return 1

        answer = input(f"\nCreate admin '{full_name}' <{email}>? Type YES to continue: ").strip()
        if answer != "YES":
            print("Cancelled. Nothing was changed.")
            return 1

        password_hash = generate_password_hash(password)
        cursor.execute(
            """
            INSERT INTO users (full_name, email, password_hash, role, phone, status, is_verified,
                               verification_token, verification_sent_at, reset_token, reset_token_expires_at)
            VALUES (%s, %s, %s, 'admin', %s, 'active', 1, NULL, NULL, NULL, NULL)
            """,
            (full_name, email, password_hash, phone),
        )
        new_id = cursor.lastrowid
        connection.commit()
    except Error as exc:
        connection.rollback()
        print(f"Database error, nothing was created: {exc.msg if hasattr(exc, 'msg') else exc}")
        return 1
    finally:
        close_db_connection(connection)

    print(f"\nCreated new admin user id={new_id}. Verifying...")
    ok = _verify_new_admin(new_id, email, password)
    del password, confirm
    return 0 if ok else 1


def _verify_new_admin(new_id, email, password):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        user = _fetch_user(cursor, new_id)
        cursor.execute("SELECT password_hash FROM users WHERE id = %s", (new_id,))
        stored_hash = cursor.fetchone()["password_hash"]
        # Same lookup the login route performs.
        cursor.execute(
            "SELECT id, status, is_verified, password_hash FROM users WHERE email = %s", (email.strip().lower(),)
        )
        login_row = cursor.fetchone()
    finally:
        close_db_connection(connection)

    expected_method = generate_password_hash("probe").split("$", 1)[0].split(":", 1)[0]
    checks = [
        ("user exists", user is not None),
        ("role = admin", bool(user) and user["role"] == "admin"),
        ("status = active", bool(user) and user["status"] == "active"),
        ("is_verified = 1", bool(user) and user["is_verified"] == 1),
        ("password stored as a hash, not plain text", stored_hash != password and "$" in stored_hash),
        (f"hash made by Werkzeug generate_password_hash ({expected_method})", stored_hash.startswith(expected_method + ":")),
        ("login lookup finds the account by email", bool(login_row) and login_row["id"] == new_id),
        ("login checks pass: verified + active + check_password_hash",
         bool(login_row) and login_row["is_verified"] == 1 and login_row["status"] == "active"
         and check_password_hash(login_row["password_hash"], password)),
        ("wrong password is rejected", bool(login_row) and not check_password_hash(login_row["password_hash"], password + "x")),
    ]
    try:
        checks.append(("admin authorization (login_required + role_required('admin'))", _check_admin_authorization(new_id)))
    except Exception as exc:
        checks.append((f"admin authorization check raised {type(exc).__name__}", False))

    for label, passed in checks:
        print(f"  [{'PASS' if passed else 'FAIL'}] {label}")
    all_ok = all(passed for _, passed in checks)
    print("\nNEW ADMIN VERIFIED." if all_ok else "\nVERIFICATION FAILED - do not deactivate the old admin.")
    return all_ok


def cmd_show(args):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute("SELECT id FROM users WHERE role = 'admin' AND id <> %s ORDER BY id", (args.new_id,))
        old_ids = [row["id"] for row in cursor.fetchall()]
        accounts = [("NEW", args.new_id)] + [("OLD", old_id) for old_id in old_ids]
        for label, user_id in accounts:
            user = _fetch_user(cursor, user_id)
            print(f"\n=== {label} admin ===")
            if not user:
                print("  (not found)")
                continue
            for key in ("id", "full_name", "email", "role", "phone", "status", "is_verified", "hash_method", "created_at"):
                print(f"  {key:<12} {user[key]}")
            print("  history refs:", _reference_counts(cursor, user_id))
        _print_admins(cursor)
    finally:
        close_db_connection(connection)
    return 0


def cmd_deactivate(args):
    if not args.yes:
        print("Refusing to run without --yes.")
        return 1
    if args.old_id == args.new_id:
        print("Old and new admin ids must differ.")
        return 1

    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        new_admin = _fetch_user(cursor, args.new_id)
        if not new_admin or new_admin["role"] != "admin" or new_admin["status"] != "active" or new_admin["is_verified"] != 1:
            print("New admin is not an active, verified admin. Nothing was changed.")
            return 1
        old_admin = _fetch_user(cursor, args.old_id)
        if not old_admin or old_admin["role"] != "admin":
            print("Old account is not an admin. Nothing was changed.")
            return 1

        before = _reference_counts(cursor, args.old_id)
        cursor.execute(
            "UPDATE users SET status = 'inactive' WHERE id = %s AND role = 'admin' AND status = 'active'",
            (args.old_id,),
        )
        if cursor.rowcount != 1:
            connection.rollback()
            print("Old admin was not in 'active' status; nothing was changed.")
            return 1
        connection.commit()
        after = _reference_counts(cursor, args.old_id)

        print(f"Old admin id={args.old_id} status set to 'inactive'. No rows were deleted.")
        print("History references before:", before)
        print("History references after: ", after)
        print("History preserved:", before == after)
        _print_admins(cursor)
    except Error as exc:
        connection.rollback()
        print(f"Database error, nothing was changed: {exc.msg if hasattr(exc, 'msg') else exc}")
        return 1
    finally:
        close_db_connection(connection)
    return 0


def cmd_verify(_args):
    connection = get_db_connection()
    try:
        _print_admins(connection.cursor(dictionary=True))
    finally:
        close_db_connection(connection)
    return 0


def main():
    parser = argparse.ArgumentParser(description="Safely replace the LMS administrator account.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("create", help="Create and verify a new admin (interactive).")
    show = sub.add_parser("show", help="Show new and old admin accounts side by side (read-only).")
    show.add_argument("--new-id", type=int, required=True)
    deactivate = sub.add_parser("deactivate", help="Set the old admin's status to 'inactive'.")
    deactivate.add_argument("--old-id", type=int, required=True)
    deactivate.add_argument("--new-id", type=int, required=True)
    deactivate.add_argument("--yes", action="store_true")
    sub.add_parser("verify", help="Print the final admin listing (read-only).")
    args = parser.parse_args()
    return {"create": cmd_create, "show": cmd_show, "deactivate": cmd_deactivate, "verify": cmd_verify}[args.command](args)


if __name__ == "__main__":
    raise SystemExit(main())
