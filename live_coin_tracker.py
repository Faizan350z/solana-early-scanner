"""Independent, read-only Telegram monitor. No wallet keys, signing or trading."""
import json
import math
import re
import time
from datetime import datetime, timezone
from urllib.request import Request, urlopen
from urllib.error import HTTPError, URLError
import socket
from urllib.parse import urlencode, urlsplit
import scanner
from uuid import uuid4

MARKET_INTERVAL=15
TRADE_INTERVAL=90
SECURITY_INTERVAL=300
MAX_WATCHES=3
MAX_OUTBOX=100
CHAIN_ALIASES={"sol":"solana","solana":"solana","bsc":"bsc","bnb":"bsc"}
SOL=re.compile(r"[1-9A-HJ-NP-Za-km-z]{32,44}\Z")
EVM=re.compile(r"0x[0-9a-fA-F]{40}\Z")
EVM_POOL=re.compile(r"0x(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})\Z")
HELP=("🔎 LIVE COIN TRACKER — read only\n"
      "/watch bsc ADDRESS — monitor a token\n"
      "/track bsc ADDRESS ENTRY INVESTED STOP TARGET — record an existing position\n"
      "Use solana or bsc. Prices/invested are USD; use - for no stop or target.\n"
      "/status — current tracked positions\n/list — tracked addresses\n"
      "/stop bsc ADDRESS — remove tracking (does not sell)\n"
      "No wallet connection, orders or execution. Price estimates exclude exit fees.")


def config(env):
    if env.get("LIVE_TRACKER_ENABLED","false").strip().lower()!="true":
        return None
    token=env.get("LIVE_TELEGRAM_BOT_TOKEN","").strip()
    chat=env.get("LIVE_TELEGRAM_CHAT_ID",env.get("TELEGRAM_CHAT_ID","")).strip()
    db=env.get("PAPER_DATABASE_URL","").strip()
    if (not token or token in {env.get("TELEGRAM_BOT_TOKEN","").strip(),env.get("DEV_TELEGRAM_BOT_TOKEN","").strip()}
            or not chat.isdigit() or not db):
        raise ValueError("Need separate live bot token, private numeric chat ID and existing paper DB")
    return token,chat,db


def address(chain,value,pool=False):
    if not isinstance(value,str):
        return None
    pattern=SOL if chain=="solana" else EVM_POOL if pool else EVM
    if not pattern.fullmatch(value):
        return None
    return value if chain=="solana" else value.lower()


def positive(value):
    try:
        n=float(value)
        return n if not isinstance(value,bool) and math.isfinite(n) and 1e-30<=n<=1e15 else None
    except (ValueError,TypeError,OverflowError):
        return None


def request_json(url,params=None,headers=None,post=False,timeout=4):
    data=json.dumps(params).encode() if post else None
    if params and not post:
        url+="?"+urlencode(params)
    req=Request(url,data=data,headers={"Accept":"application/json","Content-Type":"application/json",
                "User-Agent":"ReadOnlyCoinMonitor/1.0",**(headers or {})})
    if urlsplit(req.full_url).hostname in scanner.PUBLIC_DATA_HOSTS:
        return scanner.public_data_json(req,timeout=timeout,opener=urlopen,max_bytes=2_000_000)
    with urlopen(req,timeout=timeout) as response:
        return json.loads(response.read(2_000_000))


def telegram_failure(exc):
    """Bounded, credential-free diagnostics; never format the raw exception/URL."""
    if isinstance(exc, HTTPError):
        status = exc.code
        category = {401:"unauthorized", 403:"forbidden", 409:"conflict/webhook-or-other-poller",
                    429:"rate-limited"}.get(status,"http")
        return f"HTTP {status} ({category})"
    if isinstance(exc, URLError):
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            return "network timeout"
        if isinstance(reason, socket.gaierror):
            return "DNS failure"
        if isinstance(reason, OSError) and type(reason.errno) is int:
            return f"network OS error {reason.errno}"
        return "network unavailable"
    if isinstance(exc, TimeoutError):
        return "network timeout"
    return type(exc).__name__


