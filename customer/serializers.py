"""
Serializers for the customer app.

Handles serialization / deserialization of user profiles, addresses,
orders, products, delivery options, reviews, wishlists, and password
changes for the customer-facing API.
"""

import logging

from rest_framework import serializers
from product.models import *
from order.models import *
from django.contrib.auth import get_user_model
from django.db.models.query_utils import Q
from address.models import *
from userauths.models import Profile
from django.contrib.auth.password_validation import validate_password

logger = logging.getLogger(__name__)

User = get_user_model()



class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'first_name', 'last_name', 'email', 'phone']


EMAIL_CHANGE_ATTEMPTS = 5          # wrong current passwords per window
EMAIL_CHANGE_WINDOW = 15 * 60


class ProfileSerializer(serializers.ModelSerializer):
    first_name = serializers.CharField(source='user.first_name', required=False)
    last_name = serializers.CharField(source='user.last_name', required=False)
    email = serializers.EmailField(source='user.email', required=False)
    # Required only to change the email address: whoever controls the email
    # can reset the password, so a stolen session must not be able to move it.
    current_password = serializers.CharField(write_only=True, required=False, allow_blank=True,
                                             trim_whitespace=False)
    # Read-only: the phone number changes through the texted-code flow
    # (userauths/seller_signup_views.PhoneVerification*), never here.
    user = UserSerializer(read_only=True)
    profile_image = serializers.ImageField(required=False)

    class Meta:
        model = Profile
        fields = [
            'first_name',
            'last_name',
            'email',
            'current_password',
            'user',
            'profile_image',
            'mobile',
            'country',
            'date_of_birth',
            'gender',
            'address',
            'newsletter_subscription',
            'latitude',
            'longitude',
        ]

    def validate(self, attrs):
        from django.core.cache import cache
        user = self.instance.user if self.instance else None
        new_email = (attrs.get('user') or {}).get('email')
        password = attrs.pop('current_password', '')
        if user is None or new_email is None or new_email.strip().lower() == (user.email or '').lower():
            if new_email is not None:
                attrs['user'].pop('email')
            return attrs

        key = f'email_change_attempts:{user.pk}'
        if (cache.get(key) or 0) >= EMAIL_CHANGE_ATTEMPTS:
            raise serializers.ValidationError(
                {'current_password': "Too many attempts. Try again in 15 minutes."})
        if not password or not user.check_password(password):
            cache.add(key, 0, EMAIL_CHANGE_WINDOW)
            try:
                cache.incr(key)
            except ValueError:
                cache.set(key, 1, EMAIL_CHANGE_WINDOW)
            raise serializers.ValidationError(
                {'current_password': "Enter your current password to change your email address."})
        new_email = new_email.strip().lower()
        if User.objects.filter(email__iexact=new_email).exclude(pk=user.pk).exists():
            raise serializers.ValidationError({'email': "An account with this email already exists."})
        attrs['user']['email'] = new_email
        return attrs

    def update(self, instance, validated_data):
        # Extract user-related data
        user_data = validated_data.pop('user', {})

        # Update User model fields
        user = instance.user
        email_changed = 'email' in user_data and user_data['email'] != user.email
        for field in ('first_name', 'last_name', 'email'):
            value = user_data.get(field)
            if value is not None:
                setattr(user, field, value)
        if email_changed:
            # The new address is unproven until its code is entered.
            user.email_verified_at = None
        user.save()
        if email_changed:
            try:
                from userauths.verification import send_email_code
                send_email_code(user, enforce_cooldown=False)
            except Exception:
                logger.exception("Could not send email verification code for user=%s", user.pk)

        # Update Profile fields
        for field, value in validated_data.items():
            if field == 'profile_image' and value is None:
                continue  # Skip updating profile_image if no file is provided
            setattr(instance, field, value)
        instance.save()

        return instance


class ProductSerializer(serializers.ModelSerializer):

    class Meta:
        model = Product
        fields = '__all__'

class ColorSerializer(serializers.ModelSerializer):
    class Meta:
        model = Color
        fields = '__all__'

class SizeSerializer(serializers.ModelSerializer):
    class Meta:
        model = Size
        fields = '__all__'

class VariantSerializer(serializers.ModelSerializer):
    product = ProductSerializer()
    size = SizeSerializer()
    color = ColorSerializer()

    class Meta:
        model = Variants
        fields = '__all__'

class VariantImageSerializer(serializers.ModelSerializer):
    variant = VariantSerializer()

    class Meta:
        model = VariantImage
        fields = '__all__'

class ProductDeliveryOptionSerializer(serializers.ModelSerializer):
    delivery_date_range = serializers.SerializerMethodField()

    class Meta:
        model = ProductDeliveryOption
        fields = ['product', 'variant', 'delivery_option', 'default', 'delivery_date_range']

    # This method calls the get_delivery_date_range method from the model
    def get_delivery_date_range(self, obj):
        return obj.get_delivery_date_range()

class SavedProductSerializer(serializers.ModelSerializer):
    user = serializers.PrimaryKeyRelatedField(queryset=User.objects)



