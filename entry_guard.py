"""Experimental read-only paper-entry gate. No wallet or execution capability."""
import math
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen

import whale_tracker
import scanner

MAX_SNAPSHOT_AGE = 45
MIN_LIQUIDITY = 5000
MAX_ROUND_TRIP_LOSS = 0.08
MAX_PRICE_DROP = 0.15
MAX_PRICE_RISE = 0.30
MAX_LIQUIDITY_DROP = 0.10
DATA_RETRY_REASON = "Fresh market or trade data unavailable"
RECOVERY_REASONS = {"Insufficient recent attributable trade data", "Recent sell volume exceeds buy volume"}


def number(value):
    try:
        if isinstance(value, bool):
            return None
        n = float(value)
        return n if math.isfinite(n) and n >= 0 else None
    except (TypeError, ValueError, OverflowError):
        return None


def result(status, *reasons):
    return {"status": status, "reasons": list(reasons)}


def snapshot_gate(context, now):
    """Require known security fields and a recent discovery snapshot."""
    if not isinstance(context, dict):
        return result("WAIT", "Entry context missing")
    s = context.get("security") or {}
    m = context.get("metrics") or {}
    liq, volume, price, age, stamp = map(number, (
        m.get("liquidity"), m.get("volume"), context.get("price"),
        context.get("pool_age"), context.get("observed_at")))
    if (s.get("mint_active") is True or s.get("freeze_active") is True
            or s.get("networks_present") is True
            or (number(s.get("insiders")) or 0) > 0):
        return result("AVOID", "Reported authority or insider risk")
    levels = s.get("risk_levels")
    if isinstance(levels, list) and any(l in ("danger", "critical", "high") for l in levels):
        return result("AVOID", "Reported security danger")
    top10, lp = number(s.get("top10")), number(s.get("lp_locked"))
    if (top10 is not None and top10 > 70) or (lp is not None and lp < 50):
        return result("AVOID", "Reported concentration or LP lock risk")
    if (s.get("mint_active") is not False or s.get("freeze_active") is not False
            or not isinstance(levels, list) or levels
            or top10 is None or not 0 <= top10 <= 50
            or lp is None or not 90 <= lp <= 100
            or number(s.get("insiders")) != 0 or s.get("networks_present") is not False):
        return result("WAIT", "Security incomplete or caution flags present")
    if None in (liq, volume, price, age, stamp) or price == 0 or liq == 0:
        return result("WAIT", "Market inputs unavailable")
    if not 0 <= now - stamp <= MAX_SNAPSHOT_AGE:
        return result("WAIT", "Discovery snapshot stale")
    if liq < MIN_LIQUIDITY:
        return result("AVOID", "Thin discovery liquidity")
    # Experimental screen, not calibrated. In sub-2-minute pools,
    # heavy turnover against a thin reserve can mask a rapid launch selloff.
    if age < 120 and liq < 10000 and volume / liq >= .5:
        return result("WAIT", "Thin fresh pool with unusually high turnover")
    if not whale_tracker.address(context.get("creator")):
        return result("WAIT", "Creator address not identified")
    return result("PASS")


def fetch_market(mint, pool):
    if not whale_tracker.address(mint) or not whale_tracker.address(pool):
        raise ValueError("Invalid mint or pool")
    req = Request("https://api.dexscreener.com/token-pairs/v1/solana/" + mint,
                  headers={"Accept":"application/json", "User-Agent":"SolanaPaperGuard/1.0"})
    rows = scanner.public_data_json(req,timeout=4,opener=urlopen)
    if not isinstance(rows, list):
        raise ValueError("Market unavailable")
    for row in rows:
        if (isinstance(row, dict) and row.get("chainId") == "solana"
                and row.get("pairAddress") == pool
                and (row.get("baseToken") or {}).get("address") == mint):
            return {"price": number(row.get("priceUsd")),
                    "liquidity": number((row.get("liquidity") or {}).get("usd")),
                    "volume":number((row.get("volume") or {}).get("m5"))}
    raise ValueError("Exact pool/mint not found")


def market_gate(context, market):
    old_liq = number(context["metrics"]["liquidity"])
    old_price = number(context["price"])
    liq, price = number(market.get("liquidity")), number(market.get("price"))
    if None in (liq, price) or price == 0:
        return result("WAIT", "Fresh price/liquidity unavailable")
    if liq < MIN_LIQUIDITY or liq < old_liq * (1 - MAX_LIQUIDITY_DROP):
        return result("AVOID", "Liquidity deteriorated since detection")
    if price < old_price * (1 - MAX_PRICE_DROP):
        return result("AVOID", "Price falling rapidly since detection")
    if price > old_price * (1 + MAX_PRICE_RISE):
        return result("WAIT", "Price ran ahead of detection; possible late entry")
    return result("PASS")


