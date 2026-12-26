import unittest
from unittest.mock import Mock
import runtime_health as h


class HealthTests(unittest.TestCase):
    def test_default_enabled_and_opt_out(self):
        self.assertTrue(h.enabled({}))
        self.assertFalse(h.enabled({"HEALTH_TELEGRAM_ENABLED":"false"}))

    def test_report_only_observed_status(self):
        health=h.Health()
        health.scan(True,1000)
        health.scan(False)
        health.discovery("stream live","launches",1001)
        health.discovery("stream live; lookup failed","lookup_errors")
        paper=Mock()
        paper.is_alive.return_value=True
        launch=Mock()
        launch.is_alive.return_value=False
        msg=h.report(health,paper,launch,now=1010)
        self.assertIn("1 OK | 1 failed",msg)
        self.assertIn("10s ago",msg)
        self.assertIn("worker stopped",msg)
        self.assertIn("Lookup errors: 1",msg)
        self.assertIn("DB/quotes not certified",msg)

    def test_heartbeat_waits_and_sends_through_main_bot(self):
        stop=Mock()
        stop.wait.side_effect=[False,True]
        send=Mock()
        h.worker({"TELEGRAM_BOT_TOKEN":"main","TELEGRAM_CHAT_ID":"chat"},h.Health(),None,None,stop,send=send)
        stop.wait.assert_called_with(1800)
        self.assertEqual(send.call_count,1)
        self.assertEqual(send.call_args.kwargs,{"token":"main","chat_id":"chat"})
        self.assertNotIn("main",send.call_args.args[0])

    def test_budget_report_shows_local_reservations_and_allowances(self):
        import tempfile
        from pathlib import Path
        import launch_probe as p
        with tempfile.TemporaryDirectory() as tmp:
            path=Path(tmp)/"probe.db"
            p.init_db(path)
            self.assertTrue(p.reserve(path,0,"bytes",1024000,paced=True))
            self.assertTrue(p.reserve(path,0,"lookups",1,paced=True))
            msg=h.report(h.Health(),None,None,now=0,discovery_db=path)
            self.assertIn("Stream reserved: 1.02/100 MB (released 2.08)",msg)
            self.assertIn("Lookup reserved: 1/300 (released 6)",msg)
            self.assertIn("Local discovery budget: unavailable",
                          h.report(h.Health(),None,None,now=0,discovery_db=path.with_name("missing.db")))

    def test_independent_stream_and_verifier_health(self):
        health=h.Health()
        health.discovery("stream live","candidates",1000,count=3)
        health.discovery("stream live","signature_only",1001)
        health.verification("lookup budget paced")
        msg=h.report(health,None,None,now=1010)
        self.assertIn("Early discovery: stream live",msg)
        self.assertIn("Preliminary mint events (unverified): 3 | Signature only: 1",msg)
        self.assertIn("Verification: lookup budget paced",msg)
        self.assertIn("Launches verified: 0",msg)
