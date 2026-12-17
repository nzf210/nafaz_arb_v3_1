"""Live-parity portfolio simulator for Directional v1.

Unlike the conservative single-position replay in ``directional_backtest``,
this module models concurrent positions, the live entry throttles, TP1 profit
locking, monotonic trailing, and side-specific thesis invalidation. Stop-first
remains the conservative same-bar assumption.
"""

from datetime import datetime, timezone
import math
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from directional_backtest import (
    BacktestBar, BacktestReport, BacktestSignal, BacktestTrade,
)
from directional_portfolio_types import (
    OpenPosition, PendingEntry, PortfolioBacktestConfig,
)
from directional_regime import MarketRegime
from directional_stops import profit_lock_stop, tighten_trailing_stop


def _utc_day(timestamp_ms: int) -> str:
    return datetime.fromtimestamp(timestamp_ms / 1000, tz=timezone.utc).date().isoformat()


class DirectionalPortfolioBacktester:
    """Event-driven replay with multiple concurrent symbols and entry throttles."""

    def __init__(self, config: PortfolioBacktestConfig):
        self.config = config

    @staticmethod
    def _thesis_invalid(side: str, regime: MarketRegime) -> bool:
        if regime == MarketRegime.EXTREME_VOLATILITY:
            return True
        if side == "LONG":
            return regime in (MarketRegime.BEARISH_STRONG, MarketRegime.BEARISH_WEAK)
        return regime in (MarketRegime.BULLISH_STRONG, MarketRegime.BULLISH_WEAK)

    @staticmethod
    def _slipped(price: float, side: str, is_entry: bool, adverse_pct: float) -> float:
        adverse = adverse_pct / 100.0
        if side == "LONG":
            return price * (1 + adverse if is_entry else 1 - adverse)
        return price * (1 - adverse if is_entry else 1 + adverse)

    def _validate_signal(self, signal: BacktestSignal, side: str) -> Optional[str]:
        if side not in ("LONG", "SHORT"):
            return "invalid_side"
        if (
            (signal.market_type == "spot" and side != "LONG")
            or (signal.market_type == "linear_perpetual" and side != "SHORT")
            or signal.market_type not in ("spot", "linear_perpetual")
        ):
            return "unsupported_market_side"
        numbers = (
            signal.entry_reference, signal.initial_stop, signal.tp1_price,
            signal.contract_multiplier,
        )
        if not all(math.isfinite(value) and value > 0 for value in numbers):
            return "invalid_signal_prices"
        if (side == "LONG" and (
            signal.initial_stop >= signal.entry_reference
            or signal.tp1_price <= signal.entry_reference
            or (signal.tp2_price is not None and signal.tp2_price <= signal.tp1_price)
        )) or (side == "SHORT" and (
            signal.initial_stop <= signal.entry_reference
            or signal.tp1_price >= signal.entry_reference
            or (signal.tp2_price is not None and signal.tp2_price >= signal.tp1_price)
        )):
            return "invalid_initial_stop_or_target"
        if signal.tp2_price is not None and (
            not math.isfinite(signal.tp2_price) or signal.tp2_price <= 0
        ):
            return "invalid_tp2"
        return None

    def _forward_bars(
        self, signal: BacktestSignal, bars_by_symbol: Mapping[str, Sequence[BacktestBar]]
    ) -> Tuple[List[BacktestBar], Optional[str]]:
        bars = [
            bar for bar in bars_by_symbol.get(signal.symbol, ())
            if bar.timestamp_ms > signal.timestamp_ms
        ]
        if any(
            bars[index].timestamp_ms <= bars[index - 1].timestamp_ms
            for index in range(1, len(bars))
        ):
            return [], "non_monotonic_historical_timestamps"
        if not bars:
            return [], "no_forward_bars"
        if any(
            not all(math.isfinite(value) for value in (
                bar.open, bar.high, bar.low, bar.close, bar.atr_1h,
                bar.funding_rate_pct,
            ))
            or bar.timestamp_ms <= 0
            or min(bar.open, bar.high, bar.low, bar.close, bar.atr_1h) <= 0
            or bar.high < max(bar.open, bar.close, bar.low)
            or bar.low > min(bar.open, bar.close, bar.high)
            or any(
                value is not None and (not math.isfinite(value) or value <= 0)
                for value in (bar.swing_low_1h, bar.swing_high_1h)
            )
            for bar in bars
        ):
            return [], "invalid_historical_bar"
        return bars, None

    def run(
        self,
        signals: Sequence[BacktestSignal],
        bars_by_symbol: Mapping[str, Sequence[BacktestBar]],
    ) -> BacktestReport:
        config = self.config
        equity = config.initial_equity_usdt
        peak_equity = equity
        max_drawdown = 0.0
        daily_net: Dict[str, float] = {}
        trades: List[BacktestTrade] = []
        skipped: List[Tuple[str, str]] = []
        entries_today: Dict[str, int] = {}
        last_entry_ms: Optional[int] = None
        cooldown_until: Dict[str, int] = {}
        last_close_reason: Dict[str, str] = {}
        active: Dict[str, OpenPosition] = {}
        pending: Dict[str, PendingEntry] = {}
        bars_by_timestamp: Dict[int, Dict[str, BacktestBar]] = {}
        signals_at_ms: Dict[int, List[BacktestSignal]] = {}

        for signal in sorted(signals, key=lambda item: item.timestamp_ms):
            signals_at_ms.setdefault(signal.timestamp_ms, []).append(signal)
            side = str(signal.side).upper()
            if self._validate_signal(signal, side) is not None:
                continue
            bars, error = self._forward_bars(signal, bars_by_symbol)
            if error is None:
                for bar in bars:
                    bars_by_timestamp.setdefault(bar.timestamp_ms, {})[
                        signal.symbol
                    ] = bar

        timestamps = sorted(set(bars_by_timestamp) | set(signals_at_ms))
        for timestamp_ms in timestamps:
            # 1. Advance bars and fill entries scheduled for this bar timestamp.
            for symbol, bar in bars_by_timestamp.get(timestamp_ms, {}).items():
                was_open = symbol in active
                entry = pending.pop(symbol, None)
                if entry is not None and not was_open and entry.entry_timestamp_ms == timestamp_ms:
                    active[symbol] = OpenPosition(
                        signal=entry.signal,
                        bars=entry.bars,
                        side=entry.side,
                        entry_timestamp_ms=entry.entry_timestamp_ms,
                        entry_price=entry.entry_price,
                        initial_quantity=entry.quantity,
                        quantity=entry.quantity,
                        remaining=entry.quantity,
                        stop=entry.signal.initial_stop,
                        fees=(
                            entry.quantity * entry.entry_price
                            * entry.signal.contract_multiplier
                            * config.fee_pct_per_side / 100.0
                        ),
                        risk_budget_usdt=entry.risk_budget_usdt,
                        exit_timestamp_ms=entry.entry_timestamp_ms,
                        exit_price=entry.entry_price,
                        current_bar=bar,
                    )
                position = active.get(symbol)
                if position is not None:
                    self._advance_position(position, bar)
                    if position.remaining <= 1e-12:
                        self._close_position(
                            position, equity, trades, daily_net, cooldown_until,
                            last_close_reason,
                        )
                        equity += trades[-1].net_pnl_usdt
                        peak_equity = max(peak_equity, equity)
                        if peak_equity > 0:
                            max_drawdown = max(
                                max_drawdown,
                                (peak_equity - equity) / peak_equity * 100.0,
                            )
                        del active[symbol]

            # 2. Validate signals at this timestamp and schedule next-bar entries.
            for signal in signals_at_ms.get(timestamp_ms, []):
                side = str(signal.side).upper()
                static_error = self._validate_signal(signal, side)
                if static_error is not None:
                    skipped.append((signal.symbol, static_error))
                    continue
                bars, error = self._forward_bars(signal, bars_by_symbol)
                if error is not None:
                    skipped.append((signal.symbol, error))
                    continue
                if signal.symbol in active or signal.symbol in pending:
                    skipped.append((signal.symbol, "symbol_position_already_open"))
                    continue
                if len(active) + len(pending) >= config.max_open_positions:
                    skipped.append((signal.symbol, "max_open_positions_reached"))
                    continue
                day_key = _utc_day(signal.timestamp_ms)
                if entries_today.get(day_key, 0) >= config.max_entries_per_day:
                    skipped.append((signal.symbol, "max_entries_per_day_reached"))
                    continue
                if (
                    last_entry_ms is not None
                    and signal.timestamp_ms - last_entry_ms
                    < config.min_seconds_between_entries * 1000.0
                ):
                    skipped.append((signal.symbol, "global_entry_rate_limited"))
                    continue
                close_after = cooldown_until.get(signal.symbol)
                if close_after is not None and signal.timestamp_ms < close_after:
                    reason = last_close_reason.get(signal.symbol, "normal")
                    skipped.append((
                        signal.symbol,
                        "symbol_emergency_cooldown"
                        if reason.lower().startswith("emergency")
                        else "symbol_cooldown",
                    ))
                    continue
                day_pnl = daily_net.get(day_key, 0.0)
                daily_remaining = max(
                    0.0, config.max_daily_loss_usdt + min(0.0, day_pnl)
                )
                if daily_remaining <= 0:
                    skipped.append((signal.symbol, "daily_loss_limit_reached"))
                    continue
                if equity <= 0:
                    skipped.append((signal.symbol, "risk_budget_unavailable"))
                    continue
                entry_price = self._slipped(
                    bars[0].open, side, True,
                    config.slippage_pct_per_side + config.spread_pct_per_side,
                )
                multiplier = signal.contract_multiplier
                cost_pct = (
                    2 * config.fee_pct_per_side
                    + 2 * (config.slippage_pct_per_side + config.spread_pct_per_side)
                    + (
                        config.funding_buffer_pct
                        if signal.market_type == "linear_perpetual" else 0.0
                    )
                ) / 100.0
                cost_per_unit = entry_price * multiplier * cost_pct
                risk_per_unit = (
                    abs(entry_price - signal.initial_stop) * multiplier + cost_per_unit
                )
                risk_budget = min(
                    equity * config.risk_pct,
                    config.max_trade_risk_usdt,
                    daily_remaining,
                )
                if risk_budget <= 0 or not math.isfinite(risk_per_unit) or risk_per_unit <= 0:
                    skipped.append((signal.symbol, "risk_budget_unavailable"))
                    continue
                raw_quantity = min(
                    risk_budget / risk_per_unit,
                    config.allocation_cap_usdt / (entry_price * multiplier),
                )
                quantity = (
                    math.floor(raw_quantity / config.quantity_step + 1e-12)
                    * config.quantity_step
                )
                notional = quantity * entry_price * multiplier
                if (
                    quantity < config.minimum_quantity
                    or notional < config.minimum_notional_usdt
                ):
                    skipped.append((signal.symbol, "below_exchange_minimum"))
                    continue
                pending[signal.symbol] = PendingEntry(
                    signal=signal,
                    side=side,
                    bars=bars,
                    entry_timestamp_ms=bars[0].timestamp_ms,
                    entry_price=entry_price,
                    quantity=quantity,
                    risk_budget_usdt=risk_budget,
                    day_key=day_key,
                )
                entries_today[day_key] = entries_today.get(day_key, 0) + 1
                last_entry_ms = signal.timestamp_ms

        # Close any positions still open after the final supplied bar.
        for symbol in list(active):
            position = active.pop(symbol)
            if position.remaining > 1e-12:
                if position.current_bar is not None:
                    self._close_part(position, position.remaining, position.current_bar.close)
                    position.exit_reason = "end_of_data"
                    position.exit_timestamp_ms = position.current_bar.timestamp_ms
                self._close_position(
                    position, equity, trades, daily_net, cooldown_until,
                    last_close_reason,
                )
                equity += trades[-1].net_pnl_usdt
                peak_equity = max(peak_equity, equity)
                if peak_equity > 0:
                    max_drawdown = max(
                        max_drawdown, (peak_equity - equity) / peak_equity * 100.0
                    )

        return BacktestReport(
            initial_equity_usdt=config.initial_equity_usdt,
            ending_equity_usdt=equity,
            trades=tuple(trades),
            skipped_signals=tuple(skipped),
            max_drawdown_pct=max_drawdown,
        )

    def _close_part(self, position: OpenPosition, amount: float, raw_price: float) -> float:
        amount = min(amount, position.remaining)
        if amount <= 0:
            return raw_price
        fill_price = self._slipped(
            raw_price, position.side, False,
            self.config.slippage_pct_per_side + self.config.spread_pct_per_side,
        )
        multiplier = position.signal.contract_multiplier
        position.gross += (
            (fill_price - position.entry_price) * amount
            if position.side == "LONG"
            else (position.entry_price - fill_price) * amount
        ) * multiplier
        position.fees += (
            fill_price * amount * multiplier * self.config.fee_pct_per_side / 100.0
        )
        position.remaining = max(0.0, position.remaining - amount)
        position.exit_price = fill_price
        return fill_price

    def _apply_profit_lock(self, position: OpenPosition) -> None:
        if self.config.profit_lock_ratio is None:
            return
        position.stop = profit_lock_stop(
            position.side,
            position.entry_price,
            position.signal.tp1_price,
            position.stop,
            self.config.profit_lock_ratio,
        )

    def _advance_position(self, position: OpenPosition, bar: BacktestBar) -> None:
        config = self.config
        signal = position.signal
        side = position.side
        multiplier = signal.contract_multiplier
        position.current_bar = bar
        position.bars_held += 1
        if signal.market_type == "linear_perpetual":
            position.funding += (
                position.entry_price * position.remaining * multiplier
                * (bar.funding_rate_pct / 100.0)
                * (1.0 if side == "SHORT" else -1.0)
            )

        stop_hit = bar.low <= position.stop if side == "LONG" else bar.high >= position.stop
        if stop_hit:
            raw_exit = (
                min(bar.open, position.stop)
                if side == "LONG" else max(bar.open, position.stop)
            )
            self._close_part(position, position.remaining, raw_exit)
            position.exit_reason = "stop_loss"
        elif signal.tp2_price is not None and (
            (bar.high >= signal.tp2_price) if side == "LONG"
            else (bar.low <= signal.tp2_price)
        ):
            self._close_part(position, position.remaining, signal.tp2_price)
            position.exit_reason = "tp2"
        elif not position.tp1_hit and (
            (bar.high >= signal.tp1_price) if side == "LONG"
            else (bar.low <= signal.tp1_price)
        ):
            position.tp1_hit = True
            if config.tp1_fraction is None:
                position.trailing_active = True
                position.exit_reason = "tp1_trailing_activated"
                self._apply_profit_lock(position)
            else:
                partial = (
                    math.floor(
                        (position.initial_quantity * config.tp1_fraction)
                        / config.quantity_step + 1e-12
                    ) * config.quantity_step
                )
                if (
                    partial >= config.minimum_quantity
                    and position.remaining - partial >= config.minimum_quantity
                ):
                    self._close_part(position, partial, signal.tp1_price)
                    position.trailing_active = True
                    position.exit_reason = "tp1_partial"
                    self._apply_profit_lock(position)
                else:
                    position.trailing_active = True
                    position.exit_reason = "tp1_partial_below_minimum_trailing_only"
                    self._apply_profit_lock(position)
        elif self._thesis_invalid(side, bar.regime):
            self._close_part(position, position.remaining, bar.close)
            position.exit_reason = "thesis_invalidated"

        if position.trailing_active and position.remaining > 1e-12:
            if side == "LONG" and bar.swing_low_1h is not None:
                proposed = bar.swing_low_1h - bar.atr_1h * config.trailing_buffer_atr
                if proposed >= bar.close:
                    self._close_part(position, position.remaining, bar.close)
                    position.exit_reason = "trailing_stop_crossed_price"
                else:
                    position.stop = tighten_trailing_stop(side, position.stop, proposed)
            elif side == "SHORT" and bar.swing_high_1h is not None:
                proposed = bar.swing_high_1h + bar.atr_1h * config.trailing_buffer_atr
                if proposed <= bar.close:
                    self._close_part(position, position.remaining, bar.close)
                    position.exit_reason = "trailing_stop_crossed_price"
                else:
                    position.stop = tighten_trailing_stop(side, position.stop, proposed)

        if (
            position.remaining > 1e-12
            and config.max_holding_bars is not None
            and position.bars_held >= config.max_holding_bars
        ):
            self._close_part(position, position.remaining, bar.close)
            position.exit_reason = "max_holding_bars"

        position.exit_timestamp_ms = bar.timestamp_ms

    def _close_position(
        self,
        position: OpenPosition,
        equity: float,
        trades: List[BacktestTrade],
        daily_net: Dict[str, float],
        cooldown_until: Dict[str, int],
        last_close_reason: Dict[str, str],
    ) -> None:
        net = position.gross - position.fees + position.funding
        day_key = _utc_day(position.exit_timestamp_ms)
        daily_net[day_key] = daily_net.get(day_key, 0.0) + net
        reason = position.exit_reason
        cooldown_seconds = (
            self.config.symbol_emergency_cooldown_seconds
            if reason.lower().startswith("emergency")
            else self.config.symbol_cooldown_seconds
        )
        cooldown_until[position.signal.symbol] = (
            position.exit_timestamp_ms + int(cooldown_seconds * 1000.0)
        )
        last_close_reason[position.signal.symbol] = reason
        trades.append(BacktestTrade(
            symbol=position.signal.symbol,
            side=position.side,
            entry_timestamp_ms=position.entry_timestamp_ms,
            exit_timestamp_ms=position.exit_timestamp_ms,
            entry_price=position.entry_price,
            exit_price=position.exit_price,
            quantity=position.initial_quantity,
            gross_pnl_usdt=position.gross,
            fees_usdt=position.fees,
            funding_usdt=position.funding,
            net_pnl_usdt=net,
            risk_budget_usdt=position.risk_budget_usdt,
            exit_reason=reason,
            bars_held=position.bars_held,
        ))
