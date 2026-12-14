import pytest

from directional_execution import (
    ExecutionBook, ExecutionConfig, choose_execution_plan, execution_book_for_side,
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


def test_market_liquidity_mode_takes_the_touch_even_with_weak_urgency():
    book = ExecutionBook(99.9, 100.1, 10, 10, 0.05)
    taking = ExecutionConfig(
        max_spread_pct=0.2, max_slippage_pct=0.15, min_depth_multiple=2,
        market_urgency_threshold=0.8, tick_size=0.1,
        entry_liquidity_mode="market",
    )
    plan = choose_execution_plan("SELL", 1, book, taking, urgency=0.05)
    assert plan.accepted and plan.order_type == "MARKET"
    assert plan.reason == "liquidity_mode_market" and plan.limit_price is None


def test_market_liquidity_mode_still_enforces_cost_and_depth_guards():
    taking = ExecutionConfig(
        max_spread_pct=0.2, max_slippage_pct=0.15, min_depth_multiple=2,
        market_urgency_threshold=0.8, tick_size=0.1,
        entry_liquidity_mode="market",
    )
    wide = choose_execution_plan(
        "BUY", 1, ExecutionBook(99, 101, 10, 10, 0.05), taking, 0.05
    )
    thin = choose_execution_plan(
        "BUY", 1, ExecutionBook(99.9, 100.1, 10, 0.2, 0.05), taking, 0.05
    )
    assert not wide.accepted and wide.reason == "spread_above_limit"
    assert not thin.accepted and thin.reason == "insufficient_depth"


def test_unknown_liquidity_mode_is_rejected():
    book = ExecutionBook(99.9, 100.1, 10, 10, 0.05)
    bad = ExecutionConfig(
        max_spread_pct=0.2, max_slippage_pct=0.15, min_depth_multiple=2,
        market_urgency_threshold=0.8, tick_size=0.1,
        entry_liquidity_mode="aggressive",
    )
    with pytest.raises(ValueError, match="invalid execution book or configuration"):
        choose_execution_plan("BUY", 1, book, bad, 0.2)



def test_execution_book_estimates_side_specific_depth_and_slippage():
    orderbook = {
        "bids": [[99.9, 2], [99.8, 3]],
        "asks": [[100.1, 1], [100.2, 3]],
    }
    buy_book = execution_book_for_side(orderbook, "BUY", 2)
    sell_book = execution_book_for_side(orderbook, "SELL", 2)
    assert buy_book.best_bid == 99.9 and buy_book.best_ask == 100.1
    assert buy_book.ask_depth == 4
    assert buy_book.estimated_slippage_pct > 0
    assert sell_book.bid_depth == 5
    assert sell_book.estimated_slippage_pct > 0


def test_execution_book_rejects_insufficient_or_crossed_orderbook():
    with pytest.raises(ValueError, match="insufficient"):
        execution_book_for_side(
            {"bids": [[99, 1]], "asks": [[101, 1]]}, "BUY", 2
        )
    with pytest.raises(ValueError, match="crossed"):
        execution_book_for_side(
            {"bids": [[101, 1]], "asks": [[100, 1]]}, "BUY", 0.5
        )