def trades_gate(sample, recent, liquidity):
    if sample["creator_sell_usd"] > 0:
        return result("AVOID", "Creator-address selling observed in sampled pool trades")
    if (sample["rows_checked"] < 5 or recent["rows_checked"] < 3
            or recent["flagged"] or recent["unusable"]
            or not sample["creator_known"] or not sample["top_owners_known"]
            or sample["without_sender"] > .1 * sample["rows_checked"]):
        return result("WAIT", "Insufficient recent attributable trade data")
    if recent["sell_usd"] > recent["buy_usd"]:
        return result("AVOID", "Recent sell volume exceeds buy volume")
    if recent["largest_sell"] >= max(250, liquidity * .05):
        return result("AVOID", "Large recent sell relative to pool liquidity")
    if recent["owner_sell_usd"] >= max(250, liquidity * .05):
        return result("AVOID", "Reported top-holder selling relative to liquidity")
    return result("PASS")


def trade_observations(rows, data, liquidity, now):
    context=data["entry_context"]
    recent_rows=[]
    for row in rows:
        try:
            stamp=datetime.fromisoformat(row["attributes"]["block_timestamp"].replace("Z","+00:00"))
            if 0 <= (now-stamp).total_seconds() <= 30:
                recent_rows.append(row)
        except (KeyError, TypeError, AttributeError, ValueError):
            continue
    args=(data["mint"],liquidity,context["creator"],context.get("top_owners",[]))
    return (whale_tracker.summarize(rows,*args,now=now),
            whale_tracker.summarize(recent_rows,*args,now=now))


def known_trade_danger(sample,recent,liquidity):
    threshold=max(250,liquidity*.05)
    return (sample["creator_sell_usd"]>0 or recent["largest_sell"]>=threshold
            or recent["owner_sell_usd"]>=threshold)


def check_entry(data, *, clock=time.time, market_fetch=fetch_market,
                trade_fetch=whale_tracker.fetch_trades):
    context = data.get("entry_context")
    started=clock()
    phase="snapshot"
    try:
        first = snapshot_gate(context, clock())
        if first["status"] != "PASS":
            return first
        phase="market"
        market = market_fetch(data["mint"], data["pool"])
        market_received_at = clock()
        phase="market_analysis"
        observed = market_gate(context, market)
        if observed["status"] != "PASS":
            return observed
        phase="trades"
        trade_started=clock()
        rows = trade_fetch(data["pool"])
        now = datetime.fromtimestamp(clock(), timezone.utc)
        phase="trade_analysis"
        sample,recent=trade_observations(rows,data,market["liquidity"],now)
        decision=trades_gate(sample,recent,market["liquidity"])
        decision["diagnostics"]={"phase":phase,"elapsed_s":max(0,clock()-started),
            "trade_fetch_s":max(0,now.timestamp()-trade_started),
            "sample_rows":sample["rows_checked"],"recent_rows":recent["rows_checked"],
            "recent_unusable":recent["unusable"],"recent_flagged":recent["flagged"]}
        # Original decision is unchanged. Only explicitly temporary trade reasons
        # without known concurrent creator/whale risk qualify for recovery research.
        if (decision["reasons"] and decision["reasons"][0] in RECOVERY_REASONS
                and sample["creator_known"] and sample["top_owners_known"]
                and not known_trade_danger(sample,recent,market["liquidity"])):
            decision["recovery_eligible"]=True
        if decision["status"] == "PASS":
            decision["diagnostics"].update(market_liquidity=market["liquidity"],
                                           market_received_at=market_received_at)
            decision["limitations"] = ["Single-pool sample; pre-migration sales, linked funding and launch-time holder concentration unverified."]
        return decision
    except Exception as exc:
        decision=result("WAIT", DATA_RETRY_REASON)
        decision["diagnostics"]={"phase":phase,"error_type":type(exc).__name__,
                                 "elapsed_s":max(0,clock()-started)}
        if phase in ("market","trades") and scanner.transient_data_failure(exc):
            decision["diagnostics"]["temporary_provider_failure"]=True
            if isinstance(exc,scanner.ProviderCooldown):
                decision["diagnostics"]["provider_cooldown"]=True
            # The existing security snapshot must have passed; require known
            # holder addresses and never turn a temporary failure into a PASS.
            owners=context.get("top_owners")
            if isinstance(owners,list) and any(whale_tracker.address(owner) for owner in owners):
                decision.update(recovery_eligible=True,recovery_cohort="data_retry")
        return decision


def round_trip_gate(initial_usdc, exit_usdc, extra_cost):
    if exit_usdc - extra_cost < initial_usdc * (1 - MAX_ROUND_TRIP_LOSS):
        return result("AVOID", "Immediate return quote implies excessive round-trip loss")
    return result("PASS")
