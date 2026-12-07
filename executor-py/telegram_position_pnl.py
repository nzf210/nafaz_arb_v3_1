"""Position PnL enrichment for the Telegram status views.

Extracted from telegram_bot.py to keep that file under the SonarQube 500-line
limit. Reads cached PnL estimates when fresh (<15s), otherwise fetches leg
marks from the exchanges and estimates net exit PnL.
"""

import logging
import time
from typing import Any, Dict, List

logger = logging.getLogger(__name__)

PNL_CACHE_FRESH_MS = 15_000


def enrich_positions_with_pnl(bot: Any, positions: List[Dict[str, Any]]) -> None:
    now_ms = int(time.time() * 1000)
    exchanges = getattr(bot.watchdog, "exchanges", None) or bot.exchanges
    for pos in positions:
        asset = str(pos.get("base_asset", ""))
        cached_dict = getattr(bot.watchdog, "_latest_pnl_estimates", None)
        cached = cached_dict.get(asset) if isinstance(cached_dict, dict) else None
        updated_at = cached.get("updated_at") if isinstance(cached, dict) else None
        if isinstance(updated_at, (int, float)) and (now_ms - updated_at < PNL_CACHE_FRESH_MS):
            pos["marks"] = cached.get("marks")
            pos["pnl_estimate"] = cached.get("pnl")
        elif isinstance(exchanges, dict) and exchanges:
            try:
                from exit_monitor import fetch_leg_marks
                from pnl import estimate_net_exit_pnl

                marks, _ = fetch_leg_marks(pos, exchanges)
                if marks:
                    pos["marks"] = marks
                    est = estimate_net_exit_pnl(pos, marks, exchanges=exchanges, now_ms=now_ms)
                    pos["pnl_estimate"] = est
                    if bot.watchdog and isinstance(
                        getattr(bot.watchdog, "_latest_pnl_estimates", None), dict
                    ):
                        bot.watchdog._latest_pnl_estimates[asset] = {
                            "marks": marks,
                            "pnl": est,
                            "updated_at": now_ms,
                        }
            except Exception as exc:
                logger.debug("Failed enriching PnL for %s: %s", asset, exc)
