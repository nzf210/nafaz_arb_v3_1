from directional_telegram_format import format_directional_positions


def test_directional_position_format_includes_unrealized_pnl():
    text = format_directional_positions([{
        "symbol": "BTC/USDT:USDT",
        "exchange": "mexc",
        "side": "SHORT",
        "status": "PROTECTED",
        "quantity": 0.01,
        "notional_usdt": 10.0,
        "entry_price": 50000,
        "current_sl": 51000,
        "unrealized_pnl_usdt": 0.1234,
    }])
    assert "PnL" in text
    assert "+0.1234 USDT" in text


def test_directional_position_format_omits_pnl_when_unknown():
    text = format_directional_positions([{
        "symbol": "BTC/USDT:USDT",
        "exchange": "mexc",
        "side": "SHORT",
        "status": "PROTECTION_PENDING",
        "quantity": 0.01,
        "entry_price": 50000,
    }])
    assert "PnL" not in text
