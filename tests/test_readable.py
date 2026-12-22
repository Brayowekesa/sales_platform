"""Text stays readable in sunlight and for weak eyes, and the page works without a mouse."""
import re
from pathlib import Path

CSS = Path(__file__).parent.parent / 'static' / 'css' / 'theme.css'


def contrast(a, b):
    def light(colour):
        colour = colour.lstrip('#')
        colour = ''.join(c * 2 for c in colour) if len(colour) == 3 else colour
        parts = [int(colour[i:i + 2], 16) / 255 for i in (0, 2, 4)]
        r, g, b = (v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in parts)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    x, y = sorted((light(a), light(b)), reverse=True)
    return (x + 0.05) / (y + 0.05)


def test_text_colours_are_readable_on_the_page_and_on_cards():
    css = CSS.read_text()
    var = dict(re.findall(r'--([\w-]+):(#[0-9a-f]{3,6})', css))
    for name in ('ink', 'muted', 'brand', 'brand-dark', 'accent-dark', 'sale'):
        for back in ('bg', 'card'):
            assert contrast(var[name], var[back]) >= 4.5, f'--{name} on --{back} is too pale'
    assert contrast(re.search(r'\.btn-whatsapp\{background:(#\w+)', css)[1], '#ffffff') >= 4.5


def test_home_page_headings_are_in_order(app, db):
    c = db()
    c.execute("INSERT INTO promotions (title, target_url, is_active) VALUES ('Headphones week', '/deals', 1)")
    c.commit()
    page = app.test_client().get('/').get_data(as_text=True)
    levels = [int(n) for n in re.findall(r'<h([1-6])[ >]', page)]
    assert levels.count(1) == 1 and 'Headphones week</h2>' in page
    levels = levels[levels.index(1):]                    # the category list for wide screens comes before the page's title
    assert all(b <= a + 1 for a, b in zip(levels, levels[1:])), levels
