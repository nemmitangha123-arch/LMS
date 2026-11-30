import os
print("RUNNING FROM:", os.getcwd())

from flask import Flask, jsonify, redirect, render_template, url_for, session
from flask_mail import Message
from werkzeug.exceptions import RequestEntityTooLarge

from config import Config
from database import initialize_database, test_database_connection
from extensions import mail
from flask_wtf import CSRFProtect
from routes import register_profile_blueprint
from routes.auth import auth_bp
from routes.assignments import assignments_bp
from routes.courses import courses_bp
from routes.dashboard import dashboard_bp
from routes.admin import admin_bp
from routes.attendance import attendance_bp
from routes.results import results_bp
from routes.exams import exams_bp
from services import security as security_service
from services.payments import format_money
from routes.security import security_bp
from routes.admin_security import admin_security_bp
from utils.static_versioning import init_static_versioning

csrf = CSRFProtect()


def create_app() -> Flask:
    app = Flask(__name__)
    app.config.from_object(Config)
    csrf.init_app(app)
    mail.init_app(app)

    try:
        initialize_database()
    except Exception:
        # Do not start with an out-of-date schema: every page would fail later with
        # confusing "Unknown column" errors instead of this clear migration error.
        app.logger.exception("Database initialization/migration failed. The application will not start.")
        raise

    app.register_blueprint(auth_bp)
    register_profile_blueprint(app)
    app.register_blueprint(courses_bp)
    app.register_blueprint(assignments_bp)
    app.register_blueprint(attendance_bp)
    app.register_blueprint(results_bp)
    app.register_blueprint(exams_bp)
    app.register_blueprint(dashboard_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(admin_security_bp)
    app.register_blueprint(security_bp)

    # {{ course.price|money(course.currency) }} -> "₹999"
    app.add_template_filter(format_money, "money")

    # url_for('static', filename='x.css') -> /static/x.css?v=<mtime>
    init_static_versioning(app)

    @app.route("/")
    def index():
        """
        Landing page route - shows landing page if user is not logged in,
        otherwise redirects to the appropriate dashboard based on user role.
        """
        if "user_id" in session:
            # User is logged in, redirect to their dashboard
            role = session.get("role")
            if role == "admin":
                return redirect(url_for("dashboard.admin_dashboard"))
            elif role == "teacher":
                return redirect(url_for("dashboard.teacher_dashboard"))
            elif role == "student":
                return redirect(url_for("dashboard.student_dashboard"))
            else:
                return redirect(url_for("dashboard.overview"))
        else:
            # User is not logged in, show landing page
            return render_template("landing.html")

    @app.route("/landing")
    def landing():
        """
        Public landing page route - always shows the landing page
        regardless of login status.
        """
        return render_template("landing.html")
    
    @app.route("/health/db")
    def health_db():
        try:
            connected = test_database_connection()
        except Exception as error:
            return jsonify({
                "status": "error",
                "database": app.config.get("MYSQL_DATABASE"),
                "error": str(error)
            }), 500

        if connected:
            return jsonify({
                "status": "ok",
                "database": app.config.get("MYSQL_DATABASE")
            })

        return jsonify({
            "status": "error",
            "database": app.config.get("MYSQL_DATABASE"),
            "error": "Database connection failed"
        }), 500

    @app.route("/test-email")
    def test_email():
        recipient = app.config.get("MAIL_TEST_RECIPIENT")
        if not recipient:
            return render_template(
                "test_email.html",
                success=False,
                message="Set MAIL_USERNAME or MAIL_TEST_RECIPIENT to your Gmail address.",
            )

        if not app.config.get("MAIL_PASSWORD"):
            return render_template(
                "test_email.html",
                success=False,
                message="Set MAIL_PASSWORD to your Gmail App Password.",
            )

        message = Message(
            subject="ProvatSoft LMS — Test Email",
            recipients=[recipient],
            body=(
                "This is a test email from your ProvatSoft LMS application.\n\n"
                "If you received this message, Flask-Mail and Gmail SMTP are configured correctly."
            ),
        )

        try:
            mail.send(message)
        except Exception as error:
            return render_template(
                "test_email.html",
                success=False,
                message=f"Failed to send test email: {error}",
            )

        return render_template(
            "test_email.html",
            success=True,
            message=f"Test email sent successfully to {recipient}.",
        )

    @app.route("/test-gemini")
    def test_gemini():
        api_key = app.config.get("GEMINI_API_KEY")
        if not api_key:
            return render_template(
                "test_gemini.html",
                success=False,
                message="Set GEMINI_API_KEY in your .env file.",
            )

        prompt = (
            "Summarize: Python is a programming language used for web development, "
            "AI and automation."
        )

        try:
            from google import genai

            client = genai.Client(api_key=api_key)
            response = client.models.generate_content(
                model="gemini-2.0-flash",
                contents=prompt,
            )
            summary = (response.text or "").strip()
            if not summary:
                return render_template(
                    "test_gemini.html",
                    success=False,
                    message="Gemini returned an empty response.",
                )
        except Exception as error:
            return render_template(
                "test_gemini.html",
                success=False,
                message=f"Gemini request failed: {error}",
            )

        return render_template(
            "test_gemini.html",
            success=True,
            prompt=prompt,
            response=summary,
        )

    @app.route("/db-test")
    def db_test():
        try:
            connected = test_database_connection()
            if connected:
                return jsonify({
                    "database": "connected"
                })
            return jsonify({
                "error": "Database connection failed"
            }), 500
        except Exception as error:
            return jsonify({
                "error": str(error)
            }), 500

    @app.errorhandler(RequestEntityTooLarge)
    def handle_request_entity_too_large(error):
        return render_template(
            "errors/413.html",
            max_size_mb=Config.MAX_CONTENT_LENGTH // (1024 * 1024),
        ), 413

    # Branded error pages (presentation only; status codes are unchanged).
    @app.errorhandler(403)
    def handle_forbidden(error):
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def handle_not_found(error):
        return render_template("errors/404.html"), 404

    @app.errorhandler(500)
    def handle_server_error(error):
        return render_template("errors/500.html"), 500

    @app.before_request
    def _update_session_activity():
        token = session.get("session_token")
        if token:
            try:
                security_service.update_session_activity(token)
            except Exception:
                pass

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
    host="0.0.0.0",
    port=5000,
    debug=True,
    use_reloader=False
)
