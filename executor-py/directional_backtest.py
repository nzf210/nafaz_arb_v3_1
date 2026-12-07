"""Conservative event-driven replay for already-validated directional signals.

This module does not create signals. Feed it signals produced by the same
4H/1H/15M strategy pipeline and chronological bars from historical data.
If stop and target are both touched inside one bar, the stop is assumed first.
"""

from dataclasses import dataclass
from datetime import datetime, timezone
import math
from typing import Dict, Mapping, Optional, Sequence, Tuple

from directional_regime import MarketRegime
from directional_stops import tighten_trailing_stop


@dataclass(frozen=True)
class BacktestSignal:
    timestamp_ms: int
    symbol: str
    side: str
    market_type: str
    entry_reference: float
    initial_stop: float
    tp1_price: float
    tp2_price: Optional[float]
    contract_multiplier: float = 1.0


@dataclass(frozen=True)
class BacktestBar:
    timestamp_ms: int
    open: float
    high: float
    low: float
    close: float
    atr_1h: float
    swing_low_1h: Optional[float]
    swing_high_1h: Optional[float]
    regime: MarketRegime
    funding_rate_pct: float = 0.0


@dataclass(frozen=True)
class BacktestConfig:
    initial_equity_usdt: float
    risk_pct: float
    max_trade_risk_usdt: float
    max_daily_loss_usdt: float
    fee_pct_per_side: float
    slippage_pct_per_side: float
    quantity_step: float
    minimum_quantity: float
    minimum_notional_usdt: float
    trailing_buffer_atr: float
    funding_buffer_pct: float
    allocation_cap_usdt: float = 50.0
    tp1_fraction: Optional[float] = None
    max_holding_bars: Optional[int] = None

    def __post_init__(self):
        values = (
            self.initial_equity_usdt, self.risk_pct, self.max_trade_risk_usdt,
            self.max_daily_loss_usdt, self.allocation_cap_usdt,
            self.fee_pct_per_side, self.slippage_pct_per_side,
            self.funding_buffer_pct, self.quantity_step, self.minimum_quantity,
            self.minimum_notional_usdt, self.trailing_buffer_atr,
        )
        if not all(math.isfinite(value) for value in values):
            raise ValueError("backtest configuration must be finite")
        if (
            self.initial_equity_usdt <= 0 or not 0 < self.risk_pct <= 1
            or min(self.max_trade_risk_usdt, self.max_daily_loss_usdt,
                   self.allocation_cap_usdt, self.quantity_step,
                   self.trailing_buffer_atr) <= 0
            or min(self.fee_pct_per_side, self.slippage_pct_per_side,
                   self.funding_buffer_pct, self.minimum_quantity,
                   self.minimum_notional_usdt) < 0
            or (self.max_holding_bars is not None and self.max_holding_bars < 1)
        ):
            raise ValueError("backtest configuration contains invalid limits")
        if self.tp1_fraction is not None and not 0 < self.tp1_fraction < 1:
            raise ValueError("tp1_fraction must be in (0, 1)")


@dataclass(frozen=True)
class BacktestTrade:
    symbol: str
    side: str
    entry_timestamp_ms: int
    exit_timestamp_ms: int
    entry_price: float
    exit_price: float
    quantity: float
    gross_pnl_usdt: float
    fees_usdt: float
    funding_usdt: float
    net_pnl_usdt: float
    risk_budget_usdt: float
    exit_reason: str
    bars_held: int
    tp1_reached: bool = False


