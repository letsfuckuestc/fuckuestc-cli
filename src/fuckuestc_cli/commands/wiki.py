"""Pure-REST `fu wiki` command suite for https://fuckuestc.com."""

from __future__ import annotations

from collections.abc import Sequence
import json
import mimetypes
from pathlib import Path
import sys
from typing import Any

import typer

from ..context import CliContext, get_context
from ..errors import CliError, ExitCode

app = typer.Typer(
    name="wiki",
    help="Read, curate, upload media, and manage artifacts/imports on fuckuestc.com.",
    no_args_is_help=True,
)
artifact_app = typer.Typer(
    name="artifact",
    help="Read, create, update, patch, archive, and restore Wiki artifacts.",
    no_args_is_help=True,
)
bookmark_app = typer.Typer(
    name="bookmark",
    help="Manage personal Wiki reader bookmarks.",
    no_args_is_help=True,
)
feed_app = typer.Typer(
    name="feed",
    help="Manage Wiki feed definitions, previews, and cleanup.",
    no_args_is_help=True,
)
category_app = typer.Typer(
    name="category",
    help="Manage Wiki categories.",
    no_args_is_help=True,
)
tag_app = typer.Typer(
    name="tag",
    help="Inspect Wiki tags.",
    no_args_is_help=True,
)
media_app = typer.Typer(
    name="media",
    help="List, download, batch-upload, and delete Wiki media.",
    no_args_is_help=True,
)
import_app = typer.Typer(
    name="import",
    help="Preview, commit, or run Wiki batch imports.",
    no_args_is_help=True,
)

app.add_typer(artifact_app, name="artifact")
app.add_typer(bookmark_app, name="bookmark")
app.add_typer(feed_app, name="feed")
app.add_typer(category_app, name="category")
app.add_typer(tag_app, name="tag")
app.add_typer(media_app, name="media")
app.add_typer(import_app, name="import")

_ALLOWED_ARTIFACT_INPUT_KEYS = frozenset(
    {
        "format",
        "feedIds",
        "short",
        "title",
        "slug",
        "summary",
        "content",
        "kind",
        "category",
        "tags",
        "aliases",
        "author",
        "sourceUrl",
        "sourceTitle",
        "sourceThreadId",
        "externalId",
        "coverUrl",
        "coverMediaId",
        "coverAlt",
        "coverCredit",
        "eventDate",
        "status",
        "attachmentIds",
    }
)
_VALID_FORMATS = frozenset({"long", "short"})
_VALID_STATUSES = frozenset({"draft", "published", "archived"})
_VALID_KINDS = frozenset({"article", "guide", "person", "event", "glossary"})
_VALID_MEDIA_USAGES = frozenset({"all", "used", "unused"})
_VALID_IMPORT_POLICIES = frozenset({"skip", "update", "error"})
_VALID_IMPORT_STATUSES = frozenset({"draft", "published"})
_MAX_MULTIPART_BATCH = 20

_ARTIFACT_SUMMARY_COLUMNS: tuple[tuple[str, str], ...] = (
    ("id", "ID"),
    ("slug", "Slug"),
    ("title", "Title"),
    ("format", "Format"),
    ("category", "Category"),
    ("status", "Status"),
    ("version", "Ver"),
    ("updatedAt", "Updated"),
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
) -> None:
    eff = getattr(cli_ctx, "effective_format", cli_ctx.format)
    if eff == "json" or (cli_ctx.is_json and eff != "jsonl"):
        cli_ctx.emit(
            payload,
            columns=columns,
            title=title,
            plain_field=plain_field,
            markdown_text=markdown_text,
        )
    elif eff == "markdown" and markdown_text is not None:
        cli_ctx.emit(
            payload,
            columns=columns,
            title=title,
            plain_field=plain_field,
            markdown_text=markdown_text,
        )
    else:
        cli_ctx.emit(
            list(rows),
            columns=columns,
            title=title,
            plain_field=plain_field,
            markdown_text=markdown_text,
        )


def _split_csv(raw: str | None) -> list[str]:
    if raw is None:
        return []
    return [part.strip() for part in raw.split(",") if part.strip()]


def _collect_tags(repeatable: list[str] | None, csv_value: str | None) -> list[str] | None:
    if repeatable is None and csv_value is None:
        return None
    seen: dict[str, None] = {}
    if repeatable:
        for item in repeatable:
            for sub in item.split(","):
                clean = sub.strip()
                if clean:
                    seen.setdefault(clean, None)
    if csv_value is not None:
        for sub in csv_value.split(","):
            clean = sub.strip()
            if clean:
                seen.setdefault(clean, None)
    return list(seen.keys())


def _read_json_file(path: Path, *, label: str = "JSON file") -> Any:
    if not path.is_file():
        raise CliError(f"{label} not found: {path}", ExitCode.USAGE)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise CliError(f"Invalid JSON in {path}: {exc}", ExitCode.USAGE) from exc


def _read_text_file(path: Path, *, label: str = "File") -> str:
    if not path.is_file():
        raise CliError(f"{label} not found: {path}", ExitCode.USAGE)
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise CliError(f"Unable to read UTF-8 text from {path}: {exc}", ExitCode.USAGE) from exc


def _to_artifact_input(raw: dict[str, Any]) -> dict[str, Any]:
    """Strip read-only Artifact response fields so Zod strictObject validation succeeds on PUT/POST."""
    return {k: v for k, v in raw.items() if k in _ALLOWED_ARTIFACT_INPUT_KEYS}


def _parse_markdown_draft(path: Path) -> tuple[str | None, str]:
    """Extract an optional H1 title and body from a Markdown file."""
    text = _read_text_file(path, label="Markdown file")
    title: str | None = None
    body = text
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("# "):
            title = stripped[2:].strip()
            break
    return title, body.strip()


def _render_artifact_markdown(artifact: dict[str, Any]) -> str:
    title = str(artifact.get("title") or artifact.get("id") or "Artifact")
    lines = [f"# {title}", ""]
    meta_bits: list[str] = []
    if artifact.get("slug"):
        meta_bits.append(f"slug: `{artifact['slug']}`")
    if artifact.get("status"):
        meta_bits.append(f"status: {artifact['status']}")
    if artifact.get("category"):
        meta_bits.append(f"category: {artifact['category']}")
    if artifact.get("version") is not None:
        meta_bits.append(f"v{artifact['version']}")
    if meta_bits:
        lines.append(" · ".join(meta_bits))
        lines.append("")
    if artifact.get("summary"):
        lines.append(f"> {artifact['summary']}")
        lines.append("")
    if artifact.get("format") == "short" and isinstance(artifact.get("short"), dict):
        short_obj = artifact["short"]
        if short_obj.get("text"):
            lines.append(str(short_obj["text"]))
            lines.append("")
        if short_obj.get("context"):
            lines.append(f"_{short_obj['context']}_")
            lines.append("")
    elif artifact.get("content"):
        lines.append(str(artifact["content"]))
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _validate_enum(value: str | None, allowed: frozenset[str], flag_name: str) -> str | None:
    if value is None:
        return None
    norm = value.strip().lower()
    if norm not in allowed:
        opts = ", ".join(sorted(allowed))
        raise CliError(f"Invalid {flag_name} '{value}'. Must be one of: {opts}.", ExitCode.USAGE)
    return norm


def _resolve_optimistic_version(
    cli_ctx: CliContext,
    artifact_id: str,
    *,
    version: int | None,
    auto_version: bool,
) -> tuple[str, int, dict[str, Any] | None]:
    """Resolve target canonical ID and optimistic lock version, fetching artifact if --auto-version."""
    if version is not None and auto_version:
        raise CliError("Pass either --version <N> or --auto-version, not both.", ExitCode.USAGE)
    if version is None and not auto_version:
        raise CliError(
            "Optimistic lock version required: pass --version <N> or --auto-version.",
            ExitCode.USAGE,
        )
    if auto_version:
        existing = cli_ctx.request_json("wiki", "GET", f"/api/admin/artifacts/{artifact_id}")
        if not isinstance(existing, dict) or "version" not in existing:
            raise CliError("Admin artifact response missing 'version'.", ExitCode.ERROR)
        target_id = str(existing.get("id") or artifact_id)
        return target_id, int(existing["version"]), existing
    return artifact_id, int(version), None  # type: ignore[arg-type]


