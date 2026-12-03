from product.sourcing import filter_fast_delivery
from product import variations
from django.db import transaction
from django.shortcuts import get_object_or_404
from ads import services as ad_services
from attributes import services as attr_services
from product import info_sections as product_info_sections
from product.page_style import page_style_for
from product import option_filters
from rest_framework.response import Response
from .models import *
from order.models import *
from .serializers import *
from django.db.models import Avg, Count, Q, Max, Min, Prefetch
from address.serializers import AddressSerializer
from django.http import Http404
from django.core.cache import cache
from rest_framework.permissions import AllowAny
from rest_framework import status
from rest_framework.views import APIView
from decimal import Decimal
from order.service import *
from rest_framework.permissions import IsAuthenticated
from django.db.models import F
from rest_framework.pagination import PageNumberPagination

from .utils import (
    get_recently_viewed_products, update_recently_viewed, is_new_view,
    clear_recently_viewed, remove_recently_viewed, buffer_view_count,
    track_view, _get_redis,
)
from .listing import listing_page_size
from .cards import listing_rows
from .search_trends import MAX_TERM_LEN, complete_query, record_search, trending_searches
from address import delivery

from .review_serializers import PublicReviewSerializer  # noqa: E402
from .review_views import visible_reviews  # noqa: E402


class AddProductReviewView(APIView):
    """
    POST /api/v1/product/add-review/  {product, rating, title?, review, media_ids?}

    Older path kept for existing clients; same rules as
    POST /api/v1/product/<id>/reviews/ (product/review_services.py).
    """
    permission_classes = [IsAuthenticated]

    def get_throttles(self):
        from .review_views import ReviewWriteThrottle
        return [ReviewWriteThrottle()]

    def post(self, request, *args, **kwargs):
        from .review_views import ProductReviewListView
        product_id = request.data.get('product')
        if not str(product_id or '').isdigit():
            return Response({'detail': 'Choose a product to review.'}, status=status.HTTP_400_BAD_REQUEST)
        return ProductReviewListView().post(request, int(product_id))


SITEMAP_CACHE_KEY = 'sitemap_data_v2'
SITEMAP_TTL = 3600


def sitemap_data():
    """
    Every public page worth indexing, with when it last really changed.

    Only pages with something to show: published products (one per catalogue
    item: the buy-box offer, the other stores' copies are the same item),
    departments / sub-categories / brands / stores that have such products,
    and live collections. "lastmod" is the newest product change on the page,
    so search engines can trust it (a lastmod that is always "now" gets ignored).
    """
    from django.db.models.functions import Coalesce
    from vendor.models import Vendor as Store

    def iso(value):
        return value.isoformat() if value else None

    lastmod = Coalesce('updated', 'date')
    products = (Product.published.filter(is_buybox_winner=True)
                .exclude(slug='').annotate(lastmod=lastmod))

    def newest_per(field):
        rows = (products.exclude(**{f'{field}__isnull': True}).order_by()
                .values(field).annotate(m=Max('lastmod')))
        return {r[field]: r['m'] for r in rows}

    by_sub = newest_per('sub_category_id')
    by_cat = newest_per('sub_category__category_id')
    by_brand = newest_per('brand_id')
    by_store = newest_per('vendor_id')

    def rows(qs, newest):
        return [{'slug': slug, 'lastmod': iso(newest.get(pk))}
                for pk, slug in qs.filter(pk__in=newest.keys()).exclude(slug__isnull=True)
                .exclude(slug='').values_list('pk', 'slug')]

    stores = Store.objects.filter(is_approved=True, is_suspended=False, shop_paused=False,
                                  inactivity_auto_closed=False)
    return {
        'products': [{'sku': p['sku'], 'slug': p['slug'], 'lastmod': iso(p['lastmod'])}
                     for p in products.order_by('-trending_score').values('sku', 'slug', 'lastmod')],
        'categories': rows(Category.objects.all(), by_cat),
        'sub_categories': rows(Sub_Category.objects.all(), by_sub),
        'brands': rows(Brand.objects.all(), by_brand),
        'vendors': rows(stores, by_store),
        'collections': [{'slug': c.slug, 'lastmod': None}
                        for c in Collection.objects.filter(is_active=True)
                        if c.get_products_qs().filter(pk__in=products.values('pk')).exists()],
    }


