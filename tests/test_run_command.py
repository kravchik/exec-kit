from __future__ import annotations

import importlib.util
import io
import json
import os
from pathlib import Path
import re
import signal
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "run-command.sh"
RUNNER_MODULE_PATH = ROOT / "run-command.py"
WINDOWS = os.name == "nt"
RUNNER_COMMAND = (
    [sys.executable, "-I", "-X", "utf8", str(RUNNER_MODULE_PATH)]
    if WINDOWS else [str(RUNNER)]
)
FIXTURE = ROOT / "tests" / "fixtures" / "run_command_fixture.py"

MODULE_SPEC = importlib.util.spec_from_file_location(
    "ag_scripts_run_command", RUNNER_MODULE_PATH
)
assert MODULE_SPEC is not None and MODULE_SPEC.loader is not None
RUNNER_MODULE = importlib.util.module_from_spec(MODULE_SPEC)
sys.modules[MODULE_SPEC.name] = RUNNER_MODULE
MODULE_SPEC.loader.exec_module(RUNNER_MODULE)


class RunCommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.run_directories: list[Path] = []

    def tearDown(self) -> None:
        parents: set[Path] = set()
        for run_directory in self.run_directories:
            parents.add(run_directory.parent)
            shutil.rmtree(run_directory, ignore_errors=True)
        if WINDOWS:
            return
        for directory in sorted(
            parents, key=lambda item: len(item.parts), reverse=True
        ):
            try:
                directory.rmdir()
                directory.parent.rmdir()
            except OSError:
                pass

    def _run(
        self,
        *arguments: str,
        timeout: float = 10.0,
        extra_environment: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        environment = {
            **os.environ,
            "RUN_COMMAND_INHERITED": "inherited-value",
            "RUN_COMMAND_REMOVED": "present",
        }
        if extra_environment:
            environment.update(extra_environment)
        return subprocess.run(
            [*RUNNER_COMMAND, *arguments],
            cwd=ROOT,
            env=environment,
            text=True,
            encoding="utf-8" if WINDOWS else None,
            capture_output=True,
            check=False,
            timeout=timeout,
        )

    def _result_from_output(self, stdout: str) -> dict[str, object]:
        match = re.search(r"^\[run-command\] artifacts: (.+)$", stdout, re.MULTILINE)
        self.assertIsNotNone(match, stdout)
        assert match is not None
        run_directory = Path(match.group(1).removesuffix("\r"))
        result_path = run_directory / "result.json"
        self.run_directories.append(run_directory)
        return json.loads(result_path.read_text(encoding="utf-8"))

    def _result(self, completed: subprocess.CompletedProcess[str]) -> dict[str, object]:
        return self._result_from_output(completed.stdout)

    def _invoke_module(self, arguments: list[str]) -> tuple[int, str, str]:
        stdout_bytes = io.BytesIO()
        stderr_bytes = io.BytesIO()
        stdout = io.TextIOWrapper(stdout_bytes, encoding="utf-8", write_through=True)
        stderr = io.TextIOWrapper(stderr_bytes, encoding="utf-8", write_through=True)
        with mock.patch.object(sys, "stdout", stdout), mock.patch.object(
            sys, "stderr", stderr
        ):
            exit_code = RUNNER_MODULE.main(arguments)
        stdout.flush()
        stderr.flush()
        stdout_text = stdout_bytes.getvalue().decode("utf-8")
        stderr_text = stderr_bytes.getvalue().decode("utf-8")
        stdout.detach()
        stderr.detach()
        return exit_code, stdout_text, stderr_text

    def _assert_validation_error(
        self,
        completed: subprocess.CompletedProcess[str],
        *,
        code: str,
        fix: str,
    ) -> None:
        self.assertEqual(2, completed.returncode, completed.stdout)
        self.assertIn(f"run-command: error [{code}]:", completed.stdout)
        self.assertIn(
            "run-command: usage: run-command [OPTIONS] -- COMMAND [ARG ...]",
            completed.stdout,
        )
        self.assertIn(f"run-command: fix: {fix}", completed.stdout)
        self.assertIn("run-command: help: run-command --help", completed.stdout)
        self.assertNotIn("[run-command] artifacts:", completed.stdout)
        self.assertEqual("", completed.stderr)

    def _bootstrap_fixture(
        self,
        *,
        system_supported: bool,
        venv_supported: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            scripts = root / "scripts"
            venv_bin = root / ".venv" / "bin"
            system_bin = root / "system-bin"
            scripts.mkdir()
            venv_bin.mkdir(parents=True)
            system_bin.mkdir()
            shutil.copy2(RUNNER, scripts / RUNNER.name)
            (scripts / "run-command.py").write_text(
                "import json, os, sys\n"
                "print(json.dumps({"
                "'candidate': os.environ.get('BOOTSTRAP_CANDIDATE'), "
                "'isolated': bool(sys.flags.isolated), "
                "'arguments': sys.argv[1:]"
                "}))\n",
                encoding="utf-8",
            )

            def write_candidate(path: Path, marker: str, supported: bool) -> None:
                if supported:
                    body = (
                        "#!/bin/sh\n"
                        f"BOOTSTRAP_CANDIDATE={marker!s}\n"
                        "export BOOTSTRAP_CANDIDATE\n"
                        f"exec {str(Path(sys.executable))!r} \"$@\"\n"
                    )
                else:
                    body = "#!/bin/sh\nexit 1\n"
                path.write_text(body, encoding="utf-8")
                path.chmod(0o755)

            write_candidate(venv_bin / "python", "venv", venv_supported)
            write_candidate(system_bin / "python3", "system", system_supported)
            return subprocess.run(
                [str(scripts / RUNNER.name), "probe"],
                cwd=root,
                env={**os.environ, "PATH": f"{system_bin}:/usr/bin:/bin"},
                text=True,
                capture_output=True,
                check=False,
            )

    def test_help_does_not_require_command_delimiter(self) -> None:
        completed = self._run("--help")

        self.assertEqual(0, completed.returncode, completed.stderr)
        self.assertIn(
            "usage: run-command [OPTIONS] -- COMMAND [ARG ...]",
            completed.stdout,
        )
        self.assertIn("The -- delimiter is mandatory", completed.stdout)
        self.assertIn("--timeout-sec SECONDS", completed.stdout)
        self.assertIn("maximum 1800 (default: 60)", completed.stdout)
        self.assertIn("--output MODE", completed.stdout)
        self.assertIn("on-failure  status, 10-second heartbeat", completed.stdout)
        self.assertIn("stream      live child output", completed.stdout)
        self.assertIn("default: no overrides", completed.stdout)
        self.assertIn("default: remove none", completed.stdout)
        self.assertIn(
            RUNNER_MODULE.ARTIFACT_LOCATION,
            completed.stdout,
        )
        self.assertIn("stdout.log, stderr.log, result.json", completed.stdout)
        self.assertIn("runner status:", completed.stdout)
        self.assertIn("artifact directory at start", completed.stdout)
        self.assertIn("cleanup summary when needed", completed.stdout)
        self.assertIn("and final result", completed.stdout)
        self.assertIn(
            "run-command -- mvn -Dtest=UserServiceTest#createsUser test",
            completed.stdout,
        )
        self.assertIn(
            "run-command --timeout-sec 120 -- python3 -m unittest -v",
            completed.stdout,
        )
        self.assertIn(
            "tests.test_user.UserTests.test_create",
            completed.stdout,
        )

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_bootstrap_ignores_supported_project_venv(self) -> None:
        completed = self._bootstrap_fixture(system_supported=True)

        self.assertEqual(0, completed.returncode, completed.stderr)
        probe = json.loads(completed.stdout)
        self.assertEqual("system", probe["candidate"])
        self.assertTrue(probe["isolated"])
        self.assertEqual(["probe"], probe["arguments"])

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_bootstrap_uses_supported_system_python_in_isolated_mode(self) -> None:
        completed = self._bootstrap_fixture(
            system_supported=True,
            venv_supported=False,
        )

        self.assertEqual(0, completed.returncode, completed.stderr)
        probe = json.loads(completed.stdout)
        self.assertEqual("system", probe["candidate"])
        self.assertTrue(probe["isolated"])

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_bootstrap_rejects_unsupported_system_python_even_with_venv(self) -> None:
        completed = self._bootstrap_fixture(system_supported=False)

        self.assertEqual(126, completed.returncode, completed.stdout)
        self.assertIn("error [python_unavailable]", completed.stdout)
        self.assertIn("Python 3.10 or newer is required", completed.stdout)
        self.assertIn("install Python 3.10+", completed.stdout)
        self.assertEqual("", completed.stderr)

    def test_missing_command_prints_compact_actionable_guidance(self) -> None:
        completed = self._run()

        self._assert_validation_error(
            completed,
            code="missing_command",
            fix=(
                "use `run-command [OPTIONS] -- COMMAND [ARG ...]`, "
                "for example `run-command -- true`"
            ),
        )

    def test_invalid_option_is_actionable_without_echoing_values(self) -> None:
        completed = self._run(
            "--unknown-option",
            "do-not-repeat-this-value",
            "--",
            sys.executable,
            str(FIXTURE),
            "observe",
        )

        self._assert_validation_error(
            completed,
            code="unknown_option",
            fix="check option names and keep all runner options before `--`",
        )
        self.assertNotIn("do-not-repeat-this-value", completed.stdout)

    def test_abbreviated_runner_options_are_rejected(self) -> None:
        for options in (("--time", "1"), ("--out", "stream")):
            with self.subTest(options=options):
                completed = self._run(*options, "--", sys.executable)
                self._assert_validation_error(
                    completed,
                    code="unknown_option",
                    fix="check option names and keep all runner options before `--`",
                )

    def test_invalid_timeout_has_a_specific_correction(self) -> None:
        completed = self._run("--timeout-sec", "0", "--", sys.executable)

        self._assert_validation_error(
            completed,
            code="invalid_timeout",
            fix="use a bounded value, for example `--timeout-sec 900`",
        )

    def test_removed_configuration_options_are_rejected(self) -> None:
        cases = (
            ("--cwd", "."),
            ("--clean-env",),
            ("--grace-sec", "1"),
            ("--heartbeat-sec", "1"),
            ("--max-output-bytes", "1024"),
            ("--log-root", "logs"),
            ("--log-name", "test"),
            ("--workspace-root", "."),
        )
        for options in cases:
            with self.subTest(options=options):
                completed = self._run(*options, "--", sys.executable)
                self._assert_validation_error(
                    completed,
                    code="unknown_option",
                    fix="check option names and keep all runner options before `--`",
                )

    def test_quiet_output_mode_is_not_supported(self) -> None:
        completed = self._run("--output", "quiet", "--", sys.executable)

        self._assert_validation_error(
            completed,
            code="invalid_output_mode",
            fix="use `--output on-failure` or `--output stream`",
        )

    def test_runs_literal_argv_with_inherited_and_explicit_environment(self) -> None:
        environment_value = "expected\nwith-tab\t"
        completed = self._run(
            "--env",
            f"RUN_COMMAND_FIXTURE={environment_value}",
            "--unset-env",
            "RUN_COMMAND_REMOVED",
            "--",
            sys.executable,
            str(FIXTURE),
            "observe",
            "literal value",
            "-c",
        )

        self.assertEqual(7, completed.returncode, completed.stdout)
        self.assertIn("[run-command] stdout tail:", completed.stdout)
        self.assertIn("[run-command] stderr tail:", completed.stdout)
        self.assertEqual("", completed.stderr)
        result = self._result(completed)
        artifacts = result["artifacts"]
        observation = json.loads(
            Path(artifacts["stdout"]).read_text(encoding="utf-8").strip()
        )
        self.assertEqual(["literal value", "-c"], observation["args"])
        self.assertEqual(str(ROOT), observation["cwd"])
        self.assertEqual(environment_value, observation["value"])
        self.assertEqual("inherited-value", observation["inherited"])
        self.assertFalse(observation["removedPresent"])
        self.assertEqual("child_exit", result["terminationReason"])
        self.assertEqual(7, result["childExitCode"])
        self.assertTrue(result["environment"]["inherited"])
        self.assertEqual(["RUN_COMMAND_FIXTURE"], result["environment"]["setNames"])
        self.assertEqual(["RUN_COMMAND_REMOVED"], result["environment"]["unsetNames"])

    def test_stream_output_is_live_without_heartbeat_or_failure_tail(self) -> None:
        completed = self._run(
            "--output",
            "stream",
            "--",
            sys.executable,
            str(FIXTURE),
            "observe",
        )

        self.assertEqual(7, completed.returncode, completed.stdout)
        self.assertIn('"args": []', completed.stdout)
        self.assertIn("fixture-stderr", completed.stderr)
        self.assertNotIn("[run-command] running:", completed.stdout)
        self.assertNotIn("stdout tail:", completed.stdout)
        result = self._result(completed)
        self.assertEqual("stream", result["outputMode"])
        self.assertEqual(0.0, result["limits"]["heartbeatSec"])

    def test_stream_output_finishes_partial_child_lines(self) -> None:
        completed = self._run(
            "--output",
            "stream",
            "--",
            sys.executable,
            str(FIXTURE),
            "no-newline",
        )

        self.assertEqual(0, completed.returncode, completed.stdout)
        self.assertIn(
            "fixture-no-newline-stdout\n[run-command] result:", completed.stdout
        )
        self.assertEqual("fixture-no-newline-stderr\n", completed.stderr)
        self._result(completed)

    def test_default_artifacts_and_limits_are_fixed(self) -> None:
        completed = self._run("--", sys.executable, str(FIXTURE), "success")
        result = self._result(completed)
        run_directory = Path(result["artifacts"]["directory"])
        expected_base = RUNNER_MODULE.TEMP_LOGS_ROOT

        self.assertEqual(0, completed.returncode, completed.stdout)
        self.assertEqual(expected_base, run_directory.parent)
        self.assertNotIn("manifest=", completed.stdout)
        if not WINDOWS:
            self.assertEqual(0o700, run_directory.stat().st_mode & 0o777)
            for artifact_name in ("stdout", "stderr", "result"):
                artifact = Path(result["artifacts"][artifact_name])
                self.assertEqual(0o600, artifact.stat().st_mode & 0o777)
        else:
            self.assertTrue(run_directory.name.startswith("exec-kit-"))
            self.assertEqual("windows_job", result["cleanup"]["backend"])
        self.assertNotIn("fixture-success-stdout", completed.stdout)
        self.assertNotIn("fixture-success-stderr", completed.stdout)
        self.assertEqual("", completed.stderr)
        self.assertEqual(str(ROOT), result["cwd"])
        self.assertEqual(60.0, result["limits"]["timeoutSec"])
        self.assertEqual(0.0 if WINDOWS else 2.0, result["limits"]["graceSec"])
        self.assertEqual(0.5, result["limits"]["killSettleSec"])
        self.assertEqual(None if WINDOWS else 0.5, result["limits"]["processSnapshotTimeoutSec"])
        self.assertEqual(64 * 1024 * 1024, result["limits"]["maxOutputBytes"])
        self.assertEqual(10.0, result["limits"]["heartbeatSec"])

    def test_runner_transports_shell_like_literals_without_policy(self) -> None:
        inline = self._run("--", sys.executable, "-c", "print('inline-ok')")
        self.assertEqual(0, inline.returncode, inline.stdout)
        inline_result = self._result(inline)
        self.assertEqual(
            "inline-ok\n",
            Path(inline_result["artifacts"]["stdout"]).read_text(encoding="utf-8"),
        )

        literals = (
            "&&",
            "$(literal)",
            "`literal`",
            "value with spaces",
            "",
            'quoted "value" with a trailing slash\\',
            "Unicode \u0417",
            "line one\nline two",
            "tab\tvalue",
        )
        observed = self._run(
            "--", sys.executable, str(FIXTURE), "observe", *literals
        )
        self.assertEqual(7, observed.returncode, observed.stdout)
        observed_result = self._result(observed)
        payload = json.loads(
            Path(observed_result["artifacts"]["stdout"])
            .read_text(encoding="utf-8")
            .strip()
        )
        self.assertEqual(list(literals), payload["args"])

    def test_request_has_no_runner_specific_count_or_byte_limits(self) -> None:
        large_value = "v" * (32 * 1024)
        large_argument = "a" * (256 * 1024)
        environment_options = [
            option
            for index in range(300)
            for option in (
                "--env",
                f"RUN_COMMAND_VALUE_{index}="
                f"{large_value if index == 0 else f'value-{index}'}",
            )
        ]
        arguments = [
            *(f"argument-{index}" for index in range(2100)),
            large_argument,
        ]

        request = RUNNER_MODULE.parse_request(
            [*environment_options, "--", sys.executable, *arguments],
            base_environment=os.environ,
        )

        self.assertEqual(2102, len(request.command))
        self.assertEqual(300, len(request.environment_set_names))
        self.assertEqual(large_value, request.environment["RUN_COMMAND_VALUE_0"])
        self.assertEqual(large_argument, request.command[-1])

    def test_nul_is_rejected_in_arguments_and_environment(self) -> None:
        cases = (
            (
                ["--", sys.executable, "argument\0value"],
                "invalid_arguments",
            ),
            (
                ["--env", "RUN_COMMAND_VALUE=value\0tail", "--", sys.executable],
                "invalid_environment",
            ),
        )
        for arguments, expected_code in cases:
            with self.subTest(expected_code=expected_code), self.assertRaises(
                RUNNER_MODULE.ValidationError
            ) as raised:
                RUNNER_MODULE.parse_request(
                    arguments,
                    base_environment=os.environ,
                )
            self.assertEqual(expected_code, raised.exception.code)

    def test_timeout_stops_the_process_group_and_records_trigger(self) -> None:
        completed = self._run(
            "--timeout-sec",
            "0.5",
            "--",
            sys.executable,
            str(FIXTURE),
            "sleep",
        )

        self.assertEqual(124, completed.returncode, completed.stdout)
        result = self._result(completed)
        self.assertEqual("timeout", result["terminationReason"])
        self.assertTrue(result["cleanup"]["attempted"])
        self.assertTrue(result["cleanup"]["complete"])
        self.assertEqual("timeout", result["cleanup"]["trigger"])
        if WINDOWS:
            self.assertTrue(result["cleanup"]["killSent"])
            self.assertFalse(result["cleanup"]["termSent"])
        else:
            self.assertTrue(result["cleanup"]["termSent"])
        self.assertFalse(result["cleanup"]["processGroupExists"])
        self.assertIn("[run-command] cleanup: reason=timeout", completed.stdout)
        self.assertIn("fixture-sleeping", completed.stdout)
        self.assertEqual("", completed.stderr)

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_child_signal_is_normalized_to_shell_compatible_exit_code(self) -> None:
        completed = self._run("--", sys.executable, str(FIXTURE), "signal")

        self.assertEqual(128 + signal.SIGTERM, completed.returncode, completed.stderr)
        result = self._result(completed)
        self.assertEqual(-signal.SIGTERM, result["childExitCode"])
        self.assertEqual(128 + signal.SIGTERM, result["exitCode"])


    @unittest.skipUnless(WINDOWS, "requires Windows Job Objects")
    def test_windows_job_reports_and_terminates_leftover_child(self) -> None:
        completed = self._run("--", sys.executable, str(FIXTURE), "leak")
        result = self._result(completed)
        pid = int(Path(result["artifacts"]["stdout"]).read_text().strip())

        self.assertEqual(125, completed.returncode, completed.stdout)
        self.assertEqual("process_leak", result["terminationReason"])
        self.assertEqual(0, result["childExitCode"])
        self.assertIn({"pid": pid}, result["cleanup"]["detectedMembers"])
        self.assertTrue(result["cleanup"]["killSent"])
        self.assertTrue(result["cleanup"]["complete"])
        self.assertFalse(result["cleanup"]["processGroupExists"])
        self._assert_windows_process_exited(pid)

    @unittest.skipUnless(WINDOWS, "requires Windows Job Objects")
    def test_windows_job_closes_when_runner_is_terminated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            ready = Path(temporary) / "ready.txt"
            process = subprocess.Popen(
                [*RUNNER_COMMAND, "--", sys.executable, str(FIXTURE), "tree", str(ready)],
                cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            pids = []
            try:
                deadline = time.monotonic() + 10
                while process.poll() is None and time.monotonic() < deadline:
                    if ready.is_file():
                        pids = ready.read_text(encoding="ascii").split()
                        if len(pids) == 2:
                            break
                    time.sleep(0.02)
            finally:
                if process.poll() is None:
                    process.kill()
                stdout, stderr = process.communicate(timeout=10)
            self.assertEqual(2, len(pids), stdout + stderr)
            self._result_from_output(stdout)
            for pid in pids:
                self._assert_windows_process_exited(int(pid))

    def _assert_windows_process_exited(self, pid: int) -> None:
        import _winapi

        try:
            handle = _winapi.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
        except OSError as error:
            if error.winerror != 87:  # ERROR_INVALID_PARAMETER: PID no longer exists.
                raise
        else:
            try:
                self.assertEqual(0, _winapi.WaitForSingleObject(handle, 3000))
            finally:
                _winapi.CloseHandle(handle)

    @unittest.skipUnless(WINDOWS, "requires Windows PowerShell")
    def test_windows_launcher_accepts_quoted_delimiter(self) -> None:
        powershell = shutil.which("powershell.exe")
        self.assertIsNotNone(powershell)
        completed = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-Command",
             "& $env:EXEC_KIT_TEST_LAUNCHER '--' $env:EXEC_KIT_PYTHON "
             "$env:EXEC_KIT_TEST_FIXTURE success; exit $LASTEXITCODE"],
            cwd=ROOT,
            env={
                **os.environ,
                "EXEC_KIT_PYTHON": sys.executable,
                "EXEC_KIT_TEST_LAUNCHER": str(ROOT / "run-command.ps1"),
                "EXEC_KIT_TEST_FIXTURE": str(FIXTURE),
            },
            capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(0, completed.returncode, completed.stdout + completed.stderr)
        self._result(completed)

    @unittest.skipUnless(WINDOWS, "requires Windows PowerShell")
    def test_windows_launcher_preserves_argv_and_exit_code(self) -> None:
        powershell = shutil.which("powershell.exe")
        self.assertIsNotNone(powershell)
        literals = ["", 'literal "quote"', "C:\\with spaces\\", "a&b", "\u0417"]
        arguments = ["--", sys.executable, str(FIXTURE), "observe", *literals]
        with tempfile.TemporaryDirectory() as temporary:
            cwd = Path(temporary) / "\u043a\u0430\u0442\u0430\u043b\u043e\u0433 with spaces"
            cwd.mkdir()
            completed = subprocess.run(
                [powershell, "-NoProfile", "-NonInteractive", "-Command",
                 "$childArgs = ConvertFrom-Json -InputObject $env:EXEC_KIT_TEST_ARGV; "
                 "& $env:EXEC_KIT_TEST_LAUNCHER @childArgs; exit $LASTEXITCODE"],
                cwd=cwd,
                env={
                    **os.environ,
                    "EXEC_KIT_PYTHON": sys.executable,
                    "EXEC_KIT_TEST_LAUNCHER": str(ROOT / "run-command.ps1"),
                    "EXEC_KIT_TEST_ARGV": json.dumps(arguments),
                },
                capture_output=True, encoding="utf-8", timeout=10,
            )
            self.assertEqual(7, completed.returncode, completed.stdout + completed.stderr)
            result = self._result(completed)
            output = json.loads(Path(result["artifacts"]["stdout"]).read_text(encoding="utf-8"))
            self.assertEqual(str(cwd.resolve()), output["cwd"])
            self.assertEqual(literals, output["args"])

    @unittest.skipUnless(WINDOWS, "requires Windows executable resolution")
    def test_windows_honors_case_insensitive_path_and_rejects_command_scripts(self) -> None:
        executable = Path(sys.executable)
        completed = self._run(
            "--env", f"Path={executable.parent}", "--",
            executable.stem, str(FIXTURE), "success",
        )
        self.assertEqual(0, completed.returncode, completed.stdout)
        self._result(completed)
        with tempfile.TemporaryDirectory() as temporary:
            script = Path(temporary) / "script.cmd"
            script.write_text("@echo unexpected", encoding="ascii")
            rejected = self._run("--", str(script))
        self.assertEqual(2, rejected.returncode, rejected.stdout)
        self.assertIn("[invalid_executable]", rejected.stdout)
        self.assertNotIn("[run-command] artifacts:", rejected.stdout)

    @unittest.skipUnless(hasattr(os, "killpg"), "requires POSIX process groups")
    def test_leftover_child_is_killed_and_reported_as_containment_failure(self) -> None:
        completed = self._run(
            "--", sys.executable, str(FIXTURE), "leak", timeout=10.0
        )

        self.assertEqual(125, completed.returncode, completed.stderr)
        result = self._result(completed)
        child_pid = int(Path(result["artifacts"]["stdout"]).read_text().strip())
        for _ in range(50):
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            self.fail(f"leaked child is still present: {child_pid}")
        self.assertEqual("process_leak", result["terminationReason"])
        self.assertTrue(result["cleanup"]["complete"])
        self.assertIsInstance(result["cleanup"]["processGroupId"], int)
        self.assertFalse(result["cleanup"]["processGroupExists"])
        self.assertEqual("process_leak", result["cleanup"]["trigger"])
        self.assertIn(
            "[run-command] cleanup: reason=process_leak",
            completed.stdout,
        )

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_process_snapshot_preserves_full_command(self) -> None:
        ps_result = subprocess.CompletedProcess(
            args=["/bin/ps"],
            returncode=0,
            stdout=(
                " 101  100  101 S  00:12 java -jar worker.jar --profile integration\n"
                " 102  101  101 R  00:03 python3 worker.py --token value\n"
                " 201  200  201 S  01:00 unrelated --argument\n"
            ),
            stderr="",
        )
        with mock.patch.object(
            RUNNER_MODULE.subprocess, "run", return_value=ps_result
        ):
            members, error = RUNNER_MODULE._snapshot_process_group(101)

        self.assertIsNone(error)
        self.assertEqual(
            [
                {
                    "pid": 101,
                    "ppid": 100,
                    "pgid": 101,
                    "state": "S",
                    "elapsed": "00:12",
                    "command": "java -jar worker.jar --profile integration",
                },
                {
                    "pid": 102,
                    "ppid": 101,
                    "pgid": 101,
                    "state": "R",
                    "elapsed": "00:03",
                    "command": "python3 worker.py --token value",
                },
            ],
            members,
        )

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_snapshot_failure_does_not_block_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            RUNNER_MODULE, "TEMP_LOGS_ROOT", Path(temporary) if WINDOWS else Path(temporary) / "artifacts"
        ), mock.patch.object(
            RUNNER_MODULE,
            "_snapshot_process_group",
            return_value=([], "snapshot_timeout"),
        ):
            exit_code, stdout, stderr = self._invoke_module(
                [
                    "--timeout-sec",
                    "0.5",
                    "--",
                    sys.executable,
                    str(FIXTURE),
                    "sleep",
                ]
            )
            result = self._result_from_output(stdout)

        self.assertEqual(124, exit_code, stdout)
        self.assertTrue(result["cleanup"]["complete"])
        self.assertEqual("snapshot_timeout", result["cleanup"]["snapshotError"])
        self.assertEqual([], result["cleanup"]["detectedMembers"])
        self.assertIn("members=?", stdout)
        self.assertEqual("", stderr)

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_cleanup_escalation_records_sigkill(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            RUNNER_MODULE, "TEMP_LOGS_ROOT", Path(temporary) if WINDOWS else Path(temporary) / "artifacts"
        ), mock.patch.object(
            RUNNER_MODULE, "TERMINATION_GRACE_SEC", 0.1
        ), mock.patch.object(
            RUNNER_MODULE,
            "_snapshot_process_group",
            return_value=([], None),
        ):
            exit_code, stdout, stderr = self._invoke_module(
                [
                    "--timeout-sec",
                    "0.5",
                    "--",
                    sys.executable,
                    str(FIXTURE),
                    "ignore-term",
                ]
            )
            result = self._result_from_output(stdout)

        self.assertEqual(124, exit_code, stdout)
        self.assertTrue(result["cleanup"]["complete"])
        self.assertTrue(result["cleanup"]["termSent"])
        self.assertTrue(result["cleanup"]["killSent"])
        self.assertIn("signals=TERM,KILL", stdout)
        self.assertIn("fixture-ignoring-term", stdout)
        self.assertEqual("", stderr)

    def test_output_limit_is_combined_bounded_and_recorded(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            RUNNER_MODULE, "TEMP_LOGS_ROOT", Path(temporary) if WINDOWS else Path(temporary) / "artifacts"
        ), mock.patch.object(RUNNER_MODULE, "OUTPUT_LIMIT_BYTES", 1024):
            exit_code, stdout, stderr = self._invoke_module(
                ["--", sys.executable, str(FIXTURE), "output", "4096"]
            )
            result = self._result_from_output(stdout)

        self.assertEqual(125, exit_code, stdout)
        self.assertEqual("", stderr)
        self.assertEqual("output_limit", result["terminationReason"])
        self.assertTrue(result["output"]["limitExceeded"])
        self.assertEqual(1024, result["output"]["stdout"]["loggedBytes"])

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_external_signals_are_recorded_and_forwarded_to_cleanup(self) -> None:
        for received_signal in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            with self.subTest(signal=received_signal):
                process = subprocess.Popen(
                    [
                        str(RUNNER),
                        "--",
                        sys.executable,
                        str(FIXTURE),
                        "sleep",
                    ],
                    cwd=ROOT,
                    env=os.environ,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                assert process.stdout is not None
                first_line = process.stdout.readline()
                self.assertIn("[run-command] artifacts:", first_line)
                os.kill(process.pid, received_signal)
                remaining_stdout, stderr = process.communicate(timeout=10.0)
                stdout = first_line + remaining_stdout
                result = self._result_from_output(stdout)

                self.assertEqual(128 + received_signal, process.returncode, stdout)
                self.assertEqual("interrupted", result["terminationReason"])
                self.assertEqual(received_signal, result["receivedSignal"])
                self.assertTrue(result["cleanup"]["complete"])
                self.assertEqual("", stderr)

    def test_signal_handlers_are_armed_before_initial_manifest_write(self) -> None:
        previous = signal.getsignal(signal.SIGTERM)
        observed_handlers: list[object] = []
        original_write = RUNNER_MODULE._write_json_atomic

        def inspect_handler(path: Path, payload: dict[str, object]) -> None:
            observed_handlers.append(signal.getsignal(signal.SIGTERM))
            original_write(path, payload)

        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            RUNNER_MODULE, "TEMP_LOGS_ROOT", Path(temporary) if WINDOWS else Path(temporary) / "artifacts"
        ), mock.patch.object(
            RUNNER_MODULE,
            "_write_json_atomic",
            side_effect=inspect_handler,
        ):
            exit_code, stdout, stderr = self._invoke_module(
                ["--", sys.executable, str(FIXTURE), "success"]
            )
            self._result_from_output(stdout)

        self.assertEqual(0, exit_code, stdout)
        self.assertEqual("", stderr)
        self.assertGreaterEqual(len(observed_handlers), 2)
        self.assertTrue(all(callable(handler) for handler in observed_handlers))
        self.assertEqual(previous, signal.getsignal(signal.SIGTERM))

    def test_artifact_root_conflicts_are_compact_operational_errors(self) -> None:
        for conflict_kind in (("file",) if WINDOWS else ("file", "symlink")):
            with self.subTest(
                conflict_kind=conflict_kind
            ), tempfile.TemporaryDirectory() as temporary:
                temporary_path = Path(temporary)
                conflict = temporary_path / "artifacts"
                if conflict_kind == "file":
                    conflict.write_text("occupied", encoding="utf-8")
                else:
                    target = temporary_path / "target"
                    target.mkdir()
                    conflict.symlink_to(target, target_is_directory=True)
                with mock.patch.object(
                    RUNNER_MODULE, "TEMP_LOGS_ROOT", conflict
                ):
                    exit_code, stdout, stderr = self._invoke_module(
                        ["--", sys.executable]
                    )

                self.assertEqual(126, exit_code, stdout)
                self.assertIn(
                    "run-command: error [artifact_directory_unavailable]:",
                    stdout,
                )
                self.assertIn("run-command: fix:", stdout)
                self.assertNotIn("Traceback", stdout + stderr)
                self.assertEqual("", stderr)

    def test_log_creation_failure_preserves_final_manifest(self) -> None:
        error = RUNNER_MODULE.OperationalError(
            "output log could not be created",
            code="artifact_write_failed",
            fix="check temporary-directory permissions and available disk space",
        )
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            RUNNER_MODULE, "TEMP_LOGS_ROOT", Path(temporary) if WINDOWS else Path(temporary) / "artifacts"
        ), mock.patch.object(
            RUNNER_MODULE, "_open_private_binary", side_effect=error
        ):
            exit_code, stdout, stderr = self._invoke_module(
                ["--", sys.executable, str(FIXTURE), "success"]
            )
            result = self._result_from_output(stdout)

        self.assertEqual(125, exit_code, stdout)
        self.assertEqual("artifact_write_failed", result["terminationReason"])
        self.assertEqual("failed", result["status"])
        self.assertEqual("artifact_write_failed", result["operationalError"]["code"])
        self.assertIn("run-command: error [artifact_write_failed]:", stdout)
        self.assertNotIn("Traceback", stdout + stderr)
        self.assertEqual("", stderr)

    def test_manifest_write_failure_is_compact_without_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            RUNNER_MODULE, "TEMP_LOGS_ROOT", Path(temporary) if WINDOWS else Path(temporary) / "artifacts"
        ), mock.patch.object(
            RUNNER_MODULE.os, "replace", side_effect=OSError("simulated failure")
        ):
            exit_code, stdout, stderr = self._invoke_module(
                ["--", sys.executable, str(FIXTURE), "success"]
            )

        self.assertEqual(125, exit_code, stdout)
        self.assertIn("run-command: error [artifact_write_failed]:", stdout)
        self.assertIn("run-command: fix:", stdout)
        self.assertNotIn("simulated failure", stdout)
        self.assertNotIn("Traceback", stdout + stderr)
        self.assertEqual("", stderr)

    def test_process_start_failure_is_normalized_and_manifested(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            RUNNER_MODULE, "TEMP_LOGS_ROOT", Path(temporary) if WINDOWS else Path(temporary) / "artifacts"
        ), mock.patch.object(
            RUNNER_MODULE,
            "_start_child",
            side_effect=OSError("simulated start race"),
        ):
            exit_code, stdout, stderr = self._invoke_module(
                ["--", sys.executable, str(FIXTURE), "success"]
            )
            result = self._result_from_output(stdout)

        self.assertEqual(126, exit_code, stdout)
        self.assertEqual("process_start_failed", result["terminationReason"])
        self.assertEqual("failed", result["status"])
        self.assertIn("run-command: error [process_start_failed]:", stdout)
        self.assertNotIn("simulated start race", stdout)
        self.assertNotIn("Traceback", stdout + stderr)
        self.assertEqual("", stderr)

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_cleanup_failure_keeps_timeout_as_the_trigger(self) -> None:
        original_cleanup = RUNNER_MODULE._terminate_process_group

        def cleanup_but_report_failure(
            process: subprocess.Popen[bytes], *, trigger: str
        ) -> object:
            report = original_cleanup(process, trigger=trigger)
            report.complete = False
            return report

        with tempfile.TemporaryDirectory() as temporary, mock.patch.object(
            RUNNER_MODULE, "TEMP_LOGS_ROOT", Path(temporary) if WINDOWS else Path(temporary) / "artifacts"
        ), mock.patch.object(
            RUNNER_MODULE,
            "_terminate_process_group",
            side_effect=cleanup_but_report_failure,
        ):
            exit_code, stdout, stderr = self._invoke_module(
                [
                    "--timeout-sec",
                    "0.05",
                    "--",
                    sys.executable,
                    str(FIXTURE),
                    "sleep",
                ]
            )
            result = self._result_from_output(stdout)

        self.assertEqual(125, exit_code, stdout)
        self.assertEqual("timeout", result["terminationReason"])
        self.assertEqual("cleanup_failed", result["status"])
        self.assertFalse(result["cleanup"]["complete"])
        self.assertEqual("", stderr)

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_cleanup_waits_only_within_absolute_deadline(self) -> None:
        class FakeProcess:
            pid = 424242

            def __init__(self) -> None:
                self.wait_timeouts: list[float | None] = []

            def poll(self) -> None:
                return None

            def wait(self, timeout: float | None = None) -> None:
                self.wait_timeouts.append(timeout)
                raise subprocess.TimeoutExpired("fake", timeout)

        process = FakeProcess()
        clock = [0.0]
        killed = [False]

        def fake_signal(_pgid: int, sent_signal: int) -> bool:
            if sent_signal == signal.SIGKILL:
                killed[0] = True
            return True

        def fake_group_exists(_pgid: int) -> bool:
            return not killed[0]

        def fake_sleep(duration: float) -> None:
            clock[0] += duration

        with mock.patch.object(
            RUNNER_MODULE.time, "monotonic", side_effect=lambda: clock[0]
        ), mock.patch.object(
            RUNNER_MODULE.time, "sleep", side_effect=fake_sleep
        ), mock.patch.object(
            RUNNER_MODULE, "_signal_process_group", side_effect=fake_signal
        ), mock.patch.object(
            RUNNER_MODULE, "_process_group_exists", side_effect=fake_group_exists
        ), mock.patch.object(
            RUNNER_MODULE, "_snapshot_process_group", return_value=([], None)
        ):
            report = RUNNER_MODULE._terminate_process_group(
                process,
                trigger="test_cleanup",
            )

        self.assertFalse(report.complete)
        self.assertEqual("test_cleanup", report.trigger)
        self.assertTrue(report.term_sent)
        self.assertTrue(report.kill_sent)
        self.assertFalse(report.process_group_exists)
        self.assertEqual(1, len(process.wait_timeouts))
        self.assertIsNotNone(process.wait_timeouts[0])
        assert process.wait_timeouts[0] is not None
        self.assertLessEqual(process.wait_timeouts[0], RUNNER_MODULE.KILL_SETTLE_SEC)
        self.assertLessEqual(
            clock[0],
            RUNNER_MODULE.TERMINATION_GRACE_SEC
            + RUNNER_MODULE.KILL_SETTLE_SEC,
        )

    @unittest.skipIf(WINDOWS, "requires POSIX behavior")
    def test_incomplete_cleanup_captures_remaining_members(self) -> None:
        class FakeProcess:
            pid = 424242

        detected = [
            {
                "pid": 424243,
                "ppid": 424242,
                "pgid": 424242,
                "state": "S",
                "elapsed": "00:01",
                "command": "java -jar worker.jar",
            }
        ]
        remaining = [
            {
                **detected[0],
                "state": "D",
                "elapsed": "00:04",
            }
        ]
        with mock.patch.object(
            RUNNER_MODULE,
            "_snapshot_process_group",
            side_effect=[(detected, None), (remaining, None)],
        ), mock.patch.object(
            RUNNER_MODULE,
            "_signal_process_group",
            return_value=True,
        ), mock.patch.object(
            RUNNER_MODULE,
            "_wait_for_process_group_exit",
            return_value=False,
        ), mock.patch.object(
            RUNNER_MODULE,
            "_wait_for_process_exit",
            return_value=False,
        ), mock.patch.object(
            RUNNER_MODULE,
            "_process_group_exists",
            return_value=True,
        ):
            report = RUNNER_MODULE._terminate_process_group(
                FakeProcess(),
                trigger="process_leak",
            )

        self.assertFalse(report.complete)
        self.assertTrue(report.process_group_exists)
        self.assertEqual(detected, report.detected_members)
        self.assertEqual(remaining, report.remaining_members)
        self.assertIsNone(report.remaining_snapshot_error)


if __name__ == "__main__":
    unittest.main()
