from types import SimpleNamespace

import re

from directional_exit_manager import DirectionalExitManager
from directional_protection import NormalizedProtectiveOrder
from directional_lifecycle import PositionState
from directional_regime import MarketRegime


class FakeRedis:
    def __init__(self):
        self.values = {}

    def get(self, key):
        return self.values.get(key)

    def set(self, key, value):
        self.values[key] = value


class FakeStore:
    def __init__(self, status="PROTECTED", quantity=1.0):
        self.position = {
            "position_id": "p1", "status": status, "symbol": "BTC/USDT",
            "exchange": "okx", "side": "LONG", "quantity": quantity,
            "entry_price": 100, "pre_entry_base_balance": 0.0, "current_sl": 90, "tp1_price": 108,
            "tp2_price": 115, "tp1_hit": False, "trailing_active": False,
            "exchange_stop_order_id": "stop-old", "realized_pnl_usdt": 0,
            "exit_fee_usdt": 0,
        }
        self.orders = []
        self.events = []
        self.pnl_events = []
        self.unresolved_orders = []
        self.order_status_updates = []

    def load_unresolved_directional_entry_orders(self):
        return list(self.unresolved_orders)

    def load_open_directional_positions(self):
        return [self.position] if self.position["status"] not in ("CLOSED", "CANCELLED") else []

    def update_directional_position(self, position_id, updates):
        self.position.update(updates)
        return True

    def record_directional_event(self, position_id, event_type, payload):
        self.events.append((event_type, payload))
        return True

    def upsert_directional_order(self, order):
        self.orders.append(order)
        return True

    def update_directional_order_status(self, order_id, status, raw_response=None):
        self.order_status_updates.append((order_id, status, raw_response))
        return True

    def record_directional_pnl_event(self, **event):
        self.pnl_events.append(event)
        return True


class FakeRisk:
    def release_position(self, position_id):
        return True


class FakeOrderAdapter:
    market_type = "spot"

    def __init__(self, partial_fill=1.0, close_flat=True):
        self.partial_fill = partial_fill
        self.close_flat = close_flat

    def reduce_position(self, symbol, side, quantity, baseline_base_balance=None):
        return SimpleNamespace(
            order_id="tp1-order", client_order_id="tp1", side="sell",
            order_type="market", requested_quantity=quantity,
            filled_quantity=quantity * self.partial_fill, average_price=109,
            status="closed", raw_response={"id": "tp1-order", "fee": {"cost": 0.01, "currency": "USDT"}},
        )

    def close_position(self, symbol, side, quantity, pre_entry_base_balance=None):
        return {"id": "exit-1", "type": "market", "side": "sell",
                "amount": quantity, "filled": quantity, "average": 89,
                "status": "closed", "fee": {"cost": 0.01, "currency": "USDT"}}, self.close_flat


class FakeProtection:
    def __init__(self, cancel_ok=True, place_ok=True):
        self.cancel_ok = cancel_ok
        self.place_ok = place_ok
        self.calls = []
        self.client_ids = []
        self.last_order = None

    def cancel_stop_order(self, order_id, symbol):
        self.calls.append(("cancel", order_id))
        return self.cancel_ok

    def place_stop_market(self, symbol, side, quantity, trigger_price, reduce_only, client_order_id):
        self.calls.append(("place", quantity, trigger_price))
        self.client_ids.append(client_order_id)
        self.last_order = NormalizedProtectiveOrder(
            "stop-new", symbol, "stop_market", side, quantity,
            trigger_price, reduce_only, "open",
        ) if self.place_ok else None
        return self.last_order

    def fetch_stop_order(self, order_id, symbol):
        return self.last_order


def _manager(status="PROTECTED", quantity=1.0, partial_fill=1.0, cancel_ok=True, place_ok=True, close_flat=True):
    store = FakeStore(status, quantity)
    position_manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    order_adapter = FakeOrderAdapter(partial_fill, close_flat)
    protection = FakeProtection(cancel_ok, place_ok)
    redis = FakeRedis()
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), order_adapter, protection, redis,
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        tp1_fraction=0.5, clock_ms=lambda: 123000000000,
    )
    return manager, store, protection, redis