class SitemapDataAPIView(APIView):
    """
    GET /api/v1/product/sitemap-data/ for the storefront's sitemap.xml.
    Plain slugs and dates from .values(): serializing every product in full
    was slow enough to time out, and the storefront then served an empty sitemap.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        data = cache.get(SITEMAP_CACHE_KEY)
        if data is None:
            data = sitemap_data()
            cache.set(SITEMAP_CACHE_KEY, data, SITEMAP_TTL)
        return Response(data)
    


from .models import Product, SEARCH_CONFIG
from .serializers import ProductSerializer


def get_cached_product_data(sku: str, slug: str, request):
    """
    Fast cached product detail data — NO related/vendor products
    """
    cache_key = f"product_detail_v4:{sku}:{slug}"
    cached = cache.get(cache_key)

    if cached:
        # The live row (price, stock, version type, store) in one query. Loading
        # only the id here made every field the view touched later cost a query.
        product = get_object_or_404(Product.published.select_related('vendor'), sku=sku, slug=slug)
        return cached, product

    # Main product with optimized prefetching
    product = get_object_or_404(
        Product.published
        .select_related('vendor', 'sub_category__category__main_category', 'sourced_from')
        .prefetch_related(
            Prefetch('p_images', queryset=ProductImages.objects.order_by('id')),
        ),
        sku=sku,
        slug=slug
    )

    # Serialize efficiently
    shared_data = {
        "product": ProductSerializer(product, context={'request': request}).data,
        "p_images": ProductImageSerializer(
            product.p_images.all(), many=True, context={'request': request}
        ).data,
        # Only the most helpful few, for first paint and search engines; the page
        # loads the live, paginated list and summary from product/review_views.py.
        "reviews": PublicReviewSerializer(
            visible_reviews(product.id).order_by('-helpful_count', '-date')[:5],
            many=True, context={'request': request},
        ).data,
        "average_rating": product.avg_rating,
        "review_count": product.review_count,
        # Structured specs (attributes/): [{name, slug, value}] for the specs table.
        "specs": attr_services.specs_for([product.id]).get(product.id, []),
        # Seller-named sections ("Processor", "Ingredients"...): [{title, body}].
        "info_sections": product_info_sections.sections_for(product),
        # grocery / electronics / fashion / books / standard: what the page leads
        # with for this kind of item (product/page_style.py).
        "page_style": page_style_for(product.sub_category),
        "delivery_options": ProductDeliveryOptionSerializer(
            ProductDeliveryOption.objects.filter(product=product).select_related('delivery_option', 'product', 'variant'), many=True
        ).data,
    }

    # Remove price fields — will be added dynamically per currency
    for field in ['price', 'old_price', 'currency']:
        shared_data['product'].pop(field, None)

    # Cache for 30 minutes
    cache.set(cache_key, shared_data, timeout=60 * 60)
    return shared_data, product

def convert_currency(product_data: dict, currency: str, product, variant=None) -> dict:
    """
    Today's prices for the main product and the open version, in `currency`.
    `product` / `variant` are the rows the view already loaded, so no extra queries.
    """
    rates = get_exchange_rates()
    exchange_rate = Decimal(str(rates.get(currency, 1)))

    product_data['product'] = {
        **product_data['product'],
        'price': round(product.price * exchange_rate, 2),
        'old_price': round(product.old_price * exchange_rate, 2) if product.old_price else None,
        'currency': currency,
    }

    variant_info = (product_data.get('variant_data') or {}).get('variant')
    if variant_info and variant is not None and variant_info.get('id') == variant.id:
        variant_info['price'] = round(variant.price * exchange_rate, 2)
        variant_info['currency'] = currency

    return product_data


class ProductDetailAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, sku, slug):
        try:
            variant_id = request.GET.get('variantid')
            currency = request.headers.get('X-Currency', 'GHS')
            
            try:
                shared_data, product = get_cached_product_data(sku, slug, request)
            except Http404:
                # The slug follows the title, so an edited title leaves old
                # links behind. The sku never changes: point them to the
                # current address (the storefront answers with a 308).
                current = (Product.published.filter(sku=sku).exclude(slug=slug)
                           .values_list('slug', flat=True).first())
                body = {"error": "Product not found"}
                if current:
                    body["redirect"] = f"/{sku}/{current}"
                return Response(body, status=status.HTTP_404_NOT_FOUND)

            # Tracking is intentionally omitted here.
            # All view tracking (recently-viewed + analytics) is done client-side via
            # POST /api/v1/product/mark-viewed/ from ProductDetail.tsx useEffect.
            # This prevents Next.js SSR renders, ISR rebuilds, and <Link> prefetch
            # requests from ghost-writing RecentlyViewedProduct rows for products
            # the user never actually visited.

            # Optimize variant queries
            variant = None
            if variant_id:
                variant = Variants.objects.filter(id=variant_id, product=product).first()
            if not variant and product.variant != "None":
                # Open on a version that can be bought, when there is one.
                versions = Variants.objects.filter(product=product).order_by('id')
                variant = versions.filter(quantity__gt=0).first() or versions.first()
            
            stock_quantity = product.get_stock_quantity(variant)
            is_out_of_stock = stock_quantity <= 0

            variant_data = {}
            if product.variant != "None" and variant:
                rate = Decimal(str(get_exchange_rates().get(currency, 1)))
                variants = Variants.objects.filter(product=product).select_related(
                    "size", "color"
                ).prefetch_related("variantimage_set")

                size_variant_ids = (
                    variants.values("size")
                    .annotate(min_id=Min("id"))
                    .values_list("min_id", flat=True)
                )
                size_variants = variants.filter(id__in=size_variant_ids)
                same_size_variants = variants.filter(size_id=variant.size_id).distinct("color_id")

                variant_data = {
                    "variant": VariantSerializer(variant, context={"request": request}).data,
                    "variant_images": VariantImageSerializer(
                        variant.variantimage_set.all(), many=True, context={"request": request}
                    ).data,
                    "colors": VariantSerializer(same_size_variants, many=True, context={"request": request}).data,
                    "sizes": VariantSerializer(size_variants, many=True, context={"request": request}).data,
                    # Any options (Flavour, Scent, Pack size...): one row of choices per option,
                    # each pointing at the variant to open (product/variations.py).
                    "axes": variations.effective_axes(product),
                    "options": variations.selector(
                        product, variant, list(variants.order_by('id')),
                        image_url=lambda v: request.build_absolute_uri(v.image.url) if v.image else None,
                        price_of=lambda v: round(v.price * rate, 2),
                    ),
                }
            
            # A copy per request: the dicts come from the cache layer and must not be changed in place.
            shared_data = {**shared_data, 'variant_data': variant_data}
            shared_data = convert_currency(shared_data, currency, product, variant)

            # Optimize follow check
            is_following = False
            follower_count = 0
            if request.user.is_authenticated:
                is_following = product.vendor.followers.filter(id=request.user.id).exists()
                follower_count = product.vendor.followers.count()

            # Optimize address query
            address = None
            if request.user.is_authenticated:
                address = Address.objects.filter(user=request.user, status=True).first()

            # Optimize cart data retrieval
            cart_data = self._get_cart_data(request, product, variant)

            # Wishlist check
            is_wishlisted = False
            wishlist_item_id = None
            if request.user.is_authenticated:
                wishlist_item = Wishlist.objects.filter(user=request.user, product=product).first()
                is_wishlisted = wishlist_item is not None
                wishlist_item_id = wishlist_item.id if wishlist_item else None

            # Fresh flash sale lookup — never cached, changes every minute.
            # Same rule as cart pricing: variant-specific beats product-wide,
            # sold-out sales don't count.
            active_flash = FlashSale.live_for(product, variant)
            flash_data = FlashSaleSerializer(active_flash, context={'request': request}).data if active_flash else None

            response_data = {
                **shared_data,
                "address": AddressSerializer(address).data if address else None,
                "is_out_of_stock": is_out_of_stock,
                "available_stock": stock_quantity,
                "is_in_cart": cart_data["is_in_cart"],
                "cart_quantity": cart_data["cart_quantity"],
                "cart_item_id": cart_data["cart_item_id"],
                'is_following': is_following,
                'follower_count': follower_count,
                "is_wishlisted": is_wishlisted,
                "wishlist_item_id": wishlist_item_id,
                "active_flash_sale": flash_data,
            }

            # Create the response object
            return Response(response_data, status=status.HTTP_200_OK)

        except Exception as e:
            logger.error(f"Product detail error: {e}", exc_info=True)
            return Response(
                {"error": "Failed to load product data"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
    
    def _get_cart_data(self, request, product, variant):
        cart_data = {
            'is_in_cart': False,
            'cart_quantity': 0,
            'cart_item_id': None
        }
        item_key = f"{product.id}_{variant.id if variant else 'none'}"

        if request.user.is_authenticated:
            try:
                cart = Cart.objects.get(user=request.user)
                cart_item = CartItem.objects.filter(
                    cart=cart, product=product, variant=variant
                ).only('id', 'quantity').first()

                if cart_item:
                    cart_data.update({
                        'is_in_cart': True,
                        'cart_quantity': cart_item.quantity,
                        'cart_item_id': cart_item.id
                    })
            except Cart.DoesNotExist:
                pass
        else:
            guest_cart = request.session.get("guest_cart", {})
            quantity = guest_cart.get(item_key, 0)
            if quantity > 0:
                cart_data.update({
                    'is_in_cart': True,
                    'cart_quantity': quantity
                })

        return cart_data


class MarkProductViewedAPIView(APIView):
    """
    POST /api/v1/product/mark-viewed/
    Body: { "product_id": <int> }

    Called exclusively from the browser (ProductDetail.tsx useEffect) so only
    genuine user page visits are tracked — never SSR renders, ISR rebuilds, or
    Next.js <Link> prefetch requests.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        product_id = request.data.get('product_id')
        if not product_id:
            return Response({'error': 'product_id required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            product = Product.objects.only('id').get(id=product_id, status='published')
        except Product.DoesNotExist:
            return Response({'error': 'Product not found'}, status=status.HTTP_404_NOT_FOUND)

        update_recently_viewed(request, product.id)
        if request.user.is_authenticated:
            try:
                from product.tasks import sync_recently_viewed_db
                sync_recently_viewed_db.delay(request.user.pk, product.id)
            except Exception:
                pass
        track_view(request, product.id)

        return Response({'status': 'ok'}, status=status.HTTP_200_OK)


class ProductAuthStateAPIView(APIView):
    """
    GET /api/v1/product/<sku>/<slug>/auth-state/?variantid=<id>

    Returns cart status, wishlist status and vendor follow state for the
    current user — logged-in OR guest — plus, when logged in, `ship_country`.
    Whether the product ships is worked out by the storefront from the
    product's available_in_regions and the delivery-country cookie
    (address/delivery.py), so no location lookup happens here.

    Called client-side from the browser (ProductDetail.tsx useEffect) so the
    browser automatically sends its session cookie, allowing Django to read
    the guest cart from request.session["guest_cart"] just like any other view.
    The main product endpoint stays cookie-free (ISR cacheable); this lightweight
    endpoint delivers personalised state within ~100ms of page mount.
    """
    permission_classes = [AllowAny]

    def get(self, request, sku, slug):
        product = get_object_or_404(Product, sku=sku, slug=slug, status='published')

        # Resolve the variant so the guest cart key matches what was stored.
        variant_id = request.GET.get('variantid')
        variant = None
        if variant_id:
            variant = Variants.objects.filter(id=variant_id, product=product).first()
        if not variant:
            variant = Variants.objects.filter(product=product).first()

        if request.user.is_authenticated:
            # ── Logged-in user: check DB cart ────────────────────────────────
            cart_data = {'is_in_cart': False, 'cart_quantity': 0, 'cart_item_id': None}
            try:
                cart = Cart.objects.get(user=request.user)
                cart_item = CartItem.objects.filter(
                    cart=cart, product=product, variant=variant
                ).only('id', 'quantity').first()
                if cart_item:
                    cart_data = {
                        'is_in_cart': True,
                        'cart_quantity': cart_item.quantity,
                        'cart_item_id': cart_item.id,
                    }
            except Cart.DoesNotExist:
                pass

            wishlist_item   = Wishlist.objects.filter(user=request.user, product=product).first()
            is_following    = product.vendor.followers.filter(id=request.user.id).exists()
            follower_count  = product.vendor.followers.count()

            from .review_services import eligibility
            review_check = eligibility(request.user, product)

            response = Response({
                **cart_data,
                'is_wishlisted':    wishlist_item is not None,
                'wishlist_item_id': wishlist_item.id if wishlist_item else None,
                'is_following':     is_following,
                'follower_count':   follower_count,
                'has_reviewed':     review_check.reason == 'already_reviewed',
                # Whether to offer the review form: delivered purchase, not yet reviewed.
                'can_review':       review_check.can_review,
            })
            # Country of the default address (None: none saved, the page falls
            # back to geo). Re-syncing the cookie here lets sessions on other
            # devices catch up with an address changed elsewhere.
            response.data['ship_country'] = delivery.sync_cookie(response, request, request.user)
            return response

        else:
            # ── Guest: check session cart (browser sends sessionid cookie) ───
            item_key = f"{product.id}_{variant.id if variant else 'none'}"
            guest_cart = request.session.get("guest_cart", {})
            quantity = guest_cart.get(item_key, 0)

            return Response({
                'is_in_cart':       quantity > 0,
                'cart_quantity':    quantity,
                'cart_item_id':     None,
                'is_wishlisted':    False,
                'wishlist_item_id': None,
                'is_following':     False,
                'follower_count':   product.vendor.followers.count(),
            })


class TrendingSearchesAPIView(APIView):
    """GET → {"trending": [...]} — what shoppers are searching for this week."""
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"trending": trending_searches(12)})


