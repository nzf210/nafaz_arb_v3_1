from types import SimpleNamespace

from directional_feature_snapshot import build_feature_snapshot
from directional_regime import DirectionalAction, MarketRegime


def test_feature_snapshot_serializes_signal_sizing_and_execution_context():
    signal = SimpleNamespace(
        action=DirectionalAction.SPOT_LONG,
        regime=MarketRegime.BULLISH_STRONG,
        entry_price=100.0,
        initial_stop=95.0,
        targets=SimpleNamespace(tp1=110.0, tp2=115.0),
        atr_1h_snapshot=2.0,
        swing_low_1h=94.0,
        swing_high_1h=99.0,
        signal_timestamp_ms=123456,
    )
    plan = SimpleNamespace(
        accepted=True, order_type="MARKET", side="BUY", reason="urgency_market"
    )
    detail = SimpleNamespace(
        spread_pct=0.05, estimated_slippage_pct=0.1,
        available_depth_quote_usdt=1000.0, estimated_execution_price=100.1,
    )
    snapshot = build_feature_snapshot(
        signal=signal, exchange="okx", symbol="BTC/USDT", market_type="spot",
        position_side="LONG", strategy_type="SPOT_LONG", quantity=0.5,
        risk_budget_usdt=1.0, risk_amount_usdt=0.5, notional_usdt=50.0,
        captured_at_ms=124000, execution_plan=plan, execution_detail=detail,
        extra={"bad_number": float("nan"), "nested": {"value": 1}},
    )
    assert snapshot["schema_version"] == 1
    assert snapshot["signal"]["action"] == "SPOT_LONG"
    assert snapshot["signal"]["regime"] == "BULLISH_STRONG"
    assert snapshot["signal"]["tp1_price"] == 110.0
    assert snapshot["sizing"]["notional_usdt"] == 50.0
    assert snapshot["execution"]["spread_pct"] == 0.05
    assert snapshot["extra"]["bad_number"] is None
    assert snapshot["extra"]["nested"] == {"value": 1}