class SubCategorySerializer(serializers.ModelSerializer):
    class Meta:
        model = Sub_Category
        fields = '__all__'


#################################AUTH#########################################

class AddressSerializer(serializers.ModelSerializer):
    class Meta:
        model = Address
        fields = ['id', 'user','latitude','longitude','full_name', 'country', 'region', 'town', 'address', 'gps_address', 'email', 'mobile', 'status','date_added']
        read_only_fields = ['id', 'date_added']

class DeliveryOptionSerializer(serializers.ModelSerializer):
    delivery_range = serializers.CharField(source='get_delivery_date_range', read_only=True)
    delivery_status = serializers.CharField(source='get_delivery_status', read_only=True)

    class Meta:
        model = DeliveryOption
        fields = [
            'id',
            'name',
            'description',
            'min_days',
            'max_days',
            'cost',
            'delivery_range',
            'delivery_status',
        ]
        read_only_fields = ['delivery_range', 'delivery_status']

    def create(self, validated_data):
        """Create a new DeliveryOption."""
        try:
            return DeliveryOption.objects.create(**validated_data)
        except Exception as e:
            logger.error(f"Error creating DeliveryOption: {str(e)}")
            raise serializers.ValidationError(f"Failed to create delivery option: {str(e)}")

    def update(self, instance, validated_data):
        """Update an existing DeliveryOption."""
        try:
            instance.name = validated_data.get('name', instance.name)
            instance.description = validated_data.get('description', instance.description)
            instance.min_days = validated_data.get('min_days', instance.min_days)
            instance.max_days = validated_data.get('max_days', instance.max_days)
            instance.cost = validated_data.get('cost', instance.cost)
            instance.save()
            return instance
        except Exception as e:
            logger.error(f"Error updating DeliveryOption {instance.id}: {str(e)}")
            raise serializers.ValidationError(f"Failed to update delivery option: {str(e)}")


class OptimizedProductSerializer(serializers.ModelSerializer):
    class Meta:
        model = Product
        fields = ['id', 'title', 'image', 'price', 'variant']  # Limit fields for performance

class OptimizedVariantSerializer(serializers.ModelSerializer):
    size_name = serializers.CharField(source="size.name", read_only=True)
    color_name = serializers.CharField(source="color.name", read_only=True)

    class Meta:
        model = Variants
        fields = ['id', 'title', 'price', 'quantity', 'image', 'size_name', 'color_name', 'options', 'option_label']

    options = serializers.SerializerMethodField()
    option_label = serializers.SerializerMethodField()

    def get_options(self, obj):
        from product.variations import variant_options
        return variant_options(obj)

    def get_option_label(self, obj):
        from product.variations import option_label
        return option_label(obj)


class OrderProductSerializer(serializers.ModelSerializer):
    sourcing = serializers.SerializerMethodField()
    delivery_range = serializers.SerializerMethodField()
    delivery_status = serializers.SerializerMethodField()
    returns = serializers.SerializerMethodField()
    review = serializers.SerializerMethodField()
    product = OptimizedProductSerializer()
    variant = OptimizedVariantSerializer()
    selected_delivery_option = DeliveryOptionSerializer()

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
            'selected_delivery_option',
            'date_created',
            'date_updated',
            'delivery_range',
            'delivery_status',
            'returns',
            'review',
            'sourcing',
            'can_cancel',
            'canceled_by',
        ]

    can_cancel = serializers.SerializerMethodField()

    def get_can_cancel(self, obj):
        # Cancel until the store ships it (order/cancellation.py).
        from order.cancellation import can_cancel
        return can_cancel(obj)

    def get_review(self, obj):
        """
        Review state for this line on the single-order page: the customer's
        existing review of the product (if any) or whether they can write one.
        """
        if not self.context.get('include_returns') or not obj.product_id:
            return None
        from product.models import ProductReview
        from product.review_services import eligibility
        request = self.context.get('request')
        existing = ProductReview.objects.filter(user=request.user, product_id=obj.product_id).only(
            'id', 'moderation_status', 'rating').first()
        if existing:
            return {'review_id': existing.id, 'status': existing.moderation_status, 'rating': existing.rating,
                    'can_review': False}
        return {'review_id': None, 'status': None, 'rating': None,
                'can_review': eligibility(request.user, obj.product).can_review}

    def get_returns(self, obj):
        """
        Return state for this line, only on the single-order page
        (context include_returns=True) to keep the order list cheap.
          latest       – most recent return request, if any
          can_request  – a new return can be opened now (for a seller-fault reason)
          window_ends_at – last day a return can be requested
        """
        if not self.context.get('include_returns'):
            return None
        from order.returns import check_eligibility
        latest = obj.return_requests.order_by('-created_at').first()
        request = self.context.get('request')
        eligibility = check_eligibility(obj, request.user, 'damaged') if request else None
        return {
            'latest': latest and {
                'reference': latest.reference, 'status': latest.status,
                'status_label': latest.get_status_display(), 'seller_note': latest.seller_note,
                'refund_amount': str(latest.refund_amount),
            },
            'can_request': bool(eligibility and eligibility.allowed),
            'window_ends_at': eligibility.window_ends_at if eligibility else None,
            'accepts_change_of_mind': bool(obj.product and obj.product.return_period_days > 0),
        }

    def get_sourcing(self, obj):
        from order.sourcing import line_info
        return line_info(obj)

    def get_delivery_range(self, obj):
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