class SearchCompletionsAPIView(APIView):
    """GET ?q= → {"queries": [...]} — popular searches matching what's typed."""
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"queries": complete_query(request.GET.get("q", "")[:MAX_TERM_LEN], 5)})


class SearchSuggestionsAPIView(APIView):
    permission_classes = [AllowAny]   # public
    def get(self, request, *args, **kwargs):
        query = request.GET.get("q", "").strip()

        if not query:
            return Response([], status=status.HTTP_200_OK)

        # 🔑 Use lowercase cache key per query
        cache_key = f"search_suggestions:{query.lower()}"
        cached_data = cache.get(cache_key)

        if cached_data:
            return Response(cached_data, status=status.HTTP_200_OK)

        search_query = SearchQuery(query, search_type="plain", config=SEARCH_CONFIG)

        suggestions_qs = (
            Product.published.filter(is_buybox_winner=True)
            .filter(search_vector=search_query)
            .annotate(rank=SearchRank(F("search_vector"), search_query))
            .select_related("sub_category")
            .order_by("-rank", "title")[:10]
        )

        suggestions = [
            {
                "title": product.title,
                "price": product.price,
                "sku": product.sku,
                "slug": product.slug,
                "thumbnail": request.build_absolute_uri(product.image.url)
                if product.image
                else None,
                "category": product.sub_category.title if product.sub_category else "Uncategorized",
            }
            for product in suggestions_qs
        ]

        cache.set(cache_key, suggestions, timeout=600)

        return Response(suggestions, status=status.HTTP_200_OK)


def _facet_key(request, prefix):
    """Cache key for facet counts: every filter, minus paging and sorting."""
    params = request.GET.copy()
    for k in ('page', 'sort', 'page_size'):
        params.pop(k, None)
    return f"{prefix}:{hashlib.md5(params.urlencode().encode()).hexdigest()}"


class CategoryProductListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug):
        # ── Category (cached 1 h) ──────────────────────────────────────────────
        cache_key = f"category:{slug}"
        category = cache.get(cache_key)
        if not category:
            category = Sub_Category.objects.filter(slug=slug).first()
            if not category:
                return Response({"detail": "Category not found"}, status=404)
            cache.set(cache_key, category, 3600)

        # Track subcategory page visit — deduped per visitor per 24 h, non-blocking.
        # Buffers into Redis; flush_subcategory_view_counts() drains to DB every 3 min.
        from product.utils import track_subcategory_view
        track_subcategory_view(request, category.id)

        # ── Currency ───────────────────────────────────────────────────────────
        currency = request.headers.get('X-Currency', 'GHS')
        rates = get_exchange_rates()
        exchange_rate = Decimal(str(rates.get(currency, 1)))

        # ── Parse filters ──────────────────────────────────────────────────────
        try:
            active_colors  = [int(i) for i in request.GET.getlist('color')  if i.isdigit()]
            active_sizes   = [int(i) for i in request.GET.getlist('size')   if i.isdigit()]
            active_brands  = [int(i) for i in request.GET.getlist('brand')  if i.isdigit()]
            active_vendors = [int(i) for i in request.GET.getlist('vendor') if i.isdigit()]
            active_ratings = [int(i) for i in request.GET.getlist('rating') if i.isdigit()]
            min_price = Decimal(request.GET['from']) if request.GET.get('from') else None
            max_price = Decimal(request.GET['to'])   if request.GET.get('to')   else None
            page = max(1, int(request.GET.get('page', 1)))
        except (ValueError, TypeError):
            return Response({"detail": "Invalid filter parameters"}, status=400)

        sort = request.GET.get('sort', 'featured')
        _sort_map = {
            'trending':   '-trending_score',
            'price_asc':  'price',
            'price_desc': '-price',
            'rating':     '-avg_rating',
            'newest':     '-date',
            'oldest':     'date',
        }

        # ── Unfiltered price range for slider bounds (cached 1 h) ─────────────
        price_range_key = f"price_range:{slug}"
        unfiltered_price_range = cache.get(price_range_key)
        if not unfiltered_price_range:
            unfiltered_price_range = Product.published.filter(
                sub_category=category
            ).aggregate(min_price_unfiltered=Min('price'), max_price_unfiltered=Max('price'))
            cache.set(price_range_key, unfiltered_price_range, 3600)

        min_price_unfiltered = unfiltered_price_range.get('min_price_unfiltered') or Decimal('0')
        max_price_unfiltered = unfiltered_price_range.get('max_price_unfiltered') or Decimal('0')

        # ── Base queryset (no annotations — uses stored avg_rating/review_count) ─
        # One card per item: only each CatalogItem's featured offer (catalog/buybox.py).
        base_qs = Product.published.filter(
            sub_category=category, is_buybox_winner=True,
        ).select_related('brand', 'vendor', 'sub_category')

        # ── Apply filters (subquery for variants — no JOIN/DISTINCT) ───────────
        filtered_qs = base_qs

        if active_colors:
            filtered_qs = filtered_qs.filter(
                id__in=Variants.objects.filter(color_id__in=active_colors).values('product_id')
            )
        if active_sizes:
            filtered_qs = filtered_qs.filter(
                id__in=Variants.objects.filter(size_id__in=active_sizes).values('product_id')
            )
        if active_brands:
            filtered_qs = filtered_qs.filter(brand_id__in=active_brands)
        if active_vendors:
            filtered_qs = filtered_qs.filter(vendor_id__in=active_vendors)
        if min_price is not None:
            filtered_qs = filtered_qs.filter(price__gte=min_price / exchange_rate)
        if max_price is not None:
            filtered_qs = filtered_qs.filter(price__lte=max_price / exchange_rate)
        if active_ratings:
            filtered_qs = filtered_qs.filter(avg_rating__gte=min(active_ratings))
        filtered_qs = filter_fast_delivery(filtered_qs, request)

        # ── Variant options (Flavour, Scent, seller-named…): ?o_<key>=... ─────
        option_active = option_filters.parse(request.GET)
        standard_qs = filtered_qs
        filtered_qs = option_filters.apply(standard_qs, option_active)

        # ── Structured attributes (attributes/): ?a_<slug>=... filters + counts ─
        attr_defs = attr_services.definitions_for(category)
        attr_active = attr_services.parse_filters(request.GET, attr_defs)
        pre_attr_qs = filtered_qs
        filtered_qs = attr_services.apply_filters(filtered_qs, attr_active)

        # 'featured' and any unknown value → trending score (most engaging first)
        filtered_qs = filtered_qs.order_by(_sort_map.get(sort, '-trending_score'))

        # ── Filtered price range + total in one query ─────────────────────────
        price_range = filtered_qs.aggregate(
            total=Count('id'), min_price=Min('price'), max_price=Max('price'),
        )

        # ── Pagination ─────────────────────────────────────────────────────────
        PAGE_SIZE = listing_page_size(request.GET)
        total_items = price_range['total']
        total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, total_pages)
        paged_products = list(filtered_qs[(page - 1) * PAGE_SIZE: page * PAGE_SIZE])

        # ── Serialize (lightweight — no reviews, no recursive VariantSerializer) ─
        products_with_details = listing_rows(paged_products, request)

        # Counts reflect the other filters too, so the cache key carries them
        # (minus paging/sorting, which don't change counts).
        facet_params = request.GET.copy()
        for k in ('page', 'sort', 'page_size'):
            facet_params.pop(k, None)
        attribute_facets = attr_services.facets(
            pre_attr_qs.select_related(None).prefetch_related(None), attr_defs, attr_active,
            cache_key=f"{slug}:{hashlib.md5(facet_params.urlencode().encode()).hexdigest()}",
        )
        option_facets = option_filters.facets(
            attr_services.apply_filters(standard_qs, attr_active).select_related(None), option_active,
            cache_key=_facet_key(request, f"category:{slug}"),
        )

        # ── Sidebar filter options (cached 1 h, from unfiltered base) ──────────
        filter_cache_key = f"filters:{slug}"
        filter_options = cache.get(filter_cache_key)
        if not filter_options:
            base_ids = base_qs.values('id')
            filter_options = {
                "colors":  list(Color.objects.filter(variants__product_id__in=base_ids).distinct().values('id', 'name', 'code')),
                "sizes":   list(Size.objects.filter(variants__product_id__in=base_ids).distinct().values('id', 'name')),
                "brands":  list(Brand.objects.filter(product__id__in=base_ids).distinct().values('id', 'title')),
                "vendors": list(Vendor.objects.filter(product__id__in=base_ids).distinct().values('id', 'name')),
            }
            cache.set(filter_cache_key, filter_options, 3600)

        def build_url(page_num):
            if page_num < 1 or page_num > total_pages or total_items == 0:
                return None
            params = request.GET.copy()
            params['page'] = page_num
            return f"/api/v1/product/category/{slug}/?{params.urlencode()}"

        return Response({
            **filter_options,
            # Category specs, then variant options, in one list for the filter drawer.
            "attributes": attribute_facets + option_facets,
            "category": SubCategorySerializer(category).data,
            "products_with_details": products_with_details,
            # Sponsored products (ads/): first page only, shown above the results, and
            # only ones the shopper's filters would show (price, brand, colour...).
            "sponsored": ad_services.sponsored(request, 'category', sub_category_id=category.id,
                                               within=filtered_qs) if page == 1 else [],
            "min_price": round((price_range['min_price'] or min_price_unfiltered) * exchange_rate, 2),
            "max_price": round((price_range['max_price'] or max_price_unfiltered) * exchange_rate, 2),
            "min_price_unfiltered": round(min_price_unfiltered * exchange_rate, 2),
            "max_price_unfiltered": round(max_price_unfiltered * exchange_rate, 2),
            "default_max_price": round(Decimal('10000') * exchange_rate, 2),
            "currency": currency,
            "next": build_url(page + 1),
            "previous": build_url(page - 1) if page > 1 else None,
            "total": total_items,
            "current_page": page,
            "total_pages": total_pages,
            "page_size": PAGE_SIZE,
        })

