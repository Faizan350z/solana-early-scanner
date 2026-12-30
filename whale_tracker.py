"""Bounded public pool-trade observations; no unverified profitability labels."""
import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import scanner
import smart_money
import momentum

WINDOW_MINUTES = 5
MIN_LARGE_USD = 500
LIQUIDITY_FRACTION = 0.02
MAX_ROWS = 300
ADDRESS = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def address(value):
    return value if isinstance(value, str) and ADDRESS.fullmatch(value) else None


def amount(value):
    try:
        number = float(value)
        return number if math.isfinite(number) and number > 0 else None
    except (ValueError, TypeError, OverflowError):
        return None


def fetch_trades(pool):
    if not address(pool):
        raise ValueError("Invalid pool address")
    req = Request(f"{scanner.GT}/networks/solana/pools/{pool}/trades",
                  headers={"Accept": "application/json;version=20230203",
                           "User-Agent": "SolanaEarlyScanner/1.0"})
    payload = scanner.public_data_json(req,timeout=6,opener=urlopen)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError("Trade data unavailable")
    return payload["data"]


def summarize(rows, mint, liquidity, creator=None, top_owners=(), watchlist=(), now=None):
    now = now or datetime.now(timezone.utc)
    lower = now - timedelta(minutes=WINDOW_MINUTES)
    threshold = max(MIN_LARGE_USD, (amount(liquidity) or 0) * LIQUIDITY_FRACTION)
    result = {"large_threshold": threshold, "rows_received": len(rows),
              "rows_checked": 0, "unusable": 0, "flagged": 0, "without_sender": 0,
              "buy_usd": 0.0, "sell_usd": 0.0, "large_buys": 0, "large_sells": 0,
              "largest_buy": 0.0, "largest_sell": 0.0,
              "creator_buy_usd": 0.0, "creator_sell_usd": 0.0,
              "owner_buy_usd": 0.0, "owner_sell_usd": 0.0,
              "watch_buy_usd": 0.0, "watch_sell_usd": 0.0}
    owners = set(filter(address, top_owners))
    watched = set(filter(address, watchlist))
    creator = address(creator)
    buyers, sellers, buy_txs, seen = set(), set(), {}, set()
    candidates = {}
    for row in rows[:MAX_ROWS]:
        if not isinstance(row, dict) or not isinstance(row.get("attributes"), dict):
            result["unusable"] += 1
            continue
        a = row["attributes"]
        try:
            stamp = datetime.fromisoformat(a["block_timestamp"].replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                raise ValueError("Missing timezone")
        except (KeyError, TypeError, AttributeError, ValueError):
            result["unusable"] += 1
            continue
        if not lower <= stamp <= now:
            continue
        if a.get("is_anomalous") is True:
            result["flagged"] += 1
            continue
        from_mint, to_mint = a.get("from_token_address"), a.get("to_token_address")
        usd = amount(a.get("volume_in_usd"))
        if from_mint == mint and to_mint != mint and address(to_mint):
            side = "sell"
        elif to_mint == mint and from_mint != mint and address(from_mint):
            side = "buy"
        else:
            result["unusable"] += 1
            continue
        tx = a.get("tx_hash")
        key = row.get("id") or (str(tx), stamp.isoformat(), side,
                                str(a.get("tx_from_address")), str(a.get("volume_in_usd")))
        if not usd or not isinstance(key, (str, tuple)):
            result["unusable"] += 1
            continue
        if key in seen:
            continue
        seen.add(key)
        result["rows_checked"] += 1
        result[f"{side}_usd"] += usd
        result[f"largest_{side}"] = max(result[f"largest_{side}"], usd)
        if usd >= threshold:
            result["large_buys" if side == "buy" else "large_sells"] += 1
        sender = address(a.get("tx_from_address"))
        if not sender:
            result["without_sender"] += 1
            continue
        (buyers if side == "buy" else sellers).add(sender)
        if side == "buy" and isinstance(tx, str) and tx:
            buy_txs.setdefault(sender, set()).add(tx)
        if sender != creator:
            candidate = candidates.setdefault(sender, {"wallet": sender, "buy_usd": 0.0,
                                                         "sell_usd": 0.0, "cutoff": int(stamp.timestamp())})
            candidate[f"{side}_usd"] += usd
            candidate["cutoff"] = min(candidate["cutoff"], int(stamp.timestamp()))
        if sender == creator:
            result[f"creator_{side}_usd"] += usd
        if sender in owners:
            result[f"owner_{side}_usd"] += usd
        if sender in watched:
            result[f"watch_{side}_usd"] += usd
    result.update(unique_buyers=len(buyers), unique_sellers=len(sellers),
                  repeated_buyers=sum(len(txs) >= 2 for txs in buy_txs.values()),
                  creator_known=bool(creator), top_owners_known=len(owners),
                  watchlist_size=len(watched))
    # Select the largest sampled buyer and seller (excluding the reported creator).
    selected = []
    for side in ("buy", "sell"):
        ranked = sorted(candidates.values(), key=lambda c: (-c[f"{side}_usd"], c["wallet"]))
        for candidate in ranked:
            if candidate[f"{side}_usd"] > 0 and candidate not in selected:
                selected.append(candidate)
                break
    result["wallet_candidates"] = selected
    return result


def enrich_profitability(result, mint, budget):
    result["wallet_history"] = []
    if not os.environ.get("HELIUS_API_KEY", "").strip():
        result["wallet_history_status"] = "Helius key unavailable"
        return budget
    for candidate in result.get("wallet_candidates", []):
        if budget <= 0:
            break
        budget -= 1
        try:
            report = smart_money.verify(candidate["wallet"], candidate["cutoff"], excluded_mint=mint)
        except Exception as exc:
            print(f"Helius wallet check unavailable: {type(exc).__name__}; "
                  f"code={getattr(exc, 'code', None)}")
            result["wallet_history_status"] = "API unavailable or rate limited"
            # Only wallet-specific RPC errors may consume the remaining bounded attempt.
            if isinstance(exc, smart_money.HistoryUnavailable) and exc.code not in (401, 403, 429, -32005):
                continue
            return 0
        result["wallet_history"].append({**candidate, **report})
    result["wallet_history_status"] = "Bounded historical sample" if result["wallet_history"] else "No candidates or per-run limit"
    return budget


def format_report(mint, pool, result):
    lines = ["🐋 LARGE-TRADE ACTIVITY — follow-up", f"CA: {mint}",
             f"https://www.geckoterminal.com/solana/pools/{pool}"]
    if result is None:
        return "\n".join(lines + ["Trade data unavailable; large-trade activity unknown.",
                                  "Not a buy signal."])
    r = result
    money = scanner.fmt_usd
    lines.append(f"Last {WINDOW_MINUTES}m: {r['rows_checked']} usable trade rows; sample only.")
    if r["rows_checked"]:
        lines.extend([
            f"Buy/sell volume: {money(r['buy_usd'])} / {money(r['sell_usd'])}",
            f"Large trade threshold: {money(r['large_threshold'])}",
            f"Large buys/sells: {r['large_buys']} / {r['large_sells']}",
            f"Largest buy/sell: {money(r['largest_buy'])} / {money(r['largest_sell'])}",
            f"Known unique buy/sell senders: {r['unique_buyers']} / {r['unique_sellers']}",
            f"Senders with 2+ distinct buy transactions: {r['repeated_buyers']}",
            (f"Matches to {r['top_owners_known']} reported top-holder owners: buys "
             + money(r['owner_buy_usd']) + ", sells " + money(r['owner_sell_usd']))
            if r['top_owners_known'] else "Top-holder owner matches: unavailable",
            (f"Configured watchlist ({r['watchlist_size']} addresses): buys "
             + money(r['watch_buy_usd']) + ", sells " + money(r['watch_sell_usd']))
            if r['watchlist_size'] else "Smart-money watchlist: not configured",
        ])
    else:
        lines.append("No usable trades in this sample; activity unknown.")
    if r["unusable"] or r["flagged"] or r["without_sender"]:
        lines.append(f"Unusable/flagged/missing sender rows: {r['unusable']}/{r['flagged']}/{r['without_sender']}")
    lines.extend(["Large trades do not prove whale wealth or profitable smart money.",
                  "Single-pool sample, not complete wallet or insider history. Not a buy signal."])
    return "\n".join(lines)


def record_creator_market(item, result):
    # Share creator-specific market observations with the developer step;
    # never include them in the scanner's Telegram report.
    if not result or not result["rows_checked"]:
        return
    path = scanner.DEVELOPER_QUEUE
    if not path.exists():
        return
    queue = json.loads(path.read_text())
    changed = False
    for record in queue:
        if record["mint"] == item["mint"] and record.get("pool", item.get("pool")) == item.get("pool"):
            record["trade_sample"] = result
            if result["creator_known"] and record.get("creator") == item.get("creator"):
                record["creator_market"] = {"buy_usd": result["creator_buy_usd"],
                                            "sell_usd": result["creator_sell_usd"],
                                            "rows_checked": result["rows_checked"]}
            changed = True
    if changed:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(queue))
        tmp.replace(path)


