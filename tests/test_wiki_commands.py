"""Unit tests for pure-REST `fu wiki` commands."""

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
    monkeypatch.setenv("FUCKUESTC_TOKEN", "fuk_wiki_unit_token")
    monkeypatch.setenv("FUCKUESTC_WIKI_URL", "https://fuckuestc.com")
    monkeypatch.setenv("FUCKUESTC_BBS_URL", "https://bbs.fuckuestc.com")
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


def _sample_full_artifact(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "id": "art-uuid-1",
        "version": 3,
        "createdAt": "2026-01-01T00:00:00.000Z",
        "updatedAt": "2026-01-02T00:00:00.000Z",
        "publishedAt": "2026-01-02T00:00:00.000Z",
        "attachments": [
            {
                "id": "med-old",
                "originalName": "old.png",
                "mimeType": "image/png",
                "size": 120,
                "url": "/api/media/med-old",
                "createdAt": "2026-01-01T00:00:00.000Z",
            }
        ],
        "format": "long",
        "feedIds": ["main"],
        "short": None,
        "title": "旧标题",
        "slug": "old-slug",
        "summary": "旧摘要",
        "content": "旧正文内容",
        "kind": "article",
        "category": "校园故事",
        "tags": ["历史"],
        "aliases": ["别称"],
        "author": "alice",
        "sourceUrl": "https://bbs.fuckuestc.com/thread/100",
        "sourceTitle": "原帖",
        "sourceThreadId": "100",
        "externalId": "",
        "coverUrl": "https://example.com/old-cover.png",
        "coverMediaId": "",
        "coverAlt": "",
        "coverCredit": "",
        "eventDate": "2025-05-01",
        "status": "published",
        "attachmentIds": ["med-old"],
    }
    base.update(overrides)
    return base


def test_wiki_public_reader_and_cursor_pagination() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/health":
            assert "authorization" not in req.headers
            return httpx.Response(200, json={"status": "ok"})
        if req.url.path == "/api/config":
            assert "authorization" not in req.headers
            return httpx.Response(200, json={"siteName": "河畔志", "defaultFeed": "main"})
        if req.url.path == "/runtime-config.js":
            return httpx.Response(200, text="window.__CONFIG__={};")
        if req.url.path == "/api/taxonomy":
            assert req.headers["authorization"] == "Bearer fuk_wiki_unit_token"
            assert req.url.params["feed"] == "main"
            return httpx.Response(200, json={"categories": [{"name": "故事", "count": 5}], "tags": []})
        if req.url.path == "/api/artifacts":
            cursor = req.url.params.get("cursor")
            if not cursor:
                return httpx.Response(
                    200,
                    json={
                        "items": [{"id": "a1", "slug": "s1", "title": "条目一"}],
                        "total": 2,
                        "nextCursor": "cur-2",
                    },
                )
            assert cursor == "cur-2"
            return httpx.Response(
                200,
                json={
                    "items": [{"id": "a2", "slug": "s2", "title": "条目二"}],
                    "total": 2,
                    "nextCursor": None,
                },
            )
        if req.url.path == "/api/admin/artifacts":
            # --status all should omit `status` so Zod enum doesn't fail
            assert "status" not in req.url.params
            page = int(req.url.params.get("page", "1"))
            if page == 1:
                return httpx.Response(
                    200,
                    json={"items": [{"id": "adm1", "title": "草稿一"}], "total": 2, "page": 1, "pages": 2},
                )
            return httpx.Response(
                200,
                json={"items": [{"id": "adm2", "title": "草稿二"}], "total": 2, "page": 2, "pages": 2},
            )
        if req.url.path == "/api/artifacts/old-slug":
            assert req.url.params["include"] == "related,backlinks"
            return httpx.Response(200, json={**_sample_full_artifact(), "related": [], "backlinks": []})
        if req.url.path == "/api/artifacts/random":
            return httpx.Response(200, json=_sample_full_artifact(id="rand-1"))
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    assert runner.invoke(app, ["wiki", "health", "--json"]).exit_code == 0
    res_cfg = runner.invoke(app, ["wiki", "config", "--json"])
    assert res_cfg.exit_code == 0 and json.loads(res_cfg.stdout)["siteName"] == "河畔志"
    assert runner.invoke(app, ["wiki", "config", "--runtime-js", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "taxonomy", "--feed", "main", "--json"]).exit_code == 0

    res_list = runner.invoke(app, ["wiki", "artifact", "list", "--all", "--json"])
    assert res_list.exit_code == 0, res_list.output
    list_payload = json.loads(res_list.stdout)
    assert [x["id"] for x in list_payload["items"]] == ["a1", "a2"]
    assert list_payload["nextCursor"] is None

    res_admin_list = runner.invoke(
        app, ["wiki", "artifact", "list", "--admin", "--status", "all", "--all", "--json"]
    )
    assert res_admin_list.exit_code == 0, res_admin_list.output
    assert [x["id"] for x in json.loads(res_admin_list.stdout)["items"]] == ["adm1", "adm2"]

    res_get = runner.invoke(app, ["wiki", "artifact", "get", "old-slug", "--include", "related,backlinks", "--json"])
    assert res_get.exit_code == 0, res_get.output
    assert json.loads(res_get.stdout)["id"] == "art-uuid-1"

    res_rand = runner.invoke(app, ["wiki", "artifact", "random", "--json"])
    assert res_rand.exit_code == 0 and json.loads(res_rand.stdout)["id"] == "rand-1"


