"""Realized PnL resolution for closed delta-neutral positions (price-only, auditable)."""

import logging
import math
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

BUY_ACTIONS = {"BUY", "BUY_LONG", "BUY_SPOT", "LONG"}
SELL_ACTIONS = {"SELL", "SELL_SHORT", "SELL_SPOT", "SHORT"}
QTY_EPSILON = 1e-10


def _positive(value: Any) -> Optional[float]:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed > 0 else None


def _non_negative(value: Any) -> Optional[float]:
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) and parsed >= 0 else None


def _normalize_timestamp_ms(val: Any) -> Optional[int]:
    """Parse, validate, and convert timestamp to integer milliseconds; rejects non-finite/negative/NaN."""
    if val is None:
        return None
    try:
        f = float(val)
        if math.isfinite(f) and f > 0.0 and not math.isnan(f):
            return int(f)
        return None
    except (TypeError, ValueError, OverflowError):
        return None


def _is_valid_timestamp_ms(val: Any) -> bool:
    return _normalize_timestamp_ms(val) is not None


def resolve_direction(leg: Dict[str, Any]) -> Optional[float]:
    """Return +1 for long legs and -1 for short legs."""
    raw = str(leg.get("side") or leg.get("action") or "").upper()
    if raw in BUY_ACTIONS:
        return 1.0
    if raw in SELL_ACTIONS:
        return -1.0
    return None


def order_price(order: Optional[Dict[str, Any]]) -> Optional[float]:
    """Best available fill price inside a ccxt order payload."""
    if not isinstance(order, dict):
        return None
    for key in ("average", "price"):
        price = _positive(order.get(key))
        if price:
            return price
    filled = _positive(order.get("filled"))
    cost = _positive(order.get("cost"))
    if filled and cost:
        return cost / filled
    return None


def resolve_fill_price(
    client: Optional[Any], symbol: str, order: Optional[Dict[str, Any]]
) -> Optional[float]:
    """Resolve a fill price, falling back to fetch_order then the live ticker."""
    price = order_price(order)
    if price:
        return price
    order_id = (order or {}).get("id")
    if client is not None and order_id and hasattr(client, "fetch_order"):
        try:
            price = order_price(client.fetch_order(order_id, symbol))
            if price:
                return price
        except Exception as exc:
            logger.warning("fetch_order price fallback failed for %s (%s): %s", order_id, symbol, exc)
    if client is not None and hasattr(client, "fetch_ticker"):
        try:
            ticker = client.fetch_ticker(symbol) or {}
            return _positive(ticker.get("last") or ticker.get("close") or ticker.get("mark"))
        except Exception as exc:
            logger.warning("ticker price fallback failed for %s: %s", symbol, exc)
    return None


def leg_entry_price(leg: Dict[str, Any]) -> Optional[float]:
    for key in ("entry_avg_price", "price", "vwap_price"):
        price = _positive(leg.get(key))
        if price:
            return price
    return None


def _convert_fee_to_usdt(
    cost: Optional[float],
    currency: Optional[str],
    fill_price: Optional[float] = None,
    symbol: Optional[str] = None,
) -> Optional[float]:
    if cost is None:
        return None
    cur = str(currency or "USDT").upper()
    if cur in ("USDT", "USD", "USDC"):
        return cost
    base = symbol.split("/")[0].upper() if symbol and "/" in symbol else None
    if base and cur == base and fill_price and fill_price > 0:
        return cost * fill_price
    logger.warning("Unconvertible fee currency '%s' (cost=%s); cannot assume USDT", cur, cost)
    return None


def order_fee_usdt(
    order: Optional[Dict[str, Any]],
    fill_price: Optional[float] = None,
    symbol: Optional[str] = None,
) -> Optional[float]:
    """Extract a fee; return None when the order payload does not establish one."""
    if not isinstance(order, dict):
        return None
    price = fill_price or order_price(order)
    sym = symbol or order.get("symbol")
    fee = order.get("fee")
    if isinstance(fee, dict):
        cost = _non_negative(fee.get("cost"))
        cur = fee.get("currency")
        converted = _convert_fee_to_usdt(cost, cur, price, sym)
        if converted is not None:
            return converted
    total = 0.0
    found = False
    for entry in order.get("fees") or []:
        if isinstance(entry, dict):
            entry_cost = _non_negative(entry.get("cost"))
            entry_cur = entry.get("currency")
            converted = _convert_fee_to_usdt(entry_cost, entry_cur, price, sym)
            if converted is not None:
                found = True
                total += converted
    return total if found else None


DEFAULT_TAKER_FEE_RATES: Dict[str, Any] = {
    "okx": {"spot": 0.0008, "perp": 0.0005},
    "bybit": {"spot": 0.0010, "perp": 0.00055},
    "mexc": {"spot": 0.0005, "perp": 0.0008},
    "default": {"spot": 0.0010, "perp": 0.0006},
}


def is_spot_leg(leg: Dict[str, Any]) -> bool:
    """Return True if leg is definitely Spot market, False if Perpetual/Futures/Ambiguous."""
    mt = str(leg.get("market_type") or "").lower()
    if mt in ("spot",):
        return True
    if mt in ("linear_perpetual", "linear_perp", "perp", "swap", "futures"):
        return False
    sym = str(leg.get("symbol") or leg.get("canon_symbol") or leg.get("raw_symbol") or "")
    if any(suffix in sym for suffix in (":USDT", "-SWAP", "_PERP", "SWAP", ":")):
        return False
    if "/" in sym:
        # e.g. BTC/USDT without colon or perp keyword
        return True
    # Ambiguous symbol: do not assume spot; treat conservatively as non-spot
    return False


