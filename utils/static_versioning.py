"""Automatic cache busting for static CSS/JS assets.

Every ``url_for('static', filename='css/theme.css')`` gets a ``?v=<mtime>``
query parameter, where ``<mtime>`` is the file's last-modified timestamp.
When a deployment changes a file its URL changes too, so browsers (and any
proxy/Apache cache in front of Passenger) fetch the new copy instead of
reusing a stale one. Unchanged files keep the same URL and stay cached.
"""

import os

from werkzeug.security import safe_join

VERSIONED_EXTENSIONS = (".css", ".js")


def init_static_versioning(app):
    @app.url_defaults
    def _add_static_version(endpoint, values):
        if endpoint != "static" or "v" in values:
            return
        filename = values.get("filename")
        if not filename or not filename.lower().endswith(VERSIONED_EXTENSIONS):
            return
        path = safe_join(app.static_folder, filename)
        if path is None:
            return
        try:
            values["v"] = int(os.stat(path).st_mtime)
        except OSError:
            # Missing file: leave the URL unversioned rather than failing the page.
            pass
