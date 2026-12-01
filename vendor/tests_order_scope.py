"""
vendor/tests_order_scope.py
In an order with items from two stores, each store can only change its own
part: its lines and its shipments.

Run with:  DB_HOST=localhost python manage.py test vendor.tests_order_scope --keepdb
"""

from decimal import Decimal
from unittest import mock

from rest_framework.test import APIClient

from ecommerce.celery import app as celery_app
from order.models import Order, OrderProduct, Shipment
from product.models import Product
from product.tests_flash_sales import FlashSaleTestCase, make_user
from userauths.session_utils import register_session
from userauths.tokens import CustomVendorRefreshToken
from vendor.models import Vendor


class SharedOrderBase(FlashSaleTestCase):
    """One order with a line from this store and one from another store."""

    def setUp(self):
        super().setUp()
        celery_app.conf.task_always_eager = True
        self.addCleanup(setattr, celery_app.conf, 'task_always_eager', False)
        for target in ('notification.utils.send_notification',):
            mock.patch(target).start()
        self.addCleanup(mock.patch.stopall)

        other_owner = make_user(5)
        self.other = Vendor.objects.create(name='Other Shop', user=other_owner, email='other@example.com',
                                           contact='+233550005555', is_approved=True, status='VERIFIED')
        other_product = Product.objects.create(title='Other Lamp', sub_category=self.sub, vendor=self.other,
                                               status='published', price=Decimal('50.00'), brand=self.brand)
        self.order = Order.objects.create(user=self.customer, total=Decimal('150'), is_ordered=True,
                                          status='processing')
        self.order.vendors.add(self.vendor, self.other)
        self.mine = OrderProduct.objects.create(order=self.order, product=self.product, quantity=1,
                                                price=Decimal('100'), amount=Decimal('100'), status='processing')
        self.theirs = OrderProduct.objects.create(order=self.order, product=other_product, quantity=1,
                                                  price=Decimal('50'), amount=Decimal('50'), status='processing')
        self.their_shipment = Shipment.objects.create(order=self.order, vendor=self.other)

        refresh = CustomVendorRefreshToken.for_user(self.owner)
        register_session(self.owner, refresh['jti'], APIClient().get('/').wsgi_request, is_vendor=True)
        self.api = APIClient()
        self.api.cookies['vendor_access'] = str(refresh.access_token)
        self.api.credentials(HTTP_X_USER_TYPE='vendor')

    def put_status(self, value, **extra):
        body = {'status': value, **({'reason': 'out_of_stock'} if value == 'canceled' else {}), **extra}
        return self.api.put(f'/api/v1/vendor/orders/{self.order.id}/status/', body, format='json')


class SharedOrderTests(SharedOrderBase):

    def test_cancelling_my_part_leaves_the_other_store_alone(self):
        with mock.patch('order.fulfilment.cancel_shipment') as cancel:
            res = self.put_status('canceled')
        self.assertEqual(res.status_code, 200, res.content)
        cancel.assert_not_called()                     # their shipment is not mine to cancel
        self.mine.refresh_from_db()
        self.theirs.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.mine.status, 'canceled')
        self.assertEqual(self.theirs.status, 'processing')
        self.assertEqual(self.order.status, 'processing')   # the other store's part is still live

    def test_shipping_my_part_marks_order_shipped_without_touching_theirs(self):
        self.assertEqual(self.put_status('shipped').status_code, 200)
        self.theirs.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.theirs.status, 'processing')
        self.assertEqual(self.order.status, 'shipped')

    def test_single_store_order_keeps_whole_order_control(self):
        self.order.vendors.remove(self.other)
        self.theirs.delete()
        self.their_shipment.delete()
        self.assertEqual(self.put_status('delivered').status_code, 200)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'delivered')


