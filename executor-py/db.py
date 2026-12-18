"""PostgreSQL persistence store for runtime settings, signals, executions, positions, and risk events."""

import json
import logging
import math
import os
import time
from typing import Any, Dict, List, Optional

logger = logging.getLogger(__name__)


class PostgresStore:
    """Thin PostgreSQL persistence wrapper using psycopg v3 (with injectable connection for tests)."""

    def __init__(self, dsn: Optional[str] = None, conn: Optional[Any] = None):
        self.dsn = dsn or os.getenv("DATABASE_URL", "")
        self._conn = conn

    def _get_conn(self) -> Any:
        if self._conn is not None and not getattr(self._conn, "closed", False):
            return self._conn
        if not self.dsn:
            return None
        import psycopg

        self._conn = psycopg.connect(self.dsn, autocommit=True)
        return self._conn

    def sync_env_overrides(
        self,
        dry_run: Optional[bool] = None,
        canary_max_notional_usdt: Optional[float] = None,
        max_open_positions: Optional[int] = None,
        max_leg_drawdown_pct: Optional[float] = None,
    ) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            if dry_run is not None:
                cur.execute("UPDATE runtime_settings SET dry_run = %s, updated_at = NOW()", (bool(dry_run),))
            if canary_max_notional_usdt is not None:
                cur.execute(
                    "UPDATE runtime_settings SET canary_max_notional_usdt = %s, updated_at = NOW()",
                    (float(canary_max_notional_usdt),),
                )
            if max_open_positions is not None:
                cur.execute(
                    "UPDATE runtime_settings SET max_open_positions = %s, updated_at = NOW()",
                    (int(max_open_positions),),
                )
            if max_leg_drawdown_pct is not None:
                cur.execute(
                    "UPDATE runtime_settings SET max_leg_drawdown_pct = %s, updated_at = NOW()",
                    (float(max_leg_drawdown_pct),),
                )

    def update_runtime_setting(
        self, setting_name: str, value: Any, profile_id: Optional[str] = None
    ) -> bool:
        allowed = {
            "dry_run",
            "canary_max_notional_usdt",
            "max_notional_usdt",
            "max_open_positions",
            "max_leg_drawdown_pct",
            "min_profit_usdt",
            "max_loss_usdt",
            "allow_loss_on_hold",
        }
        if setting_name not in allowed:
            return False
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor() as cur:
            if profile_id:
                cur.execute(
                    f"UPDATE runtime_settings SET {setting_name} = %s, updated_at = NOW() WHERE profile_id = %s",
                    (value, profile_id),
                )
            else:
                cur.execute(
                    f"UPDATE runtime_settings SET {setting_name} = %s, updated_at = NOW()",
                    (value,),
                )
        return True

    def get_active_positions_count(self) -> int:
        conn = self._get_conn()
        if conn is None:
            return 0
        with conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM active_positions WHERE status = 'OPEN'")
            if hasattr(cur, "fetchone"):
                row = cur.fetchone()
            else:
                rows = cur.fetchall() if hasattr(cur, "fetchall") else []
                row = rows[0] if rows else None
            return int(row[0]) if row and len(row) > 0 and row[0] is not None else 0

    def ensure_schema(self, schema_sql_path: str = "configs/init.sql") -> None:
        conn = self._get_conn()
        if conn is None or not os.path.exists(schema_sql_path):
            return
        with open(schema_sql_path, "r", encoding="utf-8") as f:
            sql_text = f.read()
        with conn.cursor() as cur:
            cur.execute(sql_text)

    def load_profile_settings(self) -> Dict[str, Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return {}
        with conn.cursor() as cur:
            cur.execute(
                "SELECT profile_id, enabled, dry_run, canary_max_notional_usdt, max_notional_usdt, "
                "target_hold_days, basis_target_spread, basis_adverse_stop_spread, "
                "min_profit_usdt, max_loss_usdt, allow_loss_on_hold, "
                "funding_flip_confirm_samples, funding_flip_confirm_window_ms, "
                "max_leg_drawdown_pct, max_open_positions "
                "FROM runtime_settings"
            )
            rows = cur.fetchall()
        profiles: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            values = list(row)
            if len(values) < 15:
                values.extend([None] * (15 - len(values)))
            (
                pid, enabled, dry_run, canary_cap, max_notional, target_hold_days,
                basis_target_spread, basis_adverse_stop_spread,
                min_profit_usdt, max_loss_usdt, allow_loss_on_hold,
                funding_flip_confirm_samples, funding_flip_confirm_window_ms,
                max_leg_drawdown_pct, max_open_positions,
            ) = values
            profiles[str(pid)] = {
                "enabled": bool(enabled),
                "dry_run": bool(dry_run),
                "canary_max_notional_usdt": float(canary_cap) if canary_cap is not None else None,
                "max_notional_usdt": float(max_notional) if max_notional is not None else None,
                "target_hold_days": float(target_hold_days) if target_hold_days is not None else None,
                "basis_target_spread": float(basis_target_spread) if basis_target_spread is not None else None,
                "basis_adverse_stop_spread": (
                    float(basis_adverse_stop_spread) if basis_adverse_stop_spread is not None else None
                ),
                "min_profit_usdt": float(min_profit_usdt) if min_profit_usdt is not None else None,
                "max_loss_usdt": float(max_loss_usdt) if max_loss_usdt is not None else None,
                "allow_loss_on_hold": (
                    bool(allow_loss_on_hold) if allow_loss_on_hold is not None else None
                ),
                "funding_flip_confirm_samples": (
                    int(funding_flip_confirm_samples) if funding_flip_confirm_samples is not None else 3
                ),
                "funding_flip_confirm_window_ms": (
                    int(funding_flip_confirm_window_ms) if funding_flip_confirm_window_ms is not None else 300000
                ),
                "max_leg_drawdown_pct": (
                    float(max_leg_drawdown_pct) if max_leg_drawdown_pct is not None else 0.60
                ),
                "max_open_positions": (
                    int(max_open_positions) if max_open_positions is not None else 3
                ),
            }
        return profiles

    def reserve_directional_budget(
        self,
        position_id: str,
        risk_group_id: str,
        group_budget_usdt: float,
        risk_amount_usdt: float,
        notional_usdt: float,
    ) -> bool:
        """Atomically reserve shared parent/child risk and the portfolio-wide notional cap."""
        import math

        values = (group_budget_usdt, risk_amount_usdt, notional_usdt)
        if not all(math.isfinite(value) for value in values):
            raise ValueError("directional budget values must be finite")
        if group_budget_usdt <= 0 or risk_amount_usdt <= 0 or notional_usdt <= 0:
            raise ValueError("directional budget reservations must be > 0")
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO directional_risk_groups (risk_group_id, budget_usdt)
                    VALUES (%s, %s)
                    ON CONFLICT (risk_group_id) DO NOTHING
                    """,
                    (str(risk_group_id), group_budget_usdt),
                )
                cur.execute(
                    """
                    SELECT budget_usdt, reserved_risk_usdt
                    FROM directional_risk_groups
                    WHERE risk_group_id = %s
                    FOR UPDATE
                    """,
                    (str(risk_group_id),),
                )
                group = cur.fetchone()
                if group is None:
                    raise RuntimeError("directional risk group disappeared during reservation")
                if abs(float(group[0]) - group_budget_usdt) > 1e-9:
                    raise ValueError("shared risk group budget cannot be changed during an active group")
                cur.execute(
                    "SELECT 1 FROM directional_risk_reservations WHERE position_id = %s",
                    (str(position_id),),
                )
                if cur.fetchone() is not None:
                    return False
                if float(group[1]) + risk_amount_usdt > group_budget_usdt + 1e-9:
                    return False

                cur.execute(
                    """
                    SELECT cap_usdt, allocated_notional_usdt
                    FROM directional_portfolio_allocation
                    WHERE singleton_id = 1
                    FOR UPDATE
                    """
                )
                allocation = cur.fetchone()
                if allocation is None:
                    raise RuntimeError("directional portfolio allocation row is missing")
                cap, allocated = float(allocation[0]), float(allocation[1])
                if allocated + notional_usdt > cap + 1e-9:
                    return False

                cur.execute(
                    """
                    INSERT INTO directional_risk_reservations (
                        position_id, risk_group_id, reserved_risk_usdt
                    ) VALUES (%s, %s, %s)
                    """,
                    (str(position_id), str(risk_group_id), risk_amount_usdt),
                )
                cur.execute(
                    """
                    INSERT INTO directional_allocation_reservations (position_id, notional_usdt)
                    VALUES (%s, %s)
                    """,
                    (str(position_id), notional_usdt),
                )
                cur.execute(
                    """
                    UPDATE directional_risk_groups
                    SET reserved_risk_usdt = reserved_risk_usdt + %s, updated_at = NOW()
                    WHERE risk_group_id = %s
                    """,
                    (risk_amount_usdt, str(risk_group_id)),
                )
                cur.execute(
                    """
                    UPDATE directional_portfolio_allocation
                    SET allocated_notional_usdt = allocated_notional_usdt + %s, updated_at = NOW()
                    WHERE singleton_id = 1
                    """,
                    (notional_usdt,),
                )
        return True

    def release_directional_budget(self, position_id: str) -> bool:
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT risk_group_id, reserved_risk_usdt
                    FROM directional_risk_reservations
                    WHERE position_id = %s AND released_at IS NULL
                    FOR UPDATE
                    """,
                    (str(position_id),),
                )
                risk_row = cur.fetchone()
                cur.execute(
                    """
                    SELECT notional_usdt
                    FROM directional_allocation_reservations
                    WHERE position_id = %s AND released_at IS NULL
                    FOR UPDATE
                    """,
                    (str(position_id),),
                )
                allocation_row = cur.fetchone()
                if risk_row is None and allocation_row is None:
                    # Nothing outstanding: release is idempotent. A retried
                    # close (e.g. after a spurious reconciliation flip) must
                    # not halt the whole executor (live 2026-12-15).
                    return True
                if risk_row is None or allocation_row is None:
                    return False
                cur.execute(
                    """
                    UPDATE directional_risk_groups
                    SET reserved_risk_usdt = GREATEST(0, reserved_risk_usdt - %s), updated_at = NOW()
                    WHERE risk_group_id = %s
                    """,
                    (float(risk_row[1]), str(risk_row[0])),
                )
                cur.execute(
                    """
                    UPDATE directional_portfolio_allocation
                    SET allocated_notional_usdt = GREATEST(0, allocated_notional_usdt - %s),
                        updated_at = NOW()
                    WHERE singleton_id = 1
                    """,
                    (float(allocation_row[0]),),
                )
                cur.execute(
                    "UPDATE directional_risk_reservations SET released_at = NOW() WHERE position_id = %s",
                    (str(position_id),),
                )
                cur.execute(
                    "UPDATE directional_allocation_reservations SET released_at = NOW() WHERE position_id = %s",
                    (str(position_id),),
                )
        return True

    def directional_portfolio_state(self) -> Dict[str, float]:
        conn = self._get_conn()
        if conn is None:
            return {}
        with conn.cursor() as cur:
            cur.execute(
                "SELECT cap_usdt, allocated_notional_usdt "
                "FROM directional_portfolio_allocation WHERE singleton_id = 1"
            )
            row = cur.fetchone()
        if row is None:
            return {}
        cap, allocated = float(row[0]), float(row[1])
        return {
            "allocation_cap_usdt": cap,
            "allocated_notional_usdt": allocated,
            "allocation_remaining_usdt": max(0.0, cap - allocated),
        }

    def directional_open_reserved_risk_usdt(self) -> Optional[float]:
        conn = self._get_conn()
        if conn is None:
            return None
        with conn.cursor() as cur:
            cur.execute(
                "SELECT COALESCE(SUM(reserved_risk_usdt), 0) "
                "FROM directional_positions "
                "WHERE status NOT IN ('CLOSED', 'CANCELLED')"
            )
            row = cur.fetchone()
        return float(row[0]) if row else None

    def record_directional_pnl_event(
        self,
        position_id: str,
        exchange_order_id: str,
        utc_date,
        gross_pnl_usdt: float,
        fee_usdt: float,
        funding_usdt: float = 0.0,
        pnl_status: str = "INCOMPLETE",
    ) -> bool:
        values = (gross_pnl_usdt, fee_usdt, funding_usdt)
        if not exchange_order_id or not all(math.isfinite(float(v)) for v in values):
            return False
        if fee_usdt < 0 or pnl_status not in ("VERIFIED", "ESTIMATED", "INCOMPLETE"):
            return False
        net_pnl = float(gross_pnl_usdt) - float(fee_usdt) + float(funding_usdt)
        conn = self._get_conn()
        if conn is None:
            return False
        rank = {"INCOMPLETE": 0, "ESTIMATED": 1, "VERIFIED": 2}
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO directional_pnl_events (
                    exchange_order_id, position_id, utc_date, gross_pnl_usdt,
                    fee_usdt, funding_usdt, net_pnl_usdt, pnl_status
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (exchange_order_id) DO NOTHING
                RETURNING exchange_order_id
                """,
                (
                    str(exchange_order_id), str(position_id), utc_date,
                    float(gross_pnl_usdt), float(fee_usdt), float(funding_usdt),
                    net_pnl, pnl_status,
                ),
            )
            inserted = cur.fetchone()
            if inserted is None:
                cur.execute(
                    "SELECT position_id, utc_date, gross_pnl_usdt, fee_usdt, funding_usdt, "
                    "net_pnl_usdt, pnl_status "
                    "FROM directional_pnl_events WHERE exchange_order_id = %s",
                    (str(exchange_order_id),),
                )
                existing = cur.fetchone()
                if existing is None or str(existing[0]) != str(position_id):
                    return False
                existing_date = existing[1]
                existing_gross = float(existing[2])
                existing_fee = float(existing[3])
                existing_funding = float(existing[4])
                existing_net = float(existing[5])
                existing_status = str(existing[6] or "INCOMPLETE")
                values_equal = (
                    existing_date == utc_date
                    and abs(existing_gross - float(gross_pnl_usdt)) <= 1e-9
                    and abs(existing_fee - float(fee_usdt)) <= 1e-9
                    and abs(existing_funding - float(funding_usdt)) <= 1e-9
                    and abs(existing_net - net_pnl) <= 1e-9
                )
                if existing_status == pnl_status:
                    return values_equal
                if rank.get(pnl_status, 0) < rank.get(existing_status, 0):
                    # Never downgrade VERIFIED/ESTIMATED accounting from a
                    # retried close. Treat the existing stronger event as the
                    # authoritative idempotent result instead of failing.
                    return True
                # Upgrade the same order's event to the stronger status. The
                # daily ledger must gain/move the delta exactly once.
                cur.execute(
                    """
                    UPDATE directional_pnl_events
                    SET utc_date = %s, gross_pnl_usdt = %s, fee_usdt = %s,
                        funding_usdt = %s, net_pnl_usdt = %s, pnl_status = %s
                    WHERE exchange_order_id = %s AND position_id = %s
                    """,
                    (
                        utc_date, float(gross_pnl_usdt), float(fee_usdt),
                        float(funding_usdt), net_pnl, pnl_status,
                        str(exchange_order_id), str(position_id),
                    ),
                )
                old_counted = existing_status in ("VERIFIED", "ESTIMATED")
                new_counted = pnl_status in ("VERIFIED", "ESTIMATED")
                if old_counted and existing_date == utc_date:
                    delta = (net_pnl if new_counted else 0.0) - existing_net
                    if abs(delta) > 1e-12:
                        cur.execute(
                            """
                            UPDATE directional_daily_pnl
                            SET realized_pnl_usdt = realized_pnl_usdt + %s,
                                updated_at = NOW()
                            WHERE utc_date = %s
                            """,
                            (delta, utc_date),
                        )
                else:
                    if old_counted:
                        cur.execute(
                            """
                            UPDATE directional_daily_pnl
                            SET realized_pnl_usdt = realized_pnl_usdt - %s,
                                updated_at = NOW()
                            WHERE utc_date = %s
                            """,
                            (existing_net, existing_date),
                        )
                    if new_counted:
                        cur.execute(
                            """
                            INSERT INTO directional_daily_pnl (utc_date, realized_pnl_usdt)
                            VALUES (%s, %s)
                            ON CONFLICT (utc_date) DO UPDATE SET
                                realized_pnl_usdt = directional_daily_pnl.realized_pnl_usdt + EXCLUDED.realized_pnl_usdt,
                                updated_at = NOW()
                            """,
                            (utc_date, net_pnl),
                        )
                return True
            # Incomplete fills/fees/funding are retained for audit but MUST NOT
            # enter the daily-loss ledger as if unknown costs were zero.
            if pnl_status in ("VERIFIED", "ESTIMATED"):
                cur.execute(
                    """
                    INSERT INTO directional_daily_pnl (utc_date, realized_pnl_usdt)
                    VALUES (%s, %s)
                    ON CONFLICT (utc_date) DO UPDATE SET
                        realized_pnl_usdt = directional_daily_pnl.realized_pnl_usdt + EXCLUDED.realized_pnl_usdt,
                        updated_at = NOW()
                    """,
                    (utc_date, net_pnl),
                )
        return True

    def directional_daily_realized_pnl(self, utc_date) -> Optional[float]:
        conn = self._get_conn()
        if conn is None:
            return None
        with conn.cursor() as cur:
            cur.execute(
                "SELECT realized_pnl_usdt FROM directional_daily_pnl WHERE utc_date = %s",
                (utc_date,),
            )
            row = cur.fetchone()
        return float(row[0]) if row else 0.0

    def validate_directional_allocation_cap(self, expected_cap_usdt: float = 50.0) -> bool:
        """Fail closed unless the persisted portfolio cap matches the reviewed config."""
        if not math.isfinite(float(expected_cap_usdt)) or abs(float(expected_cap_usdt) - 50.0) > 1e-9:
            return False
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor() as cur:
            cur.execute(
                "SELECT cap_usdt FROM directional_portfolio_allocation WHERE singleton_id = 1"
            )
            row = cur.fetchone()
        return bool(row is not None and row[0] is not None and abs(float(row[0]) - 50.0) <= 1e-9)

    def directional_active_budget_reservations(self) -> Dict[str, Any]:
        """Return active risk/allocation reservations and detect cross-table drift."""
        conn = self._get_conn()
        if conn is None:
            raise RuntimeError("directional budget reservation store is unavailable")
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT position_id, risk_group_id, reserved_risk_usdt
                FROM directional_risk_reservations
                WHERE released_at IS NULL
                """
            )
            risk_rows = cur.fetchall()
            cur.execute(
                """
                SELECT position_id, notional_usdt
                FROM directional_allocation_reservations
                WHERE released_at IS NULL
                """
            )
            allocation_rows = cur.fetchall()

        risk = {
            str(row[0]): {
                "risk_group_id": str(row[1]),
                "risk_amount_usdt": float(row[2]),
            }
            for row in risk_rows
        }
        allocation = {
            str(row[0]): float(row[1])
            for row in allocation_rows
        }
        risk_ids, allocation_ids = set(risk), set(allocation)
        reservations = {
            position_id: {
                **risk[position_id],
                "notional_usdt": allocation[position_id],
            }
            for position_id in sorted(risk_ids & allocation_ids)
        }
        return {
            "reservations": reservations,
            "incomplete_position_ids": sorted(risk_ids ^ allocation_ids),
        }

    def directional_budget_state(self, risk_group_id: str) -> Dict[str, float]:
        conn = self._get_conn()
        if conn is None:
            return {}
        with conn.cursor() as cur:
            cur.execute(
                "SELECT budget_usdt, reserved_risk_usdt FROM directional_risk_groups WHERE risk_group_id = %s",
                (str(risk_group_id),),
            )
            group = cur.fetchone()
            cur.execute(
                "SELECT cap_usdt, allocated_notional_usdt FROM directional_portfolio_allocation WHERE singleton_id = 1"
            )
            allocation = cur.fetchone()
        if group is None or allocation is None:
            return {}
        return {
            "group_budget_usdt": float(group[0]),
            "reserved_risk_usdt": float(group[1]),
            "group_remaining_risk_usdt": max(0.0, float(group[0]) - float(group[1])),
            "allocation_cap_usdt": float(allocation[0]),
            "allocated_notional_usdt": float(allocation[1]),
            "allocation_remaining_usdt": max(0.0, float(allocation[0]) - float(allocation[1])),
        }

    def create_directional_position(self, position: Dict[str, Any]) -> bool:
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO directional_positions (
                    position_id, parent_position_id, risk_group_id, strategy_type,
                    exchange, market_type, symbol, side, status, entry_price,
                    initial_sl, current_sl, tp1_price, tp2_price, atr_1h_snapshot,
                    regime_4h_snapshot, risk_budget_usdt, reserved_risk_usdt,
                    quantity, notional_usdt, opened_at_ms
                ) VALUES (
                    %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s, %s
                )
                """,
                (
                    str(position["position_id"]),
                    position.get("parent_position_id"),
                    str(position["risk_group_id"]),
                    str(position["strategy_type"]),
                    str(position["exchange"]),
                    str(position["market_type"]),
                    str(position["symbol"]),
                    str(position["side"]),
                    str(position["status"]),
                    position.get("entry_price"),
                    position.get("initial_sl"),
                    position.get("current_sl"),
                    position.get("tp1_price"),
                    position.get("tp2_price"),
                    position.get("atr_1h_snapshot"),
                    json.dumps(position.get("regime_4h_snapshot") or {}),
                    float(position["risk_budget_usdt"]),
                    float(position.get("reserved_risk_usdt") or 0.0),
                    float(position.get("quantity") or 0.0),
                    float(position.get("notional_usdt") or 0.0),
                    position.get("opened_at_ms"),
                ),
            )
            return cur.rowcount > 0

    _DIRECTIONAL_PNL_GUARD_FIELDS = frozenset({
        "realized_pnl_usdt", "unrealized_pnl_usdt", "last_exit_price",
        "entry_fee_usdt", "exit_fee_usdt", "funding_usdt",
        "entry_fee_in_realized", "pnl_status", "exit_reason", "closed_at_ms",
    })

    def update_directional_position(self, position_id: str, updates: Dict[str, Any]) -> bool:
        return self._update_directional_position(
            position_id, updates, expected_status=None, open_only=False,
        )

    def update_open_directional_position(
        self, position_id: str, updates: Dict[str, Any], expected_status: str = None,
    ) -> bool:
        """Update a position only while it is still open (never reopen CLOSED).

        Reconciliation works from a snapshot; a close can commit before the
        reconciler persists its EMERGENCY_EXIT decision (live BNB 2026-12-16).
        Guarding the write keeps terminal rows terminal.
        """
        return self._update_directional_position(
            position_id, updates, expected_status=expected_status, open_only=True,
        )

    def _update_directional_position(
        self, position_id: str, updates: Dict[str, Any], *,
        expected_status: Any, open_only: bool,
    ) -> bool:
        allowed = {
            "status", "entry_price", "initial_sl", "current_sl", "tp1_price",
            "tp2_price", "atr_1h_snapshot", "regime_4h_snapshot",
            "risk_budget_usdt", "reserved_risk_usdt", "quantity", "notional_usdt",
            "realized_pnl_usdt", "unrealized_pnl_usdt", "exchange_stop_order_id",
            "protection_status", "trailing_active", "tp1_hit", "last_exit_price",
            "entry_fee_usdt", "exit_fee_usdt", "funding_usdt",
            "entry_fee_in_realized", "pnl_status",
            "pre_entry_base_balance", "exit_reason", "opened_at_ms", "closed_at_ms",
        }
        fields = [key for key in updates if key in allowed]
        if not fields:
            return False
        conn = self._get_conn()
        if conn is None:
            return False
        incoming_pnl_status = updates.get("pnl_status")
        guard_verified = (
            incoming_pnl_status is not None
            and str(incoming_pnl_status).upper() != "VERIFIED"
            and any(field in self._DIRECTIONAL_PNL_GUARD_FIELDS for field in fields)
        ) or (
            incoming_pnl_status is None
            and any(field in self._DIRECTIONAL_PNL_GUARD_FIELDS for field in fields)
        )
        assignments = []
        values = []
        for field in fields:
            value = updates[field]
            if field == "regime_4h_snapshot":
                assignments.append(f"{field} = %s::jsonb")
                values.append(json.dumps(value or {}))
            elif guard_verified and field in self._DIRECTIONAL_PNL_GUARD_FIELDS:
                assignments.append(
                    f"{field} = CASE WHEN pnl_status = 'VERIFIED' "
                    f"AND status IN ('CLOSED', 'CANCELLED') THEN {field} ELSE %s END"
                )
                values.append(value)
            else:
                assignments.append(f"{field} = %s")
                values.append(value)
        values.append(str(position_id))
        where = "position_id = %s"
        if open_only:
            where += " AND status NOT IN ('CLOSED', 'CANCELLED')"
        if expected_status is not None:
            where += " AND status = %s"
            values.append(str(expected_status))
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE directional_positions SET {', '.join(assignments)}, updated_at = NOW() WHERE {where}",
                tuple(values),
            )
            return cur.rowcount > 0

    def has_directional_incomplete_closed_positions(self) -> bool:
        """True while any closed directional row still lacks verified PnL."""
        conn = self._get_conn()
        if conn is None:
            raise RuntimeError("database unavailable")
        with conn.cursor() as cur:
            cur.execute(
                "SELECT 1 FROM directional_positions "
                "WHERE status = 'CLOSED' AND pnl_status = 'INCOMPLETE' LIMIT 1"
            )
            return cur.fetchone() is not None

    def load_directional_position(self, position_id: str) -> Optional[Dict[str, Any]]:
        """Load one directional position in any lifecycle state (including CLOSED)."""
        conn = self._get_conn()
        if conn is None:
            return None
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM directional_positions WHERE position_id = %s",
                (str(position_id),),
            )
            row = cur.fetchone()
            if row is None:
                return None
            columns = [column.name for column in cur.description]
        return dict(zip(columns, row))

    def record_directional_feature_snapshot(
        self, position_id: str, snapshot: Dict[str, Any]
    ) -> bool:
        """Persist the point-in-time entry feature snapshot for research."""
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO directional_feature_snapshots (position_id, snapshot)
                VALUES (%s, %s::jsonb)
                ON CONFLICT (position_id) DO UPDATE
                SET snapshot = EXCLUDED.snapshot
                """,
                (str(position_id), json.dumps(snapshot or {})),
            )
            return cur.rowcount > 0

    def update_directional_order_status(
        self, exchange_order_id: str, status: str, raw_response: Optional[Dict[str, Any]] = None
    ) -> bool:
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor() as cur:
            if raw_response is None:
                cur.execute(
                    "UPDATE directional_orders SET status = %s, updated_at = NOW() "
                    "WHERE exchange_order_id = %s",
                    (status, exchange_order_id),
                )
            else:
                cur.execute(
                    "UPDATE directional_orders SET status = %s, raw_response = %s::jsonb, updated_at = NOW() "
                    "WHERE exchange_order_id = %s",
                    (status, json.dumps(raw_response), exchange_order_id),
                )
            return cur.rowcount > 0

    def load_unresolved_directional_entry_orders(self) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT * FROM directional_orders
                WHERE order_role = 'ENTRY'
                  AND status NOT IN ('closed', 'canceled', 'cancelled', 'expired', 'rejected')
                ORDER BY created_at
                """
            )
            rows = cur.fetchall()
            columns = [column.name for column in cur.description]
        return [dict(zip(columns, row)) for row in rows]

    def load_open_directional_positions(self) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM directional_positions WHERE status NOT IN ('CLOSED', 'CANCELLED') ORDER BY created_at"
            )
            rows = cur.fetchall()
            columns = [column.name for column in cur.description]
        return [dict(zip(columns, row)) for row in rows]

    def directional_entry_gate_state(
        self, base_asset: str, day_start_ms: int, recent_closed_limit: int,
        closed_since_ms: int = 0,
    ) -> Dict[str, Any]:
        """Return the durable history the entry throttles evaluate.

        All timestamps are epoch milliseconds so the gate can compare them with
        its injected clock and stays independent of the database timezone.
        ``closed_since_ms`` bounds the emergency-streak window so a halt
        auto-resets instead of deadlocking on history no new entry can change.
        """
        conn = self._get_conn()
        if conn is None:
            raise RuntimeError("directional entry gate state store is unavailable")
        base = str(base_asset or "").strip().upper()
        limit = int(recent_closed_limit)
        if not base or limit < 1:
            raise ValueError("entry gate state requires a base asset and a positive limit")
        closed_since = int(closed_since_ms or 0)
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*) FROM directional_positions "
                "WHERE status NOT IN ('CLOSED', 'CANCELLED')"
            )
            open_positions = int(cur.fetchone()[0])
            cur.execute(
                "SELECT count(*) FROM directional_positions "
                "WHERE created_at >= to_timestamp(%s) AND quantity > 0",
                (float(day_start_ms) / 1000.0,),
            )
            entries_today = int(cur.fetchone()[0])
            cur.execute(
                "SELECT max(EXTRACT(EPOCH FROM created_at) * 1000) "
                "FROM directional_positions"
            )
            last_entry = cur.fetchone()[0]
            cur.execute(
                "SELECT closed_at_ms, exit_reason FROM directional_positions "
                "WHERE status = 'CLOSED' AND closed_at_ms IS NOT NULL "
                "AND upper(split_part(symbol, '/', 1)) = %s "
                "ORDER BY closed_at_ms DESC LIMIT 1",
                (base,),
            )
            latest = cur.fetchone()
            cur.execute(
                "SELECT exit_reason FROM directional_positions "
                "WHERE status = 'CLOSED' AND closed_at_ms IS NOT NULL "
                "AND closed_at_ms >= %s "
                "ORDER BY closed_at_ms DESC LIMIT %s",
                (closed_since, limit),
            )
            recent_reasons = [row[0] for row in cur.fetchall()]
        consecutive = 0
        for reason in recent_reasons:
            if str(reason or "").lower().startswith("emergency"):
                consecutive += 1
            else:
                break
        return {
            "open_positions": open_positions,
            "entries_today": entries_today,
            "last_entry_ms": int(last_entry) if last_entry is not None else None,
            "last_close_ms": int(latest[0]) if latest is not None else None,
            "last_close_reason": str(latest[1]) if latest and latest[1] else None,
            "consecutive_emergency_exits": consecutive,
        }

    def record_directional_event(
        self, position_id: str, event_type: str, payload: Optional[Dict[str, Any]] = None
    ) -> bool:
        conn = self._get_conn()
        if conn is None:
            return False
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO directional_position_events (position_id, event_type, payload)
                VALUES (%s, %s, %s::jsonb)
                """,
                (str(position_id), str(event_type), json.dumps(payload or {})),
            )
            return cur.rowcount > 0

    def load_directional_close_orders(self, position_id: str) -> List[Dict[str, Any]]:
        """Filled non-entry orders for a position, newest first."""
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                "SELECT * FROM directional_orders WHERE position_id = %s "
                "AND order_role <> 'ENTRY' AND filled_qty > 0 "
                "ORDER BY created_at DESC",
                (str(position_id),),
            )
            rows = cur.fetchall()
            columns = [column.name for column in cur.description]
        return [dict(zip(columns, row)) for row in rows]

    def upsert_directional_order(self, order: Dict[str, Any]) -> bool:
        conn = self._get_conn()
        if conn is None:
            return False
        columns = (
            "position_id", "exchange", "exchange_order_id", "client_order_id",
            "order_role", "side", "order_type", "requested_qty", "filled_qty",
            "reduce_only", "trigger_price", "status", "raw_response",
        )
        values = [
            str(order["position_id"]), str(order["exchange"]),
            order.get("exchange_order_id"), order.get("client_order_id"),
            str(order["order_role"]), str(order["side"]), str(order["order_type"]),
            float(order["requested_qty"]), float(order.get("filled_qty") or 0.0),
            bool(order.get("reduce_only", False)), order.get("trigger_price"),
            str(order["status"]), json.dumps(order.get("raw_response") or {}),
        ]
        if order.get("exchange_order_id"):
            conflict = "(exchange, exchange_order_id) WHERE exchange_order_id IS NOT NULL"
        elif order.get("client_order_id"):
            conflict = "(exchange, client_order_id) WHERE client_order_id IS NOT NULL"
        else:
            conflict = None
        sql = """
            INSERT INTO directional_orders (
                position_id, exchange, exchange_order_id, client_order_id,
                order_role, side, order_type, requested_qty, filled_qty,
                reduce_only, trigger_price, status, raw_response
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb)
        """
        if conflict:
            sql += f"""
                ON CONFLICT {conflict} DO UPDATE SET
                    position_id = EXCLUDED.position_id,
                    order_role = EXCLUDED.order_role,
                    side = EXCLUDED.side,
                    order_type = EXCLUDED.order_type,
                    requested_qty = EXCLUDED.requested_qty,
                    filled_qty = EXCLUDED.filled_qty,
                    reduce_only = EXCLUDED.reduce_only,
                    trigger_price = EXCLUDED.trigger_price,
                    status = EXCLUDED.status,
                    raw_response = EXCLUDED.raw_response,
                    updated_at = NOW()
            """
        with conn.cursor() as cur:
            cur.execute(sql, tuple(values))
            return cur.rowcount > 0

    def claim_signal(self, signal: Dict[str, Any]) -> Optional[bool]:
        """Durably claim a signal ID; return None only when PostgreSQL is unavailable."""
        conn = self._get_conn()
        if conn is None:
            return None
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO signal_audit (
                    signal_id, profile_id, route_type, base_asset,
                    target_notional_usdt, status, reason, payload, result
                ) VALUES (%s, %s, %s, %s, %s, 'EXECUTION_CLAIMED', NULL, %s, NULL)
                ON CONFLICT (signal_id) DO NOTHING
                RETURNING signal_id
                """,
                (
                    str(signal["signal_id"]),
                    str(signal.get("profile_id", "unknown")),
                    str(signal.get("route_type", "unknown")),
                    str(signal.get("base_asset", "unknown")),
                    float(signal.get("target_notional_usdt", 0.0)),
                    json.dumps(signal),
                ),
            )
            row = cur.fetchone()
        return row is not None

    def record_signal_outcome(self, signal: Dict[str, Any], result: Dict[str, Any]) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO signal_audit (
                    signal_id, profile_id, route_type, base_asset,
                    target_notional_usdt, status, reason, payload, result
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (signal_id) DO UPDATE SET
                    status = EXCLUDED.status,
                    reason = EXCLUDED.reason,
                    result = EXCLUDED.result
                """,
                (
                    str(signal.get("signal_id", "unknown")),
                    str(signal.get("profile_id", "unknown")),
                    str(signal.get("route_type", "unknown")),
                    str(signal.get("base_asset", "unknown")),
                    float(result.get("effective_notional_usdt") or signal.get("target_notional_usdt", 0.0)),
                    str(result.get("status", "UNKNOWN")),
                    result.get("reason"),
                    json.dumps(signal),
                    json.dumps(result),
                ),
            )

    def record_execution(self, signal: Dict[str, Any], result: Dict[str, Any]) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        status = str(result.get("status", "UNKNOWN"))
        qty = float(
            result.get("qty")
            or result.get("qty_filled_a")
            or result.get("qty_filled_b")
            or 0.0
        )
        sig_legs = signal.get("legs", {})
        leg_a = {
            **(result.get("leg_a") or sig_legs.get("leg_a", {})),
            "interval_hours": sig_legs.get("leg_a", {}).get("interval_hours", 8),
        }
        leg_b = {
            **(result.get("leg_b") or sig_legs.get("leg_b", {})),
            "interval_hours": sig_legs.get("leg_b", {}).get("interval_hours", 8),
        }
        opened_at_ms = int(
            result.get("opened_at_ms") or signal.get("generated_at_ms") or time.time() * 1000
        )
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO trade_executions (
                    signal_id, profile_id, base_asset, status, dry_run,
                    qty, effective_notional_usdt, leg_a, leg_b
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(signal.get("signal_id", "unknown")),
                    str(signal.get("profile_id", "unknown")),
                    str(signal.get("base_asset", "unknown")),
                    status,
                    bool(result.get("dry_run", True)),
                    qty,
                    float(result.get("effective_notional_usdt", 0.0)),
                    json.dumps(leg_a),
                    json.dumps(leg_b),
                ),
            )
            if status in (
                "FILLED",
                "FILLED_1TO1",
                "PARTIAL_ADJUSTED",
                "PARTIAL_FILLED_1TO1",
                "EMERGENCY_UNWIND_UNVERIFIED",
                "DRY_RUN",
                "DRY_RUN_Simulated",
            ) and qty > 0:
                cur.execute(
                    """
                    INSERT INTO active_positions (
                        base_asset, profile_id, qty, leg_a, leg_b, status, updated_at, opened_at_ms
                    ) VALUES (%s, %s, %s, %s, %s, %s, NOW(), %s)
                    ON CONFLICT (base_asset) DO UPDATE SET
                        profile_id = EXCLUDED.profile_id,
                        qty = EXCLUDED.qty,
                        leg_a = EXCLUDED.leg_a,
                        leg_b = EXCLUDED.leg_b,
                        status = EXCLUDED.status,
                        updated_at = NOW(),
                        opened_at_ms = EXCLUDED.opened_at_ms,
                        realized_pnl_usdt = NULL,
                        close_reason = NULL,
                        closed_at = NULL
                    """,
                    (
                        str(signal["base_asset"]),
                        str(signal["profile_id"]),
                        qty,
                        json.dumps(leg_a),
                        json.dumps(leg_b),
                        "EMERGENCY" if status == "EMERGENCY_UNWIND_UNVERIFIED" else "OPEN",
                        opened_at_ms,
                    ),
                )

    def has_open_position(self, base_asset: str) -> bool:
        for pos in self.load_active_positions():
            if pos.get("base_asset") == base_asset and float(pos.get("qty", 0.0)) > 0:
                return True
        return False

    def close_active_position(
        self, base_asset: str, realized_pnl_usdt: Optional[float] = None, close_reason: Optional[str] = None
    ) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE active_positions
                SET status = 'CLOSED', realized_pnl_usdt = %s, close_reason = %s,
                    closed_at = NOW(), updated_at = NOW()
                WHERE base_asset = %s
                """,
                (realized_pnl_usdt, close_reason, str(base_asset)),
            )

    def load_active_positions(self) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                "SELECT base_asset, profile_id, qty, leg_a, leg_b, status, opened_at_ms "
                "FROM active_positions WHERE status IN ('OPEN', 'EMERGENCY')"
            )
            rows = cur.fetchall()
        positions: List[Dict[str, Any]] = []
        for row in rows:
            if len(row) == 7:
                base_asset, profile_id, qty, leg_a, leg_b, status, opened_at_ms = row
            else:
                base_asset, profile_id, qty, leg_a, leg_b, opened_at_ms = row
                status = "OPEN"
            positions.append(
                {
                    "base_asset": base_asset,
                    "profile_id": profile_id,
                    "qty": float(qty),
                    "leg_a": json.loads(leg_a) if isinstance(leg_a, str) else leg_a,
                    "leg_b": json.loads(leg_b) if isinstance(leg_b, str) else leg_b,
                    "opened_at_ms": int(opened_at_ms),
                    "status": status,
                }
            )
        return positions

    def record_risk_event(self, event_type: str, severity: str, details: Dict[str, Any]) -> None:
        conn = self._get_conn()
        if conn is None:
            return
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO risk_events (event_type, severity, details) VALUES (%s, %s, %s)",
                (event_type, severity, json.dumps(details)),
            )

    def list_recent_executions(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, signal_id, profile_id, base_asset, status, dry_run,
                       qty, effective_notional_usdt, leg_a, leg_b, created_at
                FROM trade_executions
                ORDER BY id DESC LIMIT %s
                """,
                (limit,),
            )
            rows = cur.fetchall()
            return [
                {
                    "id": r[0],
                    "signal_id": r[1],
                    "profile_id": r[2],
                    "base_asset": r[3],
                    "status": r[4],
                    "dry_run": r[5],
                    "qty": float(r[6]),
                    "effective_notional_usdt": float(r[7]),
                    "leg_a": json.loads(r[8]) if isinstance(r[8], str) else r[8],
                    "leg_b": json.loads(r[9]) if isinstance(r[9], str) else r[9],
                    "created_at": str(r[10]),
                }
                for r in rows
            ]

    def list_recent_signals(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT signal_id, profile_id, route_type, base_asset,
                       target_notional_usdt, status, reason, created_at, result
                FROM signal_audit
                ORDER BY created_at DESC LIMIT %s
                """,
                (limit,),
            )
            rows = cur.fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                raw_res = r[8] if len(r) > 8 else None
                res_obj = json.loads(raw_res) if isinstance(raw_res, str) else (raw_res or {})
                eff = res_obj.get("effective_notional_usdt") if isinstance(res_obj, dict) else None
                ex = res_obj.get("exchange") if isinstance(res_obj, dict) else None
                out.append(
                    {
                        "signal_id": r[0],
                        "profile_id": r[1],
                        "route_type": r[2],
                        "base_asset": r[3],
                        "target_notional_usdt": float(eff if eff is not None else r[4]),
                        "status": r[5],
                        "reason": r[6],
                        "exchange": ex,
                        "created_at": str(r[7]),
                    }
                )
            return out

    def list_recent_risk_events(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, event_type, severity, details, created_at FROM risk_events ORDER BY id DESC LIMIT %s",
                (limit,),
            )
            rows = cur.fetchall()
            return [
                {
                    "id": r[0],
                    "event_type": r[1],
                    "severity": r[2],
                    "details": json.loads(r[3]) if isinstance(r[3], str) else r[3],
                    "created_at": str(r[4]),
                }
                for r in rows
            ]

    def record_closed_trade(
        self,
        position: Dict[str, Any],
        unwind_result: Dict[str, Any],
        pnl: Dict[str, Any],
        close_reason: Optional[str] = None,
    ) -> None:
        """Persist a finished position with its realized PnL for trade history."""
        conn = self._get_conn()
        if conn is None:
            return
        legs = pnl.get("legs") or {}
        leg_a = legs.get("leg_a") or {}
        leg_b = legs.get("leg_b") or {}
        src_a = position.get("leg_a") or {}
        src_b = position.get("leg_b") or {}
        base_params = (
            str(position.get("base_asset", "unknown")),
            str(position.get("profile_id", "")) or None,
            float(position.get("qty", 0.0) or 0.0),
            src_a.get("exchange"),
            src_b.get("exchange"),
            leg_a.get("entry_price"),
            leg_b.get("entry_price"),
            leg_a.get("exit_price"),
            leg_b.get("exit_price"),
            float(leg_a.get("qty", 0.0) or 0.0),
            float(leg_b.get("qty", 0.0) or 0.0),
            pnl.get("realized_pnl_usdt"),
            pnl.get("fees_usdt"),
            pnl.get("net_pnl_usdt"),
            str(pnl.get("pnl_status") or "unavailable"),
            close_reason,
            int(position.get("opened_at_ms") or 0) or None,
        )
        extended_params = base_params + (
            pnl.get("funding_usdt"),
            pnl.get("entry_fees_usdt"),
            pnl.get("exit_fees_usdt"),
        )
        v3_params = extended_params + (
            str(pnl.get("fee_source_a") or leg_a.get("fee_source") or "missing"),
            str(pnl.get("fee_source_b") or leg_b.get("fee_source") or "missing"),
            str(pnl.get("funding_source") or "missing"),
            float(pnl["unwind_cost_usdt"]) if pnl.get("unwind_cost_usdt") is not None else None,
        )
        with conn.cursor() as cur:
            opened_at_val = int(position.get("opened_at_ms") or 0) or None
            conn_mod = type(conn).__module__
            conn_name = type(conn).__name__
            is_postgres = (
                bool(self.dsn)
                or conn_mod.startswith("psycopg")
                or conn_name in ("Connection", "AsyncConnection")
            ) and "Mock" not in conn_name and "InMemory" not in conn_name

            # Atomic UPSERT for PostgreSQL using partial unique index (base_asset, opened_at_ms)
            if opened_at_val is not None:
                try:
                    cur.execute(
                        """
                        INSERT INTO closed_trades (
                            base_asset, profile_id, qty, leg_a_exchange, leg_b_exchange,
                            entry_price_a, entry_price_b, exit_price_a, exit_price_b,
                            closed_qty_a, closed_qty_b, realized_pnl_usdt, fees_usdt, net_pnl_usdt,
                            pnl_status, close_reason, opened_at_ms, funding_usdt, entry_fees_usdt, exit_fees_usdt,
                            fee_source_a, fee_source_b, funding_source, unwind_cost_usdt
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (base_asset, opened_at_ms) WHERE opened_at_ms IS NOT NULL
                        DO UPDATE SET
                            profile_id = EXCLUDED.profile_id,
                            qty = EXCLUDED.qty,
                            leg_a_exchange = EXCLUDED.leg_a_exchange,
                            leg_b_exchange = EXCLUDED.leg_b_exchange,
                            entry_price_a = EXCLUDED.entry_price_a,
                            entry_price_b = EXCLUDED.entry_price_b,
                            exit_price_a = EXCLUDED.exit_price_a,
                            exit_price_b = EXCLUDED.exit_price_b,
                            closed_qty_a = EXCLUDED.closed_qty_a,
                            closed_qty_b = EXCLUDED.closed_qty_b,
                            realized_pnl_usdt = EXCLUDED.realized_pnl_usdt,
                            fees_usdt = EXCLUDED.fees_usdt,
                            net_pnl_usdt = EXCLUDED.net_pnl_usdt,
                            pnl_status = EXCLUDED.pnl_status,
                            close_reason = EXCLUDED.close_reason,
                            funding_usdt = EXCLUDED.funding_usdt,
                            entry_fees_usdt = EXCLUDED.entry_fees_usdt,
                            exit_fees_usdt = EXCLUDED.exit_fees_usdt,
                            fee_source_a = EXCLUDED.fee_source_a,
                            fee_source_b = EXCLUDED.fee_source_b,
                            funding_source = EXCLUDED.funding_source,
                            unwind_cost_usdt = EXCLUDED.unwind_cost_usdt,
                            closed_at = NOW()
                        """,
                        v3_params,
                    )
                    return
                except Exception as exc:
                    if is_postgres:
                        logger.error(
                            "PostgreSQL atomic UPSERT failed for closed trade %s (opened_at_ms=%s): %s",
                            position.get("base_asset"),
                            opened_at_val,
                            exc,
                        )
                        raise
                    logger.debug("Atomic UPSERT unsupported on mock connection (%s), trying test fallback", exc)

            # Fallback path for SQLite test environments or older schemas
            if opened_at_val:
                try:
                    cur.execute(
                        "SELECT id FROM closed_trades WHERE base_asset = %s AND opened_at_ms = %s LIMIT 1",
                        (str(position.get("base_asset", "unknown")), opened_at_val),
                    )
                    existing = cur.fetchone()
                    if existing:
                        trade_id = existing[0]
                        try:
                            cur.execute(
                                """
                                UPDATE closed_trades SET
                                    qty = %s, entry_price_a = %s, entry_price_b = %s, exit_price_a = %s, exit_price_b = %s,
                                    closed_qty_a = %s, closed_qty_b = %s, realized_pnl_usdt = %s, fees_usdt = %s,
                                    net_pnl_usdt = %s, pnl_status = %s, close_reason = %s, funding_usdt = %s,
                                    entry_fees_usdt = %s, exit_fees_usdt = %s, fee_source_a = %s, fee_source_b = %s,
                                    funding_source = %s, unwind_cost_usdt = %s, closed_at = NOW()
                                WHERE id = %s
                                """,
                                (
                                    float(position.get("qty", 0.0) or 0.0),
                                    leg_a.get("entry_price"),
                                    leg_b.get("entry_price"),
                                    leg_a.get("exit_price"),
                                    leg_b.get("exit_price"),
                                    float(leg_a.get("qty", 0.0) or 0.0),
                                    float(leg_b.get("qty", 0.0) or 0.0),
                                    pnl.get("realized_pnl_usdt"),
                                    pnl.get("fees_usdt"),
                                    pnl.get("net_pnl_usdt"),
                                    str(pnl.get("pnl_status") or "unavailable"),
                                    close_reason,
                                    pnl.get("funding_usdt"),
                                    pnl.get("entry_fees_usdt"),
                                    pnl.get("exit_fees_usdt"),
                                    str(pnl.get("fee_source_a") or leg_a.get("fee_source") or "missing"),
                                    str(pnl.get("fee_source_b") or leg_b.get("fee_source") or "missing"),
                                    str(pnl.get("funding_source") or "missing"),
                                    float(pnl["unwind_cost_usdt"]) if pnl.get("unwind_cost_usdt") is not None else None,
                                    trade_id,
                                ),
                            )
                            return
                        except Exception:
                            pass
                except Exception as exc:
                    logger.debug("Idempotency lookup fallback failed: %s", exc)

            try:
                cur.execute(
                    """
                    INSERT INTO closed_trades (
                        base_asset, profile_id, qty, leg_a_exchange, leg_b_exchange,
                        entry_price_a, entry_price_b, exit_price_a, exit_price_b,
                        closed_qty_a, closed_qty_b, realized_pnl_usdt, fees_usdt, net_pnl_usdt,
                        pnl_status, close_reason, opened_at_ms, funding_usdt, entry_fees_usdt, exit_fees_usdt,
                        fee_source_a, fee_source_b, funding_source, unwind_cost_usdt
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    v3_params,
                )
            except Exception:
                try:
                    cur.execute(
                        """
                        INSERT INTO closed_trades (
                            base_asset, profile_id, qty, leg_a_exchange, leg_b_exchange,
                            entry_price_a, entry_price_b, exit_price_a, exit_price_b,
                            closed_qty_a, closed_qty_b, realized_pnl_usdt, fees_usdt, net_pnl_usdt,
                            pnl_status, close_reason, opened_at_ms, funding_usdt, entry_fees_usdt, exit_fees_usdt
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        extended_params,
                    )
                except Exception:
                    cur.execute(
                        """
                        INSERT INTO closed_trades (
                            base_asset, profile_id, qty, leg_a_exchange, leg_b_exchange,
                            entry_price_a, entry_price_b, exit_price_a, exit_price_b,
                            closed_qty_a, closed_qty_b, realized_pnl_usdt, fees_usdt, net_pnl_usdt,
                            pnl_status, close_reason, opened_at_ms
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        base_params,
                    )


    def list_closed_trades(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            try:
                cur.execute(
                    """
                    SELECT id, base_asset, profile_id, qty, leg_a_exchange, leg_b_exchange,
                           entry_price_a, entry_price_b, exit_price_a, exit_price_b,
                           realized_pnl_usdt, fees_usdt, net_pnl_usdt, pnl_status,
                           close_reason, closed_at, fee_source_a, fee_source_b, funding_source, unwind_cost_usdt
                    FROM closed_trades
                    ORDER BY id DESC LIMIT %s
                    """,
                    (limit,),
                )
                rows = cur.fetchall()
                return [
                    {
                        "id": r[0],
                        "base_asset": r[1],
                        "profile_id": r[2],
                        "qty": float(r[3] or 0.0),
                        "leg_a_exchange": r[4],
                        "leg_b_exchange": r[5],
                        "entry_price_a": r[6],
                        "entry_price_b": r[7],
                        "exit_price_a": r[8],
                        "exit_price_b": r[9],
                        "realized_pnl_usdt": float(r[10]) if r[10] is not None else None,
                        "fees_usdt": float(r[11] or 0.0),
                        "net_pnl_usdt": float(r[12]) if r[12] is not None else None,
                        "pnl_status": r[13],
                        "close_reason": r[14],
                        "closed_at": str(r[15]),
                        "fee_source_a": r[16] if len(r) > 16 else "missing",
                        "fee_source_b": r[17] if len(r) > 17 else "missing",
                        "funding_source": r[18] if len(r) > 18 else "missing",
                        "unwind_cost_usdt": float(r[19]) if len(r) > 19 and r[19] is not None else None,
                    }
                    for r in rows
                ]
            except Exception:
                cur.execute(
                    """
                    SELECT id, base_asset, profile_id, qty, leg_a_exchange, leg_b_exchange,
                           entry_price_a, entry_price_b, exit_price_a, exit_price_b,
                           realized_pnl_usdt, fees_usdt, net_pnl_usdt, pnl_status,
                           close_reason, closed_at
                    FROM closed_trades
                    ORDER BY id DESC LIMIT %s
                    """,
                    (limit,),
                )
                rows = cur.fetchall()
                return [
                    {
                        "id": r[0],
                        "base_asset": r[1],
                        "profile_id": r[2],
                        "qty": float(r[3] or 0.0),
                        "leg_a_exchange": r[4],
                        "leg_b_exchange": r[5],
                        "entry_price_a": r[6],
                        "entry_price_b": r[7],
                        "exit_price_a": r[8],
                        "exit_price_b": r[9],
                        "realized_pnl_usdt": float(r[10]) if r[10] is not None else None,
                        "fees_usdt": float(r[11] or 0.0),
                        "net_pnl_usdt": float(r[12]) if r[12] is not None else None,
                        "pnl_status": r[13],
                        "close_reason": r[14],
                        "closed_at": str(r[15]),
                    }
                    for r in rows
                ]

    def list_directional_analytics_rows(
        self, limit: int = 10000
    ) -> List[Dict[str, Any]]:
        """Return raw closed-position rows for research analytics."""
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT position_id, symbol, exchange, side, realized_pnl_usdt,
                       entry_fee_usdt, exit_fee_usdt, funding_usdt,
                       entry_fee_in_realized, pnl_status, exit_reason,
                       opened_at_ms, closed_at_ms
                FROM directional_positions
                WHERE status = 'CLOSED'
                ORDER BY closed_at_ms NULLS LAST, updated_at
                LIMIT %s
                """,
                (int(limit),),
            )
            rows = cur.fetchall()
        return [
            {
                "position_id": row[0], "symbol": row[1], "exchange": row[2],
                "side": row[3], "realized_pnl_usdt": row[4],
                "entry_fee_usdt": row[5], "exit_fee_usdt": row[6],
                "funding_usdt": row[7], "entry_fee_in_realized": row[8],
                "pnl_status": row[9], "exit_reason": row[10],
                "opened_at_ms": row[11], "closed_at_ms": row[12],
            }
            for row in rows
        ]

    def list_directional_feature_snapshots(
        self, limit: int = 1000
    ) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT position_id, snapshot, created_at
                FROM directional_feature_snapshots
                ORDER BY created_at DESC LIMIT %s
                """,
                (int(limit),),
            )
            rows = cur.fetchall()
        return [
            {"position_id": row[0], "snapshot": row[1], "created_at": str(row[2])}
            for row in rows
        ]

    def list_directional_closed_positions(self, limit: int = 10) -> List[Dict[str, Any]]:
        conn = self._get_conn()
        if conn is None:
            return []
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT position_id, symbol, exchange, side, quantity, entry_price,
                       last_exit_price, realized_pnl_usdt, entry_fee_usdt,
                       exit_fee_usdt, funding_usdt, entry_fee_in_realized,
                       pnl_status, exit_reason, updated_at
                FROM directional_positions
                WHERE status = 'CLOSED'
                ORDER BY updated_at DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = cur.fetchall()
        positions = []
        for row in rows:
            realized = float(row[7]) if row[7] is not None else None
            entry_fee = float(row[8] or 0.0)
            exit_fee = float(row[9] or 0.0)
            funding = float(row[10] or 0.0)
            entry_included = bool(row[11])
            if realized is None:
                net_pnl = None
                gross_pnl = None
            elif entry_included:
                net_pnl = realized
                gross_pnl = realized + exit_fee - funding + entry_fee
            else:
                net_pnl = realized - entry_fee
                gross_pnl = realized + exit_fee - funding
            positions.append({
                "position_id": row[0], "symbol": row[1], "exchange": row[2],
                "side": row[3], "qty": float(row[4] or 0.0),
                "entry_price": row[5], "exit_price": row[6],
                "realized_pnl_usdt": gross_pnl,
                "gross_pnl_usdt": gross_pnl,
                "net_pnl_usdt": net_pnl,
                "fees_usdt": entry_fee + exit_fee,
                "pnl_status": row[12], "close_reason": row[13],
                "closed_at": str(row[14]), "directional": True,
            })
        return positions

    def realized_pnl_summary(self) -> Dict[str, Any]:
        conn = self._get_conn()
        if conn is None:
            return {}
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT COUNT(*),
                       COALESCE(SUM(CASE WHEN pnl_status = 'verified' THEN 1 ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status != 'verified' THEN 1 ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'verified' THEN gross ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'verified' THEN fees ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'verified' THEN net ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'verified' AND net > 0 THEN 1 ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'verified' AND net < 0 THEN 1 ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'verified' AND closed_at >= NOW() - INTERVAL '24 hours' THEN net ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'estimated' THEN 1 ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'estimated' THEN net ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status NOT IN ('verified', 'estimated') THEN 1 ELSE 0 END), 0),
                       COALESCE(SUM(CASE WHEN pnl_status = 'verified' AND directional THEN 1 ELSE 0 END), 0)
                FROM (
                    SELECT pnl_status, realized_pnl_usdt AS gross, fees_usdt AS fees,
                           net_pnl_usdt AS net, closed_at, FALSE AS directional
                    FROM closed_trades
                    UNION ALL
                    SELECT LOWER(pnl_status),
                           realized_pnl_usdt
                             + COALESCE(exit_fee_usdt, 0)
                             - COALESCE(funding_usdt, 0)
                             + CASE WHEN COALESCE(entry_fee_in_realized, FALSE)
                                    THEN COALESCE(entry_fee_usdt, 0) ELSE 0 END,
                           COALESCE(entry_fee_usdt, 0) + COALESCE(exit_fee_usdt, 0),
                           realized_pnl_usdt
                             - CASE WHEN COALESCE(entry_fee_in_realized, FALSE)
                                    THEN 0 ELSE COALESCE(entry_fee_usdt, 0) END,
                           updated_at, TRUE
                    FROM directional_positions
                    WHERE status = 'CLOSED' AND realized_pnl_usdt IS NOT NULL
                ) t
                """
            )

            row = cur.fetchone() or (0, 0, 0, 0.0, 0.0, 0.0, 0, 0, 0.0, 0, 0.0, 0, 0)
        (
            total_count,
            v_count,
            non_v_count,
            v_gross,
            v_fees,
            v_net,
            v_wins,
            v_losses,
            v_24h,
            est_count,
            est_net,
            inc_count,
            dir_verified,
        ) = row


        return {
            "trades": int(total_count),
            "verified_trades": int(v_count),
            "verified_gross_pnl_usdt": float(v_gross),
            "verified_fees_usdt": float(v_fees),
            "verified_net_pnl_usdt": float(v_net),
            "verified_wins": int(v_wins),
            "verified_losses": int(v_losses),
            "pnl_24h_usdt": float(v_24h),
            "estimated_trades": int(est_count),
            "estimated_net_pnl_usdt": float(est_net),
            "incomplete_trades": int(inc_count),
            # Backwards compatibility keys: net_pnl_usdt reflects ONLY verified net PnL!
            "net_pnl_usdt": float(v_net),
            "realized_pnl_usdt": float(v_gross),
            "fees_usdt": float(v_fees),
            "wins": int(v_wins),
            "losses": int(v_losses),
            "unpriced_trades": int(inc_count),
            "directional_verified_trades": int(dir_verified),
        }

    def update_profile_setting(self, profile_id: str, field: str, value: Any) -> bool:
        allowed = {
            "enabled": bool,
            "dry_run": bool,
            "canary_max_notional_usdt": float,
            "max_notional_usdt": float,
        }
        if field not in allowed:
            return False
        conn = self._get_conn()
        if conn is None:
            return False
        val = allowed[field](value)
        with conn.cursor() as cur:
            cur.execute(
                f"UPDATE runtime_settings SET {field} = %s, updated_at = NOW() WHERE profile_id = %s",
                (val, profile_id),
            )
            return cur.rowcount > 0

