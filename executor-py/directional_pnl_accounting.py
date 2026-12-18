"""Shared realised-PnL accounting for every directional close path.

The exit manager and the entry-time emergency close must report PnL the same
way. Fees and funding are only treated as known when the venue confirms them;
an inferred closed quantity can be ESTIMATED but never VERIFIED.
"""

from datetime import datetime, timezone
import math
from typing import Any, Optional

from directional_fees import extract_fee_usdt, resolve_funding_usdt

PNL_STATUS_RANK = {"INCOMPLETE": 0, "ESTIMATED": 1, "VERIFIED": 2}

# Fields that describe a realized/close accounting result. Once a position is
# VERIFIED, a retry/estimate must not silently replace these with weaker data.
PNL_GUARD_FIELDS = frozenset({
    "realized_pnl_usdt", "unrealized_pnl_usdt", "last_exit_price",
    "entry_fee_usdt", "exit_fee_usdt", "funding_usdt",
    "entry_fee_in_realized", "pnl_status", "exit_reason", "closed_at_ms",
})

PNL_INCOMPLETE_REASONS = frozenset({
    "directional_pnl_exit_price_unverified",
    "directional_pnl_fee_unverified",
    "directional_funding_unreconciled",
})


def is_pnl_incomplete_reason(reason: Any) -> bool:
    text = str(reason or "")
    if text.startswith("auto:directional_exit:"):
        text = text[len("auto:directional_exit:"):]
    return text in PNL_INCOMPLETE_REASONS


def guard_pnl_downgrade(current_position: dict, updates: dict) -> dict:
    """Drop weaker PnL fields when the row is already VERIFIED.

    A retry close after a verified close previously rewrote pnl_status back to
    INCOMPLETE (live BNB 2026-12-16). Only an explicit VERIFIED update may
    replace verified accounting fields; other status/order updates still pass.
    """
    result = dict(updates or {})
    current_position = current_position or {}
    current = str(current_position.get("pnl_status") or "").upper()
    # Only terminal verified rows are immutable here: an open position with a
    # verified partial TP1 still needs its final close accounting persisted.
    if current != "VERIFIED" or str(current_position.get("status") or "").upper() not in (
        "CLOSED", "CANCELLED",
    ):
        return result
    incoming = result.get("pnl_status")
    if incoming is not None and str(incoming).upper() == "VERIFIED":
        return result
    if not any(field in result for field in PNL_GUARD_FIELDS):
        return result
    return {key: value for key, value in result.items() if key not in PNL_GUARD_FIELDS}


def order_reference_price(raw_order: Any) -> Optional[float]:
    """Best available execution price from a CCXT order payload.

    Venues normalize fills inconsistently: some only expose ``average``,
    MEXC keeps the realized price in ``info.dealAvgPrice`` and may leave
    ``average`` unset, and rejected/unsigned payloads only carry the last
    quoted ``price``. Never fabricate a price, but do not discard a
    reported one just because it lives in a venue-specific field.
    """
    if not isinstance(raw_order, dict):
        return None
    info = raw_order.get("info") if isinstance(raw_order.get("info"), dict) else {}
    for candidate in (
        raw_order.get("average"), raw_order.get("avgPrice"),
        raw_order.get("avgPx"), info.get("dealAvgPrice"),
        info.get("avgPrice"), info.get("avgPx"),
        raw_order.get("price"), info.get("price"),
    ):
        if candidate in (None, ""):
            continue
        try:
            value = float(candidate)
        except (TypeError, ValueError):
            continue
        if math.isfinite(value) and value > 0:
            return value
    return None


def pnl_status(
    fee_known: bool, funding_known: bool, price_known: bool, fill_verified: bool,
) -> str:
    """VERIFIED only when every PnL input is exchange-confirmed.

    An inferred closed quantity (venue omitted fill details while the
    exchange balance confirmed flat) is recorded as ESTIMATED so the loss
    still reaches the daily ledger, and never as VERIFIED.
    """
    if fee_known and funding_known and price_known:
        return "VERIFIED" if fill_verified else "ESTIMATED"
    return "INCOMPLETE"


def pnl_incomplete_reason(
    fee_known: bool, funding_known: bool, price_known: bool,
) -> str:
    if not price_known:
        return "directional_pnl_exit_price_unverified"
    if not fee_known:
        return "directional_pnl_fee_unverified"
    return "directional_funding_unreconciled"