def _guess_mime(path: Path) -> str:
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed:
        return guessed
    ext = path.suffix.lower()
    if ext in (".md", ".markdown", ".mdown"):
        return "text/markdown"
    if ext == ".json":
        return "application/json"
    if ext == ".csv":
        return "text/csv"
    if ext == ".webp":
        return "image/webp"
    return "application/octet-stream"


# ---------------------------------------------------------------------------
# Public / Reader Endpoints
# ---------------------------------------------------------------------------


@app.command("health")
def wiki_health(
    ctx: typer.Context,
) -> None:
    """Check Wiki backend health via GET /api/health."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/health", require_auth=False)
    cli_ctx.emit(data, title="Wiki Health", plain_field="status")


@app.command("config")
def wiki_config(
    ctx: typer.Context,
    runtime_js: bool = typer.Option(False, "--runtime-js", help="Fetch /runtime-config.js bootstrap script."),
) -> None:
    """Fetch public Wiki site configuration via GET /api/config."""
    cli_ctx = get_context(ctx)
    if runtime_js:
        resp = cli_ctx.request("wiki", "GET", "/runtime-config.js", require_auth=False)
        eff = getattr(cli_ctx, "effective_format", cli_ctx.format)
        if eff == "json" or (cli_ctx.is_json and eff != "jsonl"):
            cli_ctx.emit({"runtimeJs": resp.text})
        else:
            cli_ctx.emit(resp.text)
        return
    data = cli_ctx.request_json("wiki", "GET", "/api/config", require_auth=False)
    cli_ctx.emit(data, title="Wiki Config", plain_field="siteName")


@app.command("taxonomy")
def wiki_taxonomy(
    ctx: typer.Context,
    feed: str | None = typer.Option(None, "--feed", help="Filter taxonomy by feed ID."),
    content_format: str | None = typer.Option(None, "--format", help="Filter by content format: long or short."),
) -> None:
    """Fetch published categories and tags via GET /api/taxonomy."""
    cli_ctx = get_context(ctx)
    norm_fmt = _validate_enum(content_format, _VALID_FORMATS, "--format")
    params: dict[str, Any] = {}
    if feed and feed.strip():
        params["feed"] = feed.strip()
    if norm_fmt:
        params["format"] = norm_fmt
    data = cli_ctx.request_json("wiki", "GET", "/api/taxonomy", params=params or None)
    cli_ctx.emit(data, title="Wiki Taxonomy")


# ---------------------------------------------------------------------------
# Artifact Read & Admin CRUD / Patch / Revisions
# ---------------------------------------------------------------------------


@artifact_app.command("list")
def wiki_artifact_list(
    ctx: typer.Context,
    feed: str | None = typer.Option(None, "--feed", help="Filter by feed ID."),
    content_format: str | None = typer.Option(None, "--format", help="Filter by content format: long or short."),
    q: str | None = typer.Option(None, "--q", help="Full-text search query."),
    category: str | None = typer.Option(None, "--category", help="Filter by category."),
    tag: str | None = typer.Option(None, "--tag", help="Filter by tag."),
    ids: str | None = typer.Option(None, "--ids", help="Comma-separated artifact IDs (public mode)."),
    limit: int | None = typer.Option(None, "--limit", min=1, max=100, help="Page size (default 12 public, 20 admin)."),
    cursor: str | None = typer.Option(None, "--cursor", help="Pagination cursor (public mode)."),
    all_pages: bool = typer.Option(False, "--all", help="Follow pagination until all matching items are fetched."),
    admin: bool = typer.Option(False, "--admin", help="Query admin endpoint GET /api/admin/artifacts."),
    status: str | None = typer.Option(None, "--status", help="Admin status filter: draft, published, archived, or all."),
    page: int = typer.Option(1, "--page", min=1, help="Page number (admin mode)."),
) -> None:
    """List published artifacts (GET /api/artifacts) or admin artifacts (--admin)."""
    cli_ctx = get_context(ctx)
    norm_fmt = _validate_enum(content_format, _VALID_FORMATS, "--format")

    if admin:
        resolved_limit = limit if limit is not None else 20
        norm_status: str | None = None
        if status is not None and status.strip():
            low_status = status.strip().lower()
            if low_status == "all":
                norm_status = None
            elif low_status in _VALID_STATUSES:
                norm_status = low_status
            else:
                raise CliError(
                    f"Invalid --status '{status}'. Must be one of: draft, published, archived, all.",
                    ExitCode.USAGE,
                )

        def _admin_params(p_num: int) -> dict[str, Any]:
            p: dict[str, Any] = {"page": p_num, "limit": resolved_limit}
            if feed and feed.strip():
                p["feed"] = feed.strip()
            if norm_fmt:
                p["format"] = norm_fmt
            if category and category.strip():
                p["category"] = category.strip()
            if tag and tag.strip():
                p["tag"] = tag.strip()
            if q and q.strip():
                p["q"] = q.strip()
            if norm_status:
                p["status"] = norm_status
            return p

        first = cli_ctx.request_json("wiki", "GET", "/api/admin/artifacts", params=_admin_params(page))
        if not all_pages or not isinstance(first, dict):
            rows = first.get("items", []) if isinstance(first, dict) else []
            _emit_collection(
                cli_ctx,
                first,
                rows,
                columns=_ARTIFACT_SUMMARY_COLUMNS,
                title="Wiki Admin Artifacts",
                plain_field="id",
            )
            return

        all_items: list[dict[str, Any]] = list(first.get("items") or [])
        total_pages = int(first.get("pages") or 1)
        cur_page = page + 1
        last_data = first
        while cur_page <= total_pages:
            nxt = cli_ctx.request_json("wiki", "GET", "/api/admin/artifacts", params=_admin_params(cur_page))
            if not isinstance(nxt, dict):
                break
            batch = list(nxt.get("items") or [])
            if not batch:
                break
            all_items.extend(batch)
            last_data = nxt
            total_pages = int(nxt.get("pages") or total_pages)
            cur_page += 1

        merged = {
            **last_data,
            "items": all_items,
            "total": last_data.get("total", len(all_items)),
            "page": page,
            "pages": total_pages,
        }
        _emit_collection(
            cli_ctx,
            merged,
            all_items,
            columns=_ARTIFACT_SUMMARY_COLUMNS,
            title="Wiki Admin Artifacts",
            plain_field="id",
        )
        return

    # Public cursor-paginated mode: GET /api/artifacts
    if status is not None:
        raise CliError("--status is only supported with --admin.", ExitCode.USAGE)
    resolved_limit = limit if limit is not None else 12

    def _public_params(cur_cursor: str | None) -> dict[str, Any]:
        p: dict[str, Any] = {"limit": resolved_limit}
        if feed and feed.strip():
            p["feed"] = feed.strip()
        if norm_fmt:
            p["format"] = norm_fmt
        if q and q.strip():
            p["q"] = q.strip()
        if category and category.strip():
            p["category"] = category.strip()
        if tag and tag.strip():
            p["tag"] = tag.strip()
        if ids and ids.strip():
            p["ids"] = ids.strip()
        if cur_cursor:
            p["cursor"] = cur_cursor
        return p

    first = cli_ctx.request_json("wiki", "GET", "/api/artifacts", params=_public_params(cursor))
    if not all_pages or not isinstance(first, dict):
        rows = first.get("items", []) if isinstance(first, dict) else []
        _emit_collection(
            cli_ctx,
            first,
            rows,
            columns=_ARTIFACT_SUMMARY_COLUMNS,
            title="Wiki Artifacts",
            plain_field="id",
        )
        return

    all_items = list(first.get("items") or [])
    next_cursor = first.get("nextCursor")
    seen_cursors: set[str] = set()
    if cursor:
        seen_cursors.add(cursor)
    last_data = first

    while isinstance(next_cursor, str) and next_cursor and next_cursor not in seen_cursors:
        seen_cursors.add(next_cursor)
        nxt = cli_ctx.request_json("wiki", "GET", "/api/artifacts", params=_public_params(next_cursor))
        if not isinstance(nxt, dict):
            break
        batch = list(nxt.get("items") or [])
        if not batch:
            break
        all_items.extend(batch)
        last_data = nxt
        next_cursor = nxt.get("nextCursor")

    merged = {
        **last_data,
        "items": all_items,
        "total": last_data.get("total", len(all_items)),
        "nextCursor": None,
    }
    _emit_collection(
        cli_ctx,
        merged,
        all_items,
        columns=_ARTIFACT_SUMMARY_COLUMNS,
        title="Wiki Artifacts",
        plain_field="id",
    )


@artifact_app.command("get")
def wiki_artifact_get(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact ID or slug."),
    include: str | None = typer.Option(None, "--include", help="Include relations: related,backlinks (public mode)."),
    feed: str | None = typer.Option(None, "--feed", help="Context feed ID for related items."),
    content_format: str | None = typer.Option(None, "--format", help="Context format: long or short."),
    admin: bool = typer.Option(False, "--admin", help="Fetch via GET /api/admin/artifacts/<id>."),
) -> None:
    """Get a single artifact by ID or slug."""
    cli_ctx = get_context(ctx)
    norm_fmt = _validate_enum(content_format, _VALID_FORMATS, "--format")
    if admin:
        data = cli_ctx.request_json("wiki", "GET", f"/api/admin/artifacts/{artifact_id}")
    else:
        params: dict[str, Any] = {}
        if include and include.strip():
            params["include"] = include.strip()
        if feed and feed.strip():
            params["feed"] = feed.strip()
        if norm_fmt:
            params["format"] = norm_fmt
        data = cli_ctx.request_json("wiki", "GET", f"/api/artifacts/{artifact_id}", params=params or None)

    md = _render_artifact_markdown(data) if isinstance(data, dict) else None
    cli_ctx.emit(data, title=f"Artifact: {artifact_id}", plain_field="id", markdown_text=md)


@artifact_app.command("random")
def wiki_artifact_random(
    ctx: typer.Context,
    feed: str | None = typer.Option(None, "--feed", help="Filter by feed ID."),
    content_format: str | None = typer.Option(None, "--format", help="Filter by format: long or short."),
    category: str | None = typer.Option(None, "--category", help="Filter by category."),
    tag: str | None = typer.Option(None, "--tag", help="Filter by tag."),
) -> None:
    """Fetch a random published artifact via GET /api/artifacts/random."""
    cli_ctx = get_context(ctx)
    norm_fmt = _validate_enum(content_format, _VALID_FORMATS, "--format")
    params: dict[str, Any] = {}
    if feed and feed.strip():
        params["feed"] = feed.strip()
    if norm_fmt:
        params["format"] = norm_fmt
    if category and category.strip():
        params["category"] = category.strip()
    if tag and tag.strip():
        params["tag"] = tag.strip()
    data = cli_ctx.request_json("wiki", "GET", "/api/artifacts/random", params=params or None)
    md = _render_artifact_markdown(data) if isinstance(data, dict) else None
    cli_ctx.emit(data, title="Random Artifact", plain_field="id", markdown_text=md)


@artifact_app.command("create")
def wiki_artifact_create(
    ctx: typer.Context,
    file: Path | None = typer.Option(None, "--file", "-f", help="Path to artifact JSON specification."),
    markdown: Path | None = typer.Option(None, "--markdown", help="Path to Markdown file (uses # Heading as title if --title omitted)."),
    title: str | None = typer.Option(None, "--title", help="Artifact title."),
    slug: str | None = typer.Option(None, "--slug", help="Custom URL slug."),
    summary: str | None = typer.Option(None, "--summary", help="Short summary."),
    content: str | None = typer.Option(None, "--content", help="Inline Markdown content (long format)."),
    content_file: Path | None = typer.Option(None, "--content-file", help="Path to Markdown body file."),
    short_file: Path | None = typer.Option(None, "--short-file", help="Path to short card JSON spec."),
    short_text: str | None = typer.Option(None, "--short-text", help="Quick quote/note text for short format."),
    content_format: str | None = typer.Option(None, "--format", help="Artifact format: long or short."),
    feed: str | None = typer.Option(None, "--feed", help="Comma-separated feed IDs."),
    kind: str | None = typer.Option(None, "--kind", help="Kind: article, guide, person, event, or glossary."),
    category: str | None = typer.Option(None, "--category", help="Category name."),
    tag: list[str] | None = typer.Option(None, "--tag", help="Tag (repeatable)."),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tags."),
    aliases: str | None = typer.Option(None, "--aliases", help="Comma-separated aliases."),
    author: str | None = typer.Option(None, "--author", help="Author attribution."),
    source_url: str | None = typer.Option(None, "--source-url", help="Original source URL."),
    source_title: str | None = typer.Option(None, "--source-title", help="Original source title."),
    source_thread_id: str | None = typer.Option(None, "--source-thread-id", help="BBS source thread ID."),
    external_id: str | None = typer.Option(None, "--external-id", help="External deduplication ID."),
    cover_media_id: str | None = typer.Option(None, "--cover-media-id", help="Uploaded cover media ID."),
    cover_url: str | None = typer.Option(None, "--cover-url", help="External cover image URL."),
    cover_alt: str | None = typer.Option(None, "--cover-alt", help="Cover alt text."),
    cover_credit: str | None = typer.Option(None, "--cover-credit", help="Cover credit."),
    event_date: str | None = typer.Option(None, "--event-date", help="Event date (YYYY-MM-DD)."),
    status: str | None = typer.Option(None, "--status", help="Status: draft, published, or archived."),
    attachment_ids: str | None = typer.Option(None, "--attachment-ids", help="Comma-separated attachment media IDs."),
) -> None:
    """Create a new Wiki artifact via POST /api/admin/artifacts."""
    cli_ctx = get_context(ctx)
    norm_fmt = _validate_enum(content_format, _VALID_FORMATS, "--format")
    norm_kind = _validate_enum(kind, _VALID_KINDS, "--kind")
    norm_status = _validate_enum(status, _VALID_STATUSES, "--status")

    if cover_media_id and cover_url:
        raise CliError("Cannot set both --cover-media-id and --cover-url.", ExitCode.USAGE)

    payload: dict[str, Any] = {}
    if file is not None:
        raw_spec = _read_json_file(file, label="Artifact spec file")
        if not isinstance(raw_spec, dict):
            raise CliError("Artifact spec JSON must be an object.", ExitCode.USAGE)
        payload.update(_to_artifact_input(raw_spec))

    if markdown is not None:
        md_title, md_body = _parse_markdown_draft(markdown)
        if md_title and not title and not payload.get("title"):
            payload["title"] = md_title
        payload["content"] = md_body

    if content_file is not None:
        payload["content"] = _read_text_file(content_file, label="Content file")
    elif content is not None:
        payload["content"] = content

    if short_file is not None:
        short_obj = _read_json_file(short_file, label="Short content JSON file")
        if not isinstance(short_obj, dict):
            raise CliError("--short-file must contain a JSON object.", ExitCode.USAGE)
        payload["short"] = short_obj
    elif short_text is not None:
        existing_short = payload.get("short") if isinstance(payload.get("short"), dict) else {}
        payload["short"] = {**existing_short, "text": short_text}

    if title is not None:
        payload["title"] = title
    if slug is not None:
        payload["slug"] = slug
    if summary is not None:
        payload["summary"] = summary
    if norm_fmt is not None:
        payload["format"] = norm_fmt
    if feed is not None:
        payload["feedIds"] = _split_csv(feed)
    if norm_kind is not None:
        payload["kind"] = norm_kind
    if category is not None:
        payload["category"] = category
    merged_tags = _collect_tags(tag, tags)
    if merged_tags is not None:
        payload["tags"] = merged_tags
    if aliases is not None:
        payload["aliases"] = _split_csv(aliases)
    if author is not None:
        payload["author"] = author
    if source_url is not None:
        payload["sourceUrl"] = source_url
    if source_title is not None:
        payload["sourceTitle"] = source_title
    if source_thread_id is not None:
        payload["sourceThreadId"] = source_thread_id
    if external_id is not None:
        payload["externalId"] = external_id
    if cover_media_id is not None:
        payload["coverMediaId"] = cover_media_id
        if cover_media_id:
            payload["coverUrl"] = ""
    if cover_url is not None:
        payload["coverUrl"] = cover_url
        if cover_url:
            payload["coverMediaId"] = ""
    if cover_alt is not None:
        payload["coverAlt"] = cover_alt
    if cover_credit is not None:
        payload["coverCredit"] = cover_credit
    if event_date is not None:
        payload["eventDate"] = event_date
    if norm_status is not None:
        payload["status"] = norm_status
    if attachment_ids is not None:
        payload["attachmentIds"] = _split_csv(attachment_ids)

    effective_fmt = str(payload.get("format") or "long")
    if not str(payload.get("title") or "").strip():
        raise CliError("Artifact title is required (pass --title, --file, or --markdown with # Heading).", ExitCode.USAGE)
    if effective_fmt == "long" and not str(payload.get("content") or "").strip():
        raise CliError("Long-format artifact requires body content (pass --content-file, --content, --markdown, or --file).", ExitCode.USAGE)
    if effective_fmt == "long":
        payload["short"] = None

    created = cli_ctx.request_json("wiki", "POST", "/api/admin/artifacts", json_body=payload)
    cli_ctx.emit(created, title="Artifact Created", plain_field="id")


@artifact_app.command("update")
def wiki_artifact_update(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact ID or slug to replace."),
    file: Path = typer.Option(..., "--file", "-f", help="Full artifact JSON specification."),
    version: int | None = typer.Option(None, "--version", min=1, help="Expected optimistic-lock version."),
    auto_version: bool = typer.Option(False, "--auto-version", help="Fetch latest version before PUT."),
) -> None:
    """Replace an entire artifact via PUT /api/admin/artifacts/<id>."""
    cli_ctx = get_context(ctx)
    raw_spec = _read_json_file(file, label="Artifact spec file")
    if not isinstance(raw_spec, dict):
        raise CliError("Artifact spec JSON must be an object.", ExitCode.USAGE)

    file_version = raw_spec.get("version") if isinstance(raw_spec.get("version"), int) else None
    effective_version = version if version is not None else (None if auto_version else file_version)
    target_id, resolved_version, _ = _resolve_optimistic_version(
        cli_ctx,
        artifact_id,
        version=effective_version,
        auto_version=auto_version,
    )
    payload = _to_artifact_input(raw_spec)
    payload["version"] = resolved_version
    updated = cli_ctx.request_json("wiki", "PUT", f"/api/admin/artifacts/{target_id}", json_body=payload)
    cli_ctx.emit(updated, title=f"Artifact Updated ({target_id})", plain_field="id")


@artifact_app.command("patch")
def wiki_artifact_patch(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact ID or slug to patch."),
    version: int | None = typer.Option(None, "--version", min=1, help="Expected optimistic-lock version."),
    auto_version: bool = typer.Option(False, "--auto-version", help="Read current version automatically before PUT."),
    file: Path | None = typer.Option(None, "--file", "-f", help="Partial JSON object of fields to merge."),
    title: str | None = typer.Option(None, "--title", help="New title."),
    slug: str | None = typer.Option(None, "--slug", help="New slug."),
    summary: str | None = typer.Option(None, "--summary", help="New summary."),
    content: str | None = typer.Option(None, "--content", help="New inline Markdown content."),
    content_file: Path | None = typer.Option(None, "--content-file", help="Path to new Markdown body file."),
    status: str | None = typer.Option(None, "--status", help="New status: draft, published, or archived."),
    content_format: str | None = typer.Option(None, "--format", help="New format: long or short."),
    feed: str | None = typer.Option(None, "--feed", help="Comma-separated feed IDs."),
    category: str | None = typer.Option(None, "--category", help="New category."),
    kind: str | None = typer.Option(None, "--kind", help="New kind: article, guide, person, event, or glossary."),
    tag: list[str] | None = typer.Option(None, "--tag", help="Tag (repeatable; replaces tags)."),
    tags: str | None = typer.Option(None, "--tags", help="Comma-separated tags (pass '' to clear)."),
    aliases: str | None = typer.Option(None, "--aliases", help="Comma-separated aliases."),
    author: str | None = typer.Option(None, "--author", help="New author."),
    source_url: str | None = typer.Option(None, "--source-url", help="New source URL."),
    source_title: str | None = typer.Option(None, "--source-title", help="New source title."),
    source_thread_id: str | None = typer.Option(None, "--source-thread-id", help="New BBS source thread ID."),
    external_id: str | None = typer.Option(None, "--external-id", help="New external ID."),
    event_date: str | None = typer.Option(None, "--event-date", help="New event date (YYYY-MM-DD or '')."),
    short_file: Path | None = typer.Option(None, "--short-file", help="Path to short card JSON spec."),
    cover_media_id: str | None = typer.Option(None, "--cover-media-id", help="Cover media ID (clears coverUrl)."),
    cover_url: str | None = typer.Option(None, "--cover-url", help="External cover URL (clears coverMediaId)."),
    cover_alt: str | None = typer.Option(None, "--cover-alt", help="Cover alt text."),
    cover_credit: str | None = typer.Option(None, "--cover-credit", help="Cover credit."),
    attachment_ids: str | None = typer.Option(None, "--attachment-ids", help="Comma-separated attachment media IDs."),
) -> None:
    """Patch selected fields via optimistic-lock REST GET -> merge -> PUT."""
    cli_ctx = get_context(ctx)
    if version is not None and auto_version:
        raise CliError("Pass either --version <N> or --auto-version, not both.", ExitCode.USAGE)
    if version is None and not auto_version:
        raise CliError(
            "Optimistic lock version required: pass --version <N> or --auto-version.",
            ExitCode.USAGE,
        )
    if cover_media_id is not None and cover_url is not None and cover_media_id and cover_url:
        raise CliError("Cannot set both --cover-media-id and --cover-url.", ExitCode.USAGE)

    norm_fmt = _validate_enum(content_format, _VALID_FORMATS, "--format")
    norm_kind = _validate_enum(kind, _VALID_KINDS, "--kind")
    norm_status = _validate_enum(status, _VALID_STATUSES, "--status")

    patch_fields: dict[str, Any] = {}
    if file is not None:
        raw_patch = _read_json_file(file, label="Patch file")
        if not isinstance(raw_patch, dict):
            raise CliError("Patch JSON file must contain an object.", ExitCode.USAGE)
        patch_fields.update(_to_artifact_input(raw_patch))

    if title is not None:
        patch_fields["title"] = title
    if slug is not None:
        patch_fields["slug"] = slug
    if summary is not None:
        patch_fields["summary"] = summary
    if content_file is not None:
        patch_fields["content"] = _read_text_file(content_file, label="Content file")
    elif content is not None:
        patch_fields["content"] = content
    if norm_status is not None:
        patch_fields["status"] = norm_status
    if norm_fmt is not None:
        patch_fields["format"] = norm_fmt
    if feed is not None:
        patch_fields["feedIds"] = _split_csv(feed)
    if category is not None:
        patch_fields["category"] = category
    if norm_kind is not None:
        patch_fields["kind"] = norm_kind
    merged_tags = _collect_tags(tag, tags)
    if merged_tags is not None:
        patch_fields["tags"] = merged_tags
    if aliases is not None:
        patch_fields["aliases"] = _split_csv(aliases)
    if author is not None:
        patch_fields["author"] = author
    if source_url is not None:
        patch_fields["sourceUrl"] = source_url
    if source_title is not None:
        patch_fields["sourceTitle"] = source_title
    if source_thread_id is not None:
        patch_fields["sourceThreadId"] = source_thread_id
    if external_id is not None:
        patch_fields["externalId"] = external_id
    if event_date is not None:
        patch_fields["eventDate"] = event_date
    if short_file is not None:
        short_obj = _read_json_file(short_file, label="Short content JSON file")
        if not isinstance(short_obj, dict):
            raise CliError("--short-file must contain a JSON object.", ExitCode.USAGE)
        patch_fields["short"] = short_obj
    if cover_media_id is not None:
        patch_fields["coverMediaId"] = cover_media_id
        if cover_media_id:
            patch_fields["coverUrl"] = ""
    if cover_url is not None:
        patch_fields["coverUrl"] = cover_url
        if cover_url:
            patch_fields["coverMediaId"] = ""
    if cover_alt is not None:
        patch_fields["coverAlt"] = cover_alt
    if cover_credit is not None:
        patch_fields["coverCredit"] = cover_credit
    if attachment_ids is not None:
        patch_fields["attachmentIds"] = _split_csv(attachment_ids)

    if not patch_fields:
        raise CliError("Provide at least one field option (or --file) to patch.", ExitCode.USAGE)

    existing = cli_ctx.request_json("wiki", "GET", f"/api/admin/artifacts/{artifact_id}")
    if not isinstance(existing, dict):
        raise CliError("Unexpected response from GET /api/admin/artifacts.", ExitCode.ERROR)

    target_id = str(existing.get("id") or artifact_id)
    resolved_version = int(existing["version"]) if auto_version else int(version)  # type: ignore[arg-type]

    merged_input = _to_artifact_input(existing)
    merged_input.update(patch_fields)
    if merged_input.get("format") == "long":
        merged_input["short"] = None
    merged_input["version"] = resolved_version

    updated = cli_ctx.request_json("wiki", "PUT", f"/api/admin/artifacts/{target_id}", json_body=merged_input)
    cli_ctx.emit(updated, title=f"Artifact Patched ({target_id})", plain_field="id")


@artifact_app.command("archive")
def wiki_artifact_archive(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact ID or slug to archive."),
    version: int | None = typer.Option(None, "--version", min=1, help="Expected optimistic-lock version."),
    auto_version: bool = typer.Option(False, "--auto-version", help="Fetch latest version before archiving."),
) -> None:
    """Archive an artifact via DELETE /api/admin/artifacts/<id>."""
    cli_ctx = get_context(ctx)
    target_id, resolved_version, _ = _resolve_optimistic_version(
        cli_ctx,
        artifact_id,
        version=version,
        auto_version=auto_version,
    )
    archived = cli_ctx.request_json(
        "wiki",
        "DELETE",
        f"/api/admin/artifacts/{target_id}",
        json_body={"version": resolved_version},
    )
    cli_ctx.emit(archived, title=f"Artifact Archived ({target_id})", plain_field="id")


@artifact_app.command("batch")
def wiki_artifact_batch(
    ctx: typer.Context,
    ids: str = typer.Option(..., "--ids", help="Comma-separated artifact IDs or slugs."),
    status: str | None = typer.Option(None, "--status", help="New status: draft, published, or archived."),
    category: str | None = typer.Option(None, "--category", help="New category."),
    feed: str | None = typer.Option(None, "--feed", help="Comma-separated feed IDs."),
    add_tag: list[str] | None = typer.Option(None, "--add-tag", help="Tag to add (repeatable or comma-separated)."),
    remove_tag: list[str] | None = typer.Option(None, "--remove-tag", help="Tag to remove (repeatable or comma-separated)."),
) -> None:
    """Batch-update artifact metadata via POST /api/admin/artifacts/batch."""
    cli_ctx = get_context(ctx)
    id_list = _split_csv(ids)
    if not id_list:
        raise CliError("--ids must include at least one artifact ID.", ExitCode.USAGE)
    norm_status = _validate_enum(status, _VALID_STATUSES, "--status")

    body: dict[str, Any] = {"ids": id_list}
    if norm_status is not None:
        body["status"] = norm_status
    if category is not None:
        body["category"] = category
    if feed is not None:
        body["feedIds"] = _split_csv(feed)
    added = _collect_tags(add_tag, None)
    if added:
        body["addTags"] = added
    removed = _collect_tags(remove_tag, None)
    if removed:
        body["removeTags"] = removed

    if len(body) == 1:
        raise CliError(
            "Provide at least one batch modification (--status, --category, --feed, --add-tag, or --remove-tag).",
            ExitCode.USAGE,
        )

    data = cli_ctx.request_json("wiki", "POST", "/api/admin/artifacts/batch", json_body=body)
    cli_ctx.emit(data, title="Batch Update Result")


@artifact_app.command("revisions")
def wiki_artifact_revisions(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact ID or slug."),
) -> None:
    """List revision history via GET /api/admin/artifacts/<id>/revisions."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", f"/api/admin/artifacts/{artifact_id}/revisions")
    rows = data if isinstance(data, list) else []
    _emit_collection(
        cli_ctx,
        data,
        rows,
        columns=(
            ("id", "Revision ID"),
            ("version", "Version"),
            ("action", "Action"),
            ("status", "Status"),
            ("actor", "Actor"),
            ("title", "Title"),
            ("createdAt", "Created At"),
        ),
        title=f"Revisions ({artifact_id})",
        plain_field="id",
    )


