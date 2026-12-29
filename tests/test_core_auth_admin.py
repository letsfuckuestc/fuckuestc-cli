"""Comprehensive unit tests for cli-core: config, credentials, HTTP client, OAuth PKCE/Device, auth, admin, api, completion, and ExitCode 0..8."""

from __future__ import annotations

import base64
from collections.abc import Callable
from datetime import datetime
import hashlib
import json
from pathlib import Path
import stat
import subprocess
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit
import urllib.request

import httpx
import pytest
from typer.testing import CliRunner

from fuckuestc_cli import __version__
from fuckuestc_cli.config import (
    DEFAULT_ACCOUNT_URL,
    DEFAULT_BBS_URL,
    DEFAULT_WIKI_URL,
)
from fuckuestc_cli.context import build_cli_context
from fuckuestc_cli.credentials import (
    StoredCredentials,
    load_credentials,
    save_credentials,
)
from fuckuestc_cli.errors import CliError, ExitCode
from fuckuestc_cli.http_client import set_test_sleep, set_test_transport
from fuckuestc_cli.main import app
from fuckuestc_cli.oauth_flow import (
    set_test_browser_opener,
    should_use_browser_pkce,
)
from fuckuestc_cli.output import emit_output
from fuckuestc_cli.updater import (
    parse_version,
    save_update_cache,
    set_test_auto_update_check,
)


def _combined_err(result: Any) -> str:
    stderr = getattr(result, "stderr", "") or ""
    output = getattr(result, "output", "") or ""
    return f"{stderr}\n{output}"


# ---------------------------------------------------------------------------
# 1. Config, Profiles, Env Precedence, Permissions (0700 / 0600) & Redaction
# ---------------------------------------------------------------------------


def test_default_prod_profile_and_config_crud(
    cli_runner: CliRunner, config_dir: Path
) -> None:
    # Default config show (non-TTY CliRunner defaults to JSON automatically!)
    res = cli_runner.invoke(app, ["config", "show"])
    assert res.exit_code == ExitCode.OK
    shown = json.loads(res.stdout)
    assert shown["current_profile"] == "prod"
    assert shown["account_url"] == DEFAULT_ACCOUNT_URL
    assert shown["wiki_url"] == DEFAULT_WIKI_URL
    assert shown["bbs_url"] == DEFAULT_BBS_URL

    # Add a local profile and switch to it
    res_add = cli_runner.invoke(
        app,
        [
            "config",
            "profile",
            "add",
            "local",
            "--account-url",
            "http://account.localhost:8765/",
            "--wiki-url",
            "http://localhost:3001/",
            "--bbs-url",
            "http://bbs.localhost:8765/",
        ],
    )
    assert res_add.exit_code == ExitCode.OK
    added = json.loads(res_add.stdout)
    assert added["profile"]["account_url"] == "http://account.localhost:8765"
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700

    res_use = cli_runner.invoke(app, ["config", "profile", "use", "local"])
    assert res_use.exit_code == ExitCode.OK
    assert json.loads(res_use.stdout)["current_profile"] == "local"

    res_list = cli_runner.invoke(app, ["config", "profile", "list"])
    assert res_list.exit_code == ExitCode.OK
    listed = json.loads(res_list.stdout)
    assert listed["current_profile"] == "local"
    assert {p["name"] for p in listed["items"]} == {"prod", "local"}

    # Set top-level config values
    res_set = cli_runner.invoke(app, ["config", "set", "timeout", "35.5"])
    assert res_set.exit_code == ExitCode.OK
    assert json.loads(res_set.stdout)["value"] == 35.5

    # Removing built-in prod profile fails with ExitCode.USAGE (2)
    res_rm_prod = cli_runner.invoke(app, ["config", "profile", "rm", "prod"])
    assert res_rm_prod.exit_code == ExitCode.USAGE

    # Removing active local profile falls back to prod
    res_rm_local = cli_runner.invoke(app, ["config", "profile", "rm", "local"])
    assert res_rm_local.exit_code == ExitCode.OK
    assert json.loads(res_rm_local.stdout)["current_profile"] == "prod"

    # Using non-existent profile fails with ExitCode.NOT_FOUND (5)
    res_missing = cli_runner.invoke(app, ["config", "profile", "use", "ghost"])
    assert res_missing.exit_code == ExitCode.NOT_FOUND


