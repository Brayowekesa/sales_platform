"""Product status (on sale, draft, archived) and the shop's categories.

Product status (`products.status`):
- active: on sale. The only status customers see in the shop, search, deals, the sitemap and suggestions.
- draft: being prepared. Only staff can open its page (to preview it).
- archived: no longer sold. Its page still opens (old links, past orders) but says so and can't be bought.
  Products that appear in past orders are archived instead of deleted, so order history stays complete.

Categories (`categories` table): name, slug, menu order and whether it shows in the menu. Products keep
the category name in `products.category`; renaming a category renames it on its products too.
"""
import re

ACTIVE = 'active'
DRAFT = 'draft'
ARCHIVED = 'archived'
PRODUCT_STATUSES = (ACTIVE, DRAFT, ARCHIVED)
PRODUCT_STATUS_LABELS = {ACTIVE: 'On sale', DRAFT: 'Draft (hidden)', ARCHIVED: 'Archived (no longer sold)'}

# SQL for "customers can see and buy it": add to WHERE clauses (alias p, or none)
ON_SALE = "status = 'active'"
P_ON_SALE = "p.status = 'active'"

MENU_SIZE = 7


def slugify(name):
    slug = re.sub(r'[^a-z0-9]+', '-', (name or '').lower()).strip('-')
    return slug or 'category'


def _free_slug(conn, name, skip_id=None):
    base = slugify(name)
    slug, n = base, 2
    while conn.execute('SELECT 1 FROM categories WHERE slug = ? AND id != ?', (slug, skip_id or 0)).fetchone():
        slug, n = f'{base}-{n}', n + 1
    return slug


def all_categories(conn):
    """Every category, in menu order, with how many products (on sale / in total) use it."""
    return [dict(r) for r in conn.execute(f'''
        SELECT c.*,
               (SELECT COUNT(*) FROM products p WHERE p.category = c.name AND {P_ON_SALE}) AS on_sale,
               (SELECT COUNT(*) FROM products p WHERE p.category = c.name) AS products
        FROM categories c ORDER BY c.sort_order, lower(c.name)''').fetchall()]


def adopt_missing(conn):
    """Add any category products use that isn't in the table yet (e.g. products added straight in the database)."""
    for r in conn.execute("""SELECT DISTINCT category FROM products
                             WHERE category IS NOT NULL AND category != ''
                             AND category NOT IN (SELECT name FROM categories)""").fetchall():
        ensure(conn, r['category'])


def names(conn):
    return [r['name'] for r in conn.execute('SELECT name FROM categories ORDER BY sort_order, lower(name)').fetchall()]


def menu(conn, limit=MENU_SIZE):
    """Categories for the shop menu: shown ones that have something on sale, in the owner's order."""
    return [r['name'] for r in conn.execute(f'''
        SELECT c.name FROM categories c
        WHERE c.is_active = 1 AND EXISTS (SELECT 1 FROM products p WHERE p.category = c.name AND {P_ON_SALE})
        ORDER BY c.sort_order, lower(c.name) LIMIT ?''', (limit,)).fetchall()]


def ensure(conn, name):
    """Make sure a category exists (a product saved or imported with a new one). Returns its name."""
    name = (name or '').strip()
    if name and not conn.execute('SELECT 1 FROM categories WHERE name = ?', (name,)).fetchone():
        last = conn.execute('SELECT COALESCE(MAX(sort_order), 0) FROM categories').fetchone()[0]
        conn.execute('INSERT INTO categories (name, slug, sort_order) VALUES (?, ?, ?)',
                     (name, _free_slug(conn, name), int(last or 0) + 10))
    return name


class CategoryError(ValueError):
    pass


def _clean_name(name):
    name = re.sub(r'\s+', ' ', (name or '')).strip()
    if not name:
        raise CategoryError('Enter a name.')
    if len(name) > 60:
        raise CategoryError('Keep the name under 60 characters.')
    return name


def add(conn, name):
    name = _clean_name(name)
    if conn.execute('SELECT 1 FROM categories WHERE lower(name) = lower(?)', (name,)).fetchone():
        raise CategoryError(f'"{name}" already exists.')
    return ensure(conn, name)


def update(conn, category_id, name, sort_order, is_active):
    """Rename / reorder / show or hide one category. A rename moves its products with it."""
    row = conn.execute('SELECT * FROM categories WHERE id = ?', (category_id,)).fetchone()
    if not row:
        raise CategoryError('That category no longer exists.')
    name = _clean_name(name)
    if conn.execute('SELECT 1 FROM categories WHERE lower(name) = lower(?) AND id != ?', (name, category_id)).fetchone():
        raise CategoryError(f'"{name}" already exists.')
    slug = row['slug'] if name == row['name'] else _free_slug(conn, name, category_id)
    conn.execute('UPDATE categories SET name = ?, slug = ?, sort_order = ?, is_active = ? WHERE id = ?',
                 (name, slug, int(sort_order), 1 if is_active else 0, category_id))
    if name != row['name']:
        conn.execute('UPDATE products SET category = ? WHERE category = ?', (name, row['name']))
    return row['name'], name


def delete(conn, category_id):
    row = conn.execute('SELECT * FROM categories WHERE id = ?', (category_id,)).fetchone()
    if not row:
        raise CategoryError('That category no longer exists.')
    used = conn.execute('SELECT COUNT(*) FROM products WHERE category = ?', (row['name'],)).fetchone()[0]
    if used:
        raise CategoryError(f'{used} product{"s" if used != 1 else ""} still use "{row["name"]}". '
                            'Move them to another category first, or hide it from the menu instead.')
    conn.execute('DELETE FROM categories WHERE id = ?', (category_id,))
    return row['name']