@artifact_app.command("revision")
def wiki_artifact_revision(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact ID or slug."),
    rev: int = typer.Argument(..., min=1, help="Revision ID (or version number with --by-version)."),
    by_version: bool = typer.Option(False, "--by-version", help="Interpret <rev> as revision version instead of revision primary-key ID."),
) -> None:
    """Inspect a specific revision snapshot via GET /api/admin/artifacts/<id>/revisions/<revId>."""
    cli_ctx = get_context(ctx)
    target_rev_id = rev
    if by_version:
        summaries = cli_ctx.request_json("wiki", "GET", f"/api/admin/artifacts/{artifact_id}/revisions")
        matched = next(
            (r for r in (summaries if isinstance(summaries, list) else []) if isinstance(r, dict) and r.get("version") == rev),
            None,
        )
        if matched is None or "id" not in matched:
            raise CliError(f"Revision with version {rev} not found for {artifact_id}.", ExitCode.NOT_FOUND)
        target_rev_id = int(matched["id"])

    data = cli_ctx.request_json("wiki", "GET", f"/api/admin/artifacts/{artifact_id}/revisions/{target_rev_id}")
    cli_ctx.emit(data, title=f"Revision #{target_rev_id} ({artifact_id})")


@artifact_app.command("restore")
def wiki_artifact_restore(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact ID (or slug with --auto-version)."),
    revision: int = typer.Option(..., "--revision", "-r", min=1, help="Target revision version number to restore."),
    version: int | None = typer.Option(None, "--version", min=1, help="Current artifact optimistic-lock version."),
    auto_version: bool = typer.Option(False, "--auto-version", help="Fetch current version automatically before restore."),
) -> None:
    """Restore an artifact to an earlier revision via POST /api/admin/artifacts/<id>/restore."""
    cli_ctx = get_context(ctx)
    target_id, resolved_version, _ = _resolve_optimistic_version(
        cli_ctx,
        artifact_id,
        version=version,
        auto_version=auto_version,
    )
    restored = cli_ctx.request_json(
        "wiki",
        "POST",
        f"/api/admin/artifacts/{target_id}/restore",
        json_body={"version": resolved_version, "revision": revision},
    )
    cli_ctx.emit(restored, title=f"Artifact Restored ({target_id})", plain_field="id")


