"""Windows desktop entry point. Runtime data lives next to the executable."""
from __future__ import annotations

import argparse
import ctypes
import json
import logging
from logging.handlers import RotatingFileHandler
import multiprocessing
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import threading
import time

from backend.preferences import initial_background
from backend.instance import acquire_instance_lock, restore_existing_window

APP_TITLE = "RuiC VideoGrab"
APP_VERSION = "1.8.20"
MIN_WINDOW_SIZE = (820, 620)


def resources() -> Path:
    return Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def configure_runtime(home: Path) -> None:
    home.mkdir(parents=True, exist_ok=True)
    os.environ["VIDEOGRAB_HOME"] = str(home)
    vendor = resources() / "vendor"
    browser = vendor / "chromium" / "chrome-headless-shell.exe"
    if browser.exists():
        os.environ["VIDEOGRAB_BROWSER"] = str(browser)
    else:
        # Development only: packaged builds always include Chromium.
        browsers = Path(os.environ.get("LOCALAPPDATA", "")) / "ms-playwright"
        for candidate in sorted(browsers.glob("chromium_headless_shell-*/chrome-headless-shell-win64/chrome-headless-shell.exe"), reverse=True):
            os.environ["VIDEOGRAB_BROWSER"] = str(candidate)
            break
    if (vendor / "ffmpeg" / "ffmpeg.exe").exists():
        os.environ["VIDEOGRAB_FFMPEG"] = str(vendor / "ffmpeg")
        os.environ["PATH"] = str(vendor / "ffmpeg") + os.pathsep + os.environ.get("PATH", "")
    if (vendor / "node.exe").exists():
        os.environ["VIDEOGRAB_NODE"] = str(vendor / "node.exe")
    log_dir = home / "logs"
    log_dir.mkdir(exist_ok=True)
    handler = RotatingFileHandler(log_dir / "desktop.log", maxBytes=2_000_000, backupCount=2, encoding="utf-8")
    logging.basicConfig(level=logging.INFO, handlers=[handler], format="%(asctime)s %(levelname)s %(name)s: %(message)s", force=True)
    # Range requests contain signed media URLs. Keep sanitized application
    # diagnostics without persisting every authenticated request URL.
    logging.getLogger('httpx').setLevel(logging.WARNING)
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(log_dir / "errors.log", "a", encoding="utf-8", buffering=1)


# Some Windows configurations allocate dynamic ports as low as 1024.
# An HTTP server can bind these, but the WebView can reject the navigation.
_RESTRICTED_PORTS = frozenset({
    1719, 1720, 1723, 2049, 3659, 4045, 4190, 5060, 5061, 6000, 6566,
    6665, 6666, 6667, 6668, 6669, 6679, 6697, 10080,
})


def _reserve_loopback():
    # Keep rejected ports bound until we have a different one. Never probe
    # another process, rely on a fixed port or release the selected socket.
    rejected = []
    try:
        for _ in range(len(_RESTRICTED_PORTS) + 1):
            candidate = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                candidate.bind(("127.0.0.1", 0))
                port = candidate.getsockname()[1]
                if port < 1024 or port in _RESTRICTED_PORTS:
                    rejected.append(candidate)
                    continue
                candidate.listen(128)
                return candidate
            except OSError:
                candidate.close()
                raise
        raise OSError("无法为桌面界面分配可用的本地端口")
    finally:
        for blocked in rejected:
            blocked.close()


