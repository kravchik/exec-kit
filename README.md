# exec-kit

Shared command-execution utilities for coding agents and approval systems.

## Installation

Install the public command under `~/.local`:

```sh
./install.sh
```

This creates `~/.local/bin/run-command` and keeps its implementation under
`~/.local/libexec/ag-scripts`. Re-run the installer after changing the runner;
files are replaced atomically. To use another location:

```sh
./install.sh --prefix /path/to/prefix
```

The prefix's `bin` directory must be on `PATH` for bare `run-command` calls.

## run-command

`run-command` executes one literal argv command without a shell, applies
bounded runtime and output policies, captures private per-run artifacts, and
cleans up the child process group.

```sh
cd /path/to/project
run-command -- command arg1 arg2
```

The child always runs in the invocation directory. The runner is a transport
and containment layer, not an authorization policy. See
[`docs/run-command.md`](docs/run-command.md) for the complete contract.

## Tests

```sh
python3 -m unittest discover -v
```