def retry_delay(failures, exc):
    delay = min(120, 20 * 2 ** min(max(failures-1,0),3))
    if isinstance(exc, HTTPError) and exc.code == 429 and exc.headers:
        try:
            delay = max(delay, int(exc.headers.get("Retry-After", 0)))
        except (TypeError, ValueError):
            pass
    # Unauthorized/conflicting configurations need attention, not rapid retries.
    if isinstance(exc, HTTPError) and exc.code in (401,403,409):
        delay = max(delay,120)
    return delay


def telegram(token,method,params):
    response=request_json("https://api.telegram.org/bot"+token+"/"+method,params,post=True,timeout=8)
    if not isinstance(response,dict) or response.get("ok") is not True:
        raise RuntimeError("Telegram request rejected")
    return response.get("result")


def market(chain,mint,pinned=None):
    rows=request_json(f"https://api.dexscreener.com/token-pairs/v1/{chain}/{mint}")
    if not isinstance(rows,list):
        raise ValueError("No market list")
    valid=[]
    for row in rows:
        if not isinstance(row,dict) or row.get("chainId")!=chain:
            continue
        if address(chain,(row.get("baseToken") or {}).get("address"))!=mint:
            continue
        pool=address(chain,row.get("pairAddress"),pool=True)
        price=positive(row.get("priceUsd"))
        liq=positive((row.get("liquidity") or {}).get("usd"))
        if not pool or price is None or liq is None or (pinned and pool!=pinned):
            continue
        symbol=" ".join(str((row.get("baseToken") or {}).get("symbol","?")).split())[:30]
        valid.append({"pool":pool,"price":price,"liquidity":liq,"symbol":symbol})
    if not valid:
        raise ValueError("Exact base-token pool unavailable")
    return max(valid,key=lambda r:r["liquidity"])


def security(chain,mint):
    if chain=="solana":
        # Use the existing scanner's read-only provider and field conventions.
        import scanner
        r=scanner.rugcheck_report(mint,timeout=4)
        if not r.get("available"):
            raise ValueError("Security unavailable")
        flags=[str(x.get("name","Reported risk"))[:70] for x in r.get("risks",[]) if isinstance(x,dict)]
        for key in ("mint","freeze"):
            if not r.get(key+"_authority_known"):
                flags.append(key+" authority unknown")
            elif r.get(key+"_authority") is not None:
                flags.append(key+" authority active")
        owners=[h.get("owner") for h in r.get("top_holders",[]) if isinstance(h,dict)]
        creator=r.get("creator")
    else:
        payload=request_json("https://api.gopluslabs.io/api/v1/token_security/56",{"contract_addresses":mint})
        r=(payload.get("result") or {}).get(mint) if isinstance(payload,dict) else None
        if not isinstance(r,dict) or not r:
            raise ValueError("Security unavailable")
        keys=("is_honeypot","is_mintable","can_take_back_ownership","owner_change_balance","is_blacklisted","transfer_pausable")
        flags=[k for k in keys if str(r.get(k))=="1"]
        unknown=[k for k in keys if str(r.get(k)) not in ("0","1")]
        if unknown:
            flags.append("Incomplete contract checks: "+", ".join(unknown))
        owners=[h.get("address") for h in r.get("holders",[]) if isinstance(h,dict)]
        creator=r.get("creator_address")
    return {"flags":flags[:10],"creator":address(chain,creator),
            "owners":list(dict.fromkeys(a for v in owners if (a:=address(chain,v))))[:10]}


