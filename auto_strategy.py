"""Deterministic quote-only exit strategy. No signing, wallet or order execution."""
from dataclasses import dataclass

SIZE = 5_000_000
BUY_COST_ESTIMATE = 25_000  # 0.025 USDC extra, beyond route quote
SELL_COST_ESTIMATE = 25_000 # 0.025 USDC extra, beyond route quote
EXTRA_COST = BUY_COST_ESTIMATE + SELL_COST_ESTIMATE
TARGET_NET_RETURN = 5_750_000
COMPARISON_BPS = (1000, 1500, 2000, 4000)


@dataclass(frozen=True)
class Policy:
    # Experimental values, in atomic USDC or seconds. Not an optimized strategy.
    sample_seconds: int = 10
    hold_seconds: int = 180
    exit_grace_seconds: int = 30
    stop_loss_bps: int = 1000
    take_profit_bps: int = 1500
    trail_activate_bps: int = 1500
    trailing_drawdown_bps: int = 1000
    rapid_drop_bps: int = 1200
    rapid_drop_seconds: int = 20
    max_open: int = 1
    daily_loss_limit: int = 10_000_000
    daily_entry_limit: int = 20


POLICY = Policy()
WORST_CASE = SIZE + EXTRA_COST


def net_return(exit_amount):
    """The quote already reflects the route fee and conservative slippage."""
    return exit_amount - EXTRA_COST


def pnl(exit_amount):
    return net_return(exit_amount) - SIZE


def return_bps(exit_amount):
    return pnl(exit_amount) * 10000 / SIZE


def initial(mint, name, token_amount, entry_at, reverse_quote, policy=POLICY):
    return {"mint": mint, "name": name, "token_amount": token_amount,
            "entry_at": entry_at, "due": entry_at + policy.sample_seconds,
            "hold_until": entry_at + policy.hold_seconds, "status": "open",
            "peak": reverse_quote, "last_amount": reverse_quote,
            "last_at": entry_at, "missing": 0, "samples": [],
            "strategy": "auto_shadow_v1",
            "buy_cost_estimate": BUY_COST_ESTIMATE, "sell_cost_estimate": SELL_COST_ESTIMATE,
            "target_net_return": SIZE + SIZE * policy.take_profit_bps // 10000}


def admission(open_count, losses, entries, policy=POLICY):
    if open_count >= policy.max_open:
        return "Maximum concurrent shadow positions reached"
    if entries >= policy.daily_entry_limit:
        return "Daily shadow entry limit reached"
    if losses + (open_count + 1) * WORST_CASE > policy.daily_loss_limit:
        return "Daily modeled loss budget (including open exposure) exhausted"
    return None


def request_exit(state, reason, now, policy=POLICY):
    state.update(status="exit_pending", trigger=reason, signal_at=now,
                 exit_deadline=now + policy.exit_grace_seconds, due=now + 1)
    return "trigger"


def advance(state, amount, now, policy=POLICY):
    """One observation: return notification type or None. Never impute a fill."""
    if state["status"] not in ("open", "exit_pending"):
        raise ValueError("Position is not active")
    if amount is not None and (type(amount) is not int or amount <= 0):
        raise ValueError("Invalid exit quote")
    if now < state["entry_at"] or now < state["last_at"]:
        raise ValueError("Clock moved backwards")
    if state["status"] == "exit_pending":
        if now > state["exit_deadline"]:
            state.update(status="exit_unavailable", due=0, finished_at=now)
            return "unavailable"
        if amount is None:
            state["due"] = min(now + 5, state["exit_deadline"] + 1)
            return None
        state.update(status="closed", due=0, finished_at=now, exit_amount=amount,
                     pnl=pnl(amount), net_return=net_return(amount),
                     target_reached=net_return(amount) >= state.get("target_net_return", SIZE + SIZE * policy.take_profit_bps // 10000))
        return "closed"

    if amount is None:
        state["missing"] += 1
        state["samples"].append({"at":now, "unavailable":True})
        if state["missing"] >= 2 or now >= state["hold_until"]:
            return request_exit(state, "QUOTE_UNAVAILABLE", now, policy)
        state["due"] = min(now + policy.sample_seconds, state["hold_until"])
        return "missing"

    # Rapid-drop detector compares timestamped executable quotes, not displayed price.
    prior, prior_at = state["last_amount"], state["last_at"]
    state["missing"] = 0
    state["peak"] = max(state["peak"], amount)
    state["last_amount"], state["last_at"] = amount, now
    state["samples"].append({"at":now, "exit_amount":amount, "pnl":pnl(amount)})
    ret = return_bps(amount)
    rapid = (0 < now - prior_at <= policy.rapid_drop_seconds
             and (prior - amount) * 10000 >= prior * policy.rapid_drop_bps)
    trailing = (return_bps(state["peak"]) >= policy.trail_activate_bps
                and (state["peak"] - amount) * 10000 >= state["peak"] * policy.trailing_drawdown_bps)
    if rapid:
        return request_exit(state, "RAPID_DROP", now, policy)
    if ret <= -policy.stop_loss_bps:
        return request_exit(state, "STOP_LOSS", now, policy)
    if net_return(amount) >= state.get("target_net_return", SIZE + SIZE * policy.take_profit_bps // 10000):
        return request_exit(state, "TAKE_PROFIT", now, policy)
    if trailing:
        return request_exit(state, "TRAILING_EXIT", now, policy)
    if now >= state["hold_until"]:
        return request_exit(state, "HOLD_TIMER", now, policy)
    state["due"] = min(now + policy.sample_seconds, state["hold_until"])
    if not state.get("first_review_sent") and now >= state["entry_at"] + 60:
        state["first_review_sent"] = True
        return "review"
    return None
