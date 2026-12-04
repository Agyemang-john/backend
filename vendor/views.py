# vendor/views.py

import json
from django.conf import settings
from django.core.cache import cache
from datetime import date
from django.shortcuts import get_object_or_404
from core.models import *
from .models import *
from userauths.models import *
from order.models import *
from product.models import Product, Variants
from product.listing import listing_page_size
from product import variations
from tools.storefront import public_branding
from .product_filters import apply_filters as apply_product_filters, facets as product_facets

from rest_framework import status, generics, permissions
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.exceptions import NotFound, APIException, PermissionDenied
from rest_framework.throttling import UserRateThrottle
from userauths.custom_throttles import VendorHeartbeatThrottle
from rest_framework.pagination import PageNumberPagination
from rest_framework.filters import SearchFilter, OrderingFilter
from django_filters.rest_framework import DjangoFilterBackend

from django.db import transaction
from django.db.models import Avg, Count, Sum, F, Q
from django.db.models.functions import TruncWeek, TruncMonth, TruncDate
from django.utils import timezone
from datetime import timedelta
from django.http import Http404
from django.core.exceptions import ObjectDoesNotExist

from .models import About, Vendor, OpeningHour, VendorPaymentMethod
from .serializers import *
from .analytics_serializers import (
    SalesSummarySerializer, SalesTrendSerializer, TopProductSerializer,
    OrderStatusSerializer, EngagementSerializer, DeliveryPerformanceSerializer,
)
from .signup_serializers import VendorSignupSerializer
from .hour_serializers import OpeningHourSerializer
from .about_serializers import AboutSerializer
from .payment_serializers import VendorPaymentMethodSerializer, PayoutSerializer
from .product_serializers import ProductSerializer, ProductReviewSerializer, VendorProductListSerializer, VendorProductCardSerializer
from .order_serializers import VendorOrderSerializer, OrderSerializer

from core.serializers import VendorSerializer as VendorDetail
from chat.services import store_accepts_messages
from vendor.permissions import IsVerifiedVendor
# Team access: "my store" is resolved through VendorMember, and sensitive
# endpoints ask for a capability rather than a role (see vendor/access.py).
from vendor.access import (
    ANY_MEMBER, Capability, IsSellerSignIn, capabilities_for_role, get_vendor_or_404,
    require_capability,
)
from order.models import OrderProduct, Order
from product.models import Wishlist, SavedProduct, ProductReview
from payments.models import Payout

# ── Subscription permission classes ───────────────────────────────────────────
from payments.subscription_permissions import (
    SubscriptionGateMixin,
    RequireBasicPlan,
    RequireProPlan,
    RequireEnterprisePlan,
    require_feature,
)

from dateutil.parser import parse
import requests, logging, difflib, re, time
from decimal import Decimal, InvalidOperation
logger = logging.getLogger(__name__)


# ── Activity tracking helpers ─────────────────────────────────────────────────

def _get_client_ip(request):
    from core.client_ip import client_ip
    return client_ip(request)


class VendorHeartbeatAPIView(APIView):
    """
    POST /api/v1/vendor/activity/heartbeat/
    Called by the seller dashboard every ~10 minutes while the tab is open.
    Updates Redis last_seen key and logs a heartbeat event (once per hour max).
    """
    permission_classes = [IsAuthenticated, IsSellerSignIn]
    throttle_classes   = [VendorHeartbeatThrottle]

    def post(self, request):
        try:
            vendor = request.user.current_vendor
        except Exception:
            return Response({'detail': 'Vendor not found.'}, status=status.HTTP_404_NOT_FOUND)

        # Write to Redis (middleware skips this path, so we do it here)
        try:
            from django_redis import get_redis_connection
            conn = get_redis_connection("default")
            conn.set(f"vendor:last_seen:{vendor.pk}", int(time.time()), ex=86400)
            from .middleware import MEMBER_SEEN_PREFIX, MEMBER_SEEN_TTL
            conn.set(f"{MEMBER_SEEN_PREFIX}{request.user.pk}", int(time.time()), ex=MEMBER_SEEN_TTL)

            # Rate-limit heartbeat log writes to once per hour per vendor
            hb_key = f"vendor:hb_logged:{vendor.pk}"
            if not conn.exists(hb_key):
                from .tasks import log_vendor_activity
                log_vendor_activity.delay(
                    vendor.pk, 'heartbeat',
                    ip_address=_get_client_ip(request),
                    user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
                )
                conn.set(hb_key, 1, ex=3600)
        except Exception:
            pass

        return Response({'status': 'ok'})


class VendorShopStatusToggleAPIView(APIView):
    """
    PATCH /api/v1/vendor/shop/status/
    Body: { "paused": true | false }
    Lets a verified seller voluntarily pause or resume their shop.
    Pausing hides all products from the storefront; resuming re-lists them instantly.
    """
    permission_classes = [IsAuthenticated, require_capability(Capability.MANAGE_STORE, read=ANY_MEMBER)]

    def patch(self, request):
        try:
            vendor = request.user.current_vendor
        except Exception:
            return Response({'detail': 'Vendor not found.'}, status=status.HTTP_404_NOT_FOUND)

        pause = request.data.get('paused')
        if pause is None:
            return Response({'detail': '`paused` field is required (true or false).'}, status=status.HTTP_400_BAD_REQUEST)

        pausing = bool(pause)

        if pausing == vendor.shop_paused:
            return Response({
                'shop_paused': vendor.shop_paused,
                'detail': 'No change — shop is already in that state.',
            })

        update_fields = {'shop_paused': pausing}
        if pausing:
            update_fields['shop_paused_at'] = timezone.now()
        else:
            update_fields['shop_paused_at'] = None

        Vendor.objects.filter(pk=vendor.pk).update(**update_fields)

        from .models import VendorActivityLog
        from .tasks import notify_shop_status_change
        VendorActivityLog.objects.create(
            vendor=vendor,
            event_type='profile_update',
            ip_address=_get_client_ip(request),
            user_agent=request.META.get('HTTP_USER_AGENT', '')[:500],
            metadata={'action': 'shop_paused' if pausing else 'shop_resumed'},
        )
        notify_shop_status_change.delay(vendor.pk, pausing)

        return Response({
            'shop_paused': pausing,
            'detail': 'Shop paused — your products are hidden.' if pausing else 'Shop is live again — your products are visible.',
        })


class VendorActivityLogAPIView(APIView):
    """
    GET /api/v1/vendor/activity/log/
    Returns the vendor's own recent activity log (last 60 events).
    """
    permission_classes = [IsAuthenticated, require_capability(Capability.MANAGE_STORE)]

    def get(self, request):
        try:
            vendor = request.user.current_vendor
        except Exception:
            return Response({'detail': 'Vendor not found.'}, status=status.HTTP_404_NOT_FOUND)

        from .models import VendorActivityLog
        logs = VendorActivityLog.objects.filter(vendor=vendor)[:60]
        data = [
            {
                'event_type': log.event_type,
                'event_label': log.get_event_type_display(),
                'ip_address': log.ip_address,
                'metadata': log.metadata,
                'created_at': log.created_at,
            }
            for log in logs
        ]
        return Response(data)


# ─────────────────────────────────────────────────────────────────────────────
# Analytics — open to all verified vendors
# Store traffic (/store-views/) still requires Basic plan.
# ─────────────────────────────────────────────────────────────────────────────

class SalesSummaryView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.VIEW_ANALYTICS)]

    def get(self, request):
        try:
            vendor = request.user.current_vendor
        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        ops = OrderProduct.objects.filter(product__vendor=vendor)
        active_ops = ops.exclude(status='canceled')

        delivered_ops = active_ops.filter(status='delivered', delivered_date__isnull=False)
        total_delivered = delivered_ops.count()
        on_time_count = delivered_ops.filter(
            delivered_date__lte=F('date_created') + F('selected_delivery_option__max_days') * timedelta(days=1)
        ).count()
        on_time_delivery_rate = (on_time_count / total_delivered * 100) if total_delivered > 0 else 0

        refunded_ops = ops.filter(refund_reason__isnull=False).count()
        refund_rate = (refunded_ops / ops.count() * 100) if ops.count() > 0 else 0

        data = {
            'total_revenue': active_ops.aggregate(Sum('amount'))['amount__sum'] or 0,
            'total_orders': active_ops.values('order').distinct().count(),
            'total_units_sold': active_ops.aggregate(Sum('quantity'))['quantity__sum'] or 0,
            'avg_order_value': active_ops.aggregate(
                avg=Avg(F('amount') / F('order__id'), output_field=models.FloatField())
            )['avg'] or 0,
            'cancellation_rate': (ops.filter(status='canceled').exclude(canceled_by='customer').count() / ops.count() * 100) if ops.count() > 0 else 0,
            'refund_rate': refund_rate,
            'on_time_delivery_rate': on_time_delivery_rate,
            'avg_rating': ProductReview.objects.filter(product__vendor=vendor).aggregate(Avg('rating'))['rating__avg'] or 0,
            'total_views': vendor.views,
            'wishlist_count': Wishlist.objects.filter(product__vendor=vendor).count(),
        }
        return Response(SalesSummarySerializer(data).data)


