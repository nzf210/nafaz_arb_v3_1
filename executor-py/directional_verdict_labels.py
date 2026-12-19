"""Plain-language labels for directional gate verdicts.

Split from telegram_formatters.py to keep that module within the 500-line
quality limit.
"""

import html
from typing import Any, Dict

VERDICT_LABELS: Dict[str, str] = {
    "confirmed": "LOLOS semua gate",
    "regime_blocks_entry:SIDEWAYS": "4h sideways (ADX terlalu rendah)",
    "regime_blocks_entry:EXTREME_VOLATILITY": "Volatilitas 4h ekstrem (ATR terlalu tinggi)",
    "regime_blocks_entry:UNCERTAIN": "Regime 4h belum jelas (harga/EMA/slope/ADX tidak sepakat)",
    "regime_blocks_entry:overextended": "Harga sudah terlalu jauh dari EMA50 4h (tren terkuras, rawan reversal)",
    "entry_not_confirmed:volume_confirmation_missing": "Volume 15m belum melonjak (butuh >= 1.2x rata-rata)",
    "entry_not_confirmed:downside_structure_break_not_confirmed": "Breakdown 15m belum menembus support",
    "entry_not_confirmed:upside_structure_break_not_confirmed": "Breakout 15m belum menembus resistance",
    "15m_structure_trigger_unavailable": "Level struktur 15m tidak terbentuk",
    "no_structure_target_meets_net_reward_risk": "Target reward/risk tidak memenuhi minimum",
    "structure_or_risk_invalid": "Struktur 1h atau risk/reward tidak valid",
    "go_directional_candidate_missing": "Belum ada kandidat dari Go scanner",
}

def verdict_text(verdict: Any) -> str:
    """Translate the executor's latest gate verdict into plain language."""
    if not verdict:
        return ""
    code = str(verdict)
    label = VERDICT_LABELS.get(code)
    if label is None:
        for key, text in VERDICT_LABELS.items():
            if code.startswith(key):
                label = text
                break
    if label is None:
        label = code
    return html.escape(label)
