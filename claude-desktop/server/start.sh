#!/bin/sh
# Start the installed Creek for the vault chosen in Claude Desktop.
#
# An app opened from the Dock does not get the terminal's PATH, so Creek is
# looked for where its installer puts it as well. What goes to stderr here is
# what Claude Desktop shows in the extension's log.

set -eu

PATH="${XDG_BIN_HOME:-$HOME/.local/bin}:$PATH"
export PATH

if ! command -v creek-tools-mcp >/dev/null 2>&1; then
    echo "Creek is not installed on this computer. Install it first:" >&2
    echo "https://github.com/Geoffe-Ga/Creek-Vault/blob/main/creek-tools/docs/getting-started.md" >&2
    exit 1
fi
exec creek-tools-mcp --vault "$1"
