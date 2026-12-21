"""Run one query on a read-only DuckDB engine, in a process of its own.

DuckDB allows one configuration per database file in a process. The server holds
read-write handles, so its locked-down read-only connection lives in a child
process. The engine settings enforce read-only. The statement type check in front
of them only gives a refusal a clear name.

The query has a time limit and a memory limit, both from the user config. The
parent kills the child at the time limit. DuckDB's memory_limit covers its buffers
only, not large values or the result rows, so on Linux the child also limits its
own data segment.

The child reads a JSON request on stdin and writes a JSON result on stdout.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

import duckdb
from pydantic_core import to_json

from blq.bird import BirdStore, retry_on_lock
from blq.user_config import DEFAULT_QUERY_MEMORY_LIMIT, UserConfig

# In this order: nothing can change after the last one.
LOCKDOWN = (
    "SET autoload_known_extensions = false",
    "SET autoinstall_known_extensions = false",
    "SET allow_community_extensions = false",
    "SET temp_directory = ''",
    # No directory is allowed: an allowed directory is writable as well as readable.
    "SET enable_external_access = false",
    "SET lock_configuration = true",
)

# About 8 s in total, so that a query outlasts an ordinary write.
LOCK_RETRIES = 8

# The child ends itself this long after the time limit, if no parent is left to kill it
ORPHAN_GRACE = 2
EXIT_TIMEOUT = 3

# The server handles the result, where no limit of the child applies
MAX_RESULT_BYTES = 1_000_000

_UNITS = {"bytes": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4}


def _lock_down(
    conn: duckdb.DuckDBPyConnection, memory_limit: str = DEFAULT_QUERY_MEMORY_LIMIT
) -> duckdb.DuckDBPyConnection:
    quoted = memory_limit.replace("'", "''")
    for statement in (f"SET memory_limit = '{quoted}'", *LOCKDOWN):
        conn.execute(statement)
    return conn


def open_engine(
    lq_dir: Path, memory_limit: str = DEFAULT_QUERY_MEMORY_LIMIT
) -> duckdb.DuckDBPyConnection:
    """Open the workspace read-only and locked down.

    Call this only in a process that holds no other handle on the database.
    """
    db_path = lq_dir / "blq.duckdb"
    if not db_path.exists():
        # An empty database in memory
        return _lock_down(BirdStore.open(lq_dir, read_only=True).connection, memory_limit)
    BirdStore.open(lq_dir, read_only=True).close()  # upgrades an old schema first
    return _lock_down(duckdb.connect(str(db_path), read_only=True), memory_limit)


def _refusal(sql: str) -> str | None:
    """Name the first statement that is not a SELECT."""
    # Parsing can read files for some statements, so the parser is locked down too.
    conn = _lock_down(duckdb.connect())
    try:
        for statement in conn.extract_statements(sql):
            if statement.type != duckdb.StatementType.SELECT:
                return f"query is read-only: {statement.type.name} refused"
        return None
    finally:
        conn.close()


def _cap_process_memory(conn: duckdb.DuckDBPyConnection) -> None:
    """Let this process grow by twice the engine's limit: its buffers, and the result."""
    if sys.platform != "linux":
        return
    import resource

    row = conn.execute("SELECT current_setting('memory_limit')").fetchone()
    assert row is not None
    number, unit = row[0].split()
    status = Path("/proc/self/status").read_text()
    used = int(status.split("VmData:")[1].split()[0]) * 1024
    cap = used + 2 * int(float(number) * _UNITS[unit])
    soft, hard = resource.getrlimit(resource.RLIMIT_DATA)
    for existing in (soft, hard):
        if existing != resource.RLIM_INFINITY:
            cap = min(cap, existing)
    resource.setrlimit(resource.RLIMIT_DATA, (cap, hard))


def _memory_error(memory_limit: str) -> dict[str, Any]:
    return {
        "error": f"query exceeded the {memory_limit} memory limit; narrow it "
        "(add WHERE or LIMIT, select fewer columns)"
    }


