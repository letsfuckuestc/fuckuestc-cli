"""`fu auth` subcommands: login, logout, status, whoami, and key list|create|revoke."""

from __future__ import annotations

import os
import re
import sys
import time
from typing import Annotated, Any

import typer

from ..context import get_context
from ..credentials import (
    StoredCredentials,
    delete_credentials,
    get_credentials_path,
    infer_auth_kind,
    mask_token_preview,
    resolve_active_token,
    save_credentials,
)
from ..errors import CliError, ExitCode
from ..oauth_flow import (
    run_device_code_login,
    run_pkce_login,
    should_use_browser_pkce,
)

app = typer.Typer(
    name="auth",
    help="Authenticate with account.fuckuestc.com and manage personal fuk_ API keys.",
    no_args_is_help=True,
)

key_app = typer.Typer(
    name="key",
    help="List, create, or revoke named fuk_ API keys.",
    no_args_is_help=True,
)
app.add_typer(key_app, name="key")

VALID_SCOPES = frozenset({"profile", "read", "write", "admin", "account", "mcp"})


def _normalize_scope_list(raw_scope: str) -> list[str]:
    parts = [p for p in re.split(r"[\s,]+", (raw_scope or "").strip()) if p]
    if not parts:
        raise CliError("At least one scope must be specified.", ExitCode.USAGE)
    seen: list[str] = []
    for item in parts:
        if item not in VALID_SCOPES:
            raise CliError(
                f"Unsupported scope '{item}'. Allowed scopes: read, write, admin, account.",
                ExitCode.USAGE,
            )
        if item not in seen:
            seen.append(item)
    return seen


def _parse_expires_days(raw_expires: str | None) -> int | None:
    if raw_expires is None:
        return None
    cleaned = raw_expires.strip().lower()
    if not cleaned or cleaned in ("never", "none", "null", "0"):
        return None
    m = re.fullmatch(r"(\d+)\s*(?:d|day|days)?", cleaned)
    if not m:
        raise CliError(
            f"Invalid --expires value '{raw_expires}'. Use days like '90d', '30', or 'never'.",
            ExitCode.USAGE,
        )
    days = int(m.group(1))
    if days <= 0:
        return None
    return days


@app.command("login")
def auth_login(
    ctx: typer.Context,
    scope: Annotated[
        str,
        typer.Option(
            "--scope",
            "-s",
            help="OAuth scopes to request (e.g. 'read write', 'read write account', 'read write admin account').",
        ),
    ] = "read write",
    browser: Annotated[
        bool,
        typer.Option("--browser", help="Force RFC 8252 loopback browser PKCE login."),
    ] = False,
    device: Annotated[
        bool,
        typer.Option("--device", help="Force RFC 8628 Device Code login."),
    ] = False,
    token_stdin: Annotated[
        bool,
        typer.Option("--token-stdin", help="Read a static API key / Bearer token from stdin."),
    ] = False,
) -> None:
    """Authenticate and store per-profile credentials in credentials.<profile>.json (0600)."""
    cli_ctx = get_context(ctx)

    chosen_modes = int(bool(browser)) + int(bool(device)) + int(bool(token_stdin))
    if chosen_modes > 1:
        raise CliError(
            "Options --browser, --device, and --token-stdin are mutually exclusive.",
            ExitCode.USAGE,
        )

    if token_stdin:
        raw_token = sys.stdin.readline().strip()
        if not raw_token:
            raise CliError(
                "No token received on stdin.",
                ExitCode.USAGE,
                hint="Pipe a token via stdin, e.g. `printf '%s\\n' \"$TOKEN\" | fu auth login --token-stdin`.",
            )
        if any(ch.isspace() for ch in raw_token):
            raise CliError("Token read from stdin must not contain whitespace.", ExitCode.USAGE)
        creds = StoredCredentials(
            access_token=raw_token,
            refresh_token=None,
            token_type="Bearer",
            auth_kind=infer_auth_kind(raw_token),
            scope=None,
            expires_at=None,
            issuer=cli_ctx.profile.account_url,
            updated_at=time.time(),
        )
        cred_path = save_credentials(cli_ctx.profile_name, creds, cli_ctx.config_dir)
        cli_ctx.emit(
            {
                "ok": True,
                "mode": "token_stdin",
                "profile": cli_ctx.profile_name,
                "auth_kind": creds.auth_kind,
                "token_prefix": mask_token_preview(creds.access_token),
                "credentials_path": str(cred_path),
            },
            title="Authenticated via stdin token",
        )
        return

    norm_scopes = _normalize_scope_list(scope)
    scope_str = " ".join(norm_scopes)

    use_pkce = browser or (not device and should_use_browser_pkce())
    if use_pkce:
        creds = run_pkce_login(cli_ctx, scope=scope_str)
        cli_ctx.emit(
            {
                "ok": True,
                "mode": "browser",
                "profile": cli_ctx.profile_name,
                "auth_kind": creds.auth_kind,
                "scope": creds.scope,
                "token_prefix": mask_token_preview(creds.access_token),
                "has_refresh_token": bool(creds.refresh_token),
                "expires_at": creds.expires_at,
            },
            title="Authenticated via OAuth PKCE",
        )
        return

    # Device Code mode: run_device_code_login immediately emits the single-line JSON challenge
    # when cli_ctx.is_json (or human instructions when TTY) and saves credentials on approval.
    run_device_code_login(cli_ctx, scope=scope_str)


