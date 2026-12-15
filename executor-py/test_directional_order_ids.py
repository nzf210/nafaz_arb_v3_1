import re

from directional_order_ids import (
    MAX_CLIENT_ORDER_ID_LENGTH, new_client_order_id,
)

SAFE_ID = re.compile(r"[a-z0-9]{1,%d}" % MAX_CLIENT_ORDER_ID_LENGTH)


def test_client_order_id_is_alphanumeric_bounded_and_unique():
    ids = {new_client_order_id("trail") for _ in range(200)}
    assert len(ids) == 200
    for value in ids:
        assert SAFE_ID.fullmatch(value)
        assert value.startswith("trail")


def test_client_order_id_sanitizes_prefix_instead_of_leaking_separators():
    # The previous f"tp1-{position_id}-sl" ids were 43+ characters with
    # hyphens, which OKX rejects with sCode 51000.
    assert new_client_order_id("tp1-...").startswith("tp1")
    assert SAFE_ID.fullmatch(new_client_order_id("restore-sl"))
    assert new_client_order_id("restore-sl").startswith("restores")
    assert SAFE_ID.fullmatch(new_client_order_id(""))
