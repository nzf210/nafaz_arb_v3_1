"""Assembly and lifecycle for the opt-in Directional Trading runtime."""

import logging
import threading
import time
from types import SimpleNamespace
from typing import Any, Dict, Mapping, Tuple

from directional_account_risk import (
    CCXTDirectionalAccountProvider, DirectionalRiskSnapshotProvider,
)
from directional_config import validate_directional_config
from directional_entry_gate import DirectionalEntryGate, EntryGateLimits
from directional_execution import ExecutionConfig
from directional_execution_5m import ExecutionUrgencyConfig
from directional_execution_provider import CCXTExecutionOptimizer
from directional_exit_manager import DirectionalExitManager
from directional_funding import CCXTFundingProvider
from directional_market_constraints import CCXTMarketConstraintsProvider
from directional_market_data import (
    CCXTDirectionalMarketDataProvider, RedisDirectionalMarketDataProvider,
    RedisDirectionalExecutionMarketData, DirectionalMarketDataConfig,
)
from directional_order_executor import DirectionalOrderExecutor
from directional_position_manager import DirectionalPositionManager
from directional_position_monitor import DirectionalPositionMonitor
from directional_reconcile import DirectionalReconciler
from directional_recovery import DirectionalRecovery
from directional_regime import RegimeThresholds
from directional_risk import DirectionalRiskManager
from directional_runner import DirectionalRunner, DirectionalRunnerConfig
from directional_regime import DirectionalAction
from ccxt_directional_order_adapter import CCXTDirectionalOrderAdapter
from directional_entry_recovery import resolve_unknown_entry
from ccxt_directional_protection import CCXTTriggerProtectionAdapter
from ccxt_directional_state_provider import CCXTDirectionalExchangeStateProvider

logger = logging.getLogger(__name__)


class DirectionalRuntime:
    def __init__(
        self, runner: DirectionalRunner, position_monitor: DirectionalPositionMonitor,
        reconciler: DirectionalReconciler, recovery: DirectionalRecovery,
        scan_interval_seconds: float, reconcile_interval_seconds: float,
    ):
        self.runner = runner
        self.position_monitor = position_monitor
        self.reconciler = reconciler
        self.recovery = recovery
        self.scan_interval_seconds = scan_interval_seconds
        self.reconcile_interval_seconds = reconcile_interval_seconds
        self.stop_event = threading.Event()
        self.threads = []

    def _reconcile_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                issues = self.reconciler.reconcile()
                if issues:
                    logger.error("Directional reconciliation found %d issue(s)", len(issues))
            except Exception:
                logger.exception("Directional reconciliation loop failed")
                # A shutdown tears the database/redis connections down before
                # the process exits; that transient failure must not persist an
                # entry halt into the next run (live 2026-12-17).
                if not self.stop_event.is_set():
                    self.position_monitor._halt("reconciliation_loop_failed")
            self.stop_event.wait(self.reconcile_interval_seconds)

    def start(self) -> None:
        report = self.recovery.recover()
        if not report.ready_for_new_entries:
            reason = ""
            reason_reader = getattr(self.reconciler, "kill_switch_reason", None)
            if callable(reason_reader):
                reason = reason_reader()
            logger.error(
                "Directional recovery blocked new entries: issues=%s kill_switch_reason=%r",
                report.issues, reason,
            )
        targets = (
            ("directional-entry-scan", self.runner.run_forever, self.scan_interval_seconds),
            ("directional-position-monitor", self.position_monitor.run_forever, self.position_monitor.interval_seconds),
            ("directional-reconciliation", self._reconcile_loop, None),
        )
        for name, target, interval in targets:
            args = (interval, self.stop_event) if interval is not None else ()
            thread = threading.Thread(target=target, args=args, name=name, daemon=True)
            thread.start()
            self.threads.append(thread)

    def stop(self, join_timeout: float = 10.0) -> None:
        self.stop_event.set()
        for thread in self.threads:
            thread.join(join_timeout)


