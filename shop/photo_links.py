"""Download product photos from web links (bulk import: an image_url like https://.../shoe.jpg).

Safety: only http(s) on the normal ports, never addresses inside the shop's own network
(localhost, 10.x, 192.168.x, cloud metadata...), checked again after every redirect; at most 8 MB;
short timeouts; and the picture is decoded and saved fresh by Pillow (save_clean_image), so
what lands in static/uploads is always a real image.
"""
import hashlib
import io
import ipaddress
import os
import re
import secrets
import socket
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import urljoin, urlparse

import requests
from flask import current_app

MAX_BYTES = 8 * 1024 * 1024
MAX_REDIRECTS = 3
TIMEOUT = (5, 15)                 # connect, read (seconds)
MAX_PER_IMPORT = 300
PARALLEL = 6                      # downloads at the same time
MAX_SECONDS = 45                  # no new download starts after this, so the page always answers
TOO_SLOW = 'the photos took too long - import the same file again to get the rest'

_DRIVE = re.compile(r'^https://drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:[^#]*&)?id=)([\w-]{10,})')
_DROPBOX = re.compile(r'^(https://www\.dropbox\.com/[^?#]+)(\?.*)?$')


class PhotoLinkError(Exception):
    """A link that can't be used, with a reason that is safe to show staff."""


def is_link(value):
    return bool(re.match(r'^https?://', (value or '').strip(), re.I))


def direct_link(url):
    """Share links -> the picture itself (Google Drive 'view' pages, Dropbox '?dl=0')."""
    m = _DRIVE.match(url)
    if m:
        return f'https://drive.google.com/uc?export=download&id={m.group(1)}'
    m = _DROPBOX.match(url)
    if m:
        return m.group(1) + '?raw=1'
    return url


def _check_address(url):
    parts = urlparse(url)
    if parts.scheme not in ('http', 'https') or not parts.hostname:
        raise PhotoLinkError('the link must start with http:// or https://')
    if parts.port not in (None, 80, 443):
        raise PhotoLinkError('links on unusual ports are not allowed')
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == 'https' else 80),
                                   proto=socket.IPPROTO_TCP)
    except OSError:
        raise PhotoLinkError("that website couldn't be found")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global or ip.is_multicast:
            raise PhotoLinkError('links to private or local addresses are not allowed')


class _Upload:
    """Just enough of an uploaded file for images.save_clean_image."""
    def __init__(self, data):
        self.stream = io.BytesIO(data)


def _get(url, stop_at):
    """Fetch one picture's bytes, giving up at `stop_at` (time.monotonic) even from a site that drips them slowly.
    Raises PhotoLinkError."""
    url = direct_link(url.strip())
    for _ in range(MAX_REDIRECTS + 1):
        _check_address(url)
        try:
            r = requests.get(url, stream=True, timeout=TIMEOUT, allow_redirects=False,
                             headers={'User-Agent': 'ESA-EShop-photo-import/1.0', 'Accept': 'image/*'})
        except requests.RequestException:
            raise PhotoLinkError("the website didn't answer")
        if r.is_redirect or r.status_code in (301, 302, 303, 307, 308):
            target = r.headers.get('Location')
            r.close()
            if not target:
                raise PhotoLinkError('the website sent a broken redirect')
            url = urljoin(url, target)
            continue
        break
    else:
        raise PhotoLinkError('too many redirects')
    with r:
        if r.status_code != 200:
            raise PhotoLinkError(f'the website answered {r.status_code} (is the link public?)')
        kind = (r.headers.get('Content-Type') or '').split(';')[0].strip().lower()
        if kind and not kind.startswith('image/') and kind != 'application/octet-stream':
            raise PhotoLinkError('the link opens a web page, not a picture - use the "copy image address" link')
        if int(r.headers.get('Content-Length') or 0) > MAX_BYTES:
            raise PhotoLinkError('the picture is bigger than 8 MB')
        data = bytearray()
        try:
            for chunk in r.iter_content(64 * 1024):
                data.extend(chunk)
                if len(data) > MAX_BYTES:
                    raise PhotoLinkError('the picture is bigger than 8 MB')
                if time.monotonic() > stop_at:
                    raise PhotoLinkError(TOO_SLOW)
        except requests.RequestException:
            raise PhotoLinkError('the download was cut off')
    return bytes(data)


def _saved(url, upload_folder):
    """The photo already downloaded from this link by an earlier import, or None. The file is named after the
    link, so importing the same sheet again neither downloads nor stores the photo twice."""
    base = _name(url)
    return next((f'uploads/{base}{ext}' for ext in ('.jpg', '.png', '.webp', '.gif')
                 if os.path.isfile(os.path.join(upload_folder, base + ext))), None)


def _name(url):
    return 'import_' + hashlib.sha256(direct_link(url.strip()).encode()).hexdigest()[:24]


def _save(url, data, upload_folder):
    """Decode the picture and save it fresh. Returns 'uploads/<name>'; raises PhotoLinkError."""
    from PIL import Image
    from shop.images import save_clean_image
    tmp = os.path.join(upload_folder, f'.{secrets.token_hex(8)}.tmp')
    try:
        save_clean_image(_Upload(data), tmp)
        with Image.open(tmp) as im:                       # the right extension for the format Pillow saved
            ext = {'JPEG': '.jpg', 'WEBP': '.webp', 'GIF': '.gif'}.get(im.format, '.png')
        name = _name(url) + ext
        os.replace(tmp, os.path.join(upload_folder, name))
    except ValueError:
        raise PhotoLinkError("the link isn't a picture the shop can read (JPG, PNG, WebP or GIF)")
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    return f'uploads/{name}'


def fetch_for_import(parsed, upload_folder):
    """Download every web-link photo in an import (before it is applied) and put the saved file name
    in its place. The same link is downloaded once, several links at a time, for MAX_SECONDS at most.
    Returns {line: problem} for links that failed; those rows are imported without the photo."""
    links = list(dict.fromkeys(v for v in (str(r['cells'].get('image_url') or '').strip() for r in parsed['rows']) if is_link(v)))
    done = {link: path for link in links if (path := _saved(link, upload_folder))}
    todo = [link for link in links if link not in done]
    for link in todo[MAX_PER_IMPORT:]:
        done[link] = PhotoLinkError(f'only {MAX_PER_IMPORT} new photo links per import - import the same file again to get the rest')
    stop_at = time.monotonic() + MAX_SECONDS

    def fetch(link):
        if time.monotonic() > stop_at:
            raise PhotoLinkError(TOO_SLOW)
        return _get(link, stop_at + 10)

    with ThreadPoolExecutor(max_workers=PARALLEL) as pool:
        jobs = {pool.submit(fetch, link): link for link in todo[:MAX_PER_IMPORT]}
        for job in as_completed(jobs):                      # saved one at a time, here: Pillow's warning filter isn't thread-safe
            link = jobs.pop(job)
            try:
                done[link] = _save(link, job.result(), upload_folder)
            except PhotoLinkError as e:
                done[link] = e
            except Exception as e:   # noqa: BLE001 - never let one photo stop the import
                current_app.logger.warning(f'Photo link {link[:80]} failed: {e}')
                done[link] = PhotoLinkError("the picture couldn't be downloaded")
            del job
    problems = {}
    for row in parsed['rows']:
        value = str(row['cells'].get('image_url') or '').strip()
        if value not in done:
            continue
        got = done[value]
        if isinstance(got, PhotoLinkError):
            problems[row['line']] = str(got)
            row['cells']['image_url'] = ''
        else:
            row['cells']['image_url'] = got
    return problems
