"""Who owns a `.bird/` folder: one that another user planted is not used."""

from __future__ import annotations

import os
import sys
from pathlib import Path

_warned: set[str] = set()


def is_ours(path: Path, warn: bool = True) -> bool:
    """True if `path`, and the target of a link, belong to the current user.

    One line goes to stderr (never stdout, which carries the MCP protocol).
    Without a uid on the platform (Windows) every folder passes.
    """
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return True
    try:
        owners = {path.lstat().st_uid, path.stat().st_uid}
    except OSError:
        return False
    if owners <= {getuid()}:
        return True
    if warn and str(path) not in _warned:
        _warned.add(str(path))
        print(f"blq: ignoring {path}: it belongs to another user", file=sys.stderr)
    return False


def make_private_dir(path: Path) -> None:
    """Create `path` with mode 0700 (the umask can only narrow it).

    An existing folder keeps its mode. One of another owner is refused.
    """
    path.mkdir(mode=0o700, exist_ok=True)
    if not is_ours(path, warn=False):
        raise PermissionError(f"{path} belongs to another user; not using it")
