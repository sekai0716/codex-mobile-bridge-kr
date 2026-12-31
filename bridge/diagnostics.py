"""Bounded, content-free operational counters for the gateway."""
import json
import logging
import os
import sys
import threading
import time
from collections import Counter, defaultdict
from contextlib import contextmanager
from logging.handlers import RotatingFileHandler
from pathlib import Path


def _processes():
    # 설치 경로가 같은 프로세스만 구분한다. 명령줄과 환경 변수는 읽지 않는다.
    proc = Path('/proc')
    if not sys.platform.startswith('linux') or not proc.is_dir():
        return []
    programs = {}
    binary = Path(sys.executable)
    if binary.name == 'codex-mobile-gateway':
        programs[binary] = 'helper'
        programs[binary.parents[2] / 'codex-mobile-bridge'] = 'desktop'
    targets = [(os.getpid(), 'gateway')]
    if programs:
        for p in proc.iterdir():
            if not p.name.isdecimal() or int(p.name) == os.getpid():
                continue
            try:
                role = programs.get(Path(os.readlink(p / 'exe')))
            except OSError:
                continue
            if role:
                targets.append((int(p.name), role))
    readings = []
    fields = {'VmRSS': 'rss_kib', 'VmHWM': 'peak_kib', 'RssAnon': 'anon_kib',
              'VmSwap': 'swap_kib', 'Threads': 'threads'}
    for pid, role in targets:
        try:
            values = {'pid': pid, 'role': role}
            with (proc / str(pid) / 'status').open(encoding='ascii', errors='replace') as stream:
                for line in stream:
                    key, _, value = line.partition(':')
                    if key in fields:
                        values[fields[key]] = int(value.split()[0])
            readings.append(values)
        except (OSError, ValueError, IndexError):
            continue
    return readings


class GatewayMetrics:
    modes = frozenset(('page', 'recent', 'watch', 'range', 'process', 'body', 'older', 'scan', 'detail'))
    fields = frozenset(('index_rows', 'index_bytes', 'rollout_bytes', 'spill_bytes', 'spill_errors',
                        'reads', 'cache_hits', 'wait_ms', 'source_ms', 'missing_base', 'joined',
                        'trim_attempts', 'trim_released', 'trim_ms'))

    def __init__(self):
        self.lock = threading.Lock()
        self.local = threading.local()
        self.active = {}
        self.totals = defaultdict(Counter)
        self.handler = self.worker = None
        self.stop = threading.Event()

    @contextmanager
    def measure(self, mode):
        if self.handler is None:
            yield
            return
        kind = mode if mode in self.modes else 'other'
        previous = getattr(self.local, 'kind', None)
        self.local.kind = kind
        token, started = object(), time.monotonic()
        with self.lock:
            self.active[token] = kind, started
            self.totals[kind]['started'] += 1
            self.totals[kind]['concurrent'] = max(self.totals[kind]['concurrent'], len(self.active))
        failed = True
        try:
            yield
            failed = False
        finally:
            elapsed = round((time.monotonic() - started) * 1000)
            with self.lock:
                del self.active[token]
                bucket = self.totals[kind]
                bucket['finished'] += 1
                bucket['errors'] += int(failed)
                bucket['max_ms'] = max(bucket['max_ms'], elapsed)
            self.local.kind = previous

    def note(self, **values):
        if self.handler is not None:
            with self.lock:
                bucket = self.totals[getattr(self.local, 'kind', None) or 'background']
                for key, value in values.items():
                    if key in self.fields and type(value) in (int, float):
                        bucket[key] += value

    def sample(self):
        # 중단된 요청도 다음 주기에서 확인한다. 디스크 쓰기와 프로세스 조회는 잠금 밖에서 한다.
        with self.lock:
            totals, self.totals = self.totals, defaultdict(Counter)
            now, active = time.monotonic(), len(self.active)
            for kind, started in self.active.values():
                totals[kind]['active'] += 1
                totals[kind]['oldest_ms'] = max(totals[kind]['oldest_ms'], round((now - started) * 1000))
        try:
            row = {'at': int(time.time()), 'pid': os.getpid(), 'active': active,
                   'work': totals, 'processes': _processes(), **self.counts()}
            self.handler.handle(logging.LogRecord('performance', logging.INFO, '', 0,
                                                 json.dumps(row, separators=(',', ':')), (), None))
        except Exception:
            # 진단 오류가 실행 중인 게이트웨이를 종료하지 않도록 한다.
            logging.warning('Gateway performance sample unavailable')

    def start(self, directory, counts, *, interval=10, max_bytes=2 * 1024 * 1024):
        self.counts = counts
        try:
            self.handler = RotatingFileHandler(directory / 'gateway-performance.log', encoding='utf-8',
                                               maxBytes=max_bytes, backupCount=2)
        except OSError:
            logging.warning('Gateway performance log unavailable')
            return
        self.stop.clear()
        self.sample()

        def run():
            while not self.stop.wait(interval):
                self.sample()
            self.sample()
            self.handler.close()
            self.handler = None

        self.worker = threading.Thread(name='gateway-metrics', target=run, daemon=True)
        try:
            self.worker.start()
        except (RuntimeError, OSError):
            self.handler.close()
            self.handler = self.worker = None
            logging.warning('Gateway performance worker unavailable')

    def close(self):
        self.stop.set()
        if self.worker:
            self.worker.join(timeout=2)


gateway_metrics = GatewayMetrics()
