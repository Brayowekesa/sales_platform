"""M8: random runs of ordering, paying, cancelling, reopening, deal closing, returns, refunds and
wallet moves. After every step the shop's money and stock rules must still hold:

* no wallet or invite-credit balance below zero
* no stock below zero (products and sizes/colours)
* for each order, money sent back by staff (refunds + return refunds) is at most what was paid
* for each order, what went back into the wallet (net) is at most what was paid by M-Pesa/cash

The steps are picked by a seeded random generator, so a failure names the seed and step to replay."""
import json
import random

import pytest
from werkzeug.security import generate_password_hash

import shop.views.orders as orders_view
from conftest import connect, fake_png
from shop import statuses
from shop.payments import mpesa_callback_signature

CUSTOMERS = ('amos', 'beth', 'jane')
PASSWORDS = {'amos': 'pass1234', 'beth': 'pass1234', 'jane': 'janepass'}
PRODUCTS = (1, 2, 5, 6, 7)          # 2 and 6 have very little stock


@pytest.fixture(autouse=True)
def private_folder(app, tmp_path):
    folder = tmp_path / 'proofs'
    folder.mkdir()
    app.config['PROOF_FOLDER'] = str(folder)


def check_invariants(conn, where):
    bad = conn.execute('SELECT user_id, SUM(amount) FROM wallet_entries GROUP BY user_id HAVING SUM(amount) < -0.001').fetchall()
    assert not bad, f'{where}: wallet below zero {bad}'
    bad = conn.execute('SELECT user_id, SUM(amount) FROM credits GROUP BY user_id HAVING SUM(amount) < -0.001').fetchall()
    assert not bad, f'{where}: invite credit below zero {bad}'
    assert not conn.execute('SELECT id, stock FROM products WHERE stock < 0').fetchall(), f'{where}: product stock below zero'
    assert not conn.execute('SELECT id, stock FROM product_variants WHERE stock < 0').fetchall(), f'{where}: variant stock below zero'
    rows = conn.execute('''
        SELECT o.id, COALESCE(o.amount_paid, 0) AS cash, COALESCE(o.wallet_used, 0) AS wallet,
               (SELECT COALESCE(SUM(f.amount), 0) FROM refunds f WHERE f.order_id = o.id AND f.method <> 'wallet') AS sent,
               (SELECT COALESCE(SUM(r.refund_amount), 0) FROM return_requests r
                 WHERE r.order_id = o.id AND r.status = 'refunded') AS returned,
               (SELECT COALESCE(SUM(w.amount), 0) FROM wallet_entries w WHERE w.order_id = o.id) AS wallet_net
        FROM orders o''').fetchall()
    for oid, cash, wallet, sent, returned, wallet_net in rows:
        assert float(sent) + float(returned) <= float(cash) + float(wallet) + 0.01, \
            f'{where}: order {oid} paid back {sent}+{returned}, but only {cash}+{wallet} was paid'
        assert float(wallet_net) <= float(cash) + 0.01, \
            f'{where}: order {oid} put {wallet_net} into the wallet, but only {cash} was paid in cash'


