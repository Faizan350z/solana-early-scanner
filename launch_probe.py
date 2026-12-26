"""Opt-in, bounded Pump.fun confirmed-launch observation. No trading or alerts."""
import base64
import binascii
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
MAX_CANDIDATES = 12000
CANDIDATE_RETENTION = 7200
PRIORITY_AGE = 600
BACKGROUND_AGE = 120
LOOKUP_SPACING = 288
BACKGROUND_SPACING = 900
CREATE_EVENT = bytes([27,114,169,77,222,235,99,118])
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


def encode58(raw):
    n = int.from_bytes(raw,"big")
    out = ""
    while n:
        n, digit = divmod(n,58)
        out = BASE58[digit] + out
    return "1"*(len(raw)-len(raw.lstrip(b"\0"))) + out


def event_mint(encoded):
    """Decode only the stable documented CreateEvent prefix; never trust metadata."""
    if len(encoded)>8192:
        return None
    try:
        raw = base64.b64decode(encoded,validate=True)
        if raw[:8] != CREATE_EVENT:
            return None
        pos=8
        # Borsh name, symbol and URI; bounds checked before skipping.
        for maximum in (256,128,2048):
            if pos+4>len(raw):
                return None
            length=int.from_bytes(raw[pos:pos+4],"little")
            pos+=4
            if length>maximum or pos+length>len(raw):
                return None
            pos+=length
        # Four public keys, timestamp and four reserve/supply fields.
        if len(raw)<pos+4*32+5*8:
            return None
        mint=raw[pos:pos+32]
        return encode58(mint) if any(mint) else None
    except (ValueError,binascii.Error):
        return None


INVOKE = re.compile(r"Program ([1-9A-HJ-NP-Za-km-z]{32,44}) invoke \[(\d+)\]\Z")
FINISH = re.compile(r"Program ([1-9A-HJ-NP-Za-km-z]{32,44}) (success|failed:.*)\Z")


