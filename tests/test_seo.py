"""Getting found on Google and link previews: meta tags, structured data, sitemap, robots, noindex."""
import io
import json
import os
import re
import uuid

import pytest
from PIL import Image

SITE = 'https://shop.example.co.ke'


@pytest.fixture
def site(app):
    app.config['PUBLIC_URL'] = SITE + '/'
    return app


@pytest.fixture
def photo(app, db):
    """A real photo on the Wireless Headphones (product 1)."""
    rel = f'uploads/seo_test_{uuid.uuid4().hex}.jpg'
    full = os.path.join(app.static_folder, rel)
    Image.new('RGB', (900, 900), (30, 90, 200)).save(full, 'JPEG')
    c = db(); c.execute('UPDATE products SET image = ? WHERE id = 1', (rel,)); c.commit()
    yield rel
    os.remove(full)


def head(html):
    return html[:html.index('</head>')]


def meta(html, prop):
    m = re.search(r'<meta (?:property|name)="%s" content="([^"]*)"' % re.escape(prop), html)
    return m and m.group(1)


def canonical(html):
    m = re.search(r'<link rel="canonical" href="([^"]*)"', html)
    return m and m.group(1)


def json_ld(html):
    return [json.loads(s) for s in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S)]


def test_product_link_preview_uses_absolute_jpeg(site, photo):
    client = site.test_client()
    html = head(client.get('/product/1?utm_source=whatsapp&fbclid=abc').get_data(as_text=True))
    assert '<title>Wireless Headphones - KSh 4,999 | ESA E-Shop</title>' in html
    assert meta(html, 'og:title') == 'Wireless Headphones - KSh 4,999'
    assert meta(html, 'og:description').startswith('KSh 4,999 - Over-ear Bluetooth')
    assert meta(html, 'og:type') == 'product'
    assert meta(html, 'og:url') == canonical(html) == SITE + '/product/1'
    assert meta(html, 'product:price:amount') == '4999.00' and meta(html, 'product:price:currency') == 'KES'
    assert meta(html, 'twitter:card') == 'summary_large_image'
    image = meta(html, 'og:image')
    assert image.startswith(SITE + '/img/og/' + photo)
    assert (meta(html, 'og:image:width'), meta(html, 'og:image:height')) == ('1200', '630')

    resp = client.get(image[len(SITE):])
    assert resp.status_code == 200 and resp.mimetype == 'image/jpeg'
    assert len(resp.data) < 300_000                    # WhatsApp shows no preview for big images
    with Image.open(io.BytesIO(resp.data)) as im:
        assert im.format == 'JPEG' and im.size == (1200, 630)


def test_product_without_photo_falls_back_to_default_image(site):
    html = head(site.test_client().get('/product/2').get_data(as_text=True))
    assert meta(html, 'og:image').split('?')[0] == SITE + '/static/images/og-default.png'


def test_product_json_ld(site, db, photo):
    c = db()
    c.execute("INSERT INTO reviews (user_id, product_id, rating, comment) VALUES (2, 1, 4, 'Good'), (1, 1, 5, 'Great')")
    c.execute("UPDATE products SET name = ? WHERE id = 4", ('Shoes "Max" </script><script>alert(1)</script>',))
    c.commit()
    client = site.test_client()
    data = json_ld(client.get('/product/1').get_data(as_text=True))
    product = next(d for d in data if d['@type'] == 'Product')
    assert product['name'] == 'Wireless Headphones' and product['url'] == SITE + '/product/1'
    assert product['brand']['name'] == 'ESA E-Shop' and product['sku'] == '1'
    assert product['image'][0].startswith(SITE + '/img/large/' + photo)
    offer = product['offers']
    assert offer['price'] == '4999.00' and offer['priceCurrency'] == 'KES'
    assert offer['availability'] == 'https://schema.org/InStock'
    assert 'priceValidUntil' not in offer           # no sale end date known
    assert product['aggregateRating'] == {'@type': 'AggregateRating', 'ratingValue': 4.5, 'reviewCount': 2, 'bestRating': 5, 'worstRating': 1}
    crumbs = next(d for d in data if d['@type'] == 'BreadcrumbList')['itemListElement']
    assert [i['name'] for i in crumbs] == ['Home', 'Electronics', 'Wireless Headphones']
    assert crumbs[1]['item'] == SITE + '/?category=Electronics'

    # sold out, and a name that tries to break out of the <script>: still valid, escaped JSON
    html = client.get('/product/4').get_data(as_text=True)
    assert '</script><script>alert(1)' not in html
    product = next(d for d in json_ld(html) if d['@type'] == 'Product')
    assert product['name'] == 'Shoes "Max" </script><script>alert(1)</script>'
    assert product['offers']['availability'] == 'https://schema.org/OutOfStock'
    assert 'aggregateRating' not in product


