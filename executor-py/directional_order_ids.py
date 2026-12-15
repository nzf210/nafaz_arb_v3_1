"""Exchange-safe client order identifiers for every directional order.

OKX rejects client order ids that are not pure alphanumerics of at most 32
characters (``sCode 51000``), and MEXC stores ids in a 32-character
``externalOid``. Hyphenated or over-long ids therefore fail at the venue, so
entries, protective stops, TP1 restores, and trailing stops all generate their
id from this single helper.
"""

import re
import uuid

MAX_CLIENT_ORDER_ID_LENGTH = 32
MAX_PREFIX_LENGTH = 8
_SAFE_PREFIX = re.compile(r"[^a-z0-9]")


def new_client_order_id(prefix: str) -> str:
    """Return a unique alphanumeric id of at most 32 characters."""
    clean = _SAFE_PREFIX.sub("", str(prefix or "").lower())[:MAX_PREFIX_LENGTH]
    return f"{clean}{uuid.uuid4().hex}"[:MAX_CLIENT_ORDER_ID_LENGTH]