def get_taker_fee_rate(leg: Dict[str, Any], fee_rates: Optional[Dict[str, Any]] = None) -> float:
    """
    Resolve taker fee rate for a leg following priority:
    1. Direct per-leg 'taker_fee_rate' override.
    2. Account fee_rates passed in.
    3. DEFAULT_TAKER_FEE_RATES for exchange and Spot vs Perpetual market type.
    """
    if leg.get("taker_fee_rate") is not None:
        try:
            val = float(leg["taker_fee_rate"])
            if math.isfinite(val) and val >= 0:
                return val
        except (TypeError, ValueError):
            pass

    rates = dict(DEFAULT_TAKER_FEE_RATES)
    if fee_rates:
        rates.update(fee_rates)
    ex_name = str(leg.get("exchange", "")).lower()
    ex_rate = rates.get(ex_name, rates.get("default", {"spot": 0.0010, "perp": 0.0006}))
    if isinstance(ex_rate, (int, float)):
        return float(ex_rate)
    market = "spot" if is_spot_leg(leg) else "perp"
    return float(ex_rate.get(market, ex_rate.get("perp", 0.0006)))


def leg_closed_qty(position: Dict[str, Any], unwind: Dict[str, Any], suffix: str) -> float:
    """Return exchange-confirmed base quantity closed for this leg.

    Never substitute the original position quantity: doing so fabricates realized
    PnL when close-fill metadata is absent or a close only partially filled.
    An already-flat leg has an explicit zero close quantity.
    """
    key = f"closed_qty_{suffix}"
    if key not in unwind or unwind.get(key) is None:
        return 0.0
    qty = _non_negative(unwind.get(key))
    if qty is None:
        return 0.0
    return qty


def _leg_pnl(
    leg: Dict[str, Any],
    order: Optional[Dict[str, Any]],
    qty: float,
    fee_rates: Optional[Dict[str, float]] = None,
    fallback_estimated_fees: bool = False,
) -> tuple[Optional[float], Optional[float], Optional[float], Optional[float], Optional[float], Optional[float], str, str, str]:
    taker_fee_rate = get_taker_fee_rate(leg, fee_rates=fee_rates)

    direction = resolve_direction(leg)
    entry = leg_entry_price(leg)
    exit_price = order_price(order)
    order_status = str((order or {}).get("status") or "").lower()

    if order_status == "already_flat":
        return 0.0, entry, exit_price, 0.0, 0.0, 0.0, "actual", "actual", "actual"

    # 1. Resolve Exit Fee (exact from order, fallback to estimated taker fee if enabled)
    exit_fee = order_fee_usdt(order, fill_price=exit_price, symbol=leg.get("symbol"))
    exit_fee_source = "actual" if exit_fee is not None else "missing"
    if exit_fee is None and fallback_estimated_fees and exit_price is not None and qty > QTY_EPSILON:
        exit_fee = exit_price * qty * taker_fee_rate
        exit_fee_source = "estimated"

    # 2. Resolve Entry Fee (exact from leg, fallback to estimated taker fee if enabled)
    entry_fee_value = _non_negative(leg.get("entry_fee_usdt"))
    if entry_fee_value is None and "entry_fee" in leg:
        entry_fee_value = _convert_fee_to_usdt(
            _non_negative(leg.get("entry_fee")),
            leg.get("entry_fee_currency"),
            entry,
            leg.get("symbol"),
        )
    entry_fee_source = "actual" if entry_fee_value is not None else "missing"
    if entry_fee_value is None and fallback_estimated_fees and entry is not None and qty > QTY_EPSILON:
        entry_fee_value = entry * qty * taker_fee_rate
        entry_fee_source = "estimated"

    # Combined leg fee and source
    if entry_fee_value is not None and exit_fee is not None:
        fee = entry_fee_value + exit_fee
        if entry_fee_source == "actual" and exit_fee_source == "actual":
            leg_fee_source = "actual"
        else:
            leg_fee_source = "estimated"
    elif fallback_estimated_fees and (entry_fee_value is not None or exit_fee is not None):
        fee = (entry_fee_value or 0.0) + (exit_fee or 0.0)
        leg_fee_source = "estimated"
    else:
        fee = None
        leg_fee_source = "missing"

    if direction is None or entry is None or exit_price is None or qty <= QTY_EPSILON:
        return None, entry, exit_price, fee, entry_fee_value, exit_fee, leg_fee_source, entry_fee_source, exit_fee_source

    gross_pnl = (exit_price - entry) * qty * direction
    return gross_pnl, entry, exit_price, fee, entry_fee_value, exit_fee, leg_fee_source, entry_fee_source, exit_fee_source



