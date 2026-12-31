import unittest
from shadow_entry_profiles import compare_entries
from shadow_exit_profiles import EXIT_PROFILES
from auto_strategy import POLICY, initial, advance

class ShadowProfilesTest(unittest.TestCase):
    def entry(self, **overrides):
        args = dict(baseline_pass=True, liquidity=25000, snapshot_age=5,
                    initial_usdc=5, exit_usdc=4.9, extra_cost=.05, confirmations=2)
        args.update(overrides)
        return compare_entries(**args)

    def test_cost_filters(self):
        result = self.entry(exit_usdc=4.85)
        self.assertTrue(result["balanced_5"]["eligible"])
        self.assertFalse(result["balanced_3"]["eligible"])
        self.assertFalse(result["conservative_2"]["eligible"])

    def test_fail_closed(self):
        for overrides in (dict(baseline_pass=False), dict(confirmations=1),
                          dict(snapshot_age=46), dict(liquidity=float("nan")),
                          dict(initial_usdc=0)):
            self.assertFalse(any(r["eligible"] for r in self.entry(**overrides).values()))

    def test_baseline_unchanged(self):
        self.assertEqual(POLICY.sample_seconds, 10)
        self.assertEqual(POLICY.stop_loss_bps, 1000)

    def test_trailing_refresh(self):
        p = EXIT_PROFILES["trailing"]
        s = initial("mint", "test", 100, 0, 4950000, p)
        advance(s, 6000000, 5, p)
        self.assertEqual(advance(s, 5600000, 10, p), "trigger")
        self.assertEqual(s["trigger"], "TRAILING_EXIT")
        self.assertEqual(advance(s, 5500000, 11, p), "closed")
        self.assertEqual(s["pnl"], 450000)