def test_tp1_partial_close_updates_quantity_and_reprotects_remaining_position():
    manager, store, protection, redis = _manager()
    result = manager.process_update(
        "p1", 109, MarketRegime.BULLISH_STRONG, 2, 100, 110
    )
    assert result.status == "TRAILING"
    assert result.quantity == 0.5
    assert result.remaining_quantity == 0.5
    assert store.position["quantity"] == 0.5
    assert store.position["tp1_hit"] is True
    assert store.position["trailing_active"] is True
    assert store.position["exchange_stop_order_id"] == "stop-new"
    assert len(store.pnl_events) == 1
    assert [call[0] for call in protection.calls] == ["cancel", "place"]
    # OKX only accepts alphanumeric ids up to 32 characters.
    assert protection.client_ids
    for value in protection.client_ids:
        assert re.fullmatch(r"[a-z0-9]{1,32}", value), value


def test_tp1_does_not_reduce_if_existing_stop_cannot_be_cancelled():
    manager, store, protection, redis = _manager(cancel_ok=False)
    result = manager.process_update(
        "p1", 109, MarketRegime.BULLISH_STRONG, 2, 100, 110
    )
    assert result.status == "PROTECTED"
    assert result.quantity == 0
    assert store.position["quantity"] == 1
    assert redis.get("core:kill_switch") == "true"


def test_trailing_stop_only_tightens_and_full_exit_releases_position():
    manager, store, protection, redis = _manager(status="TRAILING")
    store.position["tp1_hit"] = True
    store.position["trailing_active"] = True
    result = manager.process_update(
        "p1", 109, MarketRegime.BULLISH_STRONG, 2, 104, 110
    )
    assert result.status == "TRAILING"
    assert store.position["current_sl"] == 103

    result = manager.process_update(
        "p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110
    )
    assert result.status == "CLOSED"
    assert store.position["status"] == "CLOSED"
    assert store.position["quantity"] == 0


def test_thesis_invalidation_exits_and_unverified_close_keeps_emergency_state():
    manager, store, protection, redis = _manager(close_flat=False)
    result = manager.process_update(
        "p1", 105, MarketRegime.BEARISH_STRONG, 2, 100, 110
    )
    assert result.status == "EMERGENCY_EXIT"
    assert store.position["status"] == "EMERGENCY_EXIT"
    assert redis.get("core:kill_switch") == "true"



def test_emergency_exit_retry_closes_position_and_releases_budget():
    manager, store, protection, redis = _manager(status="EMERGENCY_EXIT")
    result = manager.retry_emergency_exit("p1")
    assert result.status == "CLOSED"
    assert store.position["status"] == "CLOSED"
    assert store.position["quantity"] == 0


def test_emergency_exit_retry_waits_for_unknown_entry_order_resolution():
    manager, store, protection, redis = _manager(status="EMERGENCY_EXIT")
    store.unresolved_orders = [{
        "position_id": "p1", "client_order_id": "dir-unknown",
        "status": "SUBMISSION_UNKNOWN",
    }]
    result = manager.retry_emergency_exit("p1")
    assert result.status == "EMERGENCY_EXIT"
    assert result.reason == "entry_submission_still_unresolved"
    assert store.position["status"] == "EMERGENCY_EXIT"
    assert store.position["quantity"] == 1.0
    assert redis.get("core:kill_switch") == "true"
    assert store.orders == []

def _manager_with_funding(funding_value, market_type="linear_perpetual"):
    store = FakeStore("TRAILING", 1.0)
    store.position["market_type"] = market_type
    store.position["opened_at_ms"] = 1_000_000
    position_manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), FakeOrderAdapter(), FakeProtection(), FakeRedis(),
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        tp1_fraction=0.5, clock_ms=lambda: 123000000000,
        funding_provider=lambda position, opened, closed: funding_value,
    )
    return manager, store

