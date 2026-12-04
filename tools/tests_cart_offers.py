"""
Cart offers (tools/cart_offers.py): a store's special discount for shoppers
with its products in their cart.

Run with:  DB_HOST=localhost python manage.py test tools.tests_cart_offers --keepdb
"""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.core import mail
from django.core.cache import cache
from django.utils import timezone

from notification.models import Notification
from order.coupons import offers_for_products, quote_cart
from order.models import Cart, CartItem
from payments.models import SubscriptionPlan
from product.models import ClippedCoupon, Coupon, CouponRedemption, Product
from tools.models import CartOffer, CartOfferSend, ToolUsage
from tools.tests import ToolsTestCase
from vendor.models import Vendor, VendorMember
from vendor.tests_operations import make_user


class CartOfferTests(ToolsTestCase):

    def setUp(self):
        super().setUp()
        SubscriptionPlan.objects.filter(pk=self.plan.pk).update(can_offer_discounts=True)
        cache.set('exchange_rates', {'GHS': 1, 'USD': 0.1}, None)
        self.lamp = Product.objects.create(title='Ops Lamp', sub_category=self.sub, vendor=self.vendor,
                                           status='published', price=Decimal('40.00'), total_quantity=5)
        other = Vendor.objects.create(name='Other Shop', user=make_user(20), email='other@example.com',
                                      contact='+233550008888', is_approved=True, status='VERIFIED')
        self.theirs = Product.objects.create(title='Their Mug', sub_category=self.sub, vendor=other,
                                             status='published', price=Decimal('30.00'), total_quantity=5)
        self.ama = make_user(30)
        self.kofi = make_user(31)
        self.ama_cart = self.cart(self.ama, [self.product, self.theirs])
        self.kofi_cart = self.cart(self.kofi, [self.lamp])

    def cart(self, user, products, hours_ago=3):
        cart, _ = Cart.objects.get_or_create(user=user)
        for p in products:
            CartItem.objects.create(cart=cart, product=p, quantity=1)
        CartItem.objects.filter(cart=cart).update(created_at=timezone.now() - timedelta(hours=hours_ago))
        return cart

    def post(self, **data):
        from celery import current_app
        body = {'percent': 10, 'valid_days': 3, **data}
        eager = current_app.conf.task_always_eager
        current_app.conf.task_always_eager = True
        try:
            with self.captureOnCommitCallbacks(execute=True):
                return self.api.post('/api/v1/tools/cart-offers/', body, format='json')
        finally:
            current_app.conf.task_always_eager = eager

    def test_page_counts_shoppers_per_product_without_naming_them(self):
        # Not counted: added a minute ago, the store's own team, an inactive account.
        newcomer = make_user(32)
        self.cart(newcomer, [self.product], hours_ago=0)
        VendorMember.objects.get_or_create(vendor=self.vendor, user=make_user(33))
        teammate = VendorMember.objects.filter(vendor=self.vendor).exclude(user=self.owner).first().user
        self.cart(teammate, [self.product])
        res = self.api.get('/api/v1/tools/cart-offers/')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['shoppers'], 2)
        self.assertEqual({p['title']: p['shoppers'] for p in res.data['products']}, {'Ops Kettle': 1, 'Ops Lamp': 1})
        self.assertNotIn(self.ama.email, str(res.content))
        only_kettle = self.api.get(f'/api/v1/tools/cart-offers/?products={self.product.pk}').data
        self.assertEqual((only_kettle['shoppers'], only_kettle['selected_shoppers']), (2, 1))

    def test_offer_is_personal_and_applies_by_itself_at_checkout(self):
        res = self.post(product_ids=[self.product.pk], note='Thanks for shopping with us')
        self.assertEqual(res.status_code, 201, res.content)
        offer = CartOffer.objects.get(pk=res.data['id'])
        self.assertEqual((offer.status, offer.recipients, offer.emailed), ('sent', 1, 1))

        send = CartOfferSend.objects.get()
        self.assertEqual(send.user, self.ama, 'only shoppers with the chosen product')
        coupon = send.coupon
        self.assertEqual((coupon.only_for, coupon.vendor, coupon.max_uses), (self.ama, self.vendor, 1))
        self.assertEqual(list(coupon.applicable_products.all()), [self.product])
        self.assertTrue(ClippedCoupon.objects.filter(user=self.ama, coupon=coupon).exists())

        deal = quote_cart(self.ama_cart)
        self.assertEqual(deal.discount, Decimal('10.00'), '10% of the kettle, not the other store\'s mug')
        self.assertEqual(offers_for_products([self.product.pk]), {}, 'never a public badge')

        message = mail.outbox[-1]
        self.assertIn('10% off Ops Kettle in your cart', message.subject)
        html = message.alternatives[0][0]
        self.assertIn('No code needed', html)
        self.assertIn('Thanks for shopping with us', html)
        self.assertIn('you have items from Ops Shop in your cart', html)
        self.assertTrue(Notification.objects.filter(recipient=self.ama, verb='customer_store_offer').exists())

        # Someone else can't use it even with the code.
        self.kofi_cart.coupon = coupon
        self.assertEqual(quote_cart(self.kofi_cart).code.error.code, 'not_yours')

    def test_each_shopper_once_a_week_per_store(self):
        self.assertEqual(self.post().status_code, 201)
        self.assertEqual(CartOfferSend.objects.count(), 2)
        res = self.post()
        self.assertEqual(res.status_code, 400)
        self.assertIn('already got an offer from you', res.data['error'])
        self.assertEqual(self.api.get('/api/v1/tools/cart-offers/').data['waiting'], 2)

        CartOfferSend.objects.update(created_at=timezone.now() - timedelta(days=8))
        self.assertEqual(self.post().status_code, 201)

    def test_sms_from_the_store_allowance(self):
        SubscriptionPlan.objects.filter(pk=self.plan.pk).update(broadcast_sms_monthly_limit=10)
        type(self.ama).objects.filter(pk=self.ama.pk).update(phone='0244123456', phone_verified_at=timezone.now())
        self.assertEqual(self.api.get('/api/v1/tools/cart-offers/').data['sms_reachable'], 1)
        client = mock.MagicMock()
        client.send_sms.return_value = {'status': 'success'}
        with mock.patch('userauths.tasks._get_sms_client', return_value=client):
            res = self.post(with_sms=True, percent=15)
        offer = CartOffer.objects.get(pk=res.data['id'])
        self.assertEqual((offer.recipients, offer.sms_reserved, offer.sms_sent), (2, 1, 1))
        kwargs = client.send_sms.call_args.kwargs
        self.assertEqual(kwargs['recipients'], ['233244123456'])
        self.assertIn('Ops Shop: 15% off', kwargs['message'])
        self.assertIn('Stop:', kwargs['message'])
        self.assertLessEqual(len(kwargs['message']), 306)
        self.assertEqual(ToolUsage.used(self.vendor, 'broadcast_sms'), 1)

    def test_checks(self):
        self.assertIn('between 5 and 50', self.post(percent=80).data['error'])
        self.assertIn('own live products', self.post(product_ids=[self.theirs.pk]).data['error'])
        self.assertIn('does not include SMS', self.post(with_sms=True).data['error'])
        self.assertFalse(CartOffer.objects.exists())

        SubscriptionPlan.objects.filter(pk=self.plan.pk).update(can_offer_discounts=False)
        cache.clear()
        self.assertEqual(self.api.get('/api/v1/tools/cart-offers/').status_code, 403)

    def test_results_and_coupon_list_stay_tidy(self):
        self.post(product_ids=[self.product.pk])
        coupon = CartOfferSend.objects.get().coupon
        CouponRedemption.objects.create(coupon=coupon, user=self.ama, order=self.order, amount=Decimal('10.00'))
        row = self.api.get('/api/v1/tools/cart-offers/').data['results'][0]
        self.assertEqual((row['used'], row['discount_given'], row['sales']), (1, '10.00', '200.00'))
        self.assertEqual(row['products'], ['Ops Kettle'])

        # Personal coupons don't fill the seller's Coupons page or its 20-coupon limit.
        listed = self.api.get('/api/v1/vendor/coupons/').data['results']
        self.assertNotIn(coupon.code, [c['code'] for c in listed])
        self.assertTrue(Coupon.objects.filter(pk=coupon.pk, only_for=self.ama).exists())
