# Structured command runner

`run-command` is a transport for ad hoc project commands that do not yet
have a dedicated gate. It accepts environment changes and a literal argv
vector, starts the requested executable with `shell=False`, captures output,
enforces fixed resource bounds, and cleans up the command's process tree.

## Python runtime

The runner uses only the Python standard library. On macOS and Linux it
requires Python 3.10 or newer. The wrapper selects `python3` from `PATH`
after checking its version. Windows requires CPython 3.13 or newer so private
run directories are created with a Windows ACL. The PowerShell launcher
selects `EXEC_KIT_PYTHON` when set, or finds `python.exe` on `PATH`.
It deliberately ignores the project `.venv`: the supervisor must not depend on
mutable project dependencies or the project's chosen Python version.

The selected interpreter runs with `-I`, which ignores `PYTHON*` settings and
user site-packages. If the interpreter is missing or too old, the launcher exits with
status `126` and prints an actionable error. Its executable, version, and
isolated-mode state are recorded in `result.json`.

This interpreter runs only the supervisor. A Python executable passed after
`--`, such as `.venv/bin/python` below, is the child command and is selected
independently.

## Usage

```sh
run-command \
  --timeout-sec 900 \
  --env APP_ENV=test \
  --unset-env DEBUG \
  -- \
  .venv/bin/python -m unittest -q tests.test_acp_provider_process
```

The `--` delimiter is mandatory. Runner options must precede it. Every token
after it becomes one literal child argument; the runner does not parse those
tokens as shell syntax. On Windows, use a native `.exe` or `.com` command.
Invoke an interpreter explicitly for scripts. Windows arguments are quoted
using the Microsoft C runtime convention, and environment names are
case-insensitive.

The public options are intentionally small:

- `--timeout-sec SECONDS`: wall-clock timeout, default 60 seconds, maximum
  1800 seconds;
- `--output on-failure|stream`: terminal presentation policy;
- `--env NAME=VALUE`: set a child environment value; repeat as needed;
- `--unset-env NAME`: remove an inherited value; repeat as needed.

Examples:

```sh
# One Maven test, using all runner defaults.
run-command -- mvn -Dtest=UserServiceTest#createsUser test

# One Python test with an explicit two-minute timeout.
run-command --timeout-sec 120 -- python3 -m unittest -v tests.test_user.UserTests.test_create
```

The child always uses the directory from which the runner was invoked. The
runner inherits its complete environment, then applies `--env` and
`--unset-env`. Environment values are not included in diagnostics or the
manifest; only explicitly changed names are recorded.

The runner does not impose its own argv count, argv byte, environment count,
or environment byte limits. Literal arguments and environment values may
contain tabs and newlines. NUL is rejected because process arguments and
environment entries cannot contain it; operating-system execution limits still
apply.

## Output and artifacts

Each invocation creates a private directory with a short random run ID.

```text
/tmp/rc-<uid>/<run-id>/          macOS / Linux
%TEMP%\exec-kit-<run-id>\       Windows
```

The directory contains:

- `stdout.log`: captured child stdout;
- `stderr.log`: captured child stderr;
- `result.json`: normalized argv, limits, outcome, output hashes, signal, and
  cleanup evidence.

Runner lifecycle status is written to stdout: the artifact directory at start,
the 10-second heartbeat in `on-failure` mode, a cleanup summary when containment
is needed, and the final result summary. The final line does not repeat the
artifact path; an agent can retain it from the start line to locate the logs
while the command is running or after it exits.

Logs are retained after every run. `--output` only changes terminal output:

- `on-failure` (default): start and final status, a heartbeat every 10 seconds,
  and bounded tails of non-empty logs after failure;
- `stream`: start and final status around live child stdout/stderr, without a
  heartbeat or a repeated failure tail.

In `stream` mode, child stdout and stderr retain their respective terminal
streams. Runner status and diagnostics use stdout. Exact child output always
remains in the artifact files, so automation should consume the paths from the
start line or `result.json` rather than parse mixed stream output.

Failure tails are capped at the last 100 lines and 32 KiB per stream. Combined
captured stdout/stderr is limited to 64 MiB. The output limits, 10-second
heartbeat, and platform-specific cleanup timing are fixed per invocation.

