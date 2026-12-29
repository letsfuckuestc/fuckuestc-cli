"""Black-box contract parity test suite: Python `fu` vs compiled Go static `fu` binary.

Runs identical real HTTP mock scenarios against both implementations and asserts
100% contract parity across exit codes (0..8), HTTP semantics, global flag hoisting,
BBCode cleaning, JSON payloads, and fail-closed SHA-256 upgrade guards.
"""

from __future__ import annotations

import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GO_BIN = REPO_ROOT / "dist" / "fu"
PYTHON_BIN = Path(sys.executable).parent / "fu"


def _resolve_go_bin() -> Path | None:
    env_bin = os.environ.get("FU_GO_BIN", "").strip()
    if env_bin:
        p = Path(env_bin)
        return p if p.is_file() and os.access(p, os.X_OK) else None
    if DEFAULT_GO_BIN.is_file() and os.access(DEFAULT_GO_BIN, os.X_OK):
        return DEFAULT_GO_BIN
    return None


def _run_bin(
    binary: Path,
    args: list[str],
    *,
    env: dict[str, str],
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), *args],
        env=env,
        input=stdin_text,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


class _ParityMockServer:
    """Thread-safe local HTTP server exercising Account, BBS, Wiki, and external CDN endpoints."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.external_auth_headers: list[str | None] = []
        self.media_upload_batches: list[int] = []
        self.manifest_sha256: str | None = None
        self.wheel_bytes = b"PK\x03\x04parity-wheel-0.2.0"

        # Two HTTP servers to test true cross-origin redirect Authorization stripping
        parent = self

        class ExternalHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *a: Any) -> None:
                return

            def do_GET(self) -> None:
                with parent.lock:
                    parent.external_auth_headers.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                payload = b"EXTERNAL_CDN_BYTES"
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.ext_server = ThreadingHTTPServer(("127.0.0.1", 0), ExternalHandler)
        self.ext_port = self.ext_server.server_address[1]
        self.ext_url = f"http://127.0.0.1:{self.ext_port}"

        class MainHandler(BaseHTTPRequestHandler):
            def log_message(self, fmt: str, *a: Any) -> None:
                return

            def _send_json(self, status: int, obj: Any, extra_headers: dict[str, str] | None = None) -> None:
                raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(raw)))
                for k, v in (extra_headers or {}).items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> bytes:
                length = int(self.headers.get("Content-Length", "0") or "0")
                return self.rfile.read(length) if length > 0 else b""

            def _handle(self, method: str) -> None:
                parsed = urlsplit(self.path)
                path = parsed.path
                qs = {k: v[-1] for k, v in parse_qs(parsed.query).items()}
                body = self._read_body()

                # Health & public
                if method == "GET" and path == "/mcp/health":
                    self._send_json(200, {"status": "ok", "server": "bbs-archive-search"})
                    return
                if method == "GET" and path == "/api/health":
                    self._send_json(200, {"status": "ok"})
                    return
                if method == "GET" and path == "/api/config":
                    self._send_json(200, {"siteName": "河畔志", "defaultFeed": "main"})
                    return
                if method == "GET" and path == "/api/taxonomy":
                    self._send_json(200, {"categories": [{"name": "故事", "count": 5}], "tags": []})
                    return

                # Account / Auth / Admin
                if method == "GET" and path == "/oauth/userinfo":
                    self._send_json(200, {"sub": "7", "username": "alice", "scope": "read write", "roles": ["wiki_admin"], "active": True})
                    return
                if method == "GET" and path == "/api/account/keys":
                    self._send_json(200, {"keys": [{"id": 3, "name": "ci", "prefix": "fuk_abcd", "scopes": ["read", "write"]}]})
                    return
                if method == "POST" and path == "/api/account/keys":
                    j = json.loads(body)
                    self._send_json(201, {"key": "fuk_CreatedParityKey", "item": {"id": 4, "name": j["name"], "scopes": j["scopes"]}})
                    return
                if method == "POST" and path == "/api/account/keys/revoke":
                    j = json.loads(body)
                    self._send_json(200, {"ok": True, "revoked_id": j["id"]})
                    return
                if method == "GET" and path == "/api/admin/users":
                    self._send_json(200, {"users": [{"id": 1, "username": "admin", "active": True, "roles": ["account_admin"]}]})
                    return
                if method == "POST" and path == "/api/admin/users/update":
                    j = json.loads(body)
                    if j.get("user_id") == 1 and j.get("active") is False:
                        self._send_json(409, {"error": "LAST_ADMIN_PROTECTED", "message": "Cannot deactivate last admin"})
                        return
                    self._send_json(200, {"user": {"id": j["user_id"], "active": j.get("active", True), "roles": j.get("add_roles", [])}})
                    return
                if method == "POST" and path == "/api/admin/invites":
                    j = json.loads(body)
                    self._send_json(201, {"codes": ["INV-1", "INV-2"], "count": j["count"], "label": j.get("label", "")})
                    return
                if method == "GET" and path == "/api/admin/audit":
                    self._send_json(200, [{"actor": "admin", "action": "save", "targetId": "a1", "detail": "", "createdAt": "2026-01-01"}])
                    return

                # ExitCode matrix probe
                if method == "GET" and path.startswith("/api/status/"):
                    st = int(path.rsplit("/", 1)[-1])
                    if st == 400:
                        self._send_json(400, {"error": {"code": "VALIDATION_FAILED", "message": "Bad input"}})
                    elif st == 401:
                        self._send_json(401, {"error": "UNAUTHENTICATED", "message": "Bad token"})
                    elif st == 403:
                        self._send_json(403, {"error": {"code": "ROLE_REQUIRED", "requiredRole": "wiki_admin", "message": "Need role"}})
                    elif st == 404:
                        self._send_json(404, {"error": "NOT_FOUND", "message": "Not found"})
                    elif st == 409:
                        self._send_json(409, {"error": {"code": "VERSION_CONFLICT", "message": "Version mismatch"}})
                    elif st == 429:
                        self._send_json(429, {"error": "RATE_LIMITED", "message": "Too many"}, {"Retry-After": "30"})
                    elif st == 503:
                        self._send_json(503, {"error": "database_busy", "message": "Busy"})
                    else:
                        self._send_json(500, {"error": "INTERNAL", "message": "Boom"})
                    return

                # BBS discovery, search, thread, attachment, bookmarks, progress
                if method == "GET" and path == "/api/latest":
                    self._send_json(200, [{"thread_id": 1001, "forum_name": "程序员之家", "subject": "Go vs Python", "author": "alice", "reply_count": 12, "latest_post_at": 1700000100}])
                    return
                if method == "GET" and path == "/api/hot":
                    self._send_json(200, [{"thread_id": 2002, "forum_name": "水手之家", "subject": "热帖", "author": "bob", "reply_count": 88, "latest_post_at": 1700000200}])
                    return
                if method == "GET" and path == "/api/forums":
                    self._send_json(200, {"forums": [{"forum_id": 25, "forum_name": "水手之家", "thread_count": 100, "reply_count": 500, "latest_post_at": 1700000300}], "has_more": False})
                    return
                if method == "GET" and path == "/api/search":
                    q = qs.get("q", "")
                    if q == "timeout_case":
                        self._send_json(200, {"query": q, "timed_out": True, "partial": True, "results": []})
                        return
                    if qs.get("group_by") == "thread":
                        self._send_json(
                            200,
                            {
                                "query": q,
                                "group_by": "thread",
                                "filters": {"exclude_forum_ids": [55, 61]},
                                "has_more": False,
                                "total_estimate": 2,
                                "total_is_exact": True,
                                "total_relation": "eq",
                                "total_unit": "threads",
                                "results": [
                                    {
                                        "thread_id": 1906725,
                                        "sequence_no": 1,
                                        "subject": "李乐民院士",
                                        "author": "op",
                                        "forum_id": 25,
                                        "forum_name": "水手之家",
                                        "posted_at": 1608607942,
                                        "excerpt": "[b]致敬[/b]&nbsp;老师",
                                        "match_count": 5,
                                    }
                                ],
                            },
                        )
                        return
                    self._send_json(
                        200,
                        {
                            "query": q,
                            "has_more": False,
                            "results": [
                                {"thread_id": 1906725, "sequence_no": 8, "subject": "李乐民院士", "author": "water", "forum_id": 25, "forum_name": "水手之家", "posted_at": 1608609000, "excerpt": "顶一下"},
                                {"thread_id": 88888, "sequence_no": 1, "subject": "二手", "author": "s", "forum_id": 61, "forum_name": "二手专区", "posted_at": 1608608500, "excerpt": "转卖"},
                                {"thread_id": 1906725, "sequence_no": 1, "subject": "李乐民院士", "author": "op", "forum_id": 25, "forum_name": "水手之家", "posted_at": 1608607942, "excerpt": "[b]李乐民[/b]&nbsp;事迹", "title_matched": True},
                            ],
                        },
                    )
                    return

                if method == "GET" and path == "/api/threads/101":
                    posts = [
                        {"source_post_id": f"p{seq}", "sequence_no": seq, "author": "op" if seq in (1, 15) else f"u{seq}", "author_id": 10 if seq in (1, 15) else 20 + seq, "posted_at": 1608607942 + seq, "content": f"主楼 [b]加粗[/b] [attach]77[/attach]" if seq == 1 else f"第{seq}楼回复"}
                        for seq in list(range(1, 5)) + list(range(10, 20))
                    ]
                    off = int(qs.get("offset", "0"))
                    lim = int(qs.get("limit", "100"))
                    batch = posts[off : off + lim]
                    nxt = off + len(batch)
                    has_more = nxt < len(posts)
                    self._send_json(
                        200,
                        {
                            "thread": {"thread_id": 101, "subject": "测试帖", "author": "op", "author_id": 10, "forum_name": "水手之家", "created_at": 1608607942},
                            "offset": off,
                            "limit": lim,
                            "post_count": len(posts),
                            "returned_post_count": len(batch),
                            "complete": not has_more,
                            "has_more": has_more,
                            "next_offset": nxt if has_more else None,
                            "posts": batch,
                        },
                    )
                    return
                if method == "GET" and path == "/api/threads/102":
                    self._send_json(404, {"error": "not_found", "message": "Thread 102 missing"})
                    return
                if method == "GET" and path == "/api/thread/101/media":
                    self._send_json(200, {"thread_id": 101, "has_more": False, "items": []})
                    return
                if method == "GET" and path == "/api/attachment/77":
                    self._send_json(200, {"attachment_id": 77, "filename": "doc.pdf", "content_type": "application/pdf", "url": "https://cdn.example/doc.pdf", "byte_count": 2048})
                    return
                if method == "GET" and path == "/attachment/77":
                    self.send_response(302)
                    self.send_header("Location", f"{parent.ext_url}/presigned/77.bin")
                    self.end_headers()
                    return
                if method == "GET" and path == "/bookmarks/export":
                    if qs.get("format") == "markdown":
                        raw = b"# Bookmarks\n"
                        self.send_response(200)
                        self.send_header("Content-Type", "text/markdown")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    self._send_json(200, {"total": 1, "bookmarks": [{"thread_id": 101, "type": "thread", "title": "测试帖"}]})
                    return
                if method == "POST" and path == "/api/bookmarks/toggle":
                    j = json.loads(body)
                    self._send_json(200, {"ok": True, "bookmarked": True, **j})
                    return
                if method == "POST" and path == "/api/read-progress/sync":
                    j = json.loads(body)
                    self._send_json(200, {"ok": True, "accepted": len(j.get("entries", []))})
                    return

                # Wiki endpoints
                if method == "GET" and path == "/api/artifacts":
                    cur = qs.get("cursor")
                    if not cur:
                        self._send_json(200, {"items": [{"id": "a1", "slug": "s1", "title": "条目一"}], "total": 2, "nextCursor": "c2"})
                    else:
                        self._send_json(200, {"items": [{"id": "a2", "slug": "s2", "title": "条目二"}], "total": 2, "nextCursor": None})
                    return
                if method == "GET" and path == "/api/admin/artifacts/old-slug":
                    self._send_json(200, {"id": "art-1", "version": 3, "format": "long", "title": "旧标题", "content": "旧正文", "status": "published", "tags": ["旧"], "coverUrl": "https://x/old.png", "coverMediaId": "", "attachmentIds": []})
                    return
                if method == "PUT" and path == "/api/admin/artifacts/art-1":
                    j = json.loads(body)
                    if j.get("version") != 3:
                        self._send_json(409, {"error": {"code": "VERSION_CONFLICT", "message": "Version mismatch"}})
                        return
                    self._send_json(200, {"id": "art-1", "version": 4, "title": j.get("title"), "coverMediaId": j.get("coverMediaId", ""), "coverUrl": j.get("coverUrl", ""), "tags": j.get("tags", [])})
                    return
                if method == "POST" and path == "/api/admin/media":
                    part_count = body.count(b'name="files"; filename="img_')
                    with parent.lock:
                        parent.media_upload_batches.append(part_count)
                    items = [{"id": f"m-{i}", "originalName": f"img_{i}.png", "mimeType": "image/png", "size": 10} for i in range(part_count)]
                    self._send_json(201, {"items": items})
                    return
                if method == "POST" and path == "/api/admin/imports/preview":
                    self._send_json(200, {"id": "prev-1", "rows": [{"row": 1, "action": "create", "errors": []}], "counts": {"create": 1, "update": 0, "skip": 0, "error": 0}, "canCommit": True})
                    return
                if method == "POST" and path == "/api/admin/imports/prev-1/commit":
                    self._send_json(200, {"create": 1, "update": 0, "skip": 0, "error": 0})
                    return

                # CLI updater manifest
                if method == "GET" and path == "/cli/version.json":
                    m: dict[str, Any] = {
                        "version": "0.3.0",
                        "wheel_url": f"http://{self.headers['Host']}/cli/fuckuestc_cli-0.3.0-py3-none-any.whl",
                        "install_script_url": f"http://{self.headers['Host']}/cli/install.sh",
                    }
                    if parent.manifest_sha256 is not None:
                        m["sha256"] = parent.manifest_sha256
                    self._send_json(200, m)
                    return

                self._send_json(404, {"error": "NOT_FOUND", "message": f"Unhandled {method} {path}"})

            def do_GET(self) -> None:
                self._handle("GET")

            def do_POST(self) -> None:
                self._handle("POST")

            def do_PUT(self) -> None:
                self._handle("PUT")

            def do_DELETE(self) -> None:
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), MainHandler)
        self.port = self.server.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        self._threads = [
            threading.Thread(target=self.server.serve_forever, daemon=True),
            threading.Thread(target=self.ext_server.serve_forever, daemon=True),
        ]
        for t in self._threads:
            t.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.ext_server.shutdown()
        self.ext_server.server_close()


@pytest.fixture(scope="module")
def parity_server():
    srv = _ParityMockServer()
    yield srv
    srv.close()


def test_python_vs_go_100_percent_contract_parity(tmp_path: Path, parity_server: _ParityMockServer) -> None:
    go_bin = _resolve_go_bin()
    if go_bin is None:
        pytest.skip(f"Go binary not found at {DEFAULT_GO_BIN} (build via Docker first)")
    assert PYTHON_BIN.is_file(), f"Python fu binary not found at {PYTHON_BIN}"

    def make_env(cfg_dir: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(tmp_path / "home"),
            "FUCKUESTC_CONFIG_DIR": str(cfg_dir),
            "FUCKUESTC_TOKEN": "fuk_parity_token_123456",
            "FUCKUESTC_ACCOUNT_URL": parity_server.url,
            "FUCKUESTC_BBS_URL": parity_server.url,
            "FUCKUESTC_WIKI_URL": parity_server.url,
            "FUCKUESTC_NO_PROXY": "1",
            "FUCKUESTC_NO_UPDATE_CHECK": "1",
        }
        if extra:
            env.update(extra)
        return env

    def assert_json_parity(args: list[str], *, expected_rc: int = 0, extra_env: dict[str, str] | None = None, stdin_text: str | None = None) -> tuple[Any, Any]:
        py_dir = tmp_path / f"py-{abs(hash(tuple(args))) % 100000}"
        go_dir = tmp_path / f"go-{abs(hash(tuple(args))) % 100000}"
        py_res = _run_bin(PYTHON_BIN, args, env=make_env(py_dir, extra_env), stdin_text=stdin_text)
        go_res = _run_bin(go_bin, args, env=make_env(go_dir, extra_env), stdin_text=stdin_text)
        assert py_res.returncode == expected_rc, f"Python rc={py_res.returncode} args={args} stderr={py_res.stderr}"
        assert go_res.returncode == expected_rc, f"Go rc={go_res.returncode} args={args} stderr={go_res.stderr}"
        if expected_rc == 0 or (expected_rc == 8 and py_res.stdout.strip().startswith("{")):
            py_j = json.loads(py_res.stdout)
            go_j = json.loads(go_res.stdout)
            assert go_j == py_j, f"JSON mismatch for args={args}\nPY: {py_j}\nGO: {go_j}"
            return py_j, go_j
        return py_res.stderr, go_res.stderr

    # 1. --version exact string parity
    for exe in (PYTHON_BIN, go_bin):
        r = _run_bin(exe, ["--version"], env=make_env(tmp_path / "ver"))
        assert r.returncode == 0
        assert r.stdout.strip() == "fu (fuckuestc-cli) 0.2.0"

    # 2. Core health, config, auth, admin
    assert_json_parity(["bbs", "health", "--json"])
    assert_json_parity(["wiki", "health", "--json"])
    assert_json_parity(["wiki", "config", "--json"])
    assert_json_parity(["wiki", "taxonomy", "--json"])
    assert_json_parity(["auth", "whoami", "--json"])
    assert_json_parity(["auth", "key", "list", "--json"])
    assert_json_parity(["auth", "key", "create", "--name", "bot", "--scope", "read write", "--expires", "90d", "--json"])
    assert_json_parity(["auth", "key", "revoke", "4", "--json"])
    assert_json_parity(["admin", "users", "list", "--json"])
    assert_json_parity(["admin", "users", "update", "2", "--active", "--add-role", "wiki_admin", "--json"])
    assert_json_parity(["admin", "users", "update", "1", "--inactive", "--json"], expected_rc=6)
    assert_json_parity(["admin", "invites", "create", "--count", "2", "--label", "batch", "--json"])

    # 3. Exhaustive ExitCode 0..8 matrix
    for status, code in [(400, 2), (401, 3), (403, 4), (404, 5), (409, 6), (429, 7), (503, 8), (500, 1)]:
        assert_json_parity(["--retries", "0", "api", "wiki", "GET", f"/api/status/{status}"], expected_rc=code)

    # 4. BBS discovery, search (native + fallback + timeout exit 8 + clean + hoisting), thread read + floors + attachments + batch partial 404
    assert_json_parity(["bbs", "latest", "--json"])
    assert_json_parity(["bbs", "hot", "--window", "7d", "--json"])
    assert_json_parity(["bbs", "forums", "--json"])
    assert_json_parity(["bbs", "search", "李乐民", "--group-by", "thread", "--exclude-forum-id", "61,55", "--clean", "--json"])
    assert_json_parity(["bbs", "search", "李乐民", "--group-by", "thread", "--per-thread", "2", "--exclude-forum-id", "61", "--clean", "--json"])
    assert_json_parity(["bbs", "search", "timeout_case", "--json"], expected_rc=8)
    assert_json_parity(["bbs", "thread", "read", "101", "--floors", "1,14-16", "--clean", "--with-attachments", "--json"])
    assert_json_parity(["bbs", "thread", "read", "101", "--only-op", "--json"])
    assert_json_parity(["bbs", "thread", "read", "101", "102", "--json"], expected_rc=8)
    assert_json_parity(["bbs", "bookmark", "list", "--json"])
    assert_json_parity(["bbs", "bookmark", "toggle", "101", "--json"])
    assert_json_parity(["bbs", "progress", "sync", "--thread-id", "101", "--last-floor", "15", "--last-read-ts", "1700000000", "--json"])

    # 5. Global flag hoisting & subcommand collision safety
    assert_json_parity(["bbs", "bookmark", "export", "--format", "markdown", "-f", "json"])
    assert_json_parity(["--format", "plain", "bbs", "bookmark", "export", "--format", "markdown", "-f", "json"])
    assert_json_parity(["wiki", "artifact", "list", "--format", "long", "--all", "-f", "json"])

    # 6. Cross-origin 302 redirect strips Authorization header in both Python and Go
    parity_server.external_auth_headers.clear()
    for name, exe in (("py", PYTHON_BIN), ("go", go_bin)):
        dl = tmp_path / f"att-{name}.bin"
        r = _run_bin(exe, ["bbs", "attachment", "download", "77", "-o", str(dl), "--json"], env=make_env(tmp_path / f"dl-{name}"))
        assert r.returncode == 0, f"{name} download failed: {r.stderr}"
        assert dl.read_bytes() == b"EXTERNAL_CDN_BYTES"
    assert parity_server.external_auth_headers == [None, None]

    # 7. Wiki artifact patch (--auto-version, 409 conflict), 25-file media batching (20+5), import run abort vs --yes
    assert_json_parity(["wiki", "artifact", "patch", "old-slug", "--auto-version", "--title", "新标题", "--cover-media-id", "m9", "--json"])
    assert_json_parity(["wiki", "artifact", "patch", "old-slug", "--version", "1", "--title", "冲突", "--json"], expected_rc=6)
    assert_json_parity(["wiki", "audit", "--limit", "1", "--json"])

    media_files = []
    for i in range(25):
        p = tmp_path / f"img_{i:02d}.png"
        p.write_bytes(b"\x89PNG\r\n\x1a\n" + f"d{i}".encode())
        media_files.append(str(p))
    parity_server.media_upload_batches.clear()
    for name, exe in (("py", PYTHON_BIN), ("go", go_bin)):
        r = _run_bin(exe, ["wiki", "media", "upload", *media_files, "--json"], env=make_env(tmp_path / f"med-{name}"))
        assert r.returncode == 0, f"{name} media upload failed: {r.stderr}"
        assert len(json.loads(r.stdout)["items"]) == 25
    assert parity_server.media_upload_batches == [20, 5, 20, 5]

    imp = tmp_path / "imp.json"
    imp.write_text('[{"title":"t","content":"c"}]', encoding="utf-8")
    assert_json_parity(["wiki", "import", "run", str(imp), "--json"], expected_rc=2)
    assert_json_parity(["wiki", "import", "run", str(imp), "--yes", "--json"], expected_rc=0)

    # 8. Fail-closed SHA-256 upgrade check & missing SHA-256 rejection
    parity_server.manifest_sha256 = hashlib.sha256(parity_server.wheel_bytes).hexdigest()
    assert_json_parity(["upgrade", "--check", "--json"])
    parity_server.manifest_sha256 = None
    assert_json_parity(["upgrade", "--json"], expected_rc=1)


def test_python_vs_go_86_leaf_command_tree_parity() -> None:
    import re
    from typer.main import get_command
    from fuckuestc_cli.main import app

    go_bin = _resolve_go_bin()
    if go_bin is None:
        pytest.skip(f"Go binary not found at {DEFAULT_GO_BIN}")

    root = get_command(app)
    py_leaves: set[str] = set()

    def walk_py(cmd: Any, prefix: tuple[str, ...] = ()) -> None:
        if hasattr(cmd, "list_commands"):
            for name in cmd.list_commands(None):
                walk_py(cmd.get_command(None, name), prefix + (name,))
        else:
            py_leaves.add(" ".join(prefix))

    walk_py(root)

    go_leaves: set[str] = set()

    def walk_go(prefix: tuple[str, ...] = ()) -> None:
        p = subprocess.run([str(go_bin), *prefix, "--help"], capture_output=True, text=True, check=True)
        in_cmds = False
        subs: list[str] = []
        for line in p.stdout.splitlines():
            if line.strip() == "Available Commands:":
                in_cmds = True
                continue
            if in_cmds:
                if not line.strip():
                    in_cmds = False
                    continue
                m = re.match(r"^\s{2}([a-z0-9-]+)\s+", line)
                if m and m.group(1) != "help":
                    subs.append(m.group(1))
        if not subs:
            go_leaves.add(" ".join(prefix))
        else:
            for s in subs:
                walk_go(prefix + (s,))

    walk_go()
    assert len(py_leaves) == 86
    assert go_leaves == py_leaves