# ---------------------------------------------------------------------------
# Reader Bookmarks
# ---------------------------------------------------------------------------


@bookmark_app.command("list")
def wiki_bookmark_list(
    ctx: typer.Context,
) -> None:
    """List personal Wiki reader bookmarks via GET /api/reader/bookmarks."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/reader/bookmarks")
    ids = data.get("ids", []) if isinstance(data, dict) else []
    rows = [{"id": str(aid)} for aid in ids]
    _emit_collection(
        cli_ctx,
        data,
        rows,
        columns=(("id", "Artifact ID"),),
        title="Wiki Bookmarks",
        plain_field="id",
    )


@bookmark_app.command("add")
def wiki_bookmark_add(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Published artifact ID to bookmark."),
) -> None:
    """Add an artifact bookmark via PUT /api/reader/bookmarks/<artifactId>."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "PUT", f"/api/reader/bookmarks/{artifact_id}")
    cli_ctx.emit(data, title="Wiki Bookmark Added")


@bookmark_app.command("rm")
def wiki_bookmark_rm(
    ctx: typer.Context,
    artifact_id: str = typer.Argument(..., help="Artifact ID to remove from bookmarks."),
) -> None:
    """Remove an artifact bookmark via DELETE /api/reader/bookmarks/<artifactId>."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "DELETE", f"/api/reader/bookmarks/{artifact_id}")
    cli_ctx.emit(data, title="Wiki Bookmark Removed")


@bookmark_app.command("merge")
def wiki_bookmark_merge(
    ctx: typer.Context,
    ids: list[str] = typer.Argument(..., help="Artifact IDs to merge into reader bookmarks."),
) -> None:
    """Merge multiple artifact IDs into bookmarks via POST /api/reader/bookmarks/merge."""
    cli_ctx = get_context(ctx)
    clean_ids = [item.strip() for raw in ids for item in raw.split(",") if item.strip()]
    if not clean_ids:
        raise CliError("Provide at least one artifact ID to merge.", ExitCode.USAGE)
    data = cli_ctx.request_json("wiki", "POST", "/api/reader/bookmarks/merge", json_body={"ids": clean_ids})
    cli_ctx.emit(data, title="Wiki Bookmarks Merged")


@bookmark_app.command("batch-rm")
def wiki_bookmark_batch_rm(
    ctx: typer.Context,
    ids: list[str] = typer.Argument(..., help="Artifact IDs to remove from reader bookmarks."),
) -> None:
    """Batch-remove artifact IDs from bookmarks via POST /api/reader/bookmarks/batch-delete."""
    cli_ctx = get_context(ctx)
    clean_ids = [item.strip() for raw in ids for item in raw.split(",") if item.strip()]
    if not clean_ids:
        raise CliError("Provide at least one artifact ID to remove.", ExitCode.USAGE)
    data = cli_ctx.request_json(
        "wiki",
        "POST",
        "/api/reader/bookmarks/batch-delete",
        json_body={"ids": clean_ids},
    )
    cli_ctx.emit(data, title="Wiki Bookmarks Batch Removed")


# ---------------------------------------------------------------------------
# Feeds, Categories, Tags
# ---------------------------------------------------------------------------


@feed_app.command("list")
def wiki_feed_list(
    ctx: typer.Context,
) -> None:
    """List feed settings via GET /api/admin/feeds."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/admin/feeds")
    feeds = data.get("feeds", []) if isinstance(data, dict) else []
    _emit_collection(
        cli_ctx,
        data,
        feeds,
        columns=(
            ("id", "Feed ID"),
            ("label", "Label"),
            ("formats", "Formats"),
            ("enabled", "Enabled"),
            ("description", "Description"),
        ),
        title="Wiki Feeds",
        plain_field="id",
    )


