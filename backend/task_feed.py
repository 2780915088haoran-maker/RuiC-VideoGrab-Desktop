"""Incremental, per-manager publication of task snapshots."""
from __future__ import annotations

import json
import uuid
from collections.abc import MutableMapping


_compact = json.JSONEncoder(ensure_ascii=False, separators=(',', ':'))


class _Record:
    """One generation of a task on disk, never shared across mutations."""
    __slots__ = ('data',)

    def __init__(self):
        self.data = None


def encode_history(tasks):
    """Reuse unchanged rows, still commit a complete, backwards-readable file."""
    return b'{"tasks":[' + b','.join(task.history_json() for task in tasks) + b']}'


class WatchedRow:
    # Keep the observer out of vars(task), the API and persisted history.
    __slots__ = ('_dirty', '_record')

    def __new__(cls, *args, **kwargs):
        row = super().__new__(cls)
        object.__setattr__(row, '_dirty', None)
        object.__setattr__(row, '_record', None)
        return row

    def __setattr__(self, name, value):
        object.__setattr__(self, name, value)
        self._changed()

    def apply_snapshot(self, snapshot):
        vars(self).update(snapshot)
        self._changed()

    def _changed(self):
        if self._record is not None:
            object.__setattr__(self, '_record', None)
        if self._dirty is not None:
            self._dirty.add(self.id)

    def history_json(self):
        # Attach an empty slot *before* copying the fields. Progress arriving
        # during encoding detaches this generation, so even a late write to
        # the slot cannot make the next commit reuse stale bytes.
        record = self._record
        if record is None:
            record = _Record()
            object.__setattr__(self, '_record', record)
        if record.data is None:
            record.data = _compact.encode(self.to_dict()).encode('utf-8')
        return record.data


class TaskTable(MutableMapping):
    """The queue owns its rows. Register insertions, removal and rollback here."""

    def __init__(self, rows=None):
        self.dirty = set()
        self.reordered = True
        self.data = {}
        if rows:
            self.update(rows)

    def __iter__(self):
        return iter(self.data)

    def __len__(self):
        return len(self.data)

    def __getitem__(self, key):
        return self.data[key]

    def copy(self):
        # A shallow snapshot is not the owner of the rows it references.
        return self.data.copy()

    __copy__ = copy

    def __setitem__(self, key, task):
        previous = self.data.get(key)
        if previous is not None:
            object.__setattr__(previous, '_dirty', None)
        self.data[key] = task
        object.__setattr__(task, '_dirty', self.dirty)
        self.dirty.add(key)
        self.reordered = True

    def __delitem__(self, key):
        previous = self.data.pop(key)
        object.__setattr__(previous, '_dirty', None)
        self.dirty.add(key)
        self.reordered = True

    def values(self):
        return self.data.values()


class TaskFeed:
    """Published rows are immutable. Retain the latest change for a second window."""

    def __init__(self):
        self.source = None
        self.rows = {}
        self.rank = {}
        self.history = None
        self.undo = set()
        self.revision = self.parent = None
        self.patch = {}

    def read(self, table, history, undo, since):
        # Progress callbacks can run on a worker outside the manager lock.
        # Consume only the observed IDs before reading their latest fields.
        if not self.rows and table:
            table.dirty.clear()
            ordered = sorted(table.values(), key=lambda row: row.created_at, reverse=True)
            self.rows = {task.id: task.to_dict() for task in ordered}
            for key in undo:
                self.rows[key]['undo_pending'] = True
            self.rank = {key: i for i, key in enumerate(self.rows)}
            self.patch = {'changed': list(self.rows.values()), 'removed': [], 'order': list(self.rows)}
            self.history = history
            self.parent, self.revision = self.revision, uuid.uuid4().hex
        else:
            dirty = table.dirty.copy()
            table.dirty.difference_update(dirty)
            dirty.update(undo ^ self.undo)
            reorder = table.reordered
            if self.source is not table:
                dirty.update(table)
                dirty.update(self.rows)
                reorder = True
            if dirty or reorder or history != self.history:
                try:
                    self._publish(table, history, undo, dirty, reorder)
                except Exception:
                    # A failed publication must not swallow changes that were
                    # valid. A retry sees both this generation and new writes.
                    table.dirty.update(dirty)
                    raise
        self.source, self.undo = table, undo
        table.reordered = False
        if since == self.revision:
            return None
        if since and since == self.parent:
            result = self.patch.copy()
        else:
            result = {'tasks': list(self.rows.values())}
        notice, pending, creators = history
        result.update(revision=self.revision, history_notice=notice, creator_revision=creators)
        if pending:
            result['history_pending'] = True
        return result

    def _publish(self, table, history, undo, dirty, reorder):
        changed = {}
        removed = set()
        for key in dirty:
            task = table.get(key)
            prior = self.rows.get(key)
            if task is None:
                if prior is not None:
                    removed.add(key)
                continue
            row = vars(task)
            if key in undo:
                row = dict(row, undo_pending=True)
            if row != prior:
                changed[key] = row.copy()
                if prior is None or prior['created_at'] != row['created_at']:
                    reorder = True

        order = None
        if reorder:
            ordered = sorted(table.values(), key=lambda row: row.created_at, reverse=True)
            keys = [task.id for task in ordered]
            if keys != list(self.rows):
                order = keys
        if changed or order is not None or history != self.history:
            ranks = self.rank if order is None else {key: i for i, key in enumerate(order)}
            patch = {'changed': [changed[key] for key in sorted(changed, key=ranks.get)],
                     'removed': sorted(removed, key=self.rank.get)}
            if order is not None:
                patch['order'] = order
                self.rows = {key: changed[key] if key in changed else self.rows[key] for key in order}
                self.rank = ranks
            else:
                self.rows.update(changed)
            self.patch, self.history = patch, history
            self.parent, self.revision = self.revision, uuid.uuid4().hex
