"""On `auto`, a log that holds a pytest summary is counted right, whatever the command (#73).

A command that hides its tool (`make test`, `sh ci.sh`) or runs two tools cannot name the format;
the log itself has the mark: pytest prints `short test summary info`, also with `-q`.
"""

import shutil
import subprocess
import sys

import pytest

from blq.commands.execution import _parse_run

FAILURES = 60
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-p", "no:asyncio"]


def run(cwd, *cmd):
    done = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True)
    return done.stdout + done.stderr


@pytest.fixture(scope="module")
def logs(tmp_path_factory):
    p = tmp_path_factory.mktemp("logs")
    (p / "test_msg.py").write_text(
        "".join(
            f"def test_f{i}():\n    assert {i} == {i + 1}, 'value {i} mismatch'\n"
            for i in range(FAILURES)
        )
    )
    (p / "test_plain.py").write_text(
        "".join(f"def test_g{i}():\n    i = {i}\n    assert i == i+1\n" for i in range(FAILURES))
    )
    (p / "test_s.py").write_text(
        "def test_a():\n    assert 1 == 2\n\ndef test_b():\n    assert 2 == 3\n"
    )
    (p / "r.py").write_text("import os\n")
    (p / "bad.c").write_text("int main(){ int x = ; return 0 }\n")
    out = {
        "msg": run(p, *PYTEST, "test_msg.py"),
        "plain": run(p, *PYTEST, "test_plain.py"),
        "s": run(p, *PYTEST, "test_s.py"),
        "ruff": "r.py:1:8: F401 `os` imported but unused\nFound 1 error.\n",
        "mypy": "src/a.py:1: error: Bad thing  [misc]\nFound 1 error in 1 file\n",
    }
    if shutil.which("gcc"):
        out["gcc"] = run(p, "gcc", "bad.c", "-o", "bad")
    return out


def errors(events):
    return [e for e in events if e.get("severity") == "error"]


@pytest.mark.parametrize("shape", ["msg", "plain"])
@pytest.mark.parametrize("command", ["make test", "sh ci.sh"])
def test_hidden_pytest_counts_each_failure_once(logs, shape, command):
    # An assert with a message gave 120 events, a plain assert gave 0 (true: 60).
    log = logs[shape] + "make: *** [Makefile:4: test] Error 1\n"
    events, hint = _parse_run(log, "auto", command)
    assert len(errors(events)) == FAILURES
    assert hint == "pytest_text"


@pytest.mark.parametrize(
    "command, first, ref",
    [
        ("ruff check r.py; pytest -q test_s.py", "ruff", "r.py"),
        ("mypy src; pytest -q test_s.py", "mypy", "src/a.py"),
    ],
)
def test_two_tools_keep_both(logs, command, first, ref):
    # main finds the first tool's events; the pytest failures come on top, once each.
    events, hint = _parse_run(logs[first] + logs["s"], "auto", command)
    assert sum(e["tool_name"] == "pytest" for e in events) == 2
    assert ref in {e["ref_file"] for e in events}
    assert hint == "pytest_text+auto"


def test_setup_word_at_head_of_pipe_keeps_the_first_tool(logs):
    # F4 of #72: `true | ruff ...` is a tool segment, not setup.
    command = "true | ruff check r.py; pytest -q test_s.py"
    events, _ = _parse_run(logs["ruff"] + logs["s"], "auto", command)
    assert "r.py" in {e["ref_file"] for e in events}
    assert sum(e["tool_name"] == "pytest" for e in events) == 2


@pytest.mark.skipif(not shutil.which("gcc"), reason="no gcc")
def test_log_without_pytest_is_as_before(logs):
    events, hint = _parse_run(logs["gcc"], "auto", "make all")
    assert events and {e["tool_name"] for e in events} == {"compiler"}
    assert hint == "auto"


def test_quoted_summary_line_loses_nothing(logs):
    # A grep or a doc that shows the pytest line is not pytest output.
    log = logs["ruff"] + "docs: =========== short test summary info ===========\n"
    quoted, _ = _parse_run(log, "auto", "grep -r summary docs")
    plain, _ = _parse_run(logs["ruff"], "auto", "grep -r summary docs")
    assert [e["message"] for e in quoted] == [e["message"] for e in plain]
    assert quoted


def test_explicit_format_is_unchanged(logs):
    events, hint = _parse_run(logs["msg"], "pytest_text", "make test")
    assert (len(events), hint) == (FAILURES, "pytest_text")


def _pytest_log(name):
    return (
        f"F{' ' * 72}[100%]\n{'=' * 35} FAILURES {'=' * 35}\n{'_' * 36} test_a {'_' * 36}\n\n"
        f"    def test_a():\n>       assert 1 == 2\nE       assert 1 == 2\n\n"
        f"{name}:2: AssertionError\n"
        f"{'=' * 27} short test summary info {'=' * 28}\nFAILED {name}::test_a - assert 1 == 2\n"
        "1 failed in 0.02s\n"
    )


RUFF = "second.py:1:8: F401 `os` imported but unused\nFound 1 error.\n"


@pytest.mark.parametrize(
    "log",
    [
        _pytest_log("test_a.py") + RUFF + _pytest_log("test_b.py"),  # between two runs
        _pytest_log("test_a.py") + RUFF + "12 files checked in 0.10s\n",  # not a pytest result
    ],
)
def test_what_runs_around_pytest_is_not_cut(log):
    events, _ = _parse_run(log, "auto", "make all")
    assert "second.py" in {e["ref_file"] for e in events}
    assert sum(e["tool_name"] == "pytest" for e in events) == log.count("1 failed in")
