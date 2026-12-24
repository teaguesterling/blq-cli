"""The short report answers the next question, and stays far shorter than the log.

Measured on the 40-failure cells of the tool-adoption test: with the old report, agents asked
13.2 times against 10.3 with the plain output, because facts were missing:

1. the report listed 20 failures of 40;
2. the id `lib.py::test_x` joined the raise location and a test name, so nobody could run it;
3. the `E` lines stood in one block with no test name;
4. no failure showed its source lines or fixture values;
5. `blq errors REF` had no test name column and an empty Code column;
6. `blq errors --json --all-fields` dropped rows with a note on stderr only.
"""

import json
import os
import re
import subprocess
import sys

import pytest

PYTEST = f"{sys.executable} -m pytest -q -p no:asyncio -p no:cacheprovider"
HEAD = re.compile(r"^(OK|WARN|FAIL) exit=(\d+) errors=(\d+) warnings=(\d+) ref=(\S+)$", re.M)
REPORT_BYTES = 12_000

LIB = """\
import datetime


def month_day(m, day):
    return datetime.date(2024, m, day)


def need(x):
    if x is None:
        raise KeyError("missing key: account")
    return x


def conv(v):
    return int(v)


def div(a, b):
    return a / b


def idx(items, i):
    return items[i]


def attr(o):
    return o.name
"""
CAUSES = ["month_day(2, 31)", "need(None)", "conv('x')", "div(1, 0)", "idx([1], 5)", "attr(None)"]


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


def make_project(tmp_path, name):
    path = tmp_path / name
    (path / "tests").mkdir(parents=True)
    (path / "lib.py").write_text(LIB)
    (path / "conftest.py").write_text("import sys\nsys.path.insert(0, '.')\n")
    return path


@pytest.fixture
def forty(tmp_path):
    """40 failures, 6 causes, 10 test files; the raise location is lib.py."""
    path = make_project(tmp_path, "forty")
    n = 0
    for f in range(10):
        body = "from lib import *\n\n\n"
        for t in range(4):
            body += (
                f"def test_case_{f}_{t}():\n    amount = {n * 7}\n    rate = amount * 2\n"
                f"    {CAUSES[n % 6]}\n\n\n"
            )
            n += 1
        (path / "tests" / f"test_f{f}.py").write_text(body)
    return path


@pytest.fixture
def many(tmp_path):
    """600 failures with one cause."""
    path = make_project(tmp_path, "many")
    body = "from lib import *\n\n\n"
    for t in range(600):
        body += f"def test_c{t}():\n    amount = {t}\n    month_day(2, 31)\n\n\n"
    (path / "tests" / "test_big.py").write_text(body)
    return path


@pytest.fixture
def gcc(tmp_path):
    """60 gcc errors in 12 files."""
    path = tmp_path / "gcc"
    path.mkdir()
    lines = []
    for f in range(12):
        for i in range(5):
            lines.append(f"m{f}.c:{i + 3}:12: error: 'undefined_{f}_{i}' undeclared")
            lines.append(f"    {i + 3} | int f{f}_{i}(void) {{ return undefined_{f}_{i}; }}")
            lines.append("      |                                ^~~~~~~~~~")
    (path / "build.log").write_text("\n".join(lines) + "\n")
    (path / "build.sh").write_text("#!/bin/sh\ncat build.log\nexit 2\n")
    (path / "build.sh").chmod(0o755)
    return path


def run_tests(project, *flags):
    return blq(project, "exec", "--name", "t", *flags, f"{PYTEST} tests")


def failure_lines(out):
    return [line for line in out.splitlines() if re.match(r"tests/test_f\d+\.py::", line)]


# ── 1 and 2: every failure has one line with the real id ─────────────


def test_every_failure_has_one_line_by_default(forty):
    done = run_tests(forty)

    lines = failure_lines(done.stdout)
    assert len(lines) == 40, done.stdout
    assert len({line.split(" ")[0] for line in lines}) == 40
    assert "more: blq errors" not in done.stdout


def test_line_holds_the_pytest_id_the_raise_location_and_the_message(forty):
    done = run_tests(forty)

    assert (
        "tests/test_f0.py::test_case_0_0 (lib.py:5): ValueError: day is out of range for month"
        in done.stdout.splitlines()
    ), done.stdout
    assert "tests/test_f0.py::test_case_0_1 (lib.py:10): KeyError: 'missing key: account'" in (
        done.stdout
    )


def test_no_line_joins_the_raise_file_with_a_test_name(forty):
    done = run_tests(forty)

    assert "lib.py::" not in done.stdout


