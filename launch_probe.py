"""Opt-in, bounded Pump.fun confirmed-launch observation. No trading or alerts."""
import json
import re
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen
from urllib.error import HTTPError
from urllib.parse import urlencode

# Pump public docs idl/pump.json: first account is mint for both instructions.
PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
# Pump IDL: both creation instructions use the same mint-authority PDA;
# standard logsSubscribe can filter account mentions before sending traffic.
CREATION_ACCOUNT = "TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM"
CREATE = {bytes([24,30,200,40,5,28,7,119]), bytes([214,144,76,236,95,139,49,180])}
BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}\Z")
SIGNATURE = re.compile(r"[1-9A-HJ-NP-Za-km-z]{64,88}\Z")
# Conservative sampling caps shared across restarts on the same work directory.
DAILY_BYTES = 100_000_000
DAILY_LOOKUPS = 300
SLOT_SECONDS = 1800
SLOTS_PER_DAY = 86400 // SLOT_SECONDS
RESERVE_BYTES = 256_000
MAX_MESSAGE = 1_000_000
RETENTION = 48 * 3600
MAX_POOLS = 12000
MAX_SUPPORTED_TRANSACTION_VERSION = 1


class RPCError(RuntimeError):
    def __init__(self, code=None):
        self.code = code if type(code) is int else None
        super().__init__("RPC error")


def error_code(exc):
    code = getattr(exc,"code",None)
    if type(code) is int:
        return code
    code = getattr(getattr(exc,"response",None),"status_code",None)
    return code if type(code) is int else None


def safe_error(exc):
    # Never include exception text, provider messages, endpoint URLs or API keys.
    code = error_code(exc)
    return f"{type(exc).__name__} code={code}" if type(code) is int else type(exc).__name__


def enabled(env):
    return env.get("EARLY_DISCOVERY_ENABLED", "").strip().lower() == "true"


def valid_address(value):
    return isinstance(value, str) and ADDRESS.fullmatch(value) is not None


