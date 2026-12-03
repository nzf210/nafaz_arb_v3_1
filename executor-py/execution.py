"""Delta-neutral 1:1 execution, CEX guardrails, partial-fill handling, and route unwind."""

from decimal import Decimal, ROUND_CEILING, ROUND_DOWN
import html
import logging
import math
import time
from typing import Any, Callable, Dict, Optional

from execution_unwind import UnwindMixin, _fetch_close_order_trades
from pnl_fee_conversion import convert_fee_to_usdt_historically
from pnl import _convert_fee_to_usdt, order_fee_usdt, resolve_fill_price, get_taker_fee_rate

logger = logging.getLogger(__name__)

PERP_SUFFIX = ":USDT"
DEFAULT_GUARDRAILS: Dict[str, Dict[str, float]] = {
    "default": {"tick_size": 0.01, "step_size": 0.001, "min_notional": 5.0},
}


def _to_dec(val: Any) -> Decimal:
    return Decimal(str(val))


def _is_valid_positive_number(val: Any) -> bool:
    if val is None:
        return False
    try:
        f = float(val)
        return math.isfinite(f) and f > 0.0
    except (TypeError, ValueError):
        return False


def round_price(price: float, tick_size: float, side: str = "buy") -> float:
    """Round price to exchange tick_size precision."""
    if tick_size <= 0:
        raise ValueError("tick_size must be > 0")
    p, t = _to_dec(price), _to_dec(tick_size)
    rounding = ROUND_CEILING if side.lower() == "sell" else ROUND_DOWN
    units = (p / t).to_integral_value(rounding=rounding)
    return float(units * t)


def round_qty(qty: float, step_size: float) -> float:
    """Floor quantity to exchange step_size (lot size) precision."""
    if step_size <= 0:
        raise ValueError("step_size must be > 0")
    q, s = _to_dec(qty), _to_dec(step_size)
    units = (q / s).to_integral_value(rounding=ROUND_DOWN)
    return float(units * s)


def compatible_step_size(step_a: float, step_b: float) -> float:
    """Compute a common step size that is an exact multiple of both step_a and step_b."""
    if step_a <= 0 or step_b <= 0:
        raise ValueError("step_size must be > 0")
    da, db = _to_dec(step_a), _to_dec(step_b)
    # Scale to integers to find LCM, fallback to max if clean multiple
    exp = max(-da.as_tuple().exponent, -db.as_tuple().exponent, 0)
    scale = Decimal(10) ** exp
    ia, ib = int(da * scale), int(db * scale)
    import math
    lcm_int = (ia * ib) // math.gcd(ia, ib)
    return float(Decimal(lcm_int) / scale)


def compute_1to1_qty(
    target_notional_usdt: float,
    price_a: float,
    price_b: float,
    guardrail_a: Dict[str, float],
    guardrail_b: Dict[str, float],
) -> float:
    """
    Calculate identical 1:1 base asset quantity for Leg A and Leg B satisfying
    both exchanges' step_size and min_notional guardrails.
    """
    if target_notional_usdt <= 0 or price_a <= 0 or price_b <= 0:
        raise ValueError("target_notional_usdt and prices must be > 0")

    step = compatible_step_size(
        guardrail_a.get("step_size", 0.0001),
        guardrail_b.get("step_size", 0.0001),
    )
    ref_price = max(price_a, price_b)
    qty = round_qty(target_notional_usdt / ref_price, step)
    if qty <= 0:
        raise ValueError("Calculated 1:1 quantity is zero after step_size rounding")

    validate_min_notional(qty, price_a, guardrail_a.get("min_notional", 5.0), "leg_a")
    validate_min_notional(qty, price_b, guardrail_b.get("min_notional", 5.0), "leg_b")
    return qty


def validate_min_notional(qty: float, price: float, min_notional: float, leg_name: str = "") -> float:
    notional = float(_to_dec(qty) * _to_dec(price))
    if notional < min_notional:
        raise ValueError(
            f"Notional {notional:.4f} USDT below min_notional {min_notional:.4f} USDT on {leg_name}"
        )
    return notional


def action_to_side(action: str) -> str:
    act = action.upper()
    if act in ("BUY", "BUY_LONG", "BUY_SPOT", "LONG"):
        return "buy"
    if act in ("SELL", "SELL_SHORT", "SELL_SPOT", "SHORT"):
        return "sell"
    raise ValueError(f"Unsupported leg action: {action}")


def opposite_side(side: str) -> str:
    return "sell" if side.lower() == "buy" else "buy"


