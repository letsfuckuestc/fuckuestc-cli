"""Automatic CLI update checker (6h cache) and `fu upgrade` self-update command."""

from __future__ import annotations

from collections.abc import Mapping
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Annotated, Any
from urllib.parse import urlsplit

import typer

from . import __version__
from .config import ensure_config_dir, get_config_dir
from .context import CliContext, get_context
from .errors import CliError, ExitCode
from .http_client import build_error_for_response, get_test_transport

UPDATE_CACHE_TTL_SECONDS = 21600  # 6 hours
AUTO_CHECK_TIMEOUT_SECONDS = 1.5
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")

_PROXY_ENV_KEYS = (
    "ALL_PROXY",
    "all_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
)

_FORCE_AUTO_UPDATE_CHECK: bool = False


def set_test_auto_update_check(enabled: bool) -> None:
    """Allow unit tests to exercise post-command auto-update checks under non-TTY/MockTransport."""
    global _FORCE_AUTO_UPDATE_CHECK
    _FORCE_AUTO_UPDATE_CHECK = enabled


def parse_version(raw: str) -> tuple[int, ...]:
    """Parse semantic version string into comparable integer tuple (e.g. '0.1.10' > '0.1.2')."""
    cleaned = (raw or "").strip().lstrip("vV")
    base = cleaned.split("-", 1)[0].split("+", 1)[0]
    nums: list[int] = []
    for part in base.split("."):
        seg = part.strip()
        if not seg:
            continue
        digits = ""
        for ch in seg:
            if ch.isdigit():
                digits += ch
            else:
                break
        if digits:
            nums.append(int(digits))
        else:
            nums.append(0)
    while len(nums) > 1 and nums[-1] == 0:
        nums.pop()
    return tuple(nums) if nums else (0,)


def _is_truthy_env(var_name: str) -> bool:
    val = os.environ.get(var_name, "").strip().lower()
    return val not in ("", "0", "false", "no", "off")


def get_update_cache_path(config_dir: Path | None = None) -> Path:
    base = config_dir if config_dir is not None else get_config_dir()
    return base / "update_check.json"


def load_update_cache(config_dir: Path | None = None) -> dict[str, Any] | None:
    path = get_update_cache_path(config_dir)
    if not path.is_file():
        return None
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def save_update_cache(
    payload: Mapping[str, Any],
    config_dir: Path | None = None,
) -> Path:
    """Atomically write update_check.json with 0600 permissions inside 0700 config dir."""
    base = ensure_config_dir(config_dir)
    target = base / "update_check.json"
    tmp_path = base / f".update_check.json.tmp.{os.getpid()}"
    serialized = (json.dumps(dict(payload), ensure_ascii=False, indent=2) + "\n").encode("utf-8")

    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, serialized)
    finally:
        os.close(fd)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, target)
    os.chmod(target, 0o600)
    return target


def manifest_url_for_context(cli_ctx: CliContext) -> str:
    return f"{cli_ctx.profile.wiki_url.rstrip('/')}/cli/version.json"


def fetch_and_cache_version_manifest(
    cli_ctx: CliContext,
    *,
    timeout: float,
) -> dict[str, Any]:
    """Fetch GET {wiki_url}/cli/version.json and persist update_check.json (0600)."""
    import httpx

    manifest_url = manifest_url_for_context(cli_ctx)
    headers = {
        "User-Agent": f"fuckuestc-cli/{__version__}",
        "Accept": "application/json",
    }
    try:
        with cli_ctx.client.new_external_http_client(manifest_url, timeout=timeout) as http:
            resp = http.get(manifest_url, headers=headers)
    except httpx.RequestError as exc:
        raise CliError(
            f"Failed to check CLI updates from '{manifest_url}': {exc}",
            ExitCode.ERROR,
        ) from exc

    if resp.status_code >= 400:
        raise build_error_for_response(resp)

    try:
        body = resp.json()
    except ValueError as exc:
        raise CliError(
            f"Invalid JSON in CLI version manifest from '{manifest_url}'.",
            ExitCode.ERROR,
        ) from exc

    if not isinstance(body, dict):
        raise CliError("CLI version manifest must be a JSON object.", ExitCode.ERROR)

    latest_version = str(body.get("version") or "").strip().lstrip("vV")
    if not latest_version:
        raise CliError("CLI version manifest missing 'version' field.", ExitCode.ERROR)

    base_wiki = cli_ctx.profile.wiki_url.rstrip("/")
    wheel_url = str(
        body.get("wheel_url")
        or f"{base_wiki}/cli/fuckuestc_cli-{latest_version}-py3-none-any.whl"
    ).strip()
    install_script_url = str(
        body.get("install_script_url") or f"{base_wiki}/cli/install.sh"
    ).strip()
    sha256_raw = body.get("sha256")
    sha256_val = str(sha256_raw).strip() if isinstance(sha256_raw, str) and sha256_raw.strip() else None

    record: dict[str, Any] = {
        "checked_at": time.time(),
        "latest_version": latest_version,
        "wheel_url": wheel_url,
        "install_script_url": install_script_url,
        "sha256": sha256_val,
    }
    try:
        save_update_cache(record, cli_ctx.config_dir)
    except OSError:
        pass
    return record