class SalesTrendView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.VIEW_ANALYTICS)]

    def get(self, request):
        try:
            vendor = request.user.current_vendor
        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        period = request.query_params.get('period', 'day')
        start_date_str = request.query_params.get('start_date')
        end_date_str   = request.query_params.get('end_date')

        if start_date_str and '?refresh=' in start_date_str:
            start_date_str = start_date_str.split('?refresh=')[0]
        if end_date_str and '?refresh=' in end_date_str:
            end_date_str = end_date_str.split('?refresh=')[0]

        try:
            start_date = parse(start_date_str) if start_date_str else timezone.now() - timedelta(days=30)
            end_date   = parse(end_date_str)   if end_date_str   else timezone.now()
        except (ValueError, TypeError):
            return Response({"error": "Invalid date format"}, status=status.HTTP_400_BAD_REQUEST)

        if not timezone.is_aware(start_date):
            start_date = timezone.make_aware(start_date)
        if not timezone.is_aware(end_date):
            end_date = timezone.make_aware(end_date)

        if start_date > end_date:
            return Response({"error": "start_date cannot be later than end_date"}, status=status.HTTP_400_BAD_REQUEST)

        ops = OrderProduct.objects.filter(
            product__vendor=vendor,
            order__date_created__gte=start_date,
            order__date_created__lte=end_date,
        ).exclude(status='canceled')

        trunc_fn = {'week': TruncWeek, 'month': TruncMonth}.get(period, TruncDate)
        trend = (
            ops.annotate(date=trunc_fn('order__date_created'))
            .values('date')
            .annotate(revenue=Sum('amount'), orders=Count('order', distinct=True))
            .order_by('date')
        )

        trend_data = [
            {
                'date': item['date'].date() if hasattr(item['date'], 'date') else item['date'],
                'revenue': float(item['revenue'] or 0),
                'orders': item['orders'] or 0,
            }
            for item in trend
        ]
        return Response(SalesTrendSerializer(trend_data, many=True).data)


class TopProductsView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.VIEW_ANALYTICS)]

    def get(self, request):
        try:
            vendor = request.user.current_vendor
        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        top_products = (
            OrderProduct.objects.filter(product__vendor=vendor)
            .exclude(status='canceled')
            .values('product__id', 'product__title')
            .annotate(revenue=Sum('amount'), units_sold=Sum('quantity'))
            .order_by('-revenue')[:10]
        )
        return Response(TopProductSerializer(top_products, many=True).data)


class OrderStatusView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.VIEW_ANALYTICS)]

    def get(self, request):
        try:
            vendor = request.user.current_vendor
        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        statuses = (
            OrderProduct.objects.filter(product__vendor=vendor)
            .values('status')
            .annotate(count=Count('id'))
        )
        return Response(OrderStatusSerializer(statuses, many=True).data)


class EngagementView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.VIEW_ANALYTICS)]

    def get(self, request):
        try:
            vendor = request.user.current_vendor
        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        data = {
            'total_views':    vendor.views,
            'wishlist_count': Wishlist.objects.filter(product__vendor=vendor).count(),
            'cart_quantity':  CartItem.objects.filter(product__vendor=vendor).aggregate(total=Sum('quantity'))['total'] or 0,
            'review_count':   ProductReview.objects.filter(product__vendor=vendor).count(),
            'avg_rating':     ProductReview.objects.filter(product__vendor=vendor).aggregate(Avg('rating'))['rating__avg'] or 0,
        }
        return Response(EngagementSerializer(data).data)


class StoreViewAnalyticsView(APIView):
    """
    GET /api/v1/vendor/store-views/
    Returns time-bucketed store-page view analytics using VendorViewLog (today,
    live) and VendorDailyStats (historical, materialised at midnight).
    """
    permission_classes = [IsAuthenticated, IsVerifiedVendor, RequireBasicPlan, require_capability(Capability.VIEW_ANALYTICS)]

    def get(self, request):
        try:
            vendor = request.user.current_vendor
        except Vendor.DoesNotExist:
            return Response({'error': 'Vendor not found'}, status=status.HTTP_404_NOT_FOUND)

        from .models import VendorViewLog, VendorDailyStats
        from django.db.models import Count, Q
        from datetime import timedelta as _td

        today       = timezone.now().date()
        week_start  = today - _td(days=6)
        month_start = today - _td(days=29)

        def _sum_logs(qs):
            agg = qs.aggregate(
                total=Count('id'),
                unique=Count('id', filter=Q(is_returning=False, is_bot=False)),
                returning=Count('id', filter=Q(is_returning=True, is_bot=False)),
                bots=Count('id', filter=Q(is_bot=True)),
            )
            return {
                'total':     (agg['total'] or 0) - (agg['bots'] or 0),
                'unique':    agg['unique'] or 0,
                'returning': agg['returning'] or 0,
                'bots':      agg['bots'] or 0,
            }

        def _sum_stats(qs):
            agg = qs.aggregate(
                total=Sum('total_views'), unique=Sum('unique_views'),
                returning=Sum('returning_views'), bots=Sum('bot_views'),
            )
            total = agg['total'] or 0
            bots  = agg['bots'] or 0
            return {'total': total - bots, 'unique': agg['unique'] or 0,
                    'returning': agg['returning'] or 0, 'bots': bots}

        def _combine(s, t):
            return {k: s[k] + t[k] for k in s}

        base_logs  = VendorViewLog.objects.filter(vendor=vendor)
        base_stats = VendorDailyStats.objects.filter(vendor=vendor)

        today_data = _sum_logs(base_logs.filter(date=today))
        week_data  = _combine(_sum_stats(base_stats.filter(date__range=(week_start,  today - _td(days=1)))), today_data)
        month_data = _combine(_sum_stats(base_stats.filter(date__range=(month_start, today - _td(days=1)))), today_data)

        # 30-day daily trend (aggregated history + live today)
        daily_stats = {
            row['date']: row
            for row in base_stats.filter(date__range=(month_start, today - _td(days=1))).values(
                'date', 'total_views', 'unique_views', 'returning_views', 'bot_views'
            )
        }
        trend = []
        for i in range(29, -1, -1):
            d = today - _td(days=i)
            if d == today:
                trend.append({'date': d.isoformat(), **today_data})
            elif d in daily_stats:
                s = daily_stats[d]
                trend.append({
                    'date':      d.isoformat(),
                    'total':     s['total_views'] - s['bot_views'],
                    'unique':    s['unique_views'],
                    'returning': s['returning_views'],
                    'bots':      s['bot_views'],
                })
            else:
                trend.append({'date': d.isoformat(), 'total': 0, 'unique': 0, 'returning': 0, 'bots': 0})

        # Device breakdown (last 30 days, bots excluded)
        device_counts = (
            base_logs.filter(date__range=(month_start, today), is_bot=False)
            .values('device_type')
            .annotate(count=Count('id'))
        )
        device_breakdown = {row['device_type']: row['count'] for row in device_counts}

        return Response({
            'today':            today_data,
            'week':             week_data,
            'month':            month_data,
            'all_time':         {'total': vendor.views},
            'trend':            trend,
            'device_breakdown': device_breakdown,
        })


class DeliveryPerformanceView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.VIEW_ANALYTICS)]

    def get(self, request):
        try:
            vendor = request.user.current_vendor
        except Vendor.DoesNotExist:
            return Response({"error": "Vendor not found"}, status=status.HTTP_404_NOT_FOUND)

        delivered_ops = OrderProduct.objects.filter(
            product__vendor=vendor, status='delivered', delivered_date__isnull=False
        ).exclude(status='canceled')
        total_delivered = delivered_ops.count()
        on_time_count   = delivered_ops.filter(
            delivered_date__lte=F('date_created') + F('selected_delivery_option__max_days') * timedelta(days=1)
        ).count()
        overdue_count   = delivered_ops.filter(
            delivered_date__gt=F('date_created') + F('selected_delivery_option__max_days') * timedelta(days=1)
        ).count()

        data = {
            'on_time_delivery_rate': (on_time_count / total_delivered * 100) if total_delivered > 0 else 0,
            'total_delivered':       total_delivered,
            'overdue_deliveries':    overdue_count,
        }
        return Response(DeliveryPerformanceSerializer(data).data)


# ─────────────────────────────────────────────────────────────────────────────
# Product CRUD — gated by product count + image limits
# ─────────────────────────────────────────────────────────────────────────────

class IsVendorOwner(permissions.BasePermission):
    def has_object_permission(self, request, view, obj):
        return hasattr(request.user, 'vendor') and obj.vendor == request.user.vendor


