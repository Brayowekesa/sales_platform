"""Busy lookups (product pages, order pages, reports, deletes) have an index on both databases."""
from shop.db import _LOOKUP_INDEXES


def index_names(c):
    if c.dialect == 'sqlite':
        return {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()}
    return {r[0] for r in c.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'").fetchall()}


def test_lookup_indexes_exist(app, db):
    names = index_names(db())
    missing = [name for name, _, _ in _LOOKUP_INDEXES if name not in names]
    assert not missing


def test_product_photos_are_read_with_the_index(app, db):
    c = db()
    if c.dialect != 'sqlite':
        return       # PostgreSQL picks a full read on a tiny test table; the index is checked above
    plan = ' '.join(str(r[-1]) for r in c.execute(
        'EXPLAIN QUERY PLAN SELECT path FROM product_images WHERE product_id = ? ORDER BY sort_order, id', (1,)).fetchall())
    assert 'idx_product_images_product' in plan


def test_every_column_pointing_at_another_table_has_an_index(app, db):
    """SQLite only: a new table with a REFERENCES column should come with an index (or be listed here)."""
    c = db()
    if c.dialect != 'sqlite':
        return
    not_needed = {('order_items', 'variant_id'), ('carts', 'variant_id'), ('order_proofs', 'uploaded_by')}   # rare deletes, small tables
    missing = []
    for (table,) in c.execute("SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite%'").fetchall():
        first_columns = set()
        for idx in c.execute(f'PRAGMA index_list("{table}")').fetchall():
            cols = c.execute(f'PRAGMA index_info("{idx[1]}")').fetchall()
            if cols:
                first_columns.add(cols[0][2])
        for fk in c.execute(f'PRAGMA foreign_key_list("{table}")').fetchall():
            if fk[3] not in first_columns and (table, fk[3]) not in not_needed:
                missing.append(f'{table}.{fk[3]}')
    assert not missing, f'add an index for: {missing}'
