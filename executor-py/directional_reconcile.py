"""Fail-closed reconciliation of durable directional positions and exchange state."""

from dataclasses import dataclass
import logging
import math
from typing import Any, Dict, List, Optional, Protocol, Sequence, Tuple

from directional_pnl_accounting import is_pnl_incomplete_reason
from directional_protection import NormalizedProtectiveOrder, verify_protective_order

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExchangePosition:
    symbol: str
    side: str
    quantity: float


@dataclass(frozen=True)
class ReconciliationIssue:
    position_id: str
    issue_type: str
    details: str


class DirectionalExchangeStateProvider(Protocol):
    def fetch_positions(
        self, exchange: str, symbol: str, baseline_base_balance: float = None
    ) -> Sequence[ExchangePosition]: ...
    def fetch_stop_order(
        self, exchange: str, order_id: str, symbol: str
    ) -> NormalizedProtectiveOrder: ...


class DirectionalReconciler:
    def __init__(
        self,
        db_store: Any,
        redis_client: Any,
        exchange_provider: DirectionalExchangeStateProvider,
        quantity_tolerance: float = 1e-8,
        stop_price_tolerance: float = 0.0,
        active_routes: Any = None,
        relative_quantity_tolerance: float = 0.0,
    ):
        if not math.isfinite(quantity_tolerance) or quantity_tolerance < 0:
            raise ValueError("quantity_tolerance must be finite and >= 0")
        if not math.isfinite(stop_price_tolerance) or stop_price_tolerance < 0:
            raise ValueError("stop_price_tolerance must be finite and >= 0")
        self.db_store = db_store
        self.redis = redis_client
        self.exchange_provider = exchange_provider
        self.quantity_tolerance = quantity_tolerance
        if (
            not math.isfinite(relative_quantity_tolerance)
            or relative_quantity_tolerance < 0
        ):
            raise ValueError("relative_quantity_tolerance must be finite and >= 0")
        self.relative_quantity_tolerance = relative_quantity_tolerance
        self.stop_price_tolerance = stop_price_tolerance
        self.active_routes = set(active_routes) if active_routes is not None else None

    def _halt_new_entries(self, reason: str) -> None:
        self.redis.set("core:directional_reconciliation_halt", "true")
        current_reason = self.redis.get("core:kill_switch_reason")
        if isinstance(current_reason, bytes):
            current_reason = current_reason.decode("utf-8")
        # Only set kill_switch if no auto reason is already active from any component
        # This prevents one component from unconditionally blocking others
        if not current_reason or not str(current_reason).startswith("auto:"):
            self.redis.set("core:kill_switch_reason", f"auto:directional_reconciliation:{reason}")
            self.redis.set("core:kill_switch", "true")

    def entries_halted(self) -> bool:
        value = self.redis.get("core:kill_switch")
        if isinstance(value, bytes):
            value = value.decode("utf-8")
        return str(value or "").strip().lower() in ("true", "1", "yes", "on")

    def _clear_own_halt(self) -> None:
        self.redis.set("core:directional_reconciliation_halt", "false")
        reason = self.redis.get("core:kill_switch_reason")
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8")
        if str(reason or "").startswith("auto:directional_reconciliation:"):
            self.redis.set("core:kill_switch", "false")
            self.redis.set("core:kill_switch_reason", "")

    def _kill_switch_reason_text(self) -> str:
        reason = self.redis.get("core:kill_switch_reason")
        if isinstance(reason, bytes):
            reason = reason.decode("utf-8")
        return str(reason or "")

    def kill_switch_reason(self) -> str:
        """Current auto/manual halt reason, for startup diagnostics."""
        return self._kill_switch_reason_text()

    _EXIT_HALT_PREFIX = "auto:directional_exit:"
    _EXIT_RECOVERY_REASON = "emergency_exit_recovery_retry"

    def _has_incomplete_closed_positions(self) -> Optional[bool]:
        checker = getattr(self.db_store, "has_directional_incomplete_closed_positions", None)
        if not callable(checker):
            return None
        try:
            return bool(checker())
        except Exception:
            return None

    def _clear_resolved_exit_halt(self, positions: Sequence[Dict[str, Any]]) -> None:
        """Clear an exit-owned halt only when its cause is verifiably gone.

        Exit halts were permanent even after the emergency close resolved and
        backfilled verified PnL (live 2026-12-15/16/17). Only the exit-owned
        prefix is eligible, and only for reasons this cycle can prove safe:
        no open EMERGENCY_EXIT position remains and no closed row is still
        INCOMPLETE. Other components' or manual halts are never touched.
        """
        current = self._kill_switch_reason_text()
        if not current.startswith(self._EXIT_HALT_PREFIX):
            return
        suffix = current[len(self._EXIT_HALT_PREFIX):]
        if suffix != self._EXIT_RECOVERY_REASON and not is_pnl_incomplete_reason(current):
            return
        if any(
            str(position.get("status") or "") == "EMERGENCY_EXIT"
            for position in positions
        ):
            return
        incomplete = self._has_incomplete_closed_positions()
        if incomplete is None:
            # Without a database check, only the recovery-reason case can be
            # proven safe from the open-position snapshot alone.
            if suffix != self._EXIT_RECOVERY_REASON:
                return
        elif incomplete:
            return
        self.redis.set("core:kill_switch", "false")
        self.redis.set("core:kill_switch_reason", "")

    def _clear_stale_loop_halt(self) -> None:
        """Clear a reconciliation-loop halt once a full cycle succeeds.

        The loop halts new entries when a reconcile cycle raises, but the
        process usually keeps running and retries. A transient database
        outage during a deploy left this reason behind forever and blocked
        every new entry (live 2026-12-17). Reaching the clean branch proves
        the loop recovered, so its own halt is stale by definition. Only the
        exact loop reason is cleared; other monitor halts keep their state.
        """
        if self._kill_switch_reason_text() != "auto:directional_monitor:reconciliation_loop_failed":
            return
        self.redis.set("core:kill_switch", "false")
        self.redis.set("core:kill_switch_reason", "")

    def _clear_stale_execution_halt(self, reason_before_cycle: str) -> None:
        """Resume entries after an execution halt whose cause is gone.

        Called only from the clean-reconciliation branch, so no unresolved
        entry order and no drifted/unprotected position remains. The halt must
        predate this cycle, otherwise a halt raised concurrently by the
        execution thread would be cleared before it could protect anything.
        Only execution-owned reasons are eligible.
        """
        current = self._kill_switch_reason_text()
        if not current.startswith("auto:directional_execution:"):
            return
        if current != reason_before_cycle:
            return
        self.redis.set("core:kill_switch", "false")
        self.redis.set("core:kill_switch_reason", "")

    _TERMINAL_POSITION_STATUSES = frozenset({"CLOSED", "CANCELLED"})

    def _persist_emergency_exit(
        self, position_id: str, expected_status: Optional[str], updates: Dict[str, Any],
    ) -> str:
        """Persist EMERGENCY_EXIT without reopening a position closed meanwhile.

        Reconciliation works from an open-position snapshot. The exit thread
        may close that same position before this write lands (live BNB
        2026-12-16); a terminal row must stay terminal. Returns UPDATED,
        BENIGN_RACE (row closed or moved on concurrently), or FAILED.
        """
        guarded = getattr(self.db_store, "update_open_directional_position", None)
        if callable(guarded):
            updated = guarded(position_id, updates, expected_status=expected_status)
        else:
            updated = self.db_store.update_directional_position(position_id, updates)
        if updated:
            return "UPDATED"
        loader = getattr(self.db_store, "load_directional_position", None)
        if callable(loader):
            current = loader(position_id)
            if current is not None:
                current_status = str(current.get("status") or "")
                if (
                    current_status in self._TERMINAL_POSITION_STATUSES
                    or (
                        expected_status is not None
                        and current_status != expected_status
                    )
                ):
                    return "BENIGN_RACE"
        return "FAILED"

    def _resolve_unresolved_entries(self, issues: List[ReconciliationIssue]) -> List[Dict[str, Any]]:
        """Attempt exchange-backed resolution of SUBMISSION_UNKNOWN entries.

        Resolved orders are removed from the unresolved list; orders that stay
        unresolved are reported as issues so the fail-closed state is kept.
        """
        # The runtime wires the resolver onto the reconciler; keep the
        # db_store fallback for older embeddings.
        resolver = getattr(self, "resolve_unresolved_entry_callback", None)
        if not callable(resolver):
            resolver = getattr(self.db_store, "resolve_unresolved_entry_callback", None)
        if not callable(resolver):
            unresolved = []
            if hasattr(self.db_store, "load_unresolved_directional_entry_orders"):
                for order in self.db_store.load_unresolved_directional_entry_orders():
                    unresolved.append(order)
                    issues.append(ReconciliationIssue(
                        str(order.get("position_id") or "unknown"),
                        "ENTRY_ORDER_UNRESOLVED",
                        f"exchange={order.get('exchange')}, symbol={order.get('symbol')}, "
                        f"order_id={order.get('exchange_order_id')}, status={order.get('status')}",
                    ))
            return unresolved
        remaining = []
        for order in self.db_store.load_unresolved_directional_entry_orders():
            try:
                outcome = resolver(order)
            except Exception:
                logger.exception(
                    "directional entry resolution failed for client_order_id=%s",
                    order.get("client_order_id"),
                )
                outcome = "RESOLVER_ERROR"
            if outcome != "RESOLVED_FILLED" and outcome != "RESOLVED_REJECTED":
                remaining.append(order)
                issues.append(ReconciliationIssue(
                    str(order.get("position_id") or "unknown"),
                    "ENTRY_ORDER_UNRESOLVED",
                    f"resolution outcome={outcome}, exchange={order.get('exchange')}, "
                    f"symbol={order.get('symbol')}, status={order.get('status')}",
                ))
        return remaining

    def _tracked(self, position: Dict[str, Any]) -> bool:
        if self.active_routes is None:
            return True
        return (str(position["exchange"]), str(position["market_type"])) in self.active_routes

    def reconcile(self) -> List[ReconciliationIssue]:
        issues: List[ReconciliationIssue] = []
        halt_reason_before_cycle = self._kill_switch_reason_text()
        positions = self.db_store.load_open_directional_positions()
        status_by_position = {
            str(position.get("position_id")): str(position.get("status") or "")
            for position in positions
        }
        self._resolve_unresolved_entries(issues)
        # The venue nets one position per symbol, so two directional rows on the
        # same market must be compared as a sum; comparing each row alone
        # reported database=0.002, exchange=0.004 and flipped healthy positions
        # to EMERGENCY_EXIT (live 2026-12-15).
        groups: Dict[Tuple[str, str, str], List[Dict[str, Any]]] = {}
        for position in positions:
            if not self._tracked(position):
                # Decommissioned/unrouted venue: its legacy rows must not block
                # the venues that are still configured for trading.
                continue
            position_id = str(position["position_id"])
            expected_qty = float(position.get("quantity") or 0.0)
            if not math.isfinite(expected_qty) or expected_qty < 0:
                issues.append(ReconciliationIssue(
                    position_id, "INVALID_DATABASE_QUANTITY", str(position.get("quantity")),
                ))
                continue
            if expected_qty <= self.quantity_tolerance:
                continue
            key = (
                str(position["exchange"]), str(position["symbol"]),
                str(position["side"]).upper(),
            )
            groups.setdefault(key, []).append(position)

        for (exchange, symbol, expected_side), members in groups.items():
            position_id = str(members[0]["position_id"])
            expected_qty = sum(float(member.get("quantity") or 0.0) for member in members)
            try:
                exchange_positions = self.exchange_provider.fetch_positions(
                    exchange, symbol, min(
                        (member.get("pre_entry_base_balance") or 0.0 for member in members),
                        key=float,
                    ),
                )
                if not isinstance(exchange_positions, (list, tuple)):
                    raise TypeError("exchange position provider returned a non-sequence")
                actual_qty = sum(
                    float(item.quantity)
                    for item in exchange_positions
                    if item.symbol == symbol and item.side.upper() == expected_side
                )
            except Exception as exc:
                issues.append(ReconciliationIssue(position_id, "EXCHANGE_POSITION_UNAVAILABLE", str(exc)))
                continue

            if not math.isfinite(actual_qty) or actual_qty < 0:
                issues.append(ReconciliationIssue(position_id, "INVALID_EXCHANGE_QUANTITY", str(actual_qty)))
                continue
            # Venue rounding leaves fee-level dust on the account (OKX spot
            # balance 1.0292697 vs tracked 1.029269): a sub-micro difference is
            # rounding, not drift (live 2026-12-15).
            dust_tolerance = max(
                self.quantity_tolerance, 1e-6,
                self.relative_quantity_tolerance * max(expected_qty, actual_qty),
            )
            if abs(actual_qty - expected_qty) > dust_tolerance:
                issues.append(ReconciliationIssue(
                    position_id, "POSITION_QUANTITY_DRIFT",
                    f"database={expected_qty}, exchange={actual_qty}",
                ))

        for position in positions:
            if not self._tracked(position):
                continue
            position_id = str(position["position_id"])
            symbol = str(position["symbol"])
            exchange = str(position["exchange"])
            expected_side = str(position["side"]).upper()
            expected_qty = float(position.get("quantity") or 0.0)
            if not math.isfinite(expected_qty) or expected_qty < 0:
                continue
            if expected_qty <= self.quantity_tolerance:
                continue
            status = str(position.get("status") or "")
            if status == "EXIT_PENDING":
                # The stop is cancelled once an exit is in flight; its absence
                # is expected there, not a protection failure. Live
                # 2026-12-15: a clean 4h_regime_invalidated close was flipped
                # back to EMERGENCY_EXIT by this check seconds after closing.
                continue
            protection_status = str(position.get("protection_status") or "")
            if protection_status != "VERIFIED":
                issues.append(ReconciliationIssue(
                    position_id, "POSITION_NOT_PROTECTED",
                    f"status={status}, protection_status={protection_status}",
                ))
                continue
            order_id = position.get("exchange_stop_order_id")
            stop_price = position.get("current_sl") or position.get("initial_sl")
            if not order_id or stop_price is None:
                issues.append(ReconciliationIssue(
                    position_id, "PROTECTIVE_STOP_REFERENCE_MISSING", "missing order id or stop price",
                ))
                continue
            try:
                stop_order = self.exchange_provider.fetch_stop_order(exchange, str(order_id), symbol)
                if stop_order.symbol != symbol:
                    verified, reason = False, "protective_order_symbol_mismatch"
                else:
                    expected_stop = float(stop_price)
                    quantizer = getattr(self.exchange_provider, "quantize_stop_price", None)
                    if callable(quantizer):
                        expected_stop = float(quantizer(exchange, symbol, expected_stop))
                    verified, reason = verify_protective_order(
                        stop_order, expected_side, expected_qty,
                        expected_stop, self.stop_price_tolerance,
                        quantity_tolerance=max(self.quantity_tolerance, 1e-6),
                    )
                if not verified:
                    issues.append(ReconciliationIssue(position_id, "PROTECTIVE_STOP_INVALID", reason))
            except Exception as exc:
                issues.append(ReconciliationIssue(position_id, "PROTECTIVE_STOP_UNAVAILABLE", str(exc)))

        if issues:
            self._halt_new_entries(issues[0].issue_type)
            persistence_issues = []
            for issue in issues:
                # A failed read from the venue (network timeout, 5xx) is not
                # evidence that the position or its stop is gone. Halt new
                # entries, but do not flip a healthy position to EMERGENCY_EXIT
                # (which would market-close it once the network returns).
                # Live 2026-12-15: MEXC/OKX became unreachable from the VPS and
                # reconcile flipped a PROTECTED SOXL short to EMERGENCY_EXIT.
                if issue.issue_type not in (
                    "EXCHANGE_POSITION_UNAVAILABLE", "PROTECTIVE_STOP_UNAVAILABLE",
                ):
                    updates = {"status": "EMERGENCY_EXIT"}
                    if issue.issue_type.startswith("PROTECTIVE_STOP") or issue.issue_type == "POSITION_NOT_PROTECTED":
                        updates["protection_status"] = "FAILED"
                    outcome = self._persist_emergency_exit(
                        issue.position_id,
                        status_by_position.get(issue.position_id),
                        updates,
                    )
                    if outcome == "BENIGN_RACE":
                        logger.info(
                            "Skipped stale reconciliation EMERGENCY_EXIT for %s "
                            "(position closed or changed state concurrently)",
                            issue.position_id,
                        )
                    elif outcome != "UPDATED":
                        persistence_issues.append(ReconciliationIssue(
                            issue.position_id, "RECONCILIATION_STATE_PERSISTENCE_FAILED",
                            "failed to persist EMERGENCY_EXIT state",
                        ))
                if not self.db_store.record_directional_event(
                    issue.position_id, "RECONCILIATION_ISSUE",
                    {"issue_type": issue.issue_type, "details": issue.details},
                ):
                    persistence_issues.append(ReconciliationIssue(
                        issue.position_id, "RECONCILIATION_EVENT_PERSISTENCE_FAILED",
                        "failed to persist reconciliation event",
                    ))
            issues.extend(persistence_issues)
        else:
            self._clear_own_halt()
            self._clear_stale_loop_halt()
            self._clear_stale_execution_halt(halt_reason_before_cycle)
            self._clear_resolved_exit_halt(positions)
        return issues
