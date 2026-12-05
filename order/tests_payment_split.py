"""Seller-chosen payment options per product: full / pay on delivery / deposit (order/payment_split.py)."""

from decimal import Decimal
from unittest import mock

from rest_framework.test import APIClient

from address.models import Address
from order.models import Cart, CartItem, Order, OrderProduct, Refund
from order.payment_split import cash_to_collect, refuse_at_door, split_cart
from payments.tests_order_payment import paystack
from product.models import Product
from product.tests_flash_sales import FlashSaleTestCase

COD = '/api/v1/payments/place-order-cod/'
VERIFY = '/api/v1/payments/verify-payment/{}/'


def deposits(allowed=True):
    return mock.patch('order.payment_split.store_takes_deposits', return_value=allowed)


class PaymentSplitTests(FlashSaleTestCase):

    def setUp(self):
        super().setUp()
        Address.objects.create(user=self.customer, full_name='Ama', town='Accra', address='1 Test St',
                               mobile='+233550001111', status=True)
        self.api = APIClient()
        self.api.force_authenticate(self.customer)
        # Kettle (100, pay on delivery) + sofa (200, 50% deposit).
        self.sofa = Product.objects.create(
            title='Sofa', sub_category=self.sub, vendor=self.vendor, status='published', price=Decimal('200.00'),
            total_quantity=5, brand=self.brand, accepts_full=True, accepts_cod=False, deposit_percent=50)
        from product.models import ProductDeliveryOption
        ProductDeliveryOption.objects.create(product=self.sofa, delivery_option=self.courier, default=True)
        self.cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(cart=self.cart, product=self.product, quantity=1, delivery_option=self.courier)
        CartItem.objects.create(cart=self.cart, product=self.sofa, quantity=1, delivery_option=self.courier)

    def total(self):
        return Cart.objects.get(pk=self.cart.pk).calculate_grand_total()

    # ── The split ──

    def test_deposit_item_pays_its_share_now_the_rest_on_delivery(self):
        with deposits():
            split = split_cart(self.cart, user=self.customer)
        self.assertTrue(split.available)
        self.assertEqual(split.upfront, Decimal('100.00'))            # half the sofa
        self.assertEqual(split.balance, self.total() - Decimal('100.00'))

    def test_deposit_without_a_paid_plan_falls_back_to_full_payment(self):
        with deposits(False):
            split = split_cart(self.cart, user=self.customer)
        self.assertEqual(split.upfront, Decimal('200.00'))            # the whole sofa

    def test_not_offered_when_every_item_must_be_paid_in_full(self):
        Product.objects.filter(pk__in=[self.product.pk, self.sofa.pk]).update(accepts_cod=False, deposit_percent=0)
        split = split_cart(self.cart, user=self.customer)
        self.assertFalse(split.available)
        self.assertIn('paid online', split.reason)
        self.assertTrue(split.online)

    def test_cash_only_item_turns_off_paying_everything_online(self):
        Product.objects.filter(pk=self.product.pk).update(accepts_full=False, accepts_cod=True)
        with deposits():
            split = split_cart(self.cart, user=self.customer)
        self.assertFalse(split.online)
        self.assertIn('Flash Kettle', split.online_reason)
        self.assertTrue(split.available)                               # pay on delivery still works

    def test_shopper_gets_the_smallest_upfront_the_seller_allows(self):
        Product.objects.filter(pk=self.sofa.pk).update(accepts_cod=True)   # cash or 50%: cash wins
        with deposits():
            self.assertEqual(split_cart(self.cart, user=self.customer).upfront, Decimal('0'))

    def test_summary_tells_checkout_what_is_due_now(self):
        with deposits():
            res = self.api.get('/api/v1/order/summary/')
        self.assertEqual(res.data['pay_on_delivery']['upfront'], '100.00')
        self.assertTrue(res.data['pay_on_delivery']['available'])

    # ── Placing the order ──

    def test_cash_only_order_refused_when_a_deposit_is_due(self):
        with deposits():
            res = self.api.post(COD)
        self.assertEqual((res.status_code, res.data['code']), (400, 'deposit_required'))
        self.assertFalse(Order.objects.exists())

    def test_cash_only_order_still_works_for_pay_on_delivery_items(self):
        CartItem.objects.filter(product=self.sofa).delete()
        self.assertEqual(self.api.post(COD).status_code, 201)

    @mock.patch('payments.views.create_order_from_payment_task.delay')
    @mock.patch('payments.views.requests.get')
    def test_deposit_paid_online_makes_a_part_payment_order(self, get, _task):
        response = paystack('REF-DEP', 10000)
        response.json.return_value['data']['metadata'] = {'payment_plan': 'part'}
        get.return_value = response
        total = self.total()
        with deposits():
            res = self.api.get(VERIFY.format('REF-DEP'))
        self.assertEqual(res.status_code, 200, res.data)
        order = Order.objects.get(user=self.customer)
        self.assertEqual(order.payment_method, 'part_payment')
        self.assertEqual((order.total, order.amount_paid, order.balance_due),
                         (total, Decimal('100.00'), total - Decimal('100.00')))
        sofa = order.order_products.get(product=self.sofa)
        kettle = order.order_products.get(product=self.product)
        self.assertEqual((sofa.prepaid_amount, kettle.prepaid_amount), (Decimal('100.00'), Decimal('0.00')))

    @mock.patch('payments.views.requests.get')
    def test_paying_less_than_the_deposit_is_refused(self, get):
        response = paystack('REF-LOW', 5000)
        response.json.return_value['data']['metadata'] = {'payment_plan': 'part'}
        get.return_value = response
        with deposits():
            res = self.api.get(VERIFY.format('REF-LOW'))
        self.assertEqual(res.status_code, 400)
        self.assertFalse(Order.objects.exists())

    # ── After the order ──

    def part_paid_order(self):
        order = Order.objects.create(user=self.customer, total=Decimal('300.00'), payment_method='part_payment',
                                     amount_paid=Decimal('100.00'), balance_due=Decimal('200.00'),
                                     address=Address.objects.get(user=self.customer), is_ordered=True,
                                     order_number='INV-P')
        self.sofa_line = OrderProduct.objects.create(order=order, product=self.sofa, quantity=1,
                                                     price=Decimal('200.00'), amount=Decimal('200.00'),
                                                     prepaid_amount=Decimal('100.00'))
        self.kettle_line = OrderProduct.objects.create(order=order, product=self.product, quantity=1,
                                                       price=Decimal('100.00'), amount=Decimal('100.00'))
        return order

    def test_cancelling_refunds_only_what_was_paid_online(self):
        order = self.part_paid_order()
        self.api.post(f'/api/v1/order/{order.id}/cancel/', {'items': [self.kettle_line.id], 'reason': 'mistake'},
                      format='json')
        self.assertFalse(Refund.objects.exists())                     # nothing was paid for the kettle
        self.api.post(f'/api/v1/order/{order.id}/cancel/', {'items': [self.sofa_line.id], 'reason': 'mistake'},
                      format='json')
        self.assertEqual(sum(r.amount for r in Refund.objects.all()), 100.0)   # the deposit, no more

    def test_rider_collects_the_balance_only(self):
        order = self.part_paid_order()
        cash = cash_to_collect(order, [self.sofa_line, self.kettle_line], Decimal('15.00'))
        self.assertEqual(cash, Decimal('215.00'))                      # 100 left on the sofa + 100 kettle + 15

    def test_refused_at_door_keeps_delivery_cost_from_the_deposit(self):
        order = self.part_paid_order()
        from order.service import FeeResult
        with mock.patch.object(Order, 'calculate_vendor_delivery_fee',
                               return_value=FeeResult(total=Decimal('20.00'), dynamic_quotes={}, invalid_items=[])):
            refunded = refuse_at_door(order)
        self.assertEqual(refunded, Decimal('80.00'))
        order.refresh_from_db()
        self.assertEqual(order.status, 'canceled')
        from risk.rules import refused_cod_count
        self.assertEqual(refused_cod_count(self.customer), 1)

    # ── The seller's choice ──

    def test_seller_choices_are_checked(self):
        from vendor.product_serializers import ProductSerializer
        request = mock.Mock(user=mock.Mock(current_vendor=self.vendor), data={})

        def check(data, allowed=True):
            serializer = ProductSerializer(self.product, data=data, partial=True, context={'request': request})
            with deposits(allowed):
                serializer.is_valid()
            return serializer.errors

        self.assertIn('deposit_percent', check({'deposit_percent': 50}, allowed=False))   # paid plans only
        self.assertIn('deposit_percent', check({'deposit_percent': 40}))                   # 30 / 50 / 70
        self.assertIn('accepts_full', check({'accepts_full': False, 'accepts_cod': False, 'deposit_percent': 0}))
        self.assertEqual(check({'accepts_full': True, 'accepts_cod': True, 'deposit_percent': 70}), {})
