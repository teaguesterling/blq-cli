"""The query tool stops SQL that takes too long or too much memory."""

import argparse
import os
import re
import subprocess
import time
from pathlib import Path

import duckdb
import pytest

from blq import query_worker, serve
from blq.commands import config_cmd
from blq.config_format import tomllib
from blq.user_config import UserConfig

TIMEOUT = 5
MEMORY = "200MB"

# Minutes of work in constant memory
SLOW = "SELECT sum(hash(a.i * b.j)) FROM range(100000) a(i), range(300000) b(j)"

# Each one needs gigabytes, or far more than MEMORY, in a different place
HUNGRY = {
    "engine-sort": "SELECT count(*) FROM (SELECT * FROM range(30000000) t(i) ORDER BY hash(i))",
    "one-huge-string": "SELECT length(repeat('x', 2000000000))",
    "huge-result": "SELECT * FROM range(20000000) LIMIT 20000000",
}

LIFT = {
    "set": ("SET memory_limit = '100GB'", "SET"),
    "reset": ("RESET memory_limit", "SET"),
    "pragma": ("PRAGMA memory_limit = '100GB'", "SET"),
    "temp-directory": ("SET temp_directory = 'spill'", "SET"),
    "second-statement": ("SELECT 1; SET memory_limit = '100GB'", "SET"),
    "attach": ("ATTACH ':memory:' AS other", "ATTACH"),
    "install": ("INSTALL httpfs", "LOAD"),
    "load": ("LOAD httpfs", "LOAD"),
}

# No table is in the empty in-memory database, so these need none
NO_DATABASE = {
    "read": "SELECT content FROM read_text('{out}/canary.txt')",
    "attach": "ATTACH '{out}/other.duckdb' AS other",
    "copy": "COPY (SELECT 1) TO '{out}/copy.csv'",
    "load": "LOAD httpfs",
    "set": "SET enable_external_access = true",
    "set-memory": "SET memory_limit = '100GB'",
}


def _write_config(tmp_path, timeout):
    config = tmp_path / "xdg" / "blq"
    config.mkdir(parents=True, exist_ok=True)
    (config / "config.toml").write_text(
        f'[mcp]\nquery_timeout = {timeout}\nquery_memory_limit = "{MEMORY}"\n'
    )


@pytest.fixture(autouse=True)
def limits(tmp_path, monkeypatch):
    """A user config with small limits, which the child process inherits."""
    _write_config(tmp_path, TIMEOUT)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


@pytest.fixture
def repo(tmp_path):
    root = tmp_path / "repo"
    (root / ".bird").mkdir(parents=True)
    serve._get_storage(root=str(root), read_only=False).close()
    return root


@pytest.fixture
def children(monkeypatch):
    """Every process that a call starts."""
    started = []

    class Recorded(subprocess.Popen):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            started.append(self)

    monkeypatch.setattr(query_worker.subprocess, "Popen", Recorded)
    return started


def _next_call_works(repo):
    result = serve._query_impl(sql="SELECT 1", root=str(repo))
    assert result.get("rows") == [[1]], result


@pytest.mark.parametrize(
    "call", [{"sql": SLOW}, {"filter": "severity=error"}], ids=["sql", "filter"]
)
def test_a_slow_query_is_stopped(repo, children, monkeypatch, call):
    if "filter" in call:
        # A filter cannot be made slow from outside, so the workspace macro is slow.
        storage = serve._get_storage(root=str(repo), read_only=False)
        storage.connection.execute(
            "CREATE OR REPLACE MACRO blq_load_events() AS TABLE SELECT 'error' AS severity, "
            "sum(hash(a.i * b.j)) AS n FROM range(100000) a(i), range(300000) b(j)"
        )
        storage.close()

    result = serve._query_impl(root=str(repo), **call)

    assert result.get("error") == (
        f"query stopped at the {TIMEOUT} s time limit; narrow it "
        "(add WHERE or LIMIT, avoid cross joins)"
    ), result
    assert children and all(child.returncode is not None for child in children)
    for child in children:
        with pytest.raises(ProcessLookupError):
            os.kill(child.pid, 0)


