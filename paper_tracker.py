"""Read-only $5 USDC quote-based paper tracking; no wallet, transactions or execution."""
import json
import os
import re
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from uuid import uuid4
import entry_guard
import auto_paper
import recovery_paper
import daily_report
import shadow_entry_profiles
import shadow_exit_profiles

USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
QUOTE_URL = "https://api.jup.ag/swap/v2/order"
SIZE = 5_000_000  # USDC atomic units (6 decimals)
SLIPPAGE_BPS = 100  # 1% conservative per leg
EXTRA_COST = 50_000  # $0.05 assumed round-trip additional cost, not actual fees
HORIZON = 300
GRACE = 30
SPOOL_LIMIT = 500
MINT = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}\Z")


def enabled(env):
    return env.get("PAPER_TRACKER_ENABLED", "").lower() == "true"


def record_signal(mint, name, pool, score, *, cwd=None, now=None, entry_context=None):
    """Atomic local handoff after Telegram accepted the primary alert."""
    if not MINT.fullmatch(mint) or mint == USDC:
        return
    root = Path(cwd or Path.cwd()) / "paper_signals"
    root.mkdir(exist_ok=True)
    if sum(1 for _ in root.glob("*.json")) >= SPOOL_LIMIT:
        print("Paper tracker spool full; signal not recorded.", flush=True)
        return
    event = {"mint": mint, "name": " ".join(str(name).split())[:80], "pool": pool,
             "score": float(score), "alert_at": time.time() if now is None else now,
             "entry_context": entry_context, "strategy": "guard_v1"}
    name_id = uuid4().hex
    tmp = root / (name_id + ".tmp")
    tmp.write_text(json.dumps(event), encoding="utf-8")
    tmp.replace(root / (name_id + ".json"))


class QuoteUnavailable(Exception):
    pass


class QuoteClient:
    def __init__(self, api_key, *, clock=time.monotonic, sleep=time.sleep, opener=urlopen):
        self.api_key, self.clock, self.sleep, self.opener = api_key, clock, sleep, opener
        self.last_request = None
        self.last_quote_fees = None

    def quote(self, input_mint, output_mint, amount):
        self.last_quote_fees = None
        # Free API: at most one request/second. No taker or execution endpoint.
        if self.last_request is not None:
            self.sleep(max(0, 1.1 - (self.clock() - self.last_request)))
        query = urlencode({"inputMint": input_mint, "outputMint": output_mint,
                           "amount": str(amount), "swapMode": "ExactIn",
                           "slippageBps": SLIPPAGE_BPS})
        req = Request(QUOTE_URL + "?" + query, headers={"x-api-key": self.api_key,
                      "Accept": "application/json", "User-Agent": "SolanaPaperTracker/1.0"})
        self.last_request = self.clock()
        try:
            with self.opener(req, timeout=5) as response:
                data = json.loads(response.read())
            output = conservative_output(data, input_mint, output_mint, amount)
            self.last_quote_fees = quote_fees(data)
            return output
        except HTTPError as exc:
            raise QuoteUnavailable("HTTP " + str(exc.code)) from None
        except QuoteUnavailable:
            raise
        except Exception as exc:
            raise QuoteUnavailable(type(exc).__name__) from None


def quote_fees(data):
    """Retain reported fee metadata only; never subtract route fees twice."""
    fees = {}
    for key in ("feeBps", "signatureFeeLamports", "prioritizationFeeLamports", "rentFeeLamports"):
        value = data.get(key)
        if type(value) is int and value >= 0:
            fees[key] = value
    mint = data.get("feeMint")
    if isinstance(mint, str) and MINT.fullmatch(mint):
        fees["feeMint"] = mint
    return fees


def conservative_output(data, input_mint, output_mint, amount):
    if not isinstance(data, dict) or data.get("error") or not data.get("routePlan"):
        raise QuoteUnavailable("No usable route")
    if data.get("inputMint") != input_mint or data.get("outputMint") != output_mint:
        raise QuoteUnavailable("Quote mint mismatch")
    try:
        if int(data["inAmount"]) != amount:
            raise ValueError()
        out = int(data["outAmount"])
        # Apply a fixed 1% haircut even when the API returns a higher threshold.
        conservative = out * (10_000 - SLIPPAGE_BPS) // 10_000
        threshold = data.get("otherAmountThreshold")
        if threshold is not None:
            conservative = min(conservative, int(threshold))
        if conservative <= 0:
            raise ValueError()
        return conservative
    except (ValueError, TypeError, KeyError, OverflowError):
        raise QuoteUnavailable("Missing or invalid quote amounts") from None


