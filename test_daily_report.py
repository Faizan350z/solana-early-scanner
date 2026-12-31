import json
import sqlite3
import unittest
from unittest.mock import Mock
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import daily_report as d
import paper_tracker as p
import recovery_paper as r
import auto_paper
import scanner
import entry_guard
from test_entry_guard import event, trade, NOW, MINT
from test_recovery_paper import TEMP


class V2Tests(unittest.TestCase):
    def setUp(self):
        self.store=p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(self.store.close)

    def test_rolling_report_separates_unknown_and_known_net(self):
        self.assertIn("N/A (no quoted exits)",d.build(self.store,0,rolling=True))
        self.store.ingest(event())
        data=self.store.due(NOW)[0]
        data.update(status="closed",pnl=-100_000,due=0)
        self.store.save(data)
        self.store.ingest(dict(event(),mint="F"*32))
        data=self.store.due(NOW)[0]
        data.update(status="exit_unavailable",due=0)
        self.store.save(data)
        msg=d.build(self.store,0,rolling=True)
        self.assertIn("PAPER ROLLING 24H REPORT",msg)
        self.assertIn("Quoted exits: 1 | Positive: 0 | Non-positive: 1 | Known net: -0.100 USDC",msg)
        self.assertIn("Missing entry/exit quotes: 0/1",msg)
        self.assertIsNone(self.store.next_message())

    def test_report_once_persisted_after_utc_offset(self):
        d.init(self.store)
        self.store.ingest(event())
        data=self.store.due(NOW)[0]
        data.update(status="closed",pnl=500_000,due=0)
        self.store.save(data)
        self.store.ingest(dict(event(),mint="F"*32))
        p.block_entry(self.store,self.store.due(NOW)[0],TEMP)
        self.assertFalse(d.enqueue(self.store,d.DAY+d.REPORT_OFFSET-1))
        self.assertTrue(d.enqueue(self.store,d.DAY+d.REPORT_OFFSET))
        key,msg=self.store.execute("SELECT id,message FROM paper_v1_outbox WHERE id LIKE 'daily-report:%'").fetchone()
        self.assertIn("2 unique token records | 1 blocked",msg)
        self.assertIn("Known net: +0.500 USDC",msg)
        self.store.sent(key)
        self.assertFalse(d.enqueue(self.store,d.DAY+d.REPORT_OFFSET+10))
        self.assertIsNone(self.store.execute("SELECT id FROM paper_v1_outbox WHERE id LIKE 'daily-report:%'").fetchone())

    def test_report_excludes_unknown_alternatives(self):
        self.store.shadow=auto_paper.Shadow(self.store)
        base=dict(event(),entry_at=NOW,token_amount=1000,entry_round_trip_usdc=4_900_000)
        self.store.shadow.admit(base)
        raw=self.store.execute("SELECT payload FROM auto_shadow_v1").fetchone()[0]
        s=json.loads(raw)
        for state in auto_paper.variants(s):
            state.update(status="closed",pnl=100_000,finished_at=NOW+10)
        s["comparisons"]["4000"].update(status="exit_unavailable",pnl=None)
        self.store.shadow.persist(s)
        msg=d.build(self.store,0)
        self.assertIn("0 matched | 1 incomplete",msg)
        self.assertNotIn("+10%:",msg)

    def test_fast_recovery_is_bounded_and_old_state_remains_v1(self):
        self.store.recovery=r.Recovery(self.store,fast=True)
        rec=self.store.recovery
        self.store.ingest(event())
        p.block_entry(self.store,self.store.due(NOW)[0],TEMP,now=NOW)
        quote=Mock()
        quote.quote.side_effect=[1000,2000,4_900_000,4_300_000,4_100_000]
        check=Mock(return_value={"decision":"PASS","reason":"recovered"})
        for t in (1000,1030,1040,1041):
            rec.process_one(quote,t,quote_error=p.QuoteUnavailable,clock=lambda:t,check=check)
        data=json.loads(self.store.execute("SELECT payload FROM recovery_paper_v1").fetchone()[0])
        state=data["recovery_state"]
        self.assertEqual(state["strategy"],"recovery_v2")
        self.assertEqual(state["trigger"],"RAPID_DROP")
        self.assertEqual(state["trigger_pnl"],-750_000)
        self.assertEqual(state["pnl"],-950_000)
        self.assertEqual(r.policy_for({}).sample_seconds,30)
        self.assertEqual(r.policy_for(data).sample_seconds,10)
        data["quote_count"]=r.FAST_MAX_QUOTES
        with self.assertRaises(p.QuoteUnavailable):
            rec.take_quote(data,quote,r.USDC,MINT,p.SIZE,p.QuoteUnavailable)

    def test_trade_diagnostics_do_not_relax_gate(self):
        result=entry_guard.check_entry(event(),clock=lambda:NOW,
            market_fetch=lambda *_:{"price":.0000288,"liquidity":20000},
            trade_fetch=lambda *_:[trade(i,seconds=40) for i in range(6)])
        self.assertEqual(result["status"],"WAIT")
        self.assertEqual(result["diagnostics"]["recent_rows"],0)
        failed=entry_guard.check_entry(event(),clock=lambda:NOW,market_fetch=Mock(side_effect=TimeoutError))
        self.assertEqual(failed["diagnostics"]["phase"],"market")
        self.assertEqual(failed["status"],"WAIT")

    def test_state_retains_recency_and_migrates_pool_keys(self):
        with TemporaryDirectory() as directory, patch.object(scanner,"STATE",Path(directory)/"state.json"):
            scanner.save_state({f"mint{i}:pool":None for i in range(1502)})
            seen=scanner.load_state()
            self.assertEqual(len(seen),1500)
            self.assertNotIn("mint0:pool",seen)
            self.assertIn("mint1501:pool",seen)

    def test_scanner_deduplicates_new_pools_for_same_token(self):
        from test_developer_integration import pool, safe_report
        with TemporaryDirectory() as directory:
            root=Path(directory)
            with patch.object(scanner,"STATE",root/"state.json"), \
                 patch.object(scanner,"DEVELOPER_QUEUE",root/"queue.json"), \
                 patch.dict("os.environ",{"DEV_TELEGRAM_ENABLED":"false","RUGCHECK_TEST_MODE":"false",
                    "PAPER_TRACKER_ENABLED":"false","EARLY_DISCOVERY_ENABLED":"false"}), \
                 patch.object(scanner,"send_telegram") as send, \
                 patch.object(scanner,"get_json") as market, \
                 patch.object(scanner,"rugcheck_report",return_value=safe_report()) as security:
                market.return_value={"data":[pool(MINT,0),pool(MINT,1)]}
                scanner.main()
                self.assertEqual(send.call_count,1)
                self.assertEqual(security.call_count,1)
                market.return_value={"data":[pool(MINT,2),pool("F"*32,3)]}
                scanner.main()
                self.assertEqual(send.call_count,2)
                self.assertEqual(security.call_count,2)