class Shop:
    def __init__(self, app, db, login, rng, deal_id):
        self.app, self.db, self.rng, self.deal_id = app, db, rng, deal_id
        self.clients = {u: login(u, PASSWORDS[u]) for u in CUSTOMERS}
        self.admin = login('admin', 'adminpass')
        self.refs = 0
        self.zone = str(db().execute("SELECT id FROM delivery_zones WHERE kind='pickup'").fetchone()[0])

    def q(self, sql, args=()):
        c = connect(self.app)          # short-lived: a long run would otherwise use up database connections
        try:
            return c.execute(sql, args).fetchall()
        finally:
            c.close()

    def ref(self):
        self.refs += 1
        return f'SLK{self.refs:07d}'

    def some_order(self, where='1=1'):
        rows = self.q(f'SELECT id, user_id FROM orders WHERE {where} ORDER BY id')
        return self.rng.choice(rows) if rows else None

    def owner(self, user_id):
        name = self.q('SELECT username FROM users WHERE id = ?', (user_id,))[0][0]
        return self.clients[name]

    # ---- steps ----
    def top_up(self):
        user = self.rng.choice(CUSTOMERS)
        uid = self.q('SELECT id FROM users WHERE username = ?', (user,))[0][0]
        self.admin.post(f'/admin/wallets/{uid}', data={'action': 'topup', 'amount': str(self.rng.choice((300, 1500, 5000))),
                                                       'reference': self.ref()})

    def order(self):
        c = self.clients[self.rng.choice(CUSTOMERS)]
        if self.rng.random() < 0.25:
            c.post(f'/deals/{self.deal_id}/join', data={'quantity': 1})
        else:
            c.post(f'/cart/add/{self.rng.choice(PRODUCTS)}', data={'quantity': self.rng.randint(1, 3)})
        data = {'contact_name': 'Buyer', 'contact_phone': '0712345678', 'delivery_zone': self.zone,
                'payment_method': self.rng.choice(('Cash on Delivery', 'Lipa na M-Pesa'))}
        if self.rng.random() < 0.6:
            data['use_wallet'] = '1'
        c.post('/checkout', data=data)

    def pay(self):
        row = self.some_order("transaction_id IS NOT NULL AND payment_status <> 'paid' AND status <> 'Cancelled'")
        if not row:
            return
        oid = row[0]
        cr, total = self.q('SELECT transaction_id, total_amount FROM orders WHERE id = ?', (oid,))[0]
        with self.app.app_context():
            sig = mpesa_callback_signature(str(oid))
        self.app.test_client().post(f'/mpesa_callback?order_id={oid}&sig={sig}', json={'Body': {'stkCallback': {
            'ResultCode': 0, 'CheckoutRequestID': cr, 'ResultDesc': 'ok', 'CallbackMetadata': {
                'Item': [{'Name': 'Amount', 'Value': total}, {'Name': 'MpesaReceiptNumber', 'Value': self.ref()}]}}}})

    def customer_cancel(self):
        row = self.some_order()
        if row:
            self.owner(row[1]).post(f'/orders/{row[0]}/cancel', data={'reason': 'changed_mind'})

    def staff_status(self):
        """Move an order along (mostly forwards; sometimes cancel, reopen or refund it)."""
        row = self.some_order()
        if not row:
            return
        nxt = statuses.allowed_next(self.q('SELECT status FROM orders WHERE id = ?', (row[0],))[0][0])
        if nxt:
            forwards = [s for s in nxt if s in ('Processing', 'Shipped', 'Delivered')]
            pick = self.rng.choice(forwards) if forwards and self.rng.random() < 0.7 else self.rng.choice(nxt)
            self.admin.post(f'/admin/orders/update_status/{row[0]}', data={'status': pick, 'override_reason': 'test run'})

    def staff_refund(self):
        row = self.some_order()
        if row:
            self.admin.post(f'/admin/orders/{row[0]}/refund', data={
                'amount': str(self.rng.choice((100, 1000, 99999))), 'method': self.rng.choice(('mpesa', 'cash', 'wallet')),
                'reference': self.ref()})

    def ask_return(self):
        row = self.some_order("status = 'Delivered'")
        if not row:
            return
        oid, uid = row
        item = self.q('SELECT id, quantity FROM order_items WHERE order_id = ?', (oid,))[0]
        self.owner(uid).post(f'/orders/{oid}/return', content_type='multipart/form-data', data={
            f'qty_{item[0]}': str(self.rng.randint(1, item[1])), 'reason': 'faulty', 'wants': 'refund',
            'details': 'Broken', 'photos': [(fake_png(), 'p.png')]})

    def handle_return(self):
        rows = self.q("SELECT id FROM return_requests WHERE status NOT IN ('refunded', 'rejected') ORDER BY id")
        if not rows:
            return
        rid = self.rng.choice(rows)[0]
        step = self.rng.choice(('approved', 'received', 'refunded'))
        data = {'status': step, 'restock': '1'}
        if step == 'refunded':
            data.update(refund_amount=str(self.rng.choice((500, 5000, 999999))), refund_ref=self.ref(),
                        refund_to=self.rng.choice(('mpesa', 'wallet')))
        self.admin.post(f'/admin/returns/{rid}', data=data)

    def end_deal(self):
        self.admin.post(f'/admin/deals/{self.deal_id}/end')

    STEPS = [(top_up, 2), (order, 5), (pay, 3), (customer_cancel, 2), (staff_status, 4), (staff_refund, 2),
             (ask_return, 2), (handle_return, 3), (end_deal, 0.2)]

    def run(self, steps, seed):
        funcs, weights = zip(*self.STEPS)
        for n in range(steps):
            step = self.rng.choices(funcs, weights)[0]
            step(self)
            c = connect(self.app)
            try:
                check_invariants(c, f'seed {seed}, step {n + 1} ({step.__name__})')
            finally:
                c.close()


@pytest.mark.parametrize('seed', [1, 2, 3, 4])
def test_money_and_stock_rules_hold_through_random_runs(app, db, login, monkeypatch, seed):
    monkeypatch.setattr(orders_view, 'lipa_na_mpesa_stk_push',
                        lambda amount, phone, oid: {'ResponseCode': '0', 'CheckoutRequestID': f'ws_{oid}_{amount}'})
    c = db()
    c.execute("INSERT INTO group_deals (product_id, title, tiers, max_per_buyer, ends_at) VALUES (5, 'Kettle deal', ?, 2, '2099-01-01 00:00:00')",
              (json.dumps([[1, 2000], [2, 1800], [3, 1600]]),))
    for name in ('amos', 'beth'):
        c.execute("INSERT INTO users(username,email,password_hash,confirmed) VALUES(?,?,?,1)",
                  (name, f'{name}@example.com', generate_password_hash('pass1234')))
    c.commit()
    deal_id = c.execute('SELECT MAX(id) FROM group_deals').fetchone()[0]
    shop = Shop(app, db, login, random.Random(seed), deal_id)
    shop.run(120, seed)
    # the run actually did things
    assert shop.q('SELECT COUNT(*) FROM orders')[0][0] >= 5
