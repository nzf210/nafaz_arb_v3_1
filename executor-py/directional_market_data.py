"""CCXT OHLCV provider for closed 4H/1H/15M directional signal inputs."""

from dataclasses import dataclass
import math
import time
from typing import Any, Optional, Sequence

from directional_engine import SignalEvaluation, evaluate_directional_signal
from directional_indicators import (
    adx_series, atr_series, build_regime_metrics, build_structure_candles,
    confirmed_swing_levels, ema, normalize_closed_ohlcv,
    validate_closed_candle_freshness, volume_ratio,
)
from directional_regime import (
    DirectionalAction, RegimeThresholds, classify_market_regime, resolve_entry_action,
)


@dataclass(frozen=True)
class DirectionalMarketDataConfig:
    ema_fast_period: int
    ema_slow_period: int
    adx_period: int
    atr_period: int
    slope_lookback: int
    volume_lookback: int
    minimum_volume_ratio_15m: float
    stop_buffer_atr: float
    cost_per_unit_usdt: float
    minimum_net_reward_risk: float
    structure_break_tolerance_pct: float = 0.0
    allow_bias_without_alignment: bool = False
    candle_limit_4h: int = 120
    candle_limit_1h: int = 120
    candle_limit_15m: int = 120
    candle_limit_1d: int = 0
    daily_ema_period: int = 0
    swing_left_bars: int = 2
    swing_right_bars: int = 2
    stop_min_regime_atr: float = 0.0
    max_candle_staleness_intervals: Optional[float] = None
    max_ticker_staleness_ms: Optional[int] = None

    def __post_init__(self):
        if self.ema_fast_period < 1 or self.ema_slow_period <= self.ema_fast_period:
            raise ValueError("EMA periods must satisfy 1 <= fast < slow")
        if self.adx_period < 2 or self.atr_period < 1 or self.slope_lookback < 1:
            raise ValueError("indicator periods must be positive")
        numeric_values = (
            self.minimum_volume_ratio_15m, self.stop_buffer_atr,
            self.cost_per_unit_usdt, self.minimum_net_reward_risk,
            self.structure_break_tolerance_pct,
        )
        if not all(math.isfinite(value) for value in numeric_values):
            raise ValueError("directional market-data thresholds must be finite")
        if self.volume_lookback < 1 or self.minimum_volume_ratio_15m <= 0:
            raise ValueError("volume confirmation configuration is invalid")
        if self.stop_buffer_atr <= 0 or self.cost_per_unit_usdt < 0 or self.minimum_net_reward_risk <= 0:
            raise ValueError("stop, cost, or reward/risk configuration is invalid")
        if not 0 <= self.structure_break_tolerance_pct <= 5:
            raise ValueError("structure break tolerance must be between 0 and 5 percent")
        if not isinstance(self.allow_bias_without_alignment, bool):
            raise ValueError("allow_bias_without_alignment must be a boolean")
        if min(self.candle_limit_4h, self.candle_limit_1h, self.candle_limit_15m) < 10:
            raise ValueError("candle limits must be >= 10")
        if self.candle_limit_1d < 0 or self.daily_ema_period < 0:
            raise ValueError("daily candle limit and EMA period must be >= 0")
        if (self.candle_limit_1d == 0) != (self.daily_ema_period == 0):
            raise ValueError("daily timeframe requires both candle limit and EMA period")
        if self.candle_limit_1d and self.candle_limit_1d < self.daily_ema_period + 1:
            raise ValueError("daily candle limit must exceed the daily EMA period")
        if self.swing_left_bars < 1 or self.swing_right_bars < 1:
            raise ValueError("swing windows must be >= 1")
        if not math.isfinite(self.stop_min_regime_atr) or self.stop_min_regime_atr < 0:
            raise ValueError("stop minimum regime ATR must be finite and >= 0")
        if self.max_candle_staleness_intervals is not None and (
            not math.isfinite(self.max_candle_staleness_intervals)
            or self.max_candle_staleness_intervals <= 0
        ):
            raise ValueError("max candle staleness intervals must be > 0")
        if self.max_ticker_staleness_ms is not None and self.max_ticker_staleness_ms <= 0:
            raise ValueError("max ticker staleness must be > 0")


