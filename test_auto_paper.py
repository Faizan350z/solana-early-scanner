import json
import sqlite3
import unittest
from unittest.mock import Mock
import auto_paper as auto
import auto_strategy as s
import paper_tracker as paper

NOW = 1_000
MINT = "A"*32
MINT2 = "B"*32


def initial(mint=MINT, policy=s.POLICY):
    return s.initial(mint, "Example", 1_000_000, NOW, 4_950_000, policy)


def baseline(mint=MINT, at=NOW):
    return {"mint":mint,"name":"Example","pool":"P"*32,"score":7.9,"alert_at":at,
            "entry_at":at,"entry_round_trip_usdc":4_950_000,"token_amount":1_000_000,
            "stage":1,"status":"open","due":at+60,"samples":[],"strategy":"guard_v1"}


class StrategyTests(unittest.TestCase):
    def test_timed_exit_uses_later_quote(self):
        state = initial()
        self.assertEqual(state["due"], NOW+10)
        self.assertIsNone(s.advance(state, 5_200_000, NOW+10))
        self.assertEqual(s.advance(state, 5_300_000, NOW+60), "review")
        self.assertEqual(s.advance(state, 5_250_000, NOW+180), "trigger")
        self.assertEqual(state["trigger"],"HOLD_TIMER")
        self.assertNotIn("pnl", state)
        self.assertEqual(s.advance(state, 5_100_000, NOW+182),"closed")
        self.assertEqual(state["pnl"],50_000)

    def test_emergency_drop_and_stop(self):
        state=initial()
        self.assertEqual(s.advance(state,4_200_000,NOW+10),"trigger")
        self.assertEqual(state["trigger"],"RAPID_DROP")
        state=initial()
        self.assertEqual(s.advance(state,4_500_000,NOW+25),"trigger")
        self.assertEqual(state["trigger"],"STOP_LOSS")

    def test_profit_and_trailing(self):
        state=initial()
        self.assertEqual(s.advance(state,7_100_000,NOW+10),"trigger")
        self.assertEqual(state["trigger"],"TAKE_PROFIT")
        state=initial(policy=s.Policy(take_profit_bps=4000))
        self.assertIsNone(s.advance(state,6_200_000,NOW+10))
        self.assertEqual(s.advance(state,5_550_000,NOW+30),"trigger")
        self.assertEqual(state["trigger"],"TRAILING_EXIT")

    def test_seven_dollar_target_after_costs(self):
        state=initial(policy=s.Policy(take_profit_bps=4000))
        # 7.049999 before extra costs misses by one atomic USDC;
        # 7.05 reaches exactly +40% net.
        self.assertIsNone(s.advance(state,7_049_999,NOW+10))
        self.assertEqual(s.advance(state,7_050_000,NOW+20),"trigger")
        self.assertEqual(state["trigger"],"TAKE_PROFIT")
        self.assertEqual(s.advance(state,7_030_000,NOW+22),"closed")
        self.assertEqual(state["net_return"],6_980_000)
        self.assertFalse(state["target_reached"])
        state=initial(policy=s.Policy(take_profit_bps=4000))
        self.assertEqual(s.advance(state,7_050_000,NOW+10),"trigger")
        self.assertEqual(s.advance(state,7_050_000,NOW+12),"closed")
        self.assertEqual(state["pnl"],2_000_000)
        self.assertTrue(state["target_reached"])

    def test_primary_net_target_includes_costs(self):
        state=initial()
        self.assertEqual(state["target_net_return"],5_750_000)
        self.assertIsNone(s.advance(state,5_799_999,NOW+10))
        self.assertEqual(s.advance(state,5_800_000,NOW+20),"trigger")
        self.assertEqual(s.advance(state,5_800_000,NOW+21),"closed")
        self.assertEqual(state["pnl"],750_000)

    def test_quote_fees_are_metadata_only(self):
        info={"inputMint":paper.USDC,"outputMint":MINT,"inAmount":str(paper.SIZE),
              "outAmount":"1000000","routePlan":[{}],"feeBps":50,
              "signatureFeeLamports":5000,"prioritizationFeeLamports":10000}
        self.assertEqual(paper.conservative_output(info,paper.USDC,MINT,paper.SIZE),990000)
        self.assertEqual(paper.quote_fees(info)["feeBps"],50)
        self.assertEqual(paper.quote_fees(info)["signatureFeeLamports"],5000)

    def test_missing_quote_marks_unverified_not_loss(self):
        state=initial()
        self.assertEqual(s.advance(state,None,NOW+10),"missing")
        self.assertEqual(s.advance(state,None,NOW+20),"trigger")
        self.assertEqual(state["trigger"],"QUOTE_UNAVAILABLE")
        self.assertIsNone(s.advance(state,None,NOW+25))
        self.assertEqual(s.advance(state,1_000_000,NOW+51),"unavailable")
        self.assertNotIn("pnl",state)

    def test_conservative_risk_limits(self):
        self.assertIsNone(s.admission(0,0,0))
        self.assertIn("concurrent",s.admission(1,0,1))
        self.assertIn("loss budget",s.admission(0,s.WORST_CASE,1))
        self.assertIn("entry limit",s.admission(0,0,20))


