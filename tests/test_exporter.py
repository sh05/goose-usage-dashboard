import json
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import urlopen

import exporter


class SanitizationTests(unittest.TestCase):
    def test_allowlist_redaction_and_auth_hints(self):
        raw = {
            'generatedAt': 'now', 'secret': 'top-secret', 'providers': [
                {'id': 'chatgpt', 'name': 'spoofed', 'status': 'auth',
                 'account': 'private@example.com', 'error': 'secret token',
                 'authHint': 'private auth hint', 'auth_hint': 'another hint',
                 'windows': [{'label': 'five hours', 'usedPercent': 12,
                              'authHint': 'window hint', 'extra': 'secret'}, 'invalid'],
                 'stale': {'account': 'old@example.com', 'plan': 'Plus',
                           'authHint': 'stale hint', 'windows': []}},
                {'id': 'claude', 'status': 'unexpected', 'windows': []},
                {'id': 'unknown', 'status': 'ok', 'windows': []},
            ]}
        cleaned = exporter.sanitize(raw)
        self.assertEqual([p['id'] for p in cleaned['providers']], ['chatgpt', 'claude'])
        p = cleaned['providers'][0]
        self.assertNotEqual(p['name'], 'spoofed')
        self.assertIsNone(p['account'])
        self.assertIsNone(p['stale']['account'])
        self.assertEqual(p['windows'], [{'label': 'five hours', 'usedPercent': 12}])
        self.assertEqual(cleaned['providers'][1]['status'], 'error')
        encoded = json.dumps(cleaned)
        for secret in ('top-secret', 'secret token', 'private auth hint', 'another hint',
                       'window hint', 'stale hint', 'private@example.com', 'old@example.com'):
            self.assertNotIn(secret, encoded)
        self.assertEqual(exporter.sanitize(raw, include_email=True)['providers'][0]['account'], 'private@example.com')
        overridden = exporter.sanitize(raw, {'chatgpt': 'display@example.com'}, include_email=True)['providers'][0]
        self.assertEqual(overridden['account'], 'display@example.com')
        self.assertEqual(overridden['stale']['account'], 'display@example.com')


