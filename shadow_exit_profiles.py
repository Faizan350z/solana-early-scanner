"""Passive, durable paper-only exit comparisons on the existing quote stream."""
from dataclasses import replace
import auto_strategy as strat

EXIT_PROFILES = {
    "baseline": strat.POLICY,
    "quick_scalp": replace(strat.POLICY, sample_seconds=5, hold_seconds=120,
                           stop_loss_bps=500, take_profit_bps=1000,
                           trail_activate_bps=800, trailing_drawdown_bps=400),
    "balanced": replace(strat.POLICY, sample_seconds=5, hold_seconds=180,
                        stop_loss_bps=700, take_profit_bps=2000,
                        trail_activate_bps=1000, trailing_drawdown_bps=500),
    "trailing": replace(strat.POLICY, sample_seconds=5, hold_seconds=180,
                        stop_loss_bps=700, take_profit_bps=4000,
                        trail_activate_bps=1000, trailing_drawdown_bps=500),
}
NAMES = tuple(name for name in EXIT_PROFILES if name != "baseline")
KEY = "research_exits_v1"
ACTIVE = ("open", "exit_pending")


def start(group, reverse_quote):
    """Do not add to the existing strategy's scheduling or risk accounting."""
    group[KEY] = {name: strat.initial(group["mint"], group["name"], group["token_amount"],
                                     group["entry_at"], reverse_quote, EXIT_PROFILES[name])
                  for name in NAMES}


def observe(group, amount, now):
    """Consume only an actual shared quote attempt, with its measured timestamp.

    A 5s policy is the minimum desired spacing, not a guaranteed cadence.
    A trigger can close on a later quote only (never the triggering quote).
    """
    for name, state in group.get(KEY, {}).items():
        policy = EXIT_PROFILES[name]
        if state["status"] not in ACTIVE or now < state["due"]:
            continue
        if state["status"] == "open" and now > state["hold_until"] + policy.exit_grace_seconds:
            state.update(status="exit_unavailable", due=0, finished_at=now,
                         trigger="MISSED_MONITORING_WINDOW")
        else:
            strat.advance(state, amount, now, policy)


def finish_stream(group, now):
    """Never fabricate later observations or extend the original quote stream."""
    for state in group.get(KEY, {}).values():
        if state["status"] in ACTIVE:
            prior = state.get("trigger")
            state.update(status="exit_unavailable", due=0, finished_at=now,
                         trigger="SHARED_STREAM_ENDED", prior_trigger=prior)


def summarize(groups):
    """Full matched totals only, and separate per-policy coverage counts."""
    stats = {name: dict(quoted=0, unknown=0, pending=0, matched_net=0,
                        matched_wins=0, matched_worst=None)
             for name in ("baseline", *NAMES)}
    matched = legacy = compared = 0
    for group in groups:
        research = group.get(KEY)
        if not research or set(research) != set(NAMES):
            legacy += 1
            continue
        compared += 1
        states = {"baseline": group, **research}
        full = all(s["status"] == "closed" and type(s.get("pnl")) is int for s in states.values())
        matched += int(full)
        for name, state in states.items():
            s = stats[name]
            if state["status"] == "closed" and type(state.get("pnl")) is int:
                s["quoted"] += 1
                if full:
                    pnl = state["pnl"]
                    s["matched_net"] += pnl
                    s["matched_wins"] += int(pnl > 0)
                    s["matched_worst"] = pnl if s["matched_worst"] is None else min(s["matched_worst"], pnl)
            elif state["status"] in ACTIVE:
                s["pending"] += 1
            else:
                s["unknown"] += 1
    return compared, matched, legacy, stats