def test_wiki_reader_bookmarks() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/api/reader/bookmarks":
            return httpx.Response(200, json={"ids": ["a1", "a2"], "total": 2, "limit": 200})
        if req.method == "PUT" and req.url.path == "/api/reader/bookmarks/a3":
            return httpx.Response(200, json={"ids": ["a3", "a1", "a2"], "total": 3, "limit": 200, "added": True})
        if req.method == "DELETE" and req.url.path == "/api/reader/bookmarks/a1":
            return httpx.Response(200, json={"ids": ["a3", "a2"], "total": 2, "limit": 200})
        if req.method == "POST" and req.url.path == "/api/reader/bookmarks/merge":
            assert json.loads(req.content) == {"ids": ["a4", "a5"]}
            return httpx.Response(200, json={"ids": ["a4", "a5"], "total": 2, "limit": 200, "added": 2})
        if req.method == "POST" and req.url.path == "/api/reader/bookmarks/batch-delete":
            assert json.loads(req.content) == {"ids": ["a4", "a5"]}
            return httpx.Response(200, json={"ids": [], "total": 0, "limit": 200, "removed": 2})
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    assert runner.invoke(app, ["wiki", "bookmark", "list", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "bookmark", "add", "a3", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "bookmark", "rm", "a1", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "bookmark", "merge", "a4", "a5", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "bookmark", "batch-rm", "a4", "a5", "--json"]).exit_code == 0


