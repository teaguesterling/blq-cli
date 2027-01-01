"""
Execution commands for blq CLI.

Handles running commands, importing logs, and capturing stdin.
"""

from __future__ import annotations

import argparse
import logging
import os
import platform
import queue
import re
import shlex
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid
from datetime import datetime
from pathlib import Path
from types import FrameType
from typing import Any, NoReturn

from blq.bird import (
    AttemptRecord,
    BirdStore,
    InvocationRecord,
    OutcomeRecord,
    write_bird_invocation,
)
from blq.commands.core import (
    RAW_DIR,
    BlqConfig,
    EventSummary,
    RunResult,
    _get_exit_code_reason,
    capture_ci_info,
    capture_environment,
    capture_git_info,
    detect_format_from_command,
    expand_command,
    find_executable,
    format_command_help,
    get_next_run_id,
    parse_log_content,
    write_run_parquet,
)
from blq.ext import CommandSpec, Executor, capture_env, echo, read_chunks
from blq.ext.discovery import load_extensions, order_extensions
from blq.ext.local_executor import LocalExecutor
from blq.ext.pipeline import run_pipeline
from blq.ext.slurm_executor import SlurmExecutor, memory_capped, srun_command
from blq.ext.slurm_policy import Route, decide_route, load_policy, route_line
from blq.locks import LockHeldError, acquire_lock, release_lock
from blq.output import COMMAND_COLUMN_WIDTH, one_line
from blq.short import DISPLAY_MODES, resolve_display, run_report

# Logger for lq status messages
logger = logging.getLogger("blq-cli")


def _compute_status_reason(
    status: str,
    exit_code: int,
    error_count: int,
    warning_count: int,
    source_name: str,
    timed_out: bool,
) -> str | None:
    """Compute a human-readable reason for the run status.

    Returns None when the status is self-evident (errors/warnings present, or OK).
    """
    if timed_out:
        return "Command timed out"

    if status == "FAIL" and error_count == 0 and warning_count == 0 and exit_code != 0:
        reason = _get_exit_code_reason(source_name, exit_code)
        if reason:
            return reason
        return f"Non-zero exit code ({exit_code}) with no errors detected"

    return None


def _make_synthetic_exit_event(
    source_name: str,
    exit_code: int,
    status_reason: str,
) -> dict:
    """Create a synthetic info-level event for non-zero exits with no parsed errors.

    This makes the exit condition visible in blq errors/events queries.
    """
    import hashlib

    fingerprint = hashlib.md5(f"{source_name}:exit_{exit_code}".encode()).hexdigest()[:16]

    return {
        "event_id": 1,
        "severity": "info",
        "message": status_reason,
        "error_code": f"exit_{exit_code}",
        "tool_name": source_name,
        "ref_file": None,
        "ref_line": None,
        "ref_column": None,
        "test_name": None,
        "fingerprint": fingerprint,
        "log_line_start": None,
        "log_line_end": None,
    }


# A build driver says nothing about the tool it runs: `make test` may run pytest.
_DRIVER_FORMATS = {
    "make_error",
    "cmake_build",
    "bazel_build",
    "gradle_build",
    "maven_build",
    "msbuild",
}


# pytest prints this line also with `-q`; duck_hunt's `auto` reads only the first 8 KB, so it
# misses it in a long log, and it counts a failure twice or not at all.
_PYTEST_SUMMARY = re.compile(r"^=+ short test summary info =+$", re.M)

_PYTEST_START = re.compile(
    r"^=+ (test session starts|FAILURES|ERRORS|short test summary info) =+$", re.M
)
_PYTEST_RESULT = re.compile(
    r"^(=+ )?(\d+ (failed|passed|errors?|skipped|xfailed|xpassed|deselected|warnings?)"
    r"|no tests ran)"
    r"[^\n]* in [\d.]+s[^\n]*$",
    re.M,
)

# Segments that only prepare or report; they run no tool whose output is parsed.
_SETUP = {"cd", "export", "set", "source", ".", "mkdir", "echo", "true"}
_SHELLS = {"sh", "bash", "dash", "zsh", "ksh", "eval"}  # they run more than one tool, hidden


def _single_tool(command: str) -> str | None:
    """The one segment of `command` that runs a tool, or None if there are two or it is unclear.

    Segments split at `;`, `&&`, `||`, `&` and newlines outside quotes; a pipe stays inside its
    segment. A subshell, `$(...)`, backticks and any shell word (`sh`, `bash`, `eval`...) give None.
    """
    if "`" in command or "$(" in command:
        return None
    try:
        lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
        lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
        tokens = list(lex)
    except ValueError:
        return None
    segments: list[list[str]] = [[]]
    for tok in tokens:
        if "(" in tok or ")" in tok:
            return None
        if set(tok) <= set(";&|\n") and tok.replace("\n", "") not in ("|", "|&"):
            segments.append([])
        else:
            segments[-1].append(tok)
    tools = [
        seg
        for seg in segments
        if seg
        and (seg[0] not in _SETUP or "|" in seg)
        and not all(re.fullmatch(r"\w+=.*", t) for t in seg)
    ]
    if len(tools) != 1 or any(os.path.basename(t) in _SHELLS for t in tools[0]):
        return None
    return shlex.join(tools[0])


def _parse_run(output: str, format_hint: str, command: str) -> tuple[list[dict[str, Any]], str]:
    """Parse a run's log: the events, and the format hint that produced them.

    On `auto`, the command's tool names the format (duck_hunt's own auto guess reads only the
    first 8 KB, which misses the summary of a long pytest log), but only when the command runs
    one tool. A format that finds no event, a build driver and a command that runs two tools
    leave the log to `auto`; then a pytest summary in the log still counts: `pytest_text` reads
    the pytest failures, `auto` the events of any other tool.
    """
    if format_hint == "auto":
        tool = _single_tool(command)
        guess = detect_format_from_command(tool) if tool else "auto"
        if guess != "auto" and guess not in _DRIVER_FORMATS:
            events = parse_log_content(output, guess)
            if events:
                return events, guess
    if (
        format_hint == "auto"
        and "short test summary info" in output
        and _PYTEST_SUMMARY.search(output)
    ):
        pytest_events = parse_log_content(output, "pytest_text")
        if pytest_events:
            rest = _without_pytest(output)
            others = parse_log_content(rest, "auto") if rest.strip() else []
            # make's `Error 1` only says that the failures above made the target fail.
            others = [e for e in others if e.get("tool_name") != "make"]
            return pytest_events + others, "pytest_text+auto" if others else "pytest_text"
    return parse_log_content(output, format_hint), format_hint


def _without_pytest(output: str) -> str:
    """The log without its pytest runs: each from its first header to its result line."""
    rest, pos = [], 0
    while start := _PYTEST_START.search(output, pos):
        rest.append(output[pos : start.start()])
        summary = _PYTEST_SUMMARY.search(output, start.start())
        result = _PYTEST_RESULT.search(output, summary.end()) if summary else None
        pos = result.end() if result else len(output)
    return "".join(rest) + output[pos:]


