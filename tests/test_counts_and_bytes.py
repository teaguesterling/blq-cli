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
def test_a_wrapper_counts_each_pytest_failure_once(project, command):
    # `make` and `sh` hide the tool; the log has the mark (#73). Parsing it with no hint gave
    # 120 for an assert with a message and 0 for a plain assert.
    assert counts(blq(project, "exec", "--name", "t", command))[0] == FAILURES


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


# ── #70: bytes that are not UTF-8 ────────────────────────────────────

MODES = ["raw", "highlights", "summary", "auto"]
BAD = b"ok \xff bad\n"


@pytest.fixture
def scripts(project):
    """Commands whose output is not clean text. Each ends with its own exit code."""
    files = {
        "bad.sh": "printf 'ok \\377 bad\\n'; exit 3\n",
        "bad0.sh": "printf 'ok \\377 bad\\n'; exit 0\n",
        # A UTF-8 character split over two writes, CR progress lines, a bad byte, no final newline.
        "tricky.sh": (
            "printf 'start \\303'; sleep 0.3; printf '\\251 end\\n'\n"
            "printf 'p 10%%\\rp 50%%\\rp 100%%\\n'\n"
            "printf 'bad \\377\\376 bytes\\n'\n"
            "printf 'no final newline'; exit 5\n"
        ),
    }
    for name, text in files.items():
        (project / name).write_text(text)
    return project


def blq_bytes(cwd, *args, env=None):
    base = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "BLQ_DISPLAY")}
    base["XDG_CONFIG_HOME"] = str(cwd.parent / "xdg")
    base.pop("BLQ_ACTIVE_ROOT", None)
    return subprocess.run(
        [sys.executable, "-m", "blq", *args],
        cwd=cwd,
        capture_output=True,
        env={**base, **(env or {})},
    )


@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("script,code", [("bad.sh", 3), ("bad0.sh", 0), ("tricky.sh", 5)])
def test_the_exit_code_is_the_commands_own_in_every_mode(scripts, mode, script, code):
    done = blq_bytes(scripts, "exec", "--name", "t", "--display", mode, f"sh {script}")

    assert b"Traceback" not in done.stderr, done.stderr[-400:]
    assert done.returncode == code


def test_the_exit_code_is_the_commands_own_on_a_terminal(scripts):
    import pty

    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-m", "blq", "exec", "sh bad.sh"],
        cwd=scripts,
        stdout=slave,
        stderr=subprocess.PIPE,
        env={**os.environ, "XDG_CONFIG_HOME": str(scripts.parent / "xdg")},
    )
    os.close(slave)
    seen = b""
    try:
        while chunk := os.read(master, 65536):
            seen += chunk
    except OSError:
        pass
    code = proc.wait()
    os.close(master)

    assert code == 3
    assert b"Traceback" not in proc.stderr.read()
    assert b"ok \xff bad" in seen


@pytest.mark.parametrize("timeout", [None, "30"])
@pytest.mark.parametrize("script", ["bad.sh", "tricky.sh"])
def test_raw_is_the_commands_own_bytes(scripts, script, timeout):
    direct = subprocess.run(
        f"sh {script} 2>&1", shell=True, cwd=scripts, stdout=subprocess.PIPE
    ).stdout
    extra = ["--timeout", timeout] if timeout else []
    done = blq_bytes(scripts, "exec", "--name", "t", "--display", "raw", *extra, f"sh {script}")

    assert done.stdout == direct
    assert done.returncode == (3 if script == "bad.sh" else 5)


@pytest.mark.parametrize("mode", ["highlights", "summary", "auto"])
def test_text_around_a_bad_byte_is_shown_and_stored(scripts, mode):
    done = blq_bytes(scripts, "exec", "--name", "t", "--display", mode, "sh bad.sh")
    stored = blq_bytes(scripts, "output", "t:1")

    assert b"Traceback" not in done.stderr
    assert "ok \ufffd bad" in stored.stdout.decode("utf-8")
    assert stored.returncode == 0
    if mode == "auto":  # a short log is printed whole
        assert "ok \ufffd bad" in done.stdout.decode("utf-8")


def test_raw_output_is_live(scripts):
    (scripts / "slow.sh").write_text("echo first\nsleep 4\necho last\n")
    import time

    proc = subprocess.Popen(
        [sys.executable, "-m", "blq", "exec", "--display", "raw", "sh slow.sh"],
        cwd=scripts,
        stdout=subprocess.PIPE,
        env={**os.environ, "XDG_CONFIG_HOME": str(scripts.parent / "xdg")},
    )
    started = time.monotonic()
    first = proc.stdout.readline()
    waited = time.monotonic() - started
    proc.stdout.read()
    proc.wait()

    assert first == b"first\n"
    assert waited < 3.5  # the command runs 4 s more: the first line did not wait for it


