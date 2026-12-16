import os
import threading
import time
from types import SimpleNamespace

import pytest

from backend import archive_watch
from backend.archive_watch import ArchiveWatch


class FakeNotifications:
    def __init__(self):
        self.closed = []
        self.opened = []
        self.rearmed = []
        self.state = archive_watch._WAIT_TIMEOUT
        self.can_rearm = True

    def open(self, path, *, subtree, mask):
        handle = 2 if subtree else 1
        self.opened.append(handle)
        return handle

    def poll(self, handle):
        return self.state if handle == 2 else archive_watch._WAIT_TIMEOUT

    def rearm(self, handle):
        self.rearmed.append(handle)
        self.state = archive_watch._WAIT_TIMEOUT
        return self.can_rearm

    def close(self, handle):
        self.closed.append(handle)


@pytest.fixture
def fake_watch(tmp_path, monkeypatch):
    api = FakeNotifications()
    watch = ArchiveWatch(tmp_path / 'downloads')
    watch._fallback = False
    monkeypatch.setattr(archive_watch, '_WindowsNotifications', lambda: api)
    monkeypatch.setattr(watch, '_directory_identity', lambda: (1, 1))
    yield watch, api
    watch.close()


def test_first_scan_rearm_force_and_close(fake_watch, monkeypatch):
    watch, api = fake_watch
    clock = SimpleNamespace(value=0.0)
    monkeypatch.setattr(archive_watch, 'time', SimpleNamespace(monotonic=lambda: clock.value))
    assert watch.need_scan()
    assert api.opened == [1, 2] and api.closed == [1]
    assert not watch.need_scan()
    clock.value = 59.9
    assert not watch.need_scan()
    clock.value = 60.0
    assert watch.need_scan()
    assert not watch.need_scan()
    api.state = archive_watch._WAIT_SIGNALED
    assert watch.need_scan()
    assert api.rearmed == [2]  # Ready for notices during the scan.
    api.state = archive_watch._WAIT_SIGNALED
    assert watch.need_scan()
    assert api.rearmed == [2, 2]
    assert not watch.need_scan()
    watch.invalidate()
    assert watch.need_scan()
    assert not watch.need_scan()
    watch.close()
    watch.close()
    assert api.closed == [1, 2] and watch.need_scan()


@pytest.mark.parametrize('failure', ['open', 'wait', 'rearm', 'identity', 'startup_move'])
def test_uncertainty_falls_back_to_every_scan_and_closes(fake_watch, monkeypatch, failure):
    watch, api = fake_watch
    if failure == 'open':
        open_notification = api.open

        def fail_root(*args, **kwargs):
            if kwargs['subtree']:
                raise OSError('subscription failed')
            return open_notification(*args, **kwargs)

        monkeypatch.setattr(api, 'open', fail_root)
    elif failure == 'startup_move':
        monkeypatch.setattr(api, 'poll', lambda _: archive_watch._WAIT_SIGNALED)
    else:
        assert watch.need_scan()
        assert not watch.need_scan()
        if failure == 'wait':
            api.state = 0xFFFFFFFF
        elif failure == 'rearm':
            api.state = archive_watch._WAIT_SIGNALED
            api.can_rearm = False
        else:
            monkeypatch.setattr(watch, '_directory_identity', lambda: (1, 2))
    assert watch.need_scan() and watch.need_scan()
    assert api.closed == ([1] if failure == 'open' else [1, 2])
    watch.close()
    assert api.closed == ([1] if failure == 'open' else [1, 2])
    assert api.opened == ([1] if failure == 'open' else [1, 2])


def test_close_during_subscription_is_nonblocking(fake_watch, monkeypatch):
    watch, api = fake_watch
    opening, finish = threading.Event(), threading.Event()
    open_notification = api.open

    def wait_on_open(*args, **kwargs):
        if kwargs['subtree']:
            opening.set()
            assert finish.wait(3)
        return open_notification(*args, **kwargs)

    monkeypatch.setattr(api, 'open', wait_on_open)
    results = []
    worker = threading.Thread(target=lambda: results.append(watch.need_scan()))
    worker.start()
    try:
        assert opening.wait(2)
        watch.close()
        assert worker.is_alive() and not api.closed
    finally:
        finish.set()
        worker.join(timeout=3)
    assert results == [True] and api.closed == [1, 2]


def test_invalidate_while_checking_preserves_the_next_scan(fake_watch, monkeypatch):
    watch, api = fake_watch
    assert watch.need_scan() and not watch.need_scan()
    poll = api.poll

    def trip_invalidation(handle):
        watch.invalidate()
        return poll(handle)

    with monkeypatch.context() as during:
        during.setattr(api, 'poll', trip_invalidation)
        assert not watch.need_scan()
    assert watch.need_scan() and not watch.need_scan()