def test_archived_product_is_discontinued_and_kept_off_google(site, db):
    c = db()
    c.execute("UPDATE products SET status = 'archived' WHERE id = 1")
    c.commit()
    resp = site.test_client().get('/product/1')
    product = next(d for d in json_ld(resp.get_data(as_text=True)) if d['@type'] == 'Product')
    assert product['offers']['availability'] == 'https://schema.org/Discontinued'
    assert 'noindex' in resp.headers.get('X-Robots-Tag', '')


def test_long_product_title_stays_short(site, db):
    c = db(); c.execute("UPDATE products SET name = ? WHERE id = 3", ('Organic cotton crew-neck T-shirt with embroidered logo, pack of three',)); c.commit()
    title = re.search(r'<title>(.*?)</title>', site.test_client().get('/product/3').get_data(as_text=True)).group(1)
    assert len(title) <= 62 and title.endswith(' - KSh 899 | ESA E-Shop') and '…' in title


def test_home_has_shop_structured_data(site, db):
    c = db()
    for k, v in (('phone', '0712 345 678'), ('address', 'Moi Avenue, Nairobi'), ('facebook', 'https://facebook.com/esashop'),
                 ('instagram', 'javascript:alert(1)')):
        c.execute('INSERT INTO settings (key, value) VALUES (?, ?)', (k, v))
    c.commit()
    html = head(site.test_client().get('/?source=app').get_data(as_text=True))
    assert canonical(html) == SITE + '/'
    shop = json_ld(html)[0]
    assert shop['@type'] == 'Store' and shop['name'] == 'ESA E-Shop' and shop['url'] == SITE + '/'
    assert shop['telephone'] == '0712 345 678' and shop['address']['streetAddress'] == 'Moi Avenue, Nairobi'
    assert shop['logo'].startswith(SITE + '/static/') and shop['sameAs'] == ['https://facebook.com/esashop']
    assert meta(html, 'og:image').split('?')[0] == SITE + '/static/images/og-default.png'


def test_home_without_address_is_online_store(site):
    shop = json_ld(site.test_client().get('/').get_data(as_text=True))[0]
    assert shop['@type'] == 'OnlineStore' and 'address' not in shop


def test_category_canonical_title_and_description(site, db):
    c = db()                                           # 12 per page: two more notebooks make a page 2
    c.execute("INSERT INTO products(name,category,stock,price) VALUES('Notebook A4','Office & School',5,200),"
              "('Notebook A6','Office & School',5,120)")
    c.commit()
    client = site.test_client()
    html = head(client.get('/?category=Electronics&sort=price_low&utm_campaign=x').get_data(as_text=True))
    assert canonical(html) == SITE + '/?category=Electronics'
    assert '<title>Electronics | ESA E-Shop</title>' in html
    assert meta(html, 'description').startswith('Shop Electronics at ESA E-Shop: 2 products')
    assert not json_ld(html)                           # shop details only on the home page

    html = head(client.get('/?category=Office+%26+School&page=2').get_data(as_text=True))
    assert canonical(html) == SITE + '/?category=Office+%26+School&amp;page=2'
    assert 'page 2' in re.search(r'<title>(.*?)</title>', html).group(1)

    html = head(client.get('/?category=Nothing+Here').get_data(as_text=True))
    assert meta(html, 'robots') == 'noindex, follow' and canonical(html) is None


def test_info_pages_have_their_own_description(site):
    client = site.test_client()
    descriptions = set()
    for path in ('/delivery-info', '/returns', '/honest-prices', '/contact', '/privacy', '/terms'):
        html = head(client.get(path).get_data(as_text=True))
        assert canonical(html) == SITE + path and meta(html, 'robots') is None
        descriptions.add(meta(html, 'description'))
    assert len(descriptions) == 6


