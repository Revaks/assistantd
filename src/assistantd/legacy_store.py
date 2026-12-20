"""Reminder store of the pre-plan slice, with its own three-table schema.

daemon.py still runs on it; the plan's `store/` package is a separate, newer layout.
Both go away once daemon.py is rewritten (plan Task 14).
"""
import sqlite3
from datetime import UTC, datetime, timedelta
from .timeutil import duration, stamp


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS reminders(
                id INTEGER PRIMARY KEY, text TEXT NOT NULL, due TEXT NOT NULL,
                status TEXT DEFAULT 'pending', notified_at TEXT,
                snooze_count INTEGER DEFAULT 0, misfire INTEGER DEFAULT 0);
            CREATE INDEX IF NOT EXISTS schedule ON reminders(status,due);
            CREATE TABLE IF NOT EXISTS audit(
                id INTEGER PRIMARY KEY, occurred TEXT NOT NULL,
                event TEXT NOT NULL, reminder INTEGER NOT NULL);
            CREATE TABLE IF NOT EXISTS outbox(
                id INTEGER PRIMARY KEY AUTOINCREMENT, reminder INTEGER, generation INTEGER,
                status TEXT DEFAULT 'pending', UNIQUE(reminder,generation));
        ''')

    def record(self, event, key, now):
        self.db.execute('INSERT INTO audit(occurred,event,reminder) VALUES(?,?,?)',
                        (stamp(now), event, key))

    def command(self, method, params, now=None):
        now = now or datetime.now(UTC)
        sql = self.db.execute
        if method == 'audit':
            return [dict(row) for row in sql('SELECT * FROM audit ORDER BY id DESC LIMIT 100')]
        if method == 'list':
            return [dict(row) for row in sql('SELECT * FROM reminders ORDER BY due')]
        with self.db:
            if method == 'add':
                text = params['text']
                if not isinstance(text, str) or not 0 < len(text.strip()) <= 500 or '\0' in text:
                    raise ValueError('invalid reminder')
                if ('at' in params) == ('after' in params):
                    raise ValueError('expected at or after')
                if 'at' in params:
                    due = stamp(datetime.fromisoformat(params['at']))
                    if due <= stamp(now):
                        raise ValueError('expected future time')
                else:
                    due = stamp(now + duration(params['after']))
                key = sql('INSERT INTO reminders(text,due) VALUES(?,?)', (text.strip(), due)).lastrowid
                self.record(method, key, now)
                return key
            if method not in ('snooze', 'done', 'cancel'):
                raise ValueError('unknown method')
            key = params['id']
            if type(key) is not int:
                raise ValueError('expected numeric id')
            if method == 'snooze':
                changes = "due=?,status='pending',snooze_count=snooze_count+1,notified_at=NULL,misfire=0"
                value = stamp(now + duration(params['after']))
            else:
                changes = 'status=?'
                value = 'cancelled' if method == 'cancel' else 'done'
            updated = sql(f"UPDATE reminders SET {changes} WHERE id=? AND status IN ('pending','notified')", (value,key))
            if not updated.rowcount:
                raise ValueError('inactive reminder')
            sql("DELETE FROM outbox WHERE reminder=? AND status='pending'", (key,))
            self.record(method, key, now)
            return key

    def reconcile(self, now):
        sql = self.db.execute
        with self.db:
            rows = sql("SELECT * FROM reminders WHERE status='pending' AND due<=?", (stamp(now),)).fetchall()
            for row in rows:
                self.record('notified', row['id'], now)
                late = row['due'] < stamp(now - timedelta(seconds=60))
                sql("UPDATE reminders SET status='notified',notified_at=?,misfire=? WHERE id=?", (stamp(now),late,row['id']))
                sql('INSERT INTO outbox(reminder,generation) VALUES(?,?)', (row['id'],row['snooze_count']))

    def next_message(self):
        return self.db.execute("SELECT o.id,r.text,r.misfire FROM outbox o JOIN reminders r ON r.id=o.reminder WHERE o.status='pending' ORDER BY o.id LIMIT 1").fetchone()

    def finish(self, key, sent):
        with self.db:
            status = 'sent' if sent else 'dead'
            row = self.db.execute("UPDATE outbox SET status=? WHERE id=? AND status='pending' RETURNING reminder",
                                  (status, key)).fetchone()
            if row:
                self.record(status, row['reminder'], datetime.now(UTC))