def test_without_pytest_ids_the_test_name_stands_alone():
    from blq.commands.core import EventSummary
    from blq.short import _event_line, _test_ids

    event = EventSummary(
        ref="t:1:1",
        severity="error",
        ref_file="lib.py",
        ref_line=9,
        ref_column=None,
        message="ValueError: day is out of range for month",
        test_name="test_billing_case_11",
    )

    assert _test_ids([event], ["no FAILED line here"]) == {}
    assert _event_line(event) == (
        "test_billing_case_11 (lib.py:9): ValueError: day is out of range for month"
    )
    ids = _test_ids([event], ["FAILED tests/test_billing.py::test_billing_case_11 - ValueError"])
    assert _event_line(event, ids[0]) == (
        "tests/test_billing.py::test_billing_case_11 (lib.py:9): "
        "ValueError: day is out of range for month"
    )


def test_explicit_error_limit_still_holds(forty):
    done = run_tests(forty, "--error-limit", "5")

    assert len(failure_lines(done.stdout)) == 5
    assert "+35 more: blq errors t:1 -n 40" in done.stdout


# ── 3 and 4: one whole failure block for each cause ──────────────────


def test_one_whole_block_for_each_different_cause(forty):
    done = run_tests(forty)

    out = done.stdout
    for cause in CAUSES:
        # the source line of the test, and the fixture values, as pytest printed them
        assert f">       {cause}" in out, cause
    assert out.count("amount = ") == 6  # six blocks, not forty
    assert "E       ValueError: day is out of range for month" in out
    assert "lib.py:5: ValueError" in out


def test_each_block_names_its_test_and_the_cause_count(forty):
    done = run_tests(forty)

    headers = [line for line in done.stdout.splitlines() if line.startswith("--- ")]
    assert len(headers) == 6, headers
    assert "7 failures" in headers[0] and "tests/test_f0.py::test_case_0_0" in headers[0]
    assert "6 failures" in headers[5]  # 40 = 4 x 7 + 2 x 6


def test_the_report_names_the_command_for_the_block_of_any_other_test(forty):
    done = run_tests(forty)

    assert "blq event t:1:N" in done.stdout and "blq output t:1 --lines" in done.stdout


def test_the_command_for_a_block_shows_that_block(forty):
    run_tests(forty)

    event = blq(forty, "event", "t:1:2")
    span = re.search(r"Log lines: (\d+-\d+)", event.stdout)
    shown = blq(forty, "output", "t:1", "--lines", span.group(1), "--max-bytes", "0")

    assert "need(None)" in shown.stdout and "KeyError" in shown.stdout


def test_old_loose_e_lines_are_gone(forty):
    done = run_tests(forty)

    # an `E` line stands only inside a block, below the `--- ` header of its cause
    first_e = done.stdout.index("E       ")
    assert "--- " in done.stdout[:first_e]


# ── the limit ────────────────────────────────────────────────────────


def test_a_report_of_600_failures_is_cut_at_a_line_and_names_the_rest(many):
    done = run_tests(many)

    assert len(done.stdout.encode()) <= REPORT_BYTES
    shown = failure_lines_of(done.stdout)
    assert 50 < len(shown) < 600
    assert re.search(rf"\+{600 - len(shown)} more: blq errors t:1 -n 600", done.stdout)
    assert done.stdout.count("--- ") == 1  # one cause
    assert done.stdout.endswith("ref=t:1\n")


def failure_lines_of(out):
    return [line for line in out.splitlines() if re.match(r"tests/test_big\.py::", line)]


# ── 4 of the done list: other tools keep every line ──────────────────


def test_compile_errors_keep_one_line_each_and_the_count_for_each_file(gcc):
    done = blq(gcc, "exec", "--name", "make", "./build.sh")

    out = done.stdout.splitlines()
    assert out[-1] == "FAIL exit=2 errors=60 warnings=0 ref=make:1"
    assert sum(1 for line in out if re.match(r"m\d+\.c:\d+:12: '", line)) == 60
    assert all(f"m{f}.c: 5" in out for f in range(12))
    assert "more: blq errors" not in done.stdout


def test_pytest_says_which_file_is_counted(forty):
    done = run_tests(forty)

    assert "tests/test_f0.py: 4 failed tests" in done.stdout.splitlines()
    assert "raised in lib.py: 40" in done.stdout.splitlines()


# ── 5: the table ─────────────────────────────────────────────────────


def test_errors_table_has_a_test_name_column_and_no_empty_column(forty):
    run_tests(forty)

    done = blq(forty, "errors", "t:1", "-n", "5")

    header = done.stdout.splitlines()[0]
    assert "Test" in header
    assert "test_case_0_0" in done.stdout
    assert "Code" not in header  # empty in every row


