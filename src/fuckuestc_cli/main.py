"""Root Typer application, lazy subcommand loader, global option hoisting, and exception -> exit code runner."""

from __future__ import annotations

import importlib
import sys
from typing import Annotated, Any

import typer
from typer.core import TyperCommand, TyperGroup

from . import __version__
from .config import VALID_FORMATS
from .context import CliContext, build_cli_context
from .errors import CliError, ExitCode
from .output import emit_error

SUPPORTED_COMPLETION_SHELLS = ("bash", "zsh", "fish")

# Lazy-loaded top-level subcommands: name -> (module_path, attr_name, kind, short_help)
_LAZY_SUBCOMMANDS: dict[str, tuple[str, str, str, str]] = {
    "config": (
        "fuckuestc_cli.commands.config_cmd",
        "app",
        "typer",
        "Manage CLI profiles and local configuration (~/.config/fuckuestc/config.toml).",
    ),
    "auth": (
        "fuckuestc_cli.commands.auth",
        "app",
        "typer",
        "Authenticate with account.fuckuestc.com and manage personal fuk_ API keys.",
    ),
    "admin": (
        "fuckuestc_cli.commands.admin",
        "app",
        "typer",
        "Manage users, roles, invites, sessions, and audit logs on account.fuckuestc.com.",
    ),
    "bbs": (
        "fuckuestc_cli.commands.bbs",
        "app",
        "typer",
        "Browse, search, download attachments, and manage bookmarks/progress on bbs.fuckuestc.com.",
    ),
    "wiki": (
        "fuckuestc_cli.commands.wiki",
        "app",
        "typer",
        "Read, curate, upload media, and manage artifacts/imports on fuckuestc.com.",
    ),
    "api": (
        "fuckuestc_cli.commands.raw_api",
        "raw_api_command",
        "command",
        "Send an authenticated raw HTTP request to account, wiki, or bbs.",
    ),
    "upgrade": (
        "fuckuestc_cli.updater",
        "upgrade_command",
        "command",
        "Check for updates or self-upgrade `fu` (`fuckuestc-cli`) to the latest verified wheel via `uv`.",
    ),
}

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


def _lookup_subcommand(group: Any, ctx: Any, name: str) -> Any:
    commands = getattr(group, "commands", None)
    if isinstance(commands, dict) and name in commands:
        return commands[name]
    get_cmd = getattr(group, "get_command", None)
    if callable(get_cmd):
        return get_cmd(ctx, name)
    return None


def _resolve_leaf_option_names(
    root_group: TyperGroup, ctx: Any, args: list[str]
) -> tuple[set[str], set[str], int]:
    """Walk subcommand path in `args` to discover option flags owned by the leaf command.

    Only loads the single top-level subcommand actually referenced in `args`.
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
        sub = _lookup_subcommand(cur, ctx, tok)
        if sub is not None:
            if cmd_start_idx is None:
                cmd_start_idx = idx
            cur = sub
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
    root_group: TyperGroup, ctx: Any, args: list[str]
) -> tuple[list[str], bool]:
    """Hoist unambiguous root options placed after subcommands; track whether --yes was seen."""
    leaf_opts, leaf_value_opts, cmd_start_idx = _resolve_leaf_option_names(root_group, ctx, args)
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
    """Lazy-loading root TyperGroup translating CliError to exact ExitCode (0..8)."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._formatting_help = False

    def list_commands(self, ctx: Any) -> list[str]:
        return sorted(set(self.commands.keys()) | set(_LAZY_SUBCOMMANDS.keys()))

    def format_help(self, ctx: Any, formatter: Any) -> None:
        prev = self._formatting_help
        self._formatting_help = True
        try:
            return super().format_help(ctx, formatter)
        finally:
            self._formatting_help = prev

    def get_command(self, ctx: Any, cmd_name: str) -> Any:
        existing = self.commands.get(cmd_name)
        if existing is not None:
            return existing

        spec = _LAZY_SUBCOMMANDS.get(cmd_name)
        if spec is None:
            return None

        mod_name, attr_name, kind, short_help = spec
        if self._formatting_help:
            return TyperCommand(name=cmd_name, help=short_help, short_help=short_help)

        try:
            mod = importlib.import_module(mod_name)
        except ModuleNotFoundError as exc:
            if exc.name == mod_name:
                return None
            raise

        target = getattr(mod, attr_name)
        if kind == "typer":
            cmd = typer.main.get_group(target)
            cmd.name = cmd_name
        else:
            wrapper = typer.Typer()
            wrapper.command(cmd_name)(target)
            cmd = typer.main.get_command(wrapper)
            cmd.name = cmd_name

        self.commands[cmd_name] = cmd
        return cmd

    def parse_args(self, ctx: Any, args: list[str]) -> list[str]:
        if not getattr(ctx, "resilient_parsing", False) and args:
            reordered, saw_yes = _hoist_global_options(self, ctx, list(args))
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
            if (
                cli_ctx is not None
                and not cli_ctx.quiet
                and not cli_ctx.is_json
                and cli_ctx.format != "json"
                and cli_ctx.effective_format not in ("json", "jsonl", "plain")
                and cli_ctx.app_config.auto_update_check
            ):
                invoked = getattr(ctx, "invoked_subcommand", None)
                if invoked not in ("upgrade", "completion"):
                    from .updater import maybe_notify_update

                    maybe_notify_update(cli_ctx, invoked_subcommand=invoked)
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
    from typer._completion_shared import get_completion_script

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


def run() -> None:
    """Console script entry point for both `fu` and `fuckuestc`."""
    args = sys.argv[1:]
    if len(args) == 1 and args[0] in ("-V", "--version"):
        sys.stdout.write(f"fu (fuckuestc-cli) {__version__}\n")
        sys.stdout.flush()
        return

    try:
        app()
    except CliError as err:
        emit_error(err, is_json=not sys.stdout.isatty())
        sys.exit(int(err.exit_code))