def test_full_exit_records_entry_and_exit_fees_and_funding_as_verified():
    manager, store = _manager_with_funding(0.25)
    store.position["entry_fee_usdt"] = 0.10
    store.position["tp1_hit"] = True
    store.position["trailing_active"] = True
    result = manager.process_update("p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110)
    assert result.status == "CLOSED"
    # gross = (89 - 100) * 1 = -11; entry fee 0.10; exit fee 0.01; funding +0.25
    assert abs(store.position["realized_pnl_usdt"] - (-11 - 0.10 - 0.01 + 0.25)) < 1e-9
    assert abs(store.position["exit_fee_usdt"] - 0.01) < 1e-9
    assert abs(store.position["funding_usdt"] - 0.25) < 1e-9
    assert store.position["entry_fee_in_realized"] is True
    assert store.position["pnl_status"] == "VERIFIED"
    assert store.pnl_events[-1]["pnl_status"] == "VERIFIED"
    assert store.pnl_events[-1]["funding_usdt"] == 0.25
    # The close event carries entry + exit fee once for the daily ledger.
    assert abs(store.pnl_events[-1]["fee_usdt"] - 0.11) < 1e-9

def test_futures_exit_without_funding_provider_stays_incomplete():
    manager, store = _manager_with_funding(None)
    store.position["tp1_hit"] = True
    store.position["trailing_active"] = True
    result = manager.process_update("p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110)
    assert result.status == "CLOSED"
    assert store.position["pnl_status"] == "INCOMPLETE"
    assert store.pnl_events[-1]["pnl_status"] == "INCOMPLETE"

def test_spot_exit_has_no_funding_and_can_be_verified():
    manager, store = _manager_with_funding(None, market_type="spot")
    store.position["tp1_hit"] = True
    store.position["trailing_active"] = True
    result = manager.process_update("p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110)
    assert result.status == "CLOSED"
    assert store.position["pnl_status"] == "VERIFIED"
    assert store.position["funding_usdt"] == 0.0

def test_partial_tp1_does_not_double_count_fees_or_pnl():
    manager, store = _manager_with_funding(0.0, market_type="spot")
    store.position["entry_fee_usdt"] = 0.10
    result = manager.process_update("p1", 109, MarketRegime.BULLISH_STRONG, 2, 100, 110)
    assert result.status == "TRAILING"
    # One TP1 event only; fee counted once. The entry fee is held for the
    # final close so a partial exit does not charge it early (or twice).
    assert len(store.pnl_events) == 1
    assert abs(store.pnl_events[0]["fee_usdt"] - 0.01) < 1e-9
    assert abs(store.position["exit_fee_usdt"] - 0.01) < 1e-9
    assert store.position["entry_fee_in_realized"] is False
    # gross for 0.5 @ 109 from 100 = 4.5, minus 0.01 exit fee (entry deferred)
    assert abs(store.position["realized_pnl_usdt"] - (4.5 - 0.01)) < 1e-9


# --- emergency-exit accounting (production MEXC payloads) -------------------

# Real fetch_order payload stored by the executor for a MEXC SOL/USDT:USDT
# emergency exit on 2026-12-12: 1 contract of 0.1 SOL, closed at 57.3.
MEXC_EMERGENCY_ORDER = {
    "id": "886801329077776384",
    "fee": {"cost": 0.004584, "currency": "USDT"},
    "fees": [{"cost": 0.004584, "currency": "USDT"}],
    "cost": 5.73,
    "info": {
        "vol": 1, "side": 2, "price": 57.3, "state": 3, "symbol": "SOL_USDT",
        "dealVol": 1, "orderId": "886801329077776384", "dealAvgPrice": 57.3,
        "profit": -0.002,
    },
    "side": "buy", "type": None, "price": 57.3, "amount": 1.0, "filled": 1.0,
    "status": "closed", "symbol": "SOL/USDT:USDT", "average": 57.3,
    "remaining": 0.0, "reduceOnly": None,
}


class FakeLinearOrderAdapter:
    market_type = "linear_perpetual"

    def __init__(self, order, flat=True):
        self.order = order
        self.flat = flat
        self.calls = []

    def _order_amount_to_base(self, symbol, amount):
        return amount * 0.1

    def _normalize_side(self, order, info, side_hint=None):
        return "buy"

    def close_position(self, symbol, side, quantity, pre_entry_base_balance=None):
        self.calls.append((symbol, side, quantity))
        return dict(self.order), self.flat


def _linear_emergency_manager(order, flat=True, funding_value=0.0, quantity=0.1):
    store = FakeStore("EMERGENCY_EXIT", quantity)
    store.position.update({
        "symbol": "SOL/USDT:USDT", "exchange": "mexc", "side": "SHORT",
        "market_type": "linear_perpetual", "opened_at_ms": 1_000_000,
        "protection_status": "FAILED", "entry_price": 57.28,
        "realized_pnl_usdt": None,
    })
    position_manager = __import__("directional_position_manager").DirectionalPositionManager(store)
    redis = FakeRedis()
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), FakeLinearOrderAdapter(order, flat),
        FakeProtection(), redis,
        stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        clock_ms=lambda: 123000000000,
        funding_provider=lambda position, opened, closed: funding_value,
    )
    return manager, store, redis


def test_emergency_exit_records_pnl_event_from_real_mexc_payload():
    manager, store, redis = _linear_emergency_manager(dict(MEXC_EMERGENCY_ORDER))
    result = manager.retry_emergency_exit("p1")
    assert result.status == "CLOSED"
    assert len(store.pnl_events) == 1
    event = store.pnl_events[0]
    assert event["exchange_order_id"] == "886801329077776384"
    # short 0.1 SOL from 57.28 to 57.3 => -0.002 gross, 0.004584 fee
    assert abs(event["gross_pnl_usdt"] - (-0.002)) < 1e-9
    assert event["pnl_status"] == "VERIFIED"
    assert abs(store.position["realized_pnl_usdt"] - (-0.006584)) < 1e-9
    assert store.position["last_exit_price"] == 57.3
    # The emergency path itself halts fail-closed; nothing was flagged about PnL.
    assert redis.get("core:kill_switch_reason") == "auto:directional_exit:emergency_exit_recovery_retry"


def test_emergency_exit_reads_venue_specific_average_price():
    order = dict(MEXC_EMERGENCY_ORDER)
    order.pop("average")
    manager, store, redis = _linear_emergency_manager(order)
    result = manager.retry_emergency_exit("p1")
    assert result.status == "CLOSED"
    assert store.position["last_exit_price"] == 57.3
    assert len(store.pnl_events) == 1
    assert store.pnl_events[0]["pnl_status"] == "VERIFIED"


def test_emergency_exit_infers_quantity_when_venue_omits_fill_details():
    order = dict(MEXC_EMERGENCY_ORDER)
    order["filled"] = 0.0
    order["remaining"] = 1.0
    manager, store, redis = _linear_emergency_manager(order)
    result = manager.retry_emergency_exit("p1")
    assert result.status == "CLOSED"
    assert len(store.pnl_events) == 1
    event = store.pnl_events[0]
    # Exchange confirmed flat, so the tracked 0.1 SOL is the closed quantity,
    # but an inferred fill can never be reported as VERIFIED.
    assert abs(event["gross_pnl_usdt"] - (-0.002)) < 1e-9
    assert event["pnl_status"] == "ESTIMATED"
    assert abs(store.position["realized_pnl_usdt"] - (-0.006584)) < 1e-9
    assert store.position["pnl_status"] == "ESTIMATED"
    # A recorded estimate is not itself a PnL failure.
    assert redis.get("core:kill_switch_reason") == "auto:directional_exit:emergency_exit_recovery_retry"


def test_emergency_exit_without_price_records_estimated_pnl_event():
    order = dict(MEXC_EMERGENCY_ORDER)
    for field in ("average", "price"):
        order.pop(field)
    order["info"] = {k: v for k, v in order["info"].items()
                     if k not in ("dealAvgPrice", "avgPrice", "price")}
    manager, store, redis = _linear_emergency_manager(order)
    result = manager.retry_emergency_exit("p1")
    assert result.status == "CLOSED"
    # Recover PnL from the entry price instead of leaving the result NULL and
    # unrecorded; the estimate is labelled ESTIMATED and never VERIFIED.
    assert len(store.pnl_events) == 1
    assert store.pnl_events[0]["pnl_status"] == "ESTIMATED"
    assert store.position["pnl_status"] == "ESTIMATED"
    assert abs(store.position["realized_pnl_usdt"] - (-0.004584)) < 1e-9
    assert not [kind for kind, _ in store.events if kind == "EMERGENCY_CLOSE_PNL_UNAVAILABLE"]
    estimated = [payload for kind, payload in store.events
                 if kind == "EMERGENCY_CLOSE_PNL_ESTIMATED"]
    assert len(estimated) == 1
    assert estimated[0]["source"] == "entry_price_fallback"


def test_pnl_event_is_never_verified_without_an_exit_price():
    manager, store = _manager_with_funding(0.0, market_type="spot")
    redis = manager.redis
    raw = {"id": "exit-9", "fee": {"cost": 0.01, "currency": "USDT"}}
    recorded = manager._record_pnl_event(store.position, "exit-9", None, 1.0, raw)
    assert recorded is True
    assert store.pnl_events[-1]["pnl_status"] == "INCOMPLETE"
    assert store.pnl_events[-1]["gross_pnl_usdt"] == 0.0
    assert redis.get("core:kill_switch") == "true"
    assert redis.get("core:kill_switch_reason") == "auto:directional_exit:directional_pnl_exit_price_unverified"


def test_pnl_event_falls_back_to_venue_price_when_normalized_average_is_missing():
    manager, store = _manager_with_funding(0.0, market_type="spot")
    redis = manager.redis
    raw = {
        "id": "exit-10",
        "fee": {"cost": 0.01, "currency": "USDT"},
        "info": {"dealAvgPrice": "89.5", "price": "90"},
    }
    # The normalized order object lost ``average``; the venue payload did not.
    recorded = manager._record_pnl_event(store.position, "exit-10", None, 1.0, raw)
    assert recorded is True
    event = store.pnl_events[-1]
    assert event["pnl_status"] == "VERIFIED"
    # LONG from 100 closed at 89.5 => -10.5 gross
    assert abs(event["gross_pnl_usdt"] - (-10.5)) < 1e-9
    assert redis.get("core:kill_switch") is None




def test_manual_close_protected_position_cancels_stop_and_records_pnl():
    manager, store, protection, redis = _manager()
    result = manager.manual_close("p1")
    assert result.status == "CLOSED"
    assert result.reason == "MANUAL_CLOSE_TELEGRAM"
    assert store.position["status"] == "CLOSED"
    assert store.position["quantity"] == 0
    assert store.position["exit_reason"] == "MANUAL_CLOSE_TELEGRAM"
    assert protection.calls == [("cancel", "stop-old")]
    assert len(store.pnl_events) == 1
    assert redis.get("core:kill_switch") is None


def test_manual_close_refuses_when_existing_stop_cannot_be_cancelled():
    manager, store, protection, redis = _manager(cancel_ok=False)
    result = manager.manual_close("p1")
    assert result.status == "PROTECTED"
    assert result.reason == "existing_stop_cancel_unverified"
    assert store.position["status"] == "PROTECTED"
    assert store.position["quantity"] == 1
    assert store.pnl_events == []
    assert redis.get("core:kill_switch") == "true"


def test_manual_close_refuses_position_without_quantity():
    manager, store, protection, redis = _manager(quantity=0.0)
    result = manager.manual_close("p1")
    assert result.status == "PROTECTED"
    assert result.reason == "position_has_no_quantity"
    assert store.position["status"] == "PROTECTED"
    assert protection.calls == []
    assert store.pnl_events == []


def test_manual_close_of_unprotected_open_position_uses_emergency_path():
    manager, store, protection, redis = _manager(status="POSITION_OPEN")
    result = manager.manual_close("p1")
    assert result.status == "CLOSED"
    assert result.reason == "emergency_close_verified"
    assert store.position["status"] == "CLOSED"
    assert store.position["quantity"] == 0
    assert store.position["exit_reason"] == "manual_close_unprotected_position"
    assert redis.get("core:kill_switch") == "true"


def test_manual_close_refuses_non_open_lifecycle_state():
    manager, store, protection, redis = _manager(status="SCANNING", quantity=0.0)
    result = manager.manual_close("p1")
    assert result.status == "SCANNING"
    assert result.reason in ("position_has_no_quantity", "position_not_closeable")
    assert protection.calls == []


def test_tp1_reprotects_runner_at_profit_locked_stop():
    manager, store, protection, redis = _manager()
    result = manager.process_update(
        "p1", 109, MarketRegime.BULLISH_STRONG, 2, 100, 110
    )
    assert result.status == "TRAILING"
    # Entry 100, TP1 108, 25% profit lock => 102 (above the old stop 90).
    assert store.position["current_sl"] == 102
    assert ("place", 0.5, 102) in protection.calls
    locked_events = [payload for kind, payload in store.events if kind == "TP1_PROFIT_LOCKED"]
    assert len(locked_events) == 1
    assert locked_events[0]["locked_stop"] == 102


def test_activate_trailing_locks_profit_without_missing_function_error():
    # quantity 0.01 < exchange minimum for a 50% partial, so the policy
    # activates trailing-only. This used to raise NameError: _activate_trailing.
    manager, store, protection, redis = _manager(quantity=0.01)
    result = manager.process_update(
        "p1", 109, MarketRegime.BULLISH_STRONG, 2, 100, 110
    )
    assert result.status == "TRAILING"
    assert result.reason == "tp1_partial_below_exchange_minimum_trailing_only"
    assert store.position["trailing_active"] is True
    assert store.position["tp1_hit"] is True
    assert store.position["current_sl"] == 102
    assert protection.calls[0] == ("cancel", "stop-old")
    assert abs(protection.calls[1][2] - 102) < 1e-9
    assert any(kind == "TRAILING_ACTIVATED" for kind, _ in store.events)


def test_trailing_update_with_unchanged_stop_is_a_noop():
    from directional_exit_dispatch import _update_trailing_stop
    from directional_exit_policy import ExitAction, ExitDecision

    manager, store, protection, redis = _manager(status="TRAILING")
    store.position.update({
        "tp1_hit": True, "trailing_active": True, "current_sl": 103.0,
    })
    decision = ExitDecision(
        ExitAction.UPDATE_TRAILING_STOP, 0.0, 103.0,
        "monotonic_trailing_stop_tightened",
    )
    result = _update_trailing_stop(
        manager, "p1", decision, PositionState.TRAILING
    )
    assert result.reason == "trailing_stop_unchanged"
    assert protection.calls == []
    assert not any(kind == "TRAILING_STOP_UPDATED" for kind, _ in store.events)


class FakeFilledStopProtection(FakeProtection):
    def __init__(self, fill_payload):
        super().__init__(cancel_ok=False)
        self.fill_payload = fill_payload

    def fetch_stop_order(self, order_id, symbol):
        return NormalizedProtectiveOrder(
            "stop-old", symbol, "stop_market", "sell", 1.0, 90.0,
            True, "closed", filled_quantity=1.0, average_price=109.0,
        )

    def fetch_stop_fill_order(self, order_id, symbol):
        return dict(self.fill_payload)


def test_cancel_51400_on_filled_stop_settles_closed_with_verified_pnl():
    store = FakeStore("TRAILING", 1.0)
    store.position.update({
        "tp1_hit": True, "trailing_active": True, "market_type": "spot",
    })
    position_manager = __import__(
        "directional_position_manager"
    ).DirectionalPositionManager(store)
    protection = FakeFilledStopProtection({
        "id": "stop-old", "filled": 1.0, "average": 109.0,
        "fee": {"cost": 0.01, "currency": "USDT"},
    })
    redis = FakeRedis()
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), FakeOrderAdapter(), protection,
        redis, stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        tp1_fraction=0.5, clock_ms=lambda: 123000000000,
    )
    result = manager.process_update(
        "p1", 116, MarketRegime.BULLISH_STRONG, 2, 104, 110
    )
    assert result.status == "CLOSED"
    assert result.reason == "protective_stop_fill_backfilled"
    assert store.position["status"] == "CLOSED"
    assert store.position["quantity"] == 0
    assert store.position["pnl_status"] == "VERIFIED"
    # LONG 1 from 100 at 109 = +9 gross, minus 0.01 fee.
    assert abs(store.position["realized_pnl_usdt"] - (9.0 - 0.01)) < 1e-9
    assert len(store.pnl_events) == 1
    assert ("stop-old", "closed") in [
        (order_id, status) for order_id, status, _ in store.order_status_updates
    ]
    assert redis.get("core:kill_switch") is None


