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

if __name__ == "__main__":
    unittest.main()
