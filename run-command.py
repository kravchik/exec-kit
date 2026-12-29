#!/usr/bin/env python3
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from typing import BinaryIO, Mapping, Sequence


TEMP_LOGS_ROOT = Path("/tmp") / f"rc-{os.getuid()}"

DEFAULT_TIMEOUT_SEC = 60.0
MAX_TIMEOUT_SEC = 1800.0
TERMINATION_GRACE_SEC = 2.0
KILL_SETTLE_SEC = 0.5
PROCESS_GROUP_SETTLE_SEC = 0.25
PROCESS_SNAPSHOT_TIMEOUT_SEC = 0.5
HEARTBEAT_SEC = 10.0
DEFAULT_OUTPUT_MODE = "on-failure"
OUTPUT_MODES = ("on-failure", "stream")
FAILURE_TAIL_LINES = 100
FAILURE_TAIL_BYTES = 32 * 1024

OUTPUT_LIMIT_BYTES = 64 * 1024 * 1024

TIMEOUT_EXIT_CODE = 124
CONTAINMENT_EXIT_CODE = 125
START_FAILURE_EXIT_CODE = 126
VALIDATION_EXIT_CODE = 2
COMMAND_USAGE = "run-command [OPTIONS] -- COMMAND [ARG ...]"
HELP_COMMAND = "run-command --help"

ENV_NAME_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


class ValidationError(ValueError):
    def __init__(
        self,
        message: str,
        *,
        code: str = "invalid_request",
        fix: str = "correct the request and retry",
    ) -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix


class OperationalError(RuntimeError):
    def __init__(
        self,
        message: str,
        *,
        code: str,
        fix: str,
        exit_code: int = CONTAINMENT_EXIT_CODE,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.fix = fix
        self.exit_code = exit_code


class RunCommandArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        if "--timeout-sec" in message:
            raise ValidationError(
                f"timeout must be greater than 0 and at most {MAX_TIMEOUT_SEC:g}",
                code="invalid_timeout",
                fix="use a bounded value, for example `--timeout-sec 900`",
            )
        if "--output" in message:
            raise ValidationError(
                "output mode must be on-failure or stream",
                code="invalid_output_mode",
                fix="use `--output on-failure` or `--output stream`",
            )
        if "unrecognized arguments" in message:
            raise ValidationError(
                "one or more runner options are not recognized",
                code="unknown_option",
                fix="check option names and keep all runner options before `--`",
            )
        if "--env" in message:
            raise ValidationError(
                "an environment option is incomplete",
                code="invalid_environment",
                fix="use `--env NAME=VALUE` or `--unset-env NAME`",
            )
        raise ValidationError(
            "runner options are invalid",
            code="invalid_options",
            fix="check option names and values before `--`",
        )


@dataclass(frozen=True)
class RunRequest:
    command: tuple[str, ...]
    cwd: Path
    environment: dict[str, str]
    environment_set_names: tuple[str, ...]
    environment_unset_names: tuple[str, ...]
    timeout_sec: float
    output_mode: str


@dataclass
class StreamStats:
    observed_bytes: int = 0
    logged_bytes: int = 0
    sha256: str = ""


@dataclass
class CleanupReport:
    trigger: str
    process_group_id: int
    detected_at: str
    detected_members: list[dict[str, object]]
    snapshot_error: str | None
    term_sent: bool
    kill_sent: bool
    duration_sec: float
    complete: bool
    process_group_exists: bool
    remaining_members: list[dict[str, object]]
    remaining_snapshot_error: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "attempted": True,
            "trigger": self.trigger,
            "processGroupId": self.process_group_id,
            "detectedAt": self.detected_at,
            "detectedMembers": self.detected_members,
            "snapshotError": self.snapshot_error,
            "termSent": self.term_sent,
            "killSent": self.kill_sent,
            "durationSec": self.duration_sec,
            "complete": self.complete,
            "processGroupExists": self.process_group_exists,
            "remainingMembers": self.remaining_members,
            "remainingSnapshotError": self.remaining_snapshot_error,
        }


class OutputBudget:
    def __init__(self, limit: int) -> None:
        self._remaining = limit
        self._lock = threading.Lock()
        self.exceeded = threading.Event()

    def claim(self, size: int) -> int:
        with self._lock:
            accepted = min(size, self._remaining)
            self._remaining -= accepted
            if accepted < size:
                self.exceeded.set()
            return accepted


