from datetime import datetime, timedelta, timezone

from assistantd.store.db import Database
from assistantd.store.otp import OtpRepo

NOW = datetime(2026, 12, 31, tzinfo=timezone.utc)


def test_code_lifecycle_and_hash_only(tmp_path):
    db = Database(tmp_path / 'state.db')
    db.open()
    otp = OtpRepo(db)
    code = otp.generate(count=1, uses=2, ttl_seconds=60, label='test', now=NOW)[0]
    assert code.replace('-', '') not in str([tuple(row) for row in db.conn.execute('SELECT * FROM otp_codes')])
    with db.transaction():
        assert otp.consume(code.lower(), user_id=1, now=NOW)
        assert otp.consume(code, user_id=1, now=NOW + timedelta(seconds=1))
        assert not otp.consume(code, user_id=1, now=NOW + timedelta(seconds=2))
    assert otp.list(now=NOW)[0]['status'] == 'exhausted'


def test_expiration_revocation_and_lockout(tmp_path):
    db = Database(tmp_path / 'state.db'); db.open()
    otp = OtpRepo(db)
    first, second = otp.generate(count=2, uses=30, ttl_seconds=60, label='', now=NOW)
    with db.transaction():
        assert otp.consume(first, user_id=1, now=NOW)
        assert not otp.consume(first, user_id=1, now=NOW + timedelta(seconds=60))
        for _ in range(4):
            assert not otp.consume('invalid', user_id=1, now=NOW + timedelta(seconds=60))
        assert not otp.consume(second, user_id=1, now=NOW + timedelta(seconds=61))
        assert otp.consume(second, user_id=1, now=NOW + timedelta(minutes=11))
        assert otp.revoke(otp.list(now=NOW)[1]['id'], now=NOW)
        assert not otp.consume(second, user_id=1, now=NOW + timedelta(minutes=12))

async def test_rpc_access_codes_are_exposed_only_to_unix_dispatcher(tmp_path):
    import json
    from assistantd.rpc import RpcDispatcher
    from assistantd.otp_rpc import register_otp
    db = Database(tmp_path / 'state.db'); db.open()
    unix, http = RpcDispatcher(), RpcDispatcher()
    register_otp(unix, db)
    request = json.dumps({'jsonrpc':'2.0','id':1,'method':'otp.generate','params':{}})
    generated = json.loads(await unix.handle_line(request))
    assert len(generated['result']['codes']) == 1
    denied = json.loads(await http.handle_line(request))
    assert denied['error']['code'] == -32601

def test_fifth_failure_locks_for_full_ten_minutes(tmp_path):
    db = Database(tmp_path / 'state.db'); db.open(); otp = OtpRepo(db)
    code = otp.generate(count=1, uses=30, ttl_seconds=60, label='', now=NOW)[0]
    with db.transaction():
        for minute in (0, 1, 2, 3, 9):
            assert not otp.consume('invalid', user_id=1, now=NOW + timedelta(minutes=minute))
        assert not otp.consume(code, user_id=1, now=NOW + timedelta(minutes=11))
        assert otp.consume(code, user_id=1, now=NOW + timedelta(minutes=19))

def test_existing_version_one_database_is_migrated_without_data_loss(tmp_path):
    import sqlite3
    from assistantd.store.migrations import MIGRATIONS, apply_migrations
    path = tmp_path / 'old.db'
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute('CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)')
    for statement in MIGRATIONS[0].statements:
        conn.execute(statement)
    conn.execute("INSERT INTO schema_migrations VALUES (1, '2026-01-01T00:00:00.000Z')")
    conn.execute("INSERT INTO meta (key,value) VALUES ('preserved','yes')")
    apply_migrations(conn)
    assert conn.execute("SELECT value FROM meta WHERE key='preserved'").fetchone()[0] == 'yes'
    assert conn.execute('SELECT MAX(version) FROM schema_migrations').fetchone()[0] == 2
    assert conn.execute('SELECT COUNT(*) FROM otp_codes').fetchone()[0] == 0

def test_concurrent_redemptions_cannot_exceed_limit(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    path = tmp_path / 'state.db'
    db = Database(path); db.open()
    code = OtpRepo(db).generate(count=1, uses=1, ttl_seconds=60, label='', now=NOW)[0]
    def redeem(user_id):
        other = Database(path); other.open()
        try:
            with other.transaction():
                return OtpRepo(other).consume(code, user_id=user_id, now=NOW)
        finally:
            other.close()
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(redeem, range(8)))
    assert sum(results) == 1
    assert OtpRepo(db).list(now=NOW)[0]['used_count'] == 1
