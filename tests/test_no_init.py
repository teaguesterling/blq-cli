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


def test_cli_run_with_register_needs_no_init(plain):
    done = _blq(plain, "run", "-R", "true")

    assert done.returncode == 0, done.stderr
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


# ── A folder that blq cannot write ───────────────────────────────────


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write anywhere")
@pytest.mark.parametrize("args", [["exec", "true"], ["run", "-R", "true"]], ids=" ".join)
def test_cli_folder_that_is_not_writable_is_one_line(plain, args):
    plain.chmod(0o555)
    try:
        done = _blq(plain, *args)
    finally:
        plain.chmod(0o755)

    assert done.returncode != 0
    assert len(done.stderr.strip().splitlines()) == 1, done.stderr
    assert "writable" in done.stderr and "-C" in done.stderr, done.stderr


# ── One project does not collect another ─────────────────────────────


def _runs(cwd):
    done = _blq(cwd, "history", "--json")
    assert done.returncode == 0, done.stderr
    return done.stdout


def _parent_then_repo(tmp_path):
    """An exec in a folder, and then a git repo appears under it."""
    parent = tmp_path / "w"
    parent.mkdir()
    assert _blq(parent, "exec", "echo", "from-parent").returncode == 0
    app = parent / "app"
    app.mkdir()
    _git(app, "init", "-q")
    return parent, app


def test_automatic_workspace_above_a_repo_is_not_used(tmp_path, env):
    parent, app = _parent_then_repo(tmp_path)

    assert NOTE in _blq(app, "history").stdout
    assert _blq(app, "exec", "echo", "from-app").returncode == 0

    assert (app / ".bird").is_dir()
    assert "from-app" in _runs(app)
    assert "from-app" not in _runs(parent)


@pytest.mark.parametrize("extra", [[], ["--no-gitignore"]], ids=["plain-init", "no-gitignore"])
@pytest.mark.parametrize("first", ["init", "exec-then-init"])
def test_init_workspace_above_a_repo_is_used(tmp_path, env, first, extra):
    parent = tmp_path / "w"
    parent.mkdir()
    if first == "exec-then-init":
        assert _blq(parent, "exec", "true").returncode == 0
    assert _blq(parent, "init", "--no-mcp", *extra).returncode == 0
    app = parent / "app"
    app.mkdir()
    _git(app, "init", "-q")

    assert _blq(app, "exec", "echo", "from-app").returncode == 0

    assert not (app / ".bird").exists()
    assert "from-app" in _runs(parent)


def test_no_automatic_workspace_in_a_folder_of_projects(tmp_path, env):
    parent = tmp_path / "projects"
    (parent / "app").mkdir(parents=True)
    _git(parent / "app", "init", "-q")

    done = _blq(parent, "exec", "true")

    assert done.returncode != 0
    assert len(done.stderr.strip().splitlines()) == 1, done.stderr
    for text in ("holds projects", "cd ", "cwd=", "blq init"):
        assert text in done.stderr, done.stderr
    assert not (parent / ".bird").exists()

    result = serve._exec_impl("echo hello", root=str(parent))
    assert result["error"] == "no_workspace" and "holds projects" in result["hint"], result
    assert not (parent / ".bird").exists()


def test_init_allows_a_folder_of_projects(tmp_path, env):
    parent = tmp_path / "projects"
    (parent / "app").mkdir(parents=True)
    _git(parent / "app", "init", "-q")
    assert _blq(parent, "init", "--no-mcp").returncode == 0

    assert _blq(parent, "exec", "true").returncode == 0


@pytest.mark.parametrize("sub", [".", "sub"])
def test_home_that_is_a_git_repo_names_blq_init(env, sub):
    _git(env, "init", "-q")
    (env / "sub").mkdir()

    done = _blq(env / sub, "exec", "true")

    assert done.returncode != 0
    assert len(done.stderr.strip().splitlines()) == 1, done.stderr
    assert "blq init" in done.stderr, done.stderr
    assert not (env / ".bird").exists()


