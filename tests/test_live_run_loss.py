"""A look at a running run must not destroy its result.

1. A live run has no command pid in the database until it ends, so `clean orphans` (and the
   MCP `status` tool, which calls the same store method) marked it orphaned and deleted its
   live folder. The run then failed on a duplicate outcome key and exited 1.
2. `blq output --follow` kept its store open while it waited, so the run could not open the
   database to store its outcome.

Each test runs real processes.
"""

import os
import signal
import socket
import subprocess
import sys
import time
from datetime import datetime, timedelta

import pytest

from blq.bird import AttemptRecord, BirdStore


def env_for(tmp_path):
    env = {k: v for k, v in os.environ.items() if k not in ("COLUMNS", "BLQ_DISPLAY")}
    env["XDG_CONFIG_HOME"] = str(tmp_path / "xdg")
    return env


def blq(proj, tmp_path, *args):
    return subprocess.run(
        [sys.executable, "-m", "blq", *args],
        cwd=proj,
        capture_output=True,
        text=True,
        env=env_for(tmp_path),
        timeout=60,
    )


def start(proj, tmp_path, *args):
    return subprocess.Popen(
        [sys.executable, "-m", "blq", *args],
        cwd=proj,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env_for(tmp_path),
    )


@pytest.fixture
def proj(tmp_path):
    p = tmp_path / "proj"
    p.mkdir()
    assert blq(p, tmp_path, "init").returncode == 0
    return p


def wait_pending(proj, n=1, timeout=15):
    """Wait until the run has a live folder (it is then pending in the database)."""
    live = proj / ".bird" / "live"
    end = time.time() + timeout
    while time.time() < end:
        if live.is_dir() and len(list(live.iterdir())) >= n:
            return
        time.sleep(0.1)
    raise AssertionError("run never became live")


SLOW = "echo first; sleep 4; echo last; exit 3"


def test_clean_orphans_leaves_a_live_run_and_its_exit_code_is_stored(proj, tmp_path):
    run = start(proj, tmp_path, "exec", "--", "sh", "-c", SLOW)
    wait_pending(proj)
    time.sleep(1.2)
    cleaned = blq(proj, tmp_path, "clean", "orphans", "--min-age", "1")
    assert "Marked" not in cleaned.stdout, cleaned.stdout
    out, err = run.communicate(timeout=30)
    assert run.returncode == 3, err[-600:]  # the command's own code, not 1
    assert "last" in out
    info = blq(proj, tmp_path, "output", "sh:1", "--tail", "5")
    assert "last" in info.stdout, info.stdout


def test_a_killed_blq_is_still_orphaned(proj, tmp_path):
    pidfile = tmp_path / "cmd.pid"
    run = start(proj, tmp_path, "exec", "--", "sh", "-c", f"echo $$ > {pidfile}; exec sleep 31")
    wait_pending(proj)
    time.sleep(1.2)
    os.kill(run.pid, signal.SIGKILL)
    run.wait(timeout=10)
    try:
        cleaned = blq(proj, tmp_path, "clean", "orphans", "--min-age", "1")
        assert "Marked 1 run(s) as orphaned" in cleaned.stdout, cleaned.stdout
    finally:
        # the command outlives its killed parent: stop only the pid it wrote
        os.kill(int(pidfile.read_text()), signal.SIGKILL)


SLOW_PARSE = """
import sys, time, runpy
import blq.commands.execution as e
orig = e._parse_run
def slow(*a, **k):
    time.sleep(5)
    return orig(*a, **k)
e._parse_run = slow
sys.argv = ["blq", *sys.argv[1:]]
runpy.run_module("blq", run_name="__main__")
"""