@feed_app.command("preview")
def wiki_feed_preview(
    ctx: typer.Context,
    feed: str | None = typer.Option(None, "--feed", help="Feed ID to preview (defaults to defaultFeed)."),
    content_format: str | None = typer.Option(None, "--format", help="Filter by format: long or short."),
    q: str | None = typer.Option(None, "--q", help="Search query."),
    category: str | None = typer.Option(None, "--category", help="Filter by category."),
    cursor: str | None = typer.Option(None, "--cursor", help="Pagination cursor."),
    limit: int = typer.Option(12, "--limit", min=1, max=100, help="Number of items."),
) -> None:
    """Preview feed items via GET /api/artifacts."""
    cli_ctx = get_context(ctx)
    norm_fmt = _validate_enum(content_format, _VALID_FORMATS, "--format")
    params: dict[str, Any] = {"limit": limit}
    if feed and feed.strip():
        params["feed"] = feed.strip()
    if norm_fmt:
        params["format"] = norm_fmt
    if q and q.strip():
        params["q"] = q.strip()
    if category and category.strip():
        params["category"] = category.strip()
    if cursor and cursor.strip():
        params["cursor"] = cursor.strip()
    data = cli_ctx.request_json("wiki", "GET", "/api/artifacts", params=params)
    rows = data.get("items", []) if isinstance(data, dict) else []
    _emit_collection(
        cli_ctx,
        data,
        rows,
        columns=_ARTIFACT_SUMMARY_COLUMNS,
        title=f"Feed Preview ({feed or 'default'})",
        plain_field="id",
    )


