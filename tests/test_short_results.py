"""The command line gives short results through a pipe.

An agent pays for every byte of a result on each later request, so a result that
is longer than the plain command's makes blq cost more than not using it.
"""

import json
import os
import pathlib
import pty
import re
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
    assert "RUN ref" not in done.stdout  # a short run prints no start line
    assert done.returncode == 2
    assert out.pop() == "FAIL exit=2 errors=23 warnings=0 ref=make:1"  # the ref is the last line
    assert out[0:3] == ["alpha.c: 9", "beta.c: 8", "gamma.c: 6"]
    # all 23 errors have a line: the byte limit, not a count of 20, cuts a report
    listed = [line for line in out if re.match(r"(alpha|beta|gamma)\.c:\d+:5: '", line)]
    assert len(listed) == 23
    assert "alpha.c:3:5: 'thing' undeclared (first use in this function)" in out
    assert "23x 'thing' undeclared (first use in this function)" in out
    assert "more: blq errors" not in done.stdout
    assert "gcc -Wall" not in "\n".join(listed)  # only the log tail may hold such lines
    assert len(done.stdout.encode()) <= len((project / "build.log").read_bytes()) / 2


def test_explicit_error_limit_still_caps_the_report(project):
    done = exec_build(project, "--error-limit", "20")

    out = done.stdout.splitlines()
    assert sum(1 for line in out if re.match(r"(alpha|beta|gamma)\.c:\d+:5: '", line)) == 20
    assert "+3 more: blq errors make:1 -n 23" in out


def test_piped_run_prints_the_same_report(project):
    blq(project, "init")
    blq(project, "commands", "register", "make", "./build.sh")

    done = blq(project, "run", "make")

    assert done.returncode == 2
    assert done.stdout.endswith("FAIL exit=2 errors=23 warnings=0 ref=make:1\n")
    assert "alpha.c: 9" in done.stdout


def test_short_log_is_printed_whole(project):
    done = blq(project, "exec", "--name", "say", "echo", "hi")

    assert done.stdout == "hi\nOK exit=0 errors=0 warnings=0 ref=say:1\n"


def test_long_passing_log_is_one_line_and_names_the_log(project):
    done = blq(project, "exec", "--name", "seq", "seq", "3000")

    assert done.stdout.splitlines() == [
        "3000",
        "3000 log lines: blq output seq:1",
        "OK exit=0 errors=0 warnings=0 ref=seq:1",
    ]


def test_failure_without_parsed_errors_shows_the_end_of_the_log(project):
    done = blq(project, "exec", "--name", "sh", "seq 3000; exit 3")

    out = done.stdout.splitlines()
    assert done.returncode == 3
    assert out[-1] == "FAIL exit=3 errors=0 warnings=0 ref=sh:1"
    assert "3000" in out and "1" not in out
    assert out[-2] == "3000 log lines: blq output sh:1"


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

    done = blq(project, *verb, "--json", "--max-bytes", "16000")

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

    done = blq(project, "exec", "--name", "t", "--display", "highlights", cmd)

    assert any(
        line.startswith("test_thing.py::test_broken - ") for line in done.stdout.splitlines()
    ), done.stdout
    again = subprocess.run(  # the printed id runs that test
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            "test_thing.py::test_broken",
        ],
        cwd=project,
        capture_output=True,
        text=True,
    )
    assert "1 failed" in again.stdout, again.stdout


def test_output_that_finds_nothing_names_the_next_command(project):
    exec_build(project)

    no_match = blq(project, "output", "make:1", "-g", "zzz-absent")
    no_run = blq(project, "output", "make:9")

    assert no_match.stdout.splitlines() == [
        "no line matched; the end of the log: blq output make:1"
    ]
    assert "blq history" in no_run.stderr


# ── Review round: findings 1 to 7 of the review of #66 ───────────────


