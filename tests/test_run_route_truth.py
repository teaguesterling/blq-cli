"""The route line states the route the run took.

A fallback to a local run (srun cannot reach the controller) must not leave a
`route: slurm` line behind; and `blq run --no-capture` prints a route line too.
"""

import signal
import subprocess
import sys
import time
from pathlib import Path

from .test_slurm_integration import HELLO, Env, _script, env  # noqa: F401

UNREACHABLE_SRUN = (
    "#!/bin/bash\n"
    'echo "srun: error: Unable to allocate resources: '
    'Unable to contact slurm controller (connect failure)" >&2\n'
    "exit 1\n"
)


def route_lines(proc) -> list[str]:
    return [ln for ln in proc.stderr.splitlines() if ln.startswith("route:")]


def test_a_fallback_to_local_never_prints_a_slurm_route(env: Env):  # noqa: F811
    env.write_policy()
    _script(Path(env.home.parent / "bin" / "srun"), UNREACHABLE_SRUN)

    done = env.blq("exec", "--", "echo", "hi-marker")

    assert "hi-marker" in done.stdout, done
    lines = route_lines(done)
    assert lines and not any(ln.startswith("route: slurm") for ln in lines), done.stderr
    assert lines[-1].startswith("route: local"), done.stderr


def test_a_slurm_run_prints_a_slurm_route(env: Env):  # noqa: F811
    env.write_policy()

    done = env.blq("exec", "--", "echo", "hi-marker")

    assert route_lines(done) == ["route: slurm partition=ci cpus=2 mem=1G"], done.stderr


def test_no_capture_prints_its_route_with_no_policy(env: Env):  # noqa: F811
    env.write_commands(HELLO)

    done = env.blq("run", "--no-capture", "hello")

    assert "hello-marker" in done.stdout, done
    assert route_lines(done) == ["route: local (no routing policy)"], done.stderr


def test_no_capture_prints_its_route_inside_the_roots(env: Env):  # noqa: F811
    env.write_policy()
    env.write_commands(HELLO)

    done = env.blq("run", "--no-capture", "hello")

    assert route_lines(done) == ["route: slurm partition=ci cpus=2 mem=1G"], done.stderr


def _interrupted_run(env: Env) -> subprocess.CompletedProcess[str]:  # noqa: F811
    """Start a slow `blq exec`, send SIGINT once the command is running, return its output."""
    marker = env.project / "started"
    proc = subprocess.Popen(
        [sys.executable, "-m", "blq", "exec", "--", "sh", "-c", f"touch {marker}; sleep 20"],
        cwd=env.project,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 60
    while not marker.exists() and time.monotonic() < deadline:
        time.sleep(0.1)
    proc.send_signal(signal.SIGINT)
    out, err = proc.communicate(timeout=60)
    return subprocess.CompletedProcess(proc.args, proc.returncode, out, err)


def test_an_interrupted_slurm_run_prints_its_route_once(env: Env):  # noqa: F811
    env.write_policy()

    done = _interrupted_run(env)

    assert route_lines(done) == ["route: slurm partition=ci cpus=2 mem=1G"], done.stderr


def test_an_interrupted_local_run_prints_its_route_once(env: Env):  # noqa: F811
    done = _interrupted_run(env)

    assert route_lines(done) == ["route: local (no routing policy)"], done.stderr
