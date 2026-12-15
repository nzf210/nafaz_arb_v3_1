"""CCXT exchange-state provider for directional recovery and stop reconciliation."""

import math
from typing import Any, Dict, Mapping, Sequence, Tuple

from directional_reconcile import ExchangePosition


class CCXTDirectionalExchangeStateProvider:
    def __init__(
        self,
        exchanges: Mapping[Tuple[str, str], Any],
        protection_adapters: Mapping[Tuple[str, str], Any],
        symbol_market_types: Mapping[Tuple[str, str], str],
    ):
        self.exchanges = dict(exchanges)
        self.protection_adapters = dict(protection_adapters)
        self.symbol_market_types = dict(symbol_market_types)

    def _market_type(self, exchange: str, symbol: str):
        key = (str(exchange), str(symbol))
        configured = self.symbol_market_types.get(key)
        if configured is not None:
            return configured
        for (exchange_name, market_type), client in self.exchanges.items():
            if str(exchange_name) != str(exchange):
                continue
            try:
                market = client.market(symbol)
            except Exception:
                continue
            if not isinstance(market, dict):
                continue
            if market_type == "spot" and market.get("spot") is True:
                return market_type
            if (
                market_type == "linear_perpetual" and market.get("swap") is True
                and market.get("linear") is True
            ):
                return market_type
        raise RuntimeError(f"market type not registered for {exchange}:{symbol}")

    def fetch_positions(
        self, exchange: str, symbol: str, baseline_base_balance: float = None
    ) -> Sequence[ExchangePosition]:
        market_type = self._market_type(exchange, symbol)
        client = self.exchanges.get((str(exchange), market_type))
        if client is None:
            raise RuntimeError(f"exchange client unavailable for {exchange}:{market_type}")
        market = client.market(symbol)
        if market_type == "spot":
            if baseline_base_balance is None:
                raise RuntimeError("pre-entry spot balance baseline is missing")
            base = market.get("base")
            if not base:
                raise RuntimeError("spot base currency unavailable")
            balance = client.fetch_balance()
            total = balance.get("total") if isinstance(balance, dict) else None
            raw = total.get(base) if isinstance(total, dict) else None
            # Venues omit zero balances, so absent means the account holds none
            # of the base currency: a valid zero starting point.
            total_base = 0.0 if raw is None else float(raw)
            baseline = float(baseline_base_balance)
            if (
                not math.isfinite(total_base) or not math.isfinite(baseline)
                or total_base < 0 or baseline < 0 or total_base < baseline - 1e-8
            ):
                raise RuntimeError("spot balance is below or inconsistent with pre-entry baseline")
            bot_quantity = max(0.0, total_base - baseline)
            if bot_quantity <= 1e-8:
                return []
            return [ExchangePosition(symbol, "LONG", bot_quantity)]

        if market_type != "linear_perpetual":
            raise RuntimeError(f"unsupported directional market type: {market_type}")
        positions = client.fetch_positions([symbol])
        contract_size = float(market.get("contractSize") or 0)
        if contract_size <= 0:
            raise RuntimeError(f"invalid contract size for {symbol}")
        result = []
        for item in positions:
            if item.get("symbol") != symbol:
                continue
            contracts = item.get("contracts")
            if contracts is None:
                raise RuntimeError(f"position contracts missing for {symbol}")
            contracts = abs(float(contracts))
            if not math.isfinite(contracts):
                raise RuntimeError(f"invalid position contracts for {symbol}")
            if contracts <= 0:
                # OKX answers with a zero-contract placeholder row (pos='0',
                # side=None) for a flat symbol. Treating it as an error kept a
                # flat position stuck in EMERGENCY_EXIT for 22 minutes and
                # halted entries (live 2026-12-15).
                continue
            side = str(item.get("side") or "").upper()
            if side not in ("LONG", "SHORT"):
                raise RuntimeError(f"position side missing for {symbol}")
            quantity = contracts * contract_size
            result.append(ExchangePosition(symbol, side, quantity))
        return result

    def fetch_stop_order(self, exchange: str, order_id: str, symbol: str):
        market_type = self._market_type(exchange, symbol)
        adapter = self.protection_adapters.get((str(exchange), market_type))
        if adapter is None:
            raise RuntimeError(f"protection adapter unavailable for {exchange}:{market_type}")
        return adapter.fetch_stop_order(order_id, symbol)

    def quantize_stop_price(self, exchange: str, symbol: str, price: float) -> float:
        market_type = self._market_type(exchange, symbol)
        adapter = self.protection_adapters.get((str(exchange), market_type))
        quantizer = getattr(adapter, "quantize_trigger_price", None)
        return float(quantizer(symbol, price)) if callable(quantizer) else float(price)
