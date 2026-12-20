"""Read-only diagnostics for the Directional v1 signal pipeline.

This module never writes to Redis, the database, or an exchange. It reads the
same snapshots and candidates the live executor consumes, then explains each
signal gate so an operator can see *why* a symbol did or did not produce a
signal instead of guessing from an empty signal list.

Run from ``executor-py/``::

    python directional_diagnose.py --redis-url redis://127.0.0.1:6380/0
"""

import argparse
import json
import time
from collections import Counter
from typing import Any, Dict, List, Mapping, Optional, Sequence

from directional_config import load_directional_config
from directional_gate_diagnostics import (
    DiagnosticSettings,
    diagnose_candles,
    estimated_cost_per_unit,
)
from directional_market_data import (
    DirectionalMarketDataConfig,
    RedisDirectionalMarketDataProvider,
    _RedisSnapshotExchange,
)

CANDIDATE_PATTERN = "directional:candidate:latest:*"
UNIVERSE_KEY = "directional:opportunities:active"
SCANNER_HEALTH_KEY = "directional:scanner:health"
SCANNER_METRICS_KEY = "directional:scanner:metrics"
EXECUTOR_METRICS_KEY = "directional:executor:metrics"
KILL_SWITCH_KEY = "core:kill_switch"


def _decode(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _get_text(redis_client: Any, key: str) -> Optional[str]:
    return _decode(redis_client.get(key))


def _json_or_none(text: Optional[str]) -> Any:
    if not text:
        return None
    try:
        return json.loads(text)
    except (TypeError, ValueError):
        return None


def _hgetall_int(redis_client: Any, key: str) -> Dict[str, int]:
    try:
        raw = redis_client.hgetall(key) or {}
    except Exception:
        return {}
    out: Dict[str, int] = {}
    for field, value in raw.items():
        name = _decode(field) or ""
        try:
            out[name] = int(_decode(value) or 0)
        except (TypeError, ValueError):
            continue
    return out


def _load_candidates(
    redis_client: Any,
    now_ms: int,
    symbol_filter: Optional[str] = None,
    exchange_filter: Optional[str] = None,
) -> List[Dict[str, Any]]:
    try:
        keys = list(redis_client.scan_iter(CANDIDATE_PATTERN, count=500))
    except Exception:
        return []
    candidates: List[Dict[str, Any]] = []
    for key in keys:
        payload = _json_or_none(_get_text(redis_client, _decode(key) or ""))
        if not isinstance(payload, dict):
            continue
        if payload.get("expires_at_ms") is not None:
            try:
                if int(payload["expires_at_ms"]) <= now_ms:
                    continue
            except (TypeError, ValueError):
                continue
        if symbol_filter and payload.get("symbol") != symbol_filter:
            continue
        if exchange_filter and payload.get("exchange") != exchange_filter:
            continue
        candidates.append(payload)
    candidates.sort(key=lambda item: (str(item.get("exchange")), str(item.get("symbol"))))
    return candidates


def _detail_for_candidate(
    redis_client: Any,
    candidate: Mapping[str, Any],
    settings: DiagnosticSettings,
    now_ms: int,
    taker_fee: float,
) -> Dict[str, Any]:
    exchange = str(candidate.get("exchange"))
    symbol = str(candidate.get("symbol"))
    market_type = str(candidate.get("market_type"))
    snapshot_exchange = _RedisSnapshotExchange(
        None, redis_client, exchange, clock_ms=lambda: now_ms
    )
    candles_15m = snapshot_exchange.fetch_ohlcv(
        symbol, timeframe="15m", limit=settings.candle_limit_15m
    )
    entry_price = float(candles_15m[-1][4])
    cost = estimated_cost_per_unit(settings, market_type, entry_price, taker_fee)
    return diagnose_candles(
        settings,
        exchange,
        symbol,
        market_type,
        snapshot_exchange.fetch_ohlcv(
            symbol, timeframe="4h", limit=settings.candle_limit_4h
        ),
        snapshot_exchange.fetch_ohlcv(
            symbol, timeframe="1h", limit=settings.candle_limit_1h
        ),
        candles_15m,
        cost_per_unit_usdt=cost,
        signal_timestamp_ms=int(candidate.get("signal_timestamp_ms") or 0),
    )


def _universe_summary(redis_client: Any, now_ms: int) -> Dict[str, Any]:
    text = _get_text(redis_client, UNIVERSE_KEY)
    if not text:
        return {"present": False, "error": "snapshot_missing"}
    try:
        snapshot = json.loads(text)
    except (TypeError, ValueError) as exc:
        return {"present": True, "error": "invalid_json:%s" % exc}
    if not isinstance(snapshot, dict):
        return {"present": True, "error": "not_a_mapping"}
    generated = snapshot.get("generated_at_ms")
    age_ms = None
    if isinstance(generated, int) and not isinstance(generated, bool):
        age_ms = now_ms - generated
    assets = snapshot.get("assets")
    return {
        "present": True,
        "status": snapshot.get("status"),
        "version": snapshot.get("version"),
        "generated_at_ms": generated,
        "age_ms": age_ms,
        "market_count": snapshot.get("market_count"),
        "asset_count": len(assets) if isinstance(assets, dict) else None,
        "error": None,
    }


def _metrics_summary(metrics: Mapping[str, int], limit: int) -> List[Dict[str, Any]]:
    ordered = sorted(metrics.items(), key=lambda item: (-item[1], item[0]))
    return [{"field": field, "count": count} for field, count in ordered[:limit]]


def collect_report(
    redis_client: Any,
    config: Mapping[str, Any],
    now_ms: Optional[int] = None,
    taker_fee: float = 0.001,
    metrics_limit: int = 20,
    symbol_filter: Optional[str] = None,
    exchange_filter: Optional[str] = None,
) -> Dict[str, Any]:
    """Build a read-only report from the live Redis snapshots."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    settings = DiagnosticSettings.from_config(config)
    candidates = _load_candidates(redis_client, now_ms, symbol_filter, exchange_filter)
    rows: List[Dict[str, Any]] = []
    for candidate in candidates:
        exchange = str(candidate.get("exchange"))
        symbol = str(candidate.get("symbol"))
        market_type = str(candidate.get("market_type"))
        cost_fn = lambda _symbol, price, mt=market_type: estimated_cost_per_unit(
            settings, mt, price, taker_fee
        )
        provider = RedisDirectionalMarketDataProvider(
            None,
            redis_client,
            exchange,
            market_type,
            settings.regime,
            _market_data_config(settings),
            cost_fn,
            clock_ms=lambda: now_ms,
        )
        try:
            evaluation = provider.evaluate(symbol)
            verdict = str(getattr(evaluation, "reason", "unknown"))
            signal = getattr(evaluation, "signal", None) is not None
        except Exception as exc:
            verdict = "provider_error:%s" % exc
            signal = False
        detail: Optional[Dict[str, Any]] = None
        detail_error = None
        try:
            detail = _detail_for_candidate(
                redis_client, candidate, settings, now_ms, taker_fee
            )
        except Exception as exc:
            detail_error = str(exc)
        row = {
            "exchange": exchange,
            "symbol": symbol,
            "market_type": market_type,
            "candidate_action": candidate.get("action"),
            "candidate_signal_timestamp_ms": candidate.get("signal_timestamp_ms"),
            "signal": signal,
            "verdict": verdict,
            "detail_error": detail_error,
        }
        if detail is not None:
            for key, value in detail.items():
                if key not in ("exchange", "symbol", "market_type"):
                    row[key] = value
        rows.append(row)

    verdict_counts = Counter(str(row["verdict"]) for row in rows)
    return {
        "generated_at_ms": now_ms,
        "kill_switch": _get_text(redis_client, KILL_SWITCH_KEY),
        "scanner_health": _json_or_none(_get_text(redis_client, SCANNER_HEALTH_KEY)),
        "universe": _universe_summary(redis_client, now_ms),
        "scanner_metrics": _metrics_summary(
            _hgetall_int(redis_client, SCANNER_METRICS_KEY), metrics_limit
        ),
        "executor_metrics": _metrics_summary(
            _hgetall_int(redis_client, EXECUTOR_METRICS_KEY), metrics_limit
        ),
        "candidates": {"total": len(rows)},
        "verdict_counts": dict(verdict_counts.most_common()),
        "rows": rows,
    }


def _market_data_config(settings: DiagnosticSettings) -> DirectionalMarketDataConfig:
    return DirectionalMarketDataConfig(
        ema_fast_period=settings.ema_fast_period,
        ema_slow_period=settings.ema_slow_period,
        adx_period=settings.adx_period,
        atr_period=settings.atr_period,
        slope_lookback=settings.slope_lookback,
        volume_lookback=settings.volume_lookback,
        minimum_volume_ratio_15m=settings.minimum_volume_ratio_15m,
        stop_buffer_atr=settings.stop_buffer_atr,
        stop_min_regime_atr=settings.stop_min_regime_atr,
        cost_per_unit_usdt=0.0,
        minimum_net_reward_risk=settings.minimum_net_reward_risk,
        structure_break_tolerance_pct=settings.structure_break_tolerance_pct,
        allow_bias_without_alignment=settings.allow_bias_without_alignment,
        candle_limit_4h=settings.candle_limit_4h,
        candle_limit_1h=settings.candle_limit_1h,
        candle_limit_15m=settings.candle_limit_15m,
        candle_limit_1d=settings.candle_limit_1d,
        daily_ema_period=settings.daily_ema_period,
        swing_left_bars=settings.swing_left_bars,
        swing_right_bars=settings.swing_right_bars,
        max_candle_staleness_intervals=settings.max_candle_staleness_intervals,
        max_ticker_staleness_ms=settings.max_ticker_staleness_ms,
    )


def _fmt(value: Any, suffix: str = "") -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return ("%.4f" % value).rstrip("0").rstrip(".") + suffix
    return "%s%s" % (value, suffix)


def render_report(report: Mapping[str, Any]) -> str:
    lines: List[str] = []
    generated = report.get("generated_at_ms")
    lines.append("Directional diagnostics (read-only)")
    if isinstance(generated, int):
        lines.append("generated_at: %s" % time.strftime(
            "%Y-%m-%d %H:%M:%S UTC", time.gmtime(generated / 1000.0)
        ))
    health = report.get("scanner_health") or {}
    if health:
        lines.append(
            "scanner_health: status=%s last_error=%s"
            % (health.get("status"), health.get("last_error") or "-")
        )
    lines.append("kill_switch: %s" % (report.get("kill_switch") or "<unset>"))
    universe = report.get("universe") or {}
    lines.append(
        "universe: present=%s status=%s age_ms=%s markets=%s assets=%s error=%s"
        % (
            universe.get("present"), universe.get("status"), universe.get("age_ms"),
            universe.get("market_count"), universe.get("asset_count"),
            universe.get("error") or "-",
        )
    )
    candidates = report.get("candidates") or {}
    lines.append("candidates: %s active" % candidates.get("total", 0))

    for label, key in (("scanner", "scanner_metrics"), ("executor", "executor_metrics")):
        metrics = report.get(key) or []
        if metrics:
            lines.append("%s metrics:" % label)
            for item in metrics:
                lines.append("  %-58s %s" % (item["field"], item["count"]))

    verdicts = report.get("verdict_counts") or {}
    if verdicts:
        lines.append("verdict summary:")
        for verdict, count in verdicts.items():
            lines.append("  %-58s %s" % (verdict, count))

    rows = report.get("rows") or []
    if rows:
        lines.append("")
        lines.append("per-candidate gates:")
        for row in rows:
            lines.append(
                "  {exchange} {symbol} {market_type} action={action} regime={regime} "
                "adx={adx} atr%={atr} slope%={slope} close={close} trig={trigger} "
                "brk%={brk} vol={vol}x stop%={risk} rr={rr} cost={cost} -> {verdict}".format(
                    exchange=row.get("exchange"),
                    symbol=row.get("symbol"),
                    market_type=row.get("market_type"),
                    action=row.get("action") or row.get("candidate_action"),
                    regime=row.get("regime", "-"),
                    adx=_fmt(row.get("adx")),
                    atr=_fmt(row.get("atr_pct")),
                    slope=_fmt(row.get("slope_pct")),
                    close=_fmt(row.get("close")),
                    trigger=_fmt(row.get("trigger")),
                    brk=_fmt(row.get("break_pct")),
                    vol=_fmt(row.get("volume_ratio")),
                    risk=_fmt(row.get("risk_pct")),
                    rr=_fmt(row.get("tp1_net_rr")),
                    cost=_fmt(row.get("cost_per_unit_usdt")),
                    verdict=row.get("verdict"),
                )
            )
            if row.get("detail_error"):
                lines.append("      detail_error: %s" % row["detail_error"])
            if row.get("engine_verdict") and row.get("engine_verdict") != row.get("verdict"):
                lines.append("      engine_verdict: %s" % row["engine_verdict"])
    else:
        lines.append("no active candidates found")
    lines.append("")
    lines.append("Note: cost uses --taker-fee plus configured slippage/funding; the")
    lines.append("live executor reads the venue's actual taker fee from CCXT.")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only Directional v1 signal gate diagnostics"
    )
    parser.add_argument(
        "--redis-url", default="redis://127.0.0.1:6379/0",
        help="Redis URL (stack 2 uses redis://127.0.0.1:6380/0)",
    )
    parser.add_argument(
        "--config", default="configs/directional_v1.yaml",
        help="Directional YAML configuration path",
    )
    parser.add_argument("--symbol", help="Only inspect this canonical symbol")
    parser.add_argument("--exchange", help="Only inspect this exchange")
    parser.add_argument(
        "--taker-fee", type=float, default=0.001,
        help="Per-side taker fee as a fraction (default 0.001 = 0.1%%)",
    )
    parser.add_argument("--metrics-limit", type=int, default=20)
    parser.add_argument("--json", action="store_true", help="Emit JSON instead of text")
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    import redis

    config = load_directional_config(args.config)
    if not config.get("enabled"):
        raise SystemExit("Directional config is disabled; thresholds are unavailable")
    client = redis.Redis.from_url(args.redis_url, decode_responses=True)
    report = collect_report(
        client,
        config,
        taker_fee=args.taker_fee,
        metrics_limit=args.metrics_limit,
        symbol_filter=args.symbol,
        exchange_filter=args.exchange,
    )
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print(render_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
