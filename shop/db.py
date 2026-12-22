"""Database access for SQLite (development) and PostgreSQL (production).

Set DATABASE_URL=postgresql://user:password@host:5432/dbname to use PostgreSQL;
without it the app uses the SQLite file in DATABASE_PATH.

The rest of the app writes SQLite-style SQL with ? placeholders; on PostgreSQL the
Connection wrapper below translates it, so views don't need to care which database is used.
"""
import atexit
import re
import sqlite3

from flask import current_app

try:
    import psycopg
    from psycopg.types.numeric import FloatLoader
    from psycopg_pool import ConnectionPool
    # Money is stored exactly (NUMERIC(12,2)) but read as a Python float like on SQLite, so the shop's
    # arithmetic is the same on both databases; every amount is rounded to cents when saved.
    psycopg.adapters.register_loader('numeric', FloatLoader)
except ImportError:  # PostgreSQL support is optional for local development
    psycopg = None
    ConnectionPool = None

# Catch these instead of sqlite3.* so the code works on both databases
IntegrityError = (sqlite3.IntegrityError,) + ((psycopg.IntegrityError,) if psycopg else ())
DatabaseError = (sqlite3.Error,) + ((psycopg.Error,) if psycopg else ())

# Tables without an "id" column (INSERTs into these don't return a new id)
_NO_ID_TABLES = {'settings', 'schema_version', 'search_misses'}
_pools = {}


@atexit.register
def _close_pools():
    for pool in _pools.values():
        pool.close(timeout=1)


# ---------------------------------------------------------------- connections
class Row(dict):
    """A result row usable like sqlite3.Row: row['name'], row[0] and dict(row)."""
    def __getitem__(self, key):
        if isinstance(key, int):
            return list(self.values())[key]
        return super().__getitem__(key)


def _row_factory(cursor):
    names = [c.name for c in cursor.description] if cursor.description else []
    return lambda values: Row(zip(names, values))


class Cursor:
    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid if lastrowid is not None else getattr(cursor, 'lastrowid', None)

    @property
    def rowcount(self):
        return self._cursor.rowcount

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()

    def __iter__(self):
        return iter(self._cursor.fetchall())


def _to_postgres(sql):
    """? placeholders -> %s (outside quoted strings); literal % -> %%."""
    out, quote = [], None
    for ch in sql:
        if quote:
            out.append('%%' if ch == '%' else ch)
            if ch == quote:
                quote = None
        elif ch in ("'", '"'):
            quote = ch
            out.append(ch)
        elif ch == '?':
            out.append('%s')
        elif ch == '%':
            out.append('%%')
        else:
            out.append(ch)
    return ''.join(out)


class Connection:
    """Same interface for both databases. Use as `with get_db_connection() as conn:` -
    commits on success, rolls back on error, then closes."""

    def __init__(self, raw, dialect, pool=None):
        self.raw, self.dialect, self._pool, self._closed = raw, dialect, pool, False

    def execute(self, sql, params=()):
        if self.dialect == 'sqlite':
            return Cursor(self.raw.execute(sql, params))
        sql = _to_postgres(sql)
        returning = False
        m = re.match(r'\s*INSERT\s+INTO\s+(\w+)', sql, re.I)
        if m and m.group(1).lower() not in _NO_ID_TABLES and 'RETURNING' not in sql.upper():
            sql += ' RETURNING id'
            returning = True
        cur = self.raw.cursor()
        cur.execute(sql, params)
        lastrowid = None
        if returning:
            row = cur.fetchone()      # None when an INSERT ... SELECT inserted nothing
            if row is not None:
                lastrowid = row['id'] if isinstance(row, dict) else row[0]
        return Cursor(cur, lastrowid)

    def executemany(self, sql, seq):
        if self.dialect == 'sqlite':
            return self.raw.executemany(sql, seq)
        cur = self.raw.cursor()
        cur.executemany(_to_postgres(sql), seq)
        return Cursor(cur)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._pool is not None:
            self._pool.putconn(self.raw)
        else:
            self.raw.close()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if exc_type is None:
                self.commit()
            else:
                self.rollback()
        finally:
            self.close()
        return False


