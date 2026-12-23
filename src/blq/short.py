"""Short results for the command line.

A reader that pays for every byte (an agent, through a pipe) gets a report or a
bounded listing, and each cut names the command that shows the rest.
"""

from __future__ import annotations

import os
import re
import sys
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from blq.commands.core import EventSummary, RunResult

LISTING_BYTES = 16_000
OUTPUT_BYTES = 8_000
OUTPUT_LINES = 50
TAIL_LINES = 10
#: `auto` prints a log of at most this many bytes whole, and highlights a longer one.
#: A first guess; BLQ_DISPLAY_BYTES overrides it for the test that sets it.
DISPLAY_BYTES = 4_000
DETAIL_BYTES = 2_000
DISPLAY_MODES = ("raw", "highlights", "summary", "auto")
FILLER_COLUMNS = 80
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


def display_bytes() -> int:
    """The size up to which `auto` prints a log whole."""
    try:
        return int(os.environ.get("BLQ_DISPLAY_BYTES", DISPLAY_BYTES))
    except ValueError:
        return DISPLAY_BYTES


def resolve_display(
    flag: str | None, config: str | None, env: Mapping[str, str] | None = None
) -> str:
    """The display mode: the flag, then BLQ_DISPLAY, then the config key, then `auto`.

    A value that is not a mode is named on stderr and skipped, so the run goes on.
    """
    env = os.environ if env is None else env
    for source, value in (
        ("--display", flag),
        ("BLQ_DISPLAY", env.get("BLQ_DISPLAY")),
        ("config", config),
    ):
        if value is None or value == "":
            continue
        if value in DISPLAY_MODES:
            return value
        print(
            f"blq: unknown display mode {value!r} from {source}; "
            f"use one of {', '.join(DISPLAY_MODES)}. Using the next source or auto.",
            file=sys.stderr,
        )
    return "auto"


_PROGRESS = re.compile(r"( +)\[ *\d+%\]$")
_RULE = "=_-"


def shorten_filler(line: str) -> str:
    """Shorten the padding that a tool adds at COLUMNS=200, in a line past 80 columns.

    Only two kinds of line change: a rule such as a pytest header, which starts and
    ends with a run of 3 or more `=`, `_` or `-`; and the spaces directly before a
    trailing `[ NN%]`. Each cut keeps at least 3 characters of a rule, 1 space.
    Any other line is returned as it is: its runs are text the reader needs.
    """
    excess = len(line) - FILLER_COLUMNS
    if excess <= 0:
        return line
    progress = _PROGRESS.search(line)
    if progress:
        cut = min(excess, len(progress.group(1)) - 1)
        return line[: progress.start() + 1] + line[progress.start() + 1 + cut :]
    if line[0] in _RULE and line[-1] in _RULE:
        lead = len(line) - len(line.lstrip(line[0]))
        if lead == len(line):  # the whole line is one run
            return line[min(excess, len(line) - 3) :]
        trail = len(line) - len(line.rstrip(line[-1]))
        if lead >= 3 and trail >= 3:
            front = min((excess + 1) // 2, lead - 3)
            back = min(excess - front, trail - 3)
            front = min(excess - back, lead - 3)
            return line[front : len(line) - back]
    return line


def shortened_log(log: str) -> str:
    """The log with its filler shortened, ending in a newline unless it is empty."""
    lines = [shorten_filler(line) for line in log.splitlines()]
    return "".join(f"{line}\n" for line in lines)


def tool_last_line(log: str) -> str:
    """The command's own last non-empty line, such as `40 passed in 0.05s`."""
    for line in reversed(log.splitlines()):
        if line.strip():
            return _clip(shorten_filler(line))
    return ""


def _details(result: RunResult, listed: Sequence[EventSummary], ref: str) -> list[str]:
    """The `E` lines of each listed failure (pytest), up to DETAIL_BYTES."""
    log_lines = result.log.splitlines()
    found: list[str] = []
    for event in listed:
        start, end = event.log_line_start, event.log_line_end
        if not start or not end:
            continue
        found += [
            line.rstrip()
            for line in log_lines[max(start - 1, 0) : end]
            if line.startswith("E ") or line == "E"
        ]
    shown: list[str] = []
    used = 0
    for line in found:
        if used + _size(line) + 1 > DETAIL_BYTES:
            break
        shown.append(line)
        used += _size(line) + 1
    if len(shown) < len(found):
        shown.append(f"+{len(found) - len(shown)} more detail lines: blq output {ref} --grep '^E '")
    return shown


def run_report(
    result: RunResult,
    source_name: str,
    limit: int,
    warnings: bool = False,
    mode: str = "auto",
) -> str:
    """What `blq exec` and `blq run` print through a pipe, by display mode.

    The last line is the status line with the run's ref, once. `auto` prints the
    log whole when it is short, and the highlights when it is not.
    """
    ref = f"{source_name}:{result.run_id}"
    errors = result.summary.get("errors", 0)
    warned = result.summary.get("warnings", 0)
    head = f"{result.status} exit={result.exit_code} errors={errors} warnings={warned} ref={ref}"
    last = tool_last_line(result.log)

    if mode == "summary":
        return "".join(f"{line}\n" for line in ([last] if last else []) + [head])

    log = shortened_log(result.log)
    if mode == "auto" and _size(log) <= display_bytes():
        return f"{log}{head}\n"

    out: list[str] = []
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
    out += _details(result, listed[:limit], ref)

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
            out += [_clip(shorten_filler(line)) for line in tail]
    if last:
        out.append(last)
    if not listed and warned:
        out.append(f"{warned} warnings: blq warnings {ref}")
    if log_lines:
        out.append(f"{len(log_lines)} log lines: blq output {ref}")

    seen: set[str] = set()
    lines = []
    for line in out:
        if not line.strip() or line in seen:
            continue
        seen.add(line)
        lines.append(line)
    return "".join(f"{line}\n" for line in [*lines, head])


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
