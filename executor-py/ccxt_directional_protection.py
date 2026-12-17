"""CCXT adapter for normalized trigger-stop placement; unsupported features fail closed."""

import math
import time
from typing import Any, Dict, Optional

from directional_protection import NormalizedProtectiveOrder


# ccxt does not advertise ``reduceOnly`` as a createOrder feature for every
# exchange even when the exchange supports close-only trigger orders and ccxt
# maps the parameter natively. Verified against ccxt 4.5.94:
#   * okx  -> params.reduceOnly is forwarded on trigger/algo orders
#   * mexc -> reduceOnly selects the close-short/close-long side codes (2/4)
# Anything not listed here keeps failing closed until it is verified.
REDUCE_ONLY_LINEAR_PERPETUAL_SUPPORTED = frozenset({"okx", "mexc"})

# MEXC contract order side codes: 1 open long, 2 close short, 3 open short,
# 4 close long. Only 2 and 4 are close-only.
_MEXC_CLOSE_ONLY_SIDES = frozenset({2, 4})


class CCXTTriggerProtectionAdapter:
    def __init__(
        self,
        exchange: Any,
        market_type: str,
        extra_params: Optional[Dict[str, Any]] = None,
        spot_margin: bool = False,
        retry_attempts: int = 4,
        retry_backoff_seconds: float = 0.5,
        sleeper=None,
    ):
        if market_type not in ("spot", "linear_perpetual"):
            raise ValueError("market_type must be spot or linear_perpetual")
        if market_type == "spot" and spot_margin:
            raise ValueError("spot-margin protection is not enabled; cash spot only")
        self.exchange = exchange
        self.market_type = market_type
        self.extra_params = dict(extra_params or {})
        # MEXC publishes trigger orders through a separate plan-order list that
        # can lag the placement response by a moment.
        self.retry_attempts = max(1, int(retry_attempts))
        self.retry_backoff_seconds = max(0.0, float(retry_backoff_seconds))
        self._sleep = sleeper or time.sleep

    def _feature_state(self, symbol: str, feature: str) -> Optional[bool]:
        """True/False when ccxt declares the feature, None when it is unknown."""
        checker = getattr(self.exchange, "feature_value", None)
        if not callable(checker):
            return None
        try:
            value = checker(symbol, "createOrder", feature)
        except Exception:
            return None
        return value if isinstance(value, bool) else None

    def _supports(self, symbol: str, feature: str) -> bool:
        return self._feature_state(symbol, feature) is True

    def quantize_trigger_price(self, symbol: str, trigger_price: float) -> float:
        """Snap a stop trigger to the venue's price tick.

        OKX rejects or silently rounds non-tick trigger prices (0.099360845
        became 0.09936), so the quantized price is what must be placed and
        verified; otherwise every placement fails with a price mismatch.
        """
        quantizer = getattr(self.exchange, "price_to_precision", None)
        if not callable(quantizer):
            return float(trigger_price)
        try:
            quantized = float(quantizer(symbol, trigger_price))
        except Exception:
            return float(trigger_price)
        if not math.isfinite(quantized) or quantized <= 0:
            return float(trigger_price)
        return quantized

    def position_contracts(self, symbol: str) -> float:
        """Venue contracts currently open for this symbol (0 when flat)."""
        market = self.exchange.market(symbol)
        inst_id = str(market.get("id") or "")
        total = 0.0
        for item in self.exchange.fetch_positions([symbol]) or []:
            if not isinstance(item, dict):
                continue
            if str(item.get("symbol")) != symbol and str(item.get("info", {}).get("instId")) != inst_id:
                continue
            contracts = item.get("contracts")
            if contracts is not None:
                try:
                    total += abs(float(contracts))
                except (TypeError, ValueError):
                    continue
        return total

    def quantize_quantity(self, symbol: str, quantity: float) -> float:
        """Return base quantity representable by venue order precision."""
        if not math.isfinite(quantity) or quantity <= 0:
            raise ValueError("protective quantity must be finite and > 0")
        amount = quantity
        if self.market_type == "linear_perpetual":
            market = self.exchange.market(symbol)
            contract_size = float(market.get("contractSize") or 0)
            if contract_size <= 0:
                raise ValueError("invalid contract size linear perpetual market")
            amount = quantity / contract_size
        amount = float(self.exchange.amount_to_precision(symbol, amount))
        return amount * (contract_size if self.market_type == "linear_perpetual" else 1.0)

    def supports_protective_stop(self, symbol: str) -> bool:
        """True only when CCXT declares trigger-price stops for this market.

        MEXC cash spot declares ``triggerPrice: False``; routing a Spot LONG
        there could only end in a protection failure, so the entry is refused
        before any order is placed.
        """
        if not callable(getattr(self.exchange, "create_order", None)):
            return False
        return self._supports(symbol, "triggerPrice")

    @staticmethod
    def _as_bool(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return value == 1
        return str(value or "").strip().lower() in ("true", "1", "yes")

    @property
    def _exchange_id(self) -> str:
        return str(getattr(self.exchange, "id", "") or "").strip().lower()

    def _supports_reduce_only(self, symbol: str) -> bool:
        declared = self._feature_state(symbol, "reduceOnly")
        if declared is not None:
            return declared
        return self._exchange_id in REDUCE_ONLY_LINEAR_PERPETUAL_SUPPORTED

    def _reduce_only_flag(self, order: Dict[str, Any], info: Dict[str, Any],
                          hint: bool = False) -> bool:
        raw = order.get("reduceOnly")
        if raw is None:
            raw = info.get("reduceOnly")
        if self._as_bool(raw) or hint:
            return True
        # An explicit reduceOnly=false must never be overridden by an
        # associated-position flag; that is the live OKX orphan-stop shape
        # where a plain trigger order could open a new reverse position.
        if raw is not None:
            return False
        # OKX associated TP/SL orders (ordType=conditional) may echo
        # cxlOnClosePos=true; OKX requires reduceOnly=true alongside it, so
        # only accept it when reduceOnly was not explicitly false.
        if self._as_bool(info.get("cxlOnClosePos")):
            return True
        if self.market_type == "linear_perpetual" and self._exchange_id == "mexc":
            for candidate in (order.get("side"), info.get("side")):
                if isinstance(candidate, bool):
                    continue
                try:
                    if int(candidate) in _MEXC_CLOSE_ONLY_SIDES:
                        return True
                except (TypeError, ValueError):
                    continue
        return False

    def _normalize_side(self, order: Dict[str, Any], info: Dict[str, Any],
                        side_hint: Optional[str] = None) -> str:
        for candidate in (order.get("side"), info.get("side")):
            if isinstance(candidate, str) and candidate.strip().lower() in ("buy", "sell"):
                return candidate.strip().lower()
        if side_hint is not None and str(side_hint).strip().lower() in ("buy", "sell"):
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
        if str(getattr(self.exchange, "id", "")).lower() == "mexc" and numeric is not None:
            # MEXC contract side: 1 open long, 2 close short, 3 open short,
            # 4 close long. Only the buy/sell direction matters here.
            if numeric in (1, 2):
                return "buy"
            if numeric in (3, 4):
                return "sell"
        raise ValueError("exchange returned an unrecognized protective order side")

    def _normalize(self, order: Dict[str, Any], symbol: str,
                   side_hint: Optional[str] = None,
                   reduce_only_hint: bool = False) -> NormalizedProtectiveOrder:
        if not isinstance(order, dict):
            raise ValueError("exchange returned a non-object order")
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        trigger = (
            order.get("triggerPrice") or order.get("stopPrice")
            or order.get("stopLossPrice")
            or info.get("triggerPrice") or info.get("stopPrice")
            or info.get("slTriggerPx")
        )
        amount = order.get("amount")
        if amount is None:
            amount = info.get("sz") or info.get("vol")
        if amount is None or trigger is None:
            raise ValueError("exchange order response lacks amount or trigger price")
        quantity = float(amount)
        if self.market_type == "linear_perpetual":
            market = self.exchange.market(symbol)
            contract_size = float(market.get("contractSize") or 0)
            if contract_size <= 0:
                raise ValueError("invalid contract size for protective order")
            quantity *= contract_size
        side = self._normalize_side(order, info, side_hint)
        order_type = str(order.get("type") or info.get("ordType") or "").lower()
        filled_raw = order.get("filled")
        if filled_raw is None:
            filled_raw = info.get("accFillSz") or info.get("dealVol") or 0
        filled_quantity = float(filled_raw or 0)
        average_raw = (
            order.get("average") or order.get("avgPx")
            or info.get("avgPrice") or info.get("avgPx")
        )
        average_price = float(average_raw) if average_raw not in (None, "") else None
        if self.market_type == "linear_perpetual":
            market = self.exchange.market(symbol)
            contract_size = float(market.get("contractSize") or 0)
            if contract_size <= 0:
                raise ValueError("invalid contract size for protective order fill")
            filled_quantity *= contract_size
        reduce_only = self._reduce_only_flag(order, info, reduce_only_hint)
        if self.market_type == "spot":
            # Cash spot cannot open a short position; a sell stop is close-only.
            reduce_only = side == "sell"
        if trigger is None or not math.isfinite(float(trigger)) or not math.isfinite(quantity):
            raise ValueError("non-finite exchange protective order values")
        if order_type in ("market", "conditional", "trigger"):
            order_type = "stop_market"
        elif order_type == "" and str(info.get("orderType") or "").strip() in ("", "5"):
            # MEXC plan/trigger orders carry no unified ``type``; ``orderType``
            # 5 is the market execution this adapter places.
            order_type = "stop_market"
        return NormalizedProtectiveOrder(
            order_id=str(order.get("id") or info.get("algoId") or ""),
            symbol=str(order.get("symbol") or symbol),
            order_type=order_type,
            side=side,
            quantity=quantity,
            trigger_price=float(trigger),
            reduce_only=bool(reduce_only),
            status=str(order.get("status") or info.get("state") or "").lower(),
            filled_quantity=filled_quantity,
            average_price=average_price,
        )

    def place_stop_market(
        self,
        symbol: str,
        side: str,
        quantity: float,
        trigger_price: float,
        reduce_only: bool,
        client_order_id: str,
    ) -> NormalizedProtectiveOrder:
        if not reduce_only:
            raise ValueError("protective stop must be close-only")
        if not math.isfinite(quantity) or quantity <= 0 or not math.isfinite(trigger_price) or trigger_price <= 0:
            raise ValueError("protective quantity and trigger price must be finite and > 0")
        if side not in ("buy", "sell"):
            raise ValueError("protective side must be buy or sell")
        if not self._supports(symbol, "triggerPrice"):
            raise RuntimeError("exchange does not declare CCXT triggerPrice support for this market")
        amount = quantity
        if self.market_type == "linear_perpetual":
            if not reduce_only or not self._supports_reduce_only(symbol):
                raise RuntimeError("linear perpetual protective stop requires reduceOnly support")
            market = self.exchange.market(symbol)
            contract_size = float(market.get("contractSize") or 0)
            if contract_size <= 0:
                raise RuntimeError("invalid contract size for linear perpetual market")
            amount = quantity / contract_size
        elif side != "sell":
            raise RuntimeError("cash spot protective stop must be a sell order")
        amount = float(self.exchange.amount_to_precision(symbol, amount))
        params = dict(self.extra_params)
        params.update({
            "triggerPrice": trigger_price,
            "triggerDirection": "descending" if side == "sell" else "ascending",
            "clientOrderId": client_order_id,
        })
        if self.market_type == "linear_perpetual":
            if str(getattr(self.exchange, "id", "")).lower() == "okx":
                # OKX trigger orders (ordType=trigger) reject reduceOnly with
                # sCode 51205 and are NOT close-only. The close-only stop is a
                # TP/SL order (ordType=conditional) with reduceOnly=true;
                # cxlOnClosePos=true auto-cancels it when the position closes
                # (live 2026-12-15: an orphan sell-side stop stayed live after
                # the position was flat and could have opened a reverse leg).
                params.pop("triggerPrice", None)
                params.pop("triggerDirection", None)
                params.pop("stopPrice", None)
                params.update({
                    "stopLossPrice": trigger_price,
                    "reduceOnly": True,
                    "cxlOnClosePos": True,
                })
            else:
                params["reduceOnly"] = True
        else:
            if str(params.get("tdMode", "cash")).lower() != "cash" or "marginMode" in params:
                raise RuntimeError("cash spot protective stop cannot use margin mode")
            if str(getattr(self.exchange, "id", "")).lower() == "okx":
                params["tdMode"] = "cash"
            else:
                params.pop("tdMode", None)
            params.pop("reduceOnly", None)
        order = self.exchange.create_order(symbol, "market", side, amount, None, params)
        # We explicitly requested a close-only order, so the placement response
        # is close-only even when the venue omits a reduceOnly flag.
        order_id = self._response_order_id(order)
        if order_id and not self._response_has_fill_details(order):
            # MEXC answers plan orders with the bare trigger order id. The real
            # state must be read back before verification; fabricating the
            # placement echo would defeat the verification contract.
            return NormalizedProtectiveOrder(
                order_id=order_id,
                symbol=symbol,
                order_type="stop_market",
                side=side,
                quantity=quantity,
                trigger_price=float(trigger_price),
                reduce_only=True,
                status="pending",
            )
        return self._normalize(
            order, symbol, side_hint=side,
            reduce_only_hint=self.market_type == "linear_perpetual",
        )

    @staticmethod
    def _response_order_id(order: Any) -> str:
        if not isinstance(order, dict):
            return ""
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        return str(
            order.get("id") or info.get("algoId") or info.get("orderId") or ""
        )

    @staticmethod
    def _response_has_fill_details(order: Any) -> bool:
        if not isinstance(order, dict):
            return False
        info = order.get("info") if isinstance(order.get("info"), dict) else {}
        amount = order.get("amount")
        if amount is None:
            amount = info.get("sz") or info.get("vol")
        trigger = (
            order.get("triggerPrice") or order.get("stopPrice")
            or order.get("stopLossPrice")
            or info.get("triggerPrice") or info.get("stopPrice")
            or info.get("slTriggerPx")
        )
        return amount is not None and trigger is not None

    def _fetch_mexc_trigger_order(self, order_id: str, symbol: str) -> Optional[Dict[str, Any]]:
        fetch_open = getattr(self.exchange, "fetch_open_orders", None)
        if not callable(fetch_open):
            return None
        try:
            orders = fetch_open(symbol, None, None, {"trigger": True})
        except TypeError:
            orders = fetch_open(symbol, params={"trigger": True})
        for candidate in orders or []:
            if not isinstance(candidate, dict):
                continue
            if str(candidate.get("id") or "") == str(order_id):
                return candidate
        return None

    @staticmethod
    def _is_order_not_found_error(exc: Exception) -> bool:
        text = str(exc).lower()
        return "51603" in text or "does not exist" in text or "not found" in text

    def _fetch_okx_stop_order(self, order_id: str, symbol: str):
        """OKX indexes a freshly placed algo order slightly after the
        placement echo; an immediate read-back can answer 51603 for a live
        stop, so the algo endpoint is retried before failing protection."""
        last_error: Optional[Exception] = None
        for attempt in range(self.retry_attempts):
            try:
                return self.exchange.fetch_order(order_id, symbol, {"stop": True})
            except Exception as exc:
                if not self._is_order_not_found_error(exc):
                    raise
                last_error = exc
                if attempt + 1 < self.retry_attempts:
                    self._sleep(self.retry_backoff_seconds)
        raise last_error

    def fetch_stop_order(self, order_id: str, symbol: str) -> NormalizedProtectiveOrder:
        if self._exchange_id == "okx":
            # OKX exposes algo/trigger orders on a separate trade endpoint.
            order = self._fetch_okx_stop_order(order_id, symbol)
        elif self._exchange_id == "mexc" and self.market_type == "linear_perpetual":
            if not callable(getattr(self.exchange, "fetch_open_orders", None)):
                order = self.exchange.fetch_order(order_id, symbol)
            else:
                order = None
                for attempt in range(self.retry_attempts):
                    order = self._fetch_mexc_trigger_order(order_id, symbol)
                    if order is not None:
                        break
                    if attempt + 1 < self.retry_attempts:
                        self._sleep(self.retry_backoff_seconds)
                if order is None:
                    raise LookupError(f"trigger order {order_id} is not open")
        else:
            order = self.exchange.fetch_order(order_id, symbol)
        return self._normalize(order, symbol)

    def _stop_cancel_params(self) -> Dict[str, Any]:
        if self._exchange_id == "okx":
            return {"stop": True}
        if self._exchange_id == "mexc" and self.market_type == "linear_perpetual":
            return {"trigger": True}
        return {}

    @staticmethod
    def _is_terminal_cancel_error(exc: Exception) -> bool:
        text = str(exc).lower()
        return any(token in text for token in (
            "51400", "51603", "already filled", "already canceled",
            "already cancelled", "does not exist", "not found",
            "order has been filled", "order is filled",
        ))

    def cancel_stop_order(self, order_id: str, symbol: str) -> bool:
        if not callable(getattr(self.exchange, "cancel_order", None)) or not callable(
            getattr(self.exchange, "fetch_order", None)
        ):
            return False
        cancel_error = None
        try:
            self.exchange.cancel_order(order_id, symbol, self._stop_cancel_params())
        except Exception as exc:
            if not self._is_terminal_cancel_error(exc):
                return False
            # OKX 51400 means the algo order already filled/canceled or is no
            # longer live. Read its final state below instead of treating the
            # race as an unverified cancellation (live 2026-12-17: this turned
            # an already-filled stop into an emergency exit).
            cancel_error = exc
        try:
            final = self.fetch_stop_order(order_id, symbol)
        except LookupError:
            # MEXC plan orders leave the open list once cancelled, and OKX can
            # omit an already-terminal algo id from the live endpoint.
            return True
        except Exception:
            return cancel_error is None
        status = str(final.status or "").lower()
        if status in ("canceled", "cancelled", "expired", "rejected"):
            return True
        if status in ("closed", "filled"):
            # Closed can mean the stop actually filled; the manager inspects
            # the fill instead of blindly replacing/placing another order.
            filled = float(getattr(final, "filled_quantity", 0.0) or 0.0)
            return filled <= 1e-12 and status == "closed" and cancel_error is None
        return False

    def _normalize_fill_payload(self, order: Dict[str, Any], symbol: str,
                                fallback_id: str = "") -> Optional[Dict[str, Any]]:
        """Return a CCXT-like close-fill payload with base-quantity ``filled``."""
        if not isinstance(order, dict):
            return None
        raw_info = order.get("info")
        # CCXT orders nest venue fields under ``info``; a raw OKX history row
        # is flat, so fall back to the row itself for venue field lookups.
        info = raw_info if isinstance(raw_info, dict) else order
        raw_filled = order.get("filled")
        from_raw = raw_filled is None
        if from_raw:
            raw_filled = (
                info.get("accFillSz") or info.get("dealVol")
                or info.get("fillSz")
            )
        try:
            filled = float(raw_filled or 0.0)
        except (TypeError, ValueError):
            filled = 0.0
        if filled <= 0:
            return None
        if self.market_type == "linear_perpetual" and from_raw:
            # Venue raw fill sizes for linear perps are contract counts; CCXT
            # ``filled`` is already converted to base quantity.
            try:
                market = self.exchange.market(symbol)
                contract_size = float(market.get("contractSize") or 0)
            except Exception:
                contract_size = 0.0
            if contract_size > 0:
                filled *= contract_size
        average = (
            order.get("average") or order.get("avgPrice")
            or info.get("avgPx") or info.get("avgPrice")
            or info.get("fillPx")
        )
        try:
            average_price = float(average) if average not in (None, "") else None
        except (TypeError, ValueError):
            average_price = None
        fee = order.get("fee") if isinstance(order.get("fee"), dict) else None
        fees = order.get("fees") if isinstance(order.get("fees"), list) else None
        if fee is None and fees:
            fee = fees[0] if isinstance(fees[0], dict) else None
        if fee is None and info.get("fee") not in (None, ""):
            try:
                cost = abs(float(info.get("fee")))
                fee = {"cost": cost, "currency": str(info.get("feeCcy") or "USDT").upper()}
            except (TypeError, ValueError):
                fee = None
        payload: Dict[str, Any] = {
            "id": str(order.get("id") or info.get("algoId") or info.get("ordId") or fallback_id),
            "symbol": symbol,
            "status": "closed",
            "filled": filled,
            "average": average_price,
            "info": info,
        }
        if fee:
            payload["fee"] = fee
            payload["fees"] = fees or [fee]
        elif fees:
            payload["fees"] = fees
        return payload

    def fetch_stop_fill_order(self, order_id: str, symbol: str) -> Optional[Dict[str, Any]]:
        """Fetch executed fill details (price, quantity, fee) for a stop order.

        OKX keeps the algo order in the regular order-history endpoint only
        after execution; its live algo endpoint reports ``closed`` but omits
        avgPx/fee. Without this lookup an already-filled stop backfill stayed
        INCOMPLETE and hid the real PnL.
        """
        if not order_id:
            return None
        if self._exchange_id == "okx":
            try:
                market = self.exchange.market(symbol)
                inst_id = str(market.get("id") or "")
                inst_type = "SWAP" if market.get("swap") else "SPOT"
            except Exception:
                inst_id, inst_type = "", "SWAP"
            history = getattr(self.exchange, "private_get_trade_orders_history", None)
            if callable(history) and inst_id:
                try:
                    response = history({
                        "instType": inst_type, "instId": inst_id, "limit": "100",
                    })
                    for row in (response or {}).get("data") or []:
                        if not isinstance(row, dict):
                            continue
                        if str(row.get("algoId") or "") != str(order_id) and str(row.get("ordId") or "") != str(order_id):
                            continue
                        payload = self._normalize_fill_payload(row, symbol, str(order_id))
                        if payload is not None:
                            return payload
                except Exception:
                    pass
        fetch_closed = getattr(self.exchange, "fetch_closed_orders", None)
        if callable(fetch_closed):
            try:
                for order in fetch_closed(symbol, None, 100) or []:
                    if not isinstance(order, dict):
                        continue
                    info = order.get("info") if isinstance(order.get("info"), dict) else {}
                    if (
                        str(order.get("id") or "") == str(order_id)
                        or str(info.get("algoId") or "") == str(order_id)
                        or str(info.get("ordId") or "") == str(order_id)
                    ):
                        payload = self._normalize_fill_payload(order, symbol, str(order_id))
                        if payload is not None:
                            return payload
            except Exception:
                pass
        return None
