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
#: A failure report is cut at this many bytes, whatever the number of failures.
#: The failure lines get LINE_BYTES of it; the blocks get what is left.
REPORT_BYTES = 12_000
LINE_BYTES = 7_000
#: The list of distinct errors, with the tests under each, at the top of the report.
CAUSE_BYTES = 2_000
#: A first block is never cut below this size, so one cause is always whole when it can be.
BLOCK_FLOOR = 3_000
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


_PYTEST_ID = re.compile(r"^(?:FAILED|ERROR) (.+?)(?: - |$)")
_PADDING = re.compile(r"^(?:_ )+_$")


def _pytest_ids(log_lines: Sequence[str]) -> list[str]:
    """The ids that pytest prints in its `FAILED path::test - message` lines, in order."""
    found = (_PYTEST_ID.match(line) for line in log_lines)
    return [m.group(1).strip() for m in found if m]


def _is_test(test_name: str, test_id: str) -> bool:
    """Whether a pytest id (`dir/file.py::Class::test[p]`) names this event's test."""
    tail = test_id.split("::", 1)[-1]
    names = {tail, tail.replace("::", "."), tail.split("::")[-1]}
    return test_name in names or test_name.split("[")[0] in {n.split("[")[0] for n in names}


def _test_ids(events: Sequence[EventSummary], log_lines: Sequence[str]) -> dict[int, str]:
    """The pytest id of each event that has one: index in `events` to id.

    The FAILED lines come in the order of the failures, so each event takes the next id
    that fits its test name. An event with no fitting id gets none: its test name stands alone.
    """
    ids = _pytest_ids(log_lines)
    found: dict[int, str] = {}
    at = 0
    for index, event in enumerate(events):
        if not event.test_name:
            continue
        for later in range(at, len(ids)):
            if _is_test(event.test_name, ids[later]):
                found[index] = ids[later]
                at = later + 1
                break
    return found


def _same_file(a: str, b: str) -> bool:
    a, b = a.removeprefix("./"), b.removeprefix("./")
    return a == b or a.endswith("/" + b) or b.endswith("/" + a)


def _event_line(event: EventSummary, test_id: str | None = None) -> str:
    """One line: the test id, the raise location when it is another file, and the message.

    A test with no pytest id is named by its test name alone: a file and a test name that
    do not belong together are never joined.
    """
    separator = ": "
    if event.test_name:
        place = test_id or event.test_name
        home = place.split("::", 1)[0] if "::" in place else ""
        if event.ref_file and not (home and _same_file(home, event.ref_file)):
            line = f":{event.ref_line}" if event.ref_line else ""
            place += f" ({event.ref_file}{line})"
        else:
            separator = " - "  # as pytest does: an id that ends with `:` cannot be run
    else:
        place = event.location() if event.ref_file else ""
    message = _first_line(event.message)
    return f"{place}{separator}{message}" if place else message


def _cause(event: EventSummary, test_id: str | None) -> tuple[str | None, int | None, str]:
    """What makes two failures one cause: the same raise place and the same first message line.

    The raise place is the file and line; when the failure is raised in the test's own file
    (an `assert`), only the file counts, as each test has its own line there.
    Digits in the message are read as one `N`, so `value 3 mismatch` and `value 4 mismatch`
    are one cause: 60 near-copies of one block would fill the report. Words and quoted values
    still differ, so `'x'` and `'y'` are two causes: when in doubt, two causes stay two.
    """
    home = test_id.split("::", 1)[0] if test_id and "::" in test_id else ""
    own = bool(home and event.ref_file and _same_file(home, event.ref_file))
    line = None if own else event.ref_line
    return (event.ref_file, line, re.sub(r"\d+", "N", _first_line(event.message)))


_SECTION = re.compile(r"^_+ ERROR (?:at|during) (?:setup|teardown) of (.+?) _+$")
_SECTION_END = re.compile(r"^(?:_{3,}|={3,}) ")


def _short_name(name: str) -> str:
    return name.split("::")[-1].split(".")[-1]


def _is_setup_error(log_lines: Sequence[str], event: EventSummary) -> bool:
    """True if the event's one summary line is an `ERROR ...` line (a setup error)."""
    start, end = event.log_line_start, event.log_line_end
    if not event.test_name or not start or not end:
        return False
    rows = [line.rstrip() for line in log_lines[max(start - 1, 0) : end]]
    return all(row.startswith("ERROR ") or not row for row in rows)


