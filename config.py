import os

from dotenv import load_dotenv

load_dotenv()


class Config:
    SECRET_KEY = os.getenv("SECRET_KEY")
    if not SECRET_KEY:
        raise RuntimeError("SECRET_KEY environment variable is required for session security.")
    DEBUG = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = not DEBUG
    WTF_CSRF_ENABLED = True

    MYSQL_HOST = os.getenv("MYSQL_HOST", "localhost")
    MYSQL_PORT = int(os.getenv("MYSQL_PORT", "3306"))
    MYSQL_USER = os.getenv("MYSQL_USER", "root")
    MYSQL_PASSWORD = os.getenv("MYSQL_PASSWORD")
    MYSQL_DATABASE = os.getenv("MYSQL_DATABASE", "lms_db")
    PASSING_PERCENTAGE = int(os.getenv("PASSING_PERCENTAGE", "40"))
    MAX_CONTENT_LENGTH = 20 * 1024 * 1024  # 20 MB upload limit

    # Gmail SMTP (use an App Password: https://myaccount.google.com/apppasswords)
    MAIL_SERVER = os.getenv("MAIL_SERVER", "smtp.gmail.com")
    MAIL_PORT = int(os.getenv("MAIL_PORT", "587"))
    MAIL_USE_TLS = os.getenv("MAIL_USE_TLS", "true").lower() == "true"
    MAIL_USE_SSL = os.getenv("MAIL_USE_SSL", "false").lower() == "true"
    MAIL_USERNAME = os.getenv("MAIL_USERNAME")
    MAIL_PASSWORD = os.getenv("MAIL_PASSWORD")
    MAIL_DEFAULT_SENDER = os.getenv("MAIL_DEFAULT_SENDER") or MAIL_USERNAME
    MAIL_TEST_RECIPIENT = os.getenv("MAIL_TEST_RECIPIENT") or MAIL_USERNAME

    # Public contact details shown in the landing-page footer. Optional: the footer falls
    # back to MAIL_DEFAULT_SENDER (the address security e-mails already give as the support
    # contact) and shows a phone number only when SUPPORT_PHONE is set.
    SUPPORT_EMAIL = os.getenv("SUPPORT_EMAIL")
    SUPPORT_PHONE = os.getenv("SUPPORT_PHONE")

    GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

    # Manual UPI payments (QR + UTR + screenshot, verified by an admin)
    PAYMENT_SCREENSHOT_MAX_BYTES = int(os.getenv("PAYMENT_SCREENSHOT_MAX_BYTES", str(5 * 1024 * 1024)))
    PAYMENT_QR_MAX_BYTES = int(os.getenv("PAYMENT_QR_MAX_BYTES", str(2 * 1024 * 1024)))
    # Payment screenshots are private: stored outside /static and served only via an authorised route.
    PAYMENT_SCREENSHOT_FOLDER = os.getenv("PAYMENT_SCREENSHOT_FOLDER") or os.path.join(
        os.path.dirname(os.path.abspath(__file__)), "private_uploads", "payment_screenshots"
    )