class LocalServer:
    def __init__(self):
        # Reserve the loopback address before WebView2 starts. Only bundled UI
        # assets may be served before the API finishes startup and recovery.
        self.socket = _reserve_loopback()
        self.port = self.socket.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self.server = None
        self.site = None
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._serve, name='local-service', daemon=True)

    def _serve(self):
        try:
            self._run()
        except Exception:
            logging.exception("Could not start the local service")

    def _run(self):
        from backend.desktop_http import DesktopHTTP
        home = Path(os.environ.get('VIDEOGRAB_HOME', resources()))
        self.site = DesktopHTTP(self.port, home)
        # Read static resources while the server imports. Starting another
        # Python import here competes with both uvicorn and the native window.
        self.site.preload()
        import uvicorn
        config = uvicorn.Config(self.site.router, host="127.0.0.1", port=self.port, log_config=None,
                                access_log=False, loop="asyncio", http="h11", ws="none",
                                timeout_graceful_shutdown=3)
        self.server = uvicorn.Server(config)
        if not self._stop.is_set():
            self.server.run(sockets=[self.socket])

    def start(self, *, wait=True):
        self.thread.start()
        if wait:
            self.wait_ready()

    def wait_ready(self):
        deadline = time.monotonic() + 45
        opener = None
        while time.monotonic() < deadline:
            if self._stop.is_set():
                return False
            if not self.thread.is_alive():
                raise RuntimeError("本地下载服务启动失败，请查看 logs/desktop.log")
            if self.site is not None and self.site.error is not None:
                raise RuntimeError("本地下载服务启动失败，请查看 logs/desktop.log") from self.site.error
            if self.server is None or not self.server.started or self.site.api is None:
                self._stop.wait(.015)
                continue
            if opener is None:
                # A verification worker should not compete with the server and
                # window for cold imports or use the system's HTTP proxy.
                import urllib.request
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(self.url + "/api/health", timeout=1) as response:
                    if json.load(response).get("ok"):
                        return True
            except (OSError, ValueError):
                time.sleep(0.15)
        raise TimeoutError("本地服务启动超时")

    def stop(self):
        self._stop.set()
        if self.server is not None:
            self.server.should_exit = True
        self.thread.join(timeout=20)  # Allow cooperative pause and durable queue save.
        if self.thread.is_alive():
            from backend.main import live_rooms
            while self.thread.is_alive() and live_rooms.busy():
                self.thread.join(timeout=1)
        self.socket.close()


class DesktopBridge:
    def __init__(self, home: Path):
        self._home = home
        self._window = None
        self._native_dialog = None

    def get_info(self):
        return {"version": APP_VERSION, "downloads": str(self._home / "downloads"), "desktop": True}

    def set_title_bar_dark(self, dark: bool):
        """Keep the Windows non-client area in sync with the resolved WebView theme."""
        if self._window is None or self._window.native is None:
            return False
        handle = ctypes.c_void_p(self._window.native.Handle.ToInt64())
        enabled = ctypes.c_int(bool(dark))
        for attribute in (20, 19):
            result = ctypes.windll.dwmapi.DwmSetWindowAttribute(
                handle, attribute, ctypes.byref(enabled), ctypes.sizeof(enabled))
            if result == 0:
                return True
        return False

    def open_downloads(self):
        os.startfile(str(self._home / "downloads"))
        return {"ok": True}

    def save_file(self, task_id: str):
        from backend.library import file_digest
        from backend.main import resolve_task_file, tm
        try:
            source = Path(resolve_task_file(task_id))
            expected = tm.get(task_id).file_sha256 or file_digest(source)
            if self._native_dialog is not None:
                selected = self._native_dialog(self._home / "downloads", source.name)
            else:
                import webview
                selected = self._window.create_file_dialog(webview.FileDialog.SAVE,
                            directory=str(self._home / "downloads"), save_filename=source.name)
            if not selected:
                return {"ok": False, "cancelled": True}
            destination = Path(selected[0] if isinstance(selected, (list, tuple)) else selected)
            source = Path(resolve_task_file(task_id))
            if destination.exists() and source.samefile(destination):
                if (tm.get(task_id).file_sha256 or file_digest(source)) != expected:
                    raise OSError('原作品内容已改变，请重新下载后再另存')
            else:
                _export_copy(source, destination, expected)
            return {"ok": True, "path": str(destination)}
        except Exception as exc:
            logging.exception("Save file failed")
            return {"ok": False, "error": str(exc)}


