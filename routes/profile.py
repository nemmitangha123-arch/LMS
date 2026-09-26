from PIL import Image
import os
import time

from flask import Blueprint, current_app, redirect, render_template, request, session, url_for
from mysql.connector import Error
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import secure_filename

from database import close_db_connection, get_db_connection
from routes.auth import login_required, revoke_trusted_devices
from services import security as security_service


profile_bp = Blueprint("profile", __name__, url_prefix="/profile")

ALLOWED_PROFILE_PHOTO_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}
PROFILE_PHOTO_MAX_SIZE = 2 * 1024 * 1024
PROFILE_PHOTO_SUBDIR = os.path.join("static", "uploads", "profile_photos")


def _get_profile_photo_upload_folder():
    upload_folder = os.path.join(current_app.root_path, PROFILE_PHOTO_SUBDIR)
    os.makedirs(upload_folder, exist_ok=True)
    return upload_folder


def _delete_profile_photo_from_disk(photo_path):
    if not photo_path or not photo_path.startswith("/static/uploads/profile_photos/"):
        return
    file_name = os.path.basename(photo_path)
    file_path = os.path.join(current_app.root_path, PROFILE_PHOTO_SUBDIR, file_name)
    try:
        if os.path.exists(file_path):
            os.remove(file_path)
    except OSError:
        pass


def _allowed_profile_photo_extension(filename):
    ext = os.path.splitext(filename)[1].lower()
    return ext in ALLOWED_PROFILE_PHOTO_EXTENSIONS


def _is_valid_profile_photo(file_storage):
    if not file_storage or not file_storage.filename:
        return False, "No file selected."

    filename = secure_filename(file_storage.filename)
    if not filename:
        return False, "Invalid file name."

    if not _allowed_profile_photo_extension(filename):
        return False, "Unsupported file type. Please upload JPG, JPEG, PNG, or WEBP."

    file_storage.stream.seek(0, os.SEEK_END)
    file_size = file_storage.stream.tell()
    file_storage.stream.seek(0)
    if file_size > PROFILE_PHOTO_MAX_SIZE:
        return False, "File size must be 2MB or less."

    content_type = (file_storage.content_type or "").lower()
    if content_type not in {"image/jpeg", "image/png", "image/webp"}:
        return False, "Invalid image MIME type."

    try:
        image = Image.open(file_storage.stream)
        image.verify()
        file_storage.stream.seek(0)
    except Exception:
        return False, "Uploaded file is not a valid image."

    return True, filename


def _fetch_user(user_id):
    connection = get_db_connection()
    try:
        cursor = connection.cursor(dictionary=True)
        cursor.execute(
            """
            SELECT id, full_name, email, role, status, created_at, updated_at,
                   profile_photo
            FROM users
            WHERE id = %s
            """,
            (user_id,),
        )
        return cursor.fetchone()
    finally:
        close_db_connection(connection)


@profile_bp.route("/", endpoint="view")
@login_required
def profile_view():
    user = _fetch_user(session["user_id"])
    if not user:
        session.clear()
        return redirect(url_for("auth.login"))
    return render_template("profile/view.html", user=user)


@profile_bp.route("/edit", methods=["GET", "POST"])
@login_required
def edit():
    user = _fetch_user(session["user_id"])
    if not user:
        session.clear()
        return redirect(url_for("auth.login"))

    error = None
    success = None

    if request.method == "POST":
        full_name = request.form.get("full_name", "").strip()
        email = request.form.get("email", "").strip().lower()
        remove_photo = request.form.get("remove_photo")
        profile_file = request.files.get("profile_photo")
        new_profile_photo = user.get("profile_photo")

        if not full_name:
            error = "Name is required."
        elif not email:
            error = "Email is required."
        elif remove_photo:
            new_profile_photo = None
        elif profile_file and profile_file.filename:
            valid, result = _is_valid_profile_photo(profile_file)
            if not valid:
                error = result
            else:
                filename = secure_filename(result)
                unique_name = f"profile_{user['id']}_{int(time.time())}_{filename}"
                upload_path = os.path.join(_get_profile_photo_upload_folder(), unique_name)
                try:
                    profile_file.save(upload_path)
                    if user.get("profile_photo"):
                        _delete_profile_photo_from_disk(user["profile_photo"])
                    new_profile_photo = f"/static/uploads/profile_photos/{unique_name}"
                except OSError:
                    error = "Unable to save uploaded photo. Please try again."

        if error is None:
            connection = get_db_connection()
            try:
                cursor = connection.cursor(dictionary=True)
                cursor.execute(
                    "SELECT id FROM users WHERE email = %s AND id != %s",
                    (email, session["user_id"]),
                )
                if cursor.fetchone():
                    error = "That email address is already in use."
                else:
                    cursor.execute(
                        """
                        UPDATE users
                        SET full_name = %s, email = %s, profile_photo = %s
                        WHERE id = %s
                        """,
                        (full_name, email, new_profile_photo, session["user_id"]),
                    )
                    connection.commit()
                    session["full_name"] = full_name
                    session["profile_photo"] = new_profile_photo
                    user = _fetch_user(session["user_id"])
                    success = "Profile updated successfully."
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template("profile/edit.html", user=user, error=error, success=success)


@profile_bp.route("/change-password", methods=["GET", "POST"])
@login_required
def change_password():
    error = None
    success = None

    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirm_password = request.form.get("confirm_password", "")

        if not current_password or not new_password or not confirm_password:
            error = "All password fields are required."
        elif new_password != confirm_password:
            error = "New passwords do not match."
        else:
            connection = get_db_connection()
            try:
                cursor = connection.cursor(dictionary=True)
                cursor.execute(
                    "SELECT password_hash FROM users WHERE id = %s",
                    (session["user_id"],),
                )
                row = cursor.fetchone()

                if not row or not check_password_hash(row["password_hash"], current_password):
                    error = "Current password is incorrect."
                else:
                    password_hash = generate_password_hash(new_password)
                    cursor.execute(
                        "UPDATE users SET password_hash = %s WHERE id = %s",
                        (password_hash, session["user_id"]),
                    )
                    # A password change ends every remembered device: the next login needs a fresh OTP.
                    revoke_trusted_devices(cursor, session["user_id"])
                    connection.commit()
                    success = "Your password has been changed."
                    security_service.send_security_email(
                        session["user_id"],
                        "Password changed",
                        "Your account password has been successfully changed.",
                        template_name="password_changed.html",
                        template_ctx={
                            "ip_address": request.headers.get("X-Forwarded-For", request.remote_addr),
                            "user_agent": request.headers.get("User-Agent"),
                        },
                    )
            except Error as exc:
                connection.rollback()
                error = str(exc)
            finally:
                close_db_connection(connection)

    return render_template(
        "profile/change_password.html",
        error=error,
        success=success,
    )
