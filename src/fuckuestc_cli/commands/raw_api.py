"""`fu api <account|wiki|bbs> <METHOD> <PATH>` raw REST escape hatch command."""

from __future__ import annotations

import json
import mimetypes
import os
from pathlib import Path
import sys
from typing import Annotated, Any, Literal, cast

import typer

from ..context import get_context
from ..credentials import redact_headers
from ..errors import CliError, ExitCode

VALID_SERVICES = ("account", "wiki", "bbs")
VALID_HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def _parse_query_pairs(pairs: list[str] | None) -> dict[str, Any] | None:
    if not pairs:
        return None
    params: dict[str, Any] = {}
    for item in pairs:
        if "=" not in item:
            raise CliError(
                f"Invalid query parameter '{item}': expected key=value.",
                ExitCode.USAGE,
            )
        k, v = item.split("=", 1)
        k = k.strip()
        if not k:
            raise CliError(f"Invalid query parameter '{item}': empty key.", ExitCode.USAGE)
        if k in params:
            cur = params[k]
            if isinstance(cur, list):
                cur.append(v)
            else:
                params[k] = [cur, v]
        else:
            params[k] = v
    return params


def _parse_header_pairs(pairs: list[str] | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if not pairs:
        return headers
    for item in pairs:
        if ":" not in item:
            raise CliError(
                f"Invalid header '{item}': expected 'Header: Value'.",
                ExitCode.USAGE,
            )
        k, v = item.split(":", 1)
        k = k.strip()
        if not k:
            raise CliError(f"Invalid header '{item}': empty header name.", ExitCode.USAGE)
        headers[k] = v.strip()
    return headers


def _load_data_payload(raw_spec: str) -> str:
    if raw_spec == "@-":
        return sys.stdin.read()
    if raw_spec.startswith("@"):
        file_path = Path(raw_spec[1:]).expanduser()
        if not file_path.is_file():
            raise CliError(f"Request body file not found: '{file_path}'.", ExitCode.USAGE)
        try:
            return file_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise CliError(f"Failed to read '{file_path}': {exc}", ExitCode.ERROR) from exc
    return raw_spec


def raw_api_command(
    ctx: typer.Context,
    service: Annotated[
        str,
        typer.Argument(help="Target service: account | wiki | bbs."),
    ],
    method: Annotated[
        str,
        typer.Argument(help="HTTP method: GET | POST | PUT | PATCH | DELETE | HEAD | OPTIONS."),
    ],
    path: Annotated[
        str,
        typer.Argument(help="Endpoint path starting with '/' (e.g. /api/health)."),
    ],
    query: Annotated[
        list[str] | None,
        typer.Option("-q", "--query", help="Query parameter k=v (repeatable)."),
    ] = None,
    data: Annotated[
        str | None,
        typer.Option("-d", "--data", help="Request body as JSON/text, @file, or @- for stdin."),
    ] = None,
    field: Annotated[
        list[str] | None,
        typer.Option("-F", "--field", help="Multipart form field k=@file or k=value (repeatable)."),
    ] = None,
    header: Annotated[
        list[str] | None,
        typer.Option("-H", "--header", help="Custom HTTP header 'K: V' (repeatable)."),
    ] = None,
    token_env: Annotated[
        str | None,
        typer.Option(
            "--token-env",
            help="Read Bearer token from this environment variable (e.g. BBS_EDITORIAL_API_TOKEN).",
        ),
    ] = None,
    no_auth: Annotated[
        bool,
        typer.Option("--no-auth", help="Do not attach stored Bearer credentials."),
    ] = False,
    follow_redirects: Annotated[
        bool,
        typer.Option("-L", "--follow-redirects", help="Follow HTTP 3xx redirects."),
    ] = False,
    output: Annotated[
        Path | None,
        typer.Option("-o", "--output", help="Write raw response bytes directly to a file."),
    ] = None,
) -> None:
    """Send an authenticated raw HTTP request to account, wiki, or bbs."""
    cli_ctx = get_context(ctx)

    svc = service.strip().lower()
    if svc not in VALID_SERVICES:
        raise CliError(
            f"Unknown service '{service}'. Expected one of: account, wiki, bbs.",
            ExitCode.USAGE,
        )
    target_service = cast(Literal["account", "wiki", "bbs"], svc)

    upper_method = method.strip().upper()
    if upper_method not in VALID_HTTP_METHODS:
        raise CliError(
            f"Unsupported HTTP method '{method}'. Expected one of: {', '.join(sorted(VALID_HTTP_METHODS))}.",
            ExitCode.USAGE,
        )

    if data is not None and field:
        raise CliError("Cannot combine -d/--data with -F/--field.", ExitCode.USAGE)

    params = _parse_query_pairs(query)
    headers = _parse_header_pairs(header)

    token_override: str | None = None
    if token_env is not None:
        env_name = token_env.strip()
        if not env_name:
            raise CliError("--token-env requires a non-empty variable name.", ExitCode.USAGE)
        env_val = os.environ.get(env_name, "").strip()
        if not env_val:
            raise CliError(
                f"Environment variable '{env_name}' is unset or empty.",
                ExitCode.AUTH,
                hint=f"Export {env_name}=<token> before running with --token-env {env_name}.",
            )
        token_override = env_val

    json_body: Any = None
    raw_data: Any = None
    multipart_files: list[tuple[str, tuple[str | None, bytes, str | None]]] | None = None

    if data is not None:
        loaded = _load_data_payload(data)
        explicit_ct = next(
            (v for k, v in headers.items() if k.lower() == "content-type"),
            None,
        )
        if explicit_ct is None or "json" in explicit_ct.lower():
            try:
                json_body = json.loads(loaded)
            except ValueError as exc:
                if explicit_ct and "json" in explicit_ct.lower():
                    raise CliError(f"Invalid JSON payload in -d/--data: {exc}", ExitCode.USAGE) from exc
                raw_data = loaded.encode("utf-8")
        else:
            raw_data = loaded.encode("utf-8")

    if field:
        multipart_files = []
        for entry in field:
            if "=" not in entry:
                raise CliError(
                    f"Invalid form field '{entry}': expected k=@file or k=value.",
                    ExitCode.USAGE,
                )
            fk, fv = entry.split("=", 1)
            fk = fk.strip()
            if not fk:
                raise CliError(f"Invalid form field '{entry}': empty field name.", ExitCode.USAGE)
            if fv.startswith("@"):
                fpath = Path(fv[1:]).expanduser()
                if not fpath.is_file():
                    raise CliError(f"Multipart upload file not found: '{fpath}'.", ExitCode.USAGE)
                try:
                    fbytes = fpath.read_bytes()
                except OSError as exc:
                    raise CliError(f"Failed to read '{fpath}': {exc}", ExitCode.ERROR) from exc
                mime, _ = mimetypes.guess_type(fpath.name)
                multipart_files.append((fk, (fpath.name, fbytes, mime or "application/octet-stream")))
            else:
                multipart_files.append((fk, (None, fv.encode("utf-8"), None)))

    if cli_ctx.dry_run:
        cli_ctx.emit(
            {
                "dry_run": True,
                "service": target_service,
                "method": upper_method,
                "url": f"{cli_ctx.profile.service_url(target_service)}{path if path.startswith('/') else '/' + path}",
                "params": params,
                "headers": redact_headers(headers),
                "has_json_body": json_body is not None,
                "has_raw_data": raw_data is not None,
                "multipart_fields": [k for k, _ in (multipart_files or [])],
                "token_env": token_env,
            }
        )
        return

    resp = cli_ctx.request(
        target_service,
        upper_method,
        path,
        params=params,
        json_body=json_body,
        data=raw_data,
        files=multipart_files,
        headers=headers or None,
        require_auth=not no_auth,
        token_override=token_override,
        follow_redirects=follow_redirects,
    )

    if output is not None:
        out_path = output.expanduser()
        try:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(resp.content)
        except OSError as exc:
            raise CliError(f"Failed to write output file '{out_path}': {exc}", ExitCode.ERROR) from exc
        cli_ctx.emit(
            {
                "ok": True,
                "status_code": resp.status_code,
                "bytes": len(resp.content),
                "output": str(out_path),
            },
            plain_field="output",
        )
        return

    if not resp.content:
        if cli_ctx.is_json:
            cli_ctx.emit({"ok": True, "status_code": resp.status_code})
        return

    content_type = resp.headers.get("Content-Type", "").lower()
    if "json" in content_type:
        try:
            cli_ctx.emit(resp.json())
            return
        except ValueError:
            pass
    else:
        try:
            parsed_json = resp.json()
            cli_ctx.emit(parsed_json)
            return
        except ValueError:
            pass

    text = resp.text
    sys.stdout.write(text if text.endswith("\n") else text + "\n")
    sys.stdout.flush()