def _print_run_summary(
    result: RunResult,
    source_name: str,
    show_events: bool = True,
    max_events: int = 10,
    compact: str = "adaptive",
) -> None:
    """Print a formatted run summary to stderr.

    Args:
        result: The run result to summarize
        source_name: Name of the source (e.g., "test-all")
        show_events: Whether to show individual events
        max_events: Maximum number of events to show
        compact: Output mode - "never" (always show events), "always" (always show
                 raw output), or "adaptive" (show raw if shorter than events)
    """
    # Status indicators
    status_icons = {
        "OK": "\033[32m✓\033[0m",  # Green checkmark
        "FAIL": "\033[31m✗\033[0m",  # Red X
        "WARN": "\033[33m⚠\033[0m",  # Yellow warning
        "TIMEOUT": "\033[35m⏱\033[0m",  # Magenta clock
    }
    icon = status_icons.get(result.status, "?")

    # Build run ref
    run_ref = f"{source_name}:{result.run_id}"

    # Build counts string
    counts = []
    error_count = result.summary.get("errors", 0)
    warning_count = result.summary.get("warnings", 0)
    if error_count > 0:
        counts.append(f"{error_count} error{'s' if error_count != 1 else ''}")
    if warning_count > 0:
        counts.append(f"{warning_count} warning{'s' if warning_count != 1 else ''}")
    counts_str = ", ".join(counts) if counts else "no issues"

    # Print header line
    print(
        f"\n{icon} {run_ref} | {result.status} | {result.duration_sec:.1f}s | {counts_str}",
        file=sys.stderr,
    )

    # Determine if we should use compact mode (show raw output instead of events)
    use_compact = False
    if compact == "always":
        use_compact = True
    elif compact == "adaptive" and show_events and (result.errors or result.warnings):
        # Calculate how many lines the events output would take
        events = result.errors[:max_events]
        if result.warnings and len(events) < max_events:
            events.extend(result.warnings[: max_events - len(events)])
        events_line_count = len(events)
        remaining = error_count + warning_count - len(events)
        if remaining > 0:
            events_line_count += 1  # "... and N more" line

        # Get raw output line count
        raw_lines_val = result.output_stats.get("lines", 0) if result.output_stats else 0
        raw_line_count = raw_lines_val if isinstance(raw_lines_val, int) else 0

        # Use compact if events would take more lines than raw output
        if raw_line_count > 0 and events_line_count > raw_line_count:
            use_compact = True

    # Compact mode: show raw output tail + summary
    if use_compact and result.output_stats:
        tail_val = result.output_stats.get("tail", [])
        tail: list[str] = tail_val if isinstance(tail_val, list) else []
        if tail:
            print("  -- output --", file=sys.stderr)
            for line in tail:
                print(f"  {line}", file=sys.stderr)
            lines_val = result.output_stats.get("lines", 0)
            total_lines = lines_val if isinstance(lines_val, int) else 0
            if total_lines > len(tail):
                print(f"  ... ({total_lines} total lines)", file=sys.stderr)
        print(file=sys.stderr)  # Blank line after summary
        return

    # Normal mode: print individual events
    if show_events and (result.errors or result.warnings):
        events = result.errors[:max_events]
        if result.warnings and len(events) < max_events:
            events.extend(result.warnings[: max_events - len(events)])

        for e in events:
            # Truncate message to fit on one line
            msg = (e.message or "")[:60]
            if len(e.message or "") > 60:
                msg += "..."
            loc = e.location()
            # Format: ref  location  message
            print(f"  {e.ref:<12} {loc:<30} {msg}", file=sys.stderr)

        remaining = error_count + warning_count - len(events)
        if remaining > 0:
            print(f"  ... and {remaining} more", file=sys.stderr)

    print(file=sys.stderr)  # Blank line after summary


#: Seconds after which a piped run that is still going names its ref (see `announce`).
ANNOUNCE_SECONDS = 2.0


def _error_limit(args: argparse.Namespace) -> int:
    """The `--error-limit` of a run that does not print a report: 20 unless it is set."""
    limit = getattr(args, "error_limit", None)
    return 20 if limit is None else limit


def _announce_run(ref: str) -> None:
    sys.stdout.write(f"RUN ref={ref} log: blq output {ref}\n")
    sys.stdout.flush()


def _display(args: argparse.Namespace, user_config) -> tuple[str, bool, bool]:
    """Decide the display: (mode, print a report after the run, set COLUMNS for the child).

    The mode is the flag, then BLQ_DISPLAY, then the config key, then `auto`.
    `--raw` and `--summary` are short forms of `--display raw` and `--display summary`;
    two that disagree exit 2 before anything runs. `auto` is `raw` on a terminal.
    `--json`, `--markdown` and `--quiet` keep their own output.
    """
    asked = {
        "--raw": "raw" if getattr(args, "raw", False) else None,
        "--summary": "summary" if getattr(args, "summary", False) else None,
        "--display": getattr(args, "display", None),
    }
    named = {flag: mode for flag, mode in asked.items() if mode in DISPLAY_MODES}
    if len(set(named.values())) > 1:
        shown = " and ".join(
            f"{flag} {mode}" if flag == "--display" else flag for flag, mode in named.items()
        )
        print(f"blq: {shown} disagree; give one display mode", file=sys.stderr)
        sys.exit(2)
    flag = next(iter(named.values()), None) or getattr(args, "display", None)
    mode = resolve_display(flag, getattr(user_config, "display", None))
    raw = mode == "raw" or (mode == "auto" and sys.stdout.isatty())
    structured = any(getattr(args, a, False) for a in ("json", "markdown", "quiet"))
    return mode, not raw and not structured, not raw


def _make_event_summary(run_id: int, e: dict) -> EventSummary:
    """Create an EventSummary from an event dict."""
    return EventSummary(
        ref=f"{run_id}:{e.get('event_id', 0)}",
        severity=e.get("severity"),
        ref_file=e.get("ref_file"),
        ref_line=e.get("ref_line"),
        ref_column=e.get("ref_column"),
        message=e.get("message"),
        error_code=e.get("error_code"),
        fingerprint=e.get("fingerprint"),
        test_name=e.get("test_name"),
        log_line_start=e.get("log_line_start"),
        log_line_end=e.get("log_line_end"),
    )