class BrandProductListView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, slug):
        # ── Currency ───────────────────────────────────────────────────────────
        currency = request.headers.get("X-Currency", "GHS")
        exchange_rate = Decimal(str(get_exchange_rates().get(currency, 1)))

        # ── Brand (cached 1 h) ─────────────────────────────────────────────────
        brand_cache_key = f"brand:{slug}"
        brand = cache.get(brand_cache_key)
        if not brand:
            brand = Brand.objects.filter(slug=slug).first()
            if not brand:
                return Response({"detail": "Brand not found"}, status=404)
            cache.set(brand_cache_key, brand, 3600)

        # Track brand page visit — deduped per visitor per 24 h, non-blocking.
        # Buffers into Redis; flush_brand_view_counts() drains to DB every 3 min.
        from product.utils import track_brand_view
        track_brand_view(request, brand.id)

        # ── Parse filters ──────────────────────────────────────────────────────
        try:
            active_colors  = [int(i) for i in request.GET.getlist("color")  if i.isdigit()]
            active_sizes   = [int(i) for i in request.GET.getlist("size")   if i.isdigit()]
            active_vendors = [int(i) for i in request.GET.getlist("vendor") if i.isdigit()]
            active_ratings = [int(i) for i in request.GET.getlist("rating") if i.isdigit()]
            min_price = Decimal(request.GET["from"]) if request.GET.get("from") else None
            max_price = Decimal(request.GET["to"])   if request.GET.get("to")   else None
            page = max(1, int(request.GET.get("page", 1)))
        except (ValueError, TypeError):
            return Response({"detail": "Invalid filters"}, status=400)

        sort = request.GET.get('sort', 'featured')
        _sort_map = {
            'trending':   '-trending_score',
            'price_asc':  'price',
            'price_desc': '-price',
            'rating':     '-avg_rating',
            'newest':     '-date',
            'oldest':     'date',
        }

        # ── Base queryset (uses stored avg_rating — no Avg JOIN) ───────────────
        base_qs = Product.published.filter(
            brand=brand, is_buybox_winner=True,
        ).select_related("vendor", "brand", "sub_category")

        # ── Unfiltered price range for slider bounds (cached 1 h) ─────────────
        price_range_key = f"brand_price_range:{slug}"
        unfiltered_pr = cache.get(price_range_key)
        if not unfiltered_pr:
            unfiltered_pr = base_qs.aggregate(
                min_price_unfiltered=Min("price"),
                max_price_unfiltered=Max("price"),
            )
            cache.set(price_range_key, unfiltered_pr, 3600)

        min_price_unfiltered = unfiltered_pr["min_price_unfiltered"] or Decimal('0')
        max_price_unfiltered = unfiltered_pr["max_price_unfiltered"] or Decimal('0')

        # ── Apply filters (subquery for variants — no JOIN/DISTINCT) ───────────
        filtered_qs = base_qs

        if active_colors:
            filtered_qs = filtered_qs.filter(
                id__in=Variants.objects.filter(color_id__in=active_colors).values('product_id')
            )
        if active_sizes:
            filtered_qs = filtered_qs.filter(
                id__in=Variants.objects.filter(size_id__in=active_sizes).values('product_id')
            )
        if active_vendors:
            filtered_qs = filtered_qs.filter(vendor_id__in=active_vendors)
        if min_price is not None:
            filtered_qs = filtered_qs.filter(price__gte=min_price / exchange_rate)
        if max_price is not None:
            filtered_qs = filtered_qs.filter(price__lte=max_price / exchange_rate)
        if active_ratings:
            filtered_qs = filtered_qs.filter(avg_rating__gte=min(active_ratings))
        filtered_qs = filter_fast_delivery(filtered_qs, request)

        # Variant options (Flavour, Scent, seller-named…): ?o_<key>=...
        option_active = option_filters.parse(request.GET)
        option_facets = option_filters.facets(filtered_qs.select_related(None), option_active,
                                              cache_key=_facet_key(request, f"brand:{slug}"))
        filtered_qs = option_filters.apply(filtered_qs, option_active)

        # 'featured' and any unknown value → trending score
        filtered_qs = filtered_qs.order_by(_sort_map.get(sort, '-trending_score'))

        # ── Filtered price range + total in one query ─────────────────────────
        filtered_bounds = filtered_qs.aggregate(
            total=Count('id'), min_price=Min('price'), max_price=Max('price'),
        )

        # ── Pagination ─────────────────────────────────────────────────────────
        PAGE_SIZE = listing_page_size(request.GET)
        total_items = filtered_bounds['total']
        total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, total_pages)
        paged_products = list(filtered_qs[(page - 1) * PAGE_SIZE: page * PAGE_SIZE])

        # ── Serialize (lightweight) ────────────────────────────────────────────
        products_with_details = listing_rows(paged_products, request)

        # ── Sidebar filter options (cached 1 h, from unfiltered base) ──────────
        brand_filter_cache_key = f"brand_filters:{slug}"
        brand_filter_options = cache.get(brand_filter_cache_key)
        if not brand_filter_options:
            base_ids = base_qs.values('id')
            brand_filter_options = {
                "colors":  list(Color.objects.filter(variants__product_id__in=base_ids).distinct().values('id', 'name', 'code')),
                "sizes":   list(Size.objects.filter(variants__product_id__in=base_ids).distinct().values('id', 'name')),
                "vendors": list(Vendor.objects.filter(product__id__in=base_ids).distinct().values('id', 'name')),
            }
            cache.set(brand_filter_cache_key, brand_filter_options, 3600)

        def build_url(page_num):
            if page_num < 1 or page_num > total_pages or total_items == 0:
                return None
            params = request.GET.copy()
            params['page'] = page_num
            return f"/api/v1/product/brand/{slug}/?{params.urlencode()}"

        return Response({
            **brand_filter_options,
            "brand": BrandSerializer(brand).data,
            "attributes": option_facets,
            "products_with_details": products_with_details,
            # Sponsored products from this brand (ads/), first page only, above the results.
            # Only ones the shopper's filters would show.
            "sponsored": ad_services.sponsored(request, 'brand', scope=Q(brand_id=brand.id), scope_key=str(brand.id),
                                               within=filtered_qs) if page == 1 else [],
            "min_price": round((filtered_bounds["min_price"] or min_price_unfiltered) * exchange_rate, 2),
            "max_price": round((filtered_bounds["max_price"] or max_price_unfiltered) * exchange_rate, 2),
            "min_price_unfiltered": round(min_price_unfiltered * exchange_rate, 2),
            "max_price_unfiltered": round(max_price_unfiltered * exchange_rate, 2),
            "default_max_price": round(Decimal('10000') * exchange_rate, 2),
            "currency": currency,
            "next": build_url(page + 1),
            "previous": build_url(page - 1) if page > 1 else None,
            "total": total_items,
            "total_pages": total_pages,
            "current_page": page,
            "page_size": PAGE_SIZE,
        })

