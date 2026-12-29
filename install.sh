#!/bin/sh
set -eu

FUCKUESTC_WHEEL_URL="${FUCKUESTC_WHEEL_URL:-https://fuckuestc.com/cli/fuckuestc_cli-0.2.0-py3-none-any.whl}"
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

UV_DEFAULT_VERSION="0.13.17"
UV_VERSION="${UV_VERSION:-$UV_DEFAULT_VERSION}"
UV_DOWNLOAD_BASE_URL="${UV_DOWNLOAD_BASE_URL:-https://github.com/astral-sh/uv/releases/download}"

print_manual_uv_install_hint() {
    printf 'Please install uv manually and re-run this installer:\n' >&2
    printf '  https://docs.astral.sh/uv/getting-started/installation/\n' >&2
}

detect_uv_target() {
    os_name="$(uname -s)"
    arch_name="$(uname -m)"
    case "$os_name" in
        Linux)
            if [ -e /lib/ld-musl-x86_64.so.1 ] || [ -e /lib/ld-musl-aarch64.so.1 ]; then
                libc_name="musl"
            else
                libc_name="gnu"
            fi
            case "$arch_name" in
                x86_64|amd64)
                    printf 'x86_64-unknown-linux-%s\n' "$libc_name"
                    return 0
                    ;;
                aarch64|arm64)
                    printf 'aarch64-unknown-linux-%s\n' "$libc_name"
                    return 0
                    ;;
            esac
            ;;
        Darwin)
            case "$arch_name" in
                x86_64)
                    printf 'x86_64-apple-darwin\n'
                    return 0
                    ;;
                arm64|aarch64)
                    printf 'aarch64-apple-darwin\n'
                    return 0
                    ;;
            esac
            ;;
    esac
    return 1
}

pinned_uv_sha256() {
    case "$1" in
        x86_64-unknown-linux-gnu)
            printf 'aed32e5d7f83da8d91dc5cd266791282eb2c4d0393ae825d26786d1cf72ac55c\n'
            ;;
        aarch64-unknown-linux-gnu)
            printf '2eefc2d3869caf3d37b709ac7c06b5edf41fedae286a0c0d98f62ee20f8980b4\n'
            ;;
        x86_64-unknown-linux-musl)
            printf 'fc144c577172cbfa374cba6d7c5495007e9d176cc8eea57b028797e8cce817d5\n'
            ;;
        aarch64-unknown-linux-musl)
            printf '3dbbf7b37a9d0af4522ac710a56b76217ee99679f4aded4b1ceb6f72ee37d825\n'
            ;;
        x86_64-apple-darwin)
            printf 'eb37547e938896bcaa35fb0d7e52b41cb5f62cf4e41f5ea5cc676216e8ef25ff\n'
            ;;
        aarch64-apple-darwin)
            printf '12d7e5283a4107716389940d8b7b9eff3e5e8152edf3cf51b26d3a7b6736b4ab\n'
            ;;
        *)
            return 1
            ;;
    esac
}

