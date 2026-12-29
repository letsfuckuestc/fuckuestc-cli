"""TTY-adaptive output formatting engine (table, json, jsonl, markdown, plain)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
import json
import sys
from typing import Any

from .errors import CliError

COLLECTION_CANDIDATE_KEYS = (
    "items",
    "results",
    "threads",
    "posts",
    "forums",
    "users",
    "keys",
    "invites",
    "codes",
    "artifacts",
    "revisions",
    "media",
    "bookmarks",
    "feeds",
    "categories",
    "tags",
)


def resolve_output_format(
    requested_format: str,
    *,
    json_flag: bool = False,
    default_format: str = "auto",
    stdout_isatty: bool | None = None,
) -> tuple[str, bool]:
    """Return (effective_format, is_json) according to TTY and flag precedence."""
    if json_flag:
        return "json", True

    fmt = (requested_format or "auto").lower()
    if fmt == "auto":
        cfg_fmt = (default_format or "auto").lower()
        if cfg_fmt != "auto":
            fmt = cfg_fmt

    if fmt == "auto":
        is_tty = sys.stdout.isatty() if stdout_isatty is None else stdout_isatty
        if not is_tty:
            return "json", True
        return "table", False

    return fmt, fmt in ("json", "jsonl")


def _lookup_path(row: Any, key: str) -> Any:
    if isinstance(row, Mapping):
        if key in row:
            return row[key]
        if "." in key:
            cur: Any = row
            for part in key.split("."):
                if isinstance(cur, Mapping) and part in cur:
                    cur = cur[part]
                else:
                    return None
            return cur
    return None


def _resolve_column_pair(
    col: tuple[str, str], sample_rows: Sequence[Any]
) -> tuple[str, str]:
    """Support (field_key, header_label) primarily, gracefully rescuing (header, key)."""
    first, second = col
    for row in sample_rows:
        if isinstance(row, Mapping):
            if _lookup_path(row, first) is not None or first in row:
                return first, second
            if _lookup_path(row, second) is not None or second in row:
                return second, first
            break
    return first, second


_EPOCH_MIN_SECONDS = 946684800  # 2000-01-01T00:00:00Z
_EPOCH_MAX_SECONDS = 4102444800  # 2100-01-01T00:00:00Z


def _format_cell(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, (list, tuple)):
        if all(not isinstance(x, (dict, list)) for x in val):
            return ", ".join(str(x) for x in val)
        return json.dumps(val, ensure_ascii=False)
    if isinstance(val, dict):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


def _format_table_cell(val: Any, *, field_key: str | None = None) -> str:
    """Format cell values for human Rich table display only (never JSON/JSONL/plain/markdown)."""
    if (
        field_key
        and field_key.lower().split(".")[-1].endswith("_at")
        and isinstance(val, int)
        and not isinstance(val, bool)
        and _EPOCH_MIN_SECONDS <= val <= _EPOCH_MAX_SECONDS
    ):
        try:
            return datetime.fromtimestamp(val).strftime("%Y-%m-%d %H:%M")
        except (OSError, OverflowError, ValueError):
            pass
    return _format_cell(val)


def _should_show_table_lines(rendered_rows: Sequence[Sequence[str]]) -> bool:
    for row in rendered_rows:
        for cell in row:
            if "\n" in cell or len(cell) > 60:
                return True
    return False


def _extract_rows(data: Any, *, has_columns: bool = False) -> list[Any] | None:
    if isinstance(data, list):
        return data
    if isinstance(data, Mapping):
        for key in COLLECTION_CANDIDATE_KEYS:
            candidate = data.get(key)
            if isinstance(candidate, list):
                return candidate
        if has_columns:
            list_vals = [v for v in data.values() if isinstance(v, list)]
            if len(list_vals) == 1:
                return list_vals[0]
    return None


def emit_output(
    data: Any,
    *,
    effective_format: str,
    quiet: bool = False,
    columns: Sequence[tuple[str, str]] | None = None,
    title: str | None = None,
    plain_field: str | None = None,
    markdown_text: str | None = None,
    plain_text: str | None = None,
) -> None:
    """Render structured CLI output to stdout."""
    fmt = effective_format.lower()

    if fmt == "json":
        sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
        sys.stdout.flush()
        return

    if fmt == "jsonl":
        rows = _extract_rows(data, has_columns=columns is not None)
        if rows is not None:
            for item in rows:
                sys.stdout.write(json.dumps(item, ensure_ascii=False) + "\n")
        else:
            sys.stdout.write(json.dumps(data, ensure_ascii=False) + "\n")
        sys.stdout.flush()
        return

    if quiet and plain_field:
        fmt = "plain"

    if fmt == "markdown":
        if markdown_text is not None:
            text = markdown_text if markdown_text.endswith("\n") else markdown_text + "\n"
            sys.stdout.write(text)
            sys.stdout.flush()
            return
        if isinstance(data, str):
            sys.stdout.write(data if data.endswith("\n") else data + "\n")
            sys.stdout.flush()
            return
        rows = _extract_rows(data, has_columns=columns is not None)
        if rows is not None:
            resolved_cols = (
                [_resolve_column_pair(c, rows) for c in columns]
                if columns
                else (
                    [(str(k), str(k)) for k in rows[0].keys()]
                    if rows and isinstance(rows[0], Mapping)
                    else [("value", "Value")]
                )
            )
            lines: list[str] = []
            if title:
                lines.append(f"## {title}\n")
            headers = [label for _, label in resolved_cols]
            lines.append("| " + " | ".join(headers) + " |")
            lines.append("| " + " | ".join("---" for _ in headers) + " |")
            for row in rows:
                if isinstance(row, Mapping):
                    cells = [
                        _format_table_cell(_lookup_path(row, k), field_key=k)
                        .replace("|", "\\|")
                        .replace("\n", " ")
                        for k, _ in resolved_cols
                    ]
                else:
                    cells = [_format_cell(row).replace("|", "\\|").replace("\n", " ")]
                lines.append("| " + " | ".join(cells) + " |")
            sys.stdout.write("\n".join(lines) + "\n")
            sys.stdout.flush()
            return
        if isinstance(data, Mapping):
            lines = [f"## {title}\n"] if title else []
            for k, v in data.items():
                key_str = str(k)
                lines.append(f"- **{key_str}**: {_format_table_cell(v, field_key=key_str)}")
            sys.stdout.write("\n".join(lines) + "\n")
            sys.stdout.flush()
            return
        sys.stdout.write(_format_cell(data) + "\n")
        sys.stdout.flush()
        return

    if fmt == "plain":
        if plain_text is not None and not quiet:
            text = plain_text if plain_text.endswith("\n") else plain_text + "\n"
            sys.stdout.write(text)
            sys.stdout.flush()
            return
        if isinstance(data, str):
            sys.stdout.write(data if data.endswith("\n") else data + "\n")
            sys.stdout.flush()
            return
        if plain_field:
            if isinstance(data, Mapping) and plain_field in data:
                val = data[plain_field]
                if isinstance(val, list):
                    for item in val:
                        sys.stdout.write(f"{_format_cell(item)}\n")
                else:
                    sys.stdout.write(f"{_format_cell(val)}\n")
                sys.stdout.flush()
                return
            rows = _extract_rows(data, has_columns=columns is not None)
            if rows is not None:
                for row in rows:
                    val = _lookup_path(row, plain_field) if isinstance(row, Mapping) else row
                    if val is not None:
                        sys.stdout.write(f"{_format_cell(val)}\n")
                sys.stdout.flush()
                return
        rows = _extract_rows(data, has_columns=columns is not None)
        if rows is not None:
            if columns:
                resolved_cols = [_resolve_column_pair(c, rows) for c in columns]
                for row in rows:
                    if isinstance(row, Mapping):
                        vals = [_format_cell(_lookup_path(row, k)) for k, _ in resolved_cols]
                        sys.stdout.write("\t".join(vals) + "\n")
                    else:
                        sys.stdout.write(f"{_format_cell(row)}\n")
            else:
                for row in rows:
                    if isinstance(row, Mapping):
                        sys.stdout.write(
                            "\t".join(_format_cell(v) for v in row.values()) + "\n"
                        )
                    else:
                        sys.stdout.write(f"{_format_cell(row)}\n")
            sys.stdout.flush()
            return
        if isinstance(data, Mapping):
            for k, v in data.items():
                sys.stdout.write(f"{k}\t{_format_cell(v)}\n")
            sys.stdout.flush()
            return
        sys.stdout.write(f"{_format_cell(data)}\n")
        sys.stdout.flush()
        return

    # Default: human-friendly Rich table / key-value rendering
    if markdown_text is not None and columns is None:
        sys.stdout.write(markdown_text if markdown_text.endswith("\n") else markdown_text + "\n")
        sys.stdout.flush()
        return

    if isinstance(data, str):
        sys.stdout.write(data if data.endswith("\n") else data + "\n")
        sys.stdout.flush()
        return

    from rich.console import Console
    from rich.table import Table

    console = Console(file=sys.stdout, highlight=False)

    rows = _extract_rows(data, has_columns=columns is not None)
    if columns is not None:
        target_rows = rows if rows is not None else ([data] if isinstance(data, Mapping) else [])
        resolved_cols = [_resolve_column_pair(c, target_rows) for c in columns]
        rendered_rows: list[list[str]] = []
        for row in target_rows:
            if isinstance(row, Mapping):
                rendered_rows.append(
                    [_format_table_cell(_lookup_path(row, k), field_key=k) for k, _ in resolved_cols]
                )
            else:
                rendered_rows.append(
                    [_format_table_cell(row), *["" for _ in resolved_cols[1:]]]
                )
        table = Table(title=title, show_lines=_should_show_table_lines(rendered_rows))
        for _, header in resolved_cols:
            table.add_column(header, overflow="fold", no_wrap=False)
        for cells in rendered_rows:
            table.add_row(*cells)
        console.print(table)
        return

    if rows is not None:
        if not rows:
            if not quiet:
                console.print(f"{title + ': ' if title else ''}(no items)")
            return
        if isinstance(rows[0], Mapping):
            keys = [str(k) for k in rows[0].keys()]
            rendered_rows = []
            for row in rows:
                if isinstance(row, Mapping):
                    rendered_rows.append(
                        [_format_table_cell(row.get(k), field_key=k) for k in keys]
                    )
                else:
                    rendered_rows.append([_format_table_cell(row)])
            table = Table(title=title, show_lines=_should_show_table_lines(rendered_rows))
            for k in keys:
                table.add_column(k, overflow="fold", no_wrap=False)
            for cells in rendered_rows:
                table.add_row(*cells)
            console.print(table)
            return
        for item in rows:
            sys.stdout.write(f"{_format_cell(item)}\n")
        sys.stdout.flush()
        return

    if isinstance(data, Mapping):
        table = Table(title=title, show_header=False, box=None, pad_edge=False)
        table.add_column("Key", style="bold", overflow="fold", no_wrap=False)
        table.add_column("Value", overflow="fold", no_wrap=False)
        for k, v in data.items():
            key_str = str(k)
            table.add_row(key_str, _format_table_cell(v, field_key=key_str))
        console.print(table)
        return

    sys.stdout.write(f"{_format_cell(data)}\n")
    sys.stdout.flush()


def emit_error(err: CliError, *, is_json: bool = False) -> None:
    """Write structured or human-readable CLI error output to stderr."""
    if is_json:
        payload: dict[str, Any] = {
            "ok": False,
            "error": err.message,
            "exit_code": int(err.exit_code),
        }
        if err.hint:
            payload["hint"] = err.hint
        if err.payload is not None:
            payload["details"] = err.payload
        sys.stderr.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stderr.flush()
        return

    sys.stderr.write(f"Error: {err.message}\n")
    if err.hint:
        sys.stderr.write(f"Hint: {err.hint}\n")
    sys.stderr.flush()
