import unittest
from profit_potential import score_potential, holder_pct, security_snapshot

METRICS = {"liquidity": 20000, "volume": 2000, "buys": 25, "sells": 5}
SECURITY = {"mint_active": False, "freeze_active": False, "top10": 35,
            "lp_locked": 100, "risk_levels": [], "insiders": 0, "networks_present": False}
TRADES = {"rows_checked": 20, "buy_usd": 2000, "sell_usd": 300}


class PotentialTests(unittest.TestCase):
    def test_high_heuristic_and_known_input_coverage(self):
        r = score_potential(METRICS, SECURITY, TRADES)
        self.assertEqual(r["score"], 10)
        self.assertEqual(r["coverage"], 100)
        self.assertFalse(r["flags"])

    def test_unsafe_authority_overrides_momentum(self):
        for risk in ({"mint_active": True}, {"freeze_active": True}, {"top10": 80},
                     {"lp_locked": 20}, {"risk_levels": ["danger"]}, {"insiders": 1}):
            r = score_potential(METRICS, dict(SECURITY, **risk), TRADES)
            self.assertLessEqual(r["score"], 3)
            self.assertTrue(r["flags"])

    def test_missing_security_never_counts_as_safe(self):
        r = score_potential(METRICS, {}, {})
        self.assertLessEqual(r["score"], 4)
        self.assertEqual(r["coverage"], 40)
        self.assertIn("LP lock", r["missing"])
        self.assertIsNone(score_potential()["score"])

    def test_malformed_and_missing_fields(self):
        self.assertIsNone(holder_pct([]))
        self.assertIsNone(holder_pct([{"pct": None}]))
        self.assertEqual(holder_pct([{"pct": "10"}, {"pct": 15}]), 25)
        self.assertIsNone(security_snapshot({"available": True})["risk_levels"])
        self.assertIsNone(security_snapshot({"available": True})["mint_active"])
        self.assertIsNone(security_snapshot({"available": True, "lp_locked_pct": -1})["lp_locked"])


if __name__ == "__main__":
    unittest.main()
