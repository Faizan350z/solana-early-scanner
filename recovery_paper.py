"""Bounded, quote-only research on temporarily rejected watchlist candidates."""
import json
import time
from dataclasses import replace
from datetime import datetime, timezone
import auto_strategy as strat
import entry_guard as guard
import scanner
import whale_tracker
from profit_potential import security_snapshot

USDC="EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
MAX_GROUPS_DAY=3
MAX_DATA_GROUPS_DAY=1
MAX_CHECKS=4
MAX_QUOTES=20
RECHECK=30
WINDOW=120
GRACE=30
TARGETS=(60,180,300)
POLICY=replace(strat.POLICY,sample_seconds=30)
FAST_POLICY=replace(strat.POLICY,sample_seconds=10)
FAST_MAX_QUOTES=30

def fast_enabled(env):
    return env.get("RECOVERY_FAST_MONITOR_ENABLED","true").strip().lower()=="true"

def policy_for(s):
    return FAST_POLICY if s.get("monitor_version")==2 else POLICY
ACTIVE=("open","exit_pending")


def enabled(env):
    return env.get("RECOVERY_PAPER_ENABLED","true").strip().lower()=="true"


def day_start(now):
    return int(now)//86400*86400


def money(pnl):
    return f"{pnl/1e6:+.3f} USDC ({pnl/strat.SIZE*100:+.2f}%)"


def cohort_for(s):
    return s.get("recovery_cohort","trade_recovery")


def eligibility(data,decision,now):
    reason=(decision.get("reasons") or [""])[0]
    cohort=cohort_for(decision)
    transient=(cohort=="data_retry" and reason==guard.DATA_RETRY_REASON
               and decision.get("status")=="WAIT"
               and decision.get("diagnostics",{}).get("temporary_provider_failure") is True
               and decision.get("diagnostics",{}).get("phase") in ("market","trades"))
    ordinary=(cohort=="trade_recovery" and reason in guard.RECOVERY_REASONS)
    return (decision.get("recovery_eligible") is True
            and (transient or ordinary)
            and guard.snapshot_gate(data.get("entry_context"),now)["status"]=="PASS"
            and whale_tracker.address(data.get("pool")) is not None
            and (not transient or isinstance(data["entry_context"].get("top_owners"),list)
                 and any(whale_tracker.address(owner) for owner in data["entry_context"]["top_owners"])))


def fresh_security(mint):
    return scanner.rugcheck_report(mint,timeout=4)


def recovery_check(data, prior, *, clock=time.time, market_fetch=guard.fetch_market,
                   trade_fetch=whale_tracker.fetch_trades, security_fetch=fresh_security):
    """Two successive positive observations; no reset of original price/liquidity anchors."""
    c=data["entry_context"]
    try:
        market=market_fetch(data["mint"],data["pool"])
        at=clock()
        observed=guard.market_gate(c,market)
        if observed["status"]!="PASS":
            return {"decision":observed["status"],"reason":observed["reasons"][0],"fatal":observed["status"]=="AVOID"}
        rows=trade_fetch(data["pool"])
        t=clock()
        sample,recent=guard.trade_observations(rows,data,market["liquidity"],datetime.fromtimestamp(t,timezone.utc))
        if guard.known_trade_danger(sample,recent,market["liquidity"]):
            return {"decision":"AVOID","reason":"Creator/large/top-holder selling observed","fatal":True}
        decision=guard.trades_gate(sample,recent,market["liquidity"])
        if decision["status"]!="PASS":
            return {"decision":"WAIT","reason":decision["reasons"][0],"fatal":False}
        if (recent["buy_usd"]<50 or recent["buy_usd"]<1.2*recent["sell_usd"]
                or recent["without_sender"]>.1*recent["rows_checked"]):
            return {"decision":"WAIT","reason":"Buying pressure not strong enough","fatal":False}
        observation={"price":market["price"],"at":at}
        if not prior or not 20<=at-prior["at"]<=60 or market["price"]<prior["price"]*1.01:
            return {"decision":"WAIT","reason":"First favorable snapshot; require a second rising observation",
                    "observation":observation,"fatal":False}
        # Revalidate independent security immediately before any delayed simulated entry.
        report=security_fetch(data["mint"])
        owners=[h.get("owner") for h in report.get("top_holders",[]) if isinstance(h,dict)]
        owners=list(filter(whale_tracker.address,owners))[:10]
        if report.get("creator")!=c["creator"] or not owners:
            return {"decision":"WAIT","reason":"Fresh creator/holder data incomplete or changed","fatal":False}
        now=clock()
        fresh=dict(c,security=security_snapshot(report),top_owners=owners,
                   price=market["price"],observed_at=at,
                   pool_age=c["pool_age"]+max(0,at-c["observed_at"]),
                   metrics=dict(c["metrics"],liquidity=market["liquidity"],volume=market.get("volume")))
        security=guard.snapshot_gate(fresh,now)
        if security["status"]!="PASS":
            # Do not retry any new security caution or missing field in this cohort.
            return {"decision":"AVOID","reason":"Fresh security: "+security["reasons"][0],"fatal":True}
        # Reassess top holders with newly fetched addresses, same trade sample.
        sample,recent=guard.trade_observations(rows,dict(data,entry_context=fresh),market["liquidity"],
                                              datetime.fromtimestamp(now,timezone.utc))
        checked=guard.trades_gate(sample,recent,market["liquidity"])
        if guard.known_trade_danger(sample,recent,market["liquidity"]):
            return {"decision":"AVOID","reason":"Fresh creator/large/top-holder selling observed","fatal":True}
        if (checked["status"]!="PASS"
                or recent["buy_usd"]<50 or recent["buy_usd"]<1.2*recent["sell_usd"]
                or recent["without_sender"]>.1*recent["rows_checked"]):
            return {"decision":"WAIT","reason":"Fresh trade checks did not pass","fatal":False}
        return {"decision":"PASS","reason":"Two favorable samples and fresh security passed",
                "observation":observation,"fatal":False}
    except scanner.ProviderCooldown as exc:
        return {"decision":"WAIT","reason":"Public data provider cooling down",
                "fatal":False,"retry_after":min(WINDOW,max(RECHECK,exc.seconds))}
    except Exception:
        return {"decision":"WAIT","reason":"Fresh recovery data unavailable","fatal":False}


