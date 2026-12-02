"""Compatibility tests for the public pnl facade and split implementation."""
from pnl import (
    calculate_position_funding,
    compute_realized_pnl,
    estimate_net_exit_pnl,
    get_real_leg_funding,
    _clear_funding_cache,
)
from pnl_estimates import estimate_net_exit_pnl as estimate_impl
from pnl_funding_history import get_real_leg_funding as funding_impl
from pnl_position_funding import calculate_position_funding as position_funding_impl
from pnl_realized import compute_realized_pnl as realized_impl


def test_pnl_facade_preserves_existing_imports():
    assert compute_realized_pnl is realized_impl
    assert get_real_leg_funding is funding_impl
    assert calculate_position_funding is position_funding_impl
    assert estimate_net_exit_pnl is estimate_impl
    assert callable(_clear_funding_cache)
