#!/bin/sh
# Install one numbered release of Creek, or update to it.
#
#   curl -LsSf https://github.com/Geoffe-Ga/Creek-Vault/releases/latest/download/install.sh | sh
#
# What it does, all inside your own user account:
#   1. installs uv (https://docs.astral.sh/uv/), which brings its own Python,
#      if you don't have it;
#   2. downloads this release and checks that the download is whole;
#   3. installs Creek with the exact package versions the release was tested
#      with, in a folder of its own;
#   4. runs `creek doctor`.
# It never uses sudo and never touches a vault. To remove Creek again:
# `uv tool uninstall creek-tools`.
#
# The release workflow fills in the version; the copy in the repository has
# none and says so. CREEK_RELEASE_URL points the script at another folder
# holding the same files, which is how the install test runs it.

set -eu

CREEK_VERSION="@CREEK_VERSION@"
UV_VERSION="0.13.4"
PYTHON_VERSION="3.12"

say() { printf '%s\n' "$*"; }
stop() { printf 'Creek was not installed: %s\n' "$*" >&2; exit 1; }

# The library that compares notes publishes Mac builds only for Apple chips on
# macOS 14 and later, so an older Mac is told here rather than after a long
# download.
check_computer() {
    case "$(uname -s)" in
        Darwin)
            [ "$(uname -m)" = "arm64" ] \
                || stop "it needs a Mac with an Apple chip (M1 or later)."
            major="$(sw_vers -productVersion | cut -d. -f1)"
            [ "$major" -ge 14 ] \
                || stop "it needs macOS 14 or later; this Mac has $(sw_vers -productVersion)."
            ;;
        Linux) ;;
        *) stop "it runs on macOS and Linux only." ;;
    esac
}

check_download() {
    if command -v shasum >/dev/null 2>&1; then
        shasum -a 256 -c SHA256SUMS >/dev/null
    else
        sha256sum -c SHA256SUMS >/dev/null
    fi || stop "a downloaded file is damaged. Please run the installer again."
}

get_uv() {
    if command -v uv >/dev/null 2>&1; then
        return
    fi
    say "Installing uv $UV_VERSION, which Creek uses to install itself..."
    curl -LsSf "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-installer.sh" \
        -o "$work/uv-install.sh" \
        || stop "uv could not be downloaded. Check your internet connection."
    sh "$work/uv-install.sh" --quiet || stop "uv could not be installed."
    PATH="${XDG_BIN_HOME:-$HOME/.local/bin}:$PATH"
    export PATH
    command -v uv >/dev/null 2>&1 || stop "uv was installed but cannot be found."
}

main() {
    case "$CREEK_VERSION" in
        @*) stop "this copy has no version. Use the one from a release page:
https://github.com/Geoffe-Ga/Creek-Vault/releases" ;;
    esac
    check_computer

    url="${CREEK_RELEASE_URL:-https://github.com/Geoffe-Ga/Creek-Vault/releases/download/v$CREEK_VERSION}"
    wheel="creek_tools-$CREEK_VERSION-py3-none-any.whl"
    work="$(mktemp -d)"
    trap 'rm -rf "$work"' EXIT

    say "Downloading Creek $CREEK_VERSION..."
    for file in "$wheel" constraints.txt SHA256SUMS; do
        curl -LsSf "$url/$file" -o "$work/$file" \
            || stop "$file could not be downloaded. Check your internet connection."
    done
    (cd "$work" && check_download)

    get_uv
    say "Installing Creek. The first time takes a few minutes..."
    uv tool install --quiet --force --python "$PYTHON_VERSION" \
        --constraints "$work/constraints.txt" \
        "creek-tools[all] @ file://$work/$wheel" \
        || stop "the packages could not be installed. The lines above say why."
    uv tool update-shell >/dev/null 2>&1 || true

    creek="$(uv tool dir --bin)/creek"
    say ""
    "$creek" doctor || stop "the check above found a problem."
    say ""
    say "Creek is installed. Open a new terminal window, then make a vault:"
    say "  creek init --vault ~/Obsidian/Creek-Vault"
    say "  creek doctor --vault ~/Obsidian/Creek-Vault"
}

# Last, and in a function: a download that is cut off runs nothing.
main
