import sqlite3
import unittest
from unittest.mock import Mock
from datetime import datetime, timezone
import recovery_paper as r
import paper_tracker as p
import entry_guard as g
import momentum
from test_entry_guard import event,context,trade,MINT,POOL,CREATOR,OWNER,NOW
from test_developer_integration import safe_report

TEMP={"status":"AVOID","reasons":["Recent sell volume exceeds buy volume"],"recovery_eligible":True}


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.store=p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(self.store.close)
        self.rec=r.Recovery(self.store)
        self.store.recovery=self.rec

    def admit(self,e=None,decision=TEMP,at=NOW):
        self.store.ingest(e or event())
        data=self.store.due(at)[0]
        p.block_entry(self.store,data,decision,now=at)

    def state(self,mint=MINT):
        import json
        row=self.store.execute("SELECT payload FROM recovery_paper_v1 WHERE mint=?",(mint,)).fetchone()
        return json.loads(row[0]) if row else None

    def step(self,quote,now,check=None):
        kw={"check":check} if check else {}
        return self.rec.process_one(quote,now,quote_error=p.QuoteUnavailable,clock=lambda:now,**kw)

    def test_critical_and_unmarked_rejections_never_admitted(self):
        self.admit(decision={"status":"AVOID","reasons":["Reported security danger"],"recovery_eligible":True})
        self.assertIsNone(self.state())
        self.admit(dict(event(),mint="F"*32),decision={"status":"WAIT","reasons":["Insufficient recent attributable trade data"]})
        self.assertIsNone(self.state("F"*32))

    def test_critical_initial_security_cannot_be_overridden(self):
        c=context()
        c["security"]["freeze_active"]=True
        self.admit(event(c))
        self.assertIsNone(self.state())

    def test_initial_guard_preserves_decision_and_recovery_metadata(self):
        rows=[trade(i) for i in range(6)]+[trade(7,side="sell",volume=150)]
        d=g.check_entry(event(),clock=lambda:NOW,
                       market_fetch=lambda *_:{"price":.0000288,"liquidity":20000},trade_fetch=lambda *_:rows)
        self.assertEqual(d["status"],"AVOID")
        self.assertTrue(d["recovery_eligible"])
        rows.append(trade(8,OWNER,side="sell",volume=1500))
        d=g.check_entry(event(),clock=lambda:NOW,
                       market_fetch=lambda *_:{"price":.0000288,"liquidity":20000},trade_fetch=lambda *_:rows)
        self.assertNotIn("recovery_eligible",d)

    def test_two_observations_fresh_security_and_unchanged_anchors(self):
        fresh=dict(safe_report(CREATOR),top_holders=[{"owner":OWNER}])
        rows=[trade(i,volume=30) for i in range(6)]
        def check(prior,price=.0000288,report=fresh,rows=rows):
            return r.recovery_check(event(),prior,clock=lambda:NOW,
                                    market_fetch=lambda *_:{"price":price,"liquidity":20000,"volume":1000},
                                    trade_fetch=lambda *_:rows,security_fetch=lambda *_:report)
        first=check(None)
        self.assertEqual(first["decision"],"WAIT")
        self.assertIn("observation",first)
        prior={"at":NOW-30,"price":.0000280}
        self.assertEqual(check(prior)["decision"],"PASS")
        self.assertEqual(check(prior,price=.000050)["decision"],"WAIT")
        self.assertTrue(check(prior,report=dict(fresh,freeze_authority="active"))["fatal"])
        self.assertTrue(check(prior,rows=rows+[trade(9,CREATOR,"sell",10)])["fatal"])

    def test_full_reference_and_recovery_exits_not_baseline_trades(self):
        self.admit()
        quote=Mock()
        quote.quote.side_effect=[1000,5_400_000,2000,4_900_000,4_500_000,4_600_000,6_000_000,7_000_000]
        check=Mock(side_effect=[{"decision":"WAIT","reason":"first","observation":{"at":1030,"price":1}},
                               {"decision":"PASS","reason":"recovered"}])
        for t in (1000,1030,1060,1061,1091,1092,1180,1300):
            self.assertTrue(self.step(quote,t,check))
        state=self.state()
        self.assertEqual(state["status"],"finished")
        self.assertEqual(state["recovery_state"]["pnl"],-450_000)
        self.assertEqual(state["reference_samples"]["300"]["pnl"],1_950_000)
        self.assertEqual(self.store.summary()["blocked"],1)
        self.assertEqual(self.store.summary()["closed"],0)
        notes=[x[0] for x in self.store.execute("SELECT message FROM paper_v1_outbox").fetchall()]
        self.assertTrue(any("Strict: no entry" in x and "Recovery: -0.450" in x for x in notes))

    def test_primary_work_priority_and_late_reference_never_backfilled(self):
        self.admit()
        self.store.ingest(dict(event(),mint="F"*32))
        quote=Mock()
        self.assertFalse(self.step(quote,1000))
        quote.quote.assert_not_called()
        self.store.execute("UPDATE paper_v1_positions SET status='entry_blocked' WHERE mint=?",("F"*32,))
        self.store.connection.commit()
        self.step(quote,1031)
        self.assertEqual(self.state()["reference"],"unavailable")
        quote.quote.assert_not_called()

    def test_recovery_quote_fee_gate_blocks_entry(self):
        self.admit()
        quote=Mock()
        quote.quote.side_effect=[1000,2000,4_000_000]
        self.step(quote,1000)
        self.step(quote,1030,Mock(return_value={"decision":"PASS","reason":"recovered"}))
        s=self.state()
        self.assertTrue(s["recheck_done"])
        self.assertIsNone(s["recovery_state"])

    def test_concurrency_daily_cap_and_reservation(self):
        self.admit()
        self.admit(dict(event(),mint="F"*32))
        self.assertEqual(self.state("F"*32)["status"],"skipped")
        for mint in ("G"*32,"H"*32,"J"*32):
            self.store.execute("UPDATE recovery_paper_v1 SET status='finished' WHERE status='tracking'")
            self.store.connection.commit()
            self.admit(dict(event(),mint=mint))
        self.assertEqual(self.state("J"*32)["status"],"skipped")
        s=self.state("H"*32)
        quote=Mock()
        s["quote_count"]=r.MAX_QUOTES
        with self.assertRaises(p.QuoteUnavailable):
            self.rec.take_quote(s,quote,r.USDC,MINT,p.SIZE,p.QuoteUnavailable)
        quote.quote.assert_not_called()

    def test_momentum_missing_reason_and_observed_span(self):
        rows=[trade(i,seconds=seconds) for i,seconds in enumerate((40,20))]
        for i,row in enumerate(rows):
            row["attributes"]["price_to_in_usd"]=str(i+1)
        result=momentum.summarize(rows,MINT,datetime.fromtimestamp(NOW,timezone.utc))
        self.assertIsNone(result["windows"]["15"]["change_pct"])
        msg=momentum.format_summary(result)
        self.assertIn("Last price 20s old",msg)
        self.assertIn("observed +100.0% over 20s",msg)
        self.assertIn("No usable token USD price points",momentum.format_summary(momentum.summarize([],MINT,datetime.fromtimestamp(NOW,timezone.utc))))


if __name__=="__main__":
    unittest.main()