class SellerStatusRulesTests(SharedOrderBase):
    """A store's part only moves forward; cancelling restocks and queues the refund."""

    def setUp(self):
        super().setUp()
        self.order.vendors.remove(self.other)
        self.theirs.delete()
        self.their_shipment.delete()

    def test_cancelling_returns_stock_and_queues_the_refund(self):
        from order.models import Refund
        before = Product.objects.get(pk=self.product.pk).total_quantity
        res = self.put_status('canceled', note='supplier let me down')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['seller_status'], 'canceled')
        self.assertEqual(Product.objects.get(pk=self.product.pk).total_quantity, before + 1)
        refund = Refund.objects.get(order_product=self.mine)
        self.assertEqual(refund.amount, 100.0)
        self.assertIn('Out of stock', refund.reason)
        self.assertIn('supplier let me down', refund.reason)

    def test_pay_on_delivery_orders_get_no_refund(self):
        from order.models import Refund
        Order.objects.filter(pk=self.order.pk).update(payment_method='cash_on_delivery')
        self.assertEqual(self.put_status('canceled').status_code, 200)
        self.assertFalse(Refund.objects.exists())

    def test_cancelling_needs_a_reason(self):
        res = self.api.put(f'/api/v1/vendor/orders/{self.order.id}/status/', {'status': 'canceled'}, format='json')
        self.assertEqual(res.status_code, 400)
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.status, 'processing')

    def test_status_cannot_go_backwards(self):
        self.assertEqual(self.put_status('shipped').status_code, 200)
        res = self.put_status('pending')
        self.assertEqual(res.status_code, 400)
        self.mine.refresh_from_db()
        self.assertEqual(self.mine.status, 'shipped')

    def test_delivered_and_cancelled_orders_are_final(self):
        from order.models import Refund
        self.assertEqual(self.put_status('delivered').status_code, 200)
        self.assertEqual(self.put_status('canceled').status_code, 400)
        self.assertFalse(Refund.objects.exists())

        OrderProduct.objects.filter(pk=self.mine.pk).update(status='canceled')
        self.assertEqual(self.put_status('processing').status_code, 400)

    def test_cancelling_twice_does_not_restock_twice(self):
        before = Product.objects.get(pk=self.product.pk).total_quantity
        self.put_status('canceled')
        self.assertEqual(self.put_status('canceled').status_code, 200)   # no-op
        self.assertEqual(Product.objects.get(pk=self.product.pk).total_quantity, before + 1)


class BulkOrderStatusTests(SharedOrderBase):

    def setUp(self):
        super().setUp()
        self.order.vendors.remove(self.other)
        self.theirs.delete()
        self.their_shipment.delete()
        OrderProduct.objects.filter(pk=self.mine.pk).update(status='pending')
        Order.objects.filter(pk=self.order.pk).update(status='pending')
        self.second = Order.objects.create(user=self.customer, total=Decimal('100'), is_ordered=True, status='pending')
        self.second.vendors.add(self.vendor)
        OrderProduct.objects.create(order=self.second, product=self.product, quantity=1,
                                    price=Decimal('100'), amount=Decimal('100'), status='pending')
        self.stranger = Order.objects.create(user=self.customer, total=Decimal('50'), is_ordered=True, status='pending')

    def bulk(self, ids, value):
        return self.api.post('/api/v1/vendor/orders/bulk-status/', {'ids': ids, 'status': value}, format='json')

    def test_accept_many_and_report_the_rest(self):
        res = self.bulk([self.order.pk, self.second.pk, self.stranger.pk], 'processing')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['updated'], [self.order.pk, self.second.pk])
        self.assertEqual([s['id'] for s in res.data['skipped']], [self.stranger.pk])
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, 'processing')
        self.stranger.refresh_from_db()
        self.assertEqual(self.stranger.status, 'pending', "another store's order is untouched")

    def test_shipped_orders_are_not_moved_back(self):
        self.bulk([self.order.pk], 'shipped')
        res = self.bulk([self.order.pk, self.second.pk], 'processing')
        self.assertEqual(res.data['updated'], [self.second.pk])
        self.assertEqual(res.data['skipped'][0]['id'], self.order.pk)

    def test_only_accept_and_ship_in_bulk(self):
        self.assertEqual(self.bulk([self.order.pk], 'canceled').status_code, 400)
        self.assertEqual(self.bulk([], 'processing').status_code, 400)
