import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import scanner
import developer_followup as followup
import dev_tracker


def pool(mint, i):
    return {
        "id": f"solana_pool{i}",
        "attributes": {"pool_created_at": datetime.now(timezone.utc).isoformat(),
                       "reserve_in_usd": 20000 - i * 1000,
                       "transactions": {"m5": {"buys": 25, "sells": 1}},
                       "volume_usd": {"m5": 1000}},
        "relationships": {"base_token": {"data": {"id": "solana_" + mint}}},
    }


class IntegrationTests(unittest.TestCase):
    def test_primary_alerts_and_cache_before_followup_with_wallet_cap(self):
        creators = {"mint1": "wallet1", "mint2": "wallet2", "mint3": "wallet3",
                    "mint4": "wallet1", "mint5": None}
        pools = [pool(mint, i) for i, mint in enumerate(creators)]
        events = []
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            queue = Path(tmp) / "queue.json"
            def history(wallet, **kwargs):
                self.assertTrue(state.exists())
                self.assertEqual(len(json.loads(state.read_text())["sent"]), 5)
                self.assertEqual(sum("WATCHLIST" in e for e in events), 5)
                self.assertEqual(kwargs, {"max_transactions": 5, "rpc_timeout": 3})
                return None
            with patch.object(scanner, "STATE", state), patch.object(scanner, "DEVELOPER_QUEUE", queue), \
                 patch.object(followup, "DEVELOPER_QUEUE", queue), \
                 patch.object(scanner, "get_json", return_value={"data": pools}), \
                 patch.object(scanner, "rugcheck_report", side_effect=lambda m: {"available": True, "creator": creators[m]} ) as rug, \
                 patch.object(scanner, "send_telegram", side_effect=events.append), \
                 patch.object(followup, "send_telegram", side_effect=events.append), \
                 patch.object(followup, "get_creator_history", side_effect=history) as lookup, \
                 patch.dict("os.environ", {"RUGCHECK_TEST_MODE": "false"}):
                scanner.main()
                self.assertEqual(lookup.call_count, 0)
                self.assertEqual(rug.call_count, 5)
                self.assertEqual(len(events), 5)
                self.assertTrue(all("fomo.family/coin?address=" in e and "RUGCHECK SECURITY CHECK" in e for e in events))
                self.assertIn("per-run limit", events[2])
                self.assertIn("Creator unknown", events[4])
                self.assertEqual(len(json.loads(queue.read_text())), 3)
                followup.main()
                self.assertEqual(lookup.call_count, 2)
                self.assertEqual(len(events), 8)
                self.assertTrue(all("History unavailable" in e for e in events[5:]))
                scanner.main()
                self.assertFalse(queue.exists())
                followup.main()
                self.assertEqual(len(events), 8)

    def test_rugcheck_test_mode_does_not_queue(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.json"
            queue.write_text("stale")
            with patch.object(scanner, "DEVELOPER_QUEUE", queue), \
                 patch.object(scanner, "format_rugcheck", return_value="test"), \
                 patch.object(scanner, "send_telegram") as send, \
                 patch.dict("os.environ", {"RUGCHECK_TEST_MODE": "true"}):
                scanner.main()
                self.assertFalse(queue.exists())
                self.assertIn("RUGCHECK TEST ALERT", send.call_args.args[0])

    def test_bounded_history_real_parser_and_partial_rate_limit(self):
        def rpc(method, params, *, timeout):
            self.assertEqual(timeout, 3)
            if method == "getSignaturesForAddress":
                self.assertEqual(params[1]["limit"], 5)
                return [{"signature": "one"}, {"signature": "two"}]
            if params[0] == "two":
                raise HTTPError("https://example.invalid", 429, "rate limit", None, None)
            return {"meta": {"err": None}, "transaction": {"message": {"instructions": [
                {"programId": "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
                 "parsed": {"type": "initializeMint2", "info": {"mint": "other", "mintAuthority": "wallet"}}},
                {"programId": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                 "parsed": {"type": "initializeMint", "info": {"mint": "current", "mintAuthority": "wallet"}}}
            ]}}}
        with patch.object(dev_tracker, "rpc_call", side_effect=rpc), patch.object(dev_tracker.time, "sleep"):
            result = dev_tracker.get_creator_history("wallet", max_transactions=5, rpc_timeout=3)
        self.assertFalse(result["history_complete"])
        self.assertTrue(result["rate_limited"])
        self.assertEqual(result["transactions_checked"], 1)
        message = followup.format_followup("current", "wallet", result)
        self.assertIn("INCOMPLETE (rate limited)", message)
        self.assertIn("Other distinct mint initializations observed: 1", message)
        self.assertIn("initial mint authority matched creator: 1", message)
        self.assertIn("Token-2022 mints: 1", message)

    def test_empty_history_and_failed_lookup_are_not_safety_clearance(self):
        with patch.object(dev_tracker, "rpc_call", return_value=[]):
            result = dev_tracker.get_creator_history("wallet", max_transactions=5, rpc_timeout=3)
        self.assertEqual(result["transactions_checked"], 0)
        self.assertIn("activity unknown", followup.format_followup("mint", "wallet", result))
        with patch.object(dev_tracker, "rpc_call", side_effect=RuntimeError("RPC down")):
            self.assertIsNone(dev_tracker.get_creator_history("wallet", max_transactions=5, rpc_timeout=3))

    def test_followup_error_does_not_stop_next_wallet(self):
        with tempfile.TemporaryDirectory() as tmp:
            queue = Path(tmp) / "queue.json"
            queue.write_text(json.dumps([{"mint": "a", "creator": "w1"}, {"mint": "b", "creator": "w2"}]))
            with patch.object(followup, "DEVELOPER_QUEUE", queue), \
                 patch.object(followup, "get_creator_history", side_effect=[RuntimeError("RPC"), None]) as history, \
                 patch.object(followup, "send_telegram", side_effect=[RuntimeError("Telegram"), None]) as send:
                followup.main()
                self.assertEqual(history.call_count, 2)
                self.assertEqual(send.call_count, 2)


if __name__ == "__main__":
    unittest.main()
