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
DEVELOPER_QUEUE = Path("developer_queue.json")
MAX_DEVELOPER_WALLETS = 2
MAX_WHALE_POOLS = 2


def whale_queue_path():
    return STATE.with_name("whale_queue.json")

MAX_AGE_SECONDS = 600
MIN_LIQUIDITY_USD = 5_000
MIN_M5_BUYS = 5
MIN_M5_VOLUME_USD = 250
BUY_SELL_RATIO = 1.2
MAX_ALERTS_PER_RUN = 5

def get_json(url):
    req = Request(url, headers={
        "User-Agent": "SolanaEarlyScanner/1.0",
        "Accept": "application/json"
    })
    with urlopen(req, timeout=18) as response:
        return json.loads(response.read().decode("utf-8"))

def send_telegram(message, *, token=None, chat_id=None):
    token = (os.environ.get("TELEGRAM_BOT_TOKEN", "") if token is None else token).strip()
    chat_id = (os.environ.get("TELEGRAM_CHAT_ID", "") if chat_id is None else chat_id).strip()

    if not token or not chat_id:
        print("Telegram secrets are not configured; printing alerts only.")
        print(message)
        return

    from urllib.parse import urlencode

    payload = urlencode({
        "chat_id": chat_id,
        "text": message,
        "disable_web_page_preview": "true"
    }).encode()

    for attempt in range(3):
        try:
            req = Request(
                f"https://api.telegram.org/bot{token}/sendMessage",
                data=payload,
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST"
            )

            with urlopen(req, timeout=20) as response:
                result = json.loads(response.read().decode("utf-8"))

                if not result.get("ok"):
                    raise RuntimeError("Telegram rejected the alert.")

                print("Telegram alert sent successfully.")
                return

        except Exception as exc:
            print(f"Telegram attempt {attempt + 1}/3 failed: {type(exc).__name__}")

            if attempt == 2:
                raise

            time.sleep(2 * (attempt + 1))

def rugcheck_report(mint):
    url = f"https://api.rugcheck.xyz/v1/tokens/{mint}/report"

    try:
        report = get_json(url)

        if not isinstance(report, dict) or not isinstance(report.get("token"), dict):
            return {"available": False}

        token = report["token"]

        return {
            "available": True,
            "score": report.get("score_normalised"),
            "mint_authority_known": "mintAuthority" in token,
            "freeze_authority_known": "freezeAuthority" in token,
            "mint_authority": token.get("mintAuthority"),
            "freeze_authority": token.get("freezeAuthority"),
            "risks": report.get("risks") or [],
            "top_holders": report.get("topHolders") or [],
            "top10_holder_pct": sum(
                float(holder.get("pct") or 0)
                for holder in (report.get("topHolders") or [])[:10]
                if isinstance(holder, dict)
            ),
            "insider_networks": report.get("insiderNetworks") or [],
            "graph_insiders_detected": report.get("graphInsidersDetected"),
            "creator_tokens": report.get("creatorTokens"),
            "creator": report.get("creator"),
            "creator_balance": report.get("creatorBalance"),
            "total_holders": report.get("totalHolders"),
            "total_lp_providers": report.get("totalLPProviders"),
            "total_market_liquidity": report.get("totalMarketLiquidity"),
            "markets": report.get("markets") or [],
            "lp_locked_pct": report.get("lpLockedPct"),
            "token_decimals": token.get("decimals")
        }

    except Exception as exc:
        print(f"RugCheck unavailable for {mint}: {exc}")
        return {"available": False}


