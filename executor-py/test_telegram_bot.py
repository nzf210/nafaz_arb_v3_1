"""Unit tests for TelegramBot, interactive handlers, and formatters (v2-style)."""

import json
import threading
import time

import pytest
from unittest.mock import MagicMock

from telegram_bot import TelegramBot, _PollState
import telegram_formatters as tf
import telegram_handlers as th
import telegram_poller as tp


class DummyRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def set(self, key, value):
        self.store[key] = value
        return True

    def hget(self, name, key):
        return self.store.get(f"{name}:{key}")

    def hgetall(self, name):
        prefix = f"{name}:"
        return {k[len(prefix):]: v for k, v in self.store.items() if k.startswith(prefix)}


class DummyDB:
    def __init__(self):
        self.profiles = {
            "funding_carry_core": {"enabled": True, "dry_run": True, "canary_max_notional_usdt": 20.0},
        }
        self.executions = [
            {"id": 1, "signal_id": "sig-1", "profile_id": "p1", "base_asset": "BTC", "status": "FILLED_1TO1", "dry_run": True, "qty": 0.05, "effective_notional_usdt": 1000.0, "leg_a": {}, "leg_b": {}, "created_at": "2026-01-01 12:00:00"}
        ]
        self.signals = [
            {"signal_id": "sig-1", "profile_id": "p1", "route_type": "SPOT_PERP", "base_asset": "BTC", "target_notional_usdt": 500.0, "status": "EXECUTED", "reason": None, "created_at": "2026-01-01 12:00:00"}
        ]

    def _get_conn(self):
        return True

    def load_active_positions(self):
        return [
            {
                "base_asset": "BTC",
                "profile_id": "p1",
                "qty": 0.05,
                "leg_a": {"exchange": "okx", "symbol": "BTC/USDT", "action": "buy", "price": 50000.0},
                "leg_b": {"exchange": "bybit", "symbol": "BTC/USDT:USDT", "action": "sell", "price": 50100.0},
            }
        ]

    def list_recent_executions(self, limit=10):
        return self.executions[:limit]

    def list_recent_signals(self, limit=10):
        return self.signals[:limit]

    def load_profile_settings(self):
        return self.profiles

    def sync_env_overrides(self, dry_run=None, canary_max_notional_usdt=None):
        if dry_run is not None:
            for p in self.profiles.values():
                p["dry_run"] = dry_run
        if canary_max_notional_usdt is not None:
            for p in self.profiles.values():
                p["canary_max_notional_usdt"] = canary_max_notional_usdt


@pytest.fixture
def bot_setup():
    redis = DummyRedis()
    db = DummyDB()
    executor = MagicMock()
    executor.unwind_route.return_value = {"status": "UNWOUND_VERIFIED", "verified_flat": True}
    watchdog = MagicMock()
    watchdog._load_positions.return_value = db.load_active_positions()
    watchdog.reconcile_positions.return_value = {"status": "OK", "drifts": []}
    watchdog.exchanges = {}

    bot = TelegramBot(
        bot_token="test_token",
        chat_id="-1001234567890",
        allowed_chat_ids=[-1009876543210],
        allowed_user_ids=[111222],
        dry_run=True,
        redis_client=redis,
        db_store=db,
        executor=executor,
        watchdog=watchdog,
        canary_cap=25.0,
        send_enabled=False,
    )
    return bot, db, executor, watchdog, redis


def test_auth_rules(bot_setup):
    bot, _, _, _, _ = bot_setup
    assert bot.is_chat_allowed(-1001234567890)
    assert bot.is_chat_allowed("-1001234567890")
    assert bot.is_chat_allowed(-1009876543210)
    assert not bot.is_chat_allowed(999999)

    assert bot.is_sensitive_allowed(111222)
    assert not bot.is_sensitive_allowed(333444)


def test_command_menu_and_help(bot_setup):
    bot, _, _, _, _ = bot_setup
    th.dispatch_command(bot, -1001234567890, 111222, "/menu")
    assert any("Menu Interaktif" in msg for msg in bot.outbox)

    th.dispatch_command(bot, -1001234567890, 111222, "/help")
    assert any("Panduan Perintah" in msg for msg in bot.outbox)


def test_command_status_and_positions(bot_setup):
    bot, _, _, _, _ = bot_setup
    th.dispatch_command(bot, -1001234567890, 111222, "/status")
    assert any("Status nafaz_arb v3.1" in msg for msg in bot.outbox)

    th.dispatch_command(bot, -1001234567890, 111222, "/positions")
    assert any("Posisi Aktif Executor" in msg and "BTC" in msg for msg in bot.outbox)


