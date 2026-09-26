#!/usr/bin/env python3
"""
Email Verification System - Configuration & Prerequisites Checker
Runs before end-to-end testing to verify all components are properly configured.
"""

import sys
import os

# Add project to path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

def check_environment():
    """Check .env file and configuration."""
    print("\n" + "="*80)
    print("CHECKING ENVIRONMENT CONFIGURATION")
    print("="*80)
    
    from dotenv import load_dotenv
    load_dotenv()
    
    checks = {
        "MAIL_SERVER": os.getenv("MAIL_SERVER"),
        "MAIL_PORT": os.getenv("MAIL_PORT"),
        "MAIL_USE_TLS": os.getenv("MAIL_USE_TLS"),
        "MAIL_USE_SSL": os.getenv("MAIL_USE_SSL"),
        "MAIL_USERNAME": os.getenv("MAIL_USERNAME"),
        "MAIL_PASSWORD": "***SET***" if os.getenv("MAIL_PASSWORD") else "NOT SET",
        "MAIL_DEFAULT_SENDER": os.getenv("MAIL_DEFAULT_SENDER"),
        "MYSQL_HOST": os.getenv("MYSQL_HOST"),
        "MYSQL_USER": os.getenv("MYSQL_USER"),
        "MYSQL_DATABASE": os.getenv("MYSQL_DATABASE"),
    }
    
    for key, value in checks.items():
        status = "✓" if value and value != "NOT SET" else "✗"
        print(f"{status} {key:30} = {value}")
    
    return all(checks.values())

def check_database():
    """Check database connection and schema."""
    print("\n" + "="*80)
    print("CHECKING DATABASE CONNECTION & SCHEMA")
    print("="*80)
    
    try:
        from database import get_db_connection, close_db_connection
        
        print("✓ Database module imported")
        
        connection = get_db_connection()
        cursor = connection.cursor()
        
        print("✓ Database connection established")
        
        # Check users table exists
        cursor.execute("SHOW TABLES LIKE 'users'")
        if cursor.fetchone():
            print("✓ 'users' table exists")
        else:
            print("✗ 'users' table NOT found")
            return False
        
        # Check verification columns
        columns_to_check = [
            "is_verified",
            "verification_token",
            "verification_sent_at",
            "status"
        ]
        
        cursor.execute("SHOW COLUMNS FROM users")
        existing_columns = {row[0] for row in cursor.fetchall()}
        
        for col in columns_to_check:
            if col in existing_columns:
                print(f"✓ Column '{col}' exists")
            else:
                print(f"✗ Column '{col}' NOT found")
                return False
        
        close_db_connection(connection)
        return True
        
    except Exception as e:
        print(f"✗ Database check failed: {repr(e)}")
        return False

def check_flask_mail():
    """Check Flask-Mail configuration."""
    print("\n" + "="*80)
    print("CHECKING FLASK-MAIL SETUP")
    print("="*80)
    
    try:
        from app import create_app
        
        print("✓ Flask app created")
        
        app = create_app()
        
        print("✓ App instantiated")
        
        with app.app_context():
            from extensions import mail
            from config import Config
            
            print("✓ Extensions imported")
            
            # Check config
            mail_config = {
                "MAIL_SERVER": app.config.get("MAIL_SERVER"),
                "MAIL_PORT": app.config.get("MAIL_PORT"),
                "MAIL_USE_TLS": app.config.get("MAIL_USE_TLS"),
                "MAIL_USERNAME": app.config.get("MAIL_USERNAME"),
                "MAIL_PASSWORD": "***SET***" if app.config.get("MAIL_PASSWORD") else "NOT SET",
            }
            
            print("\nFlask-Mail Configuration:")
            for key, value in mail_config.items():
                print(f"  {key:20} = {value}")
            
            # Test basic message creation
            try:
                from flask_mail import Message
                test_msg = Message(
                    subject="Test",
                    recipients=["test@example.com"],
                    body="Test"
                )
                print("\n✓ Message object created successfully")
                return True
            except Exception as e:
                print(f"\n✗ Failed to create Message: {repr(e)}")
                return False
        
    except Exception as e:
        print(f"✗ Flask-Mail check failed: {repr(e)}")
        import traceback
        traceback.print_exc()
        return False

def check_auth_module():
    """Check auth module can be imported."""
    print("\n" + "="*80)
    print("CHECKING AUTH MODULE")
    print("="*80)
    
    try:
        from routes.auth import (
            auth_bp,
            _generate_token,
            _send_verification_email,
            _set_verification_token,
            PENDING_VERIFICATION_STATUS
        )
        
        print("✓ Auth module imported")
        print(f"✓ PENDING_VERIFICATION_STATUS = '{PENDING_VERIFICATION_STATUS}'")
        
        # Test token generation
        token = _generate_token()
        print(f"✓ Token generated: {token[:20]}...{token[-10:]}")
        print(f"✓ Token length: {len(token)} characters")
        
        return True
        
    except Exception as e:
        print(f"✗ Auth module check failed: {repr(e)}")
        import traceback
        traceback.print_exc()
        return False

def print_summary(results):
    """Print summary of all checks."""
    print("\n" + "="*80)
    print("AUDIT SUMMARY")
    print("="*80)
    
    all_passed = all(results.values())
    
    for check_name, passed in results.items():
        status = "✓ PASS" if passed else "✗ FAIL"
        print(f"{status:8} {check_name}")
    
    print("\n" + "="*80)
    if all_passed:
        print("✓ ALL CHECKS PASSED - Ready for end-to-end testing")
        print("\nNext steps:")
        print("1. Start Flask app: python app.py")
        print("2. Navigate to: http://localhost:5000/auth/register")
        print("3. Fill in test user details")
        print("4. Submit registration")
        print("5. Watch terminal for DEBUG output")
        print("6. Check console for 'DEBUG EMAIL SENT SUCCESSFULLY'")
    else:
        print("✗ SOME CHECKS FAILED - Fix issues above before testing")
    print("="*80 + "\n")
    
    return all_passed

if __name__ == "__main__":
    results = {
        "Environment Configuration": check_environment(),
        "Database Setup": check_database(),
        "Flask-Mail Configuration": check_flask_mail(),
        "Auth Module": check_auth_module(),
    }
    
    success = print_summary(results)
    sys.exit(0 if success else 1)
