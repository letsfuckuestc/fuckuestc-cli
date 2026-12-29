"""Pure-REST `fu bbs` command suite for https://bbs.fuckuestc.com."""

from __future__ import annotations

from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
import inspect
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import TYPE_CHECKING, Any

import typer

if TYPE_CHECKING:
    import httpx

from ..bbcode import (
    bbcode_to_markdown,
    bbcode_to_plain,
    enrich_timestamp_iso,
    extract_attachment_refs,
    format_bbs_timestamp,
)
from ..context import CliContext, get_context
from ..errors import CliError, ExitCode

app = typer.Typer(
    name="bbs",
    help="Browse, search, download attachments, and manage bookmarks/progress on bbs.fuckuestc.com.",
    no_args_is_help=True,
)
forum_app = typer.Typer(
    name="forum",
    help="Inspect threads within a specific BBS forum board.",
    no_args_is_help=True,
)
thread_app = typer.Typer(
    name="thread",
    help="Read archived BBS threads (paginated excerpts or full stitched posts).",
    no_args_is_help=True,
)
attachment_app = typer.Typer(
    name="attachment",
    help="Inspect or download archived BBS attachments.",
    no_args_is_help=True,
)
media_app = typer.Typer(
    name="media",
    help="Resolve or download archived emoji and avatar media.",
    no_args_is_help=True,
)
bookmark_app = typer.Typer(
    name="bookmark",
    help="Manage personal BBS bookmarks, notes, pins, and tags.",
    no_args_is_help=True,
)
bookmark_tag_app = typer.Typer(
    name="tag",
    help="Rename or delete personal BBS bookmark tags.",
    no_args_is_help=True,
)
progress_app = typer.Typer(
    name="progress",
    help="Inspect, sync, or dismiss BBS thread read progress.",
    no_args_is_help=True,
)

bookmark_app.add_typer(bookmark_tag_app, name="tag")
app.add_typer(forum_app, name="forum")
app.add_typer(thread_app, name="thread")
app.add_typer(attachment_app, name="attachment")
app.add_typer(media_app, name="media")
app.add_typer(bookmark_app, name="bookmark")
app.add_typer(progress_app, name="progress")

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECT_HOPS = 5
_VALID_SCOPES = frozenset({"all", "title", "body", "author", "forum"})
_VALID_SEARCH_SORTS = frozenset({"newest", "oldest", "relevance", "hot"})
_VALID_SEARCH_GROUP_BY = frozenset({"none", "thread"})
_SEARCH_GROUP_MAX_PAGES = 5
_VALID_DISCOVERY_SORTS = frozenset({"latest", "created", "hot"})
_VALID_LATEST_SORTS = frozenset({"latest", "created"})
_VALID_HOT_WINDOWS = frozenset({"now", "7d", "30d", "all"})
_VALID_MEDIA_URL_KINDS = frozenset({"emoji", "avatar", "default_avatar"})
_VALID_MEDIA_DOWNLOAD_KINDS = frozenset({"emoji", "avatar"})
_VALID_BOOKMARK_TYPES = frozenset({"all", "thread", "floor"})
_VALID_BULK_ACTIONS = frozenset({"delete", "pin", "unpin", "add_tags", "remove_tags"})

_THREAD_LIST_COLUMNS: tuple[tuple[str, str], ...] = (
    ("thread_id", "Thread ID"),
    ("forum_name", "Forum"),
    ("subject", "Subject"),
    ("author", "Author"),
    ("reply_count", "Replies"),
    ("latest_post_at", "Latest Post"),
)




def _emit_collection(
    cli_ctx: CliContext,
    payload: Any,
    rows: Sequence[dict[str, Any]],
    *,
    columns: Sequence[tuple[str, str]] | None = None,
    title: str | None = None,
    plain_field: str | None = None,
    markdown_text: str | None = None,
    plain_text: str | None = None,
) -> None:
    eff = getattr(cli_ctx, "effective_format", cli_ctx.format)
    if eff == "json" or (cli_ctx.is_json and eff != "jsonl"):
        cli_ctx.emit(
            payload,
            columns=columns,
            title=title,
            plain_field=plain_field,
            markdown_text=markdown_text,
            plain_text=plain_text,
        )
    elif eff == "markdown" and markdown_text is not None:
        cli_ctx.emit(
            payload,
            columns=columns,
            title=title,
            plain_field=plain_field,
            markdown_text=markdown_text,
            plain_text=plain_text,
        )
    elif eff == "plain" and plain_text is not None and not cli_ctx.quiet:
        cli_ctx.emit(
            payload,
            columns=columns,
            title=title,
            plain_field=plain_field,
            markdown_text=markdown_text,
            plain_text=plain_text,
        )
    else:
        cli_ctx.emit(
            list(rows),
            columns=columns,
            title=title,
            plain_field=plain_field,
            markdown_text=markdown_text,
            plain_text=plain_text,
        )


def _check_not_incomplete(data: Any, *, context_label: str = "Search") -> None:
    """Raise ExitCode.INCOMPLETE (8) whenever timed_out or partial is truthy."""
    if isinstance(data, dict) and (data.get("timed_out") or data.get("partial")):
        warning = (
            data.get("warning")
            or f"{context_label} timed out or returned partial results; narrow your query or retry."
        )
        raise CliError(
            str(warning),
            ExitCode.INCOMPLETE,
            hint="Narrow filters/keywords or retry when database load is lower.",
            payload=data,
        )


def _same_origin(a: httpx.URL, b: httpx.URL) -> bool:
    def _port(u: httpx.URL) -> int | None:
        if u.port is not None:
            return u.port
        if u.scheme == "https":
            return 443
        if u.scheme == "http":
            return 80
        return None

    return (a.scheme.lower(), a.host.lower(), _port(a)) == (
        b.scheme.lower(),
        b.host.lower(),
        _port(b),
    )


def _extract_transport(cli_ctx: Any) -> httpx.BaseTransport | None:
    """Discover an underlying httpx transport (e.g. MockTransport in unit tests) if attached."""
    import httpx

    visited: set[int] = set()

    def _probe(obj: Any, depth: int) -> httpx.BaseTransport | None:
        if obj is None or depth > 2 or id(obj) in visited:
            return None
        visited.add(id(obj))
        if isinstance(obj, httpx.BaseTransport):
            return obj
        if isinstance(obj, httpx.Client):
            transport = getattr(obj, "_transport", None)
            if isinstance(transport, httpx.BaseTransport):
                return transport
        try:
            attrs = vars(obj)
        except TypeError:
            return None
        for val in attrs.values():
            found = _probe(val, depth + 1)
            if found is not None:
                return found
        return None

    found = _probe(cli_ctx, 0)
    if found is not None:
        return found
    try:
        from ..http_client import get_test_transport

        return get_test_transport()
    except ImportError:
        return None


def _map_external_http_error(resp: httpx.Response) -> CliError:
    status = resp.status_code
    if status == 400:
        code = ExitCode.USAGE
    elif status == 401:
        code = ExitCode.AUTH
    elif status == 403:
        code = ExitCode.PERMISSION
    elif status in (404, 410):
        code = ExitCode.NOT_FOUND
    elif status == 409:
        code = ExitCode.CONFLICT
    elif status == 429:
        code = ExitCode.RATE_LIMITED
    elif status == 503:
        code = ExitCode.INCOMPLETE
    else:
        code = ExitCode.ERROR
    return CliError(
        f"Download target returned HTTP {status}",
        code,
    )


def _is_loopback_host(host: str) -> bool:
    low = (host or "").strip().lower().strip("[]")
    return low in ("127.0.0.1", "localhost", "::1") or low.endswith(".localhost")


def _open_external_redirect_client(cli_ctx: CliContext, target_url: httpx.URL) -> httpx.Client:
    """Create a clean, header-free httpx.Client respecting transport, --no-proxy, loopback, and socks:// env."""
    import httpx

    rest_client = getattr(cli_ctx, "_client", None)
    if rest_client is not None:
        factory = getattr(rest_client, "new_external_http_client", None)
        if callable(factory):
            params = inspect.signature(factory).parameters
            if len(params) >= 1:
                return factory(str(target_url))
            return factory()

    transport = _extract_transport(cli_ctx)
    no_proxy_env = os.environ.get("FUCKUESTC_NO_PROXY", "").strip().lower() in ("1", "true", "yes", "on")
    no_proxy = bool(getattr(cli_ctx, "no_proxy", False) or no_proxy_env or _is_loopback_host(target_url.host))

    client_kwargs: dict[str, Any] = {
        "timeout": cli_ctx.timeout,
        "follow_redirects": False,
    }
    if transport is not None:
        client_kwargs["transport"] = transport
        client_kwargs["trust_env"] = False
        return httpx.Client(**client_kwargs)

    if no_proxy:
        client_kwargs["trust_env"] = False
        return httpx.Client(**client_kwargs)

    scheme = target_url.scheme.lower()
    env_keys = (
        ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")
        if scheme == "https"
        else ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
    )
    for key in env_keys:
        raw_proxy = os.environ.get(key, "").strip()
        if raw_proxy:
            if raw_proxy.lower().startswith("socks://"):
                client_kwargs["proxy"] = "socks5://" + raw_proxy[len("socks://") :]
                client_kwargs["trust_env"] = False
            break

    return httpx.Client(**client_kwargs)


