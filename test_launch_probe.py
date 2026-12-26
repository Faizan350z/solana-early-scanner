import base64
import json
import tempfile
import unittest
from datetime import datetime,timezone
from pathlib import Path
from threading import Event
from unittest.mock import Mock
from unittest.mock import patch
import launch_probe as p
import momentum as m

MINT="A"*32
POOL="B"*32
SIG="C"*88
NOW=1760000100

def encode58(raw):
    n=int.from_bytes(raw,"big")
    value=""
    while n:
        n,i=divmod(n,58)
        value=p.BASE58[i]+value
    return value or "1"

def instruction(program=p.PROGRAM, discriminator=next(iter(p.CREATE)), mint=MINT):
    return {"programId":program,"accounts":[mint],"data":encode58(discriminator+b"extra")}

def transaction(ins,err=None):
    return {"meta":{"err":err,"innerInstructions":[]},"transaction":{"message":{"instructions":[ins]}},"blockTime":NOW-3}

def event_data(mint=MINT):
    prefix=p.CREATE_EVENT
    for field in (b"Coin",b"C",b"https://invalid.example"):
        prefix+=len(field).to_bytes(4,"little")+field
    return "Program data: "+base64.b64encode(prefix+p.decode58(mint)+b"\0"*(3*32+5*8)).decode()
    
# Use actual 32-byte keys for the event fixtures (old synthetic mint shape
# remains acceptable for parsed transaction fixtures).
EVENT_MINT=p.encode58(bytes(range(1,33)))
OTHER_MINT=p.encode58(bytes(range(2,34)))

def notification(sig=SIG,mint=EVENT_MINT,logs=None):
    if logs is None:
        logs=[f"Program {p.PROGRAM} invoke [1]","Program log: Instruction: CreateV2",
              event_data(mint),f"Program {p.PROGRAM} success"]
    return {"method":"logsNotification","params":{"result":{"value":{"signature":sig,"err":None,"logs":logs}}}}