@dataclass(frozen=True)
class DirectionalPositionMarketSnapshot:
    current_price: float
    regime: Any
    atr_1h: float
    swing_low_1h: Optional[float]
    swing_high_1h: Optional[float]


class CCXTDirectionalMarketDataProvider:
    def __init__(
        self,
        exchange: Any,
        regime_thresholds: RegimeThresholds,
        config: DirectionalMarketDataConfig,
        cost_per_unit_provider=None,
        clock_ms=None,
    ):
        self.exchange = exchange
        self.regime_thresholds = regime_thresholds
        self.config = config
        self.cost_per_unit_provider = cost_per_unit_provider
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))

    def _fetch_closed(self, symbol: str, timeframe: str, limit: int):
        raw = self.exchange.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit)
        # Redis snapshot exchanges already return only closed candles; dropping
        # the last row there would discard the newest closed candle and break
        # Go/Python signal-timestamp agreement. Raw CCXT responses may still
        # carry a forming candle, so they keep the drop.
        drop_forming = not getattr(self.exchange, "returns_closed_candles", False)
        candles = normalize_closed_ohlcv(raw, drop_forming=drop_forming)
        if self.config.max_candle_staleness_intervals is not None:
            timeframe_ms = {
                "1d": 86_400_000, "4h": 14_400_000, "1h": 3_600_000, "15m": 900_000,
            }.get(timeframe)
            if timeframe_ms is None:
                raise ValueError(f"unsupported freshness timeframe: {timeframe}")
            validate_closed_candle_freshness(
                candles, timeframe_ms, self.clock_ms(),
                self.config.max_candle_staleness_intervals,
            )
        return candles

    def evaluate(self, symbol: str) -> SignalEvaluation:
        try:
            candles_4h = self._fetch_closed(symbol, "4h", self.config.candle_limit_4h)
            metrics_4h = build_regime_metrics(
                candles_4h,
                self.config.ema_fast_period,
                self.config.ema_slow_period,
                self.config.adx_period,
                self.config.atr_period,
                self.config.slope_lookback,
            )
            regime = classify_market_regime(metrics_4h, self.regime_thresholds)
            action = resolve_entry_action(
                regime, metrics_4h, self.config.allow_bias_without_alignment,
                self.regime_thresholds.max_extension_atr,
            )
            if action == DirectionalAction.NO_ENTRY:
                if resolve_entry_action(
                    regime, metrics_4h,
                    self.config.allow_bias_without_alignment, 0.0,
                ) != DirectionalAction.NO_ENTRY:
                    return SignalEvaluation(None, "regime_blocks_entry:overextended")
                return SignalEvaluation(None, f"regime_blocks_entry:{regime.value}")
            daily_reason = self._daily_trend_veto(symbol, action)
            if daily_reason:
                return SignalEvaluation(None, daily_reason)

            candles_1h = self._fetch_closed(symbol, "1h", self.config.candle_limit_1h)
            structure_1h = build_structure_candles(candles_1h)
            highs_1h, lows_1h = confirmed_swing_levels(
                structure_1h, self.config.swing_left_bars, self.config.swing_right_bars
            )
            atr_1h_values = atr_series(
                [c[2] for c in candles_1h],
                [c[3] for c in candles_1h],
                [c[4] for c in candles_1h],
                self.config.atr_period,
            )
            atr_1h = atr_1h_values[-1]
            if atr_1h is None:
                return SignalEvaluation(None, "1h_atr_warmup_incomplete")

            candles_15m = self._fetch_closed(symbol, "15m", self.config.candle_limit_15m)
            structure_15m = build_structure_candles(candles_15m)
            highs_15m, lows_15m = confirmed_swing_levels(
                structure_15m, self.config.swing_left_bars, self.config.swing_right_bars
            )
            trigger = (highs_15m[-1] if highs_15m else None) if action == DirectionalAction.SPOT_LONG else (lows_15m[-1] if lows_15m else None)
            if trigger is None:
                return SignalEvaluation(None, "15m_structure_trigger_unavailable")

            close_15m = candles_15m[-1][4]
            volume_ratio_15m = volume_ratio(candles_15m, self.config.volume_lookback)
            targets = (
                [level for level in highs_1h if level > close_15m]
                if action == DirectionalAction.SPOT_LONG
                else [level for level in lows_1h if level < close_15m]
            )
            return evaluate_directional_signal(
                regime_metrics_4h=metrics_4h,
                regime_thresholds=self.regime_thresholds,
                candles_1h=structure_1h,
                close_15m=close_15m,
                trigger_level_15m=trigger,
                volume_ratio_15m=volume_ratio_15m,
                minimum_volume_ratio_15m=self.config.minimum_volume_ratio_15m,
                atr_1h=atr_1h,
                stop_buffer_atr=self.config.stop_buffer_atr,
                structural_targets_1h=targets,
                cost_per_unit_usdt=(
                    self.cost_per_unit_provider(symbol, close_15m)
                    if self.cost_per_unit_provider is not None
                    else self.config.cost_per_unit_usdt
                ),
                minimum_net_reward_risk=self.config.minimum_net_reward_risk,
                signal_timestamp_ms=int(candles_15m[-1][0]),
                structure_break_tolerance_pct=self.config.structure_break_tolerance_pct,
                allow_bias_without_alignment=self.config.allow_bias_without_alignment,
                stop_min_regime_atr=self.config.stop_min_regime_atr,
            )
        except Exception as exc:
            return SignalEvaluation(None, f"market_data_unavailable_or_invalid:{exc}")

    def _daily_trend_veto(self, symbol: str, action: DirectionalAction) -> Optional[str]:
        """Block entries fighting the daily trend.

        The 4H regime cannot see a crashed daily chart: a bounce off a -90%
        daily history still classifies BULLISH_STRONG and a washed-out low
        still classifies BEARISH_STRONG. A daily EMA is the cheapest higher-
        timeframe filter. Disabled when daily_ema_period is 0; a missing or
        stale daily series fails closed because the filter would be blind.
        """
        if self.config.daily_ema_period == 0:
            return None
        try:
            candles_1d = self._fetch_closed(symbol, "1d", self.config.candle_limit_1d)
        except Exception as exc:
            return f"daily_trend_unavailable:{exc}"
        daily_ema = ema([c[4] for c in candles_1d], self.config.daily_ema_period)[-1]
        if daily_ema is None or not math.isfinite(daily_ema) or daily_ema <= 0:
            return "daily_trend_ema_warmup_incomplete"
        close_1d = candles_1d[-1][4]
        if action == DirectionalAction.SPOT_LONG and close_1d < daily_ema:
            return "daily_trend_veto:long_against_downtrend"
        if action != DirectionalAction.SPOT_LONG and close_1d > daily_ema:
            return "daily_trend_veto:short_against_uptrend"
        return None

    def monitor(self, symbol: str) -> DirectionalPositionMarketSnapshot:
        """Fetch fresh 4H regime, 1H structure/ATR, and current ticker for open positions."""
        candles_4h = self._fetch_closed(symbol, "4h", self.config.candle_limit_4h)
        metrics_4h = build_regime_metrics(
            candles_4h,
            self.config.ema_fast_period,
            self.config.ema_slow_period,
            self.config.adx_period,
            self.config.atr_period,
            self.config.slope_lookback,
        )
        regime = classify_market_regime(metrics_4h, self.regime_thresholds)
        candles_1h = self._fetch_closed(symbol, "1h", self.config.candle_limit_1h)
        structure_1h = build_structure_candles(candles_1h)
        highs, lows = confirmed_swing_levels(
            structure_1h, self.config.swing_left_bars, self.config.swing_right_bars
        )
        atr_values = atr_series(
            [c[2] for c in candles_1h],
            [c[3] for c in candles_1h],
            [c[4] for c in candles_1h],
            self.config.atr_period,
        )
        atr_1h = atr_values[-1]
        if atr_1h is None:
            raise ValueError("1H ATR warm-up is incomplete")
        ticker = self.exchange.fetch_ticker(symbol)
        if self.config.max_ticker_staleness_ms is not None:
            ticker_timestamp = ticker.get("timestamp")
            if ticker_timestamp is None:
                raise ValueError("ticker timestamp unavailable")
            age_ms = self.clock_ms() - int(ticker_timestamp)
            if age_ms < -1000 or age_ms > self.config.max_ticker_staleness_ms:
                raise ValueError("ticker data is stale or from the future")
        current_price = ticker.get("last") or ticker.get("close")
        if current_price is None or not math.isfinite(float(current_price)) or float(current_price) <= 0:
            raise ValueError("current ticker price is unavailable or invalid")
        current_price = float(current_price)
        # Anchor trailing levels to the live price. The newest swing can be on
        # the wrong side of price and would otherwise tighten the stop through
        # the market.
        below = [level for level in lows if level < current_price]
        above = [level for level in highs if level > current_price]
        return DirectionalPositionMarketSnapshot(
            current_price=current_price,
            regime=regime,
            atr_1h=float(atr_1h),
            swing_low_1h=max(below) if below else None,
            swing_high_1h=min(above) if above else None,
        )



