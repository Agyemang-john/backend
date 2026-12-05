from rest_framework.throttling import UserRateThrottle
from product.sourcing import info as sourcing_info, window as sourcing_window
from order.sourcing import cart_needs_ack
from decimal import Decimal
from django.shortcuts import get_object_or_404
from rest_framework import status
from .cart_utils import get_authenticated_cart_response, get_guest_cart_response, handle_authenticated_cart, handle_guest_cart, remove_from_guest_cart

from address.models import Address
from address.serializers import AddressSerializer
# from order.service import calculate_delivery_fee
from .models import Cart, CartItem, Order, OrderProduct, Shipment
from product.models import Product, Variants, ProductDeliveryOption
from rest_framework.response import Response
from rest_framework.permissions import IsAuthenticated, AllowAny
from .serializers import *
from .serializers import OrderTrackingSerializer
from product.utils import *
from django.http import HttpResponse
from reportlab.pdfgen import canvas
import os
from django.conf import settings
from userauths.models import Profile
from order.service import FeeCalculator
from rest_framework.views import APIView
import logging
logger = logging.getLogger(__name__)

class AddToCartView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        # flash_sale_id is still sent by the storefront but no longer needed:
        # cart lines are priced from the live sale (order/pricing.py).
        product_id = request.data.get("product_id")
        variant_id = request.data.get("variant_id")
        quantity_change = int(request.data.get("quantity", 1))

        if not product_id:
            return Response({"error": "product_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        # Only what the storefront shows can be bought: not drafts, rejected
        # or disabled listings, nor products of paused or suspended stores.
        product = get_object_or_404(Product.published, id=product_id)
        variant = get_object_or_404(Variants, id=variant_id, product=product) if variant_id else None
        item_key = f"{product.id}_{variant.id if variant else 'none'}"

        # Reject if the seller has paused their shop
        if product.vendor and product.vendor.shop_paused:
            return Response(
                {"error": "This seller's shop is temporarily closed. Please check back later."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Never let the cart hold more than is in stock: checkout would only
        # fail later (order/stock.py). Lowering the quantity is always allowed.
        stock_quantity = product.get_stock_quantity(variant)
        if quantity_change > 0:
            if request.user.is_authenticated:
                in_cart = CartItem.objects.filter(
                    cart__user=request.user, product=product, variant=variant,
                ).values_list("quantity", flat=True).first() or 0
            else:
                in_cart = request.session.get("guest_cart", {}).get(item_key, 0)
            if in_cart + quantity_change > stock_quantity:
                if stock_quantity <= 0:
                    detail = "This item is out of stock."
                elif in_cart >= stock_quantity:
                    detail = f"Only {stock_quantity} in stock. You already have the maximum in your cart."
                else:
                    detail = f"Only {stock_quantity} in stock. You can add {stock_quantity - in_cart} more."
                return Response({
                    "detail": detail,
                    "quantity": in_cart,
                    "available_stock": max(stock_quantity, 0),
                    "is_out_of_stock": True,
                }, status=status.HTTP_400_BAD_REQUEST)

        # Handle cart
        if request.user.is_authenticated:
            result = handle_authenticated_cart(request.user, product, variant, quantity_change)
            cart_item_id = result.get("cart_item_id")
        else:
            result = handle_guest_cart(request.session, item_key, quantity_change)
            cart_item_id = None

        # Stock check
        is_out_of_stock = (result["quantity"] >= stock_quantity > 0) or (stock_quantity <= 0)

        # Total cart items count
        if request.user.is_authenticated:
            total_cart_quantity = Cart.objects.get(user=request.user).total_quantity
        else:
            total_cart_quantity = sum(request.session.get("guest_cart", {}).values())

        return Response({
            "message": result["message"],
            "quantity": result["quantity"],           # ← This is the item's current quantity
            "is_in_cart": result["is_in_cart"],
            "is_out_of_stock": is_out_of_stock,
            "cart_item_id": cart_item_id,
            "total_cart_quantity": total_cart_quantity,
            "available_stock": max(stock_quantity, 0),
        })

class RemoveFromCartView(APIView):
    permission_classes = [AllowAny]  # Allow guests!

    def post(self, request):
        product_id = request.data.get("product_id")
        variant_id = request.data.get("variant_id")  # Can be None or string

        if not product_id:
            return Response({"error": "product_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            product = get_object_or_404(Product, id=product_id)
            variant = None
            if variant_id:
                variant = get_object_or_404(Variants, id=variant_id, product=product)

            item_key = f"{product.id}_{variant.id if variant else 'none'}"
            removed = False
            total_cart_quantity = 0

            # ——————— Logged-in User: Remove from DB ———————
            if request.user.is_authenticated:
                cart = Cart.objects.get(user=request.user)  # Must exist
                cart_item = get_object_or_404(
                    CartItem,
                    cart=cart,
                    product=product,
                    variant=variant
                )
                cart_item.delete()
                removed = True

                # Recalculate totals
                total_cart_quantity = cart.total_quantity
                cart_items = cart.cart_items.select_related('product', 'variant')
                packaging_fee = sum(item.product.packaging_fee * item.quantity for item in cart_items.all())

            # ——————— Guest User: Remove from Session ———————
            else:
                removed = remove_from_guest_cart(request.session, item_key)
                total_cart_quantity = sum(request.session.get("guest_cart", {}).values())

            if not removed:
                return Response({
                    "success": False,
                    "message": "Item not found in cart"
                }, status=status.HTTP_404_NOT_FOUND)

            # ——————— Common Response ———————
            if request.user.is_authenticated:
                cart_items = CartItem.objects.filter(cart__user=request.user).select_related('product', 'variant')
                packaging_fee = sum(item.product.packaging_fee * item.quantity for item in cart_items)
                total_amount = Cart.objects.get(user=request.user).total_price
                items_count = cart_items.count()
            else:
                packaging_fee = 0  # You can enhance this later if needed
                total_amount = 0
                items_count = len(request.session.get("guest_cart", {}))

            return Response({
                "success": True,
                "message": "Item removed from cart",
                "total_cart_quantity": total_cart_quantity,
                "cart": {
                    "items_count": items_count,
                    "total_amount": float(total_amount),
                    "packaging_fee": float(packaging_fee),
                }
            }, status=status.HTTP_200_OK)

        except Exception as e:
            logger.error(f"Cart update error: {e}", exc_info=True)
            return Response({
                "success": False,
                "error": "Something went wrong",
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


##############################################################################################
#######################################     CART QUANTITY ####################################
##############################################################################################

class CartQuantityView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            if request.user.is_authenticated:
                try:
                    cart = Cart.objects.get_for_request(request)
                    total_quantity = cart.total_quantity if cart else 0
                except Cart.DoesNotExist:
                    total_quantity = 0
            else:
                # Guest: Use Redis session (exactly like AddToCartView)
                guest_cart = request.session.get("guest_cart", {})
                total_quantity = sum(guest_cart.values())  # Sum of all item quantities

            return Response({
                "quantity": total_quantity
            }, status=status.HTTP_200_OK)

        except Exception as e:
            logger.error(f"CartQuantityView error: {str(e)}", exc_info=True)
            return Response({
                "detail": "Error retrieving cart quantity"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
##############################################################################################
#######################################     CART QUANTITY ####################################
##############################################################################################

class SyncGuestCartView(APIView):
    """
    Called automatically after login.
    Merges the guest session cart (Redis) into the user's database cart.
    No headers, no cookies, no frontend work needed.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        # Get guest cart from Redis session
        guest_cart = request.session.get("guest_cart", {})

        if not guest_cart:
            return Response({
                "message": "No guest cart to sync."
            }, status=status.HTTP_200_OK)

        # Get or create user's real cart
        cart = Cart.objects.get_or_create_for_request(request)
        merged_count = 0

        for item_key, quantity in guest_cart.items():
            try:
                # Parse item_key → "123_none" or "456_789"
                product_id_str, variant_id_str = item_key.split("_", 1)
                product_id = int(product_id_str)
                variant_id = int(variant_id_str) if variant_id_str != "none" else None
            except (ValueError, AttributeError):
                continue  # Skip malformed keys

            try:
                product = Product.published.get(id=product_id)
                variant = Variants.objects.get(id=variant_id, product=product) if variant_id else None
            except (Product.DoesNotExist, Variants.DoesNotExist):
                continue  # Skip invalid products

            # Set default delivery option
            default_option = ProductDeliveryOption.objects.filter(
                product=product, default=True
            ).first()

            # Add or update cart item
            cart_item, created = CartItem.objects.get_or_create(
                cart=cart,
                product=product,
                variant=variant,
                defaults={
                    "quantity": quantity,
                    "delivery_option": default_option.delivery_option if default_option else None,
                }
            )

            if not created:
                cart_item.quantity += quantity
                cart_item.save()

            if cart_item.quantity > 0:
                merged_count += 1

        # Clear the guest session cart
        if "guest_cart" in request.session:
            del request.session["guest_cart"]
        request.session.modified = True

        return Response({
            "message": "Guest cart synced successfully.",
            "merged_items": merged_count,
            "total_cart_quantity": cart.total_quantity
        }, status=status.HTTP_200_OK)


##############################################################################################
#######################################     CART VIEW ########################################
##############################################################################################
class CartView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        try:
            if request.user.is_authenticated:
                return get_authenticated_cart_response(request)
            else:
                return get_guest_cart_response(request)
        except Exception as e:
            logger.error(f"CartView error: {str(e)}", exc_info=True)
            return Response({
                "detail": "Error loading cart",
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

##############################################################################################
#######################################     CART VIEW ########################################
##############################################################################################

class NavInfo(APIView):
    """
    Returns user info + cart quantity for the navigation bar
    Works perfectly for:
    - Logged-in users → DB cart
    - Guest users     → Redis session cart (secure & fast)
    """
    permission_classes = [AllowAny]

    def get(self, request):
        is_authenticated = request.user.is_authenticated
        user = request.user if is_authenticated else None
        first_name = user.first_name if is_authenticated and user else None

        # ——————— Cart Quantity ———————
        if is_authenticated:
            try:
                cart = Cart.objects.get_for_request(request)
                cart_quantity = cart.total_quantity if cart else 0
            except Cart.DoesNotExist:
                cart_quantity = 0
        else:
            # Guest: Use Redis session (same as all other views)
            guest_cart = request.session.get("guest_cart", {})
            cart_quantity = sum(guest_cart.values())

        return Response({
            "isAuthenticated": is_authenticated,
            "name": first_name,
            "cartQuantity": cart_quantity,
        })


#####################CHECKOUT##################################
class CheckoutAPIView(APIView):
    permission_classes = [AllowAny]   # public
    def get(self, request):
        user = request.user
        default_address = Address.objects.filter(user=user, status=True).first()
        profile = get_object_or_404(Profile, user=user)
        cart = Cart.objects.get_for_request(request)
        if not cart:
            return Response({"error": "No cart found for this user"}, status=status.HTTP_404_NOT_FOUND)

        # Prioritize Address.country (CharField), then Profile.country, then 'GH'
        buyer_country = default_address.country if default_address and default_address.country else \
                        profile.country if profile and profile.country else 'GH'

        # Check and delete unavailable products
        deleted_items = cart.prevent_checkout_unavailable_products(default_address)

        cart_items = CartItem.objects.filter(cart=cart).select_related(
            'product__vendor__about', 'product__vendor__shipping_from_country', 'delivery_option', 'variant'
        ).prefetch_related('product__productdeliveryoption_set__delivery_option')
        if not cart_items.exists():
            return Response({"detail": "There are no items to checkout."}, status=status.HTTP_400_BAD_REQUEST)

        # Use default_address or dummy address for FeeCalculator
        address = default_address if default_address else type('DummyAddress', (), {
            'latitude': profile.latitude if profile and profile.latitude else 5.5600,
            'longitude': profile.longitude if profile and profile.longitude else -0.2050,
            'country': buyer_country
        })()

        try:
            total_delivery_fee_result = FeeCalculator.calculate_total_delivery_fee(
                cart_items, address, buyer_country_code=buyer_country
            )
            total_delivery_fee = total_delivery_fee_result.total
            dynamic_quotes = total_delivery_fee_result.dynamic_quotes
            invalid_items = total_delivery_fee_result.invalid_items
        except ValidationError as e:
            logger.error(f"Error calculating total delivery fee: {str(e)}")
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

        delivery_date_ranges = {}
        all_product_delivery_options = {}

        for item in cart_items:
            product = item.product
            vendor = product.vendor
            vendor_country = vendor.shipping_from_country.name if vendor.shipping_from_country else 'GH'
            is_international = buyer_country != vendor_country

            delivery_options_qs = product.productdeliveryoption_set.filter(
                delivery_option__type='international' if is_international else 'local'
            )
            delivery_options = delivery_options_qs.all()

            all_product_delivery_options[product.id] = ProductDeliveryOptionSerializer(
                delivery_options, many=True, context={'request': request}
            ).data

            selected_option = item.selected_delivery_option
            item_sourcing = sourcing_window(product, item.variant)
            if selected_option:
                # Use ProductDeliveryOption to handle buyer_country
                product_delivery_option = product.productdeliveryoption_set.filter(
                    delivery_option=selected_option
                ).first()
                if product_delivery_option:
                    date_range = product_delivery_option.get_delivery_date_range(
                        reference_date=timezone.now(),
                        buyer_country=buyer_country,
                        dynamic_min_days=dynamic_quotes.get(vendor.id, {}).get('min_days'),
                        dynamic_max_days=dynamic_quotes.get(vendor.id, {}).get('max_days'),
                        sourcing=item_sourcing,
                    )
                else:
                    date_range = selected_option.get_delivery_date_range(
                        reference_date=timezone.now(),
                        dynamic_min_days=dynamic_quotes.get(vendor.id, {}).get('min_days'),
                        dynamic_max_days=dynamic_quotes.get(vendor.id, {}).get('max_days'),
                        sourcing=item_sourcing,
                    )
            else:
                date_range = "Delivery option not selected"

            delivery_date_ranges[product.id] = date_range

        # Coupon entered at checkout (order/coupons.py; the shopper applies it
        # with CartCouponView). Same maths as the summary and the charge.
        clipped_coupons = Coupon.objects.filter(clips__user=user)
        quote = cart.coupon_quote()
        applied_coupon = quote.code.coupon if quote.code.ok else None
        discount_amount = quote.discount

        response_data = {
            # Some items are imported or made to order: checkout asks the
            # buyer to accept the wait (order/sourcing.py).
            'needs_sourcing_ack': cart_needs_ack(cart_items),
            'cart_items': CartItemSerializer(cart_items, many=True, context={'request': request}).data,
            'sub_total': cart.total_price,
            'total_delivery_fee': total_delivery_fee,
            'product_delivery_options': all_product_delivery_options,
            'total_packaging_fee': cart.calculate_packaging_fees(),
            'grand_total': cart.calculate_grand_total(quote=quote),
            'delivery_date_ranges': delivery_date_ranges,
            'buyer_country': buyer_country,
            'invalid_items': invalid_items,
            'clipped_coupons': CouponSerializer(clipped_coupons, many=True).data,
            'applied_coupon': CouponSerializer(applied_coupon).data if applied_coupon else None,
            'discount_amount': discount_amount,
            'deleted_items': deleted_items,
        }
        return Response(response_data, status=status.HTTP_200_OK)


class UpdateDeliveryOptionAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            # Parse and validate input data
            product_id = request.data.get('product_id')
            delivery_option_id = request.data.get('delivery_option_id')

            if not product_id or not delivery_option_id:
                return Response(
                    {"error": "Product ID and Delivery Option ID are required."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Retrieve the cart for the user
            cart = Cart.objects.get_for_request(request)
            if not cart:
                return Response(
                    {"error": "No cart found for this user"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # Retrieve the product
            product = get_object_or_404(Product, id=product_id)

            # Retrieve all cart items for the product
            cart_items = CartItem.objects.filter(cart=cart, product=product)
            if not cart_items.exists():
                return Response(
                    {"error": "No items found in the cart for the specified product."},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # Retrieve the delivery option
            delivery_option = get_object_or_404(DeliveryOption, id=delivery_option_id)

            if not ProductDeliveryOption.objects.filter(
                product=product, delivery_option=delivery_option
            ).exists():
                return Response(
                    {"error": "Selected delivery option is not available for this product."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Get buyer country: Address > Profile > 'GH'
            user = request.user
            default_address = Address.objects.filter(user=user, status=True).first()
            profile = Profile.objects.filter(user=user).first()
            buyer_country = (
                default_address.country if default_address and default_address.country
                else profile.country if profile and profile.country
                else 'GH'
            )

            # Validate international/local delivery for each cart item
            for cart_item in cart_items:
                vendor = cart_item.product.vendor
                vendor_country = (
                    vendor.shipping_from_country.name
                    if vendor and vendor.shipping_from_country
                    else 'GH'
                )
                is_international = buyer_country != vendor_country

                if is_international and delivery_option.type != 'international':
                    return Response(
                        {
                            "error": (
                                f"International delivery required for {cart_item.product.title} "
                                f"to {buyer_country}"
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                elif not is_international and delivery_option.type == 'international':
                    return Response(
                        {
                            "error": (
                                f"Local delivery required for {cart_item.product.title} "
                                f"in {buyer_country}"
                            )
                        },
                        status=status.HTTP_400_BAD_REQUEST,
                    )

            # Update delivery option for all matching cart items
            cart_items.update(delivery_option=delivery_option)

            return Response(
                {"message": "Delivery option updated successfully for all matching items."},
                status=status.HTTP_200_OK,
            )

        except DeliveryOption.DoesNotExist:
            return Response(
                {"error": "Selected delivery option does not exist."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except Exception as e:
            logger.error(f"Error updating delivery option: {str(e)}")
            return Response(
                {"error": "An unexpected error occurred."},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )


class CartSummaryAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        currency = request.headers.get('X-Currency', 'GHS')
        rates = get_exchange_rates()
        exchange_rate = Decimal(str(rates.get(currency, 1)))

        try:
            cart = Cart.objects.get_for_request(request)
        except Cart.DoesNotExist:
            return Response({'detail': 'Cart not found.'}, status=status.HTTP_404_NOT_FOUND)

        default_address = Address.objects.filter(user=user, status=True).first()
        user_profile = Profile.objects.filter(user=user).first()

        # Get country, latitude, longitude: Address > Profile > Accra
        if default_address and default_address.country and default_address.latitude and default_address.longitude:
            buyer_country = default_address.country
            latitude = default_address.latitude
            longitude = default_address.longitude
        elif user_profile and user_profile.country and user_profile.latitude and user_profile.longitude:
            buyer_country = user_profile.country
            latitude = user_profile.latitude
            longitude = user_profile.longitude
        else:
            buyer_country = 'GH'
            latitude = 5.5600
            longitude = -0.2050
            logger.warning(f"No valid address or profile coordinates for user {user.email}. Using Accra default.")

        # Create address object for FeeCalculator
        address = default_address if default_address else type('DummyAddress', (), {
            'latitude': latitude,
            'longitude': longitude,
            'country': buyer_country
        })()

        try:
            total_delivery_fee_result = FeeCalculator.calculate_total_delivery_fee(
                cart.cart_items.all(), address, buyer_country_code=buyer_country
            )
            total_delivery_fee = total_delivery_fee_result.total
            invalid_items = total_delivery_fee_result.invalid_items
        except ValidationError as e:
            logger.warning(f"Delivery fee calculation failed: {str(e)}. Falling back to zero.")
            total_delivery_fee = Decimal(0)
            invalid_items = []

        # Coupon entered at checkout (order/coupons.py): worked out once, so the
        # discount shown and the total charged always match.
        # Clipped coupons apply by themselves; a typed code goes on top.
        from .coupons import describe_deal
        quote = cart.coupon_quote()
        discount = quote.discount
        grand_total_cedis = cart.calculate_grand_total(quote=quote)
        coupons_info = describe_deal(quote, cart)
        for block in [coupons_info['coupon'], *coupons_info['clipped_coupons']]:
            if block:   # amounts in the shopper's currency, like the rest of the summary
                block['discount_display'] = str(round(Decimal(block['discount']) * exchange_rate, 2))

        summary = {
            "grand_total": round(grand_total_cedis * exchange_rate, 2) or 0.00,
            "grand_total_cedis": round(grand_total_cedis, 2) or 0.00,
            "discount": round(discount * exchange_rate, 2),
            "discount_cedis": round(discount, 2),
            **coupons_info,
            "delivery_fee": round(total_delivery_fee * exchange_rate, 2) or 0.00,
            "packaging_fee": round(Decimal(cart.calculate_packaging_fees()) * exchange_rate, 2) or 0.00,
            "total_price": round(Decimal(cart.total_price) * exchange_rate, 2) or 0.00,
            "total_quantity": cart.total_quantity or 0,
            "total_items": cart.total_items or 0,
            "currency": currency,
            "buyer_country": buyer_country,
            "invalid_items": invalid_items,
            # Imported / made-to-order items: the review step asks the buyer to
            # accept the wait before paying (order/sourcing.py).
            "sourcing_items": [
                {"id": item.id, "title": item.product.title, "sourcing": info}
                for item in cart.cart_items.select_related('product__sourced_from', 'variant')
                if (info := sourcing_info(item.product, item.variant))
            ],
        }
        # Pay on delivery as the sellers set it per product (order/payment_split.py):
        # whether it is offered, and what is paid now vs. to the rider (cedis).
        if cart.cart_items.exists():
            from .payment_split import split_cart
            split = split_cart(cart, quote=quote, user=user)
            summary["pay_on_delivery"] = split.as_dict()
            summary["pay_online"] = split.online_dict()
        return Response(summary, status=status.HTTP_200_OK)


class CouponOffersView(APIView):
    """
    GET ?products=1,2,3  the clip-coupon badge for each product (public), plus
    `clipped`: the ids this shopper has clipped (empty when signed out).
    """
    permission_classes = [AllowAny]

    def get(self, request):
        from .coupons import clipped_ids, offers_for_products
        raw = str(request.query_params.get('products') or '')
        ids = [int(x) for x in raw.split(',') if x.strip().isdigit()][:100]
        offers = offers_for_products(ids)
        user = request.user if request.user.is_authenticated else None
        return Response({
            'offers': {str(pid): offer for pid, offer in offers.items()},
            'clipped': clipped_ids(user) if user else [],
        })


class CouponClipView(APIView):
    """POST clips a coupon badge for the signed-in shopper; DELETE unclips it."""
    permission_classes = [IsAuthenticated]

    def post(self, request, pk):
        from .coupons import CouponError, clip
        try:
            coupon = clip(request.user, pk)
        except CouponError as exc:
            return Response({'code': exc.code, 'message': exc.message, 'params': exc.params},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response({'id': coupon.pk, 'clipped': True}, status=status.HTTP_201_CREATED)

    def delete(self, request, pk):
        from .coupons import unclip
        unclip(request.user, pk)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CartCouponView(APIView):
    """
    POST   {code}  apply a coupon to the signed-in shopper's cart
    DELETE         take it off
    The checkout summary then shows the discount and charges the lower total.
    """
    permission_classes = [IsAuthenticated]

    def post(self, request):
        from .coupons import CouponError, apply_to_cart
        cart, _ = Cart.objects.get_or_create(user=request.user)
        code = str(request.data.get('code') or '')[:50]
        try:
            quote = apply_to_cart(cart, code)
        except CouponError as exc:
            return Response({'code': exc.code, 'message': exc.message, 'params': exc.params},
                            status=status.HTTP_400_BAD_REQUEST)
        return Response({
            'message': f"Coupon {quote.coupon.code} applied: GHS {quote.discount:,.2f} off.",
            'code': quote.coupon.code,
            'discount': str(quote.discount),
        })

    def delete(self, request):
        from .coupons import remove_from_cart
        cart = Cart.objects.filter(user=request.user).first()
        if cart:
            remove_from_cart(cart)
        return Response(status=status.HTTP_204_NO_CONTENT)



###############################################################
#################### DEFAULT ADDRESS ##########################
###############################################################
class DefaultAddressAPIView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = request.user
        try:
            address = Address.objects.get(user=user, status=True)
        except Address.DoesNotExist:
            return Response(
                {"detail": "No default address found for this user."},
                status=status.HTTP_404_NOT_FOUND
            )

        serializer = AddressSerializer(address, context={'request': request})
        data = dict(serializer.data)
        # Paystack won't open without an email, and the address one is optional.
        data['pay_email'] = address.email or user.email
        return Response(data, status=status.HTTP_200_OK)


from reportlab.pdfgen import canvas
from reportlab.lib.pagesizes import A4

def truncate(text, max_length=40):
    return text if len(text) <= max_length else text[:max_length - 3] + "..."


class OrderReceiptAPIView(APIView):
    """
    The shopper's receipt. Kept at this URL for existing links; the document
    itself is the numbered, frozen receipt from invoices/ (with the VAT breakdown).
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):
        from invoices.services import issue
        from invoices.views import _pdf_response
        order = Order.objects.filter(id=order_id, user=request.user, is_ordered=True).select_related('address', 'user').first()
        if order is None:
            return Response({'detail': 'Order not found.'}, status=404)
        invoice = issue(order)
        if invoice is None:
            return Response({'detail': 'This order has no items yet.'}, status=404)
        return _pdf_response(invoice, download=True)


class OrderTrackingAPIView(APIView):
    """
    Returns real-time tracking data for a customer's order.
    Includes all shipments and their tracking event timelines.
    """
    permission_classes = [IsAuthenticated]

    def get(self, request, order_id):
        try:
            order = Order.objects.prefetch_related(
                'vendors',
                'shipments__tracking_events',
                'shipments__items__product',
                'shipments__vendor',
            ).get(id=order_id, user=request.user)
        except Order.DoesNotExist:
            return Response({'detail': 'Order not found.'}, status=status.HTTP_404_NOT_FOUND)

        serializer = OrderTrackingSerializer(order, context={'request': request})
        return Response(serializer.data, status=status.HTTP_200_OK)

class CancelSourcedItemView(APIView):
    """
    POST /api/v1/order/<order_id>/items/<item_id>/cancel/
    The buyer cancels an imported / made-to-order item: free before the seller
    orders it, or once it is past its promised date (order/sourcing.py).
    """
    permission_classes = [IsAuthenticated]

    def post(self, request, order_id, item_id):
        from .sourcing import SourcingError, cancel_line, line_info
        line = get_object_or_404(OrderProduct, pk=item_id, order_id=order_id, order__user=request.user)
        try:
            line = cancel_line(line, request.user)
        except SourcingError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response({"id": line.id, "status": line.status, "sourcing": line_info(line)})


class BalancePaymentThrottle(UserRateThrottle):
    rate = '20/hour'


class OrderBalanceView(APIView):
    """
    GET  /api/v1/order/<order_id>/balance/  → what is left to pay and whether it can be paid online now
    POST /api/v1/order/<order_id>/balance/  → start paying it: the server fixes the amount and the
                                             Paystack reference (order/balance.py)
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [BalancePaymentThrottle]

    def get_throttles(self):
        return super().get_throttles() if self.request.method == 'POST' else []

    def get(self, request, order_id):
        from .balance import balance_left, why_not
        order = get_object_or_404(Order, pk=order_id, user=request.user, is_ordered=True)
        left = balance_left(order)
        reason = why_not(order, left)
        return Response({"balance": f"{left:.2f}", "amount_paid": f"{order.amount_paid:.2f}",
                         "can_pay": not reason, "why_not": reason or None,
                         "paid_at": order.balance_paid_at})

    def post(self, request, order_id):
        from .balance import BalanceError, pesewas, start_payment
        order = get_object_or_404(Order, pk=order_id, user=request.user, is_ordered=True)
        try:
            bp = start_payment(order, request.user)
        except BalanceError as exc:
            return Response({"message": exc.message, "code": exc.code}, status=status.HTTP_409_CONFLICT)
        return Response({"reference": bp.reference, "amount": f"{bp.amount:.2f}",
                         "amount_pesewas": pesewas(bp.amount), "currency": "GHS",
                         "email": order.address.email if order.address and getattr(order.address, 'email', '')
                         else request.user.email})


class OrderBalanceVerifyView(APIView):
    """
    POST /api/v1/order/<order_id>/balance/verify/ {reference}
    Confirms the charge with Paystack and applies it (order/balance.py). Safe to repeat.
    """
    permission_classes = [IsAuthenticated]
    throttle_classes = [BalancePaymentThrottle]

    def post(self, request, order_id):
        from .balance import BalanceError, balance_left, confirm_payment, verify_with_paystack
        from .models import BalancePayment
        order = get_object_or_404(Order, pk=order_id, user=request.user, is_ordered=True)
        reference = str(request.data.get('reference') or '').strip()
        bp = BalancePayment.objects.filter(reference=reference, order=order, user=request.user).first()
        if bp is None:
            return Response({"message": "Payment not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            if bp.status == BalancePayment.PENDING:
                bp = confirm_payment(reference, verify_with_paystack(reference))
        except BalanceError as exc:
            code = status.HTTP_502_BAD_GATEWAY if exc.code == 'gateway' else status.HTTP_400_BAD_REQUEST
            return Response({"message": exc.message, "code": exc.code}, status=code)
        if bp.status == BalancePayment.FAILED:
            return Response({"message": "This payment didn't match what you owed. Contact support with reference "
                                        f"{bp.reference} if you were charged.", "code": "mismatch"},
                            status=status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        return Response({"status": bp.status, "paid": f"{bp.paid_amount:.2f}",
                         "balance": f"{balance_left(order):.2f}", "paid_in_full": bool(order.balance_paid_at)})


class CustomerCancelOrderView(APIView):
    """
    GET  /api/v1/order/<order_id>/cancel/  → reasons and which items can still be cancelled
    POST /api/v1/order/<order_id>/cancel/  {items: [line ids] (all cancellable when left out),
                                            reason, note?}
    The shopper cancels items until the store ships them (order/cancellation.py).
    """
    permission_classes = [IsAuthenticated]

    def _order(self, request, order_id):
        return get_object_or_404(Order, pk=order_id, user=request.user, is_ordered=True)

    def get(self, request, order_id):
        from .cancellation import CUSTOMER_CANCEL_REASONS, why_not
        from .payment_split import paid_online, refund_for
        order = self._order(request, order_id)
        lines = order.order_products.select_related('product', 'order').prefetch_related('shipments')
        items = []
        for line in lines:
            problem = why_not(line)
            # What was paid online for it: nothing for pay on delivery, the deposit for part payments.
            items.append({"id": line.id, "can_cancel": problem is None, "why_not": problem,
                          "refund": f"{refund_for(line):.2f}"})
        return Response({
            "reasons": [{"code": k, "label": v} for k, v in CUSTOMER_CANCEL_REASONS.items()],
            "prepaid": paid_online(order) > 0,
            "part_payment": order.payment_method == 'part_payment',
            "items": items,
        })

    def post(self, request, order_id):
        from .cancellation import CancelError, cancel_for_customer
        from .delivery.base import DeliveryProviderError
        order = self._order(request, order_id)
        ids = request.data.get('items')
        if ids is not None:
            if not isinstance(ids, list) or not ids:
                return Response({"error": "Choose the items to cancel."}, status=status.HTTP_400_BAD_REQUEST)
            try:
                ids = [int(i) for i in ids]
            except (TypeError, ValueError):
                return Response({"error": "Choose the items to cancel."}, status=status.HTTP_400_BAD_REQUEST)
        try:
            lines = cancel_for_customer(order, request.user, ids, request.data.get('reason', ''),
                                        request.data.get('note', ''))
        except CancelError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except DeliveryProviderError:
            return Response({"error": "The courier has already collected this parcel, so it can't be cancelled. "
                                      "You can return it once it arrives."},
                            status=status.HTTP_409_CONFLICT)
        order.refresh_from_db()
        return Response({"status": order.status, "cancelled": [l.id for l in lines]})