def compute_realized_pnl(
    position: Dict[str, Any],
    unwind: Dict[str, Any],
    fee_rates: Optional[Dict[str, float]] = None,
    fallback_estimated_fees: bool = False,
) -> Dict[str, Any]:
    """
    Compute gross realized price PnL plus fee total and net PnL from verified closes.

    Returns a summary dict with verified/estimated/incomplete pnl_status according to Gate 1.
    """
    funding_usdt, funding_data_available, funding_source = resolve_funding_usdt(unwind)
    legs, gross, priced_legs, fees, fee_data_available, entry_fees, exit_fees, fee_status = resolve_leg_pnl(
        position, unwind, fee_rates=fee_rates, fallback_estimated_fees=fallback_estimated_fees
    )
    realized = gross if priced_legs else None
    close_verified = unwind.get("verified_flat") is True
    net = compute_net_pnl(realized, fees, funding_usdt, fee_data_available, funding_data_available)
    if not close_verified:
        net = None
    pnl_status = determine_pnl_status(
        priced_legs, fee_status, funding_data_available, funding_source, close_verified=close_verified
    )

    fee_src_a = legs.get("leg_a", {}).get("fee_source", "missing")
    fee_src_b = legs.get("leg_b", {}).get("fee_source", "missing")

    return {
        "realized_pnl_usdt": realized,
        "fees_usdt": fees if fee_data_available else None,
        "entry_fees_usdt": entry_fees if fee_data_available else None,
        "exit_fees_usdt": exit_fees if fee_data_available else None,
        "funding_usdt": funding_usdt if funding_data_available else None,
        "net_pnl_usdt": net,
        "pnl_status": pnl_status,
        "fee_status": fee_status,
        "fee_source_a": fee_src_a,
        "fee_source_b": fee_src_b,
        "funding_source": funding_source if funding_data_available else "missing",
        "legs": legs,
    }


def resolve_funding_usdt(unwind: Dict[str, Any]) -> tuple[Optional[float], bool, str]:
    if "funding_usdt" not in unwind or unwind.get("funding_usdt") is None:
        return None, False, "missing"
    try:
        funding_usdt = float(unwind.get("funding_usdt"))
    except (TypeError, ValueError, OverflowError):
        return None, False, "missing"
    if not math.isfinite(funding_usdt):
        return None, False, "missing"
    funding_source = str(unwind.get("funding_source") or "settlement")
    return funding_usdt, True, funding_source


def resolve_leg_pnl(
    position: Dict[str, Any],
    unwind: Dict[str, Any],
    fee_rates: Optional[Dict[str, float]] = None,
    fallback_estimated_fees: bool = False,
) -> tuple[Dict[str, Any], float, int, float, bool, float, float, str]:
    gross = 0.0
    fees = 0.0
    entry_fees_total = 0.0
    exit_fees_total = 0.0
    priced_legs = 0
    fee_data_available = True
    any_estimated_fee = False
    legs: Dict[str, Any] = {}
    for leg_key, order_key, suffix in (("leg_a", "order_a", "a"), ("leg_b", "order_b", "b")):
        leg = position.get(leg_key) or {}
        order = unwind.get(order_key)
        qty = leg_closed_qty(position, unwind, suffix)
        res = _leg_pnl(
            leg, order, qty, fee_rates=fee_rates, fallback_estimated_fees=fallback_estimated_fees
        )
        leg_pnl, entry, exit_price, fee, entry_fee, exit_fee, leg_fee_src, entry_src, exit_src = res
        if fee is None or leg_fee_src == "missing":
            fee_data_available = False
        else:
            fees += fee
            entry_fees_total += (entry_fee or 0.0)
            exit_fees_total += (exit_fee or 0.0)
        if leg_fee_src == "estimated":
            any_estimated_fee = True
        if leg_pnl is not None:
            gross += leg_pnl
            priced_legs += 1
        legs[leg_key] = {
            "qty": qty,
            "entry_price": entry,
            "exit_price": exit_price,
            "realized_pnl_usdt": leg_pnl,
            "fee_usdt": fee,
            "entry_fee_usdt": entry_fee,
            "exit_fee_usdt": exit_fee,
            "fee_source": leg_fee_src,
            "entry_fee_source": entry_src,
            "exit_fee_source": exit_src,
        }

    overall_fee_status = "verified" if (fee_data_available and not any_estimated_fee) else ("estimated" if fee_data_available else "unavailable")

    # Asymmetric quantity validation for delta-neutral arbitrage
    qty_a = legs.get("leg_a", {}).get("qty", 0.0)
    qty_b = legs.get("leg_b", {}).get("qty", 0.0)
    if priced_legs == 2 and abs(qty_a - qty_b) > QTY_EPSILON:
        logger.warning(
            "Closed position legs had asymmetric quantities: leg_a=%.6f, leg_b=%.6f (drift=%.6f)",
            qty_a, qty_b, abs(qty_a - qty_b)
        )

    return legs, gross, priced_legs, fees, fee_data_available, entry_fees_total, exit_fees_total, overall_fee_status


def compute_net_pnl(
    realized: Optional[float],
    fees: float,
    funding_usdt: Optional[float],
    fee_available: bool,
    funding_available: bool,
) -> Optional[float]:
    if realized is None or not fee_available or not funding_available:
        return None
    return realized - fees + float(funding_usdt or 0.0)


def determine_pnl_status(
    priced_legs: int,
    fee_status: str,
    funding_available: bool,
    funding_source: str = "settlement",
    close_verified: bool = False,
) -> str:
    """
    Gate 1 PnL status classifier:
    - 'verified': exactly 2 priced legs, actual exchange fees, confirmed funding settlement
    - 'estimated': 2 priced legs, but fee or funding is estimated
    - 'incomplete': missing legs, missing fee, or missing funding
    """
    if not close_verified or priced_legs < 2:
        return "incomplete"
    if fee_status == "unavailable" or not funding_available or funding_source == "missing":
        return "incomplete"
    if fee_status == "verified" and funding_source in ("settlement", "settlement_history"):
        return "verified"
    if fee_status in ("verified", "estimated") and funding_source in ("settlement", "settlement_history", "estimated"):
        return "estimated"
    return "incomplete"


