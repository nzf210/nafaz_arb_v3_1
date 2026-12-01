"""Restart recovery gate for Directional Trading v1."""

from dataclasses import dataclass
from typing import List

from directional_reconcile import DirectionalReconciler, ReconciliationIssue


@dataclass(frozen=True)
class DirectionalRecoveryReport:
    ready_for_new_entries: bool
    open_positions_checked: int
    issues: List[ReconciliationIssue]


class DirectionalRecovery:
    def __init__(self, reconciler: DirectionalReconciler, db_store):
        self.reconciler = reconciler
        self.db_store = db_store

    def recover(self) -> DirectionalRecoveryReport:
        open_positions = self.db_store.load_open_directional_positions()
        issues = self.reconciler.reconcile()
        return DirectionalRecoveryReport(
            ready_for_new_entries=not issues and not self.reconciler.entries_halted(),
            open_positions_checked=len(open_positions),
            issues=issues,
        )
