"""`diff` answers "what is new and what is fixed" between two captured runs.

Every run here goes through the real capture path (MCP `exec`, pytest, the
log parser, the store), so a schema change that breaks the query fails here.
"""

from __future__ import annotations

import subprocess
import sys

import pytest

try:
    from fastmcp import Client
except ImportError:
    pytest.skip("fastmcp not installed", allow_module_level=True)

from blq.serve import mcp
from blq.storage import BlqStorage

PYTEST = f"{sys.executable} -m pytest -q -rf --tb=no -p no:cacheprovider"

LIB = """\
CONFIG = {"alpha": 1}


def ratio(a, b):
    return a // b


def label(s):
    return "[" + s + "]"


def setting(name):
    return CONFIG[name]


def inc(x):
    return x + 1
"""


def _tests(name: str, bodies: list[str]) -> str:
    funcs = [f"def test_{name}_{i}():\n    {body}\n" for i, body in enumerate(bodies)]
    return "from lib import *\n\n\n" + "\n\n".join(funcs)


FILES = {
    "lib.py": LIB,
    "conftest.py": "",
    # Three failures with one message: they share one fingerprint.
    "tests/test_mod0.py": _tests("ratio_zero", ["assert ratio(1, 0) == 0"] * 3)
    + "\n\ndef test_inc_5():\n    assert inc(5) == 6\n",
    "tests/test_mod1.py": _tests("label", [f'assert label("x{i}") == "<x{i}>"' for i in (0, 1)]),
    "tests/test_mod2.py": _tests("setting", [f'assert setting("gamma{i}") == 1' for i in (0, 1)]),
}


@pytest.fixture(autouse=True)
def private_user_config(tmp_path_factory, monkeypatch):
    """Never read the developer's own blq config."""
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path_factory.mktemp("xdg")))


async def _call(tool: str, args: dict) -> tuple[dict, str, bool]:
    """(payload, the text the model reads, is_error)."""
    async with Client(mcp) as client:
        result = await client.call_tool(tool, args, raise_on_error=False)
    text = result.content[0].text
    return result.structured_content or {}, text, result.is_error


async def _exec(command: str) -> None:
    payload, text, is_error = await _call("exec", {"command": command})
    assert not is_error and payload.get("run_ref"), text


