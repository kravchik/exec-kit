#!/bin/sh
set -eu

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
PYTHON=

supports_runner() {
    "$1" -I -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' \
        </dev/null >/dev/null 2>&1
}

if command -v python3 >/dev/null 2>&1; then
    SYSTEM_PYTHON=$(command -v python3)
    if supports_runner "$SYSTEM_PYTHON"; then
        PYTHON="$SYSTEM_PYTHON"
    fi
fi

if [ -z "$PYTHON" ]; then
    printf '%s\n' 'run-command: error [python_unavailable]: Python 3.10 or newer is required'
    printf '%s\n' 'run-command: fix: install Python 3.10+ and expose python3 on PATH'
    exit 126
fi

exec "$PYTHON" -I "$SCRIPT_DIR/run-command.py" "$@"
