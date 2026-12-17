"""Performance analytics for closed Directional v1 positions.

All headline statistics are based on exchange-verified PnL only. Estimated and
incomplete rows are counted separately so an optimistic estimate never inflates
the strategy's measured edge.
"""

from dataclasses import asdict, dataclass
import math
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

STATUS_VERIFIED = "VERIFIED"
STATUS_ESTIMATED = "ESTIMATED"
STATUS_INCOMPLETE = "INCOMPLETE"


def _float(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return default
    return parsed if math.isfinite(parsed) else default


def _optional_float(value: Any) -> Optional[float]:
    if value is None or value == "":
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError):
        return None
    return parsed if math.isfinite(parsed) else None


def _status(value: Any) -> str:
    status = str(value or STATUS_INCOMPLETE).strip().upper()
    if status in (STATUS_VERIFIED, STATUS_ESTIMATED, STATUS_INCOMPLETE):
        return status
    return STATUS_INCOMPLETE


def normalize_closed_position(row: Mapping[str, Any]) -> Dict[str, Any]:
    """Normalize a DB position row or API summary row to comparable fields.

    ``list_directional_closed_positions`` returns derived ``net_pnl_usdt`` /
    ``gross_pnl_usdt`` keys. Raw ``directional_positions`` rows instead carry
    ``realized_pnl_usdt`` plus entry/exit fee flags. Both shapes are accepted
    without charging the entry fee twice.
    """
    if not isinstance(row, Mapping):
        raise TypeError("closed position row must be a mapping")
    status = _status(row.get("pnl_status"))
    entry_fee = _float(row.get("entry_fee_usdt"))
    exit_fee = _float(row.get("exit_fee_usdt"))
    funding = _float(row.get("funding_usdt"))
    explicit_net = _optional_float(row.get("net_pnl_usdt"))
    explicit_gross = _optional_float(row.get("gross_pnl_usdt"))
    fees = _optional_float(row.get("fees_usdt"))
    realized = _optional_float(row.get("realized_pnl_usdt"))
    entry_in_realized = bool(row.get("entry_fee_in_realized"))

    if explicit_net is not None:
        net = explicit_net
    elif realized is not None:
        net = realized - (0.0 if entry_in_realized else entry_fee)
    else:
        net = None

    if explicit_gross is not None:
        gross = explicit_gross
    elif realized is not None:
        gross = realized + exit_fee - funding + (
            entry_fee if entry_in_realized else 0.0
        )
    elif net is not None:
        gross = net + (fees if fees is not None else entry_fee + exit_fee) - funding
    else:
        gross = None

    if fees is None:
        fees = entry_fee + exit_fee

    closed_at = row.get("closed_at")
    closed_at_ms = row.get("closed_at_ms")
    if closed_at_ms is None and closed_at not in (None, ""):
        closed_at_ms = closed_at
    opened_at_ms = row.get("opened_at_ms")

    return {
        "position_id": str(row.get("position_id") or ""),
        "symbol": str(row.get("symbol") or "UNKNOWN").upper(),
        "base_asset": str(row.get("base_asset") or str(row.get("symbol") or "UNKNOWN").split("/", 1)[0]).upper(),
        "exchange": str(row.get("exchange") or ""),
        "side": str(row.get("side") or "").upper(),
        "status": status,
        "net_pnl_usdt": net,
        "gross_pnl_usdt": gross,
        "fees_usdt": fees,
        "funding_usdt": funding,
        "exit_reason": str(row.get("exit_reason") or row.get("close_reason") or "unknown"),
        "closed_at": closed_at,
        "closed_at_ms": closed_at_ms,
        "opened_at_ms": opened_at_ms,
    }