class _RedisSnapshotExchange:
    """CCXT-shaped OHLCV reader backed by fresh Go Market Scanner snapshots."""

    def __init__(
        self, exchange: Any, redis_client: Any, exchange_name: str,
        clock_ms=None, max_snapshot_age_ms: int = 180_000,
    ):
        if max_snapshot_age_ms <= 0:
            raise ValueError("max_snapshot_age_ms must be > 0")
        self.exchange = exchange
        self.redis = redis_client
        self.exchange_name = str(exchange_name)
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.max_snapshot_age_ms = int(max_snapshot_age_ms)
        # fetch_ohlcv filters to closed=True rows, so consumers must not drop
        # the last row again (see normalize_closed_ohlcv drop_forming).
        self.returns_closed_candles = True

    def _snapshot(self, symbol: str):
        import json
        key = f"directional:opportunity:{self.exchange_name}:{symbol}"
        raw = self.redis.get(key)
        if raw is None:
            raise ValueError(f"Directional market snapshot missing: {key}")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        payload = json.loads(raw)
        if payload.get("schema_version") != "directional.v1":
            raise ValueError("Directional market snapshot schema version is unsupported")
        if payload.get("exchange") != self.exchange_name or payload.get("symbol") != symbol:
            raise ValueError("Directional market snapshot identity mismatch")
        market_data = payload.get("market_data")
        if not isinstance(market_data, dict):
            raise ValueError("Directional market snapshot market_data is invalid")
        snapshot_timestamp_ms = market_data.get("snapshot_timestamp_ms")
        if (
            not isinstance(snapshot_timestamp_ms, int)
            or isinstance(snapshot_timestamp_ms, bool)
            or snapshot_timestamp_ms <= 0
        ):
            raise ValueError("Directional market snapshot timestamp is missing or invalid")
        age_ms = int(self.clock_ms()) - snapshot_timestamp_ms
        if age_ms < -1000 or age_ms > self.max_snapshot_age_ms:
            raise ValueError("Directional market snapshot is stale or from the future")
        return payload

    def fetch_ohlcv(self, symbol: str, timeframe: str = "1h", limit: int = 100):
        payload = self._snapshot(symbol)
        candles = payload.get("market_data", {}).get("candles", {}).get(timeframe)
        if not isinstance(candles, list) or not candles:
            raise ValueError(f"Directional {timeframe} candles unavailable in Redis snapshot")
        ordered = sorted(candles, key=lambda row: int(row.get("timestamp_ms", 0)))
        rows = []
        for candle in ordered[-int(limit):]:
            if not candle.get("closed"):
                continue
            rows.append([
                int(candle["timestamp_ms"]), float(candle["open"]),
                float(candle["high"]), float(candle["low"]),
                float(candle["close"]), float(candle["volume"]),
            ])
        if not rows:
            raise ValueError(f"Directional {timeframe} has no closed candles")
        return rows

    def fetch_ticker(self, symbol: str):
        # Position monitoring may use a live ticker; entry OHLCV remains Redis-backed.
        return self.exchange.fetch_ticker(symbol)


