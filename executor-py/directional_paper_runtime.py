"""Isolated, SQLite-backed Directional paper runtime.

This runtime only constructs the in-memory paper broker/adapters. It accepts no
exchange client and has no CCXT/network dependency. It is intentionally not the
production DirectionalRuntime.
"""
from dataclasses import asdict
import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Dict, Optional

from directional_paper_broker import (
    PaperDirectionalBroker, PaperDirectionalOrderAdapter,
    PaperDirectionalProtectionAdapter, PaperOrder,
)
from directional_protection import NormalizedProtectiveOrder


class SQLitePaperLedger:
    def __init__(self, database_path: str):
        if not database_path:
            raise ValueError("paper ledger database path is required")
        self.database_path = database_path
        self._lock = threading.RLock()
        with self._connection() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS paper_state (
                    singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
                    snapshot_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute("""
                CREATE TABLE IF NOT EXISTS paper_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    event_type TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)

    def _connect(self):
        db = sqlite3.connect(self.database_path, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    @contextmanager
    def _connection(self):
        db = self._connect()
        try:
            with db:
                yield db
        finally:
            db.close()

    def load_snapshot(self):
        with self._lock, self._connection() as db:
            row = db.execute(
                "SELECT snapshot_json FROM paper_state WHERE singleton = 1"
            ).fetchone()
            return json.loads(row["snapshot_json"]) if row else None

    def save(self, snapshot: dict, event_type: str, payload: dict):
        encoded_snapshot = json.dumps(snapshot, sort_keys=True, allow_nan=False)
        encoded_payload = json.dumps(payload, sort_keys=True, allow_nan=False)
        with self._lock, self._connection() as db:
            db.execute("""
                INSERT INTO paper_state(singleton, snapshot_json, updated_at)
                VALUES(1, ?, CURRENT_TIMESTAMP)
                ON CONFLICT(singleton) DO UPDATE SET
                    snapshot_json=excluded.snapshot_json,
                    updated_at=CURRENT_TIMESTAMP
            """, (encoded_snapshot,))
            db.execute(
                "INSERT INTO paper_events(event_type, payload_json) VALUES(?, ?)",
                (event_type, encoded_payload),
            )

    def events(self):
        with self._lock, self._connection() as db:
            rows = db.execute(
                "SELECT event_id, event_type, payload_json, created_at "
                "FROM paper_events ORDER BY event_id"
            ).fetchall()
            return tuple({
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "payload": json.loads(row["payload_json"]),
                "created_at": row["created_at"],
            } for row in rows)


class _PersistentPaperProtectionAdapter:
    """Persist every protective-stop mutation through the owning runtime."""

    def __init__(self, runtime, market_type: str):
        self._runtime = runtime
        self.market_type = market_type
        self.broker = runtime.broker
        self._adapter = PaperDirectionalProtectionAdapter(self.broker, market_type)

    def place_stop_market(self, symbol, side, quantity, trigger_price, reduce_only, client_order_id):
        with self._runtime._lock:
            self._runtime._ensure_ready()
            order = self._adapter.place_stop_market(
                symbol, side, quantity, trigger_price, reduce_only, client_order_id,
            )
            self._runtime._persist("PROTECTIVE_STOP_PLACED", {
                "market_type": self.market_type, "order_id": order.order_id,
                "symbol": symbol, "side": side, "quantity": quantity,
                "trigger_price": trigger_price,
            })
            return order

    def fetch_stop_order(self, order_id: str, symbol: str):
        return self._adapter.fetch_stop_order(order_id, symbol)

    def cancel_stop_order(self, order_id: str, symbol: str) -> bool:
        with self._runtime._lock:
            self._runtime._ensure_ready()
            canceled = self._adapter.cancel_stop_order(order_id, symbol)
            if canceled:
                self._runtime._persist("PROTECTIVE_STOP_CANCELED", {
                    "market_type": self.market_type, "order_id": order_id,
                    "symbol": symbol,
                })
            return canceled

class PaperDirectionalRuntime:
    """Persistent paper-only broker lifecycle; never accepts exchange clients."""

    def __init__(
        self,
        database_path: str,
        initial_prices: Optional[Dict[str, float]] = None,
        *,
        initial_spot_balances: Optional[Dict[str, float]] = None,
        slippage_pct: float = 0.0,
    ):
        self.ledger = SQLitePaperLedger(database_path)
        self._lock = threading.RLock()
        self._halted = False
        snapshot = self.ledger.load_snapshot()
        if snapshot is None:
            if not initial_prices:
                raise ValueError("initial prices are required for a new paper runtime")
            self.broker = PaperDirectionalBroker(
                initial_prices,
                initial_spot_balances=initial_spot_balances,
                slippage_pct=slippage_pct,
            )
            self._persist("RUNTIME_INITIALIZED", {
                "symbols": sorted(initial_prices),
                "mode": "paper",
            })
        else:
            self.broker = self._restore_broker(snapshot)
        self._orders = {
            market: PaperDirectionalOrderAdapter(self.broker, market)
            for market in ("spot", "linear_perpetual")
        }
        self._protection = {
            market: PaperDirectionalProtectionAdapter(self.broker, market)
            for market in ("spot", "linear_perpetual")
        }

    @staticmethod
    def _snapshot_broker(broker: PaperDirectionalBroker) -> dict:
        return {
            "prices": broker._prices,
            "spot_baselines": broker._spot_baselines,
            "spot_balances": broker._spot_balances,
            "short_quantities": broker._short_quantities,
            "orders": {key: asdict(value) for key, value in broker._orders.items()},
            "client_orders": broker._client_orders,
            "stops": {key: asdict(value) for key, value in broker._stops.items()},
            "next_order": broker._next_order,
            "slippage_pct": broker.slippage_pct,
        }

    @staticmethod
    def _restore_broker(snapshot: dict) -> PaperDirectionalBroker:
        broker = PaperDirectionalBroker(
            snapshot["prices"],
            initial_spot_balances=snapshot["spot_balances"],
            slippage_pct=float(snapshot["slippage_pct"]),
        )
        broker._spot_baselines = {
            str(key): float(value) for key, value in snapshot["spot_baselines"].items()
        }
        broker._short_quantities = {
            str(key): float(value) for key, value in snapshot["short_quantities"].items()
        }
        broker._orders = {
            key: PaperOrder(**value) for key, value in snapshot["orders"].items()
        }
        broker._client_orders = dict(snapshot["client_orders"])
        broker._stops = {
            key: NormalizedProtectiveOrder(**value)
            for key, value in snapshot["stops"].items()
        }
        broker._next_order = int(snapshot["next_order"])
        if broker._next_order < 1:
            raise ValueError("invalid paper order sequence in persisted state")
        return broker

    def _ensure_ready(self):
        if self._halted:
            raise RuntimeError("paper runtime is halted after a persistence failure; recover first")

    def _persist(self, event_type: str, payload: dict):
        try:
            self.ledger.save(self._snapshot_broker(self.broker), event_type, payload)
        except Exception:
            self._halted = True
            raise

    def order_adapter(self, market_type: str) -> PaperDirectionalOrderAdapter:
        self._ensure_ready()
        try:
            return self._orders[market_type]
        except KeyError as exc:
            raise ValueError("unsupported paper market type") from exc

    def protection_adapter(self, market_type: str):
        self._ensure_ready()
        if market_type not in self._protection:
            raise ValueError("unsupported paper market type")
        return _PersistentPaperProtectionAdapter(self, market_type)

    def capture_spot_baseline(self, symbol: str) -> float:
        with self._lock:
            self._ensure_ready()
            balance = self._orders["spot"].fetch_spot_base_balance(symbol)
            self._persist("SPOT_BASELINE_CAPTURED", {
                "symbol": symbol, "baseline_balance": balance,
            })
            return balance

    def spot_balance(self, symbol: str) -> float:
        return self.broker.spot_balance(symbol)

    def short_quantity(self, symbol: str) -> float:
        return self.broker.short_quantity(symbol)

    def fetch_order(self, order_id: str, symbol: str):
        order = self.broker.get_order(order_id)
        if order.symbol != symbol:
            raise ValueError("paper order symbol mismatch")
        return order

    def fetch_stop(self, order_id: str, symbol: str):
        stop = self.broker.get_stop(order_id)
        if stop.symbol != symbol:
            raise ValueError("paper stop symbol mismatch")
        return stop

    def cancel_stop(self, market_type: str, order_id: str, symbol: str) -> bool:
        with self._lock:
            self._ensure_ready()
            canceled = self._protection[market_type].cancel_stop_order(order_id, symbol)
            if canceled:
                self._persist("PROTECTIVE_STOP_CANCELED", {
                    "market_type": market_type, "order_id": order_id, "symbol": symbol,
                })
            return canceled

    def cancel_entry(self, market_type: str, order_id: str, symbol: str):
        with self._lock:
            self._ensure_ready()
            order = self._orders[market_type].cancel_entry(order_id, symbol)
            self._persist("ENTRY_CANCELED", {
                "market_type": market_type, "order_id": order_id,
                "symbol": symbol, "status": order.status,
            })
            return order

    def update_mark_price(self, symbol: str, price: float):
        with self._lock:
            self._ensure_ready()
            self.broker.set_mark_price(symbol, price)
            self._persist("MARK_PRICE_UPDATED", {"symbol": symbol, "price": price})

    def reduce_position(
        self, market_type: str, symbol: str, position_side: str,
        quantity: float, baseline_base_balance: Optional[float] = None,
    ):
        with self._lock:
            self._ensure_ready()
            order = self._orders[market_type].reduce_position(
                symbol, position_side, quantity, baseline_base_balance
            )
            self._persist("POSITION_REDUCED", {
                "market_type": market_type, "symbol": symbol,
                "position_side": position_side, "quantity": quantity,
                "order_id": order.order_id, "filled_quantity": order.filled_quantity,
                "average_price": order.average_price,
            })
            return order

    def close_position(
        self, market_type: str, symbol: str, position_side: str,
        quantity: Optional[float] = None,
        baseline_base_balance: Optional[float] = None,
    ):
        with self._lock:
            self._ensure_ready()
            result, flat = self._orders[market_type].close_position(
                symbol, position_side, quantity, baseline_base_balance
            )
            self._persist("POSITION_CLOSED" if flat else "POSITION_PARTIALLY_CLOSED", {
                "market_type": market_type, "symbol": symbol,
                "position_side": position_side,
                "order_id": result.get("id") if result else None,
                "filled_quantity": result.get("filled", 0.0) if result else 0.0,
                "flat": flat,
            })
            return result, flat

    def submit_entry(
        self, market_type: str, symbol: str, side: str,
        quantity: float, plan, client_order_id: str,
    ):
        with self._lock:
            self._ensure_ready()
            order = self._orders[market_type].place_entry(
                symbol, side, quantity, plan, client_order_id
            )
            self._persist("ENTRY_SUBMITTED", {
                "market_type": market_type, "symbol": symbol,
                "order_id": order.order_id, "client_order_id": client_order_id,
                "filled_quantity": order.filled_quantity, "status": order.status,
            })
            return order

    def place_protective_stop(
        self, market_type: str, symbol: str, side: str,
        quantity: float, trigger_price: float, client_order_id: str,
    ):
        with self._lock:
            self._ensure_ready()
            order = self._protection[market_type].place_stop_market(
                symbol, side, quantity, trigger_price, True, client_order_id
            )
            self._persist("PROTECTIVE_STOP_PLACED", {
                "market_type": market_type, "symbol": symbol,
                "order_id": order.order_id, "quantity": quantity,
                "trigger_price": trigger_price,
            })
            return order

    def process_bar(self, symbol: str, open_: float, high: float, low: float, close: float):
        with self._lock:
            self._ensure_ready()
            triggered = self.broker.process_bar(symbol, open_, high, low, close)
            self._persist("BAR_PROCESSED", {
                "symbol": symbol, "open": open_, "high": high,
                "low": low, "close": close,
                "triggered_stop_ids": [item.order_id for item in triggered],
            })
            return triggered

    def recover(self) -> dict:
        """Reload committed state into a fresh broker and validate its invariants."""
        with self._lock:
            snapshot = self.ledger.load_snapshot()
            if snapshot is None:
                raise RuntimeError("paper runtime has no committed state")
            self.broker = self._restore_broker(snapshot)
            self._halted = False
            self._orders = {
                market: PaperDirectionalOrderAdapter(self.broker, market)
                for market in ("spot", "linear_perpetual")
            }
            self._protection = {
                market: PaperDirectionalProtectionAdapter(self.broker, market)
                for market in ("spot", "linear_perpetual")
            }
            report = self.reconcile()
            self._persist("RUNTIME_RECOVERED", report)
            self._halted = not report["ready"]
            return report

    def reconcile(self) -> dict:
        """Check durable paper orders/stops against aggregate simulated exposure."""
        issues = []
        for order_id, order in self.broker._orders.items():
            if order.order_id != order_id or order.filled_quantity < 0:
                issues.append({"type": "ORDER_STATE_INVALID", "order_id": order_id})
            if order.filled_quantity > order.requested_quantity + 1e-9:
                issues.append({"type": "ORDER_OVERFILLED", "order_id": order_id})

        active_stops = {}
        for stop_id, stop in self.broker._stops.items():
            if stop.order_id != stop_id:
                issues.append({"type": "STOP_ID_MISMATCH", "order_id": stop_id})
                continue
            if stop.status.lower() != "open":
                continue
            key = (stop.symbol, stop.side.lower())
            active_stops[key] = active_stops.get(key, 0.0) + stop.quantity

        for (symbol, side), protected_quantity in active_stops.items():
            try:
                if side == "sell":
                    exposure = self.broker._spot_owned(
                        symbol, self.broker._spot_baselines.get(symbol)
                    )
                elif side == "buy":
                    exposure = self.broker.short_quantity(symbol)
                else:
                    issues.append({
                        "type": "STOP_SIDE_INVALID", "symbol": symbol, "side": side,
                    })
                    continue
            except Exception as exc:
                issues.append({
                    "type": "STOP_EXPOSURE_UNAVAILABLE", "symbol": symbol,
                    "side": side, "reason": str(exc),
                })
                continue
            if protected_quantity > exposure + 1e-9:
                issues.append({
                    "type": "STOP_EXCEEDS_EXPOSURE",
                    "symbol": symbol, "side": side,
                    "exposure": exposure, "stop_quantity": protected_quantity,
                })
        return {"ready": not issues, "issues": issues}
