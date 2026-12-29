"""Unit tests for BBCode cleaning, BBS timestamps, global -f/--format hoisting, and pooled HTTP/refresh."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import json
from pathlib import Path
import threading
import time
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from fuckuestc_cli.bbcode import (
    bbcode_to_markdown,
    bbcode_to_plain,
    enrich_timestamp_iso,
    extract_attachment_ids,
    extract_attachment_refs,
    format_bbs_iso,
    format_bbs_timestamp,
)
from fuckuestc_cli.config import ProfileConfig
from fuckuestc_cli.credentials import StoredCredentials, save_credentials
from fuckuestc_cli.errors import ExitCode
from fuckuestc_cli.http_client import RestClient, set_test_sleep, set_test_transport
from fuckuestc_cli.main import app
from fuckuestc_cli.output import emit_output

runner = CliRunner()


@pytest.fixture(autouse=True)
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_dir = tmp_path / "cfg"
    monkeypatch.setenv("FUCKUESTC_CONFIG_DIR", str(cfg_dir))
    monkeypatch.setenv("FUCKUESTC_TOKEN", "fuk_unit_hoist_token")
    monkeypatch.setenv("FUCKUESTC_BBS_URL", "https://bbs.fuckuestc.com")
    monkeypatch.setenv("FUCKUESTC_WIKI_URL", "https://fuckuestc.com")
    monkeypatch.setenv("FUCKUESTC_ACCOUNT_URL", "https://account.fuckuestc.com")
    set_test_sleep(lambda _s: None)
    yield cfg_dir
    set_test_transport(None)
    set_test_sleep(None)


def test_bbcode_cleaning_markdown_plain_code_and_attachments() -> None:
    sample = (
        "[quote][size=2][url=forum.php?mod=redirect&goto=findpost&pid=29584321&ptid=1832721]"
        "[color=#999999]helaso 发表于 2020-12-22 11:32[/color][/url][/size]\r\n"
        "引用&nbsp;第一行\r\n引用第二行[/quote]\r\n"
        "[i=s] 本帖最后由 helaso 于 2020-12-22 12:00 编辑 [/i]\r\n"
        "正文[b]加粗[/b]与[url=https://example.com/a]链接[/url] "
        "[attach]2379966[/attach] ![](i:2677669)\r\n"
        "[code=python]\r\nprint('[attach]999999[/attach]')\r\n[/code]\r\n"
        "[list][*]第一项[*]第二项[/list]"
    )

    md = bbcode_to_markdown(sample)
    assert "[quote]" not in md
    assert "[size=2]" not in md
    assert "[color=" not in md
    assert "forum.php?" not in md
    assert "&nbsp;" not in md
    assert "\r" not in md
    assert "> helaso 发表于 2020-12-22 11:32" in md
    assert "> 引用 第一行" in md
    assert "*本帖最后由 helaso 于 2020-12-22 12:00 编辑*" in md
    assert "**加粗**" in md
    assert "[链接](https://example.com/a)" in md
    assert "[附件 #2379966]" in md
    assert "[附件 #2677669]" in md
    assert "```python\nprint('[attach]999999[/attach]')\n```" in md
    assert "- 第一项" in md and "- 第二项" in md

    plain = bbcode_to_plain(sample)
    assert "[quote]" not in plain
    assert "**" not in plain
    assert "forum.php?" not in plain
    assert "&nbsp;" not in plain
    assert "> helaso 发表于 2020-12-22 11:32" in plain
    assert "正文加粗与链接 (https://example.com/a)" in plain
    assert "[附件 #2379966]" in plain

    # Code block fake [attach]999999[/attach] must NOT be extracted
    assert extract_attachment_ids(sample) == [2379966, 2677669]
    assert extract_attachment_refs(sample) == [
        {"attachment_id": 2379966, "source": "attach"},
        {"attachment_id": 2677669, "source": "inline_image"},
    ]

    # Truncated unclosed excerpt BBCode strips dangling tags cleanly
    truncated = "[quote][size=2][url=forum.php?mod=redirect&goto=findpost]未闭合摘要"
    assert bbcode_to_plain(truncated) == "未闭合摘要"

    # ReDoS guard: unclosed [i=s] and [postbg] with long whitespace finish in linear time
    t0 = time.monotonic()
    assert bbcode_to_markdown("[i=s]" + " " * 5000 + "x") == "x"
    assert bbcode_to_markdown("[postbg]" + " " * 5000 + "x") == "[postbg]" + " " * 5000 + "x"
    assert (time.monotonic() - t0) < 0.25


def test_bbs_timestamp_formatting_and_markdown_table_epochs(capsys: pytest.CaptureFixture[str]) -> None:
    ts = 1608607942  # 2020-12-22 11:32:22 +08:00
    assert format_bbs_timestamp(ts) == "2020-12-22 11:32"
    assert format_bbs_iso(ts) == "2020-12-22T11:32:22+08:00"
    assert format_bbs_timestamp(ts * 1000) == "2020-12-22 11:32"
    assert format_bbs_iso(None) is None

    enriched = enrich_timestamp_iso({"posted_at": ts, "author": "helaso"})
    assert enriched["posted_at"] == ts
    assert enriched["posted_at_iso"] == "2020-12-22T11:32:22+08:00"

    # Generic output.py markdown rendering formats *_at epoch fields as human time,
    # while json leaves raw integers untouched.
    expected_local = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
    emit_output(
        [{"thread_id": 1, "latest_post_at": ts}],
        effective_format="markdown",
        columns=[("thread_id", "Thread ID"), ("latest_post_at", "Latest Post")],
    )
    md_out = capsys.readouterr().out
    assert expected_local in md_out
    assert str(ts) not in md_out

    emit_output(
        [{"thread_id": 1, "latest_post_at": ts}],
        effective_format="json",
        columns=[("thread_id", "Thread ID"), ("latest_post_at", "Latest Post")],
    )
    assert json.loads(capsys.readouterr().out)[0]["latest_post_at"] == ts


def test_global_format_flag_hoisting_and_subcommand_collision_safety(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/search":
            return httpx.Response(
                200,
                json={
                    "query": "李乐民",
                    "has_more": False,
                    "results": [
                        {
                            "thread_id": 1906725,
                            "sequence_no": 1,
                            "subject": "李乐民院士",
                            "author": "alice",
                            "forum_name": "水手之家",
                            "posted_at": 1608607942,
                            "excerpt": "[b]致敬[/b]",
                        }
                    ],
                },
            )
        if req.url.path == "/api/threads/12":
            return httpx.Response(
                200,
                json={
                    "thread": {"thread_id": 12, "subject": "测试帖", "author": "op"},
                    "complete": True,
                    "has_more": False,
                    "posts": [
                        {"sequence_no": 1, "author": "op", "posted_at": 1608607942, "content": "含 -f 关键词"},
                        {"sequence_no": 2, "author": "u2", "posted_at": 1608607950, "content": "无关回复"},
                    ],
                },
            )
        if req.url.path == "/api/artifacts":
            assert req.url.params.get("format") == "long"
            return httpx.Response(200, json={"items": [{"id": "a1", "title": "条目一"}], "total": 1})
        if req.url.path == "/api/admin/artifacts" and req.method == "POST":
            body = json.loads(req.content)
            return httpx.Response(201, json={"id": "new-1", "title": body["title"]})
        if req.url.path == "/bookmarks/export":
            assert req.url.params.get("format") == "markdown"
            return httpx.Response(200, text="# 收藏导出\n")
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    set_test_transport(httpx.MockTransport(handler))

    # 1. `-f plain` and `--format=markdown` work AFTER subcommands that don't own them
    r1 = runner.invoke(app, ["bbs", "search", "李乐民", "--limit", "1", "-f", "plain"])
    assert r1.exit_code == 0, r1.output
    assert r1.stdout.strip() == "1906725"

    r2 = runner.invoke(app, ["bbs", "search", "李乐民", "--limit", "1", "--format=markdown"])
    assert r2.exit_code == 0, r2.output
    assert "# BBS Search Results: 李乐民" in r2.stdout
    assert "**致敬**" in r2.stdout

    # 2. Subcommand owning `--format` (wiki artifact list / bbs bookmark export) keeps `--format`
    #    while still allowing `-f json` at the end!
    r3 = runner.invoke(app, ["wiki", "artifact", "list", "--format", "long", "-f", "json"])
    assert r3.exit_code == 0, r3.output
    assert json.loads(r3.stdout)["items"][0]["id"] == "a1"

    r4 = runner.invoke(app, ["bbs", "bookmark", "export", "--format", "markdown", "-f", "json"])
    assert r4.exit_code == 0, r4.output
    assert json.loads(r4.stdout)["format"] == "markdown"

    # 3. Subcommand owning `-f/--file` (`wiki artifact create -f spec.json`) preserves both root `-f` and subcommand `-f`
    spec = tmp_path / "spec.json"
    spec.write_text(json.dumps({"title": "测试条目", "content": "正文"}), encoding="utf-8")
    r5 = runner.invoke(app, ["-f", "json", "wiki", "artifact", "create", "-f", str(spec)])
    assert r5.exit_code == 0, r5.output
    assert json.loads(r5.stdout)["title"] == "测试条目"

    # 4. Leaf value option whose argument happens to be `-f` (`--match -f`) is NOT mistakenly hoisted!
    r6 = runner.invoke(app, ["bbs", "thread", "read", "12", "--match", "-f", "--json"])
    assert r6.exit_code == 0, r6.output
    posts = json.loads(r6.stdout)["posts"]
    assert len(posts) == 1
    assert posts[0]["sequence_no"] == 1

    # 5. Trailing hoisted `-f json` overrides earlier prefix `--format plain` (no precedence reversal!)
    r7 = runner.invoke(app, ["--format", "plain", "bbs", "bookmark", "export", "--format", "markdown", "-f", "json"])
    assert r7.exit_code == 0, r7.output
    assert json.loads(r7.stdout)["format"] == "markdown"


def test_cli_context_lazy_client_is_thread_safe(tmp_path: Path) -> None:
    from fuckuestc_cli.context import build_cli_context

    ctx = build_cli_context(config_dir=tmp_path)
    try:
        with ThreadPoolExecutor(max_workers=8) as pool:
            clients = list(pool.map(lambda _: ctx.client, range(16)))
        assert len({id(c) for c in clients}) == 1
    finally:
        ctx.close()


def test_rest_client_reuses_pooled_client_and_serializes_concurrent_401_refresh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg_dir = tmp_path / "refresh-cfg"
    monkeypatch.delenv("FUCKUESTC_TOKEN", raising=False)
    save_credentials(
        "prod",
        StoredCredentials(
            access_token="expired_tok_001",
            refresh_token="refresh_tok_001",
            token_endpoint="https://account.fuckuestc.com/oauth/token",
        ),
        cfg_dir,
    )

    lock = threading.Lock()
    refresh_calls = 0
    seen_data_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls, seen_data_calls
        if req.url.path == "/oauth/token":
            time.sleep(0.03)
            with lock:
                refresh_calls += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "fresh_tok_002",
                    "refresh_token": "refresh_tok_002",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                },
            )
        if req.url.path.startswith("/api/threads/"):
            with lock:
                seen_data_calls += 1
            if req.headers.get("Authorization") != "Bearer fresh_tok_002":
                return httpx.Response(401, json={"error": "invalid_token"})
            tid = int(req.url.path.rsplit("/", 1)[-1])
            return httpx.Response(200, json={"thread": {"thread_id": tid}, "posts": []})
        raise AssertionError(f"Unexpected request: {req.url}")

    transport = httpx.MockTransport(handler)
    client = RestClient(
        profile_name="prod",
        profile=ProfileConfig(),
        config_dir=cfg_dir,
        transport=transport,
        sleep_fn=lambda _s: None,
    )
    try:
        # 1. Connection pool returns the exact same httpx.Client across requests
        c1 = client._get_pooled_client("https://bbs.fuckuestc.com/api/threads/1")
        c2 = client._get_pooled_client("https://bbs.fuckuestc.com/api/threads/2")
        assert c1 is c2

        # 2. 4 concurrent threads hitting 401 trigger exactly ONE OAuth refresh rotation
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(
                pool.map(
                    lambda tid: client.request_json("bbs", "GET", f"/api/threads/{tid}"),
                    [101, 102, 103, 104],
                )
            )
        assert [r["thread"]["thread_id"] for r in results] == [101, 102, 103, 104]
        assert refresh_calls == 1
        assert seen_data_calls >= 5
    finally:
        client.close()
        assert c1.is_closed


def test_lazy_loading_imports_and_root_help_commands() -> None:
    import subprocess
    import sys

    probe = (
        "import sys, fuckuestc_cli._entry; "
        "assert 'typer' not in sys.modules; "
        "assert 'httpx' not in sys.modules; "
        "assert 'rich' not in sys.modules; "
        "import fuckuestc_cli.main; "
        "assert 'httpx' not in sys.modules; "
        "assert 'rich' not in sys.modules; "
        "assert 'fuckuestc_cli.commands.bbs' not in sys.modules; "
        "assert 'fuckuestc_cli.commands.wiki' not in sys.modules; "
        "print('OK')"
    )
    proc = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "OK"

    res_help = runner.invoke(app, ["--help"])
    assert res_help.exit_code == 0, res_help.output
    for cmd_name in ("admin", "api", "auth", "bbs", "completion", "config", "upgrade", "wiki"):
        assert cmd_name in res_help.stdout