class SignalCapture:
    def __init__(self) -> None:
        self.received_signal = 0
        self._previous_handlers: dict[int, object] = {}

    def _handle(self, signum: int, _frame: object) -> None:
        self.received_signal = signum

    def __enter__(self) -> SignalCapture:
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            self._previous_handlers[signum] = signal.getsignal(signum)
            signal.signal(signum, self._handle)
        return self

    def __exit__(
        self,
        _exc_type: object,
        _exc_value: object,
        _traceback: object,
    ) -> None:
        for signum, previous in self._previous_handlers.items():
            signal.signal(signum, previous)


class StreamTee:
    def __init__(
        self,
        source: BinaryIO,
        destination: BinaryIO | None,
        log: BinaryIO,
        budget: OutputBudget,
        name: str,
    ) -> None:
        self._source = source
        self._destination: BinaryIO | None = destination
        self._log = log
        self._budget = budget
        self._digest = hashlib.sha256()
        self._errors: list[str] = []
        self._destination_ends_with_newline = True
        self.failed = threading.Event()
        self.stats = StreamStats()
        self.thread = threading.Thread(
            target=self._run,
            name=f"run-command-{name}",
            daemon=True,
        )

    @property
    def errors(self) -> tuple[str, ...]:
        return tuple(self._errors)

    def _run(self) -> None:
        try:
            while True:
                chunk = self._source.read(64 * 1024)
                if not chunk:
                    break
                self.stats.observed_bytes += len(chunk)
                accepted = self._budget.claim(len(chunk))
                if accepted:
                    data = chunk[:accepted]
                    self._log.write(data)
                    self._log.flush()
                    self._digest.update(data)
                    self.stats.logged_bytes += accepted
                    if self._destination is not None:
                        try:
                            self._destination.write(data)
                            self._destination.flush()
                            self._destination_ends_with_newline = data.endswith(b"\n")
                        except (BrokenPipeError, OSError):
                            self._destination = None
        except Exception as exc:
            self._errors.append(str(exc))
            self.failed.set()
        finally:
            self.stats.sha256 = self._digest.hexdigest()

    def finish_destination_line(self) -> None:
        if self._destination is None or self._destination_ends_with_newline:
            return
        try:
            self._destination.write(b"\n")
            self._destination.flush()
            self._destination_ends_with_newline = True
        except (BrokenPipeError, OSError):
            self._destination = None


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def _contains_nul(value: str) -> bool:
    return "\0" in value


def _parse_positive_float(value: str, *, name: str, maximum: float) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"{name} must be a number") from exc
    if not 0 < parsed <= maximum:
        raise argparse.ArgumentTypeError(
            f"{name} must be greater than 0 and at most {maximum:g}"
        )
    return parsed


def _parser() -> RunCommandArgumentParser:
    parser = RunCommandArgumentParser(
        prog="run-command",
        usage="%(prog)s [OPTIONS] -- COMMAND [ARG ...]",
        allow_abbrev=False,
        formatter_class=argparse.RawTextHelpFormatter,
        description=(
            "Run one literal argv command without a shell, capture its output, "
            "report bounded progress, and clean up its process group."
        ),
        epilog=(
            "output modes:\n"
            "  on-failure  status, 10-second heartbeat, and failure tails "
            "(default)\n"
            "  stream      live child output and status, without heartbeat "
            "or failure tails\n\n"
            "artifacts:\n"
            "  directory   /tmp/rc-<uid>/<run-id>/\n"
            "  files       stdout.log, stderr.log, result.json\n\n"
            "runner status:\n"
            "  stdout      artifact directory at start, heartbeat every 10 "
            "seconds in\n"
            "              on-failure mode, cleanup summary when needed, "
            "and final result\n\n"
            "The -- delimiter is mandatory.\n\n"
            "examples:\n"
            "  Maven, one test:\n"
            "    run-command -- mvn "
            "-Dtest=UserServiceTest#createsUser test\n"
            "  Python, with an explicit timeout:\n"
            "    run-command --timeout-sec 120 -- python3 -m unittest -v "
            "tests.test_user.UserTests.test_create"
        ),
    )
    parser.add_argument(
        "--env",
        action="append",
        default=[],
        metavar="NAME=VALUE",
        help=(
            "set a child environment variable; repeat as needed "
            "(default: no overrides)"
        ),
    )
    parser.add_argument(
        "--unset-env",
        action="append",
        default=[],
        metavar="NAME",
        help=(
            "remove an inherited environment variable; repeat as needed "
            "(default: remove none)"
        ),
    )
    parser.add_argument(
        "--timeout-sec",
        default=DEFAULT_TIMEOUT_SEC,
        metavar="SECONDS",
        type=lambda value: _parse_positive_float(
            value, name="timeout", maximum=MAX_TIMEOUT_SEC
        ),
        help=(
            f"positive wall-clock timeout in seconds; maximum {MAX_TIMEOUT_SEC:g} "
            f"(default: {DEFAULT_TIMEOUT_SEC:g})"
        ),
    )
    parser.add_argument(
        "--output",
        choices=OUTPUT_MODES,
        default=DEFAULT_OUTPUT_MODE,
        metavar="MODE",
        help="terminal output mode; see values below (default: on-failure)",
    )
    return parser


