"""Compatibility facade for the split PnL implementation.

Existing consumers continue importing PnL helpers from this module.
Implementation is split by responsibility to keep source files focused.
"""

from pnl_utils import (
    logger, BUY_ACTIONS, SELL_ACTIONS, QTY_EPSILON, DEFAULT_TAKER_FEE_RATES,
    _positive, _non_negative, _normalize_timestamp_ms, _is_valid_timestamp_ms,
    resolve_direction, order_price, order_fill_price, resolve_fill_price, leg_entry_price,
    _convert_fee_to_usdt, order_fee_usdt, is_spot_leg, get_taker_fee_rate,
)
from pnl_realized import (
    leg_closed_qty, _leg_pnl, compute_realized_pnl, resolve_funding_usdt,
    resolve_leg_pnl, compute_net_pnl, determine_pnl_status, estimate_price_pnl,
)
from pnl_funding_schedule import (
    _FUNDING_HISTORY_CACHE, MAX_FUNDING_CACHE_ENTRIES, FUNDING_CACHE_TTL_MS,
    _get_funding_cache, _set_funding_cache, _clear_funding_cache,
    DISALLOWED_LEDGER_TYPES, parse_interval_hours, resolve_canonical_settlement_type,
    get_expected_settlement_boundaries, count_expected_settlements,
)
from pnl_funding_history import get_real_leg_funding
from pnl_position_funding import PositionFundingResult, calculate_position_funding
from pnl_estimates import estimate_net_exit_pnl
