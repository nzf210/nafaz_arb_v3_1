import unittest
from datetime import datetime, timedelta, timezone
import email.utils
from unittest import mock

from distributed_rate_limit import (
    SharedRateLimiter,
    _quota_key,
    _retry_after_seconds,
    _scope,
    install_shared_rate_limiter,
)


class FakeRedis:
    def __init__(self, waits=None):
        self.waits = list(waits or [0])
        self.calls = []
        self.hashes = []

    def eval(self, script, numkeys, key, cooldown_key, rate, burst, cost):
        self.calls.append((numkeys, key, cooldown_key, rate, burst, cost))
        return self.waits.pop(0) if self.waits else 0

    def hincrby(self, key, field, amount):
        self.hashes.append((key, field, amount))
        return amount

    def psetex(self, key, milliseconds, value):
        self.calls.append(("cooldown", key, milliseconds, value))


class FakeExchange:
    def __init__(self):
        self.calls = []

    def fetch2(self, path, api="public", method="GET", params=None, headers=None,
               body=None, config=None):
        self.calls.append((path, api, method))
        return {"ok": True}


class ModernFakeExchange:
    """Models the bundled CCXT BaseExchange.fetch2 signature."""

    def __init__(self):
        self.calls = []

    def fetch2(self, path, api=("public",), method="GET", params=None, config=None):
        self.calls.append((path, api, method, config))
        return {"ok": True}


class DistributedRateLimitTests(unittest.TestCase):
    def test_scope_separates_public_private_and_order(self):
        self.assertEqual(_scope("public", "/api/v5/market/books"), "public")
        self.assertEqual(_scope("private", "/api/v5/account/balance"), "private")
        self.assertEqual(_scope("private", "/api/v5/trade/order"), "order")

    def test_public_key_matches_shared_go_namespace(self):
        self.assertEqual(_quota_key("okx", "public"),
                         "nafaz:rl:v1:okx:public:ip")

    def test_retry_after_seconds_and_http_date(self):
        self.assertEqual(_retry_after_seconds("2"), 2.0)
        now = datetime.now(timezone.utc)
        future = email.utils.format_datetime(now + timedelta(seconds=10))
        self.assertGreater(_retry_after_seconds(future, now), 0.0)

    def test_acquire_waits_for_shared_bucket(self):
        redis = FakeRedis([25, 0])
        sleeps = []
        limiter = SharedRateLimiter(redis, "okx", sleep=sleeps.append)
        limiter.acquire("public", 1)
        self.assertEqual(sleeps, [0.025])
        self.assertEqual(len(redis.calls), 2)

    def test_large_request_cost_fits_bucket_capacity(self):
        redis = FakeRedis([0])
        limiter = SharedRateLimiter(redis, "mexc")
        limiter.acquire("public", 25)

        _, _, _, rate, burst, cost = redis.calls[0]
        self.assertEqual(rate, 15.0)
        self.assertEqual(burst, 25.0)
        self.assertEqual(cost, 25.0)

    def test_acquire_falls_back_when_shared_bucket_starves(self):
        redis = FakeRedis([1000, 1000, 1000, 0])
        sleeps = []
        limiter = SharedRateLimiter(redis, "mexc", sleep=sleeps.append)
        with mock.patch.dict("os.environ", {"RATE_LIMIT_MAX_WAIT_MS": "1500"}):
            limiter.acquire("public", 100)
        # One bounded sleep, then the caller falls back to CCXT's local limiter
        # instead of waiting forever behind a competing consumer.
        self.assertEqual(sleeps, [1.0])
        self.assertEqual(len(redis.calls), 2)

    def test_ccxt_fetch2_is_wrapped(self):
        redis = FakeRedis([0])
        exchange = FakeExchange()
        install_shared_rate_limiter(exchange, redis, "okx")
        self.assertEqual(exchange.fetch2("/market/books"), {"ok": True})
        self.assertEqual(exchange.calls[0][0], "/market/books")
        self.assertEqual(redis.calls[0][1], "nafaz:rl:v1:okx:public:ip")

    def test_ccxt_fetch2_wrapper_supports_current_config_signature(self):
        redis = FakeRedis([0])
        exchange = ModernFakeExchange()
        install_shared_rate_limiter(exchange, redis, "mexc")

        self.assertEqual(
            exchange.fetch2("/market/books", ["private"], "GET", {}, {"cost": 2}),
            {"ok": True},
        )
        self.assertEqual(exchange.calls[0][0], "/market/books")
        self.assertEqual(exchange.calls[0][3], {"cost": 2})
        self.assertEqual(redis.calls[0][-1], 2)

    def test_retry_after_is_shared(self):
        redis = FakeRedis([0])
        limiter = SharedRateLimiter(redis, "bybit")
        exc = RuntimeError("rate limited")
        exc.headers = {"Retry-After": "3"}
        limiter.record_retry_after("public", exc)
        self.assertTrue(any(call[0] == "cooldown" and call[2] == 3000
                            for call in redis.calls))


if __name__ == "__main__":
    unittest.main()
