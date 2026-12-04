"""Shoppers cancelling items until the store ships them (order/cancellation.py)."""

from decimal import Decimal
from unittest import mock

from rest_framework.test import APIClient

from address.models import Address
from order.models import Order, OrderProduct, Refund, Shipment
from product.models import Product
from product.tests_flash_sales import FlashSaleTestCase, make_user


class CustomerCancelTests(FlashSaleTestCase):

    def setUp(self):
        super().setUp()
        self.address = Address.objects.create(user=self.customer, full_name='Ama', town='Accra',
                                              address='1 Test St', mobile='+233550001111', status=True)
        self.api = APIClient()
        self.api.force_authenticate(self.customer)
        self.mug = Product.objects.create(title='Mug', sub_category=self.sub, vendor=self.vendor, status='published',
                                          price=Decimal('40.00'), total_quantity=10, brand=self.brand)

    def order(self, method='paystack', total='175.00'):
        order = Order.objects.create(user=self.customer, total=Decimal(total), payment_method=method,
                                     status='pending', address=self.address, is_ordered=True, order_number='INV-1')
        self.kettle_line = OrderProduct.objects.create(order=order, product=self.product, quantity=1,
                                                       price=Decimal('100.00'), amount=Decimal('100.00'),
                                                       discount=Decimal('10.00'))
        self.mug_line = OrderProduct.objects.create(order=order, product=self.mug, quantity=1,
                                                    price=Decimal('40.00'), amount=Decimal('40.00'))
        return order

    def url(self, order):
        return f'/api/v1/order/{order.id}/cancel/'

    def test_cancel_whole_cod_order_puts_stock_back_and_owes_nothing(self):
        order = self.order(method='cash_on_delivery')
        res = self.api.post(self.url(order), {'reason': 'mistake'}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['status'], 'canceled')
        line = OrderProduct.objects.get(pk=self.kettle_line.pk)
        self.assertEqual((line.status, line.canceled_by), ('canceled', 'customer'))
        self.assertIn('Ordered by mistake', line.refund_reason)
        self.product.refresh_from_db()
        self.assertEqual(self.product.total_quantity, 51)
        self.assertFalse(Refund.objects.exists())

    def test_cancel_one_item_refunds_what_was_paid_for_it(self):
        order = self.order()
        res = self.api.post(self.url(order), {'items': [self.kettle_line.id], 'reason': 'better_price'}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['status'], 'pending')                  # the mug is still coming
        self.assertEqual([r.amount for r in Refund.objects.all()], [90.0])  # price less its coupon share

    def test_cancelling_everything_also_refunds_delivery_fees(self):
        order = self.order(total='175.00')                     # 90 + 40 paid for items, 45 fees
        self.api.post(self.url(order), {'items': [self.kettle_line.id], 'reason': 'mistake'}, format='json')
        self.api.post(self.url(order), {'items': [self.mug_line.id], 'reason': 'mistake'}, format='json')
        self.assertEqual(sorted(r.amount for r in Refund.objects.all()), [40.0, 45.0, 90.0])
        self.assertEqual(Order.objects.get(pk=order.pk).status, 'canceled')

    def test_shipped_item_cannot_be_cancelled(self):
        order = self.order()
        OrderProduct.objects.filter(pk=self.kettle_line.pk).update(status='shipped')
        res = self.api.post(self.url(order), {'items': [self.kettle_line.id], 'reason': 'mistake'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('already shipped', res.data['error'])
        # Without a list only what can still be cancelled goes.
        res = self.api.post(self.url(order), {'reason': 'mistake'}, format='json')
        self.assertEqual(res.data['cancelled'], [self.mug_line.id])

    def test_item_with_the_courier_cannot_be_cancelled(self):
        order = self.order()
        shipment = Shipment.objects.create(order=order, vendor=self.vendor, status='in_transit')
        shipment.items.add(self.kettle_line)
        res = self.api.post(self.url(order), {'items': [self.kettle_line.id], 'reason': 'mistake'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertIn('courier', res.data['error'])

    def test_booked_parcel_is_called_off_with_the_courier(self):
        order = self.order()
        shipment = Shipment.objects.create(order=order, vendor=self.vendor, status='label_created')
        shipment.items.add(self.kettle_line, self.mug_line)
        with mock.patch('order.delivery.get_provider') as provider:
            res = self.api.post(self.url(order), {'reason': 'changed_mind'}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        provider.return_value.cancel.assert_called_once()
        self.assertEqual(Shipment.objects.get(pk=shipment.pk).status, 'canceled')

    def test_part_of_a_booked_parcel_leaves_the_rest_booked(self):
        order = self.order()
        shipment = Shipment.objects.create(order=order, vendor=self.vendor, status='label_created')
        shipment.items.add(self.kettle_line, self.mug_line)
        with mock.patch('order.delivery.get_provider') as provider:
            self.api.post(self.url(order), {'items': [self.kettle_line.id], 'reason': 'mistake'}, format='json')
        provider.return_value.cancel.assert_not_called()
        shipment.refresh_from_db()
        self.assertEqual(shipment.status, 'label_created')
        self.assertEqual(list(shipment.items.values_list('id', flat=True)), [self.mug_line.id])

    def test_courier_refusal_changes_nothing(self):
        from order.delivery.base import DeliveryProviderError
        order = self.order()
        shipment = Shipment.objects.create(order=order, vendor=self.vendor, status='label_created')
        shipment.items.add(self.kettle_line, self.mug_line)
        with mock.patch('order.delivery.get_provider') as provider:
            provider.return_value.cancel.side_effect = DeliveryProviderError('collected')
            res = self.api.post(self.url(order), {'reason': 'mistake'}, format='json')
        self.assertEqual(res.status_code, 409)
        self.assertEqual(OrderProduct.objects.filter(status='canceled').count(), 0)
        self.assertFalse(Refund.objects.exists())

    def test_reason_is_required(self):
        order = self.order()
        res = self.api.post(self.url(order), {}, format='json')
        self.assertEqual(res.status_code, 400)
        self.assertEqual(OrderProduct.objects.filter(status='canceled').count(), 0)

    def test_someone_elses_order_is_not_found(self):
        order = self.order()
        other = APIClient()
        other.force_authenticate(make_user(9))
        self.assertEqual(other.post(self.url(order), {'reason': 'mistake'}, format='json').status_code, 404)

    def test_imported_item_already_ordered_abroad_keeps_its_rule(self):
        order = self.order()
        OrderProduct.objects.filter(pk=self.kettle_line.pk).update(sourcing_status='ordered')
        res = self.api.get(self.url(order))
        kettle = next(i for i in res.data['items'] if i['id'] == self.kettle_line.id)
        self.assertFalse(kettle['can_cancel'])
        self.assertIn('already ordered', kettle['why_not'])

    def test_order_page_shows_cancel_and_store_rate_ignores_it(self):
        order = self.order()
        res = self.api.get(f'/api/v1/auth/user/order/{order.id}/')
        self.assertTrue(res.data['can_cancel'])
        self.assertTrue(all(l['can_cancel'] for l in res.data['order_products']))
        self.api.post(self.url(order), {'reason': 'mistake'}, format='json')
        res = self.api.get(f'/api/v1/auth/user/order/{order.id}/')
        self.assertFalse(res.data['can_cancel'])
        self.assertEqual(res.data['order_products'][0]['canceled_by'], 'customer')
