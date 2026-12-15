from directional_funding import CCXTFundingProvider


class FakeExchange:
    def __init__(self, rows=None, raises=False):
        self.rows = rows or []
        self.raises = raises
        self.calls = []

    def fetch_funding_history(self, symbol, since=None, limit=None):
        self.calls.append((symbol, since, limit))
        if self.raises:
            raise RuntimeError("funding endpoint down")
        return self.rows


def test_funding_provider_sums_stablecoin_payments_inside_holding_window():
    exchange = FakeExchange([
        {"timestamp": 1000, "amount": 0.1, "code": "USDT"},
        {"timestamp": 2000, "amount": -0.04, "code": "USDT"},
        {"timestamp": 5000, "amount": 9.0, "code": "USDT"},  # after close
    ])
    provider = CCXTFundingProvider(exchange)
    value = provider({"symbol": "BTC/USDT:USDT"}, opened_at_ms=1000, closed_at_ms=3000)
    assert abs(value - 0.06) < 1e-12
    assert exchange.calls == [("BTC/USDT:USDT", 1000, 1000)]


def test_funding_provider_returns_zero_for_empty_history():
    provider = CCXTFundingProvider(FakeExchange([]))
    assert provider({"symbol": "BTC/USDT:USDT"}, 1, 2) == 0.0


def test_funding_provider_stays_unknown_when_api_fails():
    provider = CCXTFundingProvider(FakeExchange(raises=True))
    assert provider({"symbol": "BTC/USDT:USDT"}, 1, 2) is None


def test_funding_provider_rejects_missing_or_non_stable_amounts():
    missing = FakeExchange([{"timestamp": 1500, "code": "USDT"}])
    assert CCXTFundingProvider(missing)({"symbol": "BTC/USDT:USDT"}, 1000, 2000) is None

    non_stable = FakeExchange([
        {"timestamp": 1500, "amount": 0.1, "code": "BTC"}
    ])
    assert CCXTFundingProvider(non_stable)({"symbol": "BTC/USDT:USDT"}, 1000, 2000) is None


class FakeMexcExchange(FakeExchange):
    """MEXC rejects funding-history pageSize > 100 with code=600."""

    id = "mexc"

    def fetch_funding_history(self, symbol, since=None, limit=None):
        if limit and limit > 100:
            raise RuntimeError('mexc {"code":600,"message":"pageSize error"}')
        return super().fetch_funding_history(symbol, since=since, limit=limit)


def test_funding_provider_caps_limit_for_mexc_page_size():
    exchange = FakeMexcExchange([])
    provider = CCXTFundingProvider(exchange)
    # Live 2026-12-15: the default 1000 raised code=600 and every futures
    # close was persisted INCOMPLETE with entries halted.
    assert provider({"symbol": "XAU/USDT:USDT"}, 1797319855254, 1797320008863) == 0.0
    assert exchange.calls == [("XAU/USDT:USDT", 1797319855254, 100)]


def test_funding_provider_stays_unknown_on_full_page():
    full = FakeExchange([{"timestamp": 1500, "amount": 0.1, "code": "USDT"}])
    provider = CCXTFundingProvider(full, limit=1)
    assert provider({"symbol": "BTC/USDT:USDT"}, 1000, 2000) is None