class VendorProductPagination(PageNumberPagination):
    """
    Server-side pagination for the seller dashboard product grid.
    `?page=` is the persisted page (the frontend keeps it in the URL so a refresh
    lands on the same page). `?page_size=` is overridable up to 100.
    """
    page_size             = 50
    page_size_query_param = 'page_size'
    max_page_size         = 100

    def paginate_queryset(self, queryset, request, view=None):
        try:
            return super().paginate_queryset(queryset, request, view)
        except NotFound:
            # Requested page no longer exists (e.g. items were deleted, or a
            # stale ?page= in the URL after a refresh). Clamp to the last page
            # instead of 404-ing so refresh never breaks.
            page_size = self.get_page_size(request) or self.page_size
            paginator = self.django_paginator_class(queryset, page_size)
            self.page = paginator.page(paginator.num_pages)
            self.request = request
            return list(self.page)

    def get_paginated_response(self, data):
        return Response({
            'results':      data,
            'count':        self.page.paginator.count,
            'total_pages':  self.page.paginator.num_pages,
            'current_page': self.page.number,
            'page_size':    self.page.paginator.per_page,
            'next':         self.get_next_link(),
            'previous':     self.get_previous_link(),
        })


class ProductListCreateView(SubscriptionGateMixin, generics.ListCreateAPIView):
    serializer_class   = ProductSerializer
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_CATALOG)]
    pagination_class   = VendorProductPagination

    check_product_limit = True
    check_image_limit   = True

    def get_serializer_class(self):
        # Light serializer for the dashboard grid; full serializer for create.
        if self.request.method == 'GET':
            return VendorProductCardSerializer
        return ProductSerializer

    def get_queryset(self):
        vendor = self.request.user.current_vendor
        if not vendor:
            raise serializers.ValidationError("Vendor profile is required.")
        qs = Product.objects.filter(vendor=vendor)
        # On list, apply search/status filters server-side and fetch only the
        # columns the card renders — avoids hauling the rich-text/spec fields
        # and the N+1 nested relations.
        if self.request.method == 'GET':
            # Search / status / stock / category / fulfilment / price / sort:
            # see vendor/product_filters.py.
            qs = apply_product_filters(qs, self.request.query_params, vendor)
            return qs.only(
                'id', 'title', 'slug', 'sku', 'seller_sku', 'image', 'status', 'review_note',
                'total_quantity', 'price', 'old_price', 'views', 'date', 'updated',
            )
        return qs.order_by('-date')

    def list(self, request, *args, **kwargs):
        # Standard paginated response, plus catalog-wide status counts so the
        # dashboard's filter chips stay accurate regardless of the current page.
        response = super().list(request, *args, **kwargs)
        vendor = request.user.current_vendor
        counts = (
            Product.objects.filter(vendor=vendor)
            .values('status').annotate(c=Count('id'))
        )
        status_counts = {row['status']: row['c'] for row in counts}
        response.data['status_counts'] = status_counts
        response.data['catalog_total'] = sum(status_counts.values())
        # Category list + stock counts for the filter menus.
        response.data.update(product_facets(Product.objects.filter(vendor=vendor), vendor))
        return response

    # ✅ No perform_create — mixin handles everything
    def get_perform_create_kwargs(self) -> dict:
        vendor = self.request.user.current_vendor
        if not vendor:
            raise serializers.ValidationError("Vendor profile is required.")
        return {'vendor': vendor}


class ProductCreateView(SubscriptionGateMixin, generics.CreateAPIView):
    queryset           = Product.objects.all()
    serializer_class   = ProductSerializer
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_CATALOG)]

    check_product_limit = True
    check_image_limit   = True

    # One save, with the store (the mixin saves; saving again here re-ran the
    # whole update and uploaded every photo a second time).
    def get_perform_create_kwargs(self) -> dict:
        vendor = self.request.user.current_vendor
        if not vendor:
            raise serializers.ValidationError("Vendor profile is required.")
        return {'vendor': vendor}


class ProductDetailView(SubscriptionGateMixin, generics.RetrieveUpdateDestroyAPIView):
    serializer_class   = ProductSerializer
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_CATALOG)]
    check_product_limit = True
    # Only check image limit on updates — not on GET / DELETE
    check_image_limit = True

    def get_queryset(self):
        vendor = self.request.user.current_vendor
        if not vendor:
            raise serializers.ValidationError("Vendor profile is required.")
        return Product.objects.filter(vendor=vendor).prefetch_related('variants__variantimage_set')


class LocationAutocompleteThrottle(UserRateThrottle):
    rate = '2/second'

