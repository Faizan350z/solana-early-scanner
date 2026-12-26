import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from unittest.mock import Mock, patch
import scanner
from test_developer_integration import pool, safe_report

import paper_tracker as p
from continuous_scanner import configure_env

MINT = "A" * 32
MINT2 = "B" * 32


class PaperTrackerTests(unittest.TestCase):
    def setUp(self):
        self.db = p.Store(sqlite3.connect(":memory:"))
        self.addCleanup(self.db.close)

    def event(self, mint=MINT, at=1000):
        return {"mint": mint, "pool": "pool1", "score": 5.8, "name": "Test", "alert_at": at}

    def step(self, quote, now):
        data = self.db.due(now)[0]
        p.process_position(self.db, quote, data, now, clock=lambda: now, guard=lambda *a, **kw: {"status":"PASS", "reasons":[]})

    def test_quote_is_read_only_and_haircut(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self):
                return json.dumps({"inputMint":p.USDC, "outputMint":MINT,
                     "inAmount":str(p.SIZE), "outAmount":"1000",
                     "otherAmountThreshold":"995", "routePlan":[{}]}).encode()
        def opener(req, timeout):
            url = urlparse(req.full_url)
            self.assertEqual(url.path, "/swap/v2/order")
            self.assertNotIn("taker", parse_qs(url.query))
            self.assertEqual(req.get_method(), "GET")
            return Response()
        c = p.QuoteClient("fake-key", opener=opener)
        self.assertEqual(c.quote(p.USDC, MINT, p.SIZE), 990)

    def test_empty_route_or_wrong_input_rejected(self):
        d = {"inputMint":p.USDC, "outputMint":MINT, "inAmount":str(p.SIZE),
             "outAmount":"900", "routePlan":[{}]}
        for update in ({"routePlan":[]}, {"inputMint":"wrong"}, {"inAmount":"1"},
                       {"outAmount":"-1"}, {"error":"no route"}):
            with self.assertRaises(p.QuoteUnavailable):
                p.conservative_output(dict(d, **update), p.USDC, MINT, p.SIZE)

    def test_full_five_minutes_and_persisted_win(self):
        self.db.ingest(self.event())
        quote = Mock()
        quote.quote.side_effect = [1000, 4_900_000, 4_500_000, 4_600_000, 5_000_000, 5_000_000, 6_000_000]
        self.step(quote, 1002)
        self.assertFalse(self.db.due(1061))
        for minute in range(1,6):
            self.step(quote, 1002+60*minute)
        self.assertEqual(quote.quote.call_count, 7)
        self.assertEqual(self.db.summary()["wins"], 1)
        self.assertEqual(self.db.summary()["closed"], 1)
        self.assertEqual(quote.quote.call_args_list[0].args, (p.USDC,MINT,p.SIZE))
        self.assertEqual(quote.quote.call_args_list[-1].args, (MINT,p.USDC,1000))
        notes = []
        while row := self.db.next_message():
            notes.append(row[1]); self.db.sent(row[0])
        self.assertEqual(len(notes), 3)
        self.assertTrue(any("1-MINUTE REVIEW" in n for n in notes))
        self.assertTrue(any("+0.950 USDC" in n and "100.0%" in n for n in notes))

    def test_no_entry_and_no_exit_not_counted_as_win(self):
        self.db.ingest(self.event())
        quote = Mock()
        quote.quote.side_effect = p.QuoteUnavailable("no route")
        self.step(quote, 1000)
        self.assertEqual(self.db.summary()["pending"], 1)
        self.step(quote, 1031)
        self.assertEqual(self.db.summary()["no_entry"], 1)
        self.db.ingest(self.event(MINT2, 1100))
        quote.quote.side_effect = None
        quote.quote.side_effect = [1000, 4_950_000]
        self.step(quote, 1101)
        # Missing intermediate checks are not filled with a later quote.
        for minute in range(1,6):
            self.step(quote, 1101 + minute*60 + 31)
        result = self.db.summary()
        self.assertEqual(result["no_exit"], 1)
        self.assertEqual(result["wins"], 0)
        self.assertEqual(result["closed"], 0)
        self.assertIn("0.0%", p.format_stats(result))
        self.assertIn("N/A", p.format_stats(result))

    def test_late_quote_not_accepted(self):
        self.db.ingest(self.event())
        quote = Mock()
        quote.quote.return_value = 1000
        p.process_position(self.db, quote, self.db.due(1000)[0], 1000, clock=lambda:1032, guard=lambda *a, **kw: {"status":"PASS", "reasons":[]})
        self.assertEqual(self.db.summary()["no_entry"], 1)

    def test_unique_coin_and_spool_survival(self):
        with tempfile.TemporaryDirectory() as tmp:
            p.record_signal(MINT, "Test", "pool1", 5.8, cwd=tmp, now=1000)
            p.record_signal(MINT, "Test", "pool2", 6.2, cwd=tmp, now=1001)
            p.ingest_spool(self.db, Path(tmp))
            self.assertEqual(self.db.summary()["pending"], 1)
            self.assertFalse(list((Path(tmp)/"paper_signals").glob("*.json")))

    def test_loss_round_trip_cost(self):
        self.assertEqual(p.pnl_usdc(5_000_000), -50_000)
        self.assertEqual(p.pnl_usdc(5_050_000), 0)
        self.assertGreater(p.pnl_usdc(5_100_000), 0)

    def test_only_successfully_alerted_coins_enter_paper_tracker(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.dict("os.environ", {"PAPER_TRACKER_ENABLED":"true",
                     "DEV_TELEGRAM_ENABLED":"false", "RUGCHECK_TEST_MODE":"false"}), \
                 patch.object(scanner, "STATE", Path(tmp)/"state.json"), \
                 patch.object(scanner, "DEVELOPER_QUEUE", Path(tmp)/"queue.json"), \
                 patch.object(scanner, "get_json", return_value={"data":[pool(MINT,0), pool(MINT2,1)]}), \
                 patch.object(scanner, "rugcheck_report", side_effect=lambda m: safe_report() if m==MINT
                              else dict(safe_report(), freeze_authority="active")), \
                 patch.object(scanner, "send_telegram") as sent, \
                 patch.object(p, "record_signal") as track:
                scanner.main()
                sent.assert_called_once()
                track.assert_called_once()
                self.assertEqual(track.call_args.args[0], MINT)

    def test_main_scanner_stays_enabled_without_paper_credentials(self):
        env = configure_env({"TELEGRAM_BOT_TOKEN":"main","TELEGRAM_CHAT_ID":"chat",
                             "DEV_TELEGRAM_BOT_TOKEN":"dev","PAPER_TRACKER_ENABLED":"true"})
        self.assertEqual(env["PAPER_TRACKER_ENABLED"],"false")
        self.assertEqual(env["DEV_TELEGRAM_ENABLED"],"true")
        env = configure_env({"TELEGRAM_BOT_TOKEN":"main","TELEGRAM_CHAT_ID":"chat",
                             "DEV_TELEGRAM_BOT_TOKEN":"dev","PAPER_TRACKER_ENABLED":"true",
                             "JUPITER_API_KEY":"fake","PAPER_DATABASE_URL":"fake"})
        self.assertEqual(env["PAPER_TRACKER_ENABLED"],"true")


if __name__ == "__main__":
    unittest.main()

