"""
core/tests_throttles.py
The site-wide rate limits count with one increment per request (core/throttles.py).

Run with:  DB_HOST=localhost python manage.py test core.tests_throttles --keepdb
"""
from unittest import mock

from django.core.cache import cache
from django.test import SimpleTestCase, override_settings
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from core.throttles import AnonCountThrottle

LOCMEM = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache'}}


class View(APIView):
    pass


@override_settings(CACHES=LOCMEM)
class FixedWindowThrottleTests(SimpleTestCase):

    def setUp(self):
        cache.clear()
        self.factory = APIRequestFactory()

    def throttle(self, rate='3/min'):
        with mock.patch.object(AnonCountThrottle, 'THROTTLE_RATES', {'anon': rate}):
            t = AnonCountThrottle()
        t.cache = cache
        return t

    def request(self, ip='203.0.113.7'):
        req = self.factory.get('/', REMOTE_ADDR=ip)
        req.user = mock.Mock(is_authenticated=False)
        return req

    def test_allows_up_to_the_rate_then_refuses_with_retry_after(self):
        t = self.throttle()
        results = [t.allow_request(self.request(), View()) for _ in range(4)]
        self.assertEqual(results, [True, True, True, False])
        self.assertTrue(0 < t.wait() <= 60)

    def test_each_client_counts_separately_and_stores_a_number(self):
        t = self.throttle('1/min')
        self.assertTrue(t.allow_request(self.request('203.0.113.1'), View()))
        self.assertTrue(t.allow_request(self.request('203.0.113.2'), View()))
        self.assertFalse(t.allow_request(self.request('203.0.113.1'), View()))
        self.assertEqual(cache.get(f"{t.key}:fw{int(__import__('time').time() // 60)}"), 2)

    def test_cache_failure_lets_requests_through(self):
        t = self.throttle('1/min')
        t.cache = mock.Mock(add=mock.Mock(side_effect=ConnectionError), incr=mock.Mock(side_effect=ConnectionError))
        self.assertTrue(t.allow_request(self.request(), View()))