def _run(lq_dir: Path, sql: str, limit: int, memory_limit: str) -> dict[str, Any]:
    try:
        refusal = _refusal(sql)
        if refusal:
            return {"error": refusal}
        conn = retry_on_lock(lambda: open_engine(lq_dir, memory_limit), max_retries=LOCK_RETRIES)
        _cap_process_memory(conn)
        # Add LIMIT if not present (basic safety)
        if "LIMIT" not in sql.upper():
            sql = f"SELECT * FROM ({sql}) LIMIT {limit}"
        result = conn.sql(sql)
        columns = result.columns
        return {"columns": columns, "rows": [list(row) for row in result.fetchall()]}
    except (MemoryError, duckdb.OutOfMemoryException):
        return _memory_error(memory_limit)
    except duckdb.PermissionException as e:
        return {"error": f"query is read-only: external access refused ({e})"}
    except duckdb.Error as e:
        if "could not set lock" in str(e).lower():
            return {"error": "another process is writing to the database; try the query again"}
        if "read-only" in str(e).lower():
            return {"error": f"query is read-only: write refused ({e})"}
        return {"error": str(e)}
    except Exception as e:
        # The Python binding reports a failed allocation for a row this way
        if "could not allocate" in str(e).lower():
            return _memory_error(memory_limit)
        return {"error": str(e)}


def worker_command() -> list[str]:
    return [sys.executable, "-m", "blq.query_worker"]


def encode_request(request: dict[str, Any]) -> bytes:
    return json.dumps(request).encode()


def run_query(lq_dir: Path, sql: str, limit: int) -> dict[str, Any]:
    """Run sql in a child process, inside the user's time and memory limits.

    Returns:
        {"columns": ..., "rows": ...} or {"error": ...}
    """
    config = UserConfig.load()
    timeout = config.mcp_query_timeout
    memory_limit = config.mcp_query_memory_limit
    request = {
        "lq_dir": str(lq_dir.resolve()),
        "sql": sql,
        "limit": limit,
        "timeout": timeout,
        "memory_limit": memory_limit,
    }
    try:
        child = subprocess.run(
            worker_command(),
            input=encode_request(request),
            capture_output=True,
            # Not the caller's cwd: -m would import modules from it.
            cwd=Path(sys.executable).anchor,
            # At the limit, run() kills the child and waits for it
            timeout=timeout or None,
        )
    except subprocess.TimeoutExpired:
        return {
            "error": f"query stopped at the {timeout} s time limit; narrow it "
            "(add WHERE or LIMIT, avoid cross joins)"
        }
    if child.returncode != 0:
        return {
            "error": f"query failed: the query engine stopped (exit {child.returncode}); "
            f"it may have passed the {memory_limit} memory limit"
        }
    result: dict[str, Any] = json.loads(child.stdout)
    return result


def _encode_result(result: dict[str, Any]) -> bytes:
    # The same value forms that the MCP layer produces
    return to_json(result, bytes_mode="base64", fallback=str)


def main() -> None:
    request = json.load(sys.stdin)
    # Keep the result channel private: anything else printed here goes to stderr.
    channel = os.fdopen(os.dup(1), "wb")
    os.dup2(2, 1)
    if request["timeout"]:
        watchdog = threading.Timer(request["timeout"] + ORPHAN_GRACE, os._exit, [EXIT_TIMEOUT])
        watchdog.daemon = True
        watchdog.start()
    memory_limit = request["memory_limit"]
    result = _run(Path(request["lq_dir"]), request["sql"], request["limit"], memory_limit)
    try:
        payload = _encode_result(result)
        if len(payload) > MAX_RESULT_BYTES:
            error = (
                f"query result is {len(payload)} bytes, over the {MAX_RESULT_BYTES} byte cap; "
                "add LIMIT or select fewer columns"
            )
            result.clear()
            payload = _encode_result({"error": error})
    except Exception:
        # The rows fit, and their encoded form does not
        result.clear()
        payload = _encode_result(_memory_error(memory_limit))
    channel.write(payload)
    channel.close()


if __name__ == "__main__":
    main()
