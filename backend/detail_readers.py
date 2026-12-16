"""Bound background detail pages without tying the browser lifetime to a file transfer."""
from concurrent.futures import CancelledError, Future, wait
from contextlib import contextmanager, ExitStack
from queue import Empty, SimpleQueue
from threading import Lock, Thread
from time import monotonic

from .control import DownloadPaused
from .douyin_session import launch_douyin_browser
from .engine import DownloadError


@contextmanager
def _open_browser():
    # Playwright's sync connection, browser and contexts must stay on the same thread.
    from playwright.sync_api import sync_playwright
    with sync_playwright() as driver:
        browser = launch_douyin_browser(driver)
        try:
            yield browser
        finally:
            browser.close()


class DetailReaders:
    """Lazy, thread-affine readers. Only the browser process survives each job."""

    def __init__(self, limit=2, idle=20):
        if limit < 1 or idle <= 0:
            raise ValueError('invalid detail reader limits')
        self._limit = limit
        self._idle = idle
        self._jobs = SimpleQueue()
        self._threads = []
        self._lock = Lock()
        self._pending = {}
        self._closed = False

    def read(self, load, control):
        control.checkpoint()
        result = Future()
        with self._lock:
            if self._closed:
                raise RuntimeError('作品解析已关闭')
            if len(self._threads) < min(self._limit, len(self._pending) + 1):
                thread = Thread(target=self._worker, name='detail-reader', daemon=True)
                thread.start()
                self._threads.append(thread)
            self._pending[result] = control
            self._jobs.put((result, load, control))
        try:
            # Queued downloads can pause immediately. A running job must finish
            # closing its own context before its caller can touch staging files.
            while not result.done():
                wait((result,), timeout=.1)
                if control.event.is_set() and result.cancel():
                    control.checkpoint()
            return result.result()
        except CancelledError:
            control.checkpoint()
            raise
        finally:
            with self._lock:
                self._pending.pop(result, None)

    def _worker(self):
        stack = ExitStack()
        browser = None

        def release():
            nonlocal browser
            browser = None
            try:
                stack.close()
            except Exception:
                # A disconnected process must not break the next job.
                pass

        try:
            while True:
                try:
                    job = self._jobs.get(timeout=self._idle if browser is not None else None)
                except Empty:
                    release()
                    continue
                if job is None:
                    return
                result, load, control = job
                del job
                try:
                    if not result.set_running_or_notify_cancel():
                        continue
                    control.checkpoint()
                    if browser is None or not browser.is_connected():
                        release()
                        browser = stack.enter_context(_open_browser())
                    control.checkpoint()
                    result.set_result(load(browser))
                except (DownloadPaused, DownloadError) as exc:
                    # A cleanly closed page or a paused job does not poison
                    # the process. A broken connection is checked before use.
                    result.set_exception(exc)
                except BaseException as exc:
                    release()
                    result.set_exception(exc)
                finally:
                    del result, load, control
        finally:
            release()

    def close(self, timeout=2):
        with self._lock:
            if not self._closed:
                self._closed = True
                # Do not let a queued page start after shutdown if another
                # reader is still in a blocking navigation or browser startup.
                for result, control in self._pending.items():
                    if not result.done():
                        control.pause()
                        result.cancel()
                for _ in self._threads:
                    self._jobs.put(None)
        deadline = monotonic() + timeout
        for thread in self._threads:
            thread.join(timeout=max(0, deadline - monotonic()))
        return not any(thread.is_alive() for thread in self._threads)

