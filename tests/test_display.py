"""`--display raw|highlights|summary|auto`: blq is transparent for short output.

An agent that runs `blq exec pytest -q` must not be worse off than with `pytest -q`.
These tests pin what each mode prints, which source wins, and that the command's
own exit code and bytes survive.
"""

import os
import pty
import re
import subprocess
import sys

import pytest

PYTEST = f"{sys.executable} -m pytest -q -p no:asyncio -p no:cacheprovider"
PASS_LINE = re.compile(r"^40 passed in [\d.]+s$")
HEAD = re.compile(r"^(OK|FAIL) exit=\d+ errors=\d+ warnings=\d+ ref=\S+$")


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "proj"
    path.mkdir()
    (path / "test_pass.py").write_text(
        "import pytest\n"
        "@pytest.mark.parametrize('i', range(40))\n"
        "def test_ok(i):\n    assert i >= 0\n"
    )
    (path / "test_one.py").write_text("def test_a():\n    assert 1 + 1 == 3, 'arith is broken'\n")
    (path / "test_many.py").write_text(
        "".join(
            f"def test_f{i}():\n    assert {i} == {i + 1}, 'value {i} mismatch'\n"
            for i in range(60)
        )
    )
    (path / "wide.sh").write_text(
        "#!/bin/sh\n"
        "rule() { printf '=%.0s' $(seq 1 $1); }\n"
        'echo "$(rule 150) wide $(rule 30)"\n'
        'echo "COLUMNS=${COLUMNS-unset}"\nexit 4\n'
    )
    (path / "wide.sh").chmod(0o755)
    return path


