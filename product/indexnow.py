"""
product/indexnow.py
IndexNow: tell Bing (and Yandex, Seznam, Naver, which share it) the moment a
storefront page is added, changed or removed, instead of waiting for their
crawlers to find it. https://www.indexnow.org/documentation

* queue(path): remember a storefront path ("/SKU123/blue-tee"). Product
  saves and deletes call it (product/signals.py).
* flush(): a Celery beat task sends everything queued in one request every
  few minutes. Many edits to one product become one URL.
* submit_all(): every page in the sitemap, once (manage.py indexnow_submit_all).

Off unless INDEXNOW_KEY is set. The same key must be served by the storefront
at https://www.negromart.com/<key>.txt (frontend/public/), which proves the
site is ours. The key is public by design; it is not a secret.
"""
import logging

import requests
from django.conf import settings

logger = logging.getLogger(__name__)

ENDPOINT = 'https://api.indexnow.org/indexnow'
PENDING = 'indexnow:pending'
BATCH = 10_000              # IndexNow's limit per request


def _key():
    return getattr(settings, 'INDEXNOW_KEY', '') or ''


def _site():
    return (getattr(settings, 'SITE_URL', '') or '').rstrip('/')


def enabled():
    site = _site()
    return bool(_key()) and site.startswith('https://') and 'localhost' not in site


def _redis():
    from product.utils import _get_redis
    return _get_redis()


def queue(*paths):
    """Remember storefront paths to announce on the next flush."""
    paths = [p for p in paths if p and p.startswith('/')]
    if not paths or not enabled():
        return
    conn = _redis()
    if conn is None:
        return
    try:
        conn.sadd(PENDING, *paths)
    except Exception:
        logger.warning('indexnow: could not queue %d path(s)', len(paths))


def send(urls):
    """POST full URLs to IndexNow. True when accepted (200/202)."""
    urls = list(dict.fromkeys(urls))[:BATCH]
    if not urls or not enabled():
        return False
    site = _site()
    payload = {
        'host': site.split('://', 1)[1].split('/', 1)[0],
        'key': _key(),
        'keyLocation': f'{site}/{_key()}.txt',
        'urlList': urls,
    }
    try:
        res = requests.post(ENDPOINT, json=payload, timeout=20,
                            headers={'Content-Type': 'application/json; charset=utf-8'})
    except requests.RequestException as e:
        logger.warning('indexnow: request failed: %s', e)
        return False
    if res.status_code in (200, 202):
        logger.info('indexnow: sent %d url(s)', len(urls))
        return True
    # 403: key file not found or wrong; 422: URLs not on this host; 429: too often.
    logger.warning('indexnow: %s %s', res.status_code, res.text[:200])
    return False


def flush():
    """Send what's queued. Paths go back on the queue if sending fails."""
    if not enabled():
        return 0
    conn = _redis()
    if conn is None:
        return 0
    try:
        raw = conn.spop(PENDING, BATCH) or []
    except Exception:
        logger.warning('indexnow: could not read the queue')
        return 0
    paths = sorted(p.decode() if isinstance(p, bytes) else p for p in raw)
    if not paths:
        return 0
    site = _site()
    if send([f'{site}{p}' for p in paths]):
        return len(paths)
    try:
        conn.sadd(PENDING, *paths)
    except Exception:
        pass
    return 0


def product_path(product):
    if product.sku and product.slug:
        return f'/{product.sku}/{product.slug}'
    return None


def all_paths():
    """Every page in the storefront sitemap (product/views.py sitemap_data)."""
    from product.views import sitemap_data
    from urllib.parse import quote
    data = sitemap_data()
    paths = ['/', '/deals', '/flash-sales']
    for key, prefix in (('categories', '/cp/'), ('sub_categories', '/category/'), ('collections', '/collection/'),
                        ('brands', '/brand/'), ('vendors', '/seller/')):
        paths += [f'{prefix}{quote(r["slug"])}' for r in data[key]]
    paths += [f'/{quote(p["sku"])}/{quote(p["slug"])}' for p in data['products']]
    return paths


def submit_all():
    """Announce every sitemap page, in batches. Returns how many were accepted."""
    site = _site()
    paths = all_paths()
    sent = 0
    for i in range(0, len(paths), BATCH):
        chunk = paths[i:i + BATCH]
        if send([f'{site}{p}' for p in chunk]):
            sent += len(chunk)
    return sent