class OrderSerializer(serializers.ModelSerializer):
    order_products = OrderProductSerializer(many=True, read_only=True)
    overall_delivery_range = serializers.SerializerMethodField()
    overall_delivery_status = serializers.SerializerMethodField()
    address = AddressSerializer()

    class Meta:
        model = Order
        fields = [
            'id',
            'user',
            'order_number',
            'payment_id',
            'address',
            'payment_method',
            'total',
            'amount_paid',      # pay on delivery / part payments: paid online …
            'balance_due',      # … and still to pay (live: order/balance.py)
            'balance_paid_at',  # the rest was paid online before delivery
            'can_pay_balance',
            'pay_balance_reason',
            'status',
            'ip',
            'adminnote',
            'is_ordered',
            'date_created',
            'date_updated',
            'order_products',
            'overall_delivery_range',
            'overall_delivery_status',
            'can_cancel',
        ]

    can_cancel = serializers.SerializerMethodField()
    balance_due = serializers.SerializerMethodField()
    can_pay_balance = serializers.SerializerMethodField()
    pay_balance_reason = serializers.SerializerMethodField()

    def get_can_cancel(self, obj):
        from order.cancellation import can_cancel
        return any(can_cancel(line) for line in obj.order_products.all())

    def _balance(self, obj):
        if not hasattr(obj, '_balance_info'):
            from order.balance import balance_left, why_not
            if obj.payment_method not in Order.PAY_AT_DOOR:
                obj._balance_info = (Decimal('0'), 'This order is already paid.')
            else:
                left = balance_left(obj, list(obj.order_products.all()))
                obj._balance_info = (left, why_not(obj, left))
        return obj._balance_info

    def get_balance_due(self, obj):
        return f"{self._balance(obj)[0]:.2f}"

    def get_can_pay_balance(self, obj):
        return not self._balance(obj)[1]

    def get_pay_balance_reason(self, obj):
        return self._balance(obj)[1] or None

    def get_overall_delivery_range(self, obj):
        try:
            return obj.get_overall_delivery_range()
        except Exception as e:
            logger.error(f"Error getting overall delivery range for Order {obj.order_number}: {str(e)}")
            return None

    def get_overall_delivery_status(self, obj):
        """
        Get the overall delivery status for the order based on OrderProducts.
        """
        try:
            order_products = obj.order_products.all()
            if not order_products.exists():
                return "No products"

            # Get unique statuses from order products
            statuses = {product.get_delivery_status() for product in order_products}
            if len(statuses) == 1:
                return statuses.pop()  # Single status, e.g., "TODAY"
            if "OVERDUE" in statuses:
                return "OVERDUE"
            if "ONGOING" in statuses:
                return "ONGOING"
            if any(status.startswith("IN ") for status in statuses):
                # Find the earliest "IN X DAYS" status
                days = [
                    int(status.split("IN ")[1].split(" DAYS")[0])
                    for status in statuses if status.startswith("IN ")
                ]
                return f"IN {min(days)} DAYS" if days else "UPCOMING"
            return "UPCOMING"
        except Exception as e:
            logger.error(f"Error getting overall delivery status for Order {obj.order_number}: {str(e)}")
            return "Delivery status unavailable"




class ChangePasswordSerializer(serializers.Serializer):
    old_password = serializers.CharField(write_only=True)
    new_password = serializers.CharField(write_only=True, validators=[validate_password])
    confirm_new_password = serializers.CharField(write_only=True)

    def validate(self, attrs):
        request = self.context.get('request')
        user = request.user

        # Check if the old password is correct
        if not user.check_password(attrs['old_password']):
            raise serializers.ValidationError({"old_password": "Old password is not correct."})

        # Check if new password matches confirmation
        if attrs['new_password'] == attrs['old_password']:
            raise serializers.ValidationError({"new_password": "New password can't be same as old."})
        
        if attrs['new_password'] != attrs['confirm_new_password']:
            raise serializers.ValidationError({"new_password": "New password fields didn't match."})

        return attrs

    def save(self, **kwargs):
        request = self.context.get('request')
        user = request.user
        user.set_password(self.validated_data['new_password'])
        user.save()
        return user

class ProductReviewSerializer(serializers.ModelSerializer):
    product_name = serializers.CharField(source="product.title", read_only=True)
    
    class Meta:
        model = ProductReview
        fields = ['id', 'product', 'product_name', 'review', 'rating', 'status', 'date']
        read_only_fields = ['product_name', 'status', 'date']


class WishlistSerializer(serializers.ModelSerializer):
    user = serializers.PrimaryKeyRelatedField(queryset=User.objects.all())
    product = ProductSerializer()

    class Meta:
        model = Wishlist
        fields = '__all__'
