"""
Paying the rest of a pay-on-delivery / part-paid order online before delivery (order/balance.py).

Run with:  DB_HOST=localhost python manage.py test order.tests_balance_payment --keepdb
"""
from decimal import Decimal
from unittest import mock

from rest_framework.test import APIClient

from address.models import Address
from order.balance import store_summary
from order.models import BalancePayment, Order, OrderProduct, Refund, Shipment
from order.payment_split import cash_to_collect, refund_for
from order.service import FeeResult
from product.models import Product
from product.tests_flash_sales import FlashSaleTestCase

FEE = FeeResult(total=Decimal('15.00'), dynamic_quotes={}, invalid_items=[])


def charge(reference, pesewas, currency='GHS', status='success'):
    response = mock.Mock()
    response.raise_for_status = mock.Mock()
    response.json.return_value = {'status': True, 'data': {
        'status': status, 'reference': reference, 'amount': pesewas, 'currency': currency}}
    return response


class BalancePaymentTests(FlashSaleTestCase):

    def setUp(self):
        super().setUp()
        self.fee = mock.patch.object(Order, 'calculate_vendor_delivery_fee', return_value=FEE)
        self.fee.start()
        self.paystack = mock.patch('order.balance.requests.get').start()
        self.notify = mock.patch('notification.utils.send_notification').start()
        self.addCleanup(mock.patch.stopall)
        address = Address.objects.create(user=self.customer, full_name='Ama', town='Accra', address='1 Test St',
                                          mobile='+233550001111', status=True)
        self.sofa = Product.objects.create(title='Sofa', sub_category=self.sub, vendor=self.vendor, status='published',
                                           price=Decimal('200.00'), total_quantity=5, brand=self.brand)
        # Sofa: 100 of 200 paid online. Kettle: pay on delivery. Delivery 15. Owed: 100 + 100 + 15.
        self.order = Order.objects.create(user=self.customer, total=Decimal('315.00'), payment_method='part_payment',
                                          amount_paid=Decimal('100.00'), balance_due=Decimal('215.00'),
                                          address=address, is_ordered=True, order_number='INV-B')
        self.sofa_line = OrderProduct.objects.create(order=self.order, product=self.sofa, quantity=1,
                                                     price=Decimal('200.00'), amount=Decimal('200.00'),
                                                     prepaid_amount=Decimal('100.00'))
        self.kettle_line = OrderProduct.objects.create(order=self.order, product=self.product, quantity=1,
                                                       price=Decimal('100.00'), amount=Decimal('100.00'))
        self.api = APIClient()
        self.api.force_authenticate(self.customer)
        self.url = f'/api/v1/order/{self.order.id}/balance/'

    def start(self, api=None):
        return (api or self.api).post(self.url)

    def verify(self, reference, pesewas, api=None, **kw):
        self.paystack.return_value = charge(reference, pesewas, **kw)
        return (api or self.api).post(self.url + 'verify/', {'reference': reference}, format='json')

    # ── What is left ──

    def test_shows_what_is_left(self):
        res = self.api.get(self.url)
        self.assertEqual((res.data['balance'], res.data['can_pay']), ('215.00', True))

    def test_server_fixes_amount_and_reference(self):
        res = self.start()
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual((res.data['amount'], res.data['amount_pesewas']), ('215.00', 21500))
        self.assertTrue(res.data['reference'].startswith(f'BAL-{self.order.id}-'))
        self.assertEqual(self.start().data['reference'], res.data['reference'])   # reopened window: same one

    # ── Paying it ──

    def test_paying_the_rest_marks_the_order_paid(self):
        ref = self.start().data['reference']
        res = self.verify(ref, 21500)
        self.assertEqual(res.status_code, 200, res.data)
        self.assertTrue(res.data['paid_in_full'])
        self.order.refresh_from_db()
        self.assertIsNotNone(self.order.balance_paid_at)
        self.assertEqual((self.order.amount_paid, self.order.balance_due), (Decimal('315.00'), Decimal('0.00')))
        lines = [OrderProduct.objects.get(pk=l.pk) for l in (self.sofa_line, self.kettle_line)]
        self.assertEqual([l.prepaid_amount for l in lines], [Decimal('200.00'), Decimal('100.00')])
        self.assertEqual(cash_to_collect(self.order, lines, Decimal('15.00')), Decimal('0'))   # rider collects nothing
        self.assertEqual(self.api.get(self.url).data['balance'], '0.00')
        summary = store_summary(self.order, self.vendor, lines)
        self.assertEqual((summary['to_collect'], summary['paid_in_full']), ('0.00', True))
        # Verifying again changes nothing.
        self.assertEqual(self.verify(ref, 21500).status_code, 200)
        self.assertEqual(Order.objects.get(pk=self.order.pk).amount_paid, Decimal('315.00'))

    def test_cancelling_after_paying_refunds_everything_paid(self):
        self.verify(self.start().data['reference'], 21500)
        self.api.post(f'/api/v1/order/{self.order.id}/cancel/', {'items': [self.kettle_line.id], 'reason': 'mistake'},
                      format='json')
        self.assertEqual(sum(r.amount for r in Refund.objects.all()), 100.0)
        self.assertEqual(refund_for(OrderProduct.objects.get(pk=self.sofa_line.pk)), Decimal('200.00'))

    def test_plain_cash_on_delivery_order_can_be_paid_early_too(self):
        Order.objects.filter(pk=self.order.pk).update(payment_method='cash_on_delivery', amount_paid=0)
        OrderProduct.objects.filter(pk=self.sofa_line.pk).update(prepaid_amount=0)
        ref = self.start().data['reference']
        self.assertEqual(self.verify(ref, 31500).status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.amount_paid, Decimal('315.00'))

    # ── Security ──

    def test_paying_less_changes_nothing(self):
        ref = self.start().data['reference']
        res = self.verify(ref, 21000)
        self.assertEqual(res.status_code, 400)
        self.order.refresh_from_db()
        self.assertIsNone(self.order.balance_paid_at)
        self.assertEqual(BalancePayment.objects.get(reference=ref).status, BalancePayment.FAILED)

    def test_wrong_currency_or_failed_charge_changes_nothing(self):
        ref = self.start().data['reference']
        self.assertEqual(self.verify(ref, 21500, currency='USD').status_code, 400)
        ref = BalancePayment.objects.create(order=self.order, user=self.customer, amount=Decimal('215.00'),
                                            reference='BAL-X-failed').reference
        self.assertEqual(self.verify(ref, 21500, status='failed').status_code, 400)
        self.assertIsNone(Order.objects.get(pk=self.order.pk).balance_paid_at)

    def test_paystack_must_confirm_the_same_reference(self):
        ref = self.start().data['reference']
        self.paystack.return_value = charge('SOMETHING-ELSE', 21500)
        res = self.api.post(self.url + 'verify/', {'reference': ref}, format='json')
        self.assertEqual(res.status_code, 400)

    def test_other_shoppers_cannot_see_start_or_verify(self):
        from product.tests_flash_sales import make_user
        other = make_user(77)
        api = APIClient()
        api.force_authenticate(other)
        self.assertEqual(api.get(self.url).status_code, 404)
        self.assertEqual(self.start(api).status_code, 404)
        ref = self.start().data['reference']
        self.assertEqual(self.verify(ref, 21500, api=api).status_code, 404)

    def test_balance_reference_cannot_pay_for_a_new_checkout(self):
        ref = self.start().data['reference']
        self.verify(ref, 21500)
        from order.models import Cart, CartItem
        cart = Cart.objects.create(user=self.customer)
        CartItem.objects.create(cart=cart, product=self.product, quantity=1)
        with mock.patch('payments.views.requests.get', return_value=charge(ref, 21500)):
            res = self.api.get(f'/api/v1/payments/verify-payment/{ref}/')
        self.assertEqual(res.status_code, 409)

    def test_not_offered_once_out_for_delivery_or_with_a_courier(self):
        shipment = Shipment.objects.create(order=self.order, vendor=self.vendor, status='out_for_delivery')
        res = self.start()
        self.assertEqual(res.status_code, 409)
        self.assertIn('rider', res.data['message'])
        Shipment.objects.filter(pk=shipment.pk).update(status='label_created', provider='raven')
        self.assertIn('courier', self.start().data['message'])

    def test_not_offered_for_orders_paid_online(self):
        Order.objects.filter(pk=self.order.pk).update(payment_method='paystack')
        self.assertEqual(self.start().status_code, 409)

    def test_cancelled_meanwhile_the_extra_is_refunded(self):
        ref = self.start().data['reference']
        self.api.post(f'/api/v1/order/{self.order.id}/cancel/', {'items': [self.kettle_line.id], 'reason': 'mistake'},
                      format='json')
        self.assertEqual(self.verify(ref, 21500).status_code, 200)
        self.order.refresh_from_db()
        self.assertIsNotNone(self.order.balance_paid_at)
        self.assertEqual(self.order.amount_paid, Decimal('215.00'))     # 100 deposit + 100 sofa + 15 delivery
        self.assertEqual(sum(r.amount for r in Refund.objects.all()), 100.0)   # the kettle part came back

    def test_signed_webhook_settles_it_when_the_browser_closed(self):
        from payments.services import _webhook_charge_success
        ref = self.start().data['reference']
        result = _webhook_charge_success({'status': 'success', 'reference': ref, 'amount': 21500, 'currency': 'GHS'})
        self.assertIn('paid', result)
        self.assertIsNotNone(Order.objects.get(pk=self.order.pk).balance_paid_at)
        # The shopper's own verify afterwards just reports it.
        self.assertEqual(self.verify(ref, 21500).data['status'], 'paid')