def _split_cli(argv: Sequence[str]) -> tuple[list[str], list[str]]:
    if not argv:
        raise ValidationError(
            "a command is required",
            code="missing_command",
            fix=f"use `{COMMAND_USAGE}`, for example `run-command -- true`",
        )
    try:
        delimiter = argv.index("--")
    except ValueError as exc:
        raise ValidationError(
            "the command must follow the `--` delimiter",
            code="missing_delimiter",
            fix=f"use `{COMMAND_USAGE}`",
        ) from exc
    options = list(argv[:delimiter])
    command = list(argv[delimiter + 1 :])
    if not command:
        raise ValidationError(
            "a command is required after `--`",
            code="missing_command",
            fix="append an executable and its literal arguments after `--`",
        )
    return options, command


def _ensure_private_directory(path: Path, *, label: str) -> None:
    try:
        path.mkdir(mode=0o700)
        return
    except FileExistsError:
        pass
    except OSError as exc:
        raise OperationalError(
            f"{label} could not be created",
            code="artifact_directory_unavailable",
            fix="check temporary-directory permissions and available disk space",
            exit_code=START_FAILURE_EXIT_CODE,
        ) from exc
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise OperationalError(
            f"{label} could not be inspected",
            code="artifact_directory_unavailable",
            fix="remove the conflicting temporary path and retry",
            exit_code=START_FAILURE_EXIT_CODE,
        ) from exc
    if (
        stat.S_ISLNK(metadata.st_mode)
        or not stat.S_ISDIR(metadata.st_mode)
        or metadata.st_uid != os.getuid()
    ):
        raise OperationalError(
            f"{label} is not a private user-owned directory",
            code="artifact_directory_unavailable",
            fix="remove the conflicting temporary path and retry",
            exit_code=START_FAILURE_EXIT_CODE,
        )
    if stat.S_IMODE(metadata.st_mode) & 0o077:
        try:
            path.chmod(0o700)
        except OSError as exc:
            raise OperationalError(
                f"{label} permissions could not be restricted",
                code="artifact_directory_unavailable",
                fix="make the temporary artifact directory writable only by its owner",
                exit_code=START_FAILURE_EXIT_CODE,
            ) from exc


def _parse_environment(
    assignments: Sequence[str],
    removals: Sequence[str],
    *,
    base: Mapping[str, str],
) -> tuple[dict[str, str], tuple[str, ...], tuple[str, ...]]:
    parsed: dict[str, str] = {}
    for assignment in assignments:
        if "=" not in assignment:
            raise ValidationError(
                "environment assignment must use NAME=VALUE",
                code="invalid_environment",
                fix="use `--env NAME=VALUE`; do not prefix the command with `env`",
            )
        name, value = assignment.split("=", 1)
        if ENV_NAME_RE.fullmatch(name) is None:
            raise ValidationError(
                "environment variable name is invalid",
                code="invalid_environment",
                fix="use a name matching `[A-Za-z_][A-Za-z0-9_]*`",
            )
        if name in parsed:
            raise ValidationError(
                f"environment variable is assigned more than once: {name}",
                code="invalid_environment",
                fix=f"keep only one `--env {name}=VALUE` option",
            )
        if _contains_nul(value):
            raise ValidationError(
                f"environment value contains NUL: {name}",
                code="invalid_environment",
                fix="remove the NUL character from the environment value",
            )
        parsed[name] = value

    removed: set[str] = set()
    for name in removals:
        if ENV_NAME_RE.fullmatch(name) is None:
            raise ValidationError(
                "environment variable name is invalid",
                code="invalid_environment",
                fix="use a name matching `[A-Za-z_][A-Za-z0-9_]*`",
            )
        if name in removed:
            raise ValidationError(
                f"environment variable is removed more than once: {name}",
                code="invalid_environment",
                fix=f"keep only one `--unset-env {name}` option",
            )
        if name in parsed:
            raise ValidationError(
                f"environment variable is both set and removed: {name}",
                code="invalid_environment",
                fix="choose either `--env` or `--unset-env` for that variable",
            )
        removed.add(name)

    environment = dict(base)
    for name in removed:
        environment.pop(name, None)
    environment.update(parsed)
    return environment, tuple(sorted(parsed)), tuple(sorted(removed))


