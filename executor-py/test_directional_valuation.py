from directional_valuation import unrealized_pnl_usdt


def test_unrealized_pnl_is_side_aware():
    long = {"side": "LONG", "entry_price": 100, "quantity": 2}
    short = {"side": "SHORT", "entry_price": 100, "quantity": 2}
    assert unrealized_pnl_usdt(long, 110) == 20
    assert unrealized_pnl_usdt(short, 110) == -20


def test_unrealized_pnl_rejects_unknown_or_invalid_values():
    assert unrealized_pnl_usdt({"side": "LONG"}, 110) is None
    assert unrealized_pnl_usdt(
        {"side": "LONG", "entry_price": 0, "quantity": 2}, 110
    ) is None
    assert unrealized_pnl_usdt(
        {"side": "SIDEWAYS", "entry_price": 100, "quantity": 2}, 110
    ) is None