class Store:
    """PostgreSQL in production; SQLite interface for deterministic offline tests."""
    def __init__(self, connection, postgres=False):
        self.connection, self.postgres = connection, postgres
        self.shadow = None
        self.recovery = None
        self.dynamic = None
        self.execute("""CREATE TABLE IF NOT EXISTS paper_v1_positions (
            mint TEXT PRIMARY KEY, status TEXT NOT NULL, due DOUBLE PRECISION NOT NULL,
            score DOUBLE PRECISION NOT NULL, pnl BIGINT, payload TEXT NOT NULL)""")
        self.execute("""CREATE INDEX IF NOT EXISTS paper_v1_due
                      ON paper_v1_positions (status, due)""")
        self.execute("""CREATE TABLE IF NOT EXISTS paper_v1_outbox (
            id TEXT PRIMARY KEY, message TEXT NOT NULL)""")
        self.connection.commit()

    def execute(self, sql, params=()):
        cursor = self.connection.cursor()
        cursor.execute(sql.replace("?", "%s") if self.postgres else sql, params)
        return cursor

    def ingest(self, event):
        data = dict(event, status="entry", due=event["alert_at"], stage=0, samples=[])
        self.execute("""INSERT INTO paper_v1_positions
            (mint,status,due,score,pnl,payload) VALUES (?,?,?,?,?,?)
            ON CONFLICT(mint) DO NOTHING""",
            (data["mint"], "entry", data["due"], data["score"], None, json.dumps(data)))
        self.connection.commit()

    def due(self, now):
        rows = self.execute("""SELECT payload FROM paper_v1_positions
            WHERE status IN ('entry','open') AND due <= ? ORDER BY CASE WHEN status='open' THEN 0 ELSE 1 END, due LIMIT 20""",
                            (now,)).fetchall()
        self.connection.commit()
        return [json.loads(row[0]) for row in rows]

    def save(self, data, notification=None, *, admit_shadow=False, admit_recovery_at=None):
        self.execute("""UPDATE paper_v1_positions SET status=?,due=?,pnl=?,payload=?
                    WHERE mint=?""", (data["status"], data["due"], data.get("pnl"),
                                     json.dumps(data), data["mint"]))
        if notification:
            key, message = notification
            self.execute("""INSERT INTO paper_v1_outbox (id,message) VALUES (?,?)
                        ON CONFLICT(id) DO NOTHING""", (key, message))
        if admit_shadow and self.shadow is not None:
            self.shadow.admit(data)
        self.connection.commit()
        if admit_shadow and self.dynamic is not None:
            self.dynamic_action("admit", data)
        if admit_recovery_at is not None and self.recovery is not None:
            try:
                self.recovery.admit(data,data["entry_decision"],admit_recovery_at)
                self.connection.commit()
            except Exception as exc:
                self.connection.rollback()
                print(f"Recovery admission unavailable: {type(exc).__name__}",flush=True)

    def dynamic_action(self, method, *args, **kwargs):
        if self.dynamic is not None:
            try:
                return getattr(self.dynamic, method)(*args, **kwargs)
            except Exception as exc:
                self.connection.rollback()
                print(f"Dynamic exit research unavailable: {type(exc).__name__}", flush=True)

    def research_idle(self, now):
        # Allow up to the existing quote client's timeout plus rate spacing
        # before the next scheduled primary action. Newly arriving spool
        # records cannot be predicted, so research remains strictly bounded.
        cutoff = now + 7
        checks = [("paper_v1_positions", "status IN ('entry','open')")]
        if self.shadow is not None:
            checks.append(("auto_shadow_v1", "status IN ('open','exit_pending')"))
        if self.recovery is not None:
            checks.append(("recovery_paper_v1", "status='tracking'"))
        idle = not any(self.execute(f"SELECT 1 FROM {table} WHERE {status} AND due<=? LIMIT 1",
                                    (cutoff,)).fetchone() for table,status in checks)
        self.connection.commit()
        return idle

    def summary(self, strategy=None):
        query = """SELECT status, COUNT(*), SUM(CASE WHEN pnl > 0 THEN 1 ELSE 0 END)
                   FROM paper_v1_positions"""
        params = ()
        if strategy is not None:
            selector = "payload::jsonb ->> 'strategy'" if self.postgres else "json_extract(payload, '$.strategy')"
            query += " WHERE COALESCE(" + selector + ", 'legacy') = ?"
            params = (strategy,)
        rows = self.execute(query + " GROUP BY status", params).fetchall()
        self.connection.commit()
        counts = {status: (int(n), int(w or 0)) for status, n, w in rows}
        closed, wins = counts.get("closed", (0, 0))
        no_exit = counts.get("exit_unavailable", (0, 0))[0]
        no_entry = counts.get("entry_unavailable", (0, 0))[0]
        return {"closed": closed, "wins": wins, "no_exit": no_exit, "no_entry": no_entry,
                "open": counts.get("open", (0, 0))[0], "pending": counts.get("entry", (0, 0))[0],
                "blocked": counts.get("entry_blocked", (0, 0))[0]}

    def next_message(self):
        row = self.execute("""SELECT id,message FROM paper_v1_outbox ORDER BY
                           CASE WHEN substr(id,length(id)-length(':auto:EXIT TRIGGER')+1) = ':auto:EXIT TRIGGER' OR substr(id,length(id)-length(':auto:EXIT UNVERIFIED')+1) = ':auto:EXIT UNVERIFIED'
                                OR substr(id,length(id)-length(':auto:QUOTE WARNING')+1) = ':auto:QUOTE WARNING' THEN 0 ELSE 1 END,id LIMIT 1""").fetchone()
        self.connection.commit()
        return row

    def sent(self, key):
        self.execute("DELETE FROM paper_v1_outbox WHERE id=?", (key,))
        self.connection.commit()

    def close(self):
        self.connection.close()


