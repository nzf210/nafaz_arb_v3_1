"""Auditable realized PnL calculation for closed positions."""

import logging
import math
from typing import Any, Dict, Optional

from pnl_utils import (
    QTY_EPSILON, _positive, _non_negative, _convert_fee_to_usdt,
    get_taker_fee_rate, resolve_direction, leg_entry_price, order_fill_price, order_fee_usdt,
)

logger = logging.getLogger(__name__)

def leg_closed_qty(position: Dict[str, Any], unwind: Dict[str, Any], suffix: str) -> float:
    """Use reported close quantity; legacy fallback requires explicit verified-flat evidence."""
    key = f"closed_qty_{suffix}"
    reported = _positive(unwind.get(key))
    if reported is not None:
        return reported
    if key in unwind:
        return 0.0
    # An exchange-reported executed quantity is direct evidence of the close,
    # even when older unwind records omitted the normalized closed_qty field.
    order_key = f"order_{suffix}"
    order = unwind.get(order_key)
    filled = _positive(order.get("filled")) if isinstance(order, dict) else None
    if filled is not None:
        return filled
    if unwind.get("verified_flat") is not True:
        return 0.0
    leg = position.get(f"leg_{suffix}") or {}
    return _positive(leg.get("qty")) or _positive(position.get("qty")) or 0.0


def _leg_pnl(
    leg: Dict[str, Any],
    order: Optional[Dict[str, Any]],
    qty: float,
    fee_rates: Optional[Dict[str, float]] = None,
    fallback_estimated_fees: bool = False,
    verified_flat: bool = False,
) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float], Optional[float], Optional[float], str, str, str]:
    taker_fee_rate = get_taker_fee_rate(leg, fee_rates=fee_rates)

    direction = resolve_direction(leg)
    entry = leg_entry_price(leg)
    exit_price = order_fill_price(order, allow_recorded_average=verified_flat)
    order_status = str((order or {}).get("status") or "").lower()

    if order_status == "already_flat":
        # Exchange exposure being flat does not establish how it was closed or its PnL.
        return None, entry, None, None, None, None, "missing", "missing", "missing"

    # 1. Resolve Exit Fee (exact from order, fallback to estimated taker fee if enabled)
    exit_fee = order_fee_usdt(order, fill_price=exit_price, symbol=leg.get("symbol"))
    exit_fee_source = (
        "estimated" if (order or {}).get("fee_source") == "historical_conversion"
        else ("actual" if exit_fee is not None else "missing")
    )
    if exit_fee is None and fallback_estimated_fees and exit_price is not None and qty > QTY_EPSILON:
        exit_fee = exit_price * qty * taker_fee_rate
        exit_fee_source = "estimated"

    # 2. Resolve Entry Fee (exact from leg, fallback to estimated taker fee if enabled)
    entry_fee_value = _non_negative(leg.get("entry_fee_usdt"))
    if entry_fee_value is None and "entry_fee" in leg:
        entry_fee_value = _convert_fee_to_usdt(
            _non_negative(leg.get("entry_fee")),
            leg.get("entry_fee_currency"),
            entry,
            leg.get("symbol"),
        )
    entry_fee_source = (
        "estimated" if leg.get("entry_fee_source") == "historical_conversion"
        else ("actual" if entry_fee_value is not None else "missing")
    )
    if entry_fee_value is None and fallback_estimated_fees and entry is not None and qty > QTY_EPSILON:
        entry_fee_value = entry * qty * taker_fee_rate
        entry_fee_source = "estimated"

    # Combined leg fee and source
    if entry_fee_value is not None and exit_fee is not None:
        fee = entry_fee_value + exit_fee
        if entry_fee_source == "actual" and exit_fee_source == "actual":
            leg_fee_source = "actual"
        else:
            leg_fee_source = "estimated"
    elif fallback_estimated_fees and (entry_fee_value is not None or exit_fee is not None):
        fee = (entry_fee_value or 0.0) + (exit_fee or 0.0)
        leg_fee_source = "estimated"
    else:
        fee = None
        leg_fee_source = "missing"

    if direction is None or entry is None or exit_price is None or qty <= QTY_EPSILON:
        return None, entry, exit_price, fee, entry_fee_value, exit_fee, leg_fee_source, entry_fee_source, exit_fee_source

    gross_pnl = (exit_price - entry) * qty * direction
    return gross_pnl, entry, exit_price, fee, entry_fee_value, exit_fee, leg_fee_source, entry_fee_source, exit_fee_source



