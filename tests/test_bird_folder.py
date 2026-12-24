"""A safe `.bird/` folder: private mode, owner check, strict boolean settings.

Logs can hold secrets, and a `.bird/` that another user planted in a parent
folder must not be used. `/usr/share` is a real folder that the current user
does not own, so a link to it stands in for a foreign `.bird/`.
"""

import argparse
import os
import stat
from pathlib import Path

import pytest

from blq.commands.core import BlqConfig, get_lq_dir
from blq.commands.init_cmd import cmd_init, create_private_workspace
from blq.query import LogStore
from blq.storage import BlqStorage
from blq.user_config import UserConfig

try:
    import tomllib
except ImportError:  # Python 3.10
    import tomli as tomllib  # type: ignore[import-not-found,no-redef]

FOREIGN = Path("/usr/share")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _init_args() -> argparse.Namespace:
    return argparse.Namespace(
        mcp=False,
        no_mcp=True,
        detect=False,
        detect_mode="none",
        yes=True,
        force=False,
        parquet=False,
        namespace=None,
        project=None,
        gitignore=False,
    )


@pytest.fixture
def quiet_user_config(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """`tmp/.bird` is ours; `tmp/proj/.bird` links to a folder we do not own."""
    (tmp_path / ".bird").mkdir()
    proj = tmp_path / "proj"
    proj.mkdir()
    (proj / ".bird").symlink_to(FOREIGN)
    monkeypatch.chdir(proj)
    return proj


# ---- F-C: mode 0700 whatever the umask -------------------------------------


@pytest.mark.parametrize("umask", [0o000, 0o022])
def test_init_makes_a_private_folder(tmp_path, monkeypatch, quiet_user_config, umask):
    monkeypatch.chdir(tmp_path)
    old = os.umask(umask)
    try:
        cmd_init(_init_args())
    finally:
        os.umask(old)

    assert _mode(tmp_path / ".bird") == 0o700


@pytest.mark.parametrize("umask", [0o000, 0o022])
def test_the_mcp_workspace_is_private(tmp_path, umask):
    old = os.umask(umask)
    try:
        create_private_workspace(tmp_path)
    finally:
        os.umask(old)

    assert _mode(tmp_path / ".bird") == 0o700


def test_the_folder_is_private_before_it_holds_a_log(tmp_path, monkeypatch):
    seen = []
    real = Path.mkdir

    def spy(self, *a, **k):
        real(self, *a, **k)
        if self.parent.name == ".bird":
            seen.append(_mode(self.parent))

    monkeypatch.setattr(Path, "mkdir", spy)
    old = os.umask(0)
    try:
        create_private_workspace(tmp_path)
    finally:
        os.umask(old)

    assert seen and set(seen) == {0o700}


def test_an_existing_folder_keeps_its_mode(tmp_path):
    (tmp_path / ".bird").mkdir(mode=0o755)
    os.chmod(tmp_path / ".bird", 0o755)

    create_private_workspace(tmp_path)

    assert _mode(tmp_path / ".bird") == 0o755


# ---- F-E: a folder of another owner is not used ----------------------------


def test_find_skips_a_foreign_folder_and_uses_the_parent(workspace):
    config = BlqConfig.find(start_dir=workspace, migrate=False)

    assert config is not None and config.lq_dir == workspace.parent / ".bird"


def test_get_lq_dir_skips_a_foreign_folder(workspace):
    assert get_lq_dir() == workspace.parent / ".bird"


def test_storage_search_skips_a_foreign_folder(workspace):
    assert BlqStorage._find_lq_dir() == workspace.parent / ".bird"


def test_query_search_skips_a_foreign_folder(workspace):
    assert LogStore._find_lq_dir() == workspace.parent / ".bird"


def test_clean_skips_a_foreign_folder(tmp_path, monkeypatch):
    from blq.serve import _clean_impl

    (tmp_path / ".bird").symlink_to(FOREIGN)

    result = _clean_impl("data", True, root=str(tmp_path))

    assert result["success"] is False and "No .bird" in result["error"]


def test_a_folder_is_not_used_when_the_uid_differs(tmp_path, monkeypatch):
    (tmp_path / ".bird").mkdir()
    monkeypatch.setattr(os, "getuid", lambda: (tmp_path / ".bird").stat().st_uid + 1)

    assert BlqConfig.find(start_dir=tmp_path, migrate=False) is None


def test_a_link_to_a_foreign_target_is_refused_even_if_the_link_is_ours(workspace):
    assert (workspace / ".bird").lstat().st_uid == os.getuid()
    assert BlqConfig.find(start_dir=workspace, migrate=False).lq_dir != workspace / ".bird"


def test_one_warning_on_stderr_and_none_on_stdout(workspace, capsys):
    BlqConfig.find(start_dir=workspace, migrate=False)

    out, err = capsys.readouterr()
    assert out == ""
    assert len(err.strip().splitlines()) == 1 and str(workspace / ".bird") in err


def test_the_legacy_folder_is_checked_too(tmp_path):
    (tmp_path / ".lq").symlink_to(FOREIGN)

    assert BlqConfig.find(start_dir=tmp_path, migrate=False) is None


def test_init_stops_at_a_foreign_folder(workspace, quiet_user_config):
    with pytest.raises(SystemExit) as stop:
        cmd_init(_init_args())

    assert stop.value.code != 0


def test_the_mcp_maker_stops_at_a_foreign_folder(workspace):
    with pytest.raises(PermissionError, match="another user"):
        create_private_workspace(workspace)


# ---- F-F: strict settings --------------------------------------------------


def _load(tmp_path, text):
    (tmp_path / "xdg" / "blq").mkdir(parents=True, exist_ok=True)
    (tmp_path / "xdg" / "blq" / "config.toml").write_text(text)
    return UserConfig.load()


@pytest.fixture(autouse=True)
def _xdg(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))