def test_command_history_latest_pair(bot_setup):
    bot, _, _, _, _ = bot_setup
    th.dispatch_command(bot, -1001234567890, 111222, "/history")
    assert any("Riwayat Transaksi" in msg for msg in bot.outbox)

    th.dispatch_command(bot, -1001234567890, 111222, "/latest")
    assert any("Peluang Terbaru" in msg or "Peluang Sinyal Terbaru" in msg for msg in bot.outbox)

    th.dispatch_command(bot, -1001234567890, 111222, "/pair BTC")
    assert any("BTC" in msg for msg in bot.outbox)


def test_sensitive_commands_guard(bot_setup):
    bot, _, _, _, _ = bot_setup
    # Unauthorized user
    th.dispatch_command(bot, -1001234567890, 999999, "/set canary 50")
    assert any("Akses Ditolak" in msg for msg in bot.outbox)

    # Authorized user
    th.dispatch_command(bot, -1001234567890, 111222, "/set canary 50")
    assert any("Canary cap diubah" in msg for msg in bot.outbox)
    assert bot.canary_cap == 50.0


def test_killswitch_command(bot_setup):
    bot, _, _, _, redis = bot_setup
    th.dispatch_command(bot, -1001234567890, 111222, "/killswitch on")
    assert any("KILL-SWITCH DIAKTIFKAN" in msg for msg in bot.outbox)
    assert bot.is_kill_switch_active() is True

    th.dispatch_command(bot, -1001234567890, 111222, "/killswitch off")
    assert any("Kill-Switch Dimatikan" in msg for msg in bot.outbox)
    assert bot.is_kill_switch_active() is False


def test_notif_and_mute(bot_setup):
    bot, _, _, _, _ = bot_setup
    th.dispatch_command(bot, -1001234567890, 111222, "/notif trades")
    filters = bot.get_notif_filters()
    assert filters["opps"] is False
    assert filters["fills"] is True

    th.dispatch_command(bot, -1001234567890, 111222, "/mute 30m")
    assert bot._is_muted() is True

    th.dispatch_command(bot, -1001234567890, 111222, "/unmute")
    assert bot._is_muted() is False


def test_callbacks_and_force_close(bot_setup):
    bot, _, executor, watchdog, _ = bot_setup
    # Callback status
    th.dispatch_callback(bot, -1001234567890, 111222, "cb1", "status")
    assert any("Status nafaz_arb v3.1" in msg for msg in bot.outbox)

    # Callback force close prompt
    th.dispatch_callback(bot, -1001234567890, 111222, "cb2", "force_close:BTC")
    assert any("Konfirmasi Tutup Paksa" in msg for msg in bot.outbox)

    # Callback confirm force close
    bot.dry_run = False
    th.dispatch_callback(bot, -1001234567890, 111222, "cb3", "confirm_fc:BTC")
    assert any("Tutup Paksa BTC Berhasil" in msg for msg in bot.outbox)
    executor.unwind_route.assert_called_once()
    watchdog.finalize_verified_close.assert_called_once()


def test_push_notifications(bot_setup):
    bot, _, _, _, _ = bot_setup
    bot.outbox.clear()
    sig = {
        "base_asset": "ETH",
        "profile_id": "fast",
        "target_notional_usdt": 100.0,
        "legs": {
            "leg_a": {"exchange": "okx", "action": "buy", "vwap_price": 3000.0},
            "leg_b": {"exchange": "bybit", "action": "sell", "vwap_price": 3010.0},
        },
    }
    res = {"dry_run": True, "qty": 0.03, "effective_notional_usdt": 90.0}
    bot.notify_position_opened(sig, res)
    assert any("POSISI ARBITRASE TERBUKA" in msg and "ETH" in msg for msg in bot.outbox)

    bot.outbox.clear()
    bot.notify_position_closed(
        {
            "status": "UNWOUND_VERIFIED",
            "verified_flat": True,
            "realized_pnl_usdt": 1.25,
            "close_reason": "AUTO_EXIT",
        },
        "ETH",
    )
    assert any("POSISI SELESAI DITUTUP" in msg and "ETH" in msg for msg in bot.outbox)
    assert any("1.2500 USDT" in msg and "AUTO_EXIT" in msg for msg in bot.outbox)


