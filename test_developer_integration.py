import json
import tempfile
from threading import Event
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


def safe_report(creator=None):
    return {"available": True, "creator": creator, "mint_authority_known": True,
            "freeze_authority_known": True, "mint_authority": None, "freeze_authority": None,
            "top10_holder_pct": 35, "lp_locked_pct": 100, "risks_known": True,
            "risks": [], "graph_insiders_detected": 0}


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict("os.environ", {"DEV_TELEGRAM_ENABLED": "true",
                                       "DEV_TELEGRAM_BOT_TOKEN": "developer-test-token",
                                       "DEV_TELEGRAM_CHAT_ID": "test-chat"})
        env.start()
        self.addCleanup(env.stop)

    def test_separate_bot_routes_only_to_developer_credentials(self):
        with patch.dict("os.environ", {"TELEGRAM_BOT_TOKEN": "scanner-test-token",
                                       "TELEGRAM_CHAT_ID": "scanner-chat"}), \
             patch.object(followup, "telegram_transport") as transport:
            followup.send_telegram("developer message")
            transport.assert_called_once_with("developer message", token="developer-test-token", chat_id="test-chat")

    def test_missing_or_same_bot_config_never_falls_back(self):
        with patch.dict("os.environ", {"DEV_TELEGRAM_ENABLED": "false",
                                       "TELEGRAM_BOT_TOKEN": "scanner-test-token"}), \
             patch.object(followup, "telegram_transport") as transport, \
             patch.object(followup, "get_creator_history") as lookup:
            with self.assertRaises(RuntimeError):
                followup.send_telegram("developer message")
            followup.main()
            transport.assert_not_called()
            lookup.assert_not_called()

    def test_scanner_keeps_sending_when_developer_bot_disabled(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            queue = Path(tmp) / "queue.json"
            with patch.dict("os.environ", {"DEV_TELEGRAM_ENABLED": "false", "RUGCHECK_TEST_MODE": "false"}), \
                 patch.object(scanner, "STATE", state), patch.object(scanner, "DEVELOPER_QUEUE", queue), \
                 patch.object(scanner, "get_json", return_value={"data": [pool("mint", 0)]}), \
                 patch.object(scanner, "rugcheck_report", return_value=safe_report("wallet")), \
                 patch.object(scanner, "send_telegram") as send:
                scanner.main()
                send.assert_called_once()
                self.assertNotIn("DEVELOPER:", send.call_args.args[0])
                self.assertNotIn("Creator (RugCheck)", send.call_args.args[0])
                self.assertFalse(queue.exists())
                self.assertTrue(state.exists())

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
                 patch.object(scanner, "get_json", return_value={"data": pools, "included": [{"id": "solana_mint1", "attributes": {"name": "Test Coin", "symbol": "TEST"}}]}), \
                 patch.object(scanner, "rugcheck_report", side_effect=lambda m: safe_report(creators[m]) ) as rug, \
                 patch.object(scanner, "send_telegram", side_effect=events.append), \
                 patch.object(followup, "send_telegram", side_effect=events.append), \
                 patch.object(followup, "get_creator_history", side_effect=history) as lookup, \
                 patch.dict("os.environ", {"RUGCHECK_TEST_MODE": "false"}):
                scanner.main()
                self.assertEqual(lookup.call_count, 0)
                self.assertEqual(rug.call_count, 5)
                self.assertEqual(len(events), 5)
                self.assertTrue(all("fomo.family/coin?address=" in e and "RUGCHECK SECURITY CHECK" in e for e in events))
                self.assertTrue(all("DEVELOPER:" not in e and "Creator (RugCheck)" not in e and "Creator unknown" not in e for e in events))
                self.assertEqual(len(json.loads(queue.read_text())), 5)
                self.assertEqual(len(json.loads(scanner.whale_queue_path().read_text())), 2)
                self.assertTrue(all("Large-trade" not in e and "OPPORTUNITY SCORE" in e for e in events))
                self.assertIn("\n\n", events[0])
                followup.main()
                self.assertEqual(lookup.call_count, 2)
                self.assertEqual(len(events), 10)
                self.assertTrue(any("Creator history: UNKNOWN" in e for e in events[5:]))
                self.assertTrue(any("per-run wallet limit" in e for e in events[5:]))
                self.assertTrue(any("Creator unknown" in e for e in events[5:]))
                self.assertTrue(all("Opportunity" in e and "/10" in e for e in events[5:]))
                self.assertTrue(any("Test Coin (TEST)" in e and "fomo.family/coin?address=mint1" in e for e in events[5:]))
                self.assertTrue(all("Pool discovery" in e for e in events[5:]))
                scanner.main()
                self.assertFalse(queue.exists())
                self.assertFalse(scanner.whale_queue_path().exists())
                followup.main()
                self.assertEqual(len(events), 10)

    def test_strict_filter_only_sends_qualified_alerts(self):
        qualified = pool("qualified", 0)
        weak = pool("weak", 1)
        weak["attributes"].update({"reserve_in_usd": 5000, "volume_usd": {"m5": 250},
                                   "transactions": {"m5": {"buys": 5, "sells": 4}}})
        below = pool("below", 4)
        below["attributes"].update(weak["attributes"])
        all_pools = [qualified, weak, pool("unknown", 2), pool("danger", 3), below]
        reports = {"qualified": safe_report(), "weak": safe_report(),
                   "unknown": {"available": False},
                   "danger": dict(safe_report(), freeze_authority="active"),
                   "below": dict(safe_report(), top10_holder_pct=60, lp_locked_pct=70)}
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(scanner, "STATE", Path(tmp)/"state.json"), \
                 patch.object(scanner, "DEVELOPER_QUEUE", Path(tmp)/"queue.json"), \
                 patch.object(scanner, "get_json", return_value={"data": all_pools}), \
                 patch.object(scanner, "rugcheck_report", side_effect=reports.get), \
                 patch.object(scanner, "send_telegram") as send:
                scanner.main()
                self.assertEqual(send.call_count, 2)
                messages = [call.args[0] for call in send.call_args_list]
                self.assertTrue(any("CA: qualified" in m for m in messages))
                self.assertTrue(any("CA: weak" in m and "5.6/10 (minimum 5)" in m for m in messages))
                self.assertTrue(all("OPPORTUNITY SCORE" in m and "not a win probability" in m for m in messages))
                self.assertTrue(all(m.startswith("🔎 WATCHLIST — WAIT") and m.index("OPPORTUNITY SCORE") < m.index("CA:") for m in messages))
                self.assertEqual(set(json.loads(scanner.STATE.read_text())["sent"]), {"qualified:solana_pool0", "weak:solana_pool1"})

    def test_preliminary_launch_only_prioritizes_watchlist_not_rejected_coin(self):
        import launch_probe as probe
        good="A"*32
        bad="B"*32
        pgood,pbad=pool(good,0),pool(bad,1)
        pgood["attributes"]["address"]="C"*32
        pbad["attributes"]["address"]="D"*32
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            db=root/"probe.db"
            probe.init_db(db)
            now=datetime.now(timezone.utc).timestamp()
            probe.save_candidates(db,"E"*88,[good],now-30)
            probe.save_candidates(db,"F"*88,[bad],now-30)
            with patch.dict("os.environ",{"EARLY_DISCOVERY_ENABLED":"true","EARLY_DISCOVERY_DB":str(db),
                            "DEV_TELEGRAM_ENABLED":"false","PAPER_TRACKER_ENABLED":"false","RUGCHECK_TEST_MODE":"false"}), \
                 patch.object(scanner,"STATE",root/"state.json"),patch.object(scanner,"DEVELOPER_QUEUE",root/"queue.json"), \
                 patch.object(scanner,"get_json",return_value={"data":[pgood,pbad]}), \
                 patch.object(scanner,"rugcheck_report",side_effect=lambda mint: safe_report() if mint==good else
                              dict(safe_report(),freeze_authority="active")), \
                 patch.object(scanner,"send_telegram") as send:
                scanner.main()
            send.assert_called_once()
            self.assertIn("UNVERIFIED",send.call_args.args[0])
            self.assertIn("WAIT (entry not approved)",send.call_args.args[0])
            with probe.connect_db(db) as conn:
                self.assertEqual([r["mint"] for r in conn.execute("SELECT mint FROM launch_priority")],[good])
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM launches").fetchone()[0],0)

    def test_fast_candidate_alert_not_blocked_by_slow_lookup(self):
        sent_fast = Event()
        reports = {"fast": safe_report(), "slow": safe_report()}
        def lookup(mint):
            if mint == "slow":
                if not sent_fast.wait(2):
                    raise RuntimeError("Slow lookup blocked fast candidate")
            return reports[mint]
        def send(message):
            if "CA: fast" in message:
                sent_fast.set()
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(scanner, "STATE", Path(tmp)/"state.json"), \
                 patch.object(scanner, "DEVELOPER_QUEUE", Path(tmp)/"queue.json"), \
                 patch.object(scanner, "get_json", return_value={"data": [pool("slow", 0), pool("fast", 1)]}), \
                 patch.object(scanner, "rugcheck_report", side_effect=lookup), \
                 patch.object(scanner, "send_telegram", side_effect=send) as delivered:
                scanner.main()
                self.assertEqual(delivered.call_count, 2)
                self.assertIn("CA: fast", delivered.call_args_list[0].args[0])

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
        message = followup.format_followup_verbose("current", "wallet", result)
        self.assertIn("INCOMPLETE (rate limited)", message)
        self.assertIn("Other distinct mint initializations observed: 1", message)
        self.assertIn("initial mint authority matched creator: 1", message)
        self.assertIn("Token-2022 mints: 1", message)

    def test_version_one_parsed_history_and_incomplete_response(self):
        def rpc(method,params,*,timeout):
            if method=="getSignaturesForAddress":
                return [{"signature":"v1"},{"signature":"missing"}]
            self.assertEqual(params[1]["maxSupportedTransactionVersion"],1)
            if params[0]=="missing":
                return {"version":1,"transaction":{}}
            return {"version":1,"meta":{"err":None,"innerInstructions":[]},
                    "transaction":{"message":{"instructions":[{"programId":
                    "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
                    "parsed":{"type":"initializeMint2","info":{"mint":"mint","mintAuthority":"wallet"}}}]}}}
        with patch.object(dev_tracker,"rpc_call",side_effect=rpc),patch.object(dev_tracker.time,"sleep"):
            result=dev_tracker.get_creator_history("wallet",max_transactions=2)
        self.assertEqual(result["transactions_checked"],1)
        self.assertEqual(result["possible_mint_addresses"],["mint"])
        self.assertFalse(result["history_complete"])

    def test_other_observed_mint_gets_fomo_link_without_claiming_launch(self):
        other = "A" * 32
        result = {"transactions_checked": 1, "transactions_found": 1,
                  "failed_transactions": 0, "history_complete": True, "rate_limited": False,
                  "mint_details": [{"mint_address": other, "mint_authority_matches_wallet": True,
                                    "token_program": "TOKEN_2022", "date": "2026-12-25T12:00:00+00:00"}]}
        text = followup.format_followup_verbose("current", "wallet", result, name="Current Coin",
                                       symbol="CC", pool_age_seconds=71,
                                       market={"buy_usd": 900, "sell_usd": 0, "rows_checked": 1})
        self.assertIn("Current Coin (CC)", text)
        self.assertIn("Creator-address 5m pool trades: buys $900", text)
        self.assertIn("fomo.family/coin?address=current", text)
        self.assertIn("fomo.family/coin?address=" + other, text)
        self.assertIn("not confirmed launch", text)
        self.assertIn("initial mint authority matched", text)

    def test_developer_alert_risk_meanings_and_unknown_cautions(self):
        report = followup.format_followup_verbose("mint", "wallet", None,
                 metrics={"liquidity": 6000}, security={"freeze_active": True,
                 "risk_levels": ["warn"], "risk_details": [{"name": "Mutable metadata", "level": "warn"}]})
        self.assertIn("RISK FACTORS — WHAT THEY MEAN", report)
        self.assertIn("freeze token accounts", report)
        self.assertIn("Mutable metadata (warn)", report)
        self.assertIn("Unknown:", report)
        self.assertIn("https://rugcheck.xyz/tokens/mint", report)
        self.assertIn("capped at 3/10", report)

    def test_maximum_message_length_keeps_risk_details_and_warning(self):
        details = [{"mint_address": chr(65+i)*32, "mint_authority_matches_wallet": True,
                    "token_program": "TOKEN_2022", "date": "2026-12-25T12:00:00+00:00"}
                   for i in range(3)]
        history = {"transactions_checked": 5, "transactions_found": 5,
                   "failed_transactions": 0, "history_complete": True,
                   "rate_limited": False, "mint_details": details}
        security = {"mint_active": True, "freeze_active": True, "top10": 90, "lp_locked": 0,
                    "insiders": 4, "risk_levels": ["danger"]*10,
                    "risk_details": [{"name": "Risk "+str(i)+"x"*70, "level": "danger"} for i in range(10)]}
        report = followup.format_followup_verbose("M"*32, "W"*32, history, name="X"*80, symbol="Y"*20,
                                          security=security)
        self.assertLessEqual(len(report.encode("utf-16-le"))//2, 3900)
        self.assertIn("Mint authority active", report)
        self.assertIn("Not a buy signal.", report)
        self.assertIn("fomo.family/coin?address=", report)

    def test_compact_developer_report_leads_with_risk_and_missing_data(self):
        kwargs=dict(name="Example",symbol="EX",pool_age_seconds=57,
                    security={"freeze_active":True},
                    market={"buy_usd":0,"sell_usd":900,"rows_checked":10})
        compact=followup.format_followup("mint","wallet",None,verbose=False,**kwargs)
        full=followup.format_followup("mint","wallet",None,verbose=True,**kwargs)
        self.assertTrue(compact.startswith("👤 DEV / WHALES — RISK FLAGGED"))
        self.assertIn("freeze token accounts",compact)
        self.assertIn("Creator sampled buys/sells: $0 / $900",compact)
        self.assertIn("Creator history: UNKNOWN",compact)
        self.assertIn("Unknown:",compact)
        self.assertIn("fomo.family/coin?address=mint",compact)
        self.assertLess(len(compact),len(full))

    def test_empty_history_and_failed_lookup_are_not_safety_clearance(self):
        with patch.object(dev_tracker, "rpc_call", return_value=[]):
            result = dev_tracker.get_creator_history("wallet", max_transactions=5, rpc_timeout=3)
        self.assertEqual(result["transactions_checked"], 0)
        self.assertIn("activity unknown", followup.format_followup_verbose("mint", "wallet", result))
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