def build_unresolved_entry_resolver(
    routes: Mapping[Tuple[str, str], Any],
    db_store: Any,
    position_manager: Any,
    risk_manager: Any,
    redis_client: Any,
):
    """Build the reconciler callback that settles SUBMISSION_UNKNOWN entries.

    Order rows store neither symbol nor market_type, so read both from the
    position. Missing metadata leaves the adapter unavailable, which keeps
    resolution fail-closed unless the stored venue error is a definitive
    refusal.
    """

    def resolve_unresolved_entry_callback(order_record: dict) -> str:
        enriched = dict(order_record)
        exchange = str(enriched.get("exchange") or "")
        market_type = ""
        try:
            position = position_manager._load_position(
                str(enriched.get("position_id") or "")
            )
            exchange = str(position.get("exchange") or exchange)
            market_type = str(position.get("market_type") or "")
            enriched["symbol"] = position.get("symbol")
        except Exception:
            logger.warning(
                "cannot load position %s for entry resolution",
                enriched.get("position_id"), exc_info=True,
            )
        adapter = None
        if exchange and market_type:
            try:
                adapter = CCXTDirectionalOrderAdapter(
                    routes.get((exchange, market_type)), market_type,
                )
            except Exception:
                adapter = None
        executor = SimpleNamespace(
            order_adapter=adapter,
            db_store=db_store,
            position_manager=position_manager,
            risk_manager=risk_manager,
            redis=redis_client,
            _halt=lambda reason: None,
        )
        return resolve_unknown_entry(executor, enriched)

    return resolve_unresolved_entry_callback