CASES = [
    ("register", "auto_init", "auto_init", False, ['"false"', '"true"', "1", "0"]),
    ("mcp", "auto_init", "mcp_auto_init", False, ['"false"', '"true"', "1", "0"]),
    ("mcp", "safe_mode", "mcp_safe_mode", True, ['"false"', '"true"', "1", "0"]),
    ("mcp", "timeout", "mcp_timeout", 1800, ["true", "false", "-1", "1.5", '"60"']),
]


@pytest.mark.parametrize(
    ("section", "key", "attr", "safe", "toml"),
    [(s, k, a, d, t) for s, k, a, d, bad in CASES for t in bad],
)
def test_a_bad_value_gives_the_safe_value_and_one_warning(
    tmp_path, caplog, section, key, attr, safe, toml
):
    config = _load(tmp_path, f"[{section}]\n{key} = {toml}\n")

    assert getattr(config, attr) == safe
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert len(warnings) == 1, warnings
    value = tomllib.loads(f"v = {toml}")["v"]
    assert f"{section}.{key}" in warnings[0] and repr(value) in warnings[0]
    assert str(safe) in warnings[0]


def test_a_string_true_keeps_safe_mode_on(tmp_path):
    assert _load(tmp_path, '[mcp]\nsafe_mode = "true"\n').mcp_safe_mode is True


def test_one_bad_value_keeps_the_other_settings(tmp_path):
    config = _load(
        tmp_path,
        '[mcp]\nauto_init = "false"\ntimeout = 60\n[output]\ndefault_limit = 7\n',
    )

    assert (config.mcp_timeout, config.default_limit) == (60, 7)


@pytest.mark.parametrize("seconds", [0, 5])
def test_a_whole_number_is_still_accepted(tmp_path, caplog, seconds):
    assert _load(tmp_path, f"[mcp]\ntimeout = {seconds}\n").mcp_timeout == seconds
    assert not caplog.records


def test_booleans_and_defaults_are_unchanged(tmp_path, caplog):
    config = _load(tmp_path, "[mcp]\nauto_init = false\nsafe_mode = true\n")
    assert (config.mcp_auto_init, config.mcp_safe_mode) == (False, True)
    config = _load(tmp_path, "")
    assert (config.mcp_auto_init, config.mcp_safe_mode, config.auto_init) == (True, False, False)
    assert not caplog.records


# ---- review follow-ups -----------------------------------------------------


def test_init_message_names_the_remedy(workspace, quiet_user_config, capsys):
    with pytest.raises(SystemExit):
        cmd_init(_init_args())

    err = capsys.readouterr().err
    assert "another user" in err and "owner" in err and "Run blq as" in err


def test_config_set_refuses_what_the_loader_refuses():
    from blq.commands.config_cmd import _parse_value

    for bad in ["-1", "1.5", "abc", ""]:
        with pytest.raises(ValueError, match="mcp.timeout"):
            _parse_value("mcp.timeout", bad)
    assert _parse_value("mcp.timeout", "0") == 0
    assert _parse_value("mcp.timeout", "60") == 60


@pytest.mark.parametrize("name", ["CLAUDE_RECORD_PRE_HOOK", "CLAUDE_RECORD_POST_HOOK"])
def test_record_hooks_need_a_folder_of_the_user(name):
    from blq.commands import hooks_cmd

    script = getattr(hooks_cmd, name)

    guard = "[[ ! -d .bird || ! -O .bird ]] && exit 0"
    assert guard in script
    assert script.index(guard) < script.index("mkdir") if "mkdir" in script else True
