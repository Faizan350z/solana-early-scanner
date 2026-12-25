import unittest
import json
import io
from unittest.mock import patch
import smart_money as s
import whale_tracker as whale
import developer_followup as followup

W = "A"*32
NOW = 1760000000

def tx(idx, mint="B"*32, before=0, after=10, cash=-1000000000, program=s.PUMP, failed=False, name=None):
    name = name or ("Buy" if after > before else "Sell")
    def bal(n):
        return [{"owner":W,"mint":mint,"uiTokenAmount":{"amount":str(n)}}] if n else []
    return {"slot":idx,"transactionIndex":0,"blockTime":NOW-100+idx,
            "transaction":{"signatures":[str(idx)],"message":{"accountKeys":[{"pubkey":W,"signer":True}],
                  "instructions":[{"programId":program}]}},
            "meta":{"preTokenBalances":bal(before),"postTokenBalances":bal(after),
                    "err":{"error":1} if failed else None,"fee":5000,
                    "preBalances":[10000000000],"postBalances":[10000000000+cash],
                    "logMessages":[f"Program {program} invoke [1]",f"Program log: Instruction: {name}",f"Program {program} success"]}}

class Tests(unittest.TestCase):
    def test_v1_history_request_and_secret_not_logged(self):
        def response(req, timeout):
            body=json.loads(req.data)
            self.assertEqual(body["params"][1]["maxSupportedTransactionVersion"],1)
            self.assertEqual(body["params"][1]["encoding"],"jsonParsed")
            return io.BytesIO(b'{"result":{"data":[],"paginationToken":null}}')
        with patch.object(s,"urlopen",side_effect=response):
            self.assertEqual(s.fetch_history(W,NOW,key="test-secret"),([],False))


    def test_closed_net_includes_wallet_cash_fees(self):
        result=s.summarize([tx(2,before=10,after=0,cash=1200000000),tx(1)],W,NOW)
        self.assertEqual(result["closed"],1)
        self.assertEqual(result["net_sol"],.2)
        self.assertFalse(result["qualifies"])

    def test_unknown_cost_and_transfer_not_profit(self):
        result=s.summarize([tx(1,program=s.TOKEN),tx(2,before=10,after=0,cash=1000000000)],W,NOW)
        self.assertEqual(result["closed"],0)
        self.assertEqual(result["unknown_exits"],1)
        self.assertEqual(result["net_sol"],0)

    def test_partial_sales_only_count_once_closed(self):
        rows=[tx(1),tx(2,before=10,after=5,cash=700000000)]
        self.assertEqual(s.summarize(rows,W,NOW)["closed"],0)
        rows.append(tx(3,before=5,after=0,cash=200000000))
        r=s.summarize(rows,W,NOW)
        self.assertEqual(r["closed"],1)
        self.assertEqual(r["net_sol"],-.1)

    def test_unknown_interruption_invalidates_cost_basis(self):
        rows=[tx(1),tx(2,before=10,after=20,program=s.TOKEN),tx(3,before=20,after=0,cash=2000000000)]
        self.assertEqual(s.summarize(rows,W,NOW)["closed"],0)

    def test_failures_deducted_and_threshold(self):
        rows=[]
        for i in range(10):
            mint=chr(66+i)*32
            rows.extend([tx(i*2,mint),tx(i*2+1,mint,before=10,after=0,cash=1200000000)])
        rows.append(tx(22,before=0,after=0,failed=True,cash=-5000))
        r=s.summarize(rows,W,NOW,True)
        self.assertTrue(r["qualifies"])
        self.assertEqual(r["net_sol"],1.999995)
        self.assertTrue(r["truncated"])

    def test_current_coin_excluded(self):
        r=s.summarize([tx(1),tx(2,before=10,after=0,cash=1200000000)],W,NOW,excluded_mint="B"*32)
        self.assertEqual(r["closed"],0)

    def test_wrong_route_and_direct_transfer_reject(self):
        row=tx(1,name="Create")
        self.assertIsNone(s.analyze_row(row,W)[1])
        row=tx(1)
        row["transaction"]["message"]["instructions"].append({"programId":s.SYSTEM,"parsed":{"type":"transfer","info":{"source":W,"destination":"X"*32}}})
        self.assertIsNone(s.analyze_row(row,W)[1])

class Integration(unittest.TestCase):
    def test_budget_and_cutoff_and_separate_report(self):
        sample={"wallet_candidates":[{"wallet":W,"cutoff":NOW,"buy_usd":900,"sell_usd":0}]*3,
                "rows_checked":1,"large_buys":1,"large_sells":0,"buy_usd":900,"sell_usd":0,
                "unique_buyers":1,"unique_sellers":0,"repeated_buyers":0}
        report={"qualifies":True,"closed":12,"distinct":6,"win_rate":75,"net_sol":2.5,"rows":100}
        with patch.dict("os.environ",{"HELIUS_API_KEY":"test-secret"}), patch.object(s,"verify",return_value=report) as verify:
            remaining=whale.enrich_profitability(sample,"current-mint",1)
            self.assertEqual(remaining,0)
            verify.assert_called_once_with(W,NOW,excluded_mint="current-mint")
        msg=followup.format_followup("current-mint",None,None,trades=sample)
        self.assertIn("Historically profitable samples: 1/1",msg)
        self.assertIn("prior closed cycles".lower(),msg.lower())
        self.assertIn("not full wallet profit",msg)
        self.assertNotIn("test-secret",msg)

    def test_api_failure_never_qualifies_and_stops(self):
        sample={"wallet_candidates":[{"wallet":W,"cutoff":NOW,"buy_usd":900,"sell_usd":0}]*2}
        with patch.dict("os.environ",{"HELIUS_API_KEY":"test-secret"}), patch.object(s,"verify",side_effect=ValueError("secret")) as verify:
            remaining=whale.enrich_profitability(sample,"current",2)
        self.assertEqual(remaining,0)
        self.assertEqual(sample["wallet_history"],[])
        self.assertEqual(verify.call_count,1)


if __name__ == "__main__":
    unittest.main()