@dataclass(frozen=True)
class TradeMetrics:
    trades: int
    wins: int
    losses: int
    breakeven: int
    win_rate_pct: float
    net_pnl_usdt: float
    gross_pnl_usdt: float
    fees_usdt: float
    funding_usdt: float
    expectancy_usdt: float
    profit_factor: Optional[float]
    average_win_usdt: float
    average_loss_usdt: float
    max_drawdown_pct: float
    max_drawdown_usdt: float

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _metrics(rows: Sequence[Mapping[str, Any]]) -> TradeMetrics:
    nets = [_float(row.get("net_pnl_usdt")) for row in rows]
    wins = sum(1 for value in nets if value > 0)
    losses = sum(1 for value in nets if value < 0)
    breakeven = len(nets) - wins - losses
    gross_wins = sum(value for value in nets if value > 0)
    gross_losses = -sum(value for value in nets if value < 0)
    net = sum(nets)
    average_win = gross_wins / wins if wins else 0.0
    average_loss = -gross_losses / losses if losses else 0.0
    if gross_losses == 0:
        profit_factor = None if gross_wins == 0 else float("inf")
    else:
        profit_factor = gross_wins / gross_losses

    # Drawdown follows the supplied / closed_at ordering. Percent is measured
    # against the running positive peak; before any positive peak the PnL
    # series has no capital base, so only the absolute drawdown is reported.
    equity = 0.0
    peak = 0.0
    max_dd_usdt = 0.0
    max_dd_pct = 0.0
    for value in nets:
        equity += value
        peak = max(peak, equity)
        dd = peak - equity
        max_dd_usdt = max(max_dd_usdt, dd)
        if peak > 0:
            max_dd_pct = max(max_dd_pct, dd / peak * 100.0)

    return TradeMetrics(
        trades=len(rows),
        wins=wins,
        losses=losses,
        breakeven=breakeven,
        win_rate_pct=(wins / len(rows) * 100.0) if rows else 0.0,
        net_pnl_usdt=net,
        gross_pnl_usdt=sum(_float(row.get("gross_pnl_usdt")) for row in rows),
        fees_usdt=sum(_float(row.get("fees_usdt")) for row in rows),
        funding_usdt=sum(_float(row.get("funding_usdt")) for row in rows),
        expectancy_usdt=(net / len(rows)) if rows else 0.0,
        profit_factor=profit_factor,
        average_win_usdt=average_win,
        average_loss_usdt=average_loss,
        max_drawdown_pct=max_dd_pct,
        max_drawdown_usdt=max_dd_usdt,
    )


def _sort_rows(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    normalized = [normalize_closed_position(row) for row in rows]

    def key(item: Mapping[str, Any]) -> Tuple[int, float, str]:
        closed = item.get("closed_at_ms")
        if isinstance(closed, (int, float)) and not isinstance(closed, bool):
            return (0, float(closed), item["position_id"])
        text = str(item.get("closed_at") or "")
        return (1, 0.0, text + "|" + item["position_id"])

    return sorted(normalized, key=key)


def _group_metrics(rows: List[Mapping[str, Any]], key: str) -> Dict[str, Dict[str, Any]]:
    groups: Dict[str, List[Mapping[str, Any]]] = {}
    for row in rows:
        label = str(row.get(key) or "UNKNOWN")
        groups.setdefault(label, []).append(row)
    return {
        label: {
            "trades": len(items),
            "net_pnl_usdt": sum(_float(item.get("net_pnl_usdt")) for item in items),
            "win_rate_pct": (
                sum(1 for item in items if _float(item.get("net_pnl_usdt")) > 0)
                / len(items) * 100.0
            ) if items else 0.0,
        }
        for label, items in sorted(groups.items())
    }


def summarize_directional_performance(
    positions: Iterable[Mapping[str, Any]],
) -> Dict[str, Any]:
    """Return verified performance plus separate estimated/incomplete buckets."""
    rows = _sort_rows(positions)
    verified = [row for row in rows if row["status"] == STATUS_VERIFIED]
    estimated = [row for row in rows if row["status"] == STATUS_ESTIMATED]
    incomplete = [row for row in rows if row["status"] == STATUS_INCOMPLETE]

    exit_reasons: Dict[str, int] = {}
    for row in verified:
        reason = str(row.get("exit_reason") or "unknown")
        exit_reasons[reason] = exit_reasons.get(reason, 0) + 1

    return {
        "schema_version": 1,
        "total_rows": len(rows),
        "verified": _metrics(verified).to_dict(),
        "estimated": {
            "trades": len(estimated),
            "net_pnl_usdt": sum(_float(row.get("net_pnl_usdt")) for row in estimated),
        },
        "incomplete": {
            "trades": len(incomplete),
            "rows_missing_pnl": sum(1 for row in incomplete if row.get("net_pnl_usdt") is None),
        },
        "verified_by_symbol": _group_metrics(verified, "symbol"),
        "verified_by_side": _group_metrics(verified, "side"),
        "verified_exit_reasons": dict(sorted(exit_reasons.items())),
        "status_counts": {
            STATUS_VERIFIED: len(verified),
            STATUS_ESTIMATED: len(estimated),
            STATUS_INCOMPLETE: len(incomplete),
        },
    }


def json_safe_summary(summary: Mapping[str, Any]) -> Dict[str, Any]:
    """Replace non-finite profit factors with ``None`` for strict JSON output."""
    result = dict(summary)
    verified = dict(result.get("verified") or {})
    factor = verified.get("profit_factor")
    if isinstance(factor, float) and not math.isfinite(factor):
        verified["profit_factor"] = None
    result["verified"] = verified
    return result
