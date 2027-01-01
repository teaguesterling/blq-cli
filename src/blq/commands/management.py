"""
Management commands for blq CLI.

Handles status, errors, warnings, summary, history, and prune operations.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import shlex
import shutil
import sys
import time
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path

import duckdb

from blq.bird import BirdStore
from blq.commands.core import (
    BlqConfig,
    EventRef,
    exit_if_no_workspace,
    get_all_suppressed_fingerprints,
    get_store_for_args,
)
from blq.output import (
    format_errors,
    format_history,
    format_run_details,
    format_status,
    get_default_limit,
    get_output_format,
)
from blq.short import (
    LISTING_BYTES,
    OUTPUT_BYTES,
    bounded_log,
    fit_rows,
    short_event,
)
from blq.storage import BlqStorage


def resolve_ref(ref: EventRef, store: BlqStorage | BirdStore) -> EventRef:
    """Resolve a relative EventRef to an absolute one.

    Converts relative references like +1 (most recent) or test:+1 (most recent test)
    to absolute run_id references by querying the database.

    Args:
        ref: EventRef that may be relative
        store: Storage backend to query

    Returns:
        New EventRef with resolved run_id (original returned if not relative)

    Raises:
        ValueError: If relative ref cannot be resolved (no matching runs)
    """
    if not ref.is_relative:
        return ref

    # Get the connection
    if isinstance(store, BirdStore):
        conn = store.connection
    else:
        conn = store.connection

    # Build query based on whether we have a tag filter
    assert ref.relative is not None  # Guaranteed by is_relative check above
    offset = ref.relative - 1  # +1 means offset 0 (most recent)

    if ref.tag:
        # Filter by tag/source_name
        result = conn.execute(
            """
            SELECT run_id FROM blq_load_runs()
            WHERE source_name = ? OR tag = ?
            ORDER BY started_at DESC
            LIMIT 1 OFFSET ?
            """,
            [ref.tag, ref.tag, offset],
        ).fetchone()
    else:
        # Any source
        result = conn.execute(
            """
            SELECT run_id FROM blq_load_runs()
            ORDER BY started_at DESC
            LIMIT 1 OFFSET ?
            """,
            [offset],
        ).fetchone()

    if not result:
        if ref.tag:
            raise ValueError(f"No runs found for '{ref.tag}' at offset +{ref.relative}")
        raise ValueError(f"No runs found at offset +{ref.relative}")

    # Return new EventRef with resolved run_id
    return EventRef(
        run_id=result[0],
        event_id=ref.event_id,
        tag=ref.tag,
        relative=None,  # No longer relative
    )


def cmd_status(args: argparse.Namespace) -> None:
    """Show status of all sources."""
    exit_if_no_workspace(args)
    try:
        store = get_store_for_args(args)
        conn = store.connection

        if getattr(args, "verbose", False):
            result = conn.execute("FROM blq_status_verbose()").fetchdf()
        else:
            result = conn.execute("FROM blq_status()").fetchdf()

        data = result.to_dict(orient="records")
        output_format = get_output_format(args)
        print(format_status(data, output_format))
    except duckdb.Error:
        # Fallback if macros aren't working
        store = get_store_for_args(args)
        result = store.events(limit=10).df()
        data = result.to_dict(orient="records")
        output_format = get_output_format(args)
        print(format_errors(data, output_format))


def cmd_info(args: argparse.Namespace) -> None:
    """Show detailed information about a specific run.

    Accepts a run ref (e.g., 'test:5'), source name (e.g., 'test'), or invocation_id (UUID).
    When given a source name, shows the most recent run for that source.
    Supports --tail, --head for output viewing and --follow for live streaming.
    """
    exit_if_no_workspace(args, empty_json="{}")
    ref_arg = args.ref
    tail_lines = getattr(args, "tail", None)
    head_lines = getattr(args, "head", None)
    follow = getattr(args, "follow", False)

    try:
        store = get_store_for_args(args)
        config = BlqConfig.find()

        # Check if it's a UUID (invocation_id) or a run ref
        is_uuid = len(ref_arg) == 36 and ref_arg.count("-") == 4
        is_source_name = False

        # First try to find in completed runs (invocations)
        if is_uuid:
            result = store.sql(f"""
                SELECT * FROM blq_load_runs()
                WHERE invocation_id = '{ref_arg}'
            """).df()
            attempt_id = ref_arg
        else:
            try:
                ref = EventRef.parse(ref_arg)
                # Resolve relative refs like +1, latest, test:+1
                if ref.is_relative:
                    ref = resolve_ref(ref, store)
                result = store.sql(f"""
                    SELECT * FROM blq_load_runs()
                    WHERE run_id = {ref.run_id}
                """).df()
            except ValueError:
                # Not a valid run ref - try as source name
                is_source_name = True
                result = store.sql(f"""
                    SELECT * FROM blq_load_attempts()
                    WHERE source_name = '{ref_arg}'
                    ORDER BY started_at DESC
                    LIMIT 1
                """).df()

        # Check if run is completed or still pending
        run_status = "completed"
        attempt_id = None

        if result.empty and not is_source_name:
            # Not in completed runs - check pending attempts
            if is_uuid:
                attempt_result = store.sql(f"""
                    SELECT * FROM blq_load_attempts()
                    WHERE attempt_id = '{ref_arg}'
                """).df()
            else:
                attempt_result = store.sql(f"""
                    SELECT * FROM blq_load_attempts()
                    WHERE run_id = {ref.run_id}
                """).df()

            if attempt_result.empty:
                print(f"Run {ref_arg} not found; list the runs: blq history", file=sys.stderr)
                sys.exit(1)

            run_data = attempt_result.to_dict(orient="records")[0]
            run_status = run_data.get("status", "pending")
            attempt_id = str(run_data.get("attempt_id"))
        elif is_source_name:
            # Found via source name lookup
            if result.empty:
                print(f"No runs found for source '{ref_arg}'", file=sys.stderr)
                sys.exit(1)
            run_data = result.to_dict(orient="records")[0]
            run_status = run_data.get("status", "completed")
            attempt_id = str(run_data.get("attempt_id"))
        else:
            run_data = result.to_dict(orient="records")[0]
            invocation_id = run_data.get("invocation_id")
            attempt_id = str(invocation_id) if invocation_id else None

            # Get output details for this run
            if invocation_id:
                outputs_result = store.sql(f"""
                    SELECT stream, byte_length
                    FROM outputs
                    WHERE invocation_id = '{invocation_id}'
                    ORDER BY stream
                """).fetchall()
                if outputs_result:
                    run_data["outputs"] = [
                        {"stream": row[0], "bytes": row[1]} for row in outputs_result
                    ]

        # Add status to run_data for display
        run_data["status"] = run_status

        # Handle --tail, --head, or --follow
        if follow:
            store.close()  # no database lock while we follow
        if tail_lines or head_lines or follow:
            _show_run_output(
                config=config,
                attempt_id=attempt_id,
                run_status=run_status,
                run_data=run_data,
                tail_lines=tail_lines,
                head_lines=head_lines,
                follow=follow,
            )
        else:
            # Just show run details
            output_format = get_output_format(args)
            detailed = getattr(args, "details", False) or getattr(args, "verbose", False)
            print(format_run_details(run_data, output_format, detailed=detailed))

    except duckdb.Error as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def _show_run_output(
    config: BlqConfig | None,
    attempt_id: str | None,
    run_status: str,
    run_data: dict,
    tail_lines: int | None,
    head_lines: int | None,
    follow: bool,
) -> None:
    """Show run output (tail, head, or follow mode).

    For running commands, reads from live output directory.
    For completed commands, reads from blob storage.
    """
    if not config:
        print("Error: Not in a blq project", file=sys.stderr)
        sys.exit(1)

    if not attempt_id:
        print("Error: No attempt ID found for this run", file=sys.stderr)
        sys.exit(1)

    bird_store = BirdStore.open_with_retry(config.lq_dir)

    try:
        if run_status == "pending":
            # Running command - read from live output
            _show_live_output(bird_store, attempt_id, run_data, tail_lines, head_lines, follow)
        else:
            # Completed command - read from blob storage
            if follow:
                print("Error: --follow only works for running commands", file=sys.stderr)
                sys.exit(1)
            _show_stored_output(bird_store, attempt_id, tail_lines, head_lines)
    finally:
        bird_store.close()


def _follow_live_output(lq_dir: Path, attempt_id: str, tail_lines: int | None) -> None:
    """Print a live run's output until it ends. Holds no database lock while it waits.

    The live folder exists for as long as the run is pending, so the wait looks at the
    folder. The database is opened once, at the end, to read the status.
    """
    live_dir = lq_dir / "live" / attempt_id
    live_path = live_dir / "combined.log"
    if not live_path.exists():
        print("(no output yet)", file=sys.stderr)
        return

    import codecs

    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    offset = 0

    def read_new() -> str:
        # Open, read and close at each poll: a file held open while the run removes its live
        # folder leaves a stray file behind on NFS, and the folder cannot be removed.
        nonlocal offset
        try:
            with open(live_path, "rb") as f:
                f.seek(offset)
                data = f.read()
        except FileNotFoundError:
            return ""
        offset += len(data)
        return decoder.decode(data)

    try:
        first = read_new()
        if tail_lines:
            first = "".join(first.splitlines(keepends=True)[-tail_lines:])
        sys.stdout.write(first)
        sys.stdout.flush()

        print("\n--- Following output (Ctrl+C to stop) ---", file=sys.stderr)
        while True:
            alive = live_dir.exists()
            new = read_new()
            if new:
                sys.stdout.write(new)
                sys.stdout.flush()
            elif alive:
                time.sleep(0.1)
            else:
                # The run ended and its live folder is gone (the log is in storage).
                with BirdStore.open_with_retry(lq_dir, read_only=True) as end_store:
                    status = end_store.get_attempt_status(attempt_id)
                print(f"\n--- Command finished (status: {status}) ---", file=sys.stderr)
                break
    except KeyboardInterrupt:
        print("\n--- Stopped following ---", file=sys.stderr)


def _show_live_output(
    store: BirdStore,
    attempt_id: str,
    run_data: dict,
    tail_lines: int | None,
    head_lines: int | None,
    follow: bool,
    ref: str = "+1",
    max_bytes: int = OUTPUT_BYTES,
) -> None:
    """Show output from live directory (for running commands)."""
    # Print run info header
    source_name = run_data.get("source_name", "unknown")
    cmd = run_data.get("command", "")
    started_at = run_data.get("started_at", "")
    print(f"[{source_name}] {cmd}", file=sys.stderr)
    print(f"Started: {started_at} | Status: running", file=sys.stderr)
    print("-" * 60, file=sys.stderr)

    if follow:
        # Stream output like tail -f. The run must be able to open the database to store
        # its outcome, so no store stays open while we wait.
        lq_dir = Path(store._lq_dir)
        store.close()
        _follow_live_output(lq_dir, attempt_id, tail_lines)
    else:
        # Just read current content
        content = store.read_live_output(attempt_id, "combined")
        if content:
            lines = content.splitlines()
            command = f"blq output {ref}"
            sys.stdout.write(
                bounded_log(lines, command, head_lines, tail_lines, max_bytes=max_bytes)
            )
        else:
            print("(no output yet)")


def _show_lines_with_read_lines(content: str, lines_spec: str) -> None:
    """Show selected lines using read_lines extension.

    Uses DuckDB's read_lines extension with parse_lines for in-memory content.
    """
    try:
        import duckdb as db

        conn = db.connect()
        conn.execute("LOAD read_lines")

        # Use parse_lines for in-memory content with line spec
        result = conn.execute(
            "SELECT line_number, content FROM parse_lines(?, lines := ?)",
            [content, lines_spec],
        ).fetchall()

        for line_num, line_content in result:
            # Strip trailing newline from line_content since we add our own
            line = line_content.rstrip("\n\r")
            print(f"{line_num:>6}\t{line}")

    except Exception as e:
        print(f"Error: read_lines extension required for --lines: {e}", file=sys.stderr)
        print("Install with: duckdb -c 'INSTALL read_lines'", file=sys.stderr)
        sys.exit(1)


def _search_content(
    content: str,
    pattern: str,
    context: int = 0,
    case_insensitive: bool = True,
) -> None:
    """Search content with regexp pattern and show matching lines with context.

    Uses DuckDB's read_lines extension and regexp_matches for searching.
    """
    try:
        import duckdb as db

        conn = db.connect()
        conn.execute("LOAD read_lines")

        # Build case handling for regexp
        if case_insensitive:
            match_expr = "regexp_matches(lower(line), lower(?))"
        else:
            match_expr = "regexp_matches(line, ?)"

        # Query: find matches and include context lines
        query = f"""
        WITH all_lines AS (
            SELECT
                line_number,
                rtrim(content, chr(10) || chr(13)) AS line
            FROM parse_lines(?)
        ),
        matches AS (
            SELECT line_number
            FROM all_lines
            WHERE {match_expr}
        )
        SELECT
            l.line_number,
            l.line,
            (m.line_number IS NOT NULL) AS is_match
        FROM all_lines l
        LEFT JOIN matches m ON l.line_number = m.line_number
        WHERE EXISTS (
            SELECT 1 FROM matches mm
            WHERE l.line_number BETWEEN mm.line_number - ? AND mm.line_number + ?
        )
        ORDER BY l.line_number
        """

        result = conn.execute(query, [content, pattern, context, context]).fetchall()

        if not result:
            print("(no matches found)")
            return

        for line_num, line, is_match in result:
            mark = ">>>" if is_match else "   "
            print(f"{mark} {line_num:>5} | {line}")

    except Exception:
        # Fall back to simple Python grep
        import re

        flags = re.IGNORECASE if case_insensitive else 0
        try:
            regex = re.compile(pattern, flags)
        except re.error as re_err:
            print(f"Error: Invalid regex pattern: {re_err}", file=sys.stderr)
            sys.exit(1)

        lines = content.splitlines()
        matches = [i for i, line in enumerate(lines) if regex.search(line)]

        if not matches:
            print("(no matches found)")
            return

        # Expand matches with context
        to_show = set()
        for m in matches:
            for i in range(max(0, m - context), min(len(lines), m + context + 1)):
                to_show.add(i)

        for i in sorted(to_show):
            mark = ">>>" if i in matches else "   "
            print(f"{mark} {i + 1:>5} | {lines[i]}")


def _show_stored_output(
    store: BirdStore,
    attempt_id: str,
    tail_lines: int | None,
    head_lines: int | None,
    lines_spec: str | None = None,
    grep_pattern: str | None = None,
    grep_context: int = 0,
    grep_case_insensitive: bool = True,
    ref: str = "+1",
    max_bytes: int = OUTPUT_BYTES,
) -> None:
    """Show output from blob storage (for completed commands)."""
    # Get output from blob storage
    content_bytes = store.read_output(attempt_id, "combined")
    if not content_bytes:
        # Try stdout if combined not available
        content_bytes = store.read_output(attempt_id, "stdout")

    if not content_bytes:
        print(
            f"no log stored for {ref}: it printed nothing, was recorded without one, or lost it "
            "to the max_log_mb limit (rerun with `blq exec --keep-raw`)"
        )
        return

    content = content_bytes.decode("utf-8", errors="replace")
    command = f"blq output {ref}"
    searched = bool(grep_pattern or lines_spec)

    # head and tail limit what the search or the line spec selected
    if searched:
        selected = io.StringIO()
        with contextlib.redirect_stdout(selected):
            if grep_pattern:
                _search_content(content, grep_pattern, grep_context, grep_case_insensitive)
            elif lines_spec:
                _show_lines_with_read_lines(content, lines_spec)
        lines = selected.getvalue().splitlines()
        if lines == ["(no matches found)"]:
            print(f"no line matched; the end of the log: blq output {ref}")
            return
        if grep_pattern:
            command += f" --grep {shlex.quote(grep_pattern)}"
            if grep_context:
                command += f" -C {grep_context}"
            if not grep_case_insensitive:
                command += " --no-ignore-case"
        else:
            command += f" --lines {shlex.quote(lines_spec or '')}"
    else:
        lines = content.splitlines()

    sys.stdout.write(
        bounded_log(lines, command, head_lines, tail_lines, searched, max_bytes, searched)
    )


def _show_format_diagnosis(content: str) -> None:
    """Show format detection diagnosis using duck_hunt.

    Displays which formats were tried, their priority, and which was selected.
    """
    try:
        import duckdb as db

        conn = db.connect()
        conn.execute("LOAD duck_hunt")

        # Get diagnosis for all formats that can parse this content
        result = conn.execute(
            """
            SELECT format, priority, events_produced, is_selected
            FROM duck_hunt_diagnose_parse(?)
            WHERE can_parse = true
            ORDER BY is_selected DESC, events_produced DESC, priority DESC
            """,
            [content],
        ).fetchall()

        if not result:
            print("No formats could parse this content")
            return

        # Find terminal width for formatting
        term_width = shutil.get_terminal_size().columns

        # Header
        print("\nFormat Detection Diagnosis")
        print("=" * min(60, term_width))
        print(f"{'Format':<25} {'Priority':>8} {'Events':>8} {'Selected':<8}")
        print("-" * min(60, term_width))

        for row in result:
            fmt, priority, events, selected = row
            marker = " *" if selected else ""
            print(f"{fmt:<25} {priority:>8} {events:>8} {marker}")

        # Summary
        selected_fmt = next((r[0] for r in result if r[3]), None)
        if selected_fmt:
            print(f"\nSelected format: {selected_fmt}")
        print()

    except Exception as e:
        print(f"\nFormat diagnosis unavailable: {e}", file=sys.stderr)
        print("(duck_hunt extension may not be installed)")


def cmd_output(args: argparse.Namespace) -> None:
    """Show raw output from a run.

    Accepts a run ref (e.g., 'build:5', '+1', 'test:+1') or source name.
    Supports --tail, --head for viewing partial output and --follow for live streaming.

    Usage:
        blq output build:5             # Full output
        blq output --tail 20 build:5   # Last 20 lines
        blq output --head 10 build:5   # First 10 lines
        blq output -l '100-200' build:5  # Lines 100-200
        blq output -l '42 +/-5' build:5  # Line 42 with 5 lines context
        blq output -g 'error|warn' build:5  # Search for pattern
        blq output -g 'error' -C 3 build:5  # Search with 3 lines context
        blq output --follow build:5    # Stream live output (running only)
        blq o -t 20 +1                 # Last 20 lines of most recent run
        blq o --debug-formats build:5  # Show format detection diagnosis
    """
    exit_if_no_workspace(args)
    ref_arg = getattr(args, "ref", None)
    tail_lines = getattr(args, "tail", None)
    head_lines = getattr(args, "head", None)
    lines_spec = getattr(args, "lines", None)
    grep_pattern = getattr(args, "grep", None)
    grep_context = getattr(args, "context", 0)
    # Case insensitive by default, unless --no-ignore-case is set
    grep_case_insensitive = not getattr(args, "no_ignore_case", False)
    follow = getattr(args, "follow", False)
    debug_formats = getattr(args, "debug_formats", False)

    if not ref_arg:
        # Default to most recent run
        ref_arg = "+1"

    try:
        store = get_store_for_args(args)
        config = BlqConfig.find()

        # Parse the reference
        try:
            ref = EventRef.parse(ref_arg)
        except ValueError:
            # Not a valid ref format - try as source name (most recent for that source)
            ref = EventRef(tag=ref_arg, relative=1)

        # Resolve relative refs
        if ref.is_relative:
            try:
                ref = resolve_ref(ref, store)
            except ValueError as e:
                print(f"Error: {e}", file=sys.stderr)
                sys.exit(1)

        # Find the run
        result = store.sql(f"""
            SELECT * FROM blq_load_runs()
            WHERE run_id = {ref.run_id}
        """).df()

        run_status = "completed"
        attempt_id = None

        if result.empty:
            # Not in completed runs - check pending attempts
            attempt_result = store.sql(f"""
                SELECT * FROM blq_load_attempts()
                WHERE run_id = {ref.run_id}
            """).df()

            if attempt_result.empty:
                print(f"Run {ref_arg} not found; list the runs: blq history", file=sys.stderr)
                sys.exit(1)

            run_data = attempt_result.to_dict(orient="records")[0]
            run_status = run_data.get("status", "pending")
            attempt_id = str(run_data.get("attempt_id"))
        else:
            run_data = result.to_dict(orient="records")[0]
            invocation_id = run_data.get("invocation_id")
            attempt_id = str(invocation_id) if invocation_id else None

        if not config:
            print("Error: Not in a blq project", file=sys.stderr)
            sys.exit(1)

        if not attempt_id:
            print("Error: No attempt ID found for this run", file=sys.stderr)
            sys.exit(1)

        if follow:
            store.close()  # no database lock while we follow

        bird_store = BirdStore.open_with_retry(config.lq_dir)

        try:
            if debug_formats:
                # Show format detection diagnosis
                if run_status == "pending":
                    # For running commands, read from live output
                    live_path = config.lq_dir / "live" / attempt_id / "combined.log"
                    if live_path.exists():
                        content = live_path.read_text(errors="replace")
                    else:
                        print("(no output yet for format diagnosis)")
                        return
                else:
                    # For completed commands, read from blob storage
                    content_bytes = bird_store.read_output(attempt_id, "combined")
                    if not content_bytes:
                        content_bytes = bird_store.read_output(attempt_id, "stdout")
                    if not content_bytes:
                        print("(no output stored for format diagnosis)")
                        return
                    content = content_bytes.decode("utf-8", errors="replace")

                _show_format_diagnosis(content)
            elif run_status == "pending":
                # Running command - read from live output
                _show_live_output(
                    bird_store,
                    attempt_id,
                    run_data,
                    tail_lines,
                    head_lines,
                    follow,
                    ref_arg,
                    getattr(args, "max_bytes", OUTPUT_BYTES),
                )
            else:
                # Completed command - read from blob storage
                if follow:
                    print("Error: --follow only works for running commands", file=sys.stderr)
                    sys.exit(1)
                _show_stored_output(
                    bird_store,
                    attempt_id,
                    tail_lines,
                    head_lines,
                    lines_spec,
                    grep_pattern,
                    grep_context,
                    grep_case_insensitive,
                    ref_arg,
                    getattr(args, "max_bytes", OUTPUT_BYTES),
                )
        finally:
            bird_store.close()

    except duckdb.Error as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_last(args: argparse.Namespace) -> None:
    """Show information about the most recent run.

    Provides a quick way to see what happened in the last command execution,
    with options to show output and/or events.
    """
    exit_if_no_workspace(args, empty_json="{}")
    import json as json_module

    try:
        store = get_store_for_args(args)

        # Get the most recent run
        result = store.sql("""
            SELECT * FROM blq_load_runs()
            ORDER BY run_id DESC
            LIMIT 1
        """).df()

        if result.empty:
            print("No runs found", file=sys.stderr)
            sys.exit(1)

        run_data = result.to_dict(orient="records")[0]
        run_id = run_data.get("run_id")
        invocation_id = run_data.get("invocation_id")

        # Collect output data for JSON mode
        json_output = {}
        if getattr(args, "json", False):
            json_output["run"] = run_data

        # Get output details
        if invocation_id:
            outputs_result = store.sql(f"""
                SELECT stream, byte_length
                FROM outputs
                WHERE invocation_id = '{invocation_id}'
                ORDER BY stream
            """).fetchall()
            if outputs_result:
                run_data["outputs"] = [
                    {"stream": row[0], "bytes": row[1]} for row in outputs_result
                ]

        # Show run info (unless --quiet)
        if not getattr(args, "quiet", False):
            if getattr(args, "json", False):
                pass  # Will output at end
            else:
                output_format = get_output_format(args)
                print(format_run_details(run_data, output_format))
                print()

        # Show output if requested
        show_output = getattr(args, "output", False)
        head_lines = getattr(args, "head", None)
        tail_lines = getattr(args, "tail", None)

        # Default to showing tail if --output but no head/tail specified
        if show_output and head_lines is None and tail_lines is None:
            tail_lines = 20

        if head_lines is not None or tail_lines is not None:
            output_bytes = store.get_output(run_id)
            if output_bytes:
                try:
                    content = output_bytes.decode("utf-8", errors="replace")
                except Exception:
                    content = output_bytes.decode("latin-1")

                lines = content.splitlines()

                if getattr(args, "json", False):
                    if head_lines is not None:
                        json_output["head"] = lines[:head_lines]
                    if tail_lines is not None:
                        json_output["tail"] = lines[-tail_lines:] if tail_lines else lines
                else:
                    if head_lines is not None:
                        print(f"== Output (first {head_lines} lines) ==")
                        for line in lines[:head_lines]:
                            print(line)
                        print()

                    if tail_lines is not None:
                        print(f"== Output (last {tail_lines} lines) ==")
                        for line in lines[-tail_lines:]:
                            print(line)
                        print()
            elif not getattr(args, "json", False):
                print("(no output captured - enable with storage.keep_raw config)")
                print()

        # Show events if requested
        severity = getattr(args, "severity", None)
        show_errors = getattr(args, "errors", False)
        show_warnings = getattr(args, "warnings", False)
        event_limit = get_default_limit(args)

        # Determine severity filter
        if show_errors and show_warnings:
            severity = "error,warning"
        elif show_errors:
            severity = "error"
        elif show_warnings:
            severity = "warning"

        if severity:
            conditions = [f"run_serial = {run_id}"]

            if "," in severity:
                severities = [s.strip() for s in severity.split(",")]
                severity_list = ", ".join(f"'{s}'" for s in severities)
                conditions.append(f"severity IN ({severity_list})")
            else:
                conditions.append(f"severity = '{severity}'")

            where = " AND ".join(conditions)

            events_result = store.sql(f"""
                SELECT * FROM blq_load_events()
                WHERE {where}
                ORDER BY event_id
                LIMIT {event_limit}
            """).df()

            events_data = events_result.to_dict(orient="records")

            if getattr(args, "json", False):
                json_output["events"] = events_data
            else:
                if events_data:
                    label = severity.replace(",", "/").title() + "s"
                    print(f"== {label} ==")
                    output_format = get_output_format(args)
                    print(format_errors(events_data, output_format))
                else:
                    print(f"No {severity} events in this run")

        # Output JSON if requested
        if getattr(args, "json", False):
            print(json_module.dumps(json_output, indent=2, default=str))

    except duckdb.Error as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


#: Columns that make a row wide; `--json` drops them before it drops a row.
WIDE_COLUMNS = ("environment", "log_content", "metadata")
#: Exit code of a `--json` listing that had to leave rows out.
JSON_CUT_EXIT = 3
#: Rows `blq events`, `errors` and `warnings` show without `-n` (not with `--json`).
DEFAULT_EVENT_LIMIT = {"events": 20, "errors": 10, "warnings": 10}


def _size_of(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))


def _print_events(
    args: argparse.Namespace,
    data: list[dict],
    total: int,
    source: str | None,
    output_format: str,
) -> None:
    """Print a bounded event listing; say in one line what was left out."""
    verb = getattr(args, "verb", "events")
    machine = output_format != "table"
    if not data and not machine:
        print(f"no {verb} found; list the runs: blq history")
        return

    def render(rows: Sequence[dict]) -> str:
        if output_format == "json":
            return format_errors(rows, "json") + "\n"
        lines = format_errors(rows, output_format).splitlines()
        return "".join(f"{line.rstrip()}\n" for line in lines)

    max_bytes = getattr(args, "max_bytes", None)
    if output_format == "json":
        # The default budget only drops the wide columns; a row goes only when the caller
        # gave `-n` or `--max-bytes`
        budget = LISTING_BYTES if max_bytes is None else max_bytes
        if budget and _size_of(render(data)) >= budget:
            data = [{k: v for k, v in row.items() if k not in WIDE_COLUMNS} for row in data]
        if max_bytes is None:
            max_bytes = 0
    elif max_bytes is None:
        max_bytes = LISTING_BYTES
    text, shown = fit_rows(render, data, max_bytes)
    sys.stdout.write(text)
    note = ""
    if shown < len(data):
        note = (
            f"{shown} of {total} shown: name a run (blq {verb} REF), lower -n, raise "
            "--max-bytes (0 for no limit), or filter (blq query -f \"ref_file='PATH'\")"
        )
    elif shown < total:
        where = f" {source}" if source else ""
        note = f"{shown} of {total} shown: blq {verb}{where} -n {total}"
    if note:
        print(note, file=sys.stderr if machine else sys.stdout)
    if note and output_format == "json":
        # JSON stays valid, and a cut is in the exit code: stderr alone can be closed
        print(
            f"blq: json cut: {total - shown} rows left out; run again with "
            "--max-bytes 0 (and -n for more rows) to get them all",
            file=sys.stderr,
        )
        sys.exit(JSON_CUT_EXIT)


def cmd_events(args: argparse.Namespace) -> None:
    """Show events with optional severity filter.

    This is the main event viewing command. `blq errors` and `blq warnings`
    are aliases that set --severity appropriately.

    Supports positional source argument: `blq errors build` or `blq events test:+1`
    """
    exit_if_no_workspace(args)
    try:
        store = get_store_for_args(args)
        config = BlqConfig.find()

        # Build SQL query with filters
        conditions = []

        # Severity filter (can be single value or comma-separated list)
        severity = getattr(args, "severity", None)
        if severity:
            if "," in severity:
                # Multiple severities
                severities = [s.strip() for s in severity.split(",")]
                severity_list = ", ".join(f"'{s}'" for s in severities)
                conditions.append(f"severity IN ({severity_list})")
            else:
                conditions.append(f"severity = '{severity}'")

        # Source filter - positional arg takes precedence over --source flag
        source = getattr(args, "source_arg", None) or getattr(args, "source_flag", None)
        if source is None:
            # Fall back to legacy --source attr for backward compat
            source = getattr(args, "source", None)

        if source:
            # Check if it's a run ref (with :) or just a source name
            if ":" in source or source.startswith("+"):
                # Parse as run ref and resolve if needed
                try:
                    ref = EventRef.parse(source)
                    if ref.is_relative:
                        ref = resolve_ref(ref, store)
                    # Filter by specific run
                    conditions.append(f"run_serial = {ref.run_id}")
                except ValueError:
                    # Not a valid ref format, treat as source name
                    conditions.append(f"source_name = '{source}'")
            else:
                # Plain source name
                conditions.append(f"source_name = '{source}'")

        # Suppression filter (unless --include-suppressed is set)
        include_suppressed = getattr(args, "include_suppressed", False)
        if not include_suppressed and config:
            suppressed = get_all_suppressed_fingerprints(config)
            if suppressed:
                fp_list = ", ".join(f"'{fp}'" for fp in suppressed)
                conditions.append(f"(fingerprint IS NULL OR fingerprint NOT IN ({fp_list}))")

        where = " AND ".join(conditions) if conditions else "1=1"

        # Always get full columns for formatting, select happens in formatter
        # `--json` has no default row limit: only an explicit `-n` cuts rows
        explicit = getattr(args, "limit", None)
        if explicit is not None:
            limit: int | None = int(explicit)
        elif getattr(args, "json", False):
            limit = None
        else:
            limit = DEFAULT_EVENT_LIMIT.get(getattr(args, "verb", "events"), 20)
        limit_sql = f"LIMIT {limit}" if limit is not None else ""
        result = store.sql(f"""
            SELECT * FROM blq_load_events()
            WHERE {where}
            ORDER BY run_serial DESC, event_id
            {limit_sql}
        """).df()

        data = result.to_dict(orient="records")
        if not getattr(args, "all_fields", False):
            data = [short_event(row) for row in data]
        total = len(data)
        if limit is not None and len(data) >= limit:
            count = store.sql(f"SELECT COUNT(*) FROM blq_load_events() WHERE {where}").fetchone()
            total = count[0] if count else total
        _print_events(args, data, total, source, get_output_format(args))
    except duckdb.Error as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)


def cmd_errors(args: argparse.Namespace) -> None:
    """Show recent errors (alias for `blq events --severity error`)."""
    args.severity = "error"
    args.verb = "errors"
    # Ensure include_suppressed attribute exists
    if not hasattr(args, "include_suppressed"):
        args.include_suppressed = False
    cmd_events(args)


def cmd_warnings(args: argparse.Namespace) -> None:
    """Show recent warnings (alias for `blq events --severity warning`)."""
    args.severity = "warning"
    args.verb = "warnings"
    # Ensure include_suppressed attribute exists
    if not hasattr(args, "include_suppressed"):
        args.include_suppressed = False
    cmd_events(args)


def cmd_diff(args: argparse.Namespace) -> None:
    """Show the errors that are new and fixed between two runs."""
    from blq.services.query import diff_item, query_diff

    exit_if_no_workspace(args)
    try:
        result = query_diff(get_store_for_args(args), args.run1, args.run2)
    except Exception as e:
        print(f"blq diff: {e}", file=sys.stderr)
        sys.exit(1)

    if args.run2 is None:  # say which runs were picked
        print("compared {} -> {}".format(*result["runs"]), file=sys.stderr)
    summary = result["summary"]
    head = [" ".join(f"{key}={summary[key]}" for key in ("fixed", "new", "unchanged"))]
    serials = [ref.split(":")[-1] for ref in result["runs"]]
    head.append(f"run {serials[0]} {summary['run1']}, run {serials[1]} {summary['run2']}")
    if "commands" in result:
        first, second = (" ".join(c.split()) for c in result["commands"])
        head.append(f"different commands: `{first}` -> `{second}`")
    print("; ".join(head))
    for key in ("new", "fixed"):
        for event in result[key]:
            print(f"{key.upper()} {': '.join(diff_item(event).values())}")


def cmd_history(args: argparse.Namespace) -> None:
    """Show run history.

    Can filter by tag/ref (e.g., 'blq history test' or 'blq history -t test').
    Can filter by status (e.g., 'blq history --status=running').
    """
    exit_if_no_workspace(args)
    try:
        store = get_store_for_args(args)

        # Get filter from positional arg or --tag flag
        tag_filter = getattr(args, "ref", None) or getattr(args, "tag", None)
        status_filter = getattr(args, "status", None)
        limit = get_default_limit(args)

        # Map CLI status names to database status values
        # "running" is user-friendly alias for "pending"
        status_map = {"running": "pending", "completed": "completed", "orphaned": "orphaned"}
        if status_filter and status_filter != "all":
            db_status = status_map.get(status_filter)
        else:
            db_status = None

        # Build query using blq_load_attempts() to include pending/running
        # This gives us all runs regardless of status
        status_condition = ""
        if db_status:
            status_condition = f"WHERE status = '{db_status}'"

        tag_condition = ""
        if tag_filter:
            if status_condition:
                tag_condition = f" AND (tag = '{tag_filter}' OR source_name = '{tag_filter}')"
            else:
                tag_condition = f"WHERE (tag = '{tag_filter}' OR source_name = '{tag_filter}')"

        result = store.sql(f"""
            SELECT
                a.*,
                COALESCE(e.error_count, 0) AS error_count,
                COALESCE(e.warning_count, 0) AS warning_count
            FROM blq_load_attempts() a
            LEFT JOIN (
                SELECT
                    invocation_id,
                    COUNT(*) FILTER (WHERE severity = 'error') AS error_count,
                    COUNT(*) FILTER (WHERE severity = 'warning') AS warning_count
                FROM events
                GROUP BY invocation_id
            ) e ON a.attempt_id = e.invocation_id
            {status_condition}{tag_condition}
            ORDER BY a.started_at DESC
            LIMIT {limit}
        """).df()

        # Convert to list of dicts for formatting
        # A missing value is None, not pandas NaN: NaN has no len() and is not JSON.
        data = result.astype(object).where(result.notna(), None).to_dict(orient="records")

        if not data:
            if status_filter:
                print(f"No {status_filter} runs found", file=sys.stderr)
            elif tag_filter:
                print(f"No runs found for '{tag_filter}'", file=sys.stderr)
            return

        # Format and print
        output_format = get_output_format(args)
        print(format_history(data, output_format))
    except duckdb.Error as e:
        print(f"Error: {e}", file=sys.stderr)


def cmd_prune(args: argparse.Namespace) -> None:
    """Remove old log files."""
    config = BlqConfig.ensure()
    logs_dir = config.logs_dir

    cutoff = datetime.now() - timedelta(days=args.older_than)
    cutoff_str = cutoff.strftime("%Y-%m-%d")

    removed = 0
    for date_dir in logs_dir.glob("date=*"):
        date_str = date_dir.name.replace("date=", "")
        if date_str < cutoff_str:
            if args.dry_run:
                print(f"Would remove: {date_dir}")
            else:
                shutil.rmtree(date_dir)
                print(f"Removed: {date_dir}")
            removed += 1

    if removed == 0:
        print(f"No logs older than {args.older_than} days")
    elif args.dry_run:
        print(f"\nDry run: would remove {removed} date partitions")


def cmd_formats(args: argparse.Namespace) -> None:
    """List available log formats."""
    conn = duckdb.connect(":memory:")

    # Try to load duck_hunt
    try:
        conn.execute("LOAD duck_hunt")
    except duckdb.Error:
        print("duck_hunt extension not available.", file=sys.stderr)
        print("\nBuilt-in formats (fallback parser):", file=sys.stderr)
        print("  auto    - Automatic detection of common formats")
        print("  generic - Generic file:line:col: message pattern")
        sys.exit(1)

    # Get formats from duck_hunt
    try:
        result = conn.execute("SELECT * FROM duck_hunt_formats()").fetchall()
    except duckdb.Error as e:
        print(f"Error querying formats: {e}", file=sys.stderr)
        sys.exit(1)

    # Group by category
    categories: dict[str, list[tuple]] = {}
    for row in result:
        name, desc, category, *_ = row
        if category not in categories:
            categories[category] = []
        categories[category].append((name, desc))

    # Display order
    category_order = [
        "meta",
        "build_system",
        "test_framework",
        "linting_tool",
        "python_tool",
        "security_tool",
        "ci_system",
        "infrastructure_tool",
        "debugging_tool",
        "structured_log",
        "system_log",
        "web_access",
        "cloud_audit",
    ]

    # Nice category names
    category_names = {
        "meta": "Meta",
        "build_system": "Build Systems",
        "test_framework": "Test Frameworks",
        "linting_tool": "Linting Tools",
        "python_tool": "Python Tools",
        "security_tool": "Security Tools",
        "ci_system": "CI/CD Systems",
        "infrastructure_tool": "Infrastructure",
        "debugging_tool": "Debugging",
        "structured_log": "Structured Logs",
        "system_log": "System Logs",
        "web_access": "Web Access Logs",
        "cloud_audit": "Cloud Audit Logs",
    }

    print(f"Available log formats ({len(result)} total):\n")

    for cat in category_order:
        if cat not in categories:
            continue
        formats = categories[cat]
        cat_name = category_names.get(cat, cat)
        print(f"  {cat_name}:")
        for name, desc in sorted(formats):
            print(f"    {name:24} {desc}")
        print()

    # Any remaining categories
    for cat, formats in categories.items():
        if cat not in category_order:
            print(f"  {cat}:")
            for name, desc in sorted(formats):
                print(f"    {name:24} {desc}")
            print()


def cmd_completions(args: argparse.Namespace) -> None:
    """Generate shell completion scripts."""
    shell = args.shell

    if shell == "bash":
        print(_bash_completion())
    elif shell == "zsh":
        print(_zsh_completion())
    elif shell == "fish":
        print(_fish_completion())
    else:
        print(f"Unsupported shell: {shell}", file=sys.stderr)
        print("Supported shells: bash, zsh, fish", file=sys.stderr)
        sys.exit(1)


def _bash_completion() -> str:
    """Generate bash completion script."""
    return r"""# blq bash completion
