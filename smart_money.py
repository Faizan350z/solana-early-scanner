"""Conservative, bounded historical SOL cash-flow samples. Not wallet-wide P&L."""
import json
import os
import re
import sys
import time
from urllib.parse import urlencode
from urllib.request import Request, urlopen

SOL = "So11111111111111111111111111111111111111112"
STABLE = {"EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"}
PUMP = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
JUP = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"
SYSTEM = "11111111111111111111111111111111"
TOKEN = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN22 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
SUPPORT = {"ComputeBudget111111111111111111111111111111",
           "ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL", TOKEN, TOKEN22}
ADDRESS = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
MAX_ROWS = 100
MAX_WALLETS = 2


class HistoryUnavailable(Exception):
    """Sanitized provider error. Never include the endpoint or API key."""
    def __init__(self, reason, code=None):
        self.reason = reason
        self.code = code
        super().__init__(reason)
DAYS = 30
MIN_CYCLES = 10


def fetch_history(wallet, cutoff, key=None):
    key = key or os.environ.get("HELIUS_API_KEY", "").strip()
    if not key or not ADDRESS.fullmatch(wallet):
        raise ValueError("Missing configured key or invalid address")
    params = [wallet, {"transactionDetails": "full", "encoding": "jsonParsed",
                       "maxSupportedTransactionVersion": 0, "sortOrder": "desc",
                       "limit": MAX_ROWS, "commitment": "finalized",
                       "filters": {"tokenAccounts": "balanceChanged",
                                   "blockTime": {"gte": cutoff - DAYS * 86400, "lt": cutoff}}}]
    req = Request("https://mainnet.helius-rpc.com/?" + urlencode({"api-key": key}),
                  data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTransactionsForAddress",
                                   "params": params}).encode(),
                  headers={"Content-Type": "application/json"}, method="POST")
    # Never log exception text or request URL: it contains the secret.
    with urlopen(req, timeout=5) as response:
        data = json.loads(response.read(12_000_001))
    if not isinstance(data, dict):
        raise HistoryUnavailable("invalid response")
    result = data.get("result")
    if not isinstance(result, dict) or not isinstance(result.get("data"), list):
        error = data.get("error") or {}
        code = error.get("code") if isinstance(error, dict) else None
        if not isinstance(code, int):
            code = None
        raise HistoryUnavailable("RPC response missing history", code)
    rows = result["data"]
    if len(rows) > MAX_ROWS:
        raise HistoryUnavailable("unexpected response row count")
    return rows, bool(result.get("paginationToken"))


def balances(meta, side, wallet):
    out = {}
    for item in meta[side + "TokenBalances"]:
        if not item.get("owner"):
            raise ValueError("Unknown token account owner")
        if item["owner"] == wallet:
            mint = item["mint"]
            raw = int(item["uiTokenAmount"]["amount"])
            if raw < 0:
                raise ValueError("Negative balance")
            out[mint] = out.get(mint, 0) + raw
    return out


def route_names(meta, program):
    # Attribute instruction log to the actually executing program.
    stack, found = [], set()
    for line in meta.get("logMessages") or []:
        match = re.fullmatch(r"Program (\S+) invoke \[\d+\]", line)
        if match:
            stack.append(match[1])
        elif re.fullmatch(r"Program \S+ (success|failed: .*)", line):
            if stack:
                stack.pop()
        elif stack and stack[-1] == program and line.startswith("Program log: Instruction: "):
            found.add(line.split(": ")[-1].lower())
    return found