class ShadowTests(unittest.TestCase):
    def setUp(self):
        self.db=paper.Store(sqlite3.connect(":memory:"))
        self.addCleanup(self.db.close)

    def read(self,mint=MINT):
        row=self.db.execute("SELECT payload FROM auto_shadow_v1 WHERE mint=?",(mint,)).fetchone()
        return json.loads(row[0]) if row else None

    def enter(self,mint=MINT,at=NOW):
        b=baseline(mint,at)
        self.db.ingest(b)
        self.db.save(b,admit_shadow=True)

    def test_default_off_and_flag(self):
        self.assertFalse(auto.enabled({}))
        self.assertTrue(auto.enabled({"AUTO_PAPER_ENABLED":"true"}))
        self.enter()
        self.assertIsNone(self.db.shadow)
        self.assertEqual(self.db.summary()["open"],1)

    def test_shadow_does_not_change_baseline_and_limit_persists(self):
        self.db.shadow=auto.Shadow(self.db)
        self.enter()
        self.enter(MINT2,NOW+1)
        self.assertEqual(self.read()["status"],"open")
        self.assertEqual(self.read(MINT2)["status"],"skipped")
        self.assertEqual(self.db.summary()["open"],2)
        # Simulated restart reconnects to same durable table.
        self.db.shadow=auto.Shadow(self.db)
        self.assertEqual(self.db.shadow.due_one(NOW+10)["mint"],MINT)
        quote=Mock()
        quote.quote.side_effect=[4_000_000,3_500_000]
        self.db.shadow.process_one(quote,NOW+10,quote_error=paper.QuoteUnavailable,clock=lambda:NOW+10)
        self.assertEqual(self.read()["status"],"exit_pending")
        self.db.shadow.process_one(quote,NOW+12,quote_error=paper.QuoteUnavailable,clock=lambda:NOW+12)
        self.assertEqual(self.read()["pnl"],-1_550_000)
        self.assertEqual(self.db.summary()["open"],2)
        self.assertEqual(quote.quote.call_args.args,(MINT,auto.USDC,1_000_000))

    def test_parallel_targets_use_shared_quotes_and_continue_after_primary(self):
        self.db.shadow=auto.Shadow(self.db)
        self.enter()
        quote=Mock()
        # 10% crosses on first scheduled observation, primary and 20% on second,
        # 40% later. Each exit must use a second, fresh quote.
        values=[5_560_000,5_550_000,6_060_000,6_050_000,7_060_000,7_050_000]
        times=[10,11,20,21,30,31]
        quote.quote.side_effect=values
        for t in times[:4]:
            self.assertTrue(self.db.shadow.process_one(quote,NOW+t,
                quote_error=paper.QuoteUnavailable,clock=lambda:NOW+t))
        state=self.read()
        self.assertEqual(state["pnl"],1_000_000)
        self.assertEqual(state["comparisons"]["1000"]["pnl"],500_000)
        self.assertEqual(state["comparisons"]["2000"]["pnl"],1_000_000)
        self.assertEqual(state["comparisons"]["4000"]["status"],"open")
        self.assertEqual(self.db.execute("SELECT status FROM auto_shadow_v1 WHERE mint=?",(MINT,)).fetchone()[0],"open")
        self.enter(MINT2,NOW+22)
        self.assertEqual(self.read(MINT2)["status"],"skipped")
        self.db.shadow=auto.Shadow(self.db) # durable restart before 40% exit
        for t in times[4:]:
            self.assertTrue(self.db.shadow.process_one(quote,NOW+t,
                quote_error=paper.QuoteUnavailable,clock=lambda:NOW+t))
        self.assertEqual(quote.quote.call_count,6)
        self.assertEqual(self.read()["comparisons"]["4000"]["pnl"],2_000_000)
        self.assertIsNone(self.db.shadow.due_one(NOW+100))
        message=self.db.execute("SELECT message FROM paper_v1_outbox WHERE id=?",
                               (MINT+":auto:TARGET COMPARISON",)).fetchone()[0]
        self.assertIn("1 fully quoted groups; 0 incomplete",message)
        self.assertIn("+40%: +2.000 USDC",message)
        for target in ("+10%","+15%","+20%","+40%"):
            self.assertIn(target,message)

    def test_comparison_missing_exit_is_not_fabricated(self):
        self.db.shadow=auto.Shadow(self.db)
        self.enter()
        quote=Mock()
        quote.quote.side_effect=[5_800_000,5_800_000]
        for t in (10,11,400):
            self.db.shadow.process_one(quote,NOW+t,quote_error=paper.QuoteUnavailable,clock=lambda:NOW+t)
        state=self.read()
        self.assertEqual(state["pnl"],750_000)
        self.assertEqual(state["comparisons"]["2000"]["status"],"exit_unavailable")
        self.assertNotIn("pnl",state["comparisons"]["2000"])
        self.assertEqual(quote.quote.call_count,2)
        self.assertIsNone(self.db.shadow.due_one(NOW+401))
        message=self.db.execute("SELECT message FROM paper_v1_outbox WHERE id=?",
                               (MINT+":auto:TARGET COMPARISON",)).fetchone()[0]
        self.assertIn("0 fully quoted groups; 1 incomplete",message)
        self.assertIn("UNVERIFIED",message)

    def test_expired_exit_never_backfills(self):
        self.db.shadow=auto.Shadow(self.db)
        self.enter()
        quote=Mock()
        quote.quote.return_value=4_000_000
        self.db.shadow.process_one(quote,NOW+10,quote_error=paper.QuoteUnavailable,clock=lambda:NOW+10)
        quote.reset_mock()
        self.db.shadow.process_one(quote,NOW+41,quote_error=paper.QuoteUnavailable,clock=lambda:NOW+41)
        quote.quote.assert_not_called()
        self.assertEqual(self.read()["status"],"exit_unavailable")
        self.assertNotIn("pnl",self.read())
        self.enter(MINT2,NOW+42)
        self.assertEqual(self.read(MINT2)["status"],"skipped")

    def test_missed_monitoring_window_never_backfills(self):
        self.db.shadow=auto.Shadow(self.db)
        self.enter()
        quote=Mock()
        quote.quote.return_value=7_000_000
        self.db.shadow.process_one(quote,NOW+400,quote_error=paper.QuoteUnavailable,clock=lambda:NOW+400)
        self.assertEqual(self.read()["status"],"exit_unavailable")
        self.assertNotIn("pnl",self.read())

    def test_actual_entry_path_attaches_only_on_guard_approval(self):
        self.db.shadow=auto.Shadow(self.db)
        b=baseline()
        self.db.ingest(b)
        q=Mock()
        q.quote.side_effect=[1_000_000,4_950_000]
        paper.process_position(self.db,q,self.db.due(NOW)[0],NOW,clock=lambda:NOW,
                               guard=lambda *a,**kw:{"status":"PASS"})
        self.assertEqual(self.read()["status"],"open")
        self.assertEqual(self.db.summary()["open"],1)


if __name__=="__main__":
    unittest.main()
