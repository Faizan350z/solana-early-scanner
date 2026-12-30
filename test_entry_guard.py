import sqlite3
import unittest
from urllib.error import HTTPError, URLError
from urllib.request import Request
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import scanner
from unittest.mock import Mock
from datetime import datetime, timezone

import entry_guard as g
import paper_tracker as p

MINT = "A" * 32
POOL = "B" * 32
CREATOR = "C" * 32
OWNER = "D" * 32
BUYER = "E" * 32
SOL = "So11111111111111111111111111111111111111112"
NOW = 1000


def context(**changes):
    c = {"metrics": {"liquidity": 20000, "volume": 1000, "buys": 50, "sells": 10},
         "security": {"mint_active": False, "freeze_active": False, "top10": 33.46,
                      "lp_locked": 100, "risk_levels": [], "insiders": 0,
                      "networks_present": False}, "creator": CREATOR, "top_owners": [OWNER],
         "price": .0000288, "pool_age": 55, "observed_at": NOW}
    c.update(changes)
    return c


def event(c=None):
    return {"mint": MINT, "pool": POOL, "name": "Test", "score": 7.9,
            "alert_at": NOW, "entry_context": c or context(), "strategy": "guard_v1"}


def trade(i, sender=BUYER, side="buy", volume=20, seconds=5):
    fr, to = (SOL, MINT) if side == "buy" else (MINT, SOL)
    return {"id": str(i), "attributes": {"block_timestamp": datetime.fromtimestamp(
        NOW-seconds, timezone.utc).isoformat(), "from_token_address": fr,
        "to_token_address": to, "volume_in_usd": volume,
        "tx_from_address": sender, "tx_hash": str(i)}}


