"""In-memory Directional paper broker with no exchange/network client dependency.

This module deliberately does not import CCXT or expose create_order on an
exchange object. It is a deterministic simulation component, not a live adapter.
"""
from dataclasses import dataclass
import math
from typing import Callable, Dict, Optional

from directional_protection import NormalizedProtectiveOrder


@dataclass(frozen=True)
class PaperOrder:
    order_id: str
    symbol: str
    side: str
    order_type: str
    requested_quantity: float
    filled_quantity: float
    average_price: Optional[float]
    status: str
    client_order_id: str
    raw_response: Dict[str, object]


class PaperDirectionalBroker:
    def __init__(
        self,
        initial_prices: Dict[str, float],
        *,
        initial_spot_balances: Optional[Dict[str, float]] = None,
        slippage_pct: float = 0.0,
        fill_model: Optional[Callable[[str, str, float, float], float]] = None,
    ):
        if not initial_prices:
            raise ValueError("paper broker requires at least one initial mark price")
        if not math.isfinite(slippage_pct) or slippage_pct < 0:
            raise ValueError("paper slippage percentage must be finite and >= 0")
        self._prices = {}
        for symbol, price in initial_prices.items():
            if not math.isfinite(price) or price <= 0:
                raise ValueError(f"invalid initial paper mark price for {symbol}")
            self._prices[str(symbol)] = float(price)
        self._spot_baselines: Dict[str, float] = {}
        self._spot_balances = {
            str(symbol): float(quantity)
            for symbol, quantity in (initial_spot_balances or {}).items()
        }
        if any(not math.isfinite(qty) or qty < 0 for qty in self._spot_balances.values()):
            raise ValueError("initial paper Spot balances must be finite and >= 0")
        self._short_quantities: Dict[str, float] = {}
        self._orders: Dict[str, PaperOrder] = {}
        self._client_orders: Dict[str, str] = {}
        self._stops: Dict[str, NormalizedProtectiveOrder] = {}
        self._next_order = 1
        self.slippage_pct = slippage_pct
        self.fill_model = fill_model

    def mark_price(self, symbol: str) -> float:
        try:
            return self._prices[symbol]
        except KeyError as exc:
            raise ValueError(f"paper mark price unavailable for {symbol}") from exc

    def set_mark_price(self, symbol: str, price: float) -> None:
        if not math.isfinite(price) or price <= 0:
            raise ValueError("paper mark price must be finite and > 0")
        self._prices[symbol] = float(price)

    def _fill_price(self, side: str, price: float) -> float:
        slip = self.slippage_pct / 100.0
        return price * (1 + slip if side.lower() == "buy" else 1 - slip)

    def _new_id(self, prefix: str = "paper") -> str:
        value = f"{prefix}-{self._next_order}"
        self._next_order += 1
        return value

    def _record_order(self, order: PaperOrder) -> PaperOrder:
        self._orders[order.order_id] = order
        self._client_orders[order.client_order_id] = order.order_id
        return order

    def _spot_owned(self, symbol: str, baseline: Optional[float]) -> float:
        if baseline is None or not math.isfinite(float(baseline)) or float(baseline) < 0:
            raise RuntimeError("paper Spot baseline is required")
        current = self._spot_balances.get(symbol, 0.0)
        if current < float(baseline) - 1e-9:
            raise RuntimeError("paper Spot balance is below its pre-entry baseline")
        return max(0.0, current - float(baseline))

    def _apply_close(self, symbol: str, position_side: str, quantity: float, price: float):
        side = position_side.upper()
        if side == "LONG":
            owned = self._spot_balances.get(symbol, 0.0)
            if quantity > owned + 1e-9:
                raise RuntimeError("paper Spot inventory is insufficient")
            self._spot_balances[symbol] = max(0.0, owned - quantity)
            close_side = "sell"
        elif side == "SHORT":
            current = self._short_quantities.get(symbol, 0.0)
            if quantity > current + 1e-9:
                raise RuntimeError("paper Futures short quantity is insufficient")
            self._short_quantities[symbol] = max(0.0, current - quantity)
            close_side = "buy"
        else:
            raise ValueError("paper position side must be LONG or SHORT")
        return close_side, self._fill_price(close_side, price)

    def process_bar(self, symbol: str, open_: float, high: float, low: float, close: float):
        values = (open_, high, low, close)
        if not all(math.isfinite(value) and value > 0 for value in values):
            raise ValueError("paper OHLC values must be finite and > 0")
        if high < max(open_, close, low) or low > min(open_, close, high):
            raise ValueError("invalid paper OHLC bar")
        triggered = []
        for order_id, stop in list(self._stops.items()):
            if stop.symbol != symbol or stop.status.lower() != "open":
                continue
            hit = low <= stop.trigger_price if stop.side.lower() == "sell" else high >= stop.trigger_price
            if not hit:
                continue
            raw_exit = min(open_, stop.trigger_price) if stop.side.lower() == "sell" else max(open_, stop.trigger_price)
            position_side = "LONG" if stop.side.lower() == "sell" else "SHORT"
            close_side, fill_price = self._apply_close(
                symbol, position_side, stop.quantity, raw_exit
            )
            self._record_order(PaperOrder(
                order_id=stop.order_id,
                symbol=symbol,
                side=close_side,
                order_type="stop_market",
                requested_quantity=stop.quantity,
                filled_quantity=stop.quantity,
                average_price=fill_price,
                status="closed",
                client_order_id=f"stop:{stop.order_id}",
                raw_response={
                    "id": stop.order_id, "symbol": symbol,
                    "side": close_side, "type": "stop_market",
                    "amount": stop.quantity, "filled": stop.quantity,
                    "average": fill_price, "status": "closed",
                    "trigger_price": stop.trigger_price, "paper": True,
                },
            ))
            updated = NormalizedProtectiveOrder(
                order_id=stop.order_id, symbol=stop.symbol, order_type=stop.order_type,
                side=stop.side, quantity=stop.quantity, trigger_price=stop.trigger_price,
                reduce_only=True, status="closed", filled_quantity=stop.quantity,
                average_price=self._fill_price(stop.side, raw_exit),
            )
            self._stops[order_id] = updated
            triggered.append(updated)
        self.set_mark_price(symbol, close)
        return tuple(triggered)

    def short_quantity(self, symbol: str) -> float:
        return self._short_quantities.get(symbol, 0.0)

    def spot_balance(self, symbol: str) -> float:
        return self._spot_balances.get(symbol, 0.0)

    def get_order(self, order_id: str) -> PaperOrder:
        try:
            return self._orders[order_id]
        except KeyError as exc:
            raise KeyError(f"paper order not found: {order_id}") from exc

    def get_stop(self, order_id: str) -> NormalizedProtectiveOrder:
        try:
            return self._stops[order_id]
        except KeyError as exc:
            raise KeyError(f"paper stop not found: {order_id}") from exc


