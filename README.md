# exec-kit

`run-command` runs a command in the current directory, enforces a timeout,
and saves stdout, stderr, and the result as run artifacts.

[macOS setup](SETUP-macos.md) · [Windows setup](SETUP-windows.md)

## Run a command

### macOS

```sh
run-command --timeout-sec 120 -- git --version
```

### Windows PowerShell

```powershell
run-command.ps1 --timeout-sec 120 '--' git.exe --version
```

Put runner options before the delimiter. Quote `'--'` when calling the
PowerShell script so the delimiter reaches the runner. The runner prints
the artifact directory when the command starts.

[Command reference](docs/run-command.md)
