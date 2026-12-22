"""Photos are never lost: not by a bad new file, not when two products share one, not by importing a sheet twice."""
import io
import os

from tests import test_import_photo_links as L
from tests.conftest import fake_png
from tests.test_bulk_tools import confirm, count, csv_file, upload

web, preview_dir = L.web, L.preview_dir
KETTLE = {'name': 'Electric Kettle', 'price': '2199', 'category': 'Home & Kitchen', 'stock': '8', 'status': 'active', 'description': 'x'}


def on_disk(app, path):
    return os.path.isfile(os.path.join(app.static_folder, path))


def test_photo_shared_by_two_products_survives_until_the_last(app, login, db, web):
    web[0]['https://shop.example/ball.jpg'] = L.FakeResponse(200, L.jpeg_bytes(), {'Content-Type': 'image/jpeg'})
    admin = login('admin', 'adminpass')
    confirm(admin, upload(admin, csv_file([L.row('Ball A', 'https://shop.example/ball.jpg'), L.row('Ball B', 'https://shop.example/ball.jpg')])).data.decode())
    (a, photo), (b, same) = db().execute("SELECT id, image FROM products WHERE name LIKE 'Ball %' ORDER BY name").fetchall()
    assert photo == same and on_disk(app, photo)
    admin.post(f'/admin/products/delete/{a}')
    assert on_disk(app, photo)
    admin.post(f'/admin/products/edit/{b}', data={**KETTLE, 'name': 'Ball B', 'remove_photo': photo})
    assert count(db, 'SELECT image FROM products WHERE id = ?', (b,)) == 'uploads/default.jpg'
    assert not on_disk(app, photo)


def test_importing_the_same_sheet_again_reuses_the_photos(app, login, db, web):
    pages, asked = web
    pages['https://shop.example/ball.jpg'] = L.FakeResponse(200, L.jpeg_bytes(), {'Content-Type': 'image/jpeg'})
    admin = login('admin', 'adminpass')
    sheet = [L.row('Ball A', 'https://shop.example/ball.jpg'), L.row('Ball C', 'https://shop.example/later.jpg')]
    assert 'Photos not downloaded (1)' in confirm(admin, upload(admin, csv_file(sheet)).data.decode()).data.decode()
    first = count(db, "SELECT image FROM products WHERE name = 'Ball A'")
    pages['https://shop.example/later.jpg'] = L.FakeResponse(200, L.jpeg_bytes(), {'Content-Type': 'image/jpeg'})
    confirm(admin, upload(admin, csv_file(sheet)).data.decode())
    assert asked.count('https://shop.example/ball.jpg') == 1
    assert count(db, "SELECT image FROM products WHERE name = 'Ball A'") == first
    assert count(db, "SELECT image FROM products WHERE name = 'Ball C'").startswith('uploads/import_')
    for path in db().execute("SELECT image FROM products WHERE name LIKE 'Ball %'").fetchall():
        os.remove(os.path.join(app.static_folder, path[0]))


def test_slow_sites_do_not_hold_the_import(login, db, web, monkeypatch):
    monkeypatch.setattr(L.photo_links, 'MAX_SECONDS', -1)
    admin = login('admin', 'adminpass')
    done = confirm(admin, upload(admin, csv_file([L.row('Ball A', 'https://shop.example/ball.jpg')])).data.decode()).data.decode()
    assert 'import the same file again to get the rest' in done and '<strong>Ball A</strong>' in done and count(db, "SELECT COUNT(*) FROM products WHERE name = 'Ball A'") == 1


def test_a_banner_keeps_its_photo_when_the_new_one_cannot_be_read(app, login, db):
    admin = login('admin', 'adminpass')
    form = {'title': 'Sale', 'target_url': '/', 'is_active': 'y', 'display_order': '0'}
    admin.post('/admin/promotions/add', data={**form, 'image': (fake_png(), 'a.png')}, content_type='multipart/form-data')
    pid, photo = db().execute('SELECT id, image_path FROM promotions ORDER BY id DESC').fetchone()
    assert on_disk(app, photo)
    broken = io.BytesIO(fake_png().read()[:60])                     # starts like a PNG, but is cut off
    admin.post(f'/admin/promotions/edit/{pid}', data={**form, 'image': (broken, 'b.png')}, content_type='multipart/form-data')
    assert count(db, 'SELECT image_path FROM promotions WHERE id = ?', (pid,)) == photo and on_disk(app, photo)
    admin.post(f'/admin/promotions/delete/{pid}')
    assert not on_disk(app, photo)


def test_a_mistake_in_the_form_says_to_choose_the_photos_again(login, db):
    admin = login('admin', 'adminpass')
    r = admin.post('/admin/products/add', data={**KETTLE, 'price': '', 'photos': (fake_png(), 'a.png')}, content_type='multipart/form-data')
    assert b'choose the photos again' in r.data
    assert b'choose the photos again' not in admin.post('/admin/products/add', data={**KETTLE, 'price': ''}).data


def test_import_says_when_a_product_is_hidden_from_customers(login, db, preview_dir):
    c = db()
    c.execute("UPDATE products SET status='archived' WHERE id=5")
    c.commit()
    admin = login('admin', 'adminpass')
    page = upload(admin, csv_file([['Electric Kettle', 'Home & Kitchen', '2000', '', '9', '', '', '', '', '']])).data.decode()
    assert 'This product is archived' in page
