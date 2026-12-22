#!/bin/sh
# GitHub's Docker check: starts the real containers and moves a small made-up shop in with deploy/move_in.sh.
# Never run this on a server with a real shop: it makes its own .env and deletes the containers' data at the end.
set -eu
cd "$(dirname "$0")/.."
[ ! -e .env ] || { echo ".env exists: this check is only for an empty checkout."; exit 1; }
printf 'DOMAIN=shop.example.com\nFLASK_SECRET_KEY=%s\nPOSTGRES_PASSWORD=%s\n' \
  "$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')" "$(head -c 16 /dev/urandom | od -An -tx1 | tr -d ' \n')" > .env
trap 'docker compose logs --tail 40 web; docker compose down -v; rm -rf .env old-shop' EXIT
docker compose up -d --build --wait db web

mkdir -p old-shop/static/uploads old-shop/private_uploads/proofs
docker compose exec -T -e DATABASE_URL= -e DATABASE_PATH=/tmp/old.db web sh -c 'flask --app app init-db >&2 && python - >&2 && cat /tmp/old.db' > old-shop/sales.db <<'PY'
import sqlite3
c = sqlite3.connect('/tmp/old.db')
c.execute("INSERT INTO users (id, username, email, password_hash) VALUES (5, 'mary', 'mary@example.com', 'x')")
c.execute("INSERT INTO products (id, name, price, stock) VALUES (9, 'Kettle', 1500, 2)")
c.execute("INSERT INTO orders (id, user_id, total_amount) VALUES (3, 5, 1500)")
c.execute("INSERT INTO payments (order_id, amount_paid, status, mpesa_receipt) VALUES (3, 1500, 'paid', 'SLKTEST001')")
c.commit()
c.close()
PY
echo photo > old-shop/static/uploads/kettle.jpg
echo proof > old-shop/private_uploads/proofs/box.jpg
tar czf old-shop/shop-files.tar.gz -C old-shop static/uploads private_uploads

sh deploy/move_in.sh old-shop/sales.db old-shop/shop-files.tar.gz
got=$(docker compose exec -T db psql -U shop -d shop -Atc "SELECT u.username, p.mpesa_receipt FROM payments p JOIN orders o ON o.id = p.order_id JOIN users u ON u.id = o.user_id")
[ "$got" = "mary|SLKTEST001" ] || { echo "The payment did not arrive: '$got'"; exit 1; }
docker compose exec -T web cat static/uploads/kettle.jpg private_uploads/proofs/box.jpg
docker compose exec -T web sh -c 'test ! -e /tmp/move.db'
if sh deploy/move_in.sh old-shop/sales.db; then echo "It should refuse a shop that has customers."; exit 1; fi
echo "Move check passed."
