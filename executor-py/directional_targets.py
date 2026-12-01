"""Structure-based TP target selection after estimated trading costs."""

from dataclasses import dataclass
import math
from typing import Optional, Sequence


@dataclass(frozen=True)
class TargetPlan:
    tp1: float
    tp2: Optional[float]
    tp1_net_rr: float
    tp2_net_rr: Optional[float]


def select_structure_targets(
    side: str,
    entry_price: float,
    stop_price: float,
    structural_targets: Sequence[float],
    cost_per_unit: float,
    min_net_reward_risk: float,
) -> Optional[TargetPlan]:
    if not all(math.isfinite(v) and v > 0 for v in (entry_price, stop_price)):
        raise ValueError("entry and stop prices must be finite and > 0")
    if not math.isfinite(cost_per_unit) or cost_per_unit < 0:
        raise ValueError("cost_per_unit must be finite and >= 0")
    if not math.isfinite(min_net_reward_risk) or min_net_reward_risk <= 0:
        raise ValueError("minimum net reward/risk must be finite and > 0")
    direction = side.strip().upper()
    if direction == "LONG" and stop_price >= entry_price:
        raise ValueError("LONG stop must be below entry")
    if direction == "SHORT" and stop_price <= entry_price:
        raise ValueError("SHORT stop must be above entry")
    if direction not in ("LONG", "SHORT"):
        raise ValueError("side must be LONG or SHORT")

    risk_per_unit = abs(entry_price - stop_price) + cost_per_unit
    candidates = []
    for target in structural_targets:
        if not math.isfinite(target) or target <= 0:
            continue
        reward = (target - entry_price) if direction == "LONG" else (entry_price - target)
        net_reward = reward - cost_per_unit
        net_rr = net_reward / risk_per_unit
        if reward > 0 and net_rr >= min_net_reward_risk:
            candidates.append((reward, target, net_rr))
    candidates.sort(key=lambda item: item[0])
    if not candidates:
        return None
    first = candidates[0]
    second = candidates[1] if len(candidates) > 1 else None
    return TargetPlan(
        tp1=first[1],
        tp2=second[1] if second else None,
        tp1_net_rr=first[2],
        tp2_net_rr=second[2] if second else None,
    )
