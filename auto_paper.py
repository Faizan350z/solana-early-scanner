"""Optional shadow paper engine using the existing DB, quote client and outbox.

No wallet access, no order execution. Baseline guarded five-minute simulations
run independently. All shadow positions have their own durable records.
"""
import json
import time
from datetime import datetime, timezone
from dataclasses import replace
import auto_strategy as strat

USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"


def enabled(env):
    return env.get("AUTO_PAPER_ENABLED", "").strip().lower() == "true"


def day_start(now):
    stamp = datetime.fromtimestamp(now, timezone.utc)
    return stamp.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def fee_info(info):
    # FeeBps is informational and already reflected in the route quote.
    bps = (info or {}).get("feeBps")
    return f"{bps/100:.2f}%" if type(bps) is int else "not reported"


def money(atomic):
    return f"{atomic/1_000_000:+.3f} USDC ({atomic/strat.SIZE*100:+.2f}%)"


ACTIVE = ("open", "exit_pending")


def variants(state):
    # Top-level payload is the primary strategy; other targets are virtual.
    return [state, *state.get("comparisons", {}).values()]


def target_label(state):
    return f"+{(state['target_net_return']-strat.SIZE)*100/strat.SIZE:g}%"


def expired(state, now, policy):
    return (state["status"] == "exit_pending" and now > state["exit_deadline"]
            or state["status"] == "open" and now > state["hold_until"] + policy.exit_grace_seconds)


