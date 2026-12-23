"""blq must not leave an agent worse off than the plain command (#69, #70).

#69: `blq exec pytest` counts every failure of a long log, whatever the shape of the assert,
and a command's name never makes the count worse than parsing without a hint.
#70: a byte that is not UTF-8 never kills the run, and `--display raw` is the command's own bytes.
"""

import json
import os
import re
import subprocess
import sys

import pytest

from blq.commands.core import parse_log_content

PYTEST = f"{sys.executable} -m pytest -q -p no:asyncio -p no:cacheprovider"
HEAD = re.compile(r"^(OK|WARN|FAIL) exit=(\d+) errors=(\d+) warnings=(\d+) ref=(\S+)$", re.M)
FAILURES = 60


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "proj"
    path.mkdir()
    (path / "test_msg.py").write_text(
        "".join(
            f"def test_f{i}():\n    assert {i} == {i + 1}, 'value {i} mismatch'\n"
            for i in range(FAILURES)
        )
    )
    (path / "test_plain.py").write_text(
        "".join(f"def test_g{i}():\n    i = {i}\n    assert i == i+1\n" for i in range(FAILURES))
    )
    (path / "ci.sh").write_text(f'{PYTEST} "$@"\n')
    (path / "Makefile").write_text(f"test:\n\t{PYTEST} $(F)\n")
    (path / "x").mkdir()
    (path / "x" / "test_plain.py").write_text((path / "test_plain.py").read_text())
    (path / "fake.sh").write_text(
        'echo "a.c:3:5: error: boom"\necho "b.c:4:1: error: bang"\nexit 1\n'
    )
    (path / "warn.sh").write_text('echo "x.c:1:1: warning: careful"\n')
    return path


def blq(cwd, *args, env=None):
    base = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "BLQ_DISPLAY")}
    base["XDG_CONFIG_HOME"] = str(cwd.parent / "xdg")
    base.pop("BLQ_ACTIVE_ROOT", None)
    return subprocess.run(
        [sys.executable, "-m", "blq", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**base, **(env or {})},
    )


def counts(done):
    found = HEAD.search(done.stdout)
    assert found, done.stdout[-300:] + done.stderr[-300:]
    return int(found[3]), int(found[4]), found[5]


def stored_hint(project):
    """The format_hint of the newest run; "-" when none is stored."""
    sql = "select coalesce(format_hint, '-') as h from invocations order by timestamp desc limit 1"
    return blq(project, "sql", sql).stdout.split()[-1]


# ── #69: right counts ────────────────────────────────────────────────


@pytest.mark.parametrize("test_file", ["test_msg.py", "test_plain.py"])
def test_a_long_pytest_log_counts_every_failure(project, test_file):
    done = blq(project, "exec", "--name", "t", f"{PYTEST} {test_file}")

    errors, _, ref = counts(done)
    assert errors == FAILURES
    listed = blq(project, "events", ref, "--severity", "error", "--limit", "500", "--json")
    assert len(json.loads(listed.stdout)) == FAILURES


@pytest.mark.parametrize(
    "command",
    [
        f"cd x && {PYTEST} test_plain.py",
        f"{PYTEST} test_plain.py | tail -n 100000",
        f"FOO=1 {PYTEST} test_plain.py",
    ],
)
def test_the_tool_in_a_longer_command_is_still_found(project, command):
    assert counts(blq(project, "exec", "--name", "t", command))[0] == FAILURES


@pytest.mark.parametrize("command", ["make test F=test_msg.py", "sh ci.sh test_plain.py"])
def test_a_wrapper_is_never_worse_than_parsing_without_a_hint(project, command):
    # `make` and `sh` hide the tool. The count must be the one the log gets with no hint.
    plain = subprocess.run(
        command,
        shell=True,
        cwd=project,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    today = sum(1 for e in parse_log_content(plain.stdout, "auto") if e["severity"] == "error")

    assert counts(blq(project, "exec", "--name", "t", command))[0] == today


def test_a_hint_that_finds_nothing_falls_back_to_auto(project):
    # The name says pytest; the output is compiler lines. Auto finds them; pytest_text does not.
    done = blq(project, "exec", "--name", "t", "sh fake.sh # pytest")

    assert counts(done)[0] == 2


def test_a_passing_run_keeps_the_warning_that_auto_finds(project):
    done = blq(project, "exec", "--name", "t", "sh warn.sh # pytest")

    assert counts(done)[1] == 1


def test_the_format_of_the_person_wins(project):
    done = blq(project, "exec", "--name", "t", "--format", "gcc_text", f"{PYTEST} test_plain.py")

    assert counts(done)[0] != FAILURES
    assert stored_hint(project) == "gcc_text"


def test_the_stored_hint_names_the_format_that_was_used(project):
    blq(project, "exec", "--name", "t", f"{PYTEST} test_plain.py")
    assert stored_hint(project) == "pytest_text"

    blq(project, "exec", "--name", "u", "sh fake.sh # pytest")  # fell back to auto
    assert stored_hint(project) == "-"


def test_run_and_exec_agree(project):
    command = f"{PYTEST} test_plain.py"
    blq(project, "init")
    blq(project, "commands", "register", "pt", command)
    ran = counts(blq(project, "run", "pt"))[0]

    assert ran == counts(blq(project, "exec", "--name", "t", command))[0] == FAILURES
