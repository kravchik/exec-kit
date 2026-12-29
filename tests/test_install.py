from __future__ import annotations

import os
from pathlib import Path
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
INSTALLER = ROOT / "install.sh"


@unittest.skipIf(os.name == "nt", "requires the POSIX installer")
class InstallTests(unittest.TestCase):
    def test_installs_and_updates_runnable_command_under_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            prefix = Path(temporary) / "prefix with spaces"

            for _ in range(2):
                completed = subprocess.run(
                    [str(INSTALLER), "--prefix", str(prefix)],
                    cwd=ROOT,
                    env=os.environ,
                    text=True,
                    capture_output=True,
                    check=False,
                    timeout=10.0,
                )
                self.assertEqual(0, completed.returncode, completed.stderr)

            command = prefix / "bin" / "run-command"
            implementation = prefix / "libexec" / "ag-scripts"
            self.assertTrue(command.is_file())
            self.assertTrue(os.access(command, os.X_OK))
            self.assertTrue((implementation / "run-command.sh").is_file())
            self.assertTrue((implementation / "run-command.py").is_file())

            help_result = subprocess.run(
                [str(command), "--help"],
                cwd=temporary,
                env=os.environ,
                text=True,
                capture_output=True,
                check=False,
                timeout=10.0,
            )
            self.assertEqual(0, help_result.returncode, help_result.stderr)
            self.assertIn(
                "usage: run-command [OPTIONS] -- COMMAND [ARG ...]",
                help_result.stdout,
            )


if __name__ == "__main__":
    unittest.main()
