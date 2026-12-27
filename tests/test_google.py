"""ネットワーク・外部コマンドに依存しない Google (Antigravity CLI / App) テスト。"""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


SAMPLE_PROMPT_PAYLOAD = {
    "status": "SUCCESS",
    "num_turns": 0,
    "usage": {"total_tokens": 0},
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.95,
                            "reset_time": "2030-01-08T00:00:00Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.80,
                            "reset_time": "2030-01-01T05:00:00Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 1,
                            "reset_time": "1970-01-01T00:00:00Z",
                        }
                    ],
                },
            ]
        },
    },
}


class AgyUsageParsingTest(unittest.TestCase):
    def test_parses_prompt_usage_schema_and_normalizes_epoch_zero(self):
        wins = server.agy_usage_windows(SAMPLE_PROMPT_PAYLOAD)
        self.assertEqual(
            [w["label"] for w in wins],
            [
                "Gemini Models · 5時間",
                "Claude and GPT models · 5時間",
                "Gemini Models · 週間",
            ],
        )
        self.assertAlmostEqual(wins[0]["usedPercent"], 20.0)
        self.assertTrue(wins[0]["primary"])
        self.assertEqual(wins[0]["windowSeconds"], 18000)
        self.assertEqual(wins[0]["resetsAt"], "2030-01-01T05:00:00+00:00")

        self.assertAlmostEqual(wins[1]["usedPercent"], 0.0)
        self.assertTrue(wins[1]["primary"])
        self.assertIsNone(wins[1]["resetsAt"])

        self.assertAlmostEqual(wins[2]["usedPercent"], 5.0)
        self.assertFalse(wins[2]["primary"])
        self.assertEqual(wins[2]["windowSeconds"], 604800)

    def test_parses_alternative_top_level_shapes(self):
        groups = [
            {
                "name": "G",
                "buckets": [{"window": "5h", "remaining_fraction": 0.25, "reset_time": "2030-01-01T05:00:00Z"}],
            }
        ]
        for payload in ({"groups": groups}, {"data": {"groups": groups}}, {"response": {"groups": groups}}):
            with self.subTest(keys=list(payload.keys())):
                wins = server.agy_usage_windows(payload)
                self.assertEqual(len(wins), 1)
                self.assertAlmostEqual(wins[0]["usedPercent"], 75.0)

    def test_missing_vs_zero_remaining_fraction_and_summary_text(self):
        payload = {
            "groups": [
                {
                    "name": "Known",
                    "buckets": [{"window": "5h", "remaining_fraction": 0, "reset_time": "2030-01-01T05:00:00Z"}],
                },
                {
                    "name": "Omitted",
                    "buckets": [{"window": "5h"}],
                },
                {
                    "name": "ExplicitNull",
                    "buckets": [{"window": "5h", "remaining_fraction": None}],
                },
                {
                    "name": "BoolIgnored",
                    "buckets": [{"window": "5h", "remaining_fraction": True}],
                },
            ]
        }
        wins = server.agy_usage_windows(payload)
        self.assertEqual(
            [w["label"] for w in wins],
            [
                "Known · 5時間",
                "BoolIgnored · 5時間",
                "ExplicitNull · 5時間",
                "Omitted · 5時間",
            ],
        )
        self.assertEqual(wins[0]["usedPercent"], 100.0)
        self.assertIsNone(wins[1]["usedPercent"])
        self.assertIsNone(wins[2]["usedPercent"])
        self.assertIsNone(wins[3]["usedPercent"])

        text = server.summary_text({"providers": [{"id": "google", "name": "Google AI Pro", "status": "ok", "windows": wins}]})
        self.assertIn("Known · 5時間: 100% 使用", text)
        self.assertIn("Omitted · 5時間: 不明", text)

    def test_error_status_and_empty_groups(self):
        with self.assertRaises(server.FetchError) as cm:
            server.agy_usage_windows({"status": "ERROR", "error": "secret internal error"})
        self.assertEqual(cm.exception.kind, "error")
        self.assertNotIn("secret internal error", str(cm.exception))

        with self.assertRaises(server.FetchError) as cm:
            server.agy_usage_windows({"status": "ERROR", "error": "Not logged in: please sign in"})
        self.assertEqual(cm.exception.kind, "auth")

        for empty in ({"groups": []}, {"groups": [{"name": "Empty", "buckets": []}]}, {}):
            with self.subTest(payload=empty):
                with self.assertRaises(server.FetchError) as cm:
                    server.agy_usage_windows(empty)
                self.assertEqual(cm.exception.kind, "error")