def _setup_section(
    log_lines: Sequence[str], events: Sequence[EventSummary], event: EventSummary
) -> list[str]:
    """The lines of pytest's `_ ERROR at setup of <test> _` section for this event, or none.

    The header has no file, so a test name can match sections of several tests. The n-th setup
    error with a name gets the n-th section with that name. If the counts differ, no section
    is shown: it could be another test's.
    """
    name = _short_name(event.test_name or "")
    same = [e for e in events if e.test_name and _short_name(e.test_name) == name]
    same = [e for e in same if _is_setup_error(log_lines, e)]
    starts = [
        index
        for index, line in enumerate(log_lines)
        if (found := _SECTION.match(line.rstrip())) and _short_name(found.group(1)) == name
    ]
    if len(starts) != len(same):
        return []
    index = starts[next(n for n, e in enumerate(same) if e is event)]
    end = index + 1
    while end < len(log_lines) and not _SECTION_END.match(log_lines[end]):
        end += 1
    return [row.rstrip() for row in log_lines[index:end]]


_FIXTURE_NAME = re.compile(r"<FixtureDef argname='(\w+)'|fixture '(\w+)' not found")
_DEF = re.compile(r"^\s*def (\w+)\(")


def _fixture(log_lines: Sequence[str], events: Sequence[EventSummary], event: EventSummary) -> str:
    """The fixture of a setup error: the name pytest prints (`FixtureDef argname=`, or `fixture
    'x' not found`), else the last `def` of the section (the innermost frame, below plugin frames).
    """
    if not _is_setup_error(log_lines, event):
        return ""
    rows = _setup_section(log_lines, events, event)
    for row in rows:
        found = _FIXTURE_NAME.search(row)
        if found:
            return found.group(1) or found.group(2)
    defs = [m.group(1) for row in rows if (m := _DEF.match(row))]
    return defs[-1] if defs else ""


def _groups(
    events: Sequence[EventSummary], ids: Mapping[int, str]
) -> dict[tuple[str | None, int | None, str], list[int]]:
    """Failed tests by cause, in order of first appearance."""
    groups: dict[tuple[str | None, int | None, str], list[int]] = {}
    for index, event in enumerate(events):
        if event.test_name and event.log_line_start and event.log_line_end:
            groups.setdefault(_cause(event, ids.get(index)), []).append(index)
    return groups


