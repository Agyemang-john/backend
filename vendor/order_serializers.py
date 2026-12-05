from django.utils import timezone
from order.fulfilment import AWAITING_DISPATCH_ORDER_STATUSES, ship_by_for
from rest_framework import serializers
from django.contrib.auth import get_user_model
from order.models import Order, OrderProduct
from product.models import Product, Variants, DeliveryOption
from address.models import Address
import logging
from decimal import Decimal

User = get_user_model()
logger = logging.getLogger(__name__)

class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = Address
        fields = ['full_name', 'country', 'country_code', 'region', 'town', 'address', 'address_line2', 'landmark',
                  'gps_address', 'delivery_instructions', 'latitude', 'longitude', 'location_source', 'email', 'mobile']

class DeliveryOptionSerializer(serializers.ModelSerializer):
    delivery_range = serializers.CharField(source='get_delivery_date_range', read_only=True)
    delivery_status = serializers.CharField(source='get_delivery_status', read_only=True)

    class Meta:
        model = DeliveryOption
        fields = ['name', 'cost', 'min_days', 'max_days', 'delivery_range', 'delivery_status']

class VariantsSerializer(serializers.ModelSerializer):
    size_name = serializers.CharField(source='size.name', allow_null=True)
    color_name = serializers.CharField(source='color.name', allow_null=True)

    class Meta:
        model = Variants
        fields = ['title', 'image', 'size_name', 'color_name', 'price', 'options', 'option_label']

    options = serializers.SerializerMethodField()
    option_label = serializers.SerializerMethodField()

    def get_options(self, obj):
        from product.variations import variant_options
        return variant_options(obj)

    def get_option_label(self, obj):
        from product.variations import option_label
        return option_label(obj)

class ProductSerializer(serializers.ModelSerializer):
    class Meta:
        model = Product
        fields = ['title', 'image']

class OrderProductSerializer(serializers.ModelSerializer):
    product = ProductSerializer()
    variant = VariantsSerializer(allow_null=True)
    delivery_date_range = serializers.SerializerMethodField()
    delivery_status = serializers.SerializerMethodField()
    selected_delivery_option = DeliveryOptionSerializer(allow_null=True)
    sourcing = serializers.SerializerMethodField()

    def get_sourcing(self, obj):
        from order.sourcing import line_info
        return line_info(obj, seller=True)

    class Meta:
        model = OrderProduct
        fields = [
            'id',
            'product',
            'variant',
            'quantity',
            'price',
            'amount',
            'status',
            'delivery_date_range',
            'delivery_status',
            'selected_delivery_option',
            'sourcing',
            'canceled_by',      # 'customer' → shopper cancelled before it shipped (order/cancellation.py)
            'refund_reason',
            'prepaid_amount',   # part payments: paid online for this line
        ]

    def get_delivery_date_range(self, obj):
        try:
            return obj.get_delivery_range()
        except Exception as e:
            logger.error(f"Error getting delivery range for OrderProduct {obj.id}: {str(e)}")
            return None

    def get_delivery_status(self, obj):
        try:
            return obj.get_delivery_status()
        except Exception as e:
            logger.error(f"Error getting delivery status for OrderProduct {obj.id}: {str(e)}")
            return "Delivery status unavailable"

class ShipByMixin(serializers.Serializer):
    """
    ship_by: order date + the store's handling days (order/fulfilment.py).
    is_late: past ship_by and this store has not created its shipment yet.
    Needs `vendor` in the serializer context.
    """
    ship_by = serializers.SerializerMethodField()
    is_late = serializers.SerializerMethodField()

    def get_ship_by(self, obj):
        vendor = self.context.get('vendor')
        return ship_by_for(obj, vendor) if vendor else None

    def get_is_late(self, obj):
        vendor = self.context.get('vendor')
        if not vendor or obj.status not in AWAITING_DISPATCH_ORDER_STATUSES:
            return False
        if any(s.vendor_id == vendor.pk for s in obj.shipments.all()):
            return False
        return timezone.now() > ship_by_for(obj, vendor)