def _blq(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-m", "blq", *args], capture_output=True, text=True)


def _fix(project) -> None:
    """Fix the three ratio failures and break test_inc_5."""
    lib = project / "lib.py"
    text = lib.read_text()
    text = text.replace("return a // b", "return a // b if b else 0")
    text = text.replace("return x + 1", "return x + 2 if x == 5 else x + 1")
    lib.write_text(text)


@pytest.fixture
async def two_runs(initialized_project):
    """Run 1: 7 failures. Run 2: 5 failures (3 fixed, 1 new)."""
    for name, content in FILES.items():
        path = initialized_project / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(content)
    await _exec(PYTEST)
    _fix(initialized_project)
    await _exec(PYTEST)
    return initialized_project


SUMMARY = {"run1_errors": 7, "run2_errors": 5, "fixed": 3, "new": 1, "unchanged": 4}
FIXED = [f"tests/test_mod0.py::test_ratio_zero_{i}" for i in range(3)]
NEW = ["tests/test_mod0.py::test_inc_5"]


@pytest.mark.asyncio
async def test_diff_reports_the_real_difference(two_runs):
    payload, text, _ = await _call("diff", {"run1": 1, "run2": 2})

    assert payload["summary"] == SUMMARY, text
    assert [item["at"] for item in payload["new"]] == NEW
    # One fingerprint, three tests: all three must be listed.
    assert sorted(item["at"] for item in payload["fixed"]) == FIXED


@pytest.mark.asyncio
async def test_diff_result_is_short(two_runs):
    payload, text, _ = await _call("diff", {"run1": 1, "run2": 2})

    items = payload["new"] + payload["fixed"]
    assert len(items) == 4, text
    for item in items:
        assert set(item) == {"at", "message"}
        assert all(item.values())
    assert len(text.encode()) <= 600, (len(text.encode()), text)


@pytest.mark.asyncio
async def test_identical_errors_are_counted_not_collapsed(initialized_project):
    """Two equal compiler errors, one of them fixed: one item, not zero."""
    log = initialized_project / "build.log"
    script = initialized_project / "build.sh"
    script.write_text("#!/bin/sh\ncat build.log\nexit 1\n")
    script.chmod(0o755)
    line = "main.c:{}:5: error: 'x' undeclared\n"
    log.write_text(line.format(3) + line.format(9))
    await _exec("./build.sh")
    log.write_text(line.format(4))  # the line moved: not a new error
    await _exec("./build.sh")

    payload, text, _ = await _call("diff", {"run1": 1, "run2": 2})

    assert payload["summary"] == {
        "run1_errors": 2,
        "run2_errors": 1,
        "fixed": 1,
        "new": 0,
        "unchanged": 1,
    }, text
    assert payload["fixed"][0]["at"].startswith("main.c:")


@pytest.mark.asyncio
async def test_default_runs_and_refs(two_runs):
    expected, text, _ = await _call("diff", {"run1": 1, "run2": 2})
    assert expected["summary"] == SUMMARY, text
    source = expected["runs"][0].split(":")[0]

    for args in ({}, {"run1": 2}, {"run1": f"{source}:1", "run2": f"{source}:2"}, {"run1": "2"}):
        payload, text, _ = await _call("diff", args)
        assert payload == expected, (args, text)


@pytest.mark.asyncio
async def test_default_baseline_skips_another_command_of_the_same_source(two_runs):
    """`python -c ...` shares the source name of `python -m pytest`."""
    await _exec(f"{sys.executable} -c pass")
    await _exec(PYTEST)

    payload, text, _ = await _call("diff", {})

    assert [ref.split(":")[1] for ref in payload["runs"]] == ["2", "4"], text


@pytest.mark.asyncio
@pytest.mark.parametrize("args", [{"run1": 1, "run2": 9}, {"run1": "test:2"}, {"run1": 1}])
async def test_unknown_run_names_the_valid_runs(two_runs, args):
    payload, text, _ = await _call("diff", args)

    assert "summary" not in payload, text
    assert "\n" not in payload["error"]
    assert ":1" in payload["error"] and ":2" in payload["error"], text


@pytest.mark.asyncio
async def test_query_failure_is_an_error_not_zeros(two_runs, monkeypatch):
    real = BlqStorage.connection.fget

    class Broken:
        def __init__(self, conn):
            self._conn = conn

        def execute(self, sql, *args):
            if "blq_load_events" in sql:
                raise RuntimeError("boom in the diff query")
            return self._conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self._conn, name)

    monkeypatch.setattr(BlqStorage, "connection", property(lambda self: Broken(real(self))))

    _, text, is_error = await _call("diff", {"run1": 1, "run2": 2})

    assert is_error and "boom in the diff query" in text, text


@pytest.mark.asyncio
async def test_cli_diff(two_runs):
    for args in (("1", "2"), ("2",), ()):
        result = _blq("diff", *args)

        assert result.returncode == 0, result.stderr
        lines = result.stdout.splitlines()
        assert lines[0] == "fixed=3 new=1 unchanged=4", result.stdout
        assert lines[1] == f"NEW {NEW[0]}: assert 7 == 6"
        assert sorted(line.split(": ")[0] for line in lines[2:]) == [f"FIXED {t}" for t in FIXED]


@pytest.mark.asyncio
async def test_cli_diff_unknown_run(two_runs):
    result = _blq("diff", "1", "9")

    assert result.returncode == 1
    assert result.stdout == ""
    assert len(result.stderr.strip().splitlines()) == 1, result.stderr
    assert "valid runs" in result.stderr


def test_cli_diff_with_no_runs(initialized_project):
    result = _blq("diff")

    assert result.returncode == 1, result.stdout
    assert "no runs" in result.stderr