def maybe_notify_update(
    cli_ctx: CliContext,
    *,
    invoked_subcommand: str | None = None,
) -> None:
    """Non-intrusive post-command update check writing to stderr only on human TTY runs."""
    if cli_ctx.quiet:
        return
    if cli_ctx.is_json or cli_ctx.format == "json":
        return
    if cli_ctx.effective_format in ("json", "jsonl", "plain"):
        return
    if not cli_ctx.app_config.auto_update_check:
        return
    if _is_truthy_env("FUCKUESTC_NO_UPDATE_CHECK"):
        return
    if _is_truthy_env("CI"):
        return
    if invoked_subcommand in ("upgrade", "completion"):
        return
    if not _FORCE_AUTO_UPDATE_CHECK and not sys.stderr.isatty():
        return
    if not _FORCE_AUTO_UPDATE_CHECK and get_test_transport() is not None:
        return

    now = time.time()
    latest_version: str | None = None

    cached = load_update_cache(cli_ctx.config_dir)
    if cached is not None:
        raw_checked = cached.get("checked_at")
        raw_ver = cached.get("latest_version")
        if (
            isinstance(raw_checked, (int, float))
            and not isinstance(raw_checked, bool)
            and (now - float(raw_checked)) < UPDATE_CACHE_TTL_SECONDS
            and isinstance(raw_ver, str)
            and raw_ver.strip()
        ):
            latest_version = raw_ver.strip().lstrip("vV")

    if latest_version is None:
        try:
            fetched = fetch_and_cache_version_manifest(
                cli_ctx,
                timeout=AUTO_CHECK_TIMEOUT_SECONDS,
            )
            latest_version = str(fetched["latest_version"])
        except Exception:
            return

    if latest_version and parse_version(latest_version) > parse_version(__version__):
        sys.stderr.write(
            f"\n[fu] 发现新版本 v{latest_version}（当前 v{__version__}），运行 'fu upgrade' 一键更新。\n"
        )
        sys.stderr.flush()


def find_uv_binary() -> str | None:
    """Locate the `uv` executable on PATH or standard user install directories."""
    on_path = shutil.which("uv")
    if on_path:
        return on_path
    candidates = [
        Path.home() / ".local" / "bin" / "uv",
    ]
    cargo_home = os.environ.get("CARGO_HOME", "").strip()
    if cargo_home:
        candidates.append(Path(cargo_home).expanduser() / "bin" / "uv")
    candidates.append(Path.home() / ".cargo" / "bin" / "uv")

    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def _build_uv_subprocess_env(*, no_proxy: bool) -> dict[str, str]:
    env = dict(os.environ)
    if no_proxy:
        for k in _PROXY_ENV_KEYS:
            env.pop(k, None)
        env["NO_PROXY"] = "*"
        env["no_proxy"] = "*"
    else:
        for k in _PROXY_ENV_KEYS:
            val = env.get(k, "").strip()
            if val.lower().startswith("socks://"):
                env[k] = "socks5://" + val[len("socks://") :]
    return env


def validate_sha256_hex(raw: str | None) -> str:
    """Validate and normalize a 64-character lowercase SHA-256 hex digest (fail-closed)."""
    cleaned = (raw or "").strip().lower()
    if not _SHA256_HEX_RE.fullmatch(cleaned):
        raise CliError(
            "CLI version manifest is missing a valid 64-character SHA-256 checksum; refusing unverified upgrade.",
            ExitCode.ERROR,
            hint="Verify /cli/version.json contains a valid 64-hex 'sha256' digest before retrying.",
        )
    return cleaned


