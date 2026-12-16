"""Telegram formatting for directional positions.

Directional rows use a different schema from arbitrage positions
(symbol/side/quantity/status instead of leg_a/leg_b/qty), so they need
their own renderer. Split from telegram_formatters.py to keep that module
within the 500-line quality limit.
"""

import html
import time
from typing import Any, Dict, List

TEXT_USDT = "USDT"

# States that mean the position is still being opened or protected.
PENDING_STATES = {
    "SCANNING", "SIGNAL_VALIDATED", "RISK_APPROVED",
    "ENTRY_PENDING", "PROTECTION_PENDING",
}

CLOSING_STATES = {"EXIT_PENDING", "EMERGENCY_EXIT", "PARTIAL_EXIT"}

STATE_LABELS = {
    "SCANNING": "🔍 Scanning",
    "SIGNAL_VALIDATED": "📋 Sinyal Tervalidasi",
    "RISK_APPROVED": "✅ Risk Disetujui",
    "ENTRY_PENDING": "⏳ Order Entry Pending",
    "POSITION_OPEN": "🟡 Posisi Terbuka (belum proteksi)",
    "PROTECTION_PENDING": "⏳ Proteksi Pending",
    "PROTECTED": "🟢 Posisi Aktif Terproteksi",
    "PARTIAL_EXIT": "🟠 Partial Exit",
    "TRAILING": "🟢 Trailing Aktif",
    "EXIT_PENDING": "⏳ Exit Pending",
    "EMERGENCY_EXIT": "🚨 Emergency Exit",
}


def is_directional_position(pos: Dict[str, Any]) -> bool:
    """Directional rows carry symbol/side/quantity and no leg_a/leg_b."""
    return "leg_a" not in pos and "symbol" in pos


def format_directional_positions(positions: List[Dict[str, Any]]) -> str:
    if not positions:
        return ""
    pending = [p for p in positions if str(p.get("status", "")).upper() in PENDING_STATES]
    active = [p for p in positions if str(p.get("status", "")).upper() not in PENDING_STATES]

    lines = [f"🎯 <b>Posisi Directional ({len(positions)} total)</b>"]
    if pending:
        lines.append(f"\n<b>Pending / Belum Terisi ({len(pending)})</b>")
        lines.extend(_format_item(i + 1, p) for i, p in enumerate(pending))
    if active:
        lines.append(f"\n<b>Aktif / Sedang Berjalan ({len(active)})</b>")
        lines.extend(_format_item(i + 1, p) for i, p in enumerate(active))
    lines.append(
        "\n<i>Tekan tombol 🔒 Tutup Manual di bawah untuk menutup posisi "
        "saat hasilnya menurut Anda sudah cukup.</i>"
    )
    return "\n".join(lines)


def _format_item(index: int, pos: Dict[str, Any]) -> str:
    status = str(pos.get("status", "")).upper()
    label = STATE_LABELS.get(status, status or "-")
    symbol = html.escape(str(pos.get("symbol") or "-"))
    exchange = html.escape(str(pos.get("exchange") or "-")).upper()
    side = html.escape(str(pos.get("side") or "-")).upper()
    quantity = pos.get("quantity")
    notional = pos.get("notional_usdt")
    entry = pos.get("entry_price")
    stop = pos.get("current_sl") or pos.get("initial_sl")
    unrealized = pos.get("unrealized_pnl_usdt")

    parts = [f"\n<b>{index}. {symbol}</b> — {label}"]
    parts.append(f"• Venue: <code>{exchange}</code> | Arah: <code>{side}</code>")
    if quantity is not None:
        parts.append(f"• Qty: <code>{float(quantity):.8g}</code>")
    if notional is not None:
        parts.append(f"• Notional: <code>{float(notional):.2f} {TEXT_USDT}</code>")
    if entry is not None:
        parts.append(f"• Entry: <code>{float(entry):.8g}</code>")
    if unrealized is not None:
        parts.append(f"• PnL: <code>{float(unrealized):+.4f} {TEXT_USDT}</code>")
    if stop is not None:
        parts.append(f"• Stop: <code>{float(stop):.8g}</code>")

    opened_ms = pos.get("opened_at_ms")
    if opened_ms and int(opened_ms) > 0:
        elapsed = max(0, int(time.time() - int(opened_ms) / 1000.0))
        hours, minutes = elapsed // 3600, (elapsed % 3600) // 60
        parts.append(f"• Umur: <code>{hours}j {minutes}m</code>")
    return "\n".join(parts)