@pytest.mark.parametrize("case", HUNGRY)
def test_a_hungry_query_fails_and_the_next_one_works(repo, tmp_path, case):
    # The memory limit must be what stops it, however busy the machine is
    _write_config(tmp_path, 120)

    result = serve._query_impl(sql=HUNGRY[case], root=str(repo))

    # The engine refuses the allocation, or the child dies of it: both name the limit
    error = result.get("error", "")
    assert f"the {MEMORY} memory limit" in error, result
    assert "\n" not in error
    _next_call_works(repo)


def test_a_child_that_loses_its_parent_stops_itself(repo):
    """A stopped server cannot enforce the time limit, so the child does too."""
    request = {
        "lq_dir": str(repo / ".bird"),
        "sql": SLOW,
        "limit": 1,
        "timeout": 1,
        "memory_limit": MEMORY,
    }

    child = subprocess.run(
        query_worker.worker_command(),
        input=query_worker.encode_request(request),
        capture_output=True,
        timeout=60,
    )

    assert child.returncode == query_worker.EXIT_TIMEOUT


@pytest.mark.parametrize("case", LIFT)
def test_sql_cannot_lift_a_limit(repo, case):
    sql, kind = LIFT[case]

    result = serve._query_impl(sql=sql + " /* LIMIT */", root=str(repo))

    assert result.get("error") == f"query is read-only: {kind} refused", result


@pytest.mark.parametrize(
    "sql", ["SET memory_limit = '100GB'", "RESET memory_limit", "PRAGMA memory_limit = '100GB'"]
)
def test_the_engine_keeps_its_memory_limit_by_itself(repo, sql):
    conn = query_worker.open_engine(repo / ".bird", memory_limit=MEMORY)
    before = conn.execute("SELECT current_setting('memory_limit')").fetchone()

    with pytest.raises(duckdb.Error):
        conn.execute(sql)

    assert conn.execute("SELECT current_setting('memory_limit')").fetchone() == before
    conn.close()


@pytest.mark.parametrize("case", NO_DATABASE)
def test_the_engine_without_a_database_file_refuses_by_itself(tmp_path, case):
    out = tmp_path / "out"
    lq_dir = tmp_path / "empty" / ".bird"
    out.mkdir()
    lq_dir.mkdir(parents=True)
    (out / "canary.txt").write_text("outside")
    conn = query_worker.open_engine(lq_dir)
    before = sorted(tmp_path.rglob("*"))

    with pytest.raises(duckdb.Error):
        conn.execute(NO_DATABASE[case].format(out=out)).fetchall()
    conn.execute("CREATE TABLE made (x INT)")  # in memory only

    conn.close()
    assert sorted(tmp_path.rglob("*")) == before


def test_limit_defaults(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "none"))

    config = UserConfig.load()

    assert (config.mcp_query_timeout, config.mcp_query_memory_limit) == (30, "1GB")


def test_a_negative_timeout_is_not_accepted(monkeypatch, tmp_path):
    (tmp_path / "blq").mkdir()
    (tmp_path / "blq" / "config.toml").write_text("[mcp]\nquery_timeout = -1\n")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))

    assert UserConfig.load().mcp_query_timeout == 30


def _user_config(tmp_path, text):
    (tmp_path / "xdg" / "blq" / "config.toml").write_text(text)


def _config_set(key, value):
    config_cmd._cmd_set(argparse.Namespace(key=key, value=value))


@pytest.mark.parametrize(
    "toml", ["true", "false", "0.5", "0.9", '"5"', '"abc"', "-1", "inf", "86401", "1e12"]
)
def test_a_bad_timeout_gives_the_default_and_one_warning(tmp_path, caplog, toml):
    _user_config(tmp_path, f"[mcp]\nquery_timeout = {toml}\n")

    config = UserConfig.load()

    assert config.mcp_query_timeout == 30
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, warnings
    value = tomllib.loads(f"v = {toml}")["v"]
    assert "mcp.query_timeout" in warnings[0] and repr(value) in warnings[0]
    assert "\n" not in warnings[0]