# from elasticsearch8 import Elasticsearch

import hashlib
import logging

# Configure logging
logger = logging.getLogger(__name__)
from django.contrib.postgres.search import SearchQuery, SearchRank

class ProductSearchAPIView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, format=None):
        query = (request.GET.get('q') or '').strip()
        sort  = request.GET.get('sort', 'relevance')

        if not query:
            return Response({
                "products_with_details": [], "total": 0,
                "min_price": 0, "max_price": 0,
                "min_price_unfiltered": 0, "max_price_unfiltered": 0,
                "colors": [], "sizes": [], "brands": [], "vendors": [], "categories": [], "attributes": [],
            })

        # ── Currency ───────────────────────────────────────────────────────────
        currency = request.headers.get('X-Currency', 'GHS')
        rates = get_exchange_rates()
        exchange_rate = Decimal(str(rates.get(currency, 1)))

        # ── Parse filters ──────────────────────────────────────────────────────
        try:
            active_colors  = [int(i) for i in request.GET.getlist('color')  if i.isdigit()]
            active_sizes   = [int(i) for i in request.GET.getlist('size')   if i.isdigit()]
            active_brands  = [int(i) for i in request.GET.getlist('brand')  if i.isdigit()]
            active_vendors = [int(i) for i in request.GET.getlist('vendor') if i.isdigit()]
            active_ratings = [int(i) for i in request.GET.getlist('rating') if i.isdigit()]
            min_price = Decimal(request.GET['from']) if request.GET.get('from') else None
            max_price = Decimal(request.GET['to'])   if request.GET.get('to')   else None
            page = max(1, int(request.GET.get('page', 1)))
        except (ValueError, TypeError):
            return Response({"detail": "Invalid filter parameters"}, status=400)

        # ── Build base search queryset using stored search_vector (GIN index) ──
        search_query = SearchQuery(query, config=SEARCH_CONFIG)
        base_qs = (
            Product.published
            .filter(search_vector=search_query, is_buybox_winner=True)
            .annotate(rank=SearchRank('search_vector', search_query))
            .select_related("brand", "vendor", "sub_category")
            
        )

        # ── Unfiltered price range + filter options (cached 10 min per query) ──
        # Both depend only on q, but each re-runs the full-text match; without
        # this, every page/filter/sort change repeated six search queries.
        facets_key = f"search_facets:{hashlib.md5(query.lower().encode()).hexdigest()}"
        facets = cache.get(facets_key)
        if facets is None:
            base_ids = base_qs.values('id')
            facets = {
                "price_range": base_qs.aggregate(
                    min_price_unfiltered=Min('price'),
                    max_price_unfiltered=Max('price'),
                ),
                "colors":     list(Color.objects.filter(variants__product_id__in=base_ids).distinct().values('id', 'name', 'code')),
                "sizes":      list(Size.objects.filter(variants__product_id__in=base_ids).distinct().values('id', 'name')),
                "vendors":    list(Vendor.objects.filter(product__id__in=base_ids).distinct().values('id', 'name', 'slug')),
                "brands":     list(Brand.objects.filter(product__id__in=base_ids).distinct().values('id', 'title', 'slug')),
                "categories": list(Sub_Category.objects.filter(product__id__in=base_ids).distinct().values('id', 'title', 'slug')),
            }
            cache.set(facets_key, facets, 600)

        unfiltered_pr = facets["price_range"]
        min_price_unfiltered = unfiltered_pr['min_price_unfiltered'] or Decimal('0')
        max_price_unfiltered = unfiltered_pr['max_price_unfiltered'] or Decimal('0')

        # ── Apply filters (subquery for variants — no JOIN/DISTINCT) ───────────
        def apply_filters(qs, with_options=True):
            if active_colors:
                qs = qs.filter(id__in=Variants.objects.filter(color_id__in=active_colors).values('product_id'))
            if active_sizes:
                qs = qs.filter(id__in=Variants.objects.filter(size_id__in=active_sizes).values('product_id'))
            if active_brands:
                qs = qs.filter(brand_id__in=active_brands)
            if active_vendors:
                qs = qs.filter(vendor_id__in=active_vendors)
            if min_price is not None:
                qs = qs.filter(price__gte=min_price / exchange_rate)
            if max_price is not None:
                qs = qs.filter(price__lte=max_price / exchange_rate)
            if active_ratings:
                qs = qs.filter(avg_rating__gte=min(active_ratings))
            qs = filter_fast_delivery(qs, request)
            return option_filters.apply(qs, option_active) if with_options else qs

        # Variant options (Flavour, Scent, seller-named…): ?o_<key>=...
        option_active = option_filters.parse(request.GET)
        filtered_qs = apply_filters(base_qs)

        # ── Sort ───────────────────────────────────────────────────────────────
        _sort_map = {
            'trending':   '-trending_score',
            'price_asc':  'price',
            'price_desc': '-price',
            'rating':     '-avg_rating',
            'newest':     '-date',
            'oldest':     'date',
        }
        if sort in _sort_map:
            filtered_qs = filtered_qs.order_by(_sort_map[sort])
        else:
            # 'relevance' (default): search rank first, trending score as tiebreaker
            filtered_qs = filtered_qs.order_by('-rank', '-trending_score')

        # ── Filtered price range + total in one query ─────────────────────────
        price_range = filtered_qs.aggregate(
            total=Count('id'), min_price=Min('price'), max_price=Max('price'),
        )

        # ── Pagination ─────────────────────────────────────────────────────────
        PAGE_SIZE = listing_page_size(request.GET)
        total_items = price_range['total']
        total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
        page = min(page, total_pages)
        paged_products = list(filtered_qs[(page - 1) * PAGE_SIZE: page * PAGE_SIZE])

        # ── Serialize (lightweight) ────────────────────────────────────────────
        products_with_details = listing_rows(paged_products, request)

        # Feeds the search bar's trending / popular searches. Page 1 only;
        # counted once per shopper per term per day, and only if it found anything.
        if page == 1:
            record_search(request, query, total_items or len(facets["vendors"]))

        # Counted without the option filters themselves (facets() applies them per group).
        option_facets = option_filters.facets(apply_filters(base_qs, with_options=False).select_related(None), option_active,
                                              cache_key=_facet_key(request, "search"))

        def build_url(page_num):
            if page_num < 1 or page_num > total_pages or total_items == 0:
                return None
            params = request.GET.copy()
            params['page'] = page_num
            return f"/api/v1/product/search/?{params.urlencode()}"

        return Response({
            "colors":     facets["colors"],
            "sizes":      facets["sizes"],
            "vendors":    facets["vendors"],
            "brands":     facets["brands"],
            "categories": facets["categories"],
            "attributes": option_facets,
            "products_with_details": products_with_details,
            # Keyword ads needn't match the text search, but must fit the shopper's
            # filters (price, brand, colour...): the same filters, minus the text match.
            "sponsored": ad_services.sponsored(request, 'search', query=query,
                                               within=apply_filters(Product.objects.all()))
                         if page == 1 else [],
            "min_price": round((price_range['min_price'] or min_price_unfiltered) * exchange_rate, 2),
            "max_price": round((price_range['max_price'] or max_price_unfiltered) * exchange_rate, 2),
            "min_price_unfiltered": round(min_price_unfiltered * exchange_rate, 2),
            "max_price_unfiltered": round(max_price_unfiltered * exchange_rate, 2),
            "default_max_price": round(Decimal('10000') * exchange_rate, 2),
            "currency": currency,
            "next": build_url(page + 1),
            "previous": build_url(page - 1) if page > 1 else None,
            "total": total_items,
            "total_pages": total_pages,
            "current_page": page,
            "page_size": PAGE_SIZE,
        })
         

