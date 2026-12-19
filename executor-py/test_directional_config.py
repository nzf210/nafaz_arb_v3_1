import pytest

from directional_config import load_directional_config, validate_directional_config


def _valid_config():
    return {
        "enabled": True,
        "universe_mode": "hedge_shared",
        "symbols": [],
        "symbol_routes": {},
        "timeframes": {"regime": "4h", "structure": "1h", "entry": "15m", "execution": "5m"},
        "exchanges": {"spot_long": "okx", "futures_short": "mexc"},
        "regime": {
            "adx_sideways_max": 15, "adx_weak_min": 20,
            "adx_strong_min": 30, "atr_pct_extreme_min": 8,
        },
        "entry": {"minimum_volume_ratio_15m": 1.2},
        "stop": {"buffer_atr": 0.5},
        "take_profit": {"minimum_net_reward_risk": 1.2},
        "risk": {
            "risk_pct": 0.02, "max_trade_risk_usdt": 1,
            "max_daily_loss_usdt": 2, "max_portfolio_risk_usdt": 3,
            "total_allocation_usdt": 50,
        },
        "entry_limits": {
            "min_seconds_between_entries": 300,
            "symbol_cooldown_seconds": 1800,
            "symbol_emergency_cooldown_seconds": 14400,
            "max_entries_per_day": 8,
            "max_consecutive_emergency_exits": 3,
            "max_open_positions": 3,
        },
        "execution_5m": {
            "body_threshold_pct": 0.5, "volume_ratio_threshold": 1.2,
            "max_chase_pct": 0.5, "max_spread_pct": 0.2,
            "max_slippage_pct": 0.1, "min_depth_multiple": 2,
            "market_urgency_threshold": 0.8, "funding_buffer_pct": 0.05,
            "tick_size": 0.01,
        },
        "indicators": {
            "ema_fast_period": 20, "ema_slow_period": 50,
            "adx_period": 14, "atr_period": 14,
            "slope_lookback": 5, "volume_lookback": 20,
            "swing_left_bars": 2, "swing_right_bars": 2,
            "candle_limit_4h": 120, "candle_limit_1h": 120,
            "candle_limit_15m": 120, "candle_limit_5m": 30,
            "orderbook_limit": 20,
            "max_candle_staleness_intervals": 2.0,
            "max_ticker_staleness_ms": 30000,
        },
        "runtime": {
            "scan_interval_seconds": 900, "monitor_interval_seconds": 300,
            "reconcile_interval_seconds": 60,
        },
        "risk": {
            "risk_pct": 0.02, "max_trade_risk_usdt": 1,
            "max_daily_loss_usdt": 2, "max_portfolio_risk_usdt": 3,
            "total_allocation_usdt": 50,
            "futures_margin_buffer_pct": 20,
            "equity_routes": [
                {"exchange": "okx", "market_type": "spot"},
                {"exchange": "mexc", "market_type": "linear_perpetual"},
            ],
            "balance_params": {
                "okx:spot": {"type": "spot"},
                "mexc:linear_perpetual": {"type": "swap"},
            },
        },
    }


def test_disabled_config_does_not_enable_or_require_calibrated_thresholds():
    config = validate_directional_config({"enabled": False})
    assert config["enabled"] is False


def test_enabled_config_requires_all_explicit_parameters():
    with pytest.raises(ValueError, match="timeframes"):
        validate_directional_config({"enabled": True})


def test_enabled_config_rejects_static_symbol_universe_and_routes():
    config = _valid_config()
    config["universe_mode"] = "configured"
    with pytest.raises(ValueError, match="hedge_shared"):
        validate_directional_config(config)

    config = _valid_config()
    config["symbols"] = ["BTC/USDT"]
    with pytest.raises(ValueError, match="sourced only from Hedge"):
        validate_directional_config(config)

    config = _valid_config()
    config["symbol_routes"] = {"BTC/USDT": {
        "spot_long": "BTC/USDT", "futures_short": "BTC/USDT:USDT"
    }}
    with pytest.raises(ValueError, match="derived from Hedge snapshots"):
        validate_directional_config(config)