class LocationAutocompleteView(APIView):
    permission_classes = [IsAuthenticated]
    throttle_classes   = [LocationAutocompleteThrottle]

    def get(self, request):
        query = request.query_params.get('q', '').strip()
        if not query or not re.match(r'^[\w\s,.-]+$', query):
            logger.warning(f"Invalid or empty query received: {query}")
            return Response({'error': 'Valid query parameter is required'}, status=status.HTTP_400_BAD_REQUEST)

        cache_key     = f"location_autocomplete:{query}"
        cached_result = cache.get(cache_key)
        if cached_result:
            return Response(cached_result)

        try:
            resp = requests.get(
                'https://api.locationiq.com/v1/autocomplete.php',
                params={'key': settings.LOCATIONIQ_API_KEY, 'q': query, 'format': 'json'},
                timeout=5,
            )
            resp.raise_for_status()
            data = resp.json()
            if not isinstance(data, list):
                return Response({'error': 'Invalid response from location service'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
            cache.set(cache_key, data, timeout=3600)
            return Response(data)
        except requests.RequestException as e:
            logger.error(f"LocationIQ request failed: {e}")
            return Response({'error': 'Failed to fetch location suggestions'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# views.py
class CheckCustomerAuth(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        from userauths.verification import mask_phone
        user = request.user
        # Verification flags let the seller landing page show the right next
        # step: "verify your phone" for customers who never confirmed it.
        return Response({
            "isAuthenticated": True,
            "email": user.email,
            "first_name": user.first_name,
            "email_verified": user.is_email_verified,
            "phone_verified": user.is_phone_verified,
            "masked_phone": mask_phone(user.phone),
            # Google-only shoppers add a password before applying: the seller
            # dashboard signs in with password + code.
            "has_password": user.has_usable_password(),
        })

class VendorStatusAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        try:
            # The store this user owns or works for (any approval status).
            vendor = user.current_vendor
            membership = user.vendor_membership
            inactivity_days = getattr(settings, 'VENDOR_INACTIVITY_DAYS', 30)
            now = timezone.now()
            reference = vendor.last_seen_at or vendor.last_login_at or vendor.created_at
            days_inactive = (now - reference).days if reference else None
            days_until_close = (inactivity_days - days_inactive) if days_inactive is not None else None

            return Response({
                # `is_vendor` here means "has a store application or membership"
                # (unchanged meaning for existing clients); `can_access_dashboard`
                # is the live access decision used by the API itself.
                'is_vendor': True,
                # Whether the store lets them in; asked with a shopper token too.
                'can_access_dashboard': vendor.is_approved,
                'vendor_role': membership.role,
                'capabilities': sorted(capabilities_for_role(membership.role)),
                'vendor_status': vendor.status,
                'vendor_slug': vendor.slug,
                'shop_paused': vendor.shop_paused,
                'shop_paused_at': vendor.shop_paused_at,
                'inactivity_auto_closed': vendor.inactivity_auto_closed,
                'last_seen_at': vendor.last_seen_at,
                'last_login_at': vendor.last_login_at,
                'total_login_count': vendor.total_login_count,
                'days_inactive': days_inactive,
                'days_until_inactivity_close': max(days_until_close, 0) if days_until_close is not None else None,
            })
        except Vendor.DoesNotExist:
            return Response({
                'is_vendor': False,
                'can_access_dashboard': False,
                'vendor_role': None,
                'capabilities': [],
                'vendor_status': None,
                'vendor_slug': None,
                'inactivity_auto_closed': False,
            })


class VendorSignupAPIView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes     = [MultiPartParser, FormParser]

    def post(self, request, *args, **kwargs):
        user = request.user
        if not user.is_active:
            return Response({'detail': 'Please verify your account before applying.'}, status=400)

        # Amazon-style identity bar: the applicant must have proven both their
        # email and their phone. Customers created before verification codes
        # existed usually only need the phone step (seller landing page).
        if not user.is_email_verified:
            return Response({
                'detail': 'Please verify your email address before applying.',
                'code': 'email_unverified',
            }, status=status.HTTP_403_FORBIDDEN)
        if not user.is_phone_verified:
            return Response({
                'detail': 'Please verify your phone number before applying.',
                'code': 'phone_unverified',
            }, status=status.HTTP_403_FORBIDDEN)
        if not user.has_usable_password():
            return Response({
                'detail': 'Add a password to your account before applying: '
                          'Seller Centre signs in with a password and a code.',
                'code': 'password_needed',
            }, status=status.HTTP_403_FORBIDDEN)

        # Early guard: the user already owns a store application (any status)
        # or belongs to another store's team. Detect it up-front so they
        # aren't asked to re-upload the whole KYC form only to fail at the
        # final create() step.
        existing = (
            Vendor.objects.filter(user=user).only('status', 'slug').first()
            or getattr(user, 'current_vendor', None)
        )
        if existing:
            owns_it = existing.user_id == user.pk
            return Response({
                'detail': (
                    'You have already submitted a vendor application. '
                    'It is being reviewed — you cannot submit another one.'
                    if owns_it else
                    'Your account is a team member of another store. Leave that '
                    'team before opening your own store.'
                ),
                'code': 'vendor_exists' if owns_it else 'team_member',
                'vendor_status': existing.status,
                'slug': existing.slug,
            }, status=status.HTTP_409_CONFLICT)

        # Build a mutable data dict, parsing JSON strings for nested serializers
        data = {}
        for key, value in request.data.items():
            if key in ('about', 'payment_method') and isinstance(value, str):
                try:
                    data[key] = json.loads(value)
                except (json.JSONDecodeError, TypeError):
                    data[key] = value
            else:
                data[key] = value
        for key, file in request.FILES.items():
            data[key] = file

        serializer = VendorSignupSerializer(data=data, context={'request': request})
        if serializer.is_valid():
            vendor = serializer.save()
            return Response({
                'message': 'Vendor signup successful. Awaiting approval.',
                'vendor_id': vendor.id,
                'slug': vendor.slug,
            }, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class VendorDetailView(APIView):
    permission_classes = [AllowAny]   # public
    def get(self, request, slug):
        vendor     = get_object_or_404(Vendor, slug=slug)
        cache_key  = f"vendor_metadata_v2:{slug}"
        cached_data = cache.get(cache_key)

        if not cached_data:
            opening_hours        = OpeningHour.objects.filter(vendor=vendor).order_by('day')
            today                = date.today().isoweekday()
            today_operating_hours = OpeningHour.objects.filter(vendor=vendor, day=today).first()
            reviews_qs           = ProductReview.objects.filter(vendor=vendor, status=True)
            avg_rating           = reviews_qs.aggregate(avg=Avg('rating'))['avg'] or 0.0
            review_count         = reviews_qs.count()
            # Group half-star ratings into whole-star buckets:
            # 1★ = 0.5–1.4, 2★ = 1.5–2.4, 3★ = 2.5–3.4, 4★ = 3.5–4.4, 5★ = 4.5–5.0
            rating_distribution = {}
            for star in range(1, 6):
                low  = (star - 0.5) if star > 1 else 0.5
                high = star + 0.4
                rating_distribution[star] = reviews_qs.filter(
                    rating__gte=low, rating__lte=high
                ).count()
            cached_data = {
                'vendor':                VendorDetail(vendor, context={'request': request}).data,
                'average_rating':        round(avg_rating, 2),
                'review_count':          review_count,
                'rating_distribution':   rating_distribution,
                'opening_hours':         OpeningHourSerializer(opening_hours, many=True).data,
                'today_operating_hours': OpeningHourSerializer(today_operating_hours).data,
            }
            cache.set(cache_key, cached_data, timeout=60 * 60)

        return Response({
            **cached_data,
            'followers_count': vendor.followers.count(),
            'is_following': vendor.followers.filter(id=request.user.id).exists() if request.user.is_authenticated else False,
            'views': vendor.views,
            # Storefront shows "Message" / "Contact business" only for stores on a plan with chat.
            'accepts_messages': store_accepts_messages(vendor),
            # Accent colour, tagline, announcement, featured products (paid store tool; None otherwise).
            'branding': public_branding(vendor, request),
        }, status=status.HTTP_200_OK)

    def post(self, request, slug):
        if not request.user.is_authenticated:
            return Response({'error': 'Please login to follow this vendor'}, status=status.HTTP_403_FORBIDDEN)
        vendor = get_object_or_404(Vendor, slug=slug)
        if vendor.followers.filter(id=request.user.id).exists():
            vendor.followers.remove(request.user)
            is_following = False
        else:
            vendor.followers.add(request.user)
            is_following = True
        from tools.broadcasts import forget_sizes
        forget_sizes(vendor.pk)       # "Messages to followers" shows the new count straight away
        return Response({'is_following': is_following, 'followers_count': vendor.followers.count()})


class MarkVendorViewedAPIView(APIView):
    """
    POST /api/v1/vendor/seller-detail/mark-viewed/
    Body: { "slug": "<vendor-slug>" }

    Called exclusively from the browser (SellerDetail useEffect) so only
    genuine page visits are tracked — never SSR renders or ISR rebuilds.
    """
    permission_classes = [AllowAny]

    def post(self, request):
        slug = request.data.get('slug')
        if not slug:
            return Response({'error': 'slug required'}, status=status.HTTP_400_BAD_REQUEST)

        try:
            vendor = Vendor.objects.only('id').get(slug=slug)
        except Vendor.DoesNotExist:
            return Response({'error': 'Vendor not found'}, status=status.HTTP_404_NOT_FOUND)

        from .utils import track_vendor_view
        track_vendor_view(request, vendor.id)
        return Response({'status': 'ok'}, status=status.HTTP_200_OK)


class VendorProductsView(APIView):
    """
    GET /api/v1/vendor/seller-detail/<slug>/products/

    The seller storefront grid: 30, 60 or 90 lightweight cards per page, filtered and
    sorted in the database.

    Query params (all optional):
        page        1-based page number
        page_size   30 (default) | 60 | 90
        sort        newest (default) | price_asc | price_desc | rating | popular
        category    sub-category slug
        min_price   in the shopper's currency (X-Currency), converted to GHS here
        max_price   ditto
        rating      minimum average rating (1-5)
        on_sale     1 → only products whose old_price is above price

    Speed: one COUNT + one page-sized SELECT of card columns only, no per-product
    queries. Pages are cached in GHS for a minute and converted per request, so
    the cache is shared across currencies. The category facet list is cached
    separately for ten minutes.
    """

    permission_classes = [AllowAny]

    PAGE_TTL = 60
    FACET_TTL = 60 * 10
    CARD_FIELDS = ('id', 'title', 'slug', 'sku', 'image', 'price', 'old_price', 'avg_rating', 'review_count')
    SORTS = {
        'newest':     ('-date',),
        'price_asc':  ('price', '-date'),
        'price_desc': ('-price', '-date'),
        'rating':     ('-avg_rating', '-review_count', '-date'),
        'popular':    ('-views', '-date'),
    }

    @staticmethod
    def _decimal(value):
        try:
            number = Decimal(str(value))
        except (InvalidOperation, TypeError, ValueError):
            return None
        return number if number.is_finite() and number >= 0 else None

    def get(self, request, slug):
        from core.service import get_exchange_rates

        params = request.query_params
        currency = request.headers.get('X-Currency', 'GHS')
        rate = Decimal(str(get_exchange_rates().get(currency, 1))) or Decimal(1)

        try:
            page = max(1, int(params.get('page', 1)))
        except (TypeError, ValueError):
            page = 1
        page_size = listing_page_size(params)
        sort = params.get('sort') if params.get('sort') in self.SORTS else 'newest'
        category = (params.get('category') or '').strip()[:150]
        min_price = self._decimal(params.get('min_price'))
        max_price = self._decimal(params.get('max_price'))
        min_rating = self._decimal(params.get('rating'))
        on_sale = params.get('on_sale') in ('1', 'true')
        # Variant options (Flavour, Scent, seller-named…): ?o_<key>=a,b
        from product import option_filters
        options = option_filters.parse(params)

        # Price bounds arrive in the shopper's currency; prices are stored in GHS.
        ghs_min = (min_price / rate).quantize(Decimal('0.01')) if min_price is not None else None
        ghs_max = (max_price / rate).quantize(Decimal('0.01')) if max_price is not None else None

        def filtered(vendor_id):
            products = Product.published.filter(vendor_id=vendor_id)
            if category:
                products = products.filter(sub_category__slug=category)
            if ghs_min is not None:
                products = products.filter(price__gte=ghs_min)
            if ghs_max is not None:
                products = products.filter(price__lte=ghs_max)
            if min_rating is not None:
                products = products.filter(avg_rating__gte=float(min_rating))
            if on_sale:
                products = products.filter(old_price__gt=F('price'))
            return products

        cache_key = 'vendor_products:{}:{}'.format(slug, '|'.join(map(str, (
            page, page_size, sort, category, ghs_min, ghs_max, min_rating, on_sale,
            option_filters.cache_part(options),
        ))))
        payload = cache.get(cache_key)

        if payload is None:
            vendor_id = Vendor.objects.filter(slug=slug).values_list('id', flat=True).first()
            if vendor_id is None:
                raise Http404

            without_options = filtered(vendor_id)
            products = option_filters.apply(without_options, options)
            total = products.count()
            total_pages = max(1, -(-total // page_size))
            page = min(page, total_pages)
            offset = (page - 1) * page_size
            rows = products.order_by(*self.SORTS[sort]).only(*self.CARD_FIELDS)[offset:offset + page_size]

            payload = {
                'vendor_id': vendor_id,
                'total': total,
                'page': page,
                'total_pages': total_pages,
                'page_size': page_size,
                'results': [
                    {
                        'id': p.id,
                        'title': p.title,
                        'slug': p.slug,
                        'sku': p.sku,
                        'image': p.image.url if p.image else None,
                        'price': p.price,
                        'old_price': p.old_price,
                        'average_rating': p.avg_rating,
                        'review_count': p.review_count,
                    }
                    for p in rows
                ],
                'categories': self._categories(slug, vendor_id),
                # Option filters for this store (same shape as the listings' "attributes").
                'attributes': option_filters.facets(without_options, options),
            }
            cache.set(cache_key, payload, self.PAGE_TTL)

        from ads import services as ad_services
        from product.cards import card_extras

        # Swatches, sizes, delivery and badge (product/cards.py) are cached per product,
        # so they stay fresh even while this page sits in cache.
        extras = card_extras([card['id'] for card in payload['results']])
        results = []
        for card in payload['results']:
            row = dict(card)
            row['currency'] = currency
            row['price'] = round(card['price'] * rate, 2)
            row['old_price'] = round(card['old_price'] * rate, 2) if card['old_price'] else None
            if row['image']:
                row['image'] = request.build_absolute_uri(row['image'])
            row['card'] = extras.get(card['id']) or {}
            results.append(row)

        vendor_id = payload.get('vendor_id')
        # This store's own sponsored products, first page only (ads/), and only
        # ones the shopper's filters would show (category, price, rating, on sale).
        sponsored = ad_services.sponsored(request, 'seller', scope=Q(vendor_id=vendor_id), scope_key=str(vendor_id),
                                          within=option_filters.apply(filtered(vendor_id), options)) if vendor_id and payload['page'] == 1 else []
        public = {k: v for k, v in payload.items() if k != 'vendor_id'}
        return Response({**public, 'currency': currency, 'results': results, 'sponsored': sponsored})

    def _categories(self, slug, vendor_id):
        """Sub-categories this seller lists in, with counts — the category filter's options."""
        key = f'vendor_product_categories:{slug}'
        categories = cache.get(key)
        if categories is None:
            categories = [
                {'slug': row['sub_category__slug'], 'title': row['sub_category__title'], 'count': row['count']}
                for row in (
                    Product.published.filter(vendor_id=vendor_id, sub_category__isnull=False)
                    .values('sub_category__slug', 'sub_category__title')
                    .annotate(count=Count('id'))
                    .order_by('-count', 'sub_category__title')
                )
            ]
            cache.set(key, categories, self.FACET_TTL)
        return categories


class VendorReviewsView(APIView):
    """
    Seller page "Reviews" tab: approved reviews across the seller's published
    products, newest first, paginated (?page=, ?rating=1..5).
    The star summary is cached; vendor/signals.py clears it when a review changes.
    """
    permission_classes = [AllowAny]

    def get(self, request, slug):
        from product.review_views import ReviewPagination, _with_media
        from product.review_serializers import PublicReviewSerializer

        vendor  = get_object_or_404(Vendor, slug=slug)
        reviews = ProductReview.objects.filter(product__vendor=vendor, product__status='published',
                                               moderation_status=ProductReview.APPROVED)

        cache_key = f"vendor_reviews:{slug}"
        summary   = cache.get(cache_key)
        if summary is None:
            agg   = reviews.aggregate(count=Count('id'), **{f'r{n}': Count('id', filter=Q(rating=n)) for n in range(1, 6)})
            total = agg['count'] or 0
            summary = {
                'count':        total,
                'average':      round(sum(n * agg[f'r{n}'] for n in range(1, 6)) / total, 2) if total else 0,
                'distribution': {str(n): agg[f'r{n}'] for n in range(1, 6)},
                'percentages':  {str(n): (round(agg[f'r{n}'] * 100 / total) if total else 0) for n in range(1, 6)},
            }
            cache.set(cache_key, summary, timeout=60 * 15)

        rating = request.query_params.get('rating')
        if rating in {'1', '2', '3', '4', '5'}:
            reviews = reviews.filter(rating=int(rating))

        paginator = ReviewPagination()
        page = paginator.paginate_queryset(_with_media(reviews).order_by('-date'), request, view=self)
        results = []
        for review, data in zip(page, PublicReviewSerializer(page, many=True, context={'request': request}).data):
            product = review.product
            try:
                image = request.build_absolute_uri(product.image.url) if product.image else None
            except ValueError:
                image = None
            data['product'] = {'id': product.pk, 'title': product.title, 'sku': product.sku,
                               'slug': product.slug, 'image': image}
            results.append(data)

        response = paginator.get_paginated_response(results)
        response.data['summary'] = summary
        return response


class ProductRelatedDataAPIView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_CATALOG)]

    def get(self, request, *args, **kwargs):
        return Response({
            "sub_categories":   SubCategorySerializer(Sub_Category.objects.select_related('category__main_category'),
                                                  many=True).data,
            "colors":           ColorSerializer(Color.objects.all(), many=True).data,
            "sizes":            SizeSerializer(Size.objects.all(), many=True).data,
            "brands":           BrandSerializer(Brand.objects.all(), many=True).data,
            "regions":          CountrySerializer(Country.objects.all(), many=True).data,
            "delivery_options": DeliveryOptionSerializer(DeliveryOption.objects.all(), many=True, context={'request': request}).data,
            # What versions can differ by (product/variations.py).
            "variation_options": {
                "types": variations.OPTION_TYPES,
                "suggested": variations.SUGGESTED,
                "default_suggested": variations.DEFAULT_SUGGESTED,
                "max_axes": variations.MAX_AXES,
            },
        })


class BankValidationThrottle(UserRateThrottle):
    scope = 'bank_validation'
    rate = '30/hour'


class BankValidationView(APIView):
    # Signed-in only, throttled and cached: each uncached call spends our
    # Paystack secret key.
    permission_classes = [IsAuthenticated]
    throttle_classes = [BankValidationThrottle]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.api_key  = settings.PAYSTACK_SECRET_KEY
        self.base_url = "https://api.paystack.co"
        self.stopwords = {'BANK','GHANA','LIMITED','LTD','PLC','AND','LOANS','SAVINGS','AFRICA','AGRICULTURAL','DEVELOPMENT'}

    def get_ghana_banks(self):
        cached = cache.get('paystack:ghana_banks')
        if cached:
            return cached
        try:
            resp = requests.get(
                f"{self.base_url}/bank?country=ghana",
                headers={"Authorization": f"Bearer {self.api_key}"},
                timeout=5,
            )
            data = resp.json()
            if resp.status_code == 200 and data.get("status"):
                filtered = [b for b in data['data'] if b.get('currency') == 'GHS' and b.get('type') == 'ghipss' and b.get('active')]
                banks = {self._norm(b['name']): {'name': b['name'], 'code': b['code']} for b in filtered}
                cache.set('paystack:ghana_banks', banks, 3600)
                return banks
        except Exception as e:
            logger.error(f"Error fetching banks: {e}")
        return {}

    def _norm(self, name):
        return ' '.join(w.upper() for w in name.split() if w.upper() not in self.stopwords)

    def _abbrev(self, user_input):
        words  = [w.upper().strip() for w in re.split(r'\W+', user_input) if len(w) > 1]
        abbrevs = [w for w in words if len(w) <= 3]
        return abbrevs[0] if abbrevs else words[0] if words else user_input.upper()

    def post(self, request):
        bank_name = request.data.get('bank_name', '')
        if not bank_name:
            return Response({'error': 'Bank name is required'}, status=status.HTTP_400_BAD_REQUEST)
        ghana_banks = self.get_ghana_banks()
        if not ghana_banks:
            return Response({'error': 'Failed to fetch bank list'}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        up      = bank_name.upper()
        norm    = self._norm(bank_name)
        abbrev  = self._abbrev(bank_name)

        if up in ghana_banks:
            return Response({'match': ghana_banks[up], 'score': 1.0})
        for k, info in ghana_banks.items():
            if norm == k:
                return Response({'match': info, 'score': 1.0})

        matches = difflib.get_close_matches(up, [i['name'].upper() for i in ghana_banks.values()], n=3, cutoff=0.75)
        if matches:
            best = matches[0]
            for k, info in ghana_banks.items():
                if info['name'].upper() == best:
                    score = difflib.SequenceMatcher(None, up, best).ratio()
                    return Response({'match': info, 'score': score})

        for k, info in ghana_banks.items():
            if abbrev in k:
                score = difflib.SequenceMatcher(None, abbrev, k).ratio()
                return Response({'match': info, 'score': score})

        return Response({'error': 'No matching bank found', 'suggestions': []}, status=status.HTTP_400_BAD_REQUEST)


class PayoutListView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.VIEW_FINANCE)]

    def get(self, request):
        try:
            vendor  = request.user.current_vendor
            payouts = Payout.objects.filter(vendor=vendor).order_by('-created_at')
            return Response(PayoutSerializer(payouts, many=True).data)
        except Vendor.DoesNotExist:
            return Response({"error": "Vendor profile not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception as e:
            logger.error(f"Error fetching payouts: {e}")
            return Response({"error": "An error occurred"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


class VendorPaymentMethodAPIView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_FINANCE, read=Capability.VIEW_FINANCE)]

    def get_queryset(self):
        return VendorPaymentMethod.objects.filter(vendor__members__user=self.request.user, vendor__members__is_active=True)

    def get(self, request, *args, **kwargs):
        try:
            pm = self.get_queryset().get()
            return Response(VendorPaymentMethodSerializer(pm, context={'request': request}).data)
        except ObjectDoesNotExist:
            return Response({})

    def post(self, request, *args, **kwargs):
        if self.get_queryset().exists():
            return Response({"detail": "A payment method already exists."}, status=status.HTTP_400_BAD_REQUEST)
        serializer = VendorPaymentMethodSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save(vendor=request.user.current_vendor, last_updated_by=request.user)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request, *args, **kwargs):
        try:
            instance = self.get_queryset().get()
        except ObjectDoesNotExist:
            serializer = VendorPaymentMethodSerializer(data=request.data, context={'request': request})
            if serializer.is_valid():
                serializer.save(vendor=request.user.current_vendor, last_updated_by=request.user)
                return Response(serializer.data, status=status.HTTP_201_CREATED)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        serializer = VendorPaymentMethodSerializer(instance, data=request.data, partial=True, context={'request': request})
        if serializer.is_valid():
            serializer.save(last_updated_by=request.user)
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class OpeningHourAPIView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_STORE, read=ANY_MEMBER)]

    def get_queryset(self):
        return OpeningHour.objects.filter(vendor__members__user=self.request.user, vendor__members__is_active=True)

    def get_object(self, pk):
        try:
            return self.get_queryset().get(pk=pk)
        except OpeningHour.DoesNotExist:
            raise Http404("Opening hour not found")

    def get(self, request, pk=None):
        if pk:
            return Response(OpeningHourSerializer(self.get_object(pk)).data)
        return Response(OpeningHourSerializer(self.get_queryset(), many=True).data)

    def post(self, request):
        serializer = OpeningHourSerializer(data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def put(self, request, pk):
        serializer = OpeningHourSerializer(self.get_object(pk), data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

    def delete(self, request, pk):
        self.get_object(pk).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AboutManagementAPIView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_STORE, read=ANY_MEMBER)]

    def get(self, request):
        try:
            about = About.objects.get(vendor__members__user=request.user, vendor__members__is_active=True)
            return Response(AboutSerializer(about, context={'request': request}).data)
        except About.DoesNotExist:
            return Response({"detail": "Profile not found"}, status=status.HTTP_404_NOT_FOUND)

    def put(self, request):
        try:
            about = About.objects.get(vendor__members__user=request.user, vendor__members__is_active=True)
        except About.DoesNotExist:
            return Response({"detail": "Profile not found"}, status=status.HTTP_404_NOT_FOUND)
        serializer = AboutSerializer(about, data=request.data, context={'request': request})
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class VendorProductReviewsAPIView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_CATALOG)]

    def get(self, request, *args, **kwargs):
        try:
            vendor  = request.user.current_vendor
            # Published reviews only; moderation is Negromart staff's job.
            reviews = ProductReview.objects.filter(vendor=vendor, moderation_status=ProductReview.APPROVED).select_related("product", "user")
            return Response(ProductReviewSerializer(reviews, many=True, context={'request': request}).data)
        except AttributeError:
            return Response({"non_field_errors": "Vendor not found."}, status=status.HTTP_404_NOT_FOUND)

    def patch(self, request, pk, *args, **kwargs):
        try:
            review     = ProductReview.objects.get(pk=pk, vendor=request.user.current_vendor)
            serializer = ProductReviewSerializer(review, data=request.data, partial=True, context={'request': request})
            if serializer.is_valid():
                serializer.save()
                return Response(serializer.data)
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        except ProductReview.DoesNotExist:
            return Response({"non_field_errors": "Review not found."}, status=status.HTTP_404_NOT_FOUND)


class StandardResultsSetPagination(PageNumberPagination):
    page_size            = 10
    page_size_query_param = 'page_size'
    max_page_size        = 100


class VendorOrderListAPIView(generics.ListAPIView):
    serializer_class   = VendorOrderSerializer
    pagination_class   = StandardResultsSetPagination
    permission_classes = [IsAuthenticated, require_capability(Capability.MANAGE_ORDERS)]
    filter_backends    = [DjangoFilterBackend, SearchFilter, OrderingFilter]
    filterset_fields   = ['status', 'payment_method']
    search_fields      = ['order_number', 'user__email']
    ordering_fields    = ['date_created', 'total', 'status']
    ordering           = ['-date_created']

    def get_queryset(self):
        try:
            vendor = get_vendor_or_404(self.request.user)
            # ?filter=to_ship | late — the action-center links (order/fulfilment.py).
            quick = self.request.query_params.get('filter')
            if quick == 'late':
                from order.fulfilment import late_orders
                base = late_orders(vendor)
            elif quick == 'to_ship':
                from order.fulfilment import awaiting_dispatch_orders
                base = awaiting_dispatch_orders(vendor)
            else:
                base = Order.objects.filter(vendors=vendor)
            return base.select_related(
                'user', 'address'
            ).prefetch_related(
                'order_products__product',
                'order_products__selected_delivery_option',
                'order_products__product__vendor',
                'shipments',  # ship_by / is_late
            )
        except Http404:
            raise
        except Exception as e:
            logger.error(f"Error fetching vendor orders: {e}")
            raise APIException("An error occurred while fetching vendor orders.")

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context['vendor'] = get_vendor_or_404(self.request.user)
        return context


class VendorOrderDetailView(APIView):
    permission_classes = [IsAuthenticated, require_capability(Capability.MANAGE_ORDERS)]

    def get(self, request, id):
        try:
            vendor = request.user.current_vendor
            order  = Order.objects.filter(vendors=vendor).select_related(
                'user', 'address'
            ).prefetch_related(
                'order_products__product', 'order_products__variant',
                'order_products__selected_delivery_option',
                'order_products__product__vendor',
            ).get(id=id)
            return Response(OrderSerializer(order, context={'request': request, 'vendor': vendor}).data)
        except Vendor.DoesNotExist:
            raise NotFound("Vendor account not found.")
        except Order.DoesNotExist:
            raise NotFound("Order not found.")
        except Exception as e:
            logger.error(f"Error fetching order {id}: {e}")
            raise APIException("An error occurred.")


from order.fulfilment import status_from_lines as _status_from_lines
from order.fulfilment import (  # noqa: E402
    SELLER_CANCEL_REASONS, SellerStatusError, check_seller_transition, seller_cancel_lines, seller_status,
)


def apply_seller_status(order, vendor, new_status, reason=None, note=''):
    """
    Move this store's part of `order` to `new_status` and tell the shopper.
    Raises SellerStatusError (not allowed / no reason) or DeliveryProviderError
    (the courier refused to cancel). Shared by the one-order and bulk endpoints.

    A store only changes its own part of an order: its lines and its shipments.
    With several stores in one order, the order's own status follows from all
    lines (see _status_from_lines).
    """
    check_seller_transition(seller_status(order, vendor), new_status)
    own_lines = order.order_products.filter(product__vendor=vendor).exclude(status='canceled')
    if new_status == 'canceled':
        label = SELLER_CANCEL_REASONS.get(reason)
        if not label:
            raise SellerStatusError("Choose why you're cancelling.")
        note = str(note or '').strip()[:120]
        # The courier is told first: an order cancelled here while its
        # parcel is still booked would still be picked up and delivered.
        cancel_open_shipments(order, vendor=vendor)
        # Stock back, refund queued for prepaid orders.
        seller_cancel_lines(order, vendor, f"{label} ({note})" if note else label)
    else:
        line_status = 'delivered' if new_status == 'partially_delivered' else new_status
        own_lines.update(status=line_status)
    previous = order.status
    if order.vendors.exclude(pk=vendor.pk).exists():
        order.status = _status_from_lines(order)
    else:
        order.status = new_status
    order.save()
    new_status = order.status
    if new_status == previous:
        return order

    # ── Broadcast status change to customer tracking WebSocket ─────────
    from asgiref.sync import async_to_sync
    from channels.layers import get_channel_layer
    channel_layer = get_channel_layer()
    if channel_layer:
        async_to_sync(channel_layer.group_send)(f"order_tracking_{order.id}", {
            "type": "status_changed",
            "status": new_status,
            "order_id": order.id,
        })

    # ── Notify buyer of status change ─────────────────────────────────
    if order.user:
        from notification.utils import send_notification
        verb_map = {
            "delivered":          "customer_order_delivered",
            "canceled":           "customer_order_cancelled",
            "partially_delivered": "customer_tracking_update",
            "shipped":            "customer_order_shipped",
        }
        label_map = dict(Order.STATUS_CHOICES)
        send_notification(
            recipient=order.user,
            verb=verb_map.get(new_status, "customer_tracking_update"),
            target=order,
            data={
                "order_number": order.order_number,
                "status": new_status,
                "status_label": label_map.get(new_status, new_status),
                "message": f"Your order #{order.order_number} is now {label_map.get(new_status, new_status).lower()}.",
                "url": f"/dashboard/order-history/{order.id}/",
            }
        )
    return order


class UpdateOrderStatusAPIView(APIView):
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_ORDERS)]

    def put(self, request, id):
        vendor     = get_vendor_or_404(request.user)
        new_status = request.data.get('status')
        if new_status not in dict(Order.STATUS_CHOICES).keys():
            return Response({"error": "Invalid status choice."}, status=status.HTTP_400_BAD_REQUEST)
        order = Order.objects.filter(id=id, vendors=vendor).first()
        if order is None:
            return Response({"error": "Order not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            order = apply_seller_status(order, vendor, new_status,
                                        reason=request.data.get('reason'), note=request.data.get('note'))
        except SellerStatusError as exc:
            body = {"error": str(exc)}
            if new_status == 'canceled':
                body["reasons"] = SELLER_CANCEL_REASONS
            return Response(body, status=status.HTTP_400_BAD_REQUEST)
        except DeliveryProviderError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(OrderSerializer(order, context={'vendor': vendor, 'request': request}).data)


class BulkOrderStatusAPIView(APIView):
    """
    POST {ids: [...], status: 'processing' | 'shipped'}: the same step for many
    orders at once (accept new orders, mark packed ones shipped). Each order is
    checked on its own; ones that can't move are reported, not fatal.
    Cancelling stays one order at a time because it needs a reason.
    """
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_ORDERS)]
    MAX = 100

    def post(self, request):
        vendor = get_vendor_or_404(request.user)
        new_status = request.data.get('status')
        if new_status not in ('processing', 'shipped'):
            return Response({"error": "Bulk actions can accept orders or mark them shipped."},
                            status=status.HTTP_400_BAD_REQUEST)
        ids = request.data.get('ids')
        if not isinstance(ids, list) or not ids or len(ids) > self.MAX:
            return Response({"error": f"Pick between 1 and {self.MAX} orders."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            ids = list(dict.fromkeys(int(i) for i in ids))
        except (TypeError, ValueError):
            return Response({"error": "Invalid order ids."}, status=status.HTTP_400_BAD_REQUEST)

        orders = {o.pk: o for o in Order.objects.filter(pk__in=ids, vendors=vendor)}
        updated, skipped = [], []
        for pk in ids:
            order = orders.get(pk)
            if order is None:
                skipped.append({'id': pk, 'error': 'Order not found.'})
                continue
            if seller_status(order, vendor) == new_status:
                updated.append(pk)          # already there: nothing to do
                continue
            try:
                apply_seller_status(order, vendor, new_status)
                updated.append(pk)
            except (SellerStatusError, DeliveryProviderError) as exc:
                skipped.append({'id': pk, 'order_number': order.order_number, 'error': str(exc)})
        return Response({'updated': updated, 'skipped': skipped})


 
from .product_detail_serializers import ProductDetailAnalyticsSerializer

class ProductAnalyticsDetailView(APIView):
    """
    Returns deep analytics for a single product owned by the authenticated vendor.
 
    - Checks that the product belongs to the requesting vendor.
    - Entirely read-only — no POST/PUT/PATCH/DELETE.
    - Uses ProductDetailAnalyticsSerializer which aggregates all metrics in one pass.
    """
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.VIEW_ANALYTICS)]
 
    def get(self, request, pk):
        # Fetch the product — 404 if it doesn't exist at all
        product = get_object_or_404(
            Product.objects.select_related(
                'sub_category', 'brand', 'vendor'
            ).prefetch_related(
                'p_images',
                'variants__size',
                'variants__color',
                'productdeliveryoption_set__delivery_option',
            ),
            pk=pk,
        )
 
        # Ownership check — 403 if the product belongs to a different vendor
        vendor = getattr(request.user, 'current_vendor', None)
        if not vendor or product.vendor != vendor:
            raise PermissionDenied("You do not have permission to view this product's analytics.")
 
        serializer = ProductDetailAnalyticsSerializer(
            product,
            context={'request': request},
        )
        return Response(serializer.data)