class RedisDirectionalMarketDataProvider:
    """Requires a fresh Go Directional candidate, then revalidates its setup in Python.

    Entry OHLCV is read from the same Redis snapshot as the Go scanner. The
    existing CCXT provider remains only for open-position monitoring/ticker data.
    """

    def __init__(
        self, exchange: Any, redis_client: Any, exchange_name: str,
        market_type: str, regime_thresholds: RegimeThresholds,
        config: DirectionalMarketDataConfig, cost_per_unit_provider=None,
        clock_ms=None,
    ):
        self.redis = redis_client
        self.exchange_name = str(exchange_name)
        raw_market_type = str(market_type)
        self.market_type = "linear_perp" if raw_market_type == "linear_perpetual" else raw_market_type
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        snapshot_exchange = _RedisSnapshotExchange(exchange, redis_client, self.exchange_name, self.clock_ms)
        self.entry_provider = CCXTDirectionalMarketDataProvider(
            snapshot_exchange, regime_thresholds, config, cost_per_unit_provider, self.clock_ms
        )
        self.monitor_provider = CCXTDirectionalMarketDataProvider(
            exchange, regime_thresholds, config, cost_per_unit_provider, self.clock_ms
        )

    def evaluate(self, symbol: str) -> SignalEvaluation:
        import json
        from directional_regime import DirectionalAction
        key = f"directional:candidate:latest:{self.exchange_name}:{symbol}"
        try:
            raw = self.redis.get(key)
            if raw is None:
                return SignalEvaluation(None, "go_directional_candidate_missing")
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8")
            candidate = json.loads(raw)
            if candidate.get("schema_version") != "directional.v1" or (
                candidate.get("stage") != "market_screen"
                or candidate.get("requires_python_validation") is not True
            ):
                return SignalEvaluation(None, "go_directional_candidate_schema_or_stage_invalid")
            if (
                int(candidate.get("screening_ema_fast_period", 0)) != self.entry_provider.config.ema_fast_period
                or int(candidate.get("screening_ema_slow_period", 0)) != self.entry_provider.config.ema_slow_period
            ):
                return SignalEvaluation(None, "go_directional_candidate_screening_config_mismatch")
            if candidate.get("exchange") != self.exchange_name or candidate.get("symbol") != symbol:
                return SignalEvaluation(None, "go_directional_candidate_identity_mismatch")
            if candidate.get("market_type") != self.market_type:
                return SignalEvaluation(None, "go_directional_candidate_market_type_mismatch")
            now_ms = int(self.clock_ms())
            generated_at_ms = int(candidate.get("generated_at_ms", 0))
            expires_at_ms = int(candidate.get("expires_at_ms", 0))
            signal_timestamp_ms = int(candidate.get("signal_timestamp_ms", 0))
            if generated_at_ms <= 0 or generated_at_ms > now_ms + 1000 or (
                expires_at_ms <= now_ms or expires_at_ms <= generated_at_ms
                or expires_at_ms - generated_at_ms > 30 * 60 * 1000
            ):
                return SignalEvaluation(None, "go_directional_candidate_expired_or_invalid_time")
            if signal_timestamp_ms <= 0:
                return SignalEvaluation(None, "go_directional_candidate_timestamp_invalid")
            snapshot = self.entry_provider.exchange._snapshot(symbol)
            if snapshot.get("market_type") != self.market_type:
                return SignalEvaluation(None, "go_directional_snapshot_market_type_mismatch")
            if snapshot.get("opportunity_id") != candidate.get("opportunity_id"):
                return SignalEvaluation(None, "go_directional_snapshot_opportunity_mismatch")
            candles_15m = snapshot.get("market_data", {}).get("candles", {}).get("15m", [])
            closed_15m = [row for row in candles_15m if row.get("closed")]
            if not closed_15m:
                return SignalEvaluation(None, "go_directional_candidate_snapshot_missing_15m")
            latest_15m = max(closed_15m, key=lambda row: int(row.get("timestamp_ms", 0)))
            if int(latest_15m.get("timestamp_ms", 0)) != signal_timestamp_ms:
                return SignalEvaluation(None, "go_directional_candidate_snapshot_advanced")
            evaluation = self.entry_provider.evaluate(symbol)
            if evaluation.signal is None:
                return evaluation
            expected = (
                DirectionalAction.SPOT_LONG.value
                if self.market_type == "spot"
                else DirectionalAction.FUTURES_SHORT.value
            )
            if evaluation.signal.action.value != expected or candidate.get("action") != expected:
                return SignalEvaluation(None, "go_python_directional_action_mismatch")
            if int(evaluation.signal.signal_timestamp_ms or 0) != signal_timestamp_ms:
                return SignalEvaluation(None, "go_python_directional_timestamp_mismatch")
            return evaluation
        except Exception as exc:
            return SignalEvaluation(None, f"go_directional_snapshot_unavailable_or_invalid:{exc}")

    def monitor(self, symbol: str) -> DirectionalPositionMarketSnapshot:
        return self.monitor_provider.monitor(symbol)


