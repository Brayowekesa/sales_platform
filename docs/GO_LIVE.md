# Going live: step by step

From "the shop works on my computer" to "customers can buy at https://your-shop.co.ke".
Plan about half a day. Every command is copy-and-paste; details live in [OPERATIONS.md](OPERATIONS.md).

**The order matters:** server → domain → shop → checks → open.

---

## 1. Choose hosting (a VPS)

The shop runs on one small Linux server with Docker. You need:

| | Minimum | Comfortable |
|---|---|---|
| Memory | 2 GB | 4 GB |
| Processor | 1 vCPU | 2 vCPU |
| Disk | 25 GB SSD | 40 GB+ SSD (photos and packing videos grow) |
| System | Ubuntu 24.04 LTS | Ubuntu 24.04 LTS |

**Where:** any provider that sells a plain VPS with Ubuntu works: international ones (Hetzner,
DigitalOcean, Vultr, Linode/Akamai, AWS Lightsail) or a Kenyan one. A data centre in Africa
(Johannesburg, Cape Town, Nairobi) makes pages a little faster for Kenyan phones than Europe, but
both are fine. Choose one that:

- lets you add an **SSH key** when creating the server,
- offers **automatic snapshots/backups** of the whole server (turn them on, a few dollars a month,
  on top of the shop's own nightly backups),
- accepts a card or M-Pesa you can pay every month without interruption (set a reminder: an unpaid
  server is deleted).

Not suitable: shared "cPanel" web hosting (it can't run Docker).

## 2. Set up the server (once)

On your computer, make an SSH key if you don't have one (`ssh-keygen -t ed25519`), and give the
public key (`~/.ssh/id_ed25519.pub`) to the provider when creating the server. Then:

```bash
ssh root@SERVER_IP
adduser shop && usermod -aG sudo shop             # your own user; choose a strong password
rsync --archive --chown=shop:shop ~/.ssh /home/shop   # lets "shop" log in with your key
exit
ssh shop@SERVER_IP
curl -fsSLO https://raw.githubusercontent.com/Brayowekesa/sales_platform/main/deploy/server-setup.sh
less server-setup.sh                               # read it first
sudo bash server-setup.sh
```

[`deploy/server-setup.sh`](../deploy/server-setup.sh) installs security updates (and turns on
automatic ones), the firewall (only SSH, 80, 443), fail2ban, Docker, age and rclone, sets the time
zone to Nairobi, adds swap on small servers and turns off SSH passwords **only if your key works**.
Open a **second** terminal and check `ssh shop@SERVER_IP` still works before closing the first.
Then log out and in once more (so `docker` works without sudo).

## 3. Domain

1. **Buy the domain.** For `.co.ke` use any KeNIC-accredited registrar (list at kenic.or.ke);
   `.com` from any registrar. Turn on auto-renew - an expired domain takes the shop offline.
2. **DNS records** at the registrar (or Cloudflare DNS, set to "DNS only", grey cloud):

   | Type | Name | Value |
   |---|---|---|
   | A | `@` | your server's IPv4 address |
   | A | `www` | your server's IPv4 address |
   | AAAA | `@` and `www` | the IPv6 address, only if the server has one |
   | CAA | `@` | `0 issue "letsencrypt.org"` (only Let's Encrypt may make certificates for you) |

3. Wait until `ping your-shop.co.ke` shows the server's IP (minutes to a few hours).

**Email:** shop emails go through Gmail (or another provider) with `MAIL_*` in `.env`. If you send
from an address at your own domain, add the SPF/DKIM records your email provider gives you, or
emails land in spam.

## 4. Start the shop

```bash
cd /opt/shop
git clone https://github.com/Brayowekesa/sales_platform.git .
cp .env.example .env && chmod 600 .env
python3 -c "import secrets; print(secrets.token_hex(32))"    # paste as FLASK_SECRET_KEY
python3 -c "import secrets; print(secrets.token_hex(24))"    # paste as POSTGRES_PASSWORD
nano .env        # DOMAIN, the two values above, MAIL_*; leave MPESA_* empty until the till is ready
docker compose up -d --build
docker compose ps                                  # db, web, caddy "Up"; web "healthy"
```

Then do **one** of these:

- **Bring your shop from your computer** (products, photos, customers, orders and your admin account): follow
  OPERATIONS.md section 5. Do this **before** creating any account on the server.
- **Start with an empty shop:**
  ```bash
  docker compose exec web flask --app app create-admin
  ```

Caddy gets the HTTPS certificate by itself within a minute of the domain pointing at the server.
Open `https://your-shop.co.ke`, log in as the admin, set up two-step login (you'll be asked) and
**save the recovery codes** somewhere safe offline.

## 5. Scheduled jobs

`crontab -e` as the `shop` user, and add:

```
# Nightly backup at 02:15, encrypted copy off the server (see OPERATIONS.md section 4)
15 2 * * * cd /opt/shop && sh deploy/backup.sh >> backups/backup.log 2>&1
# Server check every 5 minutes: texts staff when something is wrong
*/5 * * * * cd /opt/shop && sh deploy/watchdog.sh >> backups/watchdog.log 2>&1
# End Pamoja deals on time and send cart reminders even when the shop is quiet
*/5 * * * * cd /opt/shop && docker compose exec -T web flask --app app close-deals >> backups/deals.log 2>&1
*/30 * * * * cd /opt/shop && docker compose exec -T web flask --app app send-cart-reminders >> backups/reminders.log 2>&1
```

Then set up the off-server backup copy (OPERATIONS.md section 4) and run `sh deploy/backup.sh` once.

## 6. Checks before opening

1. **Launch check:** Admin > **Launch check** (or `docker compose exec web flask --app app preflight`).
   Fix every red line. It checks the secret key, HTTPS cookies, PostgreSQL, admin passwords and
   two-step login, email, SMS/M-Pesa test settings left on, shop contact details, delivery areas,
   products and backups.
2. **Outside security scan** from your own computer:
   ```bash
   python3 deploy/security_scan.py your-shop.co.ke
   ```
   Read-only (never logs in or buys). Checks HTTPS and the certificate, that old TLS is refused,
   security headers and cookies, that private files and the database port are closed, script
   injection and error pages. All lines should say PASS.
3. **SSL Labs:** test at [ssllabs.com/ssltest](https://www.ssllabs.com/ssltest/) - expect **A+**
   (Caddy's defaults plus the HSTS header). **securityheaders.com** should give A.
4. **Uptime monitor:** UptimeRobot on `https://your-shop.co.ke/healthz` and the two healthchecks.io
   checks (OPERATIONS.md section 6).
5. **Do one real order yourself** on a phone, on mobile data: register (check the confirmation email
   arrives), add to cart, check out with cash on delivery, see the staff alert arrive, mark it
   shipped and delivered with the PIN in admin, request a return. Then delete or cancel it.
6. **Test a restore** once on a spare server or your computer (OPERATIONS.md section 4), so you
   know the backups really work.

## 7. Launch day

- Remove test products and test customers (Admin > Products / Members).
- Share the link (WhatsApp status, Instagram bio, Google Business Profile with the shop address).
- Watch Admin > Dashboard, Orders and Activity log; keep the alert phone on.
- If anything breaks: `docker compose logs --tail 100 web`, and OPERATIONS.md section 8.

## After launch

- Merge Dependabot pull requests when the checks pass, then on the server:
  `sh deploy/backup.sh && git pull && docker compose up -d --build`.
- Run the security scan and SSL Labs again after big changes, and every few months.
- M-Pesa: when the till is ready, fill in `MPESA_*` (it stays hidden until they are complete),
  run `docker compose up -d`, and run the launch check again (it refuses Safaricom's test till).