def _validate_arguments(command: Sequence[str]) -> None:
    for index, argument in enumerate(command):
        if index == 0 and not argument:
            raise ValidationError(
                "the executable must not be empty",
                code="invalid_executable",
                fix="append an executable after `--`",
            )
        if _contains_nul(argument):
            raise ValidationError(
                f"command argument {index} contains NUL",
                code="invalid_arguments",
                fix="remove the NUL character from the command argument",
            )


def _normalize_child_exit_code(returncode: int) -> int:
    return 128 + (-returncode) if returncode < 0 else returncode


def _resolve_executable(
    command: str, *, cwd: Path, environment: Mapping[str, str]
) -> Path:
    if "/" in command or (os.altsep and os.altsep in command):
        candidate = Path(command).expanduser()
        if not candidate.is_absolute():
            candidate = cwd / candidate
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise ValidationError(
                "executable does not exist",
                code="invalid_executable",
                fix="pass an existing executable path or a command available on PATH",
            ) from exc
    else:
        resolved_name = shutil.which(command, path=environment.get("PATH"))
        if resolved_name is None:
            raise ValidationError(
                "executable was not found on PATH",
                code="invalid_executable",
                fix=(
                    "use an existing executable path or correct PATH with "
                    "`--env PATH=...`"
                ),
            )
        resolved = Path(resolved_name).resolve(strict=True)
    try:
        metadata = resolved.stat()
    except OSError as exc:
        raise ValidationError(
            "executable could not be inspected",
            code="invalid_executable",
            fix="pass a readable executable regular file",
        ) from exc
    if not stat.S_ISREG(metadata.st_mode) or not os.access(resolved, os.X_OK):
        raise ValidationError(
            "command is not an executable regular file",
            code="invalid_executable",
            fix=(
                "pass a regular file with execute permission or a command "
                "available on PATH"
            ),
        )
    return resolved


def parse_request(
    argv: Sequence[str], *, base_environment: Mapping[str, str]
) -> RunRequest:
    if "--" not in argv and any(value in {"-h", "--help"} for value in argv):
        _parser().parse_args(list(argv))
    options, command = _split_cli(argv)
    args = _parser().parse_args(options)
    _validate_arguments(command)
    cwd = Path.cwd().resolve(strict=True)
    environment, set_names, unset_names = _parse_environment(
        args.env,
        args.unset_env,
        base=base_environment,
    )
    executable = _resolve_executable(command[0], cwd=cwd, environment=environment)
    command[0] = str(executable)
    return RunRequest(
        command=tuple(command),
        cwd=cwd,
        environment=environment,
        environment_set_names=set_names,
        environment_unset_names=unset_names,
        timeout_sec=float(args.timeout_sec),
        output_mode=str(args.output),
    )