# ─────────────────────────────────────────────────────────────────────────────
# Shipment Management — vendor creates/updates shipments & adds tracking events
# ─────────────────────────────────────────────────────────────────────────────

from order.models import Shipment, TrackingEvent
from order.serializers import ShipmentSerializer, TrackingEventSerializer


# Order status, delivery consequences and tracking events are shared with the
# delivery team (admin) and courier webhooks; see order/fulfilment.py.
from order.fulfilment import (  # noqa: E402
    book_shipment, broadcast_tracking, cancel_open_shipments, notify_tracking_event,
    on_shipment_delivered, recompute_order_status as _recompute_order_status, record_tracking_event,
)
from order.delivery import DeliveryProviderError, provider_for  # noqa: E402


class ShipmentAPIView(APIView):
    """
    GET  /api/v1/vendor/orders/<id>/shipment/              → list shipments
    POST /api/v1/vendor/orders/<id>/shipment/              → create shipment
    PUT  /api/v1/vendor/orders/<id>/shipment/<shipment_id>/ → update shipment
    """
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_ORDERS)]

    def _get_vendor_order(self, request, order_id):
        vendor = get_vendor_or_404(request.user)
        order  = get_object_or_404(Order, id=order_id, vendors__in=[vendor])
        return vendor, order

    def _broadcast_tracking(self, order):
        broadcast_tracking(order.id)

    def get(self, request, id):
        vendor, order = self._get_vendor_order(request, id)
        shipments = Shipment.objects.filter(order=order, vendor=vendor).prefetch_related(
            'tracking_events', 'items__product'
        )
        return Response(ShipmentSerializer(shipments, many=True).data)

    def post(self, request, id):
        vendor, order = self._get_vendor_order(request, id)

        # Orders flagged by the fraud check wait for Negromart (risk/).
        from risk.services import is_held
        if is_held(order.pk):
            return Response({"error": "This order is being checked by Negromart. Please don't ship it yet; "
                                      "we'll notify you when it's cleared."}, status=status.HTTP_409_CONFLICT)

        # Prevent duplicate — each vendor can only have one shipment per order
        # A cancelled one (e.g. the courier called it off) can be booked again;
        # book_shipment clears it out.
        existing = Shipment.objects.filter(order=order, vendor=vendor).first()
        if existing and (existing.status != 'canceled' or order.status == 'canceled'):
            return Response(
                {"error": "Shipment already exists for your store in this order.", "shipment_id": existing.shipment_id},
                status=status.HTTP_409_CONFLICT,
            )

        # Cancelled lines (by the customer or the store) are never shipped.
        vendor_items = list(order.order_products.filter(product__vendor=vendor).exclude(status='canceled'))
        if not vendor_items:
            return Response({"error": "There's nothing left to ship from your store in this order "
                                      "(it was cancelled)."}, status=status.HTTP_400_BAD_REQUEST)

        # The configured delivery provider (order/delivery/) books the delivery
        # and supplies tracking. Carrier and tracking number typed by the seller
        # only count when the seller is the one delivering; on a courier
        # shipment they would overwrite the courier's own.
        is_international = request.data.get('is_international', False)
        provider = provider_for(is_international=is_international)
        seller_delivers = provider.fulfilled_by == 'seller'
        try:
            shipment = book_shipment(
                order, vendor, vendor_items, provider,
                carrier=(request.data.get('carrier', '') if seller_delivers else '') or provider.name,
                carrier_code=(request.data.get('carrier_code', '') if seller_delivers else '') or provider.code,
                tracking_number=request.data.get('tracking_number', '') if seller_delivers else '',
                tracking_url=request.data.get('tracking_url', '') if seller_delivers else '',
                # A new shipment always starts at "label created"; only the party
                # making the delivery moves it on (see put / TrackingEventAddAPIView).
                status=(request.data.get('status') or 'label_created') if seller_delivers else 'label_created',
                estimated_delivery_date=request.data.get('estimated_delivery_date') or None,
                is_international=is_international,
            )
        except DeliveryProviderError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_502_BAD_GATEWAY)

        _recompute_order_status(order)
        self._broadcast_tracking(order)

        # Notify buyer: shipment created
        if order.user:
            from notification.utils import send_notification
            send_notification(
                recipient=order.user,
                verb="customer_order_shipped",
                target=order,
                data={
                    "order_number": order.order_number,
                    "vendor_name": vendor.name,
                    "carrier": shipment.carrier or "Your seller",
                    "tracking_number": shipment.tracking_number or "",
                    "message": f"{vendor.name} has shipped your order #{order.order_number}!",
                    "url": f"/dashboard/order-history/{order.id}/",
                }
            )

        return Response(ShipmentSerializer(shipment).data, status=status.HTTP_201_CREATED)

    def put(self, request, id, shipment_id):
        vendor, order = self._get_vendor_order(request, id)
        shipment = get_object_or_404(Shipment, shipment_id=shipment_id, order=order, vendor=vendor)

        # Delivery status releases the seller's earnings, so only whoever makes
        # the delivery may report it. On Negromart/courier shipments the seller
        # can still adjust the estimated date.
        if shipment.fulfilled_by != 'seller':
            blocked = [f for f in ('carrier', 'carrier_code', 'tracking_number', 'tracking_url', 'status',
                                   'shipped_at', 'delivered_at') if request.data.get(f) is not None]
            if blocked:
                return Response(
                    {"error": "Negromart Delivery updates this shipment's status and tracking."},
                    status=status.HTTP_403_FORBIDDEN,
                )

        for field in ('carrier', 'carrier_code', 'tracking_number', 'tracking_url', 'status',
                      'estimated_delivery_date', 'is_international', 'shipped_at', 'delivered_at'):
            val = request.data.get(field)
            if val is not None:
                setattr(shipment, field, val)
        shipment.save()

        if shipment.status == 'delivered':
            on_shipment_delivered(shipment)
        _recompute_order_status(order)
        self._broadcast_tracking(order)
        return Response(ShipmentSerializer(shipment).data)


