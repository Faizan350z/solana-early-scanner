"""Passive, durable paper-only exit comparisons on the existing quote stream."""
from dataclasses import replace
import auto_strategy as strat

EXIT_PROFILES = {
    "baseline": strat.POLICY,
    "quick_scalp": replace(strat.POLICY, sample_seconds=5, hold_seconds=120,
                           stop_loss_bps=500, take_profit_bps=1000,
                           trail_activate_bps=800, trailing_drawdown_bps=400),
    "balanced": replace(strat.POLICY, sample_seconds=5, hold_seconds=180,
                        stop_loss_bps=700, take_profit_bps=2000,
                        trail_activate_bps=1000, trailing_drawdown_bps=500),
    "trailing": replace(strat.POLICY, sample_seconds=5, hold_seconds=180,
                        stop_loss_bps=700, take_profit_bps=4000,
                        trail_activate_bps=1000, trailing_drawdown_bps=500),
}
NAMES = tuple(name for name in EXIT_PROFILES if name != "baseline")
KEY = "research_exits_v1"
ACTIVE = ("open", "exit_pending")


def start(group, reverse_quote):
    """Do not add to the existing strategy's scheduling or risk accounting."""
    group[KEY] = {name: strat.initial(group["mint"], group["name"], group["token_amount"],
                                     group["entry_at"], reverse_quote, EXIT_PROFILES[name])
                  for name in NAMES}


def observe(group, amount, now):
    """Consume only an actual shared quote attempt, with its measured timestamp.

    A 5s policy is the minimum desired spacing, not a guaranteed cadence.
    A trigger can close on a later quote only (never the triggering quote).
    """
    for name, state in group.get(KEY, {}).items():
        policy = EXIT_PROFILES[name]
        if state["status"] not in ACTIVE or now < state["due"]:
            continue
        if state["status"] == "open" and now > state["hold_until"] + policy.exit_grace_seconds:
            state.update(status="exit_unavailable", due=0, finished_at=now,
                         trigger="MISSED_MONITORING_WINDOW")
        else:
            strat.advance(state, amount, now, policy)


def finish_stream(group, now):
    """Never fabricate later observations or extend the original quote stream."""
    for state in group.get(KEY, {}).values():
        if state["status"] in ACTIVE:
            prior = state.get("trigger")
            state.update(status="exit_unavailable", due=0, finished_at=now,
                         trigger="SHARED_STREAM_ENDED", prior_trigger=prior)


def summarize(groups):
    """Full matched totals only, and separate per-policy coverage counts."""
    stats = {name: dict(quoted=0, unknown=0, pending=0, matched_net=0,
                        matched_wins=0, matched_worst=None)
             for name in ("baseline", *NAMES)}
    matched = legacy = compared = 0
    for group in groups:
        research = group.get(KEY)
        if not research or set(research) != set(NAMES):
            legacy += 1
            continue
        compared += 1
        states = {"baseline": group, **research}
        full = all(s["status"] == "closed" and type(s.get("pnl")) is int for s in states.values())
        matched += int(full)
        for name, state in states.items():
            s = stats[name]
            if state["status"] == "closed" and type(state.get("pnl")) is int:
                s["quoted"] += 1
                if full:
                    pnl = state["pnl"]
                    s["matched_net"] += pnl
                    s["matched_wins"] += int(pnl > 0)
                    s["matched_worst"] = pnl if s["matched_worst"] is None else min(s["matched_worst"], pnl)
            elif state["status"] in ACTIVE:
                s["pending"] += 1
            else:
                s["unknown"] += 1
    return compared, matched, legacy, stats

# V2 is a separate quote-only experiment; V1 and the production paper gates
# keep their original states, schedules, risk limits and outcome accounting.
DYNAMIC_POLICIES = {
    "control": strat.POLICY,
    "confirmed": replace(strat.POLICY, stop_loss_bps=2000),
    "adaptive": replace(strat.POLICY, stop_loss_bps=2000, hold_seconds=300,
                        take_profit_bps=4000, trailing_drawdown_bps=800),
}
DYNAMIC_MAX_GROUPS = 4
DYNAMIC_MAX_EXTRA_PER_GROUP = 36
DYNAMIC_MAX_EXTRA_PER_DAY = 72


