"""Fee and funding extraction shared by directional entry and exit accounting.

Fees are only considered known when the exchange reports a USDT/USDC-denominated
cost for every fee entry. Unknown or non-stablecoin fees must never be treated
as zero, because that would overstate realized PnL.
"""

import math
from typing import Any, Dict, Tuple

STABLE_FEE_CURRENCIES = ("USDT", "USDC")


def extract_fee_usdt(raw_order: Any) -> Tuple[float, bool]:
    """Return (total_fee_usdt, complete) from a CCXT order payload.

    ``complete`` is False when any fee entry is missing, non-finite, negative,
    or denominated in a non-stablecoin currency.
    """
    if not isinstance(raw_order, dict):
        return 0.0, False
    fees = raw_order.get("fees")
    if not isinstance(fees, list):
        fee = raw_order.get("fee")
        fees = [fee] if isinstance(fee, dict) else []
    if not fees:
        return 0.0, False
    total = 0.0
    complete = True
    for fee in fees:
        if not isinstance(fee, dict) or fee.get("cost") is None:
            complete = False
            continue
        currency = str(fee.get("currency") or "").upper()
        if currency not in STABLE_FEE_CURRENCIES:
            complete = False
            continue
        try:
            cost = float(fee["cost"])
        except (TypeError, ValueError):
            complete = False
            continue
        if not math.isfinite(cost) or cost < 0:
            complete = False
            continue
        total += cost
    return total, complete


def resolve_funding_usdt(
    funding_provider: Any,
    position: Dict[str, Any],
    closed_at_ms: int,
) -> Tuple[float, bool]:
    """Return (funding_usdt, known) for a futures position.

    Spot positions have no funding. Futures funding is only known when a
    provider returns a finite value; otherwise the caller must keep PnL
    INCOMPLETE rather than assume zero funding.
    """
    if str(position.get("market_type") or "") != "linear_perpetual":
        return 0.0, True
    if not callable(funding_provider):
        return 0.0, False
    opened_at_ms = position.get("opened_at_ms")
    if opened_at_ms is None:
        return 0.0, False
    try:
        value = funding_provider(position, int(opened_at_ms), int(closed_at_ms))
    except Exception:
        return 0.0, False
    if value is None:
        return 0.0, False
    try:
        funding = float(value)
    except (TypeError, ValueError):
        return 0.0, False
    if not math.isfinite(funding):
        return 0.0, False
    return funding, True
