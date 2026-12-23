"""SQLite connection: owner-only files, WAL, nested transactions, up-to-date schema (spec §5.1, §6.1)."""

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from .migrations import UnsupportedSchemaError, apply_migrations

__all__ = ["Database", "UnsupportedSchemaError"]


class Database:
    def __init__(self, path: Path) -> None:
        self._path = Path(path)
        self._conn: sqlite3.Connection | None = None
        self._depth = 0

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("database is not open")
        return self._conn

    def open(self) -> None:
        """Connect, restrict the files to their owner, apply pending migrations."""
        if self._conn is not None:
            raise RuntimeError("database is already open")
        on_disk = self._path.name != ":memory:"
        if on_disk:
            if self._path.is_symlink():
                raise RuntimeError(f"{self._path} is a symbolic link")
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        conn = sqlite3.connect(self._path, check_same_thread=False, isolation_level=None)
        try:
            conn.row_factory = sqlite3.Row
            if on_disk:
                # Before WAL is switched on: SQLite gives -wal/-shm the database file's mode.
                os.chmod(self._path, 0o600)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            apply_migrations(conn)
        except BaseException:
            conn.close()
            raise
        self._conn = conn
        self._depth = 0

    def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            self._depth = 0
            conn.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Outermost call is BEGIN IMMEDIATE … COMMIT; nested calls are savepoints."""
        conn = self.conn
        level = self._depth
        conn.execute("BEGIN IMMEDIATE" if level == 0 else f"SAVEPOINT sp_{level}")
        self._depth = level + 1
        try:
            yield
        except BaseException:
            self._depth = level
            if level == 0:
                conn.execute("ROLLBACK")
            else:
                conn.execute(f"ROLLBACK TO SAVEPOINT sp_{level}")
                conn.execute(f"RELEASE SAVEPOINT sp_{level}")
            raise
        self._depth = level
        conn.execute("COMMIT" if level == 0 else f"RELEASE SAVEPOINT sp_{level}")
