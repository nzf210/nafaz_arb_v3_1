"""Hedge-shared universe resolution for the directional runner.

Split out of directional_runner.py to keep that module within the 500-line
quality limit.
"""

import json
import logging
import os
import time

from directional_regime import DirectionalAction

logger = logging.getLogger(__name__)

HEDGE_UNIVERSE_MAX_MARKETS = 1000
HEDGE_UNIVERSE_MAX_BYTES = 8 * 1024 * 1024
# The Go scanner republishes the Hedge universe every 60-80s, so a 90s ceiling
# rejected most snapshots and stalled every directional evaluation.
HEDGE_UNIVERSE_MAX_AGE_MS = int(os.getenv("DIRECTIONAL_UNIVERSE_MAX_AGE_MS", "180000"))
HEDGE_UNIVERSE_FUTURE_SKEW_MS = 5_000


def resolve_active_universe(redis_client, universe_mode, symbols, symbol_routes, clock_ms=None):
    """Resolve trade symbols from the current Hedge-shared snapshot pool."""
    if universe_mode != "hedge_shared":
        return [(symbol, symbol_routes.get(symbol, {})) for symbol in symbols]
    raw = redis_client.get("directional:opportunities:active")
    if raw is None:
        return []
    if isinstance(raw, bytes):
        raw_bytes = raw
        try:
            raw = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            logger.warning("Directional Hedge-shared universe snapshot is not UTF-8: %s", exc)
            return []
    elif isinstance(raw, str):
        raw_bytes = raw.encode("utf-8")
    else:
        logger.warning("Directional Hedge-shared universe snapshot has an invalid Redis value type")
        return []
    if len(raw_bytes) > HEDGE_UNIVERSE_MAX_BYTES:
        logger.warning(
            "Directional Hedge-shared universe exceeds payload limit: bytes=%s limit=%s",
            len(raw_bytes), HEDGE_UNIVERSE_MAX_BYTES,
        )
        return []
    try:
        snapshot = json.loads(raw)
    except (TypeError, ValueError, UnicodeDecodeError) as exc:
        logger.warning("Directional Hedge-shared universe snapshot is invalid: %s", exc)
        return []
    if (
        not isinstance(snapshot, dict)
        or snapshot.get("schema_version") != "directional.universe.v1"
        or snapshot.get("status") != "ready"
        or not isinstance(snapshot.get("assets"), dict)
        or not isinstance(snapshot.get("generated_at_ms"), int)
        or isinstance(snapshot.get("generated_at_ms"), bool)
        or snapshot.get("generated_at_ms", 0) <= 0
        or not isinstance(snapshot.get("version"), int)
        or isinstance(snapshot.get("version"), bool)
        or snapshot.get("version", 0) <= 0
        or not isinstance(snapshot.get("market_count"), int)
        or isinstance(snapshot.get("market_count"), bool)
        or snapshot.get("market_count", -1) < 0
        or snapshot.get("market_count", 0) > HEDGE_UNIVERSE_MAX_MARKETS
    ):
        logger.warning("Directional Hedge-shared universe snapshot has an unsupported, incomplete, or oversized envelope")
        return []

    now_ms = int(clock_ms()) if clock_ms is not None else int(time.time() * 1000)
    generated_at_ms = snapshot["generated_at_ms"]
    age_ms = now_ms - generated_at_ms
    if age_ms < -HEDGE_UNIVERSE_FUTURE_SKEW_MS or age_ms > HEDGE_UNIVERSE_MAX_AGE_MS:
        logger.warning(
            "Directional Hedge-shared universe snapshot is stale or future-dated: age_ms=%s limit_ms=%s",
            age_ms, HEDGE_UNIVERSE_MAX_AGE_MS,
        )
        return []

    opportunities = []
    for asset, markets in snapshot["assets"].items():
        if not isinstance(asset, str) or not asset or not isinstance(markets, list) or not markets:
            logger.warning("Directional Hedge-shared universe contains an invalid asset group")
            return []
        for market in markets:
            if not isinstance(market, dict) or market.get("schema_version") != "directional.v1":
                logger.warning("Directional Hedge-shared universe contains an invalid market record")
                return []
            market_symbol = str(market.get("symbol") or "").strip()
            market_base, separator, quote = market_symbol.partition("/")
            if not separator or not market_base or not quote or market_base.upper() != asset.upper():
                logger.warning(
                    "Directional Hedge-shared universe market/base mismatch: group=%s symbol=%s",
                    asset, market_symbol,
                )
                return []
            opportunities.append(market)
    if len(opportunities) != snapshot["market_count"]:
        logger.warning(
            "Directional Hedge-shared universe market count mismatch: metadata=%s actual=%s",
            snapshot["market_count"], len(opportunities),
        )
        return []

    routes_by_base = {}
    for opportunity in opportunities:
        if not isinstance(opportunity, dict) or opportunity.get("schema_version") != "directional.v1":
            continue
        symbol = str(opportunity.get("symbol") or "").strip()
        base, separator, quote = symbol.partition("/")
        if not separator or not base or not quote:
            continue
        # Hedge is the authority for venue eligibility. Do not repeat its
        # minimum-venue check here; retain each selected market snapshot.
        base_symbol = f"{base}/{quote.split(':', 1)[0]}"
        market_type = str(opportunity.get("market_type") or "").lower()
        if market_type == "spot":
            action, route_symbol = DirectionalAction.SPOT_LONG, symbol
        elif market_type in ("linear_perp", "linear_perpetual"):
            action, route_symbol = DirectionalAction.FUTURES_SHORT, symbol
        else:
            continue
        routes = routes_by_base.setdefault(base_symbol, {})
        previous = routes.get(action)
        if previous is not None and previous != route_symbol:
            logger.warning("Conflicting Hedge-shared symbols for %s %s", base_symbol, action.value)
            routes.pop(action, None)
            continue
        routes[action] = route_symbol

    return [
        (symbol, routes_by_base[symbol])
        for symbol in sorted(routes_by_base)
    ]