class StorePaymentMixin(serializers.Serializer):
    """For this store's items only: paid online, and cash still to collect on delivery (order/balance.py)."""
    store_payment = serializers.SerializerMethodField()

    def get_store_payment(self, obj):
        from order.balance import store_summary
        vendor = self.context.get('vendor')
        if vendor is None:
            return None
        lines = [l for l in obj.order_products.all() if l.product_id and l.product and l.product.vendor_id == vendor.pk]
        try:
            return store_summary(obj, vendor, lines)
        except Exception:
            logger.exception("store_payment failed for order %s", obj.pk)
            return None


class VendorOrderSerializer(StorePaymentMixin, ShipByMixin, serializers.ModelSerializer):
    grand_total = serializers.SerializerMethodField()
    user_email = serializers.CharField(source='user.email', read_only=True, allow_null=True)
    vendor_delivery_date_range = serializers.SerializerMethodField()
    vendor_delivery_status = serializers.SerializerMethodField()
    vendor_delivery_fee = serializers.SerializerMethodField()
    imported = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id',
            'order_number',
            'date_created',
            'grand_total',
            'status',
            'payment_method',
            'user_email',
            'vendor_delivery_date_range',
            'vendor_delivery_status',
            'vendor_delivery_fee',
            'ship_by',
            'is_late',
            'imported',
            'store_payment',
        ]
        read_only_fields = ['id', 'order_number', 'date_created', 'grand_total', 'status']

    def get_imported(self, obj):
        """True when this store has to get one of the items first (order/sourcing.py)."""
        vendor = self.context.get('vendor')
        return any(op.sourcing_status and op.product and op.product.vendor_id == getattr(vendor, 'pk', None)
                   for op in obj.order_products.all())

    def get_vendor_delivery_fee(self, obj):
        vendor = self.context.get('vendor')
        try:
            if vendor:
                fee_result = obj.calculate_vendor_delivery_fee(vendor)
                return fee_result.total  # Extract the total from FeeResult
            return Decimal(0)
        except Exception as e:
            logger.error(f"Error calculating vendor delivery fee for Order {obj.order_number}: {str(e)}")
            return Decimal(0)

    def get_grand_total(self, obj):
        vendor = self.context.get('vendor')
        try:
            if vendor:
                return obj.calculate_vendor_grand_total(vendor)
            return obj.total  # Fallback for non-vendor context
        except Exception as e:
            logger.error(f"Error calculating grand_total for Order {obj.order_number}: {str(e)}")
            return obj.total

    def get_vendor_delivery_date_range(self, obj):
        vendor = self.context.get('vendor')
        try:
            return obj.get_vendor_delivery_date_range(vendor)
        except Exception as e:
            logger.error(f"Error getting vendor delivery range for Order {obj.order_number}: {str(e)}")
            return None

    def get_vendor_delivery_status(self, obj):
        vendor = self.context.get('vendor')
        try:
            order_products = obj.order_products.filter(product__vendor=vendor)
            if not order_products.exists():
                return "No products"
            statuses = {product.get_delivery_status() for product in order_products}
            if len(statuses) == 1:
                return statuses.pop()
            if "OVERDUE" in statuses:
                return "OVERDUE"
            if "ONGOING" in statuses:
                return "ONGOING"
            if any(status.startswith("IN ") for status in statuses):
                days = [
                    int(status.split("IN ")[1].split(" DAYS")[0])
                    for status in statuses if status.startswith("IN ")
                ]
                return f"IN {min(days)} DAYS" if days else "UPCOMING"
            return "UPCOMING"
        except Exception as e:
            logger.error(f"Error getting vendor delivery status for Order {obj.order_number}: {str(e)}")
            return "Delivery status unavailable"