def gross_pnl(position: dict, exit_price: Optional[float], quantity: float) -> float:
    entry = position.get("entry_price")
    if entry is None or exit_price is None:
        return 0.0
    entry, exit_price = float(entry), float(exit_price)
    if not math.isfinite(entry) or not math.isfinite(exit_price):
        return 0.0
    if position["side"] == "LONG":
        return (exit_price - entry) * quantity
    return (entry - exit_price) * quantity


def record_pnl_event(
    db_store: Any,
    position: dict,
    order_id: str,
    exit_price: Optional[float],
    quantity: float,
    raw_order: dict,
    funding_provider: Any,
    clock_ms,
    quantity_inferred: bool = False,
    include_entry_fee: bool = False,
) -> tuple[bool, str, Optional[str]]:
    """Persist one realized-PnL event.

    Returns ``(persisted, status, halt_reason)``. ``halt_reason`` is set when
    the event was written but PnL stayed INCOMPLETE, so the caller can halt
    fail-closed with the precise missing input.

    ``include_entry_fee`` is set on the closing event of a position (TP1
    partial events must leave it false) so the net PnL and daily ledger carry
    the entry fee exactly once.
    """
    if not order_id:
        return False, "INCOMPLETE", None
    if exit_price is None:
        exit_price = order_reference_price(raw_order)
    fee, fee_known = extract_fee_usdt(raw_order)
    if include_entry_fee and not position.get("entry_fee_in_realized"):
        fee += float(position.get("entry_fee_usdt") or 0.0)
    gross = gross_pnl(position, exit_price, quantity)
    recorder = getattr(db_store, "record_directional_pnl_event", None)
    if not callable(recorder):
        return False, "INCOMPLETE", None
    # Never treat absent fees/funding as zero-cost verified PnL. Funding is
    # only known when the provider returns a finite value; otherwise the
    # event is persisted as INCOMPLETE and entries stay halted.
    funding, funding_known = resolve_funding_usdt(
        funding_provider, position, clock_ms()
    )
    price_known = exit_price is not None
    status = pnl_status(
        fee_known, funding_known, price_known, not quantity_inferred
    )
    persisted = bool(recorder(
        position_id=position["position_id"],
        exchange_order_id=str(order_id),
        utc_date=datetime.now(timezone.utc).date(),
        gross_pnl_usdt=gross,
        fee_usdt=fee,
        funding_usdt=funding,
        pnl_status=status,
    ))
    halt_reason = (
        pnl_incomplete_reason(fee_known, funding_known, price_known)
        if persisted and status == "INCOMPLETE" else None
    )
    return persisted, status, halt_reason


def finalize_pnl(
    position: dict,
    exit_price: Optional[float],
    quantity: float,
    raw_order: dict,
    exit_reason: str,
    remaining_quantity: float,
    funding_provider: Any,
    clock_ms,
    fill_verified: bool = True,
) -> dict:
    if exit_price is None:
        exit_price = order_reference_price(raw_order)
    fee, fee_known = extract_fee_usdt(raw_order)
    closed_at_ms = clock_ms()
    funding, funding_known = resolve_funding_usdt(
        funding_provider, position, closed_at_ms
    )
    realized = float(position.get("realized_pnl_usdt") or 0.0)
    realized += gross_pnl(position, exit_price, quantity) - fee + funding
    exit_fees = float(position.get("exit_fee_usdt") or 0.0) + fee
    total_funding = float(position.get("funding_usdt") or 0.0) + funding
    fully_closed = remaining_quantity <= 1e-10
    entry_fee_accounted = bool(position.get("entry_fee_in_realized"))
    if fully_closed and not entry_fee_accounted:
        # Entry fee is part of the true net result. Charge it once on the
        # closing event; partial TP1 events keep it for the final close.
        realized -= float(position.get("entry_fee_usdt") or 0.0)
        entry_fee_accounted = True
    return {
        "realized_pnl_usdt": realized,
        "entry_fee_usdt": float(position.get("entry_fee_usdt") or 0.0),
        "entry_fee_in_realized": entry_fee_accounted,
        "exit_fee_usdt": exit_fees,
        "funding_usdt": total_funding,
        "last_exit_price": exit_price,
        "pnl_status": pnl_status(
            fee_known, funding_known, exit_price is not None, fill_verified
        ),
        "quantity": remaining_quantity,
        "unrealized_pnl_usdt": 0.0 if fully_closed else position.get("unrealized_pnl_usdt"),
        "exit_reason": exit_reason if fully_closed else position.get("exit_reason"),
        "closed_at_ms": closed_at_ms if fully_closed else position.get("closed_at_ms"),
    }
