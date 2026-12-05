"""
product/migrations/0041_payment_options.py must work on a fresh database and on
production, where an earlier version had already added `deposit_percent` and a
single-choice `payment_option` column.

Run with:  DB_HOST=localhost python manage.py test product.tests_payment_migration --keepdb
"""
import importlib
from decimal import Decimal

from django.db import connection
from django.test import TestCase

from product.models import Product
from product.tests_flash_sales import FlashSaleTestCase

migration = importlib.import_module('product.migrations.0041_payment_options')


class _Apps:
    @staticmethod
    def get_model(app, name):
        return Product


def run_migration():
    with connection.schema_editor() as editor:
        migration.forwards(_Apps, editor)


def sql(statement, params=None):
    with connection.cursor() as cursor:
        cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
        cursor.execute(statement, params or [])


def row(pk):
    with connection.cursor() as cursor:
        cursor.execute('SELECT accepts_full, accepts_cod, deposit_percent FROM product_product WHERE id = %s', [pk])
        return cursor.fetchone()


class PaymentOptionsMigrationTests(FlashSaleTestCase):

    def make(self, title):
        return Product.objects.create(title=title, sub_category=self.sub, vendor=self.vendor, status='published',
                                      price=Decimal('100.00'), total_quantity=3, brand=self.brand).pk

    def test_production_state_carries_each_choice_over(self):
        cod, full, deposit, bad = (self.make(t) for t in ('Old', 'Full', 'Deposit', 'Odd'))
        # Back to what production has: the earlier single-choice version.
        sql('ALTER TABLE product_product DROP COLUMN accepts_full, DROP COLUMN accepts_cod')
        sql("ALTER TABLE product_product ADD COLUMN payment_option varchar(8) NOT NULL DEFAULT 'full'")
        sql("UPDATE product_product SET payment_option = 'cod' WHERE id = %s", [cod])
        sql("UPDATE product_product SET payment_option = 'deposit', deposit_percent = 70 WHERE id = %s", [deposit])
        sql("UPDATE product_product SET payment_option = 'full', deposit_percent = 50 WHERE id = %s", [bad])

        run_migration()

        self.assertEqual(row(cod), (True, True, 0))
        self.assertEqual(row(full), (True, False, 0))
        self.assertEqual(row(deposit), (True, False, 70))
        self.assertEqual(row(bad), (True, False, 0))       # a percent without part payment chosen is dropped
        with connection.cursor() as cursor:
            names = {c.name for c in connection.introspection.get_table_description(cursor, 'product_product')}
        self.assertNotIn('payment_option', names)
        # The ORM reads every product again (this is what the product and edit pages do).
        self.assertEqual(Product.objects.get(pk=deposit).deposit_percent, 70)
        self.assertEqual(Product.objects.filter(pk__in=[cod, full, deposit, bad]).count(), 4)

    def test_fresh_database_gives_existing_products_both_ways(self):
        pk = self.make('Fresh')
        sql('ALTER TABLE product_product DROP COLUMN accepts_full, DROP COLUMN accepts_cod, DROP COLUMN deposit_percent')
        run_migration()
        self.assertEqual(row(pk), (True, True, 0))

    def test_running_on_an_already_migrated_database_changes_nothing(self):
        pk = self.make('Done')
        Product.objects.filter(pk=pk).update(accepts_full=False, accepts_cod=True, deposit_percent=0)
        run_migration()
        self.assertEqual(row(pk), (False, True, 0))
