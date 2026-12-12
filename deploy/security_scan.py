#!/usr/bin/env python3
"""Outside security check of the LIVE shop. Read-only: it never logs in, buys or changes anything.

    python3 deploy/security_scan.py shop.example.co.ke

Run it from your own computer (or the server) after going live and after big changes. It checks
HTTPS, the certificate, old TLS versions, security headers, cookies, files that must not be public,
script injection, error pages and that the database ports are closed. Exit code 1 if anything fails.
Plain Python 3.8+, nothing to install. Also run the SSL Labs test (docs/GO_LIVE.md).
"""
import http.client
import re
import socket
import ssl
import sys
import time
import urllib.parse
import warnings

warnings.filterwarnings('ignore', category=DeprecationWarning)   # we test that old TLS is refused

results = []


def check(name, ok, detail=''):
    results.append(ok)
    mark = '\033[32mPASS\033[0m' if ok else '\033[31mFAIL\033[0m'
    print(f'{mark} {name}' + (f'\n       {detail}' if detail and not ok else ''))


def get(host, path, https=True, method='GET'):
    conn = (http.client.HTTPSConnection(host, timeout=15, context=ssl.create_default_context()) if https
            else http.client.HTTPConnection(host, timeout=15))
    conn.request(method, path, headers={'User-Agent': 'shop-security-scan/1.0', 'Accept': 'text/html'})
    r = conn.getresponse()
    body = r.read(500_000).decode('utf-8', 'replace')
    headers = {k.lower(): v for k, v in r.getheaders()}
    cookies = [v for k, v in r.getheaders() if k.lower() == 'set-cookie']
    conn.close()
    return r.status, headers, body, cookies


def main(host):
    host = host.replace('https://', '').replace('http://', '').strip('/')
    print(f'Checking https://{host}\n')

    # HTTPS
    try:
        status, h, _, _ = get(host, '/', https=False)
        check('http:// sends visitors to https://', status in (301, 302, 307, 308) and h.get('location', '').startswith('https://'),
              f'{status} {h.get("location")}')
    except OSError as e:
        check('http:// answers (and redirects to https://)', False, str(e))
    try:
        status, h, body, cookies = get(host, '/')
        check('the home page loads over HTTPS with a valid certificate', status == 200, f'status {status}')
    except ssl.SSLError as e:
        check('valid HTTPS certificate', False, str(e))
        return
    ctx = ssl.create_default_context()
    with socket.create_connection((host, 443), timeout=15) as s, ctx.wrap_socket(s, server_hostname=host) as t:
        cert = t.getpeercert()
        days = (ssl.cert_time_to_seconds(cert['notAfter']) - time.time()) / 86400
        check(f'certificate valid for {int(days)} more days (renews by itself)', days > 14, cert['notAfter'])
        check(f'modern TLS in use ({t.version()})', t.version() in ('TLSv1.2', 'TLSv1.3'))
    for old in ('TLSv1', 'TLSv1_1'):
        try:
            c = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            c.check_hostname, c.verify_mode = False, ssl.CERT_NONE
            c.minimum_version = c.maximum_version = getattr(ssl.TLSVersion, old)
            with socket.create_connection((host, 443), timeout=10) as s, c.wrap_socket(s, server_hostname=host):
                accepted = True
        except (ssl.SSLError, OSError, ValueError):
            accepted = False
        check(f'old {old.replace("_", ".")} refused', not accepted)

    # Headers
    hsts = h.get('strict-transport-security', '')
    m = re.search(r'max-age=(\d+)', hsts)
    check('Strict-Transport-Security for at least 6 months', bool(m) and int(m.group(1)) >= 15_552_000, hsts or 'missing')
    for name in ('content-security-policy', 'x-content-type-options', 'x-frame-options', 'referrer-policy', 'permissions-policy'):
        check(f'{name} header', name in h)
    csp = h.get('content-security-policy', '')
    check("CSP only runs the shop's own scripts", "script-src 'self'" in csp, csp)
    server = h.get('server', '') + h.get('x-powered-by', '')
    check('no server software/version shown', not re.search(r'\d|gunicorn|werkzeug|python|caddy|nginx', server, re.I), server)

    # Cookies
    _, _, _, cookies = get(host, '/login')
    session = [c for c in cookies if 'session' in c.split('=')[0].lower()]
    for c in session or cookies:
        name = c.split('=')[0]
        check(f'cookie {name}: Secure, HttpOnly, SameSite', 'secure' in c.lower() and 'httponly' in c.lower() and 'samesite' in c.lower(), c[:120])
    if not cookies:
        print('     (no cookie set on /login without visiting first - fine)')

    # Things that must never be public
    for path in ['/.env', '/.git/config', '/.git/HEAD', '/sales.db', '/backups/', '/private_uploads/', '/app.py',
                 '/docker-compose.yml', '/requirements.txt', '/static/../app.py', '/static/..%2f..%2f.env',
                 '/img/card/..%2f..%2fapp.py', '/admin/orders/export.csv', '/server-status', '/.well-known/../.env']:
        status, _, body, _ = get(host, path)
        leaked = status == 200 and re.search(r'SECRET|POSTGRES|import |\[core\]|services:|ref: refs|Flask', body)
        check(f'not public: {path} ({status})', not leaked)
    status, h2, _, _ = get(host, '/admin/dashboard')
    check(f'admin needs a login ({status})', status in (302, 303, 401, 403) and 'login' in h2.get('location', '/login'))

    # Script injection and errors
    payload = '"><script>alert(1)</script><svg onload=alert(2)>'
    for path in ['/search?query=', '/?category=', '/?sort=', '/login?next=']:
        _, _, body, _ = get(host, path + urllib.parse.quote(payload))
        check(f'search/filter text is made harmless: {path}', '<script>alert(1)' not in body and '<svg onload=alert(2)>' not in body)
    for path in ['/product/abc', '/product/99999999', "/search?query=%27%22%3B--", '/nope-' + 'x' * 50]:
        status, _, body, _ = get(host, path)
        check(f'no error details shown: {path[:40]} ({status})', status != 500 and 'Traceback' not in body
              and not re.search(r'sqlite|psycopg|OperationalError', body, re.I))
    status, _, _, _ = get(host, '/', method='TRACE')
    check(f'TRACE method off ({status})', status in (400, 403, 404, 405, 501))
    status, _, body, _ = get(host, '/healthz')
    check('health check answers', status == 200 and 'ok' in body)

    # Closed ports (only 80 and 443 should answer)
    for port, what in ((5432, 'PostgreSQL'), (8000, 'app server'), (2019, 'Caddy admin'), (6379, 'Redis'), (3306, 'MySQL')):
        try:
            with socket.create_connection((host, port), timeout=4):
                open_ = True
        except OSError:
            open_ = False
        check(f'port {port} ({what}) closed to the internet', not open_)

    failed = results.count(False)
    print(f'\n{len(results) - failed} passed, {failed} failed')
    return 1 if failed else 0


if __name__ == '__main__':
    if len(sys.argv) != 2:
        print(__doc__)
        sys.exit(2)
    sys.exit(main(sys.argv[1]))
