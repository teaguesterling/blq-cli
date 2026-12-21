"""blq needs no init step: running makes a private workspace, reading makes nothing.

Each failed call or `blq init` detour costs an agent a model request that reads
its whole context again, so the first call has to work.
"""

import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from fastmcp import Client

from blq import serve
from blq.user_config import UserConfig

NOTE = "no runs yet; run `blq exec <command>`"


def _git(path, *args):
    return subprocess.run(
        ["git", *args], cwd=path, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("BLQ_ACTIVE_ROOT", raising=False)
    return home


@pytest.fixture
def plain(tmp_path, env):
    path = tmp_path / "plain"
    path.mkdir()
    return path


@pytest.fixture
def repo(tmp_path, env):
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q")
    _git(
        path,
        "-c",
        "user.email=t@t",
        "-c",
        "user.name=t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "init",
    )
    return path


def _blq(cwd, *args):
    return subprocess.run(
        [sys.executable, "-m", "blq", *args], cwd=cwd, capture_output=True, text=True
    )


def _mcp(tool, **args):
    async def call():
        async with Client(serve.mcp) as client:
            return (await client.call_tool(tool, args)).structured_content

    return asyncio.run(call())


# ── Running makes the workspace ──────────────────────────────────────


@pytest.mark.parametrize("where", ["plain", "repo"])
def test_cli_exec_needs_no_init(request, where):
    root = request.getfixturevalue(where)

    done = _blq(root, "exec", "echo", "hello")

    assert done.returncode == 0, done.stderr
    assert "hello" in done.stdout
    assert (root / ".bird").is_dir()


def test_cli_exec_in_subfolder_puts_the_workspace_at_the_git_toplevel(repo):
    sub = repo / "pkg"
    sub.mkdir()

    assert _blq(sub, "exec", "true").returncode == 0

    assert (repo / ".bird").is_dir()
    assert not (sub / ".bird").exists()


def test_cli_run_needs_no_init(plain):
    done = _blq(plain, "run", "nope")

    assert "not initialized" not in done.stderr
    assert "not a registered command" in done.stderr
    assert (plain / ".bird").is_dir()


@pytest.mark.parametrize(
    "tool,args",
    [
        ("exec", {"command": "echo hello"}),
        ("register_command", {"name": "hi", "cmd": "echo hi", "run_now": True}),
    ],
)
def test_mcp_write_calls_need_no_init_outside_git(plain, tool, args):
    result = _mcp(tool, cwd=str(plain), **args)

    assert not result.get("error"), result
    assert result["workspace_created"] is True
    assert (plain / ".bird").is_dir()


def test_mcp_run_needs_no_init_outside_git(plain):
    result = _mcp("run", command="nope", cwd=str(plain))

    assert "exec" in result["error"], result
    assert "workspace" not in result["error"]
    assert (plain / ".bird").is_dir()


def test_cli_refuses_the_home_folder_in_one_line(env):
    done = _blq(env, "exec", "echo", "hello")

    assert done.returncode != 0
    assert len(done.stderr.strip().splitlines()) == 1, done.stderr
    assert "cd " in done.stderr and "cwd=" in done.stderr
    assert not (env / ".bird").exists()


@pytest.mark.parametrize("folder", ["home", "/"])
def test_mcp_refuses_home_and_root(env, folder):
    root = env if folder == "home" else Path("/")

    result = serve._exec_impl("echo hello", root=str(root))

    assert result["error"] == "no_workspace", result
    assert "cwd=" in result["hint"] and "\n" not in result["hint"]
    assert not (root / ".bird").exists()


def test_mcp_auto_init_off_still_refuses(plain, monkeypatch):
    original = UserConfig.load

    def load(*args, **kwargs):
        config = original(*args, **kwargs)
        config.mcp_auto_init = False
        return config

    monkeypatch.setattr(UserConfig, "load", load)

    result = serve._exec_impl("echo hello", root=str(plain))

    assert result["error"] == "no_workspace", result
    assert "blq init" in result["hint"] and "\n" not in result["hint"]
    assert not (plain / ".bird").exists()


# ── A private workspace is invisible to git ──────────────────────────


@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_exec_leaves_git_status_empty(repo, surface):
    if surface == "cli":
        assert _blq(repo, "exec", "true").returncode == 0
    else:
        assert _mcp("exec", command="true", cwd=str(repo))["status"] == "OK"

    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == ""
    assert "/.bird/*" in (repo / ".git" / "info" / "exclude").read_text().splitlines()
    for name in (".gitignore", "CLAUDE.md", ".mcp.json"):
        assert not (repo / name).exists()


def test_later_init_can_still_track_the_commands_file(repo):
    _blq(repo, "exec", "true")

    assert _blq(repo, "init", "--no-mcp").returncode == 0

    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    assert ".bird/commands.toml" in status, status


# ── Reading creates nothing and fails nothing ────────────────────────


@pytest.mark.parametrize(
    "args",
    [
        ["status"],
        ["commands"],
        ["commands", "list"],
        ["errors"],
        ["warnings"],
        ["events"],
        ["history"],
        ["output"],
        ["query", "-f", "severity='error'"],
    ],
    ids=" ".join,
)
@pytest.mark.parametrize("where", ["plain", "repo"])
def test_cli_read_without_workspace(request, where, args):
    root = request.getfixturevalue(where)

    done = _blq(root, *args)

    assert (done.returncode, done.stderr) == (0, ""), done
    assert NOTE in done.stdout
    assert not (root / ".bird").exists()


@pytest.mark.parametrize("verb", ["status", "errors", "history", "events"])
def test_cli_json_read_without_workspace_is_an_empty_list(plain, verb):
    done = _blq(plain, verb, "--json")

    assert (done.returncode, done.stderr) == (0, "")
    assert json.loads(done.stdout) == []


@pytest.mark.parametrize(
    "tool,args,empty",
    [
        ("status", {}, {"sources": []}),
        ("commands", {}, {"commands": []}),
        ("events", {"severity": "error"}, {"events": [], "total_count": 0}),
        ("history", {}, {"runs": []}),
        ("output", {"ref": "+1"}, {"streams": []}),
        ("diff", {"run1": 1, "run2": 2}, {"new": [], "fixed": []}),
        ("query", {"sql": "SELECT 1"}, {"rows": [], "columns": [], "row_count": 0}),
    ],
)
@pytest.mark.parametrize("where", ["plain", "repo"])
def test_mcp_read_without_workspace(request, where, tool, args, empty):
    root = request.getfixturevalue(where)

    result = _mcp(tool, cwd=str(root), **args)

    assert result["note"] == NOTE, result
    assert "error" not in result
    assert {key: result[key] for key in empty} == empty
    assert not (root / ".bird").exists()


# ── No traceback for an expected state ───────────────────────────────


def test_expected_states_write_no_traceback(repo, tmp_path):
    script = tmp_path / "calls.py"
    script.write_text(
        "import asyncio, sys\n"
        "from fastmcp import Client\n"
        "from blq import serve\n"
        "async def main():\n"
        "    async with Client(serve.mcp) as client:\n"
        "        for tool, args in (\n"
        "            ('status', {'cwd': '.'}),\n"
        "            ('diff', {'run1': 1, 'run2': 2, 'cwd': '.'}),\n"
        "            ('status', {'cwd': '${UNEXPANDED}'}),\n"
        "            ('clean', {'mode': 'data', 'cwd': '.'}),\n"
        "        ):\n"
        "            try:\n"
        "                await client.call_tool(tool, args)\n"
        "            except Exception as e:\n"
        "                print(tool, e)\n"
        "serve._disabled_tools_cache = {'clean'}\n"
        "serve._load_disabled_tools = lambda: {'clean'}\n"
        "asyncio.run(main())\n"
    )

    done = subprocess.run(
        [sys.executable, str(script)],
        cwd=repo,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )

    assert "bad_root" in done.stdout and "is disabled" in done.stdout, done
    assert "Traceback" not in done.stderr, done.stderr


# ── What the server tells an agent ───────────────────────────────────


def test_instructions_do_not_ask_for_a_look_around_first():
    text = serve.mcp.instructions

    assert "Start with" not in text
    assert "status()" not in text and "commands()" not in text
    assert "exec(command)" in text and "no setup" in text
