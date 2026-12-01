import pytest

from directional_execution import (
    ExecutionBook, ExecutionConfig, choose_execution_plan,
)


CONFIG = ExecutionConfig(
    max_spread_pct=0.2,
    max_slippage_pct=0.15,
    min_depth_multiple=2,
    market_urgency_threshold=0.8,
    tick_size=0.1,
)


def test_5m_execution_chooses_passive_limit_without_changing_direction():
    book = ExecutionBook(99.9, 100.1, 10, 10, 0.05)
    buy = choose_execution_plan("BUY", 1, book, CONFIG, urgency=0.2)
    sell = choose_execution_plan("SELL", 1, book, CONFIG, urgency=0.2)
    assert buy.accepted and buy.order_type == "LIMIT" and buy.limit_price == 99.9
    assert sell.accepted and sell.order_type == "LIMIT" and sell.limit_price == 100.1


def test_5m_execution_uses_market_only_when_urgency_and_cost_gates_pass():
    book = ExecutionBook(99.9, 100.1, 10, 10, 0.05)
    plan = choose_execution_plan("BUY", 1, book, CONFIG, urgency=0.9)
    assert plan.accepted and plan.order_type == "MARKET"
    assert plan.limit_price is None


def test_5m_execution_rejects_bad_spread_slippage_or_depth():
    wide = choose_execution_plan(
        "BUY", 1, ExecutionBook(99, 101, 10, 10, 0.05), CONFIG, 0.2
    )
    slip = choose_execution_plan(
        "BUY", 1, ExecutionBook(99.9, 100.1, 10, 10, 0.5), CONFIG, 0.2
    )
    depth = choose_execution_plan(
        "BUY", 1, ExecutionBook(99.9, 100.1, 10, 1, 0.05), CONFIG, 0.2
    )
    assert not wide.accepted and wide.reason == "spread_above_limit"
    assert not slip.accepted and slip.reason == "slippage_above_limit"
    assert not depth.accepted and depth.reason == "insufficient_depth"


def test_execution_rejects_invalid_side_and_urgency():
    book = ExecutionBook(99.9, 100.1, 10, 10, 0.05)
    with pytest.raises(ValueError):
        choose_execution_plan("SHORT", 1, book, CONFIG, 0.2)
    with pytest.raises(ValueError):
        choose_execution_plan("BUY", 1, book, CONFIG, 1.1)
