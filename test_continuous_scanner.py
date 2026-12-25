import unittest
from continuous_scanner import configure_env


class ContinuousRunnerTests(unittest.TestCase):
    def test_needs_main_bot(self):
        with self.assertRaises(ValueError):
            configure_env({})

    def test_developer_credentials_are_separate(self):
        env = configure_env({"TELEGRAM_BOT_TOKEN": "main", "TELEGRAM_CHAT_ID": "chat",
                             "DEV_TELEGRAM_BOT_TOKEN": "dev"})
        self.assertEqual(env["DEV_TELEGRAM_CHAT_ID"], "chat")
        self.assertEqual(env["DEV_TELEGRAM_ENABLED"], "true")
        self.assertEqual(env["RUGCHECK_TEST_MODE"], "false")
        env = configure_env({"TELEGRAM_BOT_TOKEN": "main", "TELEGRAM_CHAT_ID": "chat",
                             "DEV_TELEGRAM_BOT_TOKEN": "main"})
        self.assertEqual(env["DEV_TELEGRAM_ENABLED"], "false")


if __name__ == "__main__":
    unittest.main()
