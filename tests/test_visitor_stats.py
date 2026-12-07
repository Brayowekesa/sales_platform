"""Visitor numbers: what is counted (and what isn't), no personal data stored, and the admin report."""
import pytest

PHONE = {'User-Agent': 'Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 Chrome/120 Mobile Safari/537.36'}
LAPTOP = {'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/120 Safari/537.36'}


@pytest.fixture(autouse=True)
def stats_on(app):
    app.config['VISITOR_STATS'] = True


def views(db):
    return db().execute('SELECT day, visitor, kind, product_id, source, device FROM page_views ORDER BY id').fetchall()


def test_pages_are_counted_without_personal_data(app, db):
    shopper = app.test_client()
    shopper.get('/?utm_source=instagram', headers=PHONE)
    shopper.get('/product/1', headers={**PHONE, 'Referer': 'http://localhost/'})
    shopper.get('/?category=Books', headers=PHONE)
    rows = views(db)
    assert [r[2] for r in rows] == ['home', 'product', 'category']
    assert rows[0][4] == 'Instagram' and rows[1][4] is None            # our own links aren't a "source"
    assert rows[1][3] == 1 and rows[0][5] == 'phone'
    assert len({r[1] for r in rows}) == 1                               # one visitor...
    assert '127.0.0.1' not in rows[0][1] and len(rows[0][1]) == 20      # ...stored as an anonymous hash
    salt = db().execute("SELECT value FROM settings WHERE key='visit_salt'").fetchone()[0]
    assert salt.startswith(rows[0][0] + ':')                            # today's salt (replaced every day)


def test_not_counted_bots_previews_staff_admin_dnt_and_errors(app, login, db):
    c = app.test_client()
    c.get('/', headers={'User-Agent': 'WhatsApp/2.23.20.0 A'})          # link preview
    c.get('/', headers={'User-Agent': 'Mozilla/5.0 (compatible; Googlebot/2.1)'})
    c.get('/', headers={**LAPTOP, 'DNT': '1'})
    c.get('/static/css/theme.css', headers=LAPTOP)
    c.get('/product/99999', headers=LAPTOP)                             # not found -> redirect, not a 200 page
    admin = login('admin', 'adminpass')
    admin.get('/', headers=LAPTOP)
    admin.get('/admin/dashboard', headers=LAPTOP)
    assert views(db) == []


def test_report_shows_visits_funnel_sources_and_products(app, login, db):
    a, b = app.test_client(), app.test_client()
    a.get('/?utm_source=tiktok', headers=PHONE)
    a.get('/product/1', headers=PHONE)
    b.get('/product/1', headers={**LAPTOP, 'Referer': 'https://www.google.com/'})
    b.get('/product/3', headers=LAPTOP)
    jane = login('jane', 'janepass')
    jane.get('/product/3', headers={**LAPTOP, 'X-Forwarded-For': '10.0.0.9'})
    jane.post('/cart/add/3', data={'quantity': 1})
    jane.get('/cart', headers=LAPTOP)
    page = login('admin', 'adminpass').get('/admin/reports/visitors').data.decode()
    assert 'Visits' in page and 'From visit to order' in page
    assert 'TikTok' in page and 'Google' in page
    assert 'Wireless Headphones' in page and 'Cotton T-Shirt' in page
    import re
    visits = int(re.search(r'kpi-label">Visits</span>.*?kpi-value">([\d,]+)<', page, re.S).group(1))
    assert visits >= 2


def test_customers_cannot_see_the_report(login):
    assert login('jane', 'janepass').get('/admin/reports/visitors').status_code == 302