def compute_realized_pnl(
    position: Dict[str, Any],
    unwind: Dict[str, Any],
    fee_rates: Optional[Dict[str, float]] = None,
    fallback_estimated_fees: bool = False,
) -> Dict[str, Any]:
    """
    Compute gross realized price PnL plus fee total and net PnL from verified closes.

    Returns a summary dict with verified/estimated/incomplete pnl_status according to Gate 1.
    """
    funding_usdt, funding_data_available, funding_source = resolve_funding_usdt(unwind)
    legs, gross, priced_legs, fees, fee_data_available, entry_fees, exit_fees, fee_status = resolve_leg_pnl(
        position, unwind, fee_rates=fee_rates, fallback_estimated_fees=fallback_estimated_fees
    )
    # A paired-position realized total is only valid when both legs are priced.
    realized = gross if priced_legs == 2 else None
    net = compute_net_pnl(realized, fees, funding_usdt, fee_data_available, funding_data_available)
    pnl_status = determine_pnl_status(priced_legs, fee_status, funding_data_available, funding_source)

    fee_src_a = legs.get("leg_a", {}).get("fee_source", "missing")
    fee_src_b = legs.get("leg_b", {}).get("fee_source", "missing")

    return {
        "realized_pnl_usdt": realized,
        "fees_usdt": fees if fee_data_available else None,
        "entry_fees_usdt": entry_fees if fee_data_available else None,
        "exit_fees_usdt": exit_fees if fee_data_available else None,
        "funding_usdt": funding_usdt if funding_data_available else None,
        "net_pnl_usdt": net,
        "pnl_status": pnl_status,
        "fee_status": fee_status,
        "fee_source_a": fee_src_a,
        "fee_source_b": fee_src_b,
        "funding_source": funding_source if funding_data_available else "missing",
        "legs": legs,
    }


def resolve_funding_usdt(unwind: Dict[str, Any]) -> tuple[Optional[float], bool, str]:
    if "funding_usdt" not in unwind or unwind.get("funding_usdt") is None:
        return None, False, "missing"
    try:
        funding_usdt = float(unwind.get("funding_usdt"))
    except (TypeError, ValueError, OverflowError):
        return None, False, "missing"
    if not math.isfinite(funding_usdt):
        return None, False, "missing"
    funding_source = str(unwind.get("funding_source") or "").strip()
    if funding_source not in ("settlement", "settlement_history", "estimated"):
        # A numeric value without provenance is not proof of a settlement.
        return None, False, "missing"
    return funding_usdt, True, funding_source


