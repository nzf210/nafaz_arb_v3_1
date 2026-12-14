from directional_execution import ExecutionConfig
from directional_execution_5m import ExecutionUrgencyConfig
from directional_execution_provider import CCXTExecutionOptimizer


def _ohlcv():
    rows = []
    for index in range(8):
        open_price = 100 + index * 0.05
        close_price = open_price + (0.5 if index == 7 else 0.1)
        rows.append([index, open_price, close_price + 0.1, open_price - 0.1,
                     close_price, 300 if index == 7 else 100])
    return rows


class FakeExchange:
    def fetch_ohlcv(self, symbol, timeframe, limit):
        assert timeframe == "5m"
        return _ohlcv()[-limit:]

    def fetch_order_book(self, symbol, limit):
        return {
            "bids": [[99.9, 5], [99.8, 5]],
            "asks": [[100.1, 5], [100.2, 5]],
        }


def test_execution_optimizer_combines_5m_urgency_with_book_plan():
    optimizer = CCXTExecutionOptimizer(
        FakeExchange(),
        ExecutionUrgencyConfig(3, 0.2, 1.2, 1.0),
        ExecutionConfig(0.5, 0.5, 2, 0.8, 0.1),
    )
    result = optimizer.plan("BTC/USDT", "BUY", 1, 100)
    assert result.plan.accepted
    assert result.plan.side == "BUY"
    assert result.urgency is not None
    assert result.urgency.urgency > 0


def test_execution_optimizer_fails_closed_when_market_data_is_unavailable():
    class BrokenExchange:
        def fetch_ohlcv(self, symbol, timeframe, limit):
            raise RuntimeError("timeout")

    optimizer = CCXTExecutionOptimizer(
        BrokenExchange(),
        ExecutionUrgencyConfig(3, 0.2, 1.2, 1.0),
        ExecutionConfig(0.5, 0.5, 2, 0.8, 0.1),
        sleep=lambda _: None,
    )
    result = optimizer.plan("BTC/USDT", "BUY", 1, 100)
    assert not result.plan.accepted
    assert result.plan.reason.startswith("execution_data_unavailable")


def test_execution_optimizer_retries_a_transient_data_error():
    class FlakyExchange(FakeExchange):
        calls = 0

        def fetch_ohlcv(self, symbol, timeframe, limit):
            FlakyExchange.calls += 1
            if FlakyExchange.calls == 1:
                raise RuntimeError('mexc {"success":false,"code":510}')
            return super().fetch_ohlcv(symbol, timeframe, limit)

    optimizer = CCXTExecutionOptimizer(
        FlakyExchange(),
        ExecutionUrgencyConfig(3, 0.2, 1.2, 1.0),
        ExecutionConfig(0.5, 0.5, 2, 0.8, 0.1),
        sleep=lambda _: None,
    )
    result = optimizer.plan("BTC/USDT", "BUY", 1, 100)
    assert FlakyExchange.calls == 2
    assert result.plan.accepted



def test_execution_optimizer_rejects_stale_5m_candles():
    exchange = FakeExchange()
    optimizer = CCXTExecutionOptimizer(
        exchange,
        ExecutionUrgencyConfig(3, 0.2, 1.2, 1.0),
        ExecutionConfig(0.5, 0.5, 2, 0.8, 0.1),
        max_candle_staleness_intervals=2,
        clock_ms=lambda: 100_000_000,
    )
    result = optimizer.plan("BTC/USDT", "BUY", 0.01, 100)
    assert not result.plan.accepted
    assert "stale" in result.plan.reason
