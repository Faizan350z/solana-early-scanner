import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError

GT = "https://api.geckoterminal.com/api/v2"
DEX = "https://api.dexscreener.com"
STATE = Path("scanner_state.json")

MAX_AGE_SECONDS = 120
MIN_LIQUIDITY_USD = 10_000
MIN_M5_BUYS = 10
MIN_M5_VOLUME_USD = 500
BUY_SELL_RATIO = 1.2
MAX_ALERTS_PER_RUN = 5

def get_json(url):
    req = Request(url, headers={
        "User-Agent": "SolanaEarlyScanner/1.0",
        "Accept": "application/json"
    })
    with urlopen(req, timeout=18) as response:
        return json.loads(response.read().decode("utf-8"))

def send_telegram(message):
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        print("Telegram secrets are not configured; printing alerts only.")
        print(message)
        return
    from urllib.parse import urlencode
    payload = urlencode({"chat_id": chat_id, "text": message, "disable_web_page_preview": "true"}).encode()
    req = Request(
        f"https://api.telegram.org/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        method="POST"
    )
    with urlopen(req, timeout=15) as response:
        result = json.loads(response.read().decode("utf-8"))
        if not result.get("ok"):
            raise RuntimeError("Telegram rejected the alert. Check the bot token and chat ID.")

def load_state():
    try:
        return set(json.loads(STATE.read_text()).get("sent", []))
    except Exception:
        return set()

def save_state(sent):
    # Keep a bounded recent history so the state file stays small.
    STATE.write_text(json.dumps({"sent": list(sent)[-1500:]}, indent=2))

def included_token_address(pool):
    rel = (pool.get("relationships") or {}).get("base_token") or {}
    data = rel.get("data") or {}
    token_id = data.get("id", "")
    return token_id.removeprefix("solana_")

def dexscreener_pair(token_address):
    data = get_json(f"{DEX}/token-pairs/v1/solana/{token_address}")
    if not isinstance(data, list) or not data:
        return None
    pairs = [p for p in data if p.get("chainId") == "solana"]
    if not pairs:
        return None
    return max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))

def fmt_usd(value):
    try:
        return f"${float(value):,.0f}"
    except Exception:
        return "unknown"

def main():
    now = datetime.now(timezone.utc)
    sent = load_state()
    try:
        payload = get_json(f"{GT}/networks/solana/new_pools?include=base_token&page=1")
    except Exception as exc:
        print(f"Could not fetch GeckoTerminal new pools: {exc}")
        sys.exit(1)

    pools = payload.get("data", [])
    candidates = []
    for pool in pools:
        attrs = pool.get("attributes") or {}
        mint = included_token_address(pool)
        created = attrs.get("pool_created_at")
        if not mint or not created:
            continue
        try:
            created_dt = datetime.fromisoformat(created.replace("Z", "+00:00"))
            age = (now - created_dt).total_seconds()
        except Exception:
            continue
        if age < 0 or age > MAX_AGE_SECONDS:
            continue

        try:
            pair = dexscreener_pair(mint)
            time.sleep(0.25)  # be gentle with public APIs
        except Exception as exc:
            print(f"Pair lookup failed for {mint}: {exc}")
            continue
        if not pair:
            continue

        liq = float((pair.get("liquidity") or {}).get("usd") or 0)
        txns = (pair.get("txns") or {}).get("m5") or {}
        buys = int(txns.get("buys") or 0)
        sells = int(txns.get("sells") or 0)
        volume = float((pair.get("volume") or {}).get("m5") or 0)
        ratio = buys / max(sells, 1)

        # Strict discovery screen. Passing this is NOT a safety clearance.
        if liq < MIN_LIQUIDITY_USD:
            continue
        if buys < MIN_M5_BUYS or volume < MIN_M5_VOLUME_USD or ratio < BUY_SELL_RATIO:
            continue

        pair_created = pair.get("pairCreatedAt")
        if pair_created:
            pair_age = (now.timestamp() - (float(pair_created) / 1000)) 
            if pair_age < 0 or pair_age > MAX_AGE_SECONDS:
                continue

        key = f"{mint}:{pair.get('pairAddress', '')}"
        if key in sent:
            continue

        base = pair.get("baseToken") or {}
        name = base.get("name") or attrs.get("name") or "Unknown"
        symbol = base.get("symbol") or "?"
        price = pair.get("priceUsd") or "unknown"
        dex_url = pair.get("url") or f"https://dexscreener.com/solana/{pair.get('pairAddress','')}"
        rug_url = f"https://rugcheck.xyz/tokens/{mint}"
        solscan_url = f"https://solscan.io/token/{mint}"

        message = (
            "🔎 SOLANA NEW-POOL WATCHLIST\n"
            "NOT a buy signal — manual checks required\n\n"
            f"Token: {name} ({symbol})\n"
            f"Age: {int(age)} seconds\n"
            f"Liquidity: {fmt_usd(liq)}\n"
            f"5m buys/sells: {buys}/{sells} (ratio {ratio:.2f})\n"
            f"5m volume: {fmt_usd(volume)}\n"
            f"Price: ${price}\n\n"
            "Before considering a trade, independently check:\n"
            "• RugCheck: mint/freeze authority, risks, holder concentration\n"
            "• LP liquidity lock/burn and creator allocation\n"
            "• Top holders and linked/funded wallets\n"
            "• Whether volume/buyers look organic\n\n"
            f"DexScreener: {dex_url}\n"
            f"RugCheck: {rug_url}\n"
            f"Solscan: {solscan_url}\n\n"
            "Never connect your wallet to a scanner or share your seed phrase."
        )
        candidates.append((liq, key, message))

    candidates.sort(reverse=True, key=lambda x: x[0])
    for _, key, message in candidates[:MAX_ALERTS_PER_RUN]:
        send_telegram(message)
        sent.add(key)
    save_state(sent)
    print(f"Scanned {len(pools)} newest pools; sent {min(len(candidates), MAX_ALERTS_PER_RUN)} watchlist alert(s).")

if __name__ == "__main__":

    send_telegram("✅ TEST: Solana scanner Telegram notifications are working!")

    main()
