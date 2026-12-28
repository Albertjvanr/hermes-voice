"""Durable, local-only publication of approved work; no task execution or log ingestion."""
from __future__ import annotations

import argparse
import os
import re
import sqlite3
import time
import uuid
from contextlib import closing, contextmanager

from .accounts import owner_scope
from .config import Config
from .security import PROFILE_RE

# Stable keys, reviewed UI text only. Never persist a command, prompt or worker payload.
# The final flag means all milestones are known, not an estimate of remaining time.
CATALOG = {
    'progress': ('Voice progress indicators', ('Mobile prototype', 'Connect task updates',
                 'Connect both calls', 'Mobile verification', 'Regression checks'), True),
    'transcript': ('Voice transcript formatting', ('Format replies', 'Clean up speech',
                   'Verify Quick and full calls'), True),
    'verification': ('Voice regression suite', ('Run tests', 'Review results'), False),
}
STALE_SECONDS = 900
STATES = ('running', 'needs_attention', 'completed', 'failed')
FINAL = ('completed', 'failed')
SCHEMA = '''CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, profile TEXT NOT NULL,
    kind TEXT NOT NULL, state TEXT NOT NULL, done INTEGER NOT NULL,
    started INTEGER NOT NULL, updated INTEGER NOT NULL)'''


class TaskFeed:
    def __init__(self, cfg: Config, profile: str, *, clock=time.time):
        if not isinstance(profile, str) or not PROFILE_RE.fullmatch(profile):
            raise ValueError('invalid profile')
        self.profile, self.clock = profile, clock
        self.owner = owner_scope(cfg.state_dir)
        self.path = cfg.state_dir / 'tasks.db'

    @contextmanager
    def _write(self):
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute(SCHEMA)
            yield db

    def start(self, kind, *, started=None):
        now = int(self.clock())
        started = now if started is None else started
        if not isinstance(kind, str) or kind not in CATALOG or type(started) is not int or not 0 < started <= now:
            raise ValueError('invalid registration')
        key = uuid.uuid4().hex
        with self._write() as db:
            db.execute('INSERT INTO tasks VALUES (?,?,?,?,?,?,?,?)',
                       (key, self.owner, self.profile, kind, 'running', 0, started, now))
        return key

    def update(self, key, *, state='running', done=None):
        if state not in STATES or not isinstance(key, str) or not re.fullmatch('[0-9a-f]{32}', key):
            raise ValueError('invalid update')
        with self._write() as db:
            scope = (self.owner, self.profile, key)
            row = db.execute('SELECT kind,state,done,updated FROM tasks WHERE owner=? AND profile=? AND id=?', scope).fetchone()
            if (not row or row[0] not in CATALOG or row[1] not in STATES or row[1] in FINAL
                    or type(row[2]) is not int or type(row[3]) is not int):
                raise ValueError('not an open task')
            count = len(CATALOG[row[0]][1])
            if done is None:
                done = count if state == 'completed' else row[2]
            if type(done) is not int or not 0 <= row[2] <= done <= count or (done == count) != (state == 'completed'):
                raise ValueError('invalid milestone')
            db.execute('UPDATE tasks SET state=?, done=?, updated=? WHERE owner=? AND profile=? AND id=?',
                       (state, done, max(row[3], int(self.clock())), *scope))
            if state in FINAL:
                db.execute('''DELETE FROM tasks WHERE id IN (SELECT id FROM tasks WHERE owner=? AND profile=?
                              AND state IN ('completed','failed') ORDER BY updated DESC,rowid DESC LIMIT -1 OFFSET 12)''',
                           (self.owner, self.profile))

    @contextmanager
    def track(self, kind):
        """Wrap independent work. Never include the exception or other run output in the feed."""
        key = self.start(kind)
        try:
            yield key
        except BaseException:
            self.update(key, state='failed')
            raise
        else:
            self.update(key, state='completed')

    def list(self):
        if self.path.is_symlink():
            raise ValueError('invalid task store')
        if not self.path.exists():
            return []
        now = int(self.clock())
        with closing(sqlite3.connect(self.path.absolute().as_uri()+'?mode=ro', uri=True, timeout=.5)) as db:
            rows = db.execute('''SELECT id,kind,state,done,started,updated FROM tasks WHERE owner=? AND profile=?
                                 ORDER BY state IN ('completed','failed'), updated DESC, rowid DESC LIMIT 24''',
                              (self.owner, self.profile)).fetchall()
        result = []
        for key, kind, state, done, started, updated in rows:
            if (kind not in CATALOG or state not in STATES or not isinstance(key, str)
                    or not re.fullmatch('[0-9a-f]{32}', key)
                    or any(type(n) is not int for n in (done, started, updated)) or not 0 < started <= updated):
                continue
            title, steps, measured = CATALOG[kind]
            if not 0 <= done <= len(steps) or (done == len(steps)) != (state == 'completed'):
                continue
            if state == 'running' and now - updated >= STALE_SECONDS:
                state = 'stale'
            result.append(dict(id=key, title=title, steps=steps, done=done, state=state,
                               started=started, updated=updated, percent=100 * done // len(steps) if measured else None))
        return result


def main():
    parser = argparse.ArgumentParser(description='Report milestones from a trusted local worker')
    parser.add_argument('profile')
    cmds = parser.add_subparsers(dest='action', required=True)
    start = cmds.add_parser('start')
    start.add_argument('kind', choices=CATALOG)
    event = cmds.add_parser('update')
    event.add_argument('id')
    event.add_argument('state', choices=STATES)
    event.add_argument('--done', type=int)
    args = parser.parse_args()
    try:
        feed = TaskFeed(Config.from_env(), args.profile)
        if args.action == 'start':
            print(feed.start(args.kind))
        else:
            feed.update(args.id, state=args.state, done=args.done)
    except (ValueError, OSError, sqlite3.Error):
        parser.exit(1, 'Task event rejected or store unavailable.\n')


if __name__ == '__main__':
    main()
