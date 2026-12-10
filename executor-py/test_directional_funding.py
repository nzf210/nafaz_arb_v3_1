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
