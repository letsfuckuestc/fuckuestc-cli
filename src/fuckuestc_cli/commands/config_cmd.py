"""`fu config` subcommands: profile list|use|add|rm, show, set."""

from __future__ import annotations

from typing import Annotated, Any

import typer

from ..config import (
    DEFAULT_ACCOUNT_URL,
    DEFAULT_BBS_URL,
    DEFAULT_PROFILE_NAME,
    DEFAULT_WIKI_URL,
    ProfileConfig,
    apply_config_setting,
    get_config_path,
    load_config,
    normalize_base_url,
    save_config,
    validate_profile_name,
)
from ..context import get_context
from ..errors import CliError, ExitCode

app = typer.Typer(
    name="config",
    help="Manage CLI profiles and local configuration (~/.config/fuckuestc/config.toml).",
    no_args_is_help=True,
)

profile_app = typer.Typer(
    name="profile",
    help="List, select, add, or remove named service profiles.",
    no_args_is_help=True,
)
app.add_typer(profile_app, name="profile")


@profile_app.command("list")
def profile_list(ctx: typer.Context) -> None:
    """List configured profiles and indicate the active profile."""
    cli_ctx = get_context(ctx)
    cfg = load_config(cli_ctx.config_dir)
    rows: list[dict[str, Any]] = []
    ordered = [DEFAULT_PROFILE_NAME] + sorted(
        k for k in cfg.profiles if k != DEFAULT_PROFILE_NAME
    )
    for name in ordered:
        prof = cfg.profiles[name]
        rows.append(
            {
                "name": name,
                "current": name == cfg.current_profile,
                "active_in_invocation": name == cli_ctx.profile_name,
                "account_url": prof.account_url,
                "wiki_url": prof.wiki_url,
                "bbs_url": prof.bbs_url,
            }
        )
    cli_ctx.emit(
        {"current_profile": cfg.current_profile, "items": rows},
        columns=[
            ("name", "Profile"),
            ("current", "Default"),
            ("account_url", "Account URL"),
            ("wiki_url", "Wiki URL"),
            ("bbs_url", "BBS URL"),
        ],
        title="Profiles",
        plain_field="name",
    )


@profile_app.command("use")
def profile_use(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Profile name to set as default.")],
) -> None:
    """Switch the default profile in config.toml."""
    cli_ctx = get_context(ctx)
    target = validate_profile_name(name)
    cfg = load_config(cli_ctx.config_dir)
    if target not in cfg.profiles:
        raise CliError(
            f"Profile '{target}' does not exist.",
            ExitCode.NOT_FOUND,
            hint=f"Create it first with: fu config profile add {target} --account-url ...",
        )
    cfg.current_profile = target
    path = save_config(cfg, cli_ctx.config_dir)
    cli_ctx.emit(
        {
            "ok": True,
            "current_profile": target,
            "profile": cfg.profiles[target].to_dict(),
            "config_path": str(path),
        },
        title="Active Profile Updated",
        plain_field="current_profile",
    )


@profile_app.command("add")
def profile_add(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Profile name to create or update.")],
    account_url: Annotated[
        str,
        typer.Option("--account-url", help="Base URL for account service."),
    ] = DEFAULT_ACCOUNT_URL,
    wiki_url: Annotated[
        str,
        typer.Option("--wiki-url", help="Base URL for wiki service."),
    ] = DEFAULT_WIKI_URL,
    bbs_url: Annotated[
        str,
        typer.Option("--bbs-url", help="Base URL for bbs archive service."),
    ] = DEFAULT_BBS_URL,
    use: Annotated[
        bool,
        typer.Option("--use", help="Also switch current_profile to this profile."),
    ] = False,
) -> None:
    """Add or update a named environment profile."""
    cli_ctx = get_context(ctx)
    target = validate_profile_name(name)
    prof = ProfileConfig(
        account_url=normalize_base_url(account_url, field_name="--account-url"),
        wiki_url=normalize_base_url(wiki_url, field_name="--wiki-url"),
        bbs_url=normalize_base_url(bbs_url, field_name="--bbs-url"),
    )
    cfg = load_config(cli_ctx.config_dir)
    cfg.profiles[target] = prof
    if use:
        cfg.current_profile = target
    path = save_config(cfg, cli_ctx.config_dir)
    cli_ctx.emit(
        {
            "ok": True,
            "name": target,
            "current_profile": cfg.current_profile,
            "profile": prof.to_dict(),
            "config_path": str(path),
        },
        title=f"Profile '{target}' Saved",
        plain_field="name",
    )


@profile_app.command("rm")
def profile_rm(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="Profile name to remove.")],
) -> None:
    """Remove a named profile from config.toml."""
    cli_ctx = get_context(ctx)
    target = validate_profile_name(name)
    if target == DEFAULT_PROFILE_NAME:
        raise CliError(
            f"Cannot remove built-in default profile '{DEFAULT_PROFILE_NAME}'.",
            ExitCode.USAGE,
        )
    cfg = load_config(cli_ctx.config_dir)
    if target not in cfg.profiles:
        raise CliError(f"Profile '{target}' does not exist.", ExitCode.NOT_FOUND)
    del cfg.profiles[target]
    if cfg.current_profile == target:
        cfg.current_profile = DEFAULT_PROFILE_NAME
    path = save_config(cfg, cli_ctx.config_dir)
    cli_ctx.emit(
        {
            "ok": True,
            "removed": target,
            "current_profile": cfg.current_profile,
            "config_path": str(path),
        },
        title="Profile Removed",
        plain_field="removed",
    )


@app.command("show")
def config_show(ctx: typer.Context) -> None:
    """Display effective resolved configuration and configured profiles."""
    cli_ctx = get_context(ctx)
    cfg = load_config(cli_ctx.config_dir)
    cfg_path = get_config_path(cli_ctx.config_dir)
    cli_ctx.emit(
        {
            "config_path": str(cfg_path),
            "exists": cfg_path.exists(),
            "current_profile": cfg.current_profile,
            "effective_profile": cli_ctx.profile_name,
            "account_url": cli_ctx.profile.account_url,
            "wiki_url": cli_ctx.profile.wiki_url,
            "bbs_url": cli_ctx.profile.bbs_url,
            "default_format": cfg.default_format,
            "effective_format": cli_ctx.effective_format,
            "timeout": cli_ctx.timeout,
            "retries": cli_ctx.retries,
            "auto_update_check": cfg.auto_update_check,
            "profiles": {k: v.to_dict() for k, v in sorted(cfg.profiles.items())},
        },
        title="Effective Configuration",
    )


@app.command("set")
def config_set(
    ctx: typer.Context,
    key: Annotated[str, typer.Argument(help="Configuration key (e.g. default_format, timeout, retries, account_url).")],
    value: Annotated[str, typer.Argument(help="New value for the configuration key.")],
) -> None:
    """Persist a configuration setting in config.toml."""
    cli_ctx = get_context(ctx)
    cfg = load_config(cli_ctx.config_dir)
    updated = apply_config_setting(
        cfg,
        key,
        value,
        active_profile=cli_ctx.profile_name,
    )
    path = save_config(cfg, cli_ctx.config_dir)
    cli_ctx.emit(
        {
            "ok": True,
            **updated,
            "config_path": str(path),
        },
        title="Configuration Updated",
    )
