"""Moving a whole shop from SQLite to PostgreSQL: nothing may be left behind, whatever tables later features add."""
import re
import shutil
import sqlite3
from datetime import datetime

import pytest

from conftest import PG_URL
from shop import create_app, move
from shop.db import direct_connection

needs_pg = pytest.mark.skipif(not PG_URL, reason='needs TEST_DATABASE_URL (PostgreSQL)')


@pytest.fixture
def old_shop(tmp_path):
    path = tmp_path / 'sales.db'
    create_app({'TESTING': True, 'SECRET_KEY': 'x', 'DATABASE_PATH': str(path), 'DATABASE_URL': ''})
    return path


@pytest.fixture
def run(tmp_path):
    """run(path, *options): the command into an empty PostgreSQL shop; run.again(...) keeps what is there."""
    def fresh():
        c = direct_connection(PG_URL)
        c.execute('DROP SCHEMA public CASCADE')
        c.execute('CREATE SCHEMA public')
        c.commit()
        c.close()

    def again(path, *options):
        app = create_app({'TESTING': True, 'SECRET_KEY': 'x', 'DATABASE_URL': PG_URL, 'DATABASE_PATH': str(tmp_path / 'unused.db')})
        return app.test_cli_runner().invoke(args=['copy-to-postgres', str(path), *options])

    def go(path, *options):
        fresh()
        return again(path, *options)
    go.again = again
    return go


def change(path, *statements):
    c = sqlite3.connect(path)
    for sql in statements:
        c.execute(sql)
    c.commit()
    c.close()


def pg(sql):
    c = direct_connection(PG_URL)
    try:
        return [tuple(r[i] for i in range(len(r))) for r in c.execute(sql).fetchall()]
    finally:
        c.close()


def same(value):
    if isinstance(value, datetime):
        return value.strftime('%Y-%m-%d %H:%M:%S')
    return float(value) if isinstance(value, (int, float)) else value


def fill_every_table(path):
    """One made-up row in each table, with something in every column. Returns {table: (columns, row)}."""
    c = sqlite3.connect(path)
    c.execute('PRAGMA foreign_keys = OFF')
    out = {}
    for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%'").fetchall():
        if table in move.STAYS:
            continue
        points = {r[3] for r in c.execute(f'PRAGMA foreign_key_list({table})').fetchall()}
        cols, row = [], []
        for _, name, kind, *_ in c.execute(f'PRAGMA table_info({table})').fetchall():
            kind = kind.upper()
            cols.append(name)
            row.append(77 if name == 'id' or name in points else 1 if 'INT' in kind else 12.5 if 'REAL' in kind
                       else '2026-01-02 03:04:05' if 'DATE' in kind or 'TIME' in kind else f'{table} {name}')
        c.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", row)
        out[table] = (cols, row)
    c.commit()
    c.close()
    return out


@needs_pg
def test_every_table_and_every_value_arrives(old_shop, run):
    rows = fill_every_table(old_shop)
    assert {'payments', 'refunds', 'categories', 'services', 'technicians', 'service_bookings', 'order_services', 'riders', 'cash_handins'} <= set(rows)
    before = old_shop.read_bytes()
    result = run(old_shop)
    assert result.exit_code == 0, result.output
    assert old_shop.read_bytes() == before                                     # the original is only read
    old = sqlite3.connect(old_shop)
    for table, (cols, row) in rows.items():
        key = cols[0]
        there = pg(f"SELECT {', '.join(cols)} FROM {table} WHERE {key} = '{row[0]}'")
        assert [[same(v) for v in r] for r in there] == [[same(v) for v in row]], table
        count = old.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
        assert pg(f'SELECT COUNT(*) FROM {table}') == [(count,)] and f'  {table}: {count} rows' in result.output, table
    old.close()
    c = direct_connection(PG_URL)                                              # numbering goes on after the copied rows
    assert c.execute("INSERT INTO riders (name, phone) VALUES ('New', '0712000111')").lastrowid == 78
    c.rollback()
    c.close()


