"""Key/value metadata kept in the `meta` table (spec §6.2)."""

from .db import Database


class MetaRepo:
    def __init__(self, db: Database) -> None:
        self._db = db

    def get(self, key: str) -> str | None:
        row = self._db.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def set(self, key: str, value: str) -> None:
        self._db.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value))

    def delete(self, key: str) -> bool:
        cursor = self._db.conn.execute("DELETE FROM meta WHERE key = ?", (key,))
        return cursor.rowcount == 1
