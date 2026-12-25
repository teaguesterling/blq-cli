"""Follow-ups of the `blq run` list: a name is one safe line, and `-R` keeps quoting."""

import io
from contextlib import redirect_stderr
from types import SimpleNamespace

from blq.commands.execution import _print_registered


def test_a_registered_name_is_one_short_line_too():
    cmd = SimpleNamespace(cmd="echo hi")
    name = "bad\x1b[31m\nname" + "x" * 200

    err = io.StringIO()
    with redirect_stderr(err):
        _print_registered({name: cmd})

    lines = err.getvalue().splitlines()
    assert len(lines) == 2, lines  # the title and the one entry
    assert "\x1b" not in err.getvalue()
    assert len(lines[1]) < 120


def test_r_registers_the_command_with_its_quoting(tmp_path):
    import os
    import subprocess
    import sys

    home = tmp_path / "home"
    home.mkdir()
    env = {k: v for k, v in os.environ.items() if k != "BLQ_ACTIVE_ROOT"}
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(tmp_path / "xdg"))
    path = tmp_path / "p"
    path.mkdir()

    def blq(*a):
        return subprocess.run(
            [sys.executable, "-m", "blq", *a], cwd=path, capture_output=True, text=True, env=env
        )

    assert blq("init").returncode == 0
    done = blq("run", "-R", "echo", "a b", "/x")
    listed = blq("commands")

    assert done.returncode == 0, done.stderr
    assert "echo 'a b' /x" in listed.stdout, listed.stdout
