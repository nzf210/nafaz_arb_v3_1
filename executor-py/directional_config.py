"""Fail-closed Directional Trading v1 configuration loader."""

import math
from pathlib import Path
from typing import Any, Dict

import yaml


REQUIRED_NUMERIC = {
    "runtime.scan_interval_seconds": (0, None),
    "runtime.monitor_interval_seconds": (0, None),
    "runtime.reconcile_interval_seconds": (0, None),
    "regime.adx_sideways_max": (0, 100),
    "regime.adx_weak_min": (0, 100),
    "regime.adx_strong_min": (0, 100),
    "regime.atr_pct_extreme_min": (0, None),
    "entry.minimum_volume_ratio_15m": (0, None),
    "stop.buffer_atr": (0, None),
    "take_profit.minimum_net_reward_risk": (0, None),
    "risk.risk_pct": (0, 1),
    "risk.max_trade_risk_usdt": (0, None),
    "risk.max_daily_loss_usdt": (0, None),
    "risk.max_portfolio_risk_usdt": (0, None),
    "risk.futures_margin_buffer_pct": (0, 100),
    "entry_limits.min_seconds_between_entries": (0, None),
    "entry_limits.symbol_cooldown_seconds": (0, None),
    "entry_limits.symbol_emergency_cooldown_seconds": (0, None),
    "entry_limits.max_entries_per_day": (0, None),
    "entry_limits.max_consecutive_emergency_exits": (0, None),
    "entry_limits.max_open_positions": (0, None),
    "execution_5m.body_threshold_pct": (0, None),
    "execution_5m.volume_ratio_threshold": (0, None),
    "execution_5m.max_chase_pct": (0, None),
    "execution_5m.max_spread_pct": (0, None),
    "execution_5m.max_slippage_pct": (0, None),
    "execution_5m.min_depth_multiple": (0, None),
    "execution_5m.market_urgency_threshold": (0, 1),
    "execution_5m.funding_buffer_pct": (0, None),
    "indicators.max_candle_staleness_intervals": (0, None),
    "indicators.max_ticker_staleness_ms": (0, None),
}


def _get_path(config: Dict[str, Any], path: str):
    current = config
    for key in path.split("."):
        if not isinstance(current, dict) or key not in current:
            raise ValueError(f"missing Directional Trading configuration: {path}")
        current = current[key]
    return current