def test_unsupported_platform_keeps_scanning(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_watch, 'os', SimpleNamespace(name='unsupported', path=os.path))
    with ArchiveWatch(tmp_path) as watch:
        assert watch.need_scan() and watch.need_scan()


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows drive paths')
def test_drive_not_known_local_never_opens_notification(tmp_path, monkeypatch):
    api = FakeNotifications()
    api.drive_type = lambda _anchor: 4  # DRIVE_REMOTE.
    monkeypatch.setattr(archive_watch, '_WindowsNotifications', lambda: api)
    with ArchiveWatch(tmp_path) as watch:
        assert watch.need_scan() and watch.need_scan()
        assert not api.opened


@pytest.mark.skipif(os.name != 'nt', reason='requires Windows filesystem notifications')
def test_real_local_writes_creates_renames_deletes_and_root_replacement(tmp_path):
    root = tmp_path / 'downloads'
    album = root / 'album'
    album.mkdir(parents=True)
    media = album / 'original.bin'
    destination = root / 'moved.bin'

    def wait_for_notice(watch):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if watch.need_scan():
                return
            time.sleep(.01)
        pytest.fail('directory notification did not arrive')

    def wait_for_quiet(watch):
        # A single write can emit a filename, size, and last-write notice.
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if not watch.need_scan():
                return
            time.sleep(.01)
        pytest.fail('directory notifications did not settle')

    with ArchiveWatch(root) as watch:
        assert watch.need_scan()  # Starts the subscription before the baseline scan.
        assert not watch.need_scan()  # Confirm a real local subscription, not fallback.
        media.write_bytes(b'original')
        wait_for_notice(watch)
        wait_for_quiet(watch)
        media.write_bytes(b'updated!')
        wait_for_notice(watch)
        wait_for_quiet(watch)
        media.rename(destination)
        wait_for_notice(watch)
        wait_for_quiet(watch)
        destination.unlink()
        wait_for_notice(watch)
        wait_for_quiet(watch)
        root.rename(tmp_path / 'previous-downloads')
        root.mkdir()
        assert watch.need_scan() and watch.need_scan()
        assert watch._handle is None


@pytest.mark.asyncio
async def test_maintenance_skips_quiet_files_but_retries_unreadable_files(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend import tasks as queue

    root = tmp_path / 'downloads'
    root.mkdir()
    path = root / 'sample.webm'
    path.write_bytes(b'local test media')
    manager = queue.TaskManager(None, persist_path=tmp_path / 'history.json', dest_root=root)
    item = queue.Task('123abc45', 'https://example.test/a', 'other', status='done',
                      file=str(path), size=path.stat().st_size)
    manager._tasks[item.id] = item
    watch = Mock()
    watch.need_scan.return_value = False
    checked = Mock(wraps=manager._check_archive_batch)
    monkeypatch.setattr(manager, '_check_archive_batch', checked)
    await manager._maintain_archive_files(watch, restoring=True)
    assert item.file_sha256 and checked.call_count == 1
    watch.need_scan.assert_not_called()
    await manager._maintain_archive_files(watch, restoring=False)
    assert checked.call_count == 1
    watch.need_scan.return_value = True
    with monkeypatch.context() as patch:
        patch.setattr(manager, '_inspect_file', Mock(side_effect=PermissionError('locked')))
        await manager._maintain_archive_files(watch, restoring=False)
    watch.invalidate.assert_called_once()
    assert item.status == 'done' and checked.call_count == 2
    path.unlink()
    await manager._maintain_archive_files(watch, restoring=False)
    assert item.status == 'error' and item.error_kind == 'missing_file'


@pytest.mark.asyncio
async def test_quiet_directory_does_not_skip_index_repair_or_watch_cleanup(tmp_path, monkeypatch):
    from unittest.mock import Mock
    from backend import tasks as queue

    root = tmp_path / 'downloads'
    root.mkdir()
    manager = queue.TaskManager(None, dest_root=root)
    watch = Mock()
    watch.need_scan.return_value = False
    monkeypatch.setattr(queue, 'ArchiveWatch', lambda path: watch)
    repairs = Mock(side_effect=manager.stop_maintenance)
    monkeypatch.setattr(manager, '_repair_pending_indexes', repairs)
    await manager.maintain_library()
    repairs.assert_called_once()
    watch.need_scan.assert_called_once()
    watch.close.assert_called_once()

