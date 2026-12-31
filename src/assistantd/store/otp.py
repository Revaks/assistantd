"""Server-side access codes. Call consume inside the update transaction."""
import hashlib
import secrets
from datetime import timedelta

from ..timeutil import format_utc

_ALPHABET = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'


def _hash(code):
    canonical = code.replace('-', '').upper()
    if len(canonical) != 16 or any(c not in _ALPHABET for c in canonical):
        return None
    return hashlib.sha256(canonical.encode('ascii')).hexdigest()


class OtpRepo:
    def __init__(self, db):
        self.db = db

    def generate(self, *, count, uses, ttl_seconds, label, now):
        if not (1 <= count <= 100 and 1 <= uses <= 10000 and 1 <= ttl_seconds <= 31536000 and len(label) <= 100):
            raise ValueError('invalid code parameters')
        result = []
        with self.db.transaction():
            for _ in range(count):
                raw = ''.join(secrets.choice(_ALPHABET) for _ in range(16))
                self.db.conn.execute('INSERT INTO otp_codes (code_hash,label,max_uses,ttl_seconds,created_at) VALUES (?,?,?,?,?)',
                                     (_hash(raw), label, uses, ttl_seconds, format_utc(now)))
                result.append('-'.join(raw[i:i+4] for i in range(0, 16, 4)))
        return result

    def consume(self, code, *, user_id, now):
        conn = self.db.conn
        stamp = format_utc(now)
        lock = conn.execute('SELECT locked_until FROM otp_locks WHERE user_id=?', (user_id,)).fetchone()
        if lock is not None and lock[0] > stamp:
            return False
        conn.execute('DELETE FROM otp_locks WHERE user_id=?', (user_id,))
        cutoff = format_utc(now - timedelta(minutes=10))
        conn.execute('DELETE FROM otp_failures WHERE failed_at <= ?', (cutoff,))
        if conn.execute('SELECT COUNT(*) FROM otp_failures WHERE user_id=?', (user_id,)).fetchone()[0] >= 5:
            return False
        digest = _hash(code)
        row = conn.execute('SELECT * FROM otp_codes WHERE code_hash=?', (digest,)).fetchone()
        if row is None or row['revoked_at'] or row['used_count'] >= row['max_uses'] or (row['expires_at'] and row['expires_at'] <= stamp):
            conn.execute('INSERT INTO otp_failures VALUES (?,?)', (user_id, stamp))
            if conn.execute('SELECT COUNT(*) FROM otp_failures WHERE user_id=?', (user_id,)).fetchone()[0] >= 5:
                conn.execute('INSERT OR REPLACE INTO otp_locks VALUES (?,?)', (user_id, format_utc(now + timedelta(minutes=10))))
            return False
        expires = row['expires_at'] or format_utc(now + timedelta(seconds=row['ttl_seconds']))
        conn.execute('UPDATE otp_codes SET used_count=used_count+1, first_used_at=COALESCE(first_used_at, ?), expires_at=? WHERE id=?', (stamp, expires, row['id']))
        return True

    def list(self, *, now):
        result = []
        for row in self.db.conn.execute('SELECT id,label,max_uses,used_count,created_at,first_used_at,expires_at,revoked_at FROM otp_codes ORDER BY id'):
            item = dict(row)
            item['status'] = ('revoked' if row['revoked_at'] else 'exhausted' if row['used_count'] >= row['max_uses'] else 'expired' if row['expires_at'] and row['expires_at'] <= format_utc(now) else 'active' if row['first_used_at'] else 'unused')
            result.append(item)
        return result

    def revoke(self, code_id, *, now):
        return self.db.conn.execute('UPDATE otp_codes SET revoked_at=? WHERE id=? AND revoked_at IS NULL', (format_utc(now), code_id)).rowcount == 1
