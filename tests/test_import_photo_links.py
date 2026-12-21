"""Bulk import: product photos given as web links are downloaded (safely) when Import is pressed."""
import io
import os
import socket
from types import SimpleNamespace

import pytest
import requests
from PIL import Image

import shop.photo_links as photo_links
from tests.test_bulk_tools import confirm, count, csv_file, row_block, upload  # noqa: F401 (fixtures below)


@pytest.fixture(autouse=True)
def preview_dir(app, tmp_path):
    app.config['BULK_IMPORT_DIR'] = str(tmp_path / 'bulk_imports')


@pytest.fixture
def admin(login):
    return login('admin', 'adminpass')


def jpeg_bytes():
    buf = io.BytesIO()
    Image.new('RGB', (40, 30), (200, 50, 50)).save(buf, 'JPEG')
    return buf.getvalue()


class FakeResponse:
    def __init__(self, status=200, body=b'', headers=None):
        self.status_code, self.body, self.headers = status, body, headers or {}
        self.is_redirect = status in (301, 302, 303, 307, 308) and 'Location' in self.headers

    def iter_content(self, size):
        for i in range(0, len(self.body), size):
            yield self.body[i:i + size]

    def close(self):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass


@pytest.fixture
def web(monkeypatch):
    """A pretend internet: {url: FakeResponse}; host 'inside.example' resolves to a private address."""
    pages, asked = {}, []

    def fake_getaddrinfo(host, port, *a, **k):
        ip = '192.168.1.10' if host == 'inside.example' else '93.184.216.34'
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, '', (ip, port))]

    def fake_get(url, **kwargs):
        asked.append(url)
        assert kwargs.get('allow_redirects') is False and kwargs.get('timeout')
        return pages.get(url) or FakeResponse(404)

    # Swap the names inside photo_links only: patching the real socket module would also send the
    # test database's own connection (localhost) to the pretend address.
    monkeypatch.setattr(photo_links, 'socket', SimpleNamespace(getaddrinfo=fake_getaddrinfo, IPPROTO_TCP=socket.IPPROTO_TCP))
    monkeypatch.setattr(photo_links, 'requests', SimpleNamespace(get=fake_get, RequestException=requests.RequestException))
    return pages, asked


def row(name, link):
    return [name, 'Electronics', '100', '', '1', '', '', '', '', link]


def test_drive_and_dropbox_share_links_become_direct_links():
    d = photo_links.direct_link('https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view?usp=sharing')
    assert d == 'https://drive.google.com/uc?export=download&id=1AbCdEfGhIjKlMnOp'
    assert photo_links.direct_link('https://drive.google.com/open?id=1AbCdEfGhIjKlMnOp') == d
    assert photo_links.direct_link('https://www.dropbox.com/s/abc/fryer.jpg?dl=0') == 'https://www.dropbox.com/s/abc/fryer.jpg?raw=1'
    assert photo_links.direct_link('https://example.com/a.jpg') == 'https://example.com/a.jpg'


def test_photo_links_are_downloaded_on_import(admin, db, app, web):
    pages, asked = web
    pages['https://shop.example/ball.jpg'] = FakeResponse(200, jpeg_bytes(), {'Content-Type': 'image/jpeg'})
    pages['https://drive.google.com/uc?export=download&id=1AbCdEfGhIjKlMnOp'] = FakeResponse(
        302, headers={'Location': 'https://files.example/fryer'})
    pages['https://files.example/fryer'] = FakeResponse(200, jpeg_bytes(), {'Content-Type': 'application/octet-stream'})
    rows = [row('Football Size 5', 'https://shop.example/ball.jpg'),
            row('Air Fryer', 'https://drive.google.com/file/d/1AbCdEfGhIjKlMnOp/view?usp=sharing'),
            row('Spare Ball', 'https://shop.example/ball.jpg')]
    page = upload(admin, csv_file(rows)).data.decode()
    assert 'downloaded when you press Import' in row_block(page, 2)
    assert asked == []                                  # nothing fetched for the preview
    done = confirm(admin, page).data.decode()
    assert 'Photos not downloaded' not in done
    assert asked.count('https://shop.example/ball.jpg') == 1        # same link fetched once
    images = [count(db, 'SELECT image FROM products WHERE name = ?', (name,))
              for name in ('Football Size 5', 'Air Fryer', 'Spare Ball')]
    assert images[0] == images[2] != images[1]
    for image in set(images):
        assert image.startswith('uploads/import_') and image.endswith('.jpg')
        path = os.path.join(app.config['UPLOAD_FOLDER'], image.split('/', 1)[1])
        with Image.open(path) as im:
            assert im.format == 'JPEG'
        os.remove(path)


def test_bad_links_import_without_a_photo_and_say_why(admin, db, web):
    pages, asked = web
    pages['https://shop.example/page'] = FakeResponse(200, b'<html></html>', {'Content-Type': 'text/html'})
    pages['https://shop.example/fake.jpg'] = FakeResponse(200, b'not really a picture', {'Content-Type': 'image/jpeg'})
    pages['https://shop.example/huge.jpg'] = FakeResponse(200, b'', {'Content-Type': 'image/jpeg', 'Content-Length': str(9 * 1024 * 1024)})
    pages['https://shop.example/sneaky'] = FakeResponse(302, headers={'Location': 'http://inside.example/admin'})
    rows = [row('Page Link', 'https://shop.example/page'),
            row('Fake Pic', 'https://shop.example/fake.jpg'),
            row('Huge Pic', 'https://shop.example/huge.jpg'),
            row('Inside Link', 'http://inside.example/secret.jpg'),
            row('Sneaky Link', 'https://shop.example/sneaky'),
            row('Missing Link', 'https://shop.example/gone.jpg'),
            row('Odd Port', 'https://shop.example:8080/x.jpg')]
    done = confirm(admin, upload(admin, csv_file(rows)).data.decode()).data.decode()
    assert 'Photos not downloaded (7)' in done
    for text in ('not a picture', 'a picture the shop can read', 'bigger than 8 MB',
                 'private or local addresses', 'answered 404', 'unusual ports'):
        assert text in done
    assert 'http://inside.example/secret.jpg' not in asked and 'http://inside.example/admin' not in asked
    assert count(db, "SELECT COUNT(*) FROM products WHERE name IN ('Page Link', 'Fake Pic', 'Huge Pic', "
                     "'Inside Link', 'Sneaky Link', 'Missing Link', 'Odd Port') AND image = 'uploads/default.jpg'") == 7