def trades(chain,mint,pool,sec,liq,now):
    payload=request_json(f"https://api.geckoterminal.com/api/v2/networks/{chain}/pools/{pool}/trades")
    rows=payload.get("data") if isinstance(payload,dict) else None
    if not isinstance(rows,list):
        raise ValueError("Trade sample unavailable")
    buy=sell=creator_sell=owner_sell=largest=0.0
    seen=set()
    newest=None
    missing_sender=0
    for row in rows[:300]:
        if not isinstance(row,dict) or not isinstance(row.get("attributes"),dict):
            continue
        a=row["attributes"]
        try:
            stamp=datetime.fromisoformat(a["block_timestamp"].replace("Z","+00:00")).timestamp()
        except (KeyError,TypeError,ValueError,AttributeError):
            continue
        if not 0<=now-stamp<=120 or a.get("is_anomalous") is True:
            continue
        fr=address(chain,a.get("from_token_address"))
        to=address(chain,a.get("to_token_address"))
        usd=positive(a.get("volume_in_usd"))
        key=row.get("id")
        if not isinstance(key,str) or not key or key in seen or not usd or not fr or not to or fr==to:
            continue
        if mint not in (fr,to):
            continue
        seen.add(key)
        newest=max(newest or stamp,stamp)
        sender=address(chain,a.get("tx_from_address"))
        if not sender:
            missing_sender+=1
        if to==mint:
            buy+=usd
        else:
            sell+=usd
            largest=max(largest,usd)
            if sender and sender==sec.get("creator"):
                creator_sell+=usd
            if sender and sender in sec.get("owners",[]):
                owner_sell+=usd
    return {"rows":len(seen),"buy":buy,"sell":sell,"largest_sell":largest,
            "creator_sell":creator_sell,"owner_sell":owner_sell,
            "missing_sender":missing_sender,"newest":newest,
            "threshold":max(250,liq*.02),"at":now,
            "creator_known":bool(sec.get("creator")),"holders_known":bool(sec.get("owners"))}


class Store:
    def __init__(self,conn,postgres=False):
        self.conn=conn
        self.postgres=postgres
        self.sql("CREATE TABLE IF NOT EXISTS live_watch_v1 (id TEXT PRIMARY KEY, payload TEXT NOT NULL)")
        self.sql("CREATE TABLE IF NOT EXISTS live_control_v1 (id TEXT PRIMARY KEY, val BIGINT NOT NULL)")
        self.sql("CREATE TABLE IF NOT EXISTS live_outbox_v1 (id TEXT PRIMARY KEY, created DOUBLE PRECISION NOT NULL, message TEXT NOT NULL)")
        self.conn.commit()

    def sql(self,q,args=()):
        c=self.conn.cursor()
        c.execute(q.replace("?", "%s") if self.postgres else q,args)
        return c

    def states(self):
        return [json.loads(r[0]) for r in self.sql("SELECT payload FROM live_watch_v1 ORDER BY id").fetchall()]

    def get(self,key):
        row=self.sql("SELECT payload FROM live_watch_v1 WHERE id=?",(key,)).fetchone()
        return json.loads(row[0]) if row else None

    def save(self,s):
        self.sql("INSERT INTO live_watch_v1 VALUES(?,?) ON CONFLICT(id) DO UPDATE SET payload=excluded.payload",
                 (s["id"],json.dumps(s,allow_nan=False)))

    def queue(self,msg,now):
        if self.sql("SELECT COUNT(*) FROM live_outbox_v1").fetchone()[0]>=MAX_OUTBOX:
            # Bounded outage backlog; drop oldest notification, never affect scanner.
            old=self.sql("SELECT id FROM live_outbox_v1 ORDER BY created,id LIMIT 1").fetchone()
            self.sql("DELETE FROM live_outbox_v1 WHERE id=?",(old[0],))
        self.sql("INSERT INTO live_outbox_v1 VALUES(?,?,?)",(uuid4().hex,now,msg[:3900]))

    def offset(self):
        row=self.sql("SELECT val FROM live_control_v1 WHERE id='offset'").fetchone()
        return row[0] if row else 0

    def set_offset(self,n):
        self.sql("INSERT INTO live_control_v1 VALUES('offset',?) ON CONFLICT(id) DO UPDATE SET val=excluded.val",(n,))


def fmt(n):
    return f"${n:.8g}"


