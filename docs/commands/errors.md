# Viewing Errors and Events

blq provides several commands for viewing and investigating errors, warnings, and specific events.

## errors - Show Recent Errors

`errors`, `warnings`, `events` and `query` show short columns and stop at 16,000
bytes, or at `--max-bytes N` (0 for no limit). A line says what was left out.
`blq event REF` and `blq query -s '*'` give the other fields.

Display recent errors from captured logs.

```bash
blq errors                    # Show last 10 errors
blq errors -n 20              # Show last 20 errors
blq errors -s build           # Filter by source name
blq errors --json             # Output as JSON
blq errors --compact          # Compact single-line format
```

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--source NAME` | `-s` | Filter by source name |
| `--limit N` | `-n` | Maximum results (default: 10) |
| `--compact` | `-c` | Compact single-line format |
| `--json` | `-j` | Output as JSON |

### Output Format

Default output shows detailed error information:

```
[1:3] src/main.c:42
  error: undefined reference to 'foo'

[1:5] src/utils.c:15
  error: implicit declaration of function 'bar'
```

Compact format (`--compact`):
```
1:3  src/main.c:42  undefined reference to 'foo'
1:5  src/utils.c:15  implicit declaration of function 'bar'
```

## warnings - Show Recent Warnings

Display recent warnings from captured logs.

```bash
blq warnings                  # Show last 10 warnings
blq warnings -n 20            # Show last 20 warnings
blq warnings -s test          # Filter by source
```

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--source NAME` | `-s` | Filter by source name |
| `--limit N` | `-n` | Maximum results (default: 10) |

## event - Show Event Details

Display detailed information about a specific event or all events from a run.

```bash
blq event 1:3                 # Show event 3 from run 1
blq event test:5              # Show ALL events from run test:5
blq event test:5:3            # Show event 3 from run test:5
blq event 1:3 --json          # Output as JSON
```

### Event References

Event references support multiple formats:

| Format | Example | Description |
|--------|---------|-------------|
| `run_id` | `5` | Run reference only |
| `run_id:event_id` | `5:3` | Event 3 from run 5 |
| `tag:run_id` | `test:5` | Run reference with tag |
| `tag:run_id:event_id` | `test:5:3` | Full reference with tag |

When given a run reference (no event_id), shows all events from that run:

```bash
$ blq event test:5
Source      Ref               Location              Sev      Message
----------  ----------------  --------------------  -------  -----------------
test        test:5:1          tests/test_foo.py:20  error    assertion failed
test        test:5:2          tests/test_bar.py:15  warning  deprecated call
```

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--json` | `-j` | Output as JSON |

### Output

For a single event:

```bash
$ blq event test:5:1
Event: test:5:1
  Source: test
  Severity: error
  File: tests/test_foo.py:20
  Message: assertion failed
  Fingerprint: abc123...
```

## context - Show Log Context

Display the raw log lines surrounding an event. Useful for understanding the full context of an error.

```bash
blq context 1:3               # Show 3 lines before/after
blq context 1:3 -n 10         # Show 10 lines before/after
```

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--lines N` | `-n` | Context lines before/after (default: 3) |

### Output

```bash
$ blq context 1:3 -n 2
  40: int main() {
  41:     int x = 10;
> 42:     foo(x);  // ERROR HERE
  43:     return 0;
  44: }
```

The `>` marker indicates the line containing the event.

## diff - Compare Two Runs

```bash
blq diff              # latest run against the previous run of the same command and name
blq diff 5            # run 5 against the run before it
blq diff test:4 test:5
```

```
fixed=1 new=1 unchanged=0
NEW tests/test_auth.py::test_login: AssertionError...
FIXED src/old.c:12: unused variable
```

## Workflow Example

A typical debugging workflow:

```bash
# 1. Run a build and see errors
blq run make
# Output shows: Errors: 3

# 2. List all errors
blq errors
# Shows error references like 1:3, 1:5, 1:8

# 3. Get details on specific error
blq event 1:3

# 4. See surrounding log context
blq context 1:3 -n 5

# 5. Get JSON for programmatic processing
blq errors --json | jq '.[] | select(.ref_file | contains("main"))'
```

`--json` gives every row of the run. A row is left out only when you give `-n` or
`--max-bytes`; then stderr says how many, and the exit code is 3 (the JSON stays valid).
Over 16,000 bytes, the wide columns (`environment`, `log_content`, `metadata`) go first.

## For AI Agents

When integrating with AI coding assistants:

```bash
# Get structured error data
blq run --json make

# Response includes event references:
# {
#   "errors": [
#     {"ref": "1:3", "ref_file": "src/main.c", ...}
#   ]
# }

# Agent can then drill down:
blq event 1:3 --json
blq context 1:3 --lines 10
```

This workflow allows AI agents to:
1. Capture build output with `blq run --json`
2. Identify error locations from the structured response
3. Get full context with `blq context` for informed fixes