def _causes(
    log_lines: Sequence[str], events: Sequence[EventSummary], ids: Mapping[int, str]
) -> list[str]:
    """The count of distinct errors, then one line per error: its tests and, for setup, its fixture.

    Errors are grouped by their text, so one cause can give several errors.
    At most about CAUSE_BYTES in all; a cut list of tests ends with the number left out.
    """
    groups = _groups(events, ids)
    if not groups:
        return []
    total = sum(len(m) for m in groups.values())
    if len(groups) == 1:
        out = [f"1 distinct error, {total} failed tests"]
    else:
        out = [
            f"{len(groups)} distinct errors, {total} failed tests "
            "(one cause can give several errors)"
        ]
    per_cause = max(CAUSE_BYTES // len(groups), 160)
    used = 0
    for number, members in enumerate(groups.values(), 1):
        if used >= CAUSE_BYTES:
            out.append(f"+{len(groups) - number + 1} more errors: blq errors")
            break
        count = len(members)
        fixtures: list[str] = []
        for i in members:
            name = _fixture(log_lines, events, events[i])
            if name and name not in fixtures:
                fixtures.append(name)
        head = f"error {number} ({count} test{'s' if count > 1 else ''}): "
        head += _clip(_first_line(events[members[0]].message), 80)
        if fixtures:
            head += f" [fixture {', '.join(fixtures[:3])}{', ...' if len(fixtures) > 3 else ''}]"
        names: list[str] = []
        size = _size(head) + 2
        for i in members:
            name = ids.get(i) or events[i].test_name or ""
            if size + _size(name) + 2 > per_cause and names:
                break
            names.append(name)
            size += _size(name) + 2
        line = f"{head}: {', '.join(names)}"
        if len(names) < count:
            line += f", +{count - len(names)} more"
        out.append(line)
        used += _size(line) + 1
    return out


def _block(
    log_lines: Sequence[str], events: Sequence[EventSummary], event: EventSummary
) -> list[str]:
    """The log lines of one failure, as the tool printed them (padding rows shortened)."""
    start, end = event.log_line_start, event.log_line_end
    if not start or not end:
        return []
    rows = [line.rstrip() for line in log_lines[max(start - 1, 0) : end]]
    if _is_setup_error(log_lines, event):
        # A setup error: the parser gives the one summary line; the failure is in the
        # pytest section `ERROR at setup of <test>` (conftest source, fixture values)
        rows = _setup_section(log_lines, events, event) or rows
    while rows and not rows[-1]:
        rows.pop()
    return [
        line[:FILLER_COLUMNS] if _PADDING.match(line) else shorten_filler(line) for line in rows
    ]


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


def _blocks(
    log_lines: Sequence[str],
    events: Sequence[EventSummary],
    ids: Mapping[int, str],
    ref: str,
    room: int,
) -> list[str]:
    """One whole failure block for each different cause, as far as `room` bytes allow.

    A block is the failure as the tool printed it (source lines, fixture values, `E` lines),
    under a header with the test id and the number of failures with that cause. The first
    block is always shown, cut at max(room, BLOCK_FLOOR) bytes if it is longer than that.
    """
    groups = _groups(events, ids)
    out: list[str] = []
    used = 0
    shown = 0
    for members in groups.values():
        first = events[members[0]]
        rows = _block(log_lines, events, first)
        if not rows:
            continue
        count = len(members)
        who = ids.get(members[0]) or first.test_name
        chunk = [f"--- {count} failure{'s' if count > 1 else ''} with this cause, first: {who}"]
        chunk += rows
        size = sum(_size(line) + 1 for line in chunk)
        if used + size > room:
            if shown:
                break
            kept: list[str] = []
            for line in chunk:
                if sum(_size(k) + 1 for k in kept) + _size(line) + 1 > max(room, BLOCK_FLOOR):
                    break
                kept.append(line)
            span = f"{first.log_line_start}-{first.log_line_end}"
            chunk = [*kept, f"cut: blq output {ref} --lines {span} --max-bytes 0"]
            size = sum(_size(line) + 1 for line in chunk)
        out += chunk
        used += size
        shown += 1
    if shown:
        if shown < len(groups):
            out.append(f"+{len(groups) - shown} more causes, each with a block of its own")
        out.append(
            f"block of another test: blq event {ref}:N (N from blq errors {ref}), "
            f"then blq output {ref} --lines A-B (its Log lines)"
        )
    return out


def run_report(
    result: RunResult,
    source_name: str,
    limit: int | None,
    warnings: bool = False,
    mode: str = "auto",
) -> str:
    """What `blq exec` and `blq run` print through a pipe, by display mode.

    The last line is the status line with the run's ref, once. `auto` prints the
    log whole when it is short, and the highlights when it is not.

    The highlights list every failure on one line, up to LINE_BYTES (or `limit` lines when
    one is set), then one whole block for each different cause, up to REPORT_BYTES in all.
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

    log_lines = result.log.splitlines()
    listed: list[EventSummary] = list(result.errors)
    if warnings:
        listed += result.warnings
    ids = _test_ids(listed, log_lines)

    out: list[str] = _causes(log_lines, listed, ids)
    test_files = Counter(ids[i].split("::", 1)[0] for i in ids if "::" in ids[i])
    if test_files:
        # pytest: the file counted is the test file; the raise files follow
        out += [f"{name}: {count} failed tests" for name, count in test_files.most_common(40)]
        raised = Counter(e.ref_file for e in result.errors if e.test_name and e.ref_file)
        out += [f"raised in {name}: {count}" for name, count in raised.most_common(40)]
        elsewhere = Counter(e.ref_file for e in result.errors if e.ref_file and not e.test_name)
        out += [f"{name}: {count}" for name, count in elsewhere.most_common(40)]
    else:
        files = Counter(e.ref_file for e in result.errors if e.ref_file)
        out += [f"{name}: {count}" for name, count in files.most_common(40)]

    shown = 0
    used = 0
    for index, event in enumerate(listed):
        line = _event_line(event, ids.get(index))
        if limit is not None and shown >= limit:
            break
        if limit is None and used + _size(line) + 1 > LINE_BYTES:
            break
        out.append(line)
        used += _size(line) + 1
        shown += 1
    if shown < len(listed):
        verb = "events" if len(listed) > len(result.errors) else "errors"
        total = errors + warned if verb == "events" else errors
        more = " --max-bytes 0" if limit is None else ""
        out.append(f"+{len(listed) - shown} more: blq {verb} {ref} -n {total}{more}")
    # `E` lines of events that are not tests (a test has its whole block below)
    out += _details(result, [e for e in listed[:shown] if not e.test_name], ref)

    repeated = Counter(_first_line(e.message) for e in result.errors)
    out += [f"{count}x {message}" for message, count in repeated.most_common(5) if count > 1]

    failed = result.exit_code != 0
    if failed:
        # What the parser did not list can hold the cause: show the end of the log,
        # unless each of those lines is an error already listed.
        tail = [line.rstrip() for line in log_lines[-TAIL_LINES:]]
        messages = [m for m in (_first_line(e.message) for e in listed) if m]
        known = set(ids.values())

        def covered(line: str) -> bool:
            if line.startswith(("FAILED ", "ERROR ")):
                return any(line[line.index(" ") + 1 :].startswith(i) for i in known)
            return any(m in line for m in messages)

        if not all(covered(line) for line in tail):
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

    room = REPORT_BYTES - sum(_size(line) + 1 for line in [*lines, head])
    blocks = _blocks(log_lines, listed, ids, ref, room)
    report = "".join(f"{line}\n" for line in [*lines, *blocks, head])
    whole = f"{log}{head}\n"
    if mode == "auto" and _size(report) > _size(whole):
        return whole  # a report longer than the log it reports on helps nobody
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
