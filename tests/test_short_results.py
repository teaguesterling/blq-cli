"""The command line gives short results through a pipe.

An agent pays for every byte of a result on each later request, so a result that
is longer than the plain command's makes blq cost more than not using it.
"""

import json
import os
import pty
import subprocess
import sys

import pytest

COUNTS = {"alpha.c": 9, "beta.c": 8, "gamma.c": 6}
MESSAGE = "'thing' undeclared (first use in this function)"


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("BLQ_ACTIVE_ROOT", raising=False)
    path = tmp_path / "proj"
    path.mkdir()
    lines = []
    for name, count in COUNTS.items():
        for i in range(count):
            lines.append(f"gcc -Wall -Wextra -O2 -Iinclude -c {name} -o build/{name}.{i}.o")
            lines.append(
                f"{name}:{i + 3}:5: error: 'thing' undeclared (first use in this function)"
            )
            lines.append(f"    {i + 3} |     return thing + 1;" + " " * 40)
            lines.append("      |            ^~~~~")
    (path / "build.log").write_text("\n".join(lines) + "\n")
    (path / "build.sh").write_text("#!/bin/sh\ncat build.log\nexit 2\n")
    (path / "build.sh").chmod(0o755)
    return path


def blq(cwd, *args, **env):
    return subprocess.run(
        [sys.executable, "-m", "blq", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**os.environ, **env},
    )


def exec_build(project, *flags):
    return blq(project, "exec", "--name", "make", *flags, "./build.sh")


# ── Item 1 and 2: the report ─────────────────────────────────────────


@pytest.mark.parametrize("env", [{}, {"CLAUDECODE": "1", "AI_AGENT": "x"}], ids=["plain", "agent"])
def test_piped_exec_prints_a_report(project, env):
    done = blq(project, "exec", "--name", "make", "./build.sh", **env)

    out = done.stdout.splitlines()
    assert done.returncode == 2
    assert out[0] == "FAIL exit=2 errors=23 warnings=0 ref=make:1"
    assert out[1:4] == ["alpha.c: 9", "beta.c: 8", "gamma.c: 6"]
    assert sum(1 for line in out if line.startswith(("alpha.c:", "beta.c:", "gamma.c:"))) == 23
    assert "alpha.c:3:5: 'thing' undeclared (first use in this function)" in out
    assert "23x 'thing' undeclared (first use in this function)" in out
    assert "+3 more: blq errors make:1 -n 23" in out
    assert "gcc -Wall" not in done.stdout
    assert len(done.stdout.encode()) <= len((project / "build.log").read_bytes()) / 2


def test_piped_run_prints_the_same_report(project):
    blq(project, "init")
    blq(project, "commands", "register", "make", "./build.sh")

    done = blq(project, "run", "make")

    assert done.returncode == 2
    assert done.stdout.startswith("FAIL exit=2 errors=23 warnings=0 ref=make:1\n")


def test_short_log_is_printed_whole(project):
    done = blq(project, "exec", "--name", "say", "echo", "hi")

    assert done.stdout == "hi\nOK exit=0 errors=0 warnings=0 ref=say:1\n"


def test_long_passing_log_is_one_line_and_names_the_log(project):
    done = blq(project, "exec", "--name", "seq", "seq", "500")

    assert done.stdout.splitlines() == [
        "OK exit=0 errors=0 warnings=0 ref=seq:1",
        "500 log lines: blq output seq:1",
    ]


def test_failure_without_parsed_errors_shows_the_end_of_the_log(project):
    done = blq(project, "exec", "--name", "sh", "seq 500; exit 3")

    out = done.stdout.splitlines()
    assert done.returncode == 3
    assert out[0] == "FAIL exit=3 errors=0 warnings=0 ref=sh:1"
    assert "500" in out and "1" not in out
    assert out[-1] == "500 log lines: blq output sh:1"


def test_terminal_output_is_unchanged(project):
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-m", "blq", "exec", "./build.sh"], cwd=project, stdout=slave
    )
    os.close(slave)
    seen = b""
    try:
        while chunk := os.read(master, 65536):
            seen += chunk
    except OSError:
        pass
    proc.wait()
    os.close(master)

    assert seen.decode().replace("\r\n", "\n") == (project / "build.log").read_text()


# ── Item 3: one flag for the raw log ─────────────────────────────────


def test_raw_flag_gives_the_log_through_a_pipe(project):
    done = exec_build(project, "--raw")

    assert done.stdout == (project / "build.log").read_text()
    assert done.returncode == 2


def test_generated_hook_scripts_ask_for_the_raw_log(project):
    """A hook or CI log is piped too, and a person reads it."""
    blq(project, "init")
    blq(project, "commands", "register", "make", "./build.sh")
    done = blq(project, "hooks", "generate", "make")

    assert done.returncode == 0, done.stderr
    script = (project / ".bird" / "hooks" / "make.sh").read_text()
    assert 'BLQ_CMD="blq run --raw make' in script


