"""Query services for blq.

Provides shared business logic for status, history, events, and diff queries.
Called by both CLI and MCP layers — no argparse, no output formatting.
"""

from __future__ import annotations

import logging
from typing import Any

from blq.storage import BlqStorage

log = logging.getLogger("blq-services")


# ============================================================================
# Private helpers
# ============================================================================


def _compute_status(
    error_count: int,
    warning_count: int,
    exit_code: int | None,
    db_status: str | None,
) -> str:
    """Return a human-readable status string.

    Possible values: 'OK', 'FAIL', 'WARN', 'RUNNING', 'ORPHANED'
    """
    if db_status == "pending":
        return "RUNNING"
    if db_status == "orphaned":
        return "ORPHANED"
    if error_count and error_count > 0:
        return "FAIL"
    if exit_code is not None and exit_code != 0:
        return "FAIL"
    if warning_count and warning_count > 0:
        return "WARN"
    return "OK"


def _build_run_ref(tag: str | None, source_name: str | None, run_serial: Any) -> str:
    """Build a human-friendly run reference string.

    Returns 'tag:serial' if tag is present, else 'serial'.
    Uses tag first, then source_name as fallback for the prefix.
    """
    prefix = tag if tag else source_name
    if prefix and run_serial is not None:
        return f"{prefix}:{run_serial}"
    if run_serial is not None:
        return str(run_serial)
    return ""


# ============================================================================
# Public query functions
# ============================================================================


def query_status(storage: BlqStorage) -> list[dict[str, Any]]:
    """Query per-source status (latest run per command).

    Returns a list of dicts with keys:
        name, status, error_count, warning_count, last_run, run_ref, run_serial

    Returns [] on error or when no data exists.
    """
    try:
        conn = storage.connection
        result = conn.execute("SELECT * FROM blq_load_source_status()")
        columns = [d[0] for d in result.description]
        rows = result.fetchall()
    except Exception:
        log.debug("query_status: failed to query blq_load_source_status()", exc_info=True)
        return []

    if not rows:
        return []

    output = []
    for row in rows:
        data = dict(zip(columns, row))
        run_serial = data.get("run_id")
        tag = None  # blq_load_source_status doesn't expose tag directly
        source_name = data.get("source_name")
        exit_code = data.get("exit_code")
        error_count = data.get("error_count", 0) or 0
        warning_count = data.get("warning_count", 0) or 0
        db_status = data.get("status")

        status = _compute_status(error_count, warning_count, exit_code, db_status)
        run_ref = _build_run_ref(tag, source_name, run_serial)

        output.append(
            {
                "name": source_name,
                "status": status,
                "error_count": error_count,
                "warning_count": warning_count,
                "last_run": data.get("started_at"),
                "run_ref": run_ref,
                "run_serial": run_serial,
            }
        )

    return output