def estimate_price_pnl(position: Dict[str, Any], prices: Dict[str, float]) -> Optional[float]:
    """Gross price PnL if both legs were closed now at the supplied mark prices."""
    if not prices:
        return None
    total = 0.0
    priced = 0
    for leg_key in ("leg_a", "leg_b"):
        leg = position.get(leg_key) or {}
        direction = resolve_direction(leg)
        entry = leg_entry_price(leg)
        mark = _positive(prices.get(leg_key))
        qty = _positive(leg.get("qty")) or _positive(position.get("qty")) or 0.0
        if direction is None or entry is None or mark is None or qty <= QTY_EPSILON:
            continue
        total += (mark - entry) * qty * direction
        priced += 1
    return total if priced == 2 else None


def parse_interval_hours(val: Any, default: int = 8) -> int:
    """Parse interval string or number into integer hours (e.g., '4h' -> 4, '8' -> 8)."""
    if val is None:
        return default
    if isinstance(val, (int, float)):
        return max(1, int(val))
    s = str(val).strip().lower()
    if s.endswith("h"):
        s = s[:-1]
    try:
        return max(1, int(float(s)))
    except (ValueError, TypeError):
        return default


_FUNDING_HISTORY_CACHE: Dict[str, tuple[float, float]] = {}
MAX_FUNDING_CACHE_ENTRIES = 500
FUNDING_CACHE_TTL_MS = 300_000


def _get_funding_cache(key: str, curr_ms: int) -> Optional[float]:
    cached = _FUNDING_HISTORY_CACHE.get(key)
    if cached is not None and (curr_ms - cached[1]) < FUNDING_CACHE_TTL_MS:
        return cached[0]
    return None


def _set_funding_cache(key: str, val: float, curr_ms: int) -> None:
    if len(_FUNDING_HISTORY_CACHE) >= MAX_FUNDING_CACHE_ENTRIES:
        expired_keys = [k for k, v in _FUNDING_HISTORY_CACHE.items() if (curr_ms - v[1]) >= FUNDING_CACHE_TTL_MS]
        for k in expired_keys:
            del _FUNDING_HISTORY_CACHE[k]
        if len(_FUNDING_HISTORY_CACHE) >= MAX_FUNDING_CACHE_ENTRIES:
            oldest_key = min(_FUNDING_HISTORY_CACHE.keys(), key=lambda k: _FUNDING_HISTORY_CACHE[k][1])
            del _FUNDING_HISTORY_CACHE[oldest_key]
    _FUNDING_HISTORY_CACHE[key] = (val, curr_ms)


def _clear_funding_cache() -> None:
    """Clear in-memory funding cache (used in testing and explicit cache resets)."""
    _FUNDING_HISTORY_CACHE.clear()


DISALLOWED_LEDGER_TYPES = {
    "trade", "transfer", "deposit", "withdraw", "withdrawal", "liquidation", "delivery", "convert"
}


def resolve_canonical_settlement_type(
    ex_name: str, item: Dict[str, Any], info: Dict[str, Any]
) -> Optional[str]:
    """
    Exhaustively resolves the canonical settlement type ('funding' or 'settlement')
    for a record returned by fetch_funding_history per exchange without loose substring matching.
    Returns 'funding' or 'settlement' if verified, otherwise None.
    """
    ex = ex_name.lower().strip()
    raw_item_type = item.get("type")
    norm_item_type = str(raw_item_type).strip().lower() if raw_item_type is not None else None

    # Explicit blacklist: reject non-settlement categories immediately
    if norm_item_type and norm_item_type in DISALLOWED_LEDGER_TYPES:
        return None

    # If raw_item_type is explicitly provided, it MUST be an exact valid settlement type
    if norm_item_type is not None:
        if ex == "okx" and norm_item_type in ("8", "funding", "settlement"):
            return "funding"
        elif norm_item_type in ("funding", "settlement"):
            return "funding"
        else:
            # Explicit unrecognized type (e.g. "not_funding_adjustment", "fee", "trade")
            return None

    # When raw_item_type is NOT explicitly provided in item:
    # Verify from exchange payload info or contract endpoint
    if ex == "okx":
        okx_type = str(info.get("type", "")).strip()
        if okx_type == "8" or not info:
            return "funding"
        return None

    elif ex == "bybit":
        bybit_exec_type = str(info.get("execType", "")).strip().lower()
        if bybit_exec_type in ("funding", "settlement") or not info:
            return "funding"
        return None

    elif ex == "mexc":
        # MEXC fetch_funding_history endpoint exclusively queries contract funding settlements
        return "funding"

    else:
        # Default / other: if no type and no info, assume funding from fetch_funding_history
        return "funding"


EXCHANGE_SETTLEMENT_TOLERANCE_MS: Dict[str, int] = {
    "okx": 600_000,     # 10 minutes (OKX settlements occur at :00:00 UTC, ledger bills appear within seconds)
    "bybit": 600_000,   # 10 minutes (Bybit settlements occur at :00:00 UTC, transaction logs appear within seconds)
    "mexc": 900_000,    # 15 minutes (MEXC occasionally exhibits ledger indexing delay up to 10-12m)
}
DEFAULT_SETTLEMENT_TOLERANCE_MS = 600_000  # 10 minutes default


