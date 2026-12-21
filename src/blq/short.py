"""Short results for the command line.

A reader that pays for every byte (an agent, through a pipe) gets a report or a
bounded listing, and each cut names the command that shows the rest.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from blq.commands.core import EventSummary, RunResult

LISTING_BYTES = 16_000
OUTPUT_BYTES = 8_000
OUTPUT_LINES = 50
TAIL_LINES = 10
EVENT_COLUMNS = ("ref", "severity", "ref_file", "ref_line", "ref_column", "test_name", "message")


def _size(text: str) -> int:
    return len(text.encode("utf-8", errors="replace"))


def _clip(text: str, chars: int = 200) -> str:
    return text if len(text) <= chars else text[:chars] + "..."


def _first_line(message: str | None) -> str:
    lines = (message or "").strip().splitlines()
    return _clip(lines[0].rstrip()) if lines else ""


def _event_line(event: EventSummary) -> str:
    if event.test_name:
        place = event.test_name
        if event.ref_file and "::" not in place:
            place = f"{event.ref_file}::{place}"
    else:
        place = event.location() if event.ref_file else ""
    message = _first_line(event.message)
    return f"{place}: {message}" if place else message


def run_report(result: RunResult, source_name: str, limit: int, warnings: bool = False) -> str:
    """The report that `blq exec` and `blq run` print through a pipe."""
    ref = f"{source_name}:{result.run_id}"
    errors = result.summary.get("errors", 0)
    warned = result.summary.get("warnings", 0)
    head = f"{result.status} exit={result.exit_code} errors={errors} warnings={warned} ref={ref}"
    out = [head]

    files = Counter(e.ref_file for e in result.errors if e.ref_file)
    out += [f"{name}: {count}" for name, count in files.most_common(20)]

    listed: list[EventSummary] = list(result.errors)
    if warnings:
        listed += result.warnings
    out += [_event_line(e) for e in listed[:limit]]
    if len(listed) > limit:
        verb = "events" if len(listed) > len(result.errors) else "errors"
        total = errors + warned if verb == "events" else errors
        out.append(f"+{len(listed) - limit} more: blq {verb} {ref} -n {total}")

    repeated = Counter(_first_line(e.message) for e in result.errors)
    out += [f"{count}x {message}" for message, count in repeated.most_common(5) if count > 1]

    log_lines = result.log.splitlines()
    failed = result.exit_code != 0
    if failed:
        # What the parser did not list can hold the cause: show the end of the log,
        # unless each of those lines is an error already listed.
        tail = [line.rstrip() for line in log_lines[-TAIL_LINES:]]
        messages = [m for m in (_first_line(e.message) for e in listed) if m]
        if not all(any(m in line for m in messages) for line in tail):
            out += [_clip(line) for line in tail]
    if not listed or failed:
        if not listed and warned:
            out.append(f"{warned} warnings: blq warnings {ref}")
        if log_lines:
            out.append(f"{len(log_lines)} log lines: blq output {ref}")
    report = "\n".join(out) + "\n"

    # A log shorter than its report is printed as it is.
    if _size(result.log) <= _size(report):
        log = result.log if not result.log or result.log.endswith("\n") else result.log + "\n"
        return f"{log}{head}\n"
    return report


def short_event(row: dict[str, Any]) -> dict[str, Any]:
    """An event's ref, place, severity and message. `blq event REF` has the rest."""
    short: dict[str, Any] = {}
    for key in EVENT_COLUMNS:
        value = row.get(key)
        # value != value: a NaN from pandas
        if value is None or value != value or value == "":
            continue
        if key in ("ref_line", "ref_column"):
            value = int(value)
        short[key] = _clip(str(value), 500) if key == "message" else value
    return short


def fit_rows(
    render: Callable[[Sequence[Any]], str], rows: Sequence[Any], max_bytes: int
) -> tuple[str, int]:
    """Render as many whole rows as fit in max_bytes. Returns the text and the count."""
    text = render(rows)
    if not max_bytes or _size(text) < max_bytes:
        return text, len(rows)
    low, high = 0, len(rows)
    while low < high:
        middle = (low + high + 1) // 2
        if _size(render(rows[:middle])) < max_bytes:
            low = middle
        else:
            high = middle - 1
    return render(rows[:low]), low


def bounded_log(
    lines: Sequence[str],
    command: str,
    head: int | None = None,
    tail: int | None = None,
    first: bool = False,
    max_bytes: int = OUTPUT_BYTES,
    searched: bool = False,
) -> str:
    """Log lines cut to a line count and a byte count, with one line on what was cut.

    Args:
        lines: All the lines that matched
        command: The command that shows this run's log, to name in the note
        head: Show the first N lines
        tail: Show the last N lines
        first: With neither, show the first lines (matches) and not the last
        max_bytes: Byte limit for the whole result; 0 means none
        searched: The lines are a search result already
    """
    total = len(lines)
    from_start = bool(head) or (not tail and first)
    count = head or tail or OUTPUT_LINES
    shown = [line.rstrip() for line in (lines[:count] if from_start else lines[-count:])]
    hidden = total - len(shown)

    note = ""
    if hidden and from_start:
        note = f"{hidden} more lines: {command} --head {total}"
    elif hidden:
        note = f"{hidden} earlier lines: {command} --head {total}"
        if not searched:
            note += " (or --grep PATTERN)"

    text = "".join(f"{line}\n" for line in [*shown, *([note] if note else [])])
    if not max_bytes or _size(text) <= max_bytes:
        return text

    room = max(max_bytes - 200, 0)
    kept: list[str] = []
    used = 0
    for line in shown if from_start else reversed(shown):
        if used + _size(line) + 1 > room:
            if not kept:  # one line longer than the limit
                kept.append(line.encode()[:room].decode("utf-8", errors="ignore"))
            break
        kept.append(line)
        used += _size(line) + 1
    if not from_start:
        kept.reverse()
    need = sum(_size(line) + 1 for line in shown) + 200
    # the same line limit as this call, so that the named command returns what the note says
    limit = f" --head {head}" if head else f" --tail {tail}" if tail else ""
    note = (
        f"cut at {max_bytes} bytes, {len(kept)} of {total} lines: "
        f"{command}{limit} --max-bytes {need} (or --grep PATTERN)"
    )
    return "".join(f"{line}\n" for line in [*kept, note])
