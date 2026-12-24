"""Starting blq must not load pandas unless the command uses data frames.

Every `blq exec` call paid for a pandas import (about 0.5 s) that exec and run
never use. The check is on sys.modules in a fresh process, not on time: a time
limit is not reliable in CI.
"""

import os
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

    def run(*args, env=None):
        import json

        done = subprocess.run(
            [sys.executable, "-c", DRIVER, json.dumps(list(args))],
            cwd=work,
            capture_output=True,
            text=True,
            env={**os.environ, **(env or {})},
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


PLUGIN = """
import pandas  # a plugin may import pandas at load time
from pathlib import Path


class Plugin:
    name = "needs-pandas"
    eager = True

    def __init__(self):
        Path(__file__).with_name("loaded.txt").write_text(pandas.__version__)

    def should_annotate(self, context):
        return False

    def annotate(self, context):
        pass


def factory():
    return Plugin()
"""


@pytest.fixture
def plugin_dir(tmp_path):
    """A fake installed distribution, not blq-cli, with an annotator that imports pandas."""
    root = tmp_path / "plugins"
    dist = root / "fakeplug-1.0.dist-info"
    dist.mkdir(parents=True)
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: fakeplug\nVersion: 1.0\n")
    (dist / "entry_points.txt").write_text("[blq.annotators]\nneeds-pandas = fakeplug:factory\n")
    (root / "fakeplug.py").write_text(PLUGIN)
    return root


def test_a_plugin_that_imports_pandas_still_works_under_exec(run_blq, plugin_dir):
    done, heavy = run_blq("exec", "true", env={"PYTHONPATH": str(plugin_dir)})

    assert done.returncode == 0, done.stderr
    assert (plugin_dir / "loaded.txt").exists(), done.stderr[-800:]
    assert "pandas" in heavy


def test_without_such_a_plugin_exec_still_loads_no_pandas(run_blq, tmp_path):
    empty = tmp_path / "noplugins"
    empty.mkdir()

    done, heavy = run_blq("exec", "true", env={"PYTHONPATH": str(empty)})

    assert heavy == [], done.stderr[-500:]
