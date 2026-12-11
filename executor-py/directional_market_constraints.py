"""CCXT market precision/minimum/cost constraints; unsupported precision fails closed."""

import math
import threading
from typing import Any, Dict, Mapping

from directional_runner import DirectionalMarketConstraints


class CCXTMarketConstraintsProvider:
    def __init__(
        self,
        exchanges: Mapping[tuple[str, str], Any],
        max_slippage_pct: float,
        funding_buffer_pct: float,
    ):
        if not math.isfinite(max_slippage_pct) or max_slippage_pct <= 0:
            raise ValueError("max_slippage_pct must be finite and > 0")
        if not math.isfinite(funding_buffer_pct) or funding_buffer_pct < 0:
            raise ValueError("funding_buffer_pct must be finite and >= 0")
        self.exchanges = dict(exchanges)
        self.max_slippage_pct = max_slippage_pct
        self.funding_buffer_pct = funding_buffer_pct
        self._market_load_locks: Dict[int, threading.Lock] = {}

    def _ensure_markets_loaded(self, exchange: Any) -> None:
        """Recover a client whose startup market preload failed.

        ``ccxt.market()`` raises "markets not loaded" when the map is empty and
        does not retry, so reload once under a per-client lock before use.
        """
        if getattr(exchange, "markets", None):
            return
        loader = getattr(exchange, "load_markets", None)
        if not callable(loader):
            return
        lock = self._market_load_locks.setdefault(id(exchange), threading.Lock())
        with lock:
            if getattr(exchange, "markets", None):
                return
            loader()

    def cost_per_base_unit(
        self, exchange_name: str, symbol: str, market_type: str, entry_price: float
    ) -> float:
        market_constraints = self.constraints(
            exchange_name, symbol, market_type, entry_price
        )
        return market_constraints.cost_per_unit_usdt / market_constraints.contract_multiplier

    def constraints(
        self, exchange_name: str, symbol: str, market_type: str, entry_price: float
    ) -> DirectionalMarketConstraints:
        exchange = self.exchanges.get((str(exchange_name), str(market_type)))
        if exchange is None:
            raise RuntimeError(f"market client missing for {(exchange_name, market_type)}")
        if not math.isfinite(entry_price) or entry_price <= 0:
            raise ValueError("entry_price must be finite and > 0")
        self._ensure_markets_loaded(exchange)
        market = exchange.market(symbol)
        if not market or market.get("active") is False:
            raise RuntimeError(f"market is unavailable: {symbol}")
        if market_type == "spot":
            if not market.get("spot"):
                raise RuntimeError(f"requested spot market is not spot: {symbol}")
            contract_multiplier = 1.0
            funding_buffer_pct = 0.0
        elif market_type == "linear_perpetual":
            if not market.get("swap") or not market.get("linear"):
                raise RuntimeError(f"requested linear perpetual market is not linear swap: {symbol}")
            contract_multiplier = float(market.get("contractSize") or 0)
            funding_buffer_pct = self.funding_buffer_pct
            if contract_multiplier <= 0:
                raise RuntimeError(f"invalid contract size for {symbol}")
        else:
            raise ValueError(f"unsupported market type: {market_type}")

        precision = market.get("precision") or {}
        precision_amount = precision.get("amount")
        precision_price = precision.get("price")
        if precision_amount is None or precision_price is None:
            raise RuntimeError(f"amount/price precision unavailable for {symbol}")
        precision_mode = getattr(exchange, "precisionMode", None)
        tick_size_mode = getattr(exchange, "TICK_SIZE", 4)
        decimal_places_mode = getattr(exchange, "DECIMAL_PLACES", 2)
        if precision_mode == tick_size_mode:
            quantity_step = float(precision_amount)
            price_tick_size = float(precision_price)
        elif precision_mode == decimal_places_mode:
            quantity_step = 10 ** (-int(precision_amount))
            price_tick_size = 10 ** (-int(precision_price))
        else:
            raise RuntimeError(f"unsupported CCXT amount precision mode for {symbol}")
        if (
            not math.isfinite(quantity_step) or quantity_step <= 0
            or not math.isfinite(price_tick_size) or price_tick_size <= 0
        ):
            raise RuntimeError(f"invalid amount/price step for {symbol}")

        limits = market.get("limits") or {}
        amount_limits = limits.get("amount") or {}
        cost_limits = limits.get("cost") or {}
        minimum_quantity = float(amount_limits.get("min") or 0)
        minimum_notional = float(cost_limits.get("min") or 0)
        taker = market.get("taker")
        if taker is None:
            taker = ((getattr(exchange, "fees", {}) or {}).get("trading") or {}).get("taker")
        if taker is None or not math.isfinite(float(taker)) or float(taker) < 0:
            raise RuntimeError(f"taker fee unavailable for {exchange_name}:{symbol}")
        round_trip_cost_pct = 2 * float(taker) + 2 * self.max_slippage_pct / 100 + funding_buffer_pct / 100
        cost_per_unit = entry_price * contract_multiplier * round_trip_cost_pct
        return DirectionalMarketConstraints(
            cost_per_unit_usdt=cost_per_unit,
            contract_multiplier=contract_multiplier,
            quantity_step=quantity_step,
            minimum_quantity=minimum_quantity,
            minimum_notional_usdt=minimum_notional,
            base_quantity_step=quantity_step * contract_multiplier,
            base_minimum_quantity=minimum_quantity * contract_multiplier,
            price_tick_size=price_tick_size,
        )