def _write_json_atomic(path: Path, payload: Mapping[str, object]) -> None:
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        descriptor = os.open(
            temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(payload, stream, indent=2, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except OSError as exc:
        raise OperationalError(
            "result manifest could not be written",
            code="artifact_write_failed",
            fix="check temporary-directory permissions and available disk space",
        ) from exc
    finally:
        try:
            temporary.unlink()
        except OSError:
            pass


def _create_run_directory() -> Path:
    _ensure_private_directory(TEMP_LOGS_ROOT, label="temporary artifact root")
    try:
        return Path(tempfile.mkdtemp(prefix="", dir=TEMP_LOGS_ROOT))
    except OSError as exc:
        raise OperationalError(
            "run artifact directory could not be created",
            code="artifact_directory_unavailable",
            fix="check temporary-directory permissions and available disk space",
            exit_code=START_FAILURE_EXIT_CODE,
        ) from exc


def _process_group_exists(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return True


def _wait_for_process_group_exit(
    process: subprocess.Popen[bytes], *, deadline: float
) -> bool:
    while True:
        process.poll()
        if not _process_group_exists(process.pid):
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(0.02, remaining))


def _wait_for_process_exit(
    process: subprocess.Popen[bytes], *, deadline: float
) -> bool:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return process.poll() is not None
    try:
        process.wait(timeout=remaining)
        return True
    except subprocess.TimeoutExpired:
        return False


def _signal_process_group(pgid: int, sig: int) -> bool:
    try:
        os.killpg(pgid, sig)
        return True
    except ProcessLookupError:
        return False
    except OSError:
        return False


def _snapshot_process_group(
    pgid: int,
) -> tuple[list[dict[str, object]], str | None]:
    try:
        completed = subprocess.run(
            [
                "/bin/ps",
                "-axo",
                "pid=,ppid=,pgid=,state=,etime=,command=",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=PROCESS_SNAPSHOT_TIMEOUT_SEC,
        )
    except subprocess.TimeoutExpired:
        return [], "snapshot_timeout"
    except OSError:
        return [], "snapshot_unavailable"
    except Exception:
        return [], "snapshot_failed"
    if completed.returncode != 0:
        return [], "snapshot_failed"

    members: list[dict[str, object]] = []
    for line in completed.stdout.splitlines():
        fields = line.strip().split(None, 5)
        if len(fields) < 5:
            continue
        try:
            pid = int(fields[0])
            ppid = int(fields[1])
            row_pgid = int(fields[2])
        except ValueError:
            continue
        if row_pgid != pgid:
            continue
        members.append(
            {
                "pid": pid,
                "ppid": ppid,
                "pgid": row_pgid,
                "state": fields[3],
                "elapsed": fields[4],
                "command": fields[5] if len(fields) == 6 else "",
            }
        )
    members.sort(key=lambda member: int(member["pid"]))
    return members, None


def _terminate_process_group(
    process: subprocess.Popen[bytes], *, trigger: str
) -> CleanupReport:
    started = time.monotonic()
    detected_at = _utc_now()
    detected_members, snapshot_error = _snapshot_process_group(process.pid)
    signal_started = time.monotonic()
    cleanup_deadline = signal_started + TERMINATION_GRACE_SEC + KILL_SETTLE_SEC
    term_deadline = min(
        signal_started + TERMINATION_GRACE_SEC,
        cleanup_deadline,
    )

    term_sent = _signal_process_group(process.pid, signal.SIGTERM)
    group_exited = _wait_for_process_group_exit(process, deadline=term_deadline)
    kill_sent = False
    if not group_exited:
        kill_sent = _signal_process_group(process.pid, signal.SIGKILL)
        group_exited = _wait_for_process_group_exit(
            process, deadline=cleanup_deadline
        )
    process_exited = _wait_for_process_exit(process, deadline=cleanup_deadline)
    process_group_exists = _process_group_exists(process.pid)
    complete = group_exited and process_exited and not process_group_exists

    remaining_members: list[dict[str, object]] = []
    remaining_snapshot_error: str | None = None
    if not complete and process_group_exists:
        remaining_members, remaining_snapshot_error = _snapshot_process_group(
            process.pid
        )

    return CleanupReport(
        trigger=trigger,
        process_group_id=process.pid,
        detected_at=detected_at,
        detected_members=detected_members,
        snapshot_error=snapshot_error,
        term_sent=term_sent,
        kill_sent=kill_sent,
        duration_sec=round(time.monotonic() - started, 6),
        complete=complete,
        process_group_exists=process_group_exists,
        remaining_members=remaining_members,
        remaining_snapshot_error=remaining_snapshot_error,
    )


def _print_cleanup_status(report: CleanupReport) -> None:
    signals: list[str] = []
    if report.term_sent:
        signals.append("TERM")
    if report.kill_sent:
        signals.append("KILL")
    member_count = (
        "?" if report.snapshot_error is not None else str(len(report.detected_members))
    )
    print(
        f"[run-command] cleanup: reason={report.trigger} "
        f"pgid={report.process_group_id} members={member_count} "
        f"signals={','.join(signals) if signals else 'none'} "
        f"complete={str(report.complete).lower()} "
        f"duration={report.duration_sec:.2f}s",
        file=sys.stdout,
        flush=True,
    )


def _artifact_path(path: Path) -> str:
    return str(path)


def _base_result(
    request: RunRequest, run_dir: Path, started_at: str
) -> dict[str, object]:
    return {
        "schemaVersion": 1,
        "status": "running",
        "startedAt": started_at,
        "runner": {
            "pythonExecutable": sys.executable,
            "pythonVersion": ".".join(str(part) for part in sys.version_info[:3]),
            "isolated": bool(sys.flags.isolated),
        },
        "cwd": str(request.cwd),
        "command": list(request.command),
        "environment": {
            "inherited": True,
            "setNames": list(request.environment_set_names),
            "unsetNames": list(request.environment_unset_names),
        },
        "limits": {
            "timeoutSec": request.timeout_sec,
            "graceSec": TERMINATION_GRACE_SEC,
            "killSettleSec": KILL_SETTLE_SEC,
            "processSnapshotTimeoutSec": PROCESS_SNAPSHOT_TIMEOUT_SEC,
            "maxOutputBytes": OUTPUT_LIMIT_BYTES,
            "heartbeatSec": (
                HEARTBEAT_SEC if request.output_mode == "on-failure" else 0.0
            ),
        },
        "outputMode": request.output_mode,
        "artifacts": {
            "directory": _artifact_path(run_dir),
            "stdout": _artifact_path(run_dir / "stdout.log"),
            "stderr": _artifact_path(run_dir / "stderr.log"),
            "result": _artifact_path(run_dir / "result.json"),
        },
    }


def _open_private_binary(path: Path) -> BinaryIO:
    try:
        descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        return os.fdopen(descriptor, "wb")
    except OSError as exc:
        raise OperationalError(
            "output log could not be created",
            code="artifact_write_failed",
            fix="check temporary-directory permissions and available disk space",
        ) from exc


def _read_bounded_tail(path: Path) -> tuple[bytes, bool]:
    size = path.stat().st_size
    offset = max(0, size - FAILURE_TAIL_BYTES)
    with path.open("rb") as stream:
        stream.seek(offset)
        data = stream.read(FAILURE_TAIL_BYTES)
    lines = data.splitlines(keepends=True)
    line_truncated = len(lines) > FAILURE_TAIL_LINES
    if line_truncated:
        data = b"".join(lines[-FAILURE_TAIL_LINES:])
    return data, offset > 0 or line_truncated


def _print_failure_tail(label: str, path: Path) -> None:
    try:
        data, truncated = _read_bounded_tail(path)
    except OSError:
        return
    if not data:
        return
    suffix = " (truncated)" if truncated else ""
    print(
        f"[run-command] {label} tail: {len(data)}B{suffix}",
        file=sys.stdout,
        flush=True,
    )
    sys.stdout.buffer.write(data)
    if not data.endswith(b"\n"):
        sys.stdout.buffer.write(b"\n")
    sys.stdout.buffer.flush()


def run(request: RunRequest) -> int:
    with SignalCapture() as signal_capture:
        return _run(request, signal_capture)


def _run(request: RunRequest, signal_capture: SignalCapture) -> int:
    run_dir = _create_run_directory()
    result_path = run_dir / "result.json"
    stdout_path = run_dir / "stdout.log"
    stderr_path = run_dir / "stderr.log"
    started_at = _utc_now()
    started_monotonic = time.monotonic()
    result = _base_result(request, run_dir, started_at)
    _write_json_atomic(result_path, result)
    print(f"[run-command] artifacts: {run_dir}", file=sys.stdout, flush=True)

    process: subprocess.Popen[bytes] | None = None
    stdout_tee: StreamTee | None = None
    stderr_tee: StreamTee | None = None
    child_exit_code: int | None = None
    exit_code = START_FAILURE_EXIT_CODE
    reason = "start_failed"
    cleanup_complete = True
    cleanup_attempted = False
    cleanup_report: CleanupReport | None = None
    secondary_failures: list[str] = []
    budget = OutputBudget(OUTPUT_LIMIT_BYTES)
    operational_error: OperationalError | None = None

    def perform_cleanup(trigger: str) -> bool:
        nonlocal cleanup_report
        assert process is not None
        if cleanup_report is None:
            cleanup_report = _terminate_process_group(process, trigger=trigger)
            _print_cleanup_status(cleanup_report)
        return cleanup_report.complete

    try:
        with _open_private_binary(stdout_path) as stdout_log, _open_private_binary(
            stderr_path
        ) as stderr_log:
            try:
                process = subprocess.Popen(
                    list(request.command),
                    cwd=request.cwd,
                    env=request.environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    start_new_session=True,
                    shell=False,
                )
            except OSError as exc:
                raise OperationalError(
                    "child process could not be started",
                    code="process_start_failed",
                    fix="check executable permissions and retry the command",
                    exit_code=START_FAILURE_EXIT_CODE,
                ) from exc
            else:
                assert process.stdout is not None
                assert process.stderr is not None
                stdout_tee = StreamTee(
                    process.stdout,
                    sys.stdout.buffer if request.output_mode == "stream" else None,
                    stdout_log,
                    budget,
                    "stdout",
                )
                stderr_tee = StreamTee(
                    process.stderr,
                    sys.stderr.buffer if request.output_mode == "stream" else None,
                    stderr_log,
                    budget,
                    "stderr",
                )
                stdout_tee.thread.start()
                stderr_tee.thread.start()
                deadline = started_monotonic + request.timeout_sec
                next_heartbeat = started_monotonic + HEARTBEAT_SEC
                while process.poll() is None:
                    now = time.monotonic()
                    if signal_capture.received_signal:
                        reason = "interrupted"
                        exit_code = 128 + signal_capture.received_signal
                        cleanup_attempted = True
                        cleanup_complete = perform_cleanup(reason)
                        break
                    if budget.exceeded.is_set():
                        reason = "output_limit"
                        exit_code = CONTAINMENT_EXIT_CODE
                        cleanup_attempted = True
                        cleanup_complete = perform_cleanup(reason)
                        break
                    if stdout_tee.failed.is_set() or stderr_tee.failed.is_set():
                        reason = "stream_error"
                        exit_code = CONTAINMENT_EXIT_CODE
                        cleanup_attempted = True
                        cleanup_complete = perform_cleanup(reason)
                        break
                    if now >= deadline:
                        reason = "timeout"
                        exit_code = TIMEOUT_EXIT_CODE
                        cleanup_attempted = True
                        cleanup_complete = perform_cleanup(reason)
                        break
                    if request.output_mode == "on-failure" and now >= next_heartbeat:
                        print(
                            "[run-command] running: "
                            f"elapsed={now - started_monotonic:.1f}s "
                            f"pid={process.pid} "
                            f"stdout={stdout_tee.stats.observed_bytes}B "
                            f"stderr={stderr_tee.stats.observed_bytes}B",
                            file=sys.stdout,
                            flush=True,
                        )
                        next_heartbeat = now + HEARTBEAT_SEC
                    time.sleep(0.02)
                if process.poll() is None:
                    if not cleanup_attempted:
                        cleanup_attempted = True
                        cleanup_complete = perform_cleanup(reason)
                child_exit_code = process.poll()
                if child_exit_code is None:
                    cleanup_complete = False

                if reason == "start_failed":
                    reason = "child_exit"
                    assert child_exit_code is not None
                    exit_code = _normalize_child_exit_code(child_exit_code)
                    if not _wait_for_process_group_exit(
                        process,
                        deadline=time.monotonic() + PROCESS_GROUP_SETTLE_SEC,
                    ):
                        reason = "process_leak"
                        exit_code = CONTAINMENT_EXIT_CODE
                        cleanup_attempted = True
                        cleanup_complete = perform_cleanup(reason)

                stream_deadline = time.monotonic() + KILL_SETTLE_SEC
                for tee in (stdout_tee, stderr_tee):
                    tee.thread.join(
                        timeout=max(0.0, stream_deadline - time.monotonic())
                    )
                process.stdout.close()
                process.stderr.close()
                if stdout_tee.thread.is_alive() or stderr_tee.thread.is_alive():
                    if reason in {"start_failed", "child_exit"}:
                        reason = "stream_cleanup_failed"
                    else:
                        secondary_failures.append("stream_cleanup_failed")
                    exit_code = CONTAINMENT_EXIT_CODE
                    cleanup_complete = False
                elif budget.exceeded.is_set() and reason == "child_exit":
                    # A short command can exit between overflowing a reader's
                    # budget and the supervisor's next polling iteration.
                    reason = "output_limit"
                    exit_code = CONTAINMENT_EXIT_CODE
                stream_errors = list(stdout_tee.errors + stderr_tee.errors)
                if stream_errors:
                    if reason in {"start_failed", "child_exit"}:
                        reason = "stream_error"
                    else:
                        secondary_failures.append("stream_error")
                    exit_code = CONTAINMENT_EXIT_CODE
                    result["streamErrorCount"] = len(stream_errors)
                    operational_error = OperationalError(
                        "child output could not be captured",
                        code="stream_error",
                        fix="check temporary-directory space and retry the command",
                    )
                if request.output_mode == "stream":
                    stdout_tee.finish_destination_line()
                    stderr_tee.finish_destination_line()
    except OperationalError as exc:
        operational_error = exc
    except OSError:
        operational_error = OperationalError(
            "artifact I/O failed",
            code="artifact_write_failed",
            fix="check temporary-directory permissions and available disk space",
        )
    finally:
        if (
            process is not None
            and process.poll() is None
            and not cleanup_attempted
        ):
            cleanup_attempted = True
            cleanup_trigger = (
                operational_error.code
                if operational_error is not None
                else reason
            )
            cleanup_complete = perform_cleanup(cleanup_trigger)

    if not cleanup_complete:
        exit_code = CONTAINMENT_EXIT_CODE

    process_group_exists = bool(
        process is not None and _process_group_exists(process.pid)
    )
    if cleanup_report is not None:
        process_group_exists = cleanup_report.process_group_exists

    if cleanup_report is not None:
        cleanup_payload = cleanup_report.as_dict()
        cleanup_payload["complete"] = cleanup_complete
    else:
        cleanup_payload = {
            "attempted": cleanup_attempted,
            "trigger": None,
            "processGroupId": process.pid if process is not None else None,
            "detectedAt": None,
            "detectedMembers": [],
            "snapshotError": None,
            "termSent": False,
            "killSent": False,
            "durationSec": 0.0,
            "complete": cleanup_complete,
            "processGroupExists": process_group_exists,
            "remainingMembers": [],
            "remainingSnapshotError": None,
        }

    if operational_error is not None:
        if reason == "start_failed":
            reason = operational_error.code
        exit_code = operational_error.exit_code
        result["operationalError"] = {
            "code": operational_error.code,
            "message": str(operational_error),
        }

    finished_at = _utc_now()
    result.update(
        {
            "status": (
                "completed"
                if reason == "child_exit"
                else "cleanup_failed"
                if not cleanup_complete
                else "contained"
                if cleanup_attempted
                else "failed"
            ),
            "finishedAt": finished_at,
            "durationSec": round(time.monotonic() - started_monotonic, 6),
            "exitCode": exit_code,
            "childExitCode": child_exit_code,
            "terminationReason": reason,
            "receivedSignal": signal_capture.received_signal or None,
            "secondaryFailures": secondary_failures,
            "cleanup": cleanup_payload,
            "output": {
                "limitExceeded": budget.exceeded.is_set(),
                "stdout": {
                    "observedBytes": (
                        stdout_tee.stats.observed_bytes if stdout_tee else 0
                    ),
                    "loggedBytes": (
                        stdout_tee.stats.logged_bytes if stdout_tee else 0
                    ),
                    "sha256": (
                        stdout_tee.stats.sha256
                        if stdout_tee
                        else hashlib.sha256().hexdigest()
                    ),
                },
                "stderr": {
                    "observedBytes": (
                        stderr_tee.stats.observed_bytes if stderr_tee else 0
                    ),
                    "loggedBytes": (
                        stderr_tee.stats.logged_bytes if stderr_tee else 0
                    ),
                    "sha256": (
                        stderr_tee.stats.sha256
                        if stderr_tee
                        else hashlib.sha256().hexdigest()
                    ),
                },
            },
        }
    )
    _write_json_atomic(result_path, result)
    if request.output_mode == "on-failure" and exit_code != 0:
        _print_failure_tail("stdout", stdout_path)
        _print_failure_tail("stderr", stderr_path)
    print(
        f"[run-command] result: reason={reason} exit={exit_code} "
        f"stdout={stdout_tee.stats.observed_bytes if stdout_tee else 0}B "
        f"stderr={stderr_tee.stats.observed_bytes if stderr_tee else 0}B",
        file=sys.stdout,
        flush=True,
    )
    if operational_error is not None:
        raise operational_error
    return exit_code


def _print_validation_error(error: ValidationError) -> None:
    print(f"run-command: error [{error.code}]: {error}", file=sys.stdout)
    print(f"run-command: usage: {COMMAND_USAGE}", file=sys.stdout)
    print(f"run-command: fix: {error.fix}", file=sys.stdout)
    print(f"run-command: help: {HELP_COMMAND}", file=sys.stdout)


def _print_operational_error(error: OperationalError) -> None:
    print(f"run-command: error [{error.code}]: {error}", file=sys.stdout)
    print(f"run-command: fix: {error.fix}", file=sys.stdout)


def main(argv: Sequence[str]) -> int:
    try:
        request = parse_request(argv, base_environment=os.environ)
        return run(request)
    except ValidationError as exc:
        _print_validation_error(exc)
        return VALIDATION_EXIT_CODE
    except OperationalError as exc:
        _print_operational_error(exc)
        return exc.exit_code
    except OSError:
        error = OperationalError(
            "runner operation failed",
            code="runner_io_failed",
            fix="check filesystem permissions, available disk space, and retry",
        )
        _print_operational_error(error)
        return error.exit_code
    except KeyboardInterrupt:
        return 128 + signal.SIGINT


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