def advance_dynamic(name, state, amount, now):
    policy = DYNAMIC_POLICIES[name]
    if state["status"] == "open" and now > state["hold_until"] + policy.exit_grace_seconds:
        state.update(status="exit_unavailable", due=0, finished_at=now,
                     trigger="MISSED_MONITORING_WINDOW")
        return
    action = strat.advance(state, amount, now, policy)
    # Existing rapid-drop protection, hard loss floor, missing-quote rule,
    # trailing exit and timer have precedence over confirmation.
    if name == "control" or state["status"] != "open":
        return action
    if amount is not None and strat.return_bps(amount) <= -1000:
        prior = state.get("soft_stop_at")
        if prior is not None and 0 < now - prior <= 25:
            return strat.request_exit(state, "CONFIRMED_SOFT_DROP", now, policy)
        state["soft_stop_at"] = now
    else:
        state.pop("soft_stop_at", None)
    return action


class DynamicResearch:
    """Independent, durable cohorts. Reuse quotes, bound incremental calls.

    All prices are hypothetical size-matched sell quotes, not actual fills or
    live liquidity/developer checks. No orders, keypairs or signing.
    """
    def __init__(self, store):
        self.store = store
        store.execute("""CREATE TABLE IF NOT EXISTS dynamic_exit_v2 (
            mint TEXT PRIMARY KEY, entry_at DOUBLE PRECISION NOT NULL,
            status TEXT NOT NULL, due DOUBLE PRECISION NOT NULL, payload TEXT NOT NULL)""")
        store.execute("""CREATE INDEX IF NOT EXISTS dynamic_exit_v2_due
            ON dynamic_exit_v2(status,due)""")
        store.execute("""CREATE TABLE IF NOT EXISTS dynamic_exit_v2_budget (
            day BIGINT PRIMARY KEY, attempts BIGINT NOT NULL, paused BIGINT NOT NULL)""")
        store.connection.commit()

    def admit(self, baseline):
        import json
        now = baseline["entry_at"]
        day = int(now)//86400*86400
        active = self.store.execute("SELECT COUNT(*) FROM dynamic_exit_v2 WHERE status='tracking'").fetchone()[0]
        admitted = self.store.execute("""SELECT COUNT(*) FROM dynamic_exit_v2
            WHERE entry_at>=? AND entry_at<? AND status!='skipped'""",(day,day+86400)).fetchone()[0]
        group = dict(mint=baseline["mint"], name=baseline["name"], entry_at=now,
                     token_amount=baseline["token_amount"], extra_attempts=0, shared_attempts=0)
        if active or admitted >= DYNAMIC_MAX_GROUPS:
            group.update(status="skipped", due=0, states={})
        else:
            states = {name: strat.initial(group["mint"],group["name"],group["token_amount"],
                          now,baseline["entry_round_trip_usdc"],policy)
                      for name,policy in DYNAMIC_POLICIES.items()}
            group.update(status="tracking", due=min(s["due"] for s in states.values()), states=states)
        self.store.execute("""INSERT INTO dynamic_exit_v2(mint,entry_at,status,due,payload)
            VALUES(?,?,?,?,?) ON CONFLICT(mint) DO NOTHING""",
            (group["mint"],now,group["status"],group["due"],json.dumps(group)))
        self.store.connection.commit()

    def save(self, group):
        import json
        active = [s for s in group["states"].values() if s["status"] in ACTIVE]
        group.update(status="tracking" if active else "finished",
                     due=min((s["due"] for s in active), default=0))
        self.store.execute("UPDATE dynamic_exit_v2 SET status=?,due=?,payload=? WHERE mint=?",
                           (group["status"],group["due"],json.dumps(group),group["mint"]))
        self.store.connection.commit()

    def observe(self, group, amount, now):
        for name,state in group["states"].items():
            if state["status"] in ACTIVE and now >= state["due"]:
                advance_dynamic(name,state,amount,now)
        self.save(group)

    def share(self, mint, token_amount, amount, now):
        import json
        row = self.store.execute("""SELECT payload FROM dynamic_exit_v2
             WHERE mint=? AND status='tracking' AND due<=?""",(mint,now)).fetchone()
        self.store.connection.commit()
        if row:
            group = json.loads(row[0])
            if group["token_amount"] == token_amount:
                group["shared_attempts"] += 1
                self.observe(group,amount,now)

    def process_one(self, quote, now, *, quote_error, clock):
        import json
        row = self.store.execute("""SELECT payload FROM dynamic_exit_v2
            WHERE status='tracking' AND due<=? ORDER BY due LIMIT 1""",(now,)).fetchone()
        self.store.connection.commit()
        if not row:
            return False
        group = json.loads(row[0])
        # Never issue requests after a state's valid exit window. A late
        # observation cannot retrospectively turn a missed exit into a fill.
        for name,state in group["states"].items():
            policy = DYNAMIC_POLICIES[name]
            if state["status"] == "open" and now > state["hold_until"] + policy.exit_grace_seconds:
                state.update(status="exit_unavailable",due=0,finished_at=now,trigger="MISSED_MONITORING_WINDOW")
            elif state["status"] == "exit_pending" and now > state["exit_deadline"]:
                state.update(status="exit_unavailable",due=0,finished_at=now)
        active = [s for s in group["states"].values() if s["status"] in ACTIVE]
        if not active or min(s["due"] for s in active) > now:
            self.save(group)
            return False
        day = int(now)//86400*86400
        self.store.execute("""INSERT INTO dynamic_exit_v2_budget(day,attempts,paused)
            VALUES(?,0,0) ON CONFLICT(day) DO NOTHING""",(day,))
        # Reserve a durable allowance *before* calling the API, even if a
        # crash or failed response follows the request.
        reserved = None
        if group["extra_attempts"] < DYNAMIC_MAX_EXTRA_PER_GROUP:
            reserved = self.store.execute("""UPDATE dynamic_exit_v2_budget SET attempts=attempts+1
                WHERE day=? AND attempts<? AND paused=0""",(day,DYNAMIC_MAX_EXTRA_PER_DAY))
        if reserved is None or reserved.rowcount != 1:
            for s in active:
                s.update(status="exit_unavailable",due=0,finished_at=now,trigger="RESEARCH_QUOTE_BUDGET")
            self.save(group)
            return False
        group["extra_attempts"] += 1
        self.save(group)
        try:
            amount = quote.quote(group["mint"], "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v", group["token_amount"])
        except quote_error as exc:
            amount = None
            if str(exc) == "HTTP 429":
                self.store.execute("UPDATE dynamic_exit_v2_budget SET paused=1 WHERE day=?",(day,))
                self.store.connection.commit()
        self.observe(group,amount,clock())
        return True

    def summary(self, start, end):
        import json
        groups = [json.loads(r[0]) for r in self.store.execute(
            "SELECT payload FROM dynamic_exit_v2 WHERE entry_at>=? AND entry_at<?",(start,end)).fetchall()]
        matched = [g for g in groups if g["status"] == "finished"
                   and set(g["states"]) == set(DYNAMIC_POLICIES)
                   and all(s["status"] == "closed" and type(s.get("pnl")) is int for s in g["states"].values())]
        stats = {}
        for name in DYNAMIC_POLICIES:
            vals = [g["states"][name]["pnl"] for g in matched]
            stats[name] = (sum(vals),sum(p>0 for p in vals),min(vals) if vals else None)
        return dict(matched=len(matched), incomplete=sum(g["status"]=="finished" for g in groups)-len(matched),
                    pending=sum(g["status"]=="tracking" for g in groups),
                    skipped=sum(g["status"]=="skipped" for g in groups),
                    extra=sum(g["extra_attempts"] for g in groups),
                    shared=sum(g["shared_attempts"] for g in groups),stats=stats)
