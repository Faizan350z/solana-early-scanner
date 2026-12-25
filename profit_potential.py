"""Uncalibrated short-term market/security heuristic, not a profit probability."""
import math


def number(value, maximum=None):
    try:
        n = float(value)
        if math.isfinite(n) and n >= 0 and (maximum is None or n <= maximum):
            return n
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def holder_pct(holders):
    if not isinstance(holders, list) or not holders:
        return None
    vals = [number(h.get("pct"), 100) if isinstance(h, dict) else None
            for h in holders[:10]]
    if any(v is None for v in vals):
        return None
    return number(sum(vals), 100)


def security_snapshot(check):
    """Keep missing report fields unknown rather than silently counting them as safe."""
    if not isinstance(check, dict) or not check.get("available"):
        return {}
    lp = number(check.get("lp_locked_pct"), 100)
    if lp is None:
        vals = []
        for market in check.get("markets") or []:
            if isinstance(market, dict) and isinstance(market.get("lp"), dict):
                v = number(market["lp"].get("lpLockedPct"), 100)
                if v is not None:
                    vals.append(v)
        lp = min(vals) if vals else None
    risks = check.get("risks")
    levels = [str(r.get("level") or "unknown").lower() for r in risks if isinstance(r, dict)] if isinstance(risks, list) else []
    return {
        "mint_active": check.get("mint_authority") is not None if check.get("mint_authority_known") else None,
        "freeze_active": check.get("freeze_authority") is not None if check.get("freeze_authority_known") else None,
        "top10": number(check.get("top10_holder_pct"), 100),
        "lp_locked": lp,
        "risk_levels": levels if check.get("risks_known") and isinstance(risks, list) and all(isinstance(r, dict) for r in risks) else None,
        "insiders": number(check.get("graph_insiders_detected")),
        "networks_present": bool(check.get("insider_networks")),
    }


def score_potential(metrics=None, security=None, trades=None):
    metrics, security, trades = metrics or {}, security or {}, trades or {}
    points, coverage = 0.0, 0.0
    flags, missing = [], []

    def add(label, weight, earned):
        nonlocal points, coverage
        if earned is None:
            missing.append(label)
            return
        coverage += weight
        points += max(0, min(weight, earned))

    liq = number(metrics.get("liquidity"))
    vol = number(metrics.get("volume"))
    buys, sells = number(metrics.get("buys")), number(metrics.get("sells"))
    add("liquidity", 1.5, min(1.5, 1.5 * liq/20000) if liq is not None else None)
    add("5m volume", 1.25, min(1.25, 1.25 * vol/2000) if vol is not None else None)
    if buys is not None and sells is not None and buys+sells >= 5:
        strength = max(0, min(1, (buys/(buys+sells) - .5)/.3))
        add("buy/sell pressure", 1.25, 1.25 * strength * min(1, (buys+sells)/20))
    else:
        add("buy/sell pressure", 1.25, None)

    for key, label in (("mint_active", "Mint authority"), ("freeze_active", "Freeze authority")):
        active = security.get(key)
        add(label, 1, (0 if active else 1) if isinstance(active, bool) else None)
        if active is True:
            flags.append(f"{label} active")

    top10 = number(security.get("top10"), 100)
    add("holder concentration", 1, None if top10 is None else 1 if top10 <= 50 else .5 if top10 <= 70 else 0)
    if top10 is not None and top10 > 70:
        flags.append("Top 10 holder concentration above 70%")
    lp = number(security.get("lp_locked"), 100)
    add("LP lock", 1, None if lp is None else 1 if lp >= 90 else .5 if lp >= 50 else 0)
    if lp is not None and lp < 50:
        flags.append("Reported LP lock below 50%")
    levels = security.get("risk_levels")
    add("RugCheck flags", .5, (.5 if not levels else 0) if isinstance(levels, list) else None)
    if isinstance(levels, list) and any(x in ("danger", "critical", "high") for x in levels):
        flags.append("RugCheck danger flag")
    insiders = number(security.get("insiders"))
    linked = security.get("networks_present") is True or (insiders is not None and insiders > 0)
    add("insider data", .5, 0 if linked else .5 if insiders == 0 else None)
    if linked:
        flags.append("Reported insider wallets/networks")

    rows = number(trades.get("rows_checked"))
    tb, ts = number(trades.get("buy_usd")), number(trades.get("sell_usd"))
    if rows is not None and rows >= 5 and tb is not None and ts is not None and tb+ts > 0:
        flow = max(0, min(1, (tb/(tb+ts) - .5)/.3))
        add("sampled trade flow", 1, flow)
    else:
        add("sampled trade flow", 1, None)

    # High-risk observations override attractive activity.
    if flags:
        points = min(points, 3)
    return {"score": round(points, 1) if coverage else None,
            "coverage": round(coverage*10), "flags": flags, "missing": missing}
