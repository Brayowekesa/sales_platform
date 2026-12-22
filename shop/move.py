"""Moving a whole shop from SQLite to PostgreSQL (flask copy-to-postgres).

The tables, their columns and the order to copy them in are read from the database itself, so a table added by a new
feature is moved without anyone remembering to list it here. A table that should stay behind must be named in STAYS.

The SQLite file is never changed: a private copy of it is upgraded to the latest version first, then moved. Everything
goes in as one transaction and every table is counted at the end, so it either all arrives or nothing does.
"""
import os
import sqlite3
import tempfile

from shop.db import MIGRATIONS, DatabaseError, direct_connection, schema_version, upgrade

STAYS = {
    'schema_version': 'each database keeps its own',
    'rate_limit_events': 'counts of tries in the last minutes',
    'outbox': 'a waiting message could be sent twice, by the old shop and the new one',
}


class MoveError(Exception):
    """The move can't be done; the message is safe to show."""


def _tables(src):
    return sorted(r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%'").fetchall())


def _target_columns(dst):
    """{table: {column: data type}} of the PostgreSQL shop."""
    out = {}
    for r in dst.execute('''SELECT table_name, column_name, data_type FROM information_schema.columns
                                              WHERE table_schema = current_schema() ORDER BY table_name, ordinal_position''').fetchall():
        out.setdefault(r[0], {})[r[1]] = r[2]
    return out


def links(dst):
    """[(table, column, the table it points at, may be empty)] for every foreign key (they all point at an id)."""
    return [(r[0], r[1], r[2], r[3]) for r in dst.execute('''
        SELECT c.conrelid::regclass::text AS child, a.attname, c.confrelid::regclass::text AS parent, NOT a.attnotnull AS optional
        FROM pg_constraint c JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
        WHERE c.contype = 'f' AND c.connamespace = current_schema()::regnamespace ORDER BY 1, 2''').fetchall()]


def copy_order(tables, keys):
    """Parents before children, so nothing arrives before the row it points at."""
    waiting = {t: {parent for table, _, parent, _ in keys if table == t and parent != t and parent in tables} for t in tables}
    order = []
    while waiting:
        ready = sorted(t for t, parents in waiting.items() if not parents & waiting.keys())
        if not ready:
            raise MoveError(f"These tables point at each other, so none can go first: {', '.join(sorted(waiting))}.")
        order += ready
        for t in ready:
            del waiting[t]
    return order


def _open_copy(path, folder):
    """A private copy of the SQLite shop (with what is still in its -wal file), upgraded to the latest version."""
    copy = os.path.join(folder, 'shop.db')
    try:
        original, new = sqlite3.connect(path, timeout=10), sqlite3.connect(copy)
        try:
            original.backup(new)
        finally:
            original.close()
            new.close()
        src = direct_connection(database_path=copy)
    except sqlite3.DatabaseError as e:
        raise MoveError(f'{os.path.basename(path)} could not be read as a shop database ({e}).')
    try:
        src.execute('PRAGMA foreign_keys = OFF')          # old rows may point at deleted ones: found and shown below
        if not {'users', 'products', 'orders'} <= set(_tables(src)):
            raise MoveError(f'{os.path.basename(path)} is not a shop database. Give the sales.db of your shop.')
        if schema_version(src) > max(m[0] for m in MIGRATIONS):
            raise MoveError('This file was made by a newer version of the shop. Update the shop here first.')
        upgrade(src)
        src.commit()
    except Exception:
        src.close()
        raise
    return src


def _broken(src, order, keys, say, leave_out):
    """Rows that point at something deleted long ago: SQLite let them stay, PostgreSQL refuses them. A pointer that may
    be empty is emptied. For the others the move stops and lists them, unless the owner chose to leave them out."""
    found = []
    for table in order:                                   # parents first: leaving one out can break its children too
        mine = sorted((k for k in keys if k[0] == table and k[2] in order), key=lambda k: k[2] == table)      # itself last
        for _, column, parent, optional in mine:
            where = f'{column} IS NOT NULL AND {column} NOT IN (SELECT id FROM {parent})'
            rows = src.execute(f'SELECT rowid, {column} FROM {table} WHERE {where} ORDER BY rowid').fetchall()
            if not rows:
                continue
            what = ', '.join(f'#{r[0]}' for r in rows[:10]) + (f' and {len(rows) - 10} more' if len(rows) > 10 else '')
            if optional:
                src.execute(f'UPDATE {table} SET {column} = NULL WHERE {where}')
                say(f'  note: {table} {what}: {column} was emptied (it pointed at a deleted row in {parent})')
            else:
                found.append(f'{table} {what}: {column} points at a deleted row in {parent}')
                src.execute(f'DELETE FROM {table} WHERE {where}')     # in the private copy only
    if found and not leave_out:
        raise MoveError('Nothing was moved. These rows point at something that was deleted, and PostgreSQL does not accept them:\n  '
                        + '\n  '.join(found) + '\nTo move everything except these rows, run it again with --leave-out-broken.')
    for line in found:
        say(f'  left out: {line}')


def _copy_table(src, dst, table, columns, say):
    here = [r[1] for r in src.execute(f'PRAGMA table_info({table})').fetchall()]
    cols = [c for c in here if c in columns]
    lost = [c for c in here if c not in columns and src.execute(f'SELECT 1 FROM {table} WHERE {c} IS NOT NULL LIMIT 1').fetchone()]
    if lost:
        say(f"  note: {table}: left behind, the shop no longer uses: {', '.join(lost)}")
    # SQLite lets an empty text sit in a number or date column; PostgreSQL wants nothing there
    not_text = [i for i, c in enumerate(cols) if columns[c] not in ('text', 'character varying')]
    insert = f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)})"
    rows, count = src.raw.execute(f"SELECT {', '.join(cols)} FROM {table} ORDER BY rowid"), 0
    while chunk := rows.fetchmany(1000):
        values = [list(r) for r in chunk]
        for v in values:
            for i in not_text:
                if v[i] == '':
                    v[i] = None
        try:
            dst.executemany(insert, values)
        except DatabaseError as e:
            raise MoveError(f'Nothing was moved. PostgreSQL did not accept a row of {table}: {str(e).splitlines()[0]}')
        count += len(values)
    if 'id' in cols:                                      # continue numbering after the copied ids
        dst.execute(f"SELECT setval(pg_get_serial_sequence('{table}', 'id'), COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false)")
    return count


