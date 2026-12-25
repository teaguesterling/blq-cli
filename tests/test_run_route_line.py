"""`blq run` says where the run went: Slurm (with the partition) or local (with the reason).

Before, a run outside the Slurm roots ran locally and said nothing.
The policy file is `slurm.toml` in the blq config folder; each test points HOME and
XDG_CONFIG_HOME at a temporary folder, so no real config is read.
"""

import os
import subprocess
import sys

from blq.ext.slurm_policy import Route, SlurmResources, route_line


def run_exec(project, home, *args):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("COLUMNS", "BLQ_DISPLAY", "BLQ_ACTIVE_ROOT", "SLURM_JOB_ID")
    }
    env.update(HOME=str(home), XDG_CONFIG_HOME=str(home / ".config"))
    return subprocess.run(
        [sys.executable, "-m", "blq", "exec", "--name", "t", *args],
        cwd=project,
        capture_output=True,
        text=True,
        env=env,
    )


def test_route_line_names_the_partition_for_slurm():
    route = Route("slurm", "directory is inside the Slurm roots", SlurmResources("batch", 4, "8G"))

    assert route_line(route) == "route: slurm partition=batch cpus=4 mem=8G"


def test_route_line_gives_the_reason_for_local():
    assert route_line(Route("local", "no Slurm policy")) == "route: local (no Slurm policy)"


def test_run_with_no_slurm_config_says_it_ran_locally(tmp_path):
    project, home = tmp_path / "p", tmp_path / "home"
    project.mkdir()
    home.mkdir()

    done = run_exec(project, home, "--", "echo", "hi")

    assert "route: local (no routing policy)" in done.stderr.splitlines(), done.stderr


def test_run_outside_the_slurm_roots_says_so(tmp_path):
    project, home = tmp_path / "p", tmp_path / "home"
    (home / ".config" / "blq").mkdir(parents=True)
    project.mkdir()
    (home / ".config" / "blq" / "slurm.toml").write_text(f'roots = ["{tmp_path / "elsewhere"}"]\n')

    done = run_exec(project, home, "--", "echo", "hi")

    assert "route: local (directory is outside the Slurm roots)" in done.stderr.splitlines(), (
        done.stderr
    )