@needs_pg
def test_a_table_that_stays_behind_is_a_choice(old_shop, run):
    """A new feature's table is moved by itself; if it should stay, it is named in move.STAYS with the reason."""
    assert run(old_shop).exit_code == 0
    c = direct_connection(PG_URL)
    tables = {r[0] for r in c.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'").fetchall()}
    keys = move.links(c)
    c.close()
    order = move.copy_order(tables - set(move.STAYS), keys)
    assert set(order) == tables - set(move.STAYS)
    for table, _, parent, _ in keys:
        assert parent == table or order.index(parent) < order.index(table)


@needs_pg
def test_changes_not_yet_in_the_main_file_are_moved_too(old_shop, run):
    """SQLite keeps the newest changes in sales.db-wal while the shop is open."""
    open_shop = sqlite3.connect(old_shop)
    open_shop.execute("INSERT INTO users (username, email, password_hash) VALUES ('late', 'late@example.com', 'x')")
    open_shop.commit()
    assert (old_shop.parent / 'sales.db-wal').exists()
    result = run(old_shop)
    open_shop.close()
    assert result.exit_code == 0 and pg('SELECT username FROM users') == [('late',)]


BROKEN = ("INSERT INTO users (id, username, email, password_hash) VALUES (1, 'jane', 'jane@example.com', 'x')",
          "INSERT INTO products (id, name, price) VALUES (1, 'Kettle', 1500)",
          "INSERT INTO orders (id, user_id, total_amount) VALUES (1, 1, 1500), (2, 55, 700)",
          "INSERT INTO order_items (order_id, product_id, quantity, price) VALUES (1, 1, 1, 1500), (2, 1, 1, 700)",
          "INSERT INTO orders (id, user_id, total_amount, rider_id) VALUES (3, 1, 900, 99)")


@needs_pg
def test_rows_pointing_at_deleted_ones_stop_the_move_and_are_listed(old_shop, run):
    change(old_shop, *BROKEN)
    result = run(old_shop)
    assert result.exit_code != 0 and 'Nothing was moved' in result.output
    assert 'orders #2: user_id points at a deleted row in users' in result.output and 'order_items #2' in result.output
    assert pg('SELECT COUNT(*) FROM users') == [(0,)] and pg('SELECT COUNT(*) FROM delivery_zones') == [(5,)]
    result = run.again(old_shop, '--leave-out-broken')
    assert result.exit_code == 0, result.output
    assert 'left out: orders #2' in result.output and 'orders #3: rider_id was emptied' in result.output
    assert pg('SELECT id, rider_id FROM orders ORDER BY id') == [(1, None), (3, None)] and pg('SELECT order_id FROM order_items') == [(1,)]
    c = sqlite3.connect(old_shop)
    assert c.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 3          # still all there in the old shop
    c.close()


@needs_pg
def test_a_row_postgres_refuses_moves_nothing(old_shop, run):
    change(old_shop, *BROKEN[:2], "UPDATE products SET stock = 'many'")
    result = run(old_shop)
    assert result.exit_code != 0 and 'did not accept a row of products' in result.output and 'Traceback' not in result.output
    assert pg('SELECT COUNT(*) FROM users') == [(0,)] and pg('SELECT COUNT(*) FROM products') == [(0,)]
    change(old_shop, "UPDATE products SET stock = 3, added_at = ''")       # empty text in a date: nothing there
    assert run.again(old_shop).exit_code == 0 and pg('SELECT stock, added_at FROM products') == [(3, None)]


@needs_pg
def test_leftovers_and_waiting_messages_are_mentioned(old_shop, run):
    change(old_shop, 'CREATE TABLE old_banners (id INTEGER, name TEXT)', "INSERT INTO old_banners VALUES (1, 'x')",
           "INSERT INTO outbox (channel, recipient, body) VALUES ('sms', '0712345678', 'Hi')")
    result = run(old_shop)
    assert result.exit_code == 0 and 'no longer uses them: old_banners' in result.output
    assert '1 message(s) still waiting' in result.output and pg('SELECT COUNT(*) FROM outbox') == [(0,)]


@needs_pg
def test_wrong_files_are_refused(old_shop, run, tmp_path):
    (tmp_path / 'photo.db').write_bytes(b'not a database at all' * 200)
    change(tmp_path / 'other.db', 'CREATE TABLE things (id INTEGER)')
    shutil.copy(old_shop, tmp_path / 'newer.db')
    change(tmp_path / 'newer.db', 'INSERT INTO schema_version (version) VALUES (9999)')
    for name, says in (('photo.db', 'could not be read'), ('other.db', 'not a shop database'), ('newer.db', 'newer version')):
        result = run(tmp_path / name)
        assert result.exit_code != 0 and says in re.sub(r'\s+', ' ', result.output) and 'Traceback' not in result.output, name
    assert pg('SELECT COUNT(*) FROM delivery_zones') == [(5,)]


def test_parents_go_first_and_a_circle_is_reported():
    keys = [('items', 'order_id', 'orders', False), ('orders', 'user_id', 'users', False), ('orders', 'again_of', 'orders', True)]
    assert move.copy_order({'items', 'orders', 'users'}, keys) == ['users', 'orders', 'items']
    with pytest.raises(move.MoveError, match='point at each other'):
        move.copy_order({'items', 'orders', 'users'}, keys + [('users', 'last_item', 'items', True)])