class MetricsTests(unittest.TestCase):
    def test_stale_status_escaping_and_nonfinite_values(self):
        label = 'quote" slash\\ newline\nend'
        data = {'providers': [
            {'id': 'chatgpt', 'status': 'auth', 'windows': [{'label': 'current', 'usedPercent': 99}],
             'stale': {'fetchedAt': '2024-01-01T00:00:00Z', 'windows': [
                 {'label': label, 'primary': True, 'usedPercent': 42.5, 'resetsAt': '2024-01-02T00:00:00Z'},
                 {'label': 'bad', 'usedPercent': float('nan')},
                 {'label': 'infinite', 'usedPercent': float('inf')}]}},
            {'id': 'claude', 'status': 'ok', 'windows': [{'label': 'live', 'usedPercent': 15}]},
        ]}
        text = exporter.metrics(data, 1, 2, 3)
        self.assertIn('ai_usage_provider_up{provider="chatgpt"} 0', text)
        self.assertIn('ai_usage_provider_status{provider="chatgpt",status="auth"} 1', text)
        self.assertIn('ai_usage_provider_status{provider="chatgpt",status="ok"} 0', text)
        self.assertIn('ai_usage_provider_last_success_timestamp_seconds{provider="chatgpt"} ' + format(1704067200, '.17g'), text)
        tags = 'provider="chatgpt",window="quote\\" slash\\\\ newline\\nend",primary="true",stale="true"'
        self.assertIn('ai_usage_window_used_percent{' + tags + '} 42.5', text)
        self.assertIn('ai_usage_window_reset_timestamp_seconds{' + tags + '} ' + format(1704153600, '.17g'), text)
        self.assertIn('window="live",primary="false",stale="false"} 15', text)
        self.assertNotIn('window="current"', text)
        self.assertNotIn('window="bad"', text)
        self.assertNotIn('window="infinite"', text)
        self.assertIn('ai_usage_exporter_collection_failures 3', text)

    def test_collection_preserves_success_on_error_and_exception(self):
        good = {'providers': [{'id': 'chatgpt', 'status': 'ok', 'fetchedAt': '2024-01-01T00:00:00Z',
                               'windows': [{'label': 'old', 'usedPercent': 25}]}]}
        bad = {'providers': [{'id': 'chatgpt', 'status': 'auth', 'windows': []}]}
        exp = exporter.Exporter()
        with mock.patch.object(exporter.server, 'snapshot', side_effect=[good, bad, RuntimeError('secret')]) as snapshot:
            exp.collect()
            exp.collect()
            data, text = exp.render()
            self.assertEqual(data['providers'][0]['stale']['windows'][0]['usedPercent'], 25)
            self.assertIn('window="old",primary="false",stale="true"} 25', text)
            with mock.patch('sys.stderr'):
                exp.collect()
            data, text = exp.render()
            self.assertEqual(data['providers'][0]['status'], 'error')
            self.assertEqual(data['providers'][0]['stale']['windows'][0]['usedPercent'], 25)
            self.assertIn('ai_usage_exporter_collection_failures 1', text)
            self.assertEqual(snapshot.call_count, 3)
            snapshot.assert_called_with(force=True)

    def test_google_cli_snapshot_metrics_and_sanitization(self):
        data = {
            'generatedAt': '2026-12-28T00:00:00Z',
            'providers': [
                {
                    'id': 'google',
                    'name': 'Google AI Pro',
                    'status': 'ok',
                    'plan': None,
                    'account': None,
                    'fetchedAt': '2026-12-28T00:00:00Z',
                    'source': 'Antigravity CLI (agy)',
                    'limitReached': False,
                    'windows': [
                        {'label': 'Gemini Models · 5時間', 'usedPercent': 7.5, 'resetsAt': '2026-12-28T05:00:00Z', 'windowSeconds': 18000, 'primary': True},
                        {'label': 'Claude and GPT models · 5時間', 'usedPercent': 0.0, 'resetsAt': None, 'windowSeconds': 18000, 'primary': True},
                        {'label': 'Unknown · 週間', 'usedPercent': None, 'resetsAt': None, 'windowSeconds': 604800, 'primary': False},
                    ],
                }
            ],
        }
        cleaned = exporter.sanitize(data)
        self.assertIsNone(cleaned['providers'][0]['plan'])
        self.assertIsNone(cleaned['providers'][0]['account'])
        text = exporter.metrics(cleaned, 1, 2, 0)
        self.assertIn('ai_usage_provider_up{provider="google"} 1', text)
        self.assertIn('ai_usage_window_used_percent{provider="google",window="Gemini Models · 5時間",primary="true",stale="false"} 7.5', text)
        self.assertIn('ai_usage_window_used_percent{provider="google",window="Claude and GPT models · 5時間",primary="true",stale="false"} 0', text)
        self.assertNotIn('window="Claude and GPT models · 5時間",primary="true",stale="false"} 0\nai_usage_window_reset', text)
        self.assertNotIn('ai_usage_window_reset_timestamp_seconds{provider="google",window="Claude and GPT models · 5時間"', text)
        self.assertNotIn('ai_usage_window_used_percent{provider="google",window="Unknown · 週間"', text)
        self.assertNotIn('ai_usage_window_reset_timestamp_seconds{provider="google",window="Unknown · 週間"', text)

        failed = exporter.sanitize({
            'generatedAt': '2026-12-28T00:00:00Z',
            'providers': [{'id': 'google', 'status': 'auth', 'error': 'raw-secret-stderr', 'windows': []}],
        })
        self.assertEqual(failed['providers'][0]['loginCommand'], 'agy')
        self.assertNotIn('raw-secret-stderr', json.dumps(failed))