class DeltaNeutralExecutor(UnwindMixin):
    """Executes 1:1 delta-neutral dual-leg routes with partial-fill & unwind protection."""

    def __init__(
        self,
        exchanges: Optional[Dict[str, Any]] = None,
        guardrails: Optional[Dict[str, Dict[str, float]]] = None,
        max_leg_b_retries: int = 2,
        notifier: Optional[Callable[[str], None]] = None,
    ):
        self.exchanges = exchanges or {}
        self.guardrails = guardrails or DEFAULT_GUARDRAILS
        self.max_leg_b_retries = max_leg_b_retries
        self.notifier = notifier
        self.dry_run_log: list[Dict[str, Any]] = []

    def get_guardrail(self, exchange: str, symbol: str = "") -> Dict[str, float]:
        key = f"{exchange}:{symbol}"
        if key in self.guardrails:
            return self.guardrails[key]
        if exchange in self.guardrails:
            return self.guardrails[exchange]
        # Try reading ccxt market metadata if present
        client = self.exchanges.get(exchange)
        if client and hasattr(client, "markets") and client.markets and symbol in client.markets:
            m = client.markets[symbol]
            limits = m.get("limits", {})
            precision = m.get("precision", {})
            is_contract = bool(m.get("contract")) or (PERP_SUFFIX in symbol)
            ct_size = float(m.get("contractSize") or 1.0) if is_contract else 1.0
            raw_step = float(precision.get("amount", 0.001) or 0.001)
            return {
                "tick_size": float(precision.get("price", 0.01) or 0.01),
                "step_size": float(_to_dec(raw_step) * _to_dec(ct_size)),
                "min_notional": float(limits.get("cost", {}).get("min", 5.0) or 5.0),
                "contract_size": ct_size,
            }
        return self.guardrails.get("default", DEFAULT_GUARDRAILS["default"])

    def _to_order_amount(self, exchange: str, symbol: str, base_qty: float) -> tuple[float, float]:
        gr = self.get_guardrail(exchange, symbol)
        ct_size = float(gr.get("contract_size", 1.0) or 1.0)
        if ct_size <= 0 or PERP_SUFFIX not in symbol:
            return base_qty, 1.0
        return float(_to_dec(base_qty) / _to_dec(ct_size)), ct_size

    def _resolve_filled_base(
        self, client: Any, symbol: str, order: Dict[str, Any], _req_order_amt: float, ct_size: float
    ) -> tuple[float, str]:
        order_id = order.get("id")
        filled_raw = order.get("filled")
        status = str(order.get("status") or "").lower()
        if (filled_raw is None or status == "") and order_id and hasattr(client, "fetch_order"):
            try:
                fetched = client.fetch_order(order_id, symbol)
                if isinstance(fetched, dict):
                    filled_raw = fetched.get("filled", filled_raw)
                    status = str(fetched.get("status") or status).lower()
            except Exception as exc:
                logger.warning("fetch_order fallback failed for %s (%s): %s", order_id, symbol, exc)
        # Unknown fill state is never interpreted as a full fill; reconcile before hedging.
        filled_amt = float(filled_raw) if filled_raw is not None else 0.0
        return float(_to_dec(filled_amt) * _to_dec(ct_size)), (status or "unknown")

    def _has_credentials(self, exchange: str) -> bool:
        client = self.exchanges.get(exchange)
        return bool(client and getattr(client, "apiKey", "ok"))

    def check_sufficient_balance(self, exchange: str, required_usdt: float, symbol: str = "") -> bool:
        """Verify exchange has enough free USDT balance when fetch_balance is available."""
        client = self.exchanges.get(exchange)
        if not client or not hasattr(client, "fetch_balance") or not self._has_credentials(exchange):
            logger.error("Cannot verify free USDT balance on %s; rejecting live execution", exchange)
            return False
        try:
            try:
                bal = client.fetch_balance({"type": "swap"}) if PERP_SUFFIX in symbol else client.fetch_balance()
            except TypeError:
                bal = client.fetch_balance()
            free_usdt = bal.get("free", {}).get("USDT")
            if free_usdt is None:
                free_usdt = bal.get("USDT", {}).get("free")
            if free_usdt is None:
                logger.error("Free USDT balance missing on %s; rejecting live execution", exchange)
                return False
            return float(free_usdt) >= required_usdt
        except Exception as exc:
            logger.warning("Failed to check balance on %s: %s", exchange, exc)
            return False

    def _submit_entry_order(
        self, client: Any, symbol: str, ord_type: str, side: str, amount: float, price: Optional[float]
    ) -> Dict[str, Any]:
        try:
            return client.create_order(symbol, ord_type, side, amount, price)
        except Exception as exc:
            if PERP_SUFFIX in symbol and ("posside" in str(exc).lower() or "51000" in str(exc)):
                pos_side = "long" if side.lower() == "buy" else "short"
                return client.create_order(symbol, ord_type, side, amount, price, {"posSide": pos_side})
            raise

    def _place_leg_a(
        self, ex_a: str, client_a: Any, sym_a: str, side_a: str, qty: float, price_a: float
    ) -> tuple[Dict[str, Any], float, bool]:
        ord_amt_a, ct_size_a = self._to_order_amount(ex_a, sym_a, qty)
        order_a = self._submit_entry_order(client_a, sym_a, "limit", side_a, ord_amt_a, price_a)
        order_a_id = order_a.get("id", "ord_a")
        filled_a, status_a = self._resolve_filled_base(client_a, sym_a, order_a, ord_amt_a, ct_size_a)
        cancelled_unfilled_a = False
        if filled_a < qty or status_a in ("open", "partially_filled", "partial", "live", "new"):
            try:
                client_a.cancel_order(order_a_id, sym_a)
                cancelled_unfilled_a = True
            except Exception as exc:
                logger.warning("Failed to cancel remaining leg_a order %s: %s", order_a_id, exc)
            refreshed = self._refresh_order_after_cancel(client_a, order_a_id, sym_a)
            if refreshed is not None:
                order_a = refreshed
                final_fill, _ = self._resolve_filled_base(client_a, sym_a, order_a, ord_amt_a, ct_size_a)
                filled_a = max(filled_a, final_fill)
        return order_a, filled_a, cancelled_unfilled_a

    def _leg_b_order_price(self, ord_type: str, side_b: str, sym_b: str, price_b: float) -> Optional[float]:
        if ord_type == "limit" or (side_b == "buy" and PERP_SUFFIX not in sym_b):
            return price_b
        return None

    def _fill_leg_b_with_retries(
        self,
        ex_b: str,
        client_b: Any,
        sym_b: str,
        side_b: str,
        target_qty_b: float,
        price_b: float,
        price_a: Optional[float] = None,
        side_a: Optional[str] = None,
        leg_a: Optional[Dict[str, Any]] = None,
        leg_b: Optional[Dict[str, Any]] = None,
        min_net_edge: float = 0.0,
        slippage_buffer: float = 0.0005,
        unwind_buffer: float = 0.0005,
    ) -> tuple[float, Optional[Dict[str, Any]], Optional[str]]:
        filled_b = 0.0
        order_b = None
        last_error = None
        for attempt in range(self.max_leg_b_retries + 1):
            remaining_b = float(_to_dec(target_qty_b) - _to_dec(filled_b))
            if remaining_b <= 0:
                break

            # Adaptive net-edge guard: before falling back to market order, verify executable net edge
            if attempt > 0:
                side_a_norm = str(side_a or "").strip().lower()
                side_b_norm = str(side_b or "").strip().lower()
                # Fail-Closed: validate order directions strictly to ("buy", "sell") and price_a to finite positive
                if side_a_norm not in ("buy", "sell") or side_b_norm not in ("buy", "sell") or not _is_valid_positive_number(price_a):
                    guard_err = f"aborted_market_retry_fail_closed: invalid comparison parameters (price_a={price_a}, side_a={side_a}, side_b={side_b})"
                    last_error = f"{last_error} | {guard_err}" if last_error else guard_err
                    logger.warning("Leg B attempt %d fail-closed on %s (%s): %s", attempt + 1, ex_b, sym_b, guard_err)
                    break

                curr_b = None
                try:
                    if hasattr(client_b, "fetch_order_book"):
                        ob = client_b.fetch_order_book(sym_b, limit=1)
                        if side_b_norm == "buy" and ob.get("asks") and len(ob["asks"]) > 0:
                            curr_b = ob["asks"][0][0]
                        elif side_b_norm == "sell" and ob.get("bids") and len(ob["bids"]) > 0:
                            curr_b = ob["bids"][0][0]
                    if curr_b is None and hasattr(client_b, "fetch_ticker"):
                        tk = client_b.fetch_ticker(sym_b)
                        if isinstance(tk, dict):
                            curr_b = tk.get("ask" if side_b_norm == "buy" else "bid") or tk.get("last")
                except Exception as exc:
                    logger.warning("Failed to check book for Leg B retry edge guard on %s (%s): %s", ex_b, sym_b, exc)

                # Fail-Closed: if price cannot be verified or is non-finite / non-positive, abort market fallback
                if not _is_valid_positive_number(curr_b):
                    guard_err = f"aborted_market_retry_fail_closed: cannot verify book/ticker on {ex_b} for {sym_b} (curr_b={curr_b}, price_a={price_a})"
                    last_error = f"{last_error} | {guard_err}" if last_error else guard_err
                    logger.warning("Leg B attempt %d fail-closed on %s (%s): %s", attempt + 1, ex_b, sym_b, guard_err)
                    break

                p_a = float(price_a)
                p_b = float(curr_b)

                # Gross executable spread:
                # If Leg A bought at price_a, Leg B sells at curr_b: gross_spread = (curr_b - price_a) / price_a
                # If Leg A sold at price_a, Leg B buys at curr_b: gross_spread = (price_a - curr_b) / price_a
                gross_spread = (p_b - p_a) / p_a if side_a_norm == "buy" else (p_a - p_b) / p_a

                # Dynamic cost calculation with fee uncertainty buffer when fee tier is not explicitly overridden:
                fee_rate_a = get_taker_fee_rate(leg_a or {"exchange": "default"})
                fee_rate_b = get_taker_fee_rate(leg_b or {"exchange": ex_b, "symbol": sym_b})
                has_explicit_fees = bool(
                    (leg_a and leg_a.get("taker_fee_rate") is not None) and
                    (leg_b and leg_b.get("taker_fee_rate") is not None)
                )
                fee_uncertainty_buffer = 0.0 if has_explicit_fees else 0.0005
                required_spread = 2.0 * (fee_rate_a + fee_rate_b) + slippage_buffer + unwind_buffer + fee_uncertainty_buffer + max(0.0, min_net_edge)
                net_edge = gross_spread - required_spread

                if not math.isfinite(gross_spread) or not math.isfinite(net_edge):
                    guard_err = f"aborted_market_retry_fail_closed: non-finite edge calculation (gross_spread={gross_spread}, net_edge={net_edge})"
                    last_error = f"{last_error} | {guard_err}" if last_error else guard_err
                    logger.warning("Leg B attempt %d fail-closed on %s (%s): %s", attempt + 1, ex_b, sym_b, guard_err)
                    break

                if net_edge < 0 or gross_spread < -0.005:
                    guard_err = (
                        f"aborted_market_retry_adverse_edge: net_edge={net_edge:+.4f} < 0 "
                        f"(gross_spread={gross_spread:+.4f}, required={required_spread:+.4f}, price_a={p_a}, curr_b={p_b})"
                    )
                    last_error = f"{last_error} | {guard_err}" if last_error else guard_err
                    logger.warning("Leg B attempt %d aborted on %s (%s): %s", attempt + 1, ex_b, sym_b, guard_err)
                    break

            try:
                ord_type = "limit" if attempt == 0 else "market"
                ord_price = self._leg_b_order_price(ord_type, side_b, sym_b, price_b)
                ord_amt_b, ct_size_b = self._to_order_amount(ex_b, sym_b, remaining_b)
                order_b = self._submit_entry_order(client_b, sym_b, ord_type, side_b, ord_amt_b, ord_price)
                step_fill, order_status = self._resolve_filled_base(client_b, sym_b, order_b, ord_amt_b, ct_size_b)
                if step_fill < remaining_b:
                    last_error = f"{ord_type} order status={order_status}, filled={step_fill}/{remaining_b}"
                if step_fill < remaining_b and order_b.get("id"):
                    self._try_cancel(client_b, order_b["id"], sym_b)
                    refreshed = self._refresh_order_after_cancel(client_b, order_b["id"], sym_b)
                    if refreshed is not None:
                        order_b = refreshed
                        final_fill, _ = self._resolve_filled_base(
                            client_b, sym_b, order_b, ord_amt_b, ct_size_b
                        )
                        step_fill = max(step_fill, final_fill)
                filled_b = float(_to_dec(filled_b) + _to_dec(step_fill))
                if filled_b >= target_qty_b:
                    break
            except Exception as exc:
                last_error = str(exc)
                logger.warning("Leg B attempt %d on %s (%s) failed: %s", attempt + 1, ex_b, sym_b, exc)
        return filled_b, order_b, last_error

    def _refresh_order_after_cancel(
        self, client: Any, order_id: str, symbol: str
    ) -> Optional[Dict[str, Any]]:
        """Refresh exchange-reported final fill after cancel to capture cancel-race fills."""
        if not order_id or not hasattr(client, "fetch_order"):
            return None
        try:
            order = client.fetch_order(order_id, symbol)
            return order if isinstance(order, dict) else None
        except Exception as exc:
            logger.warning("Failed to refresh cancelled order %s: %s", order_id, exc)
            return None

    def _try_cancel(self, client: Any, order_id: str, symbol: str) -> None:
        try:
            client.cancel_order(order_id, symbol)
        except Exception:
            pass

    def _check_live_leg_readiness(self, signal_id: str, leg_key: str, ex_name: str, sym: str, req_usdt: float) -> Optional[Dict[str, Any]]:
        if not self._has_credentials(ex_name):
            return {"status": "REJECTED", "reason": f"missing_credentials_{leg_key}", "signal_id": signal_id, "exchange": ex_name}
        if not self.check_sufficient_balance(ex_name, req_usdt, sym):
            return {"status": "REJECTED", "reason": f"insufficient_balance_{leg_key}", "signal_id": signal_id, "exchange": ex_name}
        return None

    def _check_both_legs_credentials(self, signal_id: str, ex_a: str, ex_b: str) -> Optional[Dict[str, Any]]:
        for lk, ex_name in (("leg_a", ex_a), ("leg_b", ex_b)):
            if not self._has_credentials(ex_name):
                return {"status": "REJECTED", "reason": f"missing_credentials_{lk}", "signal_id": signal_id, "exchange": ex_name}
        return None

    def _check_both_legs_balances(self, signal_id: str, ex_a: str, sym_a: str, req_a: float, ex_b: str, sym_b: str, req_b: float) -> Optional[Dict[str, Any]]:
        return (
            self._check_live_leg_readiness(signal_id, "leg_a", ex_a, sym_a, req_a)
            or self._check_live_leg_readiness(signal_id, "leg_b", ex_b, sym_b, req_b)
        )

    def _execute_live_legs(
        self, signal: Dict[str, Any], leg_a: Dict[str, Any], leg_b: Dict[str, Any],
        sym_a: str, sym_b: str, side_a: str, side_b: str,
        price_a: float, price_b: float, qty: float, step_a: float, step_b: float,
    ) -> Dict[str, Any]:
        client_a, client_b = self.exchanges[leg_a["exchange"]], self.exchanges[leg_b["exchange"]]
        try:
            order_a, filled_a, cancelled_unfilled_a = self._place_leg_a(leg_a["exchange"], client_a, sym_a, side_a, qty, price_a)
        except Exception as exc:
            logger.warning("Leg A order failed on %s (%s): %s", leg_a["exchange"], sym_a, exc)
            return {"status": "REJECTED", "reason": "leg_a_order_error", "detail": str(exc), "signal_id": signal["signal_id"], "exchange": leg_a["exchange"]}

        if filled_a <= 0:
            return {"status": "ABORTED_ZERO_FILL_A", "signal_id": signal["signal_id"], "qty_requested": qty, "qty_filled_a": 0.0, "qty_filled_b": 0.0, "cancelled_unfilled_a": cancelled_unfilled_a}

        target_qty_b = round_qty(filled_a, compatible_step_size(step_a, step_b))
        if target_qty_b <= 0:
            unwind_order, unwind_filled, unwind_status, unwind_verified, unwind_error = self._attempt_emergency_unwind(
                leg_a["exchange"], client_a, sym_a, side_a, filled_a
            )
            return {
                "status": "EMERGENCY_UNWOUND" if unwind_verified else "EMERGENCY_UNWIND_UNVERIFIED",
                "signal_id": signal["signal_id"],
                "reason": "filled_a_below_step_size",
                "unwound_qty_a": unwind_filled,
                "unwind_verified": unwind_verified,
                "unwind_order_status": unwind_status,
                "unwind_error": unwind_error,
                "unwind_order": unwind_order,
            }

        min_edge = float(signal.get("expected_net_edge") or signal.get("net_edge") or 0.0)
        filled_b, order_b, last_error = self._fill_leg_b_with_retries(
            leg_b["exchange"],
            client_b,
            sym_b,
            side_b,
            target_qty_b,
            price_b,
            price_a=price_a,
            side_a=side_a,
            leg_a=leg_a,
            leg_b=leg_b,
            min_net_edge=min_edge,
        )
        unhedged_a = float(_to_dec(filled_a) - _to_dec(filled_b))
        if unhedged_a > 0:
            return self._handle_unhedged_leg_a(signal, client_a, sym_a, side_a, leg_a["exchange"], qty, filled_a, filled_b, unhedged_a, cancelled_unfilled_a, last_error)

        overfilled_b = float(_to_dec(filled_b) - _to_dec(filled_a))
        if overfilled_b > 0:
            return self._handle_unhedged_leg_b(
                signal, client_b, sym_b, side_b, leg_b["exchange"], qty,
                filled_a, filled_b, overfilled_b, cancelled_unfilled_a, last_error,
            )

        status = "FILLED_1TO1" if filled_a == qty else "PARTIAL_FILLED_1TO1"
        average_a = resolve_fill_price(self.exchanges.get(leg_a["exchange"]), sym_a, order_a)
        average_b = resolve_fill_price(self.exchanges.get(leg_b["exchange"]), sym_b, order_b) if order_b else None

        fee_a = order_fee_usdt(order_a, fill_price=average_a, symbol=sym_a)
        fee_source_a = "actual" if fee_a is not None else "missing"
        if fee_a is None:
            try:
                order_id_a = order_a.get("id")
                since_a = order_a.get("timestamp") or (int(time.time() * 1000) - 15_000)
                trades_a = _fetch_close_order_trades(
                    client_a, str(leg_a["exchange"]), order_id_a, sym_a, since_a
                )
                match_trades_a = [t for t in trades_a if str(t.get("order")) == str(order_id_a)] if order_id_a and isinstance(trades_a, list) else []
                if match_trades_a:
                    total_fee_a = 0.0
                    all_conv_a = True
                    historical_a = False
                    for t in match_trades_a:
                        fee_obj = t.get("fee")
                        if not isinstance(fee_obj, dict) or fee_obj.get("cost") is None:
                            all_conv_a = False
                            break
                        cost = float(fee_obj["cost"])
                        curr = fee_obj.get("currency")
                        t_price = float(t.get("price") or average_a or price_a or 0.0)
                        converted = _convert_fee_to_usdt(cost, curr, t_price, sym_a)
                        if converted is None:
                            historical = convert_fee_to_usdt_historically(
                                client_a, cost, curr, t.get("timestamp")
                            )
                            if historical is None:
                                all_conv_a = False
                                break
                            converted, source = historical
                            historical_a |= source == "historical_conversion"
                        total_fee_a += converted
                    if all_conv_a:
                        fee_a = total_fee_a
                        fee_source_a = "historical_conversion" if historical_a else "actual"
            except Exception as exc:
                logger.debug("Failed to backfill entry fee for leg_a: %s", exc)

        fee_b = order_fee_usdt(order_b, fill_price=average_b, symbol=sym_b)
        fee_source_b = "actual" if fee_b is not None else "missing"
        if fee_b is None:
            try:
                order_id_b = order_b.get("id") if order_b else None
                since_b = (order_b.get("timestamp") if order_b else None) or (int(time.time() * 1000) - 15_000)
                trades_b = _fetch_close_order_trades(
                    client_b, str(leg_b["exchange"]), order_id_b, sym_b, since_b
                )
                match_trades_b = [t for t in trades_b if str(t.get("order")) == str(order_id_b)] if order_id_b and isinstance(trades_b, list) else []
                if match_trades_b:
                    total_fee_b = 0.0
                    all_conv_b = True
                    historical_b = False
                    for t in match_trades_b:
                        fee_obj = t.get("fee")
                        if not isinstance(fee_obj, dict) or fee_obj.get("cost") is None:
                            all_conv_b = False
                            break
                        cost = float(fee_obj["cost"])
                        curr = fee_obj.get("currency")
                        t_price = float(t.get("price") or average_b or price_b or 0.0)
                        converted = _convert_fee_to_usdt(cost, curr, t_price, sym_b)
                        if converted is None:
                            historical = convert_fee_to_usdt_historically(
                                client_b, cost, curr, t.get("timestamp")
                            )
                            if historical is None:
                                all_conv_b = False
                                break
                            converted, source = historical
                            historical_b |= source == "historical_conversion"
                        total_fee_b += converted
                    if all_conv_b:
                        fee_b = total_fee_b
                        fee_source_b = "historical_conversion" if historical_b else "actual"
            except Exception as exc:
                logger.debug("Failed to backfill entry fee for leg_b: %s", exc)

        if self.notifier:
            self.notifier(f"[EXEC] {status} {signal['base_asset']} qty={filled_a}")
        return {
            "status": status, "signal_id": signal["signal_id"], "base_asset": signal["base_asset"],
            "qty": filled_a, "qty_requested": qty, "qty_filled_a": filled_a, "qty_filled_b": filled_b,
            "price_a": price_a, "price_b": price_b,
            "leg_a": {"exchange": leg_a["exchange"], "symbol": sym_a, "side": side_a, "price": price_a, "entry_avg_price": average_a, "qty": filled_a, "entry_fee_usdt": fee_a, "entry_fee_source": fee_source_a},
            "leg_b": {"exchange": leg_b["exchange"], "symbol": sym_b, "side": side_b, "price": price_b, "entry_avg_price": average_b, "qty": filled_b, "entry_fee_usdt": fee_b, "entry_fee_source": fee_source_b},
            "cancelled_unfilled_a": cancelled_unfilled_a, "order_a": order_a, "order_b": order_b,
        }

    def execute_signal(
        self,
        signal: Dict[str, Any],
        dry_run: bool = False,
        effective_notional_usdt: Optional[float] = None,
    ) -> Dict[str, Any]:
        leg_a, leg_b = signal["legs"]["leg_a"], signal["legs"]["leg_b"]
        notional = float(effective_notional_usdt if effective_notional_usdt is not None else signal["target_notional_usdt"])
        sym_a = leg_a.get("canon_symbol") or leg_a["raw_symbol"]
        sym_b = leg_b.get("canon_symbol") or leg_b["raw_symbol"]
        gr_a, gr_b = self.get_guardrail(leg_a["exchange"], sym_a), self.get_guardrail(leg_b["exchange"], sym_b)
        side_a, side_b = action_to_side(leg_a["action"]), action_to_side(leg_b["action"])
        if side_a == side_b:
            raise ValueError("Delta-neutral route requires opposite sides on leg_a and leg_b")
        if not dry_run:
            cred_rej = self._check_both_legs_credentials(signal["signal_id"], leg_a["exchange"], leg_b["exchange"])
            if cred_rej:
                return cred_rej

        price_a = round_price(float(leg_a["vwap_price"]), gr_a["tick_size"], side_a)
        price_b = round_price(float(leg_b["vwap_price"]), gr_b["tick_size"], side_b)
        try:
            qty = compute_1to1_qty(notional, price_a, price_b, gr_a, gr_b)
        except ValueError as exc:
            return {"status": "REJECTED", "reason": "canary_below_min_lot", "detail": str(exc), "signal_id": signal["signal_id"]}

        if dry_run:
            return self._record_dry_run(signal, notional, qty, leg_a, leg_b, sym_a, sym_b, side_a, side_b, price_a, price_b)

        bal_rej = self._check_both_legs_balances(signal["signal_id"], leg_a["exchange"], sym_a, qty * price_a, leg_b["exchange"], sym_b, qty * price_b)
        if bal_rej:
            return bal_rej
        return self._execute_live_legs(signal, leg_a, leg_b, sym_a, sym_b, side_a, side_b, price_a, price_b, qty, gr_a["step_size"], gr_b["step_size"])

    def _record_dry_run(
        self, signal: Dict[str, Any], notional: float, qty: float,
        leg_a: Dict[str, Any], leg_b: Dict[str, Any], sym_a: str, sym_b: str,
        side_a: str, side_b: str, price_a: float, price_b: float,
    ) -> Dict[str, Any]:
        record = {
            "status": "DRY_RUN_Simulated",
            "signal_id": signal["signal_id"],
            "profile_id": signal["profile_id"],
            "base_asset": signal["base_asset"],
            "effective_notional_usdt": notional,
            "qty": qty,
            "leg_a": {"exchange": leg_a["exchange"], "symbol": sym_a, "side": side_a, "price": price_a, "qty": qty},
            "leg_b": {"exchange": leg_b["exchange"], "symbol": sym_b, "side": side_b, "price": price_b, "qty": qty},
            "timestamp_ms": int(time.time() * 1000),
        }
        self.dry_run_log.append(record)
        return record

    def _handle_unhedged_leg_a(
        self, signal: Dict[str, Any], client_a: Any, sym_a: str, side_a: str, ex_a: str,
        qty: float, filled_a: float, filled_b: float, unhedged_a: float,
        cancelled_unfilled_a: bool, last_error: Optional[str],
    ) -> Dict[str, Any]:
        leg_b = signal["legs"]["leg_b"]
        ex_b = leg_b["exchange"]
        sym_b = leg_b.get("canon_symbol") or leg_b["raw_symbol"]
        unwind_order, unwind_filled, unwind_status, unwind_verified, unwind_error = self._attempt_emergency_unwind(
            ex_a, client_a, sym_a, side_a, unhedged_a,
            expected_remaining_qty=filled_b,
        )
        if filled_a < qty - 1e-10 and not cancelled_unfilled_a:
            unwind_verified = False
            unwind_error = unwind_error or "leg_a_unfilled_remainder_not_confirmed_cancelled"
        if self.notifier:
            reason = html.escape((unwind_error or last_error or "order returned without full fill")[:250])
            self.notifier(
                f"[ALERT] Emergency unwind: {sym_a} ({ex_a}); hedge failed on "
                f"{sym_b} ({ex_b}); filled={filled_b}/{filled_a}; "
                f"unhedged={unhedged_a}; unwind_filled={unwind_filled}; "
                f"verified={unwind_verified}; reason={reason}"
            )
        matched_qty = min(filled_a, filled_b)
        if unwind_verified and matched_qty > 1e-10:
            status = "FILLED_1TO1" if matched_qty >= qty - 1e-10 else "PARTIAL_FILLED_1TO1"
            leg_a_open = {**signal["legs"]["leg_a"], "qty": matched_qty}
            leg_b_open = {**signal["legs"]["leg_b"], "qty": matched_qty}
            open_qty = matched_qty
        elif unwind_verified:
            status = "EMERGENCY_UNWOUND"
            leg_a_open = {**signal["legs"]["leg_a"], "qty": 0.0}
            leg_b_open = {**signal["legs"]["leg_b"], "qty": 0.0}
            open_qty = 0.0
        else:
            status = "EMERGENCY_UNWIND_UNVERIFIED"
            leg_a_open = {**signal["legs"]["leg_a"], "qty": filled_a}
            leg_b_open = {**signal["legs"]["leg_b"], "qty": filled_b}
            open_qty = max(filled_a, filled_b)
        return {
            "status": status,
            "signal_id": signal["signal_id"],
            "qty_requested": qty,
            "qty": open_qty,
            "matched_qty": matched_qty,
            "qty_filled_a": filled_a,
            "qty_filled_b": filled_b,
            "unwound_qty_a": unwind_filled,
            "unwind_verified": unwind_verified,
            "unwind_order_status": unwind_status,
            "unwind_error": unwind_error,
            "cancelled_unfilled_a": cancelled_unfilled_a,
            "unwind_order": unwind_order,
            "leg_a": leg_a_open,
            "leg_b": leg_b_open,
            "opened_at_ms": int(time.time() * 1000) if open_qty > 0 else None,
            "effective_notional_usdt": open_qty * min(
                float(signal["legs"]["leg_a"].get("vwap_price") or 0),
                float(signal["legs"]["leg_b"].get("vwap_price") or 0),
            ),
            "leg_b_exchange": ex_b,
            "leg_b_symbol": sym_b,
            "error": last_error,
        }

    def _attempt_emergency_unwind(
        self, exchange: str, client: Any, symbol: str, original_side: str, qty: float,
        expected_remaining_qty: float = 0.0,
    ) -> tuple[Optional[Dict[str, Any]], float, str, bool, Optional[str]]:
        try:
            order = self._emergency_unwind(exchange, client, symbol, original_side, qty)
            order_amount, contract_size = self._to_order_amount(exchange, symbol, qty)
            filled, status = self._resolve_filled_base(client, symbol, order, order_amount, contract_size)
            if filled + 1e-12 < qty:
                return order, filled, f"{status};close_fill_incomplete", False, None
            actual_qty, issue = self._exchange_leg_qty(
                {"exchange": exchange, "symbol": symbol}, symbol
            )
            if actual_qty is None:
                return order, filled, f"{status};position_unverified", False, issue or "exchange position unavailable"
            tolerance = max(1e-10, abs(expected_remaining_qty) * 1e-6)
            if abs(actual_qty - expected_remaining_qty) > tolerance:
                return order, filled, (
                    f"{status};residual_position={actual_qty};"
                    f"expected_remaining={expected_remaining_qty}"
                ), False, None
            return order, filled, f"{status};residual_verified={actual_qty}", True, None
        except Exception as exc:
            logger.exception("Emergency unwind failed on %s (%s)", exchange, symbol)
            return None, 0.0, "unwind_error", False, str(exc)

    def _handle_unhedged_leg_b(
        self, signal: Dict[str, Any], client_b: Any, sym_b: str, side_b: str, ex_b: str,
        qty: float, filled_a: float, filled_b: float, overfilled_b: float,
        cancelled_unfilled_a: bool, last_error: Optional[str],
    ) -> Dict[str, Any]:
        leg_a = signal["legs"]["leg_a"]
        ex_a = leg_a["exchange"]
        sym_a = leg_a.get("canon_symbol") or leg_a["raw_symbol"]
        unwind_order, unwind_filled, unwind_status, verified, unwind_error = self._attempt_emergency_unwind(
            ex_b, client_b, sym_b, side_b, overfilled_b,
            expected_remaining_qty=filled_a,
        )
        if filled_a < qty - 1e-10 and not cancelled_unfilled_a:
            verified = False
            unwind_error = unwind_error or "leg_a_unfilled_remainder_not_confirmed_cancelled"
        if self.notifier:
            reason = html.escape((unwind_error or last_error or "leg B overfilled")[:250])
            self.notifier(
                f"[ALERT] Leg B overfill: {sym_b} ({ex_b}); matched={filled_a}; "
                f"filled_b={filled_b}; excess={overfilled_b}; "
                f"unwind_filled={unwind_filled}; verified={verified}; reason={reason}"
            )
        matched_qty = min(filled_a, filled_b)
        if verified and matched_qty > 1e-10:
            status = "FILLED_1TO1" if matched_qty >= qty - 1e-10 else "PARTIAL_FILLED_1TO1"
            leg_a_open = {**signal["legs"]["leg_a"], "qty": matched_qty}
            leg_b_open = {**signal["legs"]["leg_b"], "qty": matched_qty}
            open_qty = matched_qty
        elif verified:
            status = "EMERGENCY_UNWOUND"
            leg_a_open = {**signal["legs"]["leg_a"], "qty": 0.0}
            leg_b_open = {**signal["legs"]["leg_b"], "qty": 0.0}
            open_qty = 0.0
        else:
            status = "EMERGENCY_UNWIND_UNVERIFIED"
            leg_a_open = {**signal["legs"]["leg_a"], "qty": filled_a}
            leg_b_open = {**signal["legs"]["leg_b"], "qty": filled_b}
            open_qty = max(filled_a, filled_b)
        return {
            "status": status,
            "signal_id": signal["signal_id"],
            "qty_requested": qty,
            "qty": open_qty,
            "matched_qty": matched_qty,
            "qty_filled_a": filled_a,
            "qty_filled_b": filled_b,
            "overfilled_qty_b": overfilled_b,
            "unwound_qty_b": unwind_filled,
            "unwind_verified": verified,
            "unwind_order": unwind_order,
            "unwind_order_status": unwind_status,
            "unwind_error": unwind_error,
            "cancelled_unfilled_a": cancelled_unfilled_a,
            "leg_a": leg_a_open,
            "leg_b": leg_b_open,
            "opened_at_ms": int(time.time() * 1000) if open_qty > 0 else None,
            "effective_notional_usdt": open_qty * min(
                float(signal["legs"]["leg_a"].get("vwap_price") or 0),
                float(signal["legs"]["leg_b"].get("vwap_price") or 0),
            ),
            "leg_a_exchange": ex_a,
            "leg_a_symbol": sym_a,
            "error": last_error,
        }

    def _emergency_unwind(self, exchange: str, client: Any, symbol: str, original_side: str, qty: float) -> Dict[str, Any]:
        close_side = opposite_side(original_side)
        logger.error("Emergency market unwind: %s %s qty=%s", close_side, symbol, qty)
        return self._create_close_order(exchange, client, symbol, close_side, qty)