def resolve_leg_pnl(
    position: Dict[str, Any],
    unwind: Dict[str, Any],
    fee_rates: Optional[Dict[str, float]] = None,
    fallback_estimated_fees: bool = False,
) -> tuple[Dict[str, Any], float, int, float, bool, float, float, str]:
    gross = 0.0
    fees = 0.0
    entry_fees_total = 0.0
    exit_fees_total = 0.0
    priced_legs = 0
    fee_data_available = True
    any_estimated_fee = False
    legs: Dict[str, Any] = {}
    for leg_key, order_key, suffix in (("leg_a", "order_a", "a"), ("leg_b", "order_b", "b")):
        leg = position.get(leg_key) or {}
        order = unwind.get(order_key)
        qty = leg_closed_qty(position, unwind, suffix)
        res = _leg_pnl(
            leg, order, qty, fee_rates=fee_rates, fallback_estimated_fees=fallback_estimated_fees,
            verified_flat=unwind.get("verified_flat") is True,
        )
        leg_pnl, entry, exit_price, fee, entry_fee, exit_fee, leg_fee_src, entry_src, exit_src = res
        if fee is None or leg_fee_src == "missing":
            fee_data_available = False
        else:
            fees += fee
            entry_fees_total += (entry_fee or 0.0)
            exit_fees_total += (exit_fee or 0.0)
        if leg_fee_src == "estimated":
            any_estimated_fee = True
        if leg_pnl is not None:
            gross += leg_pnl
            priced_legs += 1
        legs[leg_key] = {
            "qty": qty,
            "entry_price": entry,
            "exit_price": exit_price,
            "realized_pnl_usdt": leg_pnl,
            "fee_usdt": fee,
            "entry_fee_usdt": entry_fee,
            "exit_fee_usdt": exit_fee,
            "fee_source": leg_fee_src,
            "entry_fee_source": entry_src,
            "exit_fee_source": exit_src,
        }

    overall_fee_status = "verified" if (fee_data_available and not any_estimated_fee) else ("estimated" if fee_data_available else "unavailable")

    # Asymmetric quantity validation for delta-neutral arbitrage
    qty_a = legs.get("leg_a", {}).get("qty", 0.0)
    qty_b = legs.get("leg_b", {}).get("qty", 0.0)
    if priced_legs == 2 and abs(qty_a - qty_b) > QTY_EPSILON:
        logger.warning(
            "Closed position legs had asymmetric quantities: leg_a=%.6f, leg_b=%.6f (drift=%.6f)",
            qty_a, qty_b, abs(qty_a - qty_b)
        )

    return legs, gross, priced_legs, fees, fee_data_available, entry_fees_total, exit_fees_total, overall_fee_status


def compute_net_pnl(
    realized: Optional[float],
    fees: float,
    funding_usdt: Optional[float],
    fee_available: bool,
    funding_available: bool,
) -> Optional[float]:
    if realized is None or not fee_available or not funding_available:
        return None
    return realized - fees + float(funding_usdt or 0.0)


def determine_pnl_status(
    priced_legs: int,
    fee_status: str,
    funding_available: bool,
    funding_source: str = "settlement",
) -> str:
    """
    Gate 1 PnL status classifier:
    - 'verified': exactly 2 priced legs, actual exchange fees, confirmed funding settlement
    - 'estimated': 2 priced legs, but fee or funding is estimated
    - 'incomplete': missing legs, missing fee, or missing funding
    """
    if priced_legs < 2:
        return "incomplete"
    if fee_status == "unavailable" or not funding_available or funding_source == "missing":
        return "incomplete"
    if fee_status == "verified" and funding_source in ("settlement", "settlement_history"):
        return "verified"
    if fee_status in ("verified", "estimated") and funding_source in ("settlement", "settlement_history", "estimated"):
        return "estimated"
    return "incomplete"


def estimate_price_pnl(position: Dict[str, Any], prices: Dict[str, float]) -> Optional[float]:
    """Gross price PnL if both legs were closed now at the supplied mark prices."""
    if not prices:
        return None
    total = 0.0
    priced = 0
    for leg_key in ("leg_a", "leg_b"):
        leg = position.get(leg_key) or {}
        direction = resolve_direction(leg)
        entry = leg_entry_price(leg)
        mark = _positive(prices.get(leg_key))
        qty = _positive(leg.get("qty")) or _positive(position.get("qty")) or 0.0
        if direction is None or entry is None or mark is None or qty <= QTY_EPSILON:
            continue
        total += (mark - entry) * qty * direction
        priced += 1
    return total if priced == 2 else None
