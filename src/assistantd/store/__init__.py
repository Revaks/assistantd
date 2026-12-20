"""Store: SQLite connection, versioned migrations and typed repositories."""

from .db import Database, UnsupportedSchemaError

__all__ = ["Database", "UnsupportedSchemaError"]