def test_wiki_artifact_create_patch_auto_version_and_conflict(tmp_path: Path) -> None:
    body_md = tmp_path / "body.md"
    body_md.write_text("全新的 Markdown 正文", encoding="utf-8")

    put_bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/api/admin/artifacts":
            body = json.loads(req.content)
            assert body["title"] == "新建词条"
            assert body["content"] == "全新的 Markdown 正文"
            assert body["tags"] == ["清水河", "记忆"]
            assert body["status"] == "published"
            return httpx.Response(201, json=_sample_full_artifact(id="created-1", version=1, **body))

        if req.method == "GET" and req.url.path == "/api/admin/artifacts/old-slug":
            return httpx.Response(200, json=_sample_full_artifact())

        if req.method == "PUT" and req.url.path == "/api/admin/artifacts/art-uuid-1":
            body = json.loads(req.content)
            put_bodies.append(body)
            # Ensure read-only fields were stripped so Zod strictObject passes!
            for forbidden in ("id", "createdAt", "updatedAt", "publishedAt", "attachments"):
                assert forbidden not in body
            if body["version"] != 3:
                return httpx.Response(
                    409,
                    json={
                        "error": {
                            "code": "VERSION_CONFLICT",
                            "message": "条目已被其他操作更新，请重新载入后再保存",
                        }
                    },
                )
            return httpx.Response(200, json=_sample_full_artifact(**{**body, "version": 4}))

        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    # 1. Create via flags + --content-file
    res_create = runner.invoke(
        app,
        [
            "wiki",
            "artifact",
            "create",
            "--title",
            "新建词条",
            "--content-file",
            str(body_md),
            "--tag",
            "清水河",
            "--tags",
            "记忆",
            "--status",
            "published",
            "--json",
        ],
    )
    assert res_create.exit_code == 0, res_create.output
    assert json.loads(res_create.stdout)["id"] == "created-1"

    # 2. Patch with --auto-version + --cover-media-id (must clear coverUrl and use version=3 & canonical UUID!)
    res_patch_ok = runner.invoke(
        app,
        [
            "wiki",
            "artifact",
            "patch",
            "old-slug",
            "--auto-version",
            "--title",
            "修订后的标题",
            "--cover-media-id",
            "med-cover-9",
            "--tags",
            "甲,乙",
            "--json",
        ],
    )
    assert res_patch_ok.exit_code == 0, res_patch_ok.output
    patched_out = json.loads(res_patch_ok.stdout)
    assert patched_out["version"] == 4
    assert put_bodies[0]["version"] == 3
    assert put_bodies[0]["title"] == "修订后的标题"
    assert put_bodies[0]["coverMediaId"] == "med-cover-9"
    assert put_bodies[0]["coverUrl"] == ""
    assert put_bodies[0]["tags"] == ["甲", "乙"]
    assert put_bodies[0]["content"] == "旧正文内容"

    # 3. Patch with stale --version 1 -> 409 VERSION_CONFLICT -> ExitCode.CONFLICT (6)
    res_conflict = runner.invoke(
        app,
        ["wiki", "artifact", "patch", "old-slug", "--version", "1", "--title", "过期修改", "--json"],
    )
    assert res_conflict.exit_code == ExitCode.CONFLICT
    assert res_conflict.exit_code == 6

    # 4. Patch missing both --version and --auto-version -> ExitCode.USAGE (2)
    res_no_ver = runner.invoke(app, ["wiki", "artifact", "patch", "old-slug", "--title", "缺版本号"])
    assert res_no_ver.exit_code == ExitCode.USAGE


