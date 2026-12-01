"""Explicit directional position lifecycle; illegal transitions fail closed."""

from enum import Enum


class PositionState(str, Enum):
    SCANNING = "SCANNING"
    SIGNAL_VALIDATED = "SIGNAL_VALIDATED"
    RISK_APPROVED = "RISK_APPROVED"
    ENTRY_PENDING = "ENTRY_PENDING"
    POSITION_OPEN = "POSITION_OPEN"
    PROTECTION_PENDING = "PROTECTION_PENDING"
    PROTECTED = "PROTECTED"
    PARTIAL_EXIT = "PARTIAL_EXIT"
    TRAILING = "TRAILING"
    EXIT_PENDING = "EXIT_PENDING"
    EMERGENCY_EXIT = "EMERGENCY_EXIT"
    CLOSED = "CLOSED"
    CANCELLED = "CANCELLED"


_ALLOWED = {
    PositionState.SCANNING: {PositionState.SIGNAL_VALIDATED},
    PositionState.SIGNAL_VALIDATED: {PositionState.RISK_APPROVED},
    PositionState.RISK_APPROVED: {PositionState.ENTRY_PENDING, PositionState.CANCELLED},
    PositionState.ENTRY_PENDING: {
        PositionState.POSITION_OPEN, PositionState.EMERGENCY_EXIT, PositionState.CANCELLED,
    },
    PositionState.POSITION_OPEN: {PositionState.PROTECTION_PENDING, PositionState.EMERGENCY_EXIT},
    PositionState.PROTECTION_PENDING: {PositionState.PROTECTED, PositionState.EMERGENCY_EXIT},
    PositionState.PROTECTED: {
        PositionState.PARTIAL_EXIT, PositionState.TRAILING,
        PositionState.EXIT_PENDING, PositionState.EMERGENCY_EXIT,
    },
    PositionState.PARTIAL_EXIT: {
        PositionState.PROTECTED, PositionState.TRAILING,
        PositionState.EXIT_PENDING, PositionState.EMERGENCY_EXIT,
    },
    PositionState.TRAILING: {
        PositionState.PARTIAL_EXIT, PositionState.EXIT_PENDING, PositionState.EMERGENCY_EXIT,
    },
    PositionState.EXIT_PENDING: {PositionState.CLOSED, PositionState.EMERGENCY_EXIT},
    PositionState.EMERGENCY_EXIT: {PositionState.EMERGENCY_EXIT, PositionState.CLOSED},
    PositionState.CLOSED: set(),
    PositionState.CANCELLED: set(),
}


def transition_position(current: PositionState, target: PositionState) -> PositionState:
    if target not in _ALLOWED[current]:
        raise ValueError(f"illegal directional position transition: {current.value} -> {target.value}")
    return target