def status(s,now):
    snap=s.get("market")
    lines=[f"{s['chain'].upper()} | {s.get('symbol',s['mint'][:8])}",f"CA: {s['mint']}"]
    if not snap:
        lines.append("Market observation unavailable.")
    else:
        age=max(0,now-snap["at"])
        lines.append(f"Displayed pool price {fmt(snap['price'])} | receipt {age:.0f}s ago"+(" | STALE" if age>45 else ""))
        lines.append(f"Pool liquidity ${snap['liquidity']:,.0f}")
        if s.get("entry"):
            est=s["invested"]*snap["price"]/s["entry"]
            lines.append(f"Estimated value ${est:.2f} | P/L ${est-s['invested']:+.2f} ({(snap['price']/s['entry']-1)*100:+.2f}%)")
            lines.append(f"Entry {fmt(s['entry'])} | Stop {fmt(s['stop']) if s.get('stop') else 'off'} | Target {fmt(s['target']) if s.get('target') else 'off'}")
    sec=s.get("security")
    if sec and now-sec["at"]<=600:
        lines.append("Reported security: "+("; ".join(sec["flags"]) if sec["flags"] else "No selected flags returned; not certified")+" | receipt age "+str(int(now-sec["at"]))+"s")
    else:
        lines.append("Security unavailable; developer/holder attribution unknown.")
    flow=s.get("flow")
    if flow and flow["rows"] and now-flow.get("at",0)<=180:
        lines.append(f"Recent pool sample: {flow['rows']} rows | buys/sells ${flow['buy']:.0f}/${flow['sell']:.0f} | largest sell ${flow['largest_sell']:.0f}")
        creator = fmt(flow["creator_sell"]) if flow.get("creator_known") and not flow["missing_sender"] else "unknown/partial"
        holders = fmt(flow["owner_sell"]) if flow.get("holders_known") and not flow["missing_sender"] else "unknown/partial"
        lines.append(f"Reported creator/top-holder sampled sells: {creator}/{holders}; {flow['missing_sender']} missing senders. Sample age {now-flow['at']:.0f}s.")
    else:
        lines.append("No usable recent pool trade sample.")
    lines.append("Displayed prices and partial samples, not executable quotes or predictions.")
    return "\n".join(lines)


def command(store,text,now):
    parts=text.split()
    if not parts:
        return HELP
    cmd=parts[0].split("@",1)[0].lower()
    if cmd in ("/start","/help"):
        return HELP
    if cmd in ("/list","/status"):
        ss=store.states()
        return "\n\n".join(status(s,now) if cmd=="/status" else s["id"] for s in ss) or "Nothing tracked. "+HELP
    expected=7 if cmd=="/track" else 3
    if cmd not in ("/track","/watch","/stop") or len(parts)!=expected:
        return HELP
    chain=CHAIN_ALIASES.get(parts[1].lower())
    mint=address(chain,parts[2]) if chain else None
    if not mint:
        return "Invalid chain/address. Use solana or bsc and the full contract."
    key=chain+":"+mint
    if cmd=="/stop":
        store.sql("DELETE FROM live_watch_v1 WHERE id=?",(key,))
        return "Tracking removed. No sale or transaction was made."
    entry=invested=stop=target=None
    if cmd=="/track":
        entry,invested,stop,target=(positive(v) if v!="-" else None for v in parts[3:])
        if (not entry or not invested or invested>1e6 or (parts[5]!="-" and not stop)
                or (parts[6]!="-" and not target) or (stop and target and stop>=target)):
            return "Invalid values. Use positive entry/invested, stop below target if both set (or -)."
    s=store.get(key)
    if s is None and len(store.states())>=MAX_WATCHES:
        return "Tracker limit reached (3 tokens). Remove one using /stop."
    # Explicit /track replaces existing manual parameters. /watch never erases a position.
    if s and cmd=="/watch":
        return "Already tracked. "+status(s,now)
    s={"id":key,"chain":chain,"mint":mint,"entry":entry,"invested":invested,"stop":stop,
       "target":target,"created":now,"market_due":now,"security_due":now,"trade_due":now,
       "alerts":{},"reviewed":False}
    store.save(s)
    return "Tracking added: "+key+"\nPrice monitoring starts shortly. No transaction was made."


def alert(store,s,kind,message,now,cooldown=180):
    last=s["alerts"].get(kind)
    if last is None or now-last>=cooldown:
        s["alerts"][kind]=now
        store.queue("⚠️ LIVE COIN — "+message+"\n"+status(s,now),now)


