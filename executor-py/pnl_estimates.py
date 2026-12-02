"""Estimated floating exit PnL for open positions."""

import logging
import time
from typing import Any, Dict, Optional

from pnl_utils import (
    DEFAULT_TAKER_FEE_RATES, QTY_EPSILON, _positive, _non_negative,
    _convert_fee_to_usdt, resolve_direction, leg_entry_price,
    get_taker_fee_rate, is_spot_leg,
)
from pnl_funding_schedule import parse_interval_hours, count_expected_settlements
from pnl_funding_history import get_real_leg_funding

logger = logging.getLogger(__name__)

def estimate_net_exit_pnl(
    position: Dict[str, Any],
    prices: Dict[str, float],
    exchanges: Optional[Dict[str, Any]] = None,
    default_fee_rates: Optional[Dict[str, float]] = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Estimate net exit PnL for an open delta-neutral position.

    Includes:
    - Gross price PnL from entry prices to current mark prices for both legs.
    - Entry fees (exact if recorded >= 0, otherwise estimated from fee rates).
    - Exit fees (estimated from current mark prices and taker fee rates).
    - Funding cash flow (estimated based on elapsed settlement intervals and funding rates).

    Returns a dict with:
      gross_pnl_usdt: Optional[float]
      entry_fees_usdt: Optional[float]
      exit_fees_usdt: Optional[float]
      fees_usdt: Optional[float]
      funding_usdt: Optional[float]
      net_pnl_usdt: Optional[float]
      data_status: "complete" | "partial" | "unavailable"
      legs: Dict[str, Dict[str, Any]]
    """
    fee_rates = dict(DEFAULT_TAKER_FEE_RATES)
    if default_fee_rates:
        fee_rates.update(default_fee_rates)

    qty = _positive(position.get("qty"))
    if not prices or qty is None or qty <= QTY_EPSILON:
        return {
            "gross_pnl_usdt": None,
            "entry_fees_usdt": None,
            "exit_fees_usdt": None,
            "fees_usdt": None,
            "funding_usdt": None,
            "net_pnl_usdt": None,
            "data_status": "unavailable",
            "legs": {},
        }

    curr_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    opened_ms = int(position.get("opened_at_ms") or 0)
    elapsed_ms = max(0, curr_ms - opened_ms) if opened_ms > 0 else 0

    gross_total = 0.0
    entry_fees_total = 0.0
    exit_fees_total = 0.0
    has_recorded_funding = position.get("funding_usdt") is not None
    funding_total = float(position["funding_usdt"]) if has_recorded_funding else 0.0
    all_funding_available = True
    any_funding_estimated = False
    all_entry_fees_exact = True
    priced_legs = 0
    legs_summary: Dict[str, Any] = {}

    for leg_key in ("leg_a", "leg_b"):
        leg = position.get(leg_key) or {}
        direction = resolve_direction(leg)
        entry_price = leg_entry_price(leg)
        symbol = str(leg.get("symbol") or leg.get("canon_symbol") or leg.get("raw_symbol") or "")
        mark_price = _positive(prices.get(leg_key))
        if mark_price is None and symbol:
            mark_price = _positive(prices.get(symbol))
        ex_name = str(leg.get("exchange", "")).lower()
        taker_fee_rate = get_taker_fee_rate(leg, fee_rates=default_fee_rates)

        leg_qty = _positive(leg.get("qty")) or _positive(leg.get("entry_qty")) or _positive(leg.get("filled")) or qty

        if direction is None or entry_price is None or mark_price is None or leg_qty <= QTY_EPSILON:
            legs_summary[leg_key] = {"status": "unpriced"}
            continue

        priced_legs += 1
        leg_gross = (mark_price - entry_price) * leg_qty * direction
        gross_total += leg_gross

        entry_fee_val = _non_negative(leg.get("entry_fee_usdt"))
        if entry_fee_val is None and "entry_fee" in leg:
            entry_fee_val = _convert_fee_to_usdt(
                _non_negative(leg.get("entry_fee")),
                leg.get("entry_fee_currency"),
                entry_price,
                symbol,
            )
        if entry_fee_val is not None:
            leg_entry_fee = entry_fee_val
        else:
            all_entry_fees_exact = False
            leg_entry_fee = entry_price * leg_qty * taker_fee_rate
        entry_fees_total += leg_entry_fee

        leg_exit_fee = mark_price * leg_qty * taker_fee_rate
        exit_fees_total += leg_exit_fee

        leg_funding = 0.0
        if not has_recorded_funding and (":USDT" in symbol or not is_spot_leg(leg)):
            try:
                interval_hours = max(parse_interval_hours(leg.get("interval_hours"), 8), 1)
            except (TypeError, ValueError, OverflowError):
                interval_hours = 8

            offset_ms = 0
            if leg.get("next_funding_time") is not None:
                try:
                    offset_ms = int(leg["next_funding_time"]) % (interval_hours * 3600_000)
                except (TypeError, ValueError):
                    pass

            real_funding = None
            if exchanges and ex_name in exchanges and opened_ms > 0:
                client = exchanges[ex_name]
                real_funding = get_real_leg_funding(
                    client, ex_name, symbol, opened_ms, curr_ms, interval_hours=interval_hours, offset_ms=offset_ms
                )

            if real_funding is not None:
                leg_funding = real_funding
            else:
                funding_rate = None
                if leg.get("current_funding_rate") is not None:
                    try:
                        funding_rate = float(leg["current_funding_rate"])
                    except (TypeError, ValueError):
                        pass
                if funding_rate is None and exchanges and ex_name in exchanges:
                    client = exchanges[ex_name]
                    if hasattr(client, "fetch_funding_rate"):
                        try:
                            fr_res = client.fetch_funding_rate(symbol)
                            if isinstance(fr_res, dict):
                                if fr_res.get("fundingRate") is not None:
                                    funding_rate = float(fr_res["fundingRate"])
                                live_int = fr_res.get("interval") or fr_res.get("intervalHours")
                                if live_int:
                                    interval_hours = max(parse_interval_hours(live_int, interval_hours), 1)
                                nft = fr_res.get("nextFundingTime") or fr_res.get("fundingTimestamp")
                                if nft:
                                    offset_ms = int(nft) % (interval_hours * 3600_000)
                        except Exception as exc:
                            logger.debug("Failed to fetch funding rate for %s: %s", symbol, exc)

                expected_settlements = count_expected_settlements(
                    opened_ms, curr_ms, interval_hours=interval_hours, offset_ms=offset_ms
                )
                if expected_settlements == 0:
                    leg_funding = 0.0
                elif funding_rate is not None:
                    cash_dir = -1.0 if direction == 1.0 else 1.0
                    leg_funding = mark_price * leg_qty * funding_rate * cash_dir * max(expected_settlements, 0)
                    any_funding_estimated = True
                else:
                    all_funding_available = False
            funding_total += leg_funding

        legs_summary[leg_key] = {
            "entry_price": entry_price,
            "mark_price": mark_price,
            "gross_pnl_usdt": leg_gross,
            "entry_fee_usdt": leg_entry_fee,
            "exit_fee_usdt": leg_exit_fee,
            "funding_usdt": leg_funding,
        }

    if priced_legs < 2:
        return {
            "gross_pnl_usdt": None,
            "entry_fees_usdt": None,
            "exit_fees_usdt": None,
            "fees_usdt": None,
            "funding_usdt": None,
            "net_pnl_usdt": None,
            "data_status": "unavailable",
            "pnl_status": "incomplete",
            "legs": legs_summary,
        }

    total_fees = entry_fees_total + exit_fees_total
    net_pnl = gross_total - total_fees + funding_total

    # Floating exit PnL status: Exit fees are ALWAYS estimated before closing.
    # Therefore, floating exit PnL is NEVER verified; it is estimated (or incomplete if missing data).
    if all_funding_available:
        status = "complete"
        pnl_status = "estimated"
    else:
        status = "partial"
        pnl_status = "incomplete"

    return {
        "gross_pnl_usdt": gross_total,
        "entry_fees_usdt": entry_fees_total,
        "exit_fees_usdt": exit_fees_total,
        "fees_usdt": total_fees,
        "funding_usdt": funding_total,
        "net_pnl_usdt": net_pnl,
        "data_status": status,
        "pnl_status": pnl_status,
        "legs": legs_summary,
    }