def query_history(
    storage: BlqStorage,
    limit: int = 20,
    source: str | None = None,
    status: str | None = None,
) -> list[dict[str, Any]]:
    """Query run history with optional filters.

    Args:
        storage: BlqStorage instance
        limit: Maximum number of runs to return (newest first)
        source: Filter by source_name (exact match)
        status: Filter by status string. Accepts 'running' (mapped to 'pending'),
                'orphaned', or 'completed'.

    Returns a list of dicts with keys:
        run_ref, run_serial, source_name, status, error_count, warning_count,
        started_at, exit_code, command, git_commit, git_branch, git_dirty

    Returns [] on error or when no data exists.
    """
    # Map user-facing status names to internal DB values
    _status_map = {
        "running": "pending",
        "pending": "pending",
        "orphaned": "orphaned",
        "completed": "completed",
    }

    try:
        if not storage.has_data():
            return []

        conn = storage.connection

        # Build WHERE clauses dynamically; use ? placeholders for user values
        where_parts: list[str] = []
        params: list[Any] = []

        if source is not None:
            where_parts.append("a.source_name = ?")
            params.append(source)

        if status is not None:
            db_status: str | None = _status_map.get(status.lower(), status.lower())
            where_parts.append("a.status = ?")
            params.append(db_status)

        where_clause = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""

        # Query blq_load_attempts() with a LEFT JOIN to events for counts.
        # blq_load_attempts() already has run_id, source_name, status, etc.
        sql = f"""
            SELECT
                a.run_id,
                a.source_name,
                a.tag,
                a.status,
                a.started_at,
                a.exit_code,
                a.command,
                a.git_commit,
                a.git_branch,
                a.git_dirty,
                COUNT(e.id) FILTER (WHERE e.severity = 'error') AS error_count,
                COUNT(e.id) FILTER (WHERE e.severity = 'warning') AS warning_count
            FROM blq_load_attempts() a
            LEFT JOIN events e ON e.invocation_id = a.attempt_id
            {where_clause}
            GROUP BY
                a.run_id, a.source_name, a.tag, a.status, a.started_at,
                a.exit_code, a.command, a.git_commit, a.git_branch, a.git_dirty
            ORDER BY a.started_at DESC
            LIMIT {int(limit)}
        """

        result = conn.execute(sql, params)
        columns = [d[0] for d in result.description]
        rows = result.fetchall()
    except Exception:
        log.debug("query_history: failed to query attempts", exc_info=True)
        return []

    if not rows:
        return []

    output = []
    for row in rows:
        data = dict(zip(columns, row))
        run_serial = data.get("run_id")
        tag = data.get("tag")
        source_name = data.get("source_name")
        exit_code = data.get("exit_code")
        error_count = data.get("error_count", 0) or 0
        warning_count = data.get("warning_count", 0) or 0
        db_status = data.get("status")

        run_ref = _build_run_ref(tag, source_name, run_serial)
        human_status = _compute_status(error_count, warning_count, exit_code, db_status)

        output.append(
            {
                "run_ref": run_ref,
                "run_serial": run_serial,
                "source_name": source_name,
                "status": human_status,
                "error_count": error_count,
                "warning_count": warning_count,
                "started_at": data.get("started_at"),
                "exit_code": exit_code,
                "command": data.get("command"),
                "git_commit": data.get("git_commit"),
                "git_branch": data.get("git_branch"),
                "git_dirty": data.get("git_dirty"),
            }
        )

    return output


def query_events(
    storage: BlqStorage,
    severity: str | None = None,
    run_id: int | None = None,
    source: str | None = None,
    file_pattern: str | None = None,
    limit: int = 20,
    default_to_latest: bool = False,
    suppressed_fingerprints: list[str] | None = None,
    all_runs: bool = False,
) -> dict[str, Any]:
    """Query events with optional filters.

    Args:
        storage: BlqStorage instance
        severity: Filter by severity ('error', 'warning', or comma-separated)
        run_id: Filter by run serial number
        source: Filter by source_name
        file_pattern: Filter by ref_file (LIKE pattern, e.g. '%main%')
        limit: Maximum number of events to return
        default_to_latest: If True and no run_id/source given, show only latest run
        suppressed_fingerprints: Fingerprints to exclude from results
        all_runs: If True, show events from all runs (overrides default_to_latest)

    Returns a dict with:
        events: list of event dicts
        total_count: int — total matching events before limit

    Returns {events: [], total_count: 0} on error.
    """
    _empty: dict[str, Any] = {"events": [], "total_count": 0}

    try:
        if not storage.has_data():
            return _empty

        conn = storage.connection

        where_parts: list[str] = []
        params: list[Any] = []

        # Severity filter (supports comma-separated). Parameterized so a
        # caller-supplied value cannot alter the query.
        if severity is not None:
            severities = [s.strip() for s in severity.split(",")] if "," in severity else [severity]
            placeholders = ", ".join("?" for _ in severities)
            where_parts.append(f"severity IN ({placeholders})")
            params.extend(severities)

        if run_id is not None:
            where_parts.append("run_serial = ?")
            params.append(int(run_id))
        elif source:
            where_parts.append("source_name = ?")
            params.append(source)
        elif default_to_latest and not all_runs:
            last_run = conn.execute("SELECT MAX(run_serial) FROM blq_load_events()").fetchone()
            if last_run and last_run[0]:
                where_parts.append("run_serial = ?")
                params.append(int(last_run[0]))

        if file_pattern is not None:
            where_parts.append("ref_file LIKE ?")
            params.append(file_pattern)

        # Suppression filter
        if suppressed_fingerprints:
            fp_placeholders = ", ".join("?" for _ in suppressed_fingerprints)
            where_parts.append(f"(fingerprint IS NULL OR fingerprint NOT IN ({fp_placeholders}))")
            params.extend(suppressed_fingerprints)

        where_clause = ("WHERE " + " AND ".join(where_parts)) if where_parts else ""

        count_sql = f"SELECT COUNT(*) FROM blq_load_events() {where_clause}"
        total_count_result = conn.execute(count_sql, params).fetchone()
        total_count: int = int(total_count_result[0]) if total_count_result else 0

        events_sql = f"""
            SELECT *
            FROM blq_load_events()
            {where_clause}
            ORDER BY run_serial DESC, event_id
            LIMIT {int(limit)}
        """
        result = conn.execute(events_sql, params)
        columns = [d[0] for d in result.description]
        rows = result.fetchall()

    except Exception:
        log.debug("query_events: failed to query events", exc_info=True)
        return _empty

    events = [dict(zip(columns, row)) for row in rows]
    return {"events": events, "total_count": total_count}


