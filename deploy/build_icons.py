"""Build a small Font Awesome made of only the icons the shop uses.

The full Font Awesome is about 230 KB to download on a first visit (stylesheet plus three fonts) for the
roughly 140 icons the shop shows out of 1,600. This keeps every rule of the original stylesheet except the
icons nobody uses, and cuts the fonts down to the same icons: about 30 KB in all.

Run it after using a new icon (fa-...) in a template, script or Python file:

    pip install -r requirements-dev.txt      # fonttools + brotli
    python deploy/build_icons.py

tests/test_icons.py fails, naming the icon, if an icon is used but missing from the built files.
Output: static/icons/ (icons.css and the three .woff2 fonts). The source stays in static/vendor/.
"""
import hashlib
import io
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SOURCE = os.path.join(ROOT, 'static', 'vendor', 'fontawesome-free-5.15.4')
OUT = os.path.join(ROOT, 'static', 'icons')
FONTS = {   # font file -> @font-face family/weight it serves
    'fa-solid-900': ('Font Awesome 5 Free', 900),
    'fa-regular-400': ('Font Awesome 5 Free', 400),
    'fa-brands-400': ('Font Awesome 5 Brands', 400),
}
SCAN = [('templates', ('.html', '.txt', '.xml')), ('static/js', ('.js',)), ('shop', ('.py',))]
ICON_RULE = re.compile(r'\.fa-([a-z0-9-]+):before\{content:"\\([0-9a-f]+)"\}')
USED = re.compile(r'\bfa-([a-z0-9]+(?:-[a-z0-9]+)*)')


def used_names():
    names = set()
    for folder, exts in SCAN:
        for dirpath, _, files in os.walk(os.path.join(ROOT, folder)):
            for name in files:
                if name.endswith(exts):
                    with open(os.path.join(dirpath, name), encoding='utf-8') as f:
                        names.update(USED.findall(f.read()))
    return names


def icon_rules(css):
    """{icon name: codepoint} from the original stylesheet."""
    return {name: int(code, 16) for name, code in ICON_RULE.findall(css)}


def build():
    import logging
    from fontTools import subset
    logging.getLogger("fontTools.subset").setLevel(logging.ERROR)   # "FFTM NOT subset" is harmless
    from fontTools.ttLib import TTFont

    with open(os.path.join(SOURCE, 'css', 'all.min.css'), encoding='utf-8') as f:
        css = f.read()
    icons = icon_rules(css)
    used = sorted(n for n in used_names() if n in icons)
    codepoints = {icons[n] for n in used}

    # stylesheet: drop the icons nobody uses, keep everything else (sizes, spin, fixed width...)
    css = ICON_RULE.sub(lambda m: m.group(0) if m.group(1) in used else '', css)
    os.makedirs(OUT, exist_ok=True)
    for old in os.listdir(OUT):
        if old.endswith('.woff2'):
            os.remove(os.path.join(OUT, old))

    faces = []
    for font, (family, weight) in FONTS.items():
        tt = TTFont(os.path.join(SOURCE, 'webfonts', font + '.woff2'), recalcTimestamp=False)   # same input, same file
        keep = sorted(codepoints & set(tt.getBestCmap()))
        options = subset.Options()
        options.flavor = 'woff2'
        options.layout_features = []
        options.name_IDs = [0, 1, 2, 3, 4, 5, 6]      # keep copyright + licence names
        subsetter = subset.Subsetter(options)
        subsetter.populate(unicodes=keep)
        subsetter.subset(tt)
        buf = io.BytesIO()
        tt.flavor = 'woff2'
        tt.save(buf)
        data = buf.getvalue()
        with open(os.path.join(OUT, font + '.woff2'), 'wb') as f:
            f.write(data)
        version = hashlib.sha256(data).hexdigest()[:10]    # new address whenever the font changes
        faces.append(f'@font-face{{font-family:"{family}";font-style:normal;font-weight:{weight};font-display:block;'
                     f'src:url({font}.woff2?v={version}) format("woff2")}}')
        print(f'{font}: {len(keep)} icons, {len(data) / 1024:.1f} KB')  # noqa: T201

    css = re.sub(r'@font-face\{[^}]*\}', '', css)
    header = ('/* Built by deploy/build_icons.py from Font Awesome Free 5.15.4 - only the icons this shop uses.\n'
              ' * License - https://fontawesome.com/license/free (Icons: CC BY 4.0, Fonts: SIL OFL 1.1, Code: MIT License)\n'
              ' * Do not edit: change the templates, then run python deploy/build_icons.py */\n')
    css = re.sub(r'^/\*!.*?\*/\s*', '', css, flags=re.S)
    with open(os.path.join(OUT, 'icons.css'), 'w', encoding='utf-8') as f:
        f.write(header + css.strip() + '\n' + '\n'.join(faces) + '\n')
    print(f'icons.css: {len(used)} icons, {os.path.getsize(os.path.join(OUT, "icons.css")) / 1024:.1f} KB')  # noqa: T201


if __name__ == '__main__':
    sys.exit(build())
