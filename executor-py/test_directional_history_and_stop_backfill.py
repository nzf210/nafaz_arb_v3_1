"""Regression tests for three live Directional defects.

1. ``/history`` read only the arbitrage ``closed_trades`` table, so 26 closed
   directional positions reported "Belum ada posisi selesai dengan PnL".
2. OKX charges the spot entry fee in the base asset, so the tracked quantity
   kept the gross fill and every reconcile cycle reported POSITION_QUANTITY_DRIFT
   (``database=496.03, exchange=495.53396999999995``), halting new entries.
3. A venue stop fill closed the position before anyone observed it, so the
   already-flat recovery path recorded PnL as INCOMPLETE even though the stop
   order still carried the real fill price and quantity.
"""

from types import SimpleNamespace

import pytest

from directional_exit_manager import DirectionalExitManager
from directional_lifecycle import PositionState
from directional_protection import NormalizedProtectiveOrder
from telegram_formatters import format_history
from test_directional_exit_manager import FakeOrderAdapter, FakeRedis, FakeRisk, FakeStore


class FakeHistoryStore:
    def __init__(self, directional, arb=None):
        self.directional = directional
        self.arb = arb or []

    def list_closed_trades(self, limit):
        return list(self.arb)

    def list_directional_closed_positions(self, limit):
        return list(self.directional)


def test_history_merges_directional_positions_newest_first():
    from telegram_bot import TelegramBot

    bot = TelegramBot.__new__(TelegramBot)
    bot.db_store = FakeHistoryStore(
        directional=[{
            "position_id": "p-dir", "symbol": "ENA/USDT", "exchange": "okx",
            "qty": 496.03, "entry_price": 0.10102, "exit_price": 0.100871,
            "realized_pnl_usdt": -0.109244522700028470,
            "net_pnl_usdt": -0.109244522700028470, "fees_usdt": 0.0441,
            "pnl_status": "VERIFIED", "close_reason": "protective_stop",
            "closed_at": "2026-12-15 05:30:00", "directional": True,
        }],
        arb=[{
            "id": 1, "base_asset": "BTC", "leg_a_exchange": "okx",
            "leg_b_exchange": "mexc", "qty": 0.01, "net_pnl_usdt": 0.5,
            "fees_usdt": 0.1, "pnl_status": "verified",
            "close_reason": "target_reached", "closed_at": "2026-12-14 01:00:00",
        }],
    )

    trades = bot.get_closed_trades(10)
    assert [t.get("symbol") or t.get("base_asset") for t in trades] == ["ENA/USDT", "BTC"]

    text = format_history(trades, None)
    assert "ENA/USDT" in text and "OKX" in text
    assert "VERIFIED" in text
    assert "entry <code>0.10102</code>" in text
    assert "exit <code>0.100871</code>" in text


class FakeAlreadyFlatOrderAdapter(FakeOrderAdapter):
    def close_position(self, symbol, side, quantity, pre_entry_base_balance=None):
        return None, True

    def fetch_order(self, order_id, symbol, quantity):
        return SimpleNamespace(
            order_id=order_id, filled_quantity=quantity, average_price=0.09936,
            raw_response={"fee": {"cost": 0.0494, "currency": "USDT"}},
        )


class FakeProtectionWithStopFill:
    def __init__(self, stop):
        self.stop = stop

    def fetch_stop_order(self, order_id, symbol):
        return self.stop

    def cancel_stop_order(self, order_id, symbol):
        return True


def test_already_flat_position_backfills_verified_pnl_from_stop_fill():
    store = FakeStore(status=PositionState.EMERGENCY_EXIT.value, quantity=496.03)
    store.position.update({
        "entry_price": 0.10075, "exchange_stop_order_id": "stop-live",
        "realized_pnl_usdt": 0.0, "entry_fee_usdt": 0.0,
    })
    position_manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    protection = FakeProtectionWithStopFill(NormalizedProtectiveOrder(
        "stop-live", "ENA/USDT", "stop_market", "sell", 495.53397,
        0.09936, True, "closed", filled_quantity=495.53397, average_price=0.09936,
    ))
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), FakeAlreadyFlatOrderAdapter(close_flat=True),
        protection, FakeRedis(),
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        clock_ms=lambda: 123000000000,
    )

    result = manager.retry_emergency_exit("p1")

    assert result.status == "CLOSED"
    assert result.reason == "protective_stop_fill_backfilled"
    assert store.position["pnl_status"] == "VERIFIED"
    assert store.position["realized_pnl_usdt"] < 0
    assert store.pnl_events, "stop fill must persist a PnL event"
    assert any(event[0] == "PROTECTIVE_STOP_FILL_BACKFILLED" for event in store.events)


class FakeStoreWithCloseOrder(FakeStore):
    """Position whose protection never existed, so only the close order proves the exit."""

    def __init__(self):
        super().__init__(status=PositionState.EMERGENCY_EXIT.value, quantity=0.9)
        self.position.update({
            "exchange": "okx", "symbol": "TQQQ/USDT:USDT", "entry_price": 45.09,
            "side": "SHORT", "exchange_stop_order_id": None,
        })

    def load_directional_close_orders(self, position_id):
        return [{
            "exchange_order_id": "4188299228999184385",
            "order_role": "EMERGENCY_EXIT",
            "filled_qty": 0.9,
            "raw_response": {
                "id": "4188299228999184385", "filled": 0.9, "average": 45.06,
                "status": "closed",
                "fee": {"cost": 0.040554, "currency": "USDT"},
                "fees": [{"cost": 0.040554, "currency": "USDT"}],
            },
        }]


def test_already_flat_position_backfills_verified_pnl_from_the_close_order():
    # Live 2026-12-15: OKX protective stop was never created (51205), the
    # emergency close filled 0.9, yet the row sat INCOMPLETE with no PnL.
    store = FakeStoreWithCloseOrder()
    position_manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), FakeAlreadyFlatOrderAdapter(close_flat=True),
        FakeProtectionWithStopFill(None), FakeRedis(),
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        clock_ms=lambda: 123000000000,
    )

    result = manager.retry_emergency_exit("p1")

    assert result.status == "CLOSED"
    assert store.position["pnl_status"] == "VERIFIED"
    assert store.position["quantity"] == 0.0
    # SHORT 0.9 from 45.09 to 45.06 = +0.027 gross, minus the 0.040554 fee.
    assert store.position["realized_pnl_usdt"] == pytest.approx(0.027 - 0.040554)
    assert any(event[0] == "CLOSE_ORDER_FILL_BACKFILLED" for event in store.events)