def test_wiki_artifact_update_archive_batch_revisions_restore(tmp_path: Path) -> None:
    spec_file = tmp_path / "artifact.json"
    spec_file.write_text(json.dumps(_sample_full_artifact(title="整条替换"), ensure_ascii=False), encoding="utf-8")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "PUT" and req.url.path == "/api/admin/artifacts/art-uuid-1":
            body = json.loads(req.content)
            assert body["version"] == 5
            assert "id" not in body
            return httpx.Response(200, json=_sample_full_artifact(version=6, title=body["title"]))
        if req.method == "GET" and req.url.path == "/api/admin/artifacts/art-uuid-1":
            return httpx.Response(200, json=_sample_full_artifact(version=6))
        if req.method == "DELETE" and req.url.path == "/api/admin/artifacts/art-uuid-1":
            assert json.loads(req.content) == {"version": 6}
            return httpx.Response(200, json=_sample_full_artifact(version=7, status="archived"))
        if req.method == "POST" and req.url.path == "/api/admin/artifacts/batch":
            body = json.loads(req.content)
            assert body == {
                "ids": ["a1", "a2"],
                "status": "published",
                "addTags": ["精选"],
                "removeTags": ["待审"],
            }
            return httpx.Response(200, json={"updated": 2, "items": []})
        if req.method == "GET" and req.url.path == "/api/admin/artifacts/art-uuid-1/revisions":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 91,
                        "version": 2,
                        "action": "update",
                        "actor": "admin",
                        "createdAt": "2026-01-01T00:00:00Z",
                        "status": "published",
                        "title": "v2 title",
                    }
                ],
            )
        if req.method == "GET" and req.url.path == "/api/admin/artifacts/art-uuid-1/revisions/91":
            return httpx.Response(
                200,
                json={"id": 91, "version": 2, "action": "update", "actor": "admin", "snapshot": {"title": "v2 title"}},
            )
        if req.method == "POST" and req.url.path == "/api/admin/artifacts/art-uuid-1/restore":
            assert json.loads(req.content) == {"version": 6, "revision": 2}
            return httpx.Response(200, json=_sample_full_artifact(version=7, title="v2 title"))
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    assert (
        runner.invoke(
            app,
            ["wiki", "artifact", "update", "art-uuid-1", "--version", "5", "--file", str(spec_file), "--json"],
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(app, ["wiki", "artifact", "archive", "art-uuid-1", "--auto-version", "--json"]).exit_code == 0
    )
    assert (
        runner.invoke(
            app,
            [
                "wiki",
                "artifact",
                "batch",
                "--ids",
                "a1,a2",
                "--status",
                "published",
                "--add-tag",
                "精选",
                "--remove-tag",
                "待审",
                "--json",
            ],
        ).exit_code
        == 0
    )
    assert runner.invoke(app, ["wiki", "artifact", "revisions", "art-uuid-1", "--json"]).exit_code == 0
    assert (
        runner.invoke(
            app, ["wiki", "artifact", "revision", "art-uuid-1", "2", "--by-version", "--json"]
        ).exit_code
        == 0
    )
    assert (
        runner.invoke(
            app, ["wiki", "artifact", "restore", "art-uuid-1", "--revision", "2", "--auto-version", "--json"]
        ).exit_code
        == 0
    )


def test_wiki_media_multipart_upload_batching_and_artifact_linking(tmp_path: Path) -> None:
    files: list[Path] = []
    for i in range(25):
        p = tmp_path / f"img_{i:02d}.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + f"payload-{i}".encode("ascii"))
        files.append(p)

    upload_batches: list[int] = []
    linked_put: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == "/api/admin/artifacts/art-uuid-1":
            return httpx.Response(200, json=_sample_full_artifact(attachmentIds=[]))
        if req.method == "POST" and req.url.path == "/api/admin/media":
            ctype = req.headers.get("content-type", "")
            assert ctype.startswith("multipart/form-data;")
            raw = req.content
            part_count = raw.count(b'name="files"; filename="img_')
            upload_batches.append(part_count)
            offset = sum(upload_batches[:-1])
            items = [
                {
                    "id": f"med-{offset + idx}",
                    "originalName": f"img_{offset + idx:02d}.png",
                    "mimeType": "image/png",
                    "size": 16,
                    "url": f"/api/media/med-{offset + idx}",
                    "createdAt": "2026-01-01T00:00:00Z",
                }
                for idx in range(part_count)
            ]
            return httpx.Response(201, json={"items": items})
        if req.method == "PUT" and req.url.path == "/api/admin/artifacts/art-uuid-1":
            body = json.loads(req.content)
            linked_put.append(body)
            return httpx.Response(200, json=_sample_full_artifact(**{**body, "version": 4}))
        if req.method == "GET" and req.url.path == "/api/admin/media":
            return httpx.Response(200, json={"items": [], "total": 0})
        if req.method == "GET" and req.url.path == "/api/media/med-0":
            return httpx.Response(200, content=b"raw-image", headers={"Content-Type": "image/png"})
        if req.method == "DELETE" and req.url.path == "/api/admin/media/med-0":
            return httpx.Response(204)
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    # 1. Batch upload 25 files -> must chunk into 20 + 5
    res_batch = runner.invoke(app, ["wiki", "media", "upload", *[str(p) for p in files], "--json"])
    assert res_batch.exit_code == 0, res_batch.output
    assert upload_batches == [20, 5]
    assert len(json.loads(res_batch.stdout)["items"]) == 25

    # 2. Upload 2 files linked to --artifact with --set-cover
    upload_batches.clear()
    res_link = runner.invoke(
        app,
        [
            "wiki",
            "media",
            "upload",
            str(files[0]),
            str(files[1]),
            "--artifact",
            "art-uuid-1",
            "--set-cover",
            "--json",
        ],
    )
    assert res_link.exit_code == 0, res_link.output
    assert upload_batches == [2]
    assert len(linked_put) == 1
    assert linked_put[0]["attachmentIds"] == ["med-0", "med-1"]
    assert linked_put[0]["coverMediaId"] == "med-0"
    assert linked_put[0]["coverUrl"] == ""

    assert runner.invoke(app, ["wiki", "media", "list", "--usage", "unused", "--json"]).exit_code == 0
    dl_media = tmp_path / "dl.png"
    assert runner.invoke(app, ["wiki", "media", "get", "med-0", "-o", str(dl_media), "--json"]).exit_code == 0
    assert dl_media.read_bytes() == b"raw-image"
    assert runner.invoke(app, ["wiki", "media", "delete", "med-0", "--json"]).exit_code == 0


def test_wiki_import_run_abort_vs_yes_commit_and_invalid_preview(tmp_path: Path) -> None:
    imp_file = tmp_path / "batch.json"
    imp_file.write_text(json.dumps([{"title": "导入一", "content": "正文"}]), encoding="utf-8")

    commit_calls: list[str] = []
    preview_can_commit = True

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/api/admin/imports/preview":
            assert req.headers.get("content-type", "").startswith("multipart/form-data;")
            assert b'name="policy"' in req.content
            assert b'name="defaultStatus"' in req.content
            assert b'name="files"; filename="batch.json"' in req.content
            if preview_can_commit:
                return httpx.Response(
                    200,
                    json={
                        "id": "prev-123",
                        "expiresAt": "2026-12-11T18:00:00Z",
                        "rows": [{"row": 1, "file": "batch.json", "title": "导入一", "action": "create", "errors": []}],
                        "counts": {"create": 1, "update": 0, "skip": 0, "error": 0},
                        "canCommit": True,
                    },
                )
            return httpx.Response(
                200,
                json={
                    "id": "prev-bad",
                    "expiresAt": "2026-12-11T18:00:00Z",
                    "rows": [
                        {
                            "row": 1,
                            "file": "batch.json",
                            "title": "",
                            "action": "error",
                            "errors": ["title: 标题不能为空"],
                        }
                    ],
                    "counts": {"create": 0, "update": 0, "skip": 0, "error": 1},
                    "canCommit": False,
                },
            )
        if req.method == "POST" and req.url.path == "/api/admin/imports/prev-123/commit":
            commit_calls.append("prev-123")
            return httpx.Response(200, json={"create": 1, "update": 0, "skip": 0, "error": 0})
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    # 1. Without --yes on non-TTY stdin -> must abort with ExitCode.USAGE (2) and NOT call commit!
    res_abort = runner.invoke(app, ["wiki", "import", "run", str(imp_file), "--json"])
    assert res_abort.exit_code == ExitCode.USAGE
    assert commit_calls == []

    # 2. With --yes (placed at subcommand tail, matching E2E invocation) -> must commit cleanly!
    res_commit = runner.invoke(
        app,
        ["wiki", "import", "run", str(imp_file), "--policy", "update", "--yes", "--json"],
    )
    assert res_commit.exit_code == 0, res_commit.output
    assert commit_calls == ["prev-123"]
    commit_payload = json.loads(res_commit.stdout)
    assert commit_payload["committed"] is True
    assert commit_payload["counts"]["create"] == 1

    # 3. When canCommit is False -> even with --yes must abort with ExitCode.USAGE and NOT commit!
    preview_can_commit = False
    commit_calls.clear()
    res_invalid = runner.invoke(app, ["wiki", "import", "run", str(imp_file), "--yes", "--json"])
    assert res_invalid.exit_code == ExitCode.USAGE
    assert commit_calls == []


def test_wiki_feeds_categories_tags_export_stats_settings_audit_and_role_error(tmp_path: Path) -> None:
    feeds_json = tmp_path / "feeds.json"
    feeds_json.write_text(json.dumps({"feeds": [], "defaultFeed": "main", "version": 1}), encoding="utf-8")
    cats_json = tmp_path / "cats.json"
    cats_json.write_text(json.dumps({"categories": [], "version": 1}), encoding="utf-8")

    def handler(req: httpx.Request) -> httpx.Response:
        p = req.url.path
        if req.method == "GET" and p == "/api/admin/feeds":
            return httpx.Response(200, json={"feeds": [{"id": "main", "label": "主栏"}], "defaultFeed": "main", "version": 2})
        if req.method == "PUT" and p == "/api/admin/feeds":
            assert json.loads(req.content)["version"] == 2
            return httpx.Response(200, json={"feeds": [], "defaultFeed": "main", "version": 3})
        if req.method == "GET" and p == "/api/admin/feeds/usage":
            return httpx.Response(200, json={"counts": {"main": {"total": 3, "published": 3}}, "unplaced": 0})
        if req.method == "POST" and p == "/api/admin/feeds/cleanup":
            assert json.loads(req.content) == {"removeFeedIds": ["old"], "fallbackFeedId": "main"}
            return httpx.Response(200, json={"updated": 1})
        if req.method == "GET" and p == "/api/admin/categories":
            return httpx.Response(200, json={"categories": [{"name": "故事", "enabled": True}], "version": 4})
        if req.method == "PUT" and p == "/api/admin/categories":
            assert json.loads(req.content)["version"] == 4
            return httpx.Response(200, json={"categories": [], "version": 5})
        if req.method == "POST" and p == "/api/admin/categories/rename":
            assert json.loads(req.content) == {"from": "旧类", "to": "新类", "updateConfig": True, "version": 5}
            return httpx.Response(200, json={"updated": 3})
        if req.method == "GET" and p == "/api/admin/tags":
            return httpx.Response(200, json={"tags": [{"name": "校园", "count": 9}], "untagged": 1})
        if req.method == "GET" and p == "/api/admin/export":
            return httpx.Response(200, json={"schemaVersion": 2, "artifacts": [{"id": "a1"}]})
        if req.method == "GET" and p == "/api/admin/stats":
            return httpx.Response(200, json={"published": 10, "draft": 2, "archived": 1, "media": 4, "revisions": 20, "recent": []})
        if req.method == "GET" and p == "/api/admin/settings":
            return httpx.Response(200, json={"limits": {"uploadMb": 10, "maxFiles": 20}})
        if req.method == "GET" and p == "/api/admin/audit":
            return httpx.Response(
                200,
                json=[
                    {"actor": "admin", "action": "save", "targetId": "a1", "detail": "", "createdAt": "2026-01-01"},
                    {"actor": "admin", "action": "save", "targetId": "a2", "detail": "", "createdAt": "2026-01-02"},
                ],
            )
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    assert runner.invoke(app, ["wiki", "feed", "list", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "feed", "set", "--file", str(feeds_json), "--auto-version", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "feed", "usage", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "feed", "cleanup", "--remove", "old", "--fallback", "main", "--json"]).exit_code == 0

    assert runner.invoke(app, ["wiki", "category", "list", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "category", "set", "--file", str(cats_json), "--auto-version", "--json"]).exit_code == 0
    assert (
        runner.invoke(
            app,
            ["wiki", "category", "rename", "--from", "旧类", "--to", "新类", "--update-config", "--version", "5", "--json"],
        ).exit_code
        == 0
    )
    assert runner.invoke(app, ["wiki", "tag", "list", "--json"]).exit_code == 0

    export_out = tmp_path / "export" / "wiki-backup.json"
    res_exp = runner.invoke(app, ["wiki", "export", "-o", str(export_out), "--json"])
    assert res_exp.exit_code == 0 and json.loads(res_exp.stdout)["count"] == 1
    assert export_out.is_file()

    assert runner.invoke(app, ["wiki", "stats", "--json"]).exit_code == 0
    assert runner.invoke(app, ["wiki", "settings", "--json"]).exit_code == 0
    res_audit = runner.invoke(app, ["wiki", "audit", "--limit", "1", "--json"])
    assert res_audit.exit_code == 0 and len(json.loads(res_audit.stdout)) == 1

    # Verify nested Wiki 403 ROLE_REQUIRED maps to ExitCode.PERMISSION (4)
    _install_mock(
        lambda _r: httpx.Response(
            403,
            json={"error": {"code": "ROLE_REQUIRED", "requiredRole": "wiki_admin", "message": "需要 wiki_admin 角色"}},
        )
    )
    res_role = runner.invoke(app, ["wiki", "stats", "--json"])
    assert res_role.exit_code == ExitCode.PERMISSION
    assert res_role.exit_code == 4


def test_wiki_markdown_draft_create_feed_preview_and_import_preview_commit(tmp_path: Path) -> None:
    draft_md = tmp_path / "draft.md"
    draft_md.write_text("# 从 Markdown 自动提取标题\n\n这里是正文段落。\n", encoding="utf-8")
    imp_file = tmp_path / "items.json"
    imp_file.write_text(json.dumps([{"title": "独立预览", "content": "正文"}]), encoding="utf-8")

    def handler(req: httpx.Request) -> httpx.Response:
        if req.method == "POST" and req.url.path == "/api/admin/artifacts":
            body = json.loads(req.content)
            assert body["title"] == "从 Markdown 自动提取标题"
            assert "这里是正文段落。" in body["content"]
            return httpx.Response(201, json=_sample_full_artifact(id="md-1", **body))
        if req.method == "GET" and req.url.path == "/api/artifacts":
            assert req.url.params["feed"] == "slices"
            return httpx.Response(200, json={"items": [{"id": "s1", "title": "切片"}], "total": 1, "nextCursor": None})
        if req.method == "POST" and req.url.path == "/api/admin/imports/preview":
            return httpx.Response(
                200,
                json={
                    "id": "prev-standalone",
                    "expiresAt": "2026-12-11T18:00:00Z",
                    "rows": [{"row": 1, "file": "items.json", "title": "独立预览", "action": "create", "errors": []}],
                    "counts": {"create": 1, "update": 0, "skip": 0, "error": 0},
                    "canCommit": True,
                },
            )
        if req.method == "POST" and req.url.path == "/api/admin/imports/prev-standalone/commit":
            return httpx.Response(200, json={"create": 1, "update": 0, "skip": 0, "error": 0})
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    _install_mock(handler)

    res_md_create = runner.invoke(app, ["wiki", "artifact", "create", "--markdown", str(draft_md), "--json"])
    assert res_md_create.exit_code == 0, res_md_create.output
    assert json.loads(res_md_create.stdout)["id"] == "md-1"

    res_fprev = runner.invoke(app, ["wiki", "feed", "preview", "--feed", "slices", "--json"])
    assert res_fprev.exit_code == 0, res_fprev.output
    assert json.loads(res_fprev.stdout)["items"][0]["id"] == "s1"

    res_iprev = runner.invoke(app, ["wiki", "import", "preview", str(imp_file), "--json"])
    assert res_iprev.exit_code == 0, res_iprev.output
    assert json.loads(res_iprev.stdout)["id"] == "prev-standalone"

    res_icommit = runner.invoke(app, ["wiki", "import", "commit", "prev-standalone", "--json"])
    assert res_icommit.exit_code == 0, res_icommit.output
    assert json.loads(res_icommit.stdout)["create"] == 1