class EntryGateTests(unittest.TestCase):
    def check(self, data=None, market=None, rows=None):
        return g.check_entry(data or event(), clock=lambda: NOW,
                             market_fetch=lambda *_: market or {"price": .0000288, "liquidity": 20000},
                             trade_fetch=lambda *_: rows if rows is not None else [trade(i) for i in range(6)])

    def test_fomo_original_alert_snapshot_waits(self):
        # Only facts already available at alert, not hindsight.
        c = context(metrics={"liquidity":9633,"volume":5854,"buys":181,"sells":66})
        self.assertEqual(g.snapshot_gate(c, NOW)["status"], "WAIT")

    def test_missing_or_stale_context_waits(self):
        self.assertEqual(g.snapshot_gate(None, NOW)["status"], "WAIT")
        self.assertEqual(g.snapshot_gate(context(observed_at=NOW-46), NOW)["status"], "WAIT")
        self.assertEqual(g.snapshot_gate(context(creator=None), NOW)["status"], "WAIT")
        self.assertEqual(g.snapshot_gate(context(security={}), NOW)["status"], "WAIT")

    def test_pass_has_limitations(self):
        self.assertEqual(self.check()["status"], "PASS")
        self.assertIn("pre-migration", str(self.check()["limitations"]))

    def test_liquidity_price_and_late_entry(self):
        cases = [({"liquidity": 17000,"price":.0000288},"AVOID"),
                 ({"liquidity":20000,"price":.000020},"AVOID"),
                 ({"liquidity":20000,"price":.000040},"WAIT")]
        for market, verdict in cases:
            self.assertEqual(self.check(market=market)["status"], verdict)

    def test_creator_sell_and_large_top_holder_exit(self):
        rows = [trade(i) for i in range(6)]
        self.assertEqual(self.check(rows=rows+[trade(8, CREATOR,"sell",10)])["status"],"AVOID")
        self.assertEqual(self.check(rows=rows+[trade(8, OWNER,"sell",1100)])["status"],"AVOID")
        self.assertEqual(self.check(rows=[])["status"], "WAIT")
        self.assertEqual(self.check(rows=[trade(i,seconds=40) for i in range(6)])["status"], "WAIT")

    def test_temporary_fetch_failure_stays_wait_and_is_labeled(self):
        for phase in ("market","trades"):
            for exc in (TimeoutError(), HTTPError("https://example.invalid",429,"limit",None,None),
                        HTTPError("https://example.invalid",503,"busy",None,None),
                        URLError(ConnectionResetError()), scanner.ProviderCooldown("market",60)):
                market=Mock(return_value={"price":.0000288,"liquidity":20000})
                trades=Mock(return_value=[])
                (market if phase=="market" else trades).side_effect=exc
                d=g.check_entry(event(),clock=lambda:NOW,market_fetch=market,trade_fetch=trades)
                self.assertEqual(d["status"],"WAIT")
                self.assertEqual(d["recovery_cohort"],"data_retry")
                self.assertTrue(d["diagnostics"]["temporary_provider_failure"])
                self.assertEqual(d["diagnostics"]["phase"],phase)

    def test_no_recovery_on_malformed_data_permanent_http_or_security(self):
        for exc in (ValueError("bad payload"),TypeError(),
                    HTTPError("https://example.invalid",401,"auth",None,None),
                    HTTPError("https://example.invalid",404,"not found",None,None)):
            d=g.check_entry(event(),clock=lambda:NOW,market_fetch=Mock(side_effect=exc))
            self.assertNotIn("recovery_eligible",d)
        market=Mock(side_effect=TimeoutError())
        for c in (context(security={}),context(observed_at=NOW-100)):
            d=g.check_entry(event(c),clock=lambda:NOW,market_fetch=market)
            self.assertNotIn("recovery_eligible",d)
        market.assert_not_called()
        d=g.check_entry(event(context(top_owners=[])),clock=lambda:NOW,market_fetch=market)
        self.assertNotIn("recovery_eligible",d)

    def test_provider_rate_limit_shared_and_independent(self):
        gt=Request(scanner.GT+"/networks/solana/new_pools")
        dex=Request(scanner.DEX+"/token-pairs/v1/solana/test")
        limited=Mock(side_effect=HTTPError(gt.full_url,429,"limited",{"Retry-After":"75"},None))
        with TemporaryDirectory() as tmp, patch.object(scanner,"COOLDOWN_DB",Path(tmp)/"cooldown.sqlite"), patch.object(scanner.time,"time",return_value=NOW):
            with self.assertRaises(HTTPError):
                scanner.public_data_json(gt,timeout=4,opener=limited)
            self.assertEqual(scanner.public_cooldown("api.geckoterminal.com"),75)
            # A different caller, same on-disk cooldown, no upstream request.
            with self.assertRaises(scanner.ProviderCooldown):
                scanner.public_data_json(gt,timeout=4,opener=limited)
            limited.assert_called_once()
            self.assertEqual(scanner.public_cooldown("api.dexscreener.com"),0)
            other=Mock(side_effect=TimeoutError())
            with self.assertRaises(TimeoutError):
                scanner.public_data_json(dex,timeout=4,opener=other)
            other.assert_called_once()
            scanner.public_cooldown("api.geckoterminal.com",until=NOW+30)
            self.assertEqual(scanner.public_cooldown("api.geckoterminal.com"),75)
            self.assertEqual(scanner.public_cooldown("api.geckoterminal.com",now=NOW+76),0)
            self.assertEqual(scanner.retry_after_seconds({},NOW),30)

    def test_roundtrip_and_explicit_rejection(self):
        self.assertEqual(g.round_trip_gate(p.SIZE, 4_500_000, p.EXTRA_COST)["status"], "AVOID")
        self.assertEqual(g.round_trip_gate(p.SIZE, 4_950_000, p.EXTRA_COST)["status"], "PASS")
        db = p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(db.close)
        db.ingest(event())
        quote = Mock()
        p.process_position(db, quote, db.due(NOW)[0], NOW, clock=lambda: NOW,
                           guard=lambda *a, **kw: g.result("WAIT", "No recent trade data"))
        quote.quote.assert_not_called()
        self.assertEqual(db.summary()["blocked"], 1)
        self.assertEqual(db.summary()["open"], 0)
        self.assertIn("No simulated purchase", db.next_message()[1])

    def test_roundtrip_bad_or_no_quote_never_opens(self):
        db = p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(db.close)
        db.ingest(event())
        quote = Mock()
        quote.quote.side_effect = [1000, 4_000_000]
        p.process_position(db, quote, db.due(NOW)[0], NOW, clock=lambda: NOW,
                           guard=lambda *a, **kw: g.result("PASS"))
        self.assertEqual(db.summary()["blocked"], 1)
        self.assertEqual(db.summary()["open"], 0)

    def test_actual_worker_missing_context_never_opens(self):
        db = p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(db.close)
        e = event()
        del e["entry_context"]
        db.ingest(e)
        quote = Mock()
        p.process_position(db, quote, db.due(NOW)[0], NOW, clock=lambda: NOW)
        quote.quote.assert_not_called()
        self.assertEqual(db.summary()["blocked"], 1)


if __name__ == "__main__":
    unittest.main()
