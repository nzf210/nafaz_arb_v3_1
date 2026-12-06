"""Directional screening direction summary for Telegram reports.

Companion module keeps telegram_formatters.py within the 500-line limit.
"""

from typing import Dict, List

DIRECTION_SUMMARY_FIELDS: Dict[str, str] = {
    "opportunities_seen": "Market dievaluasi",
    "candidates_written": "Kandidat lolos screening",
    "rejected:spot_long_requires_spot_market": "Arah NAIK, tapi evaluasi di listing perpetual (sinyal hanya sah di spot)",
    "rejected:futures_short_requires_linear_perpetual_market": "Arah TURUN, tapi evaluasi di listing spot (sinyal hanya sah di perpetual)",
    "rejected:4h_regime_sideways": "NETRAL (EMA 4h sideways)",
    "candidate_duplicates": "Duplikat (sudah ada kandidat aktif)",
}


def format_directional_direction_summary(stats: Dict[str, int]) -> str:
    rows: List[str] = []
    for field, label in DIRECTION_SUMMARY_FIELDS.items():
        count = int(stats.get(field, 0))
        if count > 0:
            rows.append(f"• <b>{label}</b>: <code>{count:,}</code>")
    return "\n".join(rows)