def open_store(url):
    # Production requires a persistent database. Import lazily so scanner and tests
    # remain independent of the extra dependency unless paper tracking is enabled.
    import psycopg
    conn = psycopg.connect(url, connect_timeout=4)
    try:
        # A rolling deployment can briefly run two instances. Only one worker
        # may update outcomes or deliver outbox messages at a time.
        acquired = conn.execute("SELECT pg_try_advisory_lock(671205, 1001)").fetchone()[0]
        if not acquired:
            raise RuntimeError("Another tracker worker holds the lock")
        conn.commit()
        return Store(conn, postgres=True)
    except Exception:
        conn.close()
        raise


def pnl_usdc(exit_amount):
    return exit_amount - SIZE - EXTRA_COST


def pnl_line(pnl):
    return f"{pnl / 1_000_000:+.3f} USDC ({pnl / SIZE * 100:+.2f}%)"


def format_stats(stats, strategy=None):
    closed, wins = stats["closed"], stats["wins"]
    entered = closed + stats["no_exit"]
    reported = f"{100*wins/closed:.1f}%" if closed else "N/A"
    conservative = f"{100*wins/entered:.1f}%" if entered else "N/A"
    return (f"📊 History: {wins}/{closed} positive quoted exits ({reported})\n"
            f"Positive / all finished entries: {conservative}\n"
            f"No exit quote: {stats['no_exit']} | No entry quote: {stats['no_entry']}\n"
            f"Entry gate blocked: {stats.get('blocked', 0)} | Still tracking: {stats['open'] + stats['pending']}\n" +
            (f"Strategy: {strategy}\n" if strategy else "Totals include legacy and guarded strategy outcomes.\n") +
            "Historical paper results only; not odds for the next coin.")


def header(data, label):
    return (f"🧪 PAPER TRACKER — {label}\n"
            f"Token: {data['name']} | Score: {data['score']:.1f}/10\n"
            f"5 USDC simulation | No real trade\n")


def contract(data):
    return f"\nCA: {data['mint']}"


def block_entry(store, data, decision, *, now=None):
    data.update(status="entry_blocked", due=0, entry_decision=decision, strategy="guard_v1")
    store.save(data, (data["mint"] + ":guard", header(data, "ENTRY " + decision["status"]) +
               "; ".join(decision["reasons"]) +
               "\nNo simulated purchase. Experimental entry filter." + contract(data)),
               admit_recovery_at=now)


