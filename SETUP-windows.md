# Windows setup

Use Windows 10 or newer, PowerShell, and CPython 3.13 or newer. Add
`python.exe` to `PATH` or set `EXEC_KIT_PYTHON` to its full path.

```powershell
$env:EXEC_KIT_PYTHON = 'C:\path\to\python.exe'
```

From the `exec-kit` checkout, check that the launcher works.

```powershell
.\run-command.ps1 --help
```

Add the checkout directory to your user `PATH` to call `run-command.ps1`
from other directories. You can also invoke the script by its full path.

For automation that needs to control the supervisor process directly,
invoke Python without the PowerShell launcher.

```powershell
& 'C:\path\to\python.exe' -I -X utf8 'C:\path\to\exec-kit\run-command.py' -- git.exe --version
```

## Run the test suite

From the checkout, use the same Python interpreter you selected for the runner.

```powershell
python.exe -m unittest discover -v
```

If you set `EXEC_KIT_PYTHON`, run `& $env:EXEC_KIT_PYTHON -m unittest discover -v`.

[Usage](README.md)