class PaperDirectionalOrderAdapter:
    def __init__(self, broker: PaperDirectionalBroker, market_type: str):
        if market_type not in ("spot", "linear_perpetual"):
            raise ValueError("paper market_type must be spot or linear_perpetual")
        self.broker = broker
        self.market_type = market_type

    def _order_amount_to_base(self, symbol: str, amount: float) -> float:
        return float(amount)

    def fetch_spot_base_balance(self, symbol: str) -> float:
        if self.market_type != "spot":
            raise ValueError("Spot balance is only available for cash Spot")
        balance = self.broker.spot_balance(symbol)
        return self.broker._spot_baselines.setdefault(symbol, balance)

    def place_entry(self, symbol, side, quantity, plan, client_order_id):
        if not plan.accepted or plan.side != side.upper():
            raise ValueError("paper execution plan is not accepted or side mismatches")
        if not math.isfinite(quantity) or quantity <= 0:
            raise ValueError("paper entry quantity must be finite and > 0")
        expected_side = "buy" if self.market_type == "spot" else "sell"
        if side.lower() != expected_side:
            raise ValueError("paper adapter side does not match configured market type")
        if client_order_id in self.broker._client_orders:
            return self.broker.get_order(self.broker._client_orders[client_order_id])

        mark = self.broker.mark_price(symbol)
        if plan.order_type == "LIMIT":
            if plan.limit_price is None or plan.limit_price <= 0:
                raise ValueError("paper limit plan requires a positive price")
            marketable = mark <= plan.limit_price if side.lower() == "buy" else mark >= plan.limit_price
            if not marketable:
                status, fraction = "open", 0.0
            else:
                status, fraction = "closed", 1.0
        elif plan.order_type == "MARKET":
            status, fraction = "closed", 1.0
        else:
            raise ValueError("unsupported paper order type")
        if self.broker.fill_model is not None and not (plan.order_type == "LIMIT" and status == "open"):
            fraction = float(self.broker.fill_model(symbol, side.lower(), quantity, mark))
            if not math.isfinite(fraction) or not 0 <= fraction <= 1:
                raise ValueError("paper fill model must return a fraction in [0, 1]")
            status = "closed" if fraction >= 1 else "canceled"
        filled = quantity * fraction
        average = self.broker._fill_price(side, mark) if filled > 0 else None
        if filled > 0:
            if self.market_type == "spot":
                self.broker._spot_balances[symbol] = self.broker.spot_balance(symbol) + filled
            else:
                self.broker._short_quantities[symbol] = self.broker.short_quantity(symbol) + filled
        order_id = self.broker._new_id()
        raw = {
            "id": order_id, "symbol": symbol, "side": side.lower(),
            "type": plan.order_type.lower(), "amount": quantity,
            "filled": filled, "average": average, "status": status,
            "clientOrderId": client_order_id, "paper": True,
        }
        return self.broker._record_order(PaperOrder(
            order_id, symbol, side.lower(), plan.order_type.lower(), quantity,
            filled, average, status, client_order_id, raw,
        ))

    def cancel_entry(self, order_id: str, symbol: str):
        order = self.broker.get_order(order_id)
        if order.symbol != symbol:
            raise ValueError("paper cancel symbol mismatch")
        if order.status == "open":
            updated = PaperOrder(
                order.order_id, order.symbol, order.side, order.order_type,
                order.requested_quantity, order.filled_quantity, order.average_price,
                "canceled", order.client_order_id,
                {**order.raw_response, "status": "canceled"},
            )
            self.broker._orders[order_id] = updated
            return updated
        return order

    def fetch_order(self, order_id: str, symbol: str, requested_quantity: float = None):
        order = self.broker.get_order(order_id)
        if order.symbol != symbol:
            raise ValueError("paper order symbol mismatch")
        return order

    def reduce_position(self, symbol, position_side, quantity, baseline_base_balance=None):
        if not math.isfinite(quantity) or quantity <= 0:
            raise ValueError("paper reduce quantity must be finite and > 0")
        side = position_side.upper()
        if self.market_type == "spot":
            if side != "LONG":
                raise ValueError("cash Spot can only reduce a LONG position")
            if self.broker._spot_owned(symbol, baseline_base_balance) + 1e-9 < quantity:
                raise RuntimeError("paper bot-owned Spot inventory is insufficient")
        elif side != "SHORT":
            raise ValueError("linear perpetual paper adapter only supports SHORT")
        close_side, price = self.broker._apply_close(
            symbol, side, quantity, self.broker.mark_price(symbol)
        )
        order_id = self.broker._new_id()
        raw = {
            "id": order_id, "symbol": symbol, "side": close_side,
            "type": "market", "amount": quantity, "filled": quantity,
            "average": price, "status": "closed", "paper": True,
            "reduceOnly": self.market_type == "linear_perpetual",
        }
        return self.broker._record_order(PaperOrder(
            order_id, symbol, close_side, "market", quantity, quantity,
            price, "closed", "", raw,
        ))

    def close_position(self, symbol, position_side, quantity, baseline_base_balance=None):
        if self.market_type == "spot":
            if position_side.upper() != "LONG":
                raise ValueError("cash Spot can only close a LONG position")
            owned = self.broker._spot_owned(symbol, baseline_base_balance)
        else:
            if position_side.upper() != "SHORT":
                raise ValueError("linear perpetual paper adapter only closes SHORT positions")
            owned = self.broker.short_quantity(symbol)
        if quantity is not None and (
            not math.isfinite(quantity) or quantity <= 0
        ):
            raise ValueError("paper close quantity must be finite and > 0")
        if owned <= 1e-9:
            return None, True
        close_qty = min(owned, quantity) if quantity is not None else owned
        close_side, price = self.broker._apply_close(
            symbol, position_side, close_qty, self.broker.mark_price(symbol)
        )
        order_id = self.broker._new_id()
        order = {
            "id": order_id, "symbol": symbol, "side": close_side,
            "type": "market", "amount": close_qty, "filled": close_qty,
            "average": price, "status": "closed", "paper": True,
            "reduceOnly": self.market_type == "linear_perpetual",
        }
        remaining = (
            self.broker._spot_owned(symbol, baseline_base_balance)
            if self.market_type == "spot" else self.broker.short_quantity(symbol)
        )
        return order, remaining <= 1e-9