class FetchGoogleCliTest(unittest.TestCase):
    def setUp(self):
        server.configure(server.Config(agy_bin="/fake/agy", http_timeout=7.5))

    def tearDown(self):
        server.configure(server.Config())

    def test_usage_subcommand_succeeds_in_one_call(self):
        proc = subprocess.CompletedProcess(
            ["/fake/agy", "usage", "--json"], 0, json.dumps(SAMPLE_PROMPT_PAYLOAD), ""
        )
        with mock.patch.object(server.subprocess, "run", return_value=proc) as run_mock:
            res = server.fetch_google_cli()
        self.assertEqual(run_mock.call_count, 1)
        args, kwargs = run_mock.call_args
        self.assertEqual(args[0], ["/fake/agy", "usage", "--json"])
        self.assertIs(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 7.5)
        self.assertIsNone(res["plan"])
        self.assertIsNone(res["account"])
        self.assertEqual(res["source"], "Antigravity CLI (agy)")
        self.assertFalse(res["limitReached"])
        self.assertEqual(len(res["windows"]), 3)

    def test_unsupported_usage_subcommand_falls_back_and_caches(self):
        unsupported = subprocess.CompletedProcess(
            ["/fake/agy", "usage", "--json"],
            2,
            "",
            'Error: unexpected argument "usage".\n',
        )
        prompt_ok = subprocess.CompletedProcess(
            ["/fake/agy", "-p", "/usage", "--output-format", "json"],
            0,
            json.dumps(SAMPLE_PROMPT_PAYLOAD),
            "",
        )
        with mock.patch.object(server.subprocess, "run", side_effect=[unsupported, prompt_ok, prompt_ok]) as run_mock:
            res1 = server.fetch_google_cli()
            res2 = server.fetch_google_cli()
        self.assertEqual(res1["source"], "Antigravity CLI (agy)")
        self.assertEqual(res2["source"], "Antigravity CLI (agy)")
        self.assertEqual(
            [c.args[0] for c in run_mock.call_args_list],
            [
                ["/fake/agy", "usage", "--json"],
                ["/fake/agy", "-p", "/usage", "--output-format", "json"],
                ["/fake/agy", "-p", "/usage", "--output-format", "json"],
            ],
        )

        # configure() clears the capability cache
        server.configure(server.Config(agy_bin="/fake/agy", http_timeout=7.5))
        with mock.patch.object(server.subprocess, "run", side_effect=[unsupported, prompt_ok]) as run_mock:
            server.fetch_google_cli()
        self.assertEqual(run_mock.call_count, 2)

    def test_missing_binary_and_timeout_raise_offline(self):
        with mock.patch.object(server.subprocess, "run", side_effect=FileNotFoundError("no agy")) as run_mock:
            with self.assertRaises(server.FetchError) as cm:
                server.fetch_google_cli()
        self.assertEqual(cm.exception.kind, "offline")
        self.assertEqual(run_mock.call_count, 1)

        with mock.patch.object(
            server.subprocess,
            "run",
            side_effect=subprocess.TimeoutExpired(["/fake/agy", "usage", "--json"], 7.5),
        ) as run_mock:
            with self.assertRaises(server.FetchError) as cm:
                server.fetch_google_cli()
        self.assertEqual(cm.exception.kind, "offline")
        self.assertEqual(run_mock.call_count, 1)

    def test_auth_error_and_invalid_json_do_not_leak_output(self):
        auth_proc = subprocess.CompletedProcess(
            ["/fake/agy", "usage", "--json"],
            1,
            "",
            "Please login first (token=ya29.super-secret)",
        )
        with mock.patch.object(server.subprocess, "run", return_value=auth_proc) as run_mock:
            with self.assertRaises(server.FetchError) as cm:
                server.fetch_google_cli()
        self.assertEqual(cm.exception.kind, "auth")
        self.assertEqual(run_mock.call_count, 1)
        self.assertNotIn("ya29.super-secret", str(cm.exception))

        bad_json_proc = subprocess.CompletedProcess(
            ["/fake/agy", "usage", "--json"], 0, "not-json secret-payload", ""
        )
        with mock.patch.object(server.subprocess, "run", return_value=bad_json_proc) as run_mock:
            with self.assertRaises(server.FetchError) as cm:
                server.fetch_google_cli()
        self.assertEqual(cm.exception.kind, "error")
        self.assertEqual(run_mock.call_count, 1)
        self.assertNotIn("secret-payload", str(cm.exception))

    def test_parses_json_line_with_banner_output(self):
        noisy_stdout = "Checking usage...\n" + json.dumps(SAMPLE_PROMPT_PAYLOAD) + "\n"
        proc = subprocess.CompletedProcess(["/fake/agy", "usage", "--json"], 0, noisy_stdout, "")
        with mock.patch.object(server.subprocess, "run", return_value=proc):
            res = server.fetch_google_cli()
        self.assertEqual(len(res["windows"]), 3)


