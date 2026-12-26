"""ネットワークに出ない単体テスト: python3 -m unittest discover -s tests"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


class ConfigTest(unittest.TestCase):
    def tearDown(self):
        server.configure(server.Config())

    def parse(self, argv, env=None):
        args = server.build_parser().parse_args(argv)
        return server.config_from_args(args, environ=env or {})

    def test_defaults(self):
        cfg = self.parse([])
        self.assertEqual(cfg.providers, ["chatgpt", "claude", "google"])
        self.assertFalse(cfg.include_email)
        self.assertEqual(cfg.antigravity_host, "127.0.0.1")

    def test_env_then_args_precedence(self):
        env = {"AI_USAGE_PROVIDERS": "claude", "AI_USAGE_HTTP_TIMEOUT": "3",
               "AI_USAGE_CLAUDE_USAGE_URL": "https://example.invalid/env"}
        cfg = self.parse(["--claude-usage-url", "https://example.invalid/arg"], env)
        self.assertEqual(cfg.providers, ["claude"])
        self.assertEqual(cfg.http_timeout, 3.0)
        self.assertEqual(cfg.claude_usage_url, "https://example.invalid/arg")

    def test_paths_expand_user(self):
        cfg = self.parse(["--cache-dir", "~/x"])
        self.assertEqual(cfg.cache_dir, Path.home() / "x")
        self.assertEqual(cfg.cache_file, Path.home() / "x" / "last.json")

    def test_unknown_provider_rejected(self):
        with self.assertRaises(ValueError):
            self.parse(["--providers", "chatgpt,unknown"])

    def test_include_email_flag_and_env(self):
        self.assertTrue(self.parse(["--include-email"]).include_email)
        self.assertTrue(self.parse([], {"AI_USAGE_INCLUDE_EMAIL": "1"}).include_email)
        self.assertFalse(self.parse(["--hide-email"], {"AI_USAGE_INCLUDE_EMAIL": "1"}).include_email)


class AccountPolicyTest(unittest.TestCase):
    DATA = {"providers": [{"id": "claude", "account": "a@example.com",
                           "stale": {"account": "a@example.com"}}]}

    def tearDown(self):
        server.configure(server.Config())

    def test_hidden_by_default(self):
        out = server.apply_account_policy(self.DATA)
        self.assertIsNone(out["providers"][0]["account"])
        self.assertIsNone(out["providers"][0]["stale"]["account"])

    def test_include_and_override(self):
        server.configure(server.Config(include_email=True))
        self.assertEqual(server.apply_account_policy(self.DATA)["providers"][0]["account"], "a@example.com")
        out = server.apply_account_policy(self.DATA, account_overrides={"claude": "b@example.com"})
        self.assertEqual(out["providers"][0]["account"], "b@example.com")


class QuotaSummaryTest(unittest.TestCase):
    def test_windows(self):
        summary = {"response": {"groups": [{"displayName": "G", "buckets": [
            {"window": "5h", "remainingFraction": 0.25, "resetTime": "2030-01-01T00:00:00Z"},
            {"window": "weekly"},
        ]}]}}
        wins = server.quota_summary_windows(summary)
        self.assertEqual([w["label"] for w in wins], ["G · 5時間", "G · 週間"])
        self.assertAlmostEqual(wins[0]["usedPercent"], 75.0)
        self.assertTrue(wins[0]["primary"])
        self.assertEqual(wins[1]["usedPercent"], 100.0)


if __name__ == "__main__":
    unittest.main()
