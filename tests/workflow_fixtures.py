"""Avoid physical flushes in disposable workflow databases only."""
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import patch

from doubao_client_mcp import runtime


def disposable_db(root):
    directory = Path(root).resolve()

    def connect(path, **options):
        if directory not in Path(path).resolve().parents:
            raise AssertionError("unexpected database location")
        db = sqlite3.connect(path, **options)
        db.execute("PRAGMA journal_mode=MEMORY")
        db.execute("PRAGMA synchronous=OFF")
        return db

    return patch.object(runtime, "sqlite3", SimpleNamespace(connect=connect, Row=sqlite3.Row))