def test_env_and_flag_precedence_and_0600_credentials(
    cli_runner: CliRunner,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    cred_path = save_credentials(
        "staging",
        StoredCredentials(access_token="fuk_stored_secret_token_123456", scope="read"),
        config_dir,
    )
    assert stat.S_IMODE(config_dir.stat().st_mode) == 0o700
    assert stat.S_IMODE(cred_path.stat().st_mode) == 0o600

    seen_requests: list[tuple[str, str | None]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_requests.append((str(req.url), req.headers.get("Authorization")))
        return httpx.Response(
            200,
            json={"sub": "7", "username": "alice", "scope": "read", "roles": [], "active": True},
        )

    install_mock_transport(handler)

    # Env vars override config.toml defaults
    monkeypatch.setenv("FUCKUESTC_PROFILE", "staging")
    monkeypatch.setenv("FUCKUESTC_ACCOUNT_URL", "https://acc-env.example.com")
    monkeypatch.setenv("FUCKUESTC_WIKI_URL", "https://wiki-env.example.com")
    monkeypatch.setenv("FUCKUESTC_BBS_URL", "https://bbs-env.example.com")

    r1 = cli_runner.invoke(app, ["auth", "whoami"])
    assert r1.exit_code == ExitCode.OK
    assert seen_requests[-1] == (
        "https://acc-env.example.com/oauth/userinfo",
        "Bearer fuk_stored_secret_token_123456",
    )

    # FUCKUESTC_TOKEN overrides stored file token
    monkeypatch.setenv("FUCKUESTC_TOKEN", "fuk_env_override_token_999999")
    r2 = cli_runner.invoke(app, ["auth", "whoami"])
    assert r2.exit_code == ExitCode.OK
    assert seen_requests[-1][1] == "Bearer fuk_env_override_token_999999"

    # CLI flags (--token, --account-url) override env vars
    r3 = cli_runner.invoke(
        app,
        [
            "--token",
            "fuk_cli_flag_token_888888",
            "--account-url",
            "https://acc-flag.example.com",
            "auth",
            "whoami",
        ],
    )
    assert r3.exit_code == ExitCode.OK
    assert seen_requests[-1] == (
        "https://acc-flag.example.com/oauth/userinfo",
        "Bearer fuk_cli_flag_token_888888",
    )


def test_verbose_log_redacts_secrets(
    cli_runner: CliRunner,
    config_dir: Path,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    raw_secret = "fuk_UltraSensitiveSecretValue987654321"
    save_credentials("prod", StoredCredentials(access_token=raw_secret), config_dir)

    install_mock_transport(
        lambda _req: httpx.Response(
            200,
            json={"sub": "1", "username": "root", "scope": "read", "roles": [], "active": True},
        )
    )

    res = cli_runner.invoke(app, ["--verbose", "auth", "whoami"])
    assert res.exit_code == ExitCode.OK
    combined = f"{res.stdout}\n{_combined_err(res)}"
    assert raw_secret not in combined
    assert "[REDACTED]" in _combined_err(res)


# ---------------------------------------------------------------------------
# 2. OAuth Auto-Selection, Loopback PKCE (RFC 8252), and Device Code (RFC 8628)
# ---------------------------------------------------------------------------


def test_login_mode_autoselection_heuristic() -> None:
    assert should_use_browser_pkce({"DISPLAY": ":0"}, stdin_isatty=True) is True
    assert should_use_browser_pkce({"WAYLAND_DISPLAY": "wayland-0"}, stdin_isatty=True) is True
    # SSH disables loopback browser auto-selection
    assert (
        should_use_browser_pkce(
            {"DISPLAY": ":0", "SSH_CONNECTION": "10.0.0.1 5555 10.0.0.2 22"},
            stdin_isatty=True,
        )
        is False
    )
    # Non-TTY stdin disables loopback browser auto-selection
    assert should_use_browser_pkce({"DISPLAY": ":0"}, stdin_isatty=False) is False
    # Headless environment without DISPLAY/WAYLAND_DISPLAY selects Device Code
    assert should_use_browser_pkce({}, stdin_isatty=True) is False


def test_pkce_loopback_login_end_to_end(
    cli_runner: CliRunner,
    config_dir: Path,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    captured_auth: dict[str, str] = {}

    def fake_browser_open(url: str) -> bool:
        parsed = urlsplit(url)
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        captured_auth.update(q)
        cb_url = f"{q['redirect_uri']}?{urlencode({'code': 'pkce_code_xyz', 'state': q['state']})}"

        def _deliver_callback() -> None:
            with urllib.request.urlopen(cb_url, timeout=5) as resp:  # noqa: S310
                assert resp.status == 200

        t = threading.Thread(target=_deliver_callback, daemon=True)
        t.start()
        return True

    set_test_browser_opener(fake_browser_open)

    def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "POST"
        assert req.url.path == "/oauth/token"
        form = {k: v[0] for k, v in parse_qs(req.content.decode("utf-8")).items()}
        assert form["grant_type"] == "authorization_code"
        assert form["client_id"] == "fuckuestc-cli"
        assert form["code"] == "pkce_code_xyz"
        assert form["redirect_uri"] == captured_auth["redirect_uri"]

        # Verify S256 PKCE code_verifier matches code_challenge from /oauth/authorize!
        verifier = form["code_verifier"]
        expected_challenge = (
            base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
            .rstrip(b"=")
            .decode("ascii")
        )
        assert expected_challenge == captured_auth["code_challenge"]
        assert captured_auth["code_challenge_method"] == "S256"
        assert captured_auth["scope"] == "read write account"

        return httpx.Response(
            200,
            json={
                "access_token": "mcp_oauth_pkce_access_111111",
                "refresh_token": "mcp_refresh_pkce_222222",
                "token_type": "Bearer",
                "expires_in": 3600,
                "scope": "read write account",
            },
        )

    install_mock_transport(handler)

    res = cli_runner.invoke(
        app, ["auth", "login", "--browser", "--scope", "read write account", "--json"]
    )
    assert res.exit_code == ExitCode.OK
    out = json.loads(res.stdout)
    assert out["ok"] is True
    assert out["mode"] == "browser"
    assert out["has_refresh_token"] is True

    saved = load_credentials("prod", config_dir)
    assert saved is not None
    assert saved.access_token == "mcp_oauth_pkce_access_111111"
    assert saved.refresh_token == "mcp_refresh_pkce_222222"
    assert saved.scope == "read write account"


def test_device_code_flow_pending_slow_down_then_token(
    cli_runner: CliRunner,
    config_dir: Path,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    recorded_sleeps: list[float] = []
    set_test_sleep(lambda sec: recorded_sleeps.append(sec))

    poll_responses = iter(
        [
            httpx.Response(400, json={"error": "authorization_pending"}),
            httpx.Response(400, json={"error": "slow_down"}),
            httpx.Response(
                200,
                json={
                    "access_token": "mcp_oauth_device_tok_abcdef",
                    "refresh_token": "mcp_refresh_device_tok_123456",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "read write",
                },
            ),
        ]
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/oauth/device_authorization":
            form = {k: v[0] for k, v in parse_qs(req.content.decode("utf-8")).items()}
            assert form["client_id"] == "fuckuestc-cli"
            assert form["scope"] == "read write"
            return httpx.Response(
                200,
                json={
                    "device_code": "mcp_dev_secret_code_001",
                    "user_code": "ABCD-EFGH",
                    "verification_uri": "https://account.fuckuestc.com/device",
                    "verification_uri_complete": "https://account.fuckuestc.com/device?code=ABCD-EFGH",
                    "expires_in": 600,
                    "interval": 5,
                },
            )
        if req.url.path == "/oauth/token":
            form = {k: v[0] for k, v in parse_qs(req.content.decode("utf-8")).items()}
            assert form["grant_type"] == "urn:ietf:params:oauth:grant-type:device_code"
            assert form["device_code"] == "mcp_dev_secret_code_001"
            return next(poll_responses)
        raise AssertionError(f"Unexpected path {req.url.path}")

    install_mock_transport(handler)

    # Notice `--json` placed AFTER subcommand (`fu auth login --device --json`) works seamlessly!
    res = cli_runner.invoke(app, ["auth", "login", "--device", "--json"])
    assert res.exit_code == ExitCode.OK
    challenge = json.loads(res.stdout)
    assert challenge == {
        "verification_uri": "https://account.fuckuestc.com/device",
        "verification_uri_complete": "https://account.fuckuestc.com/device?code=ABCD-EFGH",
        "user_code": "ABCD-EFGH",
        "expires_in": 600,
    }
    # RFC 8628 slow_down MUST increase polling interval by +5s (5 -> 5 -> 10)
    assert recorded_sleeps == [5.0, 5.0, 10.0]

    saved = load_credentials("prod", config_dir)
    assert saved is not None
    assert saved.access_token == "mcp_oauth_device_tok_abcdef"
    assert saved.refresh_token == "mcp_refresh_device_tok_123456"


def test_device_code_rate_limit_429_never_retries(
    cli_runner: CliRunner,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    calls = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "60"},
            json={"error": "rate_limited", "message": "Too many device requests"},
        )

    install_mock_transport(handler)

    res = cli_runner.invoke(app, ["auth", "login", "--device"])
    assert res.exit_code == ExitCode.RATE_LIMITED
    assert calls == 1


def test_token_stdin_status_whoami_and_logout(
    cli_runner: CliRunner,
    config_dir: Path,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    raw_key = "fuk_StdinKeySecret1234567890"
    r_login = cli_runner.invoke(
        app, ["auth", "login", "--token-stdin"], input=f"{raw_key}\n"
    )
    assert r_login.exit_code == ExitCode.OK
    assert stat.S_IMODE((config_dir / "credentials.prod.json").stat().st_mode) == 0o600

    r_status = cli_runner.invoke(app, ["auth", "status"])
    assert r_status.exit_code == ExitCode.OK
    st_json = json.loads(r_status.stdout)
    assert st_json["authenticated"] is True
    assert st_json["auth_kind"] == "api_key"
    assert raw_key not in r_status.stdout
    assert st_json["token_prefix"].startswith("fuk_Stdi")

    install_mock_transport(
        lambda req: httpx.Response(
            200,
            json={
                "sub": "1",
                "username": "admin",
                "scope": "read write",
                "roles": ["wiki_admin"],
                "active": True,
            },
        )
    )
    r_who = cli_runner.invoke(app, ["auth", "whoami"])
    assert r_who.exit_code == ExitCode.OK
    assert json.loads(r_who.stdout)["username"] == "admin"

    r_out = cli_runner.invoke(app, ["auth", "logout"])
    assert r_out.exit_code == ExitCode.OK
    assert json.loads(r_out.stdout)["logged_out"] is True

    r_who_after = cli_runner.invoke(app, ["auth", "whoami"])
    assert r_who_after.exit_code == ExitCode.AUTH


# ---------------------------------------------------------------------------
# 3. Single Automatic OAuth refresh_token Rotation on 401
# ---------------------------------------------------------------------------


def test_single_oauth_refresh_rotation_on_401(
    cli_runner: CliRunner,
    config_dir: Path,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    save_credentials(
        "prod",
        StoredCredentials(
            access_token="mcp_oauth_expired_tok",
            refresh_token="mcp_refresh_initial_tok",
            scope="read write",
        ),
        config_dir,
    )

    events: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/oauth/userinfo":
            auth = req.headers.get("Authorization")
            events.append(f"userinfo:{auth}")
            if auth == "Bearer mcp_oauth_expired_tok":
                return httpx.Response(
                    401, json={"error": "UNAUTHENTICATED", "message": "Expired token"}
                )
            if auth == "Bearer mcp_oauth_rotated_tok":
                return httpx.Response(
                    200,
                    json={
                        "sub": "2",
                        "username": "bob",
                        "scope": "read write",
                        "roles": [],
                        "active": True,
                    },
                )
        if req.url.path == "/oauth/token":
            form = {k: v[0] for k, v in parse_qs(req.content.decode("utf-8")).items()}
            events.append(f"refresh:{form['refresh_token']}")
            return httpx.Response(
                200,
                json={
                    "access_token": "mcp_oauth_rotated_tok",
                    "refresh_token": "mcp_refresh_rotated_tok",
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "scope": "read write",
                },
            )
        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    install_mock_transport(handler)

    res = cli_runner.invoke(app, ["auth", "whoami"])
    assert res.exit_code == ExitCode.OK
    assert json.loads(res.stdout)["username"] == "bob"
    assert events == [
        "userinfo:Bearer mcp_oauth_expired_tok",
        "refresh:mcp_refresh_initial_tok",
        "userinfo:Bearer mcp_oauth_rotated_tok",
    ]

    persisted = load_credentials("prod", config_dir)
    assert persisted is not None
    assert persisted.access_token == "mcp_oauth_rotated_tok"
    assert persisted.refresh_token == "mcp_refresh_rotated_tok"


def test_refresh_rotation_attempts_only_once_when_still_401(
    cli_runner: CliRunner,
    config_dir: Path,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    save_credentials(
        "prod",
        StoredCredentials(
            access_token="mcp_oauth_bad_1",
            refresh_token="mcp_refresh_bad_1",
        ),
        config_dir,
    )
    refresh_calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal refresh_calls
        if req.url.path == "/oauth/token":
            refresh_calls += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "mcp_oauth_still_rejected",
                    "refresh_token": "mcp_refresh_2",
                },
            )
        return httpx.Response(401, json={"error": "UNAUTHENTICATED", "message": "Revoked"})

    install_mock_transport(handler)

    res = cli_runner.invoke(app, ["auth", "whoami"])
    assert res.exit_code == ExitCode.AUTH
    assert refresh_calls == 1


# ---------------------------------------------------------------------------
# 4. Personal API Key CRUD & Admin Commands
# ---------------------------------------------------------------------------


def test_auth_key_crud_and_admin_commands(
    cli_runner: CliRunner,
    config_dir: Path,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    save_credentials(
        "prod",
        StoredCredentials(
            access_token="mcp_oauth_admin_interactive",
            scope="read write admin account",
        ),
        config_dir,
    )

    def handler(req: httpx.Request) -> httpx.Response:
        path = req.url.path
        if req.method == "GET" and path == "/api/account/keys":
            return httpx.Response(
                200,
                json={
                    "keys": [
                        {
                            "id": 3,
                            "name": "ci",
                            "prefix": "fuk_abcd",
                            "token_kind": "fuk",
                            "scopes": ["read", "write"],
                            "resource": "*",
                            "created_at": 1797000000,
                            "expires_at": None,
                            "last_used_at": None,
                        }
                    ]
                },
            )
        if req.method == "POST" and path == "/api/account/keys":
            body = json.loads(req.content)
            assert body == {"name": "bot", "scopes": ["read", "write"], "expires_in_days": 90}
            return httpx.Response(
                201,
                json={
                    "key": "fuk_NewCreatedKeyValue1234567890",
                    "item": {"id": 4, "name": "bot", "prefix": "fuk_NewC", "scopes": ["read", "write"]},
                },
            )
        if req.method == "POST" and path == "/api/account/keys/revoke":
            body = json.loads(req.content)
            assert body == {"id": 4}
            return httpx.Response(200, json={"ok": True, "revoked_id": 4})

        if req.method == "GET" and path == "/api/admin/users":
            return httpx.Response(
                200,
                json={
                    "users": [
                        {
                            "id": 1,
                            "username": "admin",
                            "active": True,
                            "roles": ["wiki_admin", "bbs_admin", "account_admin"],
                            "created_at": 1700000000,
                            "last_seen_at": 1797000000,
                        }
                    ]
                },
            )
        if req.method == "POST" and path == "/api/admin/users/update":
            body = json.loads(req.content)
            if body["user_id"] == 1 and body.get("active") is False:
                return httpx.Response(
                    409,
                    json={
                        "error": "LAST_ADMIN_PROTECTED",
                        "message": "Cannot deactivate yourself or the last active account_admin",
                    },
                )
            assert body == {
                "user_id": 2,
                "active": True,
                "add_roles": ["wiki_admin"],
                "remove_roles": ["bbs_admin"],
            }
            return httpx.Response(
                200,
                json={"user": {"id": 2, "username": "editor", "active": True, "roles": ["wiki_admin"]}},
            )
        if req.method == "GET" and path == "/api/admin/invites":
            return httpx.Response(
                200,
                json={"invites": [{"id_or_digest_prefix": "inv_01", "label": "welcome", "used_by": None}]},
            )
        if req.method == "POST" and path == "/api/admin/invites":
            body = json.loads(req.content)
            assert body == {"count": 2, "label": "cohort-a"}
            return httpx.Response(
                201,
                json={"codes": ["CODE-1111", "CODE-2222"], "count": 2, "label": "cohort-a"},
            )
        if req.method == "POST" and path == "/api/admin/sessions/revoke":
            body = json.loads(req.content)
            assert body in ({"session_id": "sess_abc"}, {"user_id": 2})
            return httpx.Response(200, json={"ok": True, "revoked": 1})
        if req.method == "GET" and path == "/api/admin/audit":
            assert req.url.params.get("limit") == "15"
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": 99,
                            "actor_user_id": 1,
                            "actor_name": "admin",
                            "action": "grant_role",
                            "target_type": "user",
                            "target_id": "2",
                            "detail": "wiki_admin",
                            "created_at": 1797000100,
                        }
                    ]
                },
            )
        raise AssertionError(f"Unhandled request {req.method} {req.url}")

    install_mock_transport(handler)

    # Key CRUD
    assert cli_runner.invoke(app, ["auth", "key", "list"]).exit_code == ExitCode.OK
    r_create = cli_runner.invoke(
        app, ["auth", "key", "create", "--name", "bot", "--scope", "read write", "--expires", "90d"]
    )
    assert r_create.exit_code == ExitCode.OK
    assert json.loads(r_create.stdout)["key"] == "fuk_NewCreatedKeyValue1234567890"
    assert cli_runner.invoke(app, ["auth", "key", "revoke", "4"]).exit_code == ExitCode.OK

    # Admin users, anti-lockout 409, invites, sessions, audit
    assert cli_runner.invoke(app, ["admin", "users", "list"]).exit_code == ExitCode.OK
    r_upd = cli_runner.invoke(
        app,
        ["admin", "users", "update", "2", "--active", "--add-role", "wiki_admin", "--rm-role", "bbs_admin"],
    )
    assert r_upd.exit_code == ExitCode.OK
    assert json.loads(r_upd.stdout)["user"]["roles"] == ["wiki_admin"]

    r_lockout = cli_runner.invoke(app, ["admin", "users", "update", "1", "--inactive"])
    assert r_lockout.exit_code == ExitCode.CONFLICT
    assert "last active account_admin" in _combined_err(r_lockout)

    assert cli_runner.invoke(app, ["admin", "invites", "list"]).exit_code == ExitCode.OK
    r_inv = cli_runner.invoke(
        app, ["admin", "invites", "create", "--count", "2", "--label", "cohort-a"]
    )
    assert r_inv.exit_code == ExitCode.OK
    assert json.loads(r_inv.stdout)["codes"] == ["CODE-1111", "CODE-2222"]

    assert cli_runner.invoke(app, ["admin", "sessions", "revoke", "sess_abc"]).exit_code == ExitCode.OK
    assert (
        cli_runner.invoke(app, ["admin", "sessions", "revoke", "--user-id", "2"]).exit_code
        == ExitCode.OK
    )
    r_aud = cli_runner.invoke(app, ["admin", "audit", "--limit", "15"])
    assert r_aud.exit_code == ExitCode.OK
    assert json.loads(r_aud.stdout)["items"][0]["action"] == "grant_role"


# ---------------------------------------------------------------------------
# 5. Raw API (`fu api --token-env`, `@file`, `-F`, Cross-Origin Redirect) & Completion
# ---------------------------------------------------------------------------


def test_raw_api_token_env_multipart_and_cross_origin_redirect(
    cli_runner: CliRunner,
    tmp_path: Path,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    save_credentials("prod", StoredCredentials(access_token="fuk_default_profile_tok"), config_dir)
    monkeypatch.setenv("BBS_EDITORIAL_API_TOKEN", "static_editorial_secret_tok")

    payload_file = tmp_path / "payload.json"
    payload_file.write_text('{"tags": ["featured"], "overwrite": true}', encoding="utf-8")
    upload_file = tmp_path / "sample.png"
    upload_file.write_bytes(b"\x89PNG\r\n\x1a\nfakeimage")
    downloaded_file = tmp_path / "dl.bin"

    seen_s3_auth: list[str | None] = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.host == "bbs.fuckuestc.com" and req.url.path == "/api/editorial/tags":
            assert req.headers.get("Authorization") == "Bearer static_editorial_secret_tok"
            assert req.headers.get("X-Trace") == "test-1"
            assert req.url.params.get("dry") == "0"
            assert json.loads(req.content) == {"tags": ["featured"], "overwrite": True}
            return httpx.Response(200, json={"updated": 1})

        if req.url.host == "fuckuestc.com" and req.url.path == "/api/admin/media":
            assert req.headers.get("Authorization") == "Bearer fuk_default_profile_tok"
            assert b"sample.png" in req.content
            return httpx.Response(201, json={"media": [{"id": "m_1"}]})

        if req.url.host == "bbs.fuckuestc.com" and req.url.path == "/attachment/42":
            assert req.headers.get("Authorization") == "Bearer fuk_default_profile_tok"
            return httpx.Response(
                302,
                headers={"Location": "https://cdn-s3.external.example/presigned/42?sig=abc"},
            )

        if req.url.host == "cdn-s3.external.example":
            seen_s3_auth.append(req.headers.get("Authorization"))
            return httpx.Response(200, content=b"ATTACHMENT_BINARY_BYTES")

        raise AssertionError(f"Unexpected request: {req.method} {req.url}")

    install_mock_transport(handler)

    # 1) --token-env with -d @file, -q, -H
    r1 = cli_runner.invoke(
        app,
        [
            "api",
            "bbs",
            "POST",
            "/api/editorial/tags",
            "-q",
            "dry=0",
            "-d",
            f"@{payload_file}",
            "-H",
            "X-Trace: test-1",
            "--token-env",
            "BBS_EDITORIAL_API_TOKEN",
        ],
    )
    assert r1.exit_code == ExitCode.OK
    assert json.loads(r1.stdout) == {"updated": 1}

    # Missing --token-env variable -> ExitCode.AUTH (3)
    r_missing_env = cli_runner.invoke(
        app, ["api", "bbs", "GET", "/api/editorial/untagged", "--token-env", "UNSET_VAR_XYZ"]
    )
    assert r_missing_env.exit_code == ExitCode.AUTH

    # 2) Multipart -F upload
    r2 = cli_runner.invoke(
        app,
        ["api", "wiki", "POST", "/api/admin/media", "-F", f"files=@{upload_file}"],
    )
    assert r2.exit_code == ExitCode.OK
    assert json.loads(r2.stdout)["media"][0]["id"] == "m_1"

    # 3) Cross-origin 302 redirect strips Authorization header before hitting S3
    r3 = cli_runner.invoke(
        app,
        ["api", "bbs", "GET", "/attachment/42", "-L", "-o", str(downloaded_file)],
    )
    assert r3.exit_code == ExitCode.OK
    assert seen_s3_auth == [None]
    assert downloaded_file.read_bytes() == b"ATTACHMENT_BINARY_BYTES"


def test_shell_completion_commands(cli_runner: CliRunner) -> None:
    for shell in ("bash", "zsh", "fish"):
        res = cli_runner.invoke(app, ["completion", shell])
        assert res.exit_code == ExitCode.OK
        assert "_FU_COMPLETE" in res.stdout

    bad = cli_runner.invoke(app, ["completion", "cmd.exe"])
    assert bad.exit_code == ExitCode.USAGE


# ---------------------------------------------------------------------------
# 6. Exhaustive ExitCode 0..8 Matrix, Hints (Flat & Nested), Retries & Formats
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("http_status", "payload", "expected_exit", "expected_hint_substr"),
    [
        (200, {"ok": True}, ExitCode.OK, None),
        (500, {"error": "INTERNAL", "message": "Boom"}, ExitCode.ERROR, None),
        (400, {"error": {"code": "VALIDATION_FAILED", "message": "Bad input"}}, ExitCode.USAGE, None),
        (401, {"error": "UNAUTHENTICATED", "message": "Bad token"}, ExitCode.AUTH, "fu auth login"),
        # Flat bbs/account 403 INSUFFICIENT_SCOPE & ROLE_REQUIRED
        (
            403,
            {"error": "INSUFFICIENT_SCOPE", "required_scope": "write", "message": "Write scope needed"},
            ExitCode.PERMISSION,
            "fu auth login --scope 'read write'",
        ),
        (
            403,
            {"error": "ROLE_REQUIRED", "required_role": "bbs_admin", "message": "Admin needed"},
            ExitCode.PERMISSION,
            "account.fuckuestc.com/admin",
        ),
        # Nested wiki 403 INSUFFICIENT_SCOPE & ROLE_REQUIRED
        (
            403,
            {"error": {"code": "INSUFFICIENT_SCOPE", "requiredScope": "admin", "message": "Admin scope needed"}},
            ExitCode.PERMISSION,
            "fu auth login --scope 'read write admin'",
        ),
        (
            403,
            {"error": {"code": "ROLE_REQUIRED", "requiredRole": "wiki_admin", "message": "Wiki role needed"}},
            ExitCode.PERMISSION,
            "account.fuckuestc.com/admin",
        ),
        (404, {"error": "NOT_FOUND", "message": "Missing"}, ExitCode.NOT_FOUND, None),
        (410, {"error": {"code": "IMPORT_EXPIRED", "message": "Gone"}}, ExitCode.NOT_FOUND, None),
        (
            409,
            {"error": {"code": "VERSION_CONFLICT", "message": "Version mismatch"}},
            ExitCode.CONFLICT,
            "--auto-version",
        ),
        (429, {"error": "RATE_LIMITED", "message": "Slow down"}, ExitCode.RATE_LIMITED, "Rate limit"),
        (503, {"error": "database_busy", "message": "SQLite busy"}, ExitCode.INCOMPLETE, "temporarily busy"),
        (
            503,
            {"error": {"code": "AUTH_UPSTREAM_UNAVAILABLE", "message": "Account unreachable"}},
            ExitCode.INCOMPLETE,
            "temporarily busy",
        ),
    ],
)
def test_exit_code_0_through_8_mapping_and_hints(
    cli_runner: CliRunner,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
    http_status: int,
    payload: dict[str, Any],
    expected_exit: ExitCode,
    expected_hint_substr: str | None,
) -> None:
    install_mock_transport(lambda _req: httpx.Response(http_status, json=payload))

    res = cli_runner.invoke(app, ["--retries", "0", "api", "wiki", "GET", "/api/test"])
    assert res.exit_code == int(expected_exit)
    if expected_hint_substr is not None:
        assert expected_hint_substr in _combined_err(res)


def test_idempotent_get_retries_transient_502_503_and_timeout_but_post_does_not(
    cli_runner: CliRunner,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    get_attempts = 0
    post_attempts = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal get_attempts, post_attempts
        if req.method == "GET":
            get_attempts += 1
            if get_attempts == 1:
                raise httpx.ReadTimeout("simulated timeout")
            if get_attempts == 2:
                return httpx.Response(503, json={"error": "database_busy"})
            return httpx.Response(200, json={"ok": True, "attempts": get_attempts})

        post_attempts += 1
        return httpx.Response(503, json={"error": "database_busy"})

    install_mock_transport(handler)

    r_get = cli_runner.invoke(app, ["--retries", "2", "api", "bbs", "GET", "/api/forums"])
    assert r_get.exit_code == ExitCode.OK
    assert get_attempts == 3
    assert json.loads(r_get.stdout)["attempts"] == 3

    # Mutating POST is NOT retried on 503 -> immediate ExitCode.INCOMPLETE (8)
    r_post = cli_runner.invoke(
        app, ["--retries", "2", "api", "bbs", "POST", "/api/bookmarks/toggle", "-d", '{"thread_id": 1}']
    )
    assert r_post.exit_code == ExitCode.INCOMPLETE
    assert post_attempts == 1


def test_network_failure_exhausted_maps_to_exit_code_1_and_bad_cli_arg_maps_to_2(
    cli_runner: CliRunner,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    def failing_handler(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("DNS lookup failed")

    install_mock_transport(failing_handler)
    r_net = cli_runner.invoke(app, ["--retries", "1", "api", "wiki", "GET", "/api/health"])
    assert r_net.exit_code == ExitCode.ERROR

    r_usage = cli_runner.invoke(app, ["--format", "xml", "config", "show"])
    assert r_usage.exit_code == ExitCode.USAGE


def test_output_formats_and_confirm_or_abort(cli_runner: CliRunner) -> None:
    for fmt in ("table", "jsonl", "markdown", "plain"):
        res = cli_runner.invoke(app, ["--format", fmt, "config", "profile", "list"])
        assert res.exit_code == ExitCode.OK
        assert "prod" in res.stdout

    # confirm_or_abort raises ExitCode.USAGE on non-TTY stdin without --yes, and passes when yes=True
    ctx_no_yes = build_cli_context(yes=False)
    with pytest.raises(CliError) as exc_info:
        ctx_no_yes.confirm_or_abort("Commit import?")
    assert exc_info.value.exit_code == ExitCode.USAGE

    ctx_yes = build_cli_context(yes=True)
    ctx_yes.confirm_or_abort("Commit import?")


# ---------------------------------------------------------------------------
# 7. SOCKS5 / SOCKS5h / GNOME bare socks:// Proxy, Loopback Bypass & --no-proxy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "proxy_url",
    [
        "socks5://127.0.0.1:7890",
        "socks5h://127.0.0.1:7890",
        "socks://127.0.0.1:7890",
    ],
)
def test_socks_proxy_variants_initialize_httpx_client_cleanly(
    monkeypatch: pytest.MonkeyPatch,
    proxy_url: str,
) -> None:
    set_test_transport(None)
    monkeypatch.setenv("ALL_PROXY", proxy_url)

    ctx = build_cli_context()
    with ctx.client._new_httpx_client(target_url="https://account.fuckuestc.com/oauth/token") as client:
        assert len(client._mounts) >= 1
        mount_transports = [t for t in client._mounts.values() if t is not None]
        assert len(mount_transports) == 1


def test_mixed_gnome_socks_and_http_proxy_plus_no_proxy_and_loopback_bypass(
    cli_runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_test_transport(None)
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:7890")
    monkeypatch.setenv("ALL_PROXY", "socks://127.0.0.1:7891")
    monkeypatch.setenv("NO_PROXY", "internal.example")

    ctx = build_cli_context()
    # 1) External non-loopback target builds normalized proxy mounts without ValueError
    with ctx.client._new_httpx_client(target_url="https://account.fuckuestc.com") as ext_client:
        assert len(ext_client._mounts) >= 2

    # 2) Loopback target hosts automatically force trust_env=False (zero proxy mounts)
    for loopback in (
        "http://127.0.0.1:8765/oauth/token",
        "http://localhost:3001/api/health",
        "http://[::1]:8765/mcp/health",
        "http://account.localhost:8765/oauth/device_authorization",
    ):
        with ctx.client._new_httpx_client(target_url=loopback) as lb_client:
            assert lb_client._trust_env is False
            assert lb_client._mounts == {}

    # 3) Explicit --no-proxy / no_proxy=True and FUCKUESTC_NO_PROXY=1 force trust_env=False
    ctx_no_proxy = build_cli_context(no_proxy=True)
    with ctx_no_proxy.client._new_httpx_client(target_url="https://account.fuckuestc.com") as np_client:
        assert np_client._trust_env is False
        assert np_client._mounts == {}

    monkeypatch.setenv("FUCKUESTC_NO_PROXY", "1")
    ctx_env_no_proxy = build_cli_context()
    assert ctx_env_no_proxy.no_proxy is True
    with ctx_env_no_proxy.client._new_httpx_client(target_url="https://account.fuckuestc.com") as env_np_client:
        assert env_np_client._trust_env is False
        assert env_np_client._mounts == {}

    # 4) Global --no-proxy flag works both before and after subcommands
    res = cli_runner.invoke(app, ["config", "show", "--no-proxy"])
    assert res.exit_code == ExitCode.OK


# ---------------------------------------------------------------------------
# 8. 80-Column CJK Rich Table Folding, Row Lines & Human Timestamp Formatting
# ---------------------------------------------------------------------------


def test_80col_cjk_table_folds_without_ellipsis_and_formats_timestamps(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("COLUMNS", "80")
    long_cjk_post = (
        "清水河畔档案馆终端表格渲染回归测试开头片段："
        "这是一段完全没有空格分隔的一百二十字以上连续中文长句用于验证窄终端下自动折行与完整显示能力，"
        "中间包含选课保研就业宿舍食堂图书馆银杏大道主楼沙河校区等常见河畔关键词且绝对不能被省略号截断，"
        "结尾锚点完整保留无任何字符缺失！"
    )
    assert len(long_cjk_post) >= 120
    ts = 1797021531
    expected_human_ts = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")

    sample_data = {
        "posts": [
            {
                "position": 1,
                "author": "河畔老友",
                "posted_at": ts,
                "content": long_cjk_post,
            },
            {
                "position": 2,
                "author": "二楼同学",
                "posted_at": ts + 120,
                "content": "第二层回复用于校验长文本模式自动开启行间分隔线。",
            },
        ]
    }
    cols = [
        ("position", "#"),
        ("author", "Author"),
        ("posted_at", "Posted At"),
        ("content", "Content"),
    ]

    # 1) Human table mode in 80-col terminal: zero `…`, full CJK preserved across wrapped lines,
    #    show_lines row separator border present, and formatted YYYY-MM-DD HH:MM timestamp!
    emit_output(sample_data, effective_format="table", columns=cols, title="Thread #2780109")
    table_out = capsys.readouterr().out
    assert "…" not in table_out
    assert "├" in table_out and "┼" in table_out
    # Join wrapped table cell fragments by stripping box-drawing borders & whitespace
    compact_text = "".join(
        ch for ch in table_out if ch not in "│┃┌┐└┘├┤┬┴┼─━╭╮╰╯ \n\r\t"
    )
    assert "清水河畔档案馆终端表格渲染回归测试开头片段：" in compact_text
    assert "中间包含选课保研就业宿舍食堂图书馆银杏大道主楼沙河校区等常见河畔关键词且绝对不能被省略号截断，" in compact_text
    assert "结尾锚点完整保留无任何字符缺失！" in compact_text
    assert expected_human_ts.split(" ")[0] in table_out
    assert str(ts) not in table_out

    # 2) JSON mode MUST preserve raw integer `1797021531` unmodified!
    emit_output(sample_data, effective_format="json", columns=cols)
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["posts"][0]["posted_at"] == ts


# ---------------------------------------------------------------------------
# 9. Automatic Update Check (6h Cache) & `fu upgrade` Command
# ---------------------------------------------------------------------------


def test_parse_version_semantic_comparison() -> None:
    assert parse_version("0.2.10") > parse_version("0.2.0")
    assert parse_version("0.3.0") > parse_version("0.2.0")
    assert parse_version("v0.2.0") == parse_version("0.2.0")
    assert __version__ == "0.2.0"


def test_auto_update_check_stale_vs_fresh_cache_and_silent_guards(
    cli_runner: CliRunner,
    config_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    set_test_auto_update_check(True)
    version_hits = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal version_hits
        if req.url.path == "/cli/version.json":
            version_hits += 1
            return httpx.Response(
                200,
                json={
                    "version": "0.3.0",
                    "wheel_url": "https://fuckuestc.com/cli/fuckuestc_cli-0.3.0-py3-none-any.whl",
                    "install_script_url": "https://fuckuestc.com/cli/install.sh",
                    "sha256": "deadbeef" * 8,
                },
            )
        raise AssertionError(f"Unexpected request {req.url}")

    install_mock_transport(handler)

    # 1) Stale/missing cache in human `--format table` mode: fetches `/cli/version.json` once,
    #    saves 0600 `update_check.json`, and prints update notice to stderr only!
    r1 = cli_runner.invoke(app, ["--format", "table", "config", "profile", "list"])
    assert r1.exit_code == ExitCode.OK
    assert version_hits == 1
    cache_file = config_dir / "update_check.json"
    assert cache_file.is_file()
    assert stat.S_IMODE(cache_file.stat().st_mode) == 0o600
    assert "发现新版本 v0.3.0" in _combined_err(r1)
    assert "fu upgrade" in _combined_err(r1)

    # 2) Fresh cache (< 6h): makes ZERO HTTP requests and still notifies on stderr!
    r2 = cli_runner.invoke(app, ["--format", "table", "config", "profile", "list"])
    assert r2.exit_code == ExitCode.OK
    assert version_hits == 1
    assert "发现新版本 v0.3.0" in _combined_err(r2)

    # 3) `--json`, `--quiet`, and `FUCKUESTC_NO_UPDATE_CHECK=1` emit ZERO update notice!
    r_json = cli_runner.invoke(app, ["--json", "config", "profile", "list"])
    assert r_json.exit_code == ExitCode.OK
    assert "发现新版本" not in f"{r_json.stdout}\n{_combined_err(r_json)}"
    json.loads(r_json.stdout)  # stdout remains pure valid JSON

    r_quiet = cli_runner.invoke(app, ["--format", "table", "--quiet", "config", "profile", "list"])
    assert r_quiet.exit_code == ExitCode.OK
    assert "发现新版本" not in _combined_err(r_quiet)

    monkeypatch.setenv("FUCKUESTC_NO_UPDATE_CHECK", "1")
    r_env_off = cli_runner.invoke(app, ["--format", "table", "config", "profile", "list"])
    assert r_env_off.exit_code == ExitCode.OK
    assert "发现新版本" not in _combined_err(r_env_off)
    monkeypatch.delenv("FUCKUESTC_NO_UPDATE_CHECK")

    # 4) Config toggle `fu config set auto_update_check false` disables auto-check
    assert cli_runner.invoke(app, ["config", "set", "auto_update_check", "false"]).exit_code == ExitCode.OK
    r_cfg_off = cli_runner.invoke(app, ["--format", "table", "config", "profile", "list"])
    assert r_cfg_off.exit_code == ExitCode.OK
    assert "发现新版本" not in _combined_err(r_cfg_off)
    assert cli_runner.invoke(app, ["config", "set", "auto_update_check", "true"]).exit_code == ExitCode.OK

    # 5) Stale cache + upstream 500 or timeout fails completely silently
    save_update_cache({"checked_at": time.time() - 90000, "latest_version": "0.2.0"}, config_dir)
    install_mock_transport(lambda _req: httpx.Response(500, text="Internal Server Error"))
    r_err = cli_runner.invoke(app, ["--format", "table", "config", "profile", "list"])
    assert r_err.exit_code == ExitCode.OK
    assert "发现新版本" not in _combined_err(r_err)


def test_fu_upgrade_check_and_install(
    cli_runner: CliRunner,
    monkeypatch: pytest.MonkeyPatch,
    install_mock_transport: Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport],
) -> None:
    manifest_version = "0.2.0"
    wheel_bytes = b"PK\x03\x04fake-verified-wheel-bytes-0.3.0"
    wheel_sha256 = hashlib.sha256(wheel_bytes).hexdigest()
    manifest_sha256: str | None = wheel_sha256
    wheel_downloads = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal wheel_downloads
        if req.url.path == "/cli/version.json":
            payload: dict[str, Any] = {
                "version": manifest_version,
                "wheel_url": f"https://fuckuestc.com/cli/fuckuestc_cli-{manifest_version}-py3-none-any.whl",
                "install_script_url": "https://fuckuestc.com/cli/install.sh",
            }
            if manifest_sha256 is not None:
                payload["sha256"] = manifest_sha256
            return httpx.Response(200, json=payload)
        if req.url.path == f"/cli/fuckuestc_cli-{manifest_version}-py3-none-any.whl":
            wheel_downloads += 1
            return httpx.Response(200, content=wheel_bytes)
        raise AssertionError(f"Unexpected request {req.url}")

    install_mock_transport(handler)

    # 1) Already on latest version (0.2.0): --check reports update_available=False, upgrade skips uv
    r_chk = cli_runner.invoke(app, ["upgrade", "--check", "--json"])
    assert r_chk.exit_code == ExitCode.OK
    chk_json = json.loads(r_chk.stdout)
    assert chk_json["current_version"] == "0.2.0"
    assert chk_json["latest_version"] == "0.2.0"
    assert chk_json["update_available"] is False
    assert chk_json["sha256"] == wheel_sha256

    r_noop = cli_runner.invoke(app, ["upgrade", "--json"])
    assert r_noop.exit_code == ExitCode.OK
    noop_json = json.loads(r_noop.stdout)
    assert noop_json["updated"] is False
    assert noop_json["message"] == "当前已是最新版本"

    # 2) Newer version available (0.3.0): downloads wheel, verifies SHA-256, and invokes uv on verified local file
    manifest_version = "0.3.0"
    recorded_cmds: list[list[str]] = []
    seen_local_bytes: list[bytes] = []

    def fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        recorded_cmds.append(list(cmd))
        local_wheel = Path(cmd[-1])
        assert local_wheel.is_file()
        assert local_wheel.name == "fuckuestc_cli-0.3.0-py3-none-any.whl"
        seen_local_bytes.append(local_wheel.read_bytes())
        return subprocess.CompletedProcess(cmd, 0, stdout="Installed fuckuestc-cli 0.3.0", stderr="")

    monkeypatch.setattr("fuckuestc_cli.updater.find_uv_binary", lambda: "/usr/local/bin/uv")
    monkeypatch.setattr("fuckuestc_cli.updater.subprocess.run", fake_subprocess_run)

    r_upg = cli_runner.invoke(app, ["upgrade", "--json"])
    assert r_upg.exit_code == ExitCode.OK
    upg_json = json.loads(r_upg.stdout)
    assert upg_json == {
        "ok": True,
        "updated": True,
        "previous_version": "0.2.0",
        "version": "0.3.0",
        "wheel_url": "https://fuckuestc.com/cli/fuckuestc_cli-0.3.0-py3-none-any.whl",
        "sha256": wheel_sha256,
    }
    assert wheel_downloads == 1
    assert seen_local_bytes == [wheel_bytes]
    assert len(recorded_cmds) == 1
    assert recorded_cmds[0][:6] == [
        "/usr/local/bin/uv",
        "tool",
        "install",
        "--force",
        "--reinstall",
        "--refresh",
    ]
    installed_temp_path = Path(recorded_cmds[0][6])
    assert not installed_temp_path.exists()  # temp dir cleaned up after install

    # 3) Tampered wheel bytes (SHA-256 mismatch) MUST fail closed and NEVER invoke uv!
    recorded_cmds.clear()
    manifest_sha256 = "0" * 64
    r_bad_hash = cli_runner.invoke(app, ["upgrade", "--json"])
    assert r_bad_hash.exit_code == ExitCode.ERROR
    assert "SHA-256 checksum mismatch" in _combined_err(r_bad_hash)
    assert recorded_cmds == []

    # 4) Missing or malformed SHA-256 in manifest MUST fail closed without downloading or invoking uv!
    downloads_before = wheel_downloads
    for bad_digest in (None, "", "not-a-sha256", "abcd1234"):
        manifest_sha256 = bad_digest
        r_missing = cli_runner.invoke(app, ["upgrade", "--json"])
        assert r_missing.exit_code == ExitCode.ERROR
        assert "SHA-256" in _combined_err(r_missing)
        assert recorded_cmds == []
        assert wheel_downloads == downloads_before