@pytest.mark.parametrize("seconds", [0, 1, 86400])
def test_a_whole_number_of_seconds_is_accepted(tmp_path, caplog, seconds):
    _config_set("mcp.query_timeout", str(seconds))

    assert UserConfig.load().mcp_query_timeout == seconds
    assert not caplog.records


@pytest.mark.parametrize("value", ["0.5", "false", "-1", "inf", "86401"])
def test_config_set_refuses_a_bad_timeout(tmp_path, value):
    before = UserConfig.config_path().read_text()

    with pytest.raises(SystemExit):
        _config_set("mcp.query_timeout", value)

    assert UserConfig.config_path().read_text() == before


@pytest.mark.parametrize("toml", ['"abc"', '"0.5"', "inf"])
def test_a_bad_timeout_does_not_drop_later_settings(tmp_path, toml):
    _user_config(
        tmp_path,
        f'[mcp]\nquery_timeout = {toml}\nquery_memory_limit = "200MB"\n[storage]\nprune_days = 7\n',
    )

    config = UserConfig.load()

    assert (config.mcp_query_memory_limit, config.prune_days) == ("200MB", 7)


BAD_SIZES = [
    '"-1"',
    '"none"',
    '"garbage"',
    '"500000000"',
    "500000000",
    "true",
    '"0MB"',
    '"1B"',
    '"80%"',
    '"1000000TB"',
]


@pytest.mark.parametrize("toml", BAD_SIZES)
def test_a_bad_memory_limit_gives_the_default_and_one_warning(repo, tmp_path, caplog, toml):
    _user_config(tmp_path, f"[mcp]\nquery_memory_limit = {toml}\n")

    config = UserConfig.load()

    assert config.mcp_query_memory_limit == "1GB"
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, warnings
    value = tomllib.loads(f"v = {toml}")["v"]
    assert "mcp.query_memory_limit" in warnings[0] and repr(value) in warnings[0]
    _next_call_works(repo)


@pytest.mark.parametrize("size", ["200MB", "1.5GiB", "512 mib"])
def test_a_memory_size_is_accepted(tmp_path, caplog, size):
    _config_set("mcp.query_memory_limit", size)

    assert UserConfig.load().mcp_query_memory_limit == size
    assert not caplog.records


@pytest.mark.parametrize("value", ["-1", "none", "garbage", "500000000", "1000000TB"])
def test_config_set_refuses_a_bad_memory_limit(tmp_path, value):
    before = UserConfig.config_path().read_text()

    with pytest.raises(SystemExit):
        _config_set("mcp.query_memory_limit", value)

    assert UserConfig.config_path().read_text() == before


def test_a_large_result_is_refused_and_the_server_answers(repo, tmp_path):
    """The server handles the result, so no limit on the child protects it."""
    timeout = 30
    _user_config(tmp_path, f"[mcp]\nquery_timeout = {timeout}\n")
    start = time.monotonic()

    result = serve._query_impl(sql="SELECT i FROM range(3000000) t(i) /* LIMIT */", root=str(repo))

    assert time.monotonic() - start < timeout + 5
    error = result.get("error", "")
    assert re.fullmatch(
        r"query result is \d+ bytes, over the 1000000 byte cap; "
        r"add LIMIT or select fewer columns",
        error,
    ), (error, len(result["rows"]))
    _next_call_works(repo)


def test_the_docs_say_what_other_systems_do_not_bound():
    docs = (Path(__file__).parent.parent / "docs" / "mcp.md").read_text()

    assert "Outside Linux only DuckDB's own limit applies, and a query can pass it." in " ".join(
        docs.split()
    )
