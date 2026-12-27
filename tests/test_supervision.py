import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError
from urllib.request import urlopen

import exporter


class WorkerSupervisionTests(unittest.TestCase):
    def test_run_retries_after_collect_exception_and_stops(self):
        exp = exporter.Exporter(interval=0.01)
        retried = threading.Event()
        calls = []

        def collect():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('unexpected collection failure')
            retried.set()
            exp.stop_event.set()

        with mock.patch.object(exp, 'collect', side_effect=collect):
            worker = threading.Thread(target=exp.run, daemon=True)
            worker.start()
            try:
                self.assertTrue(retried.wait(2), 'worker did not retry after the exception')
            finally:
                exp.stop_event.set()
                worker.join(timeout=2)
        self.assertFalse(worker.is_alive(), 'worker did not stop')
        self.assertEqual(len(calls), 2)

    def test_stop_event_interrupts_wait(self):
        exp = exporter.Exporter(interval=3600)
        collected = threading.Event()
        with mock.patch.object(exp, 'collect', side_effect=collected.set) as collect:
            worker = threading.Thread(target=exp.run, daemon=True)
            worker.start()
            try:
                self.assertTrue(collected.wait(2), 'worker did not collect')
            finally:
                exp.stop_event.set()
                worker.join(timeout=2)
        self.assertFalse(worker.is_alive(), 'stop_event did not interrupt the wait')
        self.assertEqual(collect.call_count, 1)

    def test_healthy_detects_dead_worker_and_stale_collection(self):
        exp = exporter.Exporter(interval=1)
        exp.worker = mock.Mock()
        exp.worker.is_alive.return_value = True
        exp.last_attempt = exp.last_success = exp.last_cycle = time.time()
        self.assertTrue(exp.healthy())

        exp.worker.is_alive.return_value = False
        self.assertFalse(exp.healthy())

        exp.worker.is_alive.return_value = True
        exp.last_attempt = exp.last_success = exp.last_cycle = time.time() - 86400
        self.assertFalse(exp.healthy())


class HealthEndpointTests(unittest.TestCase):
    def test_healthz_reflects_healthy_result(self):
        exp = exporter.Exporter()
        httpd = exporter.ThreadingHTTPServer(('127.0.0.1', 0), exporter.handler_for(exp))
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, timeout=2)
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        url = 'http://127.0.0.1:%d/healthz' % httpd.server_port

        with mock.patch.object(exp, 'healthy', return_value=True):
            with urlopen(url, timeout=2) as response:
                self.assertEqual(response.status, 200)
                self.assertEqual(response.read(), b'ok\n')
        with mock.patch.object(exp, 'healthy', return_value=False):
            with self.assertRaises(HTTPError) as caught:
                urlopen(url, timeout=2)
            self.assertEqual(caught.exception.code, 503)
            caught.exception.close()


if __name__ == '__main__':
    unittest.main()