def process_position(store, quote, data, now, *, clock=time.time, guard=entry_guard.check_entry):
    """One due action. Never backfill missing prices with later quotes."""
    stage = data["stage"]
    deadline = data["alert_at"] if stage == 0 else data["entry_at"] + stage * 60
    try:
        if now > deadline + GRACE:
            raise QuoteUnavailable("Quote window missed")
        if stage == 0:
            decision = guard(data, clock=clock)
            if decision["status"] != "PASS":
                block_entry(store, data, decision, now=clock())
                return
            data["entry_decision"] = decision
            data["strategy"] = "guard_v1"
            if clock() > deadline + GRACE:
                raise QuoteUnavailable("Entry gate window missed")
        amount = SIZE if stage == 0 else data["token_amount"]
        direction = (USDC, data["mint"]) if stage == 0 else (data["mint"], USDC)
        out = quote.quote(*direction, amount)
        if stage == 0:
            info = getattr(quote, "last_quote_fees", None)
            if isinstance(info, dict):
                data["buy_quote_fees"] = info.copy()
            if clock() > deadline + GRACE:
                raise QuoteUnavailable("Entry quote arrived after window")
            reverse = quote.quote(data["mint"], USDC, out)
            decision = entry_guard.round_trip_gate(SIZE, reverse, EXTRA_COST)
            if decision["status"] != "PASS":
                if "diagnostics" in data["entry_decision"]:
                    decision["diagnostics"]=data["entry_decision"]["diagnostics"]
                block_entry(store, data, decision, now=clock())
                return
            data["entry_round_trip_usdc"] = reverse
        measured = clock()
        if measured > deadline + GRACE:
            raise QuoteUnavailable("Quote arrived after window")
    except QuoteUnavailable as exc:
        measured = clock()
        if measured < deadline + GRACE:
            data["due"] = min(measured + 5, deadline + GRACE)
            store.save(data)
            return
        reason = str(exc)
        if stage == 0:
            data.update(status="entry_unavailable", due=0)
            store.save(data, (data["mint"] + ":entry-none", header(data, "NO ENTRY QUOTE") +
                       f"{reason}. No simulated entry; not counted as a trade." + contract(data)))
        elif stage == HORIZON // 60:
            data.update(status="exit_unavailable", due=0)
            strategy = data.get("strategy", "legacy")
            stats = store.summary(strategy)
            stats["no_exit"] += 1
            stats["open"] -= 1
            store.save(data, (data["mint"] + ":final-none", header(data, "NO FIVE-MINUTE EXIT QUOTE") +
                       f"{reason}. Exit unverified; not treated as a confirmed profit or realized loss.\n" +
                       format_stats(stats, strategy) + contract(data)))
        else:
            data["samples"].append({"minute": stage, "unavailable": reason})
            data.update(stage=stage+1, due=data["entry_at"]+(stage+1)*60)
            store.save(data)
        return

    if stage == 0:
        # Record a stricter first-pass screen without a new request. Both
        # discovery and rechecked pool liquidity must be known; timestamps are
        # local receipt times, not proof of upstream feed freshness.
        context = data.get("entry_context") or {}
        diagnostics = data.get("entry_decision", {}).get("diagnostics", {})
        stamp = entry_guard.number(context.get("observed_at"))
        refreshed = entry_guard.number(diagnostics.get("market_received_at"))
        discovery_liq = entry_guard.number((context.get("metrics") or {}).get("liquidity"))
        market_liq = entry_guard.number(diagnostics.get("market_liquidity"))
        data["shadow_entry_version"] = 2
        data["shadow_entry_comparison"] = shadow_entry_profiles.compare_entries(
            baseline_pass=True,
            liquidity=min(discovery_liq, market_liq) if None not in (discovery_liq, market_liq) else None,
            snapshot_age=max(measured-stamp, measured-refreshed)
            if None not in (stamp, refreshed) and max(stamp, refreshed) <= measured else None,
            initial_usdc=SIZE, exit_usdc=reverse, extra_cost=EXTRA_COST,
            confirmations=1)
        data.update(status="open", stage=1, token_amount=out, entry_at=measured, due=measured+60)
        store.save(data, (data["mint"] + ":approved", header(data, "GUARDED PAPER ENTRY") +
                   f"Immediate modeled round trip: {pnl_line(pnl_usdc(data['entry_round_trip_usdc']))}\n"
                   "Next review: 1 min | Baseline exit: 5 min\n"
                   "Pre-migration sales, linked funding and launch concentration unverified. Not a buy signal." + contract(data)), admit_shadow=True)
        return

    pnl = pnl_usdc(out)
    data["samples"].append({"minute": stage, "at": measured, "exit_amount": out, "pnl": pnl})
    if stage == HORIZON // 60:
        data.update(status="closed", due=0, pnl=pnl)
        strategy = data.get("strategy", "legacy")
        stats = store.summary(strategy)
        stats["closed"] += 1
        stats["wins"] += int(pnl > 0)
        stats["open"] -= 1
        verdict = "POSITIVE" if pnl > 0 else "NON-POSITIVE"
        text = (header(data, "5-MINUTE RESULT — " + verdict) +
                f"Net P/L: {pnl_line(pnl)} | Returned {(SIZE+pnl)/1_000_000:.3f} USDC\n"
                f"Entry quote delay: {data['entry_at']-data['alert_at']:.1f}s | "
                f"Exit at {measured-data['entry_at']:.1f}s\n"
                "Model: 1% haircut/leg + 0.05 USDC extra estimated fees; actual fills/fees may differ.\n" +
                format_stats(stats, strategy) + contract(data))
        store.save(data, (data["mint"] + ":final", text))
    else:
        data.update(stage=stage+1, due=data["entry_at"]+(stage+1)*60)
        msg = None
        if stage == 1:
            msg = (data["mint"] + ":minute1", header(data, "1-MINUTE REVIEW") +
                   f"Estimated exit now: {pnl_line(pnl)}\n"
                   "Quote estimate only; next baseline exit at 5 min." + contract(data))
        store.save(data, msg)
    store.dynamic_action("share", data["mint"], data["token_amount"], out, measured)


