"""The first output of a failing run answers: how many distinct errors, which tests under each,
and which fixture for a setup error. The 2026-12-24 retest measured task s2 (many failures)
at 1.13 x the plain cost because agents re-read the store after the first output."""

import re

import pytest

from .test_short_report import PYTEST, blq, forty, make_project, run_tests  # noqa: F401, F811


def cause_lines(out):
    return [ln for ln in out.splitlines() if re.match(r"error \d+ \(\d+ tests?\)", ln)]


def test_first_output_counts_causes_and_names_their_tests(forty):  # noqa: F811
    done = run_tests(forty)

    assert (
        "6 distinct errors, 40 failed tests (one cause can give several errors)"
        in done.stdout.splitlines()
    ), done.stdout
    lines = cause_lines(done.stdout)
    assert len(lines) == 6, done.stdout
    # CAUSES[n % 6] with n counted over test_case_<file>_<t>: test_case_0_0 is cause 0
    first = next(ln for ln in lines if "test_case_0_0" in ln)
    assert first.startswith("error 1 (7 tests)") or first.startswith("error 1 (6 tests)")
    for n in range(40):
        f, t = divmod(n, 4)
        assert sum(f"test_case_{f}_{t}" in ln for ln in lines) <= 1


def test_the_cause_list_stays_inside_the_report_cap(many2):
    done = run_tests(many2)

    assert "1 distinct error, 600 failed tests" in done.stdout.splitlines(), done.stdout
    assert len(done.stdout.encode()) <= 12_000


def test_a_setup_error_names_its_fixture(tmp_path):
    path = make_project(tmp_path, "setupfx")
    fixtures = "import pytest\n\n\n" + "".join(
        f"@pytest.fixture\ndef fix_{n}():\n    raise RuntimeError('fixture broke')\n\n\n"
        for n in range(30)
    )
    (path / "conftest.py").write_text("import sys\nsys.path.insert(0, '.')\n" + fixtures)
    (path / "tests" / "test_setup.py").write_text(
        "".join(f"def test_{n}(fix_{n}):\n    pass\n\n\n" for n in range(30))
    )

    done = run_tests(path)

    assert "30 distinct errors" in done.stdout or "1 distinct error" in done.stdout
    assert re.search(r"fixture fix_0\b", done.stdout), done.stdout


@pytest.fixture
def many2(tmp_path):
    path = make_project(tmp_path, "many2")
    body = "from lib import *\n\n\n"
    for t in range(600):
        body += f"def test_c{t}():\n    amount = {t}\n    month_day(2, 31)\n\n\n"
    (path / "tests" / "test_big.py").write_text(body)
    return path


def test_the_fixture_is_the_one_pytest_names_not_a_plugin_frame_above_it():
    from blq.commands.core import EventSummary
    from blq.short import _fixture

    log = [
        "_____ ERROR at setup of test_c0 _____",
        "",
        "fixturedef = <FixtureDef argname='db' scope='function' baseid='.'>",
        "",
        "    def pytest_fixture_setup(fixturedef, request):",
        ">       return (yield)",
        "",
        "    @pytest.fixture",
        "    def db():",
        ">       raise RuntimeError('db down')",
        "E       RuntimeError: db down",
        "=========== short test summary info ===========",
        "ERROR tests/test_s2.py::test_c0 - RuntimeError: db down",
    ]
    event = EventSummary(
        ref="t:1:1",
        severity="error",
        ref_file="conftest.py",
        ref_line=6,
        ref_column=None,
        message="RuntimeError: db down",
        test_name="test_c0",
        log_line_start=13,
        log_line_end=13,
    )

    assert _fixture(log, [event], event) == "db"


def test_two_errors_from_one_function_are_counted_as_errors_not_causes(tmp_path):
    path = make_project(tmp_path, "oneplace")
    (path / "tests" / "test_two.py").write_text(
        "from lib import *\n\n\ndef test_a():\n    conv('x')\n\n\ndef test_b():\n    conv('y')\n"
    )

    done = run_tests(path, "--display", "highlights")

    assert "2 distinct errors, 2 failed tests (one cause can give several errors)" in (
        done.stdout.splitlines()
    ), done.stdout
    assert "root cause" not in done.stdout
