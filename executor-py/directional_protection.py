"""Exchange-side protective stop placement and normalized verification contract."""

from dataclasses import dataclass
import math
from typing import Optional, Protocol


@dataclass(frozen=True)
class NormalizedProtectiveOrder:
    order_id: str
    symbol: str
    order_type: str
    side: str
    quantity: float
    trigger_price: float
    reduce_only: bool
    status: str
    filled_quantity: float = 0.0
    average_price: Optional[float] = None


@dataclass(frozen=True)
class ProtectionResult:
    protected: bool
    order: Optional[NormalizedProtectiveOrder]
    reason: str
    error: Optional[str] = None
    emergency_exit_required: bool = False


class ProtectionAdapter(Protocol):
    def place_stop_market(
        self, symbol: str, side: str, quantity: float, trigger_price: float,
        reduce_only: bool, client_order_id: str,
    ) -> NormalizedProtectiveOrder: ...

    def fetch_stop_order(self, order_id: str, symbol: str) -> NormalizedProtectiveOrder: ...


def protection_supported(adapter: Optional[ProtectionAdapter], symbol: str) -> bool:
    """True unless the adapter explicitly declares protective stops unsupported.

    Adapters that do not expose the capability probe keep the historic
    fail-closed behaviour of placing the stop and verifying it. Venues that do
    expose it (the CCXT adapter) are checked before any order is routed, so a
    market that cannot hold a trigger stop never receives an unprotected entry.
    """
    checker = getattr(adapter, "supports_protective_stop", None)
    if not callable(checker):
        return True
    try:
        return bool(checker(symbol))
    except Exception:
        return False


def verify_protective_order(
    order: NormalizedProtectiveOrder,
    position_side: str,
    expected_quantity: float,
    expected_trigger_price: float,
    price_tolerance: float,
    quantity_tolerance: float = 1e-12,
) -> tuple[bool, str]:
    if not order.order_id:
        return False, "missing_exchange_order_id"
    if not all(math.isfinite(v) for v in (
        order.quantity, order.trigger_price, expected_quantity,
        expected_trigger_price, price_tolerance, quantity_tolerance,
    )):
        return False, "non_finite_protection_value"
    if expected_quantity <= 0 or expected_trigger_price <= 0 or price_tolerance < 0:
        return False, "invalid_protection_expectation"
    expected_side = "sell" if position_side.upper() == "LONG" else "buy"
    if position_side.upper() not in ("LONG", "SHORT"):
        return False, "invalid_position_side"
    if order.side.lower() != expected_side:
        return False, "wrong_protective_order_side"
    if order.order_type.lower() not in ("stop_market", "stop-market"):
        return False, "protective_order_is_not_stop_market"
    if order.status.lower() not in ("open", "new", "active", "pending"):
        return False, "protective_order_not_active"
    if not order.reduce_only:
        return False, "protective_order_not_reduce_only"
    if order.quantity + quantity_tolerance < expected_quantity:
        return False, "protective_order_quantity_insufficient"
    if abs(order.trigger_price - expected_trigger_price) > price_tolerance:
        return False, "protective_trigger_price_mismatch"
    return True, "verified"


def place_and_verify_protective_stop(
    adapter: ProtectionAdapter,
    symbol: str,
    position_side: str,
    quantity: float,
    trigger_price: float,
    client_order_id: str,
    price_tolerance: float = 0.0,
) -> ProtectionResult:
    close_side = "sell" if position_side.upper() == "LONG" else "buy"
    try:
        quantizer = getattr(adapter, "quantize_trigger_price", None)
        effective_trigger_price = (
            float(quantizer(symbol, trigger_price))
            if callable(quantizer) else trigger_price
        )
        placed = adapter.place_stop_market(
            symbol, close_side, quantity, effective_trigger_price, True, client_order_id
        )
        if not isinstance(placed, NormalizedProtectiveOrder) or not placed.order_id:
            return ProtectionResult(False, None, "placement_response_unverifiable", emergency_exit_required=True)
        current = adapter.fetch_stop_order(placed.order_id, symbol)
        if not isinstance(current, NormalizedProtectiveOrder):
            return ProtectionResult(False, placed, "fetch_response_unverifiable", emergency_exit_required=True)
        if current.symbol != symbol:
            return ProtectionResult(False, current, "protective_order_symbol_mismatch", emergency_exit_required=True)
        verified, reason = verify_protective_order(
            current, position_side, quantity, effective_trigger_price,
            price_tolerance
        )
        return ProtectionResult(
            verified, current, reason,
            emergency_exit_required=not verified,
        )
    except Exception as exc:
        return ProtectionResult(
            False, None, "protection_placement_or_verification_error",
            error=str(exc), emergency_exit_required=True,
        )