def _safe_wheel_filename(wheel_url: str, version: str) -> str:
    """Validate wheel URL scheme/host and extract a traversal-safe .whl filename."""
    parsed = urlsplit(wheel_url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise CliError(
            f"Invalid wheel URL '{wheel_url}': must be an http:// or https:// URL.",
            ExitCode.ERROR,
        )
    raw_name = Path(parsed.path).name
    if (
        raw_name
        and raw_name.endswith(".whl")
        and "/" not in raw_name
        and "\\" not in raw_name
        and raw_name not in (".", "..")
    ):
        return raw_name
    safe_ver = re.sub(r"[^A-Za-z0-9._+-]", "_", version) or "latest"
    return f"fuckuestc_cli-{safe_ver}-py3-none-any.whl"


def download_and_verify_wheel(
    cli_ctx: CliContext,
    wheel_url: str,
    expected_sha256: str,
    dest_dir: Path,
    *,
    filename: str,
) -> Path:
    """Download wheel into dest_dir and fail-closed unless SHA-256 matches expected_sha256."""
    import httpx

    normalized_expected = validate_sha256_hex(expected_sha256)
    dest_path = dest_dir / filename
    headers = {
        "User-Agent": f"fuckuestc-cli/{__version__}",
        "Accept": "application/octet-stream, */*;q=0.8",
    }
    hasher = hashlib.sha256()
    dl_timeout = max(float(cli_ctx.timeout), 60.0)

    try:
        with cli_ctx.client.new_external_http_client(wheel_url, timeout=dl_timeout) as http:
            with http.stream("GET", wheel_url, headers=headers, follow_redirects=True) as resp:
                if resp.status_code >= 400:
                    resp.read()
                    raise build_error_for_response(resp)
                with dest_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=65536):
                        if chunk:
                            fh.write(chunk)
                            hasher.update(chunk)
    except CliError:
        dest_path.unlink(missing_ok=True)
        raise
    except (httpx.RequestError, OSError) as exc:
        dest_path.unlink(missing_ok=True)
        raise CliError(
            f"Failed to download CLI wheel from '{wheel_url}': {exc}",
            ExitCode.ERROR,
        ) from exc

    actual_sha256 = hasher.hexdigest().lower()
    if not hmac.compare_digest(actual_sha256, normalized_expected):
        dest_path.unlink(missing_ok=True)
        raise CliError(
            f"SHA-256 checksum mismatch for {filename} "
            f"(expected {normalized_expected}, got {actual_sha256}); refusing to install.",
            ExitCode.ERROR,
            hint="The downloaded wheel did not match the manifest digest. Retry later or check /cli/SHA256SUMS.",
        )
    return dest_path


def upgrade_command(
    ctx: typer.Context,
    check: Annotated[
        bool,
        typer.Option("--check", help="Check whether a newer CLI version is available without installing."),
    ] = False,
    force: Annotated[
        bool,
        typer.Option("--force", help="Reinstall the latest wheel even if already on the latest version."),
    ] = False,
) -> None:
    """Check for updates or self-upgrade `fu` (`fuckuestc-cli`) to the latest verified wheel via `uv`."""
    cli_ctx = get_context(ctx)
    manifest = fetch_and_cache_version_manifest(cli_ctx, timeout=cli_ctx.timeout)

    latest_version = str(manifest["latest_version"])
    wheel_url = str(manifest["wheel_url"])
    install_script_url = str(manifest["install_script_url"])
    sha256_raw = manifest.get("sha256")
    update_available = parse_version(latest_version) > parse_version(__version__)

    if check:
        cli_ctx.emit(
            {
                "current_version": __version__,
                "latest_version": latest_version,
                "update_available": update_available,
                "wheel_url": wheel_url,
                "install_script_url": install_script_url,
                "sha256": sha256_raw,
            },
            title="CLI Update Check",
        )
        return

    if not update_available and not force:
        cli_ctx.emit(
            {
                "ok": True,
                "updated": False,
                "current_version": __version__,
                "latest_version": latest_version,
                "message": "当前已是最新版本",
            },
            title="CLI Up To Date",
        )
        return

    expected_sha256 = validate_sha256_hex(sha256_raw)
    wheel_filename = _safe_wheel_filename(wheel_url, latest_version)

    if cli_ctx.dry_run:
        cli_ctx.emit(
            {
                "dry_run": True,
                "current_version": __version__,
                "target_version": latest_version,
                "wheel_url": wheel_url,
                "sha256": expected_sha256,
            },
            title="CLI Upgrade Plan",
        )
        return

    uv_bin = find_uv_binary()
    if not uv_bin:
        raise CliError(
            "Could not find 'uv' executable required for self-upgrade.",
            ExitCode.ERROR,
            hint=f"Run `curl -fsSL {install_script_url} | sh` to install uv and upgrade fu.",
        )

    sub_env = _build_uv_subprocess_env(no_proxy=cli_ctx.no_proxy)
    with tempfile.TemporaryDirectory(prefix="fuckuestc-upgrade-") as tmp_dir:
        verified_wheel_path = download_and_verify_wheel(
            cli_ctx,
            wheel_url,
            expected_sha256,
            Path(tmp_dir),
            filename=wheel_filename,
        )
        cmd = [
            uv_bin,
            "tool",
            "install",
            "--force",
            "--reinstall",
            "--refresh",
            str(verified_wheel_path),
        ]
        proc = subprocess.run(
            cmd,
            env=sub_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()
            raise CliError(
                f"Self-upgrade via uv failed (exit {proc.returncode}): {detail}",
                ExitCode.ERROR,
                hint=f"Retry manually with: curl -fsSL {install_script_url} | sh",
            )

    try:
        save_update_cache(
            {
                **manifest,
                "checked_at": time.time(),
            },
            cli_ctx.config_dir,
        )
    except OSError:
        pass

    cli_ctx.emit(
        {
            "ok": True,
            "updated": True,
            "previous_version": __version__,
            "version": latest_version,
            "wheel_url": wheel_url,
            "sha256": expected_sha256,
        },
        title="CLI Upgraded",
    )
