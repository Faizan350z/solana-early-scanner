"""Optional shadow paper engine using the existing DB, quote client and outbox.

No wallet access, no order execution. Baseline guarded five-minute simulations
run independently. All shadow positions have their own durable records.
"""
import json
import time
from datetime import datetime, timezone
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
                        f"Net return target: {state['target_net_return']/1_000_000:.2f} USDC (including principal). "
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
        self.store.execute("""UPDATE auto_shadow_v1 SET status=?,due=?,finished_at=?,pnl=?,payload=?
                               WHERE mint=?""",
                           (s["status"],s["due"],s.get("finished_at"),s.get("pnl"),
                            json.dumps(s),s["mint"]))

    def process_one(self, quote, now, *, quote_error, clock=time.time):
        state = self.due_one(now)
        if not state:
            return False
        # Never spend a quote or record a fill once the intended exit window expired.
        amount = None
        expired = (state["status"] == "exit_pending" and now > state["exit_deadline"]
                   or state["status"] == "open" and now > state["hold_until"] + self.policy.exit_grace_seconds)
        if not expired:
            try:
                amount = quote.quote(state["mint"], USDC, state["token_amount"])
                info = getattr(quote, "last_quote_fees", None)
                state["sell_quote_fees"] = info.copy() if isinstance(info, dict) else {}
            except quote_error:
                pass
        measured = clock()
        # A long outage must not turn an old timed hold into a new pretend trade.
        if state["status"] == "open" and measured > state["hold_until"] + self.policy.exit_grace_seconds:
            state.update(status="exit_unavailable", due=0, finished_at=measured,
                         trigger="MISSED_MONITORING_WINDOW")
            action = "unavailable"
        else:
            action = strat.advance(state, amount, measured, self.policy)
        self.persist(state)
        if action == "trigger":
            quoted = "No fresh exit quote." if amount is None else "Trigger quote net: "+money(strat.pnl(amount))
            self.notify(state, "EXIT TRIGGER", state["trigger"]+" | "+quoted+
                        "\nRechecking exit quote; no fill assumed.")
        elif action == "closed":
            self.notify(state, "SIMULATED EXIT",
                        f"Reason: {state['trigger']}\n"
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
        self.store.connection.commit()
        return True