@feed_app.command("set")
def wiki_feed_set(
    ctx: typer.Context,
    file: Path = typer.Option(..., "--file", "-f", help="Path to feed settings JSON."),
    version: int | None = typer.Option(None, "--version", min=1, help="Override optimistic-lock version."),
    auto_version: bool = typer.Option(False, "--auto-version", help="Fetch latest feed settings version before PUT."),
) -> None:
    """Update feed configuration via PUT /api/admin/feeds."""
    cli_ctx = get_context(ctx)
    if version is not None and auto_version:
        raise CliError("Pass either --version or --auto-version, not both.", ExitCode.USAGE)
    payload = _read_json_file(file, label="Feed settings file")
    if not isinstance(payload, dict):
        raise CliError("Feed settings JSON must be an object.", ExitCode.USAGE)
    payload = dict(payload)
    if auto_version:
        current = cli_ctx.request_json("wiki", "GET", "/api/admin/feeds")
        if isinstance(current, dict) and "version" in current:
            payload["version"] = int(current["version"])
    elif version is not None:
        payload["version"] = version
    elif "version" not in payload:
        raise CliError("Feed settings JSON missing 'version' (or pass --version / --auto-version).", ExitCode.USAGE)

    data = cli_ctx.request_json("wiki", "PUT", "/api/admin/feeds", json_body=payload)
    cli_ctx.emit(data, title="Wiki Feeds Updated")


@feed_app.command("usage")
def wiki_feed_usage(
    ctx: typer.Context,
) -> None:
    """Inspect feed placement counts via GET /api/admin/feeds/usage."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/admin/feeds/usage")
    cli_ctx.emit(data, title="Wiki Feed Usage")


@feed_app.command("cleanup")
def wiki_feed_cleanup(
    ctx: typer.Context,
    remove: str = typer.Option(..., "--remove", help="Comma-separated feed IDs to remove from artifacts."),
    fallback: str | None = typer.Option(None, "--fallback", help="Fallback feed ID when an artifact would become unplaced."),
) -> None:
    """Clean up retired feed IDs via POST /api/admin/feeds/cleanup."""
    cli_ctx = get_context(ctx)
    remove_ids = _split_csv(remove)
    if not remove_ids:
        raise CliError("--remove must specify at least one feed ID.", ExitCode.USAGE)
    body: dict[str, Any] = {"removeFeedIds": remove_ids}
    if fallback and fallback.strip():
        body["fallbackFeedId"] = fallback.strip()
    data = cli_ctx.request_json("wiki", "POST", "/api/admin/feeds/cleanup", json_body=body)
    cli_ctx.emit(data, title="Wiki Feed Cleanup")


@category_app.command("list")
def wiki_category_list(
    ctx: typer.Context,
) -> None:
    """List admin category overview via GET /api/admin/categories."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/admin/categories")
    categories = data.get("categories", []) if isinstance(data, dict) else []
    _emit_collection(
        cli_ctx,
        data,
        categories,
        columns=(
            ("name", "Name"),
            ("enabled", "Enabled"),
            ("description", "Description"),
        ),
        title="Wiki Categories",
        plain_field="name",
    )


@category_app.command("set")
def wiki_category_set(
    ctx: typer.Context,
    file: Path = typer.Option(..., "--file", "-f", help="Path to categories settings JSON."),
    version: int | None = typer.Option(None, "--version", min=1, help="Override optimistic-lock version."),
    auto_version: bool = typer.Option(False, "--auto-version", help="Fetch latest category settings version before PUT."),
) -> None:
    """Save category definitions via PUT /api/admin/categories."""
    cli_ctx = get_context(ctx)
    if version is not None and auto_version:
        raise CliError("Pass either --version or --auto-version, not both.", ExitCode.USAGE)
    payload = _read_json_file(file, label="Category settings file")
    if not isinstance(payload, dict):
        raise CliError("Category settings JSON must be an object.", ExitCode.USAGE)
    payload = {"categories": payload.get("categories", []), **({} if "version" not in payload else {"version": payload["version"]})}
    if auto_version:
        current = cli_ctx.request_json("wiki", "GET", "/api/admin/categories")
        if isinstance(current, dict) and "version" in current:
            payload["version"] = int(current["version"])
    elif version is not None:
        payload["version"] = version
    elif "version" not in payload:
        raise CliError("Category settings JSON missing 'version' (or pass --version / --auto-version).", ExitCode.USAGE)

    data = cli_ctx.request_json("wiki", "PUT", "/api/admin/categories", json_body=payload)
    cli_ctx.emit(data, title="Wiki Categories Updated")