def test_valid_enabled_config_is_accepted_and_fixed_allocation_enforced():
    config = _valid_config()
    assert validate_directional_config(config)["enabled"] is True
    config["risk"]["total_allocation_usdt"] = 100
    with pytest.raises(ValueError, match="USD 50"):
        validate_directional_config(config)


def test_min_venues_allows_single_venue_opt_out_but_rejects_zero():
    config = _valid_config()
    config["min_venues"] = 1
    assert validate_directional_config(config)["min_venues"] == 1
    config = _valid_config()
    config["min_venues"] = 0
    with pytest.raises(ValueError, match="min_venues"):
        validate_directional_config(config)


def test_structure_break_tolerance_is_validated():
    config = _valid_config()
    config["entry"]["structure_break_tolerance_pct"] = 1.0
    assert validate_directional_config(config)["entry"]["structure_break_tolerance_pct"] == 1.0
    for bad in (-0.1, 5.1, True, "1"):
        config = _valid_config()
        config["entry"]["structure_break_tolerance_pct"] = bad
        with pytest.raises(ValueError, match="structure_break_tolerance_pct"):
            validate_directional_config(config)


def test_bias_fallback_is_an_explicit_boolean():
    config = _valid_config()
    config["regime"]["allow_bias_without_alignment"] = True
    assert validate_directional_config(config)["regime"]["allow_bias_without_alignment"] is True
    config = _valid_config()
    assert validate_directional_config(config)["regime"]["allow_bias_without_alignment"] is False
    for bad in ("true", 1, None):
        config = _valid_config()
        config["regime"]["allow_bias_without_alignment"] = bad
        with pytest.raises(ValueError, match="allow_bias_without_alignment"):
            validate_directional_config(config)


def test_entry_liquidity_mode_and_orderbook_age_are_validated():
    config = _valid_config()
    config["execution_5m"]["entry_liquidity_mode"] = "market"
    config["execution_5m"]["max_orderbook_age_ms"] = 30_000
    validated = validate_directional_config(config)
    assert validated["execution_5m"]["entry_liquidity_mode"] == "market"
    assert validated["execution_5m"]["max_orderbook_age_ms"] == 30_000
    config = _valid_config()
    validated = validate_directional_config(config)
    assert validated["execution_5m"]["entry_liquidity_mode"] == "passive"
    assert validated["execution_5m"]["max_orderbook_age_ms"] == 15_000
    for bad in ("aggressive", "MARKET", 1, None):
        config = _valid_config()
        config["execution_5m"]["entry_liquidity_mode"] = bad
        with pytest.raises(ValueError, match="entry_liquidity_mode"):
            validate_directional_config(config)
    for bad in (0, 999, 60_001, True, "30000"):
        config = _valid_config()
        config["execution_5m"]["max_orderbook_age_ms"] = bad
        with pytest.raises(ValueError, match="max_orderbook_age_ms"):
            validate_directional_config(config)


def test_enabled_config_requires_valid_futures_margin_buffer():
    config = _valid_config()
    config["risk"]["futures_margin_buffer_pct"] = None
    with pytest.raises(ValueError, match="risk.futures_margin_buffer_pct"):
        validate_directional_config(config)
    config = _valid_config()
    config["risk"]["futures_margin_buffer_pct"] = 101
    with pytest.raises(ValueError, match="risk.futures_margin_buffer_pct"):
        validate_directional_config(config)


def test_entry_limits_are_required_and_validated():
    config = _valid_config()
    del config["entry_limits"]["max_entries_per_day"]
    with pytest.raises(ValueError, match="entry_limits.max_entries_per_day"):
        validate_directional_config(config)

    for bad in (0, -1, True, 2.5, "8"):
        config = _valid_config()
        config["entry_limits"]["max_entries_per_day"] = bad
        with pytest.raises(ValueError, match="max_entries_per_day"):
            validate_directional_config(config)

    config = _valid_config()
    config["entry_limits"]["max_open_positions"] = 0
    with pytest.raises(ValueError, match="max_open_positions"):
        validate_directional_config(config)

    config = _valid_config()
    config["entry_limits"]["symbol_cooldown_seconds"] = 14400
    config["entry_limits"]["symbol_emergency_cooldown_seconds"] = 600
    with pytest.raises(ValueError, match="symbol_emergency_cooldown_seconds"):
        validate_directional_config(config)