def update_market(store,s,observed,now):
    old=s.get("market")
    s["market"]=dict(observed,at=now)
    s["symbol"]=observed["symbol"]
    price=observed["price"]
    for name,threshold,breached in (("STOP",s.get("stop"),lambda t:price<=t),("TARGET",s.get("target"),lambda t:price>=t)):
        if threshold and breached(threshold):
            if not s.get(name+"_active"):
                alert(store,s,name,f"Your {name.lower()} threshold crossed",now,0)
                s[name+"_active"]=True
        elif threshold and (price>threshold*1.01 if name=="STOP" else price<threshold*.99):
            s[name+"_active"]=False
    if old and old["pool"]==observed["pool"] and 0<now-old["at"]<=45:
        if price<=old["price"]*.92:
            alert(store,s,"rapid","Displayed price dropped at least 8% between recent receipts",now)
        if observed["liquidity"]<=old["liquidity"]*.8:
            alert(store,s,"liq","Reported pool liquidity fell at least 20%",now)
    if not old:
        store.queue("✅ LIVE COIN — FIRST OBSERVATION\n"+status(s,now),now)
    if not s["reviewed"] and now-s["created"]>=60:
        s["reviewed"]=True
        store.queue("🔎 LIVE COIN — FIRST-MINUTE REVIEW (timing approximate)\n"+status(s,now),now)
    s["market_due"]=now+MARKET_INTERVAL


def process_updates(store,updates,chat,now):
    for u in sorted((x for x in updates if isinstance(x,dict) and type(x.get("update_id")) is int),key=lambda x:x["update_id"]):
        if u["update_id"]<store.offset():
            continue
        m=u.get("message") or {}
        sender=m.get("from") or {}
        ch=m.get("chat") or {}
        if (ch.get("type")=="private" and str(ch.get("id"))==chat and str(sender.get("id"))==chat
                and not sender.get("is_bot") and isinstance(m.get("text"),str)):
            if isinstance(m.get("date"),int) and 0<=now-m["date"]<=600:
                store.queue(command(store,m["text"][:1024],now),now)
        store.set_offset(u["update_id"]+1)
        store.conn.commit()


def open_store(db):
    import psycopg
    conn=psycopg.connect(db,connect_timeout=4)
    try:
        if not conn.execute("SELECT pg_try_advisory_lock(671205, 1002)").fetchone()[0]:
            raise RuntimeError("Another live tracker holds lock")
        return Store(conn,True)
    except Exception:
        conn.close()
        raise