@category_app.command("rename")
def wiki_category_rename(
    ctx: typer.Context,
    from_name: str = typer.Option(..., "--from", help="Existing category name."),
    to_name: str = typer.Option(..., "--to", help="Target category name."),
    update_config: bool = typer.Option(False, "--update-config", help="Also rename in category settings config."),
    version: int | None = typer.Option(None, "--version", min=1, help="Expected category settings version."),
) -> None:
    """Rename a category across artifacts via POST /api/admin/categories/rename."""
    cli_ctx = get_context(ctx)
    body: dict[str, Any] = {
        "from": from_name.strip(),
        "to": to_name.strip(),
    }
    if update_config:
        body["updateConfig"] = True
    if version is not None:
        body["version"] = version
    data = cli_ctx.request_json("wiki", "POST", "/api/admin/categories/rename", json_body=body)
    cli_ctx.emit(data, title="Wiki Category Renamed")


@tag_app.command("list")
def wiki_tag_list(
    ctx: typer.Context,
) -> None:
    """List admin tags and counts via GET /api/admin/tags."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/admin/tags")
    tags = data.get("tags", []) if isinstance(data, dict) else []
    _emit_collection(
        cli_ctx,
        data,
        tags,
        columns=(("name", "Tag"), ("count", "Count")),
        title="Wiki Tags",
        plain_field="name",
    )


# ---------------------------------------------------------------------------
# Media Management
# ---------------------------------------------------------------------------


@media_app.command("list")
def wiki_media_list(
    ctx: typer.Context,
    page: int = typer.Option(1, "--page", min=1, help="Page number."),
    q: str | None = typer.Option(None, "--q", help="Filter media by filename."),
    usage: str | None = typer.Option(None, "--usage", help="Filter by usage: all, used, or unused."),
) -> None:
    """List uploaded Wiki media via GET /api/admin/media."""
    cli_ctx = get_context(ctx)
    norm_usage = _validate_enum(usage, _VALID_MEDIA_USAGES, "--usage")
    params: dict[str, Any] = {"page": page}
    if q and q.strip():
        params["q"] = q.strip()
    if norm_usage:
        params["usage"] = norm_usage
    data = cli_ctx.request_json("wiki", "GET", "/api/admin/media", params=params)
    items = data.get("items", []) if isinstance(data, dict) else []
    _emit_collection(
        cli_ctx,
        data,
        items,
        columns=(
            ("id", "ID"),
            ("originalName", "Filename"),
            ("mimeType", "MIME"),
            ("size", "Bytes"),
            ("usageCount", "Uses"),
            ("createdAt", "Created At"),
        ),
        title="Wiki Media",
        plain_field="id",
    )


@media_app.command("get")
def wiki_media_get(
    ctx: typer.Context,
    media_id: str = typer.Argument(..., help="Media ID."),
    output: Path = typer.Option(..., "-o", "--output", help="Destination file path."),
) -> None:
    """Download a Wiki media file via GET /api/media/<id>."""
    cli_ctx = get_context(ctx)
    resp = cli_ctx.request("wiki", "GET", f"/api/media/{media_id}", follow_redirects=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(resp.content)
    cli_ctx.emit(
        {
            "ok": True,
            "id": media_id,
            "path": str(output),
            "bytes": len(resp.content),
            "contentType": resp.headers.get("content-type", ""),
        },
        title=f"Downloaded Media ({media_id})",
        plain_field="path",
    )


@media_app.command("upload")
def wiki_media_upload(
    ctx: typer.Context,
    files: list[Path] = typer.Argument(..., help="Local files to upload (batched up to 20 files/request)."),
    artifact: str | None = typer.Option(None, "--artifact", help="Optional artifact ID/slug to link or set cover on."),
    version: int | None = typer.Option(None, "--version", min=1, help="Expected artifact version when --artifact is set."),
    auto_version: bool = typer.Option(False, "--auto-version", help="Auto-read artifact version when linking."),
    attach: bool = typer.Option(True, "--attach/--no-attach", help="Append uploaded media IDs to artifact attachmentIds."),
    set_cover: bool = typer.Option(False, "--set-cover", help="Set the first uploaded media item as artifact coverMediaId."),
) -> None:
    """Batch-upload media via multipart POST /api/admin/media (20 files/batch) and optionally link to an artifact."""
    cli_ctx = get_context(ctx)
    if not files:
        raise CliError("Provide at least one file to upload.", ExitCode.USAGE)
    if set_cover and not artifact:
        raise CliError("--set-cover requires --artifact <id>.", ExitCode.USAGE)
    if version is not None and auto_version:
        raise CliError("Pass either --version or --auto-version, not both.", ExitCode.USAGE)

    prepared_files: list[tuple[str, bytes, str]] = []
    for path in files:
        if not path.is_file():
            raise CliError(f"File not found: {path}", ExitCode.USAGE)
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            raise CliError(f"Unable to read {path}: {exc}", ExitCode.USAGE) from exc
        prepared_files.append((path.name, raw_bytes, _guess_mime(path)))

    existing_artifact: dict[str, Any] | None = None
    if artifact and (attach or set_cover):
        fetched = cli_ctx.request_json("wiki", "GET", f"/api/admin/artifacts/{artifact}")
        if not isinstance(fetched, dict):
            raise CliError("Unexpected response from GET /api/admin/artifacts.", ExitCode.ERROR)
        existing_artifact = fetched

    uploaded_items: list[dict[str, Any]] = []
    for start in range(0, len(prepared_files), _MAX_MULTIPART_BATCH):
        chunk = prepared_files[start : start + _MAX_MULTIPART_BATCH]
        multipart = [
            ("files", (filename, content_bytes, mime_type))
            for filename, content_bytes, mime_type in chunk
        ]
        batch_resp = cli_ctx.request_json("wiki", "POST", "/api/admin/media", files=multipart)
        if isinstance(batch_resp, dict) and isinstance(batch_resp.get("items"), list):
            uploaded_items.extend(batch_resp["items"])

    updated_artifact: dict[str, Any] | None = None
    if existing_artifact is not None and uploaded_items and (attach or set_cover):
        target_id = str(existing_artifact.get("id") or artifact)
        resolved_version = int(version) if version is not None else int(existing_artifact["version"])
        merged_input = _to_artifact_input(existing_artifact)
        uploaded_ids = [str(item["id"]) for item in uploaded_items if isinstance(item, dict) and item.get("id")]

        if attach and uploaded_ids:
            cur_ids = [str(x) for x in (merged_input.get("attachmentIds") or [])]
            deduped = list(dict.fromkeys([*cur_ids, *uploaded_ids]))
            merged_input["attachmentIds"] = deduped
        if set_cover and uploaded_ids:
            merged_input["coverMediaId"] = uploaded_ids[0]
            merged_input["coverUrl"] = ""
        if merged_input.get("format") == "long":
            merged_input["short"] = None
        merged_input["version"] = resolved_version
        updated_artifact = cli_ctx.request_json(
            "wiki",
            "PUT",
            f"/api/admin/artifacts/{target_id}",
            json_body=merged_input,
        )

    result_payload: dict[str, Any] = {"items": uploaded_items}
    if updated_artifact is not None:
        result_payload["artifact"] = updated_artifact

    _emit_collection(
        cli_ctx,
        result_payload,
        uploaded_items,
        columns=(
            ("id", "ID"),
            ("originalName", "Filename"),
            ("mimeType", "MIME"),
            ("size", "Bytes"),
            ("url", "URL"),
        ),
        title="Uploaded Media",
        plain_field="id",
    )


@media_app.command("delete")
def wiki_media_delete(
    ctx: typer.Context,
    media_id: str = typer.Argument(..., help="Unused media ID to delete."),
) -> None:
    """Delete an unreferenced media file via DELETE /api/admin/media/<id>."""
    cli_ctx = get_context(ctx)
    cli_ctx.request("wiki", "DELETE", f"/api/admin/media/{media_id}")
    cli_ctx.emit({"ok": True, "deleted": media_id}, title="Media Deleted", plain_field="deleted")


# ---------------------------------------------------------------------------
# Imports, Export, Stats, Settings, Audit
# ---------------------------------------------------------------------------


def _run_import_preview_request(
    cli_ctx: CliContext,
    files: Sequence[Path],
    *,
    policy: str,
    default_status: str,
) -> dict[str, Any]:
    norm_policy = _validate_enum(policy, _VALID_IMPORT_POLICIES, "--policy") or "skip"
    norm_status = _validate_enum(default_status, _VALID_IMPORT_STATUSES, "--default-status") or "draft"
    if not files:
        raise CliError("Provide at least one import file (.json, .csv, .md, .markdown).", ExitCode.USAGE)
    if len(files) > _MAX_MULTIPART_BATCH:
        raise CliError(f"Import accepts at most {_MAX_MULTIPART_BATCH} files per batch.", ExitCode.USAGE)

    multipart: list[tuple[str, tuple[str, bytes, str]]] = []
    for path in files:
        if not path.is_file():
            raise CliError(f"Import file not found: {path}", ExitCode.USAGE)
        try:
            raw_bytes = path.read_bytes()
        except OSError as exc:
            raise CliError(f"Unable to read {path}: {exc}", ExitCode.USAGE) from exc
        multipart.append(("files", (path.name, raw_bytes, _guess_mime(path))))

    data = cli_ctx.request_json(
        "wiki",
        "POST",
        "/api/admin/imports/preview",
        data={"policy": norm_policy, "defaultStatus": norm_status},
        files=multipart,
    )
    if not isinstance(data, dict):
        raise CliError("Unexpected response from import preview.", ExitCode.ERROR)
    return data


def _print_import_preview_summary_stderr(preview: dict[str, Any]) -> None:
    counts = preview.get("counts") if isinstance(preview.get("counts"), dict) else {}
    c_create = counts.get("create", 0)
    c_update = counts.get("update", 0)
    c_skip = counts.get("skip", 0)
    c_error = counts.get("error", 0)
    sys.stderr.write(
        f"Import preview {preview.get('id', '')}: "
        f"create={c_create}, update={c_update}, skip={c_skip}, error={c_error}, "
        f"canCommit={bool(preview.get('canCommit'))}\n"
    )
    rows = preview.get("rows") if isinstance(preview.get("rows"), list) else []
    for row in rows:
        if isinstance(row, dict) and row.get("action") == "error":
            errs = "; ".join(str(e) for e in (row.get("errors") or []))
            sys.stderr.write(f"  [error] {row.get('file', '')} row {row.get('row', 0)}: {errs}\n")
    sys.stderr.flush()


@import_app.command("preview")
def wiki_import_preview(
    ctx: typer.Context,
    files: list[Path] = typer.Argument(..., help="Files to preview (.json, .csv, .md, .markdown)."),
    policy: str = typer.Option("skip", "--policy", help="Duplicate handling policy: skip, update, or error."),
    default_status: str = typer.Option("draft", "--default-status", help="Default status: draft or published."),
) -> None:
    """Preview an import batch via POST /api/admin/imports/preview."""
    cli_ctx = get_context(ctx)
    preview = _run_import_preview_request(
        cli_ctx,
        files,
        policy=policy,
        default_status=default_status,
    )
    rows = preview.get("rows", []) if isinstance(preview.get("rows"), list) else []
    _emit_collection(
        cli_ctx,
        preview,
        rows,
        columns=(
            ("row", "Row"),
            ("file", "File"),
            ("action", "Action"),
            ("slug", "Slug"),
            ("title", "Title"),
            ("status", "Status"),
            ("errors", "Errors"),
        ),
        title=f"Import Preview ({preview.get('id', '')})",
        plain_field="id",
    )


@import_app.command("commit")
def wiki_import_commit(
    ctx: typer.Context,
    preview_id: str = typer.Argument(..., help="Preview batch ID from `fu wiki import preview`."),
) -> None:
    """Commit a previously created import preview via POST /api/admin/imports/<id>/commit."""
    cli_ctx = get_context(ctx)
    counts = cli_ctx.request_json("wiki", "POST", f"/api/admin/imports/{preview_id}/commit")
    cli_ctx.emit(counts, title=f"Import Committed ({preview_id})")


@import_app.command("run")
def wiki_import_run(
    ctx: typer.Context,
    files: list[Path] = typer.Argument(..., help="Files to preview and import (.json, .csv, .md, .markdown)."),
    policy: str = typer.Option("skip", "--policy", help="Duplicate handling policy: skip, update, or error."),
    default_status: str = typer.Option("draft", "--default-status", help="Default status: draft or published."),
) -> None:
    """Preview files, display summary/errors, verify canCommit, confirm, and commit."""
    cli_ctx = get_context(ctx)
    preview = _run_import_preview_request(
        cli_ctx,
        files,
        policy=policy,
        default_status=default_status,
    )
    if not cli_ctx.quiet:
        _print_import_preview_summary_stderr(preview)

    counts = preview.get("counts") if isinstance(preview.get("counts"), dict) else {}
    if not preview.get("canCommit"):
        err_count = int(counts.get("error") or 0)
        if err_count > 0:
            raise CliError(
                f"Import preview contains {err_count} validation error(s); cannot commit.",
                ExitCode.USAGE,
                payload=preview,
            )
        raise CliError(
            "Import preview has no creatable or updatable records (canCommit=false).",
            ExitCode.USAGE,
            payload=preview,
        )

    if cli_ctx.dry_run:
        cli_ctx.emit({"preview": preview, "committed": False, "dryRun": True}, title="Import Dry Run")
        return

    preview_id = str(preview.get("id") or "")
    if not preview_id:
        raise CliError("Import preview response missing 'id'.", ExitCode.ERROR, payload=preview)

    cli_ctx.confirm_or_abort(
        f"Commit import {preview_id} "
        f"(create={counts.get('create', 0)}, update={counts.get('update', 0)}, skip={counts.get('skip', 0)})?"
    )

    commit_counts = cli_ctx.request_json("wiki", "POST", f"/api/admin/imports/{preview_id}/commit")
    cli_ctx.emit(
        {
            "id": preview_id,
            "committed": True,
            "counts": commit_counts,
            "preview": preview,
        },
        title=f"Import Completed ({preview_id})",
        plain_field="id",
    )


@app.command("export")
def wiki_export(
    ctx: typer.Context,
    output: Path = typer.Option(..., "-o", "--output", help="Destination backup JSON path."),
) -> None:
    """Export all Wiki artifacts via GET /api/admin/export."""
    cli_ctx = get_context(ctx)
    resp = cli_ctx.request("wiki", "GET", "/api/admin/export")
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(resp.content)
    count: int | None = None
    try:
        parsed = resp.json()
        if isinstance(parsed, dict) and isinstance(parsed.get("artifacts"), list):
            count = len(parsed["artifacts"])
    except ValueError:
        count = None
    payload: dict[str, Any] = {
        "ok": True,
        "path": str(output),
        "bytes": len(resp.content),
    }
    if count is not None:
        payload["count"] = count
    cli_ctx.emit(payload, title="Wiki Export Saved", plain_field="path")


@app.command("stats")
def wiki_stats(
    ctx: typer.Context,
) -> None:
    """Fetch Wiki dashboard statistics via GET /api/admin/stats."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/admin/stats")
    cli_ctx.emit(data, title="Wiki Stats")


@app.command("settings")
def wiki_settings(
    ctx: typer.Context,
) -> None:
    """Fetch Wiki admin runtime settings and limits via GET /api/admin/settings."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/admin/settings")
    cli_ctx.emit(data, title="Wiki Admin Settings")


@app.command("audit")
def wiki_audit(
    ctx: typer.Context,
    limit: int | None = typer.Option(None, "--limit", min=1, max=100, help="Limit audit log rows displayed."),
) -> None:
    """Fetch Wiki admin audit log via GET /api/admin/audit."""
    cli_ctx = get_context(ctx)
    data = cli_ctx.request_json("wiki", "GET", "/api/admin/audit")
    rows = list(data) if isinstance(data, list) else []
    if limit is not None:
        rows = rows[:limit]
        data = rows
    _emit_collection(
        cli_ctx,
        data,
        rows,
        columns=(
            ("createdAt", "Created At"),
            ("actor", "Actor"),
            ("action", "Action"),
            ("targetId", "Target ID"),
            ("detail", "Detail"),
        ),
        title="Wiki Audit Log",
        plain_field="targetId",
    )