def analyze_row(row, wallet):
    meta = row["meta"]
    msg = row["transaction"]["message"]
    pre, post = balances(meta, "pre", wallet), balances(meta, "post", wallet)
    changes = {m: (pre.get(m, 0), post.get(m, 0)) for m in pre.keys() | post.keys()
               if pre.get(m, 0) != post.get(m, 0)}
    keys = msg["accountKeys"]
    payer = bool(keys and keys[0].get("pubkey") == wallet and keys[0].get("signer") is True)
    if meta["err"] is not None:
        return changes, None, int(meta["fee"]) if payer else 0
    if not payer or sum(k.get("signer") is True for k in keys) != 1 or len(changes) != 1 or SOL in changes:
        return changes, None, 0
    mint, (before, after) = next(iter(changes.items()))
    if mint in STABLE:
        return changes, None, 0
    inst = msg["instructions"]
    programs = [i.get("programId") for i in inst]
    business = [p for p in programs if p not in SUPPORT | {SYSTEM}]
    if len(business) != 1 or business[0] not in {PUMP, JUP}:
        return changes, None, 0
    program = business[0]
    names = route_names(meta, program)
    buy = after > before
    allowed = ({"buy", "buyexactsolin", "buyv2", "buyexactquoteinv2"} if buy else {"sell", "sellv2"}) if program == PUMP else {
        "route", "sharedaccountsroute", "exactoutroute", "sharedaccountsexactoutroute",
        "routev2", "sharedaccountsroutev2", "exactoutroutev2"}
    if not names & allowed:
        return changes, None, 0
    # Do not count unrelated direct SOL transfers, token transfers or burns.
    # Allow explicit wrapping into a wallet-owned WSOL account initialized in this transaction.
    inner = [i for group in meta.get("innerInstructions") or [] for i in group.get("instructions", [])]
    wrapped = set()
    for i in inst + inner:
        p = i.get("parsed") or {}
        info = p.get("info") or {}
        if i.get("programId") in {TOKEN, TOKEN22} and p.get("type") in {"initializeAccount", "initializeAccount2", "initializeAccount3"}:
            if info.get("owner") == wallet and info.get("mint") == SOL:
                wrapped.add(info.get("account"))
    closable = set(wrapped)
    for side in ("preTokenBalances", "postTokenBalances"):
        for entry in meta[side]:
            if entry.get("owner") == wallet and entry.get("mint") in {mint, SOL}:
                index = entry.get("accountIndex")
                if isinstance(index, int) and 0 <= index < len(keys):
                    closable.add(keys[index]["pubkey"])
    for i in inst:
        p = i.get("parsed") or {}
        info = p.get("info") or {}
        if i.get("programId") == SYSTEM:
            if not (p.get("type") == "transfer" and info.get("source") == wallet and info.get("destination") in wrapped):
                return changes, None, 0
        if i.get("programId") in {TOKEN, TOKEN22}:
            if p.get("type") == "closeAccount":
                if info.get("account") not in closable or info.get("destination") != wallet:
                    return changes, None, 0
            elif p.get("type") != "syncNative":
                return changes, None, 0
    cash = int(meta["postBalances"][0]) - int(meta["preBalances"][0])
    # Includes network fees/tips paid in the swap transaction and net account rent.
    if (buy and cash >= 0) or (not buy and cash <= 0):
        return changes, None, 0
    return changes, (mint, before, after, cash), 0