@pytest.mark.parametrize("where", ["bare", "dot-git"])
def test_no_workspace_inside_a_git_folder(tmp_path, env, repo, where):
    if where == "bare":
        folder = tmp_path / "bare.git"
        _git(tmp_path, "init", "-q", "--bare", str(folder))
    else:
        folder = repo / ".git"

    done = _blq(folder, "exec", "true")

    assert done.returncode != 0
    assert len(done.stderr.strip().splitlines()) == 1, done.stderr
    assert "git folder" in done.stderr, done.stderr
    assert not (folder / ".bird").exists()


# ── A run that runs nothing creates nothing ──────────────────────────


@pytest.mark.parametrize(
    "args",
    [["run", "nope"], ["run", "--dry-run", "nope"], ["run", "--dry-run", "-R", "true"]],
    ids=" ".join,
)
@pytest.mark.parametrize("where", ["plain", "repo"])
def test_cli_run_of_nothing_creates_nothing(request, where, args):
    root = request.getfixturevalue(where)

    done = _blq(root, *args)

    assert "not initialized" not in done.stderr
    assert "Traceback" not in done.stderr
    assert not (root / ".bird").exists()


@pytest.mark.parametrize("where", ["plain", "repo"])
def test_mcp_run_of_an_unknown_name_creates_nothing(request, where):
    root = request.getfixturevalue(where)

    result = _mcp("run", command="nope", cwd=str(root))

    assert "is not registered" in result["error"], result
    assert "exec" in result["error"]
    assert not (root / ".bird").exists()


# ── The other reads ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "args",
    [
        ["info", "1"],
        ["last"],
        ["event", "1:1"],
        ["context", "1:1"],
        ["inspect", "1:1"],
        ["report"],
        ["sql", "SELECT 1"],
    ],
    ids=" ".join,
)
def test_cli_other_read_without_workspace(plain, args):
    done = _blq(plain, *args)

    assert (done.returncode, done.stderr) == (0, ""), done
    assert NOTE in done.stdout
    assert not (plain / ".bird").exists()


def test_cli_ci_check_without_workspace_does_not_pass(plain):
    done = _blq(plain, "ci", "check")

    assert done.returncode == 1
    assert done.stderr.strip() == f"Error: {NOTE}"
    assert not (plain / ".bird").exists()


@pytest.mark.parametrize(
    "tool,args",
    [
        ("inspect", {"ref": "1:1"}),
        ("inspect", {"ref": "1:1", "refs": ["1:1"]}),
        ("info", {}),
        ("info", {"ref": "1"}),
        ("report", {}),
    ],
)
def test_mcp_other_read_without_workspace(plain, tool, args):
    result = _mcp(tool, cwd=str(plain), **args)

    assert result["note"] == NOTE, result
    assert "error" not in result
    assert not (plain / ".bird").exists()


def test_mcp_ci_check_without_workspace_does_not_pass(plain):
    result = _mcp("ci_check", cwd=str(plain))

    assert result["error"] == NOTE, result
    assert "status" not in result


def test_mcp_inspect_without_workspace_writes_no_traceback(plain, tmp_path):
    script = tmp_path / "call_inspect.py"
    script.write_text(
        "import asyncio\n"
        "from fastmcp import Client\n"
        "from blq import serve\n"
        "async def main():\n"
        "    async with Client(serve.mcp) as client:\n"
        "        try:\n"
        "            await client.call_tool('inspect', {'ref': '1:1', 'cwd': '.'})\n"
        "        except Exception as e:\n"
        "            print(e)\n"
        "asyncio.run(main())\n"
    )

    done = subprocess.run(
        [sys.executable, str(script)],
        cwd=plain,
        capture_output=True,
        text=True,
        env=os.environ.copy(),
    )

    assert done.returncode == 0 and "Traceback" not in done.stderr, done.stderr


# ── What the skill file tells an agent ───────────────────────────────


def test_skill_does_not_send_an_agent_to_init():
    text = (Path(__file__).parent.parent / "SKILL.md").read_text()

    assert "Check if blq is initialized" not in text
    assert "user should run `blq init`" not in text
    assert "`exec(command)` runs any command with no setup" in text