# ── review of #72: F1 (one tool only) and F2 (legacy line counts) ────


@pytest.fixture
def two_tools(project):
    (project / "r.py").write_text("import os\n")  # ruff: one error (F401)
    (project / "test_f.py").write_text(
        "".join(f"def test_f{i}():\n    assert {i} == {i + 1}\n" for i in range(3))
    )
    return project


@pytest.mark.parametrize(
    "command",
    [
        "ruff check --select F r.py; {py} test_f.py",
        "ruff check --select F r.py && {py} test_f.py || true",
        "ruff check --select F r.py\n{py} test_f.py",
        'sh -c "ruff check --select F r.py; {py} test_f.py"',
        "(ruff check --select F r.py; {py} test_f.py)",
    ],
)
def test_a_command_with_two_tools_keeps_both_and_counts_pytest_once(two_tools, command):
    command = command.format(py=PYTEST)
    plain = subprocess.run(
        command,
        shell=True,
        cwd=two_tools,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ).stdout
    others = [
        (e["ref_file"], e["message"])
        for e in parse_log_content(plain, "auto")
        if e["severity"] == "error" and e["tool_name"] != "pytest"
    ]
    done = blq(two_tools, "exec", "--name", "t", "--json", "--error-limit", "500", command)

    shown = [(e["ref_file"], e["message"]) for e in json.loads(done.stdout)["errors"]]
    ran = 0 if "&&" in command else 3  # ruff fails first, so `&&` never runs pytest
    assert [ref for ref, _ in shown].count("test_f.py") == ran  # a list: a double count fails
    for event in others:  # no event of the other tool that was found before is lost
        assert event in shown


@pytest.mark.parametrize(
    "command",
    [
        "cd x && {py} test_plain.py",
        "export A=1; mkdir -p x; cd x; {py} test_plain.py",
        "echo start && {py} test_plain.py",
        "A=1 {py} test_plain.py | tail -n 100000",
    ],
)
def test_a_command_with_one_tool_and_setup_steps_is_still_found(project, command):
    done = blq(project, "exec", "--name", "t", command.format(py=PYTEST))

    assert counts(done)[0] == FAILURES


def test_the_legacy_log_counts_lines_not_chunks(project):
    blq(project, "init", "--parquet")
    done = blq(
        project,
        "exec",
        "--json",
        "-q",
        "sh -c \"printf 'a\\nb'; printf 'cde\\nf\\n'; sleep 0.3; printf 'g'\"",
    )

    stats = json.loads(done.stdout)["output_stats"]
    assert stats["lines"] == 4
    assert stats["tail"] == ["a", "bcde", "f", "g"]


@pytest.mark.parametrize(
    "command,tool",
    [
        ("pytest -q", "pytest -q"),
        ("cd x && pytest -q", "pytest -q"),
        ("pytest -q | tail -5", "pytest -q '|' tail -5"),
        ("ruff check .; pytest", None),
        ("echo $(ruff check .; pytest)", None),
        ("echo `pytest`", None),
        ("sh -c 'pytest'", None),
        ("(cd x; pytest)", None),
        ("pytest 'unclosed", None),
    ],
)
def test_single_tool_names_the_one_tool_or_nothing(command, tool):
    from blq.commands.execution import _single_tool

    assert _single_tool(command) == tool


@pytest.mark.parametrize(
    "command",
    [
        "ruff check r.py;\npytest -q",
        "ruff check r.py &&\npytest -q",
        "ruff check r.py\n\npytest -q",
        "ruff check r.py;pytest -q",
        "ruff check r.py & pytest",
        "ruff check r.py |& tee x; pytest",
        "bash -lc 'ruff check; pytest'",
        "bash -ec 'ruff check; pytest'",
        "/bin/sh -c 'ruff check; pytest'",
        "env X=1 bash -c 'ruff check; pytest'",
        "X=1 bash -c 'ruff check; pytest'",
        "timeout 60 sh -c 'ruff check; pytest'",
        "uv run bash -c 'ruff check; pytest'",
        "dash -c 'ruff; pytest'",
        "ksh -c 'ruff; pytest'",
        "eval 'ruff; pytest'",
        "bash script.sh",
    ],
)
def test_single_tool_gives_nothing_for_two_tools_and_for_shells(command):
    from blq.commands.execution import _single_tool

    assert _single_tool(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cd x && pytest -q 2>&1",
        "cd x && pytest -q 2>&1 | tail -5",
        "FOO=1 pytest -q",
        "export A=1; pytest",
        "pytest -k 'a and b'",
        "pytest -q; echo done",
        "pytest -k 'x;y'",
        "pytest &> log",
        "pytest -q |\ntail -5",
    ],
)
def test_single_tool_still_finds_one_tool(command):
    from blq.commands.execution import _single_tool

    assert _single_tool(command) is not None
