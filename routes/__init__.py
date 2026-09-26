# Blueprint package for LMS routes.


def register_profile_blueprint(app):
    """Register profile routes (endpoint namespace: profile.*)."""
    from routes.profile import profile_bp

    app.register_blueprint(profile_bp)
