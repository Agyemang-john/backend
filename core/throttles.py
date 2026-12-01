"""
core/throttles.py
The site-wide rate limits (REST_FRAMEWORK DEFAULT_THROTTLE_CLASSES), counted
cheaply.

DRF's own throttles keep a list of every request's time per client and read,
trim and write that whole list back to Redis on every API call. With the anon
limit at 4,000 a day that list grows to thousands of entries, and server-side
rendering sends many shoppers' requests from the same few addresses, so the
busiest lists were the ones rewritten most. These count in fixed windows
instead: one atomic increment per request, whatever the traffic.

Same rates, same scopes ("anon", "user"), same 429 + Retry-After. A burst can
straddle two windows, which is fine for limits this size. If Redis is down,
requests are let through, as before (the cache ignores errors).
"""
import time

from rest_framework.throttling import AnonRateThrottle, UserRateThrottle


class _FixedWindowMixin:

    def allow_request(self, request, view):
        if self.rate is None:
            return True
        self.key = self.get_cache_key(request, view)
        if self.key is None:
            return True

        now = time.time()
        window = int(now // self.duration)
        self._retry_after = self.duration - (now % self.duration)
        key = f"{self.key}:fw{window}"
        try:
            # add() only succeeds for the first request of the window.
            count = 1 if self.cache.add(key, 1, timeout=self.duration + 60) else self.cache.incr(key)
        except Exception:      # key evicted between add and incr, or Redis unavailable
            return True
        if count is None:      # cache errors are swallowed (IGNORE_EXCEPTIONS)
            return True
        return count <= self.num_requests

    def wait(self):
        return getattr(self, '_retry_after', None)


class AnonCountThrottle(_FixedWindowMixin, AnonRateThrottle):
    pass


class UserCountThrottle(_FixedWindowMixin, UserRateThrottle):
    pass
