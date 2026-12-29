# `fu` (`fuckuestc`) Unified CLI

100% pure-REST command-line interface for the `fuckuestc` platform:

- **`account.fuckuestc.com`** — Unified OAuth 2.1 authentication (RFC 8252 Loopback PKCE & RFC 8628 Device Code), named `fuk_` API keys, and `/api/admin/*` user/role/invite/session/audit management.
- **`bbs.fuckuestc.com`** — Campus BBS archive browsing, search, thread reading, attachment/media downloads, bookmarks, and read progress.
- **`fuckuestc.com`** — Campus Wiki reader, bookmarks, and `wiki_admin` content/taxonomy/media/import management.

Provides both `fu` and `fuckuestc` entry points. Ships as both a **zero-dependency static Go binary** (`~2.5 ms` cold start, full 86-command parity) and a Python `>= 3.12` package.

## Installation

### Prebuilt Static Go Binary (Recommended, Zero Dependencies)

Download the prebuilt static binary for your platform from [GitHub Releases (`v0.2.0`)](https://github.com/letsfuckuestc/fuckuestc-cli/releases/tag/v0.2.0) and verify against `SHA256SUMS`:

```bash
# Example for Linux x86_64
curl -fsSLO https://github.com/letsfuckuestc/fuckuestc-cli/releases/download/v0.2.0/fu-v0.2.0-linux-amd64
curl -fsSLO https://github.com/letsfuckuestc/fuckuestc-cli/releases/download/v0.2.0/SHA256SUMS
sha256sum -c --ignore-missing SHA256SUMS
install -m 0755 fu-v0.2.0-linux-amd64 ~/.local/bin/fu
ln -sf fu ~/.local/bin/fuckuestc
```

Or build from source with Go 1.24+:

```bash
cd go && CGO_ENABLED=0 go build -trimpath -ldflags="-s -w" -o ~/.local/bin/fu ./cmd/fu
```

### Install Python Package from Source

```bash
# Directly from GitHub via uv
uv tool install --force "git+https://github.com/letsfuckuestc/fuckuestc-cli.git"

# Or pin to a specific release tag
uv tool install --force "git+https://github.com/letsfuckuestc/fuckuestc-cli.git@v0.2.0"

# Directly from GitHub via pipx
pipx install "git+https://github.com/letsfuckuestc/fuckuestc-cli.git"

# Or clone and install locally
git clone https://github.com/letsfuckuestc/fuckuestc-cli.git
cd fuckuestc-cli
uv tool install --force .
# Alternatively, inside a Python 3.12+ virtual environment:
# pip install .
```

### Prebuilt Wheel & One-Line Installer

```bash
# One-line installer (downloads SHA256SUMS + wheel and installs via uv)
curl -fsSL https://fuckuestc.com/cli/install.sh | sh

# Or install the prebuilt wheel directly via uv
uv tool install --force https://fuckuestc.com/cli/fuckuestc_cli-0.2.0-py3-none-any.whl

# Check for updates & upgrade in-place
fu upgrade --check
fu upgrade
```

## Quickstart

```bash
fu auth login                         # Unified OAuth login (browser PKCE or terminal Device Code)
fu wiki artifact list --feed slices   # Browse Campus Wiki articles & slices (add --json for scripts/AI)
fu bbs search "保研"                  # Search archived BBS threads & posts
fu bbs thread read 2460001 --full     # Read full stitched thread posts
fu auth key create --name my-agent    # Create a named fuk_ API key
fu upgrade                            # Check for updates and upgrade fu
```

## Configuration & Precedence

1. CLI flags (`--profile`, `--token`, `--account-url`, `--wiki-url`, `--bbs-url`)
2. Environment variables (`FUCKUESTC_TOKEN`, `FUCKUESTC_PROFILE`, `FUCKUESTC_ACCOUNT_URL`, `FUCKUESTC_WIKI_URL`, `FUCKUESTC_BBS_URL`)
3. `~/.config/fuckuestc/config.toml` and `credentials.<profile>.json` (`0700` directory, `0600` credential files)

## Exit Codes

| Code | Constant | Meaning |
| :---: | :--- | :--- |
| `0` | `ExitCode.OK` | Success |
| `1` | `ExitCode.ERROR` | Generic / network / unexpected 5xx error |
| `2` | `ExitCode.USAGE` | CLI usage error or HTTP `400` validation failure |
| `3` | `ExitCode.AUTH` | Unauthenticated or expired token (`401` after refresh) |
| `4` | `ExitCode.PERMISSION` | Insufficient scope or missing role (`403`) |
| `5` | `ExitCode.NOT_FOUND` | Resource not found or expired (`404`, `410`) |
| `6` | `ExitCode.CONFLICT` | Optimistic lock conflict or quota/protection guard (`409`) |
| `7` | `ExitCode.RATE_LIMITED` | Rate limit exceeded (`429`) |
| `8` | `ExitCode.INCOMPLETE` | Partial/timed-out search or upstream busy (`503`) |

## Development & Testing

```bash
# Editable local install
uv tool install --force -e .

# Run offline unit tests
uv run pytest
```

## License

[MIT](LICENSE)
