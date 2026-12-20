import unittest
from datetime import UTC, datetime, timedelta
from assistantd.legacy_store import Store


class Audit(unittest.TestCase):
    def setUp(self):
        self.store = Store(':memory:')
        self.addCleanup(self.store.db.close)
        self.now = datetime(2030, 1, 1, tzinfo=UTC)

    def test_schedule(self):
        key = self.store.command('add', dict(text='private', at='2030-01-01T03:01:00+03:00'), self.now)
        self.store.reconcile(self.now)
        self.assertIsNone(self.store.next_message())
        now = self.now + timedelta(minutes=1)
        self.store.reconcile(now)
        message = self.store.next_message()
        self.store.finish(message['id'], False)
        self.store.command('done', dict(id=key), now)
        with self.assertRaises(ValueError):
            self.store.command('cancel', dict(id=key), now)
        events = self.store.command('audit', {})
        self.assertEqual([e['event'] for e in events], ['done','dead','notified','add'])
        self.assertNotIn('private', str(events))

    def test_invalid(self):
        for params in ({}, {'at':'2031-01-01'}, {'at':'2029-10-10T10:00Z'},
                       {'at':'2031-10-10T10:00Z','after':'10m'}):
            with self.assertRaises(ValueError):
                self.store.command('add', dict(text='test', **params), self.now)
        self.assertEqual(self.store.command('audit', {}), [])
