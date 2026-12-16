"""按任务移除：从列表里拿走若干任务，需要时把已经下载好的文件送进 Windows 回收站。

核对、占位、日志和断电恢复都沿用 CreatorRemoval，只有四点不同：
1. 逐条算成败。某个文件被占用、某个任务停不下来时，只留下那一条，其余照常移除。
2. 没下完的临时文件直接清掉，不进回收站；下载好的文件只进回收站，从不直接删除。
3. 移除没下完的任务时，如果它刚好下载完了，就留在“已下载”里，不动它的文件。
4. 不改博主的固定和隐藏状态。

顺序：点移除 → hold（先停住）→ 6 秒内可以 undo（接着下载）→ confirm（真正执行）。
"""
import asyncio
import hashlib
import re
import threading
import time

from .creator_removal import CreatorRemoval, RemovalChanged
from .history import HistoryBusyError
from .recycle import recycle_file
from .removal_journal import plain_under, task_identity
from .tasks import STATUS_ACTIVE

STOP_WAIT = 20          # 秒。等正在下载的停稳，超过就把它留在列表里


class _KeepPreferences:
    def get(self):
        return {'pinned_creators': []}

    def remove_creator(self, key, pins, stamp):
        return None


class TaskRemoval(CreatorRemoval):
    def __init__(self, manager, recycle=recycle_file):
        creators = manager.recover_removals          # 先建的 CreatorRemoval，它的恢复也要保留
        super().__init__(manager, _KeepPreferences(), self._dispose)
        self._recycle = recycle
        self.journal.folder = self.library.data / 'pending-task-removals'
        self._call = threading.local()               # 每次执行各记各的范围，互不覆盖
        manager.task_removal_notice = ''

        def recover():
            if creators:
                creators()
            self.recover_pending()
        manager.recover_removals = recover

    # ---- 三个入口，都在事件循环里调用 ----
    def hold(self, ids):
        """刚点移除：排队和下载中的先停住，只存一次盘。"""
        ids = set(ids)
        tasks = [t for t in self.manager.list_tasks() if t.id in ids]
        held = self.manager._stop_tasks(tasks, holding=True) if tasks else 0
        return dict(held=held)

    async def undo(self, ids):
        """撤销：刚才被停住的接着下载；还没停稳的等它停稳再继续。"""
        manager = self.manager
        mine = {tid: manager._removal_holds.pop(tid) for tid in set(ids) if tid in manager._removal_holds}
        if not mine:
            return dict(resumed=0)
        # Reserve before waiting so a later pause/remove always takes priority.
        manager._undo_pending.update(mine)
        try:
            await self._settle(mine, timeout=min(STOP_WAIT, 0.5))
        finally:
            resumed = manager._resume_undo(mine)
        pending = sum(manager._undo_pending.get(tid) is ticket for tid, ticket in mine.items())
        return dict(resumed=resumed, pending=pending) if pending else dict(resumed=resumed)

    async def confirm(self, ids, finished='keep'):
        """时间到，真正执行。finished 决定已经下载好的怎么办：
        keep 留着不动 / forget 只移除记录 / recycle 文件移到回收站。"""
        ids = frozenset(ids)
        self.hold(ids)                               # 前面那次没送到，或者中途点了“全部继续”
        for tid in ids:
            self.manager._cancel_undo(tid)
        await self._settle(ids)
        return await asyncio.to_thread(self.remove, ids, finished)

    # ---- 执行 ----
    def remove(self, ids, finished='keep'):
        manager = self.manager
        with manager._lock:
            if manager.history_pending:
                raise HistoryBusyError(manager.history_notice)
            live = {tid: manager._tasks[tid].status for tid in ids if tid in manager._tasks}
            moving = self._moving(live)
        done = {tid for tid, status in live.items() if status == 'done'} - moving if finished == 'keep' else set()
        rest = frozenset(live) - moving - done
        result = dict(ok=True, removed=0, recycled=0, kept=[])
        if rest:
            self._call.ids, self._call.recycle = rest, finished == 'recycle'
            key = 'tasks:' + hashlib.sha256('\n'.join(sorted(rest)).encode()).hexdigest()
            with manager._lock:
                if key in self._busy or key in self._pending:
                    raise HistoryBusyError('这些任务正在清理，请稍后再试')
            try:
                result = self.apply(None, key, self._plan(None, key)[0]['token'], True, True)
            except RemovalChanged as exc:
                raise RemovalChanged(str(exc).replace('该博主有', '有').replace('其他博主', '其他任务')) from exc
        if result.get('pending'):
            return dict(result, kept=sorted(moving | done))
        notes = [f'{len(group)} 项{text}' for group, text in (
            (result['kept'], '没有移除，文件可能正被其它程序使用'),
            (moving, '还没停下来，请稍后再移除'),
            (done, '刚好下载完，留在“已下载”里')) if group]
        result = dict(result, ok=not (result['kept'] or moving), kept=sorted({*result['kept'], *moving, *done}))
        if notes:
            result['message'] = '；'.join(notes)
        return result

    def _moving(self, ids):
        """还在动的：排队、下载、暂停途中、归档中。"""
        manager = self.manager
        with manager._lock:
            return {tid for tid in ids if tid in manager._tasks and (
                manager._tasks[tid].status in STATUS_ACTIVE or tid in manager._running or tid in manager._pending_completions)}

    async def _settle(self, ids, timeout=None):
        end = time.monotonic() + (STOP_WAIT if timeout is None else timeout)
        while self._moving(ids) and time.monotonic() < end:
            await asyncio.sleep(.1)

    # ---- 与博主清理不同的地方 ----
    def _members(self, platform, key, all_tasks, previews):
        return [t for t in all_tasks if t.id in self._call.ids], set()

    def _plan(self, platform, key):
        plan, chosen, files, folders, pins, previews = super()._plan(platform, key)
        if not self._call.recycle:                   # 不是“移到回收站”，下载好的文件一律不碰
            files = {path: entry for path, entry in files.items() if entry[2]}
        return plan, chosen, files, folders, pins, previews

    def _dispose(self, path):
        if plain_under(path, self.library.work):
            path.unlink()
        else:
            self._recycle(path)

    def _sweep(self, tid):
        """临时文件清完后，顺手收掉空文件夹；里面还有别的东西就原样留着。"""
        if not re.fullmatch(r'[0-9a-fA-F]{8}', tid):
            return
        folder = self.library.work / tid
        if not plain_under(folder, self.library.work) or not folder.is_dir():
            return
        for child in [*folder.glob('*.ranges'), folder]:
            try:
                child.rmdir()
            except OSError:
                pass

    def _finish(self, record):
        manager = self.manager
        self.journal.reconcile(record)
        record['sealed'] = True
        self.journal.save(record)
        stuck = {tid for item in record['files'] if item['state'] != 'recycled' for tid in item['owners']}
        recycled = sum(item['state'] == 'recycled' and not item['temporary'] for item in record['files'])
        with manager._lock:
            if manager.history_pending:
                raise HistoryBusyError(manager.history_notice)
            stuck |= {tid for tid, identity in record['tasks'].items()
                      if tid in manager._tasks and task_identity(manager._tasks[tid]) != identity}
            self.journal.reflect(record, manager._tasks)
            removed = {tid: manager._tasks.pop(tid) for tid in record['tasks']
                       if tid not in stuck and tid in manager._tasks}
            try:
                manager._save()
            except (OSError, ValueError):
                manager._tasks.update(removed)
                raise
        self.journal.write_indexes(manager, record)
        for tid in removed:
            self._sweep(tid)
        self.journal.clear(record)
        return dict(ok=not stuck, removed=len(removed), recycled=recycled, kept=sorted(stuck))

    def _update_notice(self):
        if self._unreadable:
            self.manager.task_removal_notice = '有移除记录暂时无法读取，请检查数据目录，软件将重试。'
        else:
            self.manager.task_removal_notice = '任务移除记录待同步，软件将自动重试。' if self._pending else ''