class TrackingEventAddAPIView(APIView):
    """
    POST /api/v1/vendor/orders/<id>/shipment/<shipment_id>/event/
    Adds a tracking event and pushes a live update to the customer.
    """
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_ORDERS)]

    def post(self, request, id, shipment_id):
        vendor   = get_vendor_or_404(request.user)
        order    = get_object_or_404(Order, id=id, vendors__in=[vendor])
        shipment = get_object_or_404(Shipment, shipment_id=shipment_id, order=order, vendor=vendor)

        if shipment.fulfilled_by != 'seller':
            return Response(
                {"error": "Negromart Delivery adds tracking updates for this shipment."},
                status=status.HTTP_403_FORBIDDEN,
            )

        for field in ('status', 'description', 'event_date'):
            if not request.data.get(field):
                return Response({"error": f"'{field}' is required."}, status=status.HTTP_400_BAD_REQUEST)

        if request.data['status'] not in dict(TrackingEvent.STATUS_CHOICES).keys():
            return Response({"error": "Invalid event status."}, status=status.HTTP_400_BAD_REQUEST)

        event = record_tracking_event(
            shipment,
            status=request.data['status'],
            description=request.data['description'],
            location=request.data.get('location', ''),
            city=request.data.get('city', ''),
            country=request.data.get('country', ''),
            event_date=request.data['event_date'],
        )

        notify_tracking_event(shipment, event)
        broadcast_tracking(order.id)

        from order.serializers import TrackingEventSerializer
        return Response(TrackingEventSerializer(event).data, status=status.HTTP_201_CREATED)


