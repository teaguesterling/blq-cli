"""Starting blq must not load pandas unless the command uses data frames.

Every `blq exec` call paid for a pandas import (about 0.5 s) that exec and run
never use. The check is on sys.modules in a fresh process, not on time: a time
limit is not reliable in CI.
"""

import subprocess
import sys

import pytest

DRIVER = """
import json, sys
sys.argv = ["blq", *json.loads(sys.argv[1])]
from blq.cli import main
code = 0
try:
    main()
except SystemExit as e:
    code = e.code or 0
heavy = sorted(m for m in ("pandas", "numpy") if m in sys.modules)
sys.stderr.write("\\nHEAVY=" + json.dumps(heavy))
sys.exit(code)
"""

ERROR_LINE = "src/a.c:3:5: error: boom"


@pytest.fixture
def run_blq(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    (tmp_path / "home").mkdir()
    work = tmp_path / "work"
    work.mkdir()

    def run(*args):
        import json

        done = subprocess.run(
            [sys.executable, "-c", DRIVER, json.dumps(list(args))],
            cwd=work,
            capture_output=True,
            text=True,
        )
        heavy = json.loads(done.stderr.rsplit("HEAVY=", 1)[1])
        return done, heavy

    return run


@pytest.mark.parametrize(
    "args, code",
    [
        (("--version",), 0),
        (("exec", "true"), 0),
        (("exec", sys.executable, "-c", "print('ok')"), 0),
        (("exec", sys.executable, "-c", f"print({ERROR_LINE!r}); raise SystemExit(1)"), 1),
    ],
    ids=["version", "exec-pass-true", "exec-pass-python", "exec-fail-parsed-errors"],
)
def test_start_loads_no_data_frame_library(run_blq, args, code):
    done, heavy = run_blq(*args)

    assert heavy == [], f"loaded {heavy}; stderr: {done.stderr[-500:]}"
    if args[0] == "exec":
        assert done.returncode == code, done.stderr


def test_run_loads_no_data_frame_library(run_blq):
    done, _ = run_blq("register", "t", "true")
    done, heavy = run_blq("run", "t")

    assert heavy == [], done.stderr[-500:]


def test_public_names_still_import():
    import blq

    for name in ("LogQuery", "LogStore", "LogQueryGrouped", "__version__"):
        assert getattr(blq, name) is not None
        assert name in dir(blq)
    assert set(blq.__all__) == {"LogQuery", "LogStore", "LogQueryGrouped", "__version__"}
    from blq import LogQuery, LogQueryGrouped, LogStore  # noqa: F401