def _download_with_safe_redirects(
    cli_ctx: CliContext,
    path: str,
    output_path: Path,
    *,
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Download a binary asset from BBS, stripping internal auth headers across origin redirects."""
    resp = cli_ctx.request("bbs", "GET", path, params=params, follow_redirects=True)
    initial_origin_url = resp.request.url
    on_internal_origin = True
    hops = 0

    while resp.status_code in _REDIRECT_STATUSES:
        hops += 1
        if hops > _MAX_REDIRECT_HOPS:
            raise CliError("Too many redirects while downloading media", ExitCode.ERROR)
        location = resp.headers.get("location")
        if not location:
            raise CliError("Redirect response missing Location header", ExitCode.ERROR)
        next_url = resp.request.url.join(location)
        if on_internal_origin and _same_origin(next_url, initial_origin_url):
            rel = next_url.path
            if next_url.query:
                rel = f"{rel}?{next_url.query.decode('ascii', errors='replace')}"
            resp = cli_ctx.request("bbs", "GET", rel, follow_redirects=False)
        else:
            on_internal_origin = False
            with _open_external_redirect_client(cli_ctx, next_url) as ext_client:
                resp = ext_client.get(str(next_url))
            if resp.status_code >= 400:
                raise _map_external_http_error(resp)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_bytes(resp.content)
    return {
        "ok": True,
        "path": str(output_path),
        "bytes": len(resp.content),
        "content_type": resp.headers.get("content-type", ""),
    }


def _split_csv(raw: str | None) -> list[str]:
    if raw is None:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _parse_positive_int_list(raw_values: Sequence[str] | None, *, option_name: str) -> list[int]:
    if not raw_values:
        return []
    out: list[int] = []
    seen: set[int] = set()
    for raw in raw_values:
        for tok in _split_csv(raw):
            try:
                val = int(tok)
            except ValueError as exc:
                raise CliError(f"Invalid integer '{tok}' in {option_name}.", ExitCode.USAGE) from exc
            if val <= 0:
                raise CliError(f"{option_name} values must be positive integers (got '{tok}').", ExitCode.USAGE)
            if val not in seen:
                seen.add(val)
                out.append(val)
    return out


_SEARCH_OPERATOR_PREFIXES = (
    "author:",
    "in:",
    "forum:",
    "board:",
    "topic:",
    "tid:",
    "after:",
    "before:",
    "has:",
    "with:",
)


def _extract_positive_search_terms(raw_query: str) -> list[str]:
    """Extract positive keyword terms from a search query string for representative ranking."""
    text = (raw_query or "").strip()
    if not text:
        return []
    tokens: list[tuple[str, bool]] = []
    pos = 0
    n = len(text)
    while pos < n:
        while pos < n and text[pos].isspace():
            pos += 1
        if pos >= n:
            break
        if text[pos] == '"':
            pos += 1
            parts: list[str] = []
            while pos < n:
                if text[pos] == '"':
                    if pos + 1 < n and text[pos + 1] == '"':
                        parts.append('"')
                        pos += 2
                    else:
                        pos += 1
                        break
                else:
                    parts.append(text[pos])
                    pos += 1
            phrase = "".join(parts).strip()
            if phrase:
                tokens.append((phrase, True))
            continue
        start = pos
        while pos < n and not text[pos].isspace():
            if text[pos] == '"' and (text[start:pos] in ("-", "@") or text[start:pos].endswith(":")):
                pos += 1
                while pos < n:
                    if text[pos] == '"':
                        if pos + 1 < n and text[pos + 1] == '"':
                            pos += 2
                        else:
                            pos += 1
                            break
                    else:
                        pos += 1
                break
            pos += 1
        word = text[start:pos].strip()
        if word:
            tokens.append((word, False))

    terms: list[str] = []
    seen: set[str] = set()
    idx = 0
    while idx < len(tokens):
        tok, is_quoted = tokens[idx]
        if is_quoted:
            low = tok.lower()
            if low not in seen:
                seen.add(low)
                terms.append(low)
            idx += 1
            continue
        if tok == "NOT":
            idx += 2
            continue
        if tok == "OR":
            idx += 1
            continue
        low = tok.lower()
        if tok.startswith(("-", "@")) or low.startswith(_SEARCH_OPERATOR_PREFIXES):
            idx += 1
            continue
        if low not in seen:
            seen.add(low)
            terms.append(low)
        idx += 1
    return terms


def _search_item_body_matches_terms(item: dict[str, Any], positive_terms: Sequence[str]) -> bool:
    if not positive_terms:
        return False
    excerpt = str(item.get("excerpt") or "")
    if not excerpt:
        return False
    plain_excerpt = bbcode_to_plain(excerpt).lower()
    raw_lower = excerpt.lower()
    return any((t in plain_excerpt or t in raw_lower) for t in positive_terms)


def _select_grouped_thread_hits(
    thread_order: Sequence[int],
    groups: dict[int, list[dict[str, Any]]],
    *,
    per_thread: int,
    positive_terms: Sequence[str],
    limit: int | None,
) -> tuple[list[dict[str, Any]], int, bool]:
    """Select top representative posts per thread, preferring body matches and OP over water replies."""
    selected_tids = list(thread_order[:limit]) if limit is not None else list(thread_order)
    truncated_threads = limit is not None and len(thread_order) > limit
    out: list[dict[str, Any]] = []
    for tid in selected_tids:
        items = groups[tid]
        hit_count = max(
            len(items),
            max((int(it.get("match_count") or 1) for it in items), default=1),
        )
        ranked = sorted(
            enumerate(items),
            key=lambda pair: (
                0 if _search_item_body_matches_terms(pair[1], positive_terms) else 1,
                0 if (bool(pair[1].get("title_matched")) and pair[1].get("sequence_no") == 1) else 1,
                0 if pair[1].get("sequence_no") == 1 else 1,
                pair[0],
            ),
        )
        for _orig_idx, chosen in ranked[:per_thread]:
            copy_item = dict(chosen)
            copy_item["thread_hit_count"] = hit_count
            out.append(copy_item)
    return out, len(selected_tids), truncated_threads


def _enrich_search_result_item(item: dict[str, Any], *, clean: bool) -> dict[str, Any]:
    out = enrich_timestamp_iso(item, ("posted_at",))
    if clean and "excerpt" in out and out["excerpt"] is not None:
        out["excerpt"] = bbcode_to_plain(out["excerpt"])
    return out


def _is_strict_int(val: Any) -> bool:
    return isinstance(val, int) and not isinstance(val, bool)


def _render_search_markdown(
    results: Sequence[dict[str, Any]],
    *,
    query: str = "",
    raw: bool = False,
    grouped: bool = False,
    total_estimate: int | None = None,
    total_relation: str | None = None,
    total_unit: str | None = None,
) -> str:
    heading = f"# BBS Search Results: {query}" if query else "# BBS Search Results"
    count_label = str(len(results))
    if _is_strict_int(total_estimate) and total_estimate >= 0:
        unit_suffix = f" {total_unit}" if total_unit else ""
        if total_relation == "eq":
            count_label = f"{len(results)} / {total_estimate}{unit_suffix}"
        elif total_relation == "gte":
            count_label = f"{len(results)} / ≥{total_estimate}{unit_suffix}"
        elif total_relation == "approx":
            count_label = f"{len(results)} / ~{total_estimate}{unit_suffix}"
    lines = [f"{heading} ({count_label})", ""]
    if not results:
        lines.append("_No matching posts or threads._")
        return "\n".join(lines) + "\n"
    for idx, item in enumerate(results, start=1):
        tid = item.get("thread_id", "")
        seq = item.get("sequence_no")
        subject = str(item.get("subject") or f"Thread #{tid}").strip()
        floor_part = f"#{seq}" if seq is not None else ""
        loc = f"tid={tid}, {floor_part}" if floor_part else f"tid={tid}"
        lines.append(f"## {idx}. {subject} (`{loc}`)")
        meta: list[str] = []
        if item.get("forum_name"):
            meta.append(f"Forum: {item['forum_name']}")
        if item.get("author"):
            meta.append(f"Author: {item['author']}")
        ts_str = format_bbs_timestamp(item.get("posted_at"))
        if ts_str:
            meta.append(ts_str)
        hit_cnt = item.get("thread_hit_count") if grouped else item.get("match_count")
        if hit_cnt is not None and int(hit_cnt) > 1:
            meta.append(f"Hits: {hit_cnt}")
        if meta:
            lines.append(" · ".join(meta))
        excerpt_raw = str(item.get("excerpt") or "")
        excerpt_text = excerpt_raw if raw else bbcode_to_markdown(excerpt_raw)
        if excerpt_text.strip():
            lines.append("")
            lines.append(excerpt_text.strip())
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


_VALID_THREAD_MEDIA_ORDERS = frozenset({"asc", "desc", "hot"})
_MAX_FLOOR_SPAN = 10_000
_FLOOR_GAP_COALESCE = 20
_MAX_NON_IMAGE_ATTACHMENT_RESOLVES = 50
_MAX_MEDIA_PAGES = 10
_FLOOR_TOKEN_RANGE_RE = re.compile(r"^(\d+)\s*-\s*(\d+)$")


def _attachment_md_label(att: dict[str, Any], *, plain: bool) -> str:
    aid = att.get("attachment_id", "")
    filename = str(att.get("filename") or att.get("alt") or f"attachment-{aid}").strip()
    url = str(att.get("url") or att.get("orig_url") or "").strip()
    kind = str(att.get("kind") or "").lower()
    ctype = str(att.get("content_type") or "").lower()
    is_image = kind == "image" or ctype.startswith("image/")
    if plain:
        if url:
            return f"[{'图片' if is_image else '附件'}: {filename} ({url})]"
        return f"[{'图片' if is_image else '附件'}: {filename}]"
    safe_name = filename.replace("[", "\\[").replace("]", "\\]")
    if url:
        return f"![{safe_name}]({url})" if is_image else f"[{safe_name}]({url})"
    return f"[附件 #{aid}: {safe_name}]"


def _make_attachment_resolver(
    att_by_id: dict[int, dict[str, Any]] | None,
    *,
    plain: bool,
):
    if not att_by_id:
        return None

    def _resolve(aid: int, _raw: str) -> str:
        att = att_by_id.get(aid)
        if att is None:
            return f"[附件 #{aid}]"
        return _attachment_md_label(att, plain=plain)

    return _resolve


def _render_thread_markdown(
    thread: dict[str, Any],
    posts: Sequence[dict[str, Any]],
    *,
    raw: bool = False,
    att_by_id: dict[int, dict[str, Any]] | None = None,
) -> str:
    tid = thread.get("thread_id", "")
    subject = str(thread.get("subject") or f"Thread #{tid}")
    forum_name = str(thread.get("forum_name") or "")
    author = str(thread.get("author") or "")
    created_str = format_bbs_timestamp(thread.get("created_at"))
    header_bits = [
        bit
        for bit in (
            f"Thread: #{tid}" if tid != "" else "",
            f"Forum: {forum_name}" if forum_name else "",
            f"Author: {author}" if author else "",
            f"Created: {created_str}" if created_str else "",
        )
        if bit
    ]
    resolver = _make_attachment_resolver(att_by_id, plain=False)
    lines = [f"# {subject}"]
    if header_bits:
        lines.append(" · ".join(header_bits))
    lines.append("")
    for post in posts:
        seq = post.get("sequence_no")
        p_author = str(post.get("author") or "").strip()
        posted_str = format_bbs_timestamp(post.get("posted_at"))
        floor_label = f"#{seq}" if seq is not None else "Post"
        head_parts = [floor_label]
        if p_author:
            head_parts.append(p_author)
        if posted_str:
            head_parts.append(f"({posted_str})")
        lines.append("## " + " ".join(head_parts))
        lines.append("")
        raw_content = str(post.get("content") or "")
        body = raw_content if raw else bbcode_to_markdown(raw_content, attachment_resolver=resolver)
        lines.append(body)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _render_thread_plain(
    thread: dict[str, Any],
    posts: Sequence[dict[str, Any]],
    *,
    raw: bool = False,
    att_by_id: dict[int, dict[str, Any]] | None = None,
) -> str:
    tid = thread.get("thread_id", "")
    subject = str(thread.get("subject") or f"Thread #{tid}")
    forum_name = str(thread.get("forum_name") or "")
    resolver = _make_attachment_resolver(att_by_id, plain=True)
    title_line = f"{subject} (tid={tid})" if tid != "" else subject
    if forum_name:
        title_line = f"{title_line} [{forum_name}]"
    lines = [title_line, ""]
    for post in posts:
        seq = post.get("sequence_no")
        p_author = str(post.get("author") or "").strip()
        posted_str = format_bbs_timestamp(post.get("posted_at"))
        floor_label = f"#{seq}" if seq is not None else "Post"
        head_parts = [floor_label]
        if p_author:
            head_parts.append(p_author)
        if posted_str:
            head_parts.append(f"({posted_str})")
        lines.append(" ".join(head_parts))
        raw_content = str(post.get("content") or "")
        body = raw_content if raw else bbcode_to_plain(raw_content, attachment_resolver=resolver)
        if body:
            lines.append(body)
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _parse_tids_source(positional_tids: Sequence[int] | None, tids_file: str | None) -> list[int]:
    resolved: list[int] = []
    seen: set[int] = set()

    def _add_tid(val: int, source_label: str) -> None:
        if val <= 0:
            raise CliError(f"Thread ID must be a positive integer in {source_label} (got {val}).", ExitCode.USAGE)
        if val not in seen:
            seen.add(val)
            resolved.append(val)

    if positional_tids:
        for t in positional_tids:
            _add_tid(int(t), "arguments")

    if tids_file is not None:
        if tids_file == "-":
            raw_text = sys.stdin.read()
            source_label = "stdin"
        else:
            path = Path(tids_file)
            if not path.is_file():
                raise CliError(f"Thread IDs file not found: {tids_file}", ExitCode.USAGE)
            try:
                raw_text = path.read_text(encoding="utf-8")
            except OSError as exc:
                raise CliError(f"Failed to read --tids-file '{tids_file}': {exc}", ExitCode.USAGE) from exc
            source_label = str(path)

        for line in raw_text.splitlines():
            clean_line = line.split("#", 1)[0].strip()
            if not clean_line:
                continue
            for tok in re.split(r"[\s,]+", clean_line):
                tok = tok.strip()
                if not tok:
                    continue
                try:
                    tid_val = int(tok)
                except ValueError as exc:
                    raise CliError(
                        f"Invalid thread ID '{tok}' in {source_label}.",
                        ExitCode.USAGE,
                    ) from exc
                _add_tid(tid_val, source_label)

    if not resolved:
        raise CliError(
            "Provide at least one positive thread ID or --tids-file <path|->.",
            ExitCode.USAGE,
        )
    return resolved


def _parse_floor_intervals(raw_floors: str, *, include_op: bool = False) -> list[tuple[int, int]]:
    intervals: list[tuple[int, int]] = []
    for tok in _split_csv(raw_floors):
        if tok.isdigit():
            val = int(tok)
            if val <= 0:
                raise CliError(f"Floor number must be >= 1 in --floors (got '{tok}').", ExitCode.USAGE)
            intervals.append((val, val))
            continue
        m = _FLOOR_TOKEN_RANGE_RE.fullmatch(tok)
        if not m:
            raise CliError(
                f"Invalid floor slice '{tok}' in --floors. Use e.g. '1,125-135'.",
                ExitCode.USAGE,
            )
        lo, hi = int(m.group(1)), int(m.group(2))
        if lo <= 0 or hi < lo:
            raise CliError(
                f"Invalid floor range '{tok}' in --floors (start must be >= 1 and <= end).",
                ExitCode.USAGE,
            )
        intervals.append((lo, hi))

    if not intervals:
        raise CliError("--floors must specify at least one floor or range (e.g. '1,125-135').", ExitCode.USAGE)

    if include_op:
        intervals.append((1, 1))

    intervals.sort()
    merged: list[tuple[int, int]] = []
    for lo, hi in intervals:
        if merged and lo <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))

    total_requested = sum(hi - lo + 1 for lo, hi in merged)
    if total_requested > _MAX_FLOOR_SPAN:
        raise CliError(
            f"--floors requests {total_requested} floors (max {_MAX_FLOOR_SPAN}). Narrow your floor ranges.",
            ExitCode.USAGE,
        )
    return merged


def _coalesce_fetch_spans(intervals: Sequence[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    spans: list[tuple[int, int]] = [intervals[0]]
    for lo, hi in intervals[1:]:
        prev_lo, prev_hi = spans[-1]
        if lo - prev_hi <= _FLOOR_GAP_COALESCE:
            spans[-1] = (prev_lo, max(prev_hi, hi))
        else:
            spans.append((lo, hi))
    return spans


def _floor_in_intervals(seq: Any, intervals: Sequence[tuple[int, int]]) -> bool:
    if not isinstance(seq, int):
        return False
    return any(lo <= seq <= hi for lo, hi in intervals)


def _is_op_post(post: dict[str, Any], thread_info: dict[str, Any]) -> bool:
    if post.get("sequence_no") == 1:
        return True
    t_aid = thread_info.get("author_id")
    p_aid = post.get("author_id")
    if isinstance(t_aid, int) and t_aid > 0 and isinstance(p_aid, int) and p_aid > 0:
        return p_aid == t_aid
    t_author = str(thread_info.get("author") or "").strip()
    p_author = str(post.get("author") or "").strip()
    return bool(t_author and p_author and p_author == t_author)


def _post_matches_keyword(post: dict[str, Any], keyword_lower: str) -> bool:
    raw_content = str(post.get("content") or "")
    if keyword_lower in raw_content.lower():
        return True
    return keyword_lower in bbcode_to_plain(raw_content).lower()


def _fetch_thread_floors(
    cli_ctx: CliContext,
    tid: int,
    exact_intervals: Sequence[tuple[int, int]],
) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, Any]]:
    """Fetch targeted floor intervals via GET /api/threads/<tid>?full=1 with bounded binary/interpolation seek."""
    spans = _coalesce_fetch_spans(exact_intervals)
    by_key: dict[tuple[int, str], dict[str, Any]] = {}
    thread_info: dict[str, Any] = {}
    last_data: dict[str, Any] = {}
    total_post_count: int | None = None

    def _record_posts(batch: Sequence[dict[str, Any]]) -> None:
        for idx, p in enumerate(batch):
            seq = p.get("sequence_no")
            seq_key = int(seq) if isinstance(seq, int) else -1
            spid = str(p.get("source_post_id") or f"idx-{idx}-{seq_key}")
            by_key[(seq_key, spid)] = p

    for span_lo, span_hi in spans:
        span_size = span_hi - span_lo + 1
        req_limit = 1 if (span_lo == 1 and span_hi == 1) else min(500, max(span_size, 50))
        probe_offset = max(0, span_lo - 1)
        if total_post_count is not None and total_post_count > 0:
            probe_offset = min(probe_offset, max(0, total_post_count - req_limit))

        lo_bound = 0
        hi_bound: int | None = None
        visited_offsets: set[int] = set()
        iterations = 0
        max_iterations = 40
        span_done = False

        while iterations < max_iterations:
            if probe_offset in visited_offsets:
                if hi_bound is not None and lo_bound < hi_bound:
                    cand = (lo_bound + hi_bound) // 2
                    if cand not in visited_offsets:
                        probe_offset = cand
                    else:
                        break
                else:
                    break
            visited_offsets.add(probe_offset)
            iterations += 1
            data = cli_ctx.request_json(
                "bbs",
                "GET",
                f"/api/threads/{tid}",
                params={
                    "full": 1,
                    "offset": probe_offset,
                    "limit": req_limit,
                    "max_chars": 1_000_000,
                },
            )
            _check_not_incomplete(data, context_label="Full thread read")
            last_data = data
            if not thread_info and isinstance(data.get("thread"), dict):
                thread_info = data["thread"]
            if isinstance(data.get("post_count"), int):
                total_post_count = int(data["post_count"])

            batch = list(data.get("posts") or [])
            _record_posts(batch)
            has_more = bool(data.get("has_more")) or (data.get("complete") is False)

            if not batch:
                if probe_offset <= lo_bound:
                    span_done = True
                    break
                hi_bound = probe_offset if hi_bound is None else min(hi_bound, probe_offset)
                if total_post_count is not None:
                    if total_post_count <= 0:
                        span_done = True
                        break
                    hi_bound = min(hi_bound, total_post_count)
                    fallback = max(lo_bound, total_post_count - req_limit)
                    if fallback < hi_bound and fallback not in visited_offsets:
                        probe_offset = fallback
                        continue
                if lo_bound >= hi_bound:
                    span_done = True
                    break
                probe_offset = (lo_bound + hi_bound) // 2
                continue

            first_seq = batch[0].get("sequence_no")
            last_seq = batch[-1].get("sequence_no")
            next_off_raw = data.get("next_offset")
            next_off = int(next_off_raw) if next_off_raw is not None else (probe_offset + len(batch))

            # Case 1: Overshot span_lo (first_seq > span_lo) and earlier offsets remain
            if isinstance(first_seq, int) and first_seq > span_lo and probe_offset > lo_bound:
                hi_bound = probe_offset if hi_bound is None else min(hi_bound, probe_offset)
                est = max(lo_bound, probe_offset - max(first_seq - span_lo, 1))
                if est >= hi_bound or est in visited_offsets:
                    est = (lo_bound + hi_bound) // 2
                probe_offset = est
                continue

            # Case 2: Undershot span_lo (last_seq < span_lo)
            if isinstance(last_seq, int) and last_seq < span_lo:
                if not has_more:
                    span_done = True
                    break
                if next_off <= probe_offset:
                    raise CliError(
                        f"Floor seek stalled at offset {probe_offset} before floor #{span_lo}.",
                        ExitCode.INCOMPLETE,
                        payload=data,
                    )
                lo_bound = max(lo_bound, next_off)
                if hi_bound is not None:
                    if lo_bound >= hi_bound:
                        # span_lo itself sits in a deleted hole right before hi_bound;
                        # check whether span_hi still requires continuing from hi_bound.
                        already_max = max(
                            (k[0] for k in by_key if k[0] >= span_lo),
                            default=-1,
                        )
                        if already_max >= span_hi:
                            span_done = True
                            break
                        probe_offset = hi_bound
                        hi_bound = None
                        continue
                    if hi_bound - lo_bound <= req_limit:
                        probe_offset = lo_bound
                    else:
                        probe_offset = (lo_bound + hi_bound) // 2
                else:
                    probe_offset = next_off
                continue

            # Case 3: We cover span_lo (or span_lo was deleted at lo_bound); advance until span_hi
            if isinstance(last_seq, int) and last_seq >= span_hi:
                span_done = True
                break
            if not has_more:
                span_done = True
                break
            if next_off <= probe_offset:
                raise CliError(
                    f"Floor scan stalled at offset {probe_offset} before floor #{span_hi}.",
                    ExitCode.INCOMPLETE,
                    payload=data,
                )
            lo_bound = max(lo_bound, next_off)
            hi_bound = None
            probe_offset = next_off

        if not span_done:
            raise CliError(
                f"Targeted floor fetch for {span_lo}-{span_hi} did not complete within {max_iterations} requests.",
                ExitCode.INCOMPLETE,
                payload=last_data or None,
            )

    matched_posts = [
        post
        for post in by_key.values()
        if _floor_in_intervals(post.get("sequence_no"), exact_intervals)
    ]
    matched_posts.sort(
        key=lambda p: (
            int(p["sequence_no"]) if isinstance(p.get("sequence_no"), int) else 10**9,
            str(p.get("source_post_id") or ""),
        )
    )
    meta = {
        "post_count": total_post_count if total_post_count is not None else last_data.get("post_count", len(matched_posts)),
    }
    return thread_info, matched_posts, meta


def _hydrate_thread_attachments(
    cli_ctx: CliContext,
    tid: int,
    posts: Sequence[dict[str, Any]],
) -> tuple[
    dict[int, dict[str, Any]],
    list[dict[str, Any]],
    dict[str, list[dict[str, Any]]],
    dict[int, list[dict[str, Any]]],
]:
    """Hydrate attachment metadata via /api/thread/<tid>/media and fallback /api/attachment/<aid>."""
    if not posts:
        return {}, [], {}, {}
    returned_spids = {str(p.get("source_post_id") or "") for p in posts if p.get("source_post_id")}
    returned_seqs = {int(p["sequence_no"]) for p in posts if isinstance(p.get("sequence_no"), int)}
    inline_aids: list[int] = []
    seen_inline: set[int] = set()
    for p in posts:
        for aid in p.get("attachment_ids") or ():
            aid_int = int(aid)
            if aid_int not in seen_inline:
                seen_inline.add(aid_int)
                inline_aids.append(aid_int)

    att_by_id: dict[int, dict[str, Any]] = {}
    by_spid: dict[str, list[dict[str, Any]]] = {}
    by_seq: dict[int, list[dict[str, Any]]] = {}

    # 1) Bulk-fetch image attachment metadata in 1 request via /api/thread/<tid>/media
    cursor: str | None = None
    for _ in range(_MAX_MEDIA_PAGES):
        params: dict[str, Any] = {"limit": 120}
        if cursor:
            params["cursor"] = cursor
        try:
            media_data = cli_ctx.request_json("bbs", "GET", f"/api/thread/{tid}/media", params=params)
        except CliError:
            break
        if not isinstance(media_data, dict):
            break
        items = list(media_data.get("items") or [])
        for it in items:
            raw_aid = it.get("attachment_id")
            if raw_aid is None:
                continue
            aid_int = int(raw_aid)
            spid = str(it.get("source_post_id") or "")
            seq = it.get("sequence_no")
            relevant = (
                aid_int in seen_inline
                or (spid and spid in returned_spids)
                or (isinstance(seq, int) and seq in returned_seqs)
            )
            if not relevant:
                continue
            entry: dict[str, Any] = {
                "attachment_id": aid_int,
                "filename": str(it.get("alt") or aid_int),
                "kind": "image",
                "url": str(it.get("orig_url") or it.get("preview_url") or ""),
                "preview_url": str(it.get("preview_url") or ""),
                "size_label": str(it.get("orig_label") or ""),
                "source_post_id": spid,
                "sequence_no": seq,
            }
            if aid_int not in att_by_id:
                att_by_id[aid_int] = entry
                if spid:
                    by_spid.setdefault(spid, []).append(entry)
                if isinstance(seq, int):
                    by_seq.setdefault(seq, []).append(entry)
        if not media_data.get("has_more") or not media_data.get("next_cursor"):
            break
        cursor = str(media_data["next_cursor"])

    # 2) Resolve any remaining non-image inline [attach]<aid>[/attach] IDs via /api/attachment/<aid>
    missing_aids = [aid for aid in inline_aids if aid not in att_by_id][:_MAX_NON_IMAGE_ATTACHMENT_RESOLVES]
    for aid in missing_aids:
        try:
            info = cli_ctx.request_json("bbs", "GET", f"/api/attachment/{aid}")
        except CliError as err:
            att_by_id[aid] = {
                "attachment_id": aid,
                "error": err.message,
                "exit_code": int(err.exit_code),
            }
            continue
        if isinstance(info, dict):
            att_by_id[aid] = {
                "attachment_id": aid,
                "filename": str(info.get("filename") or aid),
                "content_type": str(info.get("content_type") or ""),
                "kind": "image" if str(info.get("content_type") or "").startswith("image/") else "file",
                "url": str(info.get("url") or ""),
                "byte_count": info.get("byte_count") or info.get("downloaded_size") or info.get("source_size"),
            }

    # Preserve ordered unique thread-level attachment list
    ordered_atts: list[dict[str, Any]] = []
    emitted_aids: set[int] = set()
    for p in posts:
        spid = str(p.get("source_post_id") or "")
        seq = p.get("sequence_no")
        for aid in p.get("attachment_ids") or ():
            aid_int = int(aid)
            if aid_int in att_by_id and aid_int not in emitted_aids:
                emitted_aids.add(aid_int)
                ordered_atts.append(att_by_id[aid_int])
        for entry in by_spid.get(spid, ()):
            aid_int = int(entry["attachment_id"])
            if aid_int not in emitted_aids:
                emitted_aids.add(aid_int)
                ordered_atts.append(entry)
        if isinstance(seq, int):
            for entry in by_seq.get(seq, ()):
                aid_int = int(entry["attachment_id"])
                if aid_int not in emitted_aids:
                    emitted_aids.add(aid_int)
                    ordered_atts.append(entry)

    return att_by_id, ordered_atts, by_spid, by_seq


def _finalize_thread_payload(
    cli_ctx: CliContext,
    tid: int,
    base_payload: dict[str, Any],
    raw_posts: Sequence[dict[str, Any]],
    *,
    clean: bool,
    with_attachments: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[int, dict[str, Any]]]:
    """Enrich thread & posts with ISO timestamps, attachment_ids, optional hydration, and optional cleaning."""
    raw_thread = base_payload.get("thread") if isinstance(base_payload.get("thread"), dict) else {}
    thread_info = enrich_timestamp_iso(dict(raw_thread), ("created_at", "latest_post_at"))

    prepared_posts: list[dict[str, Any]] = []
    render_posts: list[dict[str, Any]] = []
    all_att_ids: list[int] = []
    seen_att_ids: set[int] = set()
    raw_contents: list[str] = []

    for post in raw_posts:
        p = enrich_timestamp_iso(dict(post), ("posted_at",))
        raw_text = str(p.get("content") or "")
        raw_contents.append(raw_text)
        refs = extract_attachment_refs(raw_text)
        if refs:
            aids = [int(r["attachment_id"]) for r in refs]
            p["attachment_ids"] = aids
            for aid in aids:
                if aid not in seen_att_ids:
                    seen_att_ids.add(aid)
                    all_att_ids.append(aid)
        prepared_posts.append(p)
        render_posts.append(dict(p))

    att_by_id: dict[int, dict[str, Any]] = {}
    thread_atts: list[dict[str, Any]] = []
    by_spid: dict[str, list[dict[str, Any]]] = {}
    by_seq: dict[int, list[dict[str, Any]]] = {}
    if with_attachments:
        att_by_id, thread_atts, by_spid, by_seq = _hydrate_thread_attachments(cli_ctx, tid, prepared_posts)
        for p, rp in zip(prepared_posts, render_posts, strict=True):
            spid = str(p.get("source_post_id") or "")
            seq = p.get("sequence_no")
            p_atts: list[dict[str, Any]] = []
            seen_p: set[int] = set()
            for aid in p.get("attachment_ids") or ():
                aid_int = int(aid)
                if aid_int in att_by_id and aid_int not in seen_p:
                    seen_p.add(aid_int)
                    p_atts.append(att_by_id[aid_int])
            for entry in by_spid.get(spid, ()):
                aid_int = int(entry["attachment_id"])
                if aid_int not in seen_p:
                    seen_p.add(aid_int)
                    p_atts.append(entry)
            if isinstance(seq, int):
                for entry in by_seq.get(seq, ()):
                    aid_int = int(entry["attachment_id"])
                    if aid_int not in seen_p:
                        seen_p.add(aid_int)
                        p_atts.append(entry)
            if p_atts:
                p["attachments"] = p_atts
                rp["attachments"] = p_atts

    if clean:
        md_resolver = _make_attachment_resolver(att_by_id, plain=False)
        for p, raw_text in zip(prepared_posts, raw_contents, strict=True):
            p["content"] = bbcode_to_markdown(raw_text, attachment_resolver=md_resolver)

    out_payload = {
        **base_payload,
        "thread": thread_info,
        "posts": prepared_posts,
    }
    if all_att_ids:
        out_payload["attachment_ids"] = all_att_ids
    if with_attachments:
        out_payload["attachments"] = thread_atts
    return out_payload, prepared_posts, render_posts, att_by_id


def _read_single_thread(
    cli_ctx: CliContext,
    tid: int,
    *,
    use_excerpt: bool,
    resolved_page: int,
    resolved_page_size: int,
    offset: int,
    limit: int,
    max_chars: int,
    all_pages: bool,
    floor_intervals: list[tuple[int, int]] | None,
    only_op: bool,
    match_keyword: str | None,
    include_op: bool,
    clean: bool,
    with_attachments: bool,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]], dict[int, dict[str, Any]], str | None]:
    """Fetch, optionally slice/filter, and enrich one thread.

    Returns (payload, json_posts, raw_render_posts, att_map, stderr_hint).
    """
    stderr_hint: str | None = None

    if use_excerpt:
        if not all_pages:
            data = cli_ctx.request_json(
                "bbs",
                "GET",
                f"/api/threads/{tid}",
                params={"page": resolved_page, "page_size": resolved_page_size},
            )
            _check_not_incomplete(data, context_label="Thread read")
            posts = list(data.get("posts") or [])
            if bool(data.get("has_more")):
                stderr_hint = (
                    f"[fu] 当前仅显示第 {resolved_page} 页（{len(posts)} 层）；"
                    f"加 --all 可拉取整帖全部楼层，或加 --page {resolved_page + 1} 继续翻页。\n"
                )
            payload, final_posts, render_posts, att_map = _finalize_thread_payload(
                cli_ctx, tid, data, posts, clean=clean, with_attachments=with_attachments
            )
            return payload, final_posts, render_posts, att_map, stderr_hint

        cur_page = resolved_page
        stitched_posts: list[dict[str, Any]] = []
        thread_info: dict[str, Any] = {}
        last_data: dict[str, Any] = {}
        while True:
            data = cli_ctx.request_json(
                "bbs",
                "GET",
                f"/api/threads/{tid}",
                params={"page": cur_page, "page_size": resolved_page_size},
            )
            _check_not_incomplete(data, context_label="Thread read")
            if not thread_info and isinstance(data.get("thread"), dict):
                thread_info = data["thread"]
            batch = list(data.get("posts") or [])
            stitched_posts.extend(batch)
            last_data = data
            if not data.get("has_more") or not batch:
                break
            cur_page += 1

        merged = {
            **last_data,
            "thread": thread_info,
            "page": resolved_page,
            "page_size": resolved_page_size,
            "has_more": False,
            "posts": stitched_posts,
        }
        payload, final_posts, render_posts, att_map = _finalize_thread_payload(
            cli_ctx, tid, merged, stitched_posts, clean=clean, with_attachments=with_attachments
        )
        return payload, final_posts, render_posts, att_map, None

    # Full-content mode with optional slicing/filtering (--floors / --only-op / --match / --include-op)
    has_slice_or_filter = bool(floor_intervals or only_op or match_keyword)
    if has_slice_or_filter:
        if floor_intervals is not None:
            thread_info, candidate_posts, floor_meta = _fetch_thread_floors(cli_ctx, tid, floor_intervals)
            total_posts = floor_meta.get("post_count", len(candidate_posts))
        else:
            # Efficient full scan (up to 500 posts / 1M chars per request) for --only-op / --match
            scan_limit = min(500, max(limit, 500))
            scan_max_chars = min(1_000_000, max(max_chars, 1_000_000))
            cur_offset = offset
            candidate_posts = []
            thread_info = {}
            last_data = {}
            while True:
                data = cli_ctx.request_json(
                    "bbs",
                    "GET",
                    f"/api/threads/{tid}",
                    params={
                        "full": 1,
                        "offset": cur_offset,
                        "limit": scan_limit,
                        "max_chars": scan_max_chars,
                    },
                )
                _check_not_incomplete(data, context_label="Full thread read")
                if not thread_info and isinstance(data.get("thread"), dict):
                    thread_info = data["thread"]
                batch = list(data.get("posts") or [])
                candidate_posts.extend(batch)
                last_data = data
                is_complete = bool(data.get("complete")) or not bool(
                    data.get("has_more", not data.get("complete", True))
                )
                if is_complete:
                    break
                next_offset = data.get("next_offset")
                if next_offset is None or int(next_offset) <= cur_offset or not batch:
                    raise CliError(
                        f"Full thread pagination stalled at offset {cur_offset} before complete=True",
                        ExitCode.INCOMPLETE,
                        payload=data,
                    )
                cur_offset = int(next_offset)
            total_posts = last_data.get("post_count", len(candidate_posts))

        kw_lower = match_keyword.lower() if match_keyword else None
        filtered_posts: list[dict[str, Any]] = []
        for post in candidate_posts:
            is_first = post.get("sequence_no") == 1
            if include_op and is_first:
                filtered_posts.append(post)
                continue
            if only_op and not _is_op_post(post, thread_info):
                continue
            if kw_lower is not None and not _post_matches_keyword(post, kw_lower):
                continue
            filtered_posts.append(post)

        # If --include-op was set and #1 wasn't already present, fetch offset=0 and prepend ONLY true #1
        if include_op and not any(p.get("sequence_no") == 1 for p in filtered_posts):
            op_data = cli_ctx.request_json(
                "bbs",
                "GET",
                f"/api/threads/{tid}",
                params={"full": 1, "offset": 0, "limit": 1, "max_chars": 1_000_000},
            )
            _check_not_incomplete(op_data, context_label="Full thread read")
            if not thread_info and isinstance(op_data.get("thread"), dict):
                thread_info = op_data["thread"]
            op_posts = list(op_data.get("posts") or [])
            if op_posts and op_posts[0].get("sequence_no") == 1:
                op_post = op_posts[0]
                op_key = (op_post.get("sequence_no"), str(op_post.get("source_post_id") or ""))
                existing_keys = {
                    (p.get("sequence_no"), str(p.get("source_post_id") or "")) for p in filtered_posts
                }
                if op_key not in existing_keys:
                    filtered_posts.insert(0, op_post)

        total_chars = sum(len(str(p.get("content") or "")) for p in filtered_posts)
        filtered_payload: dict[str, Any] = {
            "thread": thread_info,
            "post_count": total_posts,
            "returned_post_count": len(filtered_posts),
            "returned_characters": total_chars,
            "complete": True,
            "has_more": False,
            "next_offset": None,
            "filtered": True,
            "filters": {
                "floors": [f"{lo}-{hi}" if lo != hi else str(lo) for lo, hi in floor_intervals] if floor_intervals else None,
                "only_op": only_op,
                "match": match_keyword,
                "include_op": include_op,
            },
            "posts": filtered_posts,
        }
        payload, final_posts, render_posts, att_map = _finalize_thread_payload(
            cli_ctx, tid, filtered_payload, filtered_posts, clean=clean, with_attachments=with_attachments
        )
        return payload, final_posts, render_posts, att_map, None

    if not all_pages:
        data = cli_ctx.request_json(
            "bbs",
            "GET",
            f"/api/threads/{tid}",
            params={
                "full": 1,
                "offset": offset,
                "limit": limit,
                "max_chars": max_chars,
            },
        )
        _check_not_incomplete(data, context_label="Full thread read")
        api_posts = list(data.get("posts") or [])
        posts = list(api_posts)
        prepended_op = False
        if include_op and offset > 0 and not any(p.get("sequence_no") == 1 for p in posts):
            op_data = cli_ctx.request_json(
                "bbs",
                "GET",
                f"/api/threads/{tid}",
                params={"full": 1, "offset": 0, "limit": 1, "max_chars": max_chars},
            )
            _check_not_incomplete(op_data, context_label="Full thread read")
            op_posts = list(op_data.get("posts") or [])
            if op_posts and op_posts[0].get("sequence_no") == 1:
                op_post = op_posts[0]
                op_key = (op_post.get("sequence_no"), str(op_post.get("source_post_id") or ""))
                existing_keys = {(p.get("sequence_no"), str(p.get("source_post_id") or "")) for p in posts}
                if op_key not in existing_keys:
                    posts = [op_post, *posts]
                    prepended_op = True
        out_base = dict(data)
        if prepended_op:
            out_base["returned_post_count"] = len(posts)
            out_base["returned_characters"] = sum(len(str(p.get("content") or "")) for p in posts)
        has_more = bool(data.get("has_more")) or (data.get("complete") is False)
        if has_more:
            next_off = data.get("next_offset")
            if next_off is None:
                next_off = offset + len(api_posts)
            shown = offset + len(api_posts) if offset == 0 else len(posts)
            label = f"前 {shown} 层" if offset == 0 else f"当前 {shown} 层（offset={offset}）"
            stderr_hint = (
                f"[fu] 当前仅显示{label}；加 --all 可拉取整帖全部楼层，或加 --offset {next_off} 继续翻页。\n"
            )
        payload, final_posts, render_posts, att_map = _finalize_thread_payload(
            cli_ctx, tid, out_base, posts, clean=clean, with_attachments=with_attachments
        )
        return payload, final_posts, render_posts, att_map, stderr_hint

    cur_offset = offset
    stitched_posts = []
    total_chars = 0
    thread_info = {}
    last_data = {}

    while True:
        data = cli_ctx.request_json(
            "bbs",
            "GET",
            f"/api/threads/{tid}",
            params={
                "full": 1,
                "offset": cur_offset,
                "limit": limit,
                "max_chars": max_chars,
            },
        )
        _check_not_incomplete(data, context_label="Full thread read")
        if not thread_info and isinstance(data.get("thread"), dict):
            thread_info = data["thread"]
        batch = list(data.get("posts") or [])
        stitched_posts.extend(batch)
        total_chars += sum(len(str(p.get("content") or "")) for p in batch)
        last_data = data

        is_complete = bool(data.get("complete")) or not bool(data.get("has_more", not data.get("complete", True)))
        if is_complete:
            break

        next_offset = data.get("next_offset")
        if next_offset is None or int(next_offset) <= cur_offset or not batch:
            raise CliError(
                f"Full thread pagination stalled at offset {cur_offset} before complete=True",
                ExitCode.INCOMPLETE,
                payload=data,
            )
        cur_offset = int(next_offset)

    if include_op and offset > 0 and not any(p.get("sequence_no") == 1 for p in stitched_posts):
        op_data = cli_ctx.request_json(
            "bbs",
            "GET",
            f"/api/threads/{tid}",
            params={"full": 1, "offset": 0, "limit": 1, "max_chars": max_chars},
        )
        _check_not_incomplete(op_data, context_label="Full thread read")
        if not thread_info and isinstance(op_data.get("thread"), dict):
            thread_info = op_data["thread"]
        op_posts = list(op_data.get("posts") or [])
        if op_posts and op_posts[0].get("sequence_no") == 1:
            op_post = op_posts[0]
            op_key = (op_post.get("sequence_no"), str(op_post.get("source_post_id") or ""))
            existing_keys = {
                (p.get("sequence_no"), str(p.get("source_post_id") or "")) for p in stitched_posts
            }
            if op_key not in existing_keys:
                stitched_posts.insert(0, op_post)
                total_chars += len(str(op_post.get("content") or ""))

    stitched = {
        **last_data,
        "thread": thread_info,
        "offset": offset,
        "limit": limit,
        "max_characters": max_chars,
        "post_count": last_data.get("post_count", len(stitched_posts)),
        "returned_post_count": len(stitched_posts),
        "returned_characters": total_chars,
        "complete": True,
        "has_more": False,
        "next_offset": None,
        "truncated_by": [],
        "posts": stitched_posts,
    }
    payload, final_posts, render_posts, att_map = _finalize_thread_payload(
        cli_ctx, tid, stitched, stitched_posts, clean=clean, with_attachments=with_attachments
    )
    return payload, final_posts, render_posts, att_map, None


# ---------------------------------------------------------------------------
# Discovery & Health Commands
# ---------------------------------------------------------------------------


@app.command("health")
def bbs_health(
    ctx: typer.Context,
) -> None:
    """Check BBS archive health via GET /mcp/health."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("bbs", "GET", "/mcp/health", require_auth=False)
    cli_ctx.emit(data, title="BBS Health", plain_field="status")


@app.command("latest")
def bbs_latest(
    ctx: typer.Context,
    page: int = typer.Option(1, "--page", min=1, help="Page number (1-indexed)."),
    limit: int = typer.Option(20, "--limit", min=1, max=100, help="Items per page."),
    forum_id: int | None = typer.Option(None, "--forum-id", min=1, help="Filter by forum ID."),
    sort: str = typer.Option("latest", "--sort", help="Sort order: latest or created."),
    filter_ads: bool = typer.Option(False, "--filter-ads", help="Filter ad/trade threads."),
    cards: bool = typer.Option(False, "--cards", help="Include hydrated card previews."),
) -> None:
    """List latest threads via GET /api/latest."""
    cli_ctx = get_context(ctx)
    norm_sort = sort.strip().lower()
    if norm_sort not in _VALID_LATEST_SORTS:
        raise CliError(
            f"Invalid --sort '{sort}'. Must be one of: latest, created.",
            ExitCode.USAGE,
        )
    params: dict[str, Any] = {
        "page": page,
        "limit": limit,
        "sort": norm_sort,
    }
    if forum_id is not None:
        params["forum_id"] = forum_id
    if filter_ads:
        params["filter_ads"] = "1"
    if cards:
        params["cards"] = "1"

    data = cli_ctx.request_json("bbs", "GET", "/api/latest", params=params)
    rows = data.get("items", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    _emit_collection(
        cli_ctx,
        data,
        rows,
        columns=_THREAD_LIST_COLUMNS,
        title="Latest Threads",
        plain_field="thread_id",
    )


@app.command("hot")
def bbs_hot(
    ctx: typer.Context,
    window: str = typer.Option("now", "--window", help="Time window: now, 7d, 30d, or all."),
) -> None:
    """List hot threads via GET /api/hot."""
    cli_ctx = get_context(ctx)
    norm_window = window.strip().lower()
    if norm_window not in _VALID_HOT_WINDOWS:
        raise CliError(
            f"Invalid --window '{window}'. Must be one of: now, 7d, 30d, all.",
            ExitCode.USAGE,
        )
    data = cli_ctx.request_json("bbs", "GET", "/api/hot", params={"window": norm_window})
    rows = data if isinstance(data, list) else (data.get("items") or data.get("threads") or [])
    _emit_collection(
        cli_ctx,
        data,
        rows,
        columns=_THREAD_LIST_COLUMNS,
        title=f"Hot Threads ({norm_window})",
        plain_field="thread_id",
    )


@app.command("forums")
def bbs_forums(
    ctx: typer.Context,
    limit: int = typer.Option(100, "--limit", min=1, max=100, help="Maximum forums to return."),
    offset: int = typer.Option(0, "--offset", min=0, help="Pagination offset."),
) -> None:
    """List public archived forum boards via GET /api/forums."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json(
        "bbs",
        "GET",
        "/api/forums",
        params={"limit": limit, "offset": offset},
    )
    _check_not_incomplete(data, context_label="Forum discovery")
    forums = data.get("forums", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    _emit_collection(
        cli_ctx,
        data,
        forums,
        columns=(
            ("forum_id", "Forum ID"),
            ("forum_name", "Name"),
            ("thread_count", "Threads"),
            ("reply_count", "Replies"),
            ("latest_post_at", "Latest Post"),
        ),
        title="BBS Forums",
        plain_field="forum_id",
    )


@forum_app.command("threads")
def bbs_forum_threads(
    ctx: typer.Context,
    fid: int = typer.Argument(..., min=1, help="Forum board ID."),
    sort: str = typer.Option("latest", "--sort", help="Sort order: latest, created, or hot."),
    limit: int = typer.Option(20, "--limit", min=1, max=100, help="Maximum threads to return."),
    offset: int = typer.Option(0, "--offset", min=0, help="Pagination offset."),
) -> None:
    """List threads in a specific forum board via GET /api/forums/<fid>/threads."""
    cli_ctx = get_context(ctx)
    norm_sort = sort.strip().lower()
    if norm_sort not in _VALID_DISCOVERY_SORTS:
        raise CliError(
            f"Invalid --sort '{sort}'. Must be one of: latest, created, hot.",
            ExitCode.USAGE,
        )
    data = cli_ctx.request_json(
        "bbs",
        "GET",
        f"/api/forums/{fid}/threads",
        params={"sort": norm_sort, "limit": limit, "offset": offset},
    )
    _check_not_incomplete(data, context_label="Forum thread listing")
    threads = data.get("threads", []) if isinstance(data, dict) else (data if isinstance(data, list) else [])
    _emit_collection(
        cli_ctx,
        data,
        threads,
        columns=_THREAD_LIST_COLUMNS,
        title=f"Forum #{fid} Threads",
        plain_field="thread_id",
    )


# ---------------------------------------------------------------------------
# Search & Thread Reading
# ---------------------------------------------------------------------------


@app.command("search")
def bbs_search(
    ctx: typer.Context,
    query: str | None = typer.Argument(None, help="Search query text (optional when filters are provided)."),
    scope: str = typer.Option("all", "--scope", help="Text scope: all, title, body, author, or forum."),
    author: str | None = typer.Option(None, "--author", help="Exact author username filter."),
    author_id: int | None = typer.Option(None, "--author-id", min=1, help="Exact author UID filter."),
    forum_id: int | None = typer.Option(None, "--forum-id", min=1, help="Exact forum ID filter."),
    exclude_forum_id: list[str] | None = typer.Option(
        None,
        "--exclude-forum-id",
        help="Exclude forum ID(s), comma-separated or repeatable (e.g. 61,55).",
    ),
    thread_id: int | None = typer.Option(None, "--thread-id", min=1, help="Exact thread ID filter."),
    after: str | None = typer.Option(None, "--after", help="Start date inclusive (YYYY-MM-DD or relative days like 7d)."),
    before: str | None = typer.Option(None, "--before", help="End date inclusive (YYYY-MM-DD or relative days like 30d)."),
    has_images: bool = typer.Option(False, "--has-images", help="Only return posts/threads with images."),
    has_attachments: bool = typer.Option(False, "--has-attachments", help="Only return posts/threads with attachments."),
    sort: str = typer.Option(
        "newest",
        "--sort",
        help="Sort order: newest, oldest, relevance (server-side thread dedup), or hot.",
    ),
    group_by: str = typer.Option(
        "none",
        "--group-by",
        help="Result grouping: none (raw post rows) or thread (deduplicate by thread_id).",
    ),
    per_thread: int = typer.Option(
        1,
        "--per-thread",
        min=1,
        max=5,
        help="Max representative hits per thread when --group-by thread is set.",
    ),
    clean: bool = typer.Option(
        False,
        "--clean",
        help="Clean Discuz BBCode in JSON/JSONL excerpt output (replaces raw BBCode).",
    ),
    raw: bool = typer.Option(
        False,
        "--raw",
        help="Keep raw uncleaned BBCode in markdown/table output.",
    ),
    limit: int = typer.Option(20, "--limit", min=1, max=100, help="Results (or unique threads when grouped) per page."),
    offset: int = typer.Option(0, "--offset", min=0, help="Initial result offset."),
    all_pages: bool = typer.Option(False, "--all", help="Fetch all matching pages via offset pagination."),
) -> None:
    """Search archived posts/threads via GET /api/search.

    \b
    Query syntax (parsed server-side):
      A B              AND (both terms must match)
      A OR B           OR (uppercase OR between positive terms)
      "exact phrase"   Exact phrase match
      -word / NOT word Exclude term (also supports -"phrase")
      Inline filters:  @author, author:name, in:title|body|forum|seen|bookmarks,
                       forum:<fid>, topic:<tid>, after:YYYY-MM-DD|7d,
                       before:YYYY-MM-DD|30d, has:images, has:attachments

    Tip: --group-by thread (with --per-thread 1) and --exclude-forum-id run natively on the server (with automatic client fallback for older servers). Use --sort relevance for relevance-ranked thread deduplication.
    """
    cli_ctx = get_context(ctx)
    norm_scope = scope.strip().lower()
    if norm_scope not in _VALID_SCOPES:
        raise CliError(
            f"Invalid --scope '{scope}'. Must be one of: all, title, body, author, forum.",
            ExitCode.USAGE,
        )
    norm_sort = sort.strip().lower()
    if norm_sort not in _VALID_SEARCH_SORTS:
        raise CliError(
            f"Invalid --sort '{sort}'. Must be one of: newest, oldest, relevance, hot.",
            ExitCode.USAGE,
        )
    norm_group_by = group_by.strip().lower()
    if norm_group_by not in _VALID_SEARCH_GROUP_BY:
        raise CliError(
            f"Invalid --group-by '{group_by}'. Must be one of: none, thread.",
            ExitCode.USAGE,
        )
    if per_thread > 1 and norm_group_by != "thread":
        raise CliError(
            "--per-thread requires --group-by thread.",
            ExitCode.USAGE,
        )
    if clean and raw:
        raise CliError("Cannot specify both --clean and --raw.", ExitCode.USAGE)

    excluded_fids_list = _parse_positive_int_list(exclude_forum_id, option_name="--exclude-forum-id")
    excluded_fids = frozenset(excluded_fids_list)
    if forum_id is not None and forum_id in excluded_fids:
        raise CliError(
            f"Forum ID {forum_id} cannot be both included (--forum-id) and excluded (--exclude-forum-id).",
            ExitCode.USAGE,
        )

    clean_query = (query or "").strip()
    has_filter = bool(
        clean_query
        or (author and author.strip())
        or author_id is not None
        or forum_id is not None
        or thread_id is not None
        or (after and after.strip())
        or (before and before.strip())
        or has_images
        or has_attachments
    )
    if not has_filter:
        raise CliError(
            "Provide a non-empty search query or at least one filter "
            "(--author, --author-id, --forum-id, --thread-id, --after, --before, --has-images, --has-attachments).",
            ExitCode.USAGE,
        )

    grouped = norm_group_by == "thread"
    send_server_group_by = grouped and per_thread == 1

    def _build_params(cur_offset: int, req_limit: int) -> dict[str, Any]:
        p: dict[str, Any] = {
            "scope": norm_scope,
            "sort": norm_sort,
            "limit": req_limit,
            "offset": cur_offset,
        }
        if clean_query:
            p["q"] = clean_query
        if author and author.strip():
            p["author"] = author.strip()
        if author_id is not None:
            p["author_id"] = author_id
        if forum_id is not None:
            p["forum_id"] = forum_id
        if excluded_fids_list:
            p["exclude_forum_ids"] = ",".join(str(fid) for fid in excluded_fids_list)
        if send_server_group_by:
            p["group_by"] = "thread"
        if thread_id is not None:
            p["thread_id"] = thread_id
        if after and after.strip():
            p["after"] = after.strip()
        if before and before.strip():
            p["before"] = before.strip()
        if has_images:
            p["has_images"] = "1"
        if has_attachments:
            p["has_attachments"] = "1"
        return p

    columns: tuple[tuple[str, str], ...] = (
        (
            ("thread_id", "Thread ID"),
            ("sequence_no", "Floor"),
            ("thread_hit_count", "Hits"),
            ("subject", "Subject"),
            ("author", "Author"),
            ("forum_name", "Forum"),
            ("posted_at", "Posted At"),
        )
        if grouped
        else (
            ("thread_id", "Thread ID"),
            ("sequence_no", "Floor"),
            ("subject", "Subject"),
            ("author", "Author"),
            ("forum_name", "Forum"),
            ("posted_at", "Posted At"),
        )
    )

    def _emit_search_payload(payload_obj: Any, raw_rows: list[dict[str, Any]]) -> None:
        enriched_rows = [_enrich_search_result_item(r, clean=clean) for r in raw_rows]
        total_est: int | None = None
        total_rel: str | None = None
        total_unit: str | None = None
        if isinstance(payload_obj, dict):
            final_payload: Any = {**payload_obj, "results": enriched_rows, "returned_count": len(enriched_rows)}
            if _is_strict_int(payload_obj.get("total_estimate")):
                total_est = int(payload_obj["total_estimate"])
                total_rel = str(payload_obj.get("total_relation") or "")
                total_unit = str(payload_obj.get("total_unit") or "") or None
            elif _is_strict_int(payload_obj.get("total")):
                total_est = int(payload_obj["total"])
                total_rel = "eq"
                if (grouped and per_thread == 1) or (norm_scope == "title" and not grouped):
                    total_unit = "threads"
                elif grouped and per_thread > 1:
                    total_unit = "posts"
                else:
                    total_unit = None
        else:
            final_payload = payload_obj
        # Render markdown from raw_rows so --clean + -f markdown never double-unescapes or strips Markdown formatting
        md_text = _render_search_markdown(
            raw_rows,
            query=clean_query,
            raw=raw,
            grouped=grouped,
            total_estimate=total_est,
            total_relation=total_rel,
            total_unit=total_unit,
        )
        table_rows = [
            {
                **row,
                "posted_at": format_bbs_timestamp(row.get("posted_at")),
            }
            for row in enriched_rows
        ]
        eff = getattr(cli_ctx, "effective_format", cli_ctx.format)
        emit_rows = enriched_rows if eff in ("json", "jsonl", "plain") else table_rows
        _emit_collection(
            cli_ctx,
            final_payload,
            emit_rows,
            columns=columns,
            title="BBS Search Results",
            plain_field="thread_id",
            markdown_text=md_text,
        )

    def _attach_native_total(payload: dict[str, Any], results: Sequence[dict[str, Any]]) -> None:
        min_obs = offset + len(results) if results else 0
        if payload.get("total_relation") == "gte" and _is_strict_int(payload.get("total_estimate")):
            payload["total_estimate"] = max(int(payload["total_estimate"]), min_obs)
        if payload.get("total_is_exact") is True and _is_strict_int(payload.get("total_estimate")):
            payload["total"] = int(payload["total_estimate"])
        elif (
            not payload.get("has_more")
            and (results or offset == 0)
            and payload.get("total_relation") not in ("gte", "approx", "unknown")
        ):
            payload["total"] = offset + len(results)

    # First probe request: exact limit when server can natively satisfy group_by & exclude_forum_ids
    can_try_native = (not grouped) or send_server_group_by
    first_req_limit = limit if can_try_native else min(100, max(limit * 4, 50))
    first_page = cli_ctx.request_json("bbs", "GET", "/api/search", params=_build_params(offset, first_req_limit))
    _check_not_incomplete(first_page, context_label="Search")

    if not isinstance(first_page, dict):
        _emit_search_payload(first_page, [])
        return

    server_filters = first_page.get("filters") if isinstance(first_page.get("filters"), dict) else {}
    raw_srv_excl = server_filters.get("exclude_forum_ids")
    srv_excl_set = {x for x in raw_srv_excl if _is_strict_int(x)} if isinstance(raw_srv_excl, list) else set()
    server_handled_exclude = (not excluded_fids) or excluded_fids.issubset(srv_excl_set)

    first_results = list(first_page.get("results") or [])
    first_tids = [r.get("thread_id") for r in first_results if r.get("thread_id") is not None]
    has_dup_tids = len(first_tids) != len(set(first_tids))
    if not grouped:
        server_handled_group = True
    elif not send_server_group_by:
        server_handled_group = False
    elif "group_by" in first_page:
        server_handled_group = (first_page.get("group_by") == "thread") and not has_dup_tids
    else:
        has_inline_scope = bool(re.search(r"(?:^|\s)in:\S+", clean_query, re.IGNORECASE))
        has_pos_terms = bool(_extract_positive_search_terms(clean_query))
        server_handled_group = (
            not has_dup_tids
            and not has_inline_scope
            and ((norm_sort == "relevance" and has_pos_terms) or norm_scope == "title")
        )

    # Fast native path: server handled both grouping and forum exclusion natively (zero client over-fetch!)
    if server_handled_exclude and server_handled_group:
        if not all_pages:
            raw_results = list(first_results)
            if grouped:
                raw_results = [
                    {**item, "thread_hit_count": max(1, int(item.get("match_count") or 1))}
                    for item in raw_results
                ]
            payload = dict(first_page)
            if grouped:
                payload["grouped_by"] = "thread"
                payload["per_thread"] = 1
                payload["unique_threads"] = len(raw_results)
            if excluded_fids_list:
                payload["excluded_forum_ids"] = excluded_fids_list
            _attach_native_total(payload, raw_results)
            _emit_search_payload(payload, raw_results)
            return

        all_results: list[dict[str, Any]] = list(first_results)
        last_page = first_page
        cur_offset = offset + len(all_results)

        while last_page.get("has_more") and (last_page.get("results") or []):
            next_page = cli_ctx.request_json("bbs", "GET", "/api/search", params=_build_params(cur_offset, limit))
            _check_not_incomplete(next_page, context_label="Search")
            if not isinstance(next_page, dict):
                break
            batch = list(next_page.get("results") or [])
            if not batch:
                if next_page.get("has_more") is False:
                    last_page = next_page
                break
            all_results.extend(batch)
            cur_offset += len(batch)
            last_page = next_page

        if grouped:
            all_results = [
                {**item, "thread_hit_count": max(1, int(item.get("match_count") or 1))}
                for item in all_results
            ]
        merged = {
            **last_page,
            "offset": offset,
            "limit": limit,
            "has_more": False,
            "results": all_results,
        }
        if not _is_strict_int(merged.get("total_estimate")) and _is_strict_int(first_page.get("total_estimate")):
            for k_stat in ("total_estimate", "total_is_exact", "total_relation", "total_unit"):
                if k_stat in first_page:
                    merged[k_stat] = first_page[k_stat]
        if grouped:
            merged["grouped_by"] = "thread"
            merged["per_thread"] = 1
            merged["unique_threads"] = len(all_results)
        if excluded_fids_list:
            merged["excluded_forum_ids"] = excluded_fids_list
        _attach_native_total(merged, all_results)
        _emit_search_payload(merged, all_results)
        return

    # Fallback client-side grouping (--per-thread > 1 or legacy server without native group_by / exclude_forum_ids)
    batch_limit = min(100, max(limit * 4, 50))
    max_pages = None if all_pages else _SEARCH_GROUP_MAX_PAGES
    positive_terms = _extract_positive_search_terms(clean_query)

    cur_offset = offset
    pages_fetched = 0
    total_scanned = 0
    filtered_out_count = 0
    backend_has_more = False
    last_page_obj: dict[str, Any] = {}

    thread_order: list[int] = []
    thread_groups: dict[int, list[dict[str, Any]]] = {}
    kept_flat: list[dict[str, Any]] = []

    pending_page: dict[str, Any] | None = first_page
    while True:
        if pending_page is not None:
            page_data = pending_page
            pending_page = None
        else:
            page_data = cli_ctx.request_json("bbs", "GET", "/api/search", params=_build_params(cur_offset, batch_limit))
            _check_not_incomplete(page_data, context_label="Search")
            if not isinstance(page_data, dict):
                break
        last_page_obj = page_data
        batch = list(page_data.get("results") or [])
        pages_fetched += 1
        total_scanned += len(batch)
        cur_offset += len(batch)
        backend_has_more = bool(page_data.get("has_more")) and bool(batch)

        for item in batch:
            item_fid = item.get("forum_id")
            if not server_handled_exclude and excluded_fids and isinstance(item_fid, int) and item_fid in excluded_fids:
                filtered_out_count += 1
                continue
            if grouped:
                raw_tid = item.get("thread_id")
                tid_key = int(raw_tid) if raw_tid is not None else -total_scanned
                if tid_key not in thread_groups:
                    thread_order.append(tid_key)
                    thread_groups[tid_key] = [item]
                else:
                    thread_groups[tid_key].append(item)
            else:
                kept_flat.append(item)

        if not backend_has_more:
            break
        if not all_pages:
            if grouped and len(thread_order) >= limit:
                break
            if not grouped and len(kept_flat) >= limit:
                break
            if max_pages is not None and pages_fetched >= max_pages:
                break

    scan_capped = bool(
        backend_has_more
        and not all_pages
        and max_pages is not None
        and pages_fetched >= max_pages
        and ((grouped and len(thread_order) < limit) or (not grouped and len(kept_flat) < limit))
    )

    if grouped:
        final_rows, unique_threads, truncated_local = _select_grouped_thread_hits(
            thread_order,
            thread_groups,
            per_thread=per_thread,
            positive_terms=positive_terms,
            limit=None if all_pages else limit,
        )
        effective_has_more = backend_has_more or truncated_local
    else:
        truncated_local = (not all_pages) and (len(kept_flat) > limit)
        final_rows = kept_flat if all_pages else kept_flat[:limit]
        unique_threads = len({r.get("thread_id") for r in final_rows if r.get("thread_id") is not None})
        effective_has_more = backend_has_more or truncated_local

    # Strip raw untransformed server total/group metadata when client transformed results
    base_fallback = {
        k: v
        for k, v in last_page_obj.items()
        if k not in ("total", "total_estimate", "total_is_exact", "total_relation", "total_unit", "group_by")
    }
    merged_payload: dict[str, Any] = {
        **base_fallback,
        "offset": offset,
        "limit": limit,
        "has_more": False if all_pages else effective_has_more,
        "scanned_hits": total_scanned,
        "results": final_rows,
    }
    if grouped:
        merged_payload["group_by"] = "thread"
        merged_payload["grouped_by"] = "thread"
        merged_payload["per_thread"] = per_thread
        merged_payload["unique_threads"] = unique_threads
        merged_payload["group_scan_capped"] = scan_capped
    if excluded_fids_list:
        merged_payload["excluded_forum_ids"] = excluded_fids_list
        if not server_handled_exclude:
            merged_payload["filtered_out_count"] = filtered_out_count
    if (
        not backend_has_more
        and not truncated_local
        and offset == 0
        and last_page_obj.get("total_relation") not in ("gte", "approx")
    ):
        merged_payload["total"] = len(final_rows)

    _emit_search_payload(merged_payload, final_rows)
    if scan_capped and not cli_ctx.is_json and not cli_ctx.quiet:
        sys.stderr.write(
            f"[fu] 已扫描 {total_scanned} 条候选命中并聚合出 {unique_threads} 个主题；"
            f"如需全量扫描请加 --all，或改用 --sort relevance 在服务端按主题去重。\n"
        )
        sys.stderr.flush()


@thread_app.command("read")
def bbs_thread_read(
    ctx: typer.Context,
    tids: list[int] | None = typer.Argument(
        None,
        help="One or more thread IDs to read (or pass --tids-file <path|->).",
    ),
    tids_file: str | None = typer.Option(
        None,
        "--tids-file",
        help="Read thread IDs from file path or '-' for stdin (whitespace/comma-separated).",
    ),
    concurrency: int = typer.Option(
        4,
        "--concurrency",
        min=1,
        max=8,
        help="Max concurrent requests when reading multiple threads.",
    ),
    page: int | None = typer.Option(
        None,
        "--page",
        min=1,
        help="Page number (switches to excerpt page mode unless --full is passed).",
    ),
    page_size: int | None = typer.Option(
        None,
        "--page-size",
        min=1,
        max=100,
        help="Posts per page (switches to excerpt page mode unless --full is passed).",
    ),
    excerpt: bool = typer.Option(
        False,
        "--excerpt",
        help="Fetch excerpted page view instead of full post bodies.",
    ),
    full: bool = typer.Option(
        False,
        "--full",
        help="Fetch unexcerpted full post bodies (?full=1; default unless --excerpt or --page is passed).",
    ),
    offset: int = typer.Option(0, "--offset", min=0, help="Starting post offset in full mode."),
    limit: int = typer.Option(100, "--limit", min=1, max=500, help="Max posts per request in full mode (up to 500)."),
    max_chars: int = typer.Option(
        80000,
        "--max-chars",
        min=1000,
        max=1_000_000,
        help="Max characters per request in full mode (up to 1,000,000).",
    ),
    all_pages: bool = typer.Option(False, "--all", help="Loop pagination until complete thread is stitched."),
    floors: str | None = typer.Option(
        None,
        "--floors",
        help="Read specific floor(s)/ranges, e.g. '1,125-135' (targeted full-mode fetch).",
    ),
    only_op: bool = typer.Option(
        False,
        "--only-op",
        help="Keep only posts by the thread author (OP / #1).",
    ),
    match: str | None = typer.Option(
        None,
        "--match",
        help="Filter posts containing keyword (case-insensitive substring match).",
    ),
    include_op: bool = typer.Option(
        False,
        "--include-op",
        help="Always include floor #1 (OP) alongside --match, --floors, or --offset.",
    ),
    clean: bool = typer.Option(
        False,
        "--clean",
        help="Clean Discuz BBCode in JSON/JSONL post content output.",
    ),
    raw: bool = typer.Option(
        False,
        "--raw",
        help="Keep raw uncleaned BBCode in markdown/plain/table output.",
    ),
    with_attachments: bool = typer.Option(
        False,
        "--with-attachments",
        help="Hydrate attachment metadata via /api/thread/<tid>/media (+ /api/attachment/<aid> for non-images).",
    ),
) -> None:
    """Read one or more archived threads via GET /api/threads/<tid> (defaults to full post bodies)."""
    cli_ctx = get_context(ctx)
    if excerpt and full:
        raise CliError("Cannot specify both --excerpt and --full.", ExitCode.USAGE)
    if clean and raw:
        raise CliError("Cannot specify both --clean and --raw.", ExitCode.USAGE)

    resolved_tids = _parse_tids_source(tids, tids_file)
    match_kw = (match or "").strip() or None
    use_excerpt = excerpt or ((not full) and (page is not None or page_size is not None))
    if use_excerpt and (floors is not None or only_op or match_kw is not None or include_op):
        raise CliError(
            "--floors, --only-op, --match, and --include-op require full mode (cannot combine with --excerpt/--page).",
            ExitCode.USAGE,
        )

    floor_intervals = (
        _parse_floor_intervals(floors, include_op=include_op) if floors is not None else None
    )
    resolved_page = page if page is not None else 1
    resolved_page_size = page_size if page_size is not None else 20

    columns = (
        ("sequence_no", "Floor"),
        ("author", "Author"),
        ("posted_at", "Posted At"),
        ("content", "Content"),
    )

    is_batch = len(resolved_tids) > 1 or tids_file is not None
    if not is_batch:
        tid = resolved_tids[0]
        payload, posts, render_posts, att_map, stderr_hint = _read_single_thread(
            cli_ctx,
            tid,
            use_excerpt=use_excerpt,
            resolved_page=resolved_page,
            resolved_page_size=resolved_page_size,
            offset=offset,
            limit=limit,
            max_chars=max_chars,
            all_pages=all_pages,
            floor_intervals=floor_intervals,
            only_op=only_op,
            match_keyword=match_kw,
            include_op=include_op,
            clean=clean,
            with_attachments=with_attachments,
        )
        thread_info = payload.get("thread") or {}
        md = _render_thread_markdown(thread_info, render_posts, raw=raw, att_by_id=att_map)
        plain_doc = _render_thread_plain(thread_info, render_posts, raw=raw, att_by_id=att_map)
        eff = getattr(cli_ctx, "effective_format", cli_ctx.format)
        if eff in ("json", "jsonl"):
            emit_rows = posts
        else:
            plain_resolver = _make_attachment_resolver(att_map, plain=True)
            emit_rows = [
                {
                    **p,
                    "posted_at": format_bbs_timestamp(p.get("posted_at")),
                    "content": (
                        str(p.get("content") or "")
                        if raw
                        else bbcode_to_plain(p.get("content"), attachment_resolver=plain_resolver)
                    ),
                }
                for p in render_posts
            ]
        _emit_collection(
            cli_ctx,
            payload,
            emit_rows,
            columns=columns,
            title=str(thread_info.get("subject") or f"Thread #{tid}"),
            plain_field="content",
            markdown_text=md,
            plain_text=plain_doc,
        )
        if stderr_hint and not cli_ctx.is_json and not cli_ctx.quiet:
            sys.stderr.write(stderr_hint)
            sys.stderr.flush()
        return

    # Multi-thread concurrent batch mode sharing the pooled Keep-Alive HTTP client
    def _worker(
        target_tid: int,
    ) -> tuple[int, dict[str, Any] | None, list[dict[str, Any]], dict[int, dict[str, Any]], CliError | None]:
        try:
            payload, _posts, render_posts, att_map, _hint = _read_single_thread(
                cli_ctx,
                target_tid,
                use_excerpt=use_excerpt,
                resolved_page=resolved_page,
                resolved_page_size=resolved_page_size,
                offset=offset,
                limit=limit,
                max_chars=max_chars,
                all_pages=all_pages,
                floor_intervals=floor_intervals,
                only_op=only_op,
                match_keyword=match_kw,
                include_op=include_op,
                clean=clean,
                with_attachments=with_attachments,
            )
            return target_tid, payload, render_posts, att_map, None
        except CliError as err:
            return target_tid, None, [], {}, err

    # Pre-warm pooled RestClient on main thread before fanning out concurrent workers
    _ = cli_ctx.client
    max_workers = min(concurrency, len(resolved_tids))
    if max_workers <= 1:
        worker_results = [_worker(t) for t in resolved_tids]
    else:
        with ThreadPoolExecutor(max_workers=max_workers) as pool:
            worker_results = list(pool.map(_worker, resolved_tids))

    threads_out: list[dict[str, Any]] = []
    render_posts_list: list[list[dict[str, Any]]] = []
    att_maps: list[dict[int, dict[str, Any]]] = []
    errors_out: list[dict[str, Any]] = []

    for target_tid, payload, rposts, att_map, err in worker_results:
        if err is not None or payload is None:
            errors_out.append(
                {
                    "thread_id": target_tid,
                    "error": err.message if err is not None else "Unknown error",
                    "exit_code": int(err.exit_code) if err is not None else int(ExitCode.ERROR),
                }
            )
        else:
            threads_out.append(payload)
            render_posts_list.append(rposts)
            att_maps.append(att_map)

    batch_payload: dict[str, Any] = {
        "count": len(resolved_tids),
        "succeeded": len(threads_out),
        "failed": len(errors_out),
        "threads": threads_out,
        "errors": errors_out,
    }
    md_docs = [
        _render_thread_markdown(t.get("thread") or {}, rposts, raw=raw, att_by_id=amap)
        for t, rposts, amap in zip(threads_out, render_posts_list, att_maps, strict=True)
    ]
    plain_docs = [
        _render_thread_plain(t.get("thread") or {}, rposts, raw=raw, att_by_id=amap)
        for t, rposts, amap in zip(threads_out, render_posts_list, att_maps, strict=True)
    ]
    batch_md = "\n---\n\n".join(doc.rstrip() for doc in md_docs) + ("\n" if md_docs else "")
    batch_plain = (
        "\n========================================\n\n".join(doc.rstrip() for doc in plain_docs)
        + ("\n" if plain_docs else "")
    )
    summary_rows = [
        {
            "thread_id": (t.get("thread") or {}).get("thread_id"),
            "forum_name": (t.get("thread") or {}).get("forum_name") or "",
            "subject": (t.get("thread") or {}).get("subject") or "",
            "author": (t.get("thread") or {}).get("author") or "",
            "returned_post_count": len(t.get("posts") or []),
            "latest_post_at": format_bbs_timestamp((t.get("thread") or {}).get("latest_post_at")),
        }
        for t in threads_out
    ]
    batch_columns = (
        ("thread_id", "Thread ID"),
        ("forum_name", "Forum"),
        ("subject", "Subject"),
        ("author", "Author"),
        ("returned_post_count", "Posts"),
        ("latest_post_at", "Latest Post"),
    )
    eff = getattr(cli_ctx, "effective_format", cli_ctx.format)
    emit_rows = threads_out if eff == "jsonl" else summary_rows
    _emit_collection(
        cli_ctx,
        batch_payload,
        emit_rows,
        columns=batch_columns,
        title=f"BBS Threads ({len(threads_out)}/{len(resolved_tids)})",
        plain_field="thread_id",
        markdown_text=batch_md,
        plain_text=batch_plain,
    )
    if errors_out:
        if not cli_ctx.quiet:
            failed_ids = ",".join(str(e["thread_id"]) for e in errors_out[:10])
            suffix = "..." if len(errors_out) > 10 else ""
            sys.stderr.write(
                f"[fu] 批量读取部分失败：成功 {len(threads_out)} 帖，失败 {len(errors_out)} 帖（tid={failed_ids}{suffix}）。\n"
            )
            sys.stderr.flush()
        raise typer.Exit(code=int(ExitCode.INCOMPLETE))


@thread_app.command("media")
def bbs_thread_media(
    ctx: typer.Context,
    tid: int = typer.Argument(..., min=1, help="Thread ID to list image attachments for."),
    only_op: bool = typer.Option(False, "--only-op", help="Only include image attachments posted by OP."),
    author: str | None = typer.Option(None, "--author", help="Filter by author username."),
    author_id: int | None = typer.Option(None, "--author-id", min=1, help="Filter by author UID."),
    order: str = typer.Option("asc", "--order", help="Floor order: asc, desc, or hot."),
    limit: int = typer.Option(60, "--limit", min=1, max=120, help="Images per page (1-120)."),
    cursor: str | None = typer.Option(None, "--cursor", help="Pagination cursor from previous response."),
    all_pages: bool = typer.Option(False, "--all", help="Fetch all cursor pages for this thread."),
) -> None:
    """List image attachments in a thread via GET /api/thread/<tid>/media."""
    cli_ctx = get_context(ctx)
    norm_order = order.strip().lower()
    if norm_order not in _VALID_THREAD_MEDIA_ORDERS:
        raise CliError(
            f"Invalid --order '{order}'. Must be one of: asc, desc, hot.",
            ExitCode.USAGE,
        )

    def _build_media_params(cur_cursor: str | None) -> dict[str, Any]:
        p: dict[str, Any] = {"order": norm_order, "limit": limit}
        if only_op:
            p["only_op"] = "1"
        if author and author.strip():
            p["author"] = author.strip()
        if author_id is not None:
            p["author_id"] = author_id
        if cur_cursor:
            p["cursor"] = cur_cursor
        return p

    columns = (
        ("sequence_no", "Floor"),
        ("attachment_id", "Attachment ID"),
        ("alt", "Filename"),
        ("orig_label", "Size"),
        ("author", "Author"),
        ("orig_url", "URL"),
    )

    first = cli_ctx.request_json("bbs", "GET", f"/api/thread/{tid}/media", params=_build_media_params(cursor))
    if not all_pages or not isinstance(first, dict):
        items = list(first.get("items") or []) if isinstance(first, dict) else []
        _emit_collection(
            cli_ctx,
            first,
            items,
            columns=columns,
            title=f"Thread #{tid} Media",
            plain_field="attachment_id",
        )
        return

    all_items: list[dict[str, Any]] = list(first.get("items") or [])
    last = first
    seen_cursors: set[str] = set()
    while last.get("has_more") and last.get("next_cursor"):
        nxt = str(last["next_cursor"])
        if nxt in seen_cursors:
            break
        seen_cursors.add(nxt)
        page_data = cli_ctx.request_json("bbs", "GET", f"/api/thread/{tid}/media", params=_build_media_params(nxt))
        if not isinstance(page_data, dict):
            break
        all_items.extend(page_data.get("items") or [])
        last = page_data

    merged = {
        **last,
        "has_more": False,
        "next_cursor": None,
        "items": all_items,
    }
    _emit_collection(
        cli_ctx,
        merged,
        all_items,
        columns=columns,
        title=f"Thread #{tid} Media",
        plain_field="attachment_id",
    )


# ---------------------------------------------------------------------------
# Attachments & Media
# ---------------------------------------------------------------------------


@attachment_app.command("info")
def bbs_attachment_info(
    ctx: typer.Context,
    aid: int = typer.Argument(..., min=1, help="Attachment ID."),
    verify: bool = typer.Option(False, "--verify", help="Verify remote storage availability."),
) -> None:
    """Resolve attachment metadata and viewer URL via GET /api/attachment/<aid>."""
    cli_ctx = get_context(ctx)
    params = {"verify": "1"} if verify else None
    data = cli_ctx.request_json("bbs", "GET", f"/api/attachment/{aid}", params=params)
    cli_ctx.emit(data, title=f"Attachment #{aid}", plain_field="url")


@attachment_app.command("download")
def bbs_attachment_download(
    ctx: typer.Context,
    aid: int = typer.Argument(..., min=1, help="Attachment ID."),
    output: Path = typer.Option(..., "-o", "--output", help="Destination file path."),
    preview: bool = typer.Option(False, "--preview", help="Download preview variant (/attachment-preview/<aid>)."),
    verify: bool = typer.Option(False, "--verify", help="Verify remote storage availability."),
) -> None:
    """Download an attachment following presigned 302 redirects safely."""
    cli_ctx = get_context(ctx)
    endpoint = f"/attachment-preview/{aid}" if preview else f"/attachment/{aid}"
    params = {"verify": "1"} if verify else None
    result = _download_with_safe_redirects(cli_ctx, endpoint, output, params=params)
    payload = {
        **result,
        "attachment_id": aid,
        "preview": preview,
    }
    cli_ctx.emit(payload, title=f"Downloaded Attachment #{aid}", plain_field="path")


@media_app.command("url")
def bbs_media_url(
    ctx: typer.Context,
    kind: str = typer.Argument(..., help="Media kind: emoji, avatar, or default_avatar."),
    key: str = typer.Argument(..., help="Emoji key (e.g. a-12) or avatar UID (or 'default')."),
    verify: bool = typer.Option(False, "--verify", help="Verify remote storage availability."),
) -> None:
    """Resolve remote media URL via GET /api/media/<kind>/<key>."""
    cli_ctx = get_context(ctx)
    norm_kind = kind.strip().lower()
    if norm_kind not in _VALID_MEDIA_URL_KINDS:
        raise CliError(
            f"Invalid media kind '{kind}'. Must be one of: emoji, avatar, default_avatar.",
            ExitCode.USAGE,
        )
    params = {"verify": "1"} if verify else None
    data = cli_ctx.request_json("bbs", "GET", f"/api/media/{norm_kind}/{key}", params=params)
    cli_ctx.emit(data, title=f"Media URL ({norm_kind}/{key})", plain_field="url")


@media_app.command("download")
def bbs_media_download(
    ctx: typer.Context,
    kind: str = typer.Argument(..., help="Media kind: emoji or avatar."),
    key: str = typer.Argument(..., help="Emoji key (e.g. a-12) or avatar UID (or 'default')."),
    output: Path = typer.Option(..., "-o", "--output", help="Destination file path."),
    verify: bool = typer.Option(False, "--verify", help="Verify remote storage availability."),
) -> None:
    """Download an emoji or avatar asset to disk."""
    cli_ctx = get_context(ctx)
    norm_kind = kind.strip().lower()
    if norm_kind not in _VALID_MEDIA_DOWNLOAD_KINDS:
        raise CliError(
            f"Invalid media kind '{kind}'. Must be 'emoji' or 'avatar'.",
            ExitCode.USAGE,
        )
    endpoint = f"/emoji/{key}" if norm_kind == "emoji" else f"/avatar/{key}"
    params = {"verify": "1"} if verify else None
    result = _download_with_safe_redirects(cli_ctx, endpoint, output, params=params)
    payload = {
        **result,
        "kind": norm_kind,
        "key": key,
    }
    cli_ctx.emit(payload, title=f"Downloaded {norm_kind} {key}", plain_field="path")


# ---------------------------------------------------------------------------
# Bookmarks & Tags
# ---------------------------------------------------------------------------


@bookmark_app.command("list")
def bbs_bookmark_list(
    ctx: typer.Context,
    bookmark_type: str = typer.Option("all", "--type", help="Filter type: all, thread, or floor."),
    q: str | None = typer.Option(None, "--q", help="Filter bookmarks by keyword."),
    sort: str = typer.Option("pinned_newest", "--sort", help="Bookmark sort order."),
    pinned: bool = typer.Option(False, "--pinned", help="Only list pinned bookmarks."),
    tag: str | None = typer.Option(None, "--tag", help="Filter by tag name."),
) -> None:
    """List structured BBS bookmarks via GET /bookmarks/export?format=json."""
    cli_ctx = get_context(ctx)
    norm_type = bookmark_type.strip().lower()
    if norm_type not in _VALID_BOOKMARK_TYPES:
        raise CliError(
            f"Invalid --type '{bookmark_type}'. Must be one of: all, thread, floor.",
            ExitCode.USAGE,
        )
    params: dict[str, Any] = {
        "format": "json",
        "type": norm_type,
        "sort": sort,
    }
    if q and q.strip():
        params["q"] = q.strip()
    if pinned:
        params["pinned"] = "1"
    if tag and tag.strip():
        params["tag"] = tag.strip()

    data = cli_ctx.request_json("bbs", "GET", "/bookmarks/export", params=params)
    bookmarks = data.get("bookmarks", []) if isinstance(data, dict) else []
    _emit_collection(
        cli_ctx,
        data,
        bookmarks,
        columns=(
            ("thread_id", "Thread ID"),
            ("source_post_id", "Post ID"),
            ("type", "Type"),
            ("pinned", "Pinned"),
            ("title", "Title"),
            ("author", "Author"),
            ("tags", "Tags"),
            ("note", "Note"),
        ),
        title="BBS Bookmarks",
        plain_field="thread_id",
    )


@bookmark_app.command("export")
def bbs_bookmark_export(
    ctx: typer.Context,
    export_format: str = typer.Option("json", "--format", help="Export format: json or markdown."),
    bookmark_type: str = typer.Option("all", "--type", help="Filter type: all, thread, or floor."),
    q: str | None = typer.Option(None, "--q", help="Filter bookmarks by keyword."),
    sort: str = typer.Option("pinned_newest", "--sort", help="Bookmark sort order."),
    pinned: bool = typer.Option(False, "--pinned", help="Only export pinned bookmarks."),
    tag: str | None = typer.Option(None, "--tag", help="Filter by tag name."),
    output: Path | None = typer.Option(None, "-o", "--output", help="Output file path."),
) -> None:
    """Export BBS bookmarks in JSON or Markdown via GET /bookmarks/export."""
    cli_ctx = get_context(ctx)
    norm_fmt = export_format.strip().lower()
    if norm_fmt == "md":
        norm_fmt = "markdown"
    if norm_fmt not in ("json", "markdown"):
        raise CliError(
            f"Invalid --format '{export_format}'. Must be 'json' or 'markdown'.",
            ExitCode.USAGE,
        )
    norm_type = bookmark_type.strip().lower()
    if norm_type not in _VALID_BOOKMARK_TYPES:
        raise CliError(
            f"Invalid --type '{bookmark_type}'. Must be one of: all, thread, floor.",
            ExitCode.USAGE,
        )
    params: dict[str, Any] = {
        "format": norm_fmt,
        "type": norm_type,
        "sort": sort,
    }
    if q and q.strip():
        params["q"] = q.strip()
    if pinned:
        params["pinned"] = "1"
    if tag and tag.strip():
        params["tag"] = tag.strip()

    resp = cli_ctx.request("bbs", "GET", "/bookmarks/export", params=params)
    if output is not None:
        output.parent.mkdir(parents=True, exist_ok=True)
        output.write_bytes(resp.content)
        cli_ctx.emit(
            {
                "ok": True,
                "format": norm_fmt,
                "path": str(output),
                "bytes": len(resp.content),
            },
            title="Exported BBS Bookmarks",
            plain_field="path",
        )
        return

    if norm_fmt == "json":
        cli_ctx.emit(resp.json(), title="BBS Bookmarks Export")
    else:
        text = resp.text
        if cli_ctx.is_json:
            cli_ctx.emit({"format": "markdown", "content": text})
        else:
            cli_ctx.emit({"content": text}, plain_field="content", markdown_text=text)


@bookmark_app.command("state")
def bbs_bookmark_state(
    ctx: typer.Context,
    thread_ids: str | None = typer.Option(None, "--thread-ids", help="Comma-separated thread IDs."),
) -> None:
    """Query bookmark state keys via GET /api/bookmarks/state."""
    cli_ctx = get_context(ctx)
    params: dict[str, Any] = {}
    if thread_ids and thread_ids.strip():
        params["thread_ids"] = thread_ids.strip()
    data = cli_ctx.request_json("bbs", "GET", "/api/bookmarks/state", params=params or None)
    cli_ctx.emit(data, title="BBS Bookmark State")


@bookmark_app.command("toggle")
def bbs_bookmark_toggle(
    ctx: typer.Context,
    thread_id: int = typer.Argument(..., min=1, help="Thread ID to toggle."),
    post_id: str = typer.Option("", "--post-id", help="Optional source_post_id for floor bookmark."),
) -> None:
    """Toggle a thread or floor bookmark via POST /api/bookmarks/toggle."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json(
        "bbs",
        "POST",
        "/api/bookmarks/toggle",
        json_body={"thread_id": thread_id, "source_post_id": post_id.strip()},
    )
    cli_ctx.emit(data, title="Bookmark Toggled")


@bookmark_app.command("meta")
def bbs_bookmark_meta(
    ctx: typer.Context,
    thread_id: int = typer.Argument(..., min=1, help="Thread ID."),
    post_id: str = typer.Option("", "--post-id", help="Optional source_post_id for floor bookmark."),
    note: str | None = typer.Option(None, "--note", help="Bookmark note text."),
    pin: bool | None = typer.Option(None, "--pin/--unpin", help="Pin or unpin the bookmark."),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tag list (pass '' to clear)."),
) -> None:
    """Update bookmark note, pin status, or tags via POST /api/bookmarks/meta."""
    cli_ctx = get_context(ctx)
    if note is None and pin is None and tags is None:
        raise CliError(
            "Provide at least one metadata update option: --note, --pin/--unpin, or --tags.",
            ExitCode.USAGE,
        )
    body: dict[str, Any] = {
        "thread_id": thread_id,
        "source_post_id": post_id.strip(),
    }
    if note is not None:
        body["note"] = note
    if pin is not None:
        body["pinned"] = pin
    if tags is not None:
        body["tags"] = _split_csv(tags)

    data = cli_ctx.request_json("bbs", "POST", "/api/bookmarks/meta", json_body=body)
    cli_ctx.emit(data, title="Bookmark Metadata Updated")


@bookmark_app.command("rm")
def bbs_bookmark_rm(
    ctx: typer.Context,
    thread_id: int = typer.Argument(..., min=1, help="Thread ID."),
    post_id: str = typer.Option("", "--post-id", help="Optional source_post_id for floor bookmark."),
) -> None:
    """Remove a bookmark and emit its undo snapshot via POST /api/bookmarks/remove."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json(
        "bbs",
        "POST",
        "/api/bookmarks/remove",
        json_body={"thread_id": thread_id, "source_post_id": post_id.strip()},
    )
    cli_ctx.emit(data, title="Bookmark Removed")


@bookmark_app.command("restore")
def bbs_bookmark_restore(
    ctx: typer.Context,
    file: Path | None = typer.Option(None, "--file", "-f", help="Snapshot JSON file from `bookmark rm`."),
    thread_id: int | None = typer.Option(None, "--thread-id", min=1, help="Thread ID (if not using --file)."),
    post_id: str = typer.Option("", "--post-id", help="Optional source_post_id."),
    note: str = typer.Option("", "--note", help="Bookmark note."),
    pinned: bool = typer.Option(False, "--pinned", help="Pinned flag."),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tags."),
) -> None:
    """Restore a deleted bookmark from snapshot via POST /api/bookmarks/restore."""
    cli_ctx = get_context(ctx)
    if file is not None:
        if not file.is_file():
            raise CliError(f"Snapshot file not found: {file}", ExitCode.USAGE)
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CliError(f"Invalid snapshot JSON in {file}: {exc}", ExitCode.USAGE) from exc
        if not isinstance(raw, dict):
            raise CliError("Bookmark snapshot JSON must be an object.", ExitCode.USAGE)
        snap = raw.get("bookmark") if isinstance(raw.get("bookmark"), dict) else raw
        if "thread_id" not in snap:
            raise CliError("Bookmark snapshot is missing 'thread_id'.", ExitCode.USAGE)
        body: dict[str, Any] = {
            "thread_id": int(snap["thread_id"]),
            "source_post_id": str(snap.get("source_post_id") or ""),
            "note": str(snap.get("note") or ""),
            "pinned": bool(snap.get("pinned", False)),
        }
        if "tags" in snap and snap["tags"] is not None:
            body["tags"] = list(snap["tags"])
        if snap.get("created_at") is not None:
            body["created_at"] = snap["created_at"]
        if snap.get("updated_at") is not None:
            body["updated_at"] = snap["updated_at"]
    elif thread_id is not None:
        body = {
            "thread_id": thread_id,
            "source_post_id": post_id.strip(),
            "note": note,
            "pinned": pinned,
        }
        if tags is not None:
            body["tags"] = _split_csv(tags)
    else:
        raise CliError("Provide --file <snapshot.json> or --thread-id <tid>.", ExitCode.USAGE)

    data = cli_ctx.request_json("bbs", "POST", "/api/bookmarks/restore", json_body=body)
    cli_ctx.emit(data, title="Bookmark Restored")


@bookmark_app.command("bulk")
def bbs_bookmark_bulk(
    ctx: typer.Context,
    action: str = typer.Argument(..., help="Bulk action: delete, pin, unpin, add_tags, or remove_tags."),
    items: str = typer.Option(..., "--items", help="Comma-separated items as tid or tid:spid."),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tags (for add_tags/remove_tags)."),
) -> None:
    """Perform a bulk bookmark action via POST /api/bookmarks/bulk."""
    cli_ctx = get_context(ctx)
    norm_action = action.strip().lower()
    if norm_action not in _VALID_BULK_ACTIONS:
        raise CliError(
            f"Invalid bulk action '{action}'. Must be one of: delete, pin, unpin, add_tags, remove_tags.",
            ExitCode.USAGE,
        )
    parsed_items: list[dict[str, Any]] = []
    for raw_entry in _split_csv(items):
        if ":" in raw_entry:
            tid_part, spid_part = raw_entry.split(":", 1)
        else:
            tid_part, spid_part = raw_entry, ""
        try:
            tid_val = int(tid_part.strip())
        except ValueError as exc:
            raise CliError(f"Invalid thread ID in --items: '{raw_entry}'", ExitCode.USAGE) from exc
        if tid_val <= 0:
            raise CliError(f"Thread ID must be positive in --items: '{raw_entry}'", ExitCode.USAGE)
        parsed_items.append({"thread_id": tid_val, "source_post_id": spid_part.strip()})

    if not parsed_items:
        raise CliError("--items must specify at least one bookmark target.", ExitCode.USAGE)

    tag_list = _split_csv(tags)
    if norm_action in ("add_tags", "remove_tags") and not tag_list:
        raise CliError(f"Bulk action '{norm_action}' requires non-empty --tags.", ExitCode.USAGE)

    body: dict[str, Any] = {
        "action": norm_action,
        "items": parsed_items,
    }
    if tag_list:
        body["tags"] = tag_list

    data = cli_ctx.request_json("bbs", "POST", "/api/bookmarks/bulk", json_body=body)
    cli_ctx.emit(data, title=f"Bulk Bookmark ({norm_action})")


@bookmark_tag_app.command("rename")
def bbs_bookmark_tag_rename(
    ctx: typer.Context,
    old_name: str = typer.Argument(..., help="Existing tag name."),
    new_name: str = typer.Argument(..., help="New tag name."),
) -> None:
    """Rename a bookmark tag across all bookmarks via POST /api/bookmarks/tags."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json(
        "bbs",
        "POST",
        "/api/bookmarks/tags",
        json_body={"action": "rename", "name": old_name, "new_name": new_name},
    )
    cli_ctx.emit(data, title="Bookmark Tag Renamed")