class Recovery:
    def __init__(self,store,fast=False):
        self.store=store
        self.fast=fast
        store.execute("""CREATE TABLE IF NOT EXISTS recovery_paper_v1 (
            mint TEXT PRIMARY KEY, status TEXT NOT NULL, admitted_at DOUBLE PRECISION NOT NULL,
            due DOUBLE PRECISION NOT NULL, payload TEXT NOT NULL)""")
        store.execute("CREATE INDEX IF NOT EXISTS recovery_due ON recovery_paper_v1(status,due)")
        store.connection.commit()

    def notify(self,s,tag,body):
        msg=f"🧪 RECOVERY PAPER — {tag}\n{s['name']} | 5 USDC simulation\n{body}\nCA: {s['mint']}\nNO REAL TRADE"
        self.store.execute("INSERT INTO paper_v1_outbox(id,message) VALUES(?,?) ON CONFLICT(id) DO NOTHING",
                           (s["mint"]+":recovery:"+tag,msg))

    def admit(self,data,decision,now):
        if not eligibility(data,decision,now):
            return
        active=self.store.execute("SELECT COUNT(*) FROM recovery_paper_v1 WHERE status='tracking'").fetchone()[0]
        daily=self.store.execute("SELECT COUNT(*) FROM recovery_paper_v1 WHERE admitted_at>=? AND status!='skipped'",
                                 (day_start(now),)).fetchone()[0]
        cohort=cohort_for(decision)
        # One additional reason eligible for research, NOT additional capacity:
        # data retries share the original three-group daily and one-active limits.
        data_daily=0
        if cohort=="data_retry":
            groups=self.store.execute("SELECT payload FROM recovery_paper_v1 WHERE admitted_at>=? AND status!='skipped'",
                                      (day_start(now),)).fetchall()
            data_daily=sum(cohort_for(json.loads(row[0]))=="data_retry" for row in groups)
        s={"mint":data["mint"],"name":data["name"],"pool":data["pool"],"entry_context":data["entry_context"],
           "blocked_reason":decision["reasons"][0],"admitted_at":now,"due":now,"status":"tracking",
           "monitor_version":2 if self.fast else 1, "recovery_cohort":cohort,
           "reference":"pending","reference_samples":{},"reference_stage":0,
           "recheck_at":now+RECHECK,"checks":0,"prior":None,"recovery_state":None,
           "recheck_done":False,"quote_count":0,"last_reason":"not yet reviewed"}
        if active or daily>=MAX_GROUPS_DAY or (cohort=="data_retry" and data_daily>=MAX_DATA_GROUPS_DAY):
            s.update(status="skipped",due=0,last_reason="Research capacity/day limit")
        inserted=self.store.execute("""INSERT INTO recovery_paper_v1 VALUES(?,?,?,?,?)
            ON CONFLICT(mint) DO NOTHING""",(s["mint"],s["status"],now,s["due"],json.dumps(s))).rowcount
        if inserted and s["status"]=="tracking":
            self.notify(s,"WATCHING",("Data retry cohort | " if cohort=="data_retry" else "")+s["blocked_reason"]+" | Recheck ~30s for up to 2 min. Reference quotes only.")

    def save(self,s):
        self.store.execute("UPDATE recovery_paper_v1 SET status=?,due=?,payload=? WHERE mint=?",
                           (s["status"],s["due"],json.dumps(s),s["mint"]))
        self.store.connection.commit()

    def due_one(self,now):
        row=self.store.execute("SELECT payload FROM recovery_paper_v1 WHERE status='tracking' AND due<=? ORDER BY due LIMIT 1",
                               (now,)).fetchone()
        self.store.connection.commit()
        return json.loads(row[0]) if row else None

    def primary_busy(self):
        base=self.store.execute("SELECT 1 FROM paper_v1_positions WHERE status IN ('open','entry') LIMIT 1").fetchone()
        shadow=(self.store.execute("SELECT 1 FROM auto_shadow_v1 WHERE status IN ('open','exit_pending') LIMIT 1").fetchone()
                if self.store.shadow is not None else None)
        self.store.connection.commit()
        return bool(base or shadow)

    def schedule(self,s):
        due=[]
        if s["reference"]=="pending":
            due.append(s["admitted_at"])
        if s["reference"]=="quoted" and s["reference_stage"]<len(TARGETS):
            due.append(s["reference_at"]+TARGETS[s["reference_stage"]])
        if not s["recheck_done"]:
            due.append(s["recheck_at"])
        r=s["recovery_state"]
        if r and r["status"] in ACTIVE:
            due.append(r["due"])
        if due:
            s["due"]=min(due)
        else:
            s.update(status="finished",due=0)
            self.final(s)
        self.save(s)

    def final(self,s):
        values=[]
        for n in TARGETS:
            item=s["reference_samples"].get(str(n))
            values.append(f"{n//60}m: "+(money(item["pnl"]) if item and item.get("pnl") is not None else "unknown"))
        r=s["recovery_state"]
        outcome=("No simulated entry ($0 P/L)" if r is None else money(r["pnl"])+" | "+r.get("trigger","")
                 if r["status"]=="closed" else "Exit unverified")
        if not r:
            outcome+=" — "+s["last_reason"]
        start=day_start(s["admitted_at"])
        prior=[json.loads(row[0]) for row in self.store.execute(
            "SELECT payload FROM recovery_paper_v1 WHERE status='finished' AND admitted_at>=? AND admitted_at<? AND mint!=?",
            (start,start+86400,s["mint"])).fetchall()]
        prior=[g for g in prior if g.get("monitor_version",1)==s.get("monitor_version",1)
               and cohort_for(g)==cohort_for(s)]
        complete=unknown=entries=0
        total=0
        ref_count=ref_total=0
        for group in prior+[s]:
            state=group["recovery_state"]
            if state is None:
                complete+=1
            elif state["status"]=="closed":
                entries+=1
                complete+=1
                total+=state["pnl"]
            else:
                entries+=1
                unknown+=1
            reference=group["reference_samples"].get("300",{}).get("pnl")
            if reference is not None:
                ref_count+=1
                ref_total+=reference
        totals=(f"\nUTC-day same-version recovery: {entries} entries | {complete} known cohorts, {unknown} unknown | "
                f"net {total/1e6:+.3f} USDC (known only). Strict $0 on same blocked cohort. "
                f"5m reference: {ref_count}/{len(prior)+1} quoted, {ref_total/1e6:+.3f} USDC known sum.")
        if r and r.get("trigger_pnl") is not None and r.get("status")=="closed":
            outcome+=f" | Quote change after trigger: {money(r['pnl']-r['trigger_pnl'])}"
        if r and "max_observation_gap" in r:
            outcome+=f" | Max observed gap {r['max_observation_gap']:.1f}s"
        self.notify(s,"RESULT","Recovery: "+outcome+f" | {'Data retry ' if cohort_for(s)=='data_retry' else ''}V{s.get('monitor_version',1)}"+"\nStrict: no entry ($0 P/L)\nRejected reference: "+" | ".join(values)+
                    "\nReference is hypothetical, not permission to buy. "
                    "Separate horizons; 1% haircut/leg + 0.05 USDC estimated extra costs. Quotes, not fills."+totals)

    def take_quote(self,s,quote,input_mint,output_mint,amount,quote_error):
        if s["quote_count"] >= (FAST_MAX_QUOTES if s.get("monitor_version")==2 else MAX_QUOTES):
            raise quote_error("Recovery quote cap")
        s["quote_count"]+=1
        self.save(s)  # reserve before request; under same global paper worker lock
        return quote.quote(input_mint,output_mint,amount)

    def process_one(self,quote,now,*,quote_error,clock=time.time,check=recovery_check):
        s=self.due_one(now)
        if not s:
            return False
        # If a primary position appeared, its quotes always have priority. We
        # leave expired windows unverified rather than backfilling after it closes.
        if self.primary_busy():
            return False
        r=s["recovery_state"]
        policy=policy_for(s)
        if r and r["status"] in ACTIVE and r["due"]<=now:
            amount=None
            expired=(r["status"]=="open" and now>r["hold_until"]+GRACE or
                     r["status"]=="exit_pending" and now>r["exit_deadline"])
            if not expired:
                try:
                    amount=self.take_quote(s,quote,s["mint"],USDC,r["token_amount"],quote_error)
                except quote_error:
                    pass
            measured=clock()
            r["max_observation_gap"]=max(r.get("max_observation_gap",0), measured-r["last_at"])
            if r["status"]=="open" and measured>r["hold_until"]+GRACE:
                r.update(status="exit_unavailable",due=0,trigger="MISSED_MONITORING_WINDOW")
            else:
                action=strat.advance(r,amount,measured,policy)
                if action=="trigger":
                    r["trigger_pnl"]=strat.pnl(amount) if amount is not None else None
                    self.notify(s,"EXIT TRIGGER",r["trigger"]+" | "+(money(r["trigger_pnl"]) if amount is not None else "Quote unavailable")+" | Rechecking fresh quote; no fill assumed.")
            self.schedule(s)
            return True
        if s["reference"]=="pending":
            try:
                if now>s["admitted_at"]+GRACE:
                    raise quote_error("Reference entry window missed")
                amount=self.take_quote(s,quote,USDC,s["mint"],strat.SIZE,quote_error)
                measured=clock()
                if measured>s["admitted_at"]+GRACE:
                    raise quote_error("Reference quote too late")
                s.update(reference="quoted",reference_at=measured,reference_amount=amount)
            except quote_error:
                s["reference"]="unavailable"
            self.schedule(s)
            return True
        if s["reference"]=="quoted" and s["reference_stage"]<len(TARGETS):
            seconds=TARGETS[s["reference_stage"]]
            due=s["reference_at"]+seconds
            if due<=now:
                sample={"pnl":None,"at":clock()}
                try:
                    if now>due+GRACE:
                        raise quote_error("Reference exit window missed")
                    amount=self.take_quote(s,quote,s["mint"],USDC,s["reference_amount"],quote_error)
                    measured=clock()
                    if measured>due+GRACE:
                        raise quote_error("Reference exit quote late")
                    sample={"pnl":strat.pnl(amount),"at":measured}
                except quote_error:
                    pass
                s["reference_samples"][str(seconds)]=sample
                s["reference_stage"]+=1
                self.schedule(s)
                return True
        if not s["recheck_done"] and s["recheck_at"]<=now:
            deadline=s["admitted_at"]+WINDOW
            if now>deadline or s["checks"]>=MAX_CHECKS:
                s.update(recheck_done=True,last_reason="Recovery window expired")
            else:
                s["checks"]+=1
                self.save(s)
                out=check(s,s["prior"],clock=clock)
                s["last_reason"]=out["reason"]
                s["prior"]=out.get("observation")
                if out.get("fatal"):
                    s["recheck_done"]=True
                elif out["decision"]=="PASS":
                    try:
                        if clock()>deadline:
                            raise quote_error("Recovery quote window missed")
                        amount=self.take_quote(s,quote,USDC,s["mint"],strat.SIZE,quote_error)
                        reverse=self.take_quote(s,quote,s["mint"],USDC,amount,quote_error)
                        measured=clock()
                        if measured>deadline or guard.round_trip_gate(strat.SIZE,reverse,strat.EXTRA_COST)["status"]!="PASS":
                            raise quote_error("Late or excessive round-trip cost")
                        s["recovery_state"]=strat.initial(s["mint"],s["name"],amount,measured,reverse,policy)
                        s["recovery_state"]["strategy"]=("data_" if cohort_for(s)=="data_retry" else "")+"recovery_v"+str(s.get("monitor_version",1))
                        s["recheck_done"]=True
                        self.notify(s,"SIMULATED ENTRY",f"Recovered after {measured-s['admitted_at']:.0f}s | +15% target | 3 min max plan | ~{policy.sample_seconds}s exit checks | -10% stop trigger")
                    except quote_error:
                        s["last_reason"]="Recovery quote missing, late, or excessive modeled cost"
                        s["recheck_done"]=True
                if not s["recheck_done"]:
                    s["recheck_at"]=min(clock()+max(RECHECK,out.get("retry_after",RECHECK)),deadline)
                    if clock()>=deadline or s["checks"]>=MAX_CHECKS:
                        s["recheck_done"]=True
            self.schedule(s)
            return True
        self.schedule(s)
        return True