def format_rugcheck(mint, check=None):
    if check is None:
        check = rugcheck_report(mint)

    if not check["available"]:
        return "🛡️ RUGCHECK: NOT CHECKED (report unavailable)"

    lines = ["🛡️ RUGCHECK SECURITY CHECK"]

    def number(value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return None

    score = check.get("score")
    if score is not None:
        lines.append(f"RugCheck risk score: {score}/100")

    mint_known = check.get("mint_authority_known")
    freeze_known = check.get("freeze_authority_known")

    mint_active = check.get("mint_authority") is not None
    freeze_active = check.get("freeze_authority") is not None

    if mint_known:
        mint_status = "ACTIVE ⚠️" if mint_active else "REVOKED"
    else:
        mint_status = "UNKNOWN"
    lines.append(f"Mint authority: {mint_status}")

    if freeze_known:
        freeze_status = "ACTIVE ⚠️" if freeze_active else "REVOKED"
    else:
        freeze_status = "UNKNOWN"
    lines.append(f"Freeze authority: {freeze_status}")

    # Top 10 holder concentration
    top10 = number(check.get("top10_holder_pct"))

    if top10 is not None:
        lines.append(f"Top 10 holder concentration: {top10:.2f}%")
    else:
        lines.append("Top 10 holder concentration: UNKNOWN")

    # Insider detection
    insider_count = number(check.get("graph_insiders_detected"))
    networks = check.get("insider_networks") or []

    if insider_count is not None:
        insider_count = int(insider_count)
        lines.append(f"Insider wallets detected: {insider_count}")
    elif networks:
        lines.append(f"Insider networks detected: {len(networks)}")
        insider_count = len(networks)
    else:
        lines.append("Insider wallet data: UNKNOWN")

    # LP lock percentage
    lp_locked = number(check.get("lp_locked_pct"))

    if lp_locked is None:
        market_pcts = []

        for market in check.get("markets") or []:
            if not isinstance(market, dict):
                continue

            lp = market.get("lp") or {}
            if isinstance(lp, dict):
                pct = number(lp.get("lpLockedPct"))
                if pct is not None:
                    market_pcts.append(pct)

        if market_pcts:
            lp_locked = min(market_pcts)

    if lp_locked is not None:
        lines.append(f"LP locked: {lp_locked:.2f}%")
    else:
        lines.append("LP lock percentage: UNKNOWN")

    # Reported RugCheck risks
    risks = check.get("risks") or []
    has_danger = False
    has_warning = False

    if risks:
        lines.append("Reported risks:")

        for risk in risks[:5]:
            if isinstance(risk, dict):
                name = risk.get("name") or "Unnamed risk"
                level = str(risk.get("level") or "unknown").lower()

                if level in ("danger", "critical", "high"):
                    has_danger = True

                if level in ("warn", "warning", "medium"):
                    has_warning = True

                lines.append(f"• {name} ({level})")
    else:
        lines.append("No risk flags returned by RugCheck.")

    # Conservative classification
    high_risk = (
        has_danger
        or (mint_known and mint_active)
        or (freeze_known and freeze_active)
        or (insider_count is not None and insider_count > 0)
        or (top10 is not None and top10 > 70)
        or (lp_locked is not None and lp_locked < 50)
    )

    all_checks_available = (
        mint_known
        and freeze_known
        and insider_count is not None
        and top10 is not None
        and lp_locked is not None
    )

    if high_risk:
        classification = "HIGH RISK ⚠️"
    elif (
        all_checks_available
        and not has_warning
        and not risks
        and not mint_active
        and not freeze_active
        and insider_count == 0
        and top10 <= 50
        and lp_locked >= 90
    ):
        classification = "LOWER REPORTED RISK"
    else:
        classification = "MEDIUM RISK / INCOMPLETE DATA"

    lines.append("")
    lines.append(f"🚦 CLASSIFICATION: {classification}")
    lines.append("Based only on available RugCheck data. Not a safety guarantee.")

    return "\n".join(lines)
    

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

def dexscreener_pair(token_address, pool_id):
    data = get_json(f"{DEX}/token-pairs/v1/solana/{token_address}")
    if not isinstance(data, list) or not data:
        return None

    pairs = [p for p in data if p.get("chainId") == "solana"]
    if not pairs:
        return None

    pool_address = pool_id.removeprefix("solana_")

    matching = [
        p for p in pairs
        if p.get("pairAddress", "").lower() == pool_address.lower()
    ]

    if not matching:
        print(f"POOL MISMATCH: mint={token_address} | pool={pool_id} | pairs={[(p.get('pairAddress'), (p.get('baseToken') or {}).get('address'), (p.get('quoteToken') or {}).get('address'), p.get('pairCreatedAt')) for p in pairs[:5]]}")
        return None

    return matching[0]

def fmt_usd(value):
    try:
        return f"${float(value):,.0f}"
    except Exception:
        return "unknown"

def calculate_score(liq, buys, volume, ratio, age):
    liquidity_score = min(25, (liq / 20000) * 25)
    buys_score = min(25, (buys / 25) * 25)
    volume_score = min(20, (volume / 1000) * 20)
    ratio_score = min(20, (ratio / 2.5) * 20)
    age_score = max(0, 10 * (1 - age / 600))

    total = round(
        liquidity_score
        + buys_score
        + volume_score
        + ratio_score
        + age_score
    )

    return total
    
def main():
    # Queue is run-local, never restored from the alert history cache.
    DEVELOPER_QUEUE.unlink(missing_ok=True)
    whale_queue_path().unlink(missing_ok=True)
    if os.environ.get("RUGCHECK_TEST_MODE") == "true":
        test_mint = "6jXqxdoM6eprZDTq25DaqRftB5bL2XxmLa4ru3p2BAGS"

        message = (
            "🧪 RUGCHECK TEST ALERT\n"
            "This is a test, not a buy signal.\n\n"
            f"CA: {test_mint}\n\n"
            f"{format_rugcheck(test_mint)}"
        )

        send_telegram(message)
        print("RugCheck test completed.")
        return

    now = datetime.now(timezone.utc)
    sent = load_state()
    try:
        payload = get_json(f"{GT}/networks/solana/new_pools?include=base_token&page=1")
    except Exception as exc:
        print(f"Could not fetch GeckoTerminal new pools: {exc}")
        sys.exit(1)

    pools = payload.get("data", [])
    candidates = []
    included_by_id = {
        item.get("id"): item.get("attributes", {})
        for item in payload.get("included", [])
    }

    for pool in pools:
        pool_id = pool.get("id", "")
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

        liq = float(attrs.get("reserve_in_usd") or 0)

        txns = (attrs.get("transactions") or {}).get("m5") or {}
        buys = int(txns.get("buys") or 0)
        sells = int(txns.get("sells") or 0)

        volume = float(
            (attrs.get("volume_usd") or {}).get("m5") or 0
        )

        ratio = buys / max(sells, 1)
        score = calculate_score(liq, buys, volume, ratio, age)

        if liq < MIN_LIQUIDITY_USD:
            continue

        if buys < MIN_M5_BUYS or volume < MIN_M5_VOLUME_USD or ratio < BUY_SELL_RATIO:
            continue

        key = f"{mint}:{pool_id}"
        if key in sent:
            continue

        base_id = (
            (pool.get("relationships") or {})
            .get("base_token", {})
            .get("data", {})
            .get("id")
        )

        base = included_by_id.get(base_id, {})

        name = base.get("name") or "Unknown"
        symbol = base.get("symbol") or "?"
        price = attrs.get("base_token_price_usd") or "unknown"

        pool_address = attrs.get("address") or pool_id.removeprefix("solana_")
        dex_url = f"https://www.geckoterminal.com/solana/pools/{pool_address}"

        rug_url = f"https://rugcheck.xyz/tokens/{mint}"
        solscan_url = f"https://solscan.io/token/{mint}"
        fomo_url = f"https://fomo.family/coin?address={mint}&chainId=1399811149&r=FaizanDxb&source=share_link"

        check = rugcheck_report(mint)
        rugcheck_text = format_rugcheck(mint, check)
        creator = check.get("creator") if check.get("available") else None
        if not isinstance(creator, str) or not creator.strip():
            creator = None
        
        message = (
            "🔎 SOLANA NEW-POOL WATCHLIST\n"
            "NOT a buy signal — manual checks required\n\n"
            f"Token: {name} ({symbol})\n"
            f"CA: {mint}\n"
            f"⭐ EARLY TOKEN SCORE: {score}/100\n"
            f"🚀 OPEN IN FOMO:\n{fomo_url}\n\n"
            f"Age: {int(age)} seconds\n"
            f"Liquidity: {fmt_usd(liq)}\n"
            f"5m buys/sells: {buys}/{sells} (ratio {ratio:.2f})\n"
            f"5m volume: {fmt_usd(volume)}\n"
            f"Price: ${price}\n\n"
            f"{rugcheck_text}\n\n"
            "Before considering a trade, independently check:\n"
            "• RugCheck: mint/freeze authority, risks, holder concentration\n"
            "• LP liquidity lock/burn and creator allocation\n"
            "• Top holders and linked/funded wallets\n"
            "• Whether volume/buyers look organic\n\n"
            f"GeckoTerminal: {dex_url}\n"
            f"RugCheck: {rug_url}\n"
            f"Solscan: {solscan_url}\n\n"
            "Never connect your wallet to a scanner or share your seed phrase."
        )

        top_owners = [
            h["owner"] for h in (check.get("top_holders") or [])[:10]
            if isinstance(h, dict) and isinstance(h.get("owner"), str)
        ]
        candidates.append((score, liq, key, message, mint, creator, pool_address, top_owners))

    candidates.sort(reverse=True, key=lambda x: (x[0], x[1]))
    developer_queue = []
    whale_queue = []
    developer_enabled = os.environ.get("DEV_TELEGRAM_ENABLED", "").lower() == "true"
    selected_wallets = set()
    for _, liq, key, message, mint, creator, pool_address, top_owners in candidates[:MAX_ALERTS_PER_RUN]:
        if not creator:
            status = "Creator unknown — developer history not checked."
        elif not developer_enabled:
            status = f"Creator (RugCheck): {creator}\nSeparate developer bot not configured — history not checked."
        elif creator in selected_wallets or len(selected_wallets) < MAX_DEVELOPER_WALLETS:
            status = f"Creator (RugCheck): {creator}\nLimited history follow-up queued for the separate developer bot."
            selected_wallets.add(creator)
        else:
            status = f"Creator (RugCheck): {creator}\nDeveloper history not checked — per-run limit."
        whale_status = ("Large-trade follow-up queued." if len(whale_queue) < MAX_WHALE_POOLS
                        else "Large-trade follow-up skipped — per-run limit.")
        send_telegram(f"{message}\n\n👤 DEVELOPER: {status}\n🐋 {whale_status}")
        if len(whale_queue) < MAX_WHALE_POOLS:
            whale_queue.append({"mint": mint, "pool": pool_address, "liquidity": liq,
                                "creator": creator, "top_owners": top_owners})
        sent.add(key)
        if creator in selected_wallets:
            developer_queue.append({"mint": mint, "creator": creator})

    save_state(sent)
    # All primary alerts and their state are saved before the separate RPC step.
    if developer_queue:
        DEVELOPER_QUEUE.write_text(json.dumps(developer_queue))
    if whale_queue:
        whale_queue_path().write_text(json.dumps(whale_queue))
    
    print(f"Scanned {len(pools)} newest pools; sent {min(len(candidates), MAX_ALERTS_PER_RUN)} watchlist alert(s).")

if __name__ == "__main__":

    main()
