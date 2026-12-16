"""Optional MP4 preparation while a long TS recording is still being written."""
import contextlib
import os
from pathlib import Path
import subprocess
import threading

from .engine import DownloadError
from .media_validation import validate_video

# Avoid extra processes for short clips and headroom pressure on a full disk.
START_BYTES = 128 * 1024**2
FREE_RESERVE = 1024**3
INDEX_BYTES = 8 * 1024**2
_SLOTS = threading.BoundedSemaphore(2)


class LiveRemux:
    """Follow an app-owned TS without blocking its writer. The TS stays authoritative."""

    def __init__(self, source: Path):
        self.source = source
        self.output = source.with_suffix('.mp4')
        self._done = threading.Event()
        self._attempted = False
        self._proc = None
        self._thread = None
        self._expected = None
        self._complete = False

    def observe(self, ffmpeg, size, free):
        if self._proc is not None:
            if free < FREE_RESERVE or self._proc.poll() is not None:
                self.close()
            return
        if self._attempted or size < START_BYTES:
            return
        self._attempted = True
        if free < FREE_RESERVE + size:
            return
        try:
            if self.output.exists() or self.output.is_symlink():
                return
        except OSError:
            return
        if not _SLOTS.acquire(blocking=False):
            return
        try:
            # Only pass local transport-stream bytes to this second process.
            # Signal EOF after the capture process closes its output.
            cmd = [ffmpeg, '-nostdin', '-n', '-v', 'error', '-xerror',
                   '-protocol_whitelist', 'pipe', '-f', 'mpegts', '-i', 'pipe:0',
                   '-map', '0:v:0', '-map', '0:a:0?', '-c', 'copy',
                   '-moov_size', str(INDEX_BYTES), str(self.output)]
            self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                          stderr=subprocess.DEVNULL,
                                          creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
            thread = threading.Thread(target=self._copy, name='live-remux', daemon=True)
            thread.start()
            self._thread = thread
        except (OSError, RuntimeError):
            if self._proc is None:
                _SLOTS.release()
            else:
                self.close()

    def _copy(self):
        try:
            with self._proc.stdin as pipe, self.source.open('rb') as source:
                while True:
                    # Check the stop signal before reading. An EOF just before
                    # the last TS write must never be treated as the final EOF.
                    final = self._done.is_set()
                    if final and self._expected is None:
                        return
                    block = source.read(512 * 1024)
                    if block:
                        pipe.write(block)
                    elif final:
                        break
                    else:
                        self._done.wait(.25)
                copied = source.tell()
                if not os.path.samestat(os.fstat(source.fileno()), self.source.stat()):
                    return
            self._complete = copied == self._expected
        except (OSError, ValueError):
            pass  # The normal, file-based remux still has the full TS.

    def close(self, expected=None):
        """Return a validated MP4 only after a complete, successful pipe transfer."""
        proc = self._proc
        if proc is None:
            return None
        keep = False
        try:
            self._expected = expected
            self._done.set()
            if expected and proc.wait(timeout=12) == 0:
                self._thread.join(1)
                if self._complete and self.source.stat().st_size == expected:
                    validate_video(self.output)
                    keep = True
                    return self.output
        except (OSError, ValueError, subprocess.SubprocessError, DownloadError):
            pass
        finally:
            try:
                if proc.poll() is None:
                    with contextlib.suppress(OSError):
                        proc.kill()
                    proc.wait()
                if self._thread is not None:
                    self._thread.join()
                else:
                    with contextlib.suppress(OSError):
                        proc.stdin.close()
                if not keep:
                    with contextlib.suppress(OSError):
                        self.output.unlink(missing_ok=True)
            finally:
                self._proc = None
                _SLOTS.release()
