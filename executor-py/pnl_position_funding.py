"""Aggregate verified funding settlements across position legs."""

import logging
import time
from typing import Any, Dict, Optional

from pnl_utils import _positive, is_spot_leg, resolve_direction, leg_entry_price
from pnl_funding_schedule import parse_interval_hours, count_expected_settlements
from pnl_funding_history import get_real_leg_funding

logger = logging.getLogger(__name__)

class PositionFundingResult(tuple):
    """Backwards-compatible tuple (funding_total, all_available) with funding_source attribute."""
    def __new__(cls, funding_total: Optional[float], all_available: bool, funding_source: str = "settlement"):
        return super().__new__(cls, (funding_total, all_available))

    def __init__(self, funding_total: Optional[float], all_available: bool, funding_source: str = "settlement"):
        self.funding_total = funding_total
        self.all_available = all_available
        self.funding_source = funding_source


def calculate_position_funding(
    position: Dict[str, Any],
    exchanges: Optional[Dict[str, Any]] = None,
    curr_ms: Optional[int] = None,
    closed_at_ms: Optional[int] = None,
) -> PositionFundingResult:
    """
    Calculate verified funding cash flow for an open or closed delta-neutral position.
    
    Guarantees that historical settlements from before the trade's opened_at_ms
    are strictly excluded.
    """
    opened_ms = int(position.get("opened_at_ms") or 0)
    now_ms = curr_ms or int(time.time() * 1000)
    end_ms = closed_at_ms or now_ms
    qty = _positive(position.get("qty")) or 0.0

    # P0 Bug Fix: If opened_at_ms is missing or <= 0, funding cannot be verified.
    has_perp = False
    for leg_key in ("leg_a", "leg_b"):
        leg = position.get(leg_key) or {}
        sym = str(leg.get("symbol") or leg.get("canon_symbol") or leg.get("raw_symbol") or "")
        if ":USDT" in sym or not is_spot_leg(leg):
            has_perp = True
            break

    if has_perp and opened_ms <= 0:
        return PositionFundingResult(None, False, "missing")

    funding_total = 0.0
    all_available = True
    any_estimated = False

    for leg_key in ("leg_a", "leg_b"):
        leg = position.get(leg_key) or {}
        symbol = str(leg.get("symbol") or leg.get("canon_symbol") or leg.get("raw_symbol") or "")
        if ":USDT" not in symbol and is_spot_leg(leg):
            continue
        ex_name = str(leg.get("exchange", "")).lower()
        direction = resolve_direction(leg)
        leg_qty = _positive(leg.get("qty")) or _positive(leg.get("entry_qty")) or qty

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
                client, ex_name, symbol, opened_ms, now_ms, closed_at_ms=end_ms, interval_hours=interval_hours, offset_ms=offset_ms
            )

        if real_funding is not None:
            funding_total += real_funding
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
                opened_ms, end_ms, interval_hours=interval_hours, offset_ms=offset_ms
            )
            if expected_settlements == 0:
                leg_funding = 0.0
            elif funding_rate is not None and direction is not None:
                ref_price = leg_entry_price(leg)
                if ref_price is None or leg_qty <= 0:
                    all_available = False
                    continue
                cash_dir = -1.0 if direction == 1.0 else 1.0
                leg_funding = ref_price * leg_qty * funding_rate * cash_dir * max(expected_settlements, 0)
                any_estimated = True
            else:
                leg_funding = 0.0
                all_available = False
            funding_total += leg_funding

    if not all_available:
        source = "missing"
    elif any_estimated:
        source = "estimated"
    else:
        source = "settlement"

    return PositionFundingResult(funding_total if all_available else None, all_available, source)
