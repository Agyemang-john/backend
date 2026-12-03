"""
core/home_categories.py
The three category cards on the homepage (sub-categories, brands, departments)
and their titles, chosen the way big marketplaces do it instead of a fixed
"top 4 of all time" under fixed headings:

* Only shoppable: a sub-category / brand / department needs at least one
  published, in-stock product. Catch-all brands ("Others", "Generic") and
  items still on the placeholder picture are left out while there are enough
  real ones.
* Trending, not all-time: products' trending_score (recent views, cart adds
  and sales) summed per group is the main signal; the cumulative
  engagement_score only adds a little weight.
* Rotation: a pool of the best ~16 is sampled by weight, seeded per 3-hour
  slot. Everyone sees the same cards within a slot (the page stays cacheable)
  and they change several times a day.
* Titles follow the content (every title is an i18n key plus values):
    - a live occasion with enough matching sub-categories: "Get ready for
      Christmas", with its sub-categories;
    - otherwise, every other slot spotlights one department: "Trending in
      Beauty", or a style title ("Refresh your wardrobe", "Upgrade your
      tech", "Refresh your space"...), and the brand card follows it ("Top
      brands in Beauty");
    - the remaining slots mix departments ("Trending now"), one per
      department, under a rotating heading.
* Personal (home_cards): what this shopper viewed, has in the cart and bought
  lately decides "Keep shopping for" / "Because you viewed <product>" and
  "Brands for you" / "Brands like <brand>"; the department card then offers
  departments they haven't been browsing.
"""

import math
import random
import re
import time
from collections import defaultdict
from datetime import timedelta

from django.core.cache import cache
from django.db.models import Count, Exists, OuterRef, Q, Sum
from django.utils import timezone

CARD_SIZE = 4
POOL_SIZE = 16
SLOT_SECONDS = 3 * 3600
STATS_TTL = 600
EXPLORE_FLOOR = 0.15        # every pooled item keeps some chance of a turn
TREND_WEIGHT = 0.65
ENGAGEMENT_WEIGHT = 0.35
RECENT_VIEWS = 30
ORDER_DAYS = 60
MIN_OCCASION_SUBS = 3
TITLE_CHARS = 40

# Model defaults (product/models.py): nothing uploaded yet.
PLACEHOLDERS = {'category.jpg', 'subcategory.jpg', 'brand.jpg'}
CATCH_ALL = re.compile(r'^\s*(others?|generic|unbranded|no ?brand|none|n/?a|misc(ellaneous)?|various)\s*$', re.I)

# Department wording, from page_style or the department's name.
_STYLE_WORDS = [
    ('fashion', r'fashion|cloth|apparel|wear\b|shoe|sneaker|dress|jewel|bag'),
    ('electronics', r'electronic|computer|laptop|phone|tablet|\btv\b|camera|audio|gaming|console'),
    ('grocery', r'grocer|food|beverage|drink|snack|pantry|fresh'),
    ('books', r'\bbooks?\b|novel|stationery'),
    ('home', r'\bhome\b|furniture|decor|kitchen|bedding|household|garden|living'),
    ('beauty', r'beauty|skin|fragrance|perfume|makeup|cosmetic|hair|personal care'),
    ('sports', r'sport|fitness|outdoor|gym'),
    ('baby', r'\bbaby\b|kids|toy'),
]
STYLE_TITLES = {
    'fashion': 'home.t.style.fashion', 'electronics': 'home.t.style.electronics',
    'grocery': 'home.t.style.grocery', 'books': 'home.t.style.books', 'home': 'home.t.style.home',
    'beauty': 'home.t.style.beauty', 'sports': 'home.t.style.sports', 'baby': 'home.t.style.baby',
}
DEPT_TITLES = ['home.t.trendingIn', 'home.t.shopDept', 'home.t.popularIn']
MIXED_TITLES = ['home.t.trendingNow', 'home.t.popularNow', 'home.t.shoppersLove']
BRAND_TITLES = ['home.t.discoverBrands', 'home.t.trendingBrands', 'home.t.brandsLoved']
CAT_TITLES = ['home.t.popularCategories', 'home.t.shopByDept', 'home.t.exploreDepts']
KEEP_TITLES = ['home.t.keepShopping', 'home.t.pickUp']