def _execute_with_live_output(
    command: str,
    source_name: str,
    source_type: str,
    config: BlqConfig,
    format_hint: str = "auto",
    quiet: bool = False,
    keep_raw: bool | None = None,
    error_limit: int = 50,
    session_id: str | None = None,
    capture_env_vars: list[str] | None = None,
    timeout: int | None = None,
    extension_data: dict[str, Any] | None = None,
    lock_name: str | None = None,
    no_lock: bool = False,
    wait_lock: int | None = None,
    slurm: bool | dict[str, Any] | None = None,
    announce: bool = False,
    columns: bool = True,
) -> RunResult:
    """Execute command with live output streaming (attempts/outcomes pattern).

    This function writes output to live files during execution, enabling
    inspection of long-running commands. Uses the BIRD v5 attempts/outcomes
    pattern for tracking command status.

    Flow:
    1. Write attempt record (command is now visible as 'pending')
    2. Create live output directory and files
    3. Execute command, streaming output to live files
    4. Write outcome record (command is now 'completed')
    5. Finalize live output (move to blob storage)
    6. Clean up live directory

    Args:
        command: The shell command to execute
        source_name: Name to use for this run in the logs
        source_type: Type of source ("run", "exec", "watch")
        config: BlqConfig with project settings
        format_hint: Log format hint for parsing
        quiet: If True, don't stream command output to stdout
        announce: If True, name the run ref and the log command on stdout when the command
            is still running after ANNOUNCE_SECONDS, and print a status line if a signal ends it
        columns: If False, leave COLUMNS alone in the child (raw display)
        keep_raw: If True, save raw log output to blob storage
        error_limit: Maximum number of errors to include in result
        session_id: Optional session ID for grouping related runs
        capture_env_vars: Environment variables to capture
        timeout: Timeout in seconds

    Returns:
        RunResult with execution details and parsed events
    """
    if keep_raw is None:
        keep_raw = config.keep_raw
    lq_dir = config.lq_dir

    if capture_env_vars is None:
        capture_env_vars = config.capture_env.copy()

    # Capture execution context at start (before opening DB)
    cwd = os.getcwd()
    executable_path = find_executable(command)
    environment = capture_environment(capture_env_vars)
    hostname = socket.gethostname()
    platform_name = platform.system()
    arch = platform.machine()
    git_info = capture_git_info()
    ci_info = capture_ci_info()
    started_at = datetime.now()

    client_id = f"blq-{source_type}"
    effective_session_id = session_id or source_name

    # Create attempt record (will be written)
    attempt = AttemptRecord(
        id=AttemptRecord.generate_id(),
        session_id=effective_session_id,
        cmd=command,
        cwd=cwd,
        client_id=client_id,
        timestamp=started_at,
        executable=executable_path,
        # blq's own pid: alive as long as the run is, on the local and the Slurm route. The
        # command's pid replaces it when the command ends.
        pid=os.getpid(),
        format_hint=format_hint if format_hint != "auto" else None,
        hostname=hostname,
        tag=source_name,
        source_name=source_name,
        source_type=source_type,
        environment=environment or None,
        platform=platform_name,
        arch=arch,
        git_commit=git_info.commit,
        git_branch=git_info.branch,
        git_dirty=git_info.dirty,
        ci=ci_info,
        extension_data=extension_data,
    )

    # Lock acquisition (before DB access)
    locks_dir = config.lq_dir / "locks"
    held_lock_name: str | None = None

    if lock_name and not no_lock:
        if wait_lock is not None:
            deadline = time.time() + wait_lock
            while True:
                try:
                    acquire_lock(locks_dir, lock_name, os.getpid(), attempt.id, command)
                    held_lock_name = lock_name
                    break
                except LockHeldError:
                    if time.time() >= deadline:
                        raise
                    remaining = deadline - time.time()
                    wait_time = min(1.0, remaining)
                    if not quiet:
                        logger.info(
                            "Lock '%s' held, waiting (%.0fs remaining)...",
                            lock_name,
                            remaining,
                        )
                    time.sleep(wait_time)
        else:
            acquire_lock(locks_dir, lock_name, os.getpid(), attempt.id, command)
            held_lock_name = lock_name

    try:
        # =========================================================================
        # Window 1: Pre-execution DB access (minimal lock time)
        # Uses retry to handle potential lock contention from concurrent commands
        # =========================================================================
        with BirdStore.open_with_retry(lq_dir) as store:
            # Ensure session exists
            store.ensure_session(
                session_id=effective_session_id,
                client_id=client_id,
                invoker="blq",
                invoker_type="cli",
                cwd=cwd,
            )

            # Write attempt - command is now visible as 'pending'
            attempt_id = store.write_attempt(attempt)
            run_id = store.get_next_run_number()

            # Create live output directory
            live_meta = {
                "cmd": command,
                "source_name": source_name,
                "started_at": started_at.isoformat(),
                "attempt_id": attempt_id,
                "run_id": run_id,
            }
            live_dir = store.create_live_dir(attempt_id, live_meta)
            live_output_path = store.get_live_output_path(attempt_id, "combined")
        # Connection closed - DB unlocked during subprocess execution

        logger.debug(f"Running: {command}")
        logger.debug(f"Attempt ID: {attempt_id}")
        logger.debug(f"Run ID: {run_id}")

        # Build CommandSpec for the extension pipeline
        cmd_spec = CommandSpec(
            command=command,
            original_command=command,
            command_name=source_name,
            attempt_id=attempt_id,
            workspace=config.lq_dir.parent,  # project root
            cwd=Path(cwd),
            live_dir=live_dir,
            env=environment or {},
            timeout=timeout,
            extension_data=extension_data.copy() if extension_data else {},
        )

        # Load and run extensions through the pipeline
        extensions = load_extensions()
        ordered = order_extensions(extensions)

        # Create executor with live output path
        executor: Executor
        policy = load_policy()
        route = decide_route(policy, cmd_spec.cwd, slurm, {**os.environ, **cmd_spec.env})
        show_route = announce or not quiet

        def route_text(taken: Route) -> str:
            # No policy file: the Slurm feature is not set up, so the line does not name it
            return "route: local (no routing policy)" if policy is None else route_line(taken)

        # A local route is known now; a Slurm route can still fall back, so it is printed
        # after the run, from the route the executor took.
        if show_route and route.kind == "local":
            print(route_text(route), file=sys.stderr)
        if policy is None:
            executor = LocalExecutor(
                quiet=quiet, live_output_path=live_output_path, columns=columns
            )
        else:
            executor = SlurmExecutor(
                route, policy, quiet=quiet, live_output_path=live_output_path, columns=columns
            )

        # Run the pipeline: prepare -> execute -> collect
        ref = f"{source_name}:{run_id}"
        announcer: threading.Timer | None = None
        if announce:
            # A short run prints no start line. A long one must not look dead, and a
            # watcher that kills it must have the ref.
            announcer = threading.Timer(ANNOUNCE_SECONDS, _announce_run, args=(ref,))
            announcer.daemon = True
            announcer.start()
        try:
            exec_result = run_pipeline(cmd_spec, ordered, executor)
        except (KeyboardInterrupt, SystemExit) as stop:
            if announcer:
                announcer.cancel()
            if show_route and route.kind != "local":
                taken = executor.taken if isinstance(executor, SlurmExecutor) else route
                print(route_text(taken), file=sys.stderr)
            if announce:
                code = 130 if isinstance(stop, KeyboardInterrupt) else stop.code
                sys.stdout.write(f"KILLED exit={code} ref={ref} log: blq output {ref}\n")
                sys.stdout.flush()
            raise

        if announcer:
            announcer.cancel()
        if show_route and route.kind != "local":
            taken = executor.taken if isinstance(executor, SlurmExecutor) else route
            print(route_text(taken), file=sys.stderr)

        # Update PID in live metadata (filesystem)
        if exec_result.pid is not None:
            # Write to live metadata first (filesystem fallback)
            try:
                meta_path = Path(live_dir) / "meta.json"
                if meta_path.exists():
                    import json as json_mod

                    meta = json_mod.loads(meta_path.read_text())
                    meta["pid"] = exec_result.pid
                    meta_path.write_text(json_mod.dumps(meta))
            except Exception:
                pass  # Best-effort filesystem write
            # The DB row keeps blq's pid until the outcome is stored (Window 2), so a
            # pending row never holds the pid of a command that has ended.

        # Extract results for the rest of the function
        exit_code = exec_result.exit_code
        output = exec_result.output
        output_lines = output.splitlines(keepends=True)
        completed_at = exec_result.completed_at
        duration_ms = exec_result.duration_ms
        timed_out = exec_result.timeout
        process_pid = exec_result.pid

        # Merge collector metrics into extension_data for persistence
        if exec_result.metrics:
            cmd_spec.extension_data.setdefault("metrics", {}).update(exec_result.metrics)

        # Parse output for events (before opening DB connection)
        events, format_hint = _parse_run(output, format_hint, command)

        # Generate sandbox context event for failed sandboxed commands
        if cmd_spec.extension_data.get("sandbox") and exit_code != 0:
            import hashlib

            sandbox = cmd_spec.extension_data["sandbox"]
            grade_w = cmd_spec.extension_data.get("sandbox_grade_w", "unknown")
            ceiling = cmd_spec.extension_data.get("sandbox_effects_ceiling", "unknown")

            dims = []
            for key in ("network", "filesystem", "processes"):
                if key in sandbox:
                    dims.append(f"{key}={sandbox[key]}")
            spec_summary = ", ".join(dims) if dims else "custom"

            events.append(
                {
                    "severity": "info",
                    "message": (
                        f"Command failed in sandbox ({spec_summary},"
                        f" grade_w={grade_w}, effects_ceiling={ceiling})"
                    ),
                    "code": f"sandbox_exit_{exit_code}",
                    "fingerprint": hashlib.blake2b(
                        f"sandbox:{grade_w}:{ceiling}:{exit_code}".encode(),
                        digest_size=8,
                    ).hexdigest(),
                }
            )

        # Detect specific sandbox violations in output
        if cmd_spec.extension_data.get("sandbox") and exit_code != 0 and output:
            from blq_sandbox.violations import detect_violations

            sandbox = cmd_spec.extension_data["sandbox"]
            violations = detect_violations(output, sandbox)
            for v in violations:
                events.append(
                    {
                        "severity": "info",
                        "message": f"Sandbox {v.dimension} violation: {v.pattern}",
                        "code": f"sandbox_violation_{v.dimension}",
                        "fingerprint": hashlib.blake2b(
                            f"sandbox_violation:{v.dimension}:{v.pattern}".encode(),
                            digest_size=8,
                        ).hexdigest(),
                        "log_line_start": v.line_number,
                        "log_line_end": v.line_number,
                    }
                )

        # =========================================================================
        # Window 2: Post-execution DB access (minimal lock time)
        # Uses retry to handle potential lock contention from concurrent commands
        # =========================================================================
        with BirdStore.open_with_retry(lq_dir) as store:
            # Write outcome - command is now 'completed'
            outcome = OutcomeRecord(
                attempt_id=attempt_id,
                completed_at=completed_at,
                exit_code=exit_code if not timed_out else None,
                duration_ms=duration_ms,
                timeout=timed_out,
            )
            store.write_outcome(outcome)
            if process_pid is not None:
                try:
                    store.update_attempt_pid(attempt_id, process_pid)
                except Exception:
                    # Safe to ignore: the outcome is stored, so the row is no longer
                    # pending. The pid is only information by now (the base ignored it too).
                    pass

            # Also write to invocations table for backward compatibility
            # (blq_events_flat joins events with invocations, not attempts)
            invocation = InvocationRecord(
                id=attempt_id,  # Same ID so events can join
                session_id=effective_session_id,
                cmd=command,
                cwd=cwd,
                client_id=client_id,
                timestamp=started_at,
                duration_ms=duration_ms,
                exit_code=exit_code if not timed_out else -1,  # -1 indicates timeout
                executable=executable_path,
                format_hint=format_hint if format_hint != "auto" else None,
                hostname=hostname,
                pid=process_pid,
                tag=source_name,
                source_name=source_name,
                source_type=source_type,
                environment=environment or None,
                platform=platform_name,
                arch=arch,
                git_commit=git_info.commit,
                git_branch=git_info.branch,
                git_dirty=git_info.dirty,
                ci=ci_info,
                extension_data=cmd_spec.extension_data or None,
            )
            store.write_invocation(invocation)

            # Update attempt with enriched extension_data (grades, metrics)
            if cmd_spec.extension_data:
                store.update_attempt_extension_data(attempt_id, cmd_spec.extension_data)

            # Write events
            store.write_events(
                attempt_id,
                events,
                client_id=client_id,
                format_used=format_hint if format_hint != "auto" else None,
                hostname=hostname,
            )

            # Run eager annotators on stored events
            from blq.ext.annotator import RunContext, load_annotators, run_annotators

            annotators = load_annotators()
            if annotators:
                run_context = RunContext(
                    conn=store._conn,
                    invocation_id=attempt_id,
                    source_root=config.lq_dir.parent,
                )
                run_annotators(run_context, annotators, eager_only=True)

            # Keep the log in blob storage, so `blq output` has it. Retention
            # prunes it. keep_raw only adds the plain file under raw/.
            store.finalize_live_output(attempt_id, "combined")

            # Clean up live directory
            store.cleanup_live_dir(attempt_id)
        # Connection closed

        # Save raw output to .bird/raw/ if requested (filesystem only, no DB)
        if keep_raw:
            raw_file = lq_dir / RAW_DIR / f"{run_id:03d}.log"
            raw_file.parent.mkdir(parents=True, exist_ok=True)
            raw_file.write_text(output)

        # Build structured result
        error_events = [e for e in events if e.get("severity") == "error"]
        warning_events = [e for e in events if e.get("severity") == "warning"]

        if timed_out:
            status = "TIMEOUT"
        elif error_events:
            status = "FAIL"
        elif warning_events:
            status = "WARN"
        elif exit_code != 0:
            status = "FAIL"
        else:
            status = "OK"

        # Compute status_reason and synthetic event for unexplained failures
        status_reason = _compute_status_reason(
            status, exit_code, len(error_events), len(warning_events), source_name, timed_out
        )
        if status == "FAIL" and not error_events and not warning_events and exit_code != 0:
            synthetic = _make_synthetic_exit_event(source_name, exit_code, status_reason or "")
            events.append(synthetic)

        # Build output stats
        tail_lines = 5
        max_line_length = 120

        def _truncate_line(ln: str) -> str:
            stripped = ln.rstrip("\n\r")
            if len(stripped) > max_line_length:
                return stripped[:max_line_length] + "..."
            return stripped

        output_stats: dict[str, int | list[str]] = {
            "lines": len(output_lines),
            "bytes": len(output),
            "head": [_truncate_line(ln) for ln in output_lines[:tail_lines]],
            "tail": [_truncate_line(ln) for ln in output_lines[-tail_lines:]],
        }

        # Re-count after potential synthetic event
        all_events = events
        info_events = [e for e in all_events if e.get("severity") == "info"]

        return RunResult(
            run_id=run_id,
            command=command,
            status=status,
            exit_code=exit_code,
            started_at=started_at.isoformat(),
            completed_at=completed_at.isoformat(),
            duration_sec=duration_ms / 1000.0,
            summary={
                "total_events": len(all_events),
                "errors": len(error_events),
                "warnings": len(warning_events),
                "info": len(info_events),
            },
            errors=[_make_event_summary(run_id, e) for e in error_events[:error_limit]],
            warnings=[_make_event_summary(run_id, e) for e in warning_events[:error_limit]],
            infos=[_make_event_summary(run_id, e) for e in info_events[:error_limit]],
            parquet_path=str(lq_dir / "blq.duckdb"),
            output_stats=output_stats,
            source_name=source_name,
            status_reason=status_reason,
            extension_data=cmd_spec.extension_data or extension_data,
            log=output,
        )
    finally:
        if held_lock_name:
            release_lock(locks_dir, held_lock_name)


