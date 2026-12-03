"""
sitemap-data (product/views.py sitemap_data): only indexable pages, real lastmod.

Run with:  DB_HOST=localhost python manage.py test product.tests_sitemap --keepdb
"""
from datetime import timedelta

from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from product.models import Brand, Category, Collection, Product, Sub_Category
from product.test_cards import CardFixtures

URL = '/api/v1/product/sitemap-data/'


class SitemapDataTests(CardFixtures):

    def get(self):
        cache.clear()
        cache.set('exchange_rates', {'GHS': 1, 'USD': 0.1}, None)
        res = APIClient().get(URL)
        self.assertEqual(res.status_code, 200)
        return res.json()

    def test_only_pages_with_published_products(self):
        live = self.product('Live Tee')
        self.product('Draft Tee', status='draft')
        empty_sub = Sub_Category.objects.create(title='Nothing Here', category=self.sub.category)
        empty_brand = Brand.objects.create(title='Empty Brand')
        Collection.objects.create(title='Christmas', slug='christmas', is_active=True).products.add(live)
        Collection.objects.create(title='Empty', slug='empty', is_active=True)
        Collection.objects.create(title='Old', slug='old', is_active=False).products.add(live)

        data = self.get()
        self.assertEqual([p['sku'] for p in data['products']], [live.sku])
        subs = {s['slug'] for s in data['sub_categories']}
        self.assertIn(self.sub.slug, subs)
        self.assertNotIn(empty_sub.slug, subs)
        brands = {b['slug'] for b in data['brands']}
        self.assertIn(self.brand.slug, brands)
        self.assertNotIn(empty_brand.slug, brands)
        self.assertEqual([c['slug'] for c in data['categories']],
                         [Category.objects.get(pk=self.sub.category_id).slug])
        self.assertEqual([v['slug'] for v in data['vendors']], [self.shop.slug])
        self.assertEqual([c['slug'] for c in data['collections']], ['christmas'])

    def test_lastmod_is_the_newest_product_change(self):
        old = timezone.now() - timedelta(days=30)
        new = timezone.now() - timedelta(days=2)
        a = self.product('Older')
        b = self.product('Newer')
        Product.objects.filter(pk=a.pk).update(updated=old)
        Product.objects.filter(pk=b.pk).update(updated=None, date=new)   # never edited: its creation date

        data = self.get()
        by_sku = {p['sku']: p['lastmod'] for p in data['products']}
        self.assertEqual(by_sku[a.sku][:10], old.date().isoformat())
        self.assertEqual(by_sku[b.sku][:10], new.date().isoformat())
        self.assertEqual(data['brands'][0]['lastmod'][:10], new.date().isoformat())

    def test_hidden_stores_and_other_offers_left_out(self):
        self.product('Mine')
        other = self.product('Same item, other store', is_buybox_winner=False)
        type(self.shop).objects.filter(pk=self.shop.pk).update(shop_paused=True)

        data = self.get()
        self.assertEqual(data['vendors'], [])
        self.assertNotIn(other.sku, {p['sku'] for p in data['products']})


class RenamedProductTests(CardFixtures):
    """An edited title changes the slug; the old link must lead to the new one."""

    def test_old_slug_points_to_current_address(self):
        tee = self.product('Blue Tee')
        old_slug = tee.slug
        tee.title = 'Navy Blue Tee'
        tee.save()
        res = APIClient().get(f'/api/v1/product/{tee.sku}/{old_slug}/')
        self.assertEqual(res.status_code, 404)
        self.assertEqual(res.json()['redirect'], f'/{tee.sku}/{tee.slug}')

    def test_unknown_or_unpublished_has_no_redirect(self):
        draft = self.product('Draft', status='draft')
        for sku in (draft.sku, 'SKU000'):
            res = APIClient().get(f'/api/v1/product/{sku}/whatever/')
            self.assertEqual(res.status_code, 404)
            self.assertNotIn('redirect', res.json())