# ── Item 5 and 7: blq output ─────────────────────────────────────────


def test_output_works_after_a_cli_run(project):
    exec_build(project)

    done = blq(project, "output", "make:1")

    assert "gcc -Wall" in done.stdout, done


def test_output_is_the_last_50_lines_without_trailing_spaces(project):
    exec_build(project)

    out = blq(project, "output", "make:1").stdout.splitlines()

    assert len(out) == 51
    assert out[-1] == "42 earlier lines: blq output make:1 --head 92 (or --grep PATTERN)"
    assert not any(line != line.rstrip() for line in out)


def test_output_head_and_tail_limit_the_lines_after_grep(project):
    exec_build(project)

    head = blq(project, "output", "make:1", "-g", "error:", "-H", "2").stdout.splitlines()
    tail = blq(project, "output", "make:1", "-g", "error:", "-t", "2").stdout.splitlines()

    assert "alpha.c:3:5" in head[0] and "alpha.c:4:5" in head[1]
    assert "gamma.c:7:5" in tail[0] and "gamma.c:8:5" in tail[1]
    assert len(head) == len(tail) == 3
    assert "21 more" in head[2] and "blq output make:1" in head[2]


def test_output_stops_at_8000_bytes_unless_asked(project):
    blq(project, "exec", "--name", "wide", "python3 -c 'for i in range(40): print(\"x\"*1000)'")

    done = blq(project, "output", "wide:1")
    wide = blq(project, "output", "wide:1", "--max-bytes", "100000")

    assert len(done.stdout.encode()) <= 8000
    assert "--max-bytes" in done.stdout.splitlines()[-1]
    assert len(wide.stdout.splitlines()) == 40


def test_output_says_how_to_keep_a_log_that_was_not_kept(project):
    blq(project, "exec", "--name", "quiet", "true")

    done = blq(project, "output", "quiet:1")

    assert len(done.stdout.splitlines()) == 1
    assert "--keep-raw" in done.stdout


# ── Item 6: events, errors, query ────────────────────────────────────

SHORT = {"ref", "severity", "ref_file", "ref_line", "ref_column", "message"}


@pytest.mark.parametrize("verb", [["events"], ["errors"], ["query", "-f", "severity='error'"]])
def test_listed_events_hold_short_columns(project, verb):
    exec_build(project)

    done = blq(project, *verb, "--json")

    rows = json.loads(done.stdout)
    assert rows and set(rows[0]) <= SHORT, set(rows[0])


@pytest.mark.parametrize("verb", ["events", "errors"])
def test_listing_cut_by_the_row_limit_names_the_next_command(project, verb):
    exec_build(project)

    done = blq(project, verb, "make:1", "-n", "5")

    assert done.stdout.splitlines()[-1] == f"5 of 23 shown: blq {verb} make:1 -n 23"


@pytest.mark.parametrize("verb", [["errors", "-n", "500"], ["query", "-s", "*"]])
def test_listing_is_cut_at_16000_bytes_at_a_row(project, verb):
    blq(
        project,
        "exec",
        "--name",
        "many",
        "python3 -c 'for i in range(400): print(f\"a.c:{i+1}:1: error: bad thing {i}\")'",
    )

    done = blq(project, *verb, "--json")

    assert len(done.stdout.encode()) <= 16000
    rows = json.loads(done.stdout)
    assert 0 < len(rows) < 400
    assert f"{len(rows)} of 400" in done.stderr
    assert "-f" in done.stderr or "filter" in done.stderr


def test_empty_listing_is_one_line_that_names_a_command(project):
    blq(project, "exec", "--name", "ok", "true")

    for args in (["errors"], ["query", "-f", "severity='error'"]):
        out = blq(project, *args).stdout.splitlines()
        assert len(out) == 1 and "blq history" in out[0], out


def test_failed_test_is_named_by_an_id_that_can_be_run(project):
    (project / "test_thing.py").write_text("def test_broken():\n    assert 1 + 1 == 3\n")
    cmd = f"{sys.executable} -m pytest -q -rf --tb=no -p no:cacheprovider test_thing.py"

    done = blq(project, "exec", "--name", "t", cmd)

    assert any(
        line.startswith("test_thing.py::test_broken: ") for line in done.stdout.splitlines()
    ), done.stdout


def test_output_that_finds_nothing_names_the_next_command(project):
    exec_build(project)

    no_match = blq(project, "output", "make:1", "-g", "zzz-absent")
    no_run = blq(project, "output", "make:9")

    assert no_match.stdout.splitlines() == [
        "no line matched; the end of the log: blq output make:1"
    ]
    assert "blq history" in no_run.stderr