class FetchGoogleRoutingTest(unittest.TestCase):
    def tearDown(self):
        server.configure(server.Config())

    def test_auto_uses_cli_without_calling_app(self):
        server.configure(server.Config(google_source="auto"))
        cli_res = {"plan": None, "account": None, "limitReached": False, "windows": [], "source": "Antigravity CLI (agy)"}
        with mock.patch.object(server, "fetch_google_cli", return_value=cli_res) as cli_mock, \
             mock.patch.object(server, "fetch_google_app") as app_mock:
            self.assertEqual(server.fetch_google(), cli_res)
        cli_mock.assert_called_once()
        app_mock.assert_not_called()

    def test_auto_falls_back_to_app_on_cli_failure(self):
        server.configure(server.Config(google_source="auto"))
        app_res = {"plan": "Pro", "account": None, "limitReached": False, "windows": [], "source": "Antigravity ローカル API"}
        for kind in ("offline", "error", "auth"):
            with self.subTest(cli_kind=kind):
                with mock.patch.object(server, "fetch_google_cli", side_effect=server.FetchError("boom", kind)), \
                     mock.patch.object(server, "fetch_google_app", return_value=app_res) as app_mock:
                    self.assertEqual(server.fetch_google(), app_res)
                    app_mock.assert_called_once()

    def test_auto_combines_errors_and_snapshot_sets_auth_guide(self):
        cases = [
            ("offline", "offline", "offline"),
            ("auth", "offline", "auth"),
            ("error", "offline", "error"),
            ("offline", "auth", "auth"),
        ]
        with tempfile.TemporaryDirectory() as tmpdir:
            for cli_kind, app_kind, expected_kind in cases:
                with self.subTest(cli_kind=cli_kind, app_kind=app_kind):
                    server.configure(server.Config(providers=["google"], cache_dir=Path(tmpdir), google_source="auto"))
                    with mock.patch.object(server, "fetch_google_cli", side_effect=server.FetchError("cli fail", cli_kind)), \
                         mock.patch.object(server, "fetch_google_app", side_effect=server.FetchError("app fail", app_kind)):
                        data = server.snapshot(force=True)
                    p = data["providers"][0]
                    self.assertEqual(p["status"], expected_kind)
                    if expected_kind in ("auth", "offline"):
                        self.assertEqual(p["loginCommand"], "agy")
                        self.assertTrue(p.get("hint"))

    def test_cli_only_and_app_only_modes(self):
        server.configure(server.Config(google_source="cli"))
        with mock.patch.object(server, "fetch_google_cli", side_effect=server.FetchError("no agy", "offline")), \
             mock.patch.object(server, "fetch_google_app") as app_mock:
            with self.assertRaises(server.FetchError) as cm:
                server.fetch_google()
        self.assertEqual(cm.exception.kind, "offline")
        app_mock.assert_not_called()

        server.configure(server.Config(google_source="app"))
        app_res = {"plan": "Pro", "account": None, "limitReached": False, "windows": [], "source": "Antigravity ローカル API"}
        with mock.patch.object(server, "fetch_google_cli") as cli_mock, \
             mock.patch.object(server, "fetch_google_app", return_value=app_res):
            self.assertEqual(server.fetch_google(), app_res)
        cli_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