def test_format_positions_with_pnl():
    pos = [
        {
            "base_asset": "BTC",
            "profile_id": "funding_carry_core",
            "qty": 0.5,
            "opened_at_ms": 1_700_000_000_000,
            "leg_a": {
                "exchange": "okx",
                "symbol": "BTC/USDT:USDT",
                "side": "buy",
                "entry_avg_price": 50000.0,
            },
            "leg_b": {
                "exchange": "mexc",
                "symbol": "BTC/USDT:USDT",
                "side": "sell",
                "entry_avg_price": 50100.0,
            },
            "marks": {"leg_a": 50050.0, "leg_b": 50060.0},
            "pnl_estimate": {
                "gross_pnl_usdt": 45.0,
                "fees_usdt": 5.0,
                "funding_usdt": 2.5,
                "net_pnl_usdt": 42.5,
                "data_status": "complete",
            },
        }
    ]
    txt = tf.format_positions(pos)
    assert "Total Floating Net" in txt
    assert "+42.5000 USDT" in txt
    assert "Estimasi Net PnL" in txt
    assert "Mark: <code>50050.0000</code>" in txt
    assert "Gross: <code>+45.0000</code>" in txt


def test_format_status_with_floating_pnl():
    info = {
        "dry_run": False,
        "kill_switch": False,
        "open_positions_count": 2,
        "total_unrealized_pnl_usdt": 0.1234,
        "canary_cap": 20.0,
        "db_ok": True,
        "cex_health": {"okx": "OK", "mexc": "OK"},
        "notif_summary": "Normal",
    }
    txt = tf.format_status(info)
    assert "Posisi Terbuka:" in txt
    assert "+0.1234 USDT" in txt


def test_directional_positions_include_pending_and_active_states():
    from telegram_formatters import format_positions

    text = format_positions([
        {
            "position_id": "p1", "symbol": "BTC/USDT:USDT", "exchange": "okx",
            "side": "SELL", "status": "ENTRY_PENDING", "quantity": 0.01,
            "notional_usdt": 500.0, "entry_price": 50000.0, "opened_at_ms": None,
        },
        {
            "position_id": "p2", "symbol": "ETH/USDT:USDT", "exchange": "okx",
            "side": "SELL", "status": "PROTECTED", "quantity": 0.5,
            "notional_usdt": 900.0, "entry_price": 3000.0, "opened_at_ms": None,
        },
    ])
    assert "Posisi Directional (2 total)" in text
    assert "Pending / Belum Terisi (1)" in text
    assert "Aktif / Sedang Berjalan (1)" in text
    assert "Order Entry Pending" in text
    assert "Posisi Aktif Terproteksi" in text


def test_empty_positions_message_mentions_pending_orders():
    from telegram_formatters import format_positions

    text = format_positions([])
    assert "Tidak ada posisi terbuka" in text
    assert "tidak ada order pending" in text


def test_latest_falls_back_to_directional_candidates_when_audit_empty():
    from telegram_bot import TelegramBot

    class CandidateRedis:
        def scan_iter(self, pattern, count=200):
            assert pattern == "directional:candidate:latest:*"
            return [b"directional:candidate:latest:okx:BTC/USDT:USDT"]

        def get(self, key):
            return (
                b'{"candidate_id":"c1","action":"FUTURES_SHORT","symbol":"BTC/USDT:USDT",'
                b'"exchange":"okx","regime":"bearish_bias","generated_at_ms":1000,'
                b'"expires_at_ms":99999999999999}'
            )

    bot = object.__new__(TelegramBot)
    bot.db_store = None
    bot.redis = CandidateRedis()

    signals = TelegramBot.get_recent_signals(bot, 10)
    assert len(signals) == 1
    assert signals[0]["base_asset"] == "BTC"
    assert signals[0]["route_type"] == "FUTURES_SHORT"
    assert signals[0]["status"] == "SCREENED"


def test_latest_shows_python_verdict_in_plain_language():
    from telegram_formatters import format_latest_signals

    text = format_latest_signals([{
        "base_asset": "AXS", "route_type": "FUTURES_SHORT", "status": "SCREENED",
        "reason": "bearish_bias", "exchange": "mexc", "reference_price": 0.5192,
        "stage_label": "Go screen",
        "verdict": "entry_not_confirmed:volume_confirmation_missing",
    }])
    assert "Go screen" in text
    assert "Validasi Python" in text
    assert "Volume 15m belum melonjak" in text
    assert "volume_confirmation_missing" not in text


