"""Thread-safe rolling throughput; historical slow starts expire after five seconds."""
from collections import deque
import threading
import time


class Throughput:
    def __init__(self, callback, window=5.0, clock=None):
        self.callback = callback
        self.window = window
        self.clock = clock or time.monotonic
        self.lock = threading.Lock()
        self.transferred = 0
        self.samples = deque([(self.clock(), 0)])
        self.last_report = self.samples[0][0]

    def update(self, count, done, total, force=False):
        with self.lock:
            now = self.clock()
            self.transferred += count
            self.samples.append((now, self.transferred))
            while len(self.samples) > 2 and self.samples[1][0] <= now - self.window:
                self.samples.popleft()
            if not self.callback or (not force and now - self.last_report < .25):
                return
            then, previous = self.samples[0]
            rate = (self.transferred - previous) / max(now - then, .001)
            speed = (f'{rate / (1024 * 1024):.1f} MiB/s' if rate >= 1024 * 1024
                     else f'{rate / 1024:.0f} KiB/s')
            eta = max(0, total - done) / rate if total and rate > 0 else None
            self.callback(min(done / total * 100, 99.9) if total else None, speed, eta)
            self.last_report = now