def test_a_run_is_not_orphaned_while_its_output_is_parsed(proj, tmp_path):
    """The command has ended (its pid is dead), the outcome is not stored yet."""
    run = subprocess.Popen(
        [sys.executable, "-c", SLOW_PARSE, "exec", "--", "sh", "-c", "echo hi; exit 3"],
        cwd=proj,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=env_for(tmp_path),
    )
    wait_pending(proj)
    time.sleep(2)  # the command is long gone; the parse sleeps for 5 s
    cleaned = blq(proj, tmp_path, "clean", "orphans", "--min-age", "1")
    assert "Marked" not in cleaned.stdout, cleaned.stdout
    out, err = run.communicate(timeout=30)
    assert run.returncode == 3, err[-600:]


def _pending(proj, **kw):
    """Write a pending attempt by hand, the way another writer would."""
    with BirdStore.open(proj / ".bird") as s:
        s.ensure_session("s", "c", "blq", "cli", str(proj))
        rec = AttemptRecord(
            id=AttemptRecord.generate_id(),
            session_id="s",
            cmd="x",
            cwd=str(proj),
            client_id="c",
            timestamp=datetime.now() - timedelta(seconds=kw.pop("age", 120)),
            source_name="x",
            **kw,
        )
        s.write_attempt(rec)
        return rec.id


def _stale_ids(proj, min_age=1):
    with BirdStore.open(proj / ".bird") as s:
        return [str(a["id"]) for a in s.get_stale_pending_attempts(min_age)]


def test_a_run_from_another_host_is_not_judged_by_a_local_pid(proj):
    """A pid from another host proves nothing; pid 2**22+1 does not exist here."""
    BirdStore.open(proj / ".bird").close()
    other = _pending(proj, pid=4194305, hostname="not-" + socket.gethostname())
    assert other not in _stale_ids(proj)


def test_a_same_host_dead_pid_is_stale(proj):
    BirdStore.open(proj / ".bird").close()
    dead = _pending(proj, pid=4194305, hostname=socket.gethostname())
    assert dead in _stale_ids(proj)


def test_an_old_row_without_pid_is_cleaned_only_after_a_day(proj):
    BirdStore.open(proj / ".bird").close()
    young = _pending(proj, pid=None, hostname=socket.gethostname(), age=3600)
    old = _pending(proj, pid=None, hostname=socket.gethostname(), age=90000)
    ids = _stale_ids(proj)
    assert young not in ids
    assert old in ids


def test_follow_holds_no_lock_and_the_run_keeps_its_result(proj, tmp_path):
    run = start(proj, tmp_path, "exec", "--", "sh", "-c", SLOW)
    wait_pending(proj)
    follow = start(proj, tmp_path, "output", "--follow", "sh:1")
    out, err = run.communicate(timeout=30)
    assert run.returncode == 3, err[-600:]
    fout, ferr = follow.communicate(timeout=30)  # ends by itself
    assert "first" in fout and "last" in fout, (fout, ferr[-400:])
    done = blq(proj, tmp_path, "output", "sh:1", "--tail", "5")
    assert "last" in done.stdout, done.stdout


PID_RAISES = """
import sys, runpy
from blq.bird import BirdStore
def boom(self, attempt_id, pid):
    raise RuntimeError("pid update failed")
BirdStore.update_attempt_pid = boom
sys.argv = ["blq", *sys.argv[1:]]
runpy.run_module("blq", run_name="__main__")
"""


def test_a_failed_pid_update_does_not_lose_the_run(proj, tmp_path):
    """By then the outcome is stored; the pid is only information."""
    run = subprocess.run(
        [sys.executable, "-c", PID_RAISES, "exec", "--", "sh", "-c", "echo hi; exit 3"],
        cwd=proj,
        capture_output=True,
        text=True,
        env=env_for(tmp_path),
        timeout=60,
    )
    assert run.returncode == 3, run.stderr[-600:]
    out = blq(proj, tmp_path, "output", "sh:1", "--tail", "5")
    assert "hi" in out.stdout, (out.stdout, out.stderr[-300:])
    assert list((proj / ".bird" / "live").iterdir()) == []