def _execute_command(
    command: str,
    source_name: str,
    source_type: str,
    config: BlqConfig,
    format_hint: str = "auto",
    quiet: bool = False,
    keep_raw: bool | None = None,
    error_limit: int = 50,
    session_id: str | None = None,
    capture_env_vars: list[str] | None = None,
    timeout: int | None = None,
    extension_data: dict[str, Any] | None = None,
    lock_name: str | None = None,
    no_lock: bool = False,
    wait_lock: int | None = None,
    slurm: bool | dict[str, Any] | None = None,
    announce: bool = False,
    columns: bool = True,
) -> RunResult:
    """Execute a command and capture its output.

    This is the core execution function used by cmd_run, cmd_exec, and cmd_watch.
    Unlike the CLI commands, this function returns a RunResult instead of calling
    sys.exit, allowing callers to handle the result.

    Args:
        command: The shell command to execute
        source_name: Name to use for this run in the logs
        source_type: Type of source ("run", "exec", "watch")
        config: BlqConfig with project settings
        format_hint: Log format hint for parsing
        quiet: If True, don't stream command output
        keep_raw: If True, save raw log output. If None, uses config.keep_raw setting.
        error_limit: Maximum number of errors to include in result
        session_id: Optional session ID for grouping related runs (watch mode)
        capture_env_vars: Environment variables to capture (default: config.capture_env)
        timeout: Timeout in seconds. If None, no timeout is applied.
        lock_name: Optional lock name for resource contention.
        no_lock: If True, bypass lock even if lock_name is set.
        wait_lock: If set, wait up to this many seconds for the lock.
        slurm: The command's Slurm override (False opts out, a table sets resources).
            Only BIRD mode routes through Slurm; legacy parquet mode always runs locally.

    Returns:
        RunResult with execution details and parsed events
    """
    # For BIRD mode, use live output streaming with attempts/outcomes pattern
    if config.use_bird:
        return _execute_with_live_output(
            command=command,
            source_name=source_name,
            source_type=source_type,
            config=config,
            format_hint=format_hint,
            quiet=quiet,
            keep_raw=keep_raw,
            error_limit=error_limit,
            session_id=session_id,
            capture_env_vars=capture_env_vars,
            timeout=timeout,
            extension_data=extension_data,
            lock_name=lock_name,
            no_lock=no_lock,
            wait_lock=wait_lock,
            slurm=slurm,
            announce=announce,
            columns=columns,
        )

    # Legacy parquet mode - write everything at the end
    # Resolve keep_raw from config if not explicitly set
    if keep_raw is None:
        keep_raw = config.keep_raw
    lq_dir = config.lq_dir

    if capture_env_vars is None:
        capture_env_vars = config.capture_env.copy()

    run_id = get_next_run_id(lq_dir)
    started_at = datetime.now()

    # Capture execution context
    cwd = os.getcwd()
    executable_path = find_executable(command)
    environment = capture_environment(capture_env_vars)
    hostname = socket.gethostname()
    platform_name = platform.system()
    arch = platform.machine()
    git_info = capture_git_info()
    ci_info = capture_ci_info()

    logger.debug(f"Running: {command}")
    logger.debug(f"Run ID: {run_id}")
    if timeout:
        logger.debug(f"Timeout: {timeout}s")

    # Track subprocess for signal handling
    process: subprocess.Popen[bytes] | None = None

    def _cleanup_subprocess(signum: int, frame: FrameType | None) -> None:
        """Signal handler that terminates subprocess before exiting."""
        nonlocal process
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        else:
            sys.exit(128 + signum)

    # Register signal handlers
    original_sigint = signal.signal(signal.SIGINT, _cleanup_subprocess)
    original_sigterm = signal.signal(signal.SIGTERM, _cleanup_subprocess)

    try:
        # Run command, capturing output with timeout support
        # Use start_new_session to create process group for clean termination
        process = subprocess.Popen(
            command,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=capture_env(columns=columns),
        )

        output_lines: list[str] = []
        timed_out = False
        assert process.stdout is not None  # stdout=PIPE ensures this

        if timeout is None:
            # No timeout - simple synchronous read
            for raw, line in read_chunks(process.stdout):
                if not quiet:
                    echo(raw, line, not columns)
                output_lines.append(line)
            exit_code = process.wait()
        else:
            # Timeout enabled - use threading to read output while monitoring time
            output_queue: queue.Queue[tuple[bytes, str] | None] = queue.Queue()

            def read_output() -> None:
                """Read output lines and put them in queue."""
                try:
                    assert process.stdout is not None
                    for item in read_chunks(process.stdout):
                        output_queue.put(item)
                finally:
                    output_queue.put(None)  # Signal done

            reader_thread = threading.Thread(target=read_output, daemon=True)
            reader_thread.start()

            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    timed_out = True
                    break

                try:
                    queue_line = output_queue.get(timeout=min(remaining, 0.5))
                    if queue_line is None:  # Reader finished
                        break
                    if not quiet:
                        echo(*queue_line, not columns)
                    output_lines.append(queue_line[1])
                except queue.Empty:
                    # Check if process has finished
                    if process.poll() is not None:
                        # Drain remaining output
                        while True:
                            try:
                                drain_line = output_queue.get_nowait()
                                if drain_line is None:
                                    break
                                if not quiet:
                                    echo(*drain_line, not columns)
                                output_lines.append(drain_line[1])
                            except queue.Empty:
                                break
                        break

            if timed_out:
                # Kill entire process group (handles shell=True properly)
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    process.kill()  # Fallback
                if not quiet:
                    sys.stdout.write(f"\n[TIMEOUT after {timeout}s]\n")
                    sys.stdout.flush()
                # Give reader thread a moment to finish
                reader_thread.join(timeout=1.0)
                # Drain any remaining output that was captured
                while True:
                    try:
                        timeout_line = output_queue.get_nowait()
                        if timeout_line is None:
                            break
                        output_lines.append(timeout_line[1])
                    except queue.Empty:
                        break
                exit_code = -1  # Indicate timeout
            else:
                exit_code = process.wait()
                reader_thread.join(timeout=1.0)
    finally:
        # Restore original signal handlers
        signal.signal(signal.SIGINT, original_sigint)
        signal.signal(signal.SIGTERM, original_sigterm)
        # Ensure subprocess is terminated if still running
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass

    completed_at = datetime.now()
    output = "".join(output_lines)
    output_lines = output.splitlines(keepends=True)  # the reads are chunks, not lines
    duration_sec = (completed_at - started_at).total_seconds()

    # Save raw output if requested
    if keep_raw:
        raw_file = lq_dir / RAW_DIR / f"{run_id:03d}.log"
        raw_file.parent.mkdir(parents=True, exist_ok=True)
        raw_file.write_text(output)

    # Parse output
    events, format_hint = _parse_run(output, format_hint, command)

    # Build run metadata
    # tag is the logical command name (how user refers to it, e.g., "build", "test")
    run_meta = {
        "run_id": run_id,
        "source_name": source_name,
        "source_type": source_type,
        "tag": source_name,  # Logical command name for easy lookup
        "command": command,
        "started_at": started_at.isoformat(),
        "completed_at": completed_at.isoformat(),
        "exit_code": exit_code,
        "cwd": cwd,
        "executable_path": executable_path,
        "environment": environment or None,
        "hostname": hostname,
        "platform": platform_name,
        "arch": arch,
        "git_commit": git_info.commit,
        "git_branch": git_info.branch,
        "git_dirty": git_info.dirty,
        "ci": ci_info,
        "session_id": session_id,
        "timed_out": timed_out,
    }

    # Write using appropriate storage backend
    if config.use_bird:
        # BIRD storage mode - write to DuckDB tables
        output_bytes = output.encode("utf-8") if keep_raw else None
        inv_id, filepath = write_bird_invocation(events, run_meta, lq_dir, output_bytes)
        # For BIRD mode, we use a sequential run number for display
        # but the actual ID is a UUID stored in inv_id
    else:
        # Legacy parquet storage mode
        filepath = write_run_parquet(events, run_meta, lq_dir)

    # Build structured result
    error_events = [e for e in events if e.get("severity") == "error"]
    warning_events = [e for e in events if e.get("severity") == "warning"]

    # Determine status
    if timed_out:
        status = "TIMEOUT"
    elif error_events:
        status = "FAIL"
    elif warning_events:
        status = "WARN"
    elif exit_code != 0:
        status = "FAIL"
    else:
        status = "OK"

    # Compute status_reason and synthetic event for unexplained failures
    status_reason = _compute_status_reason(
        status, exit_code, len(error_events), len(warning_events), source_name, timed_out
    )
    if status == "FAIL" and not error_events and not warning_events and exit_code != 0:
        synthetic = _make_synthetic_exit_event(source_name, exit_code, status_reason or "")
        events.append(synthetic)

    # Build output stats for visibility when no events are parsed
    tail_lines = 5
    max_line_length = 120  # Truncate long lines to conserve context

    def _truncate_line(ln: str) -> str:
        stripped = ln.rstrip("\n\r")
        if len(stripped) > max_line_length:
            return stripped[:max_line_length] + "..."
        return stripped

    output_stats: dict[str, int | list[str]] = {
        "lines": len(output_lines),
        "bytes": len(output),
        "head": [_truncate_line(ln) for ln in output_lines[:tail_lines]],
        "tail": [_truncate_line(ln) for ln in output_lines[-tail_lines:]],
    }

    # Re-count after potential synthetic event
    all_events = events
    info_events = [e for e in all_events if e.get("severity") == "info"]

    return RunResult(
        run_id=run_id,
        command=command,
        status=status,
        exit_code=exit_code,
        started_at=started_at.isoformat(),
        completed_at=completed_at.isoformat(),
        duration_sec=duration_sec,
        summary={
            "total_events": len(all_events),
            "errors": len(error_events),
            "warnings": len(warning_events),
            "info": len(info_events),
        },
        errors=[_make_event_summary(run_id, e) for e in error_events[:error_limit]],
        warnings=[_make_event_summary(run_id, e) for e in warning_events[:error_limit]],
        infos=[_make_event_summary(run_id, e) for e in info_events[:error_limit]],
        parquet_path=str(filepath),
        source_name=source_name,
        output_stats=output_stats,
        status_reason=status_reason,
        extension_data=extension_data,
        log=output,
    )


