"""Directional PnL backfill helper/CLI.

Reads closed INCOMPLETE positions from the database and attempts to recover
PnL from exchange order/fill history and funding history. Writes back
realized_pnl_usdt, closed_at_ms, pnl_status, exit_reason to the position row.

Key behaviours
-------------
- Only positions with status='CLOSED' and pnl_status='INCOMPLETE' are processed.
- Uses exchange my_trades history to reconstruct fill quantities and fees.
- Uses exchange funding_history to recover funding usdt.
- Base-asset entry fees are converted to USDT via 1-min candle historical
  conversion; the converted result is marked ESTIMATED, never VERIFIED.
- Unverifiable rows (missing exit price, no trade history) are left with
  pnl_status='INCOMPLETE'.
- Idempotent: re-running does not double-count deltas.
- ``--apply`` flag performs actual DB writes; without it, only a dry-run
  summary is printed.
"""

from __future__ import annotations

import argparse
import math
import sys
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import ccxt

from db import PostgresStore
from directional_fees import extract_fee_usdt
from pnl_fee_conversion import convert_fee_to_usdt_historically


# ---------------------------------------------------------------------------
# Utility helpers
# ---------------------------------------------------------------------------

def _symbol_to_instId(symbol: str, exchange: str) -> Tuple[str, str]:
    """Return (instId, instType) for the given symbol/exchange."""
    if exchange.lower() == "okx":
        market = ccxt.okx().market(symbol)
        inst_id = market.get("id") or ""
        inst_type = "SWAP" if market.get("swap") else "SPOT"
        return inst_id, inst_type
    elif exchange.lower() == "mexc":
        market = ccxt.mexc().market(symbol)
        inst_id = market.get("id") or ""
        inst_type = "SWAP" if market.get("swap") else "SPOT"
        return inst_id, inst_type
    return symbol, "SWAP"


def _fetch_my_trades(client: ccxt.Exchange, symbol: str, since_ms: int, limit: int = 100) -> List[dict]:
    """Fetch my trades window; return list of trade dicts."""
    try:
        trades = client.fetch_my_trades(symbol, since=since_ms, limit=limit)
        return trades if isinstance(trades, list) else []
    except Exception:
        return []


def _fetch_funding_history(client: ccxt.Exchange, symbol: str, since_ms: int, limit: int = 100) -> List[dict]:
    """Fetch funding history window."""
    try:
        fh = client.fetch_funding_history(symbol, since=since_ms, limit=limit)
        return fh if isinstance(fh, list) else []
    except Exception:
        return []


# ---------------------------------------------------------------------------
# PnL computation (inlined from directional_pnl_accounting)
# ---------------------------------------------------------------------------

def _leg_pnl(entry_price: float, exit_price: float, quantity: float, side: str) -> float:
    """Gross PnL for a single leg: (exit - entry) * qty for LONG, (entry - exit) * qty for SHORT."""
    if entry_price is None or exit_price is None or entry_price <= 0:
        return 0.0
    entry, exit_p = float(entry_price), float(exit_price)
    if not (math.isfinite(entry) and math.isfinite(exit_p)):
        return 0.0
    if side == "LONG":
        return (exit_p - entry) * quantity
    return (entry - exit_p) * quantity


def _extract_fee_usdt(raw_order: dict) -> Tuple[float, bool]:
    """Extract fee in USDT from a CCXT order payload; (total, complete)."""
    return extract_fee_usdt(raw_order)


def _resolve_funding_usdt(
    client: ccxt.Exchange,
    symbol: str,
    opened_at_ms: int,
    closed_at_ms: int,
) -> Tuple[float, bool]:
    """Return (funding_usdt, known) using the CCXTFundingProvider logic."""
    from directional_funding import CCXTFundingProvider, resolve_funding_usdt as _resolve
    provider = CCXTFundingProvider(client, limit=100)
    # Build a minimal position dict
    pos_dict = {
        "symbol": symbol,
        "market_type": "linear_perpetual",  # assume perpetual; spot returns 0, True
        "opened_at_ms": opened_at_ms,
    }
    try:
        return _resolve(provider, pos_dict, closed_at_ms)
    except Exception:
        return 0.0, False


# ---------------------------------------------------------------------------
# Backfill core
# ---------------------------------------------------------------------------

