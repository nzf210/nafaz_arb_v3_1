"""Point-in-time feature snapshots captured when a directional entry is sent.

Snapshots are descriptive research data; they must never influence, delay, or
abort live order execution. Field extraction is defensive because different
paper/live adapters expose slightly different signal shapes.
"""

from enum import Enum
import math
from typing import Any, Dict, Mapping, Optional

SCHEMA_VERSION = 1


def _json_safe(value: Any) -> Any:
    if isinstance(value, Enum):
        return value.value
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return str(value)


def _number(value: Any) -> Optional[float]:
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _get(obj: Any, name: str, default: Any = None) -> Any:
    if obj is None:
        return default
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def build_feature_snapshot(
    *,
    signal: Any,
    exchange: str,
    symbol: str,
    market_type: str,
    position_side: str,
    strategy_type: str,
    quantity: float,
    risk_budget_usdt: float,
    risk_amount_usdt: float,
    notional_usdt: float,
    captured_at_ms: int,
    execution_plan: Any = None,
    execution_detail: Any = None,
    extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Build a deterministic JSON-serializable entry feature snapshot."""
    targets = _get(signal, "targets")
    snapshot: Dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "captured_at_ms": int(captured_at_ms),
        "exchange": str(exchange),
        "symbol": str(symbol),
        "market_type": str(market_type),
        "side": str(position_side).upper(),
        "strategy_type": str(strategy_type),
        "signal": {
            "action": _get(signal, "action") or _get(signal, "strategy"),
            "regime": _get(signal, "regime"),
            "entry_price": _number(_get(signal, "entry_price")),
            "initial_stop": _number(_get(signal, "initial_stop")),
            "tp1_price": _number(_get(targets, "tp1") or _get(signal, "tp1_price")),
            "tp2_price": _number(_get(targets, "tp2") or _get(signal, "tp2_price")),
            "atr_1h": _number(_get(signal, "atr_1h_snapshot") or _get(signal, "atr_1h")),
            "swing_low_1h": _number(_get(signal, "swing_low_1h")),
            "swing_high_1h": _number(_get(signal, "swing_high_1h")),
            "signal_timestamp_ms": _get(signal, "signal_timestamp_ms"),
        },
        "sizing": {
            "quantity": _number(quantity),
            "risk_budget_usdt": _number(risk_budget_usdt),
            "risk_amount_usdt": _number(risk_amount_usdt),
            "notional_usdt": _number(notional_usdt),
        },
        "execution": {
            "order_type": _get(execution_plan, "order_type"),
            "side": _get(execution_plan, "side"),
            "accepted": bool(_get(execution_plan, "accepted", False)),
            "reason": _get(execution_plan, "reason"),
            "spread_pct": _number(_get(execution_detail, "spread_pct")),
            "estimated_slippage_pct": _number(
                _get(execution_detail, "estimated_slippage_pct")
            ),
            "available_depth_quote_usdt": _number(
                _get(execution_detail, "available_depth_quote_usdt")
            ),
            "estimated_execution_price": _number(
                _get(execution_detail, "estimated_execution_price")
            ),
        },
    }
    if extra:
        snapshot["extra"] = dict(extra)
    return _json_safe(snapshot)
