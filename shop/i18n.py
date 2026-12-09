"""English / Kiswahili for the shop pages (the admin area stays in English).

Templates write the English text inside t(): {{ t('Add to cart') }}. With Kiswahili chosen, t() looks the
English text up in shop/translations/sw/*.json; anything not translated yet simply shows in English, so a
missing translation never breaks a page. Values can be filled in: t('{n} items', n=3).

The choice is kept in a cookie (no account needed) and set with the English | Kiswahili links in the
footer and menu (/lang/sw?next=...). A browser that asks for Swahili first gets it by default.
"""
import glob
import json
import os
from urllib.parse import urlparse

from flask import Blueprint, current_app, g, redirect, request, url_for

LANGUAGES = {'en': 'English', 'sw': 'Kiswahili'}
DEFAULT = 'en'
COOKIE = 'lang'
FOLDER = os.path.join(os.path.dirname(__file__), 'translations')

bp = Blueprint('i18n', __name__)


def load_catalogs(folder=FOLDER):
    """{'sw': {'English text': 'Maandishi ya Kiswahili', ...}} from every translations/<lang>/*.json file."""
    catalogs = {}
    for lang in LANGUAGES:
        if lang == DEFAULT:
            continue
        merged = {}
        for path in sorted(glob.glob(os.path.join(folder, lang, '*.json'))):
            with open(path, encoding='utf-8') as f:
                for key, value in json.load(f).items():
                    if value and not key.startswith('_'):        # "_note" keys are comments for translators
                        merged[key] = value
        catalogs[lang] = merged
    return catalogs


def pick_language():
    chosen = request.cookies.get(COOKIE)
    if chosen in LANGUAGES:
        return chosen
    best = request.accept_languages.best_match(list(LANGUAGES), default=DEFAULT)
    # only switch on Kiswahili when the browser really prefers it (many Kenyan phones list sw after en)
    first = next(iter(request.accept_languages.values()), '') or ''
    return 'sw' if best == 'sw' and first.lower().startswith('sw') else DEFAULT


def current_language():
    try:
        return g.lang
    except (AttributeError, RuntimeError):
        return DEFAULT


def t(text, **values):
    """Translate shop text; values are filled in after: t('{n} items', n=3). The result is plain text,
    so Jinja escapes it as usual (never put HTML in a translation)."""
    text = str(text)
    out = text
    if current_language() != DEFAULT:
        out = current_app.extensions.get('i18n', {}).get(current_language(), {}).get(text, text)
    if values:
        try:
            out = out.format(**values)
        except (KeyError, IndexError, ValueError):     # a broken translation falls back to English
            out = text.format(**values)
    return out


def tn(n, one, many, **values):
    """Singular/plural: tn(n, '{n} item', '{n} items')."""
    return t(one if n == 1 else many, n=n, **values)


@bp.route('/lang/<code>')
def set_language(code):
    if code not in LANGUAGES:
        code = DEFAULT
    nxt = request.args.get('next') or request.referrer or ''
    parsed = urlparse(nxt)
    # only back to a page on this site (no open redirect)
    if parsed.scheme or parsed.netloc or not nxt.startswith('/') or nxt.startswith('//') or '\\' in nxt:
        nxt = url_for('store.index')
    resp = redirect(nxt)
    resp.set_cookie(COOKIE, code, max_age=365 * 24 * 3600, samesite='Lax',
                    secure=current_app.config.get('SESSION_COOKIE_SECURE', False), httponly=True)
    return resp


def init_app(app):
    app.extensions['i18n'] = load_catalogs()
    # Globals too, so macros imported without context ({% from ... import ... %}) can translate
    app.jinja_env.globals.update(t=t, tn=tn)

    @app.before_request
    def _set_language():
        g.lang = pick_language()

    @app.context_processor
    def _i18n_helpers():
        return {'t': t, 'tn': tn, 'LANG': current_language(), 'LANGUAGES': LANGUAGES}

    app.register_blueprint(bp)