def _find_similar_commands(name: str, registered: list[str], max_results: int = 3) -> list[str]:
    """Find registered commands similar to the given name.

    Uses simple heuristics: prefix match, suffix match, and substring match.
    """
    if not registered:
        return []

    name_lower = name.lower()
    similar = []

    # Exact prefix match (e.g., "tes" -> "test")
    for cmd in registered:
        if cmd.lower().startswith(name_lower) or name_lower.startswith(cmd.lower()):
            similar.append(cmd)

    # Suffix match (e.g., "tests" ends with "test" pattern)
    if not similar:
        for cmd in registered:
            if cmd.lower().endswith(name_lower) or name_lower.endswith(cmd.lower()):
                similar.append(cmd)

    # Substring match
    if not similar:
        for cmd in registered:
            if name_lower in cmd.lower() or cmd.lower() in name_lower:
                similar.append(cmd)

    # Simple edit distance for close matches (off by one character)
    if not similar:
        for cmd in registered:
            if abs(len(cmd) - len(name)) <= 2:
                # Check if only differs by 1-2 chars
                matches = sum(a == b for a, b in zip(name_lower, cmd.lower()))
                if matches >= min(len(name), len(cmd)) - 2:
                    similar.append(cmd)

    return similar[:max_results]


def _parse_command_args(
    cli_args: list[str],
    positional_limit: int | None = None,
) -> tuple[dict[str, str], list[str], list[str]]:
    """Parse CLI arguments into named args, positional args, and extra args.

    Supports multiple syntax styles:
    - key=value: Named argument
    - --key=value: Named argument (CLI-style)
    - positional: Positional argument for placeholders
    - -- or ::: Separator for passthrough args

    Args:
        cli_args: List of CLI arguments after the command name
        positional_limit: If set, only use this many positional args for placeholders

    Returns:
        Tuple of (named_args, positional_args, extra_args)
        - named_args: Dict of key=value arguments
        - positional_args: List of positional arguments for placeholders
        - extra_args: List of passthrough arguments
    """
    named_args: dict[str, str] = {}
    positional_args: list[str] = []
    extra_args: list[str] = []

    # Check for passthrough separator (-- or :: for backward compatibility)
    main_args = cli_args
    if "--" in cli_args:
        separator_idx = cli_args.index("--")
        main_args = cli_args[:separator_idx]
        extra_args = cli_args[separator_idx + 1 :]
    elif "::" in cli_args:
        # Legacy separator for backward compatibility
        separator_idx = cli_args.index("::")
        main_args = cli_args[:separator_idx]
        extra_args = cli_args[separator_idx + 1 :]

    # Parse main args into named and positional
    for arg in main_args:
        if arg.startswith("--") and "=" in arg:
            # CLI-style named argument: --key=value
            key_value = arg[2:]  # Remove --
            key, value = key_value.split("=", 1)
            named_args[key] = value
        elif "=" in arg and not arg.startswith("-"):
            # Simple named argument: key=value
            key, value = arg.split("=", 1)
            named_args[key] = value
        else:
            # Positional argument
            positional_args.append(arg)

    # Apply positional limit if specified
    if positional_limit is not None and positional_limit < len(positional_args):
        extra_args = positional_args[positional_limit:] + extra_args
        positional_args = positional_args[:positional_limit]

    return named_args, positional_args, extra_args


