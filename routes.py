from functools import wraps

from flask import Blueprint, abort, redirect, render_template, request, session, url_for
from mysql.connector import Error
from werkzeug.security import check_password_hash, generate_password_hash

from database import close_db_connection, get_db_connection


auth_bp = Blueprint("auth", __name__, url_prefix="/auth")


def login_required(view_func):
    @wraps(view_func)
    def wrapper(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("auth.login"))
        return view_func(*args, **kwargs)

    return wrapper


def role_required(*allowed_roles):
    def decorator(view_func):
        @wraps(view_func)
        def wrapper(*args, **kwargs):
            current_role = session.get("role")
            if current_role not in allowed_roles:
                abort(403)
            return view_func(*args, **kwargs)

        return wrapper

    return decorator


@auth_bp.route("/register", methods=["GET", "POST"])
def register():
    error = None
    success = None

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        confirm_password = request.form.get("confirm_password", "")
        role = request.form.get("role", "").strip()

        if not all([full_name, email, password, confirm_password, role]):
            error = "Please complete all fields."
        elif password != confirm_password:
            error = "Passwords do not match."
        elif role not in {"student", "teacher"}:
            error = "Only student and teacher registrations are allowed."
        else:
            connection = get_db_connection()
            try:
                cursor = connection.cursor()
                cursor.execute("SELECT id FROM users WHERE email = %s", (email,))
                if cursor.fetchone():
                    error = "This email is already registered."
                else:
                    password_hash = generate_password_hash(password)
                    cursor.execute(
                        """
                        INSERT INTO users (full_name, email, password_hash, role, status)
                        VALUES (%s, %s, %s, %s, 'pending_verification')
                        """,
                        (full_name, email, password_hash, role),
                    )
                    connection.commit()
                    session.clear()
                    session["user_id"] = cursor.lastrowid
                    session["full_name"] = full_name
                    session["role"] = role
                    success = "Registration successful. You are now logged in."
                    return redirect(url_for("dashboard.overview"))
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template("auth/register.html", error=error, success=success)


@auth_bp.route("/login", methods=["GET", "POST"])
def login():
    error = None

    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")

        if not email or not password:
            error = "Email and password are required."
        else:
            connection = get_db_connection()
            try:
                cursor = connection.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id, full_name, email, role, password_hash, status FROM users WHERE email = %s",
                    (email,),
                )
                user = cursor.fetchone()

                if not user:
                    error = "Invalid email or password."
                elif user["status"] != "active":
                    error = "Your email address is not verified."
                elif not check_password_hash(user["password_hash"], password):
                    error = "Invalid email or password."
                else:
                    session.clear()
                    session["user_id"] = user["id"]
                    session["full_name"] = user["full_name"]
                    session["role"] = user["role"]
                    return redirect(url_for("dashboard.overview"))
            except Error as exc:
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template("auth/login.html", error=error)


@auth_bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("auth.login"))