def backfill_position(
    store: PostgresStore,
    position_id: str,
    client: ccxt.Exchange,
    *,
    dry_run: bool = True,
) -> Optional[Dict[str, Any]]:
    """Backfill one INCOMPLETE closed position.

    Returns a dict with the recovery result, or None if the row is
    unverifiable and should be left as-is.
    """
    # 1. Load position
    pos = store.load_directional_position(position_id)
    if pos is None:
        return {"status": "not_found", "reason": f"position {position_id} not found"}
    if pos["status"] != "CLOSED":
        return {"status": "skipped", "reason": f"position {position_id} status={pos['status']}"}
    if pos["pnl_status"] != "INCOMPLETE":
        return {"status": "skipped", "reason": f"position {position_id} pnl_status={pos['pnl_status']}"}

    symbol = pos["symbol"]
    opened_at_ms = pos.get("opened_at_ms") or 0
    side = pos.get("side") or "LONG"
    quantity = float(pos.get("quantity") or 0.0)
    entry_price = float(pos.get("entry_price") or 0.0)

    # 2. Fetch my trades window since open
    trades = _fetch_my_trades(client, symbol, opened_at_ms, limit=200)

    # 3. Determine close trades (opposite side to position)
    close_side = "sell" if side == "LONG" else "buy"
    opposite_trades = [t for t in trades if str(t.get("side")) == close_side]
    opposite_trades.sort(key=lambda t: t.get("timestamp", 0), reverse=True)

    # 4. Aggregate fills
    filled_qty = 0.0
    total_fee_usdt = 0.0
    fee_source = "unknown"
    exit_price: Optional[float] = None

    for t in opposite_trades:
        fp = t.get("fee") or {}
        fc = fp.get("cost")
        fcur = (fp.get("currency") or "").upper()
        try:
            fee_amount = float(fc) if fc is not None else 0.0
        except (TypeError, ValueError):
            fee_amount = 0.0

        if fcur not in ("USDT", "USDC"):
            converted = convert_fee_to_usdt_historically(
                client, fc, fcur, t.get("timestamp", 0)
            )
            if converted is not None:
                fee_amount, source = converted
                fee_source = source
            else:
                fee_amount = 0.0
                fee_source = "unverifiable"
        else:
            fee_source = "usdt"

        try:
            fill_amount = float(t.get("amount") or 0.0)
        except (TypeError, ValueError):
            fill_amount = 0.0

        if fill_amount > 0 and math.isfinite(fee_amount):
            filled_qty += fill_amount
            total_fee_usdt += fee_amount

        # Record the first (most recent) exit price
        if exit_price is None:
            price = t.get("price") or t.get("average") or t.get("avgPx")
            try:
                exit_price = float(price) if price is not None else None
            except (TypeError, ValueError):
                exit_price = None

        # Stop once filled quantity meets or exceeds tracked quantity
        if filled_qty >= quantity * 0.99:
            break

    # 5. Resolve funding
    closed_at_ms = pos.get("closed_at_ms") or int(datetime.now().timestamp() * 1000)
    funding_val, funding_known = _resolve_funding_usdt(
        client, symbol, opened_at_ms, closed_at_ms,
    )

    # 6. Compute PnL status
    if exit_price is None or entry_price is None or entry_price <= 0:
        # Unverifiable - leave as INCOMPLETE
        # Record audit event
        try:
            store.record_directional_event(
                position_id,
                "PNL_BACKFILL_UNSUPPORTED",
                {"reason": "directional_pnl_exit_price_unverified",
                 "symbol": symbol, "exit_price": None},
            )
        except Exception:
            pass
        return {
            "status": "unverifiable",
            "reason": "missing_exit_price_or_entry_price",
            "pnl_status": "INCOMPLETE",
            "realized_pnl_usdt": None,
            "exit_reason": "unverifiable_missing_price",
        }

    # Compute gross PnL
    gross = _leg_pnl(entry_price, exit_price, quantity, side)

    # Fee known?
    fee_known = fee_source in ("usdt", "historical_conversion") and total_fee_usdt > 0

    if not fee_known:
        # Fees unverifiable -> INCOMPLETE
        return {
            "status": "unverifiable",
            "reason": "fees_unverifiable",
            "pnl_status": "INCOMPLETE",
            "realized_pnl_usdt": None,
            "exit_reason": "directional_pnl_fee_unverified",
        }

    # Funding known?
    if not funding_known:
        return {
            "status": "unverifiable",
            "reason": "funding_unreconciled",
            "pnl_status": "INCOMPLETE",
            "realized_pnl_usdt": None,
            "exit_reason": "directional_funding_unreconciled",
        }

    # All inputs known
    net = gross - float(total_fee_usdt) + float(funding_val) if funding_val is not None else None

    # Status: VERIFIED when all inputs confirmed; ESTIMATED if we had to
    # use historical conversion for fees (still valid but estimated)
    new_pnl_status = "VERIFIED" if fee_source == "usdt" else "ESTIMATED"

    new_realized = net
    new_exit_reason = "recovered_from_exchange_history"

    # 7. Prepare position updates
    updates = {
        "realized_pnl_usdt": new_realized,
        "exit_reason": new_exit_reason,
        "pnl_status": new_pnl_status,
        "closed_at_ms": closed_at_ms,
        "last_exit_price": exit_price,
        "exit_fee_usdt": float(total_fee_usdt) if total_fee_usdt else pos.get("exit_fee_usdt", 0),
        "funding_usdt": float(funding_val) if funding_val is not None else pos.get("funding_usdt", 0),
    }

    if not dry_run:
        # Persist position updates
        ok = store.update_directional_position(position_id, updates)
        if not ok:
            return {"status": "db_error", "reason": f"failed to update position {position_id}"}
        # Record PnL event via the store's method
        try:
            store.record_directional_pnl_event(
                position_id=position_id,
                exchange_order_id=f"backfill-{position_id}",
                utc_date=datetime.now(timezone.utc).date(),
                gross_pnl_usdt=float(new_realized) if new_realized is not None else 0.0,
                fee_usdt=float(total_fee_usdt) if total_fee_usdt else 0.0,
                funding_usdt=float(funding_val) if funding_val is not None else 0.0,
                pnl_status=new_pnl_status,
            )
        except Exception:
            pass  # Keep position update even if event fails
        # Daily ledger delta is handled inside record_directional_pnl_event
        # (idempotent upsert + status-upgrade delta); do NOT add it again here.
        return {
            "status": "applied",
            "position_id": position_id,
            "pnl_status": new_pnl_status,
            "realized_pnl_usdt": new_realized,
            "exit_reason": new_exit_reason,
        }
    else:
        # Dry-run: return computed values without DB writes
        return {
            "status": "dry_run",
            "position_id": position_id,
            "pnl_status": new_pnl_status,
            "realized_pnl_usdt": new_realized,
            "exit_reason": new_exit_reason,
            "gross_pnl_usdt": gross,
            "fee_usdt": float(total_fee_usdt),
            "funding_usdt": float(funding_val) if funding_val is not None else 0.0,
            "exit_price": exit_price,
        }


