"""`fu admin` subcommands for account.fuckuestc.com/api/admin/*."""

from __future__ import annotations

import re
from typing import Annotated, Any

import typer

from ..context import get_context
from ..errors import CliError, ExitCode

app = typer.Typer(
    name="admin",
    help="Manage users, roles, invites, sessions, and audit logs on account.fuckuestc.com.",
    no_args_is_help=True,
)

users_app = typer.Typer(
    name="users",
    help="List and update user active status and roles.",
    no_args_is_help=True,
)
invites_app = typer.Typer(
    name="invites",
    help="List and generate registration invite codes.",
    no_args_is_help=True,
)
sessions_app = typer.Typer(
    name="sessions",
    help="Revoke active user sessions.",
    no_args_is_help=True,
)

app.add_typer(users_app, name="users")
app.add_typer(invites_app, name="invites")
app.add_typer(sessions_app, name="sessions")

KNOWN_ROLES = frozenset({"wiki_admin", "bbs_admin", "account_admin"})


def _expand_roles(values: list[str] | None) -> list[str]:
    if not values:
        return []
    out: list[str] = []
    for raw in values:
        for part in re.split(r"[\s,]+", raw.strip()):
            if not part:
                continue
            if part not in KNOWN_ROLES:
                raise CliError(
                    f"Unknown role '{part}'. Valid roles: wiki_admin, bbs_admin, account_admin.",
                    ExitCode.USAGE,
                )
            if part not in out:
                out.append(part)
    return out


@users_app.command("list")
def admin_users_list(ctx: typer.Context) -> None:
    """List all users and their assigned roles (GET /api/admin/users)."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("account", "GET", "/api/admin/users")
    cli_ctx.emit(
        data,
        columns=[
            ("id", "ID"),
            ("username", "Username"),
            ("active", "Active"),
            ("roles", "Roles"),
            ("created_at", "Created"),
            ("last_seen_at", "Last Seen"),
        ],
        title="Account Users",
        plain_field="username",
    )


@users_app.command("update")
def admin_users_update(
    ctx: typer.Context,
    uid: Annotated[int, typer.Argument(help="Target numeric user ID.")],
    active: Annotated[
        bool,
        typer.Option("--active", help="Enable the user account."),
    ] = False,
    inactive: Annotated[
        bool,
        typer.Option("--inactive", help="Disable the user account."),
    ] = False,
    add_role: Annotated[
        list[str] | None,
        typer.Option("--add-role", help="Grant role(s): wiki_admin, bbs_admin, account_admin."),
    ] = None,
    rm_role: Annotated[
        list[str] | None,
        typer.Option("--rm-role", "--remove-role", help="Revoke role(s): wiki_admin, bbs_admin, account_admin."),
    ] = None,
) -> None:
    """Update a user's active state and/or roles (POST /api/admin/users/update)."""
    cli_ctx = get_context(ctx)
    if active and inactive:
        raise CliError("Cannot specify both --active and --inactive.", ExitCode.USAGE)

    roles_to_add = _expand_roles(add_role)
    roles_to_remove = _expand_roles(rm_role)
    overlap = set(roles_to_add) & set(roles_to_remove)
    if overlap:
        raise CliError(
            f"Cannot add and remove the same role in one command: {', '.join(sorted(overlap))}.",
            ExitCode.USAGE,
        )

    if not active and not inactive and not roles_to_add and not roles_to_remove:
        raise CliError(
            "Specify at least one update flag (--active, --inactive, --add-role, or --rm-role).",
            ExitCode.USAGE,
        )

    body: dict[str, Any] = {"user_id": uid}
    if active:
        body["active"] = True
    elif inactive:
        body["active"] = False
    if roles_to_add:
        body["add_roles"] = roles_to_add
    if roles_to_remove:
        body["remove_roles"] = roles_to_remove

    if cli_ctx.dry_run:
        cli_ctx.emit({"dry_run": True, "endpoint": "POST /api/admin/users/update", "body": body})
        return

    data = cli_ctx.request_json("account", "POST", "/api/admin/users/update", json_body=body)
    cli_ctx.emit(data, title="User Updated")