class RecentlyViewedProducts(APIView):
    permission_classes = [AllowAny]   # public
    def get(self, request):
        import math

        try:
            page      = max(1, int(request.GET.get('page', 1)))
            page_size = min(max(1, int(request.GET.get('page_size', 12))), 48)
        except (ValueError, TypeError):
            page, page_size = 1, 12

        if request.user.is_authenticated:
            from product.models import RecentlyViewedProduct
            rvp_qs = (
                RecentlyViewedProduct.objects
                .filter(user=request.user, product__status='published')
                .select_related('product')
                .order_by('-viewed_at')
            )
            total    = rvp_qs.count()
            offset   = (page - 1) * page_size
            products = [rv.product for rv in rvp_qs[offset:offset + page_size]]
        else:
            # Redis-backed for guests — load enough for pagination
            all_products = list(get_recently_viewed_products(request, limit=200))
            total    = len(all_products)
            offset   = (page - 1) * page_size
            products = all_products[offset:offset + page_size]

        total_pages = max(1, math.ceil(total / page_size))

        serializer = LightProductSerializer(products, many=True, context={'request': request})
        return Response({
            'results':     serializer.data,
            'count':       total,
            'page':        page,
            'page_size':   page_size,
            'total_pages': total_pages,
        })


class ClearRecentlyViewed(APIView):
    permission_classes = [AllowAny]   # public
    http_method_names = ['post']

    def post(self, request):
        clear_recently_viewed(request)          # Redis
        if request.user.is_authenticated:
            from product.models import RecentlyViewedProduct
            RecentlyViewedProduct.objects.filter(user=request.user).delete()
        return Response({"message": "Recently viewed cleared"}, status=status.HTTP_200_OK)


class RemoveRecentlyViewedItem(APIView):
    permission_classes = [AllowAny]   # public
    http_method_names = ['post']

    def post(self, request):
        product_id = request.data.get('product_id')
        if not product_id:
            return Response({"error": "product_id required"}, status=status.HTTP_400_BAD_REQUEST)
        pid = int(product_id)
        remove_recently_viewed(request, pid)    # Redis
        if request.user.is_authenticated:
            from product.models import RecentlyViewedProduct
            RecentlyViewedProduct.objects.filter(user=request.user, product_id=pid).delete()
        return Response({"message": "Item removed", "removed": str(product_id)})


