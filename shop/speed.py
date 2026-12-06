"""Faster pages on slow mobile data: compressed CSS/JS and long browser caching for static files.

- Every url_for('static', ...) link gets ?v=<file's modification time>, so a file's address changes
  when the file changes. Browsers may then keep static files for a year ("immutable") and still
  get new versions straight away.
- CSS, JavaScript, SVG, JSON and similar text files are sent gzip-compressed when the browser
  accepts it (Bootstrap's CSS: 158 KB -> about 23 KB). The compressed copy is kept in memory.
  Caddy (the Docker setup) also compresses; this covers hosts without it and your own computer.
  HTML pages are not compressed here (left to Caddy), so no page with a form token is involved.
"""
import gzip
import os
import threading

from flask import request

COMPRESSIBLE = ('text/css', 'application/javascript', 'text/javascript', 'image/svg+xml', 'application/json',
                'application/manifest+json', 'text/plain', 'application/xml', 'text/xml')
YEAR = 365 * 24 * 3600
_gzip_cache = {}            # (path, mtime) -> compressed bytes
_mtimes = {}
_lock = threading.Lock()


def _static_version(app, filename):
    path = os.path.join(app.static_folder, filename)
    try:
        return int(os.path.getmtime(path))
    except OSError:
        return None


def init_app(app):
    @app.url_defaults
    def add_static_version(endpoint, values):
        if endpoint == 'static' and 'filename' in values and 'v' not in values:
            version = _static_version(app, values['filename'])
            if version:
                values['v'] = version

    @app.after_request
    def speed_up_static(response):
        if request.endpoint != 'static' or response.status_code != 200:
            return response
        if request.args.get('v') or request.view_args.get('filename', '').startswith('vendor/'):
            # vendor/ folders are named by library version (bootstrap-4.6.2/...), so they never change either
            # the address changes whenever the file changes, so browsers can keep it for a year
            response.headers['Cache-Control'] = f'public, max-age={YEAR}, immutable'
        mimetype = (response.mimetype or '').lower()
        if mimetype not in COMPRESSIBLE or 'gzip' not in request.headers.get('Accept-Encoding', '').lower():
            return response
        if response.headers.get('Content-Encoding'):
            return response
        filename = request.view_args.get('filename', '')
        path = os.path.join(app.static_folder, filename)
        try:
            key = (path, os.path.getmtime(path))
        except OSError:
            return response
        data = _gzip_cache.get(key)
        if data is None:
            response.direct_passthrough = False
            raw = response.get_data()
            if len(raw) < 1024:                       # tiny files aren't worth it
                return response
            data = gzip.compress(raw, compresslevel=6)
            with _lock:
                _gzip_cache[key] = data
        response.direct_passthrough = False
        response.set_data(data)
        response.headers['Content-Encoding'] = 'gzip'
        response.headers['Content-Length'] = str(len(data))
        response.vary.add('Accept-Encoding')
        if response.headers.get('ETag'):              # a different body needs a different ETag
            response.headers['ETag'] = response.headers['ETag'].rstrip('"') + '-gz"'
        return response
