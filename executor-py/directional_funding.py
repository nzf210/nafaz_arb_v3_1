"""Exchange-backed funding accrual for directional futures positions.

Funding is only reported as known when the venue answers successfully and every
payment in the holding window carries a finite stablecoin amount. Anything
uncertain returns ``None`` so realized PnL stays ``INCOMPLETE`` instead of
silently treating unknown funding as zero.
"""

import math
from typing import Any

STABLE_QUOTE_CURRENCIES = ("USDT", "USDC")

# MEXC rejects funding-history pageSize above 100 with code=600 "pageSize
# error". The call then raised, funding counted as unknown, and every futures
# close was persisted INCOMPLETE and halted entries (live 2026-12-15).
FUNDING_HISTORY_MAX_LIMIT = {"mexc": 100}


class CCXTFundingProvider:
    def __init__(self, exchange: Any, limit: int = 1000):
        if limit <= 0:
            raise ValueError("funding history limit must be > 0")
        self.exchange = exchange
        exchange_id = str(getattr(exchange, "id", "") or "").lower()
        self.limit = min(int(limit), FUNDING_HISTORY_MAX_LIMIT.get(exchange_id, int(limit)))

    def __call__(
        self, position: dict, opened_at_ms: int, closed_at_ms: int
    ):
        fetcher = getattr(self.exchange, "fetch_funding_history", None)
        if not callable(fetcher):
            return None
        try:
            rows = fetcher(
                str(position["symbol"]), since=int(opened_at_ms), limit=self.limit
            )
        except Exception:
            return None
        if not isinstance(rows, (list, tuple)):
            return None
        # A full page means more settlements may exist beyond it; report
        # unknown rather than silently understated funding.
        if len(rows) >= self.limit:
            return None

        total = 0.0
        for row in rows:
            if not isinstance(row, dict):
                return None
            timestamp = row.get("timestamp")
            if timestamp is not None:
                try:
                    if int(timestamp) > int(closed_at_ms):
                        continue
                except (TypeError, ValueError):
                    return None
            amount = row.get("amount")
            if amount is None:
                return None
            currency = str(row.get("code") or row.get("currency") or "").upper()
            if currency and currency not in STABLE_QUOTE_CURRENCIES:
                return None
            try:
                value = float(amount)
            except (TypeError, ValueError):
                return None
            if not math.isfinite(value):
                return None
            total += value
        return total