def summarize(rows, wallet, cutoff, truncated=False, excluded_mint=None):
    cycles, active, invalid, seen = [], {}, set(), set()
    failed_fees = 0
    unreadable = 0
    accepted = 0
    unknown_exits = 0
    stamps = []
    # RPC ordering includes transactionIndex, so same-slot trades are ordered.
    try:
        ordered = sorted(rows, key=lambda x: (x["slot"], x["transactionIndex"]))
    except (KeyError, TypeError, ValueError):
        ordered = []
        unreadable = len(rows)
    for row in ordered:
        try:
            stamp = row["blockTime"]
            sig = row["transaction"]["signatures"][0]
            if not isinstance(stamp, int) or not cutoff - DAYS*86400 <= stamp < cutoff or sig in seen:
                raise ValueError("Invalid or duplicate history row")
            seen.add(sig)
            stamps.append(stamp)
            changes, trade, failed = analyze_row(row, wallet)
        except (KeyError, TypeError, ValueError, IndexError, AttributeError):
            invalid.update(active)
            active.clear()
            unreadable += 1
            continue
        failed_fees += failed
        for mint, (before, after) in changes.items():
            if mint == excluded_mint or mint == SOL or mint in STABLE:
                continue
            if trade is None or trade[0] != mint:
                if before > after:
                    unknown_exits += 1
                invalid.add(mint)
                active.pop(mint, None)
                continue
            accepted += 1
            cash = trade[3]
            if before == 0 and after > 0:
                # A zero opening balance gives a known cost basis for this cycle.
                invalid.discard(mint)
                active[mint] = (after, cash)
            elif mint in active and mint not in invalid and active[mint][0] == before:
                net = active[mint][1] + cash
                if after == 0:
                    cycles.append((mint, net))
                    del active[mint]
                else:
                    active[mint] = (after, net)
            else:
                active.pop(mint, None)
                invalid.add(mint)
                if before > after:
                    unknown_exits += 1
    wins = sum(net > 0 for _, net in cycles)
    gross_gain = sum(max(net, 0) for _, net in cycles)
    gross_loss = sum(max(-net, 0) for _, net in cycles) + failed_fees
    net = gross_gain - gross_loss
    count = len(cycles)
    distinct = len({m for m, _ in cycles})
    win_rate = wins / count if count else 0
    ratio = gross_gain / gross_loss if gross_loss else None
    coverage = count / max(1, count + unknown_exits + len(active) + len(invalid))
    # Conservative sample qualification, not a future prediction or wallet-wide claim.
    qualifies = (count >= MIN_CYCLES and distinct >= 5 and win_rate >= .6 and net > 0
                 and (ratio is None or ratio >= 1.5) and coverage >= .7 and unreadable == 0)
    return {"rows": len(rows), "accepted_swap_rows": accepted, "closed": count, "distinct": distinct,
            "win_rate": round(win_rate*100, 1), "net_sol": round(net/1e9, 9),
            "profit_factor": round(ratio, 2) if ratio is not None else None,
            "unknown_exits": unknown_exits, "open_cycles": len(active), "unreadable": unreadable,
            "coverage": round(coverage*100), "failed_fees_sol": failed_fees/1e9,
            "truncated": truncated, "first": min(stamps) if stamps else None,
            "last": max(stamps) if stamps else None, "qualifies": qualifies}


def verify(wallet, cutoff, excluded_mint=None):
    rows, truncated = fetch_history(wallet, cutoff)
    return summarize(rows, wallet, cutoff, truncated, excluded_mint)


def live_probe():
    # Read-only public sample, no credentials in output. Fail if actual endpoint is inaccessible.
    wallet = "7ySvKzia73EC13G6hS1P81HZDcCpfxB23RFDUi4mthD"
    try:
        result = verify(wallet, int(time.time()))
    except Exception as exc:
        print("Helius live probe failed:", type(exc).__name__, getattr(exc, "code", ""))
        return 1
    print("Helius live probe:", json.dumps(result))
    if not result["rows"] or result["unreadable"]:
        print("No usable live history schema verified.")
        return 1
    # Check current observed trading wallets for real parser coverage as well.
    # A lack of closed cycles is a legitimate outcome; never manufacture evidence.
    try:
        import scanner
        import whale_tracker
        from datetime import datetime
        payload = scanner.get_json(f"{scanner.GT}/networks/solana/new_pools?include=base_token&page=1")
        pools = sorted(payload["data"], key=lambda p: p.get("attributes", {}).get("transactions", {}).get("m5", {}).get("buys") or 0, reverse=True)
        for pool in pools[:1]:
            mint = scanner.included_token_address(pool)
            rows = whale_tracker.fetch_trades(pool["id"].removeprefix("solana_"))
            if not rows:
                continue
            latest = max(datetime.fromisoformat(r["attributes"]["block_timestamp"].replace("Z", "+00:00")) for r in rows)
            sample = whale_tracker.summarize(rows, mint, pool["attributes"].get("reserve_in_usd"), now=latest)
            for candidate in sample["wallet_candidates"][:2]:
                try:
                    trial = verify(candidate["wallet"], int(time.time()))
                    print("Live observed-wallet sample:", json.dumps(trial))
                except Exception as exc:
                    print("Observed-wallet history unavailable:", type(exc).__name__,
                          getattr(exc, "code", None), exc.reason if isinstance(exc, HistoryUnavailable) else "")
                    # Don't stop testing a second candidate for wallet-specific failures.
                    if getattr(exc, "code", None) in (401, 403, 429, -32005):
                        break
    except Exception as exc:
        print("Optional live observed-wallet probe unavailable:", type(exc).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(live_probe())
