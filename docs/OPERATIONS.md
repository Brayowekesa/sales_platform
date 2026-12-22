# Operations guide

For whoever runs the server. It covers settings, the first deployment with Docker, updates,
backups, moving from SQLite to PostgreSQL, monitoring, security and troubleshooting.

For day-to-day shop work (orders, products, riders) see the [admin guide](ADMIN_GUIDE.md).

Contents:

1. [Settings (environment variables)](#1-settings-environment-variables)
2. [First deployment with Docker](#2-first-deployment-with-docker)
3. [Updating](#3-updating)
4. [Backups and restore](#4-backups-and-restore)
5. [Moving from SQLite to PostgreSQL](#5-moving-from-sqlite-to-postgresql)
6. [Monitoring and health check](#6-monitoring-and-health-check)
7. [Security checklist](#7-security-checklist)
8. [Troubleshooting](#8-troubleshooting)
9. [Useful commands](#9-useful-commands)
10. [Getting found on Google](#10-getting-found-on-google)

---

## 1. Settings (environment variables)

Settings are read from environment variables. The shop also reads a `.env` file in the project
folder (copy `.env.example` to `.env`). With Docker, `docker-compose.yml` passes `.env` to the shop.
An empty value counts as "not set", so the default is used.

Shop contact details (phone, WhatsApp, address, opening hours, social links) are **not** here:
set them in **Admin → Shop settings**.

### Server (Docker only)

| Name | Required? | What it does | Example |
|---|---|---|---|
| `DOMAIN` | Yes (Docker) | Your domain. Caddy gets the HTTPS certificate for it, and `www.DOMAIN` redirects to it. | `shop.example.co.ke` |
| `POSTGRES_PASSWORD` | Yes (Docker) | Password of the PostgreSQL database. Letters and numbers only (it goes into a URL). | output of `python3 -c "import secrets; print(secrets.token_hex(24))"` |
| `WEB_WORKERS` | No | Number of Gunicorn worker processes. Default: 2 × CPUs + 1, at most 5. | `3` |
| `WEB_THREADS` | No | Threads per worker. Default 4. Keep it at most about half of `DB_POOL_SIZE` (see below). | `4` |

**Threads and database connections.** Each Gunicorn worker has its own pool of at most
`DB_POOL_SIZE` PostgreSQL connections, shared by its `WEB_THREADS` threads. One request can hold
**two** connections at once (e.g. while it writes the activity log), so keep `WEB_THREADS` at most
about half of `DB_POOL_SIZE` (the defaults, 4 threads and a pool of 10, are fine); otherwise busy
threads wait for a free connection. In total the shop may open `WEB_WORKERS × DB_POOL_SIZE`
connections: keep that below PostgreSQL's `max_connections` (100 by default, often less on managed
databases).

### Basics

| Name | Required? | What it does | Example |
|---|---|---|---|
| `FLASK_SECRET_KEY` | **Yes** on the live site | Signs logins, password-reset links, rider and gift links and the M-Pesa callback. Without it a random key is used on every start: everyone is logged out on restart, and Gunicorn workers will not share logins. | output of `python3 -c "import secrets; print(secrets.token_hex(32))"` |
| `FLASK_DEBUG` | No | `1` only on your own computer. Never on the live site. | `0` |
| `FLASK_HOST` | No | Address used by `python app.py` only. Default `127.0.0.1`. | `127.0.0.1` |
| `PORT` | No | Port used by `python app.py` only. Default 5000. | `5000` |
| `SESSION_COOKIE_SECURE` | Live: `1` | `1` = cookies only over HTTPS, and the HSTS header is sent. Docker sets `1`. | `1` |
| `TRUSTED_PROXY_COUNT` | Live: `1` | How many proxies sit in front of the shop (Caddy/nginx = 1). Needed for real visitor IPs (login limits, M-Pesa IP check) and correct `https://` links. Docker sets `1`. Leave `0` with no proxy. | `1` |
| `PUBLIC_URL` | Live: yes | The shop's address, used for every full link: emails, SMS, WhatsApp previews, Google (canonical links, sitemap, structured data). Docker sets it to `https://DOMAIN`. Without it links use whatever host the visitor typed. | `https://shop.example.co.ke` |
| `CURRENCY_CODE` | No | Currency code for Google and link previews. Default `KES`. | `KES` |
| `SITE_NAME` | No | Shop name in pages, emails, SMS and the app name. Default `ESA E-Shop`. | `ESA E-Shop` |
| `CURRENCY_SYMBOL` | No | Default `KSh`. | `KSh` |
| `SHOP_TIMEZONE` | No | Times are stored in UTC and shown in this zone. Default `Africa/Nairobi`. | `Africa/Nairobi` |
| `REQUIRE_ADMIN_2FA` | Live: `1` | `1` = admins must turn on two-step login before the admin panel opens. Docker sets `1`. | `1` |
| `ALLOWED_REGISTER_EMAILS` | No | Comma-separated list. If set, only these emails can register. Empty = anyone can register. | `you@example.com` |
| `RIDER_LINK_DAYS` | No | How many days a rider link works. Default 7. | `7` |
| `LOW_STOCK_THRESHOLD` | No | Products with this many or fewer left count as "low stock" on the admin dashboard and Low Stock Report. Default 5. | `5` |
| `SENTRY_DSN` | No | Send crash reports to [sentry.io](https://sentry.io). Customer data is not sent. | `https://...@...ingest.sentry.io/...` |

### Database

| Name | Required? | What it does | Example |
|---|---|---|---|
| `DATABASE_URL` | Live: yes (Docker sets it) | PostgreSQL address. Empty = use the SQLite file. **Leave empty in `.env` with Docker** - compose sets it. | `postgresql://shop:PASSWORD@db:5432/shop` |
| `DATABASE_PATH` | No | SQLite file, used when `DATABASE_URL` is empty. Default `sales.db` in the project folder. | `/srv/shop/sales.db` |
| `DB_POOL_SIZE` | No | Most PostgreSQL connections per worker. Default 10. At least about 2 × `WEB_THREADS`. | `10` |
| `AUTO_MIGRATE` | No | `1` (default) = upgrade the database every time the app starts. Docker sets `0` because `docker/entrypoint.sh` runs `init-db` once before Gunicorn starts. | `0` |
| `PROOF_FOLDER` | No | Where packing-proof photos/videos are kept (private, not served as public files). Default `private_uploads/proofs`. | `/app/private_uploads/proofs` |

### Email

Used for verification codes, password resets, order updates and wishlist alerts. Any SMTP provider works.

| Name | Required? | What it does | Example |
|---|---|---|---|
| `MAIL_SERVER` | Yes for email | SMTP server. Default `smtp.gmail.com`. | `smtp.gmail.com`, `smtp-relay.brevo.com`, `smtp.zoho.com` |
| `MAIL_PORT` | No | Default 587. | `587` |
| `MAIL_USE_TLS` | No | `1` (default) for port 587. | `1` |
| `MAIL_USE_SSL` | No | `1` for port 465 (then set `MAIL_USE_TLS=0`). Default `0`. | `0` |
| `MAIL_USERNAME` | Yes for email | SMTP login. | `orders@example.com` |
| `MAIL_APP_PASSWORD` | Yes for email | SMTP password. For Gmail, an **app password** (needs 2-step verification on the Google account), not your normal password. | (secret) |
| `MAIL_DEFAULT_SENDER` | No | "From" address. Default: `MAIL_USERNAME`. | `ESA E-Shop <orders@example.com>` |

Order and alert emails are only sent when `MAIL_USERNAME`, `MAIL_APP_PASSWORD` and a sender are all set.

### SMS (Africa's Talking, optional)

SMS is **on** when both `AT_USERNAME` and `AT_API_KEY` are set, and off otherwise. Customers then get
order updates by SMS, gift receivers get their texts, and wishlist alerts go by SMS too.

| Name | Required? | What it does | Example |
|---|---|---|---|
| `AT_USERNAME` | For SMS | Your Africa's Talking app username. `sandbox` uses their test system (`api.sandbox.africastalking.com`); messages then only appear in the sandbox simulator, not on real phones. | `sandbox` |
| `AT_API_KEY` | For SMS | API key from the Africa's Talking dashboard (sandbox and live have different keys). | (secret) |
| `AT_SENDER_ID` | No | An approved sender name. Empty = Africa's Talking's default sender. | `ESASHOP` |

Phone numbers like `0712 345 678` are changed to `+254712345678` before sending.

### Order alerts for staff (optional)

Staff phones, an alert email, which events send an alert and quiet hours are set in
**Admin → Shop settings → Order alerts to your phone**, with a **Send a test alert** button.

- **Admin pages:** any open admin page shows new orders with a badge, the count in the tab title
  and a pop-up. Click the bell at the top to also play a sound and show a notification when the tab
  is in the background. This needs no setup.
- **SMS:** uses the Africa's Talking settings above.
- **Email:** uses the email settings above.
- **WhatsApp:** uses the WhatsApp Business Cloud API from Meta.

| Name | Required? | What it does | Example |
|---|---|---|---|
| `WHATSAPP_TOKEN` | For WhatsApp | A permanent access token (Meta Business → System users → generate token with `whatsapp_business_messaging`). | (secret) |
| `WHATSAPP_PHONE_ID` | For WhatsApp | The *Phone number ID* (not the phone number) from WhatsApp → API setup. | `1234567890` |
| `WHATSAPP_TEMPLATE` | No | Name of your approved message template. Default `order_alert`. | `order_alert` |
| `WHATSAPP_TEMPLATE_LANG` | No | The template's language code. Default `en`. | `en` |

WhatsApp only lets a business start a chat with an **approved template**. In WhatsApp Manager,
create a *Utility* template named `order_alert` whose body is just `{{1}}`. If Meta asks for more
words, use `Shop alert: {{1}}`. The shop puts the whole alert text into `{{1}}`. Approval usually
takes minutes. Each staff phone must be a real WhatsApp number. Meta charges per business-started
chat; utility messages are cheap. SMS alone is enough if you'd rather skip WhatsApp.

### M-Pesa (Daraja)

**No till yet? That's fine.** "Lipa na M-Pesa" only appears at checkout once all the Daraja details
below are filled in (not the example values) and `MPESA_CALLBACK_URL` is a public `https://` address.
Until then the shop runs on Cash on Delivery and pickup, and Admin -> Shop settings says
"Online M-Pesa payment: off". Set `MPESA_ENABLED=0` to keep it hidden even with the details filled in.

| Name | Required? | What it does | Example |
|---|---|---|---|
| `MPESA_ENV` | No | `sandbox` (default: Safaricom's test system, no real money) or `production` (real payments via `api.safaricom.co.ke`). Any other value makes M-Pesa checkout fail with an error in the logs. | `production` |
| `MPESA_CONSUMER_KEY` | For M-Pesa | From your Daraja app. Sandbox and live apps have different keys. | (secret) |
| `MPESA_CONSUMER_SECRET` | For M-Pesa | From your Daraja app. | (secret) |
| `MPESA_BUSINESS_SHORT_CODE` | For M-Pesa | Paybill: your paybill number. Till: your **store number** (head office), not the till. Default `174379` (Safaricom's test paybill). | `174379` |
| `MPESA_TILL_NUMBER` | Till only | Your Buy Goods till number. When set, payments are sent as `CustomerBuyGoodsOnline` to this till. Leave empty for a paybill. | `5123456` |
| `MPESA_PASSKEY` | For M-Pesa | The Lipa na M-Pesa Online passkey. Safaricom emails the live one after Go Live. | (secret) |
| `MPESA_CALLBACK_URL` | For M-Pesa | Public HTTPS address Safaricom calls with the result. The shop adds `?order_id=...&sig=...` itself. | `https://shop.example.co.ke/mpesa_callback` |
| `MPESA_CALLBACK_ALLOWED_IPS` | No | Comma-separated IPs or ranges. If set, callbacks from any other IP are refused (403). Use the list in Safaricom's Daraja documentation. | `203.0.113.10,203.0.113.0/24` (placeholder - use Safaricom's list) |

**Switching to real payments.** After Daraja "Go Live", set `MPESA_ENV=production` and replace the
key, secret, short code and passkey with the live ones (all four change together - sandbox keys do
not work on the live system, and live keys do not work on the sandbox). For a till, also set
`MPESA_TILL_NUMBER`. Restart the shop, then pay for one small order yourself to check it.

---

## 2. First deployment with Docker

You need:

- A Linux server (Ubuntu 22.04 or 24.04, 1-2 GB RAM) with SSH access as a sudo user.
- A domain name. In its DNS settings, add an **A record** for `@` (and `www`) pointing to the
  server's IP. DNS changes can take up to an hour.

### Steps

1. **Install Docker** (once), then log out and back in:

   ```bash
   curl -fsSL https://get.docker.com | sudo sh
   sudo usermod -aG docker $USER
   ```

2. **Get the code:**

   ```bash
   sudo mkdir -p /opt/shop && sudo chown $USER /opt/shop
   git clone https://github.com/Brayowekesa/sales_platform.git /opt/shop
   cd /opt/shop
   ```

3. **Fill in the settings:**

   ```bash
   cp .env.example .env
   nano .env
   ```

   At least: `DOMAIN`, `POSTGRES_PASSWORD`, `FLASK_SECRET_KEY`, the `MAIL_*` settings and the
   `MPESA_*` settings (`MPESA_CALLBACK_URL=https://YOUR_DOMAIN/mpesa_callback`). Leave
   `DATABASE_URL` empty. Protect the file: `chmod 600 .env`.

4. **Open only the ports you need:**

   ```bash
   sudo ufw allow OpenSSH && sudo ufw allow 80,443/tcp && sudo ufw enable
   ```

5. **Start:**

   ```bash
   docker compose up -d --build
   docker compose ps            # db, web and caddy "Up"; web becomes "healthy"
   docker compose logs -f web   # Ctrl+C to stop watching
   ```

   On start the `web` container runs `flask --app app init-db` (creates the tables and the default
   delivery options), then starts Gunicorn.

6. **Open** `https://YOUR_DOMAIN`. The first visit can take a few seconds while Caddy gets the certificate.

7. **Create your admin account:**

   ```bash
   docker compose exec web flask --app app create-admin
   ```

8. **Log in and turn on two-step login.** On Docker it is required before the admin panel opens.
   Have an authenticator app ready on your phone (Google Authenticator, Microsoft Authenticator or
   Authy), and save the recovery codes it shows you.

9. **Fill in Admin → Shop settings and Admin → Delivery.**

10. **Set up nightly backups** ([section 4](#4-backups-and-restore)).

11. In the Daraja portal, make sure the callback URL is `https://YOUR_DOMAIN/mpesa_callback`.

### Managed platforms (Render, Railway, Fly.io)

The `Dockerfile` works there too. Create a PostgreSQL database and set `DATABASE_URL`; set the other
variables plus `TRUSTED_PROXY_COUNT=1`, `SESSION_COOKIE_SECURE=1`, `REQUIRE_ADMIN_2FA=1` and
`AUTO_MIGRATE=0` (the entrypoint still migrates on start). Attach persistent disks at
`/app/static/uploads` **and** `/app/private_uploads`, or photos and packing proofs are lost on every
deploy (`private_uploads` holds the packing-proof photos/videos, which are deliberately kept out of
`static/` so they are never public: it needs its own persistent disk just like the photos; if your
plan allows only one disk, use the Docker setup on a VPS instead). The platform
provides HTTPS, so Caddy is not needed. Backups: `deploy/backup.sh` is for the Docker setup; on a
managed platform use its database backups and copy both upload disks yourself.

---

## 3. Updating

```bash
cd /opt/shop
sh deploy/backup.sh          # always back up first
git pull
docker compose up -d --build
docker compose logs --tail 50 web
```

### Database changes (migrations)

Database changes are numbered migrations in `shop/db.py`. `flask --app app init-db` applies any that
have not run yet and prints the version, e.g. `Database ready (postgres, schema version 6).` It is
safe to run again.

- **Docker:** `docker/entrypoint.sh` runs `init-db` once before Gunicorn starts, and compose sets
  `AUTO_MIGRATE=0` so the workers do not each try again.
- **Without Docker:** with `AUTO_MIGRATE=1` (the default) the app migrates when it starts. Or run
  `flask --app app init-db` yourself after updating.
- On PostgreSQL a lock makes sure only one process migrates at a time.

Migrations only add tables and columns. Still, back up first: there is no "undo" for a migration
except restoring a backup.

---

## 4. Backups and restore

### What a backup contains

`sh deploy/backup.sh` (run from the project folder, with the containers running) writes two files to
`backups/`:

| File | Contents |
|---|---|
| `db_YYYY-MM-DD_HHMM.dump` | The whole PostgreSQL database (`pg_dump`, custom format): customers, orders, products, settings, logs. |
| `uploads_YYYY-MM-DD_HHMM.tar.gz` | `static/uploads` (product and promotion photos, plus resized copies) **and** `private_uploads` (packing-proof photos/videos). |

Each run also checks the files can be read back (`pg_restore --list`, `gzip -t`). Backups older
than 14 days (`BACKUP_KEEP_DAYS`) are deleted. Backups contain customer data: keep them private.

### Nightly backups

Add to `crontab -e`:

```
15 2 * * * cd /opt/shop && sh deploy/backup.sh >> backups/backup.log 2>&1
```

**How you find out:**

- **Admin dashboard:** shows a banner when the last backup failed, when there has been no good backup
  for 36 hours, or when backups are only kept on the server. When all is well it shows one line:
  "Last backup ... · copied off the server".
- **Text/WhatsApp/email:** a failed backup is sent to the staff phones and email in
  **Admin > Shop settings > Order alerts** (quiet hours apply to texts; the email always goes).
- **When the backup does not run at all** (cron stopped, server off), the shop can't tell you. Use a
  free "dead man's switch": make a check at [healthchecks.io](https://healthchecks.io) (period 1 day,
  grace 2 hours, add your email/SMS/WhatsApp/Telegram there) and put its ping URL in `.env`:
  `BACKUP_PING_URL=https://hc-ping.com/...`. The script pings it after every good backup and
  reports failures to it, so healthchecks.io warns you if a night is missed.

### Background jobs (deals, M-Pesa follow-up, reminders, messages)

The `jobs` service in `docker-compose.yml` runs `flask --app app run-jobs`, which every minute:

- ends Pamoja deals whose time is up;
- asks Safaricom about M-Pesa prompts that got no callback after 2 minutes (STK Push Query), and after
  30 minutes with no answer marks the payment failed and puts the stock back on sale. A payment that still
  arrives later is recorded as late, with a refund owed (Admin > Payments);
- sends cart reminders (customers get one, after the hours set in **Admin > Shop settings > Cart reminders**,
  default 6, `0` turns them off);
- sends saved emails, SMS and WhatsApp messages that couldn't go out straight away, retrying after 1, 5
  and 30 minutes. Sent messages are kept 30 days in the `outbox` table, failed ones until you clear them.

`docker compose up -d` starts it with the rest; check it with `docker compose logs jobs`. Only one runner
works at a time (a PostgreSQL lock), so a second copy during a deploy just waits.

**Without Docker**, run `flask --app app run-jobs` under systemd or supervisor, or from cron every minute:

```
* * * * * cd /opt/shop && flask --app app run-jobs --once >> backups/jobs.log 2>&1
```

Until a jobs runner is in place, keep `RUN_JOBS_IN_WEB=1` (the default): busy pages then also end deals
and send reminders, as before. The Docker setup sets it to `0`. The single commands `close-deals` and
`send-cart-reminders` still work.

Set `PUBLIC_URL` (e.g. `https://esa-shop.co.ke`) so the links in reminders point at your shop.

`backup.sh` sets `umask 077`, so the `backups/` folder (mode 700) and every file in it can only be
read by the user who runs the script.

### Copy off the server (encrypted)

If the server is lost, backups on it are lost too, so `backup.sh` can **encrypt** each backup and copy
it to cloud storage every night. The files hold customer names, phone numbers and addresses, so they
are encrypted **before** they leave the server: cloud accounts get hacked or shared by mistake.

One-time setup:

1. **Make a key pair on your own computer** (not the server) with [age](https://age-encryption.org):
   ```bash
   age-keygen -o shop-backup.key            # prints "Public key: age1..."
   ```
   Keep `shop-backup.key` safe **offline** (password manager, USB stick). Without it the backups
   can't be opened. Never put it on the server or in the same cloud account as the backups.
2. **On the server**, install the tools: `sudo apt install age rclone`.
3. **Set up cloud storage** with `rclone config` (as the user that runs cron). Backblaze B2 (10 GB
   free), Google Drive, Dropbox or any S3-compatible storage all work. Call the remote e.g. `offsite`
   and test it with `rclone lsd offsite:`. For S3/B2, give the key permission to write and delete
   in that one bucket only.
4. **Add to `.env`:**
   ```
   BACKUP_AGE_RECIPIENT=age1...            # the PUBLIC key from step 1
   BACKUP_RCLONE_REMOTE=offsite:shop-backups
   BACKUP_REMOTE_KEEP_DAYS=60              # optional, how long copies are kept off the server
   ```
5. Run `sh deploy/backup.sh` once and check the last line of the output says "encrypted copy sent".
   The dashboard then shows "copied off the server".

Each night the script encrypts the new files (`.age`), uploads them (plus any from earlier nights
that did not get there), checks the upload, and deletes copies older than 60 days from the cloud.
If any step fails, you are told (see above). If only one of the two settings is filled in, the backup
is reported as failed, so a half-finished setup doesn't go unnoticed.

**To restore from the cloud:** download the files with `rclone copy offsite:shop-backups/db_2026-01-31_0215.dump.age .`
(or from the storage website), then decrypt them on a machine that has the key:
`age -d -i shop-backup.key -o db_2026-01-31_0215.dump db_2026-01-31_0215.dump.age`, copy the
result into `backups/` on the server and use `restore.sh` below.

### Restore

This **replaces** the live database (and the photos and proofs, if you give the second file). It asks
you to type `YES`:

```bash
sh deploy/restore.sh backups/db_2026-01-31_0215.dump backups/uploads_2026-01-31_0215.tar.gz
```

The script stops `web`, restores the database with `pg_restore --clean`, empties and restores
`static/uploads` and `private_uploads`, then starts `web` again. The `db` container must be running.

Test a restore on a spare server now and then, so you know the backups work.

### Without Docker (SQLite)

Stop the shop and copy `sales.db` (plus `sales.db-wal` and `sales.db-shm` if they exist),
`static/uploads/` and `private_uploads/`.

---

## 5. Moving from SQLite to PostgreSQL

This moves the whole shop from your computer to the server: products, customers, orders, payments, refunds, wallets,
services, bookings, riders, settings, everything. **The server's shop must be new**: do it instead of `create-admin`.
Your admin account moves too.

**On your computer**

1. Stop the shop (Ctrl+C) and don't use it again after this, or new orders there will be missing on the server.
   If a file called `sales.db-wal` is still next to `sales.db`, start the shop, open one page and stop it again.
2. In the shop's folder, pack the photos (Windows 10 and 11 have `tar`):
   ```bash
   tar czf shop-files.tar.gz static/uploads private_uploads
   ```
3. Copy both files to the server. They hold customer details, so send them only this way:
   ```bash
   scp sales.db shop-files.tar.gz shop@YOUR_SERVER_IP:/opt/shop/
   ```

**On the server** (the shop is running, no admin created yet)

```bash
cd /opt/shop && sh deploy/move_in.sh sales.db shop-files.tar.gz
```

It prints how many rows each table had, then says **Moved**. Log in with your usual admin account, check a few products
and orders, then delete `sales.db` and `shop-files.tar.gz` from the server.

**Good to know**

- `sales.db` itself is never changed. If anything goes wrong, nothing is moved and you can run it again.
- It **refuses to run** if the server's shop already has users, products or orders.
- If some rows point at something deleted long ago, it stops and lists them. To move everything else, add
  `--leave-out-broken` at the end of the command.
- Messages still waiting to be sent stay behind, so no customer gets one twice.
- The server has its own `FLASK_SECRET_KEY`, so everyone logs in again, and tracking, rider and job links you sent
  before stop working. Send new ones.
- Without Docker: set `DATABASE_URL`, run `flask --app app copy-to-postgres sales.db`, then copy the two folders.

A new feature's table is moved by itself. A table that should stay behind is named in `STAYS` in `shop/move.py`.

---

## 6. Monitoring and health check

- **Health check:** `GET /healthz` returns `{"status": "ok"}` (HTTP 200) when the shop and its
  database respond, and `{"status": "error"}` (HTTP 503) when the database does not. Docker uses it
  every 30 seconds (`docker compose ps` shows "healthy").
- **Uptime alerts from outside (do this before launch).** Only a checker on another computer can
  tell you the whole server is off. Free with [UptimeRobot](https://uptimerobot.com):
  1. Sign up, then **Add New Monitor** > type **HTTP(s)**.
  2. URL `https://YOUR_DOMAIN/healthz`, interval 5 minutes.
  3. Under alert contacts, add your email and the UptimeRobot phone app (push notifications);
     SMS and voice calls need a paid plan.
  4. Optional: also add a **Keyword** monitor on `https://YOUR_DOMAIN/` for the word `ESA`, to catch
     a page that loads but is broken.
  It also warns you when the HTTPS certificate is about to expire.
- **Server checks every 5 minutes** with `deploy/watchdog.sh`. Add to `crontab -e`:
  ```
  */5 * * * * cd /opt/shop && sh deploy/watchdog.sh >> backups/watchdog.log 2>&1
  ```
  It checks that the `db`, `web` and `caddy` containers are running and healthy, that the shop
  answers on `https://DOMAIN/healthz`, that at least 10% of the disk is free
  (`WATCHDOG_DISK_MIN_PERCENT`), and that there is a backup from the last 36 hours
  (`WATCHDOG_BACKUP_HOURS`). Problems are sent to the staff phones and email in
  **Admin > Shop settings > Order alerts**: once when they start, every 6 hours while they last, and
  "everything is working again" when they are fixed. To test it: `docker compose stop caddy`, run
  `sh deploy/watchdog.sh`, then `docker compose start caddy` and run it again.
  When the `web` container itself is down it can't send texts, so also make a second
  [healthchecks.io](https://healthchecks.io) check (period 5 minutes, grace 10 minutes) and set
  `WATCHDOG_PING_URL=https://hc-ping.com/...` in `.env`: healthchecks.io then warns you about any
  problem the watchdog finds, and when the watchdog stops reporting at all.
- **Send a message to staff by hand** (e.g. from your own scripts):
  `docker compose exec -T web flask --app app send-alert "Subject" "Text"`.
- **Errors:** set `SENTRY_DSN` to get crash reports by email from [sentry.io](https://sentry.io).
  Otherwise check `docker compose logs web` regularly.
- **Logs:** errors go to `docker compose logs web`; requests are logged by Caddy
  (`docker compose logs caddy`). The Caddy access log replaces query strings and the secret part of
  email-confirmation, password-reset, gift and rider links with `REDACTED`, and leaves out cookies,
  `Authorization` and `Referer`. Gunicorn's own access log is off (it would record full URLs); set
  `WEB_ACCESS_LOG=1` in `.env` to turn it on while debugging. **Retention:** Docker keeps at most
  5 x 10 MB of logs per container (`x-logging` in `docker-compose.yml`) and deletes the oldest -
  for a small shop that is roughly a few weeks. Logs contain IP addresses: don't copy them elsewhere
  without a reason.
- **Activity Logs** in the admin panel record logins, order changes, M-Pesa results and rejected callbacks.
- **Code checks:** every push to GitHub runs the tests (SQLite and PostgreSQL), pyflakes, `pip-audit`
  and a Docker build (`.github/workflows/checks.yml`). The vulnerability scan also runs every Monday.
  If it fails, update the package it names in `requirements.txt`. Dependabot opens weekly update
  pull requests for packages, Actions and Docker images (see section 7).

---

## 7. Security checklist

- [ ] `FLASK_SECRET_KEY` is a long random value, **fixed** (the same on every restart) and secret.
      Changing it logs everyone out, breaks open rider and gift links, and makes Safaricom's callbacks
      for payments in progress fail the signature check.
- [ ] `POSTGRES_PASSWORD` is long and random.
- [ ] `REQUIRE_ADMIN_2FA=1` (Docker sets it), and every admin has saved their recovery codes.
- [ ] `SESSION_COOKIE_SECURE=1` and `FLASK_DEBUG=0` on the live site.
- [ ] **Never commit** `.env`, database files (`sales.db`), `backups/`, `static/uploads/` or
      `private_uploads/`. They are in `.gitignore` - check `git status` before every commit.
- [ ] If the Gmail app password (or any key) was ever shared, pasted in a chat or committed,
      **revoke it and make a new one** (Google account → Security → App passwords), then update `.env`
      and run `docker compose up -d`. Do the same for M-Pesa and Africa's Talking keys.
- [ ] Only ports 22, 80 and 443 are open. SSH uses keys, not passwords.
- [ ] Automatic security updates: `sudo apt install unattended-upgrades`.
- [ ] Nightly backups run, and a copy goes off the server.
- [ ] Optional: `MPESA_CALLBACK_ALLOWED_IPS` set to Safaricom's published IPs.
- [ ] `SENTRY_DSN` set, or logs checked regularly.
- [ ] Give admin rights only to staff who need them; remove them when someone leaves.

### What the setup already does

- **No third-party scripts.** jQuery 3.7.1, Bootstrap 4.6.2, Font Awesome Free 5.15.4 and Chart.js 4.6.1
  are served from `static/vendor/<library>-<version>/` (with their licences),
  not from CDNs. A hacked or blocked CDN can't change the shop's pages, and the Content Security
  Policy (`shop/security.py`) allows scripts only from the shop itself. The only outside requests are
  the Google Fonts stylesheet and font files (not loaded with data saver on). The policy still allows
  inline `<script>`/`<style>` blocks (`'unsafe-inline'`); removing that needs the inline scripts in
  the templates moved into `static/js` first.
  *Updating a library:* download the new release from npm (`npm pack bootstrap@4.6.x`), copy its
  `dist` files and licence into a new `static/vendor/<library>-<new version>/` folder, change the
  paths in the templates (`layout.html`, `admin/admin_layout.html`,
  `admin/report_sales_over_time.html`), test, then delete the old folder. The new folder name also
  makes browsers fetch the new files instead of cached old ones.
- **Containers** (`Dockerfile`, `docker-compose.yml`):
  - base images pinned to exact versions (`python:3.12.16-slim-trixie`, `postgres:16.16-alpine3.24`,
    `caddy:2.11.9-alpine`); the image installs Debian security updates when it is built, and pip is
    removed from the final image;
  - the shop runs as user `shop`; the code belongs to root, so the app can't change it. Only
    `static/uploads` and `private_uploads` (Docker volumes) are writable;
  - `web` has a **read-only** file system (`/tmp` is a 100 MB in-memory folder for uploads in
    progress), **no Linux capabilities** (`cap_drop: ALL`) and `no-new-privileges`; `db` and `caddy`
    have `no-new-privileges` too (Caddy keeps only the right to listen on ports 80/443);
  - memory limits (web 512 MB, db 512 MB, caddy 128 MB) and at most 200 processes each, so one
    runaway container can't take the whole server down;
  - PostgreSQL has no published port: only the `web` container can reach it;
  - Caddy adds `Strict-Transport-Security` (1 year, subdomains), `X-Content-Type-Options: nosniff`,
    hides the `Server` header, limits requests to 32 MB and has a health check.
  If you rebuild after a long time, run `docker compose build --pull` so the newest base image
  security fixes are included.
- **Dependency updates.** `.github/dependabot.yml` opens pull requests every week for Python
  packages, GitHub Actions and the Docker images. Merge them once the checks pass. The GitHub
  Actions in `.github/workflows/checks.yml` are pinned to full commit IDs (the version is in the
  comment), so a moved tag can't run different code; Dependabot updates both together.
  Every requirement has an upper bound on the next major version, so a breaking release is never
  installed by surprise.

### Server hardening checklist (VPS)

Do these once on a new server, as your sudo user:

- [ ] **Firewall: only SSH, HTTP and HTTPS.**
      `sudo ufw default deny incoming && sudo ufw allow 22/tcp && sudo ufw allow 80,443/tcp && sudo ufw allow 443/udp && sudo ufw enable`
      (443/udp is HTTP/3). Check with `sudo ufw status`. Note: ports published by Docker bypass ufw,
      so never add `ports:` to the `db` or `web` services.
- [ ] **SSH keys only.** Copy your key first (`ssh-copy-id you@server`) and check you can log in
      with it, then in `/etc/ssh/sshd_config` (or a file in `/etc/ssh/sshd_config.d/`) set
      `PasswordAuthentication no`, `KbdInteractiveAuthentication no` and `PermitRootLogin no`,
      and run `sudo systemctl reload ssh`. Keep your current session open until a new login works.
- [ ] **Automatic security updates.** `sudo apt install unattended-upgrades && sudo dpkg-reconfigure -plow unattended-upgrades`.
      Reboot now and then when `/var/run/reboot-required` exists.
- [ ] **fail2ban for SSH.** `sudo apt install fail2ban`, then create `/etc/fail2ban/jail.local` with
      ```
      [sshd]
      enabled = true
      maxretry = 5
      bantime = 1h
      ```
      and `sudo systemctl restart fail2ban`; `sudo fail2ban-client status sshd` shows banned IPs.
- [ ] **Check HTTPS after going live** at [SSL Labs](https://www.ssllabs.com/ssltest/) (aim for A or
      A+) and the headers at [securityheaders.com](https://securityheaders.com), and run
      `python3 deploy/security_scan.py YOUR_DOMAIN` from your computer. Repeat after big changes.
- [ ] **Launch check is all green or yellow:** Admin > Launch check, or `flask --app app preflight`.
- [ ] The steps above can be done in one go with `sudo bash deploy/server-setup.sh` (docs/GO_LIVE.md).
- [ ] Docker itself is kept up to date (`sudo apt upgrade` covers it when installed from Docker's apt repository).

---

## 8. Troubleshooting

### SMS are not sending

1. Both `AT_USERNAME` and `AT_API_KEY` must be set. On the admin order page the text under
   The order page's **Next step** box says "by email **and SMS**" only when SMS is on.
2. With `AT_USERNAME=sandbox`, messages only go to the Africa's Talking **simulator**, never to real
   phones. Use your live app username and live API key.
3. A live account needs airtime (credit) on Africa's Talking.
4. `AT_SENDER_ID` must be a sender name approved for your account; otherwise leave it empty.
5. Look for `SMS to ... failed` in `docker compose logs web`.
6. After changing `.env`, run `docker compose up -d` so the container gets the new values.

### M-Pesa: no prompt, or orders stuck in "Pending Payment"

- **"M-Pesa is not reachable right now"** at checkout: the shop could not get a token or start the
  payment. Check the consumer key/secret, short code and passkey, and look for
  `M-Pesa RequestException` in the logs. Check that `MPESA_ENV` matches the keys: sandbox keys
  need `sandbox`, live keys need `production` (see [M-Pesa settings](#m-pesa-daraja)).
- **Prompt arrives but the order stays "Pending Payment":** Safaricom could not reach the callback.
  - `MPESA_CALLBACK_URL` must be public HTTPS, e.g. `https://YOUR_DOMAIN/mpesa_callback`
    (not `localhost`). For testing on your own computer, use a tunnel.
  - Check Activity Logs or the web logs for **"M-Pesa callback rejected (bad signature)"** - usually
    `FLASK_SECRET_KEY` changed between the payment starting and the callback - or
    **"(IP not allowed)"** - `MPESA_CALLBACK_ALLOWED_IPS` is wrong, or `TRUSTED_PROXY_COUNT` is not
    `1` behind Caddy, so every callback looks like it comes from Caddy.
  - **"M-Pesa amount mismatch"**: the customer paid less than the total; the order is left as it is.
- Orders with no callback are never cancelled automatically. Staff should check and cancel them.

### Emails are not arriving

- Order emails need `MAIL_USERNAME`, `MAIL_APP_PASSWORD` and a sender. Check spelling: the
  password variable is `MAIL_APP_PASSWORD`.
- Gmail: use an **app password**. If you changed your Google password, the old app password stops
  working - make a new one.
- Port 587 needs `MAIL_USE_TLS=1`, port 465 needs `MAIL_USE_SSL=1` and `MAIL_USE_TLS=0`.
- Some VPS providers block outgoing SMTP ports. Ask them, or use a provider such as Brevo.
- Look for `Order email for #... failed` or `Failed to send verification email` in the logs, and in
  Activity Logs for verification and reset emails.
- Check the customer's spam folder. Using a sender on your own domain helps.
- On your own computer with `FLASK_DEBUG=1`, a failed verification email writes the code to the terminal.

### Uploads fail or are "too large"

The limits, from outside in:

| Where | Limit |
|---|---|
| Caddy (`deploy/Caddyfile`, `request_body max_size`) | 32 MB per request |
| The shop (`MAX_CONTENT_LENGTH` in `shop/config.py`) | 30 MB per request (all files together) |
| Packing-proof video | 25 MB each, 10 files per order |
| Product photos | 8 per product; PNG, JPG, GIF or WebP |

- A request bigger than 30 MB gets the page "That file is too big - the limit is 30 MB". Upload
  fewer files at a time, or shorter/lower-quality videos. (A request bigger than Caddy's limit gets
  Caddy's own plain error instead.)
- If you raise `MAX_CONTENT_LENGTH`, also raise `max_size` in the Caddyfile and restart Caddy
  (`docker compose restart caddy`), or Caddy refuses the upload first.
- "is not a PNG, JPG, GIF or WebP image": the file's content is checked, not just its name. HEIC photos
  from iPhones must be converted (or set the camera to "Most compatible").
- Photos missing after a deploy: `static/uploads` or `private_uploads` was not on a persistent volume.

### Other

- **Everyone is logged out after each restart**, or logins "jump" between pages: `FLASK_SECRET_KEY` is
  not set. The log shows `WARNING: FLASK_SECRET_KEY is not set`.
- **Links in emails start with `http://`** or login limits block everyone at once: set
  `TRUSTED_PROXY_COUNT=1` behind Caddy/nginx.
- **HTTPS certificate not issued:** the DNS A record must point at the server, and ports 80 and 443
  must be open. See `docker compose logs caddy`.
- **Admin locked out of two-step login:** `docker compose exec web flask --app app reset-2fa USERNAME
docker compose exec web flask --app app close-deals      # end Pamoja deals whose time is up`.
- **Customers cannot check out:** at least one option in **Admin → Delivery** must have
  "Show at checkout" ticked.

---

## 9. Useful commands

```bash
docker compose ps                                        # are the containers up and healthy?
docker compose logs --tail 100 web                       # recent shop logs
docker compose restart web                               # restart the shop
docker compose exec web flask --app app init-db          # apply database changes now
docker compose exec web flask --app app create-admin     # add an admin
docker compose exec web flask --app app reset-2fa USERNAME
docker compose exec db psql -U shop                      # database console
docker compose down                                      # stop everything (data stays in volumes)
```

---

## 10. Getting found on Google

The shop already does the technical part: every product, category and Pamoja deal page has a title,
a description, a canonical link (the one address Google should use), WhatsApp/Facebook preview tags
with a 1200x630 JPEG of the product photo, and structured data (price in KES, in stock or sold out,
star rating, breadcrumbs; the home page describes the shop with your phone, address and social links
from **Admin -> Shop settings**). Cart, checkout, account, orders, wishlist, login, admin, rider and
gift pages are marked `noindex` so they never show up in search results.

What you need to do once:

1. **Set `PUBLIC_URL`** to your real address (`https://` included). Docker does this from `DOMAIN`.
   Check: open `https://YOUR_DOMAIN/robots.txt` - the last line must be
   `Sitemap: https://YOUR_DOMAIN/sitemap.xml` with your domain, not `localhost`.
2. **Fill in Admin -> Shop settings** (phone, WhatsApp, email, address, Facebook/Instagram/TikTok).
   Google shows these for your shop; with an address the shop is listed as a local store.
3. **Google Search Console:** go to <https://search.google.com/search-console>, add your domain
   (the "Domain" option asks you to add a TXT record at your domain registrar), then open
   **Sitemaps** and submit `sitemap.xml`. Google usually starts listing pages within a few days to
   weeks. Use **URL inspection** to ask Google to look at a new product sooner.
   Optional: also add the shop to **Google Business Profile** (Maps) if customers can visit you.
4. **Test link previews:**
   - WhatsApp: send a product link to yourself (or "Message yourself"). You should see the photo,
     name and price. WhatsApp remembers a preview for a while, so after changing a photo add
     `?v=2` to the link to test again.
   - Facebook: paste the link into the Sharing Debugger
     (<https://developers.facebook.com/tools/debug/>) and press **Scrape Again** after changes.
   - Google: paste a product link into the Rich Results Test
     (<https://search.google.com/test/rich-results>) - it should find "Product snippets" and
     "Breadcrumbs" with no errors.

Tips: clear product names ("Samsung Galaxy A15 128GB, Black") and a few sentences of description
help most. Good, bright photos on a plain background make the best WhatsApp previews. The shop's
default preview picture is `static/images/og-default.png` (1200x630, keep it under 300 KB).
