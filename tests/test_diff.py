"""`diff` answers "what is new and what is fixed" between two captured runs.

Every run here goes through the real capture path (MCP `exec`, pytest, the
log parser, the store), so a schema change that breaks the query fails here.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

try:
    from fastmcp import Client
except ImportError:
    pytest.skip("fastmcp not installed", allow_module_level=True)

from blq.serve import analyze_regression, mcp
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


SUMMARY = {
    "run1": "FAIL exit=1",
    "run2": "FAIL exit=1",
    "run1_errors": 7,
    "run2_errors": 5,
    "fixed": 3,
    "new": 1,
    "unchanged": 4,
}
STATUS = "run 1 FAIL exit=1, run 2 FAIL exit=1"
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
    assert len(text.encode()) <= 650, (len(text.encode()), text)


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
        "run1": "FAIL exit=1",
        "run2": "FAIL exit=1",
        "run1_errors": 2,
        "run2_errors": 1,
        "fixed": 1,
        "new": 0,
        "unchanged": 1,
    }, text
    # Which of the two is left is unknown, so no line is claimed.
    assert payload["fixed"] == [{"at": "main.c", "message": "1 of 2: 'x' undeclared"}]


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
        assert lines[0] == f"fixed=3 new=1 unchanged=4; {STATUS}", result.stdout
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


def _script(project, body: str) -> None:
    script = project / "build.sh"
    script.write_text(f"#!/bin/sh\n{body}\n")
    script.chmod(0o755)


ERROR = "echo \"main.c:3:5: error: 'x' undeclared\""


@pytest.mark.asyncio
async def test_collection_error_is_not_all_fixed(two_runs):
    (two_runs / "lib.py").write_text("def (:\n")
    await _exec(PYTEST)

    payload, text, _ = await _call("diff", {})

    assert "summary" not in payload and "fixed" not in payload, text
    assert "run 3 FAIL exit=2 has no parsed errors" in payload["error"], text
    ref = payload["error"].split("`blq output ")[1].split("`")[0]
    assert "during collection" in _blq("output", ref).stdout

    result = _blq("diff")
    assert result.returncode == 1 and result.stdout == "", result.stdout
    assert "exit=2" in result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize("partial", ["true", ERROR], ids=["silent", "partial errors"])
async def test_timeout_is_not_all_fixed(initialized_project, partial):
    """A stopped run never reached the errors it does not list."""
    _script(initialized_project, f'{ERROR}; echo "o.c:1:1: error: y"; exit 1')
    await _exec("./build.sh")
    _script(initialized_project, f"{partial}; exec sleep 20")
    _blq("exec", "-t", "2", "--", "./build.sh")

    payload, text, _ = await _call("diff", {})

    assert "summary" not in payload and "fixed" not in payload, text
    assert "run 2 FAIL exit=-1" in payload["error"], text
    assert "blq output " in payload["error"]


@pytest.mark.asyncio
async def test_unfinished_run_is_not_skipped(initialized_project):
    """The newest run is still going: two older runs are not the answer."""
    _script(initialized_project, f"{ERROR}; exit 1")
    await _exec("./build.sh")
    _script(initialized_project, "exit 0")
    await _exec("./build.sh")
    started = initialized_project / "started"
    _script(initialized_project, "touch started; exec sleep 30")
    proc = subprocess.Popen(
        [sys.executable, "-m", "blq", "exec", "--", "./build.sh"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        deadline = time.monotonic() + 30
        while not started.exists():
            assert time.monotonic() < deadline
            time.sleep(0.1)
        running, text, _ = await _call("diff", {})
    finally:
        os.killpg(proc.pid, signal.SIGKILL)
        proc.wait()
    killed, killed_text, _ = await _call("diff", {})

    for payload in (running, killed):
        assert "summary" not in payload and "fixed" not in payload, (text, killed_text)
        assert "no exit code" in payload["error"], payload
        assert "./build.sh" in payload["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "other", [f"{PYTEST} -k inc_", f"{sys.executable} -c print(1)"], ids=["subset", "other"]
)
async def test_default_baseline_needs_the_same_command(two_runs, other):
    await _exec(other)

    payload, text, _ = await _call("diff", {})

    assert "summary" not in payload, text
    error = payload["error"]
    assert "\n" not in error and "no earlier run of" in error, error
    assert "-m pytest" in error and ":2" in error and ":3" in error, error


@pytest.mark.asyncio
async def test_different_commands_are_named(two_runs):
    other = f"{PYTEST} -k inc_"
    await _exec(other)

    payload, text, _ = await _call("diff", {"run1": 1, "run2": 3})

    assert payload["commands"] == [PYTEST, other], text
    first = _blq("diff", "1", "3").stdout.splitlines()[0]
    assert PYTEST in first and other in first, first

    same, text, _ = await _call("diff", {"run1": 1, "run2": 2})
    assert "commands" not in same, text


@pytest.mark.asyncio
async def test_equal_errors_claim_no_line(initialized_project):
    """Removing the first of three equal errors moves the others up."""
    log = initialized_project / "build.log"
    _script(initialized_project, "cat build.log; exit 1")
    line = "a.c:{}:5: error: 'y' undeclared\n"
    three = "".join(line.format(n) for n in (2, 6, 10))
    two = "".join(line.format(n) for n in (2, 6))
    for content in (three, two, three):
        log.write_text(content)
        await _exec("./build.sh")

    fixed, text, _ = await _call("diff", {"run1": 1, "run2": 2})
    new, new_text, _ = await _call("diff", {"run1": 2, "run2": 3})

    assert fixed["summary"]["fixed"] == 1, text
    assert fixed["fixed"] == [{"at": "a.c", "message": "1 of 3: 'y' undeclared"}]
    assert new["summary"]["new"] == 1, new_text
    assert new["new"] == [{"at": "a.c", "message": "1 of 3: 'y' undeclared"}]


@pytest.mark.asyncio
async def test_analyze_regression_reports_an_unknown_run(two_runs):
    text = analyze_regression(98, 99)

    assert "unknown run '98'" in text
    assert "| Errors |" not in text


def test_cli_diff_without_workspace(tmp_path, monkeypatch):
    """A read before the first run is not an error, and it creates nothing."""
    monkeypatch.chdir(tmp_path)

    result = _blq("diff")

    assert result.returncode == 0, result.stderr
    assert result.stdout == "no runs yet; run `blq exec <command>`\n"
    assert not (tmp_path / ".bird").exists()


def test_default_baseline_of_a_capture_has_the_same_name(initialized_project):
    """Every capture stores the command `stdin`; only the name tells the jobs apart."""
    for name in ("jobA", "jobB", "jobA"):
        subprocess.run(
            [sys.executable, "-m", "blq", "capture", "--name", name],
            input=f"a.c:1:1: error: from_{name}\n",
            capture_output=True,
            text=True,
            check=True,
        )

    result = _blq("diff")

    assert result.returncode == 0, result.stderr
    assert result.stderr == "compared jobA:1 -> jobA:3\n"
    assert result.stdout.startswith("fixed=0 new=0 unchanged=1;"), result.stdout