def _route_no_capture(command: str, slurm: bool | dict[str, Any] | None) -> str:
    """Return `command`, wrapped in `srun` if the Slurm route says so."""
    policy = load_policy()
    if policy is None:
        print("route: local (no routing policy)", file=sys.stderr)
        return command
    cwd = Path.cwd()
    route = decide_route(policy, cwd, slurm, os.environ)
    print(route_line(route), file=sys.stderr)
    if route.kind == "slurm" and route.resources is not None:
        return srun_command(command, cwd, route.resources, uuid.uuid4().hex, None)
    if route.warn:
        print(f"[blq] Slurm unavailable, running locally: {route.reason}", file=sys.stderr)
    return memory_capped(command, policy)


def _run_no_capture(
    command: str, quiet: bool = False, slurm: bool | dict[str, Any] | None = None
) -> int:
    """Run a command without capturing output to parquet.

    Args:
        command: Shell command to run
        quiet: If True, don't stream output
        slurm: The command's Slurm override (False opts out, a table sets resources)

    Returns:
        Exit code from the command
    """
    started_at = datetime.now()
    command = _route_no_capture(command, slurm)

    # Track subprocess for signal handling
    process: subprocess.Popen[bytes] | None = None

    def _cleanup_subprocess(signum: int, frame: FrameType | None) -> None:
        """Signal handler that terminates subprocess before exiting."""
        nonlocal process
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        else:
            sys.exit(128 + signum)

    # Register signal handlers
    original_sigint = signal.signal(signal.SIGINT, _cleanup_subprocess)
    original_sigterm = signal.signal(signal.SIGTERM, _cleanup_subprocess)

    try:
        process = subprocess.Popen(
            command,
            shell=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=capture_env(),
        )

        assert process.stdout is not None  # stdout=PIPE ensures this
        for raw, line in read_chunks(process.stdout):
            if not quiet:
                echo(raw, line, False)

        exit_code = process.wait()
    finally:
        # Restore original signal handlers
        signal.signal(signal.SIGINT, original_sigint)
        signal.signal(signal.SIGTERM, original_sigterm)
        # Ensure subprocess is terminated if still running
        if process is not None and process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass

    duration_sec = (datetime.now() - started_at).total_seconds()
    logger.debug(f"Completed in {duration_sec:.1f}s (exit code {exit_code})")
    return exit_code


def _config_for_run() -> BlqConfig:
    """Find the workspace, or make a private one: a first run needs no init."""
    from blq.commands.init_cmd import ensure_workspace

    _, refusal = ensure_workspace(Path.cwd())
    if refusal is not None:
        print(f"Error: {refusal}", file=sys.stderr)
        sys.exit(1)
    return BlqConfig.ensure()


_LIST_MAX = 10


def _print_registered(registered: dict[str, Any]) -> None:
    """Print registered commands (name and command), at most _LIST_MAX lines."""
    items = list(registered.items())
    print("Registered commands:", file=sys.stderr)
    for name, cmd in items[:_LIST_MAX]:
        print(
            f"  {one_line(name, COMMAND_COLUMN_WIDTH)}  {one_line(cmd.cmd, COMMAND_COLUMN_WIDTH)}",
            file=sys.stderr,
        )
    if len(items) > _LIST_MAX:
        print(f"  ... and {len(items) - _LIST_MAX} more (blq commands)", file=sys.stderr)


def _register_hint(command: list[str]) -> str:
    """The line that registers and runs `command`; only a form that works as printed.

    A bare name (`blq run test`) was most likely meant as a registered name, and
    `blq run -R test` would run the program `test` with no arguments, so it gets
    the placeholder form. A name with arguments is a real command line.
    """
    import shutil

    if len(command) > 1 and shutil.which(command[0]):
        return f"blq run -R {shlex.join(command)}  # Register and run"
    return "blq run -R <program> [args]  # Register and run; the first word must be a program"


def _exit_not_registered(command: list[str], registered: dict[str, Any]) -> NoReturn:
    """Command not found: error out with the registered commands and suggestions."""
    similar = _find_similar_commands(command[0], list(registered))
    print(f"Error: '{command[0]}' is not a registered command.", file=sys.stderr)
    if similar:
        print(f"Did you mean: {', '.join(similar)}?", file=sys.stderr)
    print("", file=sys.stderr)
    if registered:
        _print_registered(registered)
    else:
        print("Nothing is registered here.", file=sys.stderr)
    print("", file=sys.stderr)
    print("Options:", file=sys.stderr)
    print(f"  {_register_hint(command)}", file=sys.stderr)
    print(f"  blq exec {shlex.join(command)}  # Run without registering", file=sys.stderr)
    print("  blq commands  # List registered commands", file=sys.stderr)
    sys.exit(1)


def _exit_no_name(registered: dict[str, Any]) -> NoReturn:
    """`blq run` with no name: list what can be run, with one usage line."""
    if registered:
        _print_registered(registered)
    else:
        print("Nothing is registered here.", file=sys.stderr)
        print("Register and run: blq run -R <program> [args]", file=sys.stderr)
    print("Usage: blq run NAME [ARGS...]   (blq run -h for options)", file=sys.stderr)
    sys.exit(1)