@app.command("logout")
def auth_logout(ctx: typer.Context) -> None:
    """Clear stored local credentials for the active profile."""
    cli_ctx = get_context(ctx)
    removed = delete_credentials(cli_ctx.profile_name, cli_ctx.config_dir)
    env_active = bool(os.environ.get("FUCKUESTC_TOKEN", "").strip())
    if env_active and not cli_ctx.quiet:
        sys.stderr.write(
            "Note: FUCKUESTC_TOKEN is still set in your shell environment and overrides stored credentials.\n"
        )
        sys.stderr.flush()
    cli_ctx.emit(
        {
            "ok": True,
            "profile": cli_ctx.profile_name,
            "logged_out": removed,
            "env_token_present": env_active,
        },
        title="Logout",
    )


@app.command("status")
def auth_status(ctx: typer.Context) -> None:
    """Show current profile credential status (redacted; never exposes full tokens)."""
    cli_ctx = get_context(ctx)
    resolved = resolve_active_token(
        cli_ctx.profile_name,
        cli_token=cli_ctx.cli_token,
        config_dir=cli_ctx.config_dir,
    )
    cred_path = get_credentials_path(cli_ctx.profile_name, cli_ctx.config_dir)
    stored = resolved.stored
    authenticated = resolved.token is not None
    expired = bool(stored.is_expired()) if (resolved.source == "file" and stored) else False
    auth_kind = (
        stored.auth_kind
        if (resolved.source == "file" and stored)
        else (infer_auth_kind(resolved.token) if resolved.token else None)
    )

    cli_ctx.emit(
        {
            "profile": cli_ctx.profile_name,
            "authenticated": authenticated,
            "source": resolved.source,
            "auth_kind": auth_kind,
            "token_prefix": mask_token_preview(resolved.token),
            "scope": stored.scope if (resolved.source == "file" and stored) else None,
            "has_refresh_token": bool(stored and stored.refresh_token) if resolved.source == "file" else False,
            "expires_at": stored.expires_at if (resolved.source == "file" and stored) else None,
            "expired": expired,
            "account_url": cli_ctx.profile.account_url,
            "wiki_url": cli_ctx.profile.wiki_url,
            "bbs_url": cli_ctx.profile.bbs_url,
            "credentials_path": str(cred_path),
        },
        title=f"Auth Status ({cli_ctx.profile_name})",
    )


@app.command("whoami")
def auth_whoami(ctx: typer.Context) -> None:
    """Query GET /oauth/userinfo on account.fuckuestc.com for the active token."""
    cli_ctx = get_context(ctx)
    resolved = resolve_active_token(
        cli_ctx.profile_name,
        cli_token=cli_ctx.cli_token,
        config_dir=cli_ctx.config_dir,
    )
    if resolved.token is None:
        raise CliError(
            "Not authenticated.",
            ExitCode.AUTH,
            hint="Run 'fu auth login' or set FUCKUESTC_TOKEN.",
        )
    data = cli_ctx.request_json("account", "GET", "/oauth/userinfo")
    cli_ctx.emit(data, title="Current Identity", plain_field="username")


@key_app.command("list")
def auth_key_list(ctx: typer.Context) -> None:
    """List personal API keys (GET /api/account/keys)."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("account", "GET", "/api/account/keys")
    cli_ctx.emit(
        data,
        columns=[
            ("id", "ID"),
            ("name", "Name"),
            ("prefix", "Prefix"),
            ("token_kind", "Kind"),
            ("scopes", "Scopes"),
            ("expires_at", "Expires"),
            ("last_used_at", "Last Used"),
        ],
        title="API Keys",
        plain_field="prefix",
    )


@key_app.command("create")
def auth_key_create(
    ctx: typer.Context,
    name_arg: Annotated[
        str | None,
        typer.Argument(help="Optional key name (or pass --name)."),
    ] = None,
    name: Annotated[
        str | None,
        typer.Option("--name", "-n", help="Descriptive name for the new fuk_ API key."),
    ] = None,
    scope: Annotated[
        str,
        typer.Option("--scope", "-s", help="Scopes for the API key (subset of read, write, admin)."),
    ] = "read write",
    expires: Annotated[
        str | None,
        typer.Option("--expires", "-e", help="Expiration window such as '90d', '30', or 'never'."),
    ] = None,
) -> None:
    """Create a named fuk_ API key (POST /api/account/keys)."""
    cli_ctx = get_context(ctx)
    resolved_name = (name or name_arg or "").strip()
    if not resolved_name:
        raise CliError(
            "API key name is required.",
            ExitCode.USAGE,
            hint="Pass --name <name> (e.g. `fu auth key create --name ci --scope \"read write\"`).",
        )
    scopes_list = _normalize_scope_list(scope)
    expires_days = _parse_expires_days(expires)

    body: dict[str, Any] = {
        "name": resolved_name,
        "scopes": scopes_list,
        "expires_in_days": expires_days,
    }
    if cli_ctx.dry_run:
        cli_ctx.emit({"dry_run": True, "endpoint": "POST /api/account/keys", "body": body})
        return

    data = cli_ctx.request_json("account", "POST", "/api/account/keys", json_body=body)
    cli_ctx.emit(data, title="Created API Key (save secret now — shown once)", plain_field="key")


@key_app.command("revoke")
def auth_key_revoke(
    ctx: typer.Context,
    key_id: Annotated[int, typer.Argument(help="Numeric ID of the API key to revoke.")],
) -> None:
    """Revoke a personal API key by ID (POST /api/account/keys/revoke)."""
    cli_ctx = get_context(ctx)
    body = {"id": key_id}
    if cli_ctx.dry_run:
        cli_ctx.emit({"dry_run": True, "endpoint": "POST /api/account/keys/revoke", "body": body})
        return
    data = cli_ctx.request_json("account", "POST", "/api/account/keys/revoke", json_body=body)
    cli_ctx.emit(data, title="API Key Revoked", plain_field="revoked_id")