def worker(env,stop):
    try:
        cfg=config(env)
    except ValueError:
        print("Live tracker disabled: separate bot token/private chat/database required.",flush=True)
        return
    if cfg is None:
        return
    token,chat,db=cfg
    store=None
    next_poll=0
    next_delivery=0
    poll_failures=delivery_failures=0
    poll_ok=poll_errors=sent=send_errors=0
    last_poll_ok=None
    next_health=time.monotonic()+60
    print("Live coin tracker enabled (read-only; independent bot).",flush=True)
    while not stop.is_set():
        try:
            if store is None:
                store=open_store(db)
                print("Live coin tracker database connected.",flush=True)
            now=time.time()
            # All market checks first. One request per due watch, pinned pool.
            for s in store.states():
                if stop.is_set():
                    break
                if s["market_due"]>now:
                    continue
                try:
                    obs=market(s["chain"],s["mint"],(s.get("market") or {}).get("pool"))
                    update_market(store,s,obs,time.time())
                except Exception as exc:
                    s["market_due"]=time.time()+30
                    alert(store,s,"unavailable","Market unavailable; previous price may be stale",time.time(),300)
                    print("Live market unavailable: "+type(exc).__name__,flush=True)
                store.save(s)
                store.conn.commit()
            # At most one supplemental request each iteration; do not monopolize the runner.
            for s in store.states():
                if stop.is_set():
                    break
                now=time.time()
                if s["security_due"]<=now:
                    try:
                        sec=security(s["chain"],s["mint"])
                        changed=sec["flags"]!= (s.get("security") or {}).get("flags")
                        s["security"]=dict(sec,at=time.time())
                        if changed and sec["flags"]:
                            alert(store,s,"security","Reported contract/security cautions",time.time(),300)
                    except Exception as exc:
                        s.pop("security",None)
                        print("Live security unavailable: "+type(exc).__name__,flush=True)
                    s["security_due"]=time.time()+SECURITY_INTERVAL
                elif s["trade_due"]<=now and s.get("market"):
                    try:
                        snap=s["market"]
                        sec=s.get("security") or {}
                        if now-sec.get("at",0)>SECURITY_INTERVAL*2:
                            sec={}
                        flow=trades(s["chain"],s["mint"],snap["pool"],sec,snap["liquidity"],now)
                        s["flow"]=flow
                        if flow["creator_sell"]>0 or flow["owner_sell"]>=flow["threshold"] or flow["largest_sell"]>=flow["threshold"]:
                            alert(store,s,"sellflow","Large or reported creator/top-holder selling in recent pool sample",time.time(),180)
                    except Exception as exc:
                        s.pop("flow",None)
                        print("Live trade sample unavailable: "+type(exc).__name__,flush=True)
                    s["trade_due"]=time.time()+TRADE_INTERVAL
                else:
                    continue
                store.save(s)
                store.conn.commit()
                break
            if time.monotonic()>=next_poll and not stop.is_set():
                try:
                    updates=telegram(token,"getUpdates",{"offset":store.offset(),"limit":20,"timeout":0,"allowed_updates":["message"]})
                    if not isinstance(updates,list):
                        raise ValueError("Unexpected polling response")
                except Exception as exc:
                    updates=[]
                    poll_errors+=1
                    poll_failures+=1
                    delay=retry_delay(poll_failures,exc)
                    next_poll=time.monotonic()+delay
                    print(f"Live bot polling unavailable: {telegram_failure(exc)}; consecutive={poll_failures}; retry_in={delay}s",flush=True)
                else:
                    if poll_failures:
                        print(f"Live bot polling recovered after {poll_failures} failed attempts.",flush=True)
                    poll_failures=0
                    poll_ok+=1
                    last_poll_ok=time.time()
                    next_poll=time.monotonic()+5
                process_updates(store,updates,chat,time.time())
            row=store.sql("SELECT id,message FROM live_outbox_v1 ORDER BY created,id LIMIT 1").fetchone()
            if row and not stop.is_set() and time.monotonic()>=next_delivery:
                try:
                    telegram(token,"sendMessage",{"chat_id":chat,"text":row[1],"disable_web_page_preview":True})
                except Exception as exc:
                    send_errors+=1
                    delivery_failures+=1
                    delay=retry_delay(delivery_failures,exc)
                    next_delivery=time.monotonic()+delay
                    print(f"Live bot delivery pending: {telegram_failure(exc)}; retry_in={delay}s",flush=True)
                else:
                    delivery_failures=0
                    next_delivery=0
                    sent+=1
                    store.sql("DELETE FROM live_outbox_v1 WHERE id=?",(row[0],))
            store.conn.commit()
            if time.monotonic()>=next_health:
                watches=store.states()
                pending=store.sql("SELECT COUNT(*) FROM live_outbox_v1").fetchone()[0]
                age="never" if last_poll_ok is None else f"{max(0,time.time()-last_poll_ok):.0f}s"
                fresh=sum(1 for s in watches if time.time()-(s.get("market") or {}).get("at",0)<=45)
                print(f"Live tracker heartbeat: polls_ok={poll_ok} polls_failed={poll_errors} last_poll_ok={age} "
                      f"watches={len(watches)} fresh_receipts={fresh} sends_ok={sent} sends_failed={send_errors} pending={pending}",flush=True)
                store.conn.commit()
                next_health=time.monotonic()+1800
        except Exception as exc:
            print("Live tracker unavailable: "+type(exc).__name__,flush=True)
            if store:
                try:
                    store.conn.close()
                except Exception:
                    pass
            store=None
            stop.wait(15)
        stop.wait(2)
    if store:
        store.conn.close()
