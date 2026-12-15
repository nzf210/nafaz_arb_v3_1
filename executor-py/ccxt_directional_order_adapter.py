"""CCXT single-leg entry/exit adapter with normalized base-quantity accounting."""

from dataclasses import dataclass
import math
from typing import Any, Dict, Optional

from directional_execution import ExecutionPlan


@dataclass(frozen=True)
class NormalizedEntryOrder:
    order_id: str
    symbol: str
    side: str
    order_type: str
    requested_quantity: float
    filled_quantity: float
    average_price: Optional[float]
    status: str
    client_order_id: str
    raw_response: Dict[str, Any]


class CCXTDirectionalOrderAdapter:
    def __init__(
        self,
        exchange: Any,
        market_type: str,
        extra_params: Optional[Dict[str, Any]] = None,
        spot_margin: bool = False,
    ):
        if market_type not in ("spot", "linear_perpetual"):
            raise ValueError("market_type must be spot or linear_perpetual")
        if market_type == "spot" and spot_margin:
            raise ValueError("spot-margin directional execution is disabled; cash spot only")
        self.exchange = exchange
        self.market_type = market_type
        self.extra_params = dict(extra_params or {})

    def _base_to_order_amount(self, symbol: str, quantity: float) -> float:
        amount = quantity
        if self.market_type == "linear_perpetual":
            market = self.exchange.market(symbol)
            contract_size = float(market.get("contractSize") or 0)
            if contract_size <= 0:
                raise ValueError("invalid contract size for linear perpetual market")
            amount = quantity / contract_size
        return float(self.exchange.amount_to_precision(symbol, amount))

    def _order_amount_to_base(self, symbol: str, amount: float) -> float:
        if self.market_type == "linear_perpetual":
            market = self.exchange.market(symbol)
            contract_size = float(market.get("contractSize") or 0)
            if contract_size <= 0:
                raise ValueError("invalid contract size for linear perpetual market")
            return amount * contract_size
        return amount

    def _normalize_side(self, order: Dict[str, Any], info: Dict[str, Any],
                        side_hint: Optional[str] = None) -> str:
        """Resolve buy/sell without trusting venue-specific numeric side codes.

        MEXC returns numeric ``info.side`` values (1/2/3/4) on the raw
        create-order response while the CCXT-normalized ``side`` field can be
        absent. Persisting that numeric code violates the directional_orders
        buy/sell constraint after a real order already filled, so prefer an
        explicit hint and only then fall back to MEXC's code mapping.
        """
        for candidate in (order.get("side"), info.get("side")):
            if isinstance(candidate, str) and candidate.strip().lower() in ("buy", "sell"):
                return candidate.strip().lower()
        if side_hint is not None and str(side_hint).strip().lower() in ("buy", "sell"):
            # The caller knows which way it asked the venue to trade; that
            # beats decoding a venue-specific numeric side code.
            return str(side_hint).strip().lower()
        numeric = None
        for candidate in (order.get("side"), info.get("side")):
            if isinstance(candidate, bool):
                continue
            if isinstance(candidate, (int, float)):
                numeric = int(candidate)
                break
            if isinstance(candidate, str) and candidate.strip().isdigit():
                numeric = int(candidate.strip())
                break
        exchange_id = str(getattr(self.exchange, "id", "")).lower()
        if exchange_id == "mexc" and numeric is not None:
            # MEXC contract side: 1 open long, 2 close short, 3 open short,
            # 4 close long. Only the buy/sell direction matters here.
            if numeric in (1, 2):
                return "buy"
            if numeric in (3, 4):
                return "sell"
        raise ValueError("exchange returned an unrecognized order side")

    def _normalize(self, order: Dict[str, Any], symbol: str, requested_quantity: float,
                   side_hint: Optional[str] = None) -> NormalizedEntryOrder:
        if not isinstance(order, dict):
            raise ValueError("exchange returned a non-object order")
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        raw_amount = order.get("amount")
        raw_filled = order.get("filled")
        if raw_amount is None:
            raw_amount = info.get("vol") or info.get("sz")
        if raw_filled is None:
            raw_filled = info.get("dealVol") or info.get("accFillSz") or 0
        amount = self._order_amount_to_base(symbol, float(raw_amount)) if raw_amount is not None else requested_quantity
        filled = self._order_amount_to_base(symbol, float(raw_filled))
        average = order.get("average") or order.get("avgPrice") or info.get("avgPrice")
        average_price = float(average) if average not in (None, "") else None
        if not math.isfinite(amount) or not math.isfinite(filled) or amount < 0 or filled < 0:
            raise ValueError("exchange returned invalid order quantity")
        if average_price is not None and (not math.isfinite(average_price) or average_price <= 0):
            average_price = None
        return NormalizedEntryOrder(
            order_id=str(order.get("id") or info.get("orderId") or ""),
            symbol=str(order.get("symbol") or symbol),
            side=self._normalize_side(order, info, side_hint),
            order_type=str(order.get("type") or "unknown").lower(),
            requested_quantity=amount,
            filled_quantity=filled,
            average_price=average_price,
            status=str(order.get("status") or info.get("state") or "").lower(),
            client_order_id=str(order.get("clientOrderId") or info.get("clientOrderId") or info.get("externalOid") or ""),
            raw_response=order,
        )

    def _settled_market_order(self, order: Any, symbol: str) -> Any:
        """Prefer the settled order payload so fees/average are captured.

        Venues such as MEXC return the raw create-order acknowledgement without
        fee data. Re-fetching once after a market fill gives the accounting
        layer the fee it needs to mark realized PnL as verified. A failed
        re-fetch never invalidates an already accepted entry order.
        """
        order_id = order.get("id") if isinstance(order, dict) else None
        fetcher = getattr(self.exchange, "fetch_order", None)
        if not order_id or not callable(fetcher):
            return order
        try:
            settled = fetcher(order_id, symbol)
        except Exception:
            return order
        if not isinstance(settled, dict):
            return order
        if str(settled.get("status") or "").lower() != "closed":
            return order
        # Never replace a confirmed fill with a stale/empty payload.
        if self._order_filled_units(settled) <= 0:
            return order
        if self._order_filled_units(settled) < self._order_filled_units(order):
            return order
        return settled

    @staticmethod
    def _order_filled_units(order: Any) -> float:
        if not isinstance(order, dict):
            return 0.0
        raw = order.get("filled")
        if raw is None:
            info = order.get("info") if isinstance(order.get("info"), dict) else {}
            raw = info.get("dealVol") or info.get("accFillSz")
        try:
            value = float(raw or 0.0)
        except (TypeError, ValueError):
            return 0.0
        return value if value > 0 else 0.0

    def place_entry(
        self, symbol: str, side: str, quantity: float,
        plan: ExecutionPlan, client_order_id: str,
    ) -> NormalizedEntryOrder:
        if not plan.accepted or plan.side != side.upper():
            raise ValueError("execution plan is not accepted or side mismatches")
        if not math.isfinite(quantity) or quantity <= 0:
            raise ValueError("entry quantity must be finite and > 0")
        amount = self._base_to_order_amount(symbol, quantity)
        if amount <= 0:
            raise ValueError("entry quantity rounds below exchange precision")
        params = dict(self.extra_params)
        params.pop("reduceOnly", None)
        params["clientOrderId"] = client_order_id
        if self.market_type == "spot":
            if str(params.get("tdMode", "cash")).lower() != "cash" or "marginMode" in params:
                raise ValueError("cash spot entry cannot use margin mode")
            if str(getattr(self.exchange, "id", "")).lower() == "okx":
                params["tdMode"] = "cash"
            else:
                params.pop("tdMode", None)
        if plan.order_type == "LIMIT":
            if plan.limit_price is None or plan.limit_price <= 0:
                raise ValueError("limit execution plan requires a positive limit price")
            params["postOnly"] = True
            limit_price = plan.limit_price
            if callable(getattr(self.exchange, "price_to_precision", None)):
                limit_price = float(self.exchange.price_to_precision(symbol, limit_price))
            order = self.exchange.create_order(
                symbol, "limit", side.lower(), amount, limit_price, params
            )
        elif plan.order_type == "MARKET":
            order = self.exchange.create_order(
                symbol, "market", side.lower(), amount, None, params
            )
            order = self._settled_market_order(order, symbol)
        else:
            raise ValueError("unsupported directional entry order type")
        return self._normalize(order, symbol, quantity, side_hint=side)

    def cancel_entry(self, order_id: str, symbol: str) -> NormalizedEntryOrder:
        result = self.exchange.cancel_order(order_id, symbol)
        return self._normalize(result, symbol, 0.0)

    def fetch_order(self, order_id: str, symbol: str, requested_quantity: float) -> NormalizedEntryOrder:
        result = self.exchange.fetch_order(order_id, symbol)
        return self._normalize(result, symbol, requested_quantity)

    def fetch_order_by_client_id(
        self, client_order_id: str, symbol: str, requested_quantity: float,
    ) -> Optional[NormalizedEntryOrder]:
        """Resolve an order whose submission outcome is unknown.

        Returns None when the exchange cannot look up by client order id or
        reports no such order, so callers stay fail-closed instead of assuming
        the order was rejected.
        """
        if not client_order_id:
            return None
        fetcher = getattr(self.exchange, "fetch_order", None)
        if not callable(fetcher):
            return None
        try:
            result = fetcher(client_order_id, symbol, {"clientOrderId": client_order_id})
        except Exception:
            return None
        if not isinstance(result, dict):
            return None
        return self._normalize(result, symbol, requested_quantity)

    def _spot_total_balance(self, symbol: str) -> float:
        """Cash balance for a spot base currency; absent means the venue holds none."""
        if not callable(getattr(self.exchange, "fetch_balance", None)):
            raise RuntimeError("spot balance endpoint unavailable")
        market = self.exchange.market(symbol)
        base = market.get("base")
        if not base:
            raise RuntimeError("spot market base currency unavailable")
        balance = self.exchange.fetch_balance()
        total = balance.get("total") if isinstance(balance, dict) else None
        raw = total.get(base) if isinstance(total, dict) else None
        # OKX, Bybit, and MEXC omit assets with a zero balance from the totals
        # map, so an absent entry is a zero balance, not a read failure. The
        # pre-entry baseline protects pre-existing holdings, and a zero
        # baseline is the correct snapshot for an asset the account does not
        # hold yet.
        value = 0.0 if raw is None else float(raw)
        if not math.isfinite(value) or value < 0:
            raise RuntimeError(f"invalid spot total balance for {base}")
        return value

    def fetch_spot_base_balance(self, symbol: str) -> float:
        if self.market_type != "spot":
            raise ValueError("base balance snapshot is only available for cash spot")
        return self._spot_total_balance(symbol)

    def _spot_dust_threshold(self, symbol: str) -> float:
        """Residue that is too small to sell, not inventory worth protecting.

        Venues leave fee or rounding leftovers (0.00064 ENA against a 0.01
        precision) that no market order can ever close. Treating that as an
        open position blocked every close from verifying flat.
        """
        try:
            step = float(self.exchange.amount_to_precision(symbol, 0.0))
        except Exception:
            step = 0.0
        if math.isfinite(step) and step > 0:
            return step
        market = self.exchange.market(symbol)
        precision = (market.get("precision") or {}).get("amount")
        return float(precision) if isinstance(precision, (int, float)) and precision > 0 else 1e-8

    def _bot_owned_spot_balance(self, symbol: str, baseline_base_balance: Optional[float]) -> float:
        if baseline_base_balance is None:
            raise RuntimeError("spot position baseline is required to protect pre-existing holdings")
        baseline = float(baseline_base_balance)
        if not math.isfinite(baseline) or baseline < 0:
            raise RuntimeError("spot position baseline is invalid")
        current = self.fetch_spot_base_balance(symbol)
        if current < baseline - 1e-8:
            raise RuntimeError("spot balance is below the pre-entry baseline")
        return max(0.0, current - baseline)

    def reduce_position(
        self, symbol: str, position_side: str, quantity: float,
        baseline_base_balance: Optional[float] = None,
    ) -> NormalizedEntryOrder:
        if not math.isfinite(quantity) or quantity <= 0:
            raise ValueError("reduce quantity must be finite and > 0")
        position_direction = position_side.upper()
        if position_direction not in ("LONG", "SHORT"):
            raise ValueError("position_side must be LONG or SHORT")
        side = "sell" if position_direction == "LONG" else "buy"
        amount = self._base_to_order_amount(symbol, quantity)
        params = dict(self.extra_params)
        if self.market_type == "linear_perpetual":
            params["reduceOnly"] = True
        else:
            if side != "sell":
                raise ValueError("cash spot can only reduce a LONG position")
            owned_quantity = self._bot_owned_spot_balance(
                symbol, baseline_base_balance
            )
            if owned_quantity + 1e-8 < quantity:
                raise RuntimeError(
                    "bot-owned spot inventory is insufficient; refusing to sell pre-existing holdings"
                )
            if str(params.get("tdMode", "cash")).lower() != "cash" or "marginMode" in params:
                raise ValueError("cash spot reduction cannot use margin mode")
            if str(getattr(self.exchange, "id", "")).lower() == "okx":
                params["tdMode"] = "cash"
            else:
                params.pop("tdMode", None)
            params.pop("reduceOnly", None)
        order = self.exchange.create_order(symbol, "market", side, amount, None, params)
        order_id = order.get("id") if isinstance(order, dict) else None
        if not order_id or not callable(getattr(self.exchange, "fetch_order", None)):
            return self._normalize(order, symbol, quantity, side_hint=side)
        final_order = self.exchange.fetch_order(order_id, symbol)
        normalized = self._normalize(final_order, symbol, quantity, side_hint=side)
        if normalized.status not in ("closed", "canceled", "cancelled", "expired", "rejected"):
            if callable(getattr(self.exchange, "cancel_order", None)):
                self.exchange.cancel_order(order_id, symbol)
                final_order = self.exchange.fetch_order(order_id, symbol)
                normalized = self._normalize(final_order, symbol, quantity, side_hint=side)
        return normalized

    def _perpetual_base_position_qty(self, symbol: str, position_side: str) -> float:
        if not callable(getattr(self.exchange, "fetch_positions", None)):
            raise RuntimeError("perpetual position endpoint unavailable")
        positions = self.exchange.fetch_positions([symbol])
        if not isinstance(positions, list):
            raise RuntimeError("perpetual position response is invalid")
        market = self.exchange.market(symbol)
        contract_size = float(market.get("contractSize") or 0)
        if not math.isfinite(contract_size) or contract_size <= 0:
            raise RuntimeError("invalid contract size for perpetual position verification")
        total = 0.0
        for item in positions:
            if item.get("symbol") != symbol:
                continue
            contracts = item.get("contracts")
            if contracts is None:
                raise RuntimeError("perpetual position quantity is unavailable")
            contracts = float(contracts)
            if not math.isfinite(contracts) or contracts < 0:
                raise RuntimeError("perpetual position quantity is invalid")
            if contracts <= 0:
                # OKX lists a flat symbol as a zero-contract row with side=None;
                # that is flat, not an unreadable position.
                continue
            raw_side = str(item.get("side") or "").lower()
            if raw_side not in ("long", "short"):
                raise RuntimeError("perpetual position side is unavailable")
            if raw_side != position_side.lower():
                continue
            total += contracts * contract_size
        return total

    def close_position(
        self, symbol: str, position_side: str, quantity: Optional[float],
        baseline_base_balance: Optional[float] = None,
    ) -> tuple[Optional[Dict[str, Any]], bool]:
        if quantity is not None and (not math.isfinite(quantity) or quantity < 0):
            raise ValueError("close quantity must be finite and >= 0")
        side = "sell" if position_side.upper() == "LONG" else "buy"
        if self.market_type == "spot":
            owned_quantity = self._bot_owned_spot_balance(
                symbol, baseline_base_balance
            )
            # A fee/rounding residue below one tradable step cannot be sold;
            # it is dust, not an open position.
            if owned_quantity < self._spot_dust_threshold(symbol):
                return None, True
            close_quantity = min(quantity, owned_quantity) if quantity else owned_quantity
        else:
            actual_quantity = self._perpetual_base_position_qty(symbol, position_side)
            if actual_quantity <= 1e-8:
                return None, True
            close_quantity = min(quantity, actual_quantity) if quantity else actual_quantity
        amount = self._base_to_order_amount(symbol, close_quantity)
        params = dict(self.extra_params)
        if self.market_type == "linear_perpetual":
            params["reduceOnly"] = True
        else:
            if side != "sell":
                raise ValueError("cash spot directional close must sell the long balance")
            if str(params.get("tdMode", "cash")).lower() != "cash" or "marginMode" in params:
                raise ValueError("cash spot close cannot use margin mode")
            if str(getattr(self.exchange, "id", "")).lower() == "okx":
                params["tdMode"] = "cash"
            else:
                params.pop("tdMode", None)
            params.pop("reduceOnly", None)
        order = self.exchange.create_order(symbol, "market", side, amount, None, params)
        order_id = order.get("id") if isinstance(order, dict) else None
        if not order_id or not callable(getattr(self.exchange, "fetch_order", None)):
            return order, False
        try:
            final_order = self.exchange.fetch_order(order_id, symbol)
            normalized = self._normalize(final_order, symbol, close_quantity, side_hint=side)
        except Exception:
            return order, False
        if normalized.status != "closed" or normalized.filled_quantity + 1e-8 < close_quantity:
            return final_order, False

        if self.market_type == "linear_perpetual":
            try:
                remaining = self._perpetual_base_position_qty(symbol, position_side)
            except Exception:
                return final_order, False
            return final_order, remaining <= 1e-8

        if not callable(getattr(self.exchange, "fetch_balance", None)):
            return final_order, False
        try:
            remaining = self._spot_total_balance(symbol)
            baseline = float(baseline_base_balance)
        except Exception:
            return final_order, False
        if not math.isfinite(baseline) or baseline < 0 or remaining < baseline - 1e-8:
            return final_order, False
        # Whatever the venue rounded or charged as a fee stays below one
        # tradable step, so it can never be sold and must not keep the
        # position open forever.
        bot_owned_remaining = max(0.0, remaining - baseline)
        return final_order, bot_owned_remaining < self._spot_dust_threshold(symbol)
