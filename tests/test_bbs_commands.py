"""Unit tests for pure-REST `fu bbs` commands."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from fuckuestc_cli.errors import ExitCode
from fuckuestc_cli.http_client import set_test_sleep, set_test_transport
from fuckuestc_cli.main import app

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated_cli_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_dir = tmp_path / "fuckuestc-cfg"
    monkeypatch.setenv("FUCKUESTC_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("FUCKUESTC_TOKEN", "fuk_bbs_unit_token")
    monkeypatch.setenv("FUCKUESTC_BBS_URL", "https://bbs.fuckuestc.com")
    monkeypatch.setenv("FUCKUESTC_WIKI_URL", "https://fuckuestc.com")
    monkeypatch.setenv("FUCKUESTC_ACCOUNT_URL", "https://account.fuckuestc.com")
    set_test_sleep(lambda _s: None)
    yield cfg_dir
    set_test_transport(None)
    set_test_sleep(None)


def _install_mock(handler) -> list[httpx.Request]:
    seen: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    set_test_transport(httpx.MockTransport(_wrapped))
    return seen


def test_bbs_health_and_discovery_routes() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/mcp/health":
            assert "authorization" not in req.headers
            return httpx.Response(200, json={"status": "ok", "server": "bbs-archive-search"})
        if req.url.path == "/api/latest":
            assert req.headers["authorization"] == "Bearer fuk_bbs_unit_token"
            assert req.url.params["page"] == "2"
            assert req.url.params["limit"] == "15"
            assert req.url.params["forum_id"] == "70"
            assert req.url.params["sort"] == "created"
            assert req.url.params["filter_ads"] == "1"
            return httpx.Response(
                200,
                json=[
                    {
                        "thread_id": 1001,
                        "forum_id": 70,
                        "forum_name": "程序员之家",
                        "subject": "Rust vs Python",
                        "author": "alice",
                        "reply_count": 12,
                        "latest_post_at": 1700000100,
                    }
                ],
            )
        if req.url.path == "/api/hot":
            assert req.url.params["window"] == "7d"
            return httpx.Response(
                200,
                json=[
                    {
                        "thread_id": 2002,
                        "forum_name": "水手之家",
                        "subject": "本周热帖",
                        "author": "bob",
                        "reply_count": 88,
                        "latest_post_at": 1700000200,
                    }
                ],
            )
        if req.url.path == "/api/forums":
            assert req.url.params["limit"] == "50"
            assert req.url.params["offset"] == "10"
            return httpx.Response(
                200,
                json={
                    "limit": 50,
                    "offset": 10,
                    "has_more": False,
                    "counts_complete": True,
                    "forums": [
                        {
                            "forum_id": 25,
                            "forum_name": "水手之家",
                            "thread_count": 1200,
                            "reply_count": 34000,
                            "latest_post_at": 1700000300,
                        }
                    ],
                },
            )
        if req.url.path == "/api/forums/25/threads":
            assert req.url.params["sort"] == "hot"
            assert req.url.params["limit"] == "10"
            return httpx.Response(
                200,
                json={
                    "scope": "forum",
                    "forum_id": 25,
                    "sort": "hot",
                    "limit": 10,
                    "offset": 0,
                    "has_more": False,
                    "threads": [
                        {
                            "thread_id": 3003,
                            "forum_id": 25,
                            "forum_name": "水手之家",
                            "subject": "置顶指南",
                            "author": "carol",
                            "reply_count": 40,
                            "latest_post_at": 1700000400,
                        }
                    ],
                },
            )
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    res_health = runner.invoke(app, ["bbs", "health", "--json"])
    assert res_health.exit_code == 0, res_health.output
    assert json.loads(res_health.stdout)["status"] == "ok"

    res_latest = runner.invoke(
        app,
        ["bbs", "latest", "--page", "2", "--limit", "15", "--forum-id", "70", "--sort", "created", "--filter-ads", "--json"],
    )
    assert res_latest.exit_code == 0, res_latest.output
    assert json.loads(res_latest.stdout)[0]["thread_id"] == 1001

    res_hot = runner.invoke(app, ["bbs", "hot", "--window", "7d", "--json"])
    assert res_hot.exit_code == 0, res_hot.output
    assert json.loads(res_hot.stdout)[0]["thread_id"] == 2002

    res_forums = runner.invoke(app, ["bbs", "forums", "--limit", "50", "--offset", "10", "--json"])
    assert res_forums.exit_code == 0, res_forums.output
    assert json.loads(res_forums.stdout)["forums"][0]["forum_id"] == 25

    res_fthreads = runner.invoke(app, ["bbs", "forum", "threads", "25", "--sort", "hot", "--limit", "10", "--json"])
    assert res_fthreads.exit_code == 0, res_fthreads.output
    assert json.loads(res_fthreads.stdout)["threads"][0]["thread_id"] == 3003


def test_bbs_search_filters_and_all_pagination() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/search"
        assert req.url.params["q"] == "保研"
        assert req.url.params["scope"] == "title"
        assert req.url.params["author"] == "alice"
        assert req.url.params["author_id"] == "42"
        assert req.url.params["forum_id"] == "199"
        assert req.url.params["thread_id"] == "9000"
        assert req.url.params["after"] == "2024-01-01"
        assert req.url.params["before"] == "2024-12-31"
        assert req.url.params["has_images"] == "1"
        assert req.url.params["has_attachments"] == "1"
        assert req.url.params["sort"] == "relevance"

        offset = int(req.url.params["offset"])
        if offset == 0:
            return httpx.Response(
                200,
                json={
                    "query": "保研",
                    "timed_out": False,
                    "partial": False,
                    "has_more": True,
                    "results": [
                        {"thread_id": 9000, "sequence_no": 1, "subject": "保研经验 A", "author": "alice"},
                        {"thread_id": 9000, "sequence_no": 2, "subject": "保研经验 B", "author": "alice"},
                    ],
                },
            )
        assert offset == 2
        return httpx.Response(
            200,
            json={
                "query": "保研",
                "timed_out": False,
                "partial": False,
                "has_more": False,
                "results": [
                    {"thread_id": 9000, "sequence_no": 3, "subject": "保研经验 C", "author": "alice"},
                ],
            },
        )

    seen = _install_mock(handler)
    res = runner.invoke(
        app,
        [
            "bbs",
            "search",
            "保研",
            "--scope",
            "title",
            "--author",
            "alice",
            "--author-id",
            "42",
            "--forum-id",
            "199",
            "--thread-id",
            "9000",
            "--after",
            "2024-01-01",
            "--before",
            "2024-12-31",
            "--has-images",
            "--has-attachments",
            "--sort",
            "relevance",
            "--limit",
            "2",
            "--all",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    assert len(seen) == 2
    payload = json.loads(res.stdout)
    assert payload["has_more"] is False
    assert [r["sequence_no"] for r in payload["results"]] == [1, 2, 3]


@pytest.mark.parametrize(
    "incomplete_flags",
    [
        {"timed_out": True, "partial": False, "warning": "FTS deadline exceeded"},
        {"timed_out": False, "partial": True},
    ],
)
def test_bbs_search_incomplete_raises_exit_code_8(incomplete_flags: dict[str, Any]) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/search"
        return httpx.Response(
            200,
            json={
                "query": "高频词",
                "results": [],
                "has_more": False,
                **incomplete_flags,
            },
        )

    _install_mock(handler)
    res = runner.invoke(app, ["bbs", "search", "高频词", "--json"])
    assert res.exit_code == ExitCode.INCOMPLETE
    assert res.exit_code == 8


def test_bbs_search_requires_query_or_filter() -> None:
    res = runner.invoke(app, ["bbs", "search"])
    assert res.exit_code == ExitCode.USAGE


def test_bbs_thread_read_default_full_excerpt_compat_and_multipage_stitch(
    capsys: pytest.CaptureFixture[str],
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/threads/5555"
        if req.url.params.get("full") != "1":
            assert "full" not in req.url.params
            p_num = int(req.url.params["page"])
            p_size = int(req.url.params["page_size"])
            return httpx.Response(
                200,
                json={
                    "thread": {"thread_id": 5555, "subject": "整帖测试", "author": "op"},
                    "page": p_num,
                    "page_size": p_size,
                    "has_more": False,
                    "posts": [{"sequence_no": 1, "author": "op", "content": "摘要一楼", "content_truncated": False}],
                },
            )

        offset = int(req.url.params["offset"])
        limit_val = int(req.url.params["limit"])
        max_chars_val = int(req.url.params["max_chars"])
        thread_meta = {"thread_id": 5555, "subject": "整帖测试", "author": "op", "forum_name": "程序员之家"}

        # Default bare `fu bbs thread read 5555` sends full=1&offset=0&limit=100&max_chars=80000
        if limit_val == 100 and max_chars_val == 80000:
            assert offset == 0
            return httpx.Response(
                200,
                json={
                    "thread": thread_meta,
                    "offset": 0,
                    "limit": 100,
                    "max_characters": 80000,
                    "post_count": 5,
                    "returned_post_count": 2,
                    "returned_characters": 10,
                    "complete": False,
                    "has_more": True,
                    "next_offset": 2,
                    "truncated_by": ["max_characters"],
                    "posts": [
                        {"sequence_no": 1, "source_post_id": "p1", "author": "op", "content": "默认完整一楼"},
                        {"sequence_no": 2, "source_post_id": "p2", "author": "u2", "content": "默认完整二楼"},
                    ],
                },
            )

        assert limit_val == 2
        assert max_chars_val == 5000
        if offset == 0:
            return httpx.Response(
                200,
                json={
                    "thread": thread_meta,
                    "offset": 0,
                    "limit": 2,
                    "max_characters": 5000,
                    "post_count": 5,
                    "returned_post_count": 2,
                    "returned_characters": 10,
                    "complete": False,
                    "has_more": True,
                    "next_offset": 2,
                    "truncated_by": ["limit"],
                    "posts": [
                        {"sequence_no": 1, "source_post_id": "p1", "author": "op", "content": "1楼完整"},
                        {"sequence_no": 2, "source_post_id": "p2", "author": "u2", "content": "2楼完整"},
                    ],
                },
            )
        if offset == 2:
            return httpx.Response(
                200,
                json={
                    "thread": thread_meta,
                    "offset": 2,
                    "limit": 2,
                    "max_characters": 5000,
                    "post_count": 5,
                    "returned_post_count": 2,
                    "returned_characters": 10,
                    "complete": False,
                    "has_more": True,
                    "next_offset": 4,
                    "truncated_by": ["max_characters"],
                    "posts": [
                        {"sequence_no": 3, "source_post_id": "p3", "author": "u3", "content": "3楼超长"},
                        {"sequence_no": 4, "source_post_id": "p4", "author": "u4", "content": "4楼完整"},
                    ],
                },
            )
        assert offset == 4
        return httpx.Response(
            200,
            json={
                "thread": thread_meta,
                "offset": 4,
                "limit": 2,
                "max_characters": 5000,
                "post_count": 5,
                "returned_post_count": 1,
                "returned_characters": 4,
                "complete": True,
                "has_more": False,
                "next_offset": None,
                "truncated_by": [],
                "posts": [
                    {"sequence_no": 5, "source_post_id": "p5", "author": "u5", "content": "5楼收尾"},
                ],
            },
        )

    seen = _install_mock(handler)

    # 1. Bare `fu bbs thread read 5555 --json` -> defaults to ?full=1&offset=0 (no stderr hint in --json)
    res_bare = runner.invoke(app, ["bbs", "thread", "read", "5555", "--json"])
    assert res_bare.exit_code == 0, res_bare.output
    assert seen[-1].url.params.get("full") == "1"
    assert seen[-1].url.params.get("offset") == "0"
    assert json.loads(res_bare.stdout)["posts"][0]["content"] == "默认完整一楼"

    # 2. Table mode with has_more=True emits helpful pagination hint to stderr
    capsys.readouterr()
    res_table_hint = runner.invoke(app, ["-f", "table", "bbs", "thread", "read", "5555"])
    assert res_table_hint.exit_code == 0, res_table_hint.output
    combined_err = (getattr(res_table_hint, "stderr", "") or res_table_hint.output) + capsys.readouterr().err
    assert "--all" in combined_err and "--offset 2" in combined_err

    # 3. `--page 1 --page-size 10` and `--excerpt` still request excerpt mode
    res_excerpt = runner.invoke(app, ["bbs", "thread", "read", "5555", "--page", "1", "--page-size", "10", "--json"])
    assert res_excerpt.exit_code == 0, res_excerpt.output
    assert "full" not in seen[-1].url.params
    assert seen[-1].url.params["page"] == "1"
    assert seen[-1].url.params["page_size"] == "10"
    assert json.loads(res_excerpt.stdout)["posts"][0]["content"] == "摘要一楼"

    res_excerpt_flag = runner.invoke(app, ["bbs", "thread", "read", "5555", "--excerpt", "--json"])
    assert res_excerpt_flag.exit_code == 0, res_excerpt_flag.output
    assert "full" not in seen[-1].url.params
    assert seen[-1].url.params["page"] == "1"
    assert seen[-1].url.params["page_size"] == "20"

    # 4. Conflicting `--excerpt --full` -> ExitCode.USAGE (2)
    res_conflict = runner.invoke(app, ["bbs", "thread", "read", "5555", "--excerpt", "--full"])
    assert res_conflict.exit_code == ExitCode.USAGE

    # 5. `--full --all` multi-page stitch
    before_count = len(seen)
    res_full = runner.invoke(
        app,
        ["bbs", "thread", "read", "5555", "--full", "--limit", "2", "--max-chars", "5000", "--all", "--json"],
    )
    assert res_full.exit_code == 0, res_full.output
    assert len(seen) - before_count == 3
    stitched = json.loads(res_full.stdout)
    assert stitched["complete"] is True
    assert stitched["has_more"] is False
    assert stitched["next_offset"] is None
    assert stitched["returned_post_count"] == 5
    assert [p["sequence_no"] for p in stitched["posts"]] == [1, 2, 3, 4, 5]
    assert [p["content"] for p in stitched["posts"]] == ["1楼完整", "2楼完整", "3楼超长", "4楼完整", "5楼收尾"]


def test_bbs_attachment_and_media_redirect_download_strips_auth_header(tmp_path: Path) -> None:
    png_bytes = b"\x89PNG\r\n\x1a\nfake-attachment-payload"
    gif_bytes = b"GIF89afake-emoji"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "bbs.fuckuestc.com":
            # Internal BBS host MUST receive the Bearer token
            assert req.headers.get("authorization") == "Bearer fuk_bbs_unit_token"
            if req.url.path == "/api/attachment/77":
                return httpx.Response(200, json={"attachment_id": 77, "url": "https://s3.ews.example.com/att/77.png"})
            if req.url.path == "/attachment-preview/77":
                # Same-origin fallback hop first
                return httpx.Response(302, headers={"Location": "/attachment/77"})
            if req.url.path == "/attachment/77":
                # Cross-origin presigned S3 redirect
                return httpx.Response(
                    302,
                    headers={"Location": "https://s3.ews.example.com/bucket/77.png?X-Amz-Signature=deadbeef"},
                )
            if req.url.path == "/api/media/emoji/a-12":
                return httpx.Response(200, json={"url": "https://cdn.ews.example.com/emoji/a-12.gif"})
            if req.url.path == "/emoji/a-12":
                return httpx.Response(
                    302,
                    headers={"Location": "https://cdn.ews.example.com/emoji/a-12.gif?sig=123"},
                )
        if req.url.host in ("s3.ews.example.com", "cdn.ews.example.com"):
            # External S3/CDN host MUST NOT receive internal Bearer or Cookie headers!
            assert "authorization" not in req.headers
            assert "cookie" not in req.headers
            if req.url.path == "/bucket/77.png":
                return httpx.Response(200, content=png_bytes, headers={"Content-Type": "image/png"})
            if req.url.path == "/emoji/a-12.gif":
                return httpx.Response(200, content=gif_bytes, headers={"Content-Type": "image/gif"})
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    seen = _install_mock(handler)

    res_info = runner.invoke(app, ["bbs", "attachment", "info", "77", "--json"])
    assert res_info.exit_code == 0, res_info.output
    assert json.loads(res_info.stdout)["attachment_id"] == 77

    att_out = tmp_path / "downloads" / "att77.png"
    res_dl = runner.invoke(
        app,
        ["bbs", "attachment", "download", "77", "-o", str(att_out), "--preview", "--json"],
    )
    assert res_dl.exit_code == 0, res_dl.output
    assert att_out.read_bytes() == png_bytes
    dl_payload = json.loads(res_dl.stdout)
    assert dl_payload["bytes"] == len(png_bytes)
    assert dl_payload["preview"] is True

    res_murl = runner.invoke(app, ["bbs", "media", "url", "emoji", "a-12", "--json"])
    assert res_murl.exit_code == 0, res_murl.output
    assert "a-12.gif" in json.loads(res_murl.stdout)["url"]

    emoji_out = tmp_path / "downloads" / "a-12.gif"
    res_mdl = runner.invoke(app, ["bbs", "media", "download", "emoji", "a-12", "-o", str(emoji_out), "--json"])
    assert res_mdl.exit_code == 0, res_mdl.output
    assert emoji_out.read_bytes() == gif_bytes
    assert any(r.url.host == "s3.ews.example.com" for r in seen)
    assert any(r.url.host == "cdn.ews.example.com" for r in seen)


def test_bbs_bookmarks_and_read_progress_lifecycle(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/bookmarks/export":
            fmt = req.url.params.get("format")
            if fmt == "markdown":
                return httpx.Response(200, text="# 清水河畔归档收藏\n\n1. [测试帖](/thread/101)\n")
            return httpx.Response(
                200,
                json={
                    "exported_at": "2026-12-11T00:00:00Z",
                    "total": 1,
                    "bookmarks": [
                        {
                            "thread_id": 101,
                            "source_post_id": "",
                            "type": "thread",
                            "title": "测试帖",
                            "author": "alice",
                            "pinned": True,
                            "tags": ["精华"],
                            "note": "好帖",
                        }
                    ],
                },
            )
        if req.method == "GET" and req.url.path == "/api/bookmarks/state":
            assert req.url.params["thread_ids"] == "101,102"
            return httpx.Response(200, json={"csrf": "tok", "bookmarks": [{"thread_id": 101, "source_post_id": ""}]})
        if req.method == "POST" and req.url.path == "/api/bookmarks/toggle":
            body = json.loads(req.content)
            assert body == {"thread_id": 101, "source_post_id": "p9"}
            return httpx.Response(200, json={"ok": True, "bookmarked": True, **body})
        if req.method == "POST" and req.url.path == "/api/bookmarks/meta":
            body = json.loads(req.content)
            assert body == {
                "thread_id": 101,
                "source_post_id": "",
                "note": "收藏备注",
                "pinned": True,
                "tags": ["历史", "精华"],
            }
            return httpx.Response(200, json={"ok": True, **body})
        if req.method == "POST" and req.url.path == "/api/bookmarks/remove":
            body = json.loads(req.content)
            return httpx.Response(
                200,
                json={
                    "ok": True,
                    "removed": True,
                    "thread_id": body["thread_id"],
                    "source_post_id": body["source_post_id"],
                    "bookmark": {
                        "thread_id": body["thread_id"],
                        "source_post_id": body["source_post_id"],
                        "note": "原备注",
                        "pinned": True,
                        "tags": ["精华"],
                        "created_at": 1700000000,
                        "updated_at": 1700000050,
                    },
                },
            )
        if req.method == "POST" and req.url.path == "/api/bookmarks/restore":
            body = json.loads(req.content)
            assert body["thread_id"] == 101
            assert body["note"] == "原备注"
            assert body["pinned"] is True
            assert body["tags"] == ["精华"]
            return httpx.Response(200, json={"ok": True, "restored": True, **body})
        if req.method == "POST" and req.url.path == "/api/bookmarks/bulk":
            body = json.loads(req.content)
            assert body == {
                "action": "add_tags",
                "items": [
                    {"thread_id": 101, "source_post_id": ""},
                    {"thread_id": 102, "source_post_id": "p5"},
                ],
                "tags": ["必看"],
            }
            return httpx.Response(200, json={"ok": True, "updated": 2})
        if req.method == "POST" and req.url.path == "/api/bookmarks/tags":
            body = json.loads(req.content)
            return httpx.Response(200, json={"ok": True, "action": body["action"], "tags": []})
        if req.method == "GET" and req.url.path == "/api/read-progress/state":
            assert req.url.params["scope"] == "forum:25"
            return httpx.Response(200, json={"scope": "forum:25", "dismissed_before_ts": 0, "progress": {}})
        if req.method == "POST" and req.url.path == "/api/read-progress/sync":
            body = json.loads(req.content)
            assert len(body["entries"]) == 1
            assert body["entries"][0]["thread_id"] == 101
            assert body["entries"][0]["last_floor"] == 30
            assert body["entries"][0]["last_page"] == 2
            assert body["entries"][0]["total_posts"] == 35
            return httpx.Response(200, json={"ok": True, "accepted": 1})
        if req.method == "POST" and req.url.path == "/api/read-progress/dismiss":
            body = json.loads(req.content)
            assert body == {"scope": "all", "undo": True, "before_ts": 1700000000}
            return httpx.Response(200, json={"ok": True, "dismissed_before_ts": 1700000000})
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    assert runner.invoke(app, ["bbs", "bookmark", "list", "--pinned", "--tag", "精华", "--json"]).exit_code == 0

    md_export = tmp_path / "bookmarks.md"
    res_exp = runner.invoke(app, ["bbs", "bookmark", "export", "--format", "markdown", "-o", str(md_export), "--json"])
    assert res_exp.exit_code == 0, res_exp.output
    assert "清水河畔归档收藏" in md_export.read_text(encoding="utf-8")

    assert runner.invoke(app, ["bbs", "bookmark", "state", "--thread-ids", "101,102", "--json"]).exit_code == 0
    assert runner.invoke(app, ["bbs", "bookmark", "toggle", "101", "--post-id", "p9", "--json"]).exit_code == 0
    assert (
        runner.invoke(
            app,
            ["bbs", "bookmark", "meta", "101", "--note", "收藏备注", "--pin", "--tags", "历史,精华", "--json"],
        ).exit_code
        == 0
    )

    res_rm = runner.invoke(app, ["bbs", "bookmark", "rm", "101", "--json"])
    assert res_rm.exit_code == 0, res_rm.output
    snap_file = tmp_path / "rm_snap.json"
    snap_file.write_text(res_rm.stdout, encoding="utf-8")

    res_restore = runner.invoke(app, ["bbs", "bookmark", "restore", "--file", str(snap_file), "--json"])
    assert res_restore.exit_code == 0, res_restore.output
    assert json.loads(res_restore.stdout)["restored"] is True

    assert (
        runner.invoke(
            app,
            ["bbs", "bookmark", "bulk", "add_tags", "--items", "101,102:p5", "--tags", "必看", "--json"],
        ).exit_code
        == 0
    )
    assert runner.invoke(app, ["bbs", "bookmark", "tag", "rename", "精华", "典藏", "--json"]).exit_code == 0
    assert runner.invoke(app, ["bbs", "bookmark", "tag", "rm", "典藏", "--json"]).exit_code == 0

    assert runner.invoke(app, ["bbs", "progress", "state", "--scope", "forum:25", "--json"]).exit_code == 0
    assert (
        runner.invoke(
            app,
            [
                "bbs",
                "progress",
                "sync",
                "--thread-id",
                "101",
                "--last-floor",
                "30",
                "--last-page",
                "2",
                "--total-posts",
                "35",
                "--json",
            ],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            app,
            ["bbs", "progress", "dismiss", "--scope", "all", "--before-ts", "1700000000", "--undo", "--json"],
        ).exit_code
        == 0
    )


def test_bbs_insufficient_scope_maps_to_exit_code_4() -> None:
    def handler(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            json={
                "error": "INSUFFICIENT_SCOPE",
                "required_scope": "write",
                "message": "Write scope required for bookmark modifications",
            },
        )

    _install_mock(handler)
    res = runner.invoke(app, ["bbs", "bookmark", "toggle", "101", "--json"])
    assert res.exit_code == ExitCode.PERMISSION
    assert res.exit_code == 4


def test_bbs_forums_timeout_and_thread_stall_and_markdown_table_formats() -> None:
    # 1. forums timed_out=True -> ExitCode.INCOMPLETE (8)
    _install_mock(
        lambda _r: httpx.Response(200, json={"forums": [], "timed_out": True, "partial": True})
    )
    res_to = runner.invoke(app, ["bbs", "forums", "--json"])
    assert res_to.exit_code == ExitCode.INCOMPLETE

    # 2. thread read --full --all stalled pagination -> ExitCode.INCOMPLETE (8)
    _install_mock(
        lambda _r: httpx.Response(
            200,
            json={
                "thread": {"thread_id": 10, "subject": "Stalled"},
                "offset": 0,
                "complete": False,
                "has_more": True,
                "next_offset": 0,
                "posts": [{"sequence_no": 1, "author": "a", "content": "x"}],
            },
        )
    )
    res_stall = runner.invoke(app, ["bbs", "thread", "read", "10", "--full", "--all", "--json"])
    assert res_stall.exit_code == ExitCode.INCOMPLETE

    # 3. Markdown and JSONL output rendering on thread read
    _install_mock(
        lambda _r: httpx.Response(
            200,
            json={
                "thread": {"thread_id": 12, "subject": "河畔往事", "forum_name": "水手之家", "author": "op"},
                "page": 1,
                "page_size": 20,
                "has_more": False,
                "posts": [
                    {"sequence_no": 1, "author": "op", "posted_at": 1700000000, "content": "第一层正文"},
                    {"sequence_no": 2, "author": "u2", "posted_at": 1700000010, "content": "第二层回复"},
                ],
            },
        )
    )
    res_md = runner.invoke(app, ["-f", "markdown", "bbs", "thread", "read", "12"])
    assert res_md.exit_code == 0, res_md.output
    assert "# 河畔往事" in res_md.stdout
    assert "第一层正文" in res_md.stdout

    res_jsonl = runner.invoke(app, ["-f", "jsonl", "bbs", "thread", "read", "12"])
    assert res_jsonl.exit_code == 0, res_jsonl.output
    lines = [json.loads(line) for line in res_jsonl.stdout.strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["sequence_no"] == 1


def test_bbs_search_group_by_thread_exclude_forum_hot_sort_clean_and_help() -> None:
    # 1. --help documents query syntax and --sort relevance tip
    res_help = runner.invoke(app, ["bbs", "search", "--help"])
    assert res_help.exit_code == 0
    for needle in ("AND", "OR", "-word", "in:title", "forum:", "--sort relevance", "--group-by", "--exclude-forum-id"):
        assert needle in res_help.stdout

    # 2. Validation errors
    assert runner.invoke(app, ["bbs", "search", "南星", "--per-thread", "2"]).exit_code == ExitCode.USAGE
    assert (
        runner.invoke(app, ["bbs", "search", "南星", "--forum-id", "61", "--exclude-forum-id", "61"]).exit_code
        == ExitCode.USAGE
    )
    assert runner.invoke(app, ["bbs", "search", "南星", "--clean", "--raw"]).exit_code == ExitCode.USAGE

    # 3. --group-by thread + --exclude-forum-id + --sort hot + --clean
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/search"
        if req.url.params.get("sort") == "relevance":
            # Server-side relevance already collapses by thread; verify no 4x overfetch!
            assert req.url.params["limit"] == "5"
            return httpx.Response(
                200,
                json={
                    "query": "李乐民",
                    "has_more": False,
                    "results": [
                        {
                            "thread_id": 1906725,
                            "sequence_no": 1,
                            "subject": "原来李乐民院士1980年代都在发trans了",
                            "author": "op",
                            "forum_id": 25,
                            "forum_name": "水手之家",
                            "posted_at": 1608607942,
                            "excerpt": "李乐民院士事迹",
                            "match_count": 9,
                            "title_matched": True,
                        }
                    ],
                },
            )

        assert req.url.params["sort"] == "hot"
        return httpx.Response(
            200,
            json={
                "query": "李乐民",
                "has_more": False,
                "results": [
                    # Water reply from hot thread 1906725 (appears first chronologically, no keyword in body)
                    {
                        "thread_id": 1906725,
                        "sequence_no": 8,
                        "subject": "原来李乐民院士1980年代都在发trans了",
                        "author": "water1",
                        "forum_id": 25,
                        "forum_name": "水手之家",
                        "posted_at": 1608609000,
                        "excerpt": "[quote][size=2][url=forum.php?pid=1][color=#999]op[/color][/url][/size]\r\n原帖[/quote]\r\n致敬",
                        "title_matched": True,
                    },
                    # Excluded noisy forum 61
                    {
                        "thread_id": 88888,
                        "sequence_no": 1,
                        "subject": "转课帖",
                        "author": "seller",
                        "forum_id": 61,
                        "forum_name": "二手专区",
                        "posted_at": 1608608500,
                        "excerpt": "二手转卖",
                        "title_matched": False,
                    },
                    # Substantive body hit in thread 1906725
                    {
                        "thread_id": 1906725,
                        "sequence_no": 3,
                        "subject": "原来李乐民院士1980年代都在发trans了",
                        "author": "student",
                        "forum_id": 25,
                        "forum_name": "水手之家",
                        "posted_at": 1608608200,
                        "excerpt": "李乐民老师当年讲通信原理非常清楚&nbsp;佩服",
                        "title_matched": True,
                    },
                    # OP #1 of thread 1906725
                    {
                        "thread_id": 1906725,
                        "sequence_no": 1,
                        "subject": "原来李乐民院士1980年代都在发trans了",
                        "author": "op",
                        "forum_id": 25,
                        "forum_name": "水手之家",
                        "posted_at": 1608607942,
                        "excerpt": "翻论文发现李乐民院士1980年代就发IEEE Trans了",
                        "title_matched": True,
                    },
                    # Second unique thread
                    {
                        "thread_id": 2000001,
                        "sequence_no": 2,
                        "subject": "通信学院老教授回忆",
                        "author": "alumni",
                        "forum_id": 25,
                        "forum_name": "水手之家",
                        "posted_at": 1608607000,
                        "excerpt": "提到李乐民院士和早期科研",
                        "title_matched": False,
                    },
                ],
            },
        )

    _install_mock(handler)

    res = runner.invoke(
        app,
        [
            "bbs",
            "search",
            "李乐民",
            "--sort",
            "hot",
            "--group-by",
            "thread",
            "--exclude-forum-id",
            "61,55",
            "--clean",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["grouped_by"] == "thread"
    assert data["unique_threads"] == 2
    assert data["excluded_forum_ids"] == [61, 55]
    assert data["filtered_out_count"] == 1
    assert data["total"] == 2
    assert [r["thread_id"] for r in data["results"]] == [1906725, 2000001]
    # Preferred #1 OP (body match + title_matched OP) over water reply #8!
    assert data["results"][0]["sequence_no"] == 1
    assert data["results"][0]["thread_hit_count"] == 3
    assert data["results"][0]["posted_at_iso"] == "2020-12-22T11:32:22+08:00"

    # `--per-thread 2` keeps top 2 substantive hits (#1 OP and #3 body match) instead of water reply #8
    res2 = runner.invoke(
        app,
        [
            "bbs",
            "search",
            "李乐民",
            "--sort",
            "hot",
            "--group-by",
            "thread",
            "--per-thread",
            "2",
            "--exclude-forum-id",
            "61",
            "--clean",
            "--json",
        ],
    )
    assert res2.exit_code == 0, res2.output
    data2 = json.loads(res2.stdout)
    t1_seqs = [r["sequence_no"] for r in data2["results"] if r["thread_id"] == 1906725]
    assert t1_seqs == [1, 3]
    assert "&nbsp;" not in data2["results"][1]["excerpt"]

    # `--sort relevance --group-by thread` uses exact limit without 4x overfetch
    res_rel = runner.invoke(
        app,
        ["bbs", "search", "李乐民", "--sort", "relevance", "--group-by", "thread", "--limit", "5", "--json"],
    )
    assert res_rel.exit_code == 0, res_rel.output
    rel_data = json.loads(res_rel.stdout)
    assert rel_data["results"][0]["thread_hit_count"] == 9

    # Markdown output cleans BBCode and formats timestamp
    res_md = runner.invoke(
        app,
        ["bbs", "search", "李乐民", "--sort", "hot", "--exclude-forum-id", "61", "-f", "markdown"],
    )
    assert res_md.exit_code == 0, res_md.output
    assert "2020-12-22 11:32" in res_md.stdout
    assert "[quote]" not in res_md.stdout
    assert "forum.php?" not in res_md.stdout


def test_bbs_thread_read_bbcode_cleaning_stderr_separation_and_attachments() -> None:
    raw_bbcode = (
        "[quote][size=2][url=forum.php?mod=redirect&goto=findpost&pid=11][color=#999]op 发表于 2020-12-22 11:32[/color][/url][/size]\r\n"
        "原话&nbsp;内容[/quote]\r\n新回复 [attach]2379966[/attach] ![](i:2677669)"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/threads/1832721":
            return httpx.Response(
                200,
                json={
                    "thread": {
                        "thread_id": 1832721,
                        "subject": "测试老帖",
                        "forum_name": "水手之家",
                        "author": "op",
                        "created_at": 1608607942,
                    },
                    "page": 1,
                    "page_size": 20,
                    "has_more": True,
                    "complete": False,
                    "next_offset": 2,
                    "posts": [
                        {
                            "source_post_id": "p1",
                            "sequence_no": 1,
                            "author": "op",
                            "posted_at": 1608607942,
                            "content": "主楼正文 ![](i:2677669)",
                        },
                        {
                            "source_post_id": "p2",
                            "sequence_no": 2,
                            "author": "helaso",
                            "posted_at": 1608608000,
                            "content": raw_bbcode,
                        },
                    ],
                },
            )
        if req.url.path == "/api/thread/1832721/media":
            return httpx.Response(
                200,
                json={
                    "thread_id": 1832721,
                    "total_images": 1,
                    "has_more": False,
                    "next_cursor": None,
                    "items": [
                        {
                            "attachment_id": 2677669,
                            "alt": "poster.png",
                            "orig_url": "https://cdn.example.com/poster.png",
                            "preview_url": "https://cdn.example.com/poster-sm.webp",
                            "orig_label": "1.2 MiB",
                            "source_post_id": "p1",
                            "sequence_no": 1,
                            "author": "op",
                        }
                    ],
                },
            )
        if req.url.path == "/api/attachment/2379966":
            return httpx.Response(
                200,
                json={
                    "attachment_id": 2379966,
                    "filename": "report.pdf",
                    "content_type": "application/pdf",
                    "url": "https://cdn.example.com/report.pdf",
                    "byte_count": 4096,
                },
            )
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    # 1. Markdown cleans BBCode, formats timestamps, and NEVER pollutes stdout with `[fu]` hints!
    res_md = runner.invoke(app, ["bbs", "thread", "read", "1832721", "--page", "1", "-f", "markdown"])
    assert res_md.exit_code == 0, res_md.output
    assert "## #2 helaso (2020-12-22 11:33)" in res_md.stdout
    assert "1608607942" not in res_md.stdout
    assert "[quote]" not in res_md.stdout
    assert "&nbsp;" not in res_md.stdout
    assert "> op 发表于 2020-12-22 11:32" in res_md.stdout
    assert "[fu]" not in res_md.stdout
    assert "[fu] 当前仅显示第 1 页" in (getattr(res_md, "stderr", "") or "")

    # 2. Plain format also cleans BBCode and formats timestamps cleanly
    res_plain = runner.invoke(app, ["bbs", "thread", "read", "1832721", "--page", "1", "-f", "plain"])
    assert res_plain.exit_code == 0, res_plain.output
    assert "#2 helaso (2020-12-22 11:33)" in res_plain.stdout
    assert "[quote]" not in res_plain.stdout
    assert "[fu]" not in res_plain.stdout

    # 3. `--raw -f markdown` preserves raw BBCode while still formatting timestamps
    res_raw = runner.invoke(app, ["bbs", "thread", "read", "1832721", "--page", "1", "--raw", "-f", "markdown"])
    assert res_raw.exit_code == 0
    assert "[quote][size=2]" in res_raw.stdout

    # 4. Default `--json` keeps raw content, adds `posted_at_iso` and zero-cost `attachment_ids`
    res_json = runner.invoke(app, ["bbs", "thread", "read", "1832721", "--json"])
    assert res_json.exit_code == 0, res_json.output
    j = json.loads(res_json.stdout)
    assert j["thread"]["created_at_iso"] == "2020-12-22T11:32:22+08:00"
    assert j["posts"][1]["content"] == raw_bbcode
    assert j["posts"][1]["posted_at_iso"] == "2020-12-22T11:33:20+08:00"
    assert j["posts"][1]["attachment_ids"] == [2379966, 2677669]
    assert j["attachment_ids"] == [2677669, 2379966]

    # 5. `--clean --with-attachments --json` cleans content and hydrates both image & non-image attachments
    res_att = runner.invoke(app, ["bbs", "thread", "read", "1832721", "--clean", "--with-attachments", "--json"])
    assert res_att.exit_code == 0, res_att.output
    ja = json.loads(res_att.stdout)
    assert "[quote]" not in ja["posts"][1]["content"]
    assert "[report.pdf](https://cdn.example.com/report.pdf)" in ja["posts"][1]["content"]
    assert "![poster.png](https://cdn.example.com/poster.png)" in ja["posts"][0]["content"]
    assert len(ja["attachments"]) == 2
    assert {a["filename"] for a in ja["attachments"]} == {"poster.png", "report.pdf"}

    # 6. `fu bbs thread media <tid>` directly lists thread media
    res_media = runner.invoke(app, ["bbs", "thread", "media", "1832721", "--json"])
    assert res_media.exit_code == 0, res_media.output
    assert json.loads(res_media.stdout)["items"][0]["alt"] == "poster.png"


def test_bbs_thread_read_floors_deleted_seek_only_op_and_match() -> None:
    # Simulate a thread where floors #5..#14 were deleted (10 deleted floors),
    # so sequence_no 125..135 actually sit at offsets 114..124!
    all_posts = [
        {
            "source_post_id": f"p{seq}",
            "sequence_no": seq,
            "author": "op_user" if seq in (1, 130) else f"u{seq}",
            "author_id": 100 if seq in (1, 130) else 200 + seq,
            "posted_at": 1608600000 + seq * 60,
            "content": (
                "主楼开篇介绍"
                if seq == 1
                else (f"第 {seq} 楼提到[b]南[/b]星辅导员" if seq == 130 else f"普通回复 #{seq}")
            ),
        }
        for seq in list(range(1, 5)) + list(range(15, 160))
    ]

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/threads/2336993"
        assert req.url.params.get("full") == "1"
        off = int(req.url.params["offset"])
        lim = int(req.url.params["limit"])
        batch = all_posts[off : off + lim]
        next_off = off + len(batch)
        has_more = next_off < len(all_posts)
        return httpx.Response(
            200,
            json={
                "thread": {
                    "thread_id": 2336993,
                    "subject": "超长主题",
                    "author": "op_user",
                    "author_id": 100,
                },
                "offset": off,
                "limit": lim,
                "post_count": len(all_posts),
                "returned_post_count": len(batch),
                "complete": not has_more,
                "has_more": has_more,
                "next_offset": next_off if has_more else None,
                "posts": batch,
            },
        )

    seen = _install_mock(handler)

    # 1. `--floors 1,128-132`: seeks past 10 deleted floors in just 3 small requests (not whole thread!)
    res_fl = runner.invoke(app, ["bbs", "thread", "read", "2336993", "--floors", "1,128-132", "--json"])
    assert res_fl.exit_code == 0, res_fl.output
    d_fl = json.loads(res_fl.stdout)
    assert [p["sequence_no"] for p in d_fl["posts"]] == [1, 128, 129, 130, 131, 132]
    assert len(seen) <= 4

    # 2. `--only-op` scans efficiently in 1 request (limit=500) and returns OP floors #1 and #130
    before = len(seen)
    res_op = runner.invoke(app, ["bbs", "thread", "read", "2336993", "--only-op", "--json"])
    assert res_op.exit_code == 0, res_op.output
    assert len(seen) - before == 1
    assert [p["sequence_no"] for p in json.loads(res_op.stdout)["posts"]] == [1, 130]

    # 3. `--match 南星 --include-op` matches across BBCode tags `[b]南[/b]星` and includes #1 OP
    res_m = runner.invoke(app, ["bbs", "thread", "read", "2336993", "--match", "南星", "--include-op", "--json"])
    assert res_m.exit_code == 0, res_m.output
    assert [p["sequence_no"] for p in json.loads(res_m.stdout)["posts"]] == [1, 130]

    # 4. Combining `--floors` with `--excerpt` raises ExitCode.USAGE
    assert runner.invoke(app, ["bbs", "thread", "read", "2336993", "--floors", "1", "--excerpt"]).exit_code == ExitCode.USAGE


def test_bbs_thread_read_batch_positional_tids_file_stdin_and_partial_errors(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/threads/101":
            return httpx.Response(
                200,
                json={
                    "thread": {"thread_id": 101, "subject": "帖一", "author": "a1", "forum_name": "水手之家"},
                    "complete": True,
                    "has_more": False,
                    "posts": [{"sequence_no": 1, "author": "a1", "posted_at": 1608607942, "content": "内容一"}],
                },
            )
        if req.url.path == "/api/threads/102":
            return httpx.Response(404, json={"error": "not_found", "message": "Thread 102 is not archived"})
        if req.url.path == "/api/threads/103":
            return httpx.Response(
                200,
                json={
                    "thread": {"thread_id": 103, "subject": "帖三", "author": "a3", "forum_name": "程序员之家"},
                    "complete": True,
                    "has_more": False,
                    "posts": [{"sequence_no": 1, "author": "a3", "posted_at": 1608608000, "content": "内容三"}],
                },
            )
        raise AssertionError(f"Unexpected request: {req.url}")

    _install_mock(handler)

    # 1. Positional multi-tid all succeeding preserves exact input order
    r_ok = runner.invoke(app, ["bbs", "thread", "read", "103", "101", "103", "--concurrency", "2", "--json"])
    assert r_ok.exit_code == 0, r_ok.output
    batch_ok = json.loads(r_ok.stdout)
    assert batch_ok["count"] == 2
    assert batch_ok["succeeded"] == 2
    assert batch_ok["failed"] == 0
    assert [t["thread"]["thread_id"] for t in batch_ok["threads"]] == [103, 101]

    # 2. Batch markdown joins threads with --- separator
    r_md = runner.invoke(app, ["bbs", "thread", "read", "101", "103", "-f", "markdown"])
    assert r_md.exit_code == 0, r_md.output
    assert "# 帖一" in r_md.stdout and "# 帖三" in r_md.stdout and "\n---\n" in r_md.stdout

    # 3. `--tids-file` with comments + commas + partial 404 returns valid JSON batch and ExitCode.INCOMPLETE (8)
    tids_path = tmp_path / "tids.txt"
    tids_path.write_text("# 调研清单\n101, 102\n103\n", encoding="utf-8")
    r_part = runner.invoke(app, ["bbs", "thread", "read", "--tids-file", str(tids_path), "--json"])
    assert r_part.exit_code == ExitCode.INCOMPLETE
    batch_part = json.loads(r_part.stdout)
    assert batch_part["count"] == 3
    assert batch_part["succeeded"] == 2
    assert batch_part["failed"] == 1
    assert [t["thread"]["thread_id"] for t in batch_part["threads"]] == [101, 103]
    assert batch_part["errors"][0]["thread_id"] == 102
    assert batch_part["errors"][0]["exit_code"] == int(ExitCode.NOT_FOUND)

    # 4. `--tids-file -` reads thread IDs from stdin (e.g. piped from `fu bbs search -f plain`)
    r_stdin = runner.invoke(app, ["bbs", "thread", "read", "--tids-file", "-", "--json"], input="101\n103\n")
    assert r_stdin.exit_code == 0, r_stdin.output
    assert [t["thread"]["thread_id"] for t in json.loads(r_stdin.stdout)["threads"]] == [101, 103]


def test_bbs_review_regressions_floors_overshoot_include_op_and_clean_markdown() -> None:
    # 1. Double-deleted-hole thread: floors 1..10, 21..50, 86..149 -> floor 50 sits at offset 39
    holed_posts = [
        {
            "source_post_id": f"p{seq}",
            "sequence_no": seq,
            "author": "op" if seq == 1 else f"u{seq}",
            "posted_at": 1608600000 + seq,
            "content": f"floor {seq}",
        }
        for seq in list(range(1, 11)) + list(range(21, 51)) + list(range(86, 150))
    ]
    # Thread where #1 was deleted (starts at #2)
    no_op_posts = [
        {"source_post_id": "p2", "sequence_no": 2, "author": "u2", "posted_at": 1608600002, "content": "post 2"},
        {"source_post_id": "p3", "sequence_no": 3, "author": "u3", "posted_at": 1608600003, "content": "post 3"},
    ]
    # Normal 5-post thread for --offset --all --include-op
    five_posts = [
        {"source_post_id": f"p{i}", "sequence_no": i, "author": "op" if i == 1 else f"u{i}", "posted_at": 1608600000 + i, "content": f"p{i}"}
        for i in range(1, 6)
    ]

    media_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal media_calls
        if req.url.path == "/api/search":
            return httpx.Response(
                200,
                json={
                    "query": "bold",
                    "has_more": False,
                    "results": [
                        {
                            "thread_id": 1,
                            "sequence_no": 1,
                            "subject": "实体测试",
                            "author": "op",
                            "forum_id": 25,
                            "forum_name": "水手之家",
                            "posted_at": 1608607942,
                            "excerpt": "[b]bold[/b] &amp;lt;tag&amp;gt;",
                        }
                    ],
                },
            )
        if req.url.path.endswith("/media"):
            media_calls += 1
            return httpx.Response(200, json={"thread_id": 999, "total_images": 0, "has_more": False, "items": []})
        tid = int(req.url.path.rsplit("/", 1)[-1])
        src = holed_posts if tid == 999 else (no_op_posts if tid == 101 else five_posts)
        off = int(req.url.params.get("offset", "0"))
        lim = int(req.url.params.get("limit", "100"))
        batch = src[off : off + lim]
        next_off = off + len(batch)
        has_more = next_off < len(src)
        return httpx.Response(
            200,
            json={
                "thread": {"thread_id": tid, "subject": f"T{tid}", "author": "op"},
                "offset": off,
                "limit": lim,
                "post_count": len(src),
                "returned_post_count": len(batch),
                "complete": not has_more,
                "has_more": has_more,
                "next_offset": next_off if has_more else None,
                "posts": batch,
            },
        )

    seen = _install_mock(handler)

    # Double-deleted-hole `--floors 50` finds floor 50 accurately in <= 4 requests
    r_hole = runner.invoke(app, ["bbs", "thread", "read", "999", "--floors", "50", "--json"])
    assert r_hole.exit_code == 0, r_hole.output
    assert [p["sequence_no"] for p in json.loads(r_hole.stdout)["posts"]] == [50]
    assert len(seen) <= 4

    # `--offset 2 --limit 2 --all --include-op` prepends #1 OP cleanly -> [1, 3, 4, 5]
    r_off_all = runner.invoke(
        app,
        ["bbs", "thread", "read", "100", "--offset", "2", "--limit", "2", "--all", "--include-op", "--json"],
    )
    assert r_off_all.exit_code == 0, r_off_all.output
    assert [p["sequence_no"] for p in json.loads(r_off_all.stdout)["posts"]] == [1, 3, 4, 5]

    # Deleted #1 thread with `--floors 2-3 --include-op` must NOT duplicate floor #2
    r_noop = runner.invoke(app, ["bbs", "thread", "read", "101", "--floors", "2-3", "--include-op", "--json"])
    assert r_noop.exit_code == 0, r_noop.output
    assert [p["sequence_no"] for p in json.loads(r_noop.stdout)["posts"]] == [2, 3]

    # Empty filtered `--match` + `--with-attachments` makes ZERO /media HTTP requests
    r_empty = runner.invoke(
        app,
        ["bbs", "thread", "read", "101", "--match", "绝对不存在的词", "--with-attachments", "--json"],
    )
    assert r_empty.exit_code == 0, r_empty.output
    assert json.loads(r_empty.stdout)["posts"] == []
    assert media_calls == 0

    # `bbs search --clean -f markdown` keeps Markdown formatting & does not double-unescape HTML entities
    r_s_md = runner.invoke(app, ["bbs", "search", "bold", "--clean", "-f", "markdown"])
    assert r_s_md.exit_code == 0, r_s_md.output
    assert "**bold**" in r_s_md.stdout
    assert "&lt;tag&gt;" in r_s_md.stdout
    assert "<tag>" not in r_s_md.stdout


def test_bbs_search_native_server_group_by_exclude_and_total_estimate() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        assert req.url.path == "/api/search"
        off = int(req.url.params["offset"])
        if req.url.params.get("q") == "gte_case":
            return httpx.Response(
                200,
                json={
                    "query": "gte_case",
                    "group_by": "thread",
                    "filters": {"exclude_forum_ids": [55, 61]},
                    "has_more": True,
                    "total_estimate": 50,
                    "total_is_exact": False,
                    "total_relation": "gte",
                    "total_unit": "threads",
                    "results": [
                        {
                            "thread_id": 501,
                            "sequence_no": 1,
                            "subject": "下界测试",
                            "author": "op",
                            "forum_id": 25,
                            "forum_name": "水手之家",
                            "posted_at": 1608607942,
                            "excerpt": "正文",
                            "match_count": 4,
                        }
                    ],
                },
            )
        if req.url.params.get("group_by") == "thread":
            assert req.url.params["exclude_forum_ids"] == "61,55"
            assert req.url.params["limit"] == "2"
            if off == 0:
                return httpx.Response(
                    200,
                    json={
                        "query": "李乐民",
                        "group_by": "thread",
                        "filters": {"exclude_forum_ids": [55, 61]},
                        "has_more": True,
                        "total_estimate": 172,
                        "total_is_exact": True,
                        "total_relation": "eq",
                        "total_unit": "threads",
                        "results": [
                            {
                                "thread_id": 1906725,
                                "sequence_no": 1,
                                "subject": "原来李乐民院士1980年代都在发trans了",
                                "author": "op",
                                "forum_id": 25,
                                "forum_name": "水手之家",
                                "posted_at": 1608607942,
                                "excerpt": "主楼内容",
                                "match_count": 11,
                                "title_matched": True,
                            },
                            {
                                "thread_id": 2000001,
                                "sequence_no": 2,
                                "subject": "通信学院老教授回忆",
                                "author": "alumni",
                                "forum_id": 70,
                                "forum_name": "程序员之家",
                                "posted_at": 1608607000,
                                "excerpt": "正文提及李乐民",
                                "match_count": 2,
                                "title_matched": False,
                            },
                        ],
                    },
                )
            assert off == 2
            return httpx.Response(
                200,
                json={
                    "query": "李乐民",
                    "group_by": "thread",
                    "filters": {"exclude_forum_ids": [55, 61]},
                    "has_more": False,
                    "total_estimate": 3,
                    "total_is_exact": True,
                    "total_relation": "eq",
                    "total_unit": "threads",
                    "results": [
                        {
                            "thread_id": 2000002,
                            "sequence_no": 1,
                            "subject": "第三帖",
                            "author": "u3",
                            "forum_id": 25,
                            "forum_name": "水手之家",
                            "posted_at": 1608606000,
                            "excerpt": "李乐民",
                            "match_count": 1,
                        }
                    ],
                },
            )
        # `--per-thread 2` omits `group_by` so server returns raw posts while STILL natively excluding forums
        assert "group_by" not in req.url.params
        assert req.url.params["exclude_forum_ids"] == "61"
        return httpx.Response(
            200,
            json={
                "query": "李乐民",
                "group_by": "none",
                "filters": {"exclude_forum_ids": [61]},
                "has_more": False,
                "results": [
                    {
                        "thread_id": 1906725,
                        "sequence_no": 1,
                        "subject": "李乐民",
                        "author": "op",
                        "forum_id": 25,
                        "posted_at": 1608607942,
                        "excerpt": "主楼李乐民",
                        "title_matched": True,
                    },
                    {
                        "thread_id": 1906725,
                        "sequence_no": 2,
                        "subject": "李乐民",
                        "author": "r2",
                        "forum_id": 25,
                        "posted_at": 1608608000,
                        "excerpt": "二楼李乐民",
                        "title_matched": True,
                    },
                ],
            },
        )

    seen = _install_mock(handler)

    # 1. Single-page native server group_by=thread + exclude_forum_ids -> EXACTLY 1 request, no over-fetch!
    r1 = runner.invoke(
        app,
        [
            "bbs",
            "search",
            "李乐民",
            "--group-by",
            "thread",
            "--exclude-forum-id",
            "61,55",
            "--limit",
            "2",
            "--json",
        ],
    )
    assert r1.exit_code == 0, r1.output
    assert len(seen) == 1
    d1 = json.loads(r1.stdout)
    assert d1["group_by"] == "thread"
    assert d1["grouped_by"] == "thread"
    assert d1["unique_threads"] == 2
    assert d1["total_estimate"] == 172
    assert d1["total_is_exact"] is True
    assert d1["total_relation"] == "eq"
    assert d1["total_unit"] == "threads"
    assert d1["total"] == 172
    assert d1["results"][0]["thread_hit_count"] == 11
    assert d1["results"][1]["thread_hit_count"] == 2

    # 2. Markdown renders honest total ratio `(2 / 172 threads)` and `(1 / ≥50 threads)`
    r_md = runner.invoke(
        app,
        ["bbs", "search", "李乐民", "--group-by", "thread", "--exclude-forum-id", "61,55", "--limit", "2", "-f", "markdown"],
    )
    assert r_md.exit_code == 0, r_md.output
    assert "(2 / 172 threads)" in r_md.stdout
    assert "Hits: 11" in r_md.stdout

    r_gte_md = runner.invoke(
        app,
        ["bbs", "search", "gte_case", "--group-by", "thread", "--exclude-forum-id", "61,55", "--limit", "2", "-f", "markdown"],
    )
    assert r_gte_md.exit_code == 0, r_gte_md.output
    assert "(1 / ≥50 threads)" in r_gte_md.stdout

    # 3. `--all` paginates cleanly with exact limit on native path
    before = len(seen)
    r_all = runner.invoke(
        app,
        ["bbs", "search", "李乐民", "--group-by", "thread", "--exclude-forum-id", "61,55", "--limit", "2", "--all", "--json"],
    )
    assert r_all.exit_code == 0, r_all.output
    assert len(seen) - before == 2
    d_all = json.loads(r_all.stdout)
    assert [r["thread_id"] for r in d_all["results"]] == [1906725, 2000001, 2000002]
    assert d_all["has_more"] is False

    # 4. `--per-thread 2` omits `group_by` while still passing native `exclude_forum_ids`,
    # strips untransformed server stats, and never labels multi-floor rows as `threads` in markdown
    r_pt2 = runner.invoke(
        app,
        ["bbs", "search", "李乐民", "--group-by", "thread", "--per-thread", "2", "--exclude-forum-id", "61", "--json"],
    )
    assert r_pt2.exit_code == 0, r_pt2.output
    d_pt2 = json.loads(r_pt2.stdout)
    assert [r["sequence_no"] for r in d_pt2["results"]] == [1, 2]
    assert d_pt2["group_by"] == "thread"
    assert "total_estimate" not in d_pt2
    assert "filtered_out_count" not in d_pt2

    r_pt2_md = runner.invoke(
        app,
        ["bbs", "search", "李乐民", "--group-by", "thread", "--per-thread", "2", "--exclude-forum-id", "61", "-f", "markdown"],
    )
    assert r_pt2_md.exit_code == 0, r_pt2_md.output
    assert "threads)" not in r_pt2_md.stdout
    assert "(2 / 2 posts)" in r_pt2_md.stdout


def test_bbs_search_native_detection_edge_cases_partial_exclude_and_empty_tail() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        q = req.url.params.get("q", "")
        off = int(req.url.params.get("offset", "0"))
        # Case A: server echoes explicit group_by="none" AND only partial exclude_forum_ids=[61]
        if q == "edge_partial":
            return httpx.Response(
                200,
                json={
                    "query": q,
                    "group_by": "none",
                    "filters": {"exclude_forum_ids": [61]},
                    "has_more": False,
                    "total_estimate": 99,
                    "total_is_exact": True,
                    "total_relation": "eq",
                    "total_unit": "posts",
                    "results": [
                        {"thread_id": 10, "sequence_no": 1, "subject": "A", "forum_id": 25, "posted_at": 1000, "excerpt": "ok"},
                        {"thread_id": 10, "sequence_no": 2, "subject": "A", "forum_id": 25, "posted_at": 1100, "excerpt": "dup"},
                        {"thread_id": 11, "sequence_no": 1, "subject": "B", "forum_id": 55, "posted_at": 1200, "excerpt": "noise"},
                    ],
                },
            )
        # Case B: native `--all` with exact page boundary empty tail page & gte lower-bound clamping
        if q == "empty_tail":
            if off == 0:
                return httpx.Response(
                    200,
                    json={
                        "query": q,
                        "group_by": "thread",
                        "filters": {"exclude_forum_ids": []},
                        "has_more": True,
                        "total_estimate": 2,
                        "total_is_exact": False,
                        "total_relation": "gte",
                        "total_unit": "threads",
                        "results": [
                            {"thread_id": 1, "sequence_no": 1, "subject": "T1", "forum_id": 25, "posted_at": 1000, "excerpt": "e1", "match_count": 2},
                            {"thread_id": 2, "sequence_no": 1, "subject": "T2", "forum_id": 25, "posted_at": 900, "excerpt": "e2", "match_count": 1},
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "query": q,
                    "group_by": "thread",
                    "filters": {"exclude_forum_ids": []},
                    "has_more": False,
                    "total_estimate": 2,
                    "total_is_exact": True,
                    "total_relation": "eq",
                    "total_unit": "threads",
                    "results": [],
                },
            )
        raise AssertionError(f"Unexpected query: {q}")

    _install_mock(handler)

    # Partial exclude_forum_ids=[61] when requesting 61,55 + explicit group_by="none" MUST fall back cleanly!
    r_a = runner.invoke(
        app,
        ["bbs", "search", "edge_partial", "--sort", "relevance", "--group-by", "thread", "--exclude-forum-id", "61,55", "--json"],
    )
    assert r_a.exit_code == 0, r_a.output
    da = json.loads(r_a.stdout)
    assert [r["thread_id"] for r in da["results"]] == [10]
    assert da["unique_threads"] == 1
    assert da["filtered_out_count"] == 1
    assert da["group_by"] == "thread"
    assert "total_estimate" not in da

    # Empty tail page preserves exact tail metadata (`total_is_exact=True`, `total=2`)
    r_b = runner.invoke(
        app,
        ["bbs", "search", "empty_tail", "--group-by", "thread", "--limit", "2", "--all", "--json"],
    )
    assert r_b.exit_code == 0, r_b.output
    db = json.loads(r_b.stdout)
    assert [r["thread_id"] for r in db["results"]] == [1, 2]
    assert db["total_is_exact"] is True
    assert db["total"] == 2