def ingest_spool(store, cwd):
    root = Path(cwd) / "paper_signals"
    if not root.is_dir():
        return
    for path in sorted(root.glob("*.json"))[:SPOOL_LIMIT]:
        try:
            event = json.loads(path.read_text(encoding="utf-8"))
            if not MINT.fullmatch(event["mint"]) or event["mint"] == USDC:
                raise ValueError("invalid mint")
        except (OSError, ValueError, KeyError, TypeError):
            print("Paper tracker skipped malformed spool event.", flush=True)
            path.rename(path.with_suffix(".invalid"))
            continue
        store.ingest(event)
        path.unlink(missing_ok=True)


def send_notification(token, chat_id, message):
    payload = urlencode({"chat_id": chat_id, "text": message,
                         "disable_web_page_preview": "true"}).encode()
    req = Request("https://api.telegram.org/bot" + token + "/sendMessage",
                  data=payload, method="POST")
    try:
        with urlopen(req, timeout=4) as response:
            return bool(json.loads(response.read()).get("ok"))
    except Exception as exc:
        print(f"Paper tracker notification pending: {type(exc).__name__}", flush=True)
        return False


def worker_loop(env, cwd, stop):
    quote = QuoteClient(env["JUPITER_API_KEY"])
    store = None
    next_log_report = 0
    next_send = 0
    send_failures = 0
    print("Paper tracker enabled: 5 USDC, 5-minute quote simulation.", flush=True)
    while not stop.is_set():
        try:
            if store is None:
                store = open_store(env["PAPER_DATABASE_URL"])
                print("Paper tracker persistent database connected.", flush=True)
                if auto_paper.enabled(env):
                    store.shadow = auto_paper.Shadow(store)
                    print("Auto paper shadow V1 enabled (no real trades).", flush=True)
                    try:
                        store.dynamic = shadow_exit_profiles.DynamicResearch(store)
                        print("Dynamic exit research V2 enabled (paper only; bounded quote budget).", flush=True)
                    except Exception as exc:
                        store.connection.rollback()
                        print(f"Dynamic exit research initialization unavailable: {type(exc).__name__}", flush=True)
                if recovery_paper.enabled(env):
                    try:
                        store.recovery=recovery_paper.Recovery(store,fast=recovery_paper.fast_enabled(env))
                        print("Recovery paper enabled (bounded research only; no real trades).",flush=True)
                    except Exception as exc:
                        store.connection.rollback()
                        print(f"Recovery experiment unavailable: {type(exc).__name__}",flush=True)
            if env.get("PAPER_DAILY_REPORT_ENABLED","true").lower()=="true" and not getattr(store,"report_initialized",False):
                try:
                    daily_report.init(store)
                    store.report_initialized=True
                except Exception as exc:
                    store.connection.rollback()
                    print(f"Daily report initialization unavailable: {type(exc).__name__}",flush=True)
            ingest_spool(store, cwd)
            ready = store.due(time.time())
            # Preserve priority for existing baseline exits. Shadow uses the same
            # quote limiter, then at most one new baseline entry per cycle.
            for data in ready:
                if stop.is_set() or data["status"] == "entry":
                    break
                process_position(store, quote, data, time.time())
            if not stop.is_set() and store.shadow is not None:
                store.shadow.process_one(quote, time.time(), quote_error=QuoteUnavailable)
            if not stop.is_set():
                entry = next((d for d in ready if d["status"] == "entry"), None)
                if entry is not None:
                    process_position(store, quote, entry, time.time())
            # Never schedule new research ahead of existing primary work.
            if not stop.is_set() and store.recovery is not None:
                try:
                    store.recovery.process_one(quote,time.time(),quote_error=QuoteUnavailable)
                except Exception as exc:
                    store.connection.rollback()
                    print(f"Recovery experiment action unavailable: {type(exc).__name__}",flush=True)
            if not stop.is_set() and store.dynamic is not None:
                try:
                    idle_now = time.time()
                    if store.research_idle(idle_now):
                        store.dynamic_action("process_one", quote, idle_now,
                                             quote_error=QuoteUnavailable, clock=time.time)
                except Exception as exc:
                    store.connection.rollback()
                    print(f"Dynamic research scheduling unavailable: {type(exc).__name__}", flush=True)
            # A daily report requires no external quotes; enqueue only once per day.
            if getattr(store,"report_initialized",False) and not stop.is_set():
                today=int(time.time())//86400
                if (getattr(store,"report_checked_day",None)!=today
                        and time.time()%86400>=daily_report.REPORT_OFFSET
                        and time.monotonic()>=getattr(store,"report_retry_at",0)):
                    store.report_retry_at=time.monotonic()+60
                    try:
                        daily_report.enqueue(store,time.time())
                        store.report_checked_day=today
                    except Exception as exc:
                        store.connection.rollback()
                        print(f"Daily report unavailable: {type(exc).__name__}",flush=True)
            if time.monotonic() >= next_log_report:
                next_log_report = time.monotonic() + 1800
                try:
                    # Read-only aggregate of existing records; no new market quotes.
                    report = daily_report.build(store, int(time.time())-86400, rolling=True)
                    pending = store.execute("SELECT COUNT(*) FROM paper_v1_outbox").fetchone()[0]
                    store.connection.commit()
                    for line in report.splitlines():
                        print("Paper 24h summary: " + line, flush=True)
                    print(f"Paper heartbeat: DB connected; notification backlog={pending}", flush=True)
                except Exception as exc:
                    store.connection.rollback()
                    print(f"Paper 24h summary unavailable: {type(exc).__name__}", flush=True)
            row = store.next_message()
            if row and time.monotonic() >= next_send:
                if send_notification(env["DEV_TELEGRAM_BOT_TOKEN"], env["DEV_TELEGRAM_CHAT_ID"], row[1]):
                    store.sent(row[0])
                    if send_failures:
                        print(f"Paper tracker delivery recovered after {send_failures} failed attempts.", flush=True)
                    send_failures = 0
                    next_send = 0
                    print("Paper tracker notification delivered.", flush=True)
                else:
                    send_failures += 1
                    delay = min(120, 5 * 2 ** min(send_failures-1,5))
                    next_send = time.monotonic() + delay
        except Exception as exc:
            # Never print exception details: URLs or credentials may be present.
            print(f"Paper tracker error: {type(exc).__name__}; retrying.", flush=True)
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass
            store = None
            stop.wait(10)
            continue
        stop.wait(3)
    if store is not None:
        store.close()