class PassiveIntegrationTest(unittest.TestCase):
    def setUp(self):
        import sqlite3
        import paper_tracker
        self.store = paper_tracker.Store(sqlite3.connect(":memory:"))
        self.addCleanup(self.store.close)

    def test_exact_cost_boundary(self):
        from shadow_entry_profiles import cost_pass
        self.assertTrue(cost_pass(5_000_000, 4_900_000, 50_000, 300))
        self.assertFalse(cost_pass(5_000_000, 4_899_999, 50_000, 300))
        self.assertTrue(cost_pass(5, 4.9, .05, 300))
        self.assertIsNone(cost_pass(5, float("nan"), .05, 300))

    def test_single_confirmation_not_eligible_but_first_pass_known(self):
        comparison = compare_entries(baseline_pass=True, liquidity=20000,
            snapshot_age=10, initial_usdc=5, exit_usdc=4.95, extra_cost=.05,
            confirmations=1)
        self.assertTrue(all(r["first_pass"] == "pass" and not r["eligible"]
                            for r in comparison.values()))
        unknown = compare_entries(baseline_pass=True, liquidity=None,
            snapshot_age=5, initial_usdc=5, exit_usdc=4.95, extra_cost=.05,
            confirmations=1)
        self.assertTrue(all(r["first_pass"] == "unknown" for r in unknown.values()))

    def test_actual_guard_entry_persists_fresh_rechecked_liquidity(self):
        import paper_tracker as p
        import entry_guard as g
        from test_entry_guard import event, trade, NOW
        from unittest.mock import Mock
        self.store.ingest(event())
        quote = Mock()
        quote.quote.side_effect = [1_000_000, 4_900_000]
        def guard(data, *, clock):
            return g.check_entry(data, clock=clock,
                market_fetch=lambda *_: {"price": .0000288, "liquidity": 19000},
                trade_fetch=lambda *_: [trade(i) for i in range(6)])
        p.process_position(self.store, quote, self.store.due(NOW)[0], NOW,
                           clock=lambda: NOW, guard=guard)
        row = self.store.due(NOW+60)[0]
        self.assertEqual(row["shadow_entry_version"], 2)
        self.assertEqual(row["shadow_entry_comparison"]["balanced_3"]["first_pass"], "pass")
        self.assertFalse(row["shadow_entry_comparison"]["balanced_3"]["eligible"])
        self.assertIn("thin_liquidity", row["shadow_entry_comparison"]["conservative_2"]["reasons"])
        self.assertEqual(quote.quote.call_count, 2)
        self.assertEqual(row["status"], "open")

    def test_cost_cohort_legacy_unknown_and_losses(self):
        from shadow_entry_profiles import summarize
        rows = [
            {"status":"closed", "pnl": -4_000_000, "entry_round_trip_usdc": 4_750_000},
            {"status":"closed", "pnl": 900_000, "entry_round_trip_usdc": 4_780_000},
            {"status":"closed", "pnl": 500_000, "entry_round_trip_usdc": 4_950_000},
            {"status":"exit_unavailable", "entry_round_trip_usdc": 4_900_000},
            {"status":"closed", "pnl": 1_000_000},
            {"status":"entry_blocked"}
        ]
        n, stats = summarize(rows)
        r = stats[("cost", "balanced_5")]
        self.assertEqual(n, 5)
        self.assertEqual((r["kept"], r["blocked"], r["unknown"]), (2,2,1))
        self.assertEqual((r["kept_net"], r["avoided_loss"], r["missed_profit"]),
                         (500_000,4_000_000,900_000))
        self.assertEqual(r["missing_outcome"], 1)
        self.assertEqual(stats[("first_pass","balanced_5")]["unknown"], 5)

    def test_shared_quotes_no_extra_schedule_and_restart(self):
        import json
        from unittest.mock import Mock
        import paper_tracker as p
        import auto_paper as a
        import shadow_exit_profiles as x
        from test_auto_paper import baseline, NOW, MINT
        self.store.shadow = a.Shadow(self.store)
        b = baseline()
        self.store.ingest(b)
        self.store.save(b, admit_shadow=True)
        quote = Mock()
        quote.quote.side_effect = [5_600_000,5_550_000,6_050_000,6_000_000,7_100_000,7_000_000]
        for t in (10,11,20,21,30,31):
            self.assertTrue(self.store.shadow.process_one(quote, NOW+t,
                quote_error=p.QuoteUnavailable, clock=lambda:NOW+t))
            self.store.shadow = a.Shadow(self.store)
        group = json.loads(self.store.execute("SELECT payload FROM auto_shadow_v1 WHERE mint=?",(MINT,)).fetchone()[0])
        self.assertEqual(quote.quote.call_count, 6)
        self.assertIsNone(self.store.shadow.due_one(NOW+100))
        self.assertEqual(group[x.KEY]["quick_scalp"]["pnl"], 500_000)
        self.assertEqual(group[x.KEY]["balanced"]["pnl"], 950_000)
        self.assertEqual(group[x.KEY]["trailing"]["pnl"], 1_950_000)
        self.assertEqual(group["pnl"], 950_000)
        self.assertEqual(x.summarize([group])[:3], (1,1,0))
        import daily_report
        report = daily_report.build(self.store, 0)
        self.assertIn("1 all-four matched",report)
        self.assertIn("no additional quote requests", report)
        self.assertLess(len(report), 4096)

    def test_stream_ends_without_confirmation(self):
        import shadow_exit_profiles as x
        from auto_strategy import initial
        group = initial("mint","name",100,0,4_950_000)
        x.start(group,4_950_000)
        x.observe(group, 6_100_000, 10)
        self.assertEqual(group[x.KEY]["quick_scalp"]["status"], "exit_pending")
        x.finish_stream(group, 10)
        self.assertEqual(group[x.KEY]["quick_scalp"]["status"], "exit_unavailable")
        self.assertNotIn("pnl",group[x.KEY]["quick_scalp"])
        self.assertEqual(x.summarize([group])[1],0)

if __name__ == "__main__":
    unittest.main()


