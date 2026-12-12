"""Product search (critique M5).

PostgreSQL: a full-text index over name (weight A), category (B) and description (C), ranked with ts_rank,
plus near matches on the name ("samsng" finds "Samsung") when the pg_trgm extension is available.
SQLite (local development): substring match, name matches first.
Both: products on sale only, in-stock items first.

Searches that find nothing are counted per day (search_misses), so the owner sees what people look for.
"""
from shop.categories import ON_SALE

NEAR_MATCH = 0.3          # pg_trgm similarity needed for a near match on the name


def has_trigrams(conn):
    return conn.dialect == 'postgres' and bool(conn.execute(
        "SELECT 1 FROM pg_extension WHERE extname = 'pg_trgm'").fetchone())


def _like(query):
    return '%' + query.lower().replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_') + '%'


def find(conn, query, limit, offset):
    """(total, rows) for a search box query."""
    like = _like(query)
    if conn.dialect == 'postgres':
        near = has_trigrams(conn)
        match = (f"{ON_SALE} AND (search_doc @@ websearch_to_tsquery('simple', ?) "
                 "OR lower(name) LIKE ? ESCAPE '\\' OR lower(category) LIKE ? ESCAPE '\\'"
                 + (' OR similarity(lower(name), lower(?)) >= ?' if near else '') + ')')
        params = [query, like, like] + ([query, NEAR_MATCH] if near else [])
        order = ("(stock > 0) DESC, ts_rank(search_doc, websearch_to_tsquery('simple', ?)) DESC, "
                 + ('similarity(lower(name), lower(?)) DESC, ' if near else '') + 'lower(name) LIKE ? ESCAPE \'\\\' DESC, name')
        order_params = [query] + ([query] if near else []) + [like]
    else:
        match = (f"{ON_SALE} AND (lower(name) LIKE ? ESCAPE '\\' OR lower(description) LIKE ? ESCAPE '\\' "
                 "OR lower(category) LIKE ? ESCAPE '\\')")
        params = [like, like, like]
        order = "(stock > 0) DESC, (lower(name) LIKE ? ESCAPE '\\') DESC, name"
        order_params = [like]
    total = conn.execute(f'SELECT COUNT(*) FROM products WHERE {match}', params).fetchone()[0] or 0
    rows = [dict(r) for r in conn.execute(f'SELECT * FROM products WHERE {match} ORDER BY {order} LIMIT ? OFFSET ?',
                                          params + order_params + [limit, offset]).fetchall()]
    return total, rows


def record_miss(conn, query, day):
    term = ' '.join(query.lower().split())[:60]
    if term:
        conn.execute('''INSERT INTO search_misses (term, day, searches) VALUES (?, ?, 1)
                        ON CONFLICT (term, day) DO UPDATE SET searches = search_misses.searches + 1''', (term, day))


def top_misses(conn, start_day, end_day, limit=15):
    return [dict(r) for r in conn.execute('''SELECT term, SUM(searches) AS searches FROM search_misses
                                             WHERE day >= ? AND day <= ? GROUP BY term
                                             ORDER BY SUM(searches) DESC, term LIMIT ?''',
                                          (start_day, end_day, limit)).fetchall()]