@bookmark_tag_app.command("rm")
def bbs_bookmark_tag_rm(
    ctx: typer.Context,
    name: str = typer.Argument(..., help="Tag name to delete."),
) -> None:
    """Delete a bookmark tag from all bookmarks via POST /api/bookmarks/tags."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json(
        "bbs",
        "POST",
        "/api/bookmarks/tags",
        json_body={"action": "delete", "name": name},
    )
    cli_ctx.emit(data, title="Bookmark Tag Deleted")


# ---------------------------------------------------------------------------
# Read Progress
# ---------------------------------------------------------------------------


@progress_app.command("state")
def bbs_progress_state(
    ctx: typer.Context,
    scope: str = typer.Option("all", "--scope", help="Read watermark scope: all or forum:<id>."),
    thread_ids: str | None = typer.Option(None, "--thread-ids", help="Comma-separated thread IDs to query."),
) -> None:
    """Get read progress and dismissed watermark via GET /api/read-progress/state."""
    cli_ctx = get_context(ctx)
    params: dict[str, Any] = {"scope": scope.strip()}
    if thread_ids and thread_ids.strip():
        params["thread_ids"] = thread_ids.strip()
    data = cli_ctx.request_json("bbs", "GET", "/api/read-progress/state", params=params)
    cli_ctx.emit(data, title="BBS Read Progress State")


@progress_app.command("sync")
def bbs_progress_sync(
    ctx: typer.Context,
    thread_id: int | None = typer.Option(None, "--thread-id", min=1, help="Thread ID to sync."),
    last_floor: int = typer.Option(0, "--last-floor", min=0, help="Highest read floor number."),
    last_page: int = typer.Option(1, "--last-page", min=0, help="Last read page number."),
    total_posts: int = typer.Option(0, "--total-posts", min=0, help="Known total posts in thread."),
    last_read_ts: int | None = typer.Option(None, "--last-read-ts", min=0, help="Read Unix timestamp (defaults to now)."),
    file: Path | None = typer.Option(None, "--file", "-f", help="Batch JSON file containing entries list."),
) -> None:
    """Sync thread read progress via POST /api/read-progress/sync."""
    cli_ctx = get_context(ctx)
    if file is not None:
        if not file.is_file():
            raise CliError(f"Batch file not found: {file}", ExitCode.USAGE)
        try:
            raw = json.loads(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CliError(f"Invalid JSON in {file}: {exc}", ExitCode.USAGE) from exc
        if isinstance(raw, list):
            entries = raw
        elif isinstance(raw, dict) and isinstance(raw.get("entries"), list):
            entries = raw["entries"]
        else:
            raise CliError("Batch file must be a JSON list of entries or {'entries': [...]}.", ExitCode.USAGE)
    elif thread_id is not None:
        now_ts = int(time.time()) if last_read_ts is None else last_read_ts
        entries = [
            {
                "thread_id": thread_id,
                "last_read_ts": now_ts,
                "last_floor": last_floor,
                "last_page": last_page,
                "total_posts": total_posts,
                "updated_at": now_ts,
            }
        ]
    else:
        raise CliError("Provide --thread-id <tid> or --file <batch.json>.", ExitCode.USAGE)

    data = cli_ctx.request_json("bbs", "POST", "/api/read-progress/sync", json_body={"entries": entries})
    cli_ctx.emit(data, title="Read Progress Synced")


@progress_app.command("dismiss")
def bbs_progress_dismiss(
    ctx: typer.Context,
    scope: str = typer.Option("all", "--scope", help="Scope to dismiss: all or forum:<id>."),
    before_ts: int | None = typer.Option(None, "--before-ts", min=0, help="Watermark Unix timestamp (defaults to server now)."),
    undo: bool = typer.Option(False, "--undo", help="Allow lowering existing watermark."),
) -> None:
    """Update read watermark dismissal via POST /api/read-progress/dismiss."""
    cli_ctx = get_context(ctx)
    body: dict[str, Any] = {
        "scope": scope.strip(),
        "undo": undo,
    }
    if before_ts is not None:
        body["before_ts"] = before_ts
    data = cli_ctx.request_json("bbs", "POST", "/api/read-progress/dismiss", json_body=body)
    cli_ctx.emit(data, title="Read Progress Dismissed")
