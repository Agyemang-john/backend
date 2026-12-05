"""
payments/views.py
API views for payment processing and subscription management:
- VerifyPaymentAPIView: verifies Paystack payment and triggers order creation
- SubscriptionPlanListView: lists available subscription plans
- InitiateSubscriptionView / VerifySubscriptionView: subscription payment flow
- CurrentSubscriptionView / CancelSubscriptionView / AutoRenewToggleView: manage subscriptions
- PaymentHistoryView / SavedCardsView: transaction and card management
- PaystackWebhookView: receives Paystack webhook events
"""

from order.sourcing import snapshot as sourcing_snapshot
import logging
import re
from decimal import Decimal, ROUND_HALF_UP
from django.db import connection, transaction
from django.shortcuts import redirect
from core.client_ip import client_ip
from .models import Payment
from django.conf import settings
import requests
from order.models import Cart, Order
from address.models import Address
from product.models import *
from .models import *
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from .tasks import build_paid_order, create_order_from_payment_task
# Billing is limited to team roles with the finance capability; owners always qualify.
from vendor.access import get_finance_vendor

logger = logging.getLogger(__name__)


class PlaceOrderCODAPIView(APIView):
    """
    POST /api/v1/payments/place-order-cod/
    Creates an order with Cash on Delivery payment method synchronously.
    Returns order_id and order_number immediately for the completion page.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from django.db import transaction
        from django.utils.crypto import get_random_string
        from order.models import CartItem, OrderProduct
        from order.pricing import price_and_reserve
        from order.stock import deduct_stock
        from product.models import Product, Variants
        from notification.utils import send_notification

        user = request.user

        cart = Cart.objects.filter(user=user).first()
        if not cart or not cart.cart_items.exists():
            return Response(
                {"status": "failed", "message": "Cart is empty or does not exist"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Items the seller has to import or make first: the buyer must have
        # accepted the longer wait at checkout (order/sourcing.py).
        from order.sourcing import cart_needs_ack
        if cart_needs_ack(cart.cart_items.select_related("product", "variant")) and not request.data.get("accept_sourcing"):
            return Response(
                {"status": "failed", "code": "sourcing_ack_required",
                 "message": "Some items ship from abroad or are made to order. Please confirm the delivery time."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Pay-on-delivery abuse gate (risk/): repeated refusals lose the option.
        from risk.services import cod_allowed
        allowed, why = cod_allowed(user)
        if not allowed:
            return Response({"status": "failed", "code": "cod_unavailable", "message": why},
                            status=status.HTTP_403_FORBIDDEN)

        # The checkout steps, checked again here (order/checkout_checks.py).
        from order.checkout_checks import address_problem, delivery_problem
        address = Address.objects.filter(user=user, status=True).first()
        problem = address_problem(address)
        if problem:
            return Response({"status": "failed", "code": "address_incomplete", "message": problem},
                            status=status.HTTP_400_BAD_REQUEST)
        problem = delivery_problem(cart.cart_items.select_related("product"))
        if problem:
            return Response({"status": "failed", "code": "delivery_missing", "message": problem},
                            status=status.HTTP_400_BAD_REQUEST)

        # Sellers decide per product (order/payment_split.py): an item that must
        # be paid in full or needs a deposit can't go on a cash-only order.
        from order.payment_split import split_cart
        split = split_cart(cart, user=user)
        if not split.available:
            return Response({"status": "failed", "code": "cod_unavailable", "message": split.reason},
                            status=status.HTTP_403_FORBIDDEN)
        if split.upfront > 0:
            return Response({"status": "failed", "code": "deposit_required", "upfront": str(split.upfront),
                             "message": f"Some sellers ask for part of the price online first "
                                        f"(GHS {split.upfront:,.2f}). Pay that now and the rest on delivery."},
                            status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                cart_items = cart.cart_items.select_related(
                    "product__vendor", "variant", "delivery_option"
                ).all()

                # Coupon (order/coupons.py), row-locked so its use limit holds
                # when several orders land at once. If it stopped working since
                # the shopper saw the total, say so rather than charge more.
                from order.coupons import redeem
                quote = cart.coupon_quote(lock=True)
                if quote.code_broken:
                    code = quote.code
                    return Response(
                        {"status": "failed", "code": "coupon_invalid",
                         "coupon": code.coupon.code, "reason": code.error.code,
                         "params": code.error.params,
                         "message": f"Coupon {code.coupon.code}: {code.error.message} "
                                    "Remove it or try another code, then place your order."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                total_amount = float(cart.calculate_grand_total(quote=quote))

                order = Order.objects.create(
                    user=user,
                    total=total_amount,
                    payment_method="cash_on_delivery",
                    payment_id=None,
                    status="pending",
                    address=address,
                    ip=client_ip(request)[:20],
                    is_ordered=True,
                )

                unique_vendors = set()
                order_products = []

                for item in cart_items:
                    product = item.product
                    variant = item.variant

                    if product.vendor:
                        unique_vendors.add(product.vendor)

                    # Flash price from the live sale; its units count towards max_quantity
                    price, amount = price_and_reserve(product, variant, item.quantity)

                    order_products.append(
                        OrderProduct(
                            order=order,
                            product=product,
                            variant=variant,
                            quantity=item.quantity,
                            price=price,
                            amount=amount,
                            discount=quote.share(item.pk),
                            seller_discount=quote.seller_share(item.pk),
                            selected_delivery_option_id=item.delivery_option.id if item.delivery_option else None,
                            **sourcing_snapshot(product, variant, item.delivery_option),
                        )
                    )

                    deduct_stock(product, variant, item.quantity)

                OrderProduct.objects.bulk_create(order_products)
                order.vendors.set(unique_vendors)
                redeem(order, quote.redemptions(), code_id=cart.coupon_id)
                if cart.coupon_id:
                    cart.coupon = None
                    cart.save(update_fields=["coupon"])

                while True:
                    order_number = f"INVOICE_NO-{get_random_string(8).upper()}"
                    if not Order.objects.filter(order_number=order_number).exists():
                        break

                order.order_number = order_number
                order.save()

                # Stores' own systems (seller API webhooks, tools/webhooks.py).
                from tools.webhooks import order_event_later
                order_event_later(order.pk, 'order.created')

                # Notify vendors
                for vendor in unique_vendors:
                    if hasattr(vendor, "user") and vendor.user:
                        send_notification(
                            recipient=vendor.user,
                            verb="vendor_new_order",
                            actor=user,
                            target=order,
                            data={
                                "order_number": order.order_number,
                                "total_amount": f"GHS {order.total:,.2f}",
                                "items_count": len(order_products),
                                "buyer_name": user.first_name or user.email,
                                "message": f"New COD order #{order.order_number} — GHS {order.total:,.2f}",
                                "url": f"https://seller.negromart.com/orders/{order.id}/detail/",
                            },
                        )

                # Notify buyer
                send_notification(
                    recipient=user,
                    verb="customer_order_placed",
                    target=order,
                    data={
                        "order_number": order.order_number,
                        "total_amount": f"GHS {order.total:,.2f}",
                        "message": f"Your order #{order.order_number} is confirmed! Pay GHS {order.total:,.2f} on delivery.",
                        "url": f"https://www.negromart.com/dashboard/order-history/{order.id}/",
                    },
                )

                CartItem.objects.filter(cart__user=user).delete()

                logger.info(f"COD order {order.order_number} created for user {user.id}")

                return Response(
                    {
                        "status": "success",
                        "message": "Order placed! You will pay when your order is delivered.",
                        "order_id": order.id,
                        "order_number": order.order_number,
                    },
                    status=status.HTTP_201_CREATED,
                )

        except Exception as exc:
            logger.error(f"COD order creation failed for user {user.id}: {exc}", exc_info=True)
            return Response(
                {"status": "failed", "message": "Failed to place order. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


ORDER_CURRENCY = 'GHS'           # carts are priced in cedis; the checkout charges GHS
AMOUNT_TOLERANCE_PESEWAS = 1     # the browser multiplies cedis by 100 in floating point
_REFERENCE_RE = re.compile(r'^[A-Za-z0-9._=-]{1,100}$')


def _pesewas(amount):
    return int((Decimal(str(amount)) * 100).quantize(Decimal('1'), rounding=ROUND_HALF_UP))


class VerifyPaymentAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, reference):
        user = request.user

        reference = str(reference).strip()
        if not _REFERENCE_RE.match(reference):
            return Response({"status": "failed", "message": "Invalid payment reference"},
                            status=status.HTTP_400_BAD_REQUEST)

        # Asked again (a retry, or the order page waiting for a queued order):
        # answer from what was recorded. The cart is empty by now, so this has
        # to come before the cart checks.
        existing = Payment.objects.filter(ref=reference).first()
        if existing is not None and existing.user_id == user.id:
            return Response(self._placed(existing, reference))

        # Basic validations
        cart = Cart.objects.filter(user=user).first()
        if not cart or not cart.cart_items.exists():
            return Response(
                {"status": "failed", "message": "Cart is empty or does not exist"},
                status=status.HTTP_400_BAD_REQUEST
            )

        address = Address.objects.filter(user=user, status=True).first()
        if not address:
            return Response(
                {"status": "failed", "message": "No active address found"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Verify payment with Paystack
        url = f"https://api.paystack.co/transaction/verify/{reference}"
        headers = {"Authorization": f"Bearer {settings.PAYSTACK_SECRET_KEY}"}

        try:
            response = requests.get(url, headers=headers, timeout=10)
            response.raise_for_status()
            data = response.json()
        except (requests.RequestException, ValueError) as e:
            logger.error(f"Paystack verification failed for ref {reference}: {e}")
            return Response(
                {"status": "failed", "message": "Payment verification failed"},
                status=status.HTTP_502_BAD_GATEWAY
            )

        payment_data = data.get("data") or {}
        if not data.get("status") or payment_data.get("status") != "success":
            return Response(
                {"status": "failed", "message": "Payment not successful"},
                status=status.HTTP_400_BAD_REQUEST
            )
        # Paystack echoes the reference it verified; it must be the one we asked about.
        if payment_data.get("reference") != reference:
            return Response({"status": "failed", "message": "Payment verification failed"},
                            status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            # One reference, one order, whoever asks and however many times at
            # once: concurrent verifies of the same reference queue up here.
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [f"paystack:{reference}"])

            existing = Payment.objects.filter(ref=reference).first()
            if existing is not None and existing.user_id != user.id:
                logger.warning("Payment ref %s replayed by user=%s (owner user=%s)",
                               reference, user.id, existing.user_id)
                return Response({"status": "failed", "message": "This payment has already been used"},
                                status=status.HTTP_409_CONFLICT)
            # A subscription payment is not a payment for goods.
            if PaymentTransaction.objects.filter(paystack_reference=reference).exists():
                return Response({"status": "failed", "message": "This payment has already been used"},
                                status=status.HTTP_409_CONFLICT)
            # Nor is paying the rest of an earlier order (order/balance.py).
            from order.models import BalancePayment
            if BalancePayment.objects.filter(reference=reference).exists():
                return Response({"status": "failed", "message": "This payment has already been used"},
                                status=status.HTTP_409_CONFLICT)

            if existing is not None:
                return Response(self._placed(existing, reference))

            # The amount was chosen in the browser, so check it against what
            # the cart costs now, in the currency the cart is priced in. The
            # coupons are checked leniently (order/coupons.py strict=False): the
            # shopper already paid the discounted price, so a coupon that hit
            # its end date, budget or use limit mid-payment is still honoured.
            quote = cart.coupon_quote(strict=False)
            expected = _pesewas(cart.calculate_grand_total(quote=quote))
            paid = int(payment_data.get("amount") or 0)
            currency = (payment_data.get("currency") or "").upper()

            # Pay on delivery with something due now (deposits / pay-in-full
            # items, order/payment_split.py): the browser charged only the
            # upfront part. Paying the whole amount is always a full payment.
            split = None
            metadata = payment_data.get("metadata")
            wants_part = isinstance(metadata, dict) and metadata.get("payment_plan") == "part"
            if wants_part and paid + AMOUNT_TOLERANCE_PESEWAS < expected:
                from order.payment_split import split_cart
                split = split_cart(cart, quote=quote, user=user)
                if split.is_part_payment:
                    expected = _pesewas(split.upfront)
                else:
                    split = None
            if currency != ORDER_CURRENCY or expected <= 0 or paid + AMOUNT_TOLERANCE_PESEWAS < expected:
                logger.warning(
                    "Order payment mismatch ref=%s user=%s paid=%s %s expected=%s %s",
                    reference, user.id, paid, currency, expected, ORDER_CURRENCY,
                )
                return Response(
                    {"status": "failed",
                     "message": "The amount paid does not match your cart. Contact support with your "
                                "payment reference if you were charged."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            payment = Payment.objects.create(
                user=user,
                ref=reference,
                verified=True,
                amount=paid // 100,
                email=(payment_data.get("customer") or {}).get("email") or user.email,
            )

            # Prices are fixed here, at payment time, so the order matches what
            # was charged even if a flash sale ends a moment later.
            cart_items_data = []
            for item in cart.cart_items.select_related('product', 'variant').all():
                pricing = item.pricing
                cart_items_data.append({
                    "product_id": item.product.id,
                    "variant_id": item.variant.id if item.variant else None,
                    "quantity": item.quantity,
                    "delivery_option_id": item.delivery_option.id if item.delivery_option else None,
                    "amount": str(pricing['amount']),
                    "flash_sale_id": pricing['flash_sale'].id if pricing['flash_sale'] else None,
                    "flash_units": pricing['flash_units'],
                    "discount": str(quote.share(item.pk)),
                    "seller_discount": str(quote.seller_share(item.pk)),
                    # Part payments: this line's share paid online now.
                    "prepaid": str(split.lines.get(item.pk, 0)) if split else None,
                })
            order_args = dict(
                user_id=user.id,
                payment_data=payment_data,
                payment_id=payment.id,
                cart_items_data=cart_items_data,
                address_id=address.id,
                ip=client_ip(request)[:20],
                reference=reference,
                coupons=quote.redemptions(),
                code_id=cart.coupon_id,
                part_payment=({"total": str(split.total), "amount_paid": str(split.upfront),
                               "balance_due": str(split.balance)} if split else None),
            )
            if cart.coupon_id:
                # The cart outlives the order; don't carry the code to the next one.
                Cart.objects.filter(pk=cart.pk).update(coupon=None)

            # Build the order now, so the thank-you page has its number and
            # receipt straight away. The payment is recorded whatever happens:
            # if building fails, only the savepoint rolls back and the order
            # is retried in the background (the page waits for it).
            order = None
            try:
                with transaction.atomic():
                    order = build_paid_order(**order_args)
            except Exception:
                logger.exception("Order build failed for payment %s; queued for retry", reference)
                transaction.on_commit(lambda: create_order_from_payment_task.delay(**order_args))

        return Response(self._placed(payment, reference, order), status=status.HTTP_200_OK)

    @staticmethod
    def _placed(payment, reference, order=None):
        if order is None:
            order = Order.objects.filter(payment_id=payment.id).first()
        return {
            "status": "success",
            "message": "Order placed." if order else "Payment received. Your order is being processed...",
            "order_id": order.id if order else None,
            "order_number": order.order_number if order else None,
            "reference": reference,
        }

# subscriptions/views.py
"""
Thin views. All logic lives in services.py.
Views only handle: auth, serializer validation, calling service, returning response.
"""

import logging
from django.views.decorators.csrf import csrf_exempt
from django.utils.decorators import method_decorator

from rest_framework import status
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny

from .serializers import (
    SubscriptionPlanSerializer,
    VendorSubscriptionSerializer,
    ActiveSubscriptionSerializer,
    SubscriptionUsageSerializer,
    PaymentTransactionSerializer,
    PaystackAuthorizationSerializer,
    InitiateSubscriptionSerializer,
    CancelSubscriptionSerializer,
    UpdateAutoRenewSerializer,
)
from .models import (
    SubscriptionPlan,
    VendorSubscription,
    SubscriptionUsage,
    PaymentTransaction,
    PaystackAuthorization,
)
from . import services

logger = logging.getLogger(__name__)


# ─────────────────────────────────────────────────────────────────────────────
# 1. Plan listing — public endpoint
# ─────────────────────────────────────────────────────────────────────────────

class SubscriptionPlanListView(APIView):
    """
    GET /api/v1/payments/plans/
    Returns all active plans + the vendor's current subscription in one request.
    - Plans list is public (AllowAny)
    - current_subscription is only populated when the request is authenticated
      (anonymous vendors get null — no error)
    """
    permission_classes = [AllowAny]

    def get(self, request):
        # Each card shows what the plan really gives: its own features plus the
        # lower tiers' (payments/entitlements.with_lower_tiers).
        from .entitlements import with_lower_tiers
        plans = [with_lower_tiers(p) for p in services.get_active_plans()]
        plans_data = SubscriptionPlanSerializer(plans, many=True).data

        # Populate current_subscription when authenticated
        current_subscription = None
        if request.user and request.user.is_authenticated:
            vendor = getattr(request.user, 'current_vendor', None)
            if vendor:
                active_sub = VendorSubscription.objects.filter(
                    vendor=vendor, status='active'
                ).select_related('plan').first()
                if active_sub:
                    current_subscription = ActiveSubscriptionSerializer(active_sub).data

        return Response({
            "plans": plans_data,
            "current_subscription": current_subscription,
        })


# ─────────────────────────────────────────────────────────────────────────────
# 2. Initiate subscription — vendor clicks "Subscribe now"
# ─────────────────────────────────────────────────────────────────────────────

class InitiateSubscriptionView(APIView):
    """
    POST /api/subscriptions/initiate/
    Body: { plan_id: int, billing: "monthly" | "yearly" }
    Returns: { authorization_url, reference }
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = InitiateSubscriptionSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        vendor = get_finance_vendor(request)
        if not vendor:
            return Response(
                {"error": "User has no associated vendor account."},
                status=status.HTTP_403_FORBIDDEN,
            )

        try:
            result = services.initiate_subscription(
                vendor=vendor,
                plan_id=serializer.validated_data["plan_id"],
                billing=serializer.validated_data["billing"],
            )
            return Response(result, status=status.HTTP_200_OK)
        except services.SubscriptionChangeError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"InitiateSubscription error: {e}")
            return Response(
                {"error": "We couldn't start the payment. Please try again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


# ─────────────────────────────────────────────────────────────────────────────
# 3. Verify payment — called after Paystack redirect
# ─────────────────────────────────────────────────────────────────────────────

class VerifySubscriptionView(APIView):
    """
    GET /api/subscriptions/verify/?ref=SUB-1-XXXXXXXX
    Called when Paystack redirects back to the frontend.
    The frontend hits this to confirm activation before showing the success modal.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        reference = request.query_params.get("ref")
        if not reference:
            return Response(
                {"error": "Missing reference parameter."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        vendor = get_finance_vendor(request)
        if vendor is None:
            return Response({"error": "No vendor account found."}, status=status.HTTP_403_FORBIDDEN)

        try:
            result = services.verify_and_activate(reference, vendor=vendor)
            return Response(result, status=status.HTTP_200_OK)
        except services.SubscriptionVerifyError as e:
            logger.warning(f"VerifySubscription refused ref={reference} vendor={vendor.id}: {e}")
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"VerifySubscription error ref={reference}: {e}")
            return Response(
                {"error": "We couldn't confirm this payment. If you were charged, contact support."},
                status=status.HTTP_400_BAD_REQUEST,
            )


# ─────────────────────────────────────────────────────────────────────────────
# 4. Current subscription status — vendor dashboard
# ─────────────────────────────────────────────────────────────────────────────

class CurrentSubscriptionView(APIView):
    """
    GET /api/subscriptions/current/
    Returns the vendor's active subscription + usage.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        vendor = getattr(request.user, 'current_vendor', None)
        if not vendor:
            return Response(
                {"error": "No vendor account found."},
                status=status.HTTP_403_FORBIDDEN,
            )

        active_sub = VendorSubscription.objects.filter(
            vendor=vendor,
            status__in=VendorSubscription.LIVE_STATUSES,
        ).select_related('plan').first()

        usage = getattr(vendor, 'subscription_usage', None)

        return Response({
            "subscription": VendorSubscriptionSerializer(active_sub).data if active_sub else None,
            "usage": SubscriptionUsageSerializer(usage).data if usage else None,
        })


# ─────────────────────────────────────────────────────────────────────────────
# 5. Cancel subscription
# ─────────────────────────────────────────────────────────────────────────────

class CancelSubscriptionView(APIView):
    """
    POST /api/subscriptions/cancel/
    Body: { reason: string (optional) }
    Cancels auto-renewal; access continues until end_date.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = CancelSubscriptionSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        vendor = get_finance_vendor(request)
        if not vendor:
            return Response({"error": "No vendor account."}, status=status.HTTP_403_FORBIDDEN)

        try:
            sub = services.cancel_subscription(
                vendor=vendor,
                reason=serializer.validated_data.get("reason", ""),
            )
            return Response(
                {
                    "message": "Subscription cancelled. Access continues until end of billing period.",
                    "access_until": sub.end_date,
                    "subscription": ActiveSubscriptionSerializer(sub).data,
                },
                status=status.HTTP_200_OK,
            )
        except (ValueError, services.SubscriptionChangeError) as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"CancelSubscription error: {e}")
            return Response({"error": "We couldn't cancel the plan. Please try again."},
                            status=status.HTTP_400_BAD_REQUEST)


# ─────────────────────────────────────────────────────────────────────────────
# 6. Toggle auto-renew
# ─────────────────────────────────────────────────────────────────────────────

class AutoRenewToggleView(APIView):
    """
    PATCH /api/subscriptions/auto-renew/
    Body: { auto_renew: bool }
    """
    permission_classes = [IsAuthenticated]

    def patch(self, request):
        serializer = UpdateAutoRenewSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        vendor = get_finance_vendor(request)
        sub = VendorSubscription.objects.filter(
            vendor=vendor, status='active'
        ).first()

        if not sub:
            return Response({"error": "No active subscription."}, status=status.HTTP_404_NOT_FOUND)

        if serializer.validated_data["auto_renew"]:
            # Turning renewal back on also undoes a pending cancellation.
            sub.resume()
        else:
            # Without a renewal, a scheduled downgrade can't take effect.
            sub.auto_renew = False
            sub.scheduled_plan = None
            sub.save(update_fields=["auto_renew", "scheduled_plan", "updated_at"])

        return Response({
            "auto_renew": sub.auto_renew,
            "message": "Auto-renewal updated.",
        })


# ─────────────────────────────────────────────────────────────────────────────
# 6b. Plan changes: quote, saved-card checkout, resume, scheduled downgrade
# ─────────────────────────────────────────────────────────────────────────────

class PlanChangeQuoteView(APIView):
    """
    GET /api/v1/payments/quote/?plan_id=3&billing=monthly
    What switching to this plan costs today and when it takes effect, so the
    checkout can show the real amount before the seller pays.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        serializer = InitiateSubscriptionSerializer(data=request.query_params)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)
        vendor = get_finance_vendor(request)
        if not vendor:
            return Response({"error": "No vendor account."}, status=status.HTTP_403_FORBIDDEN)

        plan = services.get_plan_for_billing(
            serializer.validated_data["plan_id"], serializer.validated_data["billing"],
        )
        if plan.price == 0:
            sub = services.current_paid_subscription(vendor)
            return Response({
                "plan_id": plan.id, "plan_name": plan.name, "billing_cycle": plan.billing_cycle,
                "change_type": "cancel" if sub else "initial",
                "price": "0.00", "credit": "0.00", "amount_due": "0.00",
                "current_plan": sub.plan.name if sub else None,
                "current_billing_cycle": sub.plan.billing_cycle if sub else None,
                "effective_date": sub.end_date if sub else None,
                "period_end": None,
            })

        quote = services.quote_change(vendor, plan)
        return Response({
            **quote,
            "price": str(quote["price"]),
            "credit": str(quote["credit"]),
            "amount_due": str(quote["amount_due"]),
        })


class ChargeSavedCardView(APIView):
    """
    POST /api/v1/payments/charge-card/
    Body: { plan_id, billing, card_id }
    Charges a saved card directly — no Paystack redirect.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = InitiateSubscriptionSerializer(data=request.data)
        card_id = request.data.get("card_id")
        if not serializer.is_valid() or not card_id:
            errors = dict(serializer.errors) if not serializer.is_valid() else {}
            if not card_id:
                errors["card_id"] = ["This field is required."]
            return Response(errors, status=status.HTTP_400_BAD_REQUEST)

        vendor = get_finance_vendor(request)
        if not vendor:
            return Response({"error": "No vendor account."}, status=status.HTTP_403_FORBIDDEN)

        try:
            result = services.charge_saved_card(
                vendor, serializer.validated_data["plan_id"],
                serializer.validated_data["billing"], int(card_id),
            )
            return Response(result, status=status.HTTP_200_OK)
        except services.SubscriptionChangeError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except Exception as e:
            logger.error(f"ChargeSavedCard error vendor={vendor.id}: {e}", exc_info=True)
            return Response(
                {"error": "Payment could not be confirmed. Check Billing history before trying again."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class ResumeSubscriptionView(APIView):
    """POST /api/v1/payments/resume/ — undo a cancellation before the period ends."""
    permission_classes = [IsAuthenticated]

    def post(self, request):
        vendor = get_finance_vendor(request)
        if not vendor:
            return Response({"error": "No vendor account."}, status=status.HTTP_403_FORBIDDEN)
        try:
            sub = services.resume_subscription(vendor)
        except services.SubscriptionChangeError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "message": "Your subscription will renew as normal.",
            "subscription": ActiveSubscriptionSerializer(sub).data,
        })


class ScheduledChangeView(APIView):
    """DELETE /api/v1/payments/scheduled-change/ — keep the current plan after all."""
    permission_classes = [IsAuthenticated]

    def delete(self, request):
        vendor = get_finance_vendor(request)
        if not vendor:
            return Response({"error": "No vendor account."}, status=status.HTTP_403_FORBIDDEN)
        try:
            sub = services.clear_scheduled_change(vendor)
        except services.SubscriptionChangeError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({
            "message": "Scheduled plan change removed.",
            "subscription": ActiveSubscriptionSerializer(sub).data,
        })


# ─────────────────────────────────────────────────────────────────────────────
# 7. Payment history
# ─────────────────────────────────────────────────────────────────────────────

class PaymentHistoryView(APIView):
    """
    GET /api/subscriptions/payments/
    Returns paginated transaction history for the vendor.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        vendor = get_finance_vendor(request)
        if not vendor:
            return Response({"error": "No vendor account."}, status=status.HTTP_403_FORBIDDEN)

        transactions = PaymentTransaction.objects.filter(
            vendor=vendor
        ).select_related('subscription__plan').order_by('-created_at')[:50]

        return Response(PaymentTransactionSerializer(transactions, many=True).data)


# ─────────────────────────────────────────────────────────────────────────────
# 8. Saved cards
# ─────────────────────────────────────────────────────────────────────────────

class SavedCardsView(APIView):
    """
    GET  /api/subscriptions/cards/
    DELETE /api/subscriptions/cards/{id}/
    """
    permission_classes = [IsAuthenticated]

    def get(self, request):
        vendor = get_finance_vendor(request)
        cards = PaystackAuthorization.objects.filter(
            vendor=vendor, is_reusable=True
        ).order_by('-is_default', '-created_at')
        return Response(PaystackAuthorizationSerializer(cards, many=True).data)


class SavedCardDetailView(APIView):
    """DELETE /api/subscriptions/cards/{id}/"""
    permission_classes = [IsAuthenticated]

    def delete(self, request, card_id):
        vendor = get_finance_vendor(request)
        card = PaystackAuthorization.objects.filter(
            pk=card_id, vendor=vendor
        ).first()

        if not card:
            return Response({"error": "Card not found."}, status=status.HTTP_404_NOT_FOUND)

        was_default = card.is_default
        card.delete()

        # If we deleted the default card, promote the next one
        if was_default:
            next_card = PaystackAuthorization.objects.filter(
                vendor=vendor, is_reusable=True
            ).first()
            if next_card:
                next_card.is_default = True
                next_card.save(update_fields=["is_default"])

        return Response({"message": "Card removed."}, status=status.HTTP_204_NO_CONTENT)


class SetDefaultCardView(APIView):
    """PATCH /api/subscriptions/cards/{id}/set-default/"""
    permission_classes = [IsAuthenticated]

    def patch(self, request, card_id):
        vendor = get_finance_vendor(request)
        card = PaystackAuthorization.objects.filter(
            pk=card_id, vendor=vendor
        ).first()

        if not card:
            return Response({"error": "Card not found."}, status=status.HTTP_404_NOT_FOUND)

        PaystackAuthorization.objects.filter(vendor=vendor).update(is_default=False)
        card.is_default = True
        card.save(update_fields=["is_default"])

        return Response({"message": "Default card updated."})


# ─────────────────────────────────────────────────────────────────────────────
# 9. Paystack Webhook — no auth, signature verification in service
# ─────────────────────────────────────────────────────────────────────────────

@method_decorator(csrf_exempt, name='dispatch')
class PaystackWebhookView(APIView):
    """
    POST /api/webhooks/paystack/
    Paystack calls this endpoint for every payment event.
    IMPORTANT: Must be excluded from JWT auth middleware.
    """
    permission_classes = [AllowAny]
    authentication_classes = []     # No JWT — this is Paystack calling us

    def post(self, request):
        signature = request.headers.get("x-paystack-signature", "")
        raw_body = request.body

        try:
            result = services.handle_paystack_webhook(
                payload=request.data,
                signature=signature,
                raw_body=raw_body,
            )
            logger.info(f"Webhook handled: {result}")
            return Response({"status": "ok"}, status=status.HTTP_200_OK)

        except PermissionError as e:
            logger.warning(f"Webhook signature invalid: {e}")
            return Response({"error": "Invalid signature."}, status=status.HTTP_403_FORBIDDEN)

        except Exception as e:
            logger.error(f"Webhook processing error: {e}")
            # Always return 200 to Paystack even on errors
            # Otherwise Paystack will retry indefinitely
            return Response({"status": "ok"}, status=status.HTTP_200_OK)
