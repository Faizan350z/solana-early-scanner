"""Pure offline entry comparison; no execution, network or production wiring."""
from dataclasses import dataclass
import math

@dataclass(frozen=True)
class Profile:
    min_liquidity: float
    max_loss: float
    max_age: float

PROFILES = {
    "balanced_5": Profile(10000, .05, 15),
    "balanced_3": Profile(10000, .03, 15),
    "conservative_2": Profile(20000, .02, 10),
}

def compare_entries(*, baseline_pass, liquidity, snapshot_age, initial_usdc,
                    exit_usdc, extra_cost, confirmations):
    """Compare identical observations; require two independent confirmations.
    Caller must establish confirmation independence and timestamp freshness.
    Missing or invalid inputs fail closed. Results are not trade instructions.
    """
    values = (liquidity, snapshot_age, initial_usdc, exit_usdc, extra_cost)
    valid = all(isinstance(v, (int, float)) and not isinstance(v, bool)
                and math.isfinite(v) and v >= 0 for v in values)
    results = {}
    for name, p in PROFILES.items():
        reasons = []
        if baseline_pass is not True:
            reasons.append("baseline_not_passed")
        if not valid or initial_usdc <= 0:
            reasons.append("invalid_inputs")
        else:
            if liquidity < p.min_liquidity:
                reasons.append("thin_liquidity")
            if snapshot_age > p.max_age:
                reasons.append("stale_snapshot")
            if exit_usdc - extra_cost < initial_usdc * (1 - p.max_loss):
                reasons.append("round_trip_loss")
        if type(confirmations) is not int or confirmations < 2:
            reasons.append("insufficient_confirmations")
        results[name] = {"eligible": not reasons, "reasons": reasons}
    return results