def main():
    path = scanner.whale_queue_path()
    if not path.exists():
        print("No large-trade follow-ups queued.")
        return
    watchlist = re.split(r"[\s,]+", os.environ.get("SMART_MONEY_WALLETS", ""))
    queue = json.loads(path.read_text())
    rate_limited = False
    wallet_budget = smart_money.MAX_WALLETS
    for item in queue[:scanner.MAX_WHALE_POOLS]:
        result = None
        if not rate_limited:
            try:
                rows = fetch_trades(item["pool"])
                sampled_at=datetime.now(timezone.utc)
                result = summarize(rows, item["mint"], item["liquidity"],
                                   item.get("creator"), item.get("top_owners", []), watchlist,now=sampled_at)
                if os.environ.get("EARLY_DISCOVERY_ENABLED", "").lower() == "true":
                    try:
                        result["momentum"] = momentum.summarize(rows,item["mint"],now=sampled_at)
                    except Exception as exc:
                        print(f"Momentum sample unavailable: {type(exc).__name__}",flush=True)
                print(f"Trade API returned {len(rows)} rows; usable recent rows: {result['rows_checked']}.")
            except scanner.ProviderCooldown as exc:
                rate_limited = True
                print(f"Trade API cooling down; unavailable: {exc}")
            except HTTPError as exc:
                rate_limited = exc.code == 429
                print(f"Trade API HTTP {exc.code}; unavailable.")
            except Exception as exc:
                print(f"Trade lookup unavailable: {type(exc).__name__}")
        if result and result["rows_checked"]:
            wallet_budget = enrich_profitability(result, item["mint"], wallet_budget)
        try:
            record_creator_market(item, result)
        except Exception as exc:
            print(f"Creator market handoff unavailable: {type(exc).__name__}")
        # Silent enrichment: the dedicated developer bot sends the combined report.
        print("Large-trade enrichment complete; no separate Telegram alert.")


if __name__ == "__main__":
    main()

