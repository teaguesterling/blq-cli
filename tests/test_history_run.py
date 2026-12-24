"""`blq history` survives runs with and without git data; `blq run` says what can run.

An agent meets blq first through these two commands, so neither may crash or
leave it guessing which commands exist.
"""

import json
import subprocess
import sys

import pytest


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("BLQ_ACTIVE_ROOT", raising=False)
    return tmp_path


def _git(path, *args):
    return subprocess.run(
        ["git", "-c", "user.email=t@t", "-c", "user.name=t", *args],
        cwd=path,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def _blq(cwd, *args):
    return subprocess.run(
        [sys.executable, "-m", "blq", *args], cwd=cwd, capture_output=True, text=True
    )


@pytest.fixture
def mixed(env):
    """A repo whose first run has no git commit and whose second run has one."""
    path = env / "repo"
    path.mkdir()
    assert _blq(path, "init").returncode == 0
    assert _blq(path, "exec", "echo", "one").returncode == 0
    _git(path, "init", "-q")
    _git(path, "add", "-A")
    _git(path, "commit", "-q", "-m", "c")
    assert _blq(path, "exec", "echo", "two").returncode == 0
    return path


# ── history ──────────────────────────────────────────────────────────


def test_history_with_and_without_git_commit(mixed):
    r = _blq(mixed, "history")
    assert r.returncode == 0, r.stderr
    assert "echo:1" in r.stdout and "echo:2" in r.stdout


def test_history_markdown_mixed(mixed):
    r = _blq(mixed, "history", "--markdown")
    assert r.returncode == 0, r.stderr
    assert "echo:1" in r.stdout and "echo:2" in r.stdout


def test_history_json_has_no_nan(mixed):
    r = _blq(mixed, "history", "--json")
    assert r.returncode == 0, r.stderr
    assert "NaN" not in r.stdout
    assert len(json.loads(r.stdout)) == 2


def test_history_no_git_at_all(env):
    path = env / "nogit"
    path.mkdir()
    _blq(path, "init")
    _blq(path, "exec", "echo", "a")
    _blq(path, "exec", "echo", "b")
    r = _blq(path, "history")
    assert r.returncode == 0, r.stderr
    assert "echo:2" in r.stdout
    assert "NaN" not in r.stdout and "nan" not in r.stdout


def test_format_history_nan_branch_and_commit():
    from blq.output import format_history

    rows = [
        {
            "run_id": 1,
            "tag": "t",
            "status": "completed",
            "git_commit": "abcdef0123",
            "git_branch": float("nan"),
            "git_dirty": float("nan"),
            "exit_code": 0,
            "started_at": "2026-01-01",
        },
        {
            "run_id": 2,
            "tag": "t",
            "status": "completed",
            "git_commit": float("nan"),
            "git_branch": "main",
            "git_dirty": None,
            "exit_code": 0,
            "started_at": "2026-01-01",
        },
    ]
    out = format_history(rows)
    assert "abcdef0" in out and "(main)" in out
    assert "nan" not in out.lower()


# ── run ──────────────────────────────────────────────────────────────


@pytest.fixture
def registered(env):
    path = env / "reg"
    path.mkdir()
    assert _blq(path, "init").returncode == 0
    for name in ("alpha", "beta"):
        r = _blq(path, "commands", "register", name, f"echo {name}")
        assert r.returncode == 0, r.stderr
    return path


def test_run_unknown_name_lists_registered(registered):
    r = _blq(registered, "run", "alph")
    assert r.returncode == 1
    assert "alpha" in r.stderr and "echo alpha" in r.stderr
    assert "beta" in r.stderr and "echo beta" in r.stderr
    assert "Did you mean: alpha" in r.stderr
    assert "blq exec alph" in r.stderr


def test_run_unknown_name_caps_list(env):
    path = env / "many"
    path.mkdir()
    _blq(path, "init")
    for i in range(14):
        assert _blq(path, "commands", "register", f"c{i:02d}", f"echo {i}").returncode == 0
    r = _blq(path, "run", "zzz")
    assert r.returncode == 1
    listed = [ln for ln in r.stderr.splitlines() if ln.strip().startswith("c") and "echo" in ln]
    assert len(listed) == 10
    assert "4 more" in r.stderr


def test_run_no_name_lists_commands_not_general_help(registered):
    r = _blq(registered, "run")
    assert r.returncode == 1
    assert "alpha" in r.stderr + r.stdout and "echo beta" in r.stderr + r.stdout
    assert "blq run NAME" in r.stderr + r.stdout
    assert "Query examples" not in r.stdout


def test_run_no_name_nothing_registered(env):
    path = env / "empty"
    path.mkdir()
    r = _blq(path, "run")
    assert r.returncode == 1
    assert "nothing is registered" in (r.stderr + r.stdout).lower()
    assert "Query examples" not in r.stdout


def test_run_unknown_name_no_workspace_suggestion_works(env):
    """`blq run echo hi` with nothing registered: the printed -R line must run."""
    path = env / "bare"
    path.mkdir()
    r = _blq(path, "run", "echo", "hi")
    assert r.returncode == 1
    assert "nothing is registered" in r.stderr.lower()
    assert "blq run -R echo hi" in r.stderr
    ok = _blq(path, "run", "-R", "echo", "hi")
    assert ok.returncode == 0, ok.stderr


def test_run_unknown_name_not_a_program_does_not_suggest_failing_line(env):
    """`test` is no program here: `blq run -R nosuchprog` would fail, so it is not printed."""
    path = env / "bare2"
    path.mkdir()
    r = _blq(path, "run", "nosuchprog")
    assert r.returncode == 1
    assert "blq run -R nosuchprog" not in r.stderr
    assert "blq run -R <" in r.stderr


def test_run_list_is_one_short_safe_line(env):
    path = env / "long"
    path.mkdir()
    _blq(path, "init")
    cmd = "echo a\necho b \x1b[31mred " + "x" * 200
    assert _blq(path, "commands", "register", "longone", cmd).returncode == 0
    r = _blq(path, "run", "zzz")
    assert r.returncode == 1
    line = next(ln for ln in r.stderr.splitlines() if ln.strip().startswith("longone"))
    assert "echo b" in line and "\x1b" not in r.stderr
    assert len(line) <= 2 + len("longone") + 2 + 60
    assert line.endswith("…")