# Add to ~/.bashrc or ~/.bash_completion:
#   eval "$(blq completions bash)"
# Or save to a file:
#   blq completions bash > /etc/bash_completion.d/blq

_blq_completions() {
    local cur prev commands
    COMPREPLY=()
    cur="${COMP_WORDS[COMP_CWORD]}"
    prev="${COMP_WORDS[COMP_CWORD-1]}"

    # Main commands
    commands="init run r exec e import capture status errors warnings"
    commands="$commands summary history sql shell prune formats event"
    commands="$commands context commands register unregister sync"
    commands="$commands query q filter f serve completions diff"

    # Complete commands
    if [[ ${COMP_CWORD} -eq 1 ]]; then
        COMPREPLY=( $(compgen -W "${commands}" -- "${cur}") )
        return 0
    fi

    # Command-specific completions
    case "${COMP_WORDS[1]}" in
        run|r)
            # Complete registered command names
            if [[ -f .bird/commands.toml ]]; then
                local registered
                registered=$(grep -oP '(?<=^\[commands\.)[^]]+' .bird/commands.toml 2>/dev/null)
                COMPREPLY=( $(compgen -W "${registered}" -- "${cur}") )
            fi
            ;;
        exec|e)
            # Complete files and common options
            if [[ "${cur}" == -* ]]; then
                local opts="--name --format --keep-raw --json --markdown"
                opts="$opts --quiet --summary --verbose --include-warnings"
                opts="$opts --error-limit --no-capture"
                COMPREPLY=( $(compgen -W "$opts" -- "${cur}") )
            else
                COMPREPLY=( $(compgen -f -- "${cur}") )
            fi
            ;;
        import)
            # Complete log files
            COMPREPLY=( $(compgen -f -X "!*.log" -- "${cur}") )
            COMPREPLY+=( $(compgen -f -X "!*.txt" -- "${cur}") )
            COMPREPLY+=( $(compgen -d -- "${cur}") )
            ;;
        query|q|filter|f)
            # Complete log files and options
            if [[ "${cur}" == -* ]]; then
                local opts="--select --filter --order --limit --json --csv --markdown"
                COMPREPLY=( $(compgen -W "$opts" -- "${cur}") )
            else
                COMPREPLY=( $(compgen -f -- "${cur}") )
            fi
            ;;
        event|context)
            # No specific completions for refs
            ;;
        errors|warnings)
            if [[ "${cur}" == -* ]]; then
                COMPREPLY=( $(compgen -W "--source --limit --compact --json" -- "${cur}") )
            fi
            ;;
        register)
            if [[ "${cur}" == -* ]]; then
                local opts="--description --timeout --format --no-capture --force"
                COMPREPLY=( $(compgen -W "$opts" -- "${cur}") )
            fi
            ;;
        completions)
            COMPREPLY=( $(compgen -W "bash zsh fish" -- "${cur}") )
            ;;
        *)
            # Default to file completion
            COMPREPLY=( $(compgen -f -- "${cur}") )
            ;;
    esac
}