def run_in_pipe(project, name, script):
    """Start a piped exec; return the process after its first output line."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "blq", "exec", "--name", name, "--", "sh", "-c", script],
        cwd=project,
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ},
    )
    return proc, proc.stdout.readline().strip()


def test_piped_exec_names_its_log_before_the_command_ends(project):
    """A watcher that kills a long run must still get a ref (finding 1)."""
    proc, first = run_in_pipe(project, "k", "echo started-marker; sleep 30")
    try:
        assert first == "RUN ref=k:1 log: blq output k:1"
        live = blq(project, "output", "k:1")  # the run goes on
        assert "started-marker" in live.stdout, live
    finally:
        proc.terminate()
        rest = proc.communicate(timeout=20)[0]

    assert "started-marker" not in rest  # live output stays off in a pipe
    assert rest.strip() == "KILLED exit=143 ref=k:1 log: blq output k:1"
    assert "started-marker" in blq(project, "output", "k:1").stdout


def test_a_killed_piped_exec_is_never_0_bytes(project):
    done = subprocess.run(
        [
            "timeout",
            "4",
            sys.executable,
            "-m",
            "blq",
            "exec",
            "--name",
            "k",
            "--",
            "sh",
            "-c",
            "echo started-marker; sleep 30",
        ],
        cwd=project,
        capture_output=True,
        text=True,
    )

    assert "ref=k:1" in done.stdout and "blq output k:1" in done.stdout, done


def _note_command(out):
    note = out.strip().splitlines()[-1]
    return note.split(": ", 1)[1].replace(" (or --grep PATTERN)", "").split()[1:]


@pytest.mark.parametrize("flag", ["--head", "--tail"])
def test_byte_cut_note_keeps_the_line_limit(project, flag):
    """The command in a note must return what the note says (finding 2)."""
    blq(project, "exec", "--name", "big", "python3 -c 'for i in range(600): print(\"x\"*60, i)'")
    first = blq(project, "output", "big:1", flag, "500")
    command = _note_command(first.stdout)

    again = blq(project, *command)

    assert "cut at 8000 bytes" in first.stdout
    assert flag in command
    assert "cut at" not in again.stdout
    assert len(again.stdout.splitlines()) == 501  # 500 lines and the note on the other 100


def test_grep_note_keeps_context_and_case(project):
    """The "more lines" note must return the lines it counts (finding 3)."""
    blq(project, "exec", "--name", "g", "python3 -c 'for i in range(400): print(\"hit\", i)'")
    first = blq(project, "output", "g:1", "-g", "hit", "-C", "1", "--no-ignore-case")
    note = first.stdout.strip().splitlines()[-1]
    command = note.split(": ", 1)[1].split()[1:]

    assert "-C 1" in note and "--no-ignore-case" in note, note
    again = blq(project, *command)
    count = int(note.split()[0])
    assert len(again.stdout.splitlines()) >= count


def test_failure_report_ends_with_the_log_tail_and_names_the_log(project):
    """One parsed error must not hide the failure that is not parsed (finding 4)."""
    script = 'echo "a.c:1:1: error: harmless"; seq 3000; echo "FATAL linker exploded"; exit 3'
    done = blq(project, "exec", "--name", "x", script)

    out = done.stdout.splitlines()
    assert done.returncode == 3
    assert "FATAL linker exploded" in out
    assert "blq output x:1" in out[-2]
    assert out[-1].startswith("FAIL exit=3 ")
    tail = out[out.index("FATAL linker exploded") - 9 :]
    assert len(tail) <= 12


def test_report_tail_is_cut_per_line_at_200_characters(project):
    done = blq(project, "exec", "--name", "w", "python3 -c 'print(\"y\"*5000)'; exit 1")

    assert max(len(line) for line in done.stdout.splitlines()) <= 203


def test_stored_logs_have_a_default_limit(project):
    from blq.user_config import UserConfig

    assert UserConfig().max_log_mb == 200


def test_stored_logs_stay_under_the_limit(project, tmp_path):
    config = tmp_path / "xdg" / "blq" / "config.toml"
    config.parent.mkdir(parents=True)
    config.write_text("[storage]\nmax_log_mb = 1\n")
    make = "python3 -c 'import random; [print(random.random()) for _ in range(40000)]'"
    for _ in range(6):
        blq(project, "exec", "--name", "r", make, XDG_CONFIG_HOME=str(tmp_path / "xdg"))

    blobs = sum(
        f.stat().st_size
        for f in (project / ".bird").rglob("*")
        if f.is_file() and "blobs" in f.parts
    )
    newest = blq(project, "output", "r:6", "-t", "1")
    oldest = blq(project, "output", "r:1")

    assert 0 < blobs <= 1.2 * 1024 * 1024, blobs
    assert newest.stdout.strip()
    assert "no log stored" in oldest.stdout


def test_cut_note_of_a_listing_names_max_bytes(project):
    blq(
        project,
        "exec",
        "--name",
        "many",
        "python3 -c 'for i in range(400): print(f\"a.c:{i+1}:1: error: bad thing {i}\")'",
    )

    done = blq(project, "errors", "-n", "500", "--json", "--max-bytes", "16000")

    assert "--max-bytes" in done.stderr


def test_all_fields_flag_gives_every_field_of_an_event(project):
    exec_build(project)

    done = blq(project, "errors", "--json", "--all-fields")

    assert set(json.loads(done.stdout)[0]) - SHORT, done.stdout


def test_changelog_marks_script_breaking_changes():
    text = (pathlib.Path(__file__).parent.parent / "CHANGELOG.md").read_text()
    section = text.split("## Unreleased", 1)[1].split("\n## ", 1)[0]

    assert "**Breaking" in section
    assert "--raw" in section and "--max-bytes 0" in section and "--all-fields" in section
    guide = (pathlib.Path(__file__).parent.parent / "docs" / "query-guide.md").read_text()
    assert "blq query --csv > errors.csv" not in guide
