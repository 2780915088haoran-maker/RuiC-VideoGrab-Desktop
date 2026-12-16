from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, ExitStack
from threading import Barrier, Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from backend import detail_readers, douyin
from backend.control import DownloadControl, DownloadPaused
from backend.detail_readers import DetailReaders
from backend.douyin_session import cache_aweme, douyin_context
from backend.engine import EngineConfig, build_engine


@pytest.fixture
def browsers(monkeypatch):
    opened = []

    @contextmanager
    def open_browser():
        b = SimpleNamespace(owner=get_ident(), closed=Event(), connected=True)
        b.is_connected = lambda: b.connected
        opened.append(b)
        try:
            yield b
        finally:
            assert b.owner == get_ident()
            b.closed.set()

    monkeypatch.setattr(detail_readers, '_open_browser', open_browser)
    return opened


def test_sequential_jobs_reuse_browser_until_disconnect_idle_or_shutdown(browsers):
    pool = DetailReaders(idle=.25)
    control = DownloadControl()

    def read(b):
        assert b.owner == get_ident() != caller
        return browsers.index(b)

    caller = get_ident()
    try:
        assert not browsers
        assert pool.read(read, control) == pool.read(read, control) == 0
        browsers[0].connected = False
        assert pool.read(read, control) == 1
        assert browsers[0].closed.is_set()
        assert browsers[1].closed.wait(3)
        assert pool.read(read, control) == 2
    finally:
        pool.close()
        pool.close()
    assert browsers[-1].closed.is_set()
    with pytest.raises(RuntimeError, match='关闭'):
        pool.read(read, control)


def test_concurrent_reads_are_bounded_and_keep_worker_affinity(browsers):
    pool = DetailReaders(limit=2)
    barrier = Barrier(2, timeout=5)

    def read(b):
        assert b.owner == get_ident()
        barrier.wait()
        return b.owner

    try:
        with ThreadPoolExecutor(4) as executor:
            items = [executor.submit(pool.read, read, DownloadControl()) for _ in range(8)]
            assert len({f.result(timeout=10) for f in items}) == 2
    finally:
        pool.close()
    assert len(browsers) == 2 and all(b.closed.is_set() for b in browsers)


def test_waiting_download_pauses_without_opening_a_page(browsers):
    pool = DetailReaders(limit=1)
    busy, release, checked = Event(), Event(), Event()
    class WaitingControl(DownloadControl):
        def checkpoint(self):
            checked.set()
            super().checkpoint()

    waiting = WaitingControl()
    never = Mock()

    def hold(b):
        busy.set()
        assert release.wait(5)

    try:
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(pool.read, hold, DownloadControl())
            try:
                assert busy.wait(2)
                second = executor.submit(pool.read, never, waiting)
                assert checked.wait(2)
                waiting.pause()
                with pytest.raises(DownloadPaused):
                    second.result(timeout=2)
            finally:
                release.set()
            first.result(timeout=2)
        assert pool.read(lambda b: 42, DownloadControl()) == 42
        never.assert_not_called()
    finally:
        pool.close()


def test_broken_job_retires_browser_and_does_not_retry_itself(browsers):
    pool = DetailReaders()
    fail = Mock(side_effect=RuntimeError('page closed'))
    try:
        with pytest.raises(RuntimeError, match='page closed'):
            pool.read(fail, DownloadControl())
        assert browsers[0].closed.is_set() and fail.call_count == 1
        assert pool.read(lambda b: b is browsers[1], DownloadControl())
    finally:
        pool.close()


def test_borrowing_a_browser_always_opens_and_closes_a_fresh_context(tmp_path):
    browser = Mock()
    first, second = Mock(), Mock()
    browser.new_context.side_effect = [first, second]
    config = EngineConfig(data_dir=str(tmp_path))
    for expected in [first, second]:
        with douyin_context(None, config, browser=browser, persist=False) as ctx:
            assert ctx is expected
        expected.close.assert_called_once()
    browser.close.assert_not_called()


def test_cache_interactive_and_retained_scans_bypass_pool(tmp_path, monkeypatch):
    from playwright import sync_api

    config = EngineConfig(data_dir=str(tmp_path))
    vid = '7800000000000000001'
    url = 'https://www.douyin.com/video/' + vid
    pool = Mock()
    engine = build_engine(url, config, detail_readers=pool)
    control = DownloadControl()
    page = Mock()

    def receive(*args, **kwargs):
        page.on.call_args.args[1](SimpleNamespace(
            url='/aweme/v1/web/aweme/detail/', json=lambda: {'aweme_detail': {'aweme_id': vid}}))

    @contextmanager
    def open_context(*args, **kwargs):
        assert kwargs['browser'] is None
        yield SimpleNamespace(new_page=lambda: page)

    page.goto.side_effect = receive
    monkeypatch.setattr(sync_api, 'sync_playwright', ExitStack)
    monkeypatch.setattr(douyin, 'douyin_context', open_context)
    with ExitStack() as cleanup:
        assert engine._fetch_aweme(url, control=control, cleanup=cleanup)['aweme_id'] == vid
    assert engine._fetch_aweme(url, interactive=True, control=control)['aweme_id'] == vid
    cache_aweme(config, {'aweme_id': vid, 'desc': 'cached'})
    assert engine._fetch_aweme(url, control=control)['desc'] == 'cached'
    pool.read.assert_not_called()
    assert page.goto.call_count == 2
    pool.read.return_value = {'aweme_id': '7800000000000000002'}
    assert engine._fetch_aweme(url[:-1] + '2', control=control) == pool.read.return_value
    pool.read.assert_called_once()



def test_shutdown_cancels_waiters_and_reports_a_blocked_owner(browsers):
    pool = DetailReaders(limit=1)
    running, queued, release = Event(), Event(), Event()
    control = DownloadControl()
    unused = Mock()
    def hold(b):
        running.set()
        assert release.wait(5)
        control.checkpoint()

    # Observe the second call after it has started waiting on its future.
    from backend.detail_readers import wait
    from unittest.mock import patch
    def inspect_wait(futures, **kwargs):
        if not futures[0].running():
            queued.set()
        return wait(futures, **kwargs)

    try:
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(pool.read, hold, control)
            try:
                assert running.wait(2)
                with patch('backend.detail_readers.wait', side_effect=inspect_wait):
                    second = executor.submit(pool.read, unused, DownloadControl())
                    assert queued.wait(2)
                    assert not pool.close(timeout=.01)
                    with pytest.raises(DownloadPaused):
                        second.result(timeout=2)
            finally:
                release.set()
            with pytest.raises(DownloadPaused):
                first.result(timeout=2)
    finally:
        assert pool.close()
    unused.assert_not_called()
    assert len(browsers) == 1 and browsers[0].closed.is_set()
