"""
Structured attributes: seller values, listing filters + counts, specs, compare, search.

Run with:  DB_HOST=localhost python manage.py test attributes.tests --keepdb
"""
from decimal import Decimal
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from attributes.models import AttributeDefinition, AttributeOption, ProductAttributeValue
from attributes.services import save_values
from ecommerce.celery import app as celery_app
from product.models import Brand, Category, Main_Category, Product, Sub_Category
from userauths.models import User
from userauths.tokens import CustomVendorRefreshToken
from vendor.models import Vendor

celery_app.conf.task_always_eager = True

TEST_SETTINGS = {
    'CACHES': {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}},
    'EMAIL_BACKEND': 'django.core.mail.backends.locmem.EmailBackend',
    'CHANNEL_LAYERS': {'default': {'BACKEND': 'channels.layers.InMemoryChannelLayer'}},
}


def make_user(n):
    user = User.objects.create_user(f'Attr{n}', 'Test', f'attr{n}@example.com', f'+23324500{n:04d}', 'Str0ng!Passw0rd')
    User.objects.filter(pk=user.pk).update(is_active=True, email_verified_at=timezone.now())
    return User.objects.get(pk=user.pk)


class AttributeTestCase(TestCase):
    """Shared fixtures: a store, phone categories, four attributes and three phones."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        cache.set('exchange_rates', {'GHS': 1, 'USD': 0.1}, None)
        for target in ('vendor.models.send_vendor_approval_email.delay', 'vendor.models.send_vendor_sms.delay'):
            p = mock.patch(target)
            p.start()
            self.addCleanup(p.stop)
        self.owner = make_user(1)
        self.vendor = Vendor.objects.create(name='Attr Shop', user=self.owner, email='attr-shop@example.com',
                                            contact='+233550007777', is_approved=True, status='VERIFIED',
                                            is_subscribed=True)
        main = Main_Category.objects.create(title='Attr Electronics')
        self.cat = Category.objects.create(title='Attr Phones', main_category=main)
        self.sub = Sub_Category.objects.create(title='Attr Smartphones', category=self.cat)
        self.brand = Brand.objects.create(title='Attr Brand')

        self.ram = AttributeDefinition.objects.create(name='RAM', slug='ram', type='choice', unit='GB')
        self.ram.categories.add(self.cat)                     # via parent category
        self.r8 = AttributeOption.objects.create(definition=self.ram, value='8 GB')
        self.r16 = AttributeOption.objects.create(definition=self.ram, value='16 GB')
        self.screen = AttributeDefinition.objects.create(name='Screen', slug='screen', type='number', unit='in')
        self.screen.sub_categories.add(self.sub)
        self.nfc = AttributeDefinition.objects.create(name='NFC', slug='nfc', type='boolean', required=True)
        self.nfc.sub_categories.add(self.sub)
        self.color = AttributeDefinition.objects.create(name='Finish', slug='finish', type='choice', multi=True)
        self.color.sub_categories.add(self.sub)
        self.matte = AttributeOption.objects.create(definition=self.color, value='Matte')
        self.gloss = AttributeOption.objects.create(definition=self.color, value='Gloss')

        self.phones = []
        for i, (ram, screen, nfc) in enumerate([(self.r8, '6.1', True), (self.r8, '6.7', False), (self.r16, '6.7', True)]):
            p = Product.objects.create(title=f'Attr Phone {i}', sub_category=self.sub, vendor=self.vendor,
                                       status='published', price=Decimal(100 + i), total_quantity=3, brand=self.brand)
            save_values(p, {'ram': ram.pk, 'screen': screen, 'nfc': nfc})
            self.phones.append(p)

    def listing(self, **params):
        return APIClient().get(f'/api/v1/product/category/{self.sub.slug}/', params)


@override_settings(**TEST_SETTINGS)
class AttributeTests(AttributeTestCase):

    def test_filters_and_counts(self):
        res = self.listing(a_ram='8-gb')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['total'], 2)
        groups = {g['slug']: g for g in res.data['attributes']}
        ram = {o['slug']: o for o in groups['ram']['options']}
        # The selected attribute still shows the other option's count.
        self.assertEqual(ram['8-gb']['count'], 2)
        self.assertTrue(ram['8-gb']['selected'])
        self.assertEqual(ram['16-gb']['count'], 1)
        self.assertEqual(groups['nfc']['count'], 1, "NFC count within the 8 GB phones")
        self.assertEqual(groups['screen']['min'], Decimal('6.1'))

        self.assertEqual(self.listing(a_ram='8-gb,16-gb', a_nfc='1').data['total'], 2)
        self.assertEqual(self.listing(a_screen_min='6.5').data['total'], 2)
        self.assertEqual(self.listing(a_ram='nonsense').data['total'], 3, "unknown option ignored")

    def test_specs_on_product_detail(self):
        p = self.phones[0]
        res = APIClient().get(f'/api/v1/product/{p.sku}/{p.slug}/')
        specs = {s['slug']: s['value'] for s in res.data['specs']}
        self.assertEqual(specs, {'ram': '8 GB', 'screen': '6.1 in', 'nfc': 'Yes'})

    def test_attribute_words_are_searchable(self):
        save_values(self.phones[2], {'finish': [self.matte.pk, self.gloss.pk]})
        res = APIClient().get('/api/v1/product/search/', {'q': 'matte'})
        titles = [row['product']['title'] for row in res.data['products_with_details']]
        self.assertEqual(titles, ['Attr Phone 2'])

    def test_seller_edits_values(self):
        seller = APIClient()
        seller.cookies['vendor_access'] = str(CustomVendorRefreshToken.for_user(self.owner).access_token)
        seller.credentials(HTTP_X_USER_TYPE='vendor')
        url = f'/api/v1/attributes/seller/products/{self.phones[1].pk}/'
        res = seller.get(url)
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual([d['slug'] for d in res.data['definitions']], ['finish', 'nfc', 'ram', 'screen'])
        self.assertEqual(res.data['values']['ram'], self.r8.pk)

        res = seller.put(url, {'values': {'ram': self.r16.pk, 'finish': [self.matte.pk]}}, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.data['values']['ram'], self.r16.pk)
        self.assertEqual(res.data['values']['screen'], Decimal('6.7000'), "untouched attributes kept")

        bad = seller.put(url, {'values': {'ram': [self.r8.pk, self.r16.pk]}}, format='json')
        self.assertEqual(bad.status_code, 400)
        bad = seller.put(url, {'values': {'ram': self.matte.pk}}, format='json')
        self.assertEqual(bad.status_code, 400, "option from another attribute")
        bad = seller.put(url, {'values': {'battery': 5000}}, format='json')
        self.assertEqual(bad.status_code, 400)

    def test_required_missing_reported(self):
        p = Product.objects.create(title='Attr Phone X', sub_category=self.sub, vendor=self.vendor,
                                   status='published', price=Decimal('1'), brand=self.brand)
        self.assertEqual(save_values(p, {'ram': self.r8.pk}), ['nfc'])

    def test_compare(self):
        ids = ','.join(str(p.pk) for p in self.phones[:2])
        res = APIClient().get('/api/v1/attributes/compare/', {'ids': ids})
        self.assertEqual([c['title'] for c in res.data['products']], ['Attr Phone 0', 'Attr Phone 1'])
        rows = {r['slug']: r for r in res.data['rows']}
        self.assertEqual(rows['screen']['values'], ['6.1 in', '6.7 in'])
        self.assertTrue(rows['screen']['differs'])
        self.assertFalse(rows['ram']['differs'])

    def test_listing_query_count_does_not_grow_with_products(self):
        def count():
            from django.core.cache import cache
            from django.db import connection
            from django.test.utils import CaptureQueriesContext
            cache.clear()
            cache.set('exchange_rates', {'GHS': 1, 'USD': 0.1}, None)
            with CaptureQueriesContext(connection) as ctx:
                self.listing(a_ram='8-gb')
            return len(ctx.captured_queries)
        before = count()
        for i in range(10):
            p = Product.objects.create(title=f'Attr Bulk {i}', sub_category=self.sub, vendor=self.vendor,
                                       status='published', price=Decimal('5'), brand=self.brand)
            ProductAttributeValue.objects.create(product=p, definition=self.ram, option=self.r8)
        self.assertEqual(count(), before)


@override_settings(**TEST_SETTINGS)
class SpecsWithProductFormTests(AttributeTestCase):
    """Specs sent with the product form itself (seller create/edit page), not a later PUT."""

    def seller(self):
        client = APIClient()
        client.cookies['vendor_access'] = str(CustomVendorRefreshToken.for_user(self.owner).access_token)
        client.credentials(HTTP_X_USER_TYPE='vendor')
        return client

    def form(self, **extra):
        import json
        from address.models import Country
        ghana, _ = Country.objects.get_or_create(name='Ghana', defaults={'code': 'GH'})
        data = {'title': 'Attr Phone New', 'slug': 'attr-phone-new', 'available_in_regions': [ghana.pk],
                'price': '250.00', 'total_quantity': '4',
                'sub_category': self.sub.pk, 'brand': self.brand.pk, 'variant': 'None', 'product_type': 'new'}
        data.update({k: json.dumps(v) if isinstance(v, dict) or k == 'attributes' else v for k, v in extra.items()})
        return data

    def test_specs_are_saved_with_a_new_product(self):
        res = self.seller().post('/api/v1/vendor/products/', self.form(
            attributes={'ram': self.r16.pk, 'nfc': True, 'finish': [self.matte.pk, self.gloss.pk]}), format='multipart')
        self.assertEqual(res.status_code, 201, res.content)
        product = Product.objects.get(pk=res.data['id'])
        self.assertEqual(ProductAttributeValue.objects.filter(product=product).count(), 4)  # ram, nfc, 2 finishes

    def test_a_bad_spec_saves_nothing(self):
        before = Product.objects.count()
        res = self.seller().post('/api/v1/vendor/products/', self.form(attributes={'ram': self.matte.pk}),
                                 format='multipart')
        self.assertEqual(res.status_code, 400)
        self.assertIn('attributes', res.data)
        self.assertEqual(Product.objects.count(), before, "no half-created product")

    def test_moving_category_drops_specs_that_no_longer_apply(self):
        other = Sub_Category.objects.create(title='Attr Cables', category=Category.objects.create(
            title='Attr Accessories', main_category=self.cat.main_category))
        phone = self.phones[0]
        res = self.seller().put(f'/api/v1/vendor/products/{phone.pk}/', self.form(sub_category=other.pk),
                                format='multipart')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertFalse(ProductAttributeValue.objects.filter(product=phone).exists())

    def test_editing_without_specs_leaves_them_alone(self):
        phone = self.phones[0]
        res = self.seller().put(f'/api/v1/vendor/products/{phone.pk}/', self.form(), format='multipart')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(ProductAttributeValue.objects.filter(product=phone).count(), 3)


@override_settings(**TEST_SETTINGS)
class CompareTableTests(AttributeTestCase):
    """The compare page and the product page's "Compare with similar items" (attributes/compare.py)."""

    def get(self, ids, **headers):
        return APIClient().get('/api/v1/attributes/compare/', {'ids': ','.join(str(i) for i in ids)}, **headers)

    def test_prices_match_the_product_page(self):
        from datetime import timedelta
        from product.models import FlashSale, Variants
        sale_phone, version_phone = self.phones[0], self.phones[1]
        now = timezone.now()
        FlashSale.objects.create(product=sale_phone, sale_price=Decimal('80'), original_price=Decimal('100'),
                                 start_time=now - timedelta(hours=1), end_time=now + timedelta(hours=1), label='clearance')
        Product.objects.filter(pk=version_phone.pk).update(variant='Size')
        Variants.objects.create(product=version_phone, title='Sold out', price=Decimal('150'), quantity=0)
        open_on = Variants.objects.create(product=version_phone, title='In stock', price=Decimal('170'), quantity=2)

        res = self.get([sale_phone.pk, version_phone.pk])
        self.assertEqual(res.status_code, 200, res.content)
        a, b = res.data['products']
        self.assertEqual((a['price'], a['was_price'], a['deal']), (80.0, 100.0, 'Clearance'))
        self.assertEqual((b['price'], b['variant_id'], b['low_stock']), (170.0, open_on.pk, 2),
                         "the version the product page opens on: first one in stock")
        self.assertTrue(b['in_stock'])

        usd = self.get([sale_phone.pk], HTTP_X_CURRENCY='USD').data['products'][0]
        self.assertEqual((usd['price'], usd['currency']), (8.0, 'USD'))

    def test_condition_stock_shipping_and_mixed_categories(self):
        from address.models import Country
        phone = self.phones[0]
        Product.objects.filter(pk=phone.pk).update(product_type='renewed', total_quantity=0)
        Country.objects.get_or_create(code='GH', defaults={'name': 'Ghana'})
        togo, _ = Country.objects.get_or_create(code='TG', defaults={'name': 'Togo'})
        phone.available_in_regions.add(togo)

        rice_cat = Category.objects.create(title='Attr Grains', main_category=self.cat.main_category)
        rice = Product.objects.create(title='Attr Rice', vendor=self.vendor, status='published', price=Decimal('5'),
                                      sub_category=Sub_Category.objects.create(title='Attr Rice', category=rice_cat))

        col = self.get([phone.pk, self.phones[1].pk], HTTP_X_COUNTRY='GH').data
        self.assertEqual(col['products'][0]['condition'], 'renewed')
        self.assertFalse(col['products'][0]['in_stock'])
        self.assertFalse(col['products'][0]['ships_to_you'])
        self.assertTrue(col['products'][1]['ships_to_you'], "no regions = ships everywhere")
        self.assertFalse(col['mixed_categories'])
        self.assertIsNone(self.get([phone.pk]).data['products'][0]['ships_to_you'], "country unknown")
        self.assertTrue(self.get([phone.pk], HTTP_X_COUNTRY='tg').data['products'][0]['ships_to_you'])

        self.assertTrue(self.get([phone.pk, rice.pk]).data['mixed_categories'])

    def test_ids_are_cleaned_and_capped(self):
        draft = Product.objects.create(title='Attr Draft', sub_category=self.sub, vendor=self.vendor,
                                       status='draft', price=Decimal('1'))
        res = APIClient().get('/api/v1/attributes/compare/',
                              {'ids': f'{self.phones[1].pk},x,{self.phones[1].pk},{draft.pk},-3,{self.phones[0].pk}'})
        self.assertEqual([c['id'] for c in res.data['products']], [self.phones[1].pk, self.phones[0].pk])
        self.assertEqual(APIClient().get('/api/v1/attributes/compare/').data['products'], [])

    def test_query_count_is_flat(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        def count(n):
            from django.core.cache import cache
            cache.clear()
            cache.set('exchange_rates', {'GHS': 1, 'USD': 0.1}, None)
            with CaptureQueriesContext(connection) as ctx:
                self.get([p.pk for p in self.phones[:n]])
            return len(ctx.captured_queries)
        self.assertEqual(count(2), count(3))

    def test_similar_items_from_the_same_category(self):
        other_cat = Category.objects.create(title='Attr Shoes', main_category=self.cat.main_category)
        Product.objects.create(title='Attr Shoe', vendor=self.vendor, status='published', price=Decimal('5'),
                               sub_category=Sub_Category.objects.create(title='Attr Sneakers', category=other_cat))
        res = APIClient().get(f'/api/v1/attributes/compare/similar/{self.phones[0].pk}/')
        self.assertEqual(res.status_code, 200, res.content)
        ids = [c['id'] for c in res.data['products']]
        self.assertEqual(ids[0], self.phones[0].pk, "the product itself comes first")
        self.assertEqual(set(ids[1:]), {self.phones[1].pk, self.phones[2].pk}, "no shoes next to phones")
        self.assertEqual(APIClient().get('/api/v1/attributes/compare/similar/999999/').status_code, 404)

    def test_no_similar_items_means_an_empty_table(self):
        lone_sub = Sub_Category.objects.create(title='Attr Lonely', category=Category.objects.create(
            title='Attr Lonely Cat', main_category=self.cat.main_category))
        lone = Product.objects.create(title='Attr Lonely', vendor=self.vendor, status='published',
                                      price=Decimal('5'), sub_category=lone_sub)
        Product.objects.exclude(pk=lone.pk).update(status='draft')
        res = APIClient().get(f'/api/v1/attributes/compare/similar/{lone.pk}/')
        self.assertEqual(res.data['products'], [])