def _export_copy(source: Path, destination: Path, expected: str):
    """Publish an export only after the complete original has been written."""
    temporary = None
    import hashlib
    checksum = hashlib.sha256()
    try:
        with source.open('rb') as incoming, tempfile.NamedTemporaryFile(
                dir=destination.parent, prefix='.ruic-', suffix='.tmp', delete=False) as output:
            temporary = Path(output.name)
            metadata = os.fstat(incoming.fileno())
            while chunk := incoming.read(1024 * 1024):
                output.write(chunk)
                checksum.update(chunk)
            if checksum.hexdigest() != expected:
                raise OSError('原作品内容已改变，请重新下载后再另存')
            output.flush()
            os.fsync(output.fileno())
        os.utime(temporary, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
        os.replace(temporary, destination)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run_diagnostics(home: Path):
    import urllib.request
    """Check the actual bundled components without accessing third-party accounts."""
    from playwright.sync_api import sync_playwright
    import yt_dlp
    import webview
    result = {"version": APP_VERSION, "yt_dlp": yt_dlp.version.__version__}
    ffmpeg = str(Path(os.environ.get("VIDEOGRAB_FFMPEG", "")) / "ffmpeg.exe")
    completed = subprocess.run([ffmpeg, "-version"], capture_output=True, text=True,
                               creationflags=subprocess.CREATE_NO_WINDOW, timeout=20)
    result["ffmpeg"] = completed.stdout.splitlines()[0]
    if completed.returncode:
        raise RuntimeError("FFmpeg self test failed")
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(headless=True, executable_path=os.environ.get("VIDEOGRAB_BROWSER"))
        page = browser.new_page()
        page.set_content("<title>RuiC Desktop</title><h1>运行正常</h1>")
        result["chromium"] = page.title() == "RuiC Desktop"
        browser.close()
    server = LocalServer()
    try:
        server.start()
        result["server"] = server.url
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(server.url) as response:
            result["frontend"] = "RuiC" in response.read().decode("utf-8")
    finally:
        server.stop()
    result["ok"] = result["chromium"] and result["frontend"]
    (home / "diagnostics.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--home", type=Path)
    parser.add_argument("--diagnose", action="store_true")
    parser.add_argument("--smoke-test", action="store_true")
    args = parser.parse_args()
    home = args.home or (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
                        else Path(__file__).resolve().parent / "work" / "desktop-dev")
    home = home.resolve()
    home.mkdir(parents=True, exist_ok=True)
    lock = acquire_instance_lock(home)
    if lock is None:
        if not restore_existing_window(home, APP_TITLE):
            ctypes.windll.user32.MessageBoxW(None, "软件正在启动或退出，请稍候再打开；如窗口已出现，可从任务栏切换。", APP_TITLE, 0x40)
        return
    # A secondary launch must not open/rotate the primary process's logs or
    # initialize services. Ownership lasts through worker/child shutdown.
    with lock:
        configure_runtime(home)
        if args.diagnose:
            run_diagnostics(home)
            return
        run_desktop(home, smoke_test=args.smoke_test)


class DesktopSession:
    """One service and one bridge, independent of the window implementation."""

    def __init__(self, home, smoke):
        from backend.graphics_cache import GraphicsCache
        self.home = home
        self.smoke = smoke
        self.server = LocalServer()
        self.bridge = DesktopBridge(home)
        self.graphics = GraphicsCache(home / "data")
        self.errors = []
        self.ready = threading.Event()
        self._lock = threading.Lock()
        self.icon = resources() / "assets" / "desktop.ico"
        self.background = initial_background(home / "data")

    def verify(self):
        # A failed controller may hand over to the compatibility window.
        # Only one thread may check readiness and publish the instance file.
        with self._lock:
            if self.ready.is_set():
                return not self.errors
            try:
                if not self.server.wait_ready():
                    return False
                import psutil
                runtime = self.home / "data/runtime.json"
                pending = runtime.with_suffix('.json.tmp')
                pending.write_text(json.dumps({"pid": os.getpid(), "url": self.server.url,
                    "process_started": psutil.Process().create_time()}), encoding="utf-8")
                os.replace(pending, runtime)
                return True
            except Exception as exc:
                self.errors.append(exc)
                return False
            finally:
                self.ready.set()

    def busy(self):
        if self.errors or self.server.site is None or self.server.site.api is None:
            return 0
        from backend.main import tm, scanner, live_rooms
        from backend.tasks import STATUS_ACTIVE
        if live_rooms.busy():
            return 2
        if any(t.status in STATUS_ACTIVE for t in tm.list_tasks()) or any(
                j.status in ("scanning", "cancelling") for j in list(scanner.jobs.values())):
            return 1
        return 0

    def record_smoke(self, value, restored, engine):
        value["graphics_cache_restored"] = restored
        value["window_engine"] = engine
        (self.home / "native-smoke.json").write_text(
            json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")

    def open(self):
        from backend.native_window import load_host
        host = load_host(resources())
        if host is not None:
            restored = self.graphics.start_session(fresh=True)
            status = host.run(profile=self.graphics.profile, url=self.server.url, title=APP_TITLE,
                              icon=self.icon, background=self.background, size=MIN_WINDOW_SIZE,
                              bridge=self.bridge, verify=self.verify, busy=self.busy, smoke=self.smoke)
            if self.errors:
                raise self.errors[0]
            if status == 0:
                if self.smoke:
                    if not host.result:
                        raise RuntimeError("未收到桌面自检结果")
                    self.record_smoke(host.result, restored, 'win32')
                return
            if host.loaded:
                raise RuntimeError(f"WebView2 窗口异常 0x{status & 0xffffffff:08x}")
            logging.warning("Native controller failed (0x%08x), using compatibility host", status & 0xffffffff)
            self.graphics.finish_cleanup()
            from backend.graphics_cache import GraphicsCache
            self.graphics = GraphicsCache(self.home / 'data')
        self.compatibility_window()
        if self.errors:
            raise self.errors[0]

    def compatibility_window(self):
        # Maintain the original pywebview path on machines where the native
        # adapter or its required WebView2 interfaces are not available.
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=1, thread_name_prefix='graphics-seed') as pool:
            seed = pool.submit(self.graphics.start_session)
            import webview
            restored = seed.result()
        window = webview.create_window(
            APP_TITLE, self.server.url, js_api=self.bridge, width=MIN_WINDOW_SIZE[0], height=MIN_WINDOW_SIZE[1],
            min_size=MIN_WINDOW_SIZE, background_color=self.background, text_select=True,
        )
        self.bridge._window = window
        webview.settings["ALLOW_DOWNLOADS"] = False

        def verify_startup():
            if not self.verify() and self.errors:
                window.destroy()

        def on_closing():
            busy = self.busy()
            if busy == 2:
                return window.create_confirmation_dialog("退出视频下载器", "退出会停止直播录制，保存已录片段并暂停下载。重新打开后将继续自动监控。确定退出吗？")
            if busy == 1:
                return window.create_confirmation_dialog("退出视频下载器", "退出会停止解析，并保存未完成的下载。下次打开可点击“继续全部”；能否断点续传取决于服务器支持。确定退出吗？")

        def after_load():
            self.graphics.attach()
            logging.info("Compatibility window loaded: %s", self.server.url)
            if self.smoke:
                if not self.ready.wait(50) or self.errors:
                    return
                try:
                    for _ in range(80):
                        value = window.evaluate_js("({title: document.title, input: !!document.querySelector('#input'), bridge: !!window.desktopReady, text: document.querySelector('#desktopStatus').textContent, theme: document.documentElement.dataset.theme, themeMode: document.documentElement.dataset.themeMode})")
                        if value.get("bridge"):
                            self.record_smoke(value, restored, 'pywebview')
                            break
                        time.sleep(0.25)
                finally:
                    window.destroy()

        window.events.closing += on_closing
        window.events.loaded += after_load
        try:
            webview.start(verify_startup, gui="edgechromium", debug=False, private_mode=True,
                          storage_path=str(self.graphics.profile), icon=str(self.icon))
        finally:
            self.graphics.detach()


def run_desktop(home: Path, smoke_test=False):
    session = DesktopSession(home, smoke_test)
    server = session.server
    server.start(wait=False)
    try:
        session.open()
    finally:
        server.stop()
        logging.info("Desktop closed")
        # Chromium/FFmpeg are owned by this app. Do not leave them running if a
        # user confirms closing during an active download.
        import psutil
        children = psutil.Process().children(recursive=True)
        for child in reversed(children):
            try:
                child.terminate()
            except psutil.Error:
                pass
        _, alive = psutil.wait_procs(children, timeout=2)
        for child in alive:
            try:
                child.kill()
            except psutil.Error:
                pass
        session.graphics.finish_cleanup()
        if server.thread.is_alive():
            logging.shutdown()
            os._exit(0)


if __name__ == "__main__":
    multiprocessing.freeze_support()
    try:
        main()
    except Exception as exc:
        logging.exception("Desktop startup failed")
        if "--diagnose" not in sys.argv and "--smoke-test" not in sys.argv:
            ctypes.windll.user32.MessageBoxW(None, f"启动失败：{exc}\n详细原因请查看软件目录 logs。", APP_TITLE, 0x10)
        sys.exit(1)
