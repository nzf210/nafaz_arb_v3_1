"""Fail-closed account equity, daily-loss, portfolio-risk and allocation snapshots."""

from dataclasses import dataclass
import math
from typing import Any, Dict, Mapping, Sequence


@dataclass(frozen=True)
class AccountEquitySnapshot:
    directional_equity_usdt: float
    venue_available_usdt: float


class CCXTDirectionalAccountProvider:
    def __init__(
        self,
        accounts: Mapping[tuple[str, str], Any],
        equity_routes: Sequence[tuple[str, str]],
        balance_params: Mapping[tuple[str, str], Dict[str, Any]] = None,
    ):
        self.accounts = dict(accounts)
        self.equity_routes = tuple(equity_routes)
        self.balance_params = dict(balance_params or {})
        if not self.equity_routes:
            raise ValueError("at least one equity account route is required")
        if any(route not in self.accounts for route in self.equity_routes):
            raise ValueError("every equity route must have an exchange client")

    def _balance(self, route: tuple[str, str]) -> dict:
        exchange = self.accounts.get(route)
        if exchange is None or not callable(getattr(exchange, "fetch_balance", None)):
            raise RuntimeError(f"account balance endpoint unavailable for {route}")
        params = self.balance_params.get(route)
        balance = exchange.fetch_balance(params) if params else exchange.fetch_balance()
        if not isinstance(balance, dict):
            raise RuntimeError(f"invalid account balance response for {route}")
        total = balance.get("total")
        free = balance.get("free")
        if not isinstance(total, dict) or not isinstance(free, dict):
            raise RuntimeError(f"USDT balance fields unavailable for {route}")
        total_usdt, free_usdt = total.get("USDT"), free.get("USDT")
        if total_usdt is None or free_usdt is None:
            raise RuntimeError(f"USDT total/free missing for {route}")
        total_usdt, free_usdt = float(total_usdt), float(free_usdt)
        if not math.isfinite(total_usdt) or not math.isfinite(free_usdt):
            raise RuntimeError(f"non-finite USDT balance for {route}")
        if total_usdt < 0 or free_usdt < 0 or free_usdt > total_usdt + 1e-8:
            raise RuntimeError(f"invalid USDT balance values for {route}")
        return {"total": total_usdt, "free": free_usdt}

    def snapshot(self, exchange_name: str, market_type: str) -> AccountEquitySnapshot:
        route = (str(exchange_name), str(market_type))
        if route not in self.accounts:
            raise RuntimeError(f"no account configured for trade route {route}")
        try:
            balances = {key: self._balance(key) for key in dict.fromkeys(self.equity_routes)}
        except Exception as exc:
            raise RuntimeError(f"directional equity balance snapshot failed for {route}: {exc}") from exc
        equity = sum(item["total"] for item in balances.values())
        venue = self._balance(route)
        if not math.isfinite(equity) or equity <= 0:
            raise RuntimeError("combined directional USDT equity is unavailable")
        return AccountEquitySnapshot(equity, venue["free"])


class DirectionalRiskSnapshotProvider:
    def __init__(
        self,
        db_store: Any,
        account_provider: CCXTDirectionalAccountProvider,
        max_daily_loss_usdt: float,
        max_portfolio_risk_usdt: float,
    ):
        if not math.isfinite(max_daily_loss_usdt) or max_daily_loss_usdt <= 0:
            raise ValueError("max_daily_loss_usdt must be finite and > 0")
        if not math.isfinite(max_portfolio_risk_usdt) or max_portfolio_risk_usdt <= 0:
            raise ValueError("max_portfolio_risk_usdt must be finite and > 0")
        self.db_store = db_store
        self.account_provider = account_provider
        self.max_daily_loss_usdt = max_daily_loss_usdt
        self.max_portfolio_risk_usdt = max_portfolio_risk_usdt

    def snapshot(self, exchange_name: str, symbol: str, market_type: str):
        from datetime import datetime, timezone
        from directional_runner import DirectionalRiskSnapshot

        account = self.account_provider.snapshot(exchange_name, market_type)
        portfolio = self.db_store.directional_portfolio_state()
        open_risk = self.db_store.directional_open_reserved_risk_usdt()
        daily_pnl = self.db_store.directional_daily_realized_pnl(
            datetime.now(timezone.utc).date()
        )
        if not portfolio or open_risk is None or daily_pnl is None:
            raise RuntimeError("durable directional risk state is unavailable")
        daily_realized_loss = max(0.0, -float(daily_pnl))
        daily_remaining = max(
            0.0, self.max_daily_loss_usdt - daily_realized_loss - float(open_risk)
        )
        portfolio_remaining = max(
            0.0, self.max_portfolio_risk_usdt - float(open_risk)
        )
        remaining_allocation = min(
            float(portfolio["allocation_remaining_usdt"]),
            account.venue_available_usdt,
        )
        return DirectionalRiskSnapshot(
            directional_equity_usdt=account.directional_equity_usdt,
            daily_remaining_usdt=daily_remaining,
            portfolio_remaining_usdt=portfolio_remaining,
            remaining_allocation_usdt=remaining_allocation,
            venue_available_usdt=account.venue_available_usdt,
        )