def blq(cwd, *args, env=None, drop=()):
    base = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "BLQ_DISPLAY", *drop)}
    base["XDG_CONFIG_HOME"] = str(cwd.parent / "xdg")
    base.pop("BLQ_ACTIVE_ROOT", None)
    return subprocess.run(
        [sys.executable, "-m", "blq", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env={**base, **(env or {})},
    )


def plain(cwd, command):
    base = {k: v for k, v in os.environ.items() if k != "COLUMNS"}
    return subprocess.run(command, shell=True, cwd=cwd, capture_output=True, text=True, env=base)


def run(project, mode, command, **kw):
    flags = ["--display", mode] if mode else []
    return blq(project, "exec", "--name", "t", *flags, command, **kw)


# ── raw ──────────────────────────────────────────────────────────────


def test_raw_adds_no_byte_and_keeps_the_exit_code(project):
    direct = plain(project, "./wide.sh")
    done = run(project, "raw", "./wide.sh")

    assert done.stdout == direct.stdout
    assert done.returncode == direct.returncode == 4


def test_raw_does_not_set_columns_and_other_modes_do(project):
    assert "COLUMNS=unset" in run(project, "raw", "./wide.sh").stdout
    for mode in ("highlights", "summary", None):
        done = run(project, mode, "./wide.sh", env={"BLQ_DISPLAY_BYTES": "1000000"})
        assert "COLUMNS=200" in done.stdout or mode == "summary", mode


def test_raw_pytest_has_the_line_widths_of_plain_pytest(project):
    direct = plain(project, f"{PYTEST} test_one.py")
    done = run(project, "raw", f"{PYTEST} test_one.py")

    assert done.returncode == direct.returncode == 1
    assert max(map(len, done.stdout.splitlines())) == max(map(len, direct.stdout.splitlines()))


def test_raw_flag_and_display_raw_are_the_same(project):
    one = blq(project, "exec", "--name", "t", "--raw", "./wide.sh")
    two = run(project, "raw", "./wide.sh")

    assert one.stdout == two.stdout and one.returncode == two.returncode == 4


def test_a_terminal_gets_raw_by_default(project):
    master, slave = pty.openpty()
    proc = subprocess.Popen(
        [sys.executable, "-m", "blq", "exec", "./wide.sh"],
        cwd=project,
        stdout=slave,
        env={
            **{k: v for k, v in os.environ.items() if k != "COLUMNS"},
            "XDG_CONFIG_HOME": str(project.parent / "xdg"),
        },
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

    assert seen.decode().replace("\r\n", "\n") == plain(project, "./wide.sh").stdout
    assert code == 4


# ── auto ─────────────────────────────────────────────────────────────


def test_auto_prints_a_short_log_whole_and_then_one_line(project):
    done = blq(project, "exec", "--name", "say", "echo", "hi")

    assert done.stdout == "hi\nOK exit=0 errors=0 warnings=0 ref=say:1\n"


def test_auto_adds_one_line_to_a_passing_pytest_run(project):
    direct = plain(project, f"{PYTEST} test_pass.py")
    done = run(project, None, f"{PYTEST} test_pass.py")

    lines = done.stdout.splitlines()
    assert HEAD.match(lines[-1])
    # the progress line is padded to the terminal width: compare it without its spaces
    squeeze = lambda text: re.sub(r"in [\d.]+s", "in Ns", re.sub(" +", " ", text))  # noqa: E731
    assert squeeze("\n".join(lines[:-1]) + "\n") == squeeze(direct.stdout)
    assert PASS_LINE.match(lines[-2])


def test_auto_prints_a_failing_make_log_whole_with_one_added_line(project):
    (project / "Makefile").write_text(
        "all:\n\t@echo 'gcc -c a.c'\n\t@echo \"a.c:3:5: error: 'x' undeclared\" >&2\n\t@false\n"
    )
    direct = plain(project, "make 2>&1")
    done = run(project, None, "make")

    assert len(done.stdout.splitlines()) == len(direct.stdout.splitlines()) + 1
    assert done.stdout.splitlines()[-1].startswith("FAIL exit=2 ")
    assert done.returncode == 2


def test_auto_through_a_pipe_goes_to_highlights_over_the_limit(project):
    done = run(project, None, f"{PYTEST} test_many.py", env={"BLQ_DISPLAY_BYTES": "4000"})

    assert done.returncode == 1
    assert "60 failed in" in done.stdout
    # the report limit is 12,000 bytes, and a report is far shorter than its log
    assert len(done.stdout.encode()) <= 12000
    assert len(done.stdout.encode()) < len(plain(project, f"{PYTEST} test_many.py").stdout.encode())
    assert HEAD.match(done.stdout.splitlines()[-1])


def test_limit_counts_the_filler_after_it_is_shortened(project):
    """A 200-column rule must not push a short log over the limit."""
    line = "=" * 190
    command = f"python3 -c \"print('{line}')\""
    done = run(project, None, command, env={"BLQ_DISPLAY_BYTES": "300"})

    out = done.stdout.splitlines()
    assert len(out) == 2 and set(out[0]) == {"="} and len(out[0]) <= 80


def test_the_stored_log_keeps_the_filler(project):
    run(project, None, "python3 -c \"print('=' * 190)\"")
    stored = blq(project, "output", "t:1").stdout

    assert "=" * 190 in stored


FIXTURE_LINES = [
    "    def f():",
    "        x = 1" + " " * 96 + "# trailing comment far right",
    "| col a | col b |",
    "|-------|" + "-" * 82 + "|",
    "+" + "-" * 98 + "+",
    "--- a/f",
    "-        old" + " " * 82 + "x",
    '    assert "a        ' + "-" * 76 + '   b" == "a b"',
    'E   AssertionError: "' + "=" * 96 + '" != "="',
    "line   with   trailing spaces   ",
]


def test_text_that_is_not_filler_prints_as_plain_in_auto(project):
    """A compared string of 96 '=' or a gap inside code must not change (review F1)."""
    script = project / "c1.sh"
    script.write_text("".join(f"printf '%s\\n' '{line}'\n" for line in FIXTURE_LINES))
    direct = plain(project, "sh c1.sh")
    done = run(project, None, "sh c1.sh")

    assert done.stdout.splitlines()[:-1] == direct.stdout.splitlines()
    assert done.stdout.startswith(direct.stdout)


def test_a_header_and_a_progress_line_still_shorten():
    from blq.short import shorten_filler

    header = "=" * 90 + " short test summary info " + "=" * 90
    progress = "." * 40 + " " * 150 + "[ 50%]"

    assert len(shorten_filler(header)) == 80 and "short test summary info" in shorten_filler(header)
    assert len(shorten_filler(progress)) == 80 and shorten_filler(progress).endswith("[ 50%]")
    assert shorten_filler("=" * 190) == "=" * 80


def test_only_a_header_or_a_progress_line_changes():
    from blq.short import shorten_filler

    for line in FIXTURE_LINES:
        assert shorten_filler(line) == line, line


# ── highlights and summary ───────────────────────────────────────────


@pytest.mark.parametrize("mode", ["highlights", "summary"])
def test_pass_holds_the_tool_last_line_and_ends_with_the_ref(mode, project):
    done = run(project, mode, f"{PYTEST} test_pass.py")

    lines = done.stdout.splitlines()
    assert any(PASS_LINE.match(line) for line in lines)
    assert HEAD.match(lines[-1]) and lines[-1].startswith("OK ")
    assert len([line for line in lines if "ref=" in line]) == 1
    assert done.returncode == 0


def test_summary_is_the_tool_line_and_the_status_line(project):
    done = run(project, "summary", f"{PYTEST} test_one.py")

    lines = done.stdout.splitlines()
    assert len(lines) == 2
    assert re.match(r"^1 failed in [\d.]+s$", lines[0])
    assert lines[1].startswith("FAIL exit=1 errors=1 ")
    assert done.returncode == 1


def test_highlights_hold_the_failure_detail_lines(project):
    done = run(project, "highlights", f"{PYTEST} test_one.py")

    lines = done.stdout.splitlines()
    assert "E       AssertionError: arith is broken" in lines
    assert "E       assert (1 + 1) == 3" in lines
    assert any(re.match(r"^1 failed in [\d.]+s$", line) for line in lines)
    assert lines[-1].startswith("FAIL exit=1 ")
    # the list is unique; a block is verbatim, so its blank and rule lines may repeat
    listed = lines[: next(i for i, line in enumerate(lines) if line.startswith("--- "))]
    assert len(listed) == len(set(listed)), "a line appears twice"
    assert len([line for line in lines if line.startswith("--- ")]) == len(
        {line for line in lines if line.startswith("--- ")}
    ), "a block is printed twice"


def test_highlights_cut_the_details_at_a_limit_and_name_the_rest(project):
    done = run(project, "highlights", f"{PYTEST} test_many.py")

    text = done.stdout
    assert "E       AssertionError: value 0 mismatch" in text
    assert "60 failed in" in text
    assert "blq output t:1" in text
    assert len(text.encode()) <= 12000
    assert len(text.encode()) < len(plain(project, f"{PYTEST} test_many.py").stdout.encode())
    headers = [line for line in text.splitlines() if line.startswith("--- ")]
    assert len(headers) == len(set(headers)), "a block is printed twice"
    listed = text.splitlines()[: text.splitlines().index(headers[0])]
    assert len(listed) == len(set(listed))


def test_highlights_of_a_failing_make_keep_its_error_and_ref_last(project):
    (project / "Makefile").write_text(
        "all:\n\t@echo \"a.c:3:5: error: 'x' undeclared\" >&2\n\t@false\n"
    )
    done = run(project, "highlights", "make")

    assert "a.c:3:5: 'x' undeclared" in done.stdout
    assert done.stdout.splitlines()[-1].startswith("FAIL exit=2 ")


# ── precedence and bad values ────────────────────────────────────────


def write_config(project, value):
    conf = project.parent / "xdg" / "blq"
    conf.mkdir(parents=True, exist_ok=True)
    (conf / "config.toml").write_text(f'[run]\ndisplay = "{value}"\n')


def test_flag_beats_env_beats_config_beats_auto(project):
    command = "echo hi; echo there"
    assert run(project, None, command).stdout.startswith("hi\nthere\nOK")  # auto

    write_config(project, "summary")
    assert run(project, None, command).stdout.splitlines() == [
        "there",
        "OK exit=0 errors=0 warnings=0 ref=t:2",
    ]
    done = run(project, None, command, env={"BLQ_DISPLAY": "raw"})
    assert done.stdout == "hi\nthere\n"  # env over config
    done = run(project, "summary", command, env={"BLQ_DISPLAY": "raw"})
    assert done.stdout.splitlines()[0] == "there"  # flag over env


@pytest.mark.parametrize("source", ["flag", "env", "config"])
def test_a_wrong_value_warns_and_the_command_still_runs(source, project):
    command = "echo hi; exit 7"
    if source == "flag":
        done = run(project, "bogus", command)
    elif source == "env":
        done = run(project, None, command, env={"BLQ_DISPLAY": "bogus"})
    else:
        write_config(project, "bogus")
        done = run(project, None, command)

    assert done.returncode == 7
    assert "hi" in done.stdout
    assert "bogus" in done.stderr and "auto" in done.stderr


def test_flags_that_disagree_exit_2_with_one_line_and_run_nothing(project):
    marker = project / "ran"
    done = blq(project, "exec", "--raw", "--summary", f"touch {marker}")

    assert done.returncode == 2
    assert len(done.stderr.strip().splitlines()) == 1
    assert "--raw" in done.stderr and "--summary" in done.stderr
    assert not marker.exists()
    done = blq(project, "exec", "--raw", "--display", "highlights", f"touch {marker}")
    assert done.returncode == 2 and not marker.exists()


def test_summary_flag_equals_display_summary(project):
    one = blq(project, "exec", "--name", "t", "--summary", f"{PYTEST} test_one.py")
    two = run(project, "summary", f"{PYTEST} test_one.py")

    def same(text):  # the run number and the timing differ between two runs
        return re.sub(r"in [\d.]+s", "in Ns", re.sub(r"t:\d+", "t:N", text))

    assert same(one.stdout) == same(two.stdout)


def test_compact_still_parses_and_is_marked_deprecated(project):
    done = blq(project, "exec", "--compact", "never", "echo", "hi")
    helped = blq(project, "exec", "--help")

    assert done.returncode == 0
    assert re.search(r"--compact.*?deprecated", helped.stdout, re.S | re.I)


@pytest.mark.parametrize("mode", ["raw", "highlights", "summary", None])
def test_the_exit_code_is_the_commands_own(mode, project):
    assert run(project, mode, "exit 9").returncode == 9
    assert run(project, mode, "true").returncode == 0


def test_json_and_quiet_keep_their_behaviour(project):
    as_json = blq(project, "exec", "--json", "echo", "hi")
    quiet = blq(project, "exec", "--quiet", "echo", "hi")

    assert as_json.stdout.lstrip().startswith("{")
    assert quiet.stdout == ""


def test_stderr_stays_merged_with_stdout(project):
    done = run(project, "raw", "echo to-err >&2")

    assert done.stdout == "to-err\n"


# ── the start line ───────────────────────────────────────────────────


def test_a_short_piped_run_prints_no_start_line(project):
    done = run(project, None, "echo hi")

    assert "RUN ref" not in done.stdout


def test_changelog_marks_the_changed_default_through_a_pipe():
    import pathlib

    text = (pathlib.Path(__file__).parent.parent / "CHANGELOG.md").read_text()
    section = text.split("## Unreleased", 1)[1].split("\n## ", 1)[0]

    assert "--display" in section and "BLQ_DISPLAY" in section
    assert "pipe" in section
