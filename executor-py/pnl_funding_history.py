"""Fetch and verify exchange funding settlement history."""

import logging
import math
import time
from typing import Any, Dict, List, Optional

from pnl_utils import _normalize_timestamp_ms
from pnl_funding_schedule import (
    DEFAULT_SETTLEMENT_TOLERANCE_MS, EXCHANGE_SETTLEMENT_TOLERANCE_MS,
    DISALLOWED_LEDGER_TYPES, _get_funding_cache, _set_funding_cache,
    get_expected_settlement_boundaries, resolve_canonical_settlement_type,
)

logger = logging.getLogger(__name__)

FUNDING_HISTORY_PAGE_SIZE = 50
FUNDING_HISTORY_MAX_PAGES = 100
BYBIT_MAX_HISTORY_WINDOW_MS = 7 * 24 * 3600_000


def _funding_record_timestamp(item: Dict[str, Any]) -> Optional[int]:
    timestamp = _normalize_timestamp_ms(item.get("timestamp"))
    if timestamp is not None:
        return timestamp
    info = item.get("info") if isinstance(item.get("info"), dict) else {}
    for key in ("ts", "settleTime", "fundingTime", "time", "transactionTime"):
        timestamp = _normalize_timestamp_ms(info.get(key))
        if timestamp is not None:
            return timestamp
    return None


def _funding_record_is_valid(item: Any) -> bool:
    if not isinstance(item, dict) or _funding_record_timestamp(item) is None:
        return False
    try:
        amount = float(item.get("amount"))
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(amount)


def _funding_page_fingerprint(item: Dict[str, Any]) -> tuple:
    info = item.get("info") if isinstance(item.get("info"), dict) else {}
    record_id = item.get("id") or info.get("billId") or info.get("tradeId") or info.get("transId")
    return (
        str(record_id) if record_id is not None else None,
        _funding_record_timestamp(item),
        str(item.get("amount")),
    )


def _fetch_mexc_funding_pages(
    exchange_client: Any, symbol: str, since_ms: int
) -> Optional[List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    seen_fingerprints = set()
    for page_number in range(1, FUNDING_HISTORY_MAX_PAGES + 1):
        page = exchange_client.fetch_funding_history(
            symbol, since=since_ms, limit=FUNDING_HISTORY_PAGE_SIZE,
            params={"page_num": page_number},
        )
        if not isinstance(page, list):
            return None
        if not page:
            return records
        if any(not _funding_record_is_valid(item) for item in page):
            return None
        fingerprints = [_funding_page_fingerprint(item) for item in page]
        if fingerprints and all(fp in seen_fingerprints for fp in fingerprints):
            return None
        seen_fingerprints.update(fingerprints)
        records.extend(item for item in page if isinstance(item, dict))
        if len(page) < FUNDING_HISTORY_PAGE_SIZE:
            return records
    return None


def _fetch_okx_funding_pages(
    exchange_client: Any, symbol: str, since_ms: int
) -> Optional[List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    after_id = None
    seen_cursors = set()
    for _ in range(FUNDING_HISTORY_MAX_PAGES):
        params = {"after": after_id, "pagingType": "2"} if after_id is not None else {}
        page = exchange_client.fetch_funding_history(
            symbol, since=since_ms, limit=100, params=params
        )
        if not isinstance(page, list):
            return None
        if any(not isinstance(item, dict) for item in page):
            return None
        records.extend(page)
        if len(page) < 100:
            return records
        timestamped = [
            item for item in page
            if isinstance(item, dict) and _funding_record_timestamp(item) is not None
        ]
        if len(timestamped) != len(page):
            return None
        oldest = min(timestamped, key=_funding_record_timestamp)
        info = oldest.get("info") if isinstance(oldest.get("info"), dict) else {}
        cursor = oldest.get("id") or info.get("billId")
        if cursor is None or str(cursor) in seen_cursors:
            return None
        seen_cursors.add(str(cursor))
        after_id = str(cursor)
    return None


def _fetch_bybit_funding_history(
    exchange_client: Any, symbol: str, since_ms: int, end_ms: Optional[int] = None
) -> Optional[List[Dict[str, Any]]]:
    records: List[Dict[str, Any]] = []
    window_start = since_ms
    history_end = end_ms if end_ms is not None else since_ms + BYBIT_MAX_HISTORY_WINDOW_MS
    if history_end < window_start:
        return None

    while window_start <= history_end:
        window_end = min(
            window_start + BYBIT_MAX_HISTORY_WINDOW_MS, history_end
        )
        page = exchange_client.fetch_funding_history(
            symbol,
            since=window_start,
            limit=100,
            params={
                "paginate": True,
                "paginationCalls": FUNDING_HISTORY_MAX_PAGES,
                "until": window_end,
            },
        )
        if not isinstance(page, list) or any(not _funding_record_is_valid(item) for item in page):
            return None
        # CCXT's cursor paginator may silently stop at its call cap.
        if len(page) >= FUNDING_HISTORY_MAX_PAGES * 100:
            return None
        records.extend(page)
        window_start = window_end + 1
    return records


def _fetch_funding_history_pages(
    exchange_client: Any, ex_name: str, symbol: str, since_ms: int,
    end_ms: Optional[int] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Use the exchange's documented pagination mechanism; fail closed if unverified."""
    exchange_id = str(ex_name or "").lower()
    try:
        if exchange_id == "mexc":
            return _fetch_mexc_funding_pages(exchange_client, symbol, since_ms)
        if exchange_id == "okx":
            return _fetch_okx_funding_pages(exchange_client, symbol, since_ms)
        if exchange_id == "bybit":
            return _fetch_bybit_funding_history(exchange_client, symbol, since_ms, end_ms)
        page = exchange_client.fetch_funding_history(
            symbol, since=since_ms, limit=FUNDING_HISTORY_PAGE_SIZE
        )
        if (
            not isinstance(page, list)
            or len(page) >= FUNDING_HISTORY_PAGE_SIZE
            or any(not _funding_record_is_valid(item) for item in page)
        ):
            return None
        return page
    except Exception as exc:
        logger.debug("Funding history pagination failed for %s: %s", exchange_id, exc)
        return None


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
        history = _fetch_funding_history_pages(exchange_client, ex_name, symbol, opened_at_ms, end_ms)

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
