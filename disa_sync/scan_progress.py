"""Read-only scan telemetry; cancellation never returns a partial plan."""
import threading
import time

class ScanCancelled(Exception):
    pass

class ScanProgress:
    def __init__(self, callback=None, cancel_event=None):
        self.callback = callback
        self.cancel_event = cancel_event
        self.started = time.monotonic()
        self.last = 0.0
        self.bytes = 0
        self.files_total = 0
        self.files_done = 0
        self._lock = threading.Lock()

    def check(self):
        if self.cancel_event is not None and self.cancel_event.is_set():
            raise ScanCancelled('비교가 중단되었습니다.')

    def add_bytes(self, count):
        with self._lock:
            self.bytes += count

    def begin_files(self, total):
        self.files_total, self.files_done = total, 0

    def file_done(self):
        self.files_done += 1

    def emit(self, phase, path='', done=0, total=0, speed=0, force=False):
        self.check()
        now = time.monotonic()
        if force and 'SHA-256' in phase and self.files_done and now-self.last < .12:
            return
        if self.callback and (force or now-self.last >= .12):
            self.last = now
            if self.files_total and 'SHA-256' in phase:
                path = f'[{self.files_done}/{self.files_total}개 완료] {path}'
            self.callback((phase, path, done, total, speed, self.bytes, now-self.started))
