"""write_events stores the same rows as before, in one all-or-nothing statement."""

from __future__ import annotations

import uuid

import duckdb
import pytest

from blq.bird import BirdStore, InvocationRecord

COLUMNS = (
    "event_index, client_id, hostname, event_type, severity, ref_file, ref_line, "
    "ref_column, message, code, rule, tool_name, category, test_name, fingerprint, "
    "log_line_start, log_line_end, log_content, context, metadata::VARCHAR, format_used"
)


@pytest.fixture
def store(tmp_path):
    lq_dir = tmp_path / ".bird"
    (lq_dir / "blobs" / "content").mkdir(parents=True)
    s = BirdStore.open(lq_dir)
    yield s
    s.close()


@pytest.fixture
def inv(store):
    record = InvocationRecord(
        id=str(uuid.uuid4()), session_id="t", cmd="make", cwd="/tmp", exit_code=1, client_id="c"
    )
    store.write_invocation(record)
    return record.id


def _rows(store):
    return store._conn.execute(f"SELECT {COLUMNS} FROM events ORDER BY event_index").fetchall()


def test_rows_are_stored_as_given(store, inv):
    events = [
        {
            "event_id": 7,
            "event_type": "diagnostic",
            "severity": "error",
            "ref_file": "a.c",
            "ref_line": 3,
            "ref_column": 4,
            "message": "m",
            "error_code": "E1",
            "rule": "r",
            "tool_name": "gcc",
            "category": "cat",
            "test_name": "t1",
            "fingerprint": "fp",
            "log_line_start": 1,
            "log_line_end": 2,
            "log_content": "raw",
            "context": "ctx",
            "metadata": {"k": [1, 2]},
        },
        {},  # nothing but defaults: every optional column is NULL
        {"message": "naïve – 日本語 🚀", "code": "C2", "metadata": {}},  # unicode; empty = NULL
        {"event_id": 1, "metadata": None, "ref_line": None},
    ]

    assert store.write_events(inv, events, client_id="c", format_used="gcc", hostname="h") == 4

    assert _rows(store) == [
        (
            1,
            "c",
            "h",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "gcc",
        ),
        (
            1,
            "c",
            "h",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "gcc",
        ),
        (
            2,
            "c",
            "h",
            None,
            None,
            None,
            None,
            None,
            "naïve – 日本語 🚀",
            "C2",
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            None,
            "gcc",
        ),
        (
            7,
            "c",
            "h",
            "diagnostic",
            "error",
            "a.c",
            3,
            4,
            "m",
            "E1",
            "r",
            "gcc",
            "cat",
            "t1",
            "fp",
            1,
            2,
            "raw",
            "ctx",
            '{"k": [1, 2]}',
            "gcc",
        ),
    ]


def test_each_event_has_its_own_id_and_the_run_date(store, inv):
    store.write_events(inv, [{}, {}, {}], client_id="c")

    ids, dates = store._conn.execute(
        "SELECT count(DISTINCT id), count(DISTINCT date) FROM events WHERE date = current_date"
    ).fetchone()
    assert (ids, dates) == (3, 1)


def test_an_empty_list_writes_nothing(store, inv):
    assert store.write_events(inv, [], client_id="c") == 0
    assert store.event_count() == 0


def test_one_bad_event_writes_none(store, inv):
    events = [{"ref_line": 1}, {"ref_line": 2}, {"ref_line": "not a number"}]

    with pytest.raises(duckdb.Error):
        store.write_events(inv, events, client_id="c")

    assert store.event_count() == 0
