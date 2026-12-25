import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

import scanner
import whale_tracker as whale

MINT = "A" * 32
QUOTE = "B" * 32
CREATOR = "C" * 32
OWNER = "D" * 32
WATCH = "E" * 32
POOL = "F" * 32
NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)


def trade(id_, usd, sender, side="buy", stamp=NOW, tx=None):
    return {"id": id_, "attributes": {
        "block_timestamp": stamp.isoformat(), "volume_in_usd": str(usd),
        "tx_hash": tx or id_, "tx_from_address": sender,
        "from_token_address": QUOTE if side == "buy" else MINT,
        "to_token_address": MINT if side == "buy" else QUOTE}}


class WhaleTests(unittest.TestCase):
    def test_direction_dedup_large_and_wallet_matches(self):
        rows = [trade("a", 900, CREATOR), trade("b", 600, CREATOR),
                trade("c", 1500, OWNER, "sell"), trade("d", 100, WATCH),
                trade("b", 600, CREATOR), trade("old", 4000, WATCH, stamp=NOW-timedelta(minutes=6)),
                trade("x", "nan", WATCH), trade("unknown", 100, None)]
        r = whale.summarize(rows, MINT, 10000, CREATOR, [OWNER], [WATCH], now=NOW)
        self.assertEqual(r["rows_checked"], 5)
        self.assertEqual(r["buy_usd"], 1700)
        self.assertEqual(r["sell_usd"], 1500)
        self.assertEqual((r["large_buys"], r["large_sells"]), (2, 1))
        self.assertEqual(r["repeated_buyers"], 1)
        self.assertEqual(r["creator_buy_usd"], 1500)
        self.assertEqual(r["owner_sell_usd"], 1500)
        self.assertEqual(r["watch_buy_usd"], 100)
        self.assertEqual(r["without_sender"], 1)
        self.assertIn("Large buys/sells: 2 / 1", whale.format_report(MINT, POOL, r))
        self.assertNotIn("Creator-address", whale.format_report(MINT, POOL, r))
        self.assertNotIn("Creator address", whale.format_report(MINT, POOL, r))

    def test_liquidity_relative_threshold_and_same_tx_not_repeated(self):
        rows = [trade("x", 1000, WATCH, tx="same"), trade("y", 999, WATCH, tx="same")]
        r = whale.summarize(rows, MINT, 50000, now=NOW)
        self.assertEqual(r["large_threshold"], 1000)
        self.assertEqual(r["large_buys"], 1)
        self.assertEqual(r["repeated_buyers"], 0)
        self.assertIn("not configured", whale.format_report(MINT, POOL, r))

    def test_empty_wrong_token_and_flagged_are_unknown(self):
        bad = trade("bad", 2000, WATCH)
        bad["attributes"]["to_token_address"] = OWNER
        flagged = trade("flagged", 3000, WATCH)
        flagged["attributes"]["is_anomalous"] = True
        r = whale.summarize([bad, flagged], MINT, 10000, now=NOW)
        self.assertEqual(r["rows_checked"], 0)
        self.assertEqual(r["unusable"], 1)
        self.assertEqual(r["flagged"], 1)
        self.assertIn("activity unknown", whale.format_report(MINT, POOL, r))
        self.assertIn("unavailable", whale.format_report(MINT, POOL, None))

    def test_creator_market_is_handed_off_to_dev_queue_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "dev.json"
            path.write_text(json.dumps([{"mint": MINT, "creator": CREATOR}]))
            r = whale.summarize([trade("a", 900, CREATOR)], MINT, 10000, CREATOR, now=NOW)
            with patch.object(scanner, "DEVELOPER_QUEUE", path):
                whale.record_creator_market({"mint": MINT, "creator": CREATOR}, r)
            self.assertEqual(json.loads(path.read_text())[0]["creator_market"],
                             {"buy_usd": 900.0, "sell_usd": 0.0, "rows_checked": 1})
            self.assertNotIn("Creator", whale.format_report(MINT, POOL, r))

    def test_rate_limit_stops_second_request_and_no_developer_token_used(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "queue.json"
            path.write_text(json.dumps([{"mint": MINT, "pool": POOL, "liquidity": 10000}] * 3))
            with patch.object(scanner, "whale_queue_path", return_value=path), \
                 patch.object(whale, "fetch_trades", side_effect=HTTPError("https://example.invalid", 429, "rate limit", None, None)) as fetch, \
                 patch.object(scanner, "send_telegram") as send:
                whale.main()
                self.assertEqual(fetch.call_count, 1)
                self.assertEqual(send.call_count, 2)
                self.assertTrue(all(not call.kwargs for call in send.call_args_list))
                self.assertTrue(all("unknown" in call.args[0] for call in send.call_args_list))


def live_check():
    payload = scanner.get_json(f"{scanner.GT}/networks/solana/new_pools?include=base_token&page=1")
    pools = sorted(payload["data"], key=lambda p: (p.get("attributes", {}).get("transactions", {}).get("m5", {}).get("buys") or 0), reverse=True)
    for p in pools[:2]:
        mint = scanner.included_token_address(p)
        pool = p["id"].removeprefix("solana_")
        rows = whale.fetch_trades(pool)
        if not rows:
            continue
        # Use the freshest returned trade timestamp to validate parser/schema,
        # independent of live API caching and idle pools. Production uses now.
        timestamps = [datetime.fromisoformat(row["attributes"]["block_timestamp"].replace("Z", "+00:00")) for row in rows]
        r = whale.summarize(rows, mint, p["attributes"].get("reserve_in_usd"), now=max(timestamps))
        if r["rows_checked"]:
            print(f"PASS: Live GeckoTerminal trade schema; {len(rows)} rows, {r['rows_checked']} usable in latest 5m sample.")
            return
    raise AssertionError("No usable recent trade rows from the two live pools")


if __name__ == "__main__":
    if "--live" in sys.argv:
        live_check()
    else:
        unittest.main()
