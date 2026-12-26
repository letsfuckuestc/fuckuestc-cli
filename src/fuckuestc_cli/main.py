"""Root Typer application, global option handling, completion, and exception -> exit code runner."""

from __future__ import annotations

import importlib
import sys
from typing import Annotated, Any

import typer
from typer._completion_shared import get_completion_script
from typer.core import TyperGroup

from . import __version__
from .commands import admin as admin_cmd
from .commands import auth as auth_cmd
from .commands import config_cmd
from .commands.raw_api import raw_api_command
from .config import VALID_FORMATS
from .context import CliContext, build_cli_context
from .errors import CliError, ExitCode
from .output import emit_error
from .updater import maybe_notify_update, upgrade_command

SUPPORTED_COMPLETION_SHELLS = ("bash", "zsh", "fish")

# Global boolean flags and value flags that can safely appear anywhere before `--`
# when the resolved leaf subcommand does not declare an option with the same name.
_HOISTABLE_BOOL_FLAGS = frozenset(
    {"--json", "--verbose", "--quiet", "--dry-run", "--no-proxy", "--yes", "-y"}
)
_HOISTABLE_VALUE_FLAGS = frozenset(
    {
        "--profile",
        "-p",
        "--token",
        "--timeout",
        "--retries",
        "--account-url",
        "--wiki-url",
        "--bbs-url",
        "-f",
        "--format",
    }
)


def _resolve_leaf_option_names(
    root_group: TyperGroup, args: list[str]
) -> tuple[set[str], set[str], int]:
    """Walk subcommand path in `args` to discover option flags owned by the leaf command.

    Returns (all_owned_opts, value_taking_owned_opts, first_subcommand_index).
    """
    cur: Any = root_group
    idx = 0
    cmd_start_idx: int | None = None
    while idx < len(args):
        tok = args[idx]
        if tok == "--":
            break
        if tok.startswith("-"):
            # Skip known root value flag arguments while scanning for subcommand tokens
            if tok in _HOISTABLE_VALUE_FLAGS:
                idx += 2
            else:
                idx += 1
            continue
        commands = getattr(cur, "commands", None)
        if isinstance(commands, dict) and tok in commands:
            if cmd_start_idx is None:
                cmd_start_idx = idx
            cur = commands[tok]
            idx += 1
        else:
            break

    owned: set[str] = set()
    value_owned: set[str] = set()
    if cur is not root_group:
        for param in getattr(cur, "params", ()):
            opts = tuple(getattr(param, "opts", ())) + tuple(getattr(param, "secondary_opts", ()))
            owned.update(opts)
            if (
                getattr(param, "param_type_name", None) == "option"
                and not getattr(param, "is_flag", False)
                and not getattr(param, "count", False)
            ):
                value_owned.update(opts)
    return owned, value_owned, (cmd_start_idx if cmd_start_idx is not None else len(args))


