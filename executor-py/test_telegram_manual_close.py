"""Telegram manual-close flow for directional positions."""

from types import SimpleNamespace

import telegram_formatters as tf
import telegram_handlers as th
from directional_telegram_state import (
    find_open_directional_position,
    manual_close_directional_position,
)
from telegram_bot import TelegramBot

CHAT_ID = -1001234567890
USER_ID = 111222
POSITION_ID = "d999f08d-757d-4971-a686-98a323cd303a"


class DirectionalDB:
    def __init__(self):
        self.positions = [
            {
                "position_id": POSITION_ID,
                "symbol": "LTC/USDT",
                "exchange": "okx",
                "market_type": "spot",
                "side": "LONG",
                "status": "PROTECTED",
                "quantity": 1.03502,
                "notional_usdt": 80.0,
                "entry_price": 77.3,
                "current_sl": 74.0,
                "unrealized_pnl_usdt": 1.4179774,
            },
            {
                "position_id": "5204dd06-f1b8-417a-b459-d86dd2736c89",
                "symbol": "BNB/USDT:USDT",
                "exchange": "okx",
                "market_type": "linear_perpetual",
                "side": "SHORT",
                "status": "PROTECTED",
                "quantity": 0.01,
                "entry_price": 800.0,
                "current_sl": 830.0,
                "unrealized_pnl_usdt": 0.0005,
            },
        ]

    def _get_conn(self):
        return True

    def load_active_positions(self):
        return []

    def load_open_directional_positions(self):
        return [dict(position) for position in self.positions]


class FakeMonitor:
    def __init__(self, status="CLOSED", reason="MANUAL_CLOSE_TELEGRAM"):
        self.calls = []
        self.status = status
        self.reason = reason

    def manual_close(self, position_id):
        self.calls.append(position_id)
        return SimpleNamespace(
            status=self.status, reason=self.reason,
            quantity=1.03502, order_id="close-order-1",
        )


def _bot(monitor=None):
    bot = TelegramBot(
        bot_token="test_token",
        chat_id=str(CHAT_ID),
        allowed_user_ids=[USER_ID],
        dry_run=False,
        db_store=DirectionalDB(),
        send_enabled=False,
    )
    if monitor is not None:
        bot.directional_runtime = SimpleNamespace(position_monitor=monitor)
    return bot


def test_positions_keyboard_has_one_manual_close_button_per_directional_position():
    keyboard = tf.positions_keyboard(DirectionalDB().load_open_directional_positions())
    buttons = [button for row in keyboard["inline_keyboard"] for button in row]
    callbacks = [button["callback_data"] for button in buttons]
    assert "mclose:" + POSITION_ID in callbacks
    assert "mclose:5204dd06-f1b8-417a-b459-d86dd2736c89" in callbacks
    labels = [button["text"] for button in buttons]
    assert any("LTC/USDT" in label for label in labels)
    assert any("BNB/USDT:USDT" in label for label in labels)
    # Directional rows must never fall back to the arbitrage force-close path.
    assert not any(callback.startswith("force_close:") for callback in callbacks)
    # Telegram rejects callback_data longer than 64 bytes.
    assert all(len(callback.encode("utf-8")) <= 64 for callback in callbacks)


def test_positions_text_tells_the_operator_about_the_manual_close_button():
    text = tf.format_positions(DirectionalDB().load_open_directional_positions())
    assert "Posisi Directional" in text
    assert "Tutup Manual" in text
    assert "+1.4180 USDT" in text


def test_find_open_directional_position_accepts_symbol_base_and_id_prefix():
    db = DirectionalDB()
    assert find_open_directional_position(db, "LTC")["position_id"] == POSITION_ID
    assert find_open_directional_position(db, "ltc/usdt")["position_id"] == POSITION_ID
    assert find_open_directional_position(db, "d999f08d")["position_id"] == POSITION_ID
    assert find_open_directional_position(db, "NOPE") is None


def test_callback_prompts_then_closes_the_selected_position():
    monitor = FakeMonitor()
    bot = _bot(monitor)

    th.dispatch_callback(bot, CHAT_ID, USER_ID, "cb1", f"mclose:{POSITION_ID}")
    prompt = bot.outbox[-1]
    assert "Konfirmasi Tutup Manual" in prompt
    assert "LTC/USDT" in prompt
    assert "1.03502" in prompt
    assert monitor.calls == []

    th.dispatch_callback(bot, CHAT_ID, USER_ID, "cb2", f"mclose_do:{POSITION_ID}")
    result = bot.outbox[-1]
    assert "Tutup Manual LTC/USDT Berhasil" in result
    assert "close-order-1" in result
    assert monitor.calls == [POSITION_ID]


def test_manual_close_failure_is_reported_as_not_closed():
    monitor = FakeMonitor(status="PROTECTED", reason="existing_stop_cancel_unverified")
    bot = _bot(monitor)
    th.dispatch_callback(bot, CHAT_ID, USER_ID, "cb1", f"mclose_do:{POSITION_ID}")
    result = bot.outbox[-1]
    assert "Gagal" in result
    assert "existing_stop_cancel_unverified" in result
    assert "Berhasil" not in result


def test_close_command_resolves_a_symbol_and_prompts():
    bot = _bot(FakeMonitor())
    th.dispatch_command(bot, CHAT_ID, USER_ID, "/close LTC")
    assert "Konfirmasi Tutup Manual" in bot.outbox[-1]
    assert "LTC/USDT" in bot.outbox[-1]


def test_close_command_without_symbol_shows_positions():
    bot = _bot(FakeMonitor())
    th.dispatch_command(bot, CHAT_ID, USER_ID, "/close")
    assert "Posisi Directional" in bot.outbox[-1]


def test_manual_close_requires_sensitive_permission():
    bot = _bot(FakeMonitor())
    th.dispatch_command(bot, CHAT_ID, 999999, "/close LTC")
    assert "Akses Ditolak" in bot.outbox[-1]
    th.dispatch_callback(bot, CHAT_ID, 999999, "cb", f"mclose_do:{POSITION_ID}")
    assert "Akses Ditolak" in bot.outbox[-1]
    assert bot.directional_runtime.position_monitor.calls == []


def test_manual_close_reports_missing_runtime_without_touching_the_position():
    bot = _bot(None)
    result = manual_close_directional_position(bot, POSITION_ID)
    assert result["status"] == "UNAVAILABLE"
    assert result["reason"] == "directional_runtime_unavailable"
