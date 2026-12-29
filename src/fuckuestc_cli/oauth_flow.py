"""OAuth 2.1 Loopback PKCE (RFC 8252) and Device Authorization Grant (RFC 8628) flows."""

from __future__ import annotations

import base64
from collections.abc import Callable, Mapping
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import secrets
import sys
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

from . import __version__
from .context import CliContext
from .credentials import StoredCredentials, redact_text, save_credentials
from .errors import CliError, ExitCode

DEFAULT_CLIENT_ID = "fuckuestc-cli"
DEVICE_GRANT_TYPE = "urn:ietf:params:oauth:grant-type:device_code"

_TEST_BROWSER_OPENER: Callable[[str], Any] | None = None


def set_test_browser_opener(opener: Callable[[str], Any] | None) -> None:
    """Install or clear a browser-open hook for offline PKCE tests."""
    global _TEST_BROWSER_OPENER
    _TEST_BROWSER_OPENER = opener


def should_use_browser_pkce(
    env: Mapping[str, str] | None = None,
    *,
    stdin_isatty: bool | None = None,
) -> bool:
    """Auto-select loopback PKCE only when a local GUI display exists without SSH and stdin is TTY."""
    source_env = os.environ if env is None else env
    has_display = bool(
        source_env.get("DISPLAY", "").strip()
        or source_env.get("WAYLAND_DISPLAY", "").strip()
    )
    has_ssh = bool(
        source_env.get("SSH_CONNECTION", "").strip()
        or source_env.get("SSH_CLIENT", "").strip()
        or source_env.get("SSH_TTY", "").strip()
    )
    is_tty = sys.stdin.isatty() if stdin_isatty is None else stdin_isatty
    return has_display and (not has_ssh) and is_tty


def generate_pkce_pair() -> tuple[str, str]:
    """Return (code_verifier, s256_code_challenge) with 43-char unpadded base64url challenge."""
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


class _LoopbackServer(HTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler]) -> None:
        super().__init__(server_address, handler_cls)
        self.callback_params: dict[str, list[str]] | None = None


class _CallbackHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def do_GET(self) -> None:  # noqa: N802
        parsed = urlsplit(self.path)
        if parsed.path != "/callback":
            self.send_response(204)
            self.end_headers()
            return

        params = parse_qs(parsed.query, keep_blank_values=True)
        srv: _LoopbackServer = self.server  # type: ignore[assignment]
        srv.callback_params = params

        has_err = "error" in params
        status_code = 400 if has_err else 200
        title = "Authorization Failed" if has_err else "Authorization Complete"
        body_msg = (
            "Authorization was not completed. Return to your terminal for details."
            if has_err
            else "You are now signed in to fu (fuckuestc CLI). You may close this browser tab."
        )
        html = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>{title}</title></head>"
            "<body style='font-family:system-ui,sans-serif;padding:2rem;'>"
            f"<h2>{title}</h2><p>{body_msg}</p></body></html>"
        ).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(html)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(html)


