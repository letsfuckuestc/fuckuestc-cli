"""Frozen CliContext and get_context contract shared across all subcommands."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
import sys
import threading
from typing import TYPE_CHECKING, Any, Literal

import typer

from .config import AppConfig, ProfileConfig, is_no_proxy_env, load_config, resolve_effective_profile
from .errors import CliError, ExitCode
from .output import emit_output, resolve_output_format

if TYPE_CHECKING:
    import httpx
    from .http_client import RestClient, ServiceName


@dataclass
class CliContext:
    """Execution context populated by root callback and consumed by domain commands."""

    profile_name: str
    format: str = "auto"
    is_json: bool = False
    yes: bool = False
    dry_run: bool = False
    quiet: bool = False
    verbose: bool = False
    timeout: float = 20.0
    retries: int = 2
    no_proxy: bool = False
    cli_token: str | None = None
    config_dir: Path | None = None
    app_config: AppConfig = field(default_factory=AppConfig)
    profile: ProfileConfig = field(default_factory=ProfileConfig)
    effective_format: str = "table"
    transport: httpx.BaseTransport | None = None
    _client: RestClient | None = field(default=None, init=False, repr=False)
    _client_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    @property
    def client(self) -> RestClient:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    from .http_client import RestClient

                    self._client = RestClient(
                        profile_name=self.profile_name,
                        profile=self.profile,
                        timeout=self.timeout,
                        retries=self.retries,
                        verbose=self.verbose,
                        cli_token=self.cli_token,
                        no_proxy=self.no_proxy,
                        config_dir=self.config_dir,
                        transport=self.transport,
                    )
        return self._client

    def close(self) -> None:
        """Close underlying pooled HTTP client resources if initialized."""
        with self._client_lock:
            client = self._client
            self._client = None
        if client is not None:
            client.close()

    def request(
        self,
        service: Literal["account", "bbs", "wiki"],
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        data: Any = None,
        files: Any = None,
        headers: dict[str, str] | None = None,
        require_auth: bool = True,
        token_override: str | None = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        service_name: ServiceName = service
        return self.client.request(
            service_name,
            method,
            path,
            params=params,
            json_body=json_body,
            data=data,
            files=files,
            headers=headers,
            require_auth=require_auth,
            token_override=token_override,
            follow_redirects=follow_redirects,
        )

    def request_json(
        self,
        service: Literal["account", "bbs", "wiki"],
        method: str,
        path: str,
        **kwargs: Any,
    ) -> Any:
        return self.client.request_json(service, method, path, **kwargs)

    def emit(
        self,
        data: Any,
        *,
        columns: Sequence[tuple[str, str]] | None = None,
        title: str | None = None,
        plain_field: str | None = None,
        markdown_text: str | None = None,
        plain_text: str | None = None,
    ) -> None:
        emit_output(
            data,
            effective_format=self.effective_format,
            quiet=self.quiet,
            columns=columns,
            title=title,
            plain_field=plain_field,
            markdown_text=markdown_text,
            plain_text=plain_text,
        )

    def confirm_or_abort(self, prompt: str) -> None:
        """Prompt user interactively unless --yes is set; fail with ExitCode.USAGE on non-TTY."""
        if self.yes:
            return
        if not sys.stdin.isatty():
            raise CliError(
                f"Confirmation required ('{prompt}'), but stdin is not an interactive TTY.",
                ExitCode.USAGE,
                hint="Pass --yes (-y) to confirm non-interactively.",
            )
        sys.stderr.write(f"{prompt} [y/N]: ")
        sys.stderr.flush()
        answer = sys.stdin.readline().strip().lower()
        if answer not in ("y", "yes"):
            raise CliError("Aborted by user.", ExitCode.USAGE)


def build_cli_context(
    *,
    profile: str | None = None,
    token: str | None = None,
    account_url: str | None = None,
    wiki_url: str | None = None,
    bbs_url: str | None = None,
    format_name: str = "auto",
    json_flag: bool = False,
    timeout: float | None = None,
    retries: int | None = None,
    yes: bool = False,
    dry_run: bool = False,
    quiet: bool = False,
    verbose: bool = False,
    no_proxy: bool = False,
    config_dir: Path | None = None,
    transport: httpx.BaseTransport | None = None,
) -> CliContext:
    """Construct a CliContext from global options, env vars, and config.toml."""
    app_cfg = load_config(config_dir)
    prof_name, prof_cfg = resolve_effective_profile(
        app_cfg,
        profile_override=profile,
        account_url_override=account_url,
        wiki_url_override=wiki_url,
        bbs_url_override=bbs_url,
    )
    effective_fmt, is_json = resolve_output_format(
        format_name,
        json_flag=json_flag,
        default_format=app_cfg.default_format,
    )
    resolved_timeout = float(timeout) if timeout is not None else float(app_cfg.timeout)
    if resolved_timeout <= 0:
        raise CliError("--timeout must be greater than 0.", ExitCode.USAGE)
    resolved_retries = int(retries) if retries is not None else int(app_cfg.retries)
    if resolved_retries < 0:
        raise CliError("--retries must be non-negative.", ExitCode.USAGE)

    stored_format = "json" if json_flag else format_name.lower()
    return CliContext(
        profile_name=prof_name,
        format=stored_format,
        is_json=is_json,
        yes=yes,
        dry_run=dry_run,
        quiet=quiet,
        verbose=verbose,
        timeout=resolved_timeout,
        retries=resolved_retries,
        no_proxy=bool(no_proxy or is_no_proxy_env()),
        cli_token=token,
        config_dir=config_dir,
        app_config=app_cfg,
        profile=prof_cfg,
        effective_format=effective_fmt,
        transport=transport,
    )


def get_context(ctx: typer.Context) -> CliContext:
    """Retrieve the active CliContext from a Typer context, initializing defaults if needed."""
    cur: typer.Context | None = ctx
    while cur is not None:
        if isinstance(cur.obj, CliContext):
            return cur.obj
        cur = cur.parent  # type: ignore[assignment]
    fallback = build_cli_context()
    ctx.obj = fallback
    return fallback
