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
        "risk_details": [
            {"name": " ".join(str(r.get("name") or "Unnamed warning").split())[:85],
             "level": " ".join(str(r.get("level") or "unknown").lower().split())[:20]}
            for r in risks if isinstance(r, dict)
        ] if check.get("risks_known") and isinstance(risks, list) else [],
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


def rugcheck_meaning(name):
    """Explain recognizable risk names, without guessing the cause of unknown flags."""
    text = name.lower()
    if "freeze" in text:
        return "The freeze authority may block token-account transfers, including selling."
    if "mint authority" in text or "mintable" in text or "mint can" in text:
        return "More tokens may be created, diluting existing holdings."
    if "liquidity" in text and ("lock" in text or "unlock" in text):
        return "Unprotected pool liquidity may be withdrawn, making it harder to sell."
    if "liquidity" in text:
        return "A shallow trading pool can make exits expensive and prices volatile."
    if "holder" in text or "concentration" in text or "single ownership" in text:
        return "A few large holders may be able to move the price substantially by selling."
    if "insider" in text or "linked" in text or "bundl" in text:
        return "Related or coordinated wallets may control more supply than they appear to."
    if "mutable" in text or "metadata" in text:
        return "Token information may be changeable; this alone does not prove a scam."
    if "transfer fee" in text or "transfer tax" in text:
        return "Transfers may incur a token fee, reducing the amount received."
    if "permanent delegate" in text:
        return "A special token permission may allow transfers or burns from holders' accounts."
    if "non-transferable" in text or "nontransferable" in text:
        return "The token may restrict transfers, preventing a normal exit."
    return "RugCheck flagged this condition; open its report to check the exact details."


def risk_explanations(metrics=None, security=None, trades=None, market=None):
    """Plain-language cautions based only on observed fields; does not change scoring."""
    metrics, security, trades, market = metrics or {}, security or {}, trades or {}, market or {}
    notes = []
    def add(level, name, meaning):
        notes.append(f"{level} {name}: {meaning}")

    if security.get("mint_active") is True:
        add("🔴", "Mint authority active", "More coins can be created, which may dilute holders and lower the price.")
    if security.get("freeze_active") is True:
        add("🔴", "Freeze authority active", "The authority can freeze token accounts; affected holders may be unable to sell.")
    top10 = number(security.get("top10"), 100)
    if top10 is not None and top10 > 50:
        add("🔴" if top10 > 70 else "🟠", f"Top 10 hold {top10:.1f}%", "A few large accounts can move the price if they sell; some may be pools or other infrastructure.")
    lp = number(security.get("lp_locked"), 100)
    if lp is not None and lp < 90:
        add("🔴" if lp < 50 else "🟠", f"Reported liquidity locked: {lp:.1f}%", "Unprotected pool liquidity may be withdrawn, making it harder to exit.")
    insiders = number(security.get("insiders"))
    if security.get("networks_present") is True or (insiders is not None and insiders > 0):
        detected = f": {int(insiders)}" if insiders is not None and insiders > 0 else ""
        add("🔴", "Possible linked/insider wallets" + detected, "Several wallets may be connected or coordinated; this is not proof of ownership or fraud.")

    # Keep the actual RugCheck names, including moderate risks not used for the 3/10 cap.
    details = security.get("risk_details") or []
    danger = {"danger", "critical", "high"}
    ordered = sorted((r for r in details if isinstance(r, dict)),
                     key=lambda r: r.get("level") not in danger)
    shown = set()
    for r in ordered:
        name, level = r.get("name", "Unnamed warning"), r.get("level", "unknown")
        if (name, level) in shown:
            continue
        shown.add((name, level))
        meaning = rugcheck_meaning(name)
        add("🔴" if level in danger else "🟠", f"RugCheck — {name} ({level})", meaning)
    levels = security.get("risk_levels")
    if isinstance(levels, list) and levels and not shown:
        add("🔴" if any(x in danger for x in levels) else "🟠", "RugCheck warning", "The report returned risk flags; the exact names were unavailable.")

    liq = number(metrics.get("liquidity"))
    if liq is not None and liq < 10000:
        add("🟠", f"Thin pool liquidity (${liq:,.0f})", "A relatively small trade can move the price; you may get much less than the quoted price when selling.")
    vol = number(metrics.get("volume"))
    if vol is not None and vol < 500:
        add("🟠", f"Low 5m volume (${vol:,.0f})", "Few dollars are trading; activity may dry up and prices can be unreliable.")
    rows, tb, ts = number(trades.get("rows_checked")), number(trades.get("buy_usd")), number(trades.get("sell_usd"))
    if rows is not None and rows >= 5 and tb is not None and ts is not None and ts > tb:
        add("🟠", "Sampled sell pressure", "More sold than bought by dollar volume in the checked pool; downward price pressure is possible.")
    cb, cs = number(market.get("buy_usd")), number(market.get("sell_usd"))
    if market.get("rows_checked") and cb is not None and cs is not None and cs > cb:
        add("🟠", "Creator-address net selling in sample", "The reported creator address sold more than it bought in this pool sample; motive and remaining holdings are unknown.")
    # All score-capping observations first; bound the verbose Telegram output.
    notes.sort(key=lambda n: not n.startswith("🔴"))
    shown_notes = notes[:8]
    if len(notes) > len(shown_notes):
        shown_notes.append(f"{len(notes)-len(shown_notes)} further cautions omitted; review the RugCheck report and market data.")
    return shown_notes