def get_expected_settlement_boundaries(
    opened_at_ms: int,
    closed_at_ms: int,
    interval_hours: int = 8,
    offset_ms: int = 0,
) -> List[int]:
    """
    Return the sorted list of expected exchange settlement schedule timestamps
    falling strictly within the position holding window (opened_at_ms, closed_at_ms].

    Settlements occur at k * interval_ms + offset_ms (e.g. 00:00, 08:00, 16:00 UTC for 8-hour intervals, offset=0).
    """
    if opened_at_ms <= 0 or closed_at_ms <= opened_at_ms:
        return []
    interval_ms = max(1, interval_hours) * 3600_000
    first_k = math.floor((opened_at_ms - offset_ms) / interval_ms) + 1
    last_k = math.floor((closed_at_ms - offset_ms) / interval_ms)
    boundaries = []
    for k in range(first_k, last_k + 1):
        ts = k * interval_ms + offset_ms
        if opened_at_ms < ts <= closed_at_ms:
            boundaries.append(ts)
    return boundaries


def count_expected_settlements(
    opened_at_ms: int,
    closed_at_ms: int,
    interval_hours: int = 8,
    offset_ms: int = 0,
) -> int:
    """
    Calculate the number of exchange funding settlement schedule timestamps
    falling strictly within the position holding window (opened_at_ms, closed_at_ms].
    """
    return len(get_expected_settlement_boundaries(opened_at_ms, closed_at_ms, interval_hours=interval_hours, offset_ms=offset_ms))