def build_directional_runtime(
    config: Mapping[str, Any],
    db_store: Any,
    redis_client: Any,
    exchange_clients: Mapping[str, Any],
) -> DirectionalRuntime:
    cfg = validate_directional_config(dict(config))
    if not cfg.get("enabled"):
        raise ValueError("Directional Trading is disabled in configuration")
    # The config validator forbids static symbol lists; Directional always
    # derives its active assets and routes from Hedge's Redis universe.
    configured_symbols = ()

    exchanges_cfg = cfg["exchanges"]
    spot_exchange_name = str(exchanges_cfg["spot_long"])
    futures_exchange_name = str(exchanges_cfg["futures_short"])
    auto_spot = spot_exchange_name.lower() == "auto"
    auto_futures = futures_exchange_name.lower() == "auto"
    if not auto_futures and futures_exchange_name not in exchange_clients:
        raise ValueError(f"configured Futures exchange is not connected: {futures_exchange_name}")
    spot_exchange_names = sorted(exchange_clients) if auto_spot else [spot_exchange_name]
    futures_exchange_names = sorted(exchange_clients) if auto_futures else [futures_exchange_name]
    routes = {
        (name, "spot"): exchange_clients[name]
        for name in spot_exchange_names if name in exchange_clients
    }
    routes.update({
        (name, "linear_perpetual"): exchange_clients[name]
        for name in futures_exchange_names if name in exchange_clients
    })
    risk_cfg = cfg["risk"]
    cap_validator = getattr(db_store, "validate_directional_allocation_cap", None)
    if not callable(cap_validator) or not cap_validator(float(risk_cfg["total_allocation_usdt"])):
        raise RuntimeError("Directional database allocation cap is missing or differs from configured USD 50; refusing startup")
    equity_routes = [
        (str(item["exchange"]), str(item["market_type"]))
        for item in risk_cfg["equity_routes"]
    ]
    for route in equity_routes:
        if route not in routes:
            client = exchange_clients.get(route[0])
            if client is None:
                raise ValueError(f"equity route exchange is not connected: {route[0]}")
            routes[route] = client

    balance_params_cfg = risk_cfg.get("balance_params") or {}
    balance_params = {}
    for key, params in balance_params_cfg.items():
        exchange_name, market_type = key.split(":", 1)
        balance_params[(exchange_name, market_type)] = dict(params)

    account_provider = CCXTDirectionalAccountProvider(
        routes, equity_routes, balance_params
    )
    max_slippage_pct = float(cfg["execution_5m"]["max_slippage_pct"])
    funding_buffer_pct = float(cfg["execution_5m"]["funding_buffer_pct"])
    constraints_provider = CCXTMarketConstraintsProvider(
        routes, max_slippage_pct, funding_buffer_pct
    )
    risk_snapshot_provider = DirectionalRiskSnapshotProvider(
        db_store, account_provider,
        float(risk_cfg["max_daily_loss_usdt"]),
        float(risk_cfg["max_portfolio_risk_usdt"]),
    )
    risk_manager = DirectionalRiskManager(db_store)
    position_manager = DirectionalPositionManager(db_store)
    entry_gate = DirectionalEntryGate(
        db_store, EntryGateLimits.from_config(cfg)
    )

    indicators = cfg["indicators"]
    regime_cfg = cfg["regime"]
    regime_thresholds = RegimeThresholds(
        adx_sideways_max=float(regime_cfg["adx_sideways_max"]),
        adx_weak_min=float(regime_cfg["adx_weak_min"]),
        adx_strong_min=float(regime_cfg["adx_strong_min"]),
        atr_pct_extreme_min=float(regime_cfg["atr_pct_extreme_min"]),
        max_extension_atr=float(regime_cfg.get("max_extension_atr", 0.0)),
    )
    market_data_config = DirectionalMarketDataConfig(
        ema_fast_period=int(indicators["ema_fast_period"]),
        ema_slow_period=int(indicators["ema_slow_period"]),
        adx_period=int(indicators["adx_period"]),
        atr_period=int(indicators["atr_period"]),
        slope_lookback=int(indicators["slope_lookback"]),
        volume_lookback=int(indicators["volume_lookback"]),
        minimum_volume_ratio_15m=float(cfg["entry"]["minimum_volume_ratio_15m"]),
        stop_buffer_atr=float(cfg["stop"]["buffer_atr"]),
        stop_min_regime_atr=float(cfg["stop"].get("min_regime_atr", 0.0)),
        cost_per_unit_usdt=0.0,
        minimum_net_reward_risk=float(cfg["take_profit"]["minimum_net_reward_risk"]),
        structure_break_tolerance_pct=float(
            cfg["entry"].get("structure_break_tolerance_pct", 0.0)
        ),
        allow_bias_without_alignment=bool(
            regime_cfg.get("allow_bias_without_alignment", False)
        ),
        candle_limit_4h=int(indicators["candle_limit_4h"]),
        candle_limit_1h=int(indicators["candle_limit_1h"]),
        candle_limit_15m=int(indicators["candle_limit_15m"]),
        candle_limit_1d=int(indicators.get("candle_limit_1d", 0)),
        daily_ema_period=int(regime_cfg.get("daily_ema_period", 0)),
        swing_left_bars=int(indicators["swing_left_bars"]),
        swing_right_bars=int(indicators["swing_right_bars"]),
        max_candle_staleness_intervals=float(indicators["max_candle_staleness_intervals"]),
        max_ticker_staleness_ms=int(indicators["max_ticker_staleness_ms"]),
    )
    urgency_cfg = cfg["execution_5m"]
    urgency = ExecutionUrgencyConfig(
        body_threshold_pct=float(urgency_cfg["body_threshold_pct"]),
        volume_ratio_threshold=float(urgency_cfg["volume_ratio_threshold"]),
        max_chase_pct=float(urgency_cfg["max_chase_pct"]),
        volume_lookback=int(indicators["volume_lookback"]),
    )
    runner_components = {}
    market_data_providers = {}
    exit_managers = {}
    protection_adapters = {}
    symbol_market_types = {}
    symbol_routes = {}

    spot_candidates = []

    def build_route_component(exchange_name, market_type):
        client = routes[(exchange_name, market_type)]
        order_adapter = CCXTDirectionalOrderAdapter(client, market_type)
        protection_adapter = CCXTTriggerProtectionAdapter(client, market_type)
        protection_adapters[(exchange_name, market_type)] = protection_adapter
        cost_provider = lambda symbol, price, ex=exchange_name, mt=market_type: (
            constraints_provider.cost_per_base_unit(ex, symbol, mt, price)
        )
        market_data_provider = RedisDirectionalMarketDataProvider(
            client, redis_client, exchange_name, market_type,
            regime_thresholds, market_data_config, cost_provider,
        )
        market_data_providers[(exchange_name, market_type)] = market_data_provider
        order_executor = DirectionalOrderExecutor(
            db_store, position_manager, risk_manager,
            order_adapter, protection_adapter, redis_client,
            entry_fill_wait_seconds=float(urgency_cfg.get("entry_fill_wait_seconds", 0)),
            fill_poll_interval_seconds=float(
                urgency_cfg.get("entry_fill_poll_interval_seconds", 2)
            ),
            funding_provider=(
                CCXTFundingProvider(client)
                if market_type == "linear_perpetual" else None
            ),
        )

        def execution_config_for(symbol, entry_price, ex=exchange_name, mt=market_type):
            market_constraints = constraints_provider.constraints(ex, symbol, mt, entry_price)
            return ExecutionConfig(
                max_spread_pct=float(urgency_cfg["max_spread_pct"]),
                max_slippage_pct=float(urgency_cfg["max_slippage_pct"]),
                min_depth_multiple=float(urgency_cfg["min_depth_multiple"]),
                market_urgency_threshold=float(urgency_cfg["market_urgency_threshold"]),
                tick_size=market_constraints.price_tick_size,
                passive_offset_ticks=int(urgency_cfg.get("passive_offset_ticks", 0)),
                entry_liquidity_mode=str(urgency_cfg.get("entry_liquidity_mode", "passive")),
            )

        shared_market_data = RedisDirectionalExecutionMarketData(
            client, redis_client, exchange_name, market_type,
            max_orderbook_age_ms=int(urgency_cfg.get("max_orderbook_age_ms", 15_000)),
        )
        optimizer = CCXTExecutionOptimizer(
            shared_market_data, urgency, execution_config_for,
            orderbook_limit=int(indicators["orderbook_limit"]),
            candle_limit_5m=int(indicators["candle_limit_5m"]),
            max_candle_staleness_intervals=float(indicators.get("max_candle_staleness_intervals", 2.0)),
        )
        preflight_optimizer = CCXTExecutionOptimizer(
            client, urgency, execution_config_for,
            orderbook_limit=int(indicators["orderbook_limit"]),
            candle_limit_5m=int(indicators["candle_limit_5m"]),
            max_candle_staleness_intervals=float(indicators.get("max_candle_staleness_intervals", 2.0)),
        )
        return {
            "market_data_provider": market_data_provider,
            "exchange_name": exchange_name,
            "market_type": market_type,
            "protection_adapter": protection_adapter,
            "execution_optimizer": optimizer,
            "execution_preflight_optimizer": preflight_optimizer,
            "order_executor": order_executor,
        }

    for exchange_name in spot_exchange_names:
        if (exchange_name, "spot") not in routes:
            continue
        if (
            not auto_futures and exchange_name == futures_exchange_name
            and not cfg.get("allow_same_exchange", False)
        ):
            continue
        component = build_route_component(exchange_name, "spot")
        component["symbol_routes"] = {
            base: route["spot_long"] for base, route in cfg["symbol_routes"].items()
        } if cfg["universe_mode"] == "configured" else {}
        try:
            if (exchange_name, "spot") not in balance_params:
                raise ValueError("explicit risk.balance_params entry is required for this Spot venue")
            for base_symbol in configured_symbols:
                spot_symbol = component["symbol_routes"][base_symbol]
                market = routes[(exchange_name, "spot")].market(spot_symbol)
                if (
                    not market or market.get("spot") is not True
                    or market.get("active") is not True
                    or str(market.get("quote") or "").upper() != "USDT"
                ):
                    raise ValueError("active USDT cash Spot market unavailable")
                constraints_provider.constraints(
                    exchange_name, spot_symbol, "spot", 1.0
                )
        except Exception as exc:
            logger.info("Skipping Spot LONG venue %s: %s", exchange_name, exc)
            market_data_providers.pop((exchange_name, "spot"), None)
            protection_adapters.pop((exchange_name, "spot"), None)
            continue
        spot_candidates.append(component)

    min_venues = int(cfg.get("min_venues", 2))
    if len(spot_candidates) < min_venues:
        raise RuntimeError(
            f"Spot LONG requires at least {min_venues} connected CEX(s) with active "
            "USDT Spot markets and explicit balance parameters"
        )
    runner_components[DirectionalAction.SPOT_LONG] = spot_candidates[0]

    futures_candidates = []
    for exchange_name in futures_exchange_names:
        if (exchange_name, "linear_perpetual") not in routes:
            continue
        try:
            component = build_route_component(exchange_name, "linear_perpetual")
            component["symbol_routes"] = {
                base: route["futures_short"] for base, route in cfg["symbol_routes"].items()
            } if cfg["universe_mode"] == "configured" else {}
            if (exchange_name, "linear_perpetual") not in balance_params:
                raise ValueError("explicit risk.balance_params entry is required for this Futures venue")
            client = routes[(exchange_name, "linear_perpetual")]
            for base_symbol in configured_symbols:
                futures_symbol = component["symbol_routes"][base_symbol]
                market = client.market(futures_symbol)
                if (
                    not market or market.get("swap") is not True
                    or market.get("linear") is not True
                    or market.get("active") is not True
                    or str(market.get("quote") or "").upper() != "USDT"
                    or str(market.get("settle") or "").upper() != "USDT"
                ):
                    raise ValueError(
                        f"active linear USDT-settled Futures contract unavailable: {futures_symbol}"
                    )
                constraints_provider.constraints(
                    exchange_name, futures_symbol, "linear_perpetual", 1.0
                )
            futures_candidates.append(component)
        except Exception as exc:
            logger.info("Skipping Futures SHORT venue %s: %s", exchange_name, exc)
            market_data_providers.pop((exchange_name, "linear_perpetual"), None)
            protection_adapters.pop((exchange_name, "linear_perpetual"), None)

    if len(futures_candidates) < min_venues:
        raise RuntimeError(
            f"Futures SHORT requires at least {min_venues} connected CEX(s) with active "
            "linear USDT contracts and explicit balance parameters"
        )
    runner_components[DirectionalAction.FUTURES_SHORT] = futures_candidates[0]

    for base_symbol in configured_symbols:
        route_cfg = cfg["symbol_routes"][base_symbol]
        spot_symbol = route_cfg["spot_long"]
        futures_symbol = route_cfg["futures_short"]
        symbol_routes[base_symbol] = {
            DirectionalAction.SPOT_LONG: spot_symbol,
            DirectionalAction.FUTURES_SHORT: futures_symbol,
        }
        for exchange_name, market_type, symbol in (
            *((item["exchange_name"], "spot", spot_symbol) for item in spot_candidates),
            *((item["exchange_name"], "linear_perpetual", item["symbol_routes"][base_symbol])
              for item in futures_candidates),
        ):
            market_constraints = constraints_provider.constraints(
                exchange_name, symbol, market_type, 1.0
            )
            symbol_market_types[(exchange_name, symbol)] = market_type
            exit_managers[(exchange_name, market_type, symbol)] = DirectionalExitManager(
                db_store, position_manager, risk_manager,
                CCXTDirectionalOrderAdapter(routes[(exchange_name, market_type)], market_type),
                protection_adapters[(exchange_name, market_type)],
                redis_client,
                stop_buffer_atr=float(cfg["stop"]["buffer_atr"]),
                quantity_step=float(market_constraints.base_quantity_step),
                minimum_quantity=float(market_constraints.base_minimum_quantity),
                tp1_fraction=cfg["take_profit"].get("tp1_fraction"),
                price_tolerance=float(market_constraints.price_tick_size),
                funding_provider=(
                    CCXTFundingProvider(routes[(exchange_name, market_type)])
                    if market_type == "linear_perpetual" else None
                ),
            )

    def exit_manager_for_position(position):
        exchange_name = str(position["exchange"])
        market_type = str(position["market_type"])
        symbol = str(position["symbol"])
        cache_key = (exchange_name, market_type, symbol)
        existing = exit_managers.get(cache_key)
        if existing is not None:
            return existing
        client = routes.get((exchange_name, market_type))
        protection_adapter = protection_adapters.get((exchange_name, market_type))
        if client is None or protection_adapter is None:
            raise RuntimeError(f"exit route unavailable for {exchange_name}:{market_type}")
        entry_price = float(position.get("entry_price") or 0)
        market_constraints = constraints_provider.constraints(
            exchange_name, symbol, market_type, entry_price
        )
        manager = DirectionalExitManager(
            db_store, position_manager, risk_manager,
            CCXTDirectionalOrderAdapter(client, market_type), protection_adapter,
            redis_client,
            stop_buffer_atr=float(cfg["stop"]["buffer_atr"]),
            quantity_step=float(market_constraints.base_quantity_step),
            minimum_quantity=float(market_constraints.base_minimum_quantity),
            tp1_fraction=cfg["take_profit"].get("tp1_fraction"),
            price_tolerance=float(market_constraints.price_tick_size),
            funding_provider=(
                CCXTFundingProvider(client)
                if market_type == "linear_perpetual" else None
            ),
        )
        exit_managers[cache_key] = manager
        symbol_market_types[(exchange_name, symbol)] = market_type
        return manager

    runner = DirectionalRunner(
        symbols=cfg["symbols"],
        config=DirectionalRunnerConfig(
            risk_pct=float(risk_cfg["risk_pct"]),
            max_trade_risk_usdt=float(risk_cfg["max_trade_risk_usdt"]),
            futures_margin_buffer_pct=float(risk_cfg["futures_margin_buffer_pct"]),
            min_venues=min_venues,
        ),
        components=runner_components,
        risk_snapshot_provider=risk_snapshot_provider,
        constraints_provider=constraints_provider,
        redis_client=redis_client,
        symbol_routes=symbol_routes,
        spot_candidates=spot_candidates,
        futures_candidates=futures_candidates,
        universe_mode=str(cfg["universe_mode"]),
        entry_gate=entry_gate,
    )
    position_monitor = DirectionalPositionMonitor(
        db_store, market_data_providers, exit_managers, redis_client,
        interval_seconds=float(cfg["runtime"]["monitor_interval_seconds"]),
        exit_manager_factory=exit_manager_for_position,
        active_routes=set(routes),
    )
    exchange_state_provider = CCXTDirectionalExchangeStateProvider(
        routes, protection_adapters, symbol_market_types
    )
    reconciler = DirectionalReconciler(
        db_store, redis_client, exchange_state_provider,
        quantity_tolerance=1e-8, stop_price_tolerance=1e-8,
        active_routes=set(routes),
        # Venue amount rounding leaves a relative, not absolute, gap: tracked
        # 0.28563 vs exchange 0.28563408 was reported as exposure drift and
        # flipped a healthy position to EMERGENCY_EXIT. 1e-4 absorbs rounding
        # (observed worst 1.4e-5) while a real partial fill or vanished
        # position differs by orders of magnitude more.
        relative_quantity_tolerance=1e-4,
    )
    # SUBMISSION_UNKNOWN resolution is wired through a per-position adapter
    # lookup; the reconciler consults it before reporting unresolved entries.
    reconciler.resolve_unresolved_entry_callback = build_unresolved_entry_resolver(
        routes, db_store, position_manager, risk_manager, redis_client,
    )
    recovery = DirectionalRecovery(reconciler, db_store)
    configured_scan_interval = float(cfg["runtime"]["scan_interval_seconds"])
    candidate_poll_interval = float(cfg["runtime"].get("candidate_poll_interval_seconds", 30.0))
    scan_interval = min(configured_scan_interval, candidate_poll_interval)
    return DirectionalRuntime(
        runner, position_monitor, reconciler, recovery,
        scan_interval_seconds=scan_interval,
        reconcile_interval_seconds=float(cfg["runtime"]["reconcile_interval_seconds"]),
    )
