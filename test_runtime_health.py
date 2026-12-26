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