def current_slot(now=None):
    return int((now if now is not None else time.time()) // SLOT_SECONDS)


def _rng(name, slot):
    return random.Random(f'{name}:{slot}')


def _title(key, **values):
    return {'key': key, 'vars': values}


def _short(text):
    text = (text or '').strip()
    return text if len(text) <= TITLE_CHARS else text[:TITLE_CHARS - 1].rstrip() + '…'


# ── Shared, cached numbers ────────────────────────────────────────────────

def _shoppable_products():
    from product.models import Product, Variants
    in_stock_version = Variants.objects.filter(product=OuterRef('pk'), quantity__gt=0)
    return Product.published.filter(Q(total_quantity__gt=0) | Exists(in_stock_version))


def _group_stats():
    """{level: {id: (product_count, heat)}}; 'brand_cat' maps (brand, department)."""
    stats = cache.get('home_cat_stats_v2')
    if stats is not None:
        return stats
    qs = _shoppable_products()
    stats = {}
    for level, field in (('sub', 'sub_category_id'), ('brand', 'brand_id'), ('cat', 'sub_category__category_id')):
        rows = (qs.exclude(**{f'{field}__isnull': True}).order_by()
                .values(field).annotate(n=Count('id'), heat=Sum('trending_score')))
        stats[level] = {r[field]: (r['n'], float(r['heat'] or 0)) for r in rows}
    rows = (qs.exclude(brand_id__isnull=True).exclude(sub_category__category_id__isnull=True).order_by()
            .values('brand_id', 'sub_category__category_id').annotate(n=Count('id')))
    stats['brand_cat'] = {(r['brand_id'], r['sub_category__category_id']): r['n'] for r in rows}
    cache.set('home_cat_stats_v2', stats, STATS_TTL)
    return stats


def _models():
    from product.models import Brand, Category, Sub_Category
    return {'sub': Sub_Category, 'brand': Brand, 'cat': Category}


def _scored(level):
    """[(id, score, parent_category_id)] best first: shoppable, presentable."""
    key = f'home_cat_scored_v2:{level}'
    out = cache.get(key)
    if out is None:
        out = _score(level)
        cache.set(key, out, STATS_TTL)
    return out


def _score(level):
    stats = _group_stats()[level]
    if not stats:
        return []
    model = _models()[level]
    fields = ['id', 'title', 'image', 'engagement_score'] + (['category_id'] if level == 'sub' else [])
    rows = list(model.objects.filter(pk__in=stats.keys()).values(*fields))
    max_heat = max((h for _, h in stats.values()), default=0)
    max_eng = max((r['engagement_score'] or 0 for r in rows), default=0) or 1
    good, weak = [], []
    for r in rows:
        n, heat = stats[r['id']]
        # log damping so one huge catalogue doesn't crowd out the rest
        trend = math.log1p(max(heat, 0)) / math.log1p(max_heat) if max_heat > 0 else 0
        score = TREND_WEIGHT * trend + ENGAGEMENT_WEIGHT * (max(r['engagement_score'] or 0, 0) / max_eng)
        item = (r['id'], score, r.get('category_id'))
        presentable = (r['image'] or '') not in PLACEHOLDERS and r['image'] and not CATCH_ALL.match(r['title'] or '')
        (good if presentable else weak).append(item)
    order = lambda x: (-x[1], x[0])  # noqa: E731
    good.sort(key=order)
    weak.sort(key=order)
    # Placeholders and catch-alls only when there isn't a card's worth of real ones.
    return good + weak if len(good) < CARD_SIZE else good


def _weighted_pick(scored, k, rng, exclude=(), one_per_parent=False):
    """Sample k ids from the top of `scored` without replacement, by weight."""
    pool = [s for s in scored if s[0] not in exclude][:POOL_SIZE]
    picked, parents = [], set()
    for strict in ((True, False) if one_per_parent else (False,)):
        candidates = [s for s in pool if s[0] not in picked]
        while candidates and len(picked) < k:
            if strict:
                candidates = [s for s in candidates if s[2] not in parents]
                if not candidates:
                    break
            weights = [s[1] + EXPLORE_FLOOR for s in candidates]
            choice = rng.choices(candidates, weights=weights, k=1)[0]
            picked.append(choice[0])
            parents.add(choice[2])
            candidates = [s for s in candidates if s[0] != choice[0]]
    return picked


def rotation(level, slot=None, k=CARD_SIZE, exclude=()):
    """This slot's shared mixed pick for one card."""
    slot = current_slot() if slot is None else slot
    return _weighted_pick(_scored(level), k, _rng(level, slot), exclude=exclude, one_per_parent=(level == 'sub'))


def _top_up(level, ids, slot, exclude=()):
    ids = list(dict.fromkeys(ids))[:CARD_SIZE]
    if len(ids) < CARD_SIZE:
        ids += rotation(level, slot, k=CARD_SIZE - len(ids), exclude=set(ids) | set(exclude))
    if len(ids) < CARD_SIZE and exclude:
        # Small catalogue: a full card beats leaving those out.
        ids += rotation(level, slot, k=CARD_SIZE - len(ids), exclude=set(ids))
    return ids


# ── Themes ────────────────────────────────────────────────────────────────

def _style_of(category):
    if getattr(category, 'page_style', '') in STYLE_TITLES:
        return category.page_style
    text = (category.title or '').casefold()
    for style, pattern in _STYLE_WORDS:
        if re.search(pattern, text):
            return style
    return None


def _occasion_theme():
    """
    (occasion title, [sub ids]) for a dated occasion live today, else None.
    Only occasions open to every country: these cards are the same for everyone.
    """
    from product.models import Occasion, OccasionSection, Product
    today = timezone.localdate()
    countries = Q(countries__isnull=True)
    occasions = (Occasion.objects.filter(is_active=True)
                 .filter(Q(start_date__isnull=False) | Q(end_date__isnull=False))   # seasonal, not evergreen
                 .filter(Q(start_date__isnull=True) | Q(start_date__lte=today))
                 .filter(Q(end_date__isnull=True) | Q(end_date__gte=today))
                 .filter(countries).distinct().order_by('position')[:3])
    rank = {s[0]: i for i, s in enumerate(_scored('sub'))}
    for occ in occasions:
        cols = list(OccasionSection.objects.filter(occasion=occ, collection__isnull=False)
                    .values_list('collection_id', flat=True))
        if not cols:
            continue
        from product.models import Sub_Category
        subs = set(Sub_Category.objects.filter(
            Q(auto_collections__in=cols) | Q(collections__in=cols)).values_list('id', flat=True))
        subs |= set(Product.objects.filter(collections__in=cols).exclude(sub_category__isnull=True)
                    .values_list('sub_category_id', flat=True)[:200])
        subs = sorted((s for s in subs if s in rank), key=rank.get)
        if len(subs) >= MIN_OCCASION_SUBS:
            return occ.title, subs
    return None


def _spotlight_department(slot):
    """A department with enough shoppable sub-categories, picked by weight."""
    from product.models import Category
    per_dept = defaultdict(int)
    for _, _, parent in _scored('sub'):
        per_dept[parent] += 1
    eligible = {d for d, n in per_dept.items() if d and n >= CARD_SIZE}
    choices = [s for s in _scored('cat') if s[0] in eligible]
    if not choices:
        return None
    rng = _rng('dept', slot)
    dept_id = rng.choices(choices, weights=[s[1] + EXPLORE_FLOOR for s in choices], k=1)[0][0]
    return Category.objects.filter(pk=dept_id).first()


def _shared_plan(slot):
    """
    Ids and titles for the three cards everyone sees this slot. Worked out once
    per slot and kept for the whole slot, so the server-rendered page and every
    later request agree even when the scores refresh mid-slot.
    """
    key = f'home_plan_v1:{slot}'
    plan = cache.get(key)
    if plan is None:
        plan = _make_shared_plan(slot)
        cache.set(key, plan, SLOT_SECONDS + 3600)
    return {level: (dict(title), list(ids)) for level, (title, ids) in plan.items()}


def _make_shared_plan(slot):
    rng = _rng('titles', slot)
    plan = {}
    occasion = _occasion_theme()
    dept = None if occasion else (_spotlight_department(slot) if slot % 2 == 0 else None)

    if occasion:
        name, subs = occasion
        plan['sub'] = (_title(rng.choice(['home.t.readyFor', 'home.t.shopOccasion']), name=name),
                       _top_up('sub', subs, slot))
    elif dept is not None:
        subs = [s for s in _scored('sub') if s[2] == dept.pk]
        ids = _weighted_pick(subs, CARD_SIZE, _rng('dept-subs', slot))
        style = _style_of(dept)
        key = STYLE_TITLES[style] if style and rng.random() < 0.5 else rng.choice(DEPT_TITLES)
        plan['sub'] = (_title(key, dept=dept.title), ids)
    else:
        plan['sub'] = (_title(rng.choice(MIXED_TITLES)), rotation('sub', slot))

    brands_in_dept = []
    if dept is not None:
        pairs = _group_stats()['brand_cat']
        brands_in_dept = [s for s in _scored('brand') if (s[0], dept.pk) in pairs]
    if len(brands_in_dept) >= CARD_SIZE:
        plan['brand'] = (_title('home.t.topBrandsIn', dept=dept.title),
                         _weighted_pick(brands_in_dept, CARD_SIZE, _rng('dept-brands', slot)))
    else:
        plan['brand'] = (_title(rng.choice(BRAND_TITLES)), rotation('brand', slot))

    plan['cat'] = (_title(rng.choice(CAT_TITLES)),
                   _top_up('cat', [], slot, exclude={dept.pk} if dept is not None else ()))
    return plan


# ── Serialising ───────────────────────────────────────────────────────────

def _serialize(level, ids, request):
    from .serializers import BrandSerializer, PopularCategorySerializer, SubCategorySerializer
    model = _models()[level]
    by_id = {o.pk: o for o in model.objects.filter(pk__in=ids)}
    objs = [by_id[i] for i in ids if i in by_id]
    serializer = {'sub': SubCategorySerializer, 'brand': BrandSerializer, 'cat': PopularCategorySerializer}[level]
    return list(serializer(objs, many=True, context={'request': request}).data)


LIST_NAMES = {'sub': 'subcategories', 'brand': 'brands', 'cat': 'popular_categories'}
CARD_TYPES = {'sub': 'category', 'brand': 'brand', 'cat': 'cp'}


def generic_lists(request, slot=None):
    """
    This slot's shared cards for /api/index/: the same lists as before
    (subcategories, brands, popular_categories) plus card_titles for them.
    """
    plan = _shared_plan(current_slot() if slot is None else slot)
    out = {LIST_NAMES[level]: _serialize(level, ids, request) for level, (_, ids) in plan.items()}
    out['card_titles'] = {LIST_NAMES[level]: title for level, (title, _) in plan.items()}
    return out


# ── Personal ──────────────────────────────────────────────────────────────

def _product_weights(request):
    """{product_id: weight} from recent views, the cart and recent orders."""
    weights = defaultdict(float)
    viewed_weight = {}
    user = request.user if request.user.is_authenticated else None
    if user is not None:
        from product.models import RecentlyViewedProduct
        viewed = list(RecentlyViewedProduct.objects.filter(user=user)
                      .order_by('-viewed_at').values_list('product_id', flat=True)[:RECENT_VIEWS])
    else:
        from product.utils import get_recently_viewed_ids
        try:
            viewed = get_recently_viewed_ids(request, RECENT_VIEWS)
        except Exception:
            viewed = []
    for pos, pid in enumerate(viewed):
        weights[pid] += 1.0 / (1 + 0.15 * pos)      # newer views count more
        viewed_weight[pid] = True
    if user is not None:
        from order.models import CartItem, OrderProduct
        for pid in CartItem.objects.filter(cart__user=user).values_list('product_id', flat=True)[:50]:
            weights[pid] += 3.0
        since = timezone.now() - timedelta(days=ORDER_DAYS)
        for pid in (OrderProduct.objects.filter(order__user=user, order__is_ordered=True,
                                                order__date_created__gte=since)
                    .values_list('product_id', flat=True)[:50]):
            weights[pid] += 1.5
    weights.pop(None, None)
    return weights, set(viewed_weight)


def _affinity(request):
    """Shopper's interests, best first, and the product that most shows each one."""
    from product.models import Product
    weights, viewed = _product_weights(request)
    if not weights:
        return None
    sub, brand, cat = defaultdict(float), defaultdict(float), defaultdict(float)
    top_product, brand_title = {}, {}
    seen_published = False
    for p in Product.published.filter(pk__in=weights.keys()).values(
            'id', 'title', 'sub_category_id', 'brand_id', 'brand__title', 'sub_category__category_id'):
        w = weights[p['id']]
        seen_published = seen_published or p['id'] in viewed
        if p['sub_category_id']:
            sub[p['sub_category_id']] += w
            best = top_product.get(p['sub_category_id'])
            if best is None or w > best[0]:
                top_product[p['sub_category_id']] = (w, p['title'])
        if p['brand_id']:
            brand[p['brand_id']] += w
            brand_title[p['brand_id']] = p['brand__title']
        if p['sub_category__category_id']:
            cat[p['sub_category__category_id']] += w

    def ranked(d):
        return [k for k, _ in sorted(d.items(), key=lambda kv: (-kv[1], kv[0]))]
    return {'sub': ranked(sub), 'brand': ranked(brand), 'cat': ranked(cat),
            'product_title': {k: v[1] for k, v in top_product.items()}, 'brand_title': brand_title,
            'recently_viewed': seen_published}


def home_cards(request, slot=None):
    """
    The three cards for this shopper:
        {"personalized": bool, "recently_viewed": bool,
       "cards": [{"title": {key, vars}, "type", "items"}, ...]}
    title.key is an i18n key with {name}/{dept}/{product}/{brand} values;
    type is the link prefix (/category/, /brand/, /cp/).
    """
    slot = current_slot() if slot is None else slot
    rng = _rng('titles-me', slot)
    plan = _shared_plan(slot)
    aff = _affinity(request)
    stats = _group_stats()
    shoppable = {level: {s[0] for s in _scored(level)} for level in ('sub', 'brand')}
    own_subs = [i for i in (aff or {}).get('sub', []) if i in shoppable['sub']]
    own_brands = [i for i in (aff or {}).get('brand', []) if i in shoppable['brand']]

    if len(own_subs) >= 2:
        plan['sub'] = (_title(rng.choice(KEEP_TITLES)), _top_up('sub', own_subs, slot))
    elif own_subs:
        # One interest: it plus its neighbours in the same department.
        first = own_subs[0]
        parent = next((s[2] for s in _scored('sub') if s[0] == first), None)
        siblings = [s[0] for s in _scored('sub') if s[2] == parent and s[0] != first]
        plan['sub'] = (_title('home.t.becauseViewed', product=_short(aff['product_title'].get(first, ''))),
                       _top_up('sub', [first] + siblings, slot))

    if len(own_brands) >= 2:
        plan['brand'] = (_title('home.t.brandsForYou'), _top_up('brand', own_brands, slot))
    elif own_brands:
        # Brands sold next to the one they like (same departments).
        liked = own_brands[0]
        depts = {d for (b, d) in stats['brand_cat'] if b == liked}
        near = [s[0] for s in _scored('brand') if s[0] != liked
                and any((s[0], d) in stats['brand_cat'] for d in depts)]
        plan['brand'] = (_title('home.t.brandsLike', brand=_short(aff['brand_title'].get(liked, ''))),
                         _top_up('brand', [liked] + near, slot))

    if aff and aff['cat']:
        # Discovery: departments they haven't been browsing.
        plan['cat'] = (_title('home.t.exploreMore'), _top_up('cat', [], slot, exclude=aff['cat'][:3]))

    return {
        'personalized': bool(own_subs or own_brands),
        # Whether the "Recently viewed" card has anything (the storefront
        # remembers both, so the next homepage is drawn right the first time).
        'recently_viewed': bool(aff and aff['recently_viewed']),
        'cards': [{'title': plan[level][0], 'type': CARD_TYPES[level],
                   'items': _serialize(level, plan[level][1], request)}
                  for level in ('sub', 'brand', 'cat')],
    }
