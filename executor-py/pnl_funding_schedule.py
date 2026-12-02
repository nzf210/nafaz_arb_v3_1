"""Funding interval, settlement-boundary, and bounded-cache helpers."""

import logging
import math
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)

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