class DiffRunError(ValueError):
    """`diff` cannot give a true answer for the runs it was given."""


def _run_ref(run: dict[str, Any]) -> str:
    return f"{run['tag']}:{run['run_id']}" if run["tag"] else str(run["run_id"])


def _runs(storage: BlqStorage, clause: str, params: list[Any]) -> list[dict[str, Any]]:
    result = storage.connection.execute(
        "SELECT run_id, tag, source_name, command, exit_code, started_at "
        f"FROM blq_load_runs() {clause}",
        params,
    )
    columns = [d[0] for d in result.description]
    return [dict(zip(columns, row)) for row in result.fetchall()]


def _bad_run(storage: BlqStorage, problem: str) -> DiffRunError:
    runs = _runs(storage, "ORDER BY run_id DESC", [])
    if not runs:
        return DiffRunError(f"{problem}: no runs yet")
    latest = ", ".join(_run_ref(r) for r in reversed(runs[:10]))
    return DiffRunError(f"{problem}; valid runs ({len(runs)}, latest last): {latest}")


def _status(run: dict[str, Any]) -> str:
    code = run["exit_code"]
    if code is None:
        return "no exit code"
    return f"{'OK' if code == 0 else 'FAIL'} exit={code}"


def _short_command(command: str) -> str:
    """One line, at most 80 characters; both ends tell commands apart."""
    line = " ".join(command.split())
    return line if len(line) <= 80 else f"{line[:30]}...{line[-47:]}"


def _check_newest_finished(storage: BlqStorage, latest: dict[str, Any]) -> None:
    """Refuse to skip a newer run of the same command that has no exit code.

    A running or killed command has an attempt and no run.
    """
    unfinished = storage.connection.execute(
        """
        SELECT 1 FROM blq_load_attempts()
        WHERE command = ? AND started_at > ?
          AND attempt_id NOT IN (SELECT invocation_id FROM blq_load_runs())
        LIMIT 1
        """,
        [latest["command"], latest["started_at"]],
    ).fetchone()
    if unfinished:
        raise DiffRunError(
            f"cannot compare: the newest run of `{_short_command(latest['command'])}` has "
            "no exit code (still running, or killed); see `blq history`, or name two runs"
        )