def _hoist_global_options(
    root_group: TyperGroup, args: list[str]
) -> tuple[list[str], bool]:
    """Hoist unambiguous root options placed after subcommands; track whether --yes was seen."""
    leaf_opts, leaf_value_opts, cmd_start_idx = _resolve_leaf_option_names(root_group, args)
    prefix = list(args[:cmd_start_idx])
    hoisted: list[str] = []
    remaining: list[str] = []
    saw_yes = False

    # Inspect prefix (pre-subcommand root flags) for --yes/-y without modifying its order
    p_i = 0
    while p_i < len(prefix):
        p_tok = prefix[p_i]
        if p_tok in ("--yes", "-y"):
            saw_yes = True
        if p_tok in _HOISTABLE_VALUE_FLAGS and (p_i + 1) < len(prefix):
            p_i += 2
            continue
        p_i += 1

    i = cmd_start_idx
    while i < len(args):
        tok = args[i]
        if tok == "--":
            remaining.extend(args[i:])
            break

        # Preserve leaf value options and their arguments intact so values like `--match -f`
        # or subcommand-owned `-f spec.json` are never mistakenly hoisted.
        if tok in leaf_value_opts and (i + 1) < len(args):
            remaining.append(tok)
            remaining.append(args[i + 1])
            i += 2
            continue

        if tok in ("--yes", "-y") and tok not in leaf_opts:
            saw_yes = True

        if tok in _HOISTABLE_BOOL_FLAGS and tok not in leaf_opts:
            hoisted.append(tok)
            i += 1
            continue

        if tok in _HOISTABLE_VALUE_FLAGS and tok not in leaf_opts and (i + 1) < len(args):
            hoisted.append(tok)
            hoisted.append(args[i + 1])
            i += 2
            continue

        matched_eq = False
        for vflag in _HOISTABLE_VALUE_FLAGS:
            if vflag.startswith("--") and tok.startswith(f"{vflag}=") and vflag not in leaf_opts:
                hoisted.append(tok)
                matched_eq = True
                break
        if matched_eq:
            i += 1
            continue

        remaining.append(tok)
        i += 1

    return [*prefix, *hoisted, *remaining], saw_yes


class RootCliGroup(TyperGroup):
    """Custom root TyperGroup translating CliError to exact ExitCode (0..8) in CLI and CliRunner."""

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        if not getattr(ctx, "resilient_parsing", False) and args:
            reordered, saw_yes = _hoist_global_options(self, list(args))
            ctx.meta["fu_saw_yes"] = saw_yes
            args = reordered
        return super().parse_args(ctx, args)

    def invoke(self, ctx: Any) -> Any:
        try:
            try:
                result = super().invoke(ctx)
            except CliError as err:
                cli_ctx = ctx.obj if isinstance(getattr(ctx, "obj", None), CliContext) else None
                is_json = (
                    cli_ctx.is_json
                    if cli_ctx is not None
                    else (not sys.stdout.isatty())
                )
                emit_error(err, is_json=is_json)
                raise typer.Exit(code=int(err.exit_code)) from err

            cli_ctx = ctx.obj if isinstance(getattr(ctx, "obj", None), CliContext) else None
            if cli_ctx is not None:
                maybe_notify_update(
                    cli_ctx,
                    invoked_subcommand=getattr(ctx, "invoked_subcommand", None),
                )
            return result
        finally:
            cli_ctx = ctx.obj if isinstance(getattr(ctx, "obj", None), CliContext) else None
            if cli_ctx is not None:
                cli_ctx.close()