@dataclass(frozen=True)
class BacktestReport:
    initial_equity_usdt: float
    ending_equity_usdt: float
    trades: Tuple[BacktestTrade, ...]
    skipped_signals: Tuple[Tuple[str, str], ...]
    max_drawdown_pct: float

    @property
    def total_trades(self) -> int:
        return len(self.trades)

    @property
    def win_rate_pct(self) -> float:
        if not self.trades:
            return 0.0
        return sum(1 for trade in self.trades if trade.net_pnl_usdt > 0) / len(self.trades) * 100

    @property
    def profit_factor(self) -> float:
        wins = sum(trade.net_pnl_usdt for trade in self.trades if trade.net_pnl_usdt > 0)
        losses = -sum(trade.net_pnl_usdt for trade in self.trades if trade.net_pnl_usdt < 0)
        if losses == 0:
            return math.inf if wins > 0 else 0.0
        return wins / losses

    @property
    def expectancy_usdt(self) -> float:
        if not self.trades:
            return 0.0
        return sum(trade.net_pnl_usdt for trade in self.trades) / len(self.trades)

    @property
    def net_pnl_usdt(self) -> float:
        return self.ending_equity_usdt - self.initial_equity_usdt

    @property
    def side_metrics(self) -> Dict[str, Dict[str, object]]:
        """LONG/SHORT expectancy and a conservative pre-TP1 stop-out proxy."""
        result = {}
        for side in ("LONG", "SHORT"):
            trades = [trade for trade in self.trades if trade.side == side]
            wins = [trade.net_pnl_usdt for trade in trades if trade.net_pnl_usdt > 0]
            losses = [-trade.net_pnl_usdt for trade in trades if trade.net_pnl_usdt < 0]
            failed_breakouts = [
                trade for trade in trades
                if trade.exit_reason == "stop_loss" and not trade.tp1_reached
            ]
            count = len(trades)
            profit_factor = (
                sum(wins) / sum(losses) if losses
                else (math.inf if wins else 0.0)
            )
            result[side] = {
                "trade_count": count,
                "win_rate_pct": len(wins) / count * 100 if count else 0.0,
                "profit_factor": (
                    profit_factor if math.isfinite(profit_factor) else None
                ),
                "expectancy_usdt": (
                    sum(trade.net_pnl_usdt for trade in trades) / count
                    if count else 0.0
                ),
                "net_pnl_usdt": sum(trade.net_pnl_usdt for trade in trades),
                "pre_tp1_stop_out_count": len(failed_breakouts),
                "pre_tp1_stop_out_rate_pct": (
                    len(failed_breakouts) / count * 100 if count else 0.0
                ),
            }
        return result