install_verified_uv() {
    if ! command -v tar >/dev/null 2>&1; then
        printf 'Error: tar is required to extract the verified uv release archive.\n' >&2
        print_manual_uv_install_hint
        return 1
    fi

    if ! UV_TARGET="$(detect_uv_target)"; then
        printf 'Error: Unsupported platform for automatic uv bootstrap (%s / %s).\n' "$(uname -s)" "$(uname -m)" >&2
        print_manual_uv_install_hint
        return 1
    fi

    EXPECTED_UV_SHA256=""
    if [ -n "${UV_ARCHIVE_SHA256:-}" ]; then
        EXPECTED_UV_SHA256="$(printf '%s' "$UV_ARCHIVE_SHA256" | tr '[:upper:]' '[:lower:]')"
    elif [ "$UV_VERSION" = "$UV_DEFAULT_VERSION" ]; then
        if ! EXPECTED_UV_SHA256="$(pinned_uv_sha256 "$UV_TARGET")"; then
            printf 'Error: No pinned SHA-256 checksum available for uv target %s.\n' "$UV_TARGET" >&2
            print_manual_uv_install_hint
            return 1
        fi
    elif [ "${UV_ALLOW_UNVERIFIED_SHA256:-0}" = "1" ]; then
        printf 'Warning: UV_VERSION=%s overrides pinned version %s with UV_ALLOW_UNVERIFIED_SHA256=1; skipping uv archive checksum verification.\n' "$UV_VERSION" "$UV_DEFAULT_VERSION" >&2
    else
        printf 'Error: Overriding UV_VERSION (%s) requires UV_ARCHIVE_SHA256 (or explicit UV_ALLOW_UNVERIFIED_SHA256=1).\n' "$UV_VERSION" >&2
        print_manual_uv_install_hint
        return 1
    fi

    if [ -n "$EXPECTED_UV_SHA256" ]; then
        if [ "${#EXPECTED_UV_SHA256}" -ne 64 ]; then
            printf 'Error: Invalid UV_ARCHIVE_SHA256 length: %s\n' "$EXPECTED_UV_SHA256" >&2
            return 1
        fi
        case "$EXPECTED_UV_SHA256" in
            *[!0-9a-f]*)
                printf 'Error: Invalid UV_ARCHIVE_SHA256 format: %s\n' "$EXPECTED_UV_SHA256" >&2
                return 1
                ;;
        esac
    fi

    UV_ARCHIVE_NAME="uv-${UV_TARGET}.tar.gz"
    UV_ARCHIVE_URL="${UV_DOWNLOAD_BASE_URL}/${UV_VERSION}/${UV_ARCHIVE_NAME}"
    UV_ARCHIVE_FILE="${TMP_DIR}/${UV_ARCHIVE_NAME}"
    UV_EXTRACT_DIR="${TMP_DIR}/uv-extract"

    printf '==> Downloading uv %s (%s) from %s ...\n' "$UV_VERSION" "$UV_TARGET" "$UV_ARCHIVE_URL" >&2
    curl --connect-timeout 10 --max-time 120 -fsSL "$UV_ARCHIVE_URL" -o "$UV_ARCHIVE_FILE"

    if [ -n "$EXPECTED_UV_SHA256" ]; then
        ACTUAL_UV_SHA256="$(compute_sha256 "$UV_ARCHIVE_FILE")"
        ACTUAL_UV_SHA256="$(printf '%s' "$ACTUAL_UV_SHA256" | tr '[:upper:]' '[:lower:]')"
        if [ "$ACTUAL_UV_SHA256" != "$EXPECTED_UV_SHA256" ]; then
            printf 'Error: SHA-256 checksum mismatch for %s\n' "$UV_ARCHIVE_NAME" >&2
            printf '  Expected: %s\n' "$EXPECTED_UV_SHA256" >&2
            printf '  Actual:   %s\n' "$ACTUAL_UV_SHA256" >&2
            return 1
        fi
        printf '==> Verified SHA-256 checksum for %s\n' "$UV_ARCHIVE_NAME" >&2
    fi

    mkdir -p "$UV_EXTRACT_DIR"
    tar -xzf "$UV_ARCHIVE_FILE" -C "$UV_EXTRACT_DIR"

    EXTRACTED_UV_BIN="${UV_EXTRACT_DIR}/uv-${UV_TARGET}/uv"
    if [ ! -x "$EXTRACTED_UV_BIN" ]; then
        EXTRACTED_UV_BIN="${UV_EXTRACT_DIR}/uv"
    fi
    if [ ! -x "$EXTRACTED_UV_BIN" ]; then
        printf 'Error: Extracted uv archive did not contain an executable uv binary.\n' >&2
        return 1
    fi

    UV_INSTALL_DIR="${UV_INSTALL_DIR:-${HOME:-}/.local/bin}"
    if [ -n "${HOME:-}" ] && mkdir -p "$UV_INSTALL_DIR" 2>/dev/null && cp "$EXTRACTED_UV_BIN" "${UV_INSTALL_DIR}/uv" 2>/dev/null; then
        chmod 755 "${UV_INSTALL_DIR}/uv"
        if [ -x "${UV_EXTRACT_DIR}/uv-${UV_TARGET}/uvx" ]; then
            cp "${UV_EXTRACT_DIR}/uv-${UV_TARGET}/uvx" "${UV_INSTALL_DIR}/uvx" 2>/dev/null || true
            chmod 755 "${UV_INSTALL_DIR}/uvx" 2>/dev/null || true
        fi
        printf '%s\n' "${UV_INSTALL_DIR}/uv"
        return 0
    fi

    printf '%s\n' "$EXTRACTED_UV_BIN"
    return 0
}

if ! UV_BIN="$(find_uv)"; then
    printf '==> uv not found; bootstrapping verified uv %s ...\n' "$UV_VERSION" >&2
    if ! UV_BIN="$(install_verified_uv)"; then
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

WHEEL_VERSION="${WHEEL_FILENAME#fuckuestc_cli-}"
WHEEL_VERSION="${WHEEL_VERSION%%-*}"
VERSION_STR="$("$FU_BIN" --version 2>/dev/null || printf 'fu (fuckuestc-cli) %s' "${WHEEL_VERSION:-unknown}")"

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
