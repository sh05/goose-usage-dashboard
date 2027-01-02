"""ネットワークに出ない、HTTP の再試行と応答検証のテスト。"""
import email.message
import io
import json
import socket
import ssl
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import exporter  # noqa: E402
import server  # noqa: E402


def http_error(code):
    return urllib.error.HTTPError("https://example.invalid", code, "x", email.message.Message(), io.BytesIO(b"detail"))


class HttpJsonTest(unittest.TestCase):
    def call(self, effects, retry=True):
        """(結果または FetchError, 呼び出し回数, 待ち時間の一覧) を返す。"""
        effects = [io.BytesIO(e) if isinstance(e, bytes) else e for e in effects]
        with mock.patch.object(server.urllib.request, "urlopen", side_effect=effects) as opened, \
                mock.patch.object(server.time, "sleep") as sleep, mock.patch.object(server, "log"):
            try:
                result = server.http_json("https://example.invalid", retry=retry)
            except server.FetchError as e:
                result = e
        return result, opened.call_count, [c.args[0] for c in sleep.call_args_list]

    def test_retries_transient_errors_with_backoff(self):
        for transient in (lambda: http_error(503), lambda: urllib.error.URLError("refused"),
                          lambda: ConnectionResetError("reset")):
            result, calls, sleeps = self.call([transient(), transient(), b'{"a": 1}'])
            self.assertEqual((result, calls, sleeps), ({"a": 1}, 3, [1.0, 2.0]))

    def test_gives_up_after_max_retries(self):
        result, calls, _ = self.call([http_error(502) for _ in range(5)])
        self.assertEqual((result.kind, calls), ("error", 3))
        self.assertIn("HTTP 502", str(result))

    def test_does_not_retry_permanent_errors(self):
        for err, kind in ((http_error(429), "rate_limit"), (http_error(401), "auth"), (http_error(500), "error"),
                          (urllib.error.URLError(ssl.SSLCertVerificationError("bad cert")), "offline")):
            result, calls, sleeps = self.call([err])
            self.assertEqual((result.kind, calls, sleeps), (kind, 1, []))

    def test_no_retry_unless_requested(self):
        result, calls, _ = self.call([http_error(503)], retry=False)
        self.assertEqual((result.kind, calls), ("error", 1))

    def test_timeout_is_offline_and_not_retried_past_deadline(self):
        for err in (socket.timeout("timed out"), urllib.error.URLError(socket.timeout("timed out"))):
            with mock.patch.object(server.time, "monotonic", side_effect=[0.0, server.CFG.http_timeout]):
                result, calls, _ = self.call([err])
            self.assertEqual((result.kind, calls), ("offline", 1))
            self.assertIn("タイムアウト", str(result))

    def test_rejects_non_json_and_non_object(self):
        for body in (b"<html>", b"[]", b"null", b"\xff"):
            result, _, _ = self.call([body])
            self.assertIsInstance(result, server.FetchError)
            self.assertEqual(result.kind, "error")


class RateLimitPauseTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(server.configure, server.Config())
        server.configure(server.Config(cache_dir=Path(tmp.name)))
        self.now = 1000.0
        for target, value in (("now_ts", lambda: self.now), ("log", lambda *a: None)):
            patcher = mock.patch.object(server, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def attempt(self, fn, at):
        self.now = at
        try:
            return server.fetch_with_pause("claude", fn)
        except server.FetchError as e:
            return e.kind

    def test_pause_grows_and_resets_after_success(self):
        fn = mock.Mock(side_effect=server.FetchError("x", "rate_limit"))
        t = 1000.0
        for i, pause in enumerate((240, 480, 900, 900), start=1):
            self.assertEqual(self.attempt(fn, t), "rate_limit")
            self.assertEqual(self.attempt(fn, t + pause - 1), "rate_limit")
            self.assertEqual(fn.call_count, i)  # 休止中は上流を呼ばない
            t += pause
        fn.side_effect = None
        fn.return_value = {"windows": []}
        self.assertEqual(self.attempt(fn, t), {"windows": []})
        fn.side_effect = server.FetchError("x", "rate_limit")
        self.attempt(fn, t + 1)
        self.assertEqual(server.load_pause("claude"), (1, t + 241))

    def test_pause_is_shared_between_processes(self):
        limited = mock.Mock(side_effect=server.FetchError("x", "rate_limit"))
        ok = mock.Mock(return_value={"windows": []})
        self.attempt(limited, 1000)
        server.configure(server.CFG)  # メモリ上の記録がない、別プロセスに相当
        self.assertEqual(self.attempt(ok, 1239), "rate_limit")
        self.assertEqual(ok.call_count, 0)
        self.attempt(limited, 1240)
        self.assertEqual(server.load_pause("claude"), (2, 1720.0))
        self.assertEqual(self.attempt(ok, 1720), {"windows": []})
        self.assertEqual(server.load_pause("claude"), (0, 0.0))

    def test_broken_or_far_future_record_is_ignored(self):
        for bad in ("", "[]", "{}", '{"count": 1, "until": "x"}', '{"count": 1, "until": NaN}',
                    '{"count": 1, "until": 99999}'):
            server._pause_file("claude").write_text(bad)
            self.assertEqual(self.attempt(mock.Mock(return_value={"windows": []}), 1000), {"windows": []}, bad)

    def test_pause_works_when_disk_is_not_writable(self):
        fn = mock.Mock(side_effect=server.FetchError("x", "rate_limit"))
        with mock.patch.object(server, "_write_private", return_value=False):
            self.attempt(fn, 1000)
            self.attempt(fn, 1239)
        self.assertEqual(fn.call_count, 1)

    def test_other_errors_do_not_pause(self):
        fn = mock.Mock(side_effect=server.FetchError("x", "offline"))
        self.attempt(fn, 1000)
        self.attempt(fn, 1001)
        self.assertEqual(fn.call_count, 2)

    def test_retry_after_is_respected_and_capped(self):
        for retry_after, pause in ((10, 240), (600, 600), (86400, 3600)):
            server.clear_pause("claude")
            self.attempt(mock.Mock(side_effect=server.FetchError("x", "rate_limit", retry_after=retry_after)), 1000)
            self.assertEqual(server.load_pause("claude")[1], 1000 + pause)

    def test_retry_after_header(self):
        self.now = 1893456000.0
        for value, expected in (("120", 120.0), ("Tue, 01 Jan 2030 00:01:00 GMT", 60.0),
                                (None, None), ("soon", None), ("-5", None), ("nan", None)):
            self.assertEqual(server.parse_retry_after(value), expected, value)
        error = http_error(429)
        error.headers["Retry-After"] = "300"
        self.assertEqual(server._http_fetch_error(error).retry_after, 300.0)


class ExporterLogTest(unittest.TestCase):
    def test_status_is_logged_as_json_only_on_change(self):
        exp = exporter.Exporter()
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            for status in ("ok", "rate_limit", "rate_limit", "ok"):
                exp.log_status_changes([{"id": "claude", "status": status}])
        records = [json.loads(line) for line in err.getvalue().splitlines()]
        self.assertEqual([(r["previous"], r["status"], r["level"]) for r in records],
                         [(None, "ok", "info"), ("ok", "rate_limit", "warning"), ("rate_limit", "ok", "info")])

    def test_exception_stays_on_one_line(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO) as err:
            try:
                raise RuntimeError("boom")
            except RuntimeError:
                exporter.safe_log("x", "error", exc=True, path=Path("/tmp/a"))
        self.assertEqual(err.getvalue().count("\n"), 1)
        self.assertIn("boom", json.loads(err.getvalue())["traceback"])


class ResponseValidationTest(unittest.TestCase):
    def fetch(self, provider, payload):
        with mock.patch.object(server, "chatgpt_tokens", return_value=[("codex", "t", None)]), \
                mock.patch.object(server, "claude_creds", return_value=({"accessToken": "t"}, "file")), \
                mock.patch.object(server, "http_json", return_value=payload):
            return getattr(server, "fetch_" + provider)()

    def test_valid_chatgpt(self):
        w = {"used_percent": 12, "reset_at": 1893456000, "limit_window_seconds": 18000}
        r = self.fetch("chatgpt", {"plan_type": "plus", "rate_limit": {"primary_window": w, "secondary_window": None}})
        self.assertEqual(r["plan"], "Plus")
        self.assertEqual(r["windows"], [{"label": "5時間", "usedPercent": 12.0, "windowSeconds": 18000,
                                         "resetsAt": "2030-01-01T00:00:00+00:00", "primary": True}])

    def test_valid_claude_with_null_windows(self):
        r = self.fetch("claude", {"five_hour": {"utilization": 0, "resets_at": None}, "seven_day": None})
        self.assertEqual([(w["label"], w["usedPercent"]) for w in r["windows"]], [("5時間", 0.0)])

    def test_null_means_no_windows(self):
        self.assertEqual(self.fetch("chatgpt", {"rate_limit": None})["windows"], [])
        self.assertEqual(self.fetch("claude", {"five_hour": None})["windows"], [])

    def test_changed_schema_is_an_error(self):
        ok = {"used_percent": 1, "reset_at": 1, "limit_window_seconds": 18000}
        cases = [("chatgpt", {}), ("chatgpt", {"rate_limit": []}), ("chatgpt", {"rate_limit": {"renamed": ok}}),
                 ("chatgpt", {"rate_limit": {"primary_window": {**ok, "used_percent": "many"}}}),
                 ("chatgpt", {"rate_limit": {"primary_window": {"reset_at": 1, "limit_window_seconds": 1}}}),
                 ("claude", {}), ("claude", {"five_hour": 3}), ("claude", {"five_hour": {"used": 3}}),
                 ("claude", {"five_hour": {"utilization": True}}), ("claude", {"five_hour": {"utilization": float("nan")}})]
        for provider, payload in cases:
            with self.subTest(provider=provider, payload=payload), self.assertRaises(server.FetchError) as caught:
                self.fetch(provider, payload)
            self.assertEqual(caught.exception.kind, "error")


class DiskCacheTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(server.configure, server.Config())
        server.configure(server.Config(providers=["claude"], cache_dir=Path(tmp.name)))

    def test_malformed_cache_does_not_break_snapshot(self):
        for bad in ([], {"providers": {}}, {"providers": [None, {}, {"id": 1}]}):
            server.CFG.cache_file.write_text(json.dumps(bad))
            with mock.patch.object(server, "PROVIDERS", [("claude", "Claude", mock.Mock(side_effect=server.FetchError("x")))]):
                p = server.snapshot(force=True)["providers"][0]
            self.assertEqual((p["status"], p["error"]), ("error", "x"))

    def fetch(self, now, force=False, fail=False, new_process=False):
        """(結果, 上流を呼んだ回数) を返す。new_process はメモリ上のキャッシュがない状態にする。"""
        if new_process:
            server.configure(server.CFG)
        fn = mock.Mock(return_value={"windows": [{"label": "5時間", "usedPercent": 1}]})
        if fail:
            fn.side_effect = server.FetchError("x", "offline")
        with mock.patch.object(server, "PROVIDERS", [("claude", "Claude", fn)]), \
                mock.patch.object(server, "now_ts", return_value=float(now)), mock.patch.object(server, "log"):
            return server.snapshot(force=force)["providers"][0], fn.call_count

    def test_other_process_reuses_result_for_five_minutes(self):
        first, calls = self.fetch(100000, force=True)
        self.assertEqual(calls, 1)
        reused, calls = self.fetch(100299, new_process=True)
        self.assertEqual((reused["fetchedAt"], calls), (first["fetchedAt"], 0))
        self.assertEqual(self.fetch(100001, force=True, new_process=True)[1], 1)  # force は上流に問い合わせる
        self.assertEqual(self.fetch(100301, new_process=True)[1], 1)
        self.assertEqual(self.fetch(90000, new_process=True)[1], 1)  # 未来の時刻の値は使わない

    def test_print_uses_cache_only_when_requested(self):
        cache_dir = str(server.CFG.cache_dir)
        for args, calls in ((["--print", "--cached"], 1), (["--print", "--cached"], 0), (["--print"], 1)):
            fn = mock.Mock(return_value={"windows": [], "account": "user@example.com"})
            with mock.patch.object(server, "PROVIDERS", [("claude", "Claude", fn)]), \
                    mock.patch("sys.stdout", new_callable=io.StringIO) as out:
                server.main([*args, "--providers", "claude", "--cache-dir", cache_dir])
            self.assertEqual(fn.call_count, calls)
            self.assertEqual(json.loads(out.getvalue())["providers"][0]["status"], "ok")
            self.assertNotIn("user@example.com", out.getvalue())

    def test_filtered_run_keeps_other_providers_in_cache(self):
        other = {"id": "chatgpt", "status": "ok", "windows": [], "fetchedAt": "2027-01-01T00:00:00+00:00"}
        server.CFG.cache_file.write_text(json.dumps({"providers": [other, {"id": "unknown", "status": "ok"}]}))
        self.fetch(100000, force=True)
        saved = server.load_disk_cache()["providers"]
        self.assertEqual([p["id"] for p in saved], ["claude", "chatgpt"])
        self.assertEqual(saved[1], other)

    def test_cached_requires_print(self):
        with mock.patch("sys.stderr", new_callable=io.StringIO), self.assertRaises(SystemExit) as e:
            server.main(["--cached"])
        self.assertEqual(e.exception.code, 2)

    def test_failure_is_retried_before_five_minutes(self):
        self.assertEqual(self.fetch(100000, fail=True)[0]["status"], "offline")
        self.assertEqual(self.fetch(100029)[1], 0)
        self.assertEqual(self.fetch(100031)[0]["status"], "ok")

    def test_success_is_reused_when_disk_is_not_writable(self):
        with mock.patch.object(server, "save_disk_cache"):
            self.assertEqual(self.fetch(100000)[1], 1)
            self.assertEqual(self.fetch(100200)[1], 0)
            self.assertEqual(self.fetch(100301)[1], 1)

    def test_cache_file_is_owner_only(self):
        server.CFG.cache_file.write_text("{}")
        server.CFG.cache_file.chmod(0o644)
        server.save_disk_cache({"providers": []})
        self.assertEqual(server.CFG.cache_file.stat().st_mode & 0o777, 0o600)


class LoopbackTest(unittest.TestCase):
    def test_is_loopback(self):
        for host in ("127.0.0.1", "localhost", "::1"):
            self.assertTrue(exporter.is_loopback(host), host)
        for host in ("0.0.0.0", "", "192.168.1.2", "my-mac.local"):
            self.assertFalse(exporter.is_loopback(host), host)


if __name__ == "__main__":
    unittest.main()