class EndpointTests(unittest.TestCase):
    def test_endpoints_use_cached_data_without_upstream(self):
        exp = exporter.Exporter()
        exp.data = {'generatedAt': 'cached', 'providers': []}
        httpd = exporter.ThreadingHTTPServer(('127.0.0.1', 0), exporter.handler_for(exp))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        base = 'http://127.0.0.1:%d' % httpd.server_port
        with mock.patch.object(exporter.server, 'snapshot', side_effect=AssertionError('upstream called')) as snapshot, \
             mock.patch.object(exporter.server, 'render_dashboard_html', return_value='<html>cached</html>'), \
             mock.patch.object(exp, 'healthy', return_value=True):
            for path, content_type, fragment in [
                ('/metrics?x=1', 'text/plain', b'ai_usage_exporter_last_attempt'),
                ('/usage.json', 'application/json', b'"generatedAt": "cached"'),
                ('/healthz', 'text/plain', b'ok\n'),
                ('/', 'text/html', b'<html>cached</html>'),
            ]:
                with self.subTest(path=path), urlopen(base + path, timeout=3) as response:
                    body = response.read()
                    self.assertEqual(response.status, 200)
                    self.assertTrue(response.headers['Content-Type'].startswith(content_type))
                    self.assertEqual(response.headers['Cache-Control'], 'no-store')
                    self.assertEqual(int(response.headers['Content-Length']), len(body))
                    self.assertIn(fragment, body)
            with self.assertRaises(HTTPError) as caught:
                urlopen(base + '/missing', timeout=3)
            self.assertEqual(caught.exception.code, 404)
            self.assertEqual(caught.exception.read(), b'not found\n')
            snapshot.assert_not_called()


class AtomicFileTests(unittest.TestCase):
    def test_atomic_write_replaces_existing_file_in_same_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'nested' / 'usage.txt'
            path.parent.mkdir()
            path.write_text('old', encoding='utf-8')
            replace = exporter.os.replace
            def check_replace(source, destination):
                self.assertEqual(Path(source).parent, path.parent)
                self.assertEqual(path.read_text(encoding='utf-8'), 'old')
                self.assertEqual(Path(source).read_text(encoding='utf-8'), 'new ☃')
                replace(source, destination)
            with mock.patch.object(exporter.os, 'replace', side_effect=check_replace):
                exporter.atomic_write(path, 'new ☃')
            self.assertEqual(path.read_text(encoding='utf-8'), 'new ☃')
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_atomic_write_cleans_temp_and_preserves_old_on_replace_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'usage.txt'
            path.write_text('old', encoding='utf-8')
            with mock.patch.object(exporter.os, 'replace', side_effect=OSError('failed')):
                with self.assertRaises(OSError):
                    exporter.atomic_write(path, 'new')
            self.assertEqual(path.read_text(encoding='utf-8'), 'old')
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_collect_exports_all_files(self):
        with tempfile.TemporaryDirectory() as directory:
            prom, js, html = (Path(directory) / name for name in ('usage.prom', 'usage.json', 'app.html'))
            exp = exporter.Exporter(prom_file=prom, json_file=js, app_file=html)
            with mock.patch.object(exporter.server, 'snapshot', return_value={'generatedAt': 'now', 'providers': []}), \
                 mock.patch.object(exporter.server, 'render_dashboard_html', return_value='<html>app</html>') as render:
                exp.collect()
            self.assertIn('ai_usage_exporter_last_success_timestamp_seconds', prom.read_text())
            self.assertEqual(json.loads(js.read_text())['generatedAt'], 'now')
            self.assertEqual(html.read_text(), '<html>app</html>')
            self.assertEqual(render.call_args.kwargs['manifest'], exporter.build_app.MANIFEST)


if __name__ == '__main__':
    unittest.main()