class OrderSerializer(StorePaymentMixin, ShipByMixin, serializers.ModelSerializer):
    order_products = serializers.SerializerMethodField()
    address = AddressSerializer()
    vendor_delivery_date_range = serializers.SerializerMethodField()
    vendor_total = serializers.SerializerMethodField()
    vendor_delivery_cost = serializers.SerializerMethodField()
    vendor_delivery_status = serializers.SerializerMethodField()
    grand_total = serializers.SerializerMethodField()
    # This store's part of the order and the reasons it may cancel with
    # (order/fulfilment.py); the dashboard offers only the next steps.
    seller_status = serializers.SerializerMethodField()
    cancel_reasons = serializers.SerializerMethodField()

    class Meta:
        model = Order
        fields = [
            'id',
            'order_number',
            'address',
            'status',
            'total',
            'payment_method',
            'store_payment',   # this store's items: paid online / to collect (order/balance.py)
            'date_created',
            'order_products',
            'vendor_delivery_date_range',
            'vendor_total',
            'vendor_delivery_cost',
            'vendor_delivery_status',
            'grand_total',
            'ship_by',
            'is_late',
            'seller_status',
            'cancel_reasons',
        ]

    def get_seller_status(self, obj):
        from order.fulfilment import seller_status
        vendor = self.context.get('vendor')
        return seller_status(obj, vendor) if vendor else obj.status

    def get_cancel_reasons(self, obj):
        from order.fulfilment import SELLER_CANCEL_REASONS
        return [{'value': k, 'label': v} for k, v in SELLER_CANCEL_REASONS.items()]

    def get_order_products(self, obj):
        vendor = self.context.get('vendor')
        request = self.context.get('request')
        try:
            order_products = OrderProduct.objects.filter(
                order=obj, product__vendor=vendor
            ).select_related(
                'product', 'variant', 'selected_delivery_option'
            ).prefetch_related(
                'product__vendor',
                'variant__size',
                'variant__color'
            )
            return OrderProductSerializer(order_products, many=True, context={'request': request}).data
        except Exception as e:
            logger.error(f"Error getting order products for Order {obj.order_number} and vendor {vendor.id if vendor else 'no vendor'}: {str(e)}")
            return []

    def get_vendor_delivery_date_range(self, obj):
        vendor = self.context.get('vendor')
        try:
            return obj.get_vendor_delivery_date_range(vendor)
        except Exception as e:
            logger.error(f"Error getting vendor delivery range for Order {obj.order_number}: {str(e)}")
            return None

    def get_vendor_total(self, obj):
        vendor = self.context.get('vendor')
        try:
            return obj.get_vendor_total(vendor) if vendor else obj.total_price
        except Exception as e:
            logger.error(f"Error getting vendor total for Order {obj.order_number}: {str(e)}")
            return Decimal(0)

    def get_vendor_delivery_cost(self, obj):
        vendor = self.context.get('vendor')
        try:
            if vendor:
                fee_result = obj.calculate_vendor_delivery_fee(vendor)
                return fee_result.total
            else:
                return obj.calculate_total_delivery_fee()
        except Exception as e:
            logger.error(f"Error getting vendor delivery cost for Order {obj.order_number}: {str(e)}")
            return Decimal(0)

    def get_vendor_delivery_status(self, obj):
        vendor = self.context.get('vendor')
        try:
            order_products = obj.order_products.filter(product__vendor=vendor)
            if not order_products.exists():
                return "No products"
            statuses = {product.get_delivery_status() for product in order_products}
            if len(statuses) == 1:
                return statuses.pop()
            if "OVERDUE" in statuses:
                return "OVERDUE"
            if "ONGOING" in statuses:
                return "ONGOING"
            if any(status.startswith("IN ") for status in statuses):
                days = [
                    int(status.split("IN ")[1].split(" DAYS")[0])
                    for status in statuses if status.startswith("IN ")
                ]
                return f"IN {min(days)} DAYS" if days else "UPCOMING"
            return "UPCOMING"
        except Exception as e:
            logger.error(f"Error getting vendor delivery status for Order {obj.order_number}: {str(e)}")
            return "Delivery status unavailable"

    def get_grand_total(self, obj):
        vendor = self.context.get('vendor')
        try:
            if vendor:
                return obj.calculate_vendor_grand_total(vendor)
            else:
                return obj.calculate_grand_total()
        except Exception as e:
            logger.error(f"Error calculating grand_total for Order {obj.order_number}: {str(e)}")
            return obj.total
