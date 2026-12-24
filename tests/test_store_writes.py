"""Closing the store must not rewrite it.

Each `close()` of a DuckDB file checkpoints, and that rewrites the small tables
whole: `blq exec -- true` stored about 5 KB and wrote 6.9 MB. The rows stay safe
in the WAL file, and DuckDB folds them in at `wal_autocheckpoint`.
"""

import hashlib
from pathlib import Path

from blq.bird import BirdStore


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _add_row(lq_dir: Path, key: str) -> None:
    with BirdStore.open(lq_dir) as store:
        store._conn.execute("INSERT INTO blq_metadata (key, value) VALUES (?, 'v')", [key])


def test_close_leaves_database_file_alone_and_rows_in_wal(tmp_path):
    lq_dir = tmp_path / ".bird"
    lq_dir.mkdir()
    BirdStore.open(lq_dir).close()
    db = lq_dir / "blq.duckdb"
    before = _digest(db)

    _add_row(lq_dir, "k1")

    assert _digest(db) == before, "close() rewrote blq.duckdb"
    assert (lq_dir / "blq.duckdb.wal").stat().st_size > 0


def test_rows_in_wal_are_visible_to_next_open(tmp_path):
    lq_dir = tmp_path / ".bird"
    lq_dir.mkdir()
    BirdStore.open(lq_dir).close()
    _add_row(lq_dir, "k1")
    _add_row(lq_dir, "k2")

    with BirdStore.open(lq_dir, read_only=True) as store:
        keys = {r[0] for r in store._conn.execute("SELECT key FROM blq_metadata").fetchall()}
    assert {"k1", "k2"} <= keys


def _store_with_wal(tmp_path) -> Path:
    lq_dir = tmp_path / ".bird"
    lq_dir.mkdir()
    BirdStore.open(lq_dir).close()
    _add_row(lq_dir, "k1")
    assert (lq_dir / "blq.duckdb.wal").exists()
    return lq_dir


def test_clean_schema_removes_the_wal_with_the_store(tmp_path):
    """A WAL left beside a new store would be replayed into it."""
    from blq.commands.clean_cmd import _clean_schema

    lq_dir = _store_with_wal(tmp_path)
    _clean_schema(lq_dir, confirm=True)

    assert not (lq_dir / "blq.duckdb").exists()
    assert not (lq_dir / "blq.duckdb.wal").exists()