def _diff_pair(
    storage: BlqStorage, run1: int | str | None, run2: int | str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Pick (baseline, current). One run alone is the current one.

    A missing baseline is the previous run of the same command and source name
    (every capture has the command `stdin`). There is no
    fallback: the errors of another command say nothing about this one.
    """
    from blq.services.refs import resolve_run_ref

    def resolve(ref: int | str) -> dict[str, Any]:
        run = resolve_run_ref(storage, str(ref))
        if run is None:
            raise _bad_run(storage, f"unknown run '{ref}'")
        return run

    if run1 is not None and run2 is not None:
        return resolve(run1), resolve(run2)

    given = run1 if run1 is not None else run2
    if given is not None:
        current = resolve(given)
    else:
        latest = _runs(storage, "ORDER BY run_id DESC LIMIT 1", [])
        if not latest:
            raise _bad_run(storage, "nothing to compare")
        current = latest[0]
        _check_newest_finished(storage, current)

    previous = _runs(
        storage,
        "WHERE run_id < ? AND command = ? AND source_name IS NOT DISTINCT FROM ? "
        "ORDER BY run_id DESC LIMIT 1",
        [current["run_id"], current["command"], current["source_name"]],
    )
    if not previous:
        recent = _runs(storage, "ORDER BY run_id DESC LIMIT 5", [])
        listed = ", ".join(
            f"{_run_ref(r)} `{_short_command(r['command'])}`" for r in reversed(recent)
        )
        raise DiffRunError(
            f"no earlier run of `{_short_command(current['command'])}` to compare with "
            f"{_run_ref(current)}; last runs: {listed}; to compare two, name both"
        )
    return previous[0], current


def diff_item(event: dict[str, Any]) -> dict[str, str]:
    """The short form of one error: where it is, and what it says."""
    ref_file, test_name = event.get("ref_file"), event.get("test_name")
    if test_name:
        at = f"{ref_file}::{test_name}" if ref_file else str(test_name)
    elif ref_file and event.get("ref_line"):
        at = f"{ref_file}:{event['ref_line']}"
    else:
        at = str(ref_file or "")
    lines = (event.get("message") or "").strip().splitlines()
    message = lines[0][:200] if lines else ""
    if event.get("total"):  # some of several equal errors: which ones is unknown
        message = f"{event['count']} of {event['total']}: {message}"
    item = {"at": at, "message": message}
    return {key: value for key, value in item.items() if value}


def query_diff(
    storage: BlqStorage, run1: int | str | None = None, run2: int | str | None = None
) -> dict[str, Any]:
    """Compare the errors of two runs.

    Errors match on fingerprint, test name and file. The fingerprint alone
    is shared by tests that fail with the same message; the line is left out
    so that moved code is not a new error. Equal errors are counted. When
    only some of them changed, nothing says which, so they make one entry
    with `count`, `total` and no line.

    Args:
        storage: BlqStorage instance
        run1: Baseline run (serial or ref). Alone, it is the current run.
        run2: Comparison run (serial or ref)

    Returns a dict with:
        runs: [baseline ref, current ref]
        commands: [baseline, current], only when they differ
        summary: {run1, run2, run1_errors, run2_errors, fixed, new, unchanged}
            where run1 and run2 are each run's status and exit code
        fixed: list of event dicts present in run1 but not run2
        new: list of event dicts present in run2 but not run1

    Raises:
        DiffRunError: a run is unknown, has no baseline, or did not end in a
            way that lets its errors be counted.
    """
    baseline, current = _diff_pair(storage, run1, run2)

    def errors(run: dict[str, Any]) -> dict[tuple, list[dict[str, Any]]]:
        result = storage.connection.execute(
            """
            SELECT fingerprint, test_name, ref_file, ref_line, message, code, ref
            FROM blq_load_events()
            WHERE run_serial = ?
              AND severity = 'error'
            ORDER BY event_id
            """,
            [run["run_id"]],
        )
        columns = [d[0] for d in result.description]
        by_key: dict[tuple, list[dict[str, Any]]] = {}
        for row in result.fetchall():
            data = dict(zip(columns, row))
            key = (data["fingerprint"] or data["message"], data["test_name"], data["ref_file"])
            by_key.setdefault(key, []).append(data)
        return by_key

    before, after = errors(baseline), errors(current)

    # A run that was stopped, or failed with nothing parsed, has an unknown
    # set of errors. Counting it as none would report everything as fixed.
    pair = ((baseline, before), (current, after))
    for (run, found), (other, _) in zip(pair, reversed(pair)):
        code = run["exit_code"]
        if code is None or code < 0 or (code != 0 and not found):
            why = "has no parsed errors" if not found else "was stopped before it ended"
            raise DiffRunError(
                f"cannot compare: run {run['run_id']} {_status(run)} {why} "
                f"(other: run {other['run_id']} {_status(other)}); "
                f"see why with `blq output {_run_ref(run)}`"
            )

    def changed(these: dict, those: dict) -> tuple[list[dict[str, Any]], int]:
        entries: list[dict[str, Any]] = []
        total_changed = 0
        for key, events in these.items():
            kept = len(those.get(key, []))
            count = len(events) - kept
            if count <= 0:
                continue
            total_changed += count
            if kept:
                entry = {**events[0], "ref_line": None, "count": count, "total": len(events)}
                entries.append(entry)
            else:
                entries.extend(events)
        return entries, total_changed

    fixed, fixed_count = changed(before, after)
    new, new_count = changed(after, before)
    run1_errors = sum(map(len, before.values()))

    result = {
        "runs": [_run_ref(baseline), _run_ref(current)],
        "summary": {
            "run1": _status(baseline),
            "run2": _status(current),
            "run1_errors": run1_errors,
            "run2_errors": sum(map(len, after.values())),
            "fixed": fixed_count,
            "new": new_count,
            "unchanged": run1_errors - fixed_count,
        },
        "fixed": fixed,
        "new": new,
    }
    if baseline["command"] != current["command"]:
        result["commands"] = [baseline["command"], current["command"]]
    return result
