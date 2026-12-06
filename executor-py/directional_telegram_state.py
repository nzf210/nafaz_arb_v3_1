"""Directional state readers for Telegram commands.

The directional pipeline stores positions in its own table and never writes
signal_audit, so the bot needs dedicated readers. Split from telegram_bot.py
to keep that module within the 500-line quality limit.
"""

import json
import time
from typing import Any, Dict, List, Optional


def load_directional_positions(db_store: Any) -> List[Dict[str, Any]]:
    """Open directional positions, including pending lifecycle states."""
    if not db_store or not hasattr(db_store, "load_open_directional_positions"):
        return []
    try:
        return db_store.load_open_directional_positions() or []
    except Exception:
        return []


def load_directional_candidates(redis_client: Any, limit: int = 10) -> List[Dict[str, Any]]:
    """Read live directional screening candidates written by the Go scanner."""
    if not redis_client:
        return []
    try:
        keys = list(redis_client.scan_iter("directional:candidate:latest:*", count=200))
    except Exception:
        return []

    now_ms = int(time.time() * 1000)
    out: List[Dict[str, Any]] = []
    for key in keys:
        payload = _decode_candidate(redis_client, key)
        if payload is None:
            continue
        if _is_expired(payload, now_ms):
            continue
        out.append({
            "signal_id": payload.get("candidate_id"),
            "profile_id": "directional",
            "route_type": payload.get("action"),
            "base_asset": str(payload.get("symbol") or "").split("/")[0],
            "symbol": payload.get("symbol"),
            "market_type": payload.get("market_type"),
            "reference_price": payload.get("reference_price"),
            # Screening candidates carry no notional; sizing happens in the
            # Python validator, so leave it unset rather than reporting $0.00.
            "status": "SCREENED",
            "reason": payload.get("regime"),
            # Distinguish the Go EMA screen from the stricter Python regime.
            "stage_label": "Go screen",
            "verdict": _read_verdict(redis_client, payload),
            "exchange": payload.get("exchange"),
            "created_at": str(payload.get("generated_at_ms") or 0),
        })
    out.sort(key=lambda item: int(item["created_at"] or 0), reverse=True)
    return out[:limit]


def _read_verdict(redis_client: Any, payload: Dict[str, Any]) -> Optional[str]:
    """Latest Python gate verdict for this market, if the executor reached it."""
    try:
        key = "directional:executor:last_eval:%s:%s" % (
            payload.get("exchange"), payload.get("symbol"),
        )
        data = redis_client.hgetall(key)
    except Exception:
        return None
    if not data:
        return None
    raw = data.get(b"reason") or data.get("reason")
    if raw is None:
        return None
    return raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)


def _decode_candidate(redis_client: Any, key: Any) -> Optional[Dict[str, Any]]:
    try:
        raw = redis_client.get(key)
        if not raw:
            return None
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        payload = json.loads(text)
    except Exception:
        return None
    return payload if isinstance(payload, dict) else None


def _is_expired(payload: Dict[str, Any], now_ms: int) -> bool:
    try:
        expires = int(payload.get("expires_at_ms") or 0)
    except (TypeError, ValueError):
        return True
    return expires > 0 and expires <= now_ms
