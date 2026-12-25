# Changelog

## Unreleased

### Fixed — `blq run` list and `-R` (follow-ups of #78)

- The registered name in the `blq run` list is cut to one printable line like the command beside it.
- `blq run -R echo 'a b' /x` registers `echo 'a b' /x` (`shlex.join`); it registered `echo a b /x` before. One argument (`-R "make test"`) is kept as typed.

### Added — `blq run` says where the run went

- `blq run` and `blq exec` print one line on stderr: `route: slurm partition=P cpus=C mem=M`, or `route: local (reason)` (no routing policy file, directory outside the Slurm roots, command opted out, already inside a job, queue down). Before, a run outside the Slurm roots ran locally and said nothing. The line states the route the run took: when `srun` cannot reach the controller and blq runs the command locally, it prints `route: local (Slurm controller unreachable)`, after the run, and no `route: slurm` line. A Slurm run prints its line after the run too, and also when the run is interrupted. `blq run --no-capture` prints the line as well. The Slurm job id is not printed: `srun` does not hand it to blq.

### Changed — the first output of a failing run states the errors

- The `blq run` / `blq exec` failure report now starts with `N distinct errors, M failed tests (one cause can give several errors)`, then one line for each error (`error 1 (2 tests): ...`): its message, the failing tests under it (cut with `+K more`), and for a pytest setup error the fixture. About 2,000 bytes at most; the 12,000-byte cap, the full failure list and the single status line are unchanged. An agent no longer needs `blq errors` or a filtered re-run to count the errors. blq groups by error text, so it counts distinct errors, not root causes.

### Fixed — setup-error block of a test name in two files