complete -F _blq_completions blq
"""


def _zsh_completion() -> str:
    """Generate zsh completion script."""
    return r"""#compdef blq
# blq zsh completion
# Add to ~/.zshrc:
#   eval "$(blq completions zsh)"
# Or save to a file in your fpath:
#   blq completions zsh > ~/.zsh/completions/_blq

_blq() {
    local -a commands
    commands=(
        'init:Initialize .bird directory'
        'run:Run registered command (alias: r)'
        'r:Run registered command'
        'exec:Execute ad-hoc command (alias: e)'
        'e:Execute ad-hoc command'
        'import:Import existing log file'
        'capture:Capture from stdin'
        'status:Show status of all sources'
        'errors:Show recent errors'
        'warnings:Show recent warnings'
        'summary:Aggregate summary'
        'history:Show run history'
        'diff:Errors new and fixed between two runs'
        'sql:Run arbitrary SQL'
        'shell:Interactive SQL shell'
        'prune:Remove old logs'
        'formats:List available log formats'
        'event:Show event details by reference'
        'context:Show context lines around event'
        'commands:List registered commands'
        'register:Register a command'
        'unregister:Remove a registered command'
        'sync:Sync logs to central location'
        'query:Query log files or stored events (alias: q)'
        'q:Query log files or stored events'
        'filter:Filter with simple syntax (alias: f)'
        'f:Filter with simple syntax'
        'serve:Start MCP server'
        'completions:Generate shell completions'
    )

    _arguments -C \\
        '-V[Show version]' \\
        '--version[Show version]' \\
        '-F[Log format]:format:' \\
        '--log-format[Log format]:format:' \\
        '-g[Query global store]' \\
        '--global[Query global store]' \\
        '-d[Database path]:path:_files' \\
        '--database[Database path]:path:_files' \\
        '1:command:->command' \\
        '*::args:->args'

    case "$state" in
        command)
            _describe -t commands 'blq command' commands
            ;;
        args)
            case "${words[1]}" in
                run|r)
                    # Complete registered commands
                    if [[ -f .bird/commands.toml ]]; then
                        local -a registered
                        local cmd="grep -oP '(?<=^\[commands\.)[^]]+' .bird/commands.toml"
                        registered=(${(f)"$(eval $cmd 2>/dev/null)"})
                        _describe -t registered 'registered command' registered
                    fi
                    ;;
                exec|e)
                    _arguments \\
                        '-n[Source name]:name:' \\
                        '--name[Source name]:name:' \\
                        '-f[Parse format]:format:' \\
                        '--format[Parse format]:format:' \\
                        '-r[Keep raw output]' \\
                        '--keep-raw[Keep raw output]' \\
                        '-j[JSON output]' \\
                        '--json[JSON output]' \\
                        '-m[Markdown output]' \\
                        '--markdown[Markdown output]' \\
                        '-q[Quiet mode]' \\
                        '--quiet[Quiet mode]' \\
                        '-s[Show summary]' \\
                        '--summary[Show summary]' \\
                        '-v[Verbose mode]' \\
                        '--verbose[Verbose mode]' \\
                        '-w[Include warnings]' \\
                        '--include-warnings[Include warnings]' \\
                        '-N[Skip capture]' \\
                        '--no-capture[Skip capture]' \\
                        '*:command:_command_names -e'
                    ;;
                import)
                    _arguments \\
                        '-n[Source name]:name:' \\
                        '--name[Source name]:name:' \\
                        '*:file:_files -g "*.log *.txt"'
                    ;;
                query|q)
                    _arguments \\
                        '-s[Select columns]:columns:' \\
                        '--select[Select columns]:columns:' \\
                        '-f[Filter]:filter:' \\
                        '--filter[Filter]:filter:' \\
                        '-o[Order by]:column:' \\
                        '--order[Order by]:column:' \\
                        '-l[Limit]:number:' \\
                        '--limit[Limit]:number:' \\
                        '-j[JSON output]' \\
                        '--json[JSON output]' \\
                        '-c[CSV output]' \\
                        '--csv[CSV output]' \\
                        '-m[Markdown output]' \\
                        '--markdown[Markdown output]' \\
                        '*:file:_files'
                    ;;
                errors|warnings)
                    _arguments \\
                        '-s[Filter by source]:source:' \\
                        '--source[Filter by source]:source:' \\
                        '-n[Max results]:number:' \\
                        '--limit[Max results]:number:' \\
                        '-c[Compact format]' \\
                        '--compact[Compact format]' \\
                        '-j[JSON output]' \\
                        '--json[JSON output]'
                    ;;
                completions)
                    _arguments '1:shell:(bash zsh fish)'
                    ;;
                *)
                    _files
                    ;;
            esac
            ;;
    esac
}

