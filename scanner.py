import json
import os
import sys
import sqlite3
import tempfile
from contextlib import closing
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from profit_potential import holder_pct, security_snapshot, score_potential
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
MIN_PROFIT_POTENTIAL = 5.0
MIN_POTENTIAL_COVERAGE = 90
RUGCHECK_WORKERS = 3

# Shared across discovery, enrichment subprocesses and the paper worker in
# one container. This is request pacing only, never a cached market observation.
PUBLIC_DATA_HOSTS = {"api.geckoterminal.com", "api.dexscreener.com"}
COOLDOWN_DB = Path(tempfile.gettempdir()) / "solana-scanner-public-cooldown-v1.sqlite3"


class ProviderCooldown(RuntimeError):
    def __init__(self, host, seconds):
        self.seconds = seconds
        super().__init__(f"{host} rate-limit cooldown ({seconds:.0f}s remaining)")


def transient_data_failure(exc):
    """Only explicit transport/upstream failures; malformed data stays blocked."""
    if isinstance(exc, ProviderCooldown):
        return True
    if isinstance(exc, HTTPError):
        return exc.code in (408, 429) or 500 <= exc.code <= 599
    if isinstance(exc, URLError):
        # urllib wraps network errors; certificate/credential failures are not
        # temporary candidate failures. Don't admit arbitrary parsing errors.
        from ssl import SSLError
        return isinstance(exc.reason, OSError) and not isinstance(exc.reason, SSLError)
    return isinstance(exc, (TimeoutError, ConnectionError))


def retry_after_seconds(headers, now):
    value = headers.get("Retry-After") if headers else None
    if value:
        try:
            return max(30, float(int(value)))
        except OverflowError:
            return 7*86400
        except (ValueError, TypeError):
            try:
                return max(30, parsedate_to_datetime(value).timestamp() - now)
            except (ValueError, TypeError, OverflowError, AttributeError):
                pass
    return 30


def public_cooldown(host, *, until=None, now=None):
    """Atomic max expiry, so overlapping responses cannot shorten a cooldown."""
    now = time.time() if now is None else now
    try:
        with closing(sqlite3.connect(str(COOLDOWN_DB), timeout=.25)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS provider_cooldown (host TEXT PRIMARY KEY, until REAL NOT NULL)")
            if until is not None:
                db.execute("INSERT INTO provider_cooldown VALUES (?,?) ON CONFLICT(host) "
                           "DO UPDATE SET until=max(provider_cooldown.until,excluded.until)", (host,until))
            row = db.execute("SELECT until FROM provider_cooldown WHERE host=?", (host,)).fetchone()
            return max(0, row[0]-now) if row else 0
    except (OSError, sqlite3.Error):
        # Fail closed for these public-data requests, not for unrelated providers.
        raise ProviderCooldown(host,30) from None


def public_data_json(req, *, timeout, opener=None, max_bytes=None):
    host = urlsplit(req.full_url).hostname
    opener = opener or urlopen
    if host in PUBLIC_DATA_HOSTS:
        wait = public_cooldown(host)
        if wait > 0:
            raise ProviderCooldown(host,wait)
    try:
        with opener(req, timeout=timeout) as response:
            return json.load(response) if max_bytes is None else json.loads(response.read(max_bytes))
    except HTTPError as exc:
        if host in PUBLIC_DATA_HOSTS and exc.code == 429:
            now = time.time()
            public_cooldown(host,until=now+retry_after_seconds(exc.headers,now),now=now)
        raise


def get_json(url, *, timeout=18):
    req = Request(url, headers={
        "User-Agent": "SolanaEarlyScanner/1.0",
        "Accept": "application/json"
    })
    return public_data_json(req,timeout=timeout,opener=urlopen)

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

def rugcheck_report(mint, *, timeout=18):
    url = f"https://api.rugcheck.xyz/v1/tokens/{mint}/report"

    try:
        report = get_json(url) if timeout==18 else get_json(url,timeout=timeout)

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
            "top10_holder_pct": holder_pct(report.get("topHolders")),
            "risks_known": isinstance(report.get("risks"), list),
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
    elif check.get("risks_known"):
        lines.append("No risk flags returned by RugCheck.")
    else:
        lines.append("Risk flags: UNKNOWN")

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
        and check.get("risks_known")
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
        return dict.fromkeys(key for key in json.loads(STATE.read_text()).get("sent", []) if isinstance(key,str))
    except Exception:
        return {}

def save_state(sent):
    # Keep a bounded recent history so the state file stays small.
    tmp=STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps({"sent": list(sent)[-1500:]}, indent=2))
    tmp.replace(STATE)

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

