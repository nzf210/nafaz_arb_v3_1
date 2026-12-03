"""Shared validation, direction, price, and fee helpers for PnL calculations."""

"""Realized PnL resolution for closed delta-neutral positions (price-only, auditable)."""

import logging
import math
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

BUY_ACTIONS = {"BUY", "BUY_LONG", "BUY_SPOT", "LONG"}
SELL_ACTIONS = {"SELL", "SELL_SHORT", "SELL_SPOT", "SHORT"}
QTY_EPSILON = 1e-10


def _positive(value: Any) -> Optional[float]:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _non_negative(value: Any) -> Optional[float]:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _normalize_timestamp_ms(val: Any) -> Optional[int]:
    """Parse, validate, and convert timestamp to integer milliseconds; rejects non-finite/negative/NaN."""
    if val is None:
        return None
    try:
        f = float(val)
        if math.isfinite(f) and f > 0.0 and not math.isnan(f):
            return int(f)
        return None
    except (TypeError, ValueError, OverflowError):
        return None


def _is_valid_timestamp_ms(val: Any) -> bool:
    return _normalize_timestamp_ms(val) is not None


def resolve_direction(leg: Dict[str, Any]) -> Optional[float]:
    """Return +1 for long legs and -1 for short legs."""
    raw = str(leg.get("side") or leg.get("action") or "").upper()
    if raw in BUY_ACTIONS:
        return 1.0
    if raw in SELL_ACTIONS:
        return -1.0
    return None


def order_price(order: Optional[Dict[str, Any]]) -> Optional[float]:
    """Best available order reference price; may include an unfilled limit price."""
    if not isinstance(order, dict):
        return None
    for key in ("average", "price"):
        price = _positive(order.get(key))
        if price:
            return price
    filled = _positive(order.get("filled"))
    cost = _positive(order.get("cost"))
    if filled and cost:
        return cost / filled
    return None


def order_fill_price(
    order: Optional[Dict[str, Any]], allow_recorded_average: bool = False
) -> Optional[float]:
    """Return an executed price; legacy average-only data needs verified-flat evidence."""
    if not isinstance(order, dict):
        return None
    raw_filled = order.get("filled")
    filled = _positive(raw_filled)
    if filled is None:
        # Compatibility for persisted records predating the filled-quantity field.
        # An explicit zero is never overridden by a recorded average.
        if raw_filled is None and allow_recorded_average:
            return _positive(order.get("average"))
        return None
    average = _positive(order.get("average"))
    if average is not None:
        return average
    cost = _positive(order.get("cost"))
    return cost / filled if cost is not None else None


def resolve_fill_price(
    client: Optional[Any], symbol: str, order: Optional[Dict[str, Any]]
) -> Optional[float]:
    """Resolve an actual fill price from the order or exchange order history only."""
    price = order_fill_price(order)
    if price:
        return price
    order_id = (order or {}).get("id")
    if client is not None and order_id and hasattr(client, "fetch_order"):
        try:
            price = order_fill_price(client.fetch_order(order_id, symbol))
            if price:
                return price
        except Exception as exc:
            logger.warning("fetch_order price fallback failed for %s (%s): %s", order_id, symbol, exc)
    return None


def leg_entry_price(leg: Dict[str, Any]) -> Optional[float]:
    for key in ("entry_avg_price", "price", "vwap_price"):
        price = _positive(leg.get(key))
        if price:
            return price
    return None


def _convert_fee_to_usdt(
    cost: Optional[float],
    currency: Optional[str],
    fill_price: Optional[float] = None,
    symbol: Optional[str] = None,
) -> Optional[float]:
    if cost is None:
        return None
    if cost == 0:
        return 0.0
    cur = str(currency or "").strip().upper()
    if not cur:
        logger.warning("Fee currency is missing (cost=%s); cannot assume USDT", cost)
        return None
    if cur in ("USDT", "USD", "USDC"):
        return cost
    base = symbol.split("/")[0].upper() if symbol and "/" in symbol else None
    if base and cur == base and fill_price and fill_price > 0:
        return cost * fill_price
    logger.warning("Unconvertible fee currency '%s' (cost=%s); cannot assume USDT", cur, cost)
    return None


def order_fee_usdt(
    order: Optional[Dict[str, Any]],
    fill_price: Optional[float] = None,
    symbol: Optional[str] = None,
) -> Optional[float]:
    """Extract a fee; return None when the order payload does not establish one."""
    if not isinstance(order, dict):
        return None
    price = fill_price or order_price(order)
    sym = symbol or order.get("symbol")
    fee = order.get("fee")
    if isinstance(fee, dict):
        cost = _non_negative(fee.get("cost"))
        if cost is not None:
            converted = _convert_fee_to_usdt(cost, fee.get("currency"), price, sym)
            # A reported fee in an unsupported currency makes the whole fee
            # amount unavailable; never fall through to a partial aggregate.
            return converted
    entries = order.get("fees")
    if not isinstance(entries, list) or not entries:
        return None
    total = 0.0
    for entry in entries:
        if not isinstance(entry, dict):
            return None
        entry_cost = _non_negative(entry.get("cost"))
        if entry_cost is None:
            return None
        converted = _convert_fee_to_usdt(entry_cost, entry.get("currency"), price, sym)
        if converted is None:
            # Multi-currency fees are all-or-nothing to avoid understated costs.
            return None
        total += converted
    return total


DEFAULT_TAKER_FEE_RATES: Dict[str, Any] = {
    "okx": {"spot": 0.0008, "perp": 0.0005},
    "bybit": {"spot": 0.0010, "perp": 0.00055},
    "mexc": {"spot": 0.0005, "perp": 0.0008},
    "default": {"spot": 0.0010, "perp": 0.0006},
}


def is_spot_leg(leg: Dict[str, Any]) -> bool:
    """Return True if leg is definitely Spot market, False if Perpetual/Futures/Ambiguous."""
    mt = str(leg.get("market_type") or "").lower()
    if mt in ("spot",):
        return True
    if mt in ("linear_perpetual", "linear_perp", "perp", "swap", "futures"):
        return False
    sym = str(leg.get("symbol") or leg.get("canon_symbol") or leg.get("raw_symbol") or "")
    if any(suffix in sym for suffix in (":USDT", "-SWAP", "_PERP", "SWAP", ":")):
        return False
    if "/" in sym:
        # e.g. BTC/USDT without colon or perp keyword
        return True
    # Ambiguous symbol: do not assume spot; treat conservatively as non-spot
    return False


def get_taker_fee_rate(leg: Dict[str, Any], fee_rates: Optional[Dict[str, Any]] = None) -> float:
    """
    Resolve taker fee rate for a leg following priority:
    1. Direct per-leg 'taker_fee_rate' override.
    2. Account fee_rates passed in.
    3. DEFAULT_TAKER_FEE_RATES for exchange and Spot vs Perpetual market type.
    """
    if leg.get("taker_fee_rate") is not None:
        try:
            val = float(leg["taker_fee_rate"])
            if math.isfinite(val) and val >= 0:
                return val
        except (TypeError, ValueError):
            pass

    rates = dict(DEFAULT_TAKER_FEE_RATES)
    if fee_rates:
        rates.update(fee_rates)
    ex_name = str(leg.get("exchange", "")).lower()
    ex_rate = rates.get(ex_name, rates.get("default", {"spot": 0.0010, "perp": 0.0006}))
    if isinstance(ex_rate, (int, float)):
        return float(ex_rate)
    market = "spot" if is_spot_leg(leg) else "perp"
    return float(ex_rate.get(market, ex_rate.get("perp", 0.0006)))