- The report block of a pytest setup error showed the section of another test when two files had a test of the same name (pytest's `ERROR at setup of <name>` has no file). The n-th setup error with a name now gets the n-th section with that name; if the counts differ, no section is shown and the summary line is used.

### Fixed — `blq history` and `blq run` messages

- `blq history` no longer crashes (`TypeError: object of type 'float' has no len()`) when some runs have a git commit or branch and some have none; `blq history --json` leaves out the key of a missing value (it printed `NaN`, or `"NaT"` for `completed_at`, before). `format_history` itself takes NaN/NaT as missing.
- `blq run NAME` with an unknown name lists the registered commands (at most 10, one line of 60 characters each, then a count). `blq run` with no name lists them with one usage line, not the general help (exit 1 as before). With nothing registered it says so, and prints a `blq run -R ...` line only when the first word is a program on PATH.

### Fixed — less disk write

- Closing the store no longer rewrites it: new rows stay in the WAL (`blq.duckdb.wal`) and are folded in at 4 MB. `blq exec -- true` wrote 6.9 MB and now writes 32 KB. `blq clean --mode schema` and the MCP `clean` also remove the WAL.

### Fixed — a safe `.bird/` folder

- A new `.bird/` has mode 0700, whatever the umask, from `blq init`, the MCP auto-init and the first `blq sync`. The mode of an existing folder is not changed.
- A `.bird/` (or legacy `.lq/`) that the current user does not own is not used: the search goes on to the parent folders and one line on stderr names the folder. A link must point to a folder of the user, too. `blq init` and the MCP auto-init stop at such a folder. `-C` only changes the folder, so a foreign `.bird/` below it is ignored too. A path given to `LogStore(path)` is not checked. The generated record hooks leave early unless `.bird` is a folder that the user owns.
- `register.auto_init`, `mcp.auto_init` and `mcp.safe_mode` accept only a TOML boolean, and `mcp.timeout` only a whole number of 0 or more. **A wrong value now gives one warning and the safe value, not a guess:** `register.auto_init` and `mcp.auto_init` are off, `mcp.safe_mode` is on, `mcp.timeout` is 1800. Before, `auto_init = "false"` (a string) turned the feature on. A missing key keeps its default. The other settings of the file are kept.

### Fixed — faster write of events

- `BirdStore.write_events` stores all events of a run in one statement, not one `INSERT` for each. A run with 2,341 events takes 0.15 s, not 8 s, after the command ends. The stored rows are equal, and a bad event now writes none of them (#75).

### Fixed — failure counts when the command hides the tool

- `blq exec make test`, `sh ci.sh` and a command with two tools now count each pytest failure once: on `auto`, a log that holds `short test summary info` is read as pytest, and the rest of the log as before (#73).

### Changed — faster start

- `blq exec`, `blq run` and `blq --version` no longer import pandas; it loads only when a command uses data frames.

### Changed — short results on the command line

- **Breaking for scripts, piped `exec` and `run`:** `--display raw|highlights|summary|auto`
  sets what they print. The default, `auto`, is `raw` on a terminal. Through a
  pipe it prints the whole log when it is at most 4,000 bytes (after rule lines and the spaces before `[ NN%]` are shortened), else the highlights: counts, each
  failure with its detail lines, the tool's own last line and a line that names
  `blq output REF`. The last line is always the status line with the ref, once.
  There is no `RUN ref=...` line before a short run; a run that is still going
  after 2 seconds prints it, and a signal prints `KILLED exit=N ref=REF ...`.
  `BLQ_DISPLAY` and `run.display` in the user config set the default;
  `BLQ_DISPLAY_BYTES` sets the limit. `--raw` is `--display raw` and prints the
  command's own bytes; blq does not set `COLUMNS` then. `--summary` is
  `--display summary`. `--compact` is deprecated. A terminal, `--json`,
  `--markdown` and `--quiet` are unchanged. Regenerate hook and CI scripts
  (`blq hooks generate`, `blq ci generate`), so that they pass `--raw`.
- **Breaking for scripts, `query`, `events`, `errors`, `warnings` with `--json`
  or `--csv`:** they print short columns (ref, severity, file, line, column,
  test name, message) and stop at 16,000 bytes at a whole row. A script that
  needs every row and every field passes `--max-bytes 0`, plus `-s '*'` for
  `query` or `--all-fields` for `events`, `errors` and `warnings`
  (`-n N` sets the row count of the last three).
- The piped report lists every failure on one line, up to 12,000 bytes in all, with the pytest id and the raise location (`tests/t.py::test_a (lib.py:9): ValueError: ...`), then one whole failure block for each different cause. `--error-limit` has no default count there (an explicit one still caps the lines). `blq errors` shows a test-name column and no empty column. **Breaking for scripts:** `errors`, `events` and `warnings` with `--json` have no default row limit and no default byte cut of rows: a default call gives every row (only `environment`, `log_content` and `metadata` may go over 16,000 bytes). Rows are left out only with `-n` or `--max-bytes`; then stderr names the count and the exit code is 3.
- Every captured run keeps its log for `blq output`. The stored logs of all runs
  are limited to 200 MB by default, oldest first; runs and events stay and
  `blq output` says that the log is gone. Set `storage.max_log_mb` in the user
  config or in `.bird/config.toml` to change the limit, 0 for none.
  `blq clean prune --max-size MB` removes whole runs to keep all output under
  MB. `--keep-raw` still adds the plain file under `.bird/raw/`.
- `blq output` shows 50 lines and at most 8,000 bytes unless asked for more.
  `--head` and `--tail` limit the lines after `--grep`.
- A failed run in `highlights` shows the last 10 lines of the log and names
  `blq output REF`, unless an error already listed explains each of them.

### Changed — no init step

- CLI `blq exec` and `blq run -R`, and MCP `exec` and `register_command`, make
  a private `.bird/` when there is none: at the git toplevel in a repo, in the
  start folder outside git. In a repo, `.git/info/exclude` also lists it.
  `mcp.auto_init = false` still applies to MCP.
- No private workspace is made in the home folder, in `/`, in a bare repo or
  `.git` folder, in a folder that directly holds git repos, or in a folder that
  is not writable. Each is refused in one line. `blq init` still works where you
  run it.
- A private workspace is marked by a `.bird/.gitignore` that holds only `*`. One
  that sits above a repo's top level is not used from inside that repo. A
  workspace from `blq init` is used as before.
- `blq run` of a name that is not registered, `blq run --dry-run` and MCP `run`
  create nothing.
- A read before the first run (`status`, `commands`, `errors`, `warnings`,
  `events`, `history`, `output`, `query`, `info`, `last`, `event`, `context`,
  `inspect`, `report`, `sql`, `diff`, and MCP `diff`) returns an empty result and
  `no runs yet; run `blq exec <command>``. It creates nothing. `ci check` and
  MCP `ci_check` give the same line as an error, so that no data is not a pass.
- A refused MCP call (disabled tool, bad `cwd=`) logs one line, not a traceback.
- The MCP instructions no longer say to start with `status()` or `commands()`.

### Fixed — `diff` returns the real difference

- MCP `diff` returned all zeros for every pair of runs. It now matches errors
  on fingerprint, test name and file, so tests that fail with the same message
  stay separate.
- Each item in `new` and `fixed` is `{at, message}`. The result names the runs
  it compared.
- The run numbers are optional and accept refs such as `test:2`. An unknown run
  or a failed query is an error, not zeros.
- New CLI verb: `blq diff [A] [B]`.
- Each result carries the status and exit code of both runs.
- A run that is not finished, was stopped, or failed with no parsed errors gives
  an error, not "all fixed".
- The default baseline is the previous run of the same command and source name.
  Another one is never used in its place.
- When only some of several equal errors changed, one item gives the count and
  no line.

### Fixed

- `exec` and `run` count every failure of a long pytest log (#69). On `auto` they take
  the format from the command's tool when the command runs one tool (as `record` and MCP do); a format that finds no event, a
  build driver such as `make` and a command with two tools leave the log to `auto`. The stored `format_hint` names the format used.
- A byte that is not UTF-8 no longer kills `exec` and `run` (#70). The exit code is the
  command's own. `--display raw` writes the command's own bytes; the other modes show and store
  the text around the bad byte, which becomes U+FFFD.
- MCP `query` has a time limit (`mcp.query_timeout`, 30 s, 0 for none) and a
  memory limit (`mcp.query_memory_limit`, 1GB). At either limit, and for a
  result over 1,000,000 bytes, the call returns a one-line error, and the server
  stays up. A limit value that is not accepted gives the default and a warning.
  DuckDB does not spill to disk. On Linux the query process may also grow by at most twice the memory limit,
  which covers large values and large results. The CLI `sql`, `query` and
  `filter` commands have no limit.

## v2.0.2

### Changed — an agent's first MCP call works, reads do not write, nothing hangs

- MCP `exec`, `run` and `register_command` create a private `.bird/` at the git
  toplevel when there is none. It ignores itself, so no tracked file changes.
  The result says `workspace_created: true`. Outside a git repo the result is
  `error: "no_workspace"`. Turn this off with `blq config mcp.auto_init false`.
- A later `blq init` replaces the self-ignore with the tracked `.gitignore`
  pattern.
- MCP `run` and `exec` have a default timeout of 1800 s (`mcp.timeout`, 0 for
  none). A command's own timeout wins. A timed-out call reports `TIMEOUT`.
- MCP reads no longer rename `.lq/` to `.bird/`, and open the database
  read-only. `status` still opens read-write to mark orphaned runs, and skips
  that step while a parallel call is reading. A read that overlaps a write in
  the same server process shares the writer's handle (`query` is the
  exception, below).
- MCP `query` now refuses non-read statements on all connection paths. It runs
  in its own process, on a read-only and locked-down DuckDB engine. It has no
  access to other files, loads no extensions and takes no `SET`. While a write
  holds the database, `query` waits about 8 s and then asks you to try again.
- More database opens retry on lock contention.

## v2.0.1

### Fixed — a bare call is answered again, from the server's own directory (#59)

v2.0.0 refused any workspace call that named no `cwd=` and had no
`active_root`. The refusal was correct about the risk and wrong about how blq
is deployed.

`blq init` writes an `.mcp.json` that declares the server with no
`BLQ_ACTIVE_ROOT`. Measured on 2026-11-04, 69 project configs on one machine
were in that state. blq is also installed as an editable tool there, so v2.0.0
reached every session as soon as the checkout moved. Each session kept its
server and its tool list, and every tool call raised `no_root`. The symptom
was "blq is down", because nothing fails until the first call.

The resolution order now has its third step back:

1. the `cwd=` argument,
2. the session's `active_root`,
3. the server's own process cwd.

This does not reopen #55. The fault there was that the halves disagreed: the
read honoured `active_root` while the child process walked up from its own
directory. `run` and `exec` now pass the resolved root to the child, so step 3
runs the command and reads it back in the same place.

Step 3 writes one line to stderr, once per process, naming the directory it
used and how to name a workspace on purpose. It cannot travel in the return
value: every tool declares a TypedDict return and fastmcp drops keys the schema
does not name, which is why #55's refusal had to raise instead of returning an
error dict. The line reaches the MCP log, not the caller.

A `cwd=` or an `active_root` that is not a directory still raises `bad_root`.
No fallback can help an unexpanded `${CLAUDE_PROJECT_DIR}`, and silently
reading a different workspace is the behaviour this release is fixing.

## v2.0.0

### Fixed (breaking) — a run and the read of it now agree on the workspace (#55)

`config(active_root=...)` steered only the read tools. `_run_impl` and
`_exec_impl` passed no `cwd` to their child process, so `blq exec`/`blq run`
walked up from the *server's* directory to find `.bird/` and recorded the run
there, whatever root the caller had named. `_get_storage()` honoured
`active_root` and read a different workspace. A run went into one store and was
looked for in another.

Two more places resolved from the process cwd, and both matter once a call can
name its own workspace:

* `BlqConfig.find()` supplied the registered-command registry, so a prefix
  match on `exec(command=..., cwd=X)` would reroute through whatever the
  *server's* workspace had registered under that prefix and run that
  definition instead;
* the same lookup supplied `mcp.disabled_tools`, so a call aimed at project X
  ran under a policy file belonging to another project;
* `_clean_impl` walked up from `Path.cwd()` with its own loop. `clean` deletes
  directories, so a call aimed at one project could clear another's `.bird/`.

Every workspace tool now takes `cwd=`, and the resolution order is the same
everywhere with no third step:

1. the `cwd=` argument,
2. the session's `active_root`,
3. otherwise the call is refused.

**This breaks bare calls**, which is the point: a wrong-workspace answer
becomes a loud failure instead of a confident one. Pass `cwd=`, or set the root
once with `config(set={"active_root": "..."})`, or seed `BLQ_ACTIVE_ROOT` in the
launch environment. The retritis plugin seeds it from `${PWD}`.

The refusal **raises** rather than returning an error dict. Every tool declares
a TypedDict return and fastmcp coerces the value to that schema, so an error
dict arrived as `{"sources": None}` with its own keys dropped — a refusal
indistinguishable from an empty answer. Raising matches `_check_tool_enabled`,
which is already how this module refuses a call.

Ordering inside each tool is server-level policy, then argument validation,
then the root, then the workspace's own policy. The cached server-level set
(CLI flags, env, `safe_mode`) is still checked first, so a caller cannot point
`cwd=` at a permissive project to escape it.

`root` is a **required keyword-only** parameter on the 29 helpers that reach a
store or a config, so a missed call site is a `TypeError` and a mypy error
rather than a silent read of the server's workspace. mypy found all 19
`_get_storage()` sites that way. The MCP resources and prompts pass
`root=None` explicitly: a `blq://` URI cannot carry a workspace, so they keep
the cwd fallback on purpose.

Both sides of the store lookup now walk up through `BlqConfig`, so a `cwd=`
that names a subdirectory resolves to the same `.bird/` the child process
finds.

Verified: 12 new tests, measured red before the change. The decisive one is a
round trip — a run made through workspace X is read back through X, *and* the
server's own workspace is asserted to have gained no run, because a `pwd`
check passes while the two halves still disagree. Suite: 1373 passed before,
1385 after, with a failure set identical to the baseline's 11. mypy unchanged
at its 14 pre-existing errors; `ruff check` on `serve.py` clean.

### Fixed — 10 MCP tools were deleting keys they returned

fastmcp coerces a tool's value to its declared `outputSchema`, so a key the
impl returns but the TypedDict omits is **removed before the caller sees it**.
The TypedDicts added in #47 were incomplete, which made that silent data loss
rather than a loose type.

Measured 2026-11-03, by calling each impl and comparing its top-level keys
against its declared schema:

| tool | keys the caller never received |
|---|---|
| `inspect` | all 13 of the single-event shape — `message`, `severity`, `ref_file`, `ref_line`, `log_context`, … |
| `output` | `content` — the tool whose purpose is returning captured text returned none |
| `exec` | `cmd`, `duration_sec`, `output_stats`, `preview`, and `matched_command` on a reroute |
| `register_command` | `existing`, `command`, `format_detected` |
| `ci_check` | `has_new_errors` — the schema declared `has_errors`, which the impl does not return |
| `run` | `extension_data`, `output_tail` |

**This was the cause of all 11 of the suite's failing tests.** They assert on
keys like `result["existing"]` and `result["message"]`, which arrived deleted.
Completing the schemas took the suite from 11 failed / 1385 passed to **1400
passed**, with no change to any implementation.

Two of the types were wrong in the first attempt, and the schema caught both
loudly rather than silently: `recommendation` is a dict carrying
`message`/`suggested_call`/`reason`, not a string, and `log_context` is
nullable. Every single-event `inspect` field comes from
`_to_json_safe(event_data.get(...))`, so each one is now declared nullable.

`tests/test_output_schemas.py` gains the direction it was missing. Its existing
tests assert that a *declared* key is published; they cannot see a *returned*
key that is undeclared. Four new tests pin the keys that were lost, measured
red against the schemas as #47 left them.

### Fixed — mypy is clean

The 14 remaining errors were all one pattern: a tool declares a TypedDict while
its impl returns `dict[str, Any]`. Each now casts at the tool boundary, which
is honest only because the schemas above are complete — a cast onto an
incomplete TypedDict would have asserted a shape that drops data.

### Added — an optional Slurm route for `run` and `exec` (#58)

blq can now run a command as one Slurm job, with `srun`. The output still
streams to blq, so the run is captured and queryable in the same way as a local
run.

The route stays off until a policy file exists at `~/.config/blq/slurm.toml`.
A command takes the Slurm route only when its working directory is inside one of
the policy's `roots`. A bad value in the file produces a warning, and the
command uses the local route.

A command in `.bird/commands.toml` can set `slurm = false` to stay local, or a
`slurm` table to change its CPUs, memory and partition. `local_memory_max`
caps the memory of a command on the local route.

`srun` prints its task status line at any position in the merged output, and it
reorders the task's stdout and stderr. On the Slurm route the task merges the
two streams before the command runs, and blq moves the status line to the end of
the output, so a multi-line record stays whole for the parser.

See `docs/slurm.md`.

## v1.2.2

### Fixed — Suppress FastMCP banners on stdio transport

When starting the MCP server over stdio, FastMCP banner rendering is suppressed
(`show_banner=False`) so that stdout contains strictly valid JSON-RPC messages
without terminal box decorations. Also derives `__version__` from installed package
metadata.

## v1.2.1

### Fixed — 1.2.0 was broken on Python 3.10 and 3.11

The TypedDicts added in 1.2.0 were imported from `typing`. pydantic refuses to
build a schema from `typing.TypedDict` below 3.12 ("Please use
`typing_extensions.TypedDict` instead"), so importing `blq.serve` raised on
every supported Python under 3.12 — which is to say the MCP server did not
start at all there.

`requires-python` is `>=3.10`, so 1.2.0 should not have shipped. It passed
local checks because the development interpreter was 3.14; CI caught it on the
3.10 matrix entry, but the publish workflow triggers on release rather than on
a green CI run, so the package reached PyPI anyway.

Now imported from `typing_extensions` below 3.12, with the backport declared as
a conditional dependency. Verified against a real 3.11 interpreter: 1382 tests
pass, where 1.2.0 could not import.

**If you installed 1.2.0 on Python 3.10 or 3.11, upgrade.** On 3.12+ it was
unaffected.


## v1.2.0

### Added — MCP tools publish the names of the keys they return (#47)

fastmcp derives `outputSchema` from a tool's return annotation, so
`dict[str, Any]` published `{"type": "object", "additionalProperties": true}`
— an object with no key names. A programmatic caller had to guess them, and a
wrong guess produces a program that validates, runs, and answers incorrectly.
Measured across four local models driven through lackpy: **0/24 correct while
17/24 called the right tool**, with `len()` on `events`' dict returning its key
count rather than its event count.

14 tools now return TypedDicts whose keys come from the implementations' own
return statements. Declaring the shapes immediately caught three places where
the code did not match a reasonable reading of it:

- `output.streams` is a list of stream names, not a mapping
- `query.rows` is positional value lists paired with `columns`, not per-row objects
- `ci_generate.available` is the registered command names, not a boolean

No data is dropped — keys a TypedDict does not declare still reach the client
in `structuredContent`.

**One behavioural note for Python callers:** with an `outputSchema` present,
fastmcp's own client deserializes `.data` into a generated model rather than a
dict, so `result.data["key"]` no longer works. Read `structured_content`, which
is the JSON a real MCP client receives over the wire. Consumers speaking
JSON-RPC (Claude Code, lackpy, any stdio client) are unaffected and strictly
better off.


## v1.1.0

Three fixes with one theme: blq reported success while losing the thing it was
asked to capture. Schema moves 3.0.0 -> 3.1.0 and migrates automatically on the
next open; no user action, existing rows are preserved.

### Fixed — `import` and `capture` wrote data no query could read (#50)

`cmd_import` and `cmd_capture` called `write_run_parquet` unconditionally, while
`exec`/`run` branch on `config.use_bird`. BIRD is the default storage mode, so on
a default project an import produced a well-formed parquet under `.bird/logs/`
that the query layer — a view over the BIRD tables — never reads:

    $ blq import report.json --format pytest_json
    Imported 2 events (2 errors, 0 warnings)
    Saved to .bird/logs/date=.../source=import/001_report.parquet
    $ blq events
    (no data)

Success, a destination path, exit 0, a real file, and no observable effect. The
storage branch had been added to the exec path and never to these two. Both now
route through the configured backend; parquet mode is unchanged.

This mattered most for the richest source available: a `pytest_json` import
carries the whole failure block — assertion, source line, and the
`+ where None = normalize(...)` line naming the function under test — where a
default text capture of the same run carried seven characters.

### Fixed — captured children were told the terminal was 80 columns (#49)

Anything that formats for a terminal consults `COLUMNS` and falls back to 80
without a TTY, which is always true under a capturing runner. `pytest -q`
abbreviates its short-summary line on that basis, and blq parses that line, so
the stored message lost everything past roughly 80 columns minus the test name.
How diagnosable a failure was depended on how long someone had named the test:

| test name | message stored |
|---|---|
| 73 characters | 7 — `asse...` |
| 35 characters | 45 — nothing lost |

Captured children now receive `COLUMNS=200` unless the caller set one; an
explicit `COLUMNS=80` still truncates, which is the caller's choice. Applied in
`blq.ext.capture_env`, covering `LocalExecutor` (the path `exec`/`run` take) and
the two direct `Popen` sites, plus the sandbox profiler for consistency.

### Fixed — duck_hunt's `log_content` was received and discarded (#52)

duck_hunt returns the entire failure block in `log_content`. blq queries
`SELECT *` so it received the column, then dropped it at write time because the
event schema had no place for it — keeping only `log_line_start`/`log_line_end`,
pointers into a log not retained unless `--keep-raw` is set. Measured on one
assertion failure: **391 characters available, 16 persisted.**

`events.log_content` now exists in both backends, exposed through
`blq_load_events()`, capped at 32K with the truncation stated in the value
rather than applied silently.

The vestigial `raw_text` column was renamed rather than duplicated: nothing
wrote it, its only reader looked up a key duck_hunt does not emit, and
`docs/design/duck-hunt-v3-migration.md` already recorded `raw_text -> log_content`
as the intended migration. Old parquet files stay readable via
`union_by_name = true`. The MCP `event` tool now returns a populated
`log_content` where it previously returned an always-null `raw_text`.

### Migration

Schema 3.0.0 -> 3.1.0, handled by the existing self-heal on next open. Two
layers, following the `extension_data` precedent: a version-keyed migration that
drops dependent views before the `ALTER`, and a version-independent column
reconcile so a database whose version advanced without the `ALTER` landing is
still repaired. Verified against a database built from the shipped 3.0.0 schema
with prior data: version advances, existing rows survive with NULL, new rows
carry the block.


## v1.0.2

### Bug fixes
- **Self-heal DBs stuck without `extension_data`.** The 2.3->2.4 migration renamed `sandbox` -> `extension_data` via `RENAME COLUMN`, which DuckDB blocks when non-view dependencies (FKs/constraints) exist on `attempts`/`invocations` — even after dropping views. The rename failed silently but the schema version advanced anyway, leaving DBs permanently stuck without `extension_data` and crashing every `write_attempt` ("Table attempts does not have a column extension_data"). `_ensure_schema` now self-heals version-independently: it gates on a missing column, adds `extension_data` via `ADD COLUMN` (never blocked), copies any existing `sandbox` data across (wrapped as `{"sandbox": ...}`, no data loss), and re-applies the idempotent schema to recreate views. Healthy/fresh DBs stay a fast no-op. Repairs on next connect (the CLI heals on the next `blq run`; a running MCP server heals after restart).
