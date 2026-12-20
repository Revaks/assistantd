import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from assistantd.legacy_store import Store
from assistantd.timeutil import stamp, duration


class Core(unittest.TestCase):
    def test_time(self):
        self.assertEqual(duration('0s'), timedelta())
        self.assertEqual(duration('1d'), timedelta(hours=24))
        for bad in ['-1s','1.2m','2x','12']:
            with self.assertRaises(ValueError):
                duration(bad)
        with self.assertRaises(ValueError):
            stamp(datetime(2026,1,1))

    def test_restart(self):
        now = datetime.now(UTC)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)/'state.db'
            db = Store(path)
            key = db.command('add',dict(text='Tea',after='1m'),now)
            db.reconcile(now+timedelta(seconds=120))
            self.assertFalse(db.next_message()['misfire'])
            db.db.close()
            db = Store(path)
            db.reconcile(now+timedelta(seconds=121))
            self.assertEqual(db.db.execute('select count(*) from outbox').fetchone()[0],1)
            db.command('snooze',dict(id=key,after='5s'),now)
            self.assertIsNone(db.next_message())
            db.reconcile(now+timedelta(seconds=66))
            self.assertTrue(db.next_message()['misfire'])
            db.finish(db.next_message()['id'],False)
            db.command('done',dict(id=key))
            self.assertEqual(db.command('list',{})[0]['status'],'done')
            self.assertIsNone(db.next_message())
            db.db.close()
