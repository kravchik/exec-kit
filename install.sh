#!/bin/sh
set -eu

usage() {
    cat <<'EOF'
usage: install.sh [--prefix DIRECTORY]

Install run-command for the current user.

options:
  --prefix DIRECTORY  installation prefix (default: $HOME/.local)
  -h, --help          show this help message and exit
EOF
}

PREFIX=${HOME:?HOME is not set}/.local

while [ "$#" -gt 0 ]; do
    case "$1" in
        --prefix)
            if [ "$#" -lt 2 ] || [ -z "$2" ]; then
                printf '%s\n' 'install.sh: error: --prefix requires a directory' >&2
                usage >&2
                exit 2
            fi
            PREFIX=$2
            shift 2
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            printf 'install.sh: error: unknown option: %s\n' "$1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

SOURCE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
BIN_DIR=$PREFIX/bin
LIBEXEC_DIR=$PREFIX/libexec/ag-scripts
PYTHON_TEMP=
WRAPPER_TEMP=
LAUNCHER_TEMP=

cleanup() {
    [ -z "$PYTHON_TEMP" ] || rm -f "$PYTHON_TEMP"
    [ -z "$WRAPPER_TEMP" ] || rm -f "$WRAPPER_TEMP"
    [ -z "$LAUNCHER_TEMP" ] || rm -f "$LAUNCHER_TEMP"
}
trap cleanup EXIT
trap 'exit 129' HUP
trap 'exit 130' INT
trap 'exit 143' TERM

"$SOURCE_DIR/run-command.sh" --help >/dev/null

umask 022
mkdir -p "$BIN_DIR" "$LIBEXEC_DIR"

PYTHON_TEMP=$(mktemp "$LIBEXEC_DIR/.run-command.py.XXXXXX")
WRAPPER_TEMP=$(mktemp "$LIBEXEC_DIR/.run-command.sh.XXXXXX")
LAUNCHER_TEMP=$(mktemp "$BIN_DIR/.run-command.XXXXXX")

cp "$SOURCE_DIR/run-command.py" "$PYTHON_TEMP"
cp "$SOURCE_DIR/run-command.sh" "$WRAPPER_TEMP"
cat >"$LAUNCHER_TEMP" <<'EOF'
#!/bin/sh
set -eu

BIN_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
exec "$BIN_DIR/../libexec/ag-scripts/run-command.sh" "$@"
EOF

chmod 0644 "$PYTHON_TEMP"
chmod 0755 "$WRAPPER_TEMP" "$LAUNCHER_TEMP"

mv -f "$PYTHON_TEMP" "$LIBEXEC_DIR/run-command.py"
PYTHON_TEMP=
mv -f "$WRAPPER_TEMP" "$LIBEXEC_DIR/run-command.sh"
WRAPPER_TEMP=
mv -f "$LAUNCHER_TEMP" "$BIN_DIR/run-command"
LAUNCHER_TEMP=

"$BIN_DIR/run-command" --help >/dev/null

printf 'installed: %s\n' "$BIN_DIR/run-command"
printf 'implementation: %s\n' "$LIBEXEC_DIR"
case ":${PATH-}:" in
    *":$BIN_DIR:"*) ;;
    *) printf 'note: add %s to PATH\n' "$BIN_DIR" ;;
esac