def test_sitemap(site, db):
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (5, 'Open', ?, 2, '2099-01-01 00:00:00')",
              (json.dumps([[1, 2000], [3, 1600]]),))
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at, status) VALUES (6, 'Old', ?, 2, '2020-01-01 00:00:00', 'closed')",
              (json.dumps([[1, 3000]]),))
    c.commit()
    open_id, closed_id = [r[0] for r in c.execute('SELECT id FROM group_deals ORDER BY id')]
    n_products = c.execute('SELECT COUNT(*) FROM products').fetchone()[0]

    resp = site.test_client().get('/sitemap.xml')
    assert resp.status_code == 200 and resp.mimetype == 'application/xml'
    assert 'max-age=3600' in resp.headers['Cache-Control']
    import xml.etree.ElementTree as ET
    ns = {'s': 'http://www.sitemaps.org/schemas/sitemap/0.9'}
    root = ET.fromstring(resp.data)
    locs = [u.find('s:loc', ns).text for u in root.findall('s:url', ns)]
    assert all(loc.startswith(SITE + '/') for loc in locs)
    assert SITE + '/' in locs and SITE + '/?category=Home+%26+Kitchen' in locs
    assert sum('/product/' in loc for loc in locs) == n_products
    product = next(u for u in root.findall('s:url', ns) if u.find('s:loc', ns).text == SITE + '/product/1')
    assert re.match(r'\d{4}-\d{2}-\d{2}$', product.find('s:lastmod', ns).text)
    assert SITE + f'/deals/{open_id}' in locs and SITE + f'/deals/{closed_id}' not in locs
    for page in ('/delivery-info', '/returns', '/honest-prices', '/contact', '/privacy', '/terms'):
        assert SITE + page in locs
    assert not any(p in loc for loc in locs for p in ('/admin', '/cart', '/checkout', '/orders', '/login', '/account', '/wishlist'))


def test_robots_txt_points_to_sitemap(site):
    body = site.test_client().get('/robots.txt').get_data(as_text=True)
    assert f'Sitemap: {SITE}/sitemap.xml' in body
    assert 'Disallow: /admin/' in body and 'Disallow: /checkout' in body


def test_private_pages_are_noindex(site, login):
    anon = site.test_client()
    for path in ('/login', '/register', '/reset_password', '/verify_email', '/search?query=kettle', '/offline',
                 '/cart', '/checkout', '/orders', '/wishlist', '/account/security', '/admin/dashboard',
                 '/gift/not-a-real-token', '/deliver/not-a-real-token'):
        resp = anon.get(path)
        assert resp.headers.get('X-Robots-Tag', '').startswith('noindex'), path
    html = anon.get('/login').get_data(as_text=True)
    assert meta(html, 'robots') == 'noindex, nofollow' and canonical(html) is None
    assert meta(anon.get('/search?query=kettle').get_data(as_text=True), 'robots') == 'noindex, follow'

    jane = login('jane', 'janepass')
    for path in ('/cart', '/checkout', '/orders', '/wishlist', '/account/security'):
        resp = jane.get(path)
        assert resp.headers.get('X-Robots-Tag', '').startswith('noindex'), path
        if resp.status_code == 200:
            assert 'noindex' in meta(resp.get_data(as_text=True), 'robots'), path

    for path in ('/', '/product/1', '/deals', '/contact'):
        resp = anon.get(path)
        assert 'X-Robots-Tag' not in resp.headers and meta(resp.get_data(as_text=True), 'robots') is None, path


def test_deal_page_preview_and_structured_data(site, db):
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (5, 'Kettle deal', ?, 2, '2099-01-01 00:00:00')",
              (json.dumps([[1, 2000], [3, 1600]]),))
    c.commit()
    deal_id = c.execute('SELECT MAX(id) FROM group_deals').fetchone()[0]
    html = head(site.test_client().get(f'/deals/{deal_id}').get_data(as_text=True))
    assert canonical(html) == f'{SITE}/deals/{deal_id}'
    assert meta(html, 'og:image').split('?')[0] == SITE + '/static/images/og-default.png'
    offer = json_ld(html)[0]['offers']
    assert offer['price'] == '2000.00' and offer['priceValidUntil'] == '2099-01-01'

    c.execute("UPDATE group_deals SET status = 'closed', ends_at = '2020-01-01 00:00:00'"); c.commit()
    html = head(site.test_client().get(f'/deals/{deal_id}').get_data(as_text=True))
    assert meta(html, 'robots') == 'noindex, follow' and not json_ld(html)


def test_category_page_shows_products_beside_the_category_list(app):
    html = app.test_client().get('/?category=Electronics').data.decode()
    header = html.index('class="category-header"')
    grid = html.index('id="all-products"')
    why = html.find('class="why-strip"')
    assert 'home-page is-category' in html and header < grid
    assert html.count('id="all-products"') == 1 and why == -1     # one grid, right under the header
    assert '<h2 id="all-title" class="sr-only">' in html          # the name isn't shown twice