class RedisDirectionalExecutionMarketData:
    """Read execution-comparison candles and books published by the Hedge scanner."""

    def __init__(
        self, exchange: Any, redis_client: Any, exchange_name: str,
        market_type: str, max_orderbook_age_ms: int = 15_000, clock_ms=None,
    ):
        if max_orderbook_age_ms <= 0:
            raise ValueError("max_orderbook_age_ms must be > 0")
        self.exchange = exchange
        self.redis = redis_client
        self.exchange_name = str(exchange_name)
        self.market_type = (
            "linear_perp" if str(market_type) == "linear_perpetual" else str(market_type)
        )
        self.max_orderbook_age_ms = int(max_orderbook_age_ms)
        self.clock_ms = clock_ms or (lambda: int(time.time() * 1000))
        self.snapshot_exchange = _RedisSnapshotExchange(
            exchange, redis_client, self.exchange_name
        )
        # Execution OHLCV also comes from the closed-only Redis snapshot.
        self.returns_closed_candles = True

    def fetch_ohlcv(self, symbol: str, timeframe: str = "5m", limit: int = 30):
        return self.snapshot_exchange.fetch_ohlcv(symbol, timeframe, limit)

    def fetch_order_book(self, symbol: str, limit: int = 20):
        import json

        key = f"directional:market:book:{self.exchange_name}:{symbol}"
        raw = self.redis.get(key)
        if raw is None:
            raise ValueError(f"shared scanner orderbook missing: {key}")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8")
        payload = json.loads(raw)
        if payload.get("schema_version") != "directional.market_book.v1":
            raise ValueError("shared scanner orderbook schema is unsupported")
        if payload.get("exchange") != self.exchange_name or payload.get("symbol") != symbol:
            raise ValueError("shared scanner orderbook identity mismatch")
        market_type = str(payload.get("market_type", ""))
        if market_type == "linear_perpetual":
            market_type = "linear_perp"
        if market_type != self.market_type:
            raise ValueError("shared scanner orderbook market type mismatch")
        timestamp_ms = int(payload.get("timestamp_ms", 0))
        age_ms = int(self.clock_ms()) - timestamp_ms
        if timestamp_ms <= 0 or age_ms < 0 or age_ms > self.max_orderbook_age_ms:
            raise ValueError("shared scanner orderbook is stale or from the future")
        def levels(name):
            rows = payload.get(name)
            if not isinstance(rows, list) or not rows:
                raise ValueError(f"shared scanner orderbook has no {name}")
            result = []
            for row in rows[:int(limit)]:
                if not isinstance(row, dict):
                    raise ValueError("shared scanner orderbook level is malformed")
                price = float(row.get("price", 0))
                quantity = float(row.get("quantity", 0))
                if not math.isfinite(price) or not math.isfinite(quantity) or price <= 0 or quantity <= 0:
                    raise ValueError("shared scanner orderbook level is invalid")
                result.append([price, quantity])
            return result

        bids = levels("bids")
        asks = levels("asks")
        if bids[0][0] <= 0 or asks[0][0] < bids[0][0]:
            raise ValueError("shared scanner orderbook is crossed or invalid")
        return {
            "symbol": symbol,
            "timestamp": timestamp_ms,
            "datetime": None,
            "nonce": None,
            "bids": bids,
            "asks": asks,
        }
