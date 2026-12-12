"""Classify Directional entry-submission failures as definitive or ambiguous.

A *definitive* rejection means the venue refused the order before accepting it,
so no exposure can exist and a permanent entry halt would be wrong. An
*ambiguous* failure (timeout, dropped connection, unknown venue state) may have
reached the venue, so the executor must stay fail-closed.

This module performs no I/O.
"""

import re
from typing import Any

# CCXT error classes that mean the venue definitively refused the order.
DEFINITIVE_EXCEPTION_NAMES = frozenset({
    "AuthenticationError",
    "BadRequest",
    "BadSymbol",
    "InsufficientFunds",
    "InvalidAddress",
    "InvalidOrder",
    "PermissionDenied",
})

# OKX: 50123 = API key has no permission for this crypto/instrument,
# 50124 = API key has no permission for this market.
DEFINITIVE_ERROR_CODES = frozenset({50123, 50124})

DEFINITIVE_MESSAGE_MARKERS = (
    "does not have trading permission",
    "invalid api key",
    "api key is invalid",
    "insufficient balance",
    "invalid order",
    "order rejected",
    "unsupported symbol",
    "market not found",
)

_CODE_PATTERN = re.compile(r'"code"\s*:\s*"?(\d{3,6})"?')


def _class_names(exc: BaseException) -> set:
    names = set()
    for base in type(exc).__mro__:
        names.add(base.__name__)
    return names


def _as_int(value: Any) -> Any:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def is_definitive_rejection_text(text: Any) -> bool:
    """Return True when an error string proves the venue refused the order."""
    lowered = str(text or "").lower()
    if not lowered:
        return False
    for marker in DEFINITIVE_MESSAGE_MARKERS:
        if marker in lowered:
            return True
    for raw_code in _CODE_PATTERN.findall(lowered):
        if int(raw_code) in DEFINITIVE_ERROR_CODES:
            return True
    return False


def is_definitive_rejection(exc: BaseException) -> bool:
    """Return True when an exception proves the venue refused the order.

    Anything not recognised here stays ambiguous and keeps the fail-closed
    halt behaviour.
    """
    if not isinstance(exc, BaseException):
        return False
    if _class_names(exc) & DEFINITIVE_EXCEPTION_NAMES:
        return True
    if _as_int(getattr(exc, "code", None)) in DEFINITIVE_ERROR_CODES:
        return True
    return is_definitive_rejection_text(exc)


def order_record_is_definitive_rejection(order_record: Any) -> bool:
    """Inspect a persisted order record for evidence of a definitive refusal."""
    if not isinstance(order_record, dict):
        return False
    raw = order_record.get("raw_response")
    if isinstance(raw, dict):
        if is_definitive_rejection_text(raw.get("error")):
            return True
        for key in ("msg", "message", "code"):
            value = raw.get(key)
            if value is not None and (
                is_definitive_rejection_text(value)
                or _as_int(value) in DEFINITIVE_ERROR_CODES
            ):
                return True
        return False
    return is_definitive_rejection_text(raw)