class PaperDirectionalProtectionAdapter:
    def __init__(self, broker: PaperDirectionalBroker, market_type: str):
        if market_type not in ("spot", "linear_perpetual"):
            raise ValueError("paper protection market_type is invalid")
        self.broker = broker
        self.market_type = market_type

    def place_stop_market(
        self, symbol, side, quantity, trigger_price, reduce_only, client_order_id,
    ):
        if not reduce_only:
            raise ValueError("paper protective stop must be reduce-only")
        if not all(math.isfinite(value) and value > 0 for value in (quantity, trigger_price)):
            raise ValueError("paper protective quantity and trigger must be > 0")
        expected_side = "sell" if self.market_type == "spot" else "buy"
        if side.lower() != expected_side:
            raise ValueError("paper protective stop side does not match position side")
        exposure = (
            self.broker._spot_owned(
                symbol, self.broker._spot_baselines.get(symbol)
            )
            if self.market_type == "spot" else self.broker.short_quantity(symbol)
        )
        close_side = expected_side
        already_protected = sum(
            item.quantity for item in self.broker._stops.values()
            if item.symbol == symbol and item.side.lower() == close_side
            and item.status.lower() == "open"
        )
        if already_protected + quantity > exposure + 1e-9:
            raise ValueError("paper protective stops exceed remaining simulated exposure")
        order_id = self.broker._new_id("paper-stop")
        order = NormalizedProtectiveOrder(
            order_id, symbol, "stop_market", side.lower(), quantity,
            trigger_price, True, "open",
        )
        self.broker._stops[order_id] = order
        return order

    def fetch_stop_order(self, order_id: str, symbol: str):
        order = self.broker.get_stop(order_id)
        if order.symbol != symbol:
            raise ValueError("paper stop symbol mismatch")
        return order

    def cancel_stop_order(self, order_id: str, symbol: str) -> bool:
        order = self.broker.get_stop(order_id)
        if order.symbol != symbol:
            return False
        if order.status.lower() == "closed":
            return True
        self.broker._stops[order_id] = NormalizedProtectiveOrder(
            order_id=order.order_id, symbol=order.symbol,
            order_type=order.order_type, side=order.side,
            quantity=order.quantity, trigger_price=order.trigger_price,
            reduce_only=order.reduce_only, status="canceled",
            filled_quantity=order.filled_quantity, average_price=order.average_price,
        )
        return True