class SyncRecentlyViewedView(APIView):
    """
    Called once after login to merge the guest's localStorage list into the
    backend. Accepts a list of product IDs (newest first, max 20).
    Redis rate-limit: one sync per user per 5 minutes.
    """
    permission_classes = [IsAuthenticated]
    http_method_names = ['post']

    def post(self, request):
        product_ids = request.data.get('product_ids', [])
        if not isinstance(product_ids, list):
            return Response({"error": "product_ids must be a list"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            product_ids = [int(pid) for pid in product_ids[:20]]
        except (ValueError, TypeError):
            return Response({"error": "Invalid product_ids"}, status=status.HTTP_400_BAD_REQUEST)

        # Rate-limit: one sync per user per 5 minutes
        conn = _get_redis()
        if conn:
            rate_key = f"rvp:sync:{request.user.pk}"
            if not conn.set(rate_key, 1, nx=True, ex=300):
                return Response({"message": "Already synced recently, try again in 5 minutes"}, status=status.HTTP_429_TOO_MANY_REQUESTS)

        # Process oldest-first so newest ends up at front of the Redis list
        for pid in reversed(product_ids):
            update_recently_viewed(request, pid)

        # Upsert DB records for cross-device access
        from product.tasks import sync_recently_viewed_db
        for pid in product_ids:
            sync_recently_viewed_db.delay(request.user.pk, pid)

        return Response({"synced": len(product_ids)})


class OccasionListAPIView(APIView):
    """
    Returns all active occasions (within date range) with their sections
    and 4 preview products per section. Cached 30 min.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        from django.db.models import Q as Qm
        from product.curation import OCCASIONS_CACHE_VERSION_KEY
        from product.regions import storefront_country
        today = timezone.now().date()
        country = storefront_country(request)
        # The curator bumps the version after each run so new cards show at once.
        version = cache.get(OCCASIONS_CACHE_VERSION_KEY, 0)
        cache_key = f'occasions_list_{version}_{country}_{request.headers.get("X-Currency","GHS")}'
        cached = cache.get(cache_key)
        if cached:
            return Response(cached)

        qs = Occasion.objects.filter(is_active=True).filter(
            Qm(start_date__isnull=True) | Qm(start_date__lte=today)
        ).filter(
            Qm(end_date__isnull=True) | Qm(end_date__gte=today)
        ).filter(
            Qm(countries__isnull=True) | Qm(countries__code__iexact=country)
        ).distinct().prefetch_related(
            Prefetch(
                'sections',
                queryset=OccasionSection.objects.select_related('collection').order_by('position')
            )
        )
        data = OccasionSerializer(qs, many=True, context={'request': request, 'country': country}).data
        cache.set(cache_key, data, 60 * 30)
        return Response(data)


class CollectionAPIView(APIView):
    """
    Returns a marketing collection (Back to School, Christmas, etc.) with its
    products and sidebar filter options.  Mirrors the CategoryProductListView
    response shape so the frontend can reuse the same product grid + sidebar.
    """
    permission_classes = [AllowAny]

    def get(self, request, slug):
        collection = get_object_or_404(Collection, slug=slug, is_active=True)

        currency = request.headers.get('X-Currency', 'GHS')
        rates = get_exchange_rates()
        exchange_rate = Decimal(str(rates.get(currency, 1)))

        # Parse query params
        page = max(1, int(request.GET.get('page', 1) or 1))
        active_colors  = [int(v) for v in request.GET.getlist('color')  if v.isdigit()]
        active_sizes   = [int(v) for v in request.GET.getlist('size')   if v.isdigit()]
        active_brands  = [int(v) for v in request.GET.getlist('brand')  if v.isdigit()]
        active_vendors = [int(v) for v in request.GET.getlist('vendor') if v.isdigit()]
        active_ratings = [int(v) for v in request.GET.getlist('rating') if v.isdigit()]
        raw_from = request.GET.get('from')
        raw_to   = request.GET.get('to')
        min_price = Decimal(str(raw_from)) if raw_from else None
        max_price = Decimal(str(raw_to))   if raw_to   else None

        from product.regions import available_in, storefront_country
        country = storefront_country(request)
        base_qs = available_in(collection.get_products_qs(), country).select_related(
            'vendor', 'brand', 'sub_category'
        )
        # No .only(): the card serializer reads ~15 columns, and each deferred one
        # is a query per product.

        filtered = base_qs

        if active_colors:
            filtered = filtered.filter(
                id__in=Variants.objects.filter(color_id__in=active_colors).values('product_id')
            )
        if active_sizes:
            filtered = filtered.filter(
                id__in=Variants.objects.filter(size_id__in=active_sizes).values('product_id')
            )
        if active_brands:
            filtered = filtered.filter(brand_id__in=active_brands)
        if active_vendors:
            filtered = filtered.filter(vendor_id__in=active_vendors)
        if min_price is not None:
            filtered = filtered.filter(price__gte=min_price / exchange_rate)
        if max_price is not None:
            filtered = filtered.filter(price__lte=max_price / exchange_rate)
        if active_ratings:
            filtered = filtered.filter(avg_rating__gte=min(active_ratings))
        filtered = filter_fast_delivery(filtered, request)

        # Variant options (Flavour, Scent, seller-named…): ?o_<key>=...
        option_active = option_filters.parse(request.GET)
        option_facets = option_filters.facets(filtered.select_related(None), option_active,
                                              cache_key=_facet_key(request, f"collection:{slug}:{country}"))
        filtered = option_filters.apply(filtered, option_active)

        sort = request.GET.get('sort', 'featured')
        _sort_map = {'price_asc': 'price', 'price_desc': '-price', 'rating': '-avg_rating', 'newest': '-date'}
        if not (sort == 'featured' and collection.filter_type == 'auto'):  # keep the curator's ranking
            filtered = filtered.order_by(_sort_map.get(sort, '-date'))

        PAGE_SIZE = listing_page_size(request.GET)
        total_items = filtered.count()
        total_pages = max(1, (total_items + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(1, min(page, total_pages))
        paged = list(filtered[(page - 1) * PAGE_SIZE: page * PAGE_SIZE])

        products_with_details = listing_rows(paged, request)

        # Sidebar filter options from the unfiltered base
        # Per country (the product set differs) and per curation (auto collections change overnight).
        curated = int(collection.last_curated_at.timestamp()) if collection.last_curated_at else 0
        filter_cache_key = f"collection_filters:{slug}:{country}:{curated}"
        filter_options = cache.get(filter_cache_key)
        if not filter_options:
            sizes   = list(Size.objects.filter(variants__product__in=base_qs).distinct().values('id', 'name'))
            colors  = list(Color.objects.filter(variants__product__in=base_qs).distinct().values('id', 'name', 'code'))
            brands  = list(Brand.objects.filter(product__in=base_qs).distinct().values('id', 'title', 'slug'))
            vendors = list(Vendor.objects.filter(product__in=base_qs).distinct().values('id', 'name', 'slug'))
            filter_options = {'sizes': sizes, 'colors': colors, 'brands': brands, 'vendors': vendors}
            cache.set(filter_cache_key, filter_options, timeout=3600)

        price_agg = base_qs.aggregate(min_price=Min('price'), max_price=Max('price'))

        def build_url(page_num):
            params = request.GET.copy()
            params['page'] = page_num
            return request.build_absolute_uri(f"/api/v1/product/collection/{slug}/?{params.urlencode()}")

        next_url = build_url(page + 1) if page < total_pages else None
        prev_url = build_url(page - 1) if page > 1 else None

        return Response({
            'collection': CollectionSerializer(collection, context={'request': request}).data,
            'products_with_details': products_with_details,
            # Sponsored products from this collection (ads/), first page only, above the results.
            # Only ones the shopper's filters would show.
            'sponsored': ad_services.sponsored(request, 'collection', scope=Q(pk__in=collection.get_products_qs().order_by().values('pk')),
                                               scope_key=collection.slug, within=filtered) if page == 1 else [],
            'next': next_url,
            'previous': prev_url,
            'total': total_items,
            'current_page': page,
            'total_pages': total_pages,
            'page_size': PAGE_SIZE,
            'min_price_unfiltered': float(price_agg['min_price'] or 0) * float(exchange_rate),
            'max_price_unfiltered': float(price_agg['max_price'] or 0) * float(exchange_rate),
            'default_max_price':    float(price_agg['max_price'] or 10000) * float(exchange_rate),
            **filter_options,
            'attributes': option_facets,
            'currency': currency,
        }, status=status.HTTP_200_OK)


class FlashSaleListAPIView(APIView):
    """
    Returns all currently live flash sales (is_active=True, within time window).
    Cached for 30 seconds so every page load doesn't hit the DB,
    but the countdown timer still feels real-time.
    """
    permission_classes = [AllowAny]

    def get(self, request):
        from django.utils import timezone as tz
        from django.utils.dateparse import parse_datetime
        cache_key = "flash_sales_live"
        data = cache.get(cache_key)

        # Cached in base currency (GHS) and converted per request — caching the
        # converted payload served the first visitor's currency to everyone.
        if data is None:
            now = tz.now()
            sales = (
                FlashSale.objects
                .filter(is_active=True, start_time__lte=now, end_time__gte=now)
                .select_related('product__brand', 'product__vendor', 'variant', 'created_by')
                .order_by('end_time')
            )
            serializer = FlashSaleSerializer(
                sales, many=True, context={'request': request, 'base_currency': True}
            )
            data = serializer.data
            cache.set(cache_key, data, timeout=30)

        currency = request.headers.get('X-Currency', 'GHS')
        rate = Decimal(str(get_exchange_rates().get(currency, 1)))
        now = tz.now()
        result = []
        for item in data:
            item = dict(item)
            item['sale_price'] = round(Decimal(str(item['sale_price'])) * rate, 2)
            item['original_price'] = round(Decimal(str(item['original_price'])) * rate, 2)
            item['currency'] = currency
            # The cache can be up to 30 s old; keep the countdown exact.
            end = parse_datetime(str(item['end_time'])) if item.get('end_time') else None
            if end:
                item['seconds_remaining'] = max(0, int((end - now).total_seconds()))
            result.append(item)

        return Response(result, status=status.HTTP_200_OK)
