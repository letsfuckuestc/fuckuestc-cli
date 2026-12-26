"""Discuz BBCode-to-Markdown/plain conversion, attachment ID extraction, and BBS timestamps."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta, timezone
import html
import re
from typing import Any
from urllib.parse import urlparse

BBS_TIMEZONE = timezone(timedelta(hours=8))
_EPOCH_MIN_SECONDS = 946684800  # 2000-01-01T00:00:00Z
_EPOCH_MAX_SECONDS = 4102444800  # 2100-01-01T00:00:00Z

_CODE_BLOCK_RE = re.compile(
    r"(?ms)^```([^\n]*)\n(.*?)^```\s*$|\[code(?:=([^\]]*))?\](?!\((?:https?://|/))(.*?)\[/code\]",
    re.IGNORECASE,
)
_INLINE_CODE_RE = re.compile(r"(?<!`)`([^`\n]+)`(?!`)")
_POSTBG_RE = re.compile(r"\[postbg\]\s*.*?\s*\[/postbg\]", re.IGNORECASE | re.DOTALL)
_EDIT_NOTE_RE = re.compile(r"\[i=s\]\s*(.*?)\s*\[/i\]", re.IGNORECASE | re.DOTALL)
_QUOTE_RE = re.compile(
    r"\[quote(?:=[^\]]*)?\](?!\((?:https?://|/))((?:(?!\[quote(?:=[^\]]*)?\](?!\((?:https?://|/))).)*?)\[/quote\]",
    re.IGNORECASE | re.DOTALL,
)
_TABLE_RE = re.compile(
    r"\[table(?:=[^\]]*)?\](?!\((?:https?://|/))((?:(?!\[table(?:=[^\]]*)?\](?!\((?:https?://|/))).)*?)\[/table\]",
    re.IGNORECASE | re.DOTALL,
)
_TR_RE = re.compile(r"\[tr(?:=[^\]]*)?\](.*?)\[/tr\]", re.IGNORECASE | re.DOTALL)
_TD_RE = re.compile(r"\[td(?:=[^\]]*)?\](.*?)\[/td\]", re.IGNORECASE | re.DOTALL)
_TR_TD_TAG_RE = re.compile(r"\[/?(?:tr|td)(?:=[^\]]*)?\]", re.IGNORECASE)
_LIST_RE = re.compile(
    r"\[list(?:=([^\]]+))?\](?!\((?:https?://|/))((?:(?!\[list(?:=[^\]]*)?\](?!\((?:https?://|/))).)*?)\[/list\]",
    re.IGNORECASE | re.DOTALL,
)
_ALIGN_RE = re.compile(
    r"\[align=([^\]]*)\](?!\((?:https?://|/))((?:(?!\[align=[^\]]*\](?!\((?:https?://|/))).)*?)\[/align\]",
    re.IGNORECASE | re.DOTALL,
)
_P_RE = re.compile(
    r"\[p(?:=([^\]]*))?\](?!\((?:https?://|/))((?:(?!\[p(?:=[^\]]*)?\](?!\((?:https?://|/))).)*?)\[/p\]",
    re.IGNORECASE | re.DOTALL,
)
_INDENT_RE = re.compile(
    r"\[indent\](?!\((?:https?://|/))((?:(?!\[indent\](?!\((?:https?://|/))).)*?)\[/indent\]",
    re.IGNORECASE | re.DOTALL,
)
_HR_BB_RE = re.compile(r"\[hr\](?!\((?:https?://|/))", re.IGNORECASE)
_ATTACH_TAG_RE = re.compile(r"\[attach\]\s*(\d+)\s*\[/attach\]", re.IGNORECASE)
_ATTACH_MD_RE = re.compile(r"!\[([^\]]*)\]\(i:(\d+)\)")
_ATTACH_ANY_RE = re.compile(r"\[attach\]\s*(\d+)\s*\[/attach\]|!\[([^\]]*)\]\(i:(\d+)\)", re.IGNORECASE)
_EMAIL_ADDR_RE = re.compile(r"[^\s<>@\"']+@[^\s<>@\"']+")
_BB_URL_ATTR_RE = re.compile(
    r"\[url=([^\]]+)\](?!\((?:https?://|/))(.*?)\[/url\]",
    re.IGNORECASE | re.DOTALL,
)
_BB_URL_PLAIN_RE = re.compile(
    r"\[url\](?!\((?:https?://|/))(.*?)\[/url\]",
    re.IGNORECASE | re.DOTALL,
)
_BB_EMAIL_ATTR_RE = re.compile(
    r"\[email=([^\]]+)\](?!\((?:https?://|/))(.*?)\[/email\]",
    re.IGNORECASE | re.DOTALL,
)
_BB_EMAIL_PLAIN_RE = re.compile(
    r"\[email\](?!\((?:https?://|/))(.*?)\[/email\]",
    re.IGNORECASE | re.DOTALL,
)
_BB_IMG_RE = re.compile(
    r"\[img(?:=[^\]]*)?\](?!\((?:https?://|/))(.*?)\[/img\]",
    re.IGNORECASE | re.DOTALL,
)
_INLINE_BB_PATTERNS: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (
        re.compile(
            r"\[b\](?!\((?:https?://|/))((?:(?!\[b\](?!\((?:https?://|/))).)*?)\[/b\]",
            re.IGNORECASE | re.DOTALL,
        ),
        "**",
        "**",
    ),
    (
        re.compile(
            r"\[i(?:=[^\]]*)?\](?!\((?:https?://|/))((?:(?!\[i(?:=[^\]]*)?\](?!\((?:https?://|/))).)*?)\[/i\]",
            re.IGNORECASE | re.DOTALL,
        ),
        "*",
        "*",
    ),
    (
        re.compile(
            r"\[(?:s|strike)\](?!\((?:https?://|/))((?:(?!\[(?:s|strike)\](?!\((?:https?://|/))).)*?)\[/(?:s|strike)\]",
            re.IGNORECASE | re.DOTALL,
        ),
        "~~",
        "~~",
    ),
    (
        re.compile(
            r"\[u\](?!\((?:https?://|/))((?:(?!\[u\](?!\((?:https?://|/))).)*?)\[/u\]",
            re.IGNORECASE | re.DOTALL,
        ),
        "<u>",
        "</u>",
    ),
    (
        re.compile(
            r"\[sup\](?!\((?:https?://|/))((?:(?!\[sup\](?!\((?:https?://|/))).)*?)\[/sup\]",
            re.IGNORECASE | re.DOTALL,
        ),
        "<sup>",
        "</sup>",
    ),
    (
        re.compile(
            r"\[sub\](?!\((?:https?://|/))((?:(?!\[sub\](?!\((?:https?://|/))).)*?)\[/sub\]",
            re.IGNORECASE | re.DOTALL,
        ),
        "<sub>",
        "</sub>",
    ),
)
_UNMATCHED_BLOCK_CLOSE_RE = re.compile(r"\[/(?:align|p|indent|quote|table|list)\]", re.IGNORECASE)
_UNMATCHED_BB_TAG_RE = re.compile(
    r"\[/?(?:align|p|indent|quote|table|list|size|color|font|backcolor|free|hide|fly|page|float|tr|td|b|i|u|s|strike|sup|sub|url|email|img|code|media|audio|flash|qq|\*)(?:=[^\]]*)?\]",
    re.IGNORECASE,
)
_EXCESS_BLANK_LINES_RE = re.compile(r"\n{3,}")
_FENCE_BACKTICKS_RE = re.compile(r"`{3,}")
_CODE_LANG_CLEAN_RE = re.compile(r"[^A-Za-z0-9_+#.-]")
_MARKER_PREFIX = "\x00BB"
_TOKEN_RE = re.compile(r"\x00BB(?:BLK|INL)(\d+)\x00")


def _parse_epoch_seconds(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        ts = int(value)
    elif isinstance(value, str):
        raw = value.strip()
        if not raw or not raw.isdigit():
            return None
        ts = int(raw)
    else:
        return None
    if ts > 10_000_000_000:
        ts //= 1000
    if _EPOCH_MIN_SECONDS <= ts <= _EPOCH_MAX_SECONDS:
        return ts
    return None


def format_bbs_timestamp(value: Any) -> str:
    """Format a BBS Unix timestamp into `YYYY-MM-DD HH:MM` in Asia/Shanghai (UTC+8)."""
    if value is None or value == "":
        return ""
    ts = _parse_epoch_seconds(value)
    if ts is None:
        return str(value)
    try:
        return datetime.fromtimestamp(ts, tz=BBS_TIMEZONE).strftime("%Y-%m-%d %H:%M")
    except (OSError, OverflowError, ValueError):
        return str(value)


def format_bbs_iso(value: Any) -> str | None:
    """Format a BBS Unix timestamp into ISO 8601 (`YYYY-MM-DDTHH:MM:SS+08:00`)."""
    ts = _parse_epoch_seconds(value)
    if ts is None:
        return None
    try:
        return datetime.fromtimestamp(ts, tz=BBS_TIMEZONE).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def enrich_timestamp_iso(
    item: dict[str, Any],
    fields: tuple[str, ...] = ("posted_at", "created_at", "latest_post_at"),
) -> dict[str, Any]:
    """Return a shallow copy with `<field>_iso` added for recognized Unix epoch fields."""
    out = dict(item)
    for field in fields:
        iso_key = f"{field}_iso"
        if field in out and iso_key not in out:
            iso_val = format_bbs_iso(out.get(field))
            if iso_val is not None:
                out[iso_key] = iso_val
    return out


def extract_attachment_refs(content: Any) -> list[dict[str, Any]]:
    """Extract ordered, deduplicated attachment references from post content outside code blocks."""
    raw = str(content or "")
    if "[attach]" not in raw.lower() and "(i:" not in raw:
        return []
    without_code = _CODE_BLOCK_RE.sub("", raw)
    without_code = _INLINE_CODE_RE.sub("", without_code)
    refs: list[dict[str, Any]] = []
    seen: set[int] = set()
    for match in _ATTACH_ANY_RE.finditer(without_code):
        if match.group(1) is not None:
            aid = int(match.group(1))
            source = "attach"
        else:
            aid = int(match.group(3))
            source = "inline_image"
        if aid <= 0 or aid in seen:
            continue
        seen.add(aid)
        refs.append({"attachment_id": aid, "source": source})
    return refs


def extract_attachment_ids(content: Any) -> list[int]:
    """Return ordered unique attachment IDs referenced in post content."""
    return [int(ref["attachment_id"]) for ref in extract_attachment_refs(content)]


def _escape_md_label(text: str) -> str:
    return text.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]").replace("\n", " ").strip()


def _format_fenced_code(code: str, lang: str = "") -> str:
    clean_lang = _CODE_LANG_CLEAN_RE.sub("", (lang or "").strip())
    max_run = 2
    for match in _FENCE_BACKTICKS_RE.finditer(code):
        max_run = max(max_run, len(match.group(0)))
    fence = "`" * (max_run + 1)
    return f"{fence}{clean_lang}\n{code}\n{fence}"


def _format_blockquote(text: str) -> str:
    stripped = text.strip("\n")
    if not stripped:
        return ""
    lines = stripped.split("\n")
    return "\n".join((f"> {line}" if line.strip() else ">") for line in lines)


def _format_table_cell(text: str) -> str:
    cleaned = text.strip().replace("\r\n", "\n").replace("\r", "\n")
    cleaned = cleaned.replace("|", "\\|")
    return "<br>".join(part.strip() for part in cleaned.split("\n") if part.strip())


def _unescape_prose(text: str) -> str:
    if "&" in text:
        text = html.unescape(text)
    return text.replace("\u00a0", " ")


def _resolve_external_http_url(raw_url: str) -> str:
    clean = html.unescape(raw_url.strip()).replace("\x00", "").strip("\"'")
    parsed = urlparse(clean)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return clean
    return ""


def _convert_bbcode(
    content: Any,
    *,
    plain: bool,
    attachment_resolver: Callable[[int, str], str] | None = None,
) -> str:
    root_text = str(content or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    if not root_text.strip():
        return ""

    tokens: list[str] = []

    def store(value: str, *, block: bool = False) -> str:
        kind = "BLK" if block else "INL"
        marker = f"{_MARKER_PREFIX}{kind}{len(tokens)}\x00"
        tokens.append(value)
        return marker

    def expand(value: str, limit: int | None = None) -> str:
        upper = len(tokens) if limit is None else limit
        if upper <= 0 or _MARKER_PREFIX not in value:
            return value

        def _replace(match: re.Match[str]) -> str:
            idx = int(match.group(1))
            if idx < 0 or idx >= upper:
                return match.group(0)
            return expand(tokens[idx], idx)

        return _TOKEN_RE.sub(_replace, value)

    def convert_fragment(text: str) -> str:
        text = text.replace("\r\n", "\n").replace("\r", "\n")

        if "```" in text or "[code" in text.lower():
            def _convert_code(match: re.Match[str]) -> str:
                if match.group(2) is not None:
                    lang = match.group(1) or ""
                    code = match.group(2).strip("\n")
                else:
                    lang = match.group(3) or ""
                    code = (match.group(4) or "").strip("\n")
                rendered = code if plain else _format_fenced_code(code, lang)
                return store("\n\n" + rendered + "\n\n", block=True)

            text = _CODE_BLOCK_RE.sub(_convert_code, text)

        if "`" in text:
            text = _INLINE_CODE_RE.sub(
                lambda m: store(m.group(1) if plain else f"`{m.group(1)}`"),
                text,
            )

        if "[" in text or "(i:" in text:
            text = _POSTBG_RE.sub("", text)

            def _convert_edit_note(match: re.Match[str]) -> str:
                inner = expand(convert_fragment(match.group(1).strip())).strip()
                if not inner:
                    return ""
                rendered = inner if plain else f"*{inner}*"
                return store("\n\n" + rendered + "\n\n", block=True)

            text = _EDIT_NOTE_RE.sub(_convert_edit_note, text)

            for _ in range(8):
                def _convert_quote(match: re.Match[str]) -> str:
                    inner = expand(convert_fragment(match.group(1).strip("\n"))).strip("\n")
                    if not inner:
                        return ""
                    return store("\n\n" + _format_blockquote(inner) + "\n\n", block=True)

                text, count = _QUOTE_RE.subn(_convert_quote, text)
                if not count:
                    break

            def _convert_table(match: re.Match[str]) -> str:
                inner = match.group(1)
                rows_raw = _TR_RE.findall(inner)
                parsed_rows: list[list[str]] = []
                for row_raw in rows_raw:
                    cells = _TD_RE.findall(row_raw)
                    if cells:
                        parsed_rows.append(cells)
                if not parsed_rows:
                    cleaned = _TR_TD_TAG_RE.sub(" ", inner).strip("\n")
                    return (
                        store("\n\n" + convert_fragment(cleaned).strip() + "\n\n", block=True)
                        if cleaned.strip()
                        else ""
                    )
                if len(parsed_rows) == 1 and len(parsed_rows[0]) == 1:
                    cell_text = parsed_rows[0][0].strip("\n")
                    return (
                        store("\n\n" + convert_fragment(cell_text).strip() + "\n\n", block=True)
                        if cell_text.strip()
                        else ""
                    )
                col_count = max(len(r) for r in parsed_rows)
                rendered_rows: list[str] = []
                for r_idx, row_cells in enumerate(parsed_rows):
                    padded = list(row_cells) + [""] * (col_count - len(row_cells))
                    if plain:
                        formatted = [
                            " ".join(expand(convert_fragment(c)).split())
                            for c in padded
                        ]
                        rendered_rows.append(" | ".join(formatted))
                    else:
                        formatted = [_format_table_cell(expand(convert_fragment(c))) for c in padded]
                        rendered_rows.append("| " + " | ".join(formatted) + " |")
                        if r_idx == 0:
                            rendered_rows.append("| " + " | ".join("---" for _ in range(col_count)) + " |")
                return store("\n\n" + "\n".join(rendered_rows) + "\n\n", block=True)

            for _ in range(4):
                text, count = _TABLE_RE.subn(_convert_table, text)
                if not count:
                    break

            def _convert_list(match: re.Match[str]) -> str:
                style = (match.group(1) or "").strip()
                inner = match.group(2)
                ordered = style in ("1", "a", "A", "i", "I")
                if "[*]" in inner:
                    parts = inner.split("[*]")
                    prefix = parts[0].strip()
                    raw_items = [item.replace("[/*]", "").strip() for item in parts[1:]]
                else:
                    prefix = ""
                    raw_items = [line.strip() for line in inner.splitlines() if line.strip()]
                lines: list[str] = []
                idx = 1
                for item in raw_items:
                    if not item:
                        continue
                    rendered_item = expand(convert_fragment(item)).strip()
                    if not rendered_item:
                        continue
                    item_lines = rendered_item.split("\n")
                    bullet = f"{idx}." if ordered else "-"
                    indent = " " * (len(bullet) + 1)
                    lines.append(f"{bullet} {item_lines[0]}")
                    for cont in item_lines[1:]:
                        lines.append(f"{indent}{cont}" if cont.strip() else "")
                    idx += 1
                if not lines:
                    return convert_fragment(prefix) if prefix else ""
                block_text = "\n".join(lines)
                if prefix:
                    block_text = expand(convert_fragment(prefix)).strip() + "\n\n" + block_text
                return store("\n\n" + block_text + "\n\n", block=True)

            for _ in range(4):
                text, count = _LIST_RE.subn(_convert_list, text)
                if not count:
                    break

            for pattern in (_ALIGN_RE, _P_RE):
                for _ in range(6):
                    def _unwrap_block(match: re.Match[str]) -> str:
                        inner = match.group(2).strip("\n")
                        if not inner.strip():
                            return ""
                        return store("\n\n" + convert_fragment(inner).strip("\n") + "\n\n", block=True)

                    text, count = pattern.subn(_unwrap_block, text)
                    if not count:
                        break

            for _ in range(6):
                text, count = _INDENT_RE.subn(
                    lambda m: (
                        store("\n\n" + convert_fragment(m.group(1).strip("\n")).strip("\n") + "\n\n", block=True)
                        if m.group(1).strip()
                        else ""
                    ),
                    text,
                )
                if not count:
                    break

            text = _HR_BB_RE.sub(lambda _: store("\n\n---\n\n", block=True), text)

            def _convert_attach_tag(match: re.Match[str]) -> str:
                aid = int(match.group(1))
                if attachment_resolver is not None:
                    return store(str(attachment_resolver(aid, match.group(0)) or "").replace("\x00", ""))
                return store(f"[附件 #{aid}]")

            def _convert_attach_md(match: re.Match[str]) -> str:
                aid = int(match.group(2))
                if attachment_resolver is not None:
                    return store(str(attachment_resolver(aid, match.group(0)) or "").replace("\x00", ""))
                return store(f"[附件 #{aid}]")

            text = _ATTACH_TAG_RE.sub(_convert_attach_tag, text)
            text = _ATTACH_MD_RE.sub(_convert_attach_md, text)

            def _convert_url_attr(match: re.Match[str]) -> str:
                href = _resolve_external_http_url(match.group(1))
                label = expand(convert_fragment(match.group(2))).strip()
                if not href:
                    # Relative Discuz redirect links (e.g. forum.php?mod=redirect&goto=findpost...)
                    return store(label) if label else ""
                if plain:
                    if not label or label == href:
                        return store(href)
                    return store(f"{label} ({href})")
                eff_label = label or href
                return store(f"[{_escape_md_label(eff_label)}]({href})")

            def _convert_url_plain(match: re.Match[str]) -> str:
                href = _resolve_external_http_url(match.group(1))
                if not href:
                    return store(_unescape_prose(match.group(1).strip()))
                return store(href if plain else f"<{href}>")

            def _convert_email(match: re.Match[str]) -> str:
                addr = html.unescape(match.group(1).strip()).replace("\x00", "").strip("\"'")
                clean_addr = addr[7:] if addr.lower().startswith("mailto:") else addr
                if not _EMAIL_ADDR_RE.fullmatch(clean_addr):
                    return match.group(0)
                label_raw = match.group(2) if match.lastindex and match.lastindex >= 2 else clean_addr
                label = expand(convert_fragment(label_raw)).strip() or clean_addr
                if plain:
                    return store(clean_addr if label == clean_addr else f"{label} ({clean_addr})")
                return store(f"[{_escape_md_label(label)}](mailto:{clean_addr})")

            text = _BB_URL_ATTR_RE.sub(_convert_url_attr, text)
            text = _BB_URL_PLAIN_RE.sub(_convert_url_plain, text)
            text = _BB_EMAIL_ATTR_RE.sub(_convert_email, text)
            text = _BB_EMAIL_PLAIN_RE.sub(_convert_email, text)

            for pattern, open_md, close_md in _INLINE_BB_PATTERNS:
                for _ in range(6):
                    def _wrap_inline(
                        match: re.Match[str],
                        op: str = open_md,
                        cl: str = close_md,
                    ) -> str:
                        inner = convert_fragment(match.group(1)).strip()
                        if not inner:
                            return ""
                        if plain:
                            return store(inner)
                        return store(f"{op}{inner}{cl}")

                    text, count = pattern.subn(_wrap_inline, text)
                    if not count:
                        break

            def _convert_bb_img(match: re.Match[str]) -> str:
                src = _resolve_external_http_url(match.group(1))
                if not src:
                    return ""
                return store(f"[图片: {src}]" if plain else f"[外部图片]({src})")

            text = _BB_IMG_RE.sub(_convert_bb_img, text)

            text = _UNMATCHED_BLOCK_CLOSE_RE.sub("\n", text)
            text = _UNMATCHED_BB_TAG_RE.sub("", text)

        return _unescape_prose(text)

    converted = expand(convert_fragment(root_text))
    cleaned_lines = [line.rstrip() for line in converted.split("\n")]
    normalized = _EXCESS_BLANK_LINES_RE.sub("\n\n", "\n".join(cleaned_lines))
    return normalized.strip()


def bbcode_to_markdown(
    content: Any,
    *,
    attachment_resolver: Callable[[int, str], str] | None = None,
) -> str:
    """Convert Discuz BBCode (and mixed Markdown) post content into clean Markdown."""
    return _convert_bbcode(content, plain=False, attachment_resolver=attachment_resolver)


def bbcode_to_plain(
    content: Any,
    *,
    attachment_resolver: Callable[[int, str], str] | None = None,
) -> str:
    """Convert Discuz BBCode post content into clean, readable plain text."""
    return _convert_bbcode(content, plain=True, attachment_resolver=attachment_resolver)