def cmd_run(args: argparse.Namespace) -> None:
    """Run a registered command and capture its output.

    Unlike exec, this command only runs registered commands from the registry.
    Use --register to register a new command while running it.

    Command templates can have placeholders:
    - {name} - keyword-only, required
    - {name=default} - keyword-only, optional
    - {name:} - positional-able, required
    - {name:=default} - positional-able, optional
    """
    from blq.commands.core import RegisteredCommand
    from blq.user_config import UserConfig

    # Load user config for defaults
    user_config = UserConfig.load()

    # Get unified config (finds .lq, loads settings and commands). Only a call
    # that registers and runs a command may make the workspace: without one no
    # name is registered, so every other call runs nothing.
    config = BlqConfig.find()
    if not args.command:
        _exit_no_name(config.commands if config is not None else {})
    if config is None:
        if not getattr(args, "register", False) or getattr(args, "dry_run", False):
            _exit_not_registered(args.command, {})
        config = _config_for_run()

    # Check if first argument is a registered command name
    registered_commands = config.commands
    cmd_name = args.command[0]
    cmd_args = args.command[1:]  # Arguments after the command name

    # Build list of env vars to capture (config defaults + command-specific)
    capture_env_vars = config.capture_env.copy()

    # Default capture setting (can be overridden by command config)
    should_capture = True

    if cmd_name in registered_commands:
        # Use registered command
        reg_cmd = registered_commands[cmd_name]
        source_name = args.name or cmd_name
        format_hint = args.format if args.format != "auto" else reg_cmd.format
        should_capture = reg_cmd.capture
        # Add command-specific env vars
        for var in reg_cmd.capture_env:
            if var not in capture_env_vars:
                capture_env_vars.append(var)

        # Parse command arguments
        positional_limit = getattr(args, "positional_args", None)
        named_args, positional_args, extra_args = _parse_command_args(cmd_args, positional_limit)

        # Merge command defaults with provided args (defaults first, then user args override)
        merged_args = {**reg_cmd.defaults, **named_args}

        # Expand command template with arguments
        # Use template property which returns tpl for template commands, cmd otherwise
        try:
            command = expand_command(reg_cmd.template, merged_args, positional_args, extra_args)
        except ValueError as e:
            print(f"Error: {e}", file=sys.stderr)
            print("", file=sys.stderr)
            print(format_command_help(reg_cmd), file=sys.stderr)
            sys.exit(1)

    elif getattr(args, "register", False):
        # --register flag: register this command and run it
        cmd_str = args.command[0] if len(args.command) == 1 else shlex.join(args.command)
        registered_commands[cmd_name] = RegisteredCommand(
            name=cmd_name,
            cmd=cmd_str,
            description="",
            timeout=300,
            format=args.format,
            capture=True,
        )
        config.save_commands()
        logger.warning(f"Registered command '{cmd_name}': {cmd_str}")

        command = cmd_str
        source_name = cmd_name
        format_hint = args.format
    else:
        _exit_not_registered(args.command, registered_commands)

    # Runtime flag overrides command config
    if args.capture is not None:
        should_capture = args.capture

    # Handle dry-run mode: show expanded command and exit
    dry_run = getattr(args, "dry_run", False)
    if dry_run:
        print(f"Command: {command}")
        if source_name != cmd_name:
            print(f"Source: {source_name}")
        sys.exit(0)

    # Determine output mode (use user config defaults)
    structured_output = args.json or args.markdown
    show_summary = getattr(args, "summary", False) or user_config.show_summary
    verbose = getattr(args, "verbose", False)
    quiet = args.quiet or structured_output

    # Configure logger based on verbosity
    if verbose:
        logger.setLevel(logging.DEBUG)
    elif show_summary:
        logger.setLevel(logging.INFO)
    else:
        logger.setLevel(logging.WARNING)

    slurm = registered_commands[cmd_name].slurm if cmd_name in registered_commands else None

    # No-capture mode: just run and exit with the command's exit code
    if not should_capture:
        exit_code = _run_no_capture(command, quiet, slurm)
        sys.exit(exit_code)

    # Determine timeout: CLI flag overrides command config
    timeout = getattr(args, "timeout", None)
    if timeout is None and cmd_name in registered_commands:
        timeout = registered_commands[cmd_name].timeout

    # Determine keep_raw (user config default or explicit flag)
    keep_raw = args.keep_raw or structured_output or user_config.keep_raw

    # Pass all extension config sections as extension_data
    ext_data = None
    if cmd_name in registered_commands:
        reg = registered_commands[cmd_name]
        if reg._extra:
            ext_data = dict(reg._extra)

    # Extract lock parameters
    lock_name = registered_commands[cmd_name].lock if cmd_name in registered_commands else None
    no_lock = getattr(args, "no_lock", False)
    wait_lock = getattr(args, "wait_lock", None)

    display, report, columns = _display(args, user_config)

    # Execute command with capture
    try:
        result = _execute_command(
            command=command,
            source_name=source_name,
            source_type="run",
            config=config,
            format_hint=format_hint,
            quiet=quiet or report,
            announce=report,
            columns=columns,
            keep_raw=True if keep_raw else None,
            error_limit=sys.maxsize if report else _error_limit(args),
            capture_env_vars=capture_env_vars,
            timeout=timeout,
            extension_data=ext_data,
            lock_name=lock_name,
            no_lock=no_lock,
            wait_lock=wait_lock,
            slurm=slurm,
        )
    except LockHeldError as e:
        print(f"Error: {e}", file=sys.stderr)
        print("Use --no-lock to bypass or --wait-lock SECONDS to wait.", file=sys.stderr)
        sys.exit(1)

    # Output based on format
    compact = getattr(args, "compact", "adaptive")
    if args.json:
        print(result.to_json())
    elif args.markdown:
        print(result.to_markdown(include_warnings=args.include_warnings))
    else:
        if report:
            sys.stdout.write(
                run_report(result, source_name, args.error_limit, args.include_warnings, display)
            )
        # Show summary only in verbose mode
        if verbose:
            _print_run_summary(
                result, source_name, show_events=True, max_events=10, compact=compact
            )

    # Keep the stored logs under their limit, then check if auto-prune should run
    _trim_stored_logs(config, user_config)
    _maybe_auto_prune(config, user_config)

    sys.exit(result.exit_code)


def _resolve_prune_config(config: BlqConfig, user_config) -> dict:
    """Merge user config with project-level storage overrides.

    Project-level .bird/config.toml [storage] keys override user defaults.

    Returns:
        Dict with auto_prune, prune_days, max_runs, max_size_mb, prune_interval_minutes
    """
    result = {
        "auto_prune": user_config.auto_prune,
        "prune_days": user_config.prune_days,
        "max_runs": user_config.max_runs,
        "max_size_mb": user_config.max_size_mb,
        "prune_interval_minutes": user_config.prune_interval_minutes,
    }

    # Overlay project-level storage config
    project_storage = config.storage_config
    for key in result:
        if key in project_storage:
            val = project_storage[key]
            if isinstance(val, bool):
                result[key] = val
            else:
                try:
                    result[key] = int(val)
                except (ValueError, TypeError):
                    pass

    return result


def _should_prune(lq_dir: Path, interval_minutes: int) -> bool:
    """Check if enough time has passed since last auto-prune.

    Args:
        lq_dir: Path to .bird directory
        interval_minutes: Minimum minutes between prunes

    Returns:
        True if prune should run
    """
    stamp_file = lq_dir / ".last_prune"
    if not stamp_file.exists():
        return True

    try:
        content = stamp_file.read_text().strip()
        last_prune = datetime.fromisoformat(content)
        elapsed_minutes = (datetime.now() - last_prune).total_seconds() / 60
        return elapsed_minutes >= interval_minutes
    except (ValueError, OSError):
        return True


def _mark_pruned(lq_dir: Path) -> None:
    """Write current timestamp to .bird/.last_prune."""
    stamp_file = lq_dir / ".last_prune"
    try:
        stamp_file.write_text(datetime.now().isoformat())
    except OSError:
        pass


def _trim_stored_logs(config: BlqConfig, user_config) -> None:
    """Keep the stored run logs under max_log_mb, oldest first. Runs and events stay."""
    try:
        if not config.use_bird:
            return
        limit = user_config.max_log_mb
        project_limit = config.storage_config.get("max_log_mb")
        if project_limit is not None:
            limit = int(project_limit)
        if limit <= 0:
            return

        from blq.storage import BlqStorage

        with BlqStorage.open(config.lq_dir) as store:
            store.prune_logs_by_size(limit)
    except Exception:
        # Don't let pruning errors affect command execution
        pass