## Process containment

On macOS and Linux, the child starts in a new POSIX session. Timeout, an external signal received
by the runner, output overflow, stream failure, or a leaked same-process-group
descendant triggers cleanup of the entire process group. Cleanup uses one
absolute deadline: `SIGTERM` has a 2-second grace period and `SIGKILL` has a
0.5-second settle period. The runner uses bounded waits.

Before sending a signal, the runner makes a best-effort process-group snapshot
with a fixed 0.5-second limit. It records PID, PPID, PGID, state, elapsed time,
and the complete command line for each detected member. Snapshot failure is
recorded but never prevents signal delivery or determines whether cleanup
succeeded. If cleanup is incomplete, the runner attempts one additional
snapshot of the remaining members.

`result.json` keeps the original trigger in `terminationReason` and records the
details under `cleanup`: `trigger`, `detectedAt`, `detectedMembers`,
`snapshotError`, `termSent`, `killSent`, `durationSec`, `complete`,
`processGroupExists`, `remainingMembers`, and `remainingSnapshotError`.
Secondary stream failures are recorded in `secondaryFailures`. A cleanup
failure therefore does not replace `timeout` or `interrupted` with a less useful
generic reason.

The terminal receives one compact summary without command lines:

```text
[run-command] cleanup: reason=process_leak pgid=12345 members=2 signals=TERM,KILL complete=true duration=2.14s
```

On Windows, the child is assigned to a Job Object during process creation.
The job also contains the child's descendants. If the host does not allow a
nested job, startup fails with status `126`. Timeout, interruption, excess
output and leftover processes trigger `TerminateJobObject` with a 0.5-second
settle period. There is no POSIX signal grace period on this path. Abruptly
ending the Python supervisor closes the job handle and terminates the job.
Automation that needs to control the supervisor PID should invoke Python
directly, since the PowerShell launcher is a separate process.

Windows cleanup reports `backend: windows_job`. `detectedMembers` and
`remainingMembers` contain PIDs. The compatibility fields `processGroupId`
and `processGroupExists` contain the root PID and whether the job is still
active, respectively. `killSent` records a successful call to
`TerminateJobObject`. The Windows terminal status uses `jobRootPid` and
`actions`.

Exit codes reserved by the runner are:

- `2`: request validation failed;
- `124`: command timeout when cleanup completed;
- `125`: containment, output-limit, stream, artifact, or cleanup failure;
- `126`: executable or artifact setup failed;
- `128 + signal`: runner interruption delivered to Python when cleanup completed.

Normal child exit codes are returned unchanged. On POSIX, a child terminated
by a signal is normalized to `128 + signal`.

## Errors

`run-command --help` prints the reference and exits with status `0`. An
invalid request exits with status `2`, creates no run artifact, and prints
compact guidance:

```text
run-command: error [missing_delimiter]: the command must follow the `--` delimiter
run-command: usage: run-command [OPTIONS] -- COMMAND [ARG ...]
run-command: fix: use `run-command [OPTIONS] -- COMMAND [ARG ...]`
run-command: help: run-command --help
```

Expected filesystem and artifact failures also use stable bracketed codes and
actionable guidance without a Python traceback. If a run directory and initial
manifest already exist, the runner writes the final failure there whenever the
filesystem still permits it.

Long runner options must be written in full. Abbreviations such as `--time` or
`--out` are rejected so future option additions cannot reinterpret an existing
invocation.

The runner never guesses, rewrites, or automatically retries a command.

## Approval boundary

This runner normalizes execution and provides containment; it is not an
authorization boundary. Approval logic must inspect the normalized executable,
arguments, environment changes, and cwd. Do not approve every invocation only
because it starts with `run-command`.

The runner intentionally does not apply incomplete command-specific
heuristics. For example, `python -c ...`, an explicitly requested shell
executable, and arguments containing `&&` or `$()` are transported literally.
Whether those commands are allowed belongs to the approval or gate layer.
Literal shell-looking arguments do not execute unless the selected executable
interprets them.

Prefer a dedicated `run-gate` preset for repeated workflows. A shell or inline
code command should remain an explicitly justified approval exception.