def fomo_link(mint):
    return f"https://fomo.family/coin?address={mint}&chainId=1399811149&r=FaizanDxb&source=share_link"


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

    sent = load_state()
    sent_mints = {key.split(":", 1)[0] for key in sent}
    try:
        payload = get_json(f"{GT}/networks/solana/new_pools?include=base_token&page=1")
    except Exception as exc:
        print(f"Could not fetch GeckoTerminal new pools: {exc}")
        sys.exit(1)

    now = datetime.now(timezone.utc)
    pools = payload.get("data", [])
    candidates = []
    included_by_id = {
        item.get("id"): item.get("attributes", {})
        for item in payload.get("included", [])
    }

    launch_matches = {}
    discovery_path = os.environ.get("EARLY_DISCOVERY_DB")
    if os.environ.get("EARLY_DISCOVERY_ENABLED", "").lower() == "true" and discovery_path:
        try:
            from launch_probe import observe_pools
            observed = []
            for pool in pools:
                attrs = pool.get("attributes") or {}
                try:
                    created = datetime.fromisoformat(attrs["pool_created_at"].replace("Z","+00:00")).timestamp()
                except (KeyError,AttributeError,ValueError,TypeError):
                    created = None
                pool_address = attrs.get("address") or pool.get("id","").removeprefix("solana_")
                observed.append((pool_address,included_token_address(pool),created))
            launch_matches = observe_pools(discovery_path,observed,now.timestamp())
        except Exception as exc:
            print(f"Early discovery comparison unavailable: {type(exc).__name__}",flush=True)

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
        if mint in sent_mints:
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
        candidates.append({
            "score": score, "key": key, "mint": mint,
            "pool_address": pool_address, "name": name, "symbol": symbol,
            "price": price, "created_dt": created_dt, "age": int(age),
            "observed_at": now.timestamp(),
            "metrics": {"liquidity": liq, "volume": volume, "buys": buys, "sells": sells},
        })

    # Prioritize promising market snapshots, then check a small batch concurrently.
    # A slow security lookup must not hold back a different, qualified alert.
    candidates.sort(key=lambda c: (c["score"], c["metrics"]["liquidity"]), reverse=True)
    developer_queue, whale_queue = [], []
    developer_enabled = os.environ.get("DEV_TELEGRAM_ENABLED", "").lower() == "true"
    selected_wallets = set()
    delivered, rejected = 0, 0
    checked_keys = set()
    unique_candidates = []
    for candidate in candidates:
        if candidate["mint"] not in checked_keys:
            checked_keys.add(candidate["mint"])
            unique_candidates.append(candidate)
    candidates = unique_candidates

    with ThreadPoolExecutor(max_workers=RUGCHECK_WORKERS) as executor:
        for offset in range(0, len(candidates), RUGCHECK_WORKERS):
            if delivered >= MAX_ALERTS_PER_RUN:
                break
            batch = candidates[offset:offset + RUGCHECK_WORKERS]
            futures = {executor.submit(rugcheck_report, c["mint"]): c for c in batch}
            for future in as_completed(futures):
                if delivered >= MAX_ALERTS_PER_RUN:
                    break
                c = futures[future]
                mint, key = c["mint"], c["key"]
                try:
                    check = future.result()
                except Exception as exc:
                    print(f"Security lookup failed for {mint}: {type(exc).__name__}")
                    continue
                security = security_snapshot(check)
                metrics = c["metrics"]
                rating = score_potential(metrics, security)
                potential = rating["score"]
                # 90% is all market/security fields; sampled trade flow is enriched later.
                if (potential is None or potential < MIN_PROFIT_POTENTIAL
                        or rating["coverage"] < MIN_POTENTIAL_COVERAGE or rating["flags"]):
                    rejected += 1
                    print(f"Filtered {mint}: potential={potential}, coverage={rating['coverage']}%, flags={rating['flags']}")
                    continue
                alert_age = int((datetime.now(timezone.utc) - c["created_dt"]).total_seconds())
                if alert_age > MAX_AGE_SECONDS:
                    rejected += 1
                    print(f"Filtered {mint}: pool too old by alert time ({alert_age}s)")
                    continue
                name, symbol, pool_address = (" ".join(str(c["name"]).split())[:80],
                                              " ".join(str(c["symbol"]).split())[:20], c["pool_address"])
                liq, volume, buys, sells = (metrics[k] for k in ("liquidity", "volume", "buys", "sells"))
                rugcheck_text = format_rugcheck(mint, check)
                creator = check.get("creator")
                if not isinstance(creator, str) or not creator.strip():
                    creator = None
                # Lead with entry status, scores and market data. Avoid long
                # decimal strings and double spacing; keep full risk lines/links.
                risk_lines = rugcheck_text.splitlines()
                security_label = next((line for line in risk_lines if "CLASSIFICATION:" in line),
                                      "🛡️ Security report unavailable")
                details = "\n".join(line for line in risk_lines if line and
                                    line != security_label and line != "🛡️ RUGCHECK SECURITY CHECK"
                                    and not line.startswith("Based only on"))
                try:
                    price_text = format(float(c["price"]), ".8g")
                except (ValueError, TypeError, OverflowError):
                    price_text = "unknown"
                launch_summary = ""
                if os.environ.get("EARLY_DISCOVERY_ENABLED", "").lower() == "true":
                    from launch_probe import launch_line, prioritize
                    if discovery_path:
                        try:
                            prioritize(discovery_path,mint,potential,datetime.now(timezone.utc).timestamp())
                        except Exception as exc:
                            print(f"Launch verification priority unavailable: {type(exc).__name__}",flush=True)
                    launch_summary = launch_line(launch_matches.get(pool_address), datetime.now(timezone.utc).timestamp()) + "\n"
                message = (
                    "🔎 WATCHLIST — WAIT (entry not approved)\n"
                    f"{name} ({symbol}) | Age {alert_age}s\n"
                    f"OPPORTUNITY SCORE {potential:.1f}/10 (minimum {MIN_PROFIT_POTENTIAL:g}) | Early {c['score']}/100 | Coverage {rating['coverage']}%\n"
                    f"{security_label}\n"
                    f"{launch_summary}"
                    f"Liquidity {fmt_usd(liq)} | 5m volume {fmt_usd(volume)}\n"
                    f"5m buys/sells {buys}/{sells} ({buys/max(sells, 1):.2f}x) | Price ${price_text}\n"
                    f"Discovered at {c['age']}s; trade/wallet checks pending.\n\n"
                    f"CA: {mint}\nFOMO: {fomo_link(mint)}\n\n"
                    f"🛡️ RUGCHECK SECURITY CHECK\n{details}\n\n"
                    f"GeckoTerminal: https://www.geckoterminal.com/solana/pools/{pool_address}\n"
                    f"RugCheck: https://rugcheck.xyz/tokens/{mint}\n"
                    f"Solscan: https://solscan.io/token/{mint}\n"
                    "Unbacktested score, not a win probability or buy signal. Never share your seed phrase."
                )
                send_telegram(message)
                if os.environ.get("PAPER_TRACKER_ENABLED", "").lower() == "true":
                    try:
                        from paper_tracker import record_signal
                        record_signal(mint, name, pool_address, potential, entry_context={
                            "metrics": metrics, "security": security,
                            "price": c["price"], "pool_age": c["age"],
                            "observed_at": c["observed_at"], "creator": creator,
                            "top_owners": [h["owner"] for h in (check.get("top_holders") or [])[:10]
                                           if isinstance(h, dict) and isinstance(h.get("owner"), str)]
                        })
                    except Exception as exc:
                        print(f"Paper tracker handoff failed: {type(exc).__name__}")
                sent[key]=None
                sent_mints.add(mint)
                save_state(sent)
                delivered += 1
                if not developer_enabled:
                    continue
                history_selected = bool(creator and (
                    creator in selected_wallets or len(selected_wallets) < MAX_DEVELOPER_WALLETS
                ))
                if history_selected:
                    selected_wallets.add(creator)
                developer_queue.append({"mint": mint, "pool": pool_address, "creator": creator,
                                        "name": name, "symbol": symbol, "pool_age_seconds": c["age"],
                                        "history_selected": history_selected, "metrics": metrics,
                                        "security": security})
                if len(whale_queue) < MAX_WHALE_POOLS:
                    top_owners = [h["owner"] for h in (check.get("top_holders") or [])[:10]
                                  if isinstance(h, dict) and isinstance(h.get("owner"), str)]
                    whale_queue.append({"mint": mint, "pool": pool_address, "liquidity": liq,
                                        "creator": creator, "top_owners": top_owners})

    save_state(sent)
    if developer_queue:
        DEVELOPER_QUEUE.write_text(json.dumps(developer_queue))
    if whale_queue:
        whale_queue_path().write_text(json.dumps(whale_queue))
    print(f"Scanned {len(pools)} newest pools; filtered {rejected}; sent {delivered} watchlist alert(s).")

if __name__ == "__main__":

    main()