def test_max_extension_atr_is_validated():
    config = _valid_config()
    config["regime"]["max_extension_atr"] = 8.0
    assert validate_directional_config(config)["regime"]["max_extension_atr"] == 8.0
    config = _valid_config()
    assert validate_directional_config(config)["regime"]["max_extension_atr"] == 0.0
    for bad in (-1, float("inf"), True, "8"):
        config = _valid_config()
        config["regime"]["max_extension_atr"] = bad
        with pytest.raises(ValueError, match="max_extension_atr"):
            validate_directional_config(config)


def test_shipped_config_keeps_entry_throttles_and_strict_signal_gates():
    config = load_directional_config("configs/directional_v1.yaml")
    limits = config["entry_limits"]
    assert limits["min_seconds_between_entries"] == 300
    assert limits["symbol_cooldown_seconds"] == 1800
    assert limits["symbol_emergency_cooldown_seconds"] == 14400
    assert limits["max_entries_per_day"] == 8
    assert limits["max_consecutive_emergency_exits"] == 3
    assert limits["max_open_positions"] == 3
    assert config["entry"]["minimum_volume_ratio_15m"] == 1.0
    assert config["entry"]["structure_break_tolerance_pct"] == 0.0
    assert config["regime"]["allow_bias_without_alignment"] is False
    assert config["regime"]["max_extension_atr"] == 8.0


def test_config_loader_can_force_disable_without_thresholds(tmp_path):
    path = tmp_path / "directional.yaml"
    path.write_text("enabled: true\n", encoding="utf-8")
    config = load_directional_config(str(path), enabled_override=False)
    assert config["enabled"] is False



def test_enabled_config_requires_freshness_thresholds_and_both_venue_equities():
    config = _valid_config()
    config["indicators"]["max_candle_staleness_intervals"] = None
    with pytest.raises(ValueError, match="max_candle_staleness_intervals"):
        validate_directional_config(config)

    config = _valid_config()
    config["risk"]["equity_routes"] = [
        {"exchange": "okx", "market_type": "spot"}
    ]
    config["risk"]["balance_params"] = {"okx:spot": {"type": "spot"}}
    with pytest.raises(ValueError, match="both configured strategy exchanges"):
        validate_directional_config(config)


def test_equity_routes_reject_duplicate_exchange_account_even_across_market_types():
    config = _valid_config()
    config["risk"]["equity_routes"] = [
        {"exchange": "okx", "market_type": "spot"},
        {"exchange": "okx", "market_type": "linear_perpetual"},
        {"exchange": "mexc", "market_type": "linear_perpetual"},
    ]
    config["risk"]["balance_params"] = {
        "okx:spot": {"type": "spot"},
        "okx:linear_perpetual": {"type": "swap"},
        "mexc:linear_perpetual": {"type": "swap"},
    }
    with pytest.raises(ValueError, match="same exchange account"):
        validate_directional_config(config)


def test_auto_futures_requires_two_exchange_accounts_and_a_futures_equity_route():
    config = _valid_config()
    config["exchanges"]["futures_short"] = "auto"
    assert validate_directional_config(config)["enabled"] is True

    config = _valid_config()
    config["exchanges"]["futures_short"] = "auto"
    config["risk"]["equity_routes"] = [
        {"exchange": "okx", "market_type": "spot"},
    ]
    config["risk"]["balance_params"] = {"okx:spot": {"type": "spot"}}
    with pytest.raises(ValueError, match="at least two distinct exchange accounts"):
        validate_directional_config(config)