def test_emergency_already_flat_without_fills_records_estimated_pnl_event():
    class AlreadyFlatAdapter(FakeOrderAdapter):
        def close_position(self, symbol, side, quantity, pre_entry_base_balance=None):
            return None, True

    store = FakeStore("EMERGENCY_EXIT", 1.0)
    store.position.update({
        "market_type": "spot", "protection_status": "FAILED",
        "unrealized_pnl_usdt": -2.0,
    })
    position_manager = __import__(
        "directional_position_manager"
    ).DirectionalPositionManager(store)
    protection = FakeProtection()
    redis = FakeRedis()
    manager = DirectionalExitManager(
        store, position_manager, FakeRisk(), AlreadyFlatAdapter(), protection,
        redis, stop_buffer_atr=0.5, quantity_step=0.01, minimum_quantity=0.01,
        tp1_fraction=0.5, clock_ms=lambda: 123000000000,
    )
    result = manager.retry_emergency_exit("p1")
    assert result.status == "CLOSED"
    assert result.reason == "exchange_already_flat_pnl_estimated"
    assert store.position["status"] == "CLOSED"
    # No stop/close fill exists; last monitor mark (entry 100, uPnL -2)
    # recovers exit price 98 and still records a PnL event.
    assert abs(store.position["realized_pnl_usdt"] - (-2.0)) < 1e-9
    assert store.position["realized_pnl_usdt"] is not None
    assert len(store.pnl_events) == 1
    estimated = [payload for kind, payload in store.events
                 if kind == "EMERGENCY_CLOSE_PNL_ESTIMATED"]
    assert len(estimated) == 1
    assert estimated[0]["source"] == "last_unrealized_mark"
