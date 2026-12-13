"""Static files: versioned links, long browser caching and gzip for CSS/JS."""
import gzip
import re


def test_static_links_carry_a_version_and_are_cached_for_a_year(app):
    client = app.test_client()
    page = client.get('/').data.decode()
    css = re.search(r'href="(/static/css/theme\.css\?v=\d+)"', page)
    assert css, 'theme.css link should have ?v=<version>'
    r = client.get(css.group(1))
    assert r.status_code == 200 and 'immutable' in r.headers['Cache-Control'] and 'max-age=31536000' in r.headers['Cache-Control']


def test_vendor_files_cached_even_without_version(app):
    r = app.test_client().get('/static/vendor/fontawesome-free-5.15.4/webfonts/fa-solid-900.woff2')
    assert r.status_code == 200 and 'immutable' in r.headers['Cache-Control']


def test_css_and_js_are_gzipped_when_accepted(app):
    client = app.test_client()
    url = '/static/vendor/bootstrap-4.6.2/css/bootstrap.min.css'
    plain = client.get(url)
    zipped = client.get(url, headers={'Accept-Encoding': 'gzip, br'})
    assert 'Content-Encoding' not in plain.headers
    assert zipped.headers['Content-Encoding'] == 'gzip' and 'Accept-Encoding' in zipped.headers['Vary']
    assert gzip.decompress(zipped.data) == plain.data
    assert int(zipped.headers['Content-Length']) < len(plain.data) / 4
    assert zipped.headers.get('ETag') != plain.headers.get('ETag')
    js = client.get('/static/vendor/jquery-3.7.1/jquery.min.js', headers={'Accept-Encoding': 'gzip'})
    assert js.headers['Content-Encoding'] == 'gzip'


def test_images_and_pages_not_gzipped_here(app):
    client = app.test_client()
    assert 'Content-Encoding' not in client.get('/static/images/logo_light.png', headers={'Accept-Encoding': 'gzip'}).headers
    assert 'Content-Encoding' not in client.get('/', headers={'Accept-Encoding': 'gzip'}).headers   # HTML left to Caddy


def test_whatsapp_icon_does_not_need_the_brand_font(app):
    css = app.test_client().get('/static/css/theme.css').data.decode()
    assert '.fab.fa-whatsapp::before' in css and 'data:image/svg+xml,' in css


def test_inter_font_is_served_from_this_site_and_preloaded(app):
    client = app.test_client()
    for page in (client.get("/").data.decode(),):
        assert 'fonts.googleapis.com' not in page and 'fonts.gstatic.com' not in page
        m = re.search(r'<link rel="preload" href="(/static/vendor/inter-variable-[\d.]+/inter-latin-wght-normal\.woff2[^"]*)" as="font" type="font/woff2" crossorigin>', page)
        assert m and "font-family:'Inter'" in page and 'font-display:swap' in page
        r = client.get(m.group(1))
        assert r.status_code == 200 and r.data[:4] == b'wOF2' and 'immutable' in r.headers['Cache-Control']
