"""Risk-based directional sizing with the combined USD 50 allocation cap."""

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
import math

DIRECTIONAL_ALLOCATION_CAP_USDT = 50.0


class PositionSizingRejected(ValueError):
    """A valid trade was rejected because venue minimums exceed its risk/allocation budget."""


@dataclass(frozen=True)
class PositionSize:
    quantity: float
    notional_usdt: float
    risk_budget_usdt: float
    estimated_risk_usdt: float


def remaining_directional_allocation(
    allocated_notional_usdt: float,
    allocation_cap_usdt: float = DIRECTIONAL_ALLOCATION_CAP_USDT,
) -> float:
    if not math.isfinite(allocated_notional_usdt) or allocated_notional_usdt < 0:
        raise ValueError("allocated notional must be finite and >= 0")
    if not math.isfinite(allocation_cap_usdt) or allocation_cap_usdt <= 0:
        raise ValueError("allocation cap must be finite and > 0")
    return max(0.0, allocation_cap_usdt - allocated_notional_usdt)


def size_directional_position(
    entry_price: float,
    stop_price: float,
    risk_budget_usdt: float,
    cost_per_unit_usdt: float,
    contract_multiplier: float,
    quantity_step: float,
    minimum_quantity: float,
    minimum_notional_usdt: float,
    remaining_allocation_usdt: float,
) -> PositionSize:
    values = (
        entry_price, stop_price, risk_budget_usdt, cost_per_unit_usdt,
        contract_multiplier, quantity_step, minimum_quantity,
        minimum_notional_usdt, remaining_allocation_usdt,
    )
    if not all(math.isfinite(v) for v in values):
        raise ValueError("position sizing inputs must be finite")
    if entry_price <= 0 or stop_price <= 0 or entry_price == stop_price:
        raise ValueError("entry and stop must be positive and different")
    if risk_budget_usdt <= 0 or cost_per_unit_usdt < 0 or contract_multiplier <= 0:
        raise ValueError("risk, costs, or contract multiplier invalid")
    if quantity_step <= 0 or minimum_quantity < 0 or minimum_notional_usdt < 0:
        raise ValueError("quantity precision or minimum order constraints invalid")
    if remaining_allocation_usdt <= 0:
        raise ValueError("no directional allocation remains")

    risk_per_unit = abs(entry_price - stop_price) * contract_multiplier + cost_per_unit_usdt
    if risk_per_unit <= 0:
        raise ValueError("risk per unit must be positive")
    qty_by_risk = Decimal(str(risk_budget_usdt)) / Decimal(str(risk_per_unit))
    qty_by_allocation = (
        Decimal(str(remaining_allocation_usdt))
        / (Decimal(str(entry_price)) * Decimal(str(contract_multiplier)))
    )
    raw_qty = min(qty_by_risk, qty_by_allocation)
    step = Decimal(str(quantity_step))
    quantity = (raw_qty / step).to_integral_value(rounding=ROUND_DOWN) * step
    qty = float(quantity)
    notional = qty * entry_price * contract_multiplier
    estimated_risk = qty * risk_per_unit

    if qty < minimum_quantity or qty <= 0:
        raise PositionSizingRejected("risk/allocation budget is below minimum quantity")
    if notional < minimum_notional_usdt:
        raise PositionSizingRejected("risk/allocation budget is below minimum notional")
    if estimated_risk > risk_budget_usdt + 1e-9:
        raise ValueError("calculated position exceeds risk budget")
    if notional > remaining_allocation_usdt + 1e-9:
        raise ValueError("calculated position exceeds remaining allocation")
    return PositionSize(qty, notional, risk_budget_usdt, estimated_risk)
