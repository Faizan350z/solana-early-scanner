import unittest
from profit_potential import score_potential, holder_pct, security_snapshot, risk_explanations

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

    def test_plain_language_for_risks_and_actual_reported_names(self):
        security = dict(SECURITY, mint_active=True, freeze_active=True, top10=82.5,
                        lp_locked=10, insiders=2, risk_levels=["warn"],
                        risk_details=[{"name": "Mutable metadata", "level": "warn"}])
        notes = "\n".join(risk_explanations(METRICS, security, TRADES))
        for expected in ("dilute holders", "unable to sell", "82.5%", "10.0%",
                         "withdrawn", "not proof of ownership", "Mutable metadata", "changeable"):
            self.assertIn(expected, notes)
        self.assertEqual(score_potential(METRICS, security, TRADES)["score"], 3)

    def test_moderate_market_risks_and_unknown_data(self):
        notes = "\n".join(risk_explanations({"liquidity": 6500, "volume": 300},
                                          {"top10": 60, "lp_locked": 75},
                                          {"rows_checked": 5, "buy_usd": 100, "sell_usd": 300},
                                          {"rows_checked": 5, "buy_usd": 0, "sell_usd": 100}))
        for expected in ("60.0%", "75.0%", "Thin pool liquidity", "Low 5m volume",
                         "sell pressure", "net selling"):
            self.assertIn(expected, notes)
        self.assertEqual(risk_explanations(), [])

    def test_rugcheck_snapshot_preserves_names_and_limits_unknown_claims(self):
        check = {"available": True, "risks_known": True,
                 "risks": [{"name": "Unfamiliar issue", "level": "danger"}]}
        snap = security_snapshot(check)
        self.assertEqual(snap["risk_details"][0]["name"], "Unfamiliar issue")
        notes = "\n".join(risk_explanations(security=snap))
        self.assertIn("Unfamiliar issue (danger)", notes)
        self.assertIn("check the exact details", notes)

    def test_malformed_and_missing_fields(self):
        self.assertIsNone(holder_pct([]))
        self.assertIsNone(holder_pct([{"pct": None}]))
        self.assertEqual(holder_pct([{"pct": "10"}, {"pct": 15}]), 25)
        self.assertIsNone(security_snapshot({"available": True})["risk_levels"])
        self.assertIsNone(security_snapshot({"available": True})["mint_active"])
        self.assertIsNone(security_snapshot({"available": True, "lp_locked_pct": -1})["lp_locked"])


if __name__ == "__main__":
    unittest.main()