def validate_directional_config(config: Dict[str, Any]) -> Dict[str, Any]:
    if not isinstance(config, dict):
        raise ValueError("Directional Trading configuration must be a mapping")
    if not config.get("enabled", False):
        return config

    universe_mode = str(config.get("universe_mode") or "hedge_shared").strip().lower()
    if universe_mode != "hedge_shared":
        raise ValueError("universe_mode must be hedge_shared; configured symbol universes are disabled")
    config["universe_mode"] = "hedge_shared"
    # 2 keeps the documented cross-venue confirmation contract. 1 is an
    # explicit operator opt-out for single-venue operation (for example when
    # only one connected CEX actually serves a market type); it must never be
    # an accidental default, so anything below 1 is still rejected.
    min_venues = config.get("min_venues", 2)
    if isinstance(min_venues, bool) or not isinstance(min_venues, int) or min_venues < 1:
        raise ValueError("min_venues must be an integer >= 1")
    config["min_venues"] = min_venues
    symbols = config.get("symbols", [])
    if not isinstance(symbols, list) or any(not str(s).strip() for s in symbols):
        raise ValueError("symbols must be a list of non-empty symbols")
    if symbols:
        raise ValueError("symbols must be empty; Directional assets are sourced only from Hedge")
    symbol_routes = config.get("symbol_routes") or {}
    if not isinstance(symbol_routes, dict):
        raise ValueError("symbol_routes must be a mapping")
    if symbol_routes:
        raise ValueError("symbol_routes must be empty; Directional routes are derived from Hedge snapshots")
    timeframes = config.get("timeframes") or {}
    if timeframes != {
        "regime": "4h", "structure": "1h", "entry": "15m", "execution": "5m"
    }:
        raise ValueError("Directional Trading timeframes must be 4h/1h/15m/5m")

    exchanges = config.get("exchanges") or {}
    if not exchanges.get("spot_long") or not exchanges.get("futures_short"):
        raise ValueError("spot_long and futures_short exchanges must be configured")
    auto_spot = str(exchanges["spot_long"]).lower() == "auto"
    auto_futures = str(exchanges["futures_short"]).lower() == "auto"
    if (
        not auto_spot and not auto_futures
        and exchanges["spot_long"] == exchanges["futures_short"]
    ):
        # Same-venue use is allowed only if separately validated; do not assume it.
        if not config.get("allow_same_exchange", False):
            raise ValueError("same-exchange directional routing requires explicit allow_same_exchange")

    for path, (minimum, maximum) in REQUIRED_NUMERIC.items():
        value = _get_path(config, path)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"Directional Trading value must be finite numeric: {path}")
        if value <= minimum or (maximum is not None and value > maximum):
            raise ValueError(f"Directional Trading value outside allowed range: {path}")

    if not (
        config["regime"]["adx_sideways_max"]
        < config["regime"]["adx_weak_min"]
        <= config["regime"]["adx_strong_min"]
    ):
        raise ValueError("ADX thresholds must satisfy sideways < weak <= strong")
    entry_limits = config["entry_limits"]
    for key in (
        "max_entries_per_day", "max_consecutive_emergency_exits",
        "max_open_positions",
    ):
        value = entry_limits[key]
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(
                f"Directional Trading value must be an integer: entry_limits.{key}"
            )
    if (
        entry_limits["symbol_emergency_cooldown_seconds"]
        < entry_limits["symbol_cooldown_seconds"]
    ):
        raise ValueError(
            "entry_limits.symbol_emergency_cooldown_seconds must be at least "
            "entry_limits.symbol_cooldown_seconds"
        )
    tolerance = config.get("entry", {}).get("structure_break_tolerance_pct", 0.0)
    if (
        isinstance(tolerance, bool)
        or not isinstance(tolerance, (int, float))
        or not math.isfinite(tolerance)
        or not 0 <= tolerance <= 5
    ):
        raise ValueError(
            "entry.structure_break_tolerance_pct must be a finite number between 0 and 5"
        )
    allow_bias = config["regime"].get("allow_bias_without_alignment", False)
    if not isinstance(allow_bias, bool):
        raise ValueError("regime.allow_bias_without_alignment must be a boolean")
    config["regime"]["allow_bias_without_alignment"] = allow_bias
    candle_limit_1d = (config.get("indicators") or {}).get("candle_limit_1d", 0)
    if isinstance(candle_limit_1d, bool) or not isinstance(candle_limit_1d, int) or candle_limit_1d < 0:
        raise ValueError("indicators.candle_limit_1d must be an integer >= 0")
    config["indicators"]["candle_limit_1d"] = candle_limit_1d
    daily_ema_period = config["regime"].get("daily_ema_period", 0)
    if (
        isinstance(daily_ema_period, bool)
        or not isinstance(daily_ema_period, int)
        or daily_ema_period < 0
    ):
        raise ValueError("regime.daily_ema_period must be an integer >= 0")
    config["regime"]["daily_ema_period"] = daily_ema_period
    if daily_ema_period and candle_limit_1d <= daily_ema_period:
        raise ValueError(
            "indicators.candle_limit_1d must exceed regime.daily_ema_period"
        )
    if daily_ema_period and not 1 <= daily_ema_period <= 400:
        raise ValueError("regime.daily_ema_period must be between 1 and 400")
    max_extension = config["regime"].get("max_extension_atr", 0.0)
    if (
        isinstance(max_extension, bool)
        or not isinstance(max_extension, (int, float))
        or not math.isfinite(max_extension)
        or max_extension < 0
    ):
        raise ValueError("regime.max_extension_atr must be a finite number >= 0")
    config["regime"]["max_extension_atr"] = float(max_extension)
    execution_5m = config.get("execution_5m", {})
    liquidity_mode = execution_5m.get("entry_liquidity_mode", "passive")
    if liquidity_mode not in ("passive", "market"):
        raise ValueError("execution_5m.entry_liquidity_mode must be passive or market")
    execution_5m["entry_liquidity_mode"] = liquidity_mode
    book_age_ms = execution_5m.get("max_orderbook_age_ms", 15_000)
    if (
        isinstance(book_age_ms, bool)
        or not isinstance(book_age_ms, int)
        or not 1_000 <= book_age_ms <= 60_000
    ):
        raise ValueError(
            "execution_5m.max_orderbook_age_ms must be an integer between 1000 and 60000"
        )
    execution_5m["max_orderbook_age_ms"] = book_age_ms
    tp1_fraction = config.get("take_profit", {}).get("tp1_fraction")
    if tp1_fraction is not None and (
        isinstance(tp1_fraction, bool) or not isinstance(tp1_fraction, (int, float))
        or not math.isfinite(tp1_fraction) or not 0 < tp1_fraction < 1
    ):
        raise ValueError("take_profit.tp1_fraction must be null or in (0, 1)")
    if config.get("risk", {}).get("total_allocation_usdt") != 50:
        raise ValueError("combined directional allocation is fixed at USD 50")
    indicators = config.get("indicators") or {}
    for key in (
        "ema_fast_period", "ema_slow_period", "adx_period", "atr_period",
        "slope_lookback", "volume_lookback", "swing_left_bars",
        "swing_right_bars", "candle_limit_4h", "candle_limit_1h",
        "candle_limit_15m", "candle_limit_5m", "orderbook_limit",
    ):
        value = indicators.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise ValueError(f"invalid or missing indicator period: indicators.{key}")
    if indicators["ema_fast_period"] >= indicators["ema_slow_period"]:
        raise ValueError("EMA fast period must be below EMA slow period")
    if indicators["adx_period"] < 2:
        raise ValueError("ADX period must be >= 2")
    if min(indicators["candle_limit_4h"], indicators["candle_limit_1h"],
           indicators["candle_limit_15m"]) < 10:
        raise ValueError("4H/1H/15M candle limits must be >= 10")
    if indicators["candle_limit_5m"] < indicators["volume_lookback"] + 2:
        raise ValueError("5M candle limit must cover volume lookback plus closed candles")
    if (
        not isinstance(indicators["max_ticker_staleness_ms"], int)
        or isinstance(indicators["max_ticker_staleness_ms"], bool)
    ):
        raise ValueError("max_ticker_staleness_ms must be an integer")
    risk = config.get("risk") or {}
    equity_routes = risk.get("equity_routes")
    if not isinstance(equity_routes, list) or not equity_routes:
        raise ValueError("risk.equity_routes must list at least one account")
    for route in equity_routes:
        if not isinstance(route, dict) or not route.get("exchange") or route.get("market_type") not in ("spot", "linear_perpetual"):
            raise ValueError("each equity route requires exchange and supported market_type")
    # Without an explicit account identifier, two market-type routes on one venue
    # may point at the same unified wallet. Counting both would inflate equity.
    equity_exchange_names = [str(route["exchange"]).lower() for route in equity_routes]
    if len(equity_exchange_names) != len(set(equity_exchange_names)):
        raise ValueError("risk.equity_routes must not count the same exchange account more than once")
    balance_params = risk.get("balance_params") or {}
    for route in equity_routes:
        route_key = f"{route['exchange']}:{route['market_type']}"
        if route_key not in balance_params or not isinstance(balance_params[route_key], dict):
            raise ValueError(f"risk.balance_params must define explicit CCXT fetch_balance params for {route_key}")
    equity_exchanges = {route["exchange"] for route in equity_routes}
    required_strategy_exchanges = set()
    if not auto_futures:
        required_strategy_exchanges.add(config["exchanges"]["futures_short"])
    if not auto_spot:
        required_strategy_exchanges.add(config["exchanges"]["spot_long"])
    if not required_strategy_exchanges.issubset(equity_exchanges):
        if auto_spot or auto_futures:
            raise ValueError("equity routes must include fixed strategy exchanges and distinct accounts for automatic venue selection")
        raise ValueError("equity routes must include both configured strategy exchanges")
    if auto_spot and not any(route["market_type"] == "spot" for route in equity_routes):
        raise ValueError("automatic Spot LONG selection requires at least one Spot account in risk.equity_routes")
    if auto_futures:
        if len(equity_exchanges) < 2:
            raise ValueError("automatic Futures SHORT selection requires at least two distinct exchange accounts")
        if not any(route["market_type"] == "linear_perpetual" for route in equity_routes):
            raise ValueError("automatic Futures SHORT selection requires a Futures account in risk.equity_routes")
    return config


def load_directional_config(path: str = "configs/directional_v1.yaml", enabled_override=None):
    config_path = Path(path)
    if not config_path.is_file() and not config_path.is_absolute():
        # Tests and local entrypoints may run from executor-py rather than repo root.
        parent_relative = Path("..") / config_path
        if parent_relative.is_file():
            config_path = parent_relative
    if not config_path.is_file():
        raise FileNotFoundError(f"Directional Trading config not found: {config_path}")
    with config_path.open("r", encoding="utf-8") as handle:
        config = yaml.safe_load(handle) or {}
    if enabled_override is not None:
        config["enabled"] = bool(enabled_override)
    return validate_directional_config(config)