class Shadow:
    def __init__(self, store, policy=strat.POLICY):
        self.store, self.policy = store, policy
        store.execute("""CREATE TABLE IF NOT EXISTS auto_shadow_v1 (
            mint TEXT PRIMARY KEY, status TEXT NOT NULL, due DOUBLE PRECISION NOT NULL,
            entry_at DOUBLE PRECISION NOT NULL, finished_at DOUBLE PRECISION,
            pnl BIGINT, payload TEXT NOT NULL)""")
        store.execute("""CREATE INDEX IF NOT EXISTS auto_shadow_due
                         ON auto_shadow_v1(status,due)""")
        store.connection.commit()

    def notify(self, state, tag, body):
        message = (f"🤖 AUTO PAPER V1 — {tag}\n{state['name']}\nCA: {state['mint']}\n"
                   "5 USDC simulation | NO REAL TRADE\n" + body)
        self.store.execute("""INSERT INTO paper_v1_outbox(id,message) VALUES(?,?)
                               ON CONFLICT(id) DO NOTHING""",
                           (state["mint"]+":auto:"+tag, message))

    def admit(self, baseline):
        """Called in the same DB transaction as the guarded position save."""
        now = baseline["entry_at"]
        start = day_start(now)
        open_count = self.store.execute("""SELECT COUNT(*) FROM auto_shadow_v1
                        WHERE status IN ('open','exit_pending')""").fetchone()[0]
        entries = self.store.execute("""SELECT COUNT(*) FROM auto_shadow_v1
                        WHERE entry_at>=? AND status!='skipped'""",(start,)).fetchone()[0]
        losses = self.store.execute("""SELECT COALESCE(SUM(CASE
                        WHEN status='exit_unavailable' THEN ?
                        WHEN status='closed' AND pnl<0 THEN -pnl ELSE 0 END),0)
                        FROM auto_shadow_v1 WHERE finished_at>=?""",
                        (strat.WORST_CASE,start)).fetchone()[0]
        state = strat.initial(baseline["mint"], baseline["name"], baseline["token_amount"],
                              now, baseline["entry_round_trip_usdc"], self.policy)
        state["buy_quote_fees"] = baseline.get("buy_quote_fees") or {}
        reason = strat.admission(open_count, losses, entries, self.policy)
        if reason:
            state.update(status="skipped", due=0, finished_at=now, skip_reason=reason)
        else:
            state["comparisons"] = {}
            for bps in strat.COMPARISON_BPS:
                if bps == self.policy.take_profit_bps:
                    continue
                variant = strat.initial(baseline["mint"], baseline["name"], baseline["token_amount"],
                                        now, baseline["entry_round_trip_usdc"],
                                        replace(self.policy, take_profit_bps=bps))
                variant["buy_quote_fees"] = state["buy_quote_fees"].copy()
                state["comparisons"][str(bps)] = variant
        cursor = self.store.execute("""INSERT INTO auto_shadow_v1
                      (mint,status,due,entry_at,finished_at,pnl,payload)
                      VALUES(?,?,?,?,?,?,?) ON CONFLICT(mint) DO NOTHING""",
                      (state["mint"], state["status"], state["due"], now,
                       state.get("finished_at"), None, json.dumps(state)))
        if cursor.rowcount != 1:
            return
        if reason:
            self.notify(state, "SKIPPED", reason + ". Baseline paper tracking continues.")
        else:
            self.notify(state, "SIMULATED ENTRY",
                        f"Planned hold: {self.policy.hold_seconds//60} min. "
                        f"Target quote checks: every {self.policy.sample_seconds}s. "
                        f"Primary net target: {target_label(state)} ({state['target_net_return']/1_000_000:.2f} USDC including principal). "
                        "Comparing virtual targets +10%, +15%, +20%, +40% on the same entry. "
                        f"Buy quote fee rate: {fee_info(state['buy_quote_fees'])}. "
                        "Extra modeled costs: 0.025 USDC buy + 0.025 USDC sell. "
                        "Earlier exit may be triggered by price/quote risk. Experimental rules.")

    def due_one(self, now):
        row = self.store.execute("""SELECT payload FROM auto_shadow_v1
                    WHERE status IN ('open','exit_pending') AND due<=?
                    ORDER BY CASE WHEN status='exit_pending' THEN 0 ELSE 1 END,due LIMIT 1""",(now,)).fetchone()
        self.store.connection.commit()
        return json.loads(row[0]) if row else None

    def persist(self, s):
        # Keep the group scheduled after the primary closes. One mint reserves
        # one modeled slot until all its virtual variants have finished.
        active = [v for v in variants(s) if v["status"] in ACTIVE]
        status = ("exit_pending" if any(v["status"] == "exit_pending" for v in active)
                  else "open" if active else s["status"])
        due = min((v["due"] for v in active), default=0)
        # Budget uses only primary PnL, attributed to group completion day.
        finished = None if active else max(v.get("finished_at", 0) for v in variants(s))
        self.store.execute("""UPDATE auto_shadow_v1 SET status=?,due=?,finished_at=?,pnl=?,payload=?
                               WHERE mint=?""",
                           (status,due,finished,s.get("pnl"),json.dumps(s),s["mint"]))

    def comparison_summary(self, state):
        lines = []
        for v in sorted(variants(state), key=lambda v: v["target_net_return"]):
            result = (f"{v['net_return']/1_000_000:.3f} USDC returned | {money(v['pnl'])}"
                      if v["status"] == "closed" else "UNVERIFIED — no timely quote")
            lines.append(f"{target_label(v)}: {result} | {v.get('trigger','UNKNOWN')}")
        # Use only all-four verified groups for matched totals; expose excluded
        # groups explicitly, so quote outages cannot masquerade as zero losses.
        start = day_start(state["entry_at"])
        rows = self.store.execute("""SELECT payload FROM auto_shadow_v1
                   WHERE entry_at>=? AND entry_at<? AND status IN ('closed','exit_unavailable')""",
                   (start,start+86400)).fetchall()
        totals = {bps: 0 for bps in strat.COMPARISON_BPS}
        matched = excluded = 0
        for row in rows:
            group = json.loads(row[0])
            by_target = {(v["target_net_return"]-strat.SIZE)*10000//strat.SIZE:v
                         for v in variants(group)}
            if set(by_target) != set(totals):
                continue  # legacy single-target records are not part of this experiment
            if any(v["status"] != "closed" for v in by_target.values()):
                excluded += 1
                continue
            matched += 1
            for bps,v in by_target.items():
                totals[bps] += v["pnl"]
        daily = (f"\nUTC entry-day matched totals: {matched} fully quoted groups; "
                 f"{excluded} incomplete groups excluded.")
        if matched:
            daily += "\n" + " | ".join(f"+{bps/100:g}%: {total/1_000_000:+.3f} USDC"
                                       for bps,total in totals.items())
        self.notify(state, "TARGET COMPARISON",
                    "Same entry, four alternative exits (not four trades).\n"
                    + "\n".join(lines) + daily + "\nEstimated quote outcomes, not fills.")

    def process_one(self, quote, now, *, quote_error, clock=time.time):
        state = self.due_one(now)
        if not state:
            return False
        active = [v for v in variants(state) if v["status"] in ACTIVE]
        due = [v for v in active if v["due"] <= now]
        amount, fees = None, {}
        # One quote per due group, not one quote per target. Extra confirmation
        # ticks do not alter other variants' regular observation schedule.
        if any(not expired(v, now, self.policy) for v in due):
            try:
                amount = quote.quote(state["mint"], USDC, state["token_amount"])
                info = getattr(quote, "last_quote_fees", None)
                fees = info.copy() if isinstance(info, dict) else {}
            except quote_error:
                pass
        measured = clock()
        for v in due:
            if v["status"] == "open" and measured > v["hold_until"] + self.policy.exit_grace_seconds:
                v.update(status="exit_unavailable", due=0, finished_at=measured,
                         trigger="MISSED_MONITORING_WINDOW")
                action = "unavailable"
            else:
                if amount is not None and not expired(v, measured, self.policy):
                    v["sell_quote_fees"] = fees.copy()
                action = strat.advance(v, amount, measured, self.policy)
            if v is state:
                self.notify_primary(state, action, amount, measured)
        self.persist(state)
        if state.get("comparisons") and all(v["status"] not in ACTIVE for v in variants(state)):
            self.comparison_summary(state)
        self.store.connection.commit()
        return True

    def notify_primary(self, state, action, amount, measured):
        if action == "trigger":
            quoted = "No fresh exit quote." if amount is None else "Trigger quote net: "+money(strat.pnl(amount))
            self.notify(state, "EXIT TRIGGER", target_label(state)+" primary | "+state["trigger"]+" | "+quoted+
                        "\nRechecking exit quote; no fill assumed.")
        elif action == "closed":
            self.notify(state, "SIMULATED EXIT",
                        f"Primary target: {target_label(state)}\nReason: {state['trigger']}\n"
                        f"Held: {(measured-state['entry_at'])/60:.2f} min\n"
                        f"Conservative quoted proceeds: {state['exit_amount']/1_000_000:.3f} USDC\n"
                        f"Extra modeled costs: {strat.BUY_COST_ESTIMATE/1_000_000:.3f} buy + "
                        f"{strat.SELL_COST_ESTIMATE/1_000_000:.3f} sell (USDC)\n"
                        f"Buy/sell quoted fee rates (already reflected): {fee_info(state.get('buy_quote_fees'))} / "
                        f"{fee_info(state.get('sell_quote_fees'))}\n"
                        f"Estimated net returned: {state['net_return']/1_000_000:.3f} USDC (includes principal)\n"
                        f"Estimated net profit/loss: {money(state['pnl'])}\n"
                        f"Net target reached: {'YES' if state['target_reached'] else 'NO'}\n"
                        "Result uses a fresh quote after the trigger, not an actual fill.")
        elif action == "unavailable":
            self.notify(state, "EXIT UNVERIFIED",
                        state.get("trigger","UNKNOWN")+" | No timely exit quote. "
                        "Outcome unknown; worst-case exposure charged to risk budget only.")
        elif action == "missing":
            self.notify(state, "QUOTE WARNING", "Exit quote unavailable; monitoring again. No fill assumed.")
        elif action == "review":
            self.notify(state, "1-MINUTE REVIEW",
                        f"Estimated exit now: {money(strat.pnl(amount))}\n"
                        "Timer continues unless exit criteria trigger.")