def direct_connection(database_url='', database_path=None):
    """A plain (not pooled) connection - for scripts and tests. Remember to close it."""
    if database_url.startswith(('postgres://', 'postgresql://')):
        raw = psycopg.connect(database_url.replace('postgres://', 'postgresql://', 1), row_factory=_row_factory, options='-c TimeZone=UTC')
        return Connection(raw, 'postgres')
    conn = sqlite3.connect(database_path, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return Connection(conn, 'sqlite')


def database_url():
    return current_app.config.get('DATABASE_URL') or ''


def get_db_connection():
    url = database_url()
    if url.startswith(('postgres://', 'postgresql://')):
        if psycopg is None:
            raise RuntimeError('DATABASE_URL points to PostgreSQL but psycopg is not installed: pip install "psycopg[binary,pool]"')
        pool = _pools.get(url)
        if pool is None:
            pool = _pools[url] = ConnectionPool(
                url.replace('postgres://', 'postgresql://', 1), min_size=1, max_size=int(current_app.config.get('DB_POOL_SIZE', 10)),
                kwargs={'row_factory': _row_factory, 'options': '-c TimeZone=UTC'}, open=True)
        raw = pool.getconn()
        return Connection(raw, 'postgres', pool)
    conn = sqlite3.connect(current_app.config['DATABASE_PATH'], timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA foreign_keys = ON')
    return Connection(conn, 'sqlite')


# ---------------------------------------------------------------- schema
# Written once; {ID}, {TS} and {MONEY} become the right types for each database.
# {MONEY} stays floating point because old migrations also used it for map pins: migration 27 turns the
# real money columns into NUMERIC(12,2). A new money column: use {CENTS} (and add it to MONEY_COLUMNS only if its
# table existed before migration 27; newer tables are made with NUMERIC from the start).
_TYPES = {
    'sqlite': {'ID': 'INTEGER PRIMARY KEY AUTOINCREMENT', 'TS': 'DATETIME', 'MONEY': 'REAL', 'CENTS': 'REAL'},
    'postgres': {'ID': 'SERIAL PRIMARY KEY', 'TS': 'TIMESTAMP', 'MONEY': 'DOUBLE PRECISION', 'CENTS': 'NUMERIC(12,2)'},
}

SCHEMA_V1 = [
    '''CREATE TABLE IF NOT EXISTS users (
        id {ID},
        username TEXT UNIQUE NOT NULL,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        is_admin INTEGER DEFAULT 0,
        confirmed INTEGER DEFAULT 0,
        verification_code TEXT,
        verification_code_expires TEXT,          -- 'YYYY-MM-DD HH:MM:SS' (UTC)
        verification_attempts INTEGER DEFAULT 0,
        phone TEXT,                              -- remembered for the next checkout
        created_at {TS} DEFAULT CURRENT_TIMESTAMP)''',
    '''CREATE TABLE IF NOT EXISTS promotions (
        id {ID},
        title TEXT NOT NULL,
        image_path TEXT,
        target_url TEXT,
        alt_text TEXT,
        original_price {MONEY},
        promo_price {MONEY},
        discount_text TEXT,
        is_active INTEGER DEFAULT 1,
        display_order INTEGER DEFAULT 0,
        created_at {TS} DEFAULT CURRENT_TIMESTAMP)''',
    '''CREATE TABLE IF NOT EXISTS products (
        id {ID},
        name TEXT NOT NULL,
        description TEXT,
        image TEXT DEFAULT 'uploads/default.jpg',
        category TEXT DEFAULT 'Uncategorized',
        stock INTEGER DEFAULT 0,
        price {MONEY} NOT NULL,
        original_price {MONEY},
        sale_start_date {TS},
        sale_end_date {TS},
        is_on_sale INTEGER DEFAULT 0,
        added_at {TS} DEFAULT CURRENT_TIMESTAMP)''',
    '''CREATE TABLE IF NOT EXISTS carts (
        id {ID},
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        quantity INTEGER NOT NULL,
        added_at {TS} DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (user_id, product_id))''',
    '''CREATE TABLE IF NOT EXISTS orders (
        id {ID},
        user_id INTEGER NOT NULL REFERENCES users(id),
        order_date {TS} DEFAULT CURRENT_TIMESTAMP,
        subtotal {MONEY},
        delivery_fee {MONEY} DEFAULT 0,
        total_amount {MONEY} NOT NULL,
        status TEXT DEFAULT 'Pending',
        payment_method TEXT,
        shipping_address TEXT,
        transaction_id TEXT,
        contact_name TEXT,
        contact_phone TEXT,
        delivery_method TEXT,
        delivery_zone TEXT)''',
    '''CREATE TABLE IF NOT EXISTS order_items (
        id {ID},
        order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        product_id INTEGER NOT NULL REFERENCES products(id),
        quantity INTEGER NOT NULL,
        price {MONEY} NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS reviews (
        id {ID},
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        rating INTEGER CHECK (rating BETWEEN 1 AND 5),
        comment TEXT,
        created_at {TS} DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (user_id, product_id))''',
    '''CREATE TABLE IF NOT EXISTS wishlists (
        id {ID},
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        added_at {TS} DEFAULT CURRENT_TIMESTAMP,
        UNIQUE (user_id, product_id))''',
    '''CREATE TABLE IF NOT EXISTS activity_logs (
        id {ID},
        user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        action TEXT NOT NULL,
        details TEXT,
        timestamp {TS} DEFAULT CURRENT_TIMESTAMP)''',
    '''CREATE TABLE IF NOT EXISTS rate_limit_events (
        id {ID},
        kind TEXT NOT NULL,
        key TEXT NOT NULL,
        created_at {TS} DEFAULT CURRENT_TIMESTAMP)''',
    'CREATE INDEX IF NOT EXISTS idx_rate_limit ON rate_limit_events(kind, key, created_at)',
    '''CREATE TABLE IF NOT EXISTS delivery_zones (
        id {ID},
        name TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'delivery',   -- 'delivery' or 'pickup'
        fee {MONEY} NOT NULL DEFAULT 0,
        free_over {MONEY},                       -- free delivery when the subtotal reaches this
        eta TEXT,
        details TEXT,
        is_active INTEGER DEFAULT 1,
        sort_order INTEGER DEFAULT 0)''',
    'CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT)',
    '''CREATE TABLE IF NOT EXISTS order_status_history (
        id {ID},
        order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        status TEXT NOT NULL,
        note TEXT,
        created_at {TS} DEFAULT CURRENT_TIMESTAMP)''',
    '''CREATE TABLE IF NOT EXISTS product_images (
        id {ID},
        product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        path TEXT NOT NULL,
        sort_order INTEGER DEFAULT 0)''',
    'CREATE INDEX IF NOT EXISTS idx_orders_user ON orders(user_id)',
    'CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id)',
    'CREATE INDEX IF NOT EXISTS idx_products_category ON products(category)',
]

# Customers read this at checkout, so it must not talk about the admin panel.
# (The shop's address and opening hours from Shop settings are shown next to it.)
PICKUP_DEFAULT_DETAILS = "Collect from our shop. We'll call or text you when your order is ready."
OLD_PICKUP_DETAILS = ('Set your shop address and opening hours in Admin -> Shop settings.',
                      'Set your shop address and opening hours in Admin -> Delivery.')

DEFAULT_DELIVERY_ZONES = [
    ('Nairobi CBD', 'delivery', 150, 3000, 'Same day', 'Orders placed before 2 pm arrive the same day.', 0),
    ('Nairobi suburbs', 'delivery', 250, 3000, 'Same or next day', 'Westlands, Kilimani, Kileleshwa, South B/C, Eastlands, Kasarani and nearby.', 1),
    ('Greater Nairobi', 'delivery', 400, 5000, '1-2 days', 'Kiambu, Ruiru, Thika Road, Rongai, Kitengela, Syokimau, Athi River.', 2),
    ('Rest of Kenya (courier)', 'delivery', 600, None, '2-4 days', 'Sent by courier to your nearest town office.', 3),
    ('Pick up from our shop', 'pickup', 0, None, 'Ready within 24 hours', PICKUP_DEFAULT_DETAILS, 4),
]


def _migration_1_initial_schema(conn):
    for statement in SCHEMA_V1:
        conn.execute(statement.format(**_TYPES[conn.dialect]))
    if conn.execute('SELECT COUNT(*) FROM delivery_zones').fetchone()[0] == 0:
        conn.executemany('INSERT INTO delivery_zones (name, kind, fee, free_over, eta, details, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?)',
                         DEFAULT_DELIVERY_ZONES)


def _migration_2_two_factor(conn):
    for col, ddl in [('totp_secret', 'TEXT'), ('totp_enabled', 'INTEGER DEFAULT 0'), ('recovery_codes', 'TEXT')]:
        conn.execute(f'ALTER TABLE users ADD COLUMN {col} {ddl}')


def _migration_3_packing_proof_and_delivery_pin(conn):
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS order_proofs (
        id {t['ID']},
        order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,                      -- 'photo' or 'video'
        path TEXT NOT NULL,                      -- file name inside PROOF_FOLDER (not public)
        uploaded_by INTEGER REFERENCES users(id),
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_order_proofs_order ON order_proofs(order_id)')
    for col, ddl in [('delivery_pin', 'TEXT'), ('delivered_with_pin', 'INTEGER DEFAULT 0'),
                     ('proof_response', 'TEXT'), ('proof_response_note', 'TEXT'), ('proof_response_at', t['TS'])]:
        conn.execute(f'ALTER TABLE orders ADD COLUMN {col} {ddl}')


def _migration_4_price_history(conn):
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS price_history (
        id {t['ID']},
        product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        price {t['MONEY']} NOT NULL,
        original_price {t['MONEY']},
        changed_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_price_history_product ON price_history(product_id, changed_at)')
    conn.execute('ALTER TABLE products ADD COLUMN was_price_verified INTEGER DEFAULT 0')
    conn.execute(f"ALTER TABLE products ADD COLUMN discount_started_at {t['TS']}")
    # Today's price is where each product's history starts. Existing "was" prices are not
    # verified (no history yet), so they show once they pass the 14-day rule.
    conn.execute('''INSERT INTO price_history (product_id, price, original_price, changed_at)
                    SELECT id, price, original_price, CURRENT_TIMESTAMP FROM products''')


def _migration_5_landmarks(conn):
    real = 'REAL' if conn.dialect == 'sqlite' else 'DOUBLE PRECISION'
    for col, ddl in [('delivery_landmark', 'TEXT'), ('delivery_lat', real), ('delivery_lng', real)]:
        conn.execute(f'ALTER TABLE orders ADD COLUMN {col} {ddl}')


def _migration_6_gifts(conn):
    ts = _TYPES[conn.dialect]['TS']
    for col, ddl in [('is_gift', 'INTEGER DEFAULT 0'), ('sender_name', 'TEXT'), ('sender_phone', 'TEXT'),
                     ('gift_message', 'TEXT'), ('gift_notified_at', ts)]:
        conn.execute(f'ALTER TABLE orders ADD COLUMN {col} {ddl}')


def _migration_7_group_deals(conn):
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS group_deals (
        id {t['ID']},
        product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        title TEXT,
        tiers TEXT NOT NULL,
        max_per_buyer INTEGER NOT NULL DEFAULT 3,
        ends_at {t['TS']} NOT NULL,
        status TEXT NOT NULL DEFAULT 'active',
        final_price {t['MONEY']},
        final_buyers INTEGER,
        closed_at {t['TS']},
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_group_deals_status ON group_deals(status, ends_at)')
    conn.execute('ALTER TABLE carts ADD COLUMN deal_id INTEGER')
    conn.execute('ALTER TABLE order_items ADD COLUMN deal_id INTEGER')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_order_items_deal ON order_items(deal_id)')
    conn.execute(f"ALTER TABLE orders ADD COLUMN deal_refund_due {t['MONEY']}")


def _migration_8_order_safety(conn):
    conn.execute('ALTER TABLE orders ADD COLUMN stock_released INTEGER DEFAULT 0')   # 1 = items were put back on sale
    conn.execute('ALTER TABLE orders ADD COLUMN pin_attempts INTEGER DEFAULT 0')     # wrong delivery-PIN tries for the current PIN
    conn.execute('ALTER TABLE orders ADD COLUMN delivery_override_reason TEXT')      # staff-only: why it was delivered without the PIN
    conn.execute("UPDATE orders SET stock_released = 1 WHERE status IN ('Cancelled', 'Payment Failed')")


def _migration_9_pickup_text(conn):
    # the default pickup point pointed staff to the wrong admin page
    conn.execute('UPDATE delivery_zones SET details = ? WHERE details = ?', ('Set your shop address and opening hours in Admin -> Shop settings.', 'Set your shop address and opening hours in Admin -> Delivery.'))


def _migration_10_login_security(conn):
    conn.execute('ALTER TABLE users ADD COLUMN session_version INTEGER DEFAULT 0')   # raised to log out other devices
    conn.execute('ALTER TABLE users ADD COLUMN totp_last_step INTEGER')               # each authenticator code works once


def _migration_11_customer_pickup_text(conn):
    # the seeded pickup point showed admin setup instructions to customers at checkout
    for old in OLD_PICKUP_DETAILS:
        conn.execute('UPDATE delivery_zones SET details = ? WHERE details = ?', (PICKUP_DEFAULT_DETAILS, old))


def _migration_12_product_variants(conn):
    """Sizes and colours: product_variants, a variant on cart lines and order items.

    A cart line is now unique per (user, product, variant). The old UNIQUE (user_id, product_id)
    table constraint is replaced by a unique index on (user_id, product_id, COALESCE(variant_id, 0))
    (plain UNIQUE would let two "no variant" lines in, because NULLs never clash). SQLite can't drop
    a table constraint, so there the carts table is rebuilt and its rows copied across.
    """
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS product_variants (
        id {t['ID']},
        product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
        size TEXT,
        colour TEXT,
        sku TEXT,
        stock INTEGER NOT NULL DEFAULT 0,
        sort_order INTEGER DEFAULT 0,
        is_active INTEGER DEFAULT 1,             -- 0 = removed by staff but kept for past orders
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_product_variants_product ON product_variants(product_id, is_active)')
    conn.execute('ALTER TABLE products ADD COLUMN has_variants INTEGER DEFAULT 0')
    conn.execute('ALTER TABLE order_items ADD COLUMN variant_id INTEGER REFERENCES product_variants(id)')
    conn.execute('ALTER TABLE order_items ADD COLUMN variant_label TEXT')   # "M · Black", kept even if the variant goes
    if conn.dialect == 'sqlite':
        conn.execute(f'''CREATE TABLE carts_new (
            id {t['ID']},
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            product_id INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
            quantity INTEGER NOT NULL,
            added_at {t['TS']} DEFAULT CURRENT_TIMESTAMP,
            deal_id INTEGER,
            variant_id INTEGER REFERENCES product_variants(id) ON DELETE CASCADE)''')
        conn.execute('''INSERT INTO carts_new (id, user_id, product_id, quantity, added_at, deal_id)
                        SELECT id, user_id, product_id, quantity, added_at, deal_id FROM carts''')
        conn.execute('DROP TABLE carts')
        conn.execute('ALTER TABLE carts_new RENAME TO carts')
    else:
        conn.execute('ALTER TABLE carts ADD COLUMN variant_id INTEGER REFERENCES product_variants(id) ON DELETE CASCADE')
        for row in conn.execute("""SELECT conname FROM pg_constraint
                                   WHERE conrelid = 'carts'::regclass AND contype = 'u'""").fetchall():
            conn.execute(f'ALTER TABLE carts DROP CONSTRAINT "{row[0]}"')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_carts_line ON carts(user_id, product_id, COALESCE(variant_id, 0))')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_carts_user ON carts(user_id)')


def _migration_13_promo_codes(conn):
    """Promo codes (KARIBU10 etc.) and the discount they gave on each order."""
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS promo_codes (
        id {t['ID']},
        code TEXT NOT NULL UNIQUE,                 -- stored in capitals, e.g. KARIBU10
        kind TEXT NOT NULL,                        -- 'percent', 'amount' or 'free_delivery'
        value {t['MONEY']} NOT NULL DEFAULT 0,     -- 10 (= 10%) or 200 (= KSh 200 off)
        max_discount {t['MONEY']},                 -- cap for percent codes ("10% off, up to KSh 500")
        min_order {t['MONEY']},                    -- the items must add up to at least this
        max_uses INTEGER,                          -- total uses allowed (empty = no limit)
        uses INTEGER NOT NULL DEFAULT 0,           -- orders using it now (cancelled orders give their use back)
        per_customer INTEGER NOT NULL DEFAULT 1,   -- uses per customer
        first_order_only INTEGER NOT NULL DEFAULT 0,
        starts_at {t['TS']},
        ends_at {t['TS']},
        is_active INTEGER NOT NULL DEFAULT 1,
        note TEXT,                                 -- staff-only, e.g. "Instagram December"
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('ALTER TABLE orders ADD COLUMN promo_code_id INTEGER')
    conn.execute('ALTER TABLE orders ADD COLUMN promo_code TEXT')
    conn.execute(f"ALTER TABLE orders ADD COLUMN discount {t['MONEY']} DEFAULT 0")
    conn.execute('CREATE INDEX IF NOT EXISTS idx_orders_promo ON orders(promo_code_id, user_id)')


def _migration_14_cart_reminders(conn):
    """Abandoned-cart reminders: one row per reminder sent, and a per-customer "stop reminders" switch."""
    t = _TYPES[conn.dialect]
    conn.execute('ALTER TABLE users ADD COLUMN reminders_off INTEGER DEFAULT 0')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS cart_reminders (
        id {t['ID']},
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        sent_at {t['TS']} DEFAULT CURRENT_TIMESTAMP,
        channels TEXT,                             -- 'email', 'sms' or 'email,sms'
        items INTEGER,
        cart_value {t['MONEY']},
        order_id INTEGER)                          -- set when they come back and order within 7 days''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_cart_reminders_user ON cart_reminders(user_id, sent_at)')


def _migration_15_invite_friends(conn):
    """Invite a friend: personal invite codes, who invited whom, and a store-credit ledger."""
    t = _TYPES[conn.dialect]
    conn.execute('ALTER TABLE users ADD COLUMN ref_code TEXT')              # e.g. K7QM4X, made the first time it's needed
    conn.execute('ALTER TABLE users ADD COLUMN referred_by INTEGER')         # the friend who invited them
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_users_ref_code ON users(ref_code)')
    conn.execute(f"ALTER TABLE orders ADD COLUMN credit_used {t['MONEY']} DEFAULT 0")
    conn.execute(f'''CREATE TABLE IF NOT EXISTS credits (
        id {t['ID']},
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        amount {t['MONEY']} NOT NULL,              -- + credit added, - credit spent
        kind TEXT NOT NULL,                        -- 'welcome', 'referral', 'used', 'refund'
        order_id INTEGER,
        friend_id INTEGER,                         -- for 'referral': the friend whose order earned it
        note TEXT,
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_credits_user ON credits(user_id)')


def _migration_16_page_views(conn):
    """Visitor numbers: one row per page view, with no personal data (see shop/analytics.py)."""
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS page_views (
        id {t['ID']},
        day TEXT NOT NULL,                         -- Nairobi date, 'YYYY-MM-DD'
        visitor TEXT NOT NULL,                     -- anonymous, changes every day (not reversible to an IP)
        kind TEXT NOT NULL,                        -- 'home', 'category', 'product', 'search', 'cart', 'checkout', 'deals', 'page'
        product_id INTEGER,
        source TEXT,                               -- where they came from (Instagram, Google...), when known
        device TEXT,                               -- 'phone' or 'computer'
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_page_views_day ON page_views(day, kind)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_page_views_product ON page_views(product_id, day)')


def _migration_17_returns(conn):
    """Returns requests: the customer picks items, a reason and photos; staff approve, receive and refund."""
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS return_requests (
        id {t['ID']},
        order_id INTEGER NOT NULL REFERENCES orders(id),
        user_id INTEGER NOT NULL REFERENCES users(id),
        status TEXT NOT NULL DEFAULT 'requested',  -- requested, approved, rejected, received, refunded, replaced
        reason TEXT NOT NULL,                      -- faulty, damaged, wrong_item, wrong_size, not_as_described, changed_mind
        details TEXT,
        wants TEXT NOT NULL DEFAULT 'refund',      -- refund, replace
        staff_note TEXT,                           -- shown to the customer (pickup/drop-off details, or why it was rejected)
        refund_amount {t['MONEY']},
        refund_ref TEXT,                           -- e.g. the M-Pesa code of the refund
        restocked INTEGER NOT NULL DEFAULT 0,
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP,
        updated_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS return_items (
        id {t['ID']},
        return_id INTEGER NOT NULL REFERENCES return_requests(id) ON DELETE CASCADE,
        order_item_id INTEGER NOT NULL REFERENCES order_items(id),
        quantity INTEGER NOT NULL)''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS return_photos (
        id {t['ID']},
        return_id INTEGER NOT NULL REFERENCES return_requests(id) ON DELETE CASCADE,
        path TEXT NOT NULL)''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS return_events (
        id {t['ID']},
        return_id INTEGER NOT NULL REFERENCES return_requests(id) ON DELETE CASCADE,
        status TEXT NOT NULL,
        note TEXT,
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_returns_order ON return_requests(order_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_returns_status ON return_requests(status)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_return_items_return ON return_items(return_id)')


def _migration_18_saved_addresses(conn):
    """Saved delivery addresses (Home, Office, Mum's place) for faster checkout."""
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS saved_addresses (
        id {t['ID']},
        user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
        label TEXT NOT NULL,                       -- e.g. Home, Office, Mama Wanjiku (one of each per customer)
        contact_name TEXT NOT NULL,                -- who the rider asks for
        contact_phone TEXT NOT NULL,               -- who the rider calls
        delivery_zone_id INTEGER,                  -- delivery_zones.id (may be switched off later)
        address TEXT NOT NULL,
        landmark TEXT,
        lat {t['MONEY']},
        lng {t['MONEY']},
        is_gift INTEGER NOT NULL DEFAULT 0,        -- for someone else (a gift address): checkout switches on gift mode
        is_default INTEGER NOT NULL DEFAULT 0,
        last_used_at {t['TS']},
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_saved_addresses_user ON saved_addresses(user_id)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_saved_addresses_label ON saved_addresses(user_id, label)')


def _migration_19_wallet(conn):
    """Wallet: customers' own money held by the shop (top-ups, refunds), spent at checkout or paid back."""
    t = _TYPES[conn.dialect]
    conn.execute(f"ALTER TABLE orders ADD COLUMN wallet_used {t['MONEY']} DEFAULT 0")
    conn.execute(f'''CREATE TABLE IF NOT EXISTS wallet_entries (
        id {t['ID']},
        user_id INTEGER NOT NULL REFERENCES users(id),   -- no cascade: money history is kept
        amount {t['MONEY']} NOT NULL,              -- + money in, - money out
        kind TEXT NOT NULL,                        -- 'topup', 'used', 'refund', 'return', 'deal', 'payout', 'fix'
        order_id INTEGER,
        reference TEXT,                            -- M-Pesa code (or CASH-...) for top-ups and pay-backs
        staff_id INTEGER,                          -- who recorded it (top-ups, pay-backs, fixes)
        note TEXT,
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_wallet_user ON wallet_entries(user_id)')
    # One M-Pesa payment can only be added to a wallet once
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_wallet_topup_ref ON wallet_entries(reference) WHERE kind = 'topup'")


def _migration_20_checkout_token(conn):
    """One order per checkout page: a repeat tap on "Place order" finds the order already made."""
    conn.execute('ALTER TABLE orders ADD COLUMN checkout_token TEXT')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_checkout_token ON orders(checkout_token)')


def _migration_21_payment_status(conn):
    """Payment kept apart from delivery: whether the shop has the money, and any refund owed."""
    t = _TYPES[conn.dialect]
    conn.execute("ALTER TABLE orders ADD COLUMN payment_status TEXT DEFAULT 'unpaid'")   # see shop/statuses.py
    conn.execute(f"ALTER TABLE orders ADD COLUMN amount_paid {t['MONEY']} DEFAULT 0")  # M-Pesa/cash received (wallet: wallet_used)
    conn.execute(f"ALTER TABLE orders ADD COLUMN paid_at {t['TS']}")
    conn.execute(f"ALTER TABLE orders ADD COLUMN refund_due {t['MONEY']} DEFAULT 0")   # still to send back
    conn.execute(f"ALTER TABLE orders ADD COLUMN refunded_amount {t['MONEY']} DEFAULT 0")
    conn.execute('ALTER TABLE orders ADD COLUMN refund_reference TEXT')                # M-Pesa codes of refunds sent
    paid_time = """COALESCE((SELECT MIN(h.created_at) FROM order_status_history h
                             WHERE h.order_id = orders.id AND h.status IN ('Paid', 'Delivered')), order_date)"""
    # Paid online and not cancelled; or cash on delivery that was delivered
    conn.execute(f"""UPDATE orders SET payment_status = 'paid', amount_paid = total_amount, paid_at = {paid_time}
                     WHERE (status IN ('Paid', 'Shipped', 'Delivered') AND payment_method IN ('Lipa na M-Pesa', 'Wallet'))
                        OR (status = 'Delivered' AND payment_method = 'Cash on Delivery')""")
    # Refunded before this change: the amount and reference weren't kept, so count it as fully refunded
    conn.execute(f"""UPDATE orders SET payment_status = 'refunded', amount_paid = total_amount,
                            refunded_amount = total_amount, paid_at = {paid_time} WHERE status = 'Refunded'""")
    # Paid by M-Pesa, then cancelled: nothing recorded a refund, so show it as owed until staff record one
    conn.execute(f"""UPDATE orders SET payment_status = 'refund_due', amount_paid = total_amount, refund_due = total_amount,
                            paid_at = {paid_time}
                     WHERE status = 'Cancelled' AND payment_method = 'Lipa na M-Pesa' AND total_amount > 0
                       AND EXISTS (SELECT 1 FROM order_status_history h WHERE h.order_id = orders.id AND h.status = 'Paid')""")
    conn.execute('CREATE INDEX IF NOT EXISTS idx_orders_payment_status ON orders(payment_status)')


def _migration_22_payments(conn):
    """One row per M-Pesa prompt and its result, so payments can be matched against the Safaricom statement."""
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS payments (
        id {t['ID']},
        order_id INTEGER NOT NULL REFERENCES orders(id),   -- no cascade: payment history is kept
        method TEXT NOT NULL DEFAULT 'mpesa',
        checkout_request_id TEXT,                  -- Daraja CheckoutRequestID of the prompt
        mpesa_receipt TEXT,                        -- receipt code from the customer's M-Pesa message
        phone_hash TEXT,                           -- keyed hash of the paying number (no phone numbers stored here)
        amount_requested {t['MONEY']},
        amount_paid {t['MONEY']},
        status TEXT NOT NULL DEFAULT 'requested',  -- see shop/payment_records.py
        result_code INTEGER,
        result_desc TEXT,
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP,
        updated_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_payments_checkout ON payments(checkout_request_id)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_payments_receipt ON payments(mpesa_receipt)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_payments_order ON payments(order_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_payments_status ON payments(status, created_at)')
    # Prompts sent before this change: one row each, so their callbacks are recorded too
    conn.execute("""INSERT INTO payments (order_id, checkout_request_id, amount_requested, amount_paid, status, created_at, updated_at)
                    SELECT id, transaction_id, total_amount,
                           CASE WHEN payment_status IN ('paid', 'refund_due', 'refunded', 'partly_refunded') THEN total_amount END,
                           CASE WHEN status = 'Pending Payment' THEN 'requested'
                                WHEN payment_status IN ('paid', 'refund_due', 'refunded', 'partly_refunded') THEN 'paid'
                                WHEN status = 'Payment Failed' THEN 'failed'
                                ELSE 'cancelled' END,
                           order_date, order_date
                    FROM orders WHERE payment_method = 'Lipa na M-Pesa' AND transaction_id IS NOT NULL""")


def _migration_23_outbox_and_jobs(conn):
    """Messages are saved before they are sent (and retried); M-Pesa prompts remember when we last asked Safaricom."""
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS outbox (
        id {t['ID']},
        channel TEXT NOT NULL,                     -- email, sms, whatsapp
        recipient TEXT NOT NULL,
        subject TEXT,
        body TEXT NOT NULL,
        html TEXT,
        status TEXT NOT NULL DEFAULT 'pending',    -- pending, sending, sent, failed
        attempts INTEGER NOT NULL DEFAULT 0,
        last_error TEXT,
        send_after {t['TS']},
        claimed_at {t['TS']},
        sent_at {t['TS']},
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_outbox_due ON outbox(status, send_after)')
    conn.execute(f'ALTER TABLE payments ADD COLUMN checked_at {t["TS"]}')     # last STK Push Query


def _migration_24_refunds(conn):
    """Each refund staff send back (amount, how, when), so "money received" can take it off on the right day."""
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS refunds (
        id {t['ID']},
        order_id INTEGER NOT NULL REFERENCES orders(id),   -- no cascade: money history is kept
        amount {t['MONEY']} NOT NULL,
        method TEXT NOT NULL,                      -- mpesa, cash, wallet
        reference TEXT,
        staff_id INTEGER,
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_refunds_created ON refunds(created_at)')
    # Refunds recorded before this table existed: one row each, dated when the order was paid (best known)
    conn.execute("""INSERT INTO refunds (order_id, amount, method, reference, created_at)
                    SELECT id, refunded_amount, 'mpesa', refund_reference, COALESCE(paid_at, order_date)
                    FROM orders WHERE refunded_amount > 0""")


def _migration_25_product_status_and_categories(conn):
    """Products can be drafts or archived (not just "stock 0"); categories get their own table and menu order;
    the never-used sale date columns go."""
    t = _TYPES[conn.dialect]
    conn.execute("ALTER TABLE products ADD COLUMN status TEXT NOT NULL DEFAULT 'active'")   # active, draft, archived
    conn.execute('CREATE INDEX IF NOT EXISTS idx_products_status ON products(status)')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS categories (
        id {t['ID']},
        name TEXT NOT NULL UNIQUE,
        slug TEXT NOT NULL UNIQUE,
        sort_order INTEGER NOT NULL DEFAULT 0,
        is_active INTEGER NOT NULL DEFAULT 1,       -- shown in the shop menu
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    # The standard list first (in this order), then every other category products already use
    names = ['Electronics', 'Home & Kitchen', 'Fashion & Wear', 'Beauty & Personal Care',
             'Health & Wellness', 'Sports & Outdoors', 'Office & School']
    for r in conn.execute("SELECT DISTINCT category FROM products WHERE category IS NOT NULL AND category != '' "
                          "ORDER BY category").fetchall():
        if r[0].strip() and r[0] not in names:
            names.append(r[0])
    slugs = set()
    for i, name in enumerate(names):
        base = re.sub(r'[^a-z0-9]+', '-', name.lower()).strip('-') or 'category'
        slug, n = base, 2
        while slug in slugs:
            slug, n = f'{base}-{n}', n + 1
        slugs.add(slug)
        conn.execute('INSERT INTO categories (name, slug, sort_order) VALUES (?, ?, ?)', (name, slug, (i + 1) * 10))
    for col in ('sale_start_date', 'sale_end_date', 'is_on_sale'):
        if conn.dialect == 'sqlite':
            if col in _sqlite_columns(conn, 'products'):
                conn.execute(f'ALTER TABLE products DROP COLUMN {col}')
        else:
            conn.execute(f'ALTER TABLE products DROP COLUMN IF EXISTS {col}')


def _migration_26_staff_roles(conn):
    """Staff roles: owner, manager, packer. Everyone who is staff today becomes an owner (nothing changes for them)."""
    conn.execute('ALTER TABLE users ADD COLUMN role TEXT')     # NULL for customers
    conn.execute("UPDATE users SET role = 'owner' WHERE is_admin = 1")


MONEY_COLUMNS = {
    'cart_reminders': ('cart_value',),
    'credits': ('amount',),
    'delivery_zones': ('fee', 'free_over'),
    'group_deals': ('final_price',),
    'order_items': ('price',),
    'orders': ('amount_paid', 'credit_used', 'deal_refund_due', 'delivery_fee', 'discount', 'refund_due',
               'refunded_amount', 'subtotal', 'total_amount', 'wallet_used'),
    'payments': ('amount_paid', 'amount_requested'),
    'price_history': ('original_price', 'price'),
    'products': ('original_price', 'price'),
    'promo_codes': ('max_discount', 'min_order', 'value'),
    'promotions': ('original_price', 'promo_price'),
    'refunds': ('amount',),
    'return_requests': ('refund_amount',),
    'wallet_entries': ('amount',),
}


def _migration_27_exact_money(conn):
    """PostgreSQL: money columns become NUMERIC(12,2) (exact cents) instead of floating point, so ledger sums
    can't drift. SQLite (local development only) keeps REAL."""
    if conn.dialect != 'postgres':
        return
    for table, columns in MONEY_COLUMNS.items():
        for col in columns:
            conn.execute(f'ALTER TABLE {table} ALTER COLUMN {col} TYPE NUMERIC(12,2) USING round({col}::numeric, 2)')


def _migration_28_search(conn):
    """Ranked product search on PostgreSQL (full-text index, near matches) and a count of searches that found nothing."""
    conn.execute('''CREATE TABLE IF NOT EXISTS search_misses (
        term TEXT NOT NULL,
        day TEXT NOT NULL,                         -- Nairobi date, like page_views.day
        searches INTEGER NOT NULL DEFAULT 1,
        PRIMARY KEY (term, day))''')
    if conn.dialect != 'postgres':
        return
    conn.execute("""ALTER TABLE products ADD COLUMN search_doc tsvector GENERATED ALWAYS AS (
        setweight(to_tsvector('simple', coalesce(name, '')), 'A') ||
        setweight(to_tsvector('simple', coalesce(category, '')), 'B') ||
        setweight(to_tsvector('simple', coalesce(description, '')), 'C')) STORED""")
    conn.execute('CREATE INDEX IF NOT EXISTS idx_products_search ON products USING GIN (search_doc)')
    # Near matches need the pg_trgm extension; a database user that may not add it still gets full-text search
    conn.execute('SAVEPOINT trgm')
    try:
        conn.execute('CREATE EXTENSION IF NOT EXISTS pg_trgm')
        conn.execute('CREATE INDEX IF NOT EXISTS idx_products_name_trgm ON products USING GIN (lower(name) gin_trgm_ops)')
        conn.execute('RELEASE SAVEPOINT trgm')
    except DatabaseError:
        conn.execute('ROLLBACK TO SAVEPOINT trgm')


def _migration_29_banner_schedule(conn):
    """Home-page banners can start and end by themselves (a Black Friday banner set up in advance)."""
    t = _TYPES[conn.dialect]
    conn.execute(f'ALTER TABLE promotions ADD COLUMN starts_at {t["TS"]}')   # UTC; empty = shown now
    conn.execute(f'ALTER TABLE promotions ADD COLUMN ends_at {t["TS"]}')     # UTC; empty = no end


def _migration_30_order_refs(conn):
    """Customer-facing order references (ESA-7KQ4M2) instead of the running order number."""
    conn.execute('ALTER TABLE orders ADD COLUMN ref TEXT')
    for row in conn.execute('SELECT id FROM orders WHERE ref IS NULL').fetchall():
        conn.execute('UPDATE orders SET ref = ? WHERE id = ?', (_new_order_ref(conn), row[0]))
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_orders_ref ON orders(ref)')


def _migration_31_verified_phones(conn):
    """Phone numbers confirmed by an SMS code (invite credit needs one; one account per number)."""
    t = _TYPES[conn.dialect]
    conn.execute('ALTER TABLE users ADD COLUMN phone_verified TEXT')        # +2547XXXXXXXX
    conn.execute(f"ALTER TABLE users ADD COLUMN phone_verified_at {t['TS']}")
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_users_phone_verified ON users(phone_verified) WHERE phone_verified IS NOT NULL')


def _migration_33_guest_checkout(conn):
    """Guest checkout: each guest order's customer is a users row marked is_guest (it can never log in)."""
    conn.execute('ALTER TABLE users ADD COLUMN is_guest INTEGER DEFAULT 0')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_orders_contact_phone ON orders(contact_phone)')    # guest limits, Find my order
    conn.execute('CREATE INDEX IF NOT EXISTS idx_orders_sender_phone ON orders(sender_phone)')


# (index name, table, columns): lookups that run on busy pages, and columns that point at a row
# that can be deleted (without an index, PostgreSQL reads the whole table on every such delete).
_LOOKUP_INDEXES = [
    ('idx_product_images_product', 'product_images', 'product_id, sort_order'),   # every product page
    ('idx_reviews_product', 'reviews', 'product_id'),                             # every product page
    ('idx_group_deals_product', 'group_deals', 'product_id'),                     # Pamoja deal on a product page
    ('idx_order_items_product', 'order_items', 'product_id'),                     # also bought, best sellers, reports
    ('idx_order_status_history_order', 'order_status_history', 'order_id'),       # order pages
    ('idx_orders_date', 'orders', 'order_date'),                                  # admin orders list, sales reports
    ('idx_activity_logs_time', 'activity_logs', 'timestamp'),                     # activity log page, clean-up job
    ('idx_activity_logs_user', 'activity_logs', 'user_id'),
    ('idx_returns_user', 'return_requests', 'user_id'),
    ('idx_return_photos_return', 'return_photos', 'return_id'),
    ('idx_return_events_return', 'return_events', 'return_id'),
    ('idx_return_items_order_item', 'return_items', 'order_item_id'),
    ('idx_wishlists_product', 'wishlists', 'product_id'),
    ('idx_carts_product', 'carts', 'product_id'),
]


def _migration_32_lookup_indexes(conn):
    """Indexes for product pages, order pages, reports and deletes as the shop grows."""
    for name, table, columns in _LOOKUP_INDEXES:
        conn.execute(f'CREATE INDEX IF NOT EXISTS {name} ON {table}({columns})')


def _migration_34_prompt_sent_at(conn):
    """When the last M-Pesa prompt for an order went out, so two quick "Pay again" taps send only one."""
    t = _TYPES[conn.dialect]
    conn.execute(f"ALTER TABLE orders ADD COLUMN prompt_sent_at {t['TS']}")
    conn.execute("""UPDATE orders SET prompt_sent_at = (SELECT MAX(p.created_at) FROM payments p WHERE p.order_id = orders.id)
                    WHERE status = 'Pending Payment'""")


def _migration_35_services(conn):
    """Services (TV mounting, setup, repairs): the catalogue, technicians, bookings with their history,
    repair quotes, job photos and M-Pesa prompts; delivery zones say which areas technicians cover.
    Numbered 35 so it doesn't clash with 34 (pay-again prompt time, PR #59)."""
    t = _TYPES[conn.dialect]
    conn.execute('ALTER TABLE delivery_zones ADD COLUMN services_cover INTEGER NOT NULL DEFAULT 1')   # technicians go there
    conn.execute(f"ALTER TABLE delivery_zones ADD COLUMN travel_fee {t['CENTS']} NOT NULL DEFAULT 0")
    conn.execute(f'''CREATE TABLE IF NOT EXISTS services (
        id {t['ID']},
        name TEXT NOT NULL,
        slug TEXT NOT NULL UNIQUE,
        kind TEXT NOT NULL DEFAULT 'fixed',        -- fixed (mounting, setup) or repair (call-out fee, then a quote)
        description TEXT,
        price {t['CENTS']} NOT NULL DEFAULT 0,      -- fixed price (or the lowest size price); repairs: 0
        options TEXT,                              -- JSON list of size options, each with a label and a price; empty = one price
        upfront {t['CENTS']} NOT NULL DEFAULT 0,    -- deposit (fixed) or call-out fee (repair), taken by M-Pesa or wallet
        addon_product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,   -- e.g. a wall bracket
        match_words TEXT,                          -- "TV, television": delivered items with these words get the buttons
        duration_minutes INTEGER NOT NULL DEFAULT 60,
        jobs_per_slot INTEGER NOT NULL DEFAULT 3,
        is_active INTEGER NOT NULL DEFAULT 1,
        sort_order INTEGER NOT NULL DEFAULT 0,
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS technicians (
        id {t['ID']},
        name TEXT NOT NULL,
        phone TEXT NOT NULL,
        service_ids TEXT,                          -- "1,2": what they can do
        zone_ids TEXT,                             -- "3,4": where they go; empty = all areas
        is_active INTEGER NOT NULL DEFAULT 1,
        off_day TEXT,                              -- Nairobi date they are off ("Off today")
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS service_bookings (
        id {t['ID']},
        user_id INTEGER NOT NULL REFERENCES users(id),     -- a guest booking has its own guest row, as guest checkout
        service_id INTEGER NOT NULL REFERENCES services(id),
        order_id INTEGER REFERENCES orders(id) ON DELETE SET NULL,   -- booked from a delivered order
        option_label TEXT,
        option_price {t['CENTS']} NOT NULL DEFAULT 0,
        addon_label TEXT,
        addon_price {t['CENTS']} NOT NULL DEFAULT 0,
        travel_fee {t['CENTS']} NOT NULL DEFAULT 0,
        item TEXT,                                 -- repairs: "Samsung 55\" TV"
        problem TEXT,
        customer_note TEXT,
        contact_name TEXT NOT NULL,
        contact_phone TEXT NOT NULL,
        zone_id INTEGER,
        zone_name TEXT,
        address TEXT,
        landmark TEXT,
        lat {t['MONEY']},
        lng {t['MONEY']},
        day TEXT NOT NULL,                         -- Nairobi date 'YYYY-MM-DD'
        slot TEXT NOT NULL,                        -- '12-16' (hours)
        status TEXT NOT NULL DEFAULT 'requested',  -- see shop/services.py
        hold_until {t['TS']},                      -- held slot while the M-Pesa prompt is answered
        upfront_due {t['CENTS']} NOT NULL DEFAULT 0,
        pay_all INTEGER NOT NULL DEFAULT 0,        -- the customer chose to pay the whole price up front
        upfront_method TEXT,                       -- mpesa, wallet, none (M-Pesa off), staff
        amount_paid {t['CENTS']} NOT NULL DEFAULT 0,       -- M-Pesa and cash received, and wallet money used
        wallet_used {t['CENTS']} NOT NULL DEFAULT 0,
        cash_to_confirm {t['CENTS']} NOT NULL DEFAULT 0,   -- the technician says they took cash: staff confirm
        refund_due {t['CENTS']} NOT NULL DEFAULT 0,
        refunded_amount {t['CENTS']} NOT NULL DEFAULT 0,
        payment_status TEXT NOT NULL DEFAULT 'unpaid',
        transaction_id TEXT,                       -- latest M-Pesa CheckoutRequestID
        technician_id INTEGER REFERENCES technicians(id) ON DELETE SET NULL,
        link_version INTEGER NOT NULL DEFAULT 0,   -- raised on every (re)assignment: old job links stop working
        job_pin TEXT,
        pin_attempts INTEGER NOT NULL DEFAULT 0,
        done_with_pin INTEGER NOT NULL DEFAULT 0,
        quote_status TEXT,                         -- draft, check, sent, accepted, declined
        quote_found TEXT,
        quote_where TEXT,                          -- here, part, workshop
        quote_warranty_work TEXT,
        quote_warranty_part TEXT,
        quote_total {t['CENTS']},
        quote_sent_at {t['TS']},
        part_expected TEXT,                        -- Nairobi date
        workshop_step TEXT,                        -- collected, repairing, ready
        return_visit INTEGER NOT NULL DEFAULT 0,   -- the current day/slot is a return visit
        moves INTEGER NOT NULL DEFAULT 0,          -- moves after the free time (only one allowed)
        cancel_reason TEXT,
        staff_call TEXT,                           -- the technician asked the shop to call the customer (no PIN)
        checkout_token TEXT UNIQUE,                -- one booking per booking page (double tap)
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP,
        confirmed_at {t['TS']},
        done_at {t['TS']})''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_day ON service_bookings(day, slot, service_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_status ON service_bookings(status)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_user ON service_bookings(user_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_technician ON service_bookings(technician_id, day)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_order ON service_bookings(order_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_service ON service_bookings(service_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_services_addon ON services(addon_product_id)')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS booking_events (
        id {t['ID']},
        booking_id INTEGER NOT NULL REFERENCES service_bookings(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,                        -- booked, paid, confirmed, on_way, arrived, quote, note, moved, ...
        note TEXT,
        who TEXT,                                  -- customer, technician name, staff name
        staff_only INTEGER NOT NULL DEFAULT 0,     -- staff notes: not shown to the customer
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_booking_events_booking ON booking_events(booking_id)')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS booking_quote_lines (
        id {t['ID']},
        booking_id INTEGER NOT NULL REFERENCES service_bookings(id) ON DELETE CASCADE,
        label TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'labour',       -- labour or part (each has its own warranty)
        amount {t['CENTS']} NOT NULL DEFAULT 0,
        sort_order INTEGER NOT NULL DEFAULT 0)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_booking_quote_lines_booking ON booking_quote_lines(booking_id)')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS booking_photos (
        id {t['ID']},
        booking_id INTEGER NOT NULL REFERENCES service_bookings(id) ON DELETE CASCADE,
        who TEXT NOT NULL,                         -- customer or technician
        path TEXT NOT NULL,                        -- file name in the private proof folder
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_booking_photos_booking ON booking_photos(booking_id)')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS booking_payments (
        id {t['ID']},
        booking_id INTEGER NOT NULL REFERENCES service_bookings(id),   -- no cascade: payment history is kept
        purpose TEXT NOT NULL,                     -- upfront (deposit or call-out) or balance (after the job)
        checkout_request_id TEXT,
        mpesa_receipt TEXT,
        phone_hash TEXT,
        amount_requested {t['CENTS']},
        amount_paid {t['CENTS']},
        status TEXT NOT NULL DEFAULT 'requested',  -- requested, paid, failed, late, cancelled, duplicate
        result_code INTEGER,
        result_desc TEXT,
        checked_at {t['TS']},
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP,
        updated_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_booking_payments_checkout ON booking_payments(checkout_request_id)')
    conn.execute('CREATE UNIQUE INDEX IF NOT EXISTS ux_booking_payments_receipt ON booking_payments(mpesa_receipt)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_booking_payments_booking ON booking_payments(booking_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_booking_payments_status ON booking_payments(status, created_at)')
    # The four services from the design, hidden until staff set real prices and switch them on
    import json
    starters = [
        ('TV wall mounting', 'tv-wall-mounting', 'fixed', 'We fix your TV to the wall, hide the cables and check the picture.',
         json.dumps([{'label': 'Up to 43"', 'price': 0}, {'label': '50" to 65"', 'price': 0}, {'label': '75" and up', 'price': 0}]),
         'TV, television', 90, 4),
        ('TV setup and tuning', 'tv-setup', 'fixed', 'Channels, Wi-Fi, apps and your decoder, set up and working.', None,
         'TV, television, decoder', 60, 4),
        ('TV repair', 'tv-repair', 'repair', 'No picture, no sound, lines on the screen. We check it at home and send you a price before any work.',
         None, 'TV, television', 120, 2),
        ('Appliance repair', 'appliance-repair', 'repair', 'Fridges, cookers, microwaves and washing machines.', None,
         'fridge, cooker, microwave, washing machine, oven, freezer', 120, 2),
    ]
    for i, (name, slug, kind, desc, options, words, minutes, per_slot) in enumerate(starters):
        conn.execute('''INSERT INTO services (name, slug, kind, description, options, match_words, duration_minutes,
                                             jobs_per_slot, is_active, sort_order) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?)''',
                     (name, slug, kind, desc, options, words, minutes, per_slot, (i + 1) * 10))


def _migration_36_order_services(conn):
    """Services bought with an order ("Mount it for me"): what they added to the order's total. The bookings
    themselves are service_bookings rows with the order's id, waiting for the delivery."""
    t = _TYPES[conn.dialect]
    conn.execute(f"ALTER TABLE orders ADD COLUMN service_fee {t['CENTS']} NOT NULL DEFAULT 0")
    conn.execute(f'''CREATE TABLE IF NOT EXISTS order_services (
        id {t['ID']},
        order_id INTEGER NOT NULL REFERENCES orders(id) ON DELETE CASCADE,
        service_id INTEGER NOT NULL REFERENCES services(id),
        product_id INTEGER REFERENCES products(id) ON DELETE SET NULL,
        item TEXT,                                 -- the product it is for: "Vitron 55\" Smart TV"
        option_label TEXT,
        price {t['CENTS']} NOT NULL,
        travel_fee {t['CENTS']} NOT NULL DEFAULT 0,
        booking_id INTEGER REFERENCES service_bookings(id) ON DELETE SET NULL,   -- made when the order is delivered
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_order_services_order ON order_services(order_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_order_services_service ON order_services(service_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_order_services_product ON order_services(product_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_order_services_booking ON order_services(booking_id)')


def _migration_37_guarantee_ratings(conn):
    """After the job: the customer's 1 to 5 star rating, and problems reported under the guarantee (a free
    revisit is a new booking pointing back with revisit_of)."""
    t = _TYPES[conn.dialect]
    for column, kind in (('rating', 'INTEGER'), ('rating_note', 'TEXT'), ('rated_at', t['TS']), ('problem_status', 'TEXT'),
                         ('problem_note', 'TEXT'), ('problem_at', t['TS']), ('revisit_of', 'INTEGER REFERENCES service_bookings(id)')):
        conn.execute(f'ALTER TABLE service_bookings ADD COLUMN {column} {kind}')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_bookings_revisit_of ON service_bookings(revisit_of)')


def _migration_38_riders_and_cash(conn):
    """Riders (they never had a record of their own), the order each one carries, and the cash riders and technicians
    hold until they hand it in. See shop/team.py."""
    t = _TYPES[conn.dialect]
    conn.execute(f'''CREATE TABLE IF NOT EXISTS riders (
        id {t['ID']},
        name TEXT NOT NULL,
        phone TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1,
        link_version INTEGER NOT NULL DEFAULT 0,   -- raised by "New link": the old My jobs link stops working
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('ALTER TABLE orders ADD COLUMN rider_id INTEGER REFERENCES riders(id)')
    conn.execute(f"ALTER TABLE orders ADD COLUMN rider_cash {t['CENTS']} NOT NULL DEFAULT 0")   # still with the rider
    conn.execute(f"ALTER TABLE orders ADD COLUMN rider_collect {t['CENTS']} NOT NULL DEFAULT 0")   # what there was to collect at the door
    conn.execute('ALTER TABLE orders ADD COLUMN rider_paid_by TEXT')      # cash; shop (the rider says the shop was paid directly); checked (it was)
    conn.execute('ALTER TABLE technicians ADD COLUMN link_version INTEGER NOT NULL DEFAULT 0')
    conn.execute(f'''CREATE TABLE IF NOT EXISTS cash_handins (
        id {t['ID']},
        rider_id INTEGER REFERENCES riders(id),              -- one of the two; no cascade: money history is kept
        technician_id INTEGER REFERENCES technicians(id),
        kind TEXT NOT NULL,                                  -- handin, or correction (it was never with them)
        amount {t['CENTS']} NOT NULL,
        left_after {t['CENTS']} NOT NULL,
        note TEXT,
        staff_id INTEGER,
        created_at {t['TS']} DEFAULT CURRENT_TIMESTAMP)''')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_orders_rider ON orders(rider_id, status)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_handins_rider ON cash_handins(rider_id)')
    conn.execute('CREATE INDEX IF NOT EXISTS idx_handins_technician ON cash_handins(technician_id)')


ORDER_REF_LETTERS = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'    # no 0/O or 1/I, easy to read out on the phone


def _new_order_ref(conn):
    import secrets
    while True:
        ref = 'ESA-' + ''.join(secrets.choice(ORDER_REF_LETTERS) for _ in range(6))
        if not conn.execute('SELECT 1 FROM orders WHERE ref = ?', (ref,)).fetchone():
            return ref


# Add new schema changes at the end as (version, description, function). Never edit old ones.
MIGRATIONS = [
    (1, 'initial schema', _migration_1_initial_schema),
    (2, 'two-step login (authenticator app)', _migration_2_two_factor),
    (3, 'packing proof and delivery PIN', _migration_3_packing_proof_and_delivery_pin),
    (4, 'price history (honest prices)', _migration_4_price_history),
    (5, 'delivery landmark and map pin', _migration_5_landmarks),
    (6, 'gift orders (Tuma kwa Mama)', _migration_6_gifts),
    (7, 'Pamoja group deals', _migration_7_group_deals),
    (8, 'order safety: stock flag, PIN attempts, staff-only override reason', _migration_8_order_safety),
    (9, 'fix default pickup point text', _migration_9_pickup_text),
    (10, 'log out other devices on password/2FA change; single-use 2FA codes', _migration_10_login_security),
    (11, 'customer-friendly default pickup text', _migration_11_customer_pickup_text),
    (12, 'product sizes and colours (variants)', _migration_12_product_variants),
    (13, 'promo codes', _migration_13_promo_codes),
    (14, 'abandoned cart reminders', _migration_14_cart_reminders),
    (15, 'invite a friend: invite codes and store credit', _migration_15_invite_friends),
    (16, 'visitor numbers (anonymous page views)', _migration_16_page_views),
    (17, 'returns requests', _migration_17_returns),
    (18, 'saved delivery addresses', _migration_18_saved_addresses),
    (19, 'wallet (customer balance)', _migration_19_wallet),
    (20, 'checkout token (no duplicate orders on a double tap)', _migration_20_checkout_token),
    (21, 'payment status apart from order status, refund due', _migration_21_payment_status),
    (22, 'M-Pesa payments record', _migration_22_payments),
    (23, 'message outbox; M-Pesa follow-up checks', _migration_23_outbox_and_jobs),
    (24, 'refunds record', _migration_24_refunds),
    (25, 'product status (draft, archived), categories table', _migration_25_product_status_and_categories),
    (26, 'staff roles (owner, manager, packer)', _migration_26_staff_roles),
    (27, 'exact money amounts on PostgreSQL (NUMERIC)', _migration_27_exact_money),
    (28, 'ranked product search; searches that found nothing', _migration_28_search),
    (29, 'banner start and end times', _migration_29_banner_schedule),
    (30, 'customer-facing order references', _migration_30_order_refs),
    (31, 'verified phone numbers', _migration_31_verified_phones),
    (32, 'indexes for product pages, order pages and reports', _migration_32_lookup_indexes),
    (33, 'guest checkout (order with a name and phone, no account)', _migration_33_guest_checkout),
    (34, 'time of the last M-Pesa prompt (one prompt for two quick Pay again taps)', _migration_34_prompt_sent_at),
    (35, 'services: technicians, bookings, repair quotes', _migration_35_services),
    (36, 'services bought with an order (Mount it for me)', _migration_36_order_services),
    (37, 'service ratings and guarantee problem reports', _migration_37_guarantee_ratings),
    (38, 'riders, and cash that riders and technicians hold', _migration_38_riders_and_cash),
]


def _sqlite_columns(conn, table):
    return [r[1] for r in conn.execute(f'PRAGMA table_info({table})').fetchall()]


def _upgrade_old_sqlite(conn):
    """Bring a SQLite database made by older versions of the shop (before migrations) up to schema 1."""
    users = _sqlite_columns(conn, 'users')
    for col, ddl in [('verification_code', 'TEXT'), ('verification_code_expires', 'TEXT'),
                     ('verification_attempts', 'INTEGER DEFAULT 0'), ('phone', 'TEXT')]:
        if col not in users:
            conn.execute(f'ALTER TABLE users ADD COLUMN {col} {ddl}')
    orders = _sqlite_columns(conn, 'orders')
    for col, ddl in [('contact_name', 'TEXT'), ('contact_phone', 'TEXT'), ('delivery_method', 'TEXT'),
                     ('delivery_zone', 'TEXT'), ('delivery_fee', 'REAL DEFAULT 0'), ('subtotal', 'REAL')]:
        if col not in orders:
            conn.execute(f'ALTER TABLE orders ADD COLUMN {col} {ddl}')


def schema_version(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS schema_version (version INTEGER NOT NULL)')
    row = conn.execute('SELECT MAX(version) FROM schema_version').fetchone()
    return row[0] or 0


def upgrade(conn):
    """Run every migration this database has not had yet."""
    version = schema_version(conn)
    if version == 0 and conn.dialect == 'sqlite' and 'users' in {
            r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}:
        _upgrade_old_sqlite(conn)
    # Every migration not applied yet, so one merged out of order (34 after 35) still runs
    applied = {r[0] for r in conn.execute('SELECT version FROM schema_version').fetchall()}
    for number, description, migrate in MIGRATIONS:
        if number not in applied:
            migrate(conn)
            conn.execute('INSERT INTO schema_version (version) VALUES (?)', (number,))
            current_app.logger.info(f'Database migrated to version {number}: {description}')


def init_db():
    """Create or upgrade the database to the latest schema. Safe to run on every start."""
    with get_db_connection() as conn:
        if conn.dialect == 'sqlite':
            conn.execute('PRAGMA journal_mode=WAL')
        else:
            conn.execute('SELECT pg_advisory_xact_lock(7262021)')   # only one process migrates at a time
        upgrade(conn)