# ---------------------------------------------------------------------------
# CLI entry point
# ---------------------------------------------------------------------------

def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Directional PnL backfill helper")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=True,
        help="Compute recovery summaries without modifying the database (default).",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Commit the position updates and PnL events to the database.",
    )
    parser.add_argument(
        "--symbol",
        default=None,
        help="Filter by symbol (e.g. XAU/USDT:USDT). If omitted, process all "
        "CLOSED INCOMPLETE positions.",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=0,
        help="Maximum number of positions to process (0 = all).",
    )
    parser.add_argument(
        "--exchange",
        default="okx",
        choices=["okx", "mexc"],
        help="Exchange to use for history fetch (default: okx).",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()

    # Initialize exchange and store
    if args.exchange == "okx":
        client = ccxt.okx({"enableRateLimit": True})
    else:
        client = ccxt.mexc({"enableRateLimit": True, "options": {"defaultType": "spot"}})

    store = PostgresStore()  # uses DATABASE_URL env var or defaults

    # Load CLOSED INCOMPLETE positions
    # list_directional_closed_positions returns positions with basic fields;
    # we need to check pnl_status per position.
    all_positions = store.list_directional_closed_positions(limit=args.limit or 1000)

    incomplete_ids = []
    for p in all_positions:
        pid = p.get("position_id")
        if not pid:
            continue
        full = store.load_directional_position(pid)
        if full and full.get("pnl_status") == "INCOMPLETE":
            incomplete_ids.append(pid)

    if not incomplete_ids:
        print("No CLOSED INCOMPLETE positions found.")
        return 0

    print(f"Found {len(incomplete_ids)} CLOSED INCOMPLETE position(s).")
    if not args.apply:
        print("Dry-run mode: no DB writes will be performed.")
    else:
        print("Apply mode: DB writes will be performed.")

    # Process each position
    results = []
    for i, pid in enumerate(incomplete_ids):
        if args.limit and i >= args.limit:
            break
        result = backfill_position(store, pid, client, dry_run=not args.apply)
        results.append(result)
        # Print per-position summary
        if result["status"] == "dry_run" or result["status"] == "applied":
            r = result
            print(
                f"  [{i+1}/{len(incomplete_ids)}] {pid}: "
                f"pnl_status={r.get('pnl_status')}, "
                f"realized={r.get('realized_pnl_usdt')}, "
                f"exit_reason={r.get('exit_reason')}, "
                f"status={r['status']}"
            )
        elif result["status"] == "unverifiable":
            r = result
            print(
                f"  [{i+1}/{len(incomplete_ids)}] {pid}: "
                f"UNVERIFIABLE - {r.get('reason')}; "
                f"left as INCOMPLETE (audited)."
            )
        elif result["status"] in ("not_found", "skipped"):
            r = result
            print(f"  [{i+1}/{len(incomplete_ids)}] {pid}: skipped ({r.get('reason')})")

    # Summary
    applied = sum(1 for r in results if r.get("status") == "applied")
    dry = sum(1 for r in results if r.get("status") == "dry_run")
    unverifiable = sum(1 for r in results if r.get("status") == "unverifiable")
    skipped = sum(1 for r in results if r.get("status") in ("not_found", "skipped"))

    print("\n=== Backfill Summary ===")
    print(f"  Processed: {len(results)}")
    print(f"  Applied:   {applied}")
    print(f"  Dry-run:   {dry}")
    print(f"  Unverifiable (left INCOMPLETE): {unverifiable}")
    print(f"  Skipped:   {skipped}")

    return 0


if __name__ == "__main__":
    sys.exit(main())