def test_latest_omits_verdict_line_when_executor_has_not_reached_market():
    from telegram_formatters import format_latest_signals

    text = format_latest_signals([{
        "base_asset": "AXS", "route_type": "FUTURES_SHORT", "status": "SCREENED",
        "reason": "bearish_bias", "exchange": "okx", "reference_price": 0.5,
        "stage_label": "Go screen", "verdict": None,
    }])
    assert "Validasi Python" not in text


def test_directional_candidates_carry_executor_verdict():
    from directional_telegram_state import load_directional_candidates

    class RedisWithVerdict:
        def scan_iter(self, pattern, count=200):
            return [b"directional:candidate:latest:mexc:AXS/USDT:USDT"]

        def get(self, key):
            return (b'{"candidate_id":"c1","action":"FUTURES_SHORT","symbol":"AXS/USDT:USDT",'
                    b'"exchange":"mexc","regime":"bearish_bias","generated_at_ms":1000,'
                    b'"expires_at_ms":99999999999999}')

        def hgetall(self, key):
            assert key == "directional:executor:last_eval:mexc:AXS/USDT:USDT"
            return {b"action": b"FUTURES_SHORT",
                    b"reason": b"entry_not_confirmed:volume_confirmation_missing"}

    signals = load_directional_candidates(RedisWithVerdict(), 5)
    assert signals[0]["verdict"] == "entry_not_confirmed:volume_confirmation_missing"
    assert signals[0]["stage_label"] == "Go screen"

def test_poll_loop_survives_get_updates_crash(bot_setup):
    bot, *_ = bot_setup
    bot.send_enabled = True
    calls = {"n": 0}
    stop = threading.Event()

    def boom(_offset):
        calls["n"] += 1
        if calls["n"] >= 3:
            stop.set()
        raise RuntimeError("network down")

    real_sleep = time.sleep
    def fast_sleep(_seconds):
        if stop.is_set():
            bot._running = False
        real_sleep(0)
    with __import__("unittest").mock.patch("telegram_poller.time.sleep", fast_sleep):
        bot._running = True
        tp.run_poll_loop(
            running=lambda: bot._running,
            get_updates=boom,
            handle_update=bot._handle_update,
            last_offset_holder=_PollState(bot),
            sleep=fast_sleep,
        )
    # After each failure the loop must keep retrying, not die silently
    # (the production incident: thread died after proxy 504s).
    assert calls["n"] >= 3

def test_health_loop_alerts_when_poller_stale(bot_setup):
    bot, *_ = bot_setup
    bot.send_enabled = True
    sent = []
    bot.broadcast = lambda text, reply_markup=None: sent.append(text)
    # Simulate a dead poller: last beat far in the past, cooldown cleared.
    bot._last_poll_beat = time.time() - bot._health_stale_after_seconds - 1
    bot._health_alert_state["cooldown_until"] = 0.0
    bot._running = True
    real_sleep = time.sleep
    fast_sleep = lambda _s: real_sleep(0)
    # check_interval 0 for the test run
    t = threading.Thread(
        target=tp.run_health_loop,
        kwargs={
            "running": lambda: bot._running,
            "last_poll_beat": lambda: bot._last_poll_beat,
            "stale_after_seconds": bot._health_stale_after_seconds,
            "broadcast": bot.broadcast,
            "alert_state": bot._health_alert_state,
            "check_interval_seconds": 0,
            "sleep": fast_sleep,
        },
        daemon=True,
    )
    t.start()
    t.join(timeout=5)
    bot._running = False
    assert any("poller tidak responsif" in s for s in sent)

def test_health_loop_silent_when_poller_fresh(bot_setup):
    bot, *_ = bot_setup
    bot.send_enabled = True
    sent = []
    bot.broadcast = lambda text, reply_markup=None: sent.append(text)
    bot._last_poll_beat = time.time()
    bot._health_alert_state["cooldown_until"] = 0.0
    bot._running = True
    real_sleep = time.sleep
    fast_sleep = lambda _s: real_sleep(0)
    t = threading.Thread(
        target=tp.run_health_loop,
        kwargs={
            "running": lambda: bot._running,
            "last_poll_beat": lambda: bot._last_poll_beat,
            "stale_after_seconds": bot._health_stale_after_seconds,
            "broadcast": bot.broadcast,
            "alert_state": bot._health_alert_state,
            "check_interval_seconds": 0,
            "sleep": fast_sleep,
        },
        daemon=True,
    )
    t.start()
    t.join(timeout=3)
    bot._running = False
    assert not sent