_blq "$@"
"""


def _fish_completion() -> str:
    """Generate fish completion script."""
    return """# blq fish completion
# Save to ~/.config/fish/completions/blq.fish:
#   blq completions fish > ~/.config/fish/completions/blq.fish

# Disable file completion by default
complete -c blq -f

# Commands
complete -c blq -n "__fish_use_subcommand" -a init -d "Initialize .bird directory"
complete -c blq -n "__fish_use_subcommand" -a run -d "Run registered command"
complete -c blq -n "__fish_use_subcommand" -a r -d "Run registered command (alias)"
complete -c blq -n "__fish_use_subcommand" -a exec -d "Execute ad-hoc command"
complete -c blq -n "__fish_use_subcommand" -a e -d "Execute ad-hoc command (alias)"
complete -c blq -n "__fish_use_subcommand" -a import -d "Import existing log file"
complete -c blq -n "__fish_use_subcommand" -a capture -d "Capture from stdin"
complete -c blq -n "__fish_use_subcommand" -a status -d "Show status of all sources"
complete -c blq -n "__fish_use_subcommand" -a errors -d "Show recent errors"
complete -c blq -n "__fish_use_subcommand" -a warnings -d "Show recent warnings"
complete -c blq -n "__fish_use_subcommand" -a summary -d "Aggregate summary"
complete -c blq -n "__fish_use_subcommand" -a history -d "Show run history"
complete -c blq -n "__fish_use_subcommand" -a diff -d "New and fixed errors"
complete -c blq -n "__fish_use_subcommand" -a sql -d "Run arbitrary SQL"
complete -c blq -n "__fish_use_subcommand" -a shell -d "Interactive SQL shell"
complete -c blq -n "__fish_use_subcommand" -a prune -d "Remove old logs"
complete -c blq -n "__fish_use_subcommand" -a formats -d "List available log formats"
complete -c blq -n "__fish_use_subcommand" -a event -d "Show event details"
complete -c blq -n "__fish_use_subcommand" -a context -d "Show context around event"
complete -c blq -n "__fish_use_subcommand" -a commands -d "List registered commands"
complete -c blq -n "__fish_use_subcommand" -a register -d "Register a command"
complete -c blq -n "__fish_use_subcommand" -a unregister -d "Remove a registered command"
complete -c blq -n "__fish_use_subcommand" -a sync -d "Sync logs to central location"
complete -c blq -n "__fish_use_subcommand" -a query -d "Query log files"
complete -c blq -n "__fish_use_subcommand" -a q -d "Query log files (alias)"
complete -c blq -n "__fish_use_subcommand" -a filter -d "Filter with simple syntax"
complete -c blq -n "__fish_use_subcommand" -a f -d "Filter with simple syntax (alias)"
complete -c blq -n "__fish_use_subcommand" -a serve -d "Start MCP server"
complete -c blq -n "__fish_use_subcommand" -a completions -d "Generate shell completions"