class WeeklyEvidenceTests(unittest.TestCase):
    def test_drawdown_pf_stress_and_unknown(self):
        m=d.evidence_metrics([(1000,"C",500_000),(20,"A",1_000_000),(30,"B",-2_000_000)],1)
        self.assertEqual((m["n"],m["wins"],m["net"],m["worst"],m["drawdown"]),
                         (3,2,-500_000,-2_000_000,2_000_000))
        self.assertEqual(m["pf"],.75)
        self.assertEqual(m["stress"],-5_850_000)
        self.assertEqual(m["positive_days"],0)
        self.assertIsNone(d.evidence_metrics([(1000,"C",500_000)])["pf"])

    def test_same_entry_only_and_no_double_counting(self):
        import shadow_exit_profiles as x
        from test_auto_paper import baseline
        store=p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(store.close)
        store.shadow=auto_paper.Shadow(store)
        store.dynamic=x.DynamicResearch(store)
        base=baseline(at=1000)
        store.ingest(base)
        store.save(base,admit_shadow=True)
        raw=store.execute("SELECT payload FROM dynamic_exit_v2").fetchone()[0]
        group=json.loads(raw)
        for state in group["states"].values():
            state.update(status="closed",pnl=250_000,finished_at=1010)
        store.dynamic.save(group)
        auto=json.loads(store.execute("SELECT payload FROM auto_shadow_v1").fetchone()[0])
        auto.update(status="closed",pnl=-200_000,finished_at=1010)
        store.shadow.persist(auto)
        base.update(status="closed",pnl=500_000,due=0)
        store.save(base)
        report=d.weekly_scorecard(store,d.DAY)
        self.assertIn("V2 lifetime matched sample: 1/100",report)
        self.assertIn("V2 adaptive: n=1, wins 1/1, net +0.250 USDC",report)
        self.assertIn("Matched +15% auto: n=1, wins 0/1, net -0.200 USDC",report)
        self.assertIn("SAMPLE NOT READY",report)
        base["token_amount"]+=1
        store.save(base)
        report=d.weekly_scorecard(store,d.DAY)
        self.assertIn("0 matched; incomplete 1",report)
        self.assertNotIn("V2 adaptive: n=1",report)

    def test_pending_not_stressed_as_final_missing(self):
        import shadow_exit_profiles as x
        from test_auto_paper import baseline
        store=p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(store.close)
        store.dynamic=x.DynamicResearch(store)
        base=baseline(at=1000)
        store.ingest(base)
        store.save(base,admit_shadow=True)
        report=d.weekly_scorecard(store,d.DAY)
        self.assertIn("0 matched; incomplete 0; pending 1",report)
        self.assertIn("V2 adaptive: 0 matched; P/L N/A",report)
        # A quote that never arrived is not a zero-dollar result.
        base.update(status="exit_unavailable",due=0)
        store.save(base)
        raw=store.execute("SELECT payload FROM dynamic_exit_v2").fetchone()[0]
        group=json.loads(raw)
        for s in group["states"].values():
            s.update(status="exit_unavailable",due=0)
        store.dynamic.save(group)
        report=d.weekly_scorecard(store,d.DAY)
        self.assertIn("0 matched; incomplete 1; pending 0",report)
        self.assertIn("V2 adaptive: 0 matched; stress unknown scenarios -5.050 USDC",report)
