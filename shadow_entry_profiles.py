"""Read-only entry screens. No new quotes, orders or independent confirmations."""
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

@dataclass(frozen=True)
class Profile:
    min_liquidity: int
    max_loss_bps: int
    max_age: int

PROFILES = {
    "balanced_5": Profile(10000, 500, 15),
    "balanced_3": Profile(10000, 300, 15),
    "conservative_2": Profile(20000, 200, 10),
}


def number(value):
    # Preserve exact comparisons at atomic USDC or decimal-USDC boundaries.
    if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
        return None
    try:
        n = Decimal(str(value))
        return n if n.is_finite() and n >= 0 else None
    except (InvalidOperation, ValueError, OverflowError):
        return None


def cost_pass(initial_usdc, exit_usdc, extra_cost, max_loss_bps):
    initial, exit_amount, fee = map(number, (initial_usdc, exit_usdc, extra_cost))
    if None in (initial, exit_amount, fee) or initial == 0 or exit_amount == 0:
        return None
    return (exit_amount - fee) * 10000 >= initial * (10000 - max_loss_bps)


def compare_entries(*, baseline_pass, liquidity, snapshot_age, initial_usdc,
                    exit_usdc, extra_cost, confirmations):
    """First-pass results are distinct from two-confirmation eligibility.

    The caller must establish independence and freshness for confirmations.
    A failed known threshold is a rejection; missing inputs alone are unknown.
    No result authorizes a purchase.
    """
    liq, age = number(liquidity), number(snapshot_age)
    results = {}
    for name, p in PROFILES.items():
        reasons, missing = [], []
        cost = cost_pass(initial_usdc, exit_usdc, extra_cost, p.max_loss_bps)
        if baseline_pass is not True:
            reasons.append("baseline_not_passed")
        if liq is None:
            missing.append("liquidity_unknown")
        elif liq < p.min_liquidity:
            reasons.append("thin_liquidity")
        if age is None:
            missing.append("snapshot_age_unknown")
        elif age > p.max_age:
            reasons.append("stale_snapshot")
        if cost is None:
            missing.append("round_trip_unknown")
        elif not cost:
            reasons.append("round_trip_loss")
        first = "blocked" if reasons else "unknown" if missing else "pass"
        reasons.extend(missing)
        if type(confirmations) is not int or confirmations < 2:
            reasons.append("insufficient_confirmations")
        results[name] = {"eligible": not reasons, "first_pass": first,
                         "reasons": reasons}
    return results


def summarize(rows):
    """Compare known 5m baseline outcomes on identical admitted cohorts.

    Cost-only can use older durable records. Combined screens require recorded
    first-pass version 2 evidence. Neither is a delayed-entry simulation.
    """
    admitted = [r for r in rows if r.get("status") in ("open", "closed", "exit_unavailable")]
    stats = {}
    for name, profile in PROFILES.items():
        for kind in ("cost", "first_pass"):
            result = dict(kept=0, blocked=0, unknown=0, known=0,
                          kept_net=0, avoided_loss=0, missed_profit=0,
                          missing_outcome=0)
            for row in admitted:
                if kind == "cost":
                    verdict = cost_pass(5_000_000, row.get("entry_round_trip_usdc"),
                                        50_000, profile.max_loss_bps)
                else:
                    first = (row.get("shadow_entry_comparison", {}).get(name, {})
                             if row.get("shadow_entry_version") == 2 else {})
                    verdict = {"pass": True, "blocked": False}.get(first.get("first_pass"))
                if verdict is None:
                    result["unknown"] += 1
                    continue
                result["kept" if verdict else "blocked"] += 1
                pnl = row.get("pnl")
                if row.get("status") != "closed" or type(pnl) is not int:
                    result["missing_outcome"] += 1
                    continue
                result["known"] += 1
                if verdict:
                    result["kept_net"] += pnl
                elif pnl < 0:
                    result["avoided_loss"] -= pnl
                elif pnl > 0:
                    result["missed_profit"] += pnl
            stats[(kind, name)] = result
    return len(admitted), stats