def event_candidates(payload):
    """Only events emitted in a successful Pump create invocation are candidates.
    A provider notification is not full transaction verification.
    """
    sig=candidate_signature(payload)
    if not sig:
        return None, []
    value=payload["params"]["result"]["value"]
    if "err" not in value:
        return None, []
    stack=[]
    found=set()
    for line in value["logs"]:
        if not isinstance(line,str):
            return sig,[]
        invoke=INVOKE.fullmatch(line)
        if invoke:
            program,depth=invoke.groups()
            if int(depth)!=len(stack)+1 or len(stack)>=64:
                return sig,[]
            stack.append({"program":program,"create":False,"mints":set()})
            continue
        finish=FINISH.fullmatch(line)
        if finish:
            program,status=finish.groups()
            if not stack or stack[-1]["program"]!=program:
                return sig,[]
            frame=stack.pop()
            if status=="success":
                if stack:
                    stack[-1]["mints"].update(frame["mints"])
                else:
                    found.update(frame["mints"])
            continue
        if not stack or stack[-1]["program"]!=PROGRAM:
            continue
        frame=stack[-1]
        if line in ("Program log: Instruction: Create","Program log: Instruction: CreateV2"):
            frame["create"]=True
        elif line.startswith("Program data: ") and frame["create"]:
            mint=event_mint(line[len("Program data: "):])
            if mint:
                frame["mints"].add(mint)
    # Truncated/malformed invocations are not treated as decoded events.
    return sig,sorted(found) if not stack else []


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
    v=payload
    for field in ("params","result","value"):
        v=v.get(field) if isinstance(v,dict) else None
    if not isinstance(v,dict):
        return None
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
        CREATE TABLE IF NOT EXISTS launch_candidates(signature TEXT NOT NULL, mint TEXT NOT NULL,
            received_at REAL NOT NULL, attempted INTEGER NOT NULL DEFAULT 0,
            rejected INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(signature,mint));
        CREATE INDEX IF NOT EXISTS candidates_mint ON launch_candidates(mint,received_at);
        CREATE TABLE IF NOT EXISTS launch_priority(mint TEXT PRIMARY KEY, score REAL NOT NULL, queued_at REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS verification_schedule(id INTEGER PRIMARY KEY CHECK(id=1),
            last_attempt REAL, last_background REAL);
        INSERT OR IGNORE INTO verification_schedule(id) VALUES(1);
        CREATE TABLE IF NOT EXISTS preliminary_matches(pool TEXT PRIMARY KEY, seen_at REAL NOT NULL);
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
        db.execute("DELETE FROM launch_candidates WHERE received_at<?",(now-CANDIDATE_RETENTION,))
        db.execute("DELETE FROM launch_candidates WHERE rowid IN (SELECT rowid FROM launch_candidates ORDER BY received_at DESC LIMIT -1 OFFSET ?)",(MAX_CANDIDATES,))
        db.execute("DELETE FROM launch_priority WHERE queued_at<?",(now-PRIORITY_AGE,))
        db.execute("DELETE FROM preliminary_matches WHERE seen_at<?",(now-RETENTION,))


def save_candidates(path,sig,mints,received):
    with connect_db(path) as db:
        # Replays never reset the attempted state or first receipt.
        # Preserve signature-only fallback, but don't add it again after a decode.
        if not mints and db.execute("SELECT 1 FROM launch_candidates WHERE signature=?",(sig,)).fetchone():
            return 0
        rows=[(sig,mint,received) for mint in (mints or [""])]
        count=0
        for row in rows:
            count+=db.execute("""INSERT OR IGNORE INTO launch_candidates(signature,mint,received_at,attempted)
                VALUES(?,?,?,COALESCE((SELECT MAX(attempted) FROM launch_candidates WHERE signature=?),0))""",
                (*row,sig)).rowcount
        return count


def prioritize(path,mint,score,now):
    if not valid_address(mint):
        return
    with connect_db(path) as db:
        db.execute("""INSERT INTO launch_priority VALUES(?,?,?)
            ON CONFLICT(mint) DO UPDATE SET score=MAX(score,excluded.score),queued_at=excluded.queued_at""",
                   (mint,float(score),now))


def claim_candidate(path,now):
    """Atomically select and reserve one lookup, with persisted spacing and cap."""
    with connect_db(path) as db:
        db.execute("BEGIN IMMEDIATE")
        schedule=db.execute("SELECT * FROM verification_schedule WHERE id=1").fetchone()
        last=schedule["last_attempt"]
        if last is not None and now-last<LOOKUP_SPACING:
            return None,"lookup spacing"
        day=utc_day(now)
        db.execute("INSERT OR IGNORE INTO budget(day) VALUES(?)",(day,))
        used=db.execute("SELECT lookups FROM budget WHERE day=?",(day,)).fetchone()[0]
        if used>=paced_limit(now,DAILY_LOOKUPS):
            return None,"lookup budget paced"
        row=db.execute("""SELECT c.* FROM launch_candidates c JOIN launch_priority p ON c.mint=p.mint
            WHERE c.attempted=0 AND c.rejected=0 AND c.received_at>=? AND p.queued_at>=?
              AND NOT EXISTS(SELECT 1 FROM launches l WHERE l.mint=c.mint)
            ORDER BY p.score DESC,c.received_at DESC LIMIT 1""",
            (now-PRIORITY_AGE,now-PRIORITY_AGE)).fetchone()
        background=row is None
        if background:
            last_bg=schedule["last_background"]
            if last_bg is not None and now-last_bg<BACKGROUND_SPACING:
                return None,"waiting for prioritized candidate"
            row=db.execute("""SELECT c.* FROM launch_candidates c WHERE attempted=0 AND rejected=0
                AND received_at>=? AND NOT EXISTS(SELECT 1 FROM launches l WHERE l.mint=c.mint)
                ORDER BY (mint!='') DESC,received_at DESC LIMIT 1""",(now-BACKGROUND_AGE,)).fetchone()
        if row is None:
            return None,"waiting for fresh candidate"
        db.execute("UPDATE budget SET lookups=lookups+1 WHERE day=?",(day,))
        db.execute("UPDATE launch_candidates SET attempted=1 WHERE signature=?",(row["signature"],))
        db.execute("UPDATE verification_schedule SET last_attempt=?,last_background=CASE WHEN ? THEN ? ELSE last_background END WHERE id=1",
                   (now,background,now))
        return dict(row),("background sample" if background else "prioritized pool")


def reject_unmatched(path,sig,mints):
    with connect_db(path) as db:
        for row in db.execute("SELECT mint FROM launch_candidates WHERE signature=? AND mint!=''",(sig,)).fetchall():
            if row["mint"] not in mints:
                db.execute("UPDATE launch_candidates SET rejected=1 WHERE signature=? AND mint=?",(sig,row["mint"]))


def save_launch(path, mint, sig, block_time, received, verified):
    with connect_db(path) as db:
        return db.execute("INSERT OR IGNORE INTO launches VALUES(?,?,?,?,?)",(mint,sig,block_time,received,verified)).rowcount==1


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
            else:
                preliminary=db.execute("""SELECT p.*,c.received_at FROM pools p JOIN launch_candidates c
                    ON c.mint=p.mint WHERE p.pool=? AND p.mint=? AND c.rejected=0
                    ORDER BY c.received_at ASC LIMIT 1""",(pool,mint)).fetchone()
                if preliminary:
                    record=dict(preliminary)
                    record.update(verified_at=None,block_time=None)
                    matches[pool]=record
                    if db.execute("INSERT OR IGNORE INTO preliminary_matches VALUES(?,?)",(pool,now)).rowcount:
                        print(f"Preliminary launch comparison (UNVERIFIED): {mint} | receipt lead "
                              f"{record['seen_at']-record['received_at']:+.1f}s",flush=True)
    return matches


def launch_line(match, now):
    if not match:
        return "Launch stream: not matched (limited sample)."
    if match["verified_at"] is None:
        lead=match["seen_at"]-match["received_at"]
        return f"Launch event: preliminary / UNVERIFIED | receipt vs pool sighting: {lead:+.0f}s lead"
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


def verify_once(key,path,now,*,clock=time.time,rpc=lookup,health=None):
    def update(state,event=None):
        if health is not None:
            health.verification(state,event,clock())
    row,reason=claim_candidate(path,now)
    if row is None:
        update(reason)
        return True
    sig=row["signature"]
    try:
        tx=rpc(key,sig)
        verified=clock()
        if not isinstance(tx,dict):
            update("lookup unavailable","lookup_errors")
            print("Early launch lookup returned no transaction; skipped.",flush=True)
            return True
        mints=create_mints(tx)
        if not mints:
            # Incomplete parsed responses are not evidence against a candidate.
            update("no verified create instruction","lookup_errors")
            return True
        reject_unmatched(path,sig,mints)
        block_time=tx.get("blockTime")
        if not isinstance(block_time,(int,float)) or not 0<block_time<=verified+5:
            block_time=None
        for mint in mints:
            if save_launch(path,mint,sig,block_time,row["received_at"],verified):
                update(reason,"launches")
                print(f"Early launch observed: {mint} | Pump confirmed creation ({reason})",flush=True)
        return True
    except Exception as exc:
        code=error_code(exc)
        update("access denied; stopped" if code in (401,403) else "lookup failed","lookup_errors")
        print(f"Early launch lookup failed: {safe_error(exc)}; verification isolated.",flush=True)
        # The 288-second reservation spacing is longer than the previous cooldown.
        return code not in (401,403)


def verification_worker(env,path,stop,*,clock=time.time,rpc=lookup,health=None):
    key=env.get("HELIUS_API_KEY","").strip()
    if not key:
        if health is not None:
            health.verification("missing Helius key")
        return
    while not stop.is_set():
        try:
            if not verify_once(key,path,clock(),clock=clock,rpc=rpc,health=health):
                return
        except Exception as exc:
            if health is not None:
                health.verification("local verification error","lookup_errors")
            print(f"Early verification unavailable: {safe_error(exc)}",flush=True)
        stop.wait(5)


def worker(env, path, stop, *, clock=time.time, connector=None, health=None):
    def update(state=None,event=None,count=1):
        if health is not None:
            health.discovery(state,event,clock(),count=count)
    key=env.get("HELIUS_API_KEY","").strip()
    if not key:
        update("missing Helius key")
        return
    if connector is None:
        try:
            from websockets.sync.client import connect
            connector=connect
        except ImportError:
            update("WebSocket dependency missing")
            return
    url="wss://mainnet.helius-rpc.com/?"+urlencode({"api-key":key})
    print("Early discovery V3 enabled (preliminary candidates; independent paced verification; no real trades).",flush=True)
    credit=0
    day=None
    stream_backoff=5
    next_tidy=0
    def pause(now,needed):
        resume=pause_until(path,now,"bytes",needed)
        stamp=datetime.fromtimestamp(resume,timezone.utc).strftime("%H:%M UTC")
        update(f"stream budget paced; next check {stamp}")
        print(f"Early discovery stream budget paced; next check {stamp}.",flush=True)
        stop.wait(max(1,resume-now))
    while not stop.is_set():
        try:
            now=clock()
            tidy(path,now)
            next_tidy=now+60
            if utc_day(now)!=day:
                day,credit=utc_day(now),0
            needed=stream_reservation(credit)
            if needed and not reserve(path,now,"bytes",needed,paced=True):
                pause(now,needed)
                continue
            credit+=needed
            update("connecting")
            paused=None
            with connector(url,open_timeout=5,close_timeout=1,max_size=MAX_MESSAGE,max_queue=4) as ws:
                ws.send(json.dumps({"jsonrpc":"2.0","id":1,"method":"logsSubscribe",
                    "params":[{"mentions":[CREATION_ACCOUNT]},{"commitment":"confirmed"}]}))
                while not stop.is_set():
                    now=clock()
                    if utc_day(now)!=day:
                        break
                    if now>=next_tidy:
                        tidy(path,now)
                        next_tidy=now+60
                    needed=stream_reservation(credit)
                    if needed and not reserve(path,now,"bytes",needed,paced=True):
                        paused=needed
                        break
                    credit+=needed
                    try:
                        raw=ws.recv(timeout=5)
                    except TimeoutError:
                        continue
                    except Exception:
                        credit=max(0,credit-MAX_MESSAGE)
                        raise
                    received=clock()
                    credit-=len(raw.encode("utf-8") if isinstance(raw,str) else raw)
                    if utc_day(received)!=day:
                        break
                    try:
                        payload=json.loads(raw)
                        if isinstance(payload,dict) and payload.get("error"):
                            error=payload["error"]
                            raise RPCError(error.get("code") if isinstance(error,dict) else None)
                        sig,mints=event_candidates(payload)
                    except (ValueError,TypeError,AttributeError):
                        continue
                    if isinstance(payload,dict) and payload.get("id")==1 and type(payload.get("result")) is int:
                        update("stream subscribed")
                    if sig:
                        stream_backoff=5
                        count=save_candidates(path,sig,mints,received)
                        if count:
                            update("stream live","candidates" if mints else "signature_only",count)
            if paused and not stop.is_set():
                pause(clock(),paused)
                continue
        except Exception as exc:
            code=error_code(exc)
            update("stream reconnecting","stream_errors")
            if code in (401,403):
                update("stream access denied; stopped")
                print(f"Early discovery stream access denied: {safe_error(exc)}; stopped.",flush=True)
                return
            delay=max(60,stream_backoff) if code in (429,-32005) else stream_backoff
            print(f"Early discovery stream unavailable: {safe_error(exc)}; retry in {delay}s.",flush=True)
            stop.wait(delay)
            stream_backoff=min(120,stream_backoff*2)
            continue
        stop.wait(5)