@invites_app.command("list")
def admin_invites_list(ctx: typer.Context) -> None:
    """List registration invite codes (GET /api/admin/invites)."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("account", "GET", "/api/admin/invites")
    cli_ctx.emit(
        data,
        columns=[
            ("id_or_digest_prefix", "Invite"),
            ("label", "Label"),
            ("used_by", "Used By"),
            ("used_at", "Used At"),
            ("created_at", "Created"),
        ],
        title="Invite Codes",
    )


@invites_app.command("create")
def admin_invites_create(
    ctx: typer.Context,
    count: Annotated[
        int,
        typer.Option("--count", "-n", help="Number of invite codes to generate."),
    ] = 1,
    label: Annotated[
        str,
        typer.Option("--label", "-l", help="Optional note/label attached to generated codes."),
    ] = "",
) -> None:
    """Generate new registration invite codes (POST /api/admin/invites)."""
    cli_ctx = get_context(ctx)
    if count < 1 or count > 200:
        raise CliError("--count must be between 1 and 200.", ExitCode.USAGE)

    body = {"count": count, "label": label}
    if cli_ctx.dry_run:
        cli_ctx.emit({"dry_run": True, "endpoint": "POST /api/admin/invites", "body": body})
        return

    data = cli_ctx.request_json("account", "POST", "/api/admin/invites", json_body=body)
    cli_ctx.emit(data, title="Generated Invite Codes", plain_field="codes")


@sessions_app.command("revoke")
def admin_sessions_revoke(
    ctx: typer.Context,
    sid: Annotated[
        str | None,
        typer.Argument(help="Session ID to revoke (or use --user-id)."),
    ] = None,
    session_id: Annotated[
        str | None,
        typer.Option("--session-id", help="Session ID to revoke."),
    ] = None,
    user_id: Annotated[
        int | None,
        typer.Option("--user-id", help="Revoke all sessions belonging to this user ID."),
    ] = None,
) -> None:
    """Revoke an active session by session ID or user ID (POST /api/admin/sessions/revoke)."""
    cli_ctx = get_context(ctx)
    resolved_sid = (session_id or sid or "").strip() or None
    if resolved_sid and user_id is not None:
        raise CliError("Pass either a session ID or --user-id, not both.", ExitCode.USAGE)
    if not resolved_sid and user_id is None:
        raise CliError("Provide a <sid> argument or --user-id <uid>.", ExitCode.USAGE)

    body: dict[str, Any] = (
        {"session_id": resolved_sid} if resolved_sid else {"user_id": user_id}
    )
    if cli_ctx.dry_run:
        cli_ctx.emit({"dry_run": True, "endpoint": "POST /api/admin/sessions/revoke", "body": body})
        return

    data = cli_ctx.request_json("account", "POST", "/api/admin/sessions/revoke", json_body=body)
    cli_ctx.emit(data, title="Sessions Revoked")


@app.command("audit")
def admin_audit(
    ctx: typer.Context,
    limit: Annotated[
        int,
        typer.Option("--limit", "-n", help="Maximum audit log entries to return."),
    ] = 50,
) -> None:
    """Read account control-plane audit logs (GET /api/admin/audit)."""
    cli_ctx = get_context(ctx)
    if limit < 1 or limit > 500:
        raise CliError("--limit must be between 1 and 500.", ExitCode.USAGE)
    data = cli_ctx.request_json("account", "GET", "/api/admin/audit", params={"limit": limit})
    cli_ctx.emit(
        data,
        columns=[
            ("id", "ID"),
            ("actor_name", "Actor"),
            ("action", "Action"),
            ("target_type", "Target Type"),
            ("target_id", "Target ID"),
            ("detail", "Detail"),
            ("created_at", "Created"),
        ],
        title="Account Audit Log",
    )
