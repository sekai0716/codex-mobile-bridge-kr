import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from bridge.diagnostics import GatewayMetrics


class GatewayDiagnosticsTests(unittest.TestCase):
    def test_overlapping_reads_error_and_inflight_stall_are_visible_without_content(self):
        with tempfile.TemporaryDirectory() as directory:
            monitor = GatewayMetrics()
            monitor.start(Path(directory), lambda: {'sessions': 2}, interval=60)
            try:
                with monitor.measure('process'):
                    monitor.note(index_rows=55, index_bytes=123456, secret=87654)
                    with self.assertRaises(ValueError), monitor.measure('body'):
                        monitor.note(wait_ms=40)
                        raise ValueError('PRIVATE message')
                    with monitor.measure('PRIVATE host'):
                        monitor.sample()
                    monitor.note(rollout_bytes=42)
                monitor.sample()
            finally:
                monitor.close()
            text = (Path(directory) / 'gateway-performance.log').read_text()
            self.assertNotIn('PRIVATE', text)
            self.assertNotIn('secret', text)
            rows = [json.loads(line) for line in text.splitlines()]
            active = next(row for row in rows if row['active'] == 2)
            self.assertEqual(active['sessions'], 2)
            self.assertEqual(active['work']['process']['index_bytes'], 123456)
            self.assertEqual(active['work']['process']['active'], 1)
            self.assertEqual(active['work']['body']['errors'], 1)
            self.assertEqual(active['work']['body']['wait_ms'], 40)
            self.assertTrue(any(row['work'].get('process', {}).get('rollout_bytes') == 42 for row in rows))
            self.assertEqual(rows[-1]['active'], 0)
            self.assertEqual(rows[-1]['pid'], os.getpid())

    def test_failed_diagnostic_start_and_stop_do_not_block_work(self):
        monitor = GatewayMetrics()
        with tempfile.TemporaryDirectory() as directory, patch('bridge.diagnostics.RotatingFileHandler',
                                                                side_effect=PermissionError):
            monitor.start(Path(directory), lambda: {})
            with monitor.measure('older'):
                monitor.note(index_bytes=5)
            monitor.close()
            self.assertFalse(any(t.name == 'gateway-metrics' and t.is_alive() for t in threading.enumerate()))

    def test_rotated_logs_and_process_readings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)
            monitor = GatewayMetrics()
            monitor.start(path, lambda: {}, interval=60, max_bytes=600)
            try:
                for _ in range(8):
                    with monitor.measure('scan'):
                        monitor.note(index_rows=144)
                    monitor.sample()
            finally:
                monitor.close()
            files = list(path.glob('gateway-performance.log*'))
            self.assertGreater(len(files), 1)
            self.assertLessEqual(len(files), 3)
            if Path('/proc/self/status').is_file():
                sample = json.loads((path / 'gateway-performance.log').read_text().splitlines()[-1])
                self.assertGreater(sample['processes'][0]['rss_kib'], 0)

    def test_thread_start_failure_keeps_gateway_usable(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(threading.Thread, 'start', side_effect=RuntimeError):
            monitor = GatewayMetrics()
            monitor.start(Path(directory), lambda: {})
            with monitor.measure('recent'):
                monitor.note(reads=1)
            monitor.close()
            self.assertIsNone(monitor.handler)
            self.assertIsNone(monitor.worker)