def run_pkce_login(
    ctx: CliContext,
    *,
    scope: str = "read write",
    client_id: str = DEFAULT_CLIENT_ID,
    open_browser_fn: Callable[[str], Any] | None = None,
    callback_timeout: float = 180.0,
) -> StoredCredentials:
    """Execute RFC 8252 loopback Authorization Code + PKCE S256 login flow."""
    import webbrowser

    import httpx

    from .http_client import build_error_for_response

    account_url = ctx.profile.account_url.rstrip("/")
    token_endpoint = f"{account_url}/oauth/token"
    authorize_endpoint = f"{account_url}/oauth/authorize"

    verifier, challenge = generate_pkce_pair()
    state = secrets.token_urlsafe(24)

    server = _LoopbackServer(("127.0.0.1", 0), _CallbackHandler)
    try:
        port = server.server_address[1]
        redirect_uri = f"http://127.0.0.1:{port}/callback"
        query = urlencode(
            {
                "response_type": "code",
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scope,
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        auth_url = f"{authorize_endpoint}?{query}"

        if not ctx.quiet:
            sys.stderr.write(f"Opening browser for authorization:\n  {auth_url}\n")
            sys.stderr.flush()

        opener = (
            open_browser_fn
            if open_browser_fn is not None
            else (_TEST_BROWSER_OPENER if _TEST_BROWSER_OPENER is not None else webbrowser.open)
        )
        try:
            opener(auth_url)
        except Exception as exc:  # pragma: no cover - defensive fallback if xdg-open fails
            if not ctx.quiet:
                sys.stderr.write(f"Could not launch browser automatically ({exc}). Open the URL above manually.\n")
                sys.stderr.flush()

        deadline = time.monotonic() + max(1.0, callback_timeout)
        while server.callback_params is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise CliError(
                    "Timed out waiting for OAuth callback on loopback server.",
                    ExitCode.AUTH,
                    hint="Retry with 'fu auth login --device' if browser redirect cannot reach 127.0.0.1.",
                )
            server.timeout = min(0.5, remaining)
            server.handle_request()

        params = server.callback_params
    finally:
        server.server_close()

    returned_state = (params.get("state") or [""])[0]
    if not returned_state or not hmac.compare_digest(returned_state, state):
        raise CliError("OAuth callback state mismatch.", ExitCode.AUTH)

    if "error" in params:
        err_code = (params.get("error") or ["authorization_error"])[0]
        err_desc = (params.get("error_description") or [err_code])[0]
        exit_code = ExitCode.PERMISSION if err_code == "access_denied" else ExitCode.AUTH
        raise CliError(f"OAuth authorization failed: {err_desc}", exit_code)

    code = (params.get("code") or [""])[0].strip()
    if not code:
        raise CliError("OAuth callback did not include an authorization code.", ExitCode.AUTH)

    with ctx.client._new_httpx_client(target_url=token_endpoint) as http:
        headers = {
            "User-Agent": f"fuckuestc-cli/{__version__}",
            "Accept": "application/json",
        }
        form = {
            "grant_type": "authorization_code",
            "client_id": client_id,
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
        if ctx.verbose:
            sys.stderr.write(f"[fu] -> POST {token_endpoint} (authorization_code exchange)\n")
            sys.stderr.flush()
        try:
            resp = http.post(token_endpoint, data=form, headers=headers)
        except httpx.RequestError as exc:
            raise CliError(f"Token exchange failed: {exc}", ExitCode.ERROR) from exc

    if resp.status_code >= 400:
        if resp.status_code == 400:
            try:
                err_body = resp.json()
            except ValueError:
                err_body = {}
            msg = (
                err_body.get("error_description")
                or err_body.get("message")
                or err_body.get("error")
                or "OAuth token exchange rejected"
            )
            raise CliError(str(msg), ExitCode.AUTH, payload=err_body or None)
        raise build_error_for_response(resp)

    try:
        token_payload = resp.json()
    except ValueError as exc:
        raise CliError("Invalid JSON from OAuth token endpoint.", ExitCode.ERROR) from exc

    creds = StoredCredentials.from_oauth_response(
        token_payload,
        client_id=client_id,
        token_endpoint=token_endpoint,
        issuer=account_url,
        default_scope=scope,
    )
    save_credentials(ctx.profile_name, creds, ctx.config_dir)
    return creds


def run_device_code_login(
    ctx: CliContext,
    *,
    scope: str = "read write",
    client_id: str = DEFAULT_CLIENT_ID,
) -> tuple[StoredCredentials, dict[str, Any]]:
    """Execute RFC 8628 Device Authorization Grant flow with slow_down backoff."""
    import httpx

    from .http_client import build_error_for_response

    account_url = ctx.profile.account_url.rstrip("/")
    device_endpoint = f"{account_url}/oauth/device_authorization"
    token_endpoint = f"{account_url}/oauth/token"

    headers = {
        "User-Agent": f"fuckuestc-cli/{__version__}",
        "Accept": "application/json",
    }

    with ctx.client._new_httpx_client(target_url=device_endpoint) as http:
        if ctx.verbose:
            sys.stderr.write(f"[fu] -> POST {device_endpoint} scope={redact_text(scope)}\n")
            sys.stderr.flush()
        try:
            dev_resp = http.post(
                device_endpoint,
                data={"client_id": client_id, "scope": scope},
                headers=headers,
            )
        except httpx.RequestError as exc:
            raise CliError(f"Device authorization request failed: {exc}", ExitCode.ERROR) from exc

        if dev_resp.status_code >= 400:
            raise build_error_for_response(dev_resp)

        try:
            dev_payload = dev_resp.json()
        except ValueError as exc:
            raise CliError("Invalid JSON from device authorization endpoint.", ExitCode.ERROR) from exc

        device_code = str(dev_payload.get("device_code") or "").strip()
        user_code = str(dev_payload.get("user_code") or "").strip()
        verification_uri = str(dev_payload.get("verification_uri") or f"{account_url}/device").strip()
        verification_uri_complete = str(
            dev_payload.get("verification_uri_complete")
            or f"{verification_uri}?code={user_code}"
        ).strip()

        if not device_code or not user_code:
            raise CliError(
                "Device authorization response missing device_code or user_code.",
                ExitCode.ERROR,
            )

        try:
            expires_in = int(dev_payload.get("expires_in", 600))
        except (TypeError, ValueError):
            expires_in = 600
        try:
            interval = float(dev_payload.get("interval", 5))
        except (TypeError, ValueError):
            interval = 5.0
        if interval < 0:
            interval = 5.0

        challenge_info: dict[str, Any] = {
            "verification_uri": verification_uri,
            "verification_uri_complete": verification_uri_complete,
            "user_code": user_code,
            "expires_in": expires_in,
        }

        if ctx.is_json:
            # Emit immediate single-line JSON challenge and flush before polling
            sys.stdout.write(json.dumps(challenge_info, ensure_ascii=False) + "\n")
            sys.stdout.flush()
        else:
            sys.stdout.write(
                "To sign in, open the following URL in your browser and enter the code:\n"
                f"  Verification URL: {verification_uri}\n"
                f"  Direct URL:       {verification_uri_complete}\n"
                f"  User Code:        {user_code}\n"
                f"Waiting for approval (expires in {expires_in}s)...\n"
            )
            sys.stdout.flush()

        deadline = time.monotonic() + max(5.0, float(expires_in))
        while time.monotonic() < deadline:
            ctx.client._sleep(interval)

            if ctx.verbose:
                sys.stderr.write(
                    f"[fu] -> POST {token_endpoint} (device_code poll, interval={interval:.1f}s)\n"
                )
                sys.stderr.flush()

            try:
                tok_resp = http.post(
                    token_endpoint,
                    data={
                        "grant_type": DEVICE_GRANT_TYPE,
                        "device_code": device_code,
                        "client_id": client_id,
                    },
                    headers=headers,
                )
            except httpx.RequestError as exc:
                raise CliError(f"Network error while polling token endpoint: {exc}", ExitCode.ERROR) from exc

            if tok_resp.status_code == 200:
                try:
                    tok_payload = tok_resp.json()
                except ValueError as exc:
                    raise CliError("Invalid JSON from OAuth token endpoint.", ExitCode.ERROR) from exc
                creds = StoredCredentials.from_oauth_response(
                    tok_payload,
                    client_id=client_id,
                    token_endpoint=token_endpoint,
                    issuer=account_url,
                    default_scope=scope,
                )
                save_credentials(ctx.profile_name, creds, ctx.config_dir)
                if not ctx.is_json and not ctx.quiet:
                    sys.stdout.write(f"Logged in successfully (profile: {ctx.profile_name}).\n")
                    sys.stdout.flush()
                return creds, challenge_info

            if tok_resp.status_code == 429:
                # Never retry login / device-code 429
                raise build_error_for_response(tok_resp)

            if tok_resp.status_code == 400:
                try:
                    err_body = tok_resp.json()
                except ValueError:
                    err_body = {}
                err_code = str(err_body.get("error") or "").strip()
                err_desc = str(
                    err_body.get("error_description")
                    or err_body.get("message")
                    or err_code
                    or "Device authorization error"
                ).strip()

                if err_code == "authorization_pending":
                    continue
                if err_code == "slow_down":
                    interval += 5.0
                    continue
                if err_code == "access_denied":
                    raise CliError(
                        "Device authorization was denied.",
                        ExitCode.PERMISSION,
                        payload=err_body or None,
                    )
                if err_code == "expired_token":
                    raise CliError(
                        "Device code expired before approval.",
                        ExitCode.AUTH,
                        hint="Run 'fu auth login --device' to generate a fresh code.",
                        payload=err_body or None,
                    )
                raise CliError(err_desc, ExitCode.AUTH, payload=err_body or None)

            raise build_error_for_response(tok_resp)

    raise CliError(
        "Timed out waiting for device authorization.",
        ExitCode.AUTH,
        hint="Run 'fu auth login --device' and approve the code before it expires.",
    )