class DynamicExitTest(unittest.TestCase):
    def test_soft_drop_recovery_and_confirm(self):
        import shadow_exit_profiles as x
        p=x.DYNAMIC_POLICIES["confirmed"]
        state=initial("mint","test",100,0,4_950_000,p)
        x.advance_dynamic("confirmed",state,4_560_000,10)
        # A modest gradual loss below -10%, no immediate rapid-drop signal.
        self.assertIsNone(x.advance_dynamic("confirmed",state,4_510_000,20))
        self.assertEqual(state["soft_stop_at"],20)
        x.advance_dynamic("confirmed",state,4_850_000,30)
        self.assertNotIn("soft_stop_at",state)
        self.assertEqual(state["status"],"open")
        x.advance_dynamic("confirmed",state,4_500_000,40)
        self.assertEqual(x.advance_dynamic("confirmed",state,4_450_000,50),"trigger")
        self.assertEqual(state["trigger"],"CONFIRMED_SOFT_DROP")
        self.assertNotIn("pnl",state)
        x.advance_dynamic("confirmed",state,4_400_000,52)
        self.assertEqual(state["pnl"],-650_000)

    def test_rapid_and_hard_protection_and_profit_trail(self):
        import shadow_exit_profiles as x
        p=x.DYNAMIC_POLICIES["adaptive"]
        state=initial("mint","test",100,0,4_950_000,p)
        self.assertEqual(x.advance_dynamic("adaptive",state,4_000_000,10),"trigger")
        self.assertEqual(state["trigger"],"RAPID_DROP")
        state=initial("mint","test",100,0,4_950_000,p)
        x.advance_dynamic("adaptive",state,3_950_000,30)
        self.assertEqual(state["trigger"],"STOP_LOSS")
        state=initial("mint","test",100,0,4_950_000,p)
        x.advance_dynamic("adaptive",state,5_900_000,10)
        self.assertEqual(state["status"],"open")
        x.advance_dynamic("adaptive",state,6_450_000,20)
        self.assertEqual(x.advance_dynamic("adaptive",state,5_900_000,30),"trigger")
        self.assertEqual(state["trigger"],"TRAILING_EXIT")
        self.assertEqual(p.hold_seconds,300)

    def test_missing_does_not_confirm_and_late_exit_unknown(self):
        import shadow_exit_profiles as x
        p=x.DYNAMIC_POLICIES["confirmed"]
        s=initial("mint","test",100,0,4_950_000,p)
        x.advance_dynamic("confirmed",s,4_500_000,10)
        x.advance_dynamic("confirmed",s,None,20)
        x.advance_dynamic("confirmed",s,4_480_000,30)
        self.assertEqual(s["status"],"open")
        x.advance_dynamic("confirmed",s,4_400_000,40)
        x.advance_dynamic("confirmed",s,5_800_000,71)
        self.assertEqual(s["status"],"exit_unavailable")
        self.assertNotIn("pnl",s)

    def test_matched_shared_and_continuation_restart_budget(self):
        import sqlite3
        import json
        from unittest.mock import Mock
        import paper_tracker as p
        import auto_paper as a
        import shadow_exit_profiles as x
        import daily_report
        from test_auto_paper import baseline, NOW, MINT, MINT2
        store=p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(store.close)
        store.dynamic=x.DynamicResearch(store)
        store.shadow=a.Shadow(store)
        b=baseline()
        store.ingest(b)
        store.save(b,admit_shadow=True)
        q=Mock()
        q.quote.side_effect=[5_900_000,5_850_000,7_100_000,7_020_000]
        for t in (10,11,20,21):
            self.assertTrue(store.shadow.process_one(q,NOW+t,quote_error=p.QuoteUnavailable,clock=lambda:NOW+t))
        self.assertEqual(q.quote.call_count,4)
        got=store.dynamic.summary(0,86400)
        self.assertEqual(got["matched"],1)
        self.assertEqual(got["extra"],0)
        self.assertEqual(got["shared"],4)
        self.assertEqual(got["stats"]["control"][0],800_000)
        self.assertEqual(got["stats"]["adaptive"][0],1_970_000)
        self.assertIn("Dynamic exit V2: 1 matched",daily_report.build(store,0))
        # Research tracks even when the separate auto engine skips.
        b=baseline(MINT2,at=NOW+120)
        store.ingest(b)
        store.save(b,admit_shadow=True)
        store.dynamic=x.DynamicResearch(store)
        q.quote.side_effect=[5_300_000]
        self.assertTrue(store.dynamic.process_one(q,NOW+130,quote_error=p.QuoteUnavailable,clock=lambda:NOW+130))
        self.assertEqual(store.dynamic.summary(0,86400)["extra"],1)
        self.assertEqual(store.execute("SELECT attempts FROM dynamic_exit_v2_budget").fetchone()[0],1)
        store.execute("UPDATE dynamic_exit_v2_budget SET attempts=?",(x.DYNAMIC_MAX_EXTRA_PER_DAY,))
        store.connection.commit()
        self.assertFalse(store.dynamic.process_one(q,NOW+140,quote_error=p.QuoteUnavailable,clock=lambda:NOW+140))
        self.assertEqual(store.dynamic.summary(0,86400)["incomplete"],1)
        self.assertEqual(q.quote.call_count,5)

    def test_extra_quote_429_pauses_and_entry_capacity(self):
        import sqlite3
        from unittest.mock import Mock
        import paper_tracker as p
        import shadow_exit_profiles as x
        from test_auto_paper import baseline, NOW, MINT2
        store=p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(store.close)
        store.dynamic=x.DynamicResearch(store)
        store.dynamic.admit(baseline())
        store.dynamic.admit(baseline(MINT2,at=NOW+1))
        q=Mock()
        q.quote.side_effect=p.QuoteUnavailable("HTTP 429")
        store.dynamic.process_one(q,NOW+10,quote_error=p.QuoteUnavailable,clock=lambda:NOW+10)
        self.assertEqual(store.execute("SELECT paused FROM dynamic_exit_v2_budget").fetchone()[0],1)
        store.dynamic.process_one(q,NOW+20,quote_error=p.QuoteUnavailable,clock=lambda:NOW+20)
        self.assertEqual(q.quote.call_count,1)
        got=store.dynamic.summary(0,86400)
        self.assertEqual((got["matched"],got["incomplete"],got["skipped"]),(0,1,1))