def get_real_leg_funding(
    exchange_client: Any,
    ex_name: str,
    symbol: str,
    opened_at_ms: int,
    curr_ms: int,
    closed_at_ms: Optional[int] = None,
    interval_hours: int = 8,
    offset_ms: int = 0,
) -> Optional[float]:
    """
    Fetch real funding settlement total from exchange history, with bounded in-memory caching,
    exchange-calibrated tolerance, semantic deduplication, and boundary mapping.
    """
    if not exchange_client or not hasattr(exchange_client, "fetch_funding_history") or opened_at_ms <= 0:
        return None
    end_ms = closed_at_ms or curr_ms
    cache_key = f"{ex_name}:{symbol}:{opened_at_ms}:{end_ms // 60_000}"
    cached = _get_funding_cache(cache_key, curr_ms)
    if cached is not None:
        return cached

    expected_boundaries = get_expected_settlement_boundaries(
        opened_at_ms, end_ms, interval_hours=interval_hours, offset_ms=offset_ms
    )
    expected_count = len(expected_boundaries)

    interval_ms = max(1, interval_hours) * 3600_000
    base_tolerance = EXCHANGE_SETTLEMENT_TOLERANCE_MS.get(ex_name.lower(), DEFAULT_SETTLEMENT_TOLERANCE_MS)
    # Tolerance is tightly bounded: between 5 minutes and 15 minutes, never exceeding half the interval
    tolerance_ms = max(300_000, min(base_tolerance, interval_ms // 2, 900_000))

    try:
        try:
            history = exchange_client.fetch_funding_history(symbol, since=opened_at_ms, limit=50)
        except TypeError:
            history = exchange_client.fetch_funding_history(symbol, since=opened_at_ms)

        if isinstance(history, list):
            # Map records exclusively to their closest expected boundary
            boundary_records: Dict[int, List[Dict[str, Any]]] = {b: [] for b in expected_boundaries}
            unmapped_records: List[float] = []

            for item in history:
                if not isinstance(item, dict):
                    continue

                # 1. Unified timestamp normalization for primary item['timestamp']
                ts = _normalize_timestamp_ms(item.get("timestamp"))

                # Fallback to exchange-specific raw fields if primary missing
                info = item.get("info") if isinstance(item.get("info"), dict) else {}
                if ts is None:
                    for k in ("ts", "settleTime", "fundingTime", "time", "transactionTime"):
                        ts = _normalize_timestamp_ms(info.get(k))
                        if ts is not None:
                            break

                if ts is None:
                    continue
                int_ts = ts
                if int_ts <= opened_at_ms or (end_ms and int_ts > end_ms):
                    continue

                amt = item.get("amount")
                if amt is None:
                    continue
                try:
                    parsed_amt = float(amt)
                    if not math.isfinite(parsed_amt):
                        continue
                except (TypeError, ValueError):
                    continue

                # Resolve canonical settlement type strictly per exchange
                canonical_type = resolve_canonical_settlement_type(ex_name, item, info)
                if canonical_type is None:
                    logger.debug(
                        "Skipping non-settlement or unrecognized record %s on %s",
                        item.get("id"), ex_name
                    )
                    continue

                # Extract explicit settlement cycle timestamp if provided
                settle_ts = None
                for key in ("settleTime", "fundingTime", "settlementTime", "cycleTime"):
                    settle_ts = _normalize_timestamp_ms(info.get(key))
                    if settle_ts is not None:
                        break

                # Find closest expected boundary within exchange tolerance
                closest_boundary = None
                min_dist = float("inf")
                ref_ts = settle_ts if (settle_ts is not None and opened_at_ms < settle_ts <= (end_ms or settle_ts)) else int_ts
                for b_ts in expected_boundaries:
                    dist = abs(ref_ts - b_ts)
                    if dist <= tolerance_ms and dist < min_dist:
                        min_dist = dist
                        closest_boundary = b_ts

                if closest_boundary is not None:
                    rec_id = item.get("id") or info.get("billId") or info.get("tradeId") or info.get("transId")
                    boundary_records[closest_boundary].append({
                        "id": str(rec_id) if rec_id is not None else None,
                        "timestamp": int_ts,
                        "amount": parsed_amt,
                        "type": canonical_type,
                    })
                else:
                    unmapped_records.append(parsed_amt)

            if expected_count == 0:
                # Position holding window did not cross any scheduled settlement boundary.
                # Funding is strictly 0.0. Stray unmapped records are never summed.
                if unmapped_records:
                    logger.debug(
                        "Ignoring %d unmapped records for %s on %s when 0 settlements were expected",
                        len(unmapped_records), symbol, ex_name
                    )
                res = 0.0
            else:
                # Every expected boundary MUST have valid record(s) mapped to it
                boundary_totals: Dict[int, float] = {}
                is_incomplete = False

                for b_ts, recs in boundary_records.items():
                    if len(recs) == 0:
                        is_incomplete = True
                        break

                    # Step 1: Detect transaction ID duplicates, conflicts, and unkeyed ambiguity
                    seen_id_records: Dict[str, Dict[str, Any]] = {}
                    seen_unkeyed_fps: set[tuple[int, float, str]] = set()
                    unkeyed_recs: List[Dict[str, Any]] = []
                    deduped_recs: List[Dict[str, Any]] = []
                    conflict_detected = False

                    for r in recs:
                        rid = r["id"]
                        if rid is not None:
                            if rid in seen_id_records:
                                prev_r = seen_id_records[rid]
                                # Same ID with conflicting amount or type -> CONFLICT (fail-closed!)
                                if abs(prev_r["amount"] - r["amount"]) >= 1e-8 or prev_r["type"] != r["type"]:
                                    logger.warning(
                                        "Transaction ID conflict for ID %s at boundary %s on %s (%s): %s vs %s",
                                        rid, b_ts, ex_name, symbol, prev_r, r
                                    )
                                    conflict_detected = True
                                    break
                                # Exact duplicate ID with same amount and type -> safe to skip pagination redelivery
                                continue
                            seen_id_records[rid] = r
                            deduped_recs.append(r)
                        else:
                            # Unkeyed record (id is None)
                            fp = (r["timestamp"], round(r["amount"], 8), r["type"])
                            if fp in seen_unkeyed_fps:
                                # Duplicate unkeyed broadcast -> safe to skip
                                continue
                            seen_unkeyed_fps.add(fp)
                            unkeyed_recs.append(r)

                    if conflict_detected:
                        is_incomplete = True
                        break

                    # If multiple unkeyed records have conflicting amounts without transaction ID proof,
                    # we cannot verify they are distinct transactions -> fail-closed!
                    if len(unkeyed_recs) > 1:
                        logger.warning(
                            "Ambiguous multiple unkeyed funding records for boundary %s on %s (%s): %s",
                            b_ts, ex_name, symbol, [r["amount"] for r in unkeyed_recs]
                        )
                        is_incomplete = True
                        break

                    deduped_recs.extend(unkeyed_recs)

                    if len(deduped_recs) == 0:
                        is_incomplete = True
                        break

                    # Step 2: Sum all verified distinct transactions for this boundary
                    # (Distinct transaction IDs, e.g. multi-contract tranches or sub-components,
                    # are preserved and summed to form the true settlement total)
                    boundary_totals[b_ts] = sum(r["amount"] for r in deduped_recs)

                if is_incomplete:
                    res = None
                else:
                    res = sum(boundary_totals.values())


            if res is not None:
                _set_funding_cache(cache_key, res, curr_ms)
            return res
    except Exception as exc:
        logger.debug("fetch_funding_history failed for %s on %s: %s", symbol, ex_name, exc)
    return None


class PositionFundingResult(tuple):
    """Backwards-compatible tuple (funding_total, all_available) with funding_source attribute."""
    def __new__(cls, funding_total: Optional[float], all_available: bool, funding_source: str = "settlement"):
        return super().__new__(cls, (funding_total, all_available))

    def __init__(self, funding_total: Optional[float], all_available: bool, funding_source: str = "settlement"):
        self.funding_total = funding_total
        self.all_available = all_available
        self.funding_source = funding_source


def calculate_position_funding(
    position: Dict[str, Any],
    exchanges: Optional[Dict[str, Any]] = None,
    curr_ms: Optional[int] = None,
    closed_at_ms: Optional[int] = None,
) -> PositionFundingResult:
    """
    Calculate verified funding cash flow for an open or closed delta-neutral position.
    
    Guarantees that historical settlements from before the trade's opened_at_ms
    are strictly excluded.
    """
    opened_ms = int(position.get("opened_at_ms") or 0)
    now_ms = curr_ms or int(time.time() * 1000)
    end_ms = closed_at_ms or now_ms
    qty = _positive(position.get("qty")) or 0.0

    # P0 Bug Fix: If opened_at_ms is missing or <= 0, funding cannot be verified.
    has_perp = False
    for leg_key in ("leg_a", "leg_b"):
        leg = position.get(leg_key) or {}
        sym = str(leg.get("symbol") or leg.get("canon_symbol") or leg.get("raw_symbol") or "")
        if ":USDT" in sym or not is_spot_leg(leg):
            has_perp = True
            break

    if has_perp and opened_ms <= 0:
        return PositionFundingResult(None, False, "missing")

    funding_total = 0.0
    all_available = True
    any_estimated = False

    for leg_key in ("leg_a", "leg_b"):
        leg = position.get(leg_key) or {}
        symbol = str(leg.get("symbol") or leg.get("canon_symbol") or leg.get("raw_symbol") or "")
        if ":USDT" not in symbol and is_spot_leg(leg):
            continue
        ex_name = str(leg.get("exchange", "")).lower()
        direction = resolve_direction(leg)
        leg_qty = _positive(leg.get("qty")) or _positive(leg.get("entry_qty")) or qty

        try:
            interval_hours = max(parse_interval_hours(leg.get("interval_hours"), 8), 1)
        except (TypeError, ValueError, OverflowError):
            interval_hours = 8

        offset_ms = 0
        if leg.get("next_funding_time") is not None:
            try:
                offset_ms = int(leg["next_funding_time"]) % (interval_hours * 3600_000)
            except (TypeError, ValueError):
                pass

        real_funding = None
        if exchanges and ex_name in exchanges and opened_ms > 0:
            client = exchanges[ex_name]
            real_funding = get_real_leg_funding(
                client, ex_name, symbol, opened_ms, now_ms, closed_at_ms=end_ms, interval_hours=interval_hours, offset_ms=offset_ms
            )

        if real_funding is not None:
            funding_total += real_funding
        else:
            funding_rate = None
            if leg.get("current_funding_rate") is not None:
                try:
                    funding_rate = float(leg["current_funding_rate"])
                except (TypeError, ValueError):
                    pass
            if funding_rate is None and exchanges and ex_name in exchanges:
                client = exchanges[ex_name]
                if hasattr(client, "fetch_funding_rate"):
                    try:
                        fr_res = client.fetch_funding_rate(symbol)
                        if isinstance(fr_res, dict):
                            if fr_res.get("fundingRate") is not None:
                                funding_rate = float(fr_res["fundingRate"])
                            live_int = fr_res.get("interval") or fr_res.get("intervalHours")
                            if live_int:
                                interval_hours = max(parse_interval_hours(live_int, interval_hours), 1)
                            nft = fr_res.get("nextFundingTime") or fr_res.get("fundingTimestamp")
                            if nft:
                                offset_ms = int(nft) % (interval_hours * 3600_000)
                    except Exception as exc:
                        logger.debug("Failed to fetch funding rate for %s: %s", symbol, exc)

            expected_settlements = count_expected_settlements(
                opened_ms, end_ms, interval_hours=interval_hours, offset_ms=offset_ms
            )
            if expected_settlements == 0:
                leg_funding = 0.0
            elif funding_rate is not None and direction is not None:
                ref_price = leg_entry_price(leg) or 1.0
                cash_dir = -1.0 if direction == 1.0 else 1.0
                leg_funding = ref_price * leg_qty * funding_rate * cash_dir * max(expected_settlements, 0)
                any_estimated = True
            else:
                leg_funding = 0.0
                all_available = False
            funding_total += leg_funding

    if not all_available:
        source = "missing"
    elif any_estimated:
        source = "estimated"
    else:
        source = "settlement"

    return PositionFundingResult(funding_total if all_available else None, all_available, source)


def estimate_net_exit_pnl(
    position: Dict[str, Any],
    prices: Dict[str, float],
    exchanges: Optional[Dict[str, Any]] = None,
    default_fee_rates: Optional[Dict[str, float]] = None,
    now_ms: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Estimate net exit PnL for an open delta-neutral position.

    Includes:
    - Gross price PnL from entry prices to current mark prices for both legs.
    - Entry fees (exact if recorded >= 0, otherwise estimated from fee rates).
    - Exit fees (estimated from current mark prices and taker fee rates).
    - Funding cash flow (estimated based on elapsed settlement intervals and funding rates).

    Returns a dict with:
      gross_pnl_usdt: Optional[float]
      entry_fees_usdt: Optional[float]
      exit_fees_usdt: Optional[float]
      fees_usdt: Optional[float]
      funding_usdt: Optional[float]
      net_pnl_usdt: Optional[float]
      data_status: "complete" | "partial" | "unavailable"
      legs: Dict[str, Dict[str, Any]]
    """
    fee_rates = dict(DEFAULT_TAKER_FEE_RATES)
    if default_fee_rates:
        fee_rates.update(default_fee_rates)

    qty = _positive(position.get("qty"))
    if not prices or qty is None or qty <= QTY_EPSILON:
        return {
            "gross_pnl_usdt": None,
            "entry_fees_usdt": None,
            "exit_fees_usdt": None,
            "fees_usdt": None,
            "funding_usdt": None,
            "net_pnl_usdt": None,
            "data_status": "unavailable",
            "legs": {},
        }

    curr_ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    opened_ms = int(position.get("opened_at_ms") or 0)
    elapsed_ms = max(0, curr_ms - opened_ms) if opened_ms > 0 else 0

    gross_total = 0.0
    entry_fees_total = 0.0
    exit_fees_total = 0.0
    has_recorded_funding = position.get("funding_usdt") is not None
    funding_total = float(position["funding_usdt"]) if has_recorded_funding else 0.0
    all_funding_available = True
    any_funding_estimated = False
    all_entry_fees_exact = True
    priced_legs = 0
    legs_summary: Dict[str, Any] = {}

    for leg_key in ("leg_a", "leg_b"):
        leg = position.get(leg_key) or {}
        direction = resolve_direction(leg)
        entry_price = leg_entry_price(leg)
        symbol = str(leg.get("symbol") or leg.get("canon_symbol") or leg.get("raw_symbol") or "")
        mark_price = _positive(prices.get(leg_key))
        if mark_price is None and symbol:
            mark_price = _positive(prices.get(symbol))
        ex_name = str(leg.get("exchange", "")).lower()
        taker_fee_rate = get_taker_fee_rate(leg, fee_rates=default_fee_rates)

        leg_qty = _positive(leg.get("qty")) or _positive(leg.get("entry_qty")) or _positive(leg.get("filled")) or qty

        if direction is None or entry_price is None or mark_price is None or leg_qty <= QTY_EPSILON:
            legs_summary[leg_key] = {"status": "unpriced"}
            continue

        priced_legs += 1
        leg_gross = (mark_price - entry_price) * leg_qty * direction
        gross_total += leg_gross

        entry_fee_val = _non_negative(leg.get("entry_fee_usdt"))
        if entry_fee_val is None and "entry_fee" in leg:
            entry_fee_val = _convert_fee_to_usdt(
                _non_negative(leg.get("entry_fee")),
                leg.get("entry_fee_currency"),
                entry_price,
                symbol,
            )
        if entry_fee_val is not None:
            leg_entry_fee = entry_fee_val
        else:
            all_entry_fees_exact = False
            leg_entry_fee = entry_price * leg_qty * taker_fee_rate
        entry_fees_total += leg_entry_fee

        leg_exit_fee = mark_price * leg_qty * taker_fee_rate
        exit_fees_total += leg_exit_fee

        leg_funding = 0.0
        if not has_recorded_funding and (":USDT" in symbol or not is_spot_leg(leg)):
            try:
                interval_hours = max(parse_interval_hours(leg.get("interval_hours"), 8), 1)
            except (TypeError, ValueError, OverflowError):
                interval_hours = 8

            offset_ms = 0
            if leg.get("next_funding_time") is not None:
                try:
                    offset_ms = int(leg["next_funding_time"]) % (interval_hours * 3600_000)
                except (TypeError, ValueError):
                    pass

            real_funding = None
            if exchanges and ex_name in exchanges and opened_ms > 0:
                client = exchanges[ex_name]
                real_funding = get_real_leg_funding(
                    client, ex_name, symbol, opened_ms, curr_ms, interval_hours=interval_hours, offset_ms=offset_ms
                )

            if real_funding is not None:
                leg_funding = real_funding
            else:
                funding_rate = None
                if leg.get("current_funding_rate") is not None:
                    try:
                        funding_rate = float(leg["current_funding_rate"])
                    except (TypeError, ValueError):
                        pass
                if funding_rate is None and exchanges and ex_name in exchanges:
                    client = exchanges[ex_name]
                    if hasattr(client, "fetch_funding_rate"):
                        try:
                            fr_res = client.fetch_funding_rate(symbol)
                            if isinstance(fr_res, dict):
                                if fr_res.get("fundingRate") is not None:
                                    funding_rate = float(fr_res["fundingRate"])
                                live_int = fr_res.get("interval") or fr_res.get("intervalHours")
                                if live_int:
                                    interval_hours = max(parse_interval_hours(live_int, interval_hours), 1)
                                nft = fr_res.get("nextFundingTime") or fr_res.get("fundingTimestamp")
                                if nft:
                                    offset_ms = int(nft) % (interval_hours * 3600_000)
                        except Exception as exc:
                            logger.debug("Failed to fetch funding rate for %s: %s", symbol, exc)

                expected_settlements = count_expected_settlements(
                    opened_ms, curr_ms, interval_hours=interval_hours, offset_ms=offset_ms
                )
                if expected_settlements == 0:
                    leg_funding = 0.0
                elif funding_rate is not None:
                    cash_dir = -1.0 if direction == 1.0 else 1.0
                    leg_funding = mark_price * leg_qty * funding_rate * cash_dir * max(expected_settlements, 0)
                    any_funding_estimated = True
                else:
                    all_funding_available = False
            funding_total += leg_funding

        legs_summary[leg_key] = {
            "entry_price": entry_price,
            "mark_price": mark_price,
            "gross_pnl_usdt": leg_gross,
            "entry_fee_usdt": leg_entry_fee,
            "exit_fee_usdt": leg_exit_fee,
            "funding_usdt": leg_funding,
        }

    if priced_legs < 2:
        return {
            "gross_pnl_usdt": None,
            "entry_fees_usdt": None,
            "exit_fees_usdt": None,
            "fees_usdt": None,
            "funding_usdt": None,
            "net_pnl_usdt": None,
            "data_status": "unavailable",
            "pnl_status": "incomplete",
            "legs": legs_summary,
        }

    total_fees = entry_fees_total + exit_fees_total
    net_pnl = gross_total - total_fees + funding_total

    # Floating exit PnL status: Exit fees are ALWAYS estimated before closing.
    # Therefore, floating exit PnL is NEVER verified; it is estimated (or incomplete if missing data).
    if all_funding_available:
        status = "complete"
        pnl_status = "estimated"
    else:
        status = "partial"
        pnl_status = "incomplete"

    return {
        "gross_pnl_usdt": gross_total,
        "entry_fees_usdt": entry_fees_total,
        "exit_fees_usdt": exit_fees_total,
        "fees_usdt": total_fees,
        "funding_usdt": funding_total,
        "net_pnl_usdt": net_pnl,
        "data_status": status,
        "pnl_status": pnl_status,
        "legs": legs_summary,
    }

