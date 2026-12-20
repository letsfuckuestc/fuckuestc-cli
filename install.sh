#!/bin/sh
set -eu

FUCKUESTC_WHEEL_URL="${FUCKUESTC_WHEEL_URL:-https://fuckuestc.com/cli/fuckuestc_cli-0.1.2-py3-none-any.whl}"
WHEEL_BASE_URL="${FUCKUESTC_WHEEL_URL%/*}"
WHEEL_FILENAME="${FUCKUESTC_WHEEL_URL##*/}"
WHEEL_FILENAME="${WHEEL_FILENAME%%\?*}"
FUCKUESTC_SHA256SUMS_URL="${FUCKUESTC_SHA256SUMS_URL:-${WHEEL_BASE_URL}/SHA256SUMS}"

if [ -z "$WHEEL_FILENAME" ]; then
    printf 'Error: Could not determine wheel filename from %s\n' "$FUCKUESTC_WHEEL_URL" >&2
    exit 1
fi

if ! command -v curl >/dev/null 2>&1; then
    printf 'Error: curl is required to install fu (fuckuestc-cli).\n' >&2
    exit 1
fi

TMP_DIR=""
cleanup() {
    if [ -n "${TMP_DIR:-}" ] && [ -d "$TMP_DIR" ]; then
        rm -rf "$TMP_DIR"
    fi
}
trap cleanup EXIT
trap 'cleanup; exit 130' INT
trap 'cleanup; exit 143' TERM

compute_sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        sha256sum "$1" | awk '{print $1}'
    elif command -v shasum >/dev/null 2>&1; then
        shasum -a 256 "$1" | awk '{print $1}'
    elif command -v python3 >/dev/null 2>&1; then
        python3 -c 'import hashlib, pathlib, sys; print(hashlib.sha256(pathlib.Path(sys.argv[1]).read_bytes()).hexdigest())' "$1"
    else
        printf 'Error: sha256sum, shasum, or python3 is required to verify SHA-256 checksums.\n' >&2
        return 1
    fi
}

find_uv() {
    if command -v uv >/dev/null 2>&1; then
        command -v uv
        return 0
    fi
    if [ -n "${HOME:-}" ] && [ -x "${HOME}/.local/bin/uv" ]; then
        printf '%s\n' "${HOME}/.local/bin/uv"
        return 0
    fi
    if [ -n "${CARGO_HOME:-}" ] && [ -x "${CARGO_HOME}/bin/uv" ]; then
        printf '%s\n' "${CARGO_HOME}/bin/uv"
        return 0
    fi
    if [ -n "${HOME:-}" ] && [ -x "${HOME}/.cargo/bin/uv" ]; then
        printf '%s\n' "${HOME}/.cargo/bin/uv"
        return 0
    fi
    return 1
}

TMP_DIR="$(mktemp -d)"
CHECKSUMS_FILE="${TMP_DIR}/SHA256SUMS"
WHEEL_FILE="${TMP_DIR}/${WHEEL_FILENAME}"

printf '==> Downloading SHA256SUMS from %s ...\n' "$FUCKUESTC_SHA256SUMS_URL"
curl --connect-timeout 10 --max-time 30 -fsSL "$FUCKUESTC_SHA256SUMS_URL" -o "$CHECKSUMS_FILE"

EXPECTED_SHA256="$(awk -v target="$WHEEL_FILENAME" '$2 == target || $2 == ("*" target) { print tolower($1); exit }' "$CHECKSUMS_FILE")"
if [ "${#EXPECTED_SHA256}" -ne 64 ]; then
    printf 'Error: Could not find valid SHA-256 checksum for %s in %s\n' "$WHEEL_FILENAME" "$FUCKUESTC_SHA256SUMS_URL" >&2
    exit 1
fi
case "$EXPECTED_SHA256" in
    *[!0-9a-f]*)
        printf 'Error: Invalid SHA-256 checksum format for %s: %s\n' "$WHEEL_FILENAME" "$EXPECTED_SHA256" >&2
        exit 1
        ;;
esac

printf '==> Downloading %s ...\n' "$FUCKUESTC_WHEEL_URL"
curl --connect-timeout 10 --max-time 120 -fsSL "$FUCKUESTC_WHEEL_URL" -o "$WHEEL_FILE"

ACTUAL_SHA256="$(compute_sha256 "$WHEEL_FILE")"
ACTUAL_SHA256="$(printf '%s' "$ACTUAL_SHA256" | tr '[:upper:]' '[:lower:]')"
if [ "$ACTUAL_SHA256" != "$EXPECTED_SHA256" ]; then
    printf 'Error: SHA-256 checksum mismatch for %s\n' "$WHEEL_FILENAME" >&2
    printf '  Expected: %s\n' "$EXPECTED_SHA256" >&2
    printf '  Actual:   %s\n' "$ACTUAL_SHA256" >&2
    exit 1
fi
printf '==> Verified SHA-256 checksum for %s\n' "$WHEEL_FILENAME"

if ! UV_BIN="$(find_uv)"; then
    printf '==> uv not found; installing uv...\n' >&2
    curl --connect-timeout 10 --max-time 60 -LsSf https://astral.sh/uv/install.sh | sh
    if ! UV_BIN="$(find_uv)"; then
        printf 'Error: uv was installed, but the uv binary could not be located.\n' >&2
        exit 1
    fi
fi

printf '==> Installing fu (fuckuestc-cli) from verified wheel %s ...\n' "$WHEEL_FILENAME"
"$UV_BIN" tool install --force --reinstall --refresh "$WHEEL_FILE"

TARGET_BIN_DIR="${UV_TOOL_BIN_DIR:-${HOME}/.local/bin}"
FU_BIN="${TARGET_BIN_DIR}/fu"
if [ ! -x "$FU_BIN" ] && command -v fu >/dev/null 2>&1; then
    FU_BIN="$(command -v fu)"
fi

VERSION_STR="$("$FU_BIN" --version 2>/dev/null || printf 'fu (fuckuestc-cli) 0.1.2')"

printf '\n============================================================\n'
printf '  Installed: %s (commands: fu, fuckuestc)\n' "$VERSION_STR"
printf '============================================================\n'

case ":${PATH:-}:" in
    *":${TARGET_BIN_DIR}:"*)
        ;;
    *)
        printf '\n[PATH Hint] %s is not in your current PATH. Add it to your shell profile:\n' "$TARGET_BIN_DIR"
        if [ -n "${HOME:-}" ] && [ "$TARGET_BIN_DIR" = "${HOME}/.local/bin" ]; then
            printf "  export PATH=\"\$HOME/.local/bin:\$PATH\"\n"
        else
            printf "  export PATH=\"%s:\$PATH\"\n" "$TARGET_BIN_DIR"
        fi
        ;;
esac

printf '\nQuickstart:\n'
printf '  fu auth login             # Unified Account OAuth login (browser PKCE or terminal Device Code)\n'
printf '  fu bbs latest             # Browse latest archived UESTC BBS threads\n'
printf '  fu wiki artifact list     # Browse Campus Wiki / Hepan slices & articles\n'
printf '  fu upgrade                # Check for updates and upgrade fu in one step\n\n'