def sqlite_to_postgres(path, url, leave_out_broken=False, say=print):
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as folder:
        dst = direct_connection(url)
        try:
            for table in ('users', 'products', 'orders'):
                if dst.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]:
                    raise MoveError(f'The PostgreSQL database already has {table} - refusing to overwrite it.')
            src = _open_copy(path, folder)
            try:
                target = _target_columns(dst)
                tables = [t for t in _tables(src) if t not in STAYS]
                unknown = [t for t in tables if t not in target and src.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]]
                if unknown:                               # every current table was made by upgrade(), so these are leftovers
                    say(f"  note: left behind, the shop no longer uses them: {', '.join(unknown)}")
                missed = set(target) - set(tables) - set(STAYS)
                if missed or not tables:                  # never say "done" about a table nobody looked at
                    raise MoveError(f"Nothing was moved. These tables were not found in the old shop: {', '.join(sorted(missed))}.")
                keys = links(dst)
                order = copy_order({t for t in tables if t in target}, keys)
                _broken(src, order, keys, say, leave_out_broken)
                for table in reversed(order):             # the defaults a new shop starts with: the old shop has its own
                    dst.execute(f'DELETE FROM {table}')
                counts = {table: _copy_table(src, dst, table, target[table], say) for table in order}
                # Products without any price history (a very old file) start their history today (honest-price rule)
                dst.execute('''INSERT INTO price_history (product_id, price, original_price)
                               SELECT id, price, original_price FROM products p
                               WHERE NOT EXISTS (SELECT 1 FROM price_history h WHERE h.product_id = p.id)''')
                for table, count in counts.items():
                    there = dst.execute(f'SELECT COUNT(*) FROM {table}').fetchone()[0]
                    if there != count and not (table == 'price_history' and there > count):
                        raise MoveError(f'Nothing was moved. {table} has {count} rows here but {there} arrived.')
                    say(f'  {table}: {count} rows')
                waiting = src.execute("SELECT COUNT(*) FROM outbox WHERE status = 'pending'").fetchone()[0]
                if waiting:
                    say(f'  note: {waiting} message(s) still waiting to be sent stay in the old shop.')
                dst.commit()
            finally:
                src.close()
        except Exception:
            dst.rollback()
            raise
        finally:
            dst.close()