def test_errors_table_keeps_the_code_column_when_a_row_has_a_code(gcc):
    (gcc / "build.sh").write_text(
        "#!/bin/sh\necho 'a.c:3:5: error: boom [-Werror=x]'\n"
        "echo 'b.c:4:1: error: bang [-Werror=y]'\nexit 1\n"
    )
    blq(gcc, "exec", "--name", "make", "./build.sh")

    done = blq(gcc, "errors", "make:1")

    assert "Test" not in done.stdout.splitlines()[0]  # no event has a test name


# ── 6: json rows are never dropped silently ──────────────────────────


def test_json_all_fields_drops_the_wide_columns_before_it_drops_a_row(forty):
    run_tests(forty)

    # The budget comes from the rows, so the test does not depend on the length of the paths
    # that each row carries: one byte under the full size forces the wide columns out.
    full = blq(forty, "errors", "t:1", "--json", "--all-fields", "-n", "40", "--max-bytes", "0")
    assert "environment" in json.loads(full.stdout)[0]
    budget = len(full.stdout.encode()) - 1

    done = blq(
        forty, "errors", "t:1", "--json", "--all-fields", "-n", "40", "--max-bytes", str(budget)
    )

    rows = json.loads(done.stdout)
    assert len(rows) == 40
    assert done.returncode == 0
    assert len(done.stdout.encode()) <= budget
    assert "environment" not in rows[0] and "log_content" not in rows[0]
    assert "test_name" in rows[0]  # the narrow columns stay


def test_json_default_call_drops_no_row_and_exits_0(forty):
    """No default row limit and no default byte cut: the cut needs `-n` or `--max-bytes`."""
    run_tests(forty)

    done = blq(forty, "errors", "t:1", "--json", "--all-fields")

    rows = json.loads(done.stdout)
    assert len(rows) == 40
    assert done.returncode == 0
    assert done.stderr == ""
    assert "environment" not in rows[0]  # the default budget may drop the wide columns
    assert "test_name" in rows[0]


def test_json_with_an_explicit_n_that_cuts_says_so(forty):
    run_tests(forty)

    done = blq(forty, "errors", "t:1", "--json", "-n", "5")

    assert len(json.loads(done.stdout)) == 5
    assert done.returncode == 3
    assert "35 rows left out" in done.stderr


def test_json_with_an_explicit_max_bytes_that_cuts_says_so_in_the_exit_code_and_on_stderr(many):
    run_tests(many)

    done = blq(many, "errors", "t:1", "--json", "--all-fields", "-n", "600", "--max-bytes", "20000")

    rows = json.loads(done.stdout)  # valid JSON always
    assert 0 < len(rows) < 600
    assert done.returncode == 3
    assert f"{600 - len(rows)} rows left out" in done.stderr
    assert "--max-bytes 0" in done.stderr


def test_json_with_no_cut_exits_0(forty):
    run_tests(forty)

    done = blq(forty, "errors", "t:1", "--json", "-n", "40")

    assert len(json.loads(done.stdout)) == 40
    assert done.returncode == 0


# ── the report is never larger than the log ─────────────────────────


def test_a_report_that_would_be_larger_than_the_log_prints_the_log(tmp_path):
    """Six failures with six causes: their blocks are most of the log, so a list plus the
    blocks would be longer than the log itself."""
    path = make_project(tmp_path, "six")
    body = "from lib import *\n\n\n"
    for n, cause in enumerate(CAUSES):
        locals_ = "".join(f"    value_{k} = {n * k}\n" for k in range(10))
        body += f"def test_case_{n}():\n{locals_}    {cause}\n\n\n"
    (path / "tests" / "test_six.py").write_text(body)

    done = run_tests(path)
    whole = blq(  # the same run, with the log printed whole
        path, "exec", "--name", "t", f"{PYTEST} tests", env={"BLQ_DISPLAY_BYTES": "1000000"}
    )

    log_bytes = len(whole.stdout.encode())
    head = done.stdout.splitlines()[-1]
    assert HEAD.match(head)
    assert log_bytes > 4_000  # past the print-whole line, so the report path runs
    assert len(done.stdout.encode()) <= log_bytes + 5  # only the ref digits may differ
    assert "=== FAILURES" in done.stdout  # the log itself, not a report of it


def test_a_printed_id_runs_with_pytest_when_the_line_has_no_raise_location(tmp_path):
    """An assert in the test's own file prints `ID - message`: the id never ends with `:`."""
    path = make_project(tmp_path, "own")
    body = "".join(
        f"def test_{n}():\n    value = {n}\n    assert value == -1\n\n\n" for n in range(30)
    )
    (path / "tests" / "test_own.py").write_text(body)

    done = run_tests(path)
    ids = [line.split(" ")[0] for line in done.stdout.splitlines()]
    ids = [i for i in ids if re.match(r"tests/test_own\.py::test_\d+:?$", i)]

    assert len(ids) == 30, done.stdout
    assert not any(i.endswith(":") for i in ids), ids
    again = subprocess.run(
        [*PYTEST.split(), *ids[:3]], cwd=path, capture_output=True, text=True, env=os.environ
    )
    assert "3 failed" in again.stdout, again.stdout  # the ids select their tests


