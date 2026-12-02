"""
Side-by-side product comparison (Walmart / Amazon style).

Two entry points share one table builder:

    compare_table(ids, request)       the shopper's own picks (up to MAX_COMPARE)
    similar_table(product, request)   Amazon's "Compare with similar items": the
                                      product plus its closest substitutes from the
                                      recommender, preferring the same sub-category

Every column is priced the way the product page prices it, so the two never
disagree: the version the product page opens on (first one in stock, else the
first), then the live flash sale for that version (order/pricing.py rules),
converted to the shopper's currency. Stock, condition, delivery estimate and
"ships to you" come along, plus the union of the products' specs.

Cost: a fixed handful of queries whatever the number of columns.
"""
from collections import defaultdict
from decimal import Decimal

from django.db.models import F, Q
from django.utils import timezone

from product.models import FlashSale, Product, Variants
from product.variations import effective_axes, option_label

from . import services

MAX_COMPARE = 4
MAX_SIMILAR = 4          # columns next to the product itself
LOW_STOCK = 5


def _shopper_country(request):
    """ISO code from X-Country / CDN geo, or None when unknown (then "ships to you" is unknown too)."""
    from product.regions import _CODE
    for header in ('X-Country', 'CF-IPCountry', 'X-Vercel-IP-Country'):
        value = (request.headers.get(header) or '').strip()
        if _CODE.match(value) and value.upper() != 'XX':
            return value.upper()
    return None


def _rate(request):
    from core.service import get_exchange_rates
    currency = request.headers.get('X-Currency', 'GHS') or 'GHS'
    return currency, Decimal(str((get_exchange_rates() or {}).get(currency, 1)))


def _image(p):
    try:
        return p.image.url if p.image else ''
    except ValueError:
        return ''


def _open_versions(products):
    """{product_id: variant} — the version the product page opens on (first in stock, else first)."""
    ids = [p.pk for p in products if (p.variant or 'None') != 'None']
    if not ids:
        return {}
    by_product = defaultdict(list)
    for v in Variants.objects.filter(product_id__in=ids).select_related('size', 'color').order_by('product_id', 'id'):
        by_product[v.product_id].append(v)
    return {pid: next((v for v in vs if v.quantity > 0), vs[0]) for pid, vs in by_product.items() if vs}


def _live_sales(products, versions):
    """{product_id: FlashSale} — same rule as FlashSale.live_for, for many products in one query."""
    now = timezone.now()
    sales = (FlashSale.objects
             .filter(product_id__in=[p.pk for p in products], is_active=True, start_time__lte=now, end_time__gte=now)
             .filter(Q(max_quantity__isnull=True) | Q(max_quantity__gt=F('sold_count')))
             .order_by('end_time'))
    by_product = defaultdict(list)
    for s in sales:
        by_product[s.product_id].append(s)
    out = {}
    for p in products:
        variant = versions.get(p.pk)
        rows = by_product.get(p.pk, [])
        sale = next((s for s in rows if variant is not None and s.variant_id == variant.pk), None) \
            or next((s for s in rows if s.variant_id is None), None)
        if sale:
            out[p.pk] = sale
    return out


def _regions(products):
    out = defaultdict(set)
    through = Product.available_in_regions.through.objects
    for pid, code in through.filter(product_id__in=[p.pk for p in products]).values_list('product_id', 'country__code'):
        if code:
            out[pid].add(code.upper())
    return out


def _columns(products, request):
    from product.cards import card_extras

    currency, rate = _rate(request)
    country = _shopper_country(request)
    versions = _open_versions(products)
    sales = _live_sales(products, versions)
    regions = _regions(products)
    extras = card_extras(products)
    labels = dict(FlashSale.LABEL_CHOICES)
    money = lambda amount: float(round(Decimal(amount) * rate, 2))   # noqa: E731

    cols = []
    for p in products:
        variant = versions.get(p.pk)
        sale = sales.get(p.pk)
        base = variant.price if variant is not None else p.price
        if sale is not None:
            price, was = sale.sale_price, base
        else:
            price = base
            was = p.old_price if variant is None and p.old_price and p.old_price > base else None

        if variant is not None:
            stock = variant.quantity
        else:
            stock = p.total_quantity   # None = not tracked: treat as in stock

        codes = regions.get(p.pk)
        ships = True if not codes else (None if country is None else country in codes)
        card = extras.get(p.pk) or {}
        sub = p.sub_category
        cols.append({
            'id': p.pk, 'title': p.title, 'sku': p.sku, 'slug': p.slug, 'image': _image(p),
            'price': money(price), 'was_price': money(was) if was else None, 'currency': currency,
            'deal': labels.get(sale.label, 'Deal') if sale is not None else None,
            'rating': float(p.avg_rating or 0), 'review_count': p.review_count or 0,
            'brand': getattr(p.brand, 'title', '') or '', 'seller': getattr(p.vendor, 'name', '') or '',
            'condition': p.product_type if p.product_type in ('new', 'renewed', 'used') else 'new',
            'variant_id': variant.pk if variant is not None else None,
            'variant_label': option_label(variant, effective_axes(p)) if variant is not None else '',
            'options': card.get('options') or 0,
            'in_stock': stock is None or stock > 0,
            'low_stock': stock if stock is not None and 0 < stock <= LOW_STOCK else None,
            'delivery': card.get('delivery'),
            'sourcing': {'fulfilment_type': p.fulfilment_type or 'in_stock',
                         'sourcing_min_days': p.sourcing_min_days or 0,
                         'sourcing_max_days': p.sourcing_max_days or 0},
            'ships_to_you': ships,
            'category': {'id': sub.category_id, 'title': getattr(sub.category, 'title', '')} if sub else None,
            'sub_category': {'id': sub.pk, 'title': sub.title, 'slug': sub.slug} if sub else None,
        })
    return cols, country


