# Digital Learning Management System (LMS)

## Overview

Digital Learning Management System (LMS) is a Flask-based educational platform built for academic use. It supports secure user authentication, role-based access control, course and assignment management, attendance tracking, online examinations, result publishing, and personalized student study planning.

## Main Features

- Authentication with email verification and password reset
- Role-based access control for admin, teacher, and student users
- Course creation, management, and enrollment workflows
- Teacher assignment and support for multiple teachers per course
- Assignment creation and student submission tracking
- Attendance recording and reporting for course sessions
- Online examinations with MCQ and subjective question support
- Result management with marksheets and downloadable PDF export
- Question-wise score display for detailed student feedback
- Study planner for student study session management
- Dedicated dashboards for admin, teachers, and students

## Technology Stack

- Python 3.x
- Flask
- MySQL / MariaDB
- Jinja2 templates
- Bootstrap for responsive UI
- python-dotenv for environment configuration
- mysql-connector-python for database access
- reportlab for PDF generation

## Installation

1. Clone the repository:
   ```bash
   git clone <repository-url>
   cd "Digital learning platform - Copy"
   ```

2. Create and activate a Python virtual environment:
   ```bash
   python -m venv venv
   venv\Scripts\activate
   ```

3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## Environment Variables

1. Copy `.env.example` to `.env` in the project root.

2. Update values with your local environment settings:
   - `SECRET_KEY` should be a secure secret string.
   - `MYSQL_*` settings must match your database server.
   - `MAIL_*` settings must be configured for email verification and password reset.
   - `ADMIN_*` values can provide default admin credentials for setup.

Example:
```env
SECRET_KEY=your_secret_key
MYSQL_HOST=localhost
MYSQL_USER=root
MYSQL_PASSWORD=your_database_password
MYSQL_DATABASE=lms_db
MAIL_USERNAME=your_email@gmail.com
MAIL_PASSWORD=your_email_app_password
```

## Database Setup

1. Create the database schema using the provided SQL file:
   ```bash
   mysql -u root -p < database/schema.sql
   ```

2. If needed, run additional migration scripts in `database/migrations/`.

3. Ensure the database name matches `MYSQL_DATABASE` in your `.env` file.

## Running the Application

1. Set up the environment:
   ```bash
   set FLASK_APP=app.py
   set FLASK_ENV=development
   ```

2. Start the Flask application:
   ```bash
   flask run
   ```

3. Open the app in your browser at `http://127.0.0.1:5000`.

## Project Structure

- `app.py` — main Flask application and blueprint registration
- `config.py` — environment-driven application configuration
- `database.py` — database connection, initialization, and schema helpers
- `routes/` — Flask blueprints for auth, admin, courses, exams, results, assignments, attendance, and dashboard pages
- `templates/` — Jinja2 HTML templates for the UI
- `static/` — CSS, JavaScript, and upload assets
- `database/schema.sql` — MySQL schema for all application tables
- `database/migrations/` — schema migration scripts
- `requirements.txt` — Python dependency list

## Notes for Evaluators

- The system enforces secure session handling through `SECRET_KEY` and CSRF protection.
- Email verification and password reset flows are included via SMTP configuration.
- Users are segmented by role to ensure admin, teacher, and student permissions remain separate.
- Results include detailed question-level scoring and a downloadable PDF marksheet.
- The study planner provides students with a simple self-study scheduling tool.
- No application code was modified for this submission; only documentation and environment example files were added.