def decode58(value):
    if not isinstance(value, str) or len(value) > 4096:
        raise ValueError("invalid instruction data")
    n = 0
    for char in value:
        n = n * 58 + BASE58.index(char)
    return b"\0" * (len(value)-len(value.lstrip("1"))) + n.to_bytes((n.bit_length()+7)//8, "big")


def create_mints(tx):
    """Do not trust log strings, suffixes, or unrelated mint initializations."""
    if not isinstance(tx, dict) or not isinstance(tx.get("meta"), dict) or "err" not in tx["meta"] or tx["meta"].get("err") is not None:
        return []
    message = (tx.get("transaction") or {}).get("message") or {}
    instructions = list(message.get("instructions") or [])
    for group in tx["meta"].get("innerInstructions") or []:
        instructions.extend(group.get("instructions") or [])
    mints = set()
    for ins in instructions:
        if not isinstance(ins, dict) or ins.get("programId") != PROGRAM:
            continue
        accounts = ins.get("accounts")
        if not isinstance(accounts, list) or not accounts or not valid_address(accounts[0]):
            continue
        try:
            if decode58(ins.get("data"))[:8] in CREATE:
                mints.add(accounts[0])
        except ValueError:
            continue
    return sorted(mints)


def candidate_signature(payload):
    """Cheap prefilter only; RPC verification is mandatory."""
    if not isinstance(payload, dict) or payload.get("method") != "logsNotification":
        return None
    v = ((payload.get("params") or {}).get("result") or {}).get("value") or {}
    sig = v.get("signature")
    logs = v.get("logs")
    if v.get("err") is not None or not isinstance(sig,str) or not SIGNATURE.fullmatch(sig) or not isinstance(logs,list):
        return None
    if any(line in ("Program log: Instruction: Create","Program log: Instruction: CreateV2") for line in logs):
        return sig
    return None


def connect_db(path):
    db = sqlite3.connect(path, timeout=.2)
    db.row_factory = sqlite3.Row
    return db


def init_db(path):
    with connect_db(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS launches(mint TEXT PRIMARY KEY, signature TEXT NOT NULL,
            block_time REAL, received_at REAL NOT NULL, verified_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS pools(pool TEXT PRIMARY KEY, mint TEXT NOT NULL,
            created_at REAL, seen_at REAL NOT NULL, reported INTEGER DEFAULT 0);
        CREATE INDEX IF NOT EXISTS pools_mint ON pools(mint);
        CREATE TABLE IF NOT EXISTS budget(day TEXT PRIMARY KEY, bytes INTEGER NOT NULL DEFAULT 0,
            lookups INTEGER NOT NULL DEFAULT 0);
        """)


def utc_day(now):
    return datetime.fromtimestamp(now,timezone.utc).date().isoformat()


def paced_limit(now, maximum):
    """Cumulative allowance released in UTC half-hour slots, with carryover."""
    slot = int(now % 86400) // SLOT_SECONDS
    return maximum * (slot + 1) // SLOTS_PER_DAY


def next_slot(now):
    return (int(now) // SLOT_SECONDS + 1) * SLOT_SECONDS


def budget_snapshot(path, now):
    with connect_db(path) as db:
        row = db.execute("SELECT bytes,lookups FROM budget WHERE day=?",(utc_day(now),)).fetchone()
    return {
        "bytes": row["bytes"] if row else 0,
        "lookups": row["lookups"] if row else 0,
        "byte_allowance": paced_limit(now, DAILY_BYTES),
        "lookup_allowance": paced_limit(now, DAILY_LOOKUPS),
        "daily_bytes": DAILY_BYTES, "daily_lookups": DAILY_LOOKUPS,
    }


def reserve(path, now, field, size, *, paced=False):
    if field not in ("bytes","lookups") or type(size) is not int or size <= 0:
        raise ValueError("invalid budget")
    maximum = DAILY_BYTES if field == "bytes" else DAILY_LOOKUPS
    if paced:
        maximum = paced_limit(now, maximum)
    with connect_db(path) as db:
        day = utc_day(now)
        db.execute("INSERT OR IGNORE INTO budget(day) VALUES(?)",(day,))
        result = db.execute(f"UPDATE budget SET {field}={field}+? WHERE day=? AND {field}+?<=?",
                            (size,day,size,maximum))
        return result.rowcount == 1


def lookup_budget_available(path, now, *, paced=False):
    limit = paced_limit(now, DAILY_LOOKUPS) if paced else DAILY_LOOKUPS
    with connect_db(path) as db:
        row = db.execute("SELECT lookups FROM budget WHERE day=?",(utc_day(now),)).fetchone()
        return (row["lookups"] if row else 0) < limit


def stream_reservation(credit):
    return ((max(0, MAX_MESSAGE-credit)+RESERVE_BYTES-1)//RESERVE_BYTES)*RESERVE_BYTES


def pause_until(path, now, field, needed):
    """First future slot with room; next UTC day if none remains today."""
    b = budget_snapshot(path, now)
    maximum = DAILY_BYTES if field == "bytes" else DAILY_LOOKUPS
    used = b[field]
    midnight = (int(now)//86400+1)*86400
    for future in range(next_slot(now), midnight, SLOT_SECONDS):
        if used + needed <= paced_limit(future, maximum):
            return future
    return midnight


def tidy(path, now):
    with connect_db(path) as db:
        db.execute("DELETE FROM launches WHERE received_at<?",(now-RETENTION,))
        db.execute("DELETE FROM pools WHERE seen_at<?",(now-RETENTION,))
        db.execute("DELETE FROM pools WHERE pool IN (SELECT pool FROM pools ORDER BY seen_at DESC LIMIT -1 OFFSET ?)",(MAX_POOLS,))
        db.execute("DELETE FROM budget WHERE day<?",(utc_day(now-7*86400),))


def save_launch(path, mint, sig, block_time, received, verified):
    with connect_db(path) as db:
        db.execute("INSERT OR IGNORE INTO launches VALUES(?,?,?,?,?)",(mint,sig,block_time,received,verified))


def observe_pools(path, observations, now):
    """First sightings, including rejected pools. No market API calls."""
    matches = {}
    with connect_db(path) as db:
        for pool,mint,created in observations:
            if not valid_address(pool) or not valid_address(mint):
                continue
            db.execute("INSERT OR IGNORE INTO pools(pool,mint,created_at,seen_at) VALUES(?,?,?,?)",
                       (pool,mint,created,now))
            row = db.execute("""SELECT p.*,l.block_time,l.received_at,l.verified_at FROM pools p
                                JOIN launches l ON l.mint=p.mint WHERE p.pool=? AND p.mint=?""",(pool,mint)).fetchone()
            if row:
                matches[pool] = dict(row)
                if not row["reported"]:
                    print(f"Early discovery comparison: {mint} | first pool sighting minus confirmed launch receipt "
                          f"{row['seen_at']-row['received_at']:+.1f}s | verified lead "
                          f"{row['seen_at']-row['verified_at']:+.1f}s", flush=True)
                    db.execute("UPDATE pools SET reported=1 WHERE pool=?",(pool,))
    return matches


def launch_line(match, now):
    if not match:
        return "Launch stream: not matched (limited sample)."
    verified_lead = match["seen_at"]-match["verified_at"]
    age = now-match["block_time"] if match["block_time"] is not None else None
    age_text = f"{age:.0f}s" if age is not None and age >= 0 else "unknown"
    return f"Pump launch age {age_text} | Verified launch vs first pool sighting: {verified_lead:+.0f}s lead"


def lookup(key,sig):
    url = "https://mainnet.helius-rpc.com/?" + urlencode({"api-key":key})
    req = Request(url,data=json.dumps({"jsonrpc":"2.0","id":1,"method":"getTransaction",
                "params":[sig,{"encoding":"jsonParsed","commitment":"confirmed","maxSupportedTransactionVersion":MAX_SUPPORTED_TRANSACTION_VERSION}]}).encode(),
                headers={"Content-Type":"application/json"},method="POST")
    with urlopen(req,timeout=4) as response:
        data = json.loads(response.read(2_000_001))
    if not isinstance(data,dict):
        raise RPCError()
    if data.get("error"):
        error=data["error"]
        raise RPCError(error.get("code") if isinstance(error,dict) else None)
    return data.get("result")


def worker(env, path, stop, *, clock=time.time, rpc=lookup, connector=None, health=None):
    def update(state=None,event=None):
        if health is not None:
            health.discovery(state,event,clock())
    key = env.get("HELIUS_API_KEY","").strip()
    if not key:
        update("missing Helius key")
        print("Early discovery disabled: Helius key unavailable.",flush=True)
        return
    if connector is None:
        try:
            from websockets.sync.client import connect
            connector = connect
        except ImportError:
            update("WebSocket dependency missing")
            print("Early discovery disabled: WebSocket dependency missing.",flush=True)
            return
    url = "wss://mainnet.helius-rpc.com/?" + urlencode({"api-key":key})
    print("Early discovery V2 enabled (creation-account stream; paced budget; sampled, no real trades).",flush=True)
    update("connecting")
    credit = 0
    day = None
    rpc_not_before = 0
    stream_backoff = 5
    last_lookup = -1e12
    seen = set()
    def pause(now, field, needed):
        resume = pause_until(path,now,field,needed)
        label = "stream" if field == "bytes" else "lookup"
        stamp = datetime.fromtimestamp(resume,timezone.utc).strftime("%H:%M UTC")
        update(f"{label} budget paced; next check {stamp}")
        print(f"Early discovery {label} budget paced; next check {stamp}.",flush=True)
        # Recheck at least at UTC rollover; interruptible on stop.
        stop.wait(max(1,resume-now))

    while not stop.is_set():
        try:
            now = clock()
            tidy(path,now)
            if utc_day(now) != day:
                day, credit, seen = utc_day(now), 0, set()
            if not lookup_budget_available(path,now,paced=True):
                pause(now,"lookups",1)
                continue
            needed = stream_reservation(credit)
            if needed and not reserve(path,now,"bytes",needed,paced=True):
                pause(now,"bytes",needed)
                continue
            credit += needed
            update("connecting")
            paused = None
            with connector(url,open_timeout=5,close_timeout=1,max_size=MAX_MESSAGE,max_queue=4) as ws:
                ws.send(json.dumps({"jsonrpc":"2.0","id":1,"method":"logsSubscribe",
                   "params":[{"mentions":[CREATION_ACCOUNT]},{"commitment":"confirmed"}]}))
                while not stop.is_set():
                    # Reserve full message headroom before any receive. Connections close
                    # before sleeping. Previously reserved unused credit is not discarded.
                    now = clock()
                    if utc_day(now) != day:
                        break
                    if not lookup_budget_available(path,now,paced=True):
                        paused = ("lookups",1)
                        break
                    needed = stream_reservation(credit)
                    if needed and not reserve(path,now,"bytes",needed,paced=True):
                        paused = ("bytes",needed)
                        break
                    credit += needed
                    try:
                        raw = ws.recv(timeout=5)
                    except TimeoutError:
                        continue
                    except Exception:
                        # A failed/oversized receive can already have consumed bytes.
                        # Conservatively spend reserved headroom before reconnecting.
                        credit = max(0,credit-MAX_MESSAGE)
                        raise
                    received = clock()
                    credit -= len(raw.encode("utf-8") if isinstance(raw,str) else raw)
                    if utc_day(received) != day:
                        break
                    try:
                        payload = json.loads(raw)
                        if isinstance(payload,dict) and payload.get("error"):
                            error=payload["error"]
                            raise RPCError(error.get("code") if isinstance(error,dict) else None)
                        sig = candidate_signature(payload)
                    except (ValueError,TypeError,AttributeError):
                        continue
                    if isinstance(payload,dict) and payload.get("id")==1 and type(payload.get("result")) is int:
                        update("stream subscribed")
                    if sig:
                        stream_backoff=5 # valid event proves the subscription is delivering
                    if not sig or sig in seen or received-last_lookup<2 or received<rpc_not_before:
                        continue
                    if not reserve(path,received,"lookups",1,paced=True):
                        paused = ("lookups",1)
                        break
                    last_lookup = received
                    seen.add(sig)
                    if len(seen)>DAILY_LOOKUPS:
                        seen.clear()
                    try:
                        tx = rpc(key,sig)
                        verified = clock()
                        block_time = tx.get("blockTime") if isinstance(tx,dict) else None
                        if not isinstance(block_time,(int,float)) or not 0<block_time<=verified+5:
                            block_time = None
                        if tx is None:
                            update("stream live; lookup not yet available","lookup_errors")
                            print("Early launch lookup returned no transaction; skipped.",flush=True)
                            continue
                        update("stream live")
                        for mint in create_mints(tx):
                            save_launch(path,mint,sig,block_time,received,verified)
                            update("stream live","launches")
                            print(f"Early launch observed: {mint} | Pump confirmed creation",flush=True)
                    except Exception as exc:
                        code=error_code(exc)
                        if code in (401,403):
                            update("RPC access denied; paused","lookup_errors")
                            print(f"Early launch lookup access denied: {safe_error(exc)}; discovery stopped.",flush=True)
                            return
                        rate_limited=code in (429,-32005)
                        if rate_limited:
                            rpc_not_before=clock()+60
                        update("stream live; RPC cooling down" if rate_limited else "stream live; lookup failed","lookup_errors")
                        print(f"Early launch lookup failed: {safe_error(exc)}; "
                              + ("RPC lookup paused 60s; stream retained." if rate_limited else "stream retained; skipping transaction."),flush=True)
            if paused and not stop.is_set():
                pause(clock(),*paused)
                continue
        except Exception as exc:
            code=error_code(exc)
            update("stream reconnecting","stream_errors")
            if code in (401,403):
                update("stream access denied; paused")
                print(f"Early discovery stream access denied: {safe_error(exc)}; stopped.",flush=True)
                return
            delay=max(60,stream_backoff) if code in (429,-32005) else stream_backoff
            print(f"Early discovery stream unavailable: {safe_error(exc)}; retry in {delay}s.",flush=True)
            stop.wait(delay)
            stream_backoff=min(120,stream_backoff*2)
            continue
        stop.wait(5)