def _rows(products):
    """Union of spec names in first-seen order, one value per column; `differs` and `filled` per row."""
    specs = services.specs_for([p.pk for p in products])
    names, by_product = {}, {}
    for p in products:
        for row in specs.get(p.pk, []):
            names.setdefault(row['slug'], row['name'])
            by_product[(p.pk, row['slug'])] = row['value']
    rows = []
    for slug, name in names.items():
        values = [by_product.get((p.pk, slug), '') for p in products]
        filled = [v for v in values if v]
        rows.append({'slug': slug, 'name': name, 'values': values, 'filled': len(filled),
                     'differs': len(set(filled)) > 1 or len(filled) != len(values)})
    return rows


def _table(products, request):
    cols, country = _columns(products, request)
    categories = {c['category']['id'] for c in cols if c['category']}
    return {
        'products': cols,
        'rows': _rows(products),
        'country': country,
        # A phone next to a bag of rice: the page says so instead of a table of blanks.
        'mixed_categories': len(categories) > 1,
    }


def _load(ids):
    rows = Product.published.filter(pk__in=ids).select_related('brand', 'vendor', 'sub_category__category')
    found = {p.pk: p for p in rows}
    return [found[i] for i in ids if i in found]


def parse_ids(raw, limit=MAX_COMPARE):
    out = []
    for part in (raw or '').split(','):
        part = part.strip()
        if part.isdigit() and int(part) > 0 and int(part) not in out:
            out.append(int(part))
    return out[:limit]


def compare_table(ids, request):
    if not ids:
        return {'products': [], 'rows': [], 'country': None, 'mixed_categories': False}
    return _table(_load(ids), request)


def similar_ids(product, country=None, limit=MAX_SIMILAR):
    """
    Closest substitutes, same sub-category first, then same category, then the
    rest of the recommender's list. Products known not to ship to the shopper are
    left out (no point comparing what they can't buy).
    """
    from recommendation import serving

    candidates = [p for p in serving.you_might_also_like(product.pk, 16) if p.pk != product.pk]
    if not candidates:
        return []
    cand_ids = [p.pk for p in candidates]
    meta, subs = {}, {}
    for pid, sub_id, cat_id in Product.published.filter(pk__in=cand_ids).values_list(
            'pk', 'sub_category_id', 'sub_category__category_id'):
        subs[pid], meta[pid] = sub_id, cat_id
    if country:
        restricted = set(Product.available_in_regions.through.objects
                         .filter(product_id__in=cand_ids).values_list('product_id', flat=True))
        allowed = set(Product.available_in_regions.through.objects
                      .filter(product_id__in=cand_ids, country__code__iexact=country)
                      .values_list('product_id', flat=True))
        cand_ids = [i for i in cand_ids if i not in restricted or i in allowed]
    cand_ids = [i for i in cand_ids if i in meta]
    own_cat = getattr(product.sub_category, 'category_id', None)

    def rank(pid):
        if subs.get(pid) == product.sub_category_id:
            return 0
        if own_cat is not None and meta.get(pid) == own_cat:
            return 1
        return 2

    # Only items from the same category: the recommender tops short lists up with
    # trending products, and a table of unrelated items tells the shopper nothing.
    ordered = sorted(cand_ids, key=lambda pid: (rank(pid), cand_ids.index(pid)))
    return [pid for pid in ordered if rank(pid) < 2][:limit]


def similar_table(product, request):
    others = similar_ids(product, _shopper_country(request))
    if not others:
        return {'products': [], 'rows': [], 'country': _shopper_country(request), 'mixed_categories': False}
    return _table(_load([product.pk] + others), request)