class DirectionalBacktester:
    """Sequential, conservative replay; one position at a time across the portfolio."""

    def __init__(self, config: BacktestConfig):
        self.config = config

    @staticmethod
    def _valid_regime(side: str, regime: MarketRegime) -> bool:
        if side == "LONG":
            return regime in (MarketRegime.BULLISH_STRONG, MarketRegime.BULLISH_WEAK)
        return regime in (MarketRegime.BEARISH_STRONG, MarketRegime.BEARISH_WEAK)

    @staticmethod
    def _slipped(price: float, side: str, is_entry: bool, slip_pct: float) -> float:
        adverse = slip_pct / 100.0
        if side == "LONG":
            return price * (1 + adverse if is_entry else 1 - adverse)
        return price * (1 - adverse if is_entry else 1 + adverse)

    def run(
        self,
        signals: Sequence[BacktestSignal],
        bars_by_symbol: Mapping[str, Sequence[BacktestBar]],
    ) -> BacktestReport:
        equity = self.config.initial_equity_usdt
        peak_equity = equity
        max_drawdown = 0.0
        daily_net: Dict[str, float] = {}
        trades = []
        skipped = []
        portfolio_free_after_ms = 0

        for signal in sorted(signals, key=lambda item: item.timestamp_ms):
            side = str(signal.side).upper()
            if signal.timestamp_ms <= portfolio_free_after_ms:
                skipped.append((signal.symbol, "portfolio_position_already_open"))
                continue
            if side not in ("LONG", "SHORT"):
                skipped.append((signal.symbol, "invalid_side"))
                continue
            if (
                (signal.market_type == "spot" and side != "LONG")
                or (signal.market_type == "linear_perpetual" and side != "SHORT")
                or signal.market_type not in ("spot", "linear_perpetual")
            ):
                skipped.append((signal.symbol, "unsupported_market_side"))
                continue
            numbers = (
                signal.entry_reference, signal.initial_stop, signal.tp1_price,
                signal.contract_multiplier,
            )
            if not all(math.isfinite(value) and value > 0 for value in numbers):
                skipped.append((signal.symbol, "invalid_signal_prices"))
                continue
            if (side == "LONG" and (
                signal.initial_stop >= signal.entry_reference or signal.tp1_price <= signal.entry_reference
                or (signal.tp2_price is not None and signal.tp2_price <= signal.tp1_price)
            )) or (side == "SHORT" and (
                signal.initial_stop <= signal.entry_reference or signal.tp1_price >= signal.entry_reference
                or (signal.tp2_price is not None and signal.tp2_price >= signal.tp1_price)
            )):
                skipped.append((signal.symbol, "invalid_initial_stop_or_target"))
                continue
            if signal.tp2_price is not None and (
                not math.isfinite(signal.tp2_price) or signal.tp2_price <= 0
            ):
                skipped.append((signal.symbol, "invalid_tp2"))
                continue

            bars = [
                bar for bar in bars_by_symbol.get(signal.symbol, ())
                if bar.timestamp_ms > signal.timestamp_ms
            ]
            # Preserve supplied order: sorting first would conceal a malformed
            # historical series and make an invalid replay look chronological.
            if any(
                bars[index].timestamp_ms <= bars[index - 1].timestamp_ms
                for index in range(1, len(bars))
            ):
                skipped.append((signal.symbol, "non_monotonic_historical_timestamps"))
                continue
            if not bars:
                skipped.append((signal.symbol, "no_forward_bars"))
                continue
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
                skipped.append((signal.symbol, "invalid_historical_bar"))
                continue

            entry_day = datetime.fromtimestamp(
                signal.timestamp_ms / 1000, tz=timezone.utc
            ).date().isoformat()
            day_pnl = daily_net.get(entry_day, 0.0)
            daily_remaining = max(0.0, self.config.max_daily_loss_usdt + min(0.0, day_pnl))
            if daily_remaining <= 0:
                skipped.append((signal.symbol, "daily_loss_limit_reached"))
                continue

            entry_price = self._slipped(
                bars[0].open, side, True, self.config.slippage_pct_per_side
            )
            multiplier = signal.contract_multiplier
            cost_pct = (
                2 * self.config.fee_pct_per_side
                + 2 * self.config.slippage_pct_per_side
                + (self.config.funding_buffer_pct if signal.market_type == "linear_perpetual" else 0)
            ) / 100.0
            cost_per_unit = entry_price * multiplier * cost_pct
            risk_per_unit = abs(entry_price - signal.initial_stop) * multiplier + cost_per_unit
            risk_budget = min(
                equity * self.config.risk_pct,
                self.config.max_trade_risk_usdt,
                daily_remaining,
            )
            if risk_budget <= 0 or risk_per_unit <= 0:
                skipped.append((signal.symbol, "risk_budget_unavailable"))
                continue
            raw_quantity = min(
                risk_budget / risk_per_unit,
                self.config.allocation_cap_usdt / (entry_price * multiplier),
            )
            quantity = math.floor(raw_quantity / self.config.quantity_step + 1e-12) * self.config.quantity_step
            notional = quantity * entry_price * multiplier
            if quantity < self.config.minimum_quantity or notional < self.config.minimum_notional_usdt:
                skipped.append((signal.symbol, "below_exchange_minimum"))
                continue

            entry_fee = notional * self.config.fee_pct_per_side / 100.0
            remaining = quantity
            gross = 0.0
            fees = entry_fee
            funding = 0.0
            stop = signal.initial_stop
            tp1_hit = False
            trailing_active = False
            exit_price = bars[-1].close
            exit_timestamp = bars[-1].timestamp_ms
            exit_reason = "end_of_data"
            bars_held = 0

            def close_part(amount: float, raw_price: float) -> float:
                nonlocal remaining, gross, fees, exit_price
                amount = min(amount, remaining)
                fill_price = self._slipped(
                    raw_price, side, False, self.config.slippage_pct_per_side
                )
                gross += (
                    (fill_price - entry_price) * amount
                    if side == "LONG" else (entry_price - fill_price) * amount
                ) * multiplier
                fees += fill_price * amount * multiplier * self.config.fee_pct_per_side / 100.0
                remaining = max(0.0, remaining - amount)
                exit_price = fill_price
                return fill_price

            bar_limit = self.config.max_holding_bars or len(bars)
            for index, bar in enumerate(bars[:bar_limit], start=1):
                bars_held = index
                if signal.market_type == "linear_perpetual":
                    funding += (
                        entry_price * remaining * multiplier
                        * (bar.funding_rate_pct / 100.0)
                        * (1.0 if side == "SHORT" else -1.0)
                    )

                stop_hit = bar.low <= stop if side == "LONG" else bar.high >= stop
                if stop_hit:
                    raw_exit = min(bar.open, stop) if side == "LONG" else max(bar.open, stop)
                    close_part(remaining, raw_exit)
                    exit_reason = "stop_loss"
                elif signal.tp2_price is not None and (
                    (bar.high >= signal.tp2_price) if side == "LONG" else (bar.low <= signal.tp2_price)
                ):
                    close_part(remaining, signal.tp2_price)
                    exit_reason = "tp2"
                elif not tp1_hit and (
                    (bar.high >= signal.tp1_price) if side == "LONG" else (bar.low <= signal.tp1_price)
                ):
                    tp1_hit = True
                    if self.config.tp1_fraction is None:
                        trailing_active = True
                        exit_reason = "tp1_trailing_activated"
                    else:
                        partial = math.floor(
                            (quantity * self.config.tp1_fraction) / self.config.quantity_step + 1e-12
                        ) * self.config.quantity_step
                        if (
                            partial >= self.config.minimum_quantity
                            and remaining - partial >= self.config.minimum_quantity
                        ):
                            close_part(partial, signal.tp1_price)
                            trailing_active = True
                            exit_reason = "tp1_partial"
                        else:
                            trailing_active = True
                            exit_reason = "tp1_partial_below_minimum_trailing_only"
                elif not self._valid_regime(side, bar.regime):
                    close_part(remaining, bar.close)
                    exit_reason = "thesis_invalidated"
                elif trailing_active:
                    pass

                if trailing_active and remaining > 1e-12:
                    if side == "LONG" and bar.swing_low_1h is not None:
                        proposed = bar.swing_low_1h - bar.atr_1h * self.config.trailing_buffer_atr
                        if proposed >= bar.close:
                            close_part(remaining, bar.close)
                            exit_reason = "trailing_stop_crossed_price"
                        else:
                            stop = tighten_trailing_stop(side, stop, proposed)
                    elif side == "SHORT" and bar.swing_high_1h is not None:
                        proposed = bar.swing_high_1h + bar.atr_1h * self.config.trailing_buffer_atr
                        if proposed <= bar.close:
                            close_part(remaining, bar.close)
                            exit_reason = "trailing_stop_crossed_price"
                        else:
                            stop = tighten_trailing_stop(side, stop, proposed)

                exit_timestamp = bar.timestamp_ms
                if remaining <= 1e-12:
                    exit_reason = "tp2" if exit_reason == "tp2" else exit_reason
                    break
                if not self._valid_regime(side, bar.regime) and exit_reason not in (
                    "stop_loss", "tp2", "tp1_partial", "tp1_trailing_activated",
                    "tp1_partial_below_minimum_trailing_only",
                ):
                    break
            if remaining > 1e-12:
                close_part(remaining, bars[min(bars_held, len(bars)) - 1].close)
                exit_reason = (
                    "max_holding_bars"
                    if self.config.max_holding_bars is not None
                    and bars_held >= self.config.max_holding_bars
                    else "end_of_data"
                )

            net = gross - fees + funding
            equity += net
            exit_day = datetime.fromtimestamp(
                exit_timestamp / 1000, tz=timezone.utc
            ).date().isoformat()
            daily_net[exit_day] = daily_net.get(exit_day, 0.0) + net
            peak_equity = max(peak_equity, equity)
            if peak_equity > 0:
                max_drawdown = max(max_drawdown, (peak_equity - equity) / peak_equity * 100.0)
            portfolio_free_after_ms = exit_timestamp
            trades.append(BacktestTrade(
                symbol=signal.symbol, side=side,
                entry_timestamp_ms=bars[0].timestamp_ms,
                exit_timestamp_ms=exit_timestamp,
                entry_price=entry_price, exit_price=exit_price,
                quantity=quantity, gross_pnl_usdt=gross, fees_usdt=fees,
                funding_usdt=funding, net_pnl_usdt=net,
                risk_budget_usdt=risk_budget, exit_reason=exit_reason,
                bars_held=bars_held, tp1_reached=tp1_hit,
            ))

        return BacktestReport(
            initial_equity_usdt=self.config.initial_equity_usdt,
            ending_equity_usdt=equity,
            trades=tuple(trades), skipped_signals=tuple(skipped),
            max_drawdown_pct=max_drawdown,
        )
