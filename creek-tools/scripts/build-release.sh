#!/usr/bin/env bash
# scripts/build-release.sh - Build the files one numbered release is made of
# Usage: ./scripts/build-release.sh <output-dir>
#
# Writes the wheel, constraints.txt (every package version from uv.lock),
# install.sh stamped with the version, SHA256SUMS over the first two, and the
# Claude Desktop extension, creek.mcpb.
# The release workflow and the install test both call this, so what is tested
# is what is published.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_ROOT="$(dirname "$SCRIPT_DIR")"

if [[ $# -ne 1 ]]; then
    echo "Usage: $(basename "$0") <output-dir>" >&2
    exit 2
fi
mkdir -p "$1"
OUT="$(cd "$1" && pwd)"
cd "$PROJECT_ROOT"

VERSION="$(uv version --short --frozen)"
WHEEL="creek_tools-$VERSION-py3-none-any.whl"

uv build --quiet --wheel --out-dir "$OUT" .
rm -f "$OUT/.gitignore"
uv export --quiet --locked --all-extras --no-emit-project --no-hashes \
    --output-file "$OUT/constraints.txt"
sed "s/@CREEK_VERSION@/$VERSION/" ../install.sh > "$OUT/install.sh"
chmod +x "$OUT/install.sh"

# The name has no version in it, so releases/latest/download/creek.mcpb is a
# link that keeps working.
STAGE="$(mktemp -d)"
trap 'rm -rf "$STAGE"' EXIT
cp -R ../claude-desktop/server "$STAGE/server"
sed "s/@CREEK_VERSION@/$VERSION/" ../claude-desktop/manifest.json > "$STAGE/manifest.json"
rm -f "$OUT/creek.mcpb"
(cd "$STAGE" && python3 -m zipfile -c "$OUT/creek.mcpb" manifest.json server/)

cd "$OUT"
if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$WHEEL" constraints.txt > SHA256SUMS
else
    shasum -a 256 "$WHEEL" constraints.txt > SHA256SUMS
fi
echo "$VERSION"