def _maybe_auto_prune(config: BlqConfig, user_config) -> None:
    """Run auto-prune if enabled, using time-based trigger and multi-strategy pruning."""
    try:
        # Auto-prune only works with BIRD storage (operates on DuckDB tables)
        if not config.use_bird:
            return

        prune_cfg = _resolve_prune_config(config, user_config)

        if not prune_cfg["auto_prune"]:
            return

        if not _should_prune(config.lq_dir, prune_cfg["prune_interval_minutes"]):
            return

        from blq.storage import BlqStorage

        total_pruned = 0
        with BlqStorage.open(config.lq_dir) as store:
            # Apply limits in order
            if prune_cfg["prune_days"] > 0:
                pruned = store.prune(days=prune_cfg["prune_days"])
                total_pruned += pruned

            if prune_cfg["max_runs"] > 0:
                pruned = store.prune_by_max_runs(prune_cfg["max_runs"])
                total_pruned += pruned

            if prune_cfg["max_size_mb"] > 0:
                pruned = store.prune_by_size(prune_cfg["max_size_mb"])
                total_pruned += pruned

            # Clean up orphaned blobs if anything was pruned
            if total_pruned > 0:
                store.cleanup_blobs()

            if total_pruned > 0:
                logger.info(f"Auto-pruned {total_pruned} old runs")

        # Mark pruned regardless of whether anything was deleted
        _mark_pruned(config.lq_dir)

    except Exception:
        # Don't let pruning errors affect command execution
        pass


def cmd_exec(args: argparse.Namespace) -> None:
    """Execute an ad-hoc command and capture its output.

    Unlike cmd_run, this always treats the command as a shell command
    and never looks up the command registry.
    """
    from blq.user_config import UserConfig

    # Load user config for defaults
    user_config = UserConfig.load()

    # Get unified config (finds .lq, loads settings)
    config = _config_for_run()

    # Handle command args (REMAINDER may include leading '--')
    cmd_args = args.command
    if cmd_args and cmd_args[0] == "--":
        cmd_args = cmd_args[1:]

    if not cmd_args:
        print("Error: No command specified", file=sys.stderr)
        sys.exit(1)

    # Build command from args - properly quote for shell
    # Single-arg commands pass through without quoting so that shell syntax
    # (pipes, redirects) is preserved when shell=True in subprocess.
    import shlex

    command = cmd_args[0] if len(cmd_args) == 1 else shlex.join(cmd_args)
    # Use provided name, or extract basename of first command token
    if args.name:
        source_name = args.name
    else:
        import os

        first_token = cmd_args[0]
        # Handle case where command is passed as single quoted string
        # e.g., "echo hello" -> extract just "echo"
        base = os.path.basename(first_token)
        source_name = base.split()[0] if " " in base else base

    # Determine capture mode (default: capture)
    should_capture = not args.no_capture

    # Determine output mode (use user config defaults)
    structured_output = args.json or args.markdown
    show_summary = getattr(args, "summary", False) or user_config.show_summary
    verbose = getattr(args, "verbose", False)
    quiet = args.quiet or structured_output

    # Configure logger based on verbosity
    if verbose:
        logger.setLevel(logging.DEBUG)
    elif show_summary:
        logger.setLevel(logging.INFO)
    else:
        logger.setLevel(logging.WARNING)

    # No-capture mode: just run and exit with the command's exit code
    if not should_capture:
        exit_code = _run_no_capture(command, quiet)
        sys.exit(exit_code)

    # Determine keep_raw (user config default or explicit flag)
    keep_raw = args.keep_raw or structured_output or user_config.keep_raw

    # Execute command with capture
    display, report, columns = _display(args, user_config)
    timeout = getattr(args, "timeout", None)
    result = _execute_command(
        command=command,
        source_name=source_name,
        source_type="exec",
        config=config,
        format_hint=args.format,
        quiet=quiet or report,
        announce=report,
        columns=columns,
        keep_raw=True if keep_raw else None,
        error_limit=sys.maxsize if report else _error_limit(args),
        timeout=timeout,
    )

    # Output based on format
    compact = getattr(args, "compact", "adaptive")
    if args.json:
        print(result.to_json())
    elif args.markdown:
        print(result.to_markdown(include_warnings=args.include_warnings))
    else:
        if report:
            sys.stdout.write(
                run_report(result, source_name, args.error_limit, args.include_warnings, display)
            )
        # Show summary only in verbose mode
        if verbose:
            _print_run_summary(
                result, source_name, show_events=True, max_events=10, compact=compact
            )

    # Keep the stored logs under their limit, then check if auto-prune should run
    _trim_stored_logs(config, user_config)
    _maybe_auto_prune(config, user_config)

    sys.exit(result.exit_code)


def _write_imported_run(
    events: list[dict[str, Any]],
    run_meta: dict[str, Any],
    config: BlqConfig,
    lq_dir: Path,
) -> Path:
    """Persist an imported/captured run to the ACTIVE storage backend.

    `import` and `capture` used to call `write_run_parquet` unconditionally,
    while `exec`/`run` branch on `config.use_bird`. BIRD is the default storage
    mode, so on a default project those two commands wrote a well-formed
    parquet under `.bird/logs/` that the query layer — a view over the BIRD
    tables — never reads:

        $ blq import report.json --format pytest_json
        Imported 2 events (2 errors, 0 warnings)
        Saved to .bird/logs/date=.../source=import/001_report.parquet
        $ blq events
        (no data)

    Success, a destination path, exit 0, a real file, and nothing observable.
    The branch was added to the exec path and never to these two.

    Raw output is deliberately not stored here: neither command previously
    retained it, and this function is fixing where events land, not what else
    gets kept.
    """
    if config.use_bird:
        _invocation_id, db_path = write_bird_invocation(events, run_meta, lq_dir)
        return db_path
    return write_run_parquet(events, run_meta, lq_dir)


def cmd_import(args: argparse.Namespace) -> None:
    """Import an existing log file."""
    config = BlqConfig.ensure()
    lq_dir = config.lq_dir

    filepath = Path(args.file)
    if not filepath.exists():
        print(f"Error: File not found: {filepath}", file=sys.stderr)
        sys.exit(1)

    source_name = args.name or filepath.stem
    run_id = get_next_run_id(lq_dir)
    now = datetime.now().isoformat()

    content = filepath.read_text()
    events = parse_log_content(content, args.format)

    run_meta = {
        "run_id": run_id,
        "source_name": source_name,
        "source_type": "import",
        "tag": source_name,
        "command": f"import {filepath}",
        "started_at": now,
        "completed_at": now,
        "exit_code": 0,
    }

    outpath = _write_imported_run(events, run_meta, config, lq_dir)

    errors = sum(1 for e in events if e.get("severity") == "error")
    warnings = sum(1 for e in events if e.get("severity") == "warning")
    print(f"Imported {len(events)} events ({errors} errors, {warnings} warnings)")
    print(f"Saved to {outpath}")


def cmd_capture(args: argparse.Namespace) -> None:
    """Capture from stdin."""
    config = BlqConfig.ensure()
    lq_dir = config.lq_dir

    source_name = args.name or "stdin"
    run_id = get_next_run_id(lq_dir)
    started_at = datetime.now().isoformat()

    content = sys.stdin.read()
    completed_at = datetime.now().isoformat()

    events = parse_log_content(content, args.format)

    run_meta = {
        "run_id": run_id,
        "source_name": source_name,
        "source_type": "capture",
        "tag": source_name,
        "command": "stdin",
        "started_at": started_at,
        "completed_at": completed_at,
        "exit_code": 0,
    }

    outpath = _write_imported_run(events, run_meta, config, lq_dir)

    errors = sum(1 for e in events if e.get("severity") == "error")
    warnings = sum(1 for e in events if e.get("severity") == "warning")
    print(f"Captured {len(events)} events ({errors} errors, {warnings} warnings)", file=sys.stderr)
    print(f"Saved to {outpath}", file=sys.stderr)