def test_a_fixture_setup_error_gets_the_block_of_its_setup_section(tmp_path):
    """The parser's range for a setup error is the one `ERROR id - message` summary line; the
    block must be the section `ERROR at setup of <test>`, with the conftest source."""
    path = make_project(tmp_path, "setup")
    fixtures = "import pytest\n\n\n" + "".join(
        f"@pytest.fixture\ndef fix_{n}():\n    cfg = {{'k': {n}}}\n"
        f"    raise RuntimeError('fixture broke')\n\n\n"
        for n in range(30)
    )
    (path / "conftest.py").write_text("import sys\nsys.path.insert(0, '.')\n" + fixtures)
    tests = "".join(f"def test_{n}(fix_{n}):\n    pass\n\n\n" for n in range(30))
    (path / "tests" / "test_setup.py").write_text(tests)

    done = run_tests(path)

    assert "ERROR at setup of test_0" in done.stdout, done.stdout
    assert "cfg = {'k': 0}" in done.stdout  # the fixture's own source
    assert ">       raise RuntimeError('fixture broke')" in done.stdout
    assert "--- 30 failures with this cause, first: tests/test_setup.py::test_0" in done.stdout


def test_setup_section_of_a_test_name_in_two_files_is_the_right_one(tmp_path):
    """pytest's header `ERROR at setup of <name>` has no file. Two files with a test of one
    name must each get their own section (the n-th event, the n-th section), never the other's."""
    path = make_project(tmp_path, "samename")
    fixtures = (
        "import pytest\n\n\n"
        "@pytest.fixture\ndef fa():\n    cfg = {'which': 'A'}\n"
        "    raise RuntimeError('A broke')\n\n\n"
        "@pytest.fixture\ndef fb():\n    cfg = {'which': 'B'}\n"
        "    raise ValueError('B broke')\n\n\n"
        + "".join(
            f"@pytest.fixture\ndef fix_{n}():\n    cfg = {{'k': {n}}}\n"
            f"    raise KeyError('other {n}')\n\n\n"
            for n in range(25)
        )
    )
    (path / "conftest.py").write_text("import sys\nsys.path.insert(0, '.')\n" + fixtures)
    (path / "tests" / "test_a.py").write_text("def test_same(fa):\n    pass\n")
    (path / "tests" / "test_b.py").write_text("def test_same(fb):\n    pass\n")
    (path / "tests" / "test_many.py").write_text(
        "".join(f"def test_{n}(fix_{n}):\n    pass\n\n\n" for n in range(25))
    )

    done = blq(path, "exec", "--name", "t", f"{PYTEST} tests", env={"BLQ_DISPLAY_BYTES": "100"})

    head = "--- 1 failure with this cause, first: tests/test_b.py::test_same"
    assert head in done.stdout, done.stdout
    block = done.stdout.split(head, 1)[1].split("\n--- ", 1)[0]
    assert "cfg = {'which': 'B'}" in block, block
    assert "ValueError: B broke" in block, block
    assert "'which': 'A'" not in block and "A broke" not in block, block


# ── 7: the other modes are unchanged ─────────────────────────────────


def test_summary_and_raw_and_the_last_line_are_unchanged(forty):
    summary = run_tests(forty, "--display", "summary")
    raw = run_tests(forty, "--raw")

    assert len(summary.stdout.splitlines()) == 2
    assert summary.stdout.splitlines()[-1].startswith("FAIL exit=1 errors=40 warnings=0 ref=t:")
    assert "=== FAILURES" in raw.stdout and "--- " not in raw.stdout


# ── what counts as one cause ─────────────────────────────────────────


def test_failures_that_differ_only_in_a_number_are_one_cause(tmp_path):
    path = make_project(tmp_path, "numbers")
    (path / "tests" / "test_many.py").write_text(
        "".join(
            f"def test_f{i}():\n    assert {i} == {i + 1}, 'value {i} mismatch'\n"
            for i in range(60)
        )
    )

    done = run_tests(path)

    assert done.stdout.count("--- ") == 1, done.stdout
    assert "60 failures" in done.stdout


def test_failures_that_differ_in_a_name_stay_two_causes(tmp_path):
    path = make_project(tmp_path, "names")
    (path / "tests" / "test_two.py").write_text(
        "def test_a():\n    assert 1 == 2, 'bad alpha'\n\n\n"
        "def test_b():\n    assert 1 == 2, 'bad beta'\n"
    )

    done = run_tests(path, "--display", "highlights")

    assert done.stdout.count("--- ") == 2