class VendorAccountAPIView(APIView):
    """GET / partial-PUT on the core Vendor row (business details + documents)."""
    permission_classes = [IsAuthenticated, require_capability(Capability.MANAGE_STORE, read=ANY_MEMBER)]
    parser_classes = [MultiPartParser, FormParser]

    def _get_vendor(self, request):
        return get_vendor_or_404(request.user)

    def get(self, request):
        from .account_serializers import VendorAccountSerializer
        vendor = self._get_vendor(request)
        return Response(VendorAccountSerializer(vendor, context={'request': request}).data)

    def put(self, request):
        from .account_serializers import VendorAccountSerializer
        vendor = self._get_vendor(request)
        serializer = VendorAccountSerializer(
            vendor, data=request.data, partial=True, context={'request': request}
        )
        if serializer.is_valid():
            serializer.save()
            return Response(serializer.data)
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)


class VendorDeletionRequestView(APIView):
    """Submit an account deletion request — emails the admin team."""
    permission_classes = [IsAuthenticated, require_capability(Capability.CLOSE_STORE)]

    def post(self, request):
        from django.core.mail import EmailMessage
        from django.conf import settings as django_settings

        vendor = get_vendor_or_404(request.user)
        admin_email = getattr(django_settings, 'ADMIN_EMAIL', 'support@negromart.com')

        subject = f"[DELETION REQUEST] {vendor.name} (ID: {vendor.id})"
        body = (
            f"A seller has submitted an account deletion request.\n\n"
            f"Vendor Name : {vendor.name}\n"
            f"Vendor Email: {vendor.email}\n"
            f"Login Email : {request.user.email}\n"
            f"Vendor ID   : {vendor.id}\n"
            f"Vendor Type : {vendor.vendor_type}\n"
            f"Requested at: {timezone.now().strftime('%Y-%m-%d %H:%M UTC')}\n\n"
            f"Please review and process the deletion within 30 days per platform policy."
        )

        try:
            email = EmailMessage(
                subject=subject,
                body=body,
                from_email=django_settings.DEFAULT_FROM_EMAIL,
                to=[admin_email],
                reply_to=[vendor.email],
            )
            email.send()
            return Response(
                {'detail': 'Deletion request submitted. We will process it within 30 days.'},
                status=status.HTTP_200_OK,
            )
        except Exception as exc:
            logger.error(f"Deletion request email failed for vendor {vendor.id}: {exc}")
            return Response(
                {'detail': 'Failed to submit request. Please contact support@negromart.com directly.'},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class VendorNotificationPrefsView(APIView):
    """GET / PATCH vendor notification preferences stored as a JSON blob on the Vendor row."""
    permission_classes = [IsAuthenticated, require_capability(Capability.MANAGE_STORE, read=ANY_MEMBER)]

    DEFAULTS = {
        'new_order': True,
        'order_status_change': True,
        'payment_received': True,
        'new_review': True,
        'low_stock': True,
        'system_alerts': True,
        'marketing': False,
    }
    ALLOWED_KEYS = frozenset(DEFAULTS)

    def _merged(self, vendor):
        return {**self.DEFAULTS, **{k: v for k, v in vendor.notification_prefs.items() if k in self.ALLOWED_KEYS}}

    def get(self, request):
        vendor = get_vendor_or_404(request.user)
        return Response(self._merged(vendor))

    def patch(self, request):
        vendor = get_vendor_or_404(request.user)
        updates = {
            k: bool(v)
            for k, v in request.data.items()
            if k in self.ALLOWED_KEYS and isinstance(v, bool)
        }
        if not updates:
            return Response({'detail': 'No valid preference keys provided.'}, status=status.HTTP_400_BAD_REQUEST)
        vendor.notification_prefs = {**vendor.notification_prefs, **updates}
        vendor.save(update_fields=['notification_prefs'])
        return Response(self._merged(vendor))


class OrderSourcingAPIView(APIView):
    """
    POST /api/v1/vendor/orders/<id>/sourcing/
      {"status": "ordered" | "in_transit" | "arrived",
       "supplier_eta": "YYYY-MM-DD" | null, "supplier_tracking": "..."}   (each optional)
    Report progress on this store's imported / made-to-order items in the order
    (order/sourcing.py). The buyer is notified and their order page updates live.
    The supplier's date and tracking number are for the seller only.
    """
    permission_classes = [IsAuthenticated, IsVerifiedVendor, require_capability(Capability.MANAGE_ORDERS)]

    def post(self, request, id):
        from order.sourcing import SourcingError, advance, set_supplier_details
        vendor = get_vendor_or_404(request.user)
        order = get_object_or_404(Order, id=id, vendors__in=[vendor])
        details = {k: request.data[k] for k in ('supplier_eta', 'supplier_tracking') if k in request.data}
        new_status = request.data.get('status')
        if not new_status and not details:
            return Response({"error": "Nothing to update."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            with transaction.atomic():
                if details:
                    set_supplier_details(order, vendor, details)
                if new_status:
                    advance(order, vendor, new_status)
        except SourcingError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(OrderSerializer(order, context={'vendor': vendor, 'request': request}).data)


class SourcedItemsAPIView(APIView):
    """
    GET /api/v1/vendor/sourced-items/[?health=late,overdue,due_soon,on_track]
    Every imported / made-to-order item this store still has to get and ship,
    most urgent first, with its dates and days left (order/sourcing.py). This
    is the seller's "Imported orders" page; lines leave it once shipped.
    """
    permission_classes = [IsAuthenticated, require_capability(Capability.MANAGE_ORDERS)]
    LIMIT = 200

    def get(self, request):
        from order.sourcing import attention, health_counts, line_info
        from .order_serializers import ProductSerializer as LineProductSerializer

        vendor = get_vendor_or_404(request.user)
        today = timezone.localdate()
        rows = attention(vendor, today)
        counts = health_counts(rows)
        wanted = {h for h in request.query_params.get('health', '').split(',') if h}
        if wanted:
            rows = [r for r in rows if r[2] in wanted]

        items = []
        for line, dates, _ in rows[:self.LIMIT]:
            order = line.order
            variant = line.variant
            items.append({
                'id': line.id,
                'order_id': order.id,
                'order_number': order.order_number,
                'customer': (order.address.full_name if order.address else '') or (order.user.email if order.user else ''),
                'product': LineProductSerializer(line.product, context={'request': request}).data if line.product else None,
                'variant': ' / '.join(v for v in (
                    variant.size.name if variant and variant.size else '',
                    variant.color.name if variant and variant.color else '') if v),
                'quantity': line.quantity,
                'amount': line.amount,
                'sourcing': line_info(line, seller=True, today=today, dates=dates, shipped=False),
            })
        return Response({'counts': counts, 'total': sum(counts.values()), 'items': items})
