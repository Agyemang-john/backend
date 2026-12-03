"""
IndexNow (product/indexnow.py): product changes are queued and sent to Bing.
The HTTP call and Redis are faked.

Run with:  DB_HOST=localhost python manage.py test product.tests_indexnow --keepdb
"""
from unittest import mock

from django.test import override_settings

from product import indexnow
from product.test_cards import CardFixtures

ON = dict(INDEXNOW_KEY='495057b91f8c716b005f95184aecf71b', SITE_URL='https://www.negromart.com')


class FakeRedis:
    def __init__(self):
        self.items = set()

    def sadd(self, key, *values):
        self.items.update(values)

    def spop(self, key, count):
        out = list(self.items)[:count]
        self.items.difference_update(out)
        return [v.encode() for v in out]


@override_settings(**ON)
class IndexNowTests(CardFixtures):

    def setUp(self):
        super().setUp()
        self.redis = FakeRedis()
        p = mock.patch('product.indexnow._redis', return_value=self.redis)
        p.start()
        self.addCleanup(p.stop)

    def post(self, status=200):
        return mock.patch('product.indexnow.requests.post', return_value=mock.Mock(status_code=status, text=''))

    def test_published_product_queued_and_sent(self):
        tee = self.product('Blue Tee')
        self.assertEqual(self.redis.items, {f'/{tee.sku}/{tee.slug}'})
        with self.post() as post:
            self.assertEqual(indexnow.flush(), 1)
        body = post.call_args.kwargs['json']
        self.assertEqual(body['host'], 'www.negromart.com')
        self.assertEqual(body['keyLocation'], 'https://www.negromart.com/495057b91f8c716b005f95184aecf71b.txt')
        self.assertEqual(body['urlList'], [f'https://www.negromart.com/{tee.sku}/{tee.slug}'])
        self.assertEqual(self.redis.items, set())

    def test_drafts_ignored_but_unpublish_rename_and_delete_announced(self):
        draft = self.product('Draft', status='draft')
        self.assertEqual(self.redis.items, set())

        tee = self.product('Blue Tee')
        old = f'/{tee.sku}/{tee.slug}'
        self.redis.items.clear()
        tee.title = 'Navy Tee'
        tee.save()
        self.assertEqual(self.redis.items, {old, f'/{tee.sku}/{tee.slug}'})

        self.redis.items.clear()
        tee.status = 'disabled'
        tee.save()
        self.assertEqual(self.redis.items, {f'/{tee.sku}/{tee.slug}'})

        self.redis.items.clear()
        live = self.product('Live')
        self.redis.items.clear()
        path = f'/{live.sku}/{live.slug}'
        live.delete()
        self.assertEqual(self.redis.items, {path})
        draft.delete()
        self.assertEqual(self.redis.items, {path})

    def test_failed_send_keeps_the_queue(self):
        tee = self.product('Blue Tee')
        with self.post(status=403):
            self.assertEqual(indexnow.flush(), 0)
        self.assertEqual(self.redis.items, {f'/{tee.sku}/{tee.slug}'})

    def test_off_without_key_or_on_localhost(self):
        for i, settings in enumerate((dict(INDEXNOW_KEY=''), dict(SITE_URL='http://localhost:3000'))):
            with override_settings(**settings), self.post() as post:
                self.product(f'Quiet {i}')
                self.assertEqual(indexnow.flush(), 0)
                post.assert_not_called()
        self.assertEqual(self.redis.items, set())

    def test_submit_all_sends_sitemap_pages(self):
        tee = self.product('Blue Tee')
        with self.post() as post:
            self.assertGreater(indexnow.submit_all(), 0)
        urls = post.call_args.kwargs['json']['urlList']
        self.assertIn('https://www.negromart.com/', urls)
        self.assertIn(f'https://www.negromart.com/{tee.sku}/{tee.slug}', urls)
