"""The small Font Awesome in static/icons has every icon the shop uses (built by deploy/build_icons.py)."""
import importlib.util
import os
import re

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ICONS = os.path.join(ROOT, 'static', 'icons')


def build_script():
    spec = importlib.util.spec_from_file_location('build_icons', os.path.join(ROOT, 'deploy', 'build_icons.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def read(path):
    with open(path, encoding='utf-8') as f:
        return f.read()


def test_every_icon_used_is_in_the_built_stylesheet():
    b = build_script()
    every_icon = b.icon_rules(read(os.path.join(b.SOURCE, 'css', 'all.min.css')))
    built = b.icon_rules(read(os.path.join(ICONS, 'icons.css')))
    missing = sorted(n for n in b.used_names() if n in every_icon and n not in built)
    assert not missing, f'new icons {missing}: run  python deploy/build_icons.py  and commit static/icons/'
    unknown = sorted(n for n in b.used_names() - set(every_icon) if not re.fullmatch(
        r'(lg|xs|sm|\dx|10x|fw|ul|li|border|spin|pulse|pull-left|pull-right|rotate-\d+|flip-\w+|stack(-\dx)?|inverse)', n))
    assert not unknown, f'not Font Awesome 5 Free icons (typo?): {unknown}'


def test_built_fonts_have_the_icons_and_load_with_a_version():
    pytest.importorskip('fontTools')
    from fontTools.ttLib import TTFont
    b = build_script()
    css = read(os.path.join(ICONS, 'icons.css'))
    built = b.icon_rules(css)
    covered = set()
    for font in b.FONTS:
        assert re.search(rf'url\({font}\.woff2\?v=[0-9a-f]+\) format\("woff2"\)', css), font
        covered |= set(TTFont(os.path.join(ICONS, font + '.woff2')).getBestCmap())
    assert not {n for n, code in built.items() if code not in covered}
    assert sum(os.path.getsize(os.path.join(ICONS, f + '.woff2')) for f in b.FONTS) < 40_000   # was 168 KB


def test_icon_files_are_cached_for_a_year(app):
    client = app.test_client()
    css = re.search(r'href="(/static/icons/icons\.css\?v=\d+)"', client.get('/').data.decode()).group(1)
    assert 'immutable' in client.get(css).headers['Cache-Control']
    font = re.search(r'url\((fa-solid-900\.woff2\?v=[0-9a-f]+)\)', client.get(css).data.decode()).group(1)
    r = client.get('/static/icons/' + font)
    assert r.status_code == 200 and 'immutable' in r.headers['Cache-Control']