# Global options
complete -c blq -s V -l version -d "Show version"
complete -c blq -s F -l log-format -d "Log format for parsing"
complete -c blq -s g -l global -d "Query global store"
complete -c blq -s d -l database -d "Database path"

# completions subcommand
complete -c blq -n "__fish_seen_subcommand_from completions" -a "bash zsh fish" -d "Shell type"

# exec options
complete -c blq -n "__fish_seen_subcommand_from exec e" -s n -l name -d "Source name"
complete -c blq -n "__fish_seen_subcommand_from exec e" -s f -l format -d "Parse format"
complete -c blq -n "__fish_seen_subcommand_from exec e" -s r -l keep-raw -d "Keep raw output"
complete -c blq -n "__fish_seen_subcommand_from exec e" -s j -l json -d "JSON output"
complete -c blq -n "__fish_seen_subcommand_from exec e" -s q -l quiet -d "Quiet mode"
complete -c blq -n "__fish_seen_subcommand_from exec e" -s s -l summary -d "Show summary"
complete -c blq -n "__fish_seen_subcommand_from exec e" -s v -l verbose -d "Verbose mode"
complete -c blq -n "__fish_seen_subcommand_from exec e" -s N -l no-capture -d "Skip capture"

# errors/warnings options
complete -c blq -n "__fish_seen_subcommand_from errors warnings" \\
    -s s -l source -d "Filter by source"
complete -c blq -n "__fish_seen_subcommand_from errors warnings" -s n -l limit -d "Max results"
complete -c blq -n "__fish_seen_subcommand_from errors warnings" -s c -l compact -d "Compact format"
complete -c blq -n "__fish_seen_subcommand_from errors warnings" -s j -l json -d "JSON output"

# import - complete log files
complete -c blq -n "__fish_seen_subcommand_from import" -F -d "Log file"

# query/filter - complete files
complete -c blq -n "__fish_seen_subcommand_from query q filter f" -F -d "Log file"
"""