class ProbeTests(unittest.TestCase):
    def test_opt_in(self):
        self.assertFalse(p.enabled({}))
        self.assertTrue(p.enabled({"EARLY_DISCOVERY_ENABLED":"true"}))

    def test_verified_instruction_only(self):
        for discriminator in p.CREATE:
            self.assertEqual(p.create_mints(transaction(instruction(discriminator=discriminator))),[MINT])
        self.assertEqual(p.create_mints(transaction(instruction(program="other"))),[])
        self.assertEqual(p.create_mints(transaction(instruction(discriminator=b"notcreat"))),[])
        self.assertEqual(p.create_mints(transaction(instruction(),err={"bad":1})),[])
        self.assertEqual(p.create_mints(transaction(instruction(mint="bad"))),[])
        tx=transaction(instruction(program="other"))
        tx["meta"]["innerInstructions"]=[{"instructions":[instruction()]}]
        self.assertEqual(p.create_mints(tx),[MINT])

    def test_log_prefilter_not_verification(self):
        payload={"method":"logsNotification","params":{"result":{"value":{"signature":SIG,"err":None,
                  "logs":["Program log: Instruction: CreateV2"]}}}}
        self.assertEqual(p.candidate_signature(payload),SIG)
        payload["params"]["result"]["value"]["err"]={"fail":1}
        self.assertIsNone(p.candidate_signature(payload))

    def test_durable_first_sighting_and_late_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            self.assertEqual(p.observe_pools(path,[(POOL,MINT,NOW-12)],NOW),{})
            p.save_launch(path,MINT,SIG,NOW-20,NOW-10,NOW+1)
            p.save_launch(path,MINT,"D"*88,NOW,NOW+1,NOW+2)
            matches=p.observe_pools(path,[(POOL,MINT,NOW-12)],NOW+30)
            record=matches[POOL]
            self.assertEqual(record["seen_at"],NOW)
            self.assertEqual(record["verified_at"],NOW+1)
            self.assertIn("-1s lead",p.launch_line(record,NOW+30))
            self.assertIn("not matched",p.launch_line(None,NOW))

    def test_decodes_event_only_in_successful_pump_create_frame(self):
        self.assertEqual(p.event_candidates(notification()),(SIG,[EVENT_MINT]))
        other="1"*32
        for logs in [
            [f"Program {other} invoke [1]","Program log: Instruction: CreateV2",event_data(EVENT_MINT),f"Program {other} success"],
            [f"Program {p.PROGRAM} invoke [1]","Program log: Instruction: CreateV2",
             f"Program {other} invoke [2]",event_data(EVENT_MINT),f"Program {other} success",f"Program {p.PROGRAM} success"],
            [f"Program {p.PROGRAM} invoke [1]","Program log: Instruction: CreateV2",event_data(EVENT_MINT)],
            [f"Program {p.PROGRAM} invoke [1]","Program log: Instruction: CreateV2",event_data(EVENT_MINT),f"Program {p.PROGRAM} failed: test"],
            [f"Program {p.PROGRAM} invoke [1]","Program log: Instruction: CreateV2",
             "Program data: "+base64.b64encode(p.CREATE_EVENT+b"\xff"*4).decode(),f"Program {p.PROGRAM} success"],
        ]:
            self.assertEqual(p.event_candidates(notification(logs=logs)),(SIG,[]))
        rejected=notification()
        rejected["params"]["result"]["value"]["err"]={"bad":1}
        self.assertEqual(p.event_candidates(rejected),(None,[]))

    def test_stream_records_without_using_lookup_budget(self):
        from runtime_health import Health
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            start=NOW//86400*86400
            # Entire today's lookup budget already spent.
            self.assertTrue(p.reserve(path,start,"lookups",p.DAILY_LOOKUPS))
            health=Health()
            stop=Event()
            ws=Mock()
            def recv(timeout):
                stop.set()
                return json.dumps(notification())
            ws.recv.side_effect=recv
            ctx=Mock()
            ctx.__enter__=Mock(return_value=ws)
            ctx.__exit__=Mock(return_value=False)
            connector=Mock(return_value=ctx)
            p.worker({"HELIUS_API_KEY":"test-secret"},path,stop,clock=lambda:start,connector=connector,health=health)
            self.assertEqual(connector.call_count,1)
            sent=json.loads(ws.send.call_args.args[0])
            self.assertEqual(sent["params"][0]["mentions"],[p.CREATION_ACCOUNT])
            self.assertEqual(health.snapshot()["candidates"],1)
            self.assertEqual(p.budget_snapshot(path,start)["lookups"],p.DAILY_LOOKUPS)
            with p.connect_db(path) as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM launches").fetchone()[0],0)

    def test_candidates_not_verified_until_rpc_and_priority_selection(self):
        from runtime_health import Health
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            self.assertEqual(p.save_candidates(path,SIG,[EVENT_MINT],NOW-30),1)
            self.assertEqual(p.save_candidates(path,SIG,[EVENT_MINT],NOW-25),0)
            p.save_candidates(path,"D"*88,[OTHER_MINT],NOW-10)
            preliminary=p.observe_pools(path,[(POOL,EVENT_MINT,NOW-12)],NOW)[POOL]
            self.assertIn("UNVERIFIED",p.launch_line(preliminary,NOW))
            self.assertEqual(preliminary["received_at"],NOW-30)
            p.prioritize(path,EVENT_MINT,7.5,NOW)
            health=Health()
            rpc=Mock(return_value=transaction(instruction(mint=EVENT_MINT)))
            self.assertTrue(p.verify_once("secret",path,NOW,clock=lambda:NOW+1,rpc=rpc,health=health))
            rpc.assert_called_once_with("secret",SIG)
            matches=p.observe_pools(path,[(POOL,EVENT_MINT,NOW-12)],NOW+5)
            self.assertIn("-1s lead",p.launch_line(matches[POOL],NOW+5))
            self.assertEqual(health.snapshot()["launches"],1)
            self.assertEqual(p.budget_snapshot(path,NOW)["lookups"],1)

    def test_persistent_lookup_spacing_across_restart_and_prioritization(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            p.save_candidates(path,SIG,[EVENT_MINT],NOW)
            a,reason=p.claim_candidate(path,NOW)
            self.assertEqual(reason,"background sample")
            self.assertEqual(a["signature"],SIG)
            p.save_candidates(path,"D"*88,[OTHER_MINT],NOW+10)
            p.prioritize(path,OTHER_MINT,8,NOW+20)
            p.init_db(path)
            self.assertEqual(p.claim_candidate(path,NOW+287)[1],"lookup spacing")
            b,reason=p.claim_candidate(path,NOW+288)
            self.assertEqual(b["signature"],"D"*88)
            self.assertEqual(reason,"prioritized pool")
            self.assertEqual(p.budget_snapshot(path,NOW)["lookups"],2)
            p.save_candidates(path,"E"*88,[EVENT_MINT],NOW+575)
            self.assertEqual(p.claim_candidate(path,NOW+576)[1],"waiting for prioritized candidate")

    def test_failed_lookup_isolated_and_mismatched_candidate_rejected(self):
        from runtime_health import Health
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            health=Health()
            p.save_candidates(path,SIG,[EVENT_MINT],NOW)
            self.assertTrue(p.verify_once("secret",path,NOW,clock=lambda:NOW,rpc=Mock(side_effect=p.RPCError(429)),health=health))
            self.assertEqual(health.snapshot()["lookup_errors"],1)
            self.assertEqual(health.snapshot()["stream_errors"],0)
            self.assertEqual(p.claim_candidate(path,NOW+10)[1],"lookup spacing")
            p.save_candidates(path,"D"*88,[EVENT_MINT],NOW+300)
            p.prioritize(path,EVENT_MINT,8,NOW+300)
            self.assertTrue(p.verify_once("secret",path,NOW+300,clock=lambda:NOW+301,
                rpc=Mock(return_value=transaction(instruction(mint=OTHER_MINT))),health=health))
            with p.connect_db(path) as db:
                self.assertEqual(db.execute("SELECT rejected FROM launch_candidates WHERE signature=?",("D"*88,)).fetchone()[0],1)
                self.assertEqual(db.execute("SELECT mint FROM launches").fetchone()[0],OTHER_MINT)

    def test_signature_only_fallback_is_not_preliminary_mint_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            p.save_candidates(path,SIG,[],NOW)
            self.assertEqual(p.observe_pools(path,[(POOL,EVENT_MINT,NOW)],NOW),{})
            row,reason=p.claim_candidate(path,NOW)
            self.assertEqual(row["mint"],"")
            self.assertEqual(reason,"background sample")
            # A replay containing a newly decoded mint cannot reset attempted state.
            p.save_candidates(path,SIG,[EVENT_MINT],NOW+1)
            with p.connect_db(path) as db:
                self.assertEqual(db.execute("SELECT attempted FROM launch_candidates WHERE mint=?",(EVENT_MINT,)).fetchone()[0],1)

    def test_lookup_requests_version_one_and_sanitizes_rpc_error(self):
        from io import BytesIO
        def opener(req, timeout):
            request=json.loads(req.data)
            self.assertEqual(request["params"][1]["maxSupportedTransactionVersion"],1)
            return BytesIO(json.dumps({"error":{"code":-32015,"message":"test-secret"}}).encode())
        with patch.object(p,"urlopen",side_effect=opener):
            with self.assertRaises(p.RPCError) as cm:
                p.lookup("test-secret",SIG)
            self.assertEqual(cm.exception.code,-32015)
            self.assertNotIn("test-secret",p.safe_error(cm.exception))

    def test_daily_caps_survive_reopen(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            with patch.object(p,"DAILY_LOOKUPS",2),patch.object(p,"DAILY_BYTES",100):
                self.assertTrue(p.reserve(path,NOW,"bytes",90))
                self.assertFalse(p.reserve(path,NOW,"bytes",11))
                self.assertTrue(p.reserve(path,NOW,"lookups",1))
                p.init_db(path)
                self.assertTrue(p.reserve(path,NOW,"lookups",1))
                self.assertFalse(p.lookup_budget_available(path,NOW))
                self.assertFalse(p.reserve(path,NOW,"lookups",1))
                self.assertTrue(p.reserve(path,NOW+86400,"lookups",1))

    def test_creation_account_from_documented_seed(self):
        import hashlib
        # Known off-curve PDA bump (255), not a new account or keypair.
        raw = hashlib.sha256(b"mint-authority"+bytes([255])+p.decode58(p.PROGRAM)
                             +b"ProgramDerivedAddress").digest()
        self.assertEqual(encode58(raw),p.CREATION_ACCOUNT)
        self.assertNotEqual(p.CREATION_ACCOUNT,p.PROGRAM)

    def test_pacing_rollover_carryover_and_legacy_usage(self):
        start = NOW//86400*86400
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            with patch.object(p,"DAILY_LOOKUPS",48),patch.object(p,"DAILY_BYTES",4800):
                self.assertEqual(p.paced_limit(start,4800),100)
                self.assertTrue(p.reserve(path,start,"bytes",100,paced=True))
                self.assertFalse(p.reserve(path,start,"bytes",1,paced=True))
                self.assertTrue(p.reserve(path,start,"lookups",1,paced=True))
                self.assertFalse(p.lookup_budget_available(path,start,paced=True))
                self.assertEqual(p.pause_until(path,start,"lookups",1),start+1800)
                self.assertTrue(p.reserve(path,start+3600,"bytes",200,paced=True))
                self.assertTrue(p.reserve(path,start+3600,"lookups",2,paced=True))
                self.assertEqual(p.budget_snapshot(path,start+3600)["bytes"],300)
                # Old pilot had spent the entire day before the paced update.
                self.assertTrue(p.reserve(path,start,"bytes",4500))
                self.assertEqual(p.pause_until(path,start,"bytes",1),start+86400)
                self.assertFalse(p.reserve(path,start+86399,"bytes",1,paced=True))
                p.init_db(path)
                self.assertTrue(p.reserve(path,start+86400,"bytes",100,paced=True))

    def test_stream_byte_pause_without_connection_then_resumes(self):
        start=NOW//86400*86400
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            now=[start]
            stop=Mock()
            stopped=[False]
            stop.is_set.side_effect=lambda:stopped[0]
            def wait(seconds):
                now[0]+=seconds
                return stopped[0]
            stop.wait.side_effect=wait
            ws=Mock()
            def recv(timeout):
                stopped[0]=True
                return json.dumps(notification())
            ws.recv.side_effect=recv
            ctx=Mock()
            ctx.__enter__=Mock(return_value=ws)
            ctx.__exit__=Mock(return_value=False)
            def connect(*args,**kwargs):
                self.assertEqual(now[0],start+1800)
                return ctx
            connector=Mock(side_effect=connect)
            self.assertTrue(p.reserve(path,start,"bytes",p.paced_limit(start,p.DAILY_BYTES),paced=True))
            p.worker({"HELIUS_API_KEY":"test-secret"},path,stop,clock=lambda:now[0],connector=connector)
            self.assertEqual(connector.call_count,1)
            self.assertEqual(stop.wait.call_args_list[0].args[0],1800)

    def test_byte_reservation_is_atomic_and_released_over_day(self):
        start=NOW//86400*86400
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            needed=p.stream_reservation(0)
            self.assertTrue(p.reserve(path,start,"bytes",needed,paced=True))
            self.assertTrue(p.reserve(path,start,"bytes",needed,paced=True))
            self.assertFalse(p.reserve(path,start,"bytes",needed,paced=True))
            self.assertEqual(p.budget_snapshot(path,start)["bytes"],2*needed)
            self.assertEqual(p.pause_until(path,start,"bytes",needed),start+1800)
            self.assertTrue(p.reserve(path,start+1800,"bytes",needed,paced=True))


def trade(offset,price,side="buy",**extra):
    a={"block_timestamp":datetime.fromtimestamp(NOW+offset,timezone.utc).isoformat(),
       "from_token_address":POOL if side=="buy" else MINT,
       "to_token_address":MINT if side=="buy" else POOL,
       "price_to_in_usd":str(price) if side=="buy" else "999",
       "price_from_in_usd":str(price) if side=="sell" else "999",
       "volume_in_usd":"10"}
    a.update(extra)
    return {"id":str(offset)+side,"attributes":a}

class MomentumTests(unittest.TestCase):
    def test_windows_and_side_prices(self):
        rows=[trade(-60,1),trade(-30,2,"sell"),trade(-15,4),trade(-5,5)]
        r=m.summarize(rows,MINT,datetime.fromtimestamp(NOW,timezone.utc))
        self.assertEqual(r["windows"]["60"]["change_pct"],400)
        self.assertEqual(r["windows"]["30"]["change_pct"],150)
        self.assertEqual(r["windows"]["15"]["change_pct"],25)
        self.assertEqual(r["windows"]["60"]["buy_usd"],30)
        self.assertEqual(r["windows"]["60"]["sell_usd"],10)
        self.assertIn("rapid rise",m.format_summary(r))

    def test_missing_and_stale_not_false_zero(self):
        r=m.summarize([trade(-40,1),trade(-20,3)],MINT,datetime.fromtimestamp(NOW,timezone.utc))
        self.assertIsNone(r["windows"]["30"]["change_pct"])
        self.assertIsNone(r["windows"]["60"]["buy_usd"])
        self.assertIn("?",m.format_summary(r))

    def test_duplicate_anomalous_future_and_other_coin_excluded(self):
        rows=[trade(-60,1),trade(-30,2),trade(-15,3),trade(-5,2,"sell"),
              trade(-5,2,"sell"),trade(-2,100,is_anomalous=True),trade(1,100),
              trade(-1,100,from_token_address="other",to_token_address="different")]
        r=m.summarize(rows,MINT,datetime.fromtimestamp(NOW,timezone.utc))
        self.assertEqual(r["rows"],4)
        self.assertAlmostEqual(r["windows"]["60"]["drawdown_pct"],-100/3)
        self.assertIn("peak reversal",m.format_summary(r))

if __name__=="__main__":
    unittest.main()
