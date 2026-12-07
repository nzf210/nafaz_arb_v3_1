"""Telegram poller resilience: crash-safe polling loop and liveness watchdog.

Extracted from telegram_bot.py to keep that file under the 500-line SonarQube
limit. The poller wraps the getUpdates long-poll in two recovery layers: an
inner retry with growing backoff for transient network errors, and an outer
restart if the inner loop itself crashes. The health loop watches the poller's
last successful beat and alerts the operator via broadcast when the poller
goes silent, so a dead poller is visible instead of the bot replying to
nothing (the 2026-12-07 production incident).
"""

import logging
import threading
import time
from typing import Any, Callable, Dict, List

logger = logging.getLogger(__name__)

POLL_ERROR_BASE_DELAY_SECONDS = 3
POLL_ERROR_MAX_DELAY_SECONDS = 60
POLLER_RESTART_DELAY_SECONDS = 10
HEALTH_DEFAULT_CHECK_INTERVAL_SECONDS = 60
HEALTH_DEFAULT_STALE_AFTER_SECONDS = 300
HEALTH_ALERT_COOLDOWN_SECONDS = 1800


def run_poll_loop(
    running: Callable[[], bool],
    get_updates: Callable[[int], List[Dict[str, Any]]],
    handle_update: Callable[[Dict[str, Any]], None],
    last_offset_holder: Any,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Poll getUpdates until running() is False; restart the inner loop on crash.

    last_offset_holder must expose `last_offset` (int) mutated in place so the
    caller keeps the offset across inner-loop restarts.
    """
    while running():
        try:
            logger.info("Telegram polling started (offset=%d)", last_offset_holder.last_offset)
            consecutive_errors = 0
            while running():
                try:
                    updates = get_updates(last_offset_holder.last_offset)
                    consecutive_errors = 0
                    last_offset_holder.mark_poll_beat()
                    for u in updates:
                        up_id = u.get("update_id", 0)
                        if up_id >= last_offset_holder.last_offset:
                            last_offset_holder.last_offset = up_id + 1
                        handle_update(u)
                except Exception as exc:
                    consecutive_errors += 1
                    # Backoff grows with consecutive failures so a dead proxy
                    # does not spam the log every 3s; capped at 60s.
                    delay = min(
                        POLL_ERROR_BASE_DELAY_SECONDS * consecutive_errors,
                        POLL_ERROR_MAX_DELAY_SECONDS,
                    )
                    logger.warning(
                        "Telegram getUpdates polling error (streak=%d): %s",
                        consecutive_errors, exc,
                    )
                    sleep(delay)
        except Exception as exc:
            # The polling worker itself crashed (e.g. thread-local teardown);
            # log loudly and restart the inner loop after a pause.
            logger.exception("Telegram poller crashed; restarting in %ds: %s",
                             POLLER_RESTART_DELAY_SECONDS, exc)
            last_offset_holder.mark_poll_beat()
            sleep(POLLER_RESTART_DELAY_SECONDS)


def run_health_loop(
    running: Callable[[], bool],
    last_poll_beat: Callable[[], float],
    stale_after_seconds: int,
    broadcast: Callable[[str], None],
    alert_state: Dict[str, float],
    check_interval_seconds: int = HEALTH_DEFAULT_CHECK_INTERVAL_SECONDS,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Alert once (with cooldown) when the poller has not beaten for stale_after_seconds.

    last_poll_beat is owned by the poller thread; this loop only reads it.
    alert_state is a caller-owned dict carrying "cooldown_until" so each bot
    instance has its own cooldown window.
    """
    while running():
        sleep(check_interval_seconds)
        if not running():
            return
        stale_for = time.time() - last_poll_beat()
        if stale_for <= stale_after_seconds:
            continue
        if time.time() < alert_state.get("cooldown_until", 0.0):
            continue
        alert_state["cooldown_until"] = time.time() + HEALTH_ALERT_COOLDOWN_SECONDS
        logger.error(
            "Telegram poller unresponsive for >%ds; watchdog alert sent", int(stale_for)
        )
        broadcast(
            "⚠️ <b>Telegram poller tidak responsif</b> — perintah mungkin tidak "
            "diproses. Restart executor bila berlanjut."
        )