app = typer.Typer(
    name="fu",
    cls=RootCliGroup,
    help="Unified pure-REST CLI for account.fuckuestc.com, fuckuestc.com (wiki), and bbs.fuckuestc.com.",
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        sys.stdout.write(f"fu (fuckuestc-cli) {__version__}\n")
        sys.stdout.flush()
        raise typer.Exit(code=0)


@app.callback()
def root_callback(
    ctx: typer.Context,
    profile: Annotated[
        str | None,
        typer.Option("-p", "--profile", help="Target profile name (overrides FUCKUESTC_PROFILE)."),
    ] = None,
    token: Annotated[
        str | None,
        typer.Option("--token", help="Bearer token override (overrides FUCKUESTC_TOKEN)."),
    ] = None,
    account_url: Annotated[
        str | None,
        typer.Option("--account-url", help="Override account base URL."),
    ] = None,
    wiki_url: Annotated[
        str | None,
        typer.Option("--wiki-url", help="Override wiki base URL."),
    ] = None,
    bbs_url: Annotated[
        str | None,
        typer.Option("--bbs-url", help="Override bbs base URL."),
    ] = None,
    format_name: Annotated[
        str,
        typer.Option(
            "-f",
            "--format",
            help="Output format: auto | table | json | jsonl | markdown | plain.",
        ),
    ] = "auto",
    json_output: Annotated[
        bool,
        typer.Option("--json", help="Emit JSON output (equivalent to --format json)."),
    ] = False,
    timeout: Annotated[
        float | None,
        typer.Option("--timeout", help="Per-request HTTP timeout in seconds."),
    ] = None,
    retries: Annotated[
        int | None,
        typer.Option("--retries", help="Max retries for idempotent transient HTTP/network errors."),
    ] = None,
    no_proxy: Annotated[
        bool,
        typer.Option(
            "--no-proxy",
            help="Ignore HTTP(S)/SOCKS proxy environment variables (or set FUCKUESTC_NO_PROXY=1).",
        ),
    ] = False,
    yes: Annotated[
        bool,
        typer.Option("-y", "--yes", help="Skip interactive confirmation prompts."),
    ] = False,
    dry_run: Annotated[
        bool,
        typer.Option("--dry-run", help="Preview mutating operations without sending write requests."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("-v", "--verbose", help="Log redacted HTTP request trace to stderr."),
    ] = False,
    quiet: Annotated[
        bool,
        typer.Option("-q", "--quiet", help="Minimal output mode."),
    ] = False,
    version: Annotated[
        bool,
        typer.Option(
            "-V",
            "--version",
            callback=_version_callback,
            is_eager=True,
            help="Show CLI version and exit.",
        ),
    ] = False,
) -> None:
    """Configure global execution context for all subcommands."""
    _ = version
    fmt = format_name.strip().lower()
    if fmt not in VALID_FORMATS:
        raise CliError(
            f"Unsupported --format '{format_name}'. Choose from: {', '.join(VALID_FORMATS)}.",
            ExitCode.USAGE,
        )
    effective_yes = bool(yes or ctx.meta.get("fu_saw_yes"))
    ctx.obj = build_cli_context(
        profile=profile,
        token=token,
        account_url=account_url,
        wiki_url=wiki_url,
        bbs_url=bbs_url,
        format_name=fmt,
        json_flag=json_output,
        timeout=timeout,
        retries=retries,
        yes=effective_yes,
        dry_run=dry_run,
        quiet=quiet,
        verbose=verbose,
        no_proxy=no_proxy,
    )


@app.command("completion")
def completion_command(
    shell: Annotated[
        str,
        typer.Argument(help="Shell type: bash | zsh | fish."),
    ],
) -> None:
    """Generate shell completion script for bash, zsh, or fish."""
    norm = shell.strip().lower()
    if norm not in SUPPORTED_COMPLETION_SHELLS:
        raise CliError(
            f"Unsupported shell '{shell}'. Expected one of: bash, zsh, fish.",
            ExitCode.USAGE,
        )
    prog = "fuckuestc" if sys.argv and sys.argv[0].endswith("fuckuestc") else "fu"
    complete_var = f"_{prog.upper().replace('-', '_')}_COMPLETE"
    script = get_completion_script(
        prog_name=prog,
        complete_var=complete_var,
        shell=norm,
    )
    sys.stdout.write(script if script.endswith("\n") else script + "\n")
    sys.stdout.flush()


app.add_typer(config_cmd.app, name="config")
app.add_typer(auth_cmd.app, name="auth")
app.add_typer(admin_cmd.app, name="admin")
app.command("api")(raw_api_command)
app.command("upgrade")(upgrade_command)


def _mount_optional_domain_apps() -> None:
    """Mount bbs and wiki domain subcommands gracefully without failing if not yet written."""
    for domain in ("bbs", "wiki"):
        mod_name = f"fuckuestc_cli.commands.{domain}"
        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            if exc.name != mod_name:
                raise
        else:
            app.add_typer(mod.app, name=domain)


_mount_optional_domain_apps()


def run() -> None:
    """Console script entry point for both `fu` and `fuckuestc`."""
    try:
        app()
    except CliError as err:
        emit_error(err, is_json=not sys.stdout.isatty())
        sys.exit(int(err.exit_code))
