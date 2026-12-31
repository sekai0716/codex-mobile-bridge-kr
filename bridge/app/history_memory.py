"""Return unused allocator pages after bursts of local history reads."""
import sys
import threading
import time
from contextlib import contextmanager

from bridge.diagnostics import gateway_metrics


def _release_free_pages():
    if not sys.platform.startswith('linux'):
        return False
    try:
        import ctypes
        trim = ctypes.CDLL(None).malloc_trim
        trim.argtypes = [ctypes.c_size_t]
        trim.restype = ctypes.c_int
        return bool(trim(0))
    except (ImportError, AttributeError, OSError):
        return False  # Optional on Linux builds without glibc.


class HistoryMemory:
    def __init__(self):
        self.lock = threading.Lock()
        self.active = self.read_bytes = 0
        self.last_read = self.next_release = 0

    def record(self, **values):
        gateway_metrics.note(**values)
        amount = values.get('index_bytes', 0) + values.get('rollout_bytes', 0)
        if not amount:
            return
        with self.lock:
            self.read_bytes += amount
            self.last_read = time.monotonic()

    @contextmanager
    def reading(self):
        with self.lock:
            self.active += 1
            before = self.read_bytes
        try:
            yield
        finally:
            with self.lock:
                self.active -= 1
                # Cache hits and status-only polling need no idle grace period.
                if self.read_bytes != before:
                    self.last_read = time.monotonic()

    def idle(self):
        now = time.monotonic()
        with self.lock:
            if (self.active or self.read_bytes < 32 * 1024 * 1024
                    or now - self.last_read < 10 or now < self.next_release):
                return
            self.read_bytes = 0
            self.next_release = now + 60
        # No request or session lock is held while libc frees unused pages.
        # Keep live native state, drafts and all open history cursors intact.
        released = _release_free_pages()
        gateway_metrics.note(trim_attempts=1, trim_released=int(released),
                             trim_ms=round((time.monotonic() - now) * 1000))


history_memory = HistoryMemory()
