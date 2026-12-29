# macOS setup

The runner requires Python 3.10 or newer on `PATH` as `python3`.

From the `exec-kit` checkout, run the installer and add its `bin`
directory to your shell's `PATH`.

```sh
./install.sh
export PATH="$HOME/.local/bin:$PATH"
run-command --help
```

Add the export to your shell startup file to keep it for future sessions.
The installer puts the launcher in `~/.local/bin` and the implementation
in `~/.local/libexec/ag-scripts`. Re-run the installer to update both.

To use a different directory, run `./install.sh --prefix /path/to/prefix`
and add that prefix's `bin` directory to `PATH`. The same installer also
works on Linux.

## Run the test suite

From the checkout:

```sh
python3 -m unittest discover -v
```

[Usage](README.md)
