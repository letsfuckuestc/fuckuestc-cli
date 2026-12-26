"""Pure-REST httpx client with Bearer attachment, 401 refresh rotation, retries, and exit-code mapping."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import sys
import threading
import time
from typing import Any, Literal
import urllib.request
from urllib.parse import urljoin, urlsplit

import httpx

from . import __version__
from .config import ProfileConfig
from .credentials import (
    StoredCredentials,
    redact_headers,
    redact_text,
    resolve_active_token,
    save_credentials,
)
from .errors import CliError, ExitCode

ServiceName = Literal["account", "bbs", "wiki"]

IDEMPOTENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
TRANSIENT_RETRY_STATUSES = frozenset({502, 503})
REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
MAX_REDIRECT_HOPS = 5

_TEST_TRANSPORT: httpx.BaseTransport | None = None
_TEST_SLEEP: Callable[[float], None] | None = None


def set_test_transport(transport: httpx.BaseTransport | None) -> None:
    """Install or clear an in-process httpx.BaseTransport (e.g. MockTransport) for unit tests."""
    global _TEST_TRANSPORT
    _TEST_TRANSPORT = transport


def get_test_transport() -> httpx.BaseTransport | None:
    return _TEST_TRANSPORT


def set_test_sleep(sleep_fn: Callable[[float], None] | None) -> None:
    """Install or clear a custom sleep hook for fast deterministic retry/polling tests."""
    global _TEST_SLEEP
    _TEST_SLEEP = sleep_fn


def get_sleep_fn() -> Callable[[float], None]:
    return _TEST_SLEEP if _TEST_SLEEP is not None else time.sleep


_PROXY_ENV_KEYS = (
    "ALL_PROXY",
    "all_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
)


def is_no_proxy_env() -> bool:
    """Return True when FUCKUESTC_NO_PROXY disables environment proxy usage."""
    val = os.environ.get("FUCKUESTC_NO_PROXY", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def is_loopback_url(url: str | None) -> bool:
    """Return True when URL host is 127.0.0.1, localhost, ::1, or *.localhost."""
    if not url:
        return False
    host = (urlsplit(url).hostname or "").lower().strip("[]")
    if not host:
        return False
    return host in ("127.0.0.1", "localhost", "::1") or host.endswith(".localhost")


def _normalize_proxy_url(proxy_url: str) -> str:
    cleaned = proxy_url.strip()
    if cleaned.lower().startswith("socks://"):
        return "socks5://" + cleaned[len("socks://") :]
    return cleaned


def _env_has_bare_socks_scheme() -> bool:
    for key in _PROXY_ENV_KEYS:
        val = os.environ.get(key, "").strip().lower()
        if val.startswith("socks://"):
            return True
    return False


def _collect_normalized_env_proxies() -> dict[str, str | None]:
    get_env_proxies = getattr(getattr(httpx, "_utils", None), "get_environment_proxies", None)
    if callable(get_env_proxies):
        raw_map: dict[str, str | None] = dict(get_env_proxies())
    else:
        raw_info = urllib.request.getproxies()
        raw_map = {}
        for scheme in ("http", "https", "all"):
            if raw_info.get(scheme):
                val = raw_info[scheme]
                raw_map[f"{scheme}://"] = val if "://" in val else f"http://{val}"

    return {
        pattern: (None if p_url is None else _normalize_proxy_url(p_url))
        for pattern, p_url in raw_map.items()
    }


def _origin_tuple(url: str) -> tuple[str, str, int]:
    parts = urlsplit(url)
    scheme = (parts.scheme or "https").lower()
    host = (parts.hostname or "").lower()
    port = parts.port or (443 if scheme == "https" else 80)
    return (scheme, host, port)


def _rewind_files(files: Any) -> None:
    """Rewind any seekable file streams before retrying or rotating tokens."""
    if not files:
        return
    items: list[Any] = []
    if isinstance(files, dict):
        items.extend(files.values())
    elif isinstance(files, (list, tuple)):
        for entry in files:
            if isinstance(entry, tuple) and len(entry) == 2:
                items.append(entry[1])
            else:
                items.append(entry)
    for item in items:
        target = item[1] if isinstance(item, tuple) and len(item) >= 2 else item
        seek = getattr(target, "seek", None)
        if callable(seek):
            try:
                seek(0)
            except OSError:
                pass


@dataclass
class ParsedErrorEnvelope:
    """Normalized fields extracted from flat (account/bbs) or nested (wiki) JSON error payloads."""

    code: str | None
    message: str
    required_scope: str | None
    required_role: str | None
    payload: Any


def parse_error_envelope(response: httpx.Response) -> ParsedErrorEnvelope:
    """Extract error code, message, required_scope, and required_role from HTTP error response."""
    payload: Any = None
    try:
        payload = response.json()
    except (ValueError, UnicodeDecodeError):
        payload = None

    code: str | None = None
    message: str = ""
    required_scope: str | None = None
    required_role: str | None = None

    if isinstance(payload, dict):
        raw_err = payload.get("error")
        if isinstance(raw_err, dict):
            # Nested wiki envelope: {"error": {"code": "...", "message": "...", "requiredRole": "..."}}
            if isinstance(raw_err.get("code"), str):
                code = raw_err["code"].strip()
            if isinstance(raw_err.get("message"), str):
                message = raw_err["message"].strip()
            details = raw_err.get("details") if isinstance(raw_err.get("details"), dict) else {}
            raw_scope = (
                raw_err.get("required_scope")
                or raw_err.get("requiredScope")
                or details.get("required_scope")
                or details.get("requiredScope")
            )
            if isinstance(raw_scope, str) and raw_scope.strip():
                required_scope = raw_scope.strip()
            raw_role = (
                raw_err.get("required_role")
                or raw_err.get("requiredRole")
                or details.get("required_role")
                or details.get("requiredRole")
            )
            if isinstance(raw_role, str) and raw_role.strip():
                required_role = raw_role.strip()
        elif isinstance(raw_err, str):
            # Flat account/bbs envelope: {"error": "CODE", "message": "...", "required_scope": "..."}
            code = raw_err.strip()

        if code is None and isinstance(payload.get("code"), str):
            code = payload["code"].strip()

        if not message:
            for msg_key in ("message", "error_description", "detail"):
                val = payload.get(msg_key)
                if isinstance(val, str) and val.strip():
                    message = val.strip()
                    break

        if required_scope is None:
            raw_scope = payload.get("required_scope") or payload.get("requiredScope")
            if isinstance(raw_scope, str) and raw_scope.strip():
                required_scope = raw_scope.strip()

        if required_role is None:
            raw_role = payload.get("required_role") or payload.get("requiredRole")
            if isinstance(raw_role, str) and raw_role.strip():
                required_role = raw_role.strip()

        if not message and code:
            message = code

    if not message:
        snippet = (response.text or "").strip()
        if snippet and not snippet.lstrip().startswith("<!"):
            message = snippet[:300]
        else:
            reason = response.reason_phrase or "HTTP Error"
            message = f"HTTP {response.status_code} {reason}"

    return ParsedErrorEnvelope(
        code=code,
        message=message,
        required_scope=required_scope,
        required_role=required_role,
        payload=payload,
    )


def _scope_relogin_suggestion(required_scope: str | None) -> str:
    if required_scope == "write":
        return "fu auth login --scope 'read write'"
    if required_scope == "admin":
        return "fu auth login --scope 'read write admin'"
    if required_scope == "account":
        return "fu auth login --scope 'read write account'"
    if required_scope:
        return f"fu auth login --scope '{required_scope}'"
    return "fu auth login --scope 'read write'"


def build_error_for_response(
    response: httpx.Response,
    *,
    refresh_failed: bool = False,
) -> CliError:
    """Map HTTP >= 400 response to exact ExitCode (0..8) and actionable remediation hints."""
    status = response.status_code
    env = parse_error_envelope(response)
    upper_code = (env.code or "").upper()
    lower_msg = env.message.lower()

    if status in (400, 422):
        return CliError(env.message, ExitCode.USAGE, payload=env.payload)

    if status == 401:
        if refresh_failed:
            hint = "Session expired and automatic token refresh failed. Run 'fu auth login' to re-authenticate."
        else:
            hint = "Authenticate with 'fu auth login' or check FUCKUESTC_TOKEN."
        return CliError(env.message, ExitCode.AUTH, hint=hint, payload=env.payload)

    if status == 403:
        hint: str | None = None
        if upper_code == "INSUFFICIENT_SCOPE" or env.required_scope is not None:
            cmd_hint = _scope_relogin_suggestion(env.required_scope)
            if env.required_scope == "account":
                hint = (
                    f'Insufficient token scope (requires "account"; static fuk_/bbs_ API keys cannot carry '
                    f'"account" scope). Authenticate interactively via: {cmd_hint}'
                )
            elif env.required_scope:
                hint = f'Insufficient token scope (requires "{env.required_scope}"). Re-authenticate via: {cmd_hint}'
            else:
                hint = f"Insufficient token scope. Re-authenticate via: {cmd_hint}"
        elif upper_code == "ROLE_REQUIRED" or env.required_role is not None:
            if env.required_role:
                hint = (
                    f'Missing required role "{env.required_role}". Ask an account administrator to grant '
                    f'"{env.required_role}" at https://account.fuckuestc.com/admin '
                    f"(or run: fu admin users update <uid> --add-role {env.required_role})."
                )
            else:
                hint = (
                    "Missing required role. Ask an account administrator to grant the required role "
                    "at https://account.fuckuestc.com/admin."
                )
        elif upper_code == "BREAK_GLASS_DISABLED":
            hint = "Local break-glass password login is disabled. Use 'fu auth login' via Account OAuth."
        return CliError(env.message, ExitCode.PERMISSION, hint=hint, payload=env.payload)

    if status in (404, 410):
        return CliError(env.message, ExitCode.NOT_FOUND, payload=env.payload)

    if status == 409:
        hint = None
        if upper_code == "VERSION_CONFLICT":
            hint = "Optimistic lock conflict: fetch the latest version (or pass --auto-version) and retry."
        elif upper_code == "LAST_ADMIN_PROTECTED":
            hint = "Anti-lockout guard: cannot deactivate yourself or remove the last active account_admin."
        return CliError(env.message, ExitCode.CONFLICT, hint=hint, payload=env.payload)

    if status == 429:
        retry_after = response.headers.get("Retry-After")
        hint = (
            f"Rate limit exceeded (Retry-After: {retry_after}s)."
            if retry_after
            else "Rate limit exceeded. Wait before retrying."
        )
        return CliError(env.message, ExitCode.RATE_LIMITED, hint=hint, payload=env.payload)

    if status == 503 or upper_code in ("DATABASE_BUSY", "AUTH_UPSTREAM_UNAVAILABLE") or "database busy" in lower_msg or "database_busy" in lower_msg:
        hint = "Service or database is temporarily busy/unavailable. Retry shortly."
        return CliError(env.message, ExitCode.INCOMPLETE, hint=hint, payload=env.payload)

    return CliError(env.message, ExitCode.ERROR, payload=env.payload)


class RestClient:
    """Unified pure-REST HTTP client across account, bbs, and wiki origins."""

    def __init__(
        self,
        *,
        profile_name: str,
        profile: ProfileConfig,
        timeout: float = 20.0,
        retries: int = 2,
        verbose: bool = False,
        cli_token: str | None = None,
        no_proxy: bool = False,
        config_dir: Path | None = None,
        transport: httpx.BaseTransport | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self.profile_name = profile_name
        self.profile = profile
        self.timeout = timeout
        self.retries = max(0, int(retries))
        self.verbose = verbose
        self.cli_token = cli_token
        self.no_proxy = no_proxy
        self.config_dir = config_dir
        self._transport = transport
        self._sleep_fn = sleep_fn
        self._pool_lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._pooled_clients: dict[tuple[bool, bool, float, int], httpx.Client] = {}

    def close(self) -> None:
        """Close all pooled HTTP clients and release underlying sockets."""
        with self._pool_lock:
            clients = list(self._pooled_clients.values())
            self._pooled_clients.clear()
        for client in clients:
            try:
                client.close()
            except Exception:
                pass

    def __enter__(self) -> RestClient:
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _effective_transport(self) -> httpx.BaseTransport | None:
        return self._transport if self._transport is not None else _TEST_TRANSPORT

    def _sleep(self, seconds: float) -> None:
        fn = self._sleep_fn if self._sleep_fn is not None else get_sleep_fn()
        fn(seconds)

    def _log_verbose(self, line: str) -> None:
        if self.verbose:
            sys.stderr.write(f"[fu] {redact_text(line)}\n")
            sys.stderr.flush()

    def _build_httpx_client_kwargs(
        self,
        target_url: str | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        effective_timeout = self.timeout if timeout is None else timeout
        kwargs: dict[str, Any] = {
            "timeout": httpx.Timeout(effective_timeout),
            "follow_redirects": False,
        }
        transport = self._effective_transport()
        if transport is not None:
            kwargs["transport"] = transport
            kwargs["trust_env"] = False
            return kwargs

        effective_url = target_url if target_url is not None else self.profile.account_url
        pool_limits = httpx.Limits(max_connections=16, max_keepalive_connections=12)
        if self.no_proxy or is_no_proxy_env() or is_loopback_url(effective_url):
            kwargs["trust_env"] = False
            kwargs["limits"] = pool_limits
            return kwargs

        if _env_has_bare_socks_scheme():
            norm_proxies = _collect_normalized_env_proxies()
            if list(norm_proxies.keys()) == ["all://"] and norm_proxies["all://"] is not None:
                kwargs["trust_env"] = True
                kwargs["proxy"] = norm_proxies["all://"]
                kwargs["limits"] = pool_limits
                return kwargs
            kwargs["trust_env"] = False
            kwargs["mounts"] = {
                pattern: (
                    None
                    if p_url is None
                    else httpx.HTTPTransport(proxy=p_url, limits=pool_limits)
                )
                for pattern, p_url in norm_proxies.items()
            }
            return kwargs

        kwargs["trust_env"] = True
        kwargs["limits"] = pool_limits
        return kwargs

    def _new_httpx_client(
        self,
        target_url: str | None = None,
        *,
        timeout: float | None = None,
    ) -> httpx.Client:
        return httpx.Client(**self._build_httpx_client_kwargs(target_url, timeout=timeout))

    def _get_pooled_client(self, target_url: str) -> httpx.Client:
        """Return a thread-safe Keep-Alive pooled httpx.Client keyed by proxy/timeout/transport state."""
        transport = self._effective_transport()
        key = (
            is_loopback_url(target_url),
            bool(self.no_proxy or is_no_proxy_env()),
            float(self.timeout),
            id(transport) if transport is not None else 0,
        )
        with self._pool_lock:
            existing = self._pooled_clients.get(key)
            if existing is not None and not existing.is_closed:
                return existing
            client = self._new_httpx_client(target_url=target_url)
            self._pooled_clients[key] = client
            return client

    def new_external_http_client(
        self,
        target_url: str | None = None,
        *,
        timeout: float | None = None,
    ) -> httpx.Client:
        """Create a proxy-safe, loopback-aware httpx.Client without internal auth headers."""
        return self._new_httpx_client(target_url=target_url, timeout=timeout)

    def _build_url(self, service: ServiceName, path: str) -> str:
        if path.startswith(("http://", "https://")):
            return path
        base = self.profile.service_url(service).rstrip("/")
        rel = path if path.startswith("/") else f"/{path}"
        return f"{base}{rel}"

    def _is_retryable_request(self, method: str, path: str) -> bool:
        if method.upper() not in IDEMPOTENT_METHODS:
            return False
        norm_path = urlsplit(path).path.lower()
        if norm_path.startswith("/oauth/") or norm_path in ("/login", "/api/admin/login"):
            return False
        return True

    def _try_refresh_token(
        self, client: httpx.Client, stored: StoredCredentials
    ) -> StoredCredentials | None:
        if not stored.refresh_token:
            return None
        token_url = stored.token_endpoint or f"{self.profile.account_url.rstrip('/')}/oauth/token"
        form_data = {
            "grant_type": "refresh_token",
            "refresh_token": stored.refresh_token,
            "client_id": stored.client_id or "fuckuestc-cli",
        }
        headers = {
            "User-Agent": f"fuckuestc-cli/{__version__}",
            "Accept": "application/json",
        }
        self._log_verbose(f"-> POST {token_url} (oauth refresh_token rotation)")
        start = time.monotonic()
        try:
            resp = client.post(token_url, data=form_data, headers=headers)
        except httpx.RequestError as exc:
            self._log_verbose(f"<- refresh failed: {exc}")
            return None
        elapsed_ms = (time.monotonic() - start) * 1000.0
        self._log_verbose(f"<- {resp.status_code} {token_url} ({elapsed_ms:.1f}ms)")
        if resp.status_code != 200:
            return None
        try:
            payload = resp.json()
        except ValueError:
            return None
        if not isinstance(payload, dict) or not payload.get("access_token"):
            return None

        updated = StoredCredentials.from_oauth_response(
            payload,
            existing=stored,
            client_id=stored.client_id or "fuckuestc-cli",
            token_endpoint=token_url,
            issuer=stored.issuer or self.profile.account_url,
        )
        save_credentials(self.profile_name, updated, self.config_dir)
        return updated

    def _send_with_retries(
        self,
        client: httpx.Client,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None,
        json_body: Any,
        data: Any,
        files: Any,
        headers: dict[str, str],
        allow_retry: bool,
    ) -> httpx.Response:
        max_attempts = (1 + self.retries) if allow_retry else 1
        last_exc: httpx.RequestError | None = None

        for attempt in range(max_attempts):
            if attempt > 0:
                _rewind_files(files)
                backoff = 0.15 * (2 ** (attempt - 1))
                self._log_verbose(f"retrying {method} {url} (attempt {attempt + 1}/{max_attempts})")
                self._sleep(backoff)

            safe_hdrs = redact_headers(headers)
            self._log_verbose(
                f"-> {method} {url} headers={json.dumps(safe_hdrs, ensure_ascii=False)}"
            )
            start = time.monotonic()
            try:
                resp = client.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    data=data,
                    files=files,
                    headers=headers,
                )
            except (
                httpx.TimeoutException,
                httpx.ConnectError,
                httpx.RemoteProtocolError,
            ) as exc:
                last_exc = exc
                self._log_verbose(f"<- transport error on {method} {url}: {exc}")
                if attempt + 1 < max_attempts:
                    continue
                raise CliError(
                    f"Network request failed ({method} {url}): {exc}",
                    ExitCode.ERROR,
                    hint="Check network connectivity and configured service URLs (`fu config show`).",
                ) from exc
            except httpx.RequestError as exc:
                self._log_verbose(f"<- request error on {method} {url}: {exc}")
                raise CliError(
                    f"HTTP request error ({method} {url}): {exc}",
                    ExitCode.ERROR,
                ) from exc

            elapsed_ms = (time.monotonic() - start) * 1000.0
            self._log_verbose(f"<- {resp.status_code} {url} ({elapsed_ms:.1f}ms)")

            if (
                allow_retry
                and resp.status_code in TRANSIENT_RETRY_STATUSES
                and attempt + 1 < max_attempts
            ):
                continue

            return resp

        raise CliError(
            f"Network request failed after {max_attempts} attempts: {last_exc}",
            ExitCode.ERROR,
        )

    def request(
        self,
        service: ServiceName,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | list[tuple[str, Any]] | None = None,
        json_body: Any = None,
        data: Any = None,
        files: Any = None,
        headers: dict[str, str] | None = None,
        require_auth: bool = True,
        token_override: str | None = None,
        follow_redirects: bool = False,
    ) -> httpx.Response:
        upper_method = method.upper()
        url = self._build_url(service, path)

        req_headers: dict[str, str] = {
            "User-Agent": f"fuckuestc-cli/{__version__}",
            "Accept": "application/json, */*;q=0.8",
        }
        if headers:
            req_headers.update(headers)

        has_explicit_auth = any(k.lower() == "authorization" for k in req_headers)
        resolved = resolve_active_token(
            self.profile_name,
            token_override=token_override,
            cli_token=self.cli_token,
            config_dir=self.config_dir,
        )
        if not has_explicit_auth and resolved.token and (require_auth or token_override is not None):
            req_headers["Authorization"] = f"Bearer {resolved.token}"

        allow_retry = self._is_retryable_request(upper_method, path)
        norm_path = urlsplit(path).path.lower()
        refresh_failed = False

        client = self._get_pooled_client(url)
        resp = self._send_with_retries(
            client,
            upper_method,
            url,
            params=params,
            json_body=json_body,
            data=data,
            files=files,
            headers=req_headers,
            allow_retry=allow_retry,
        )

        # Single automatic OAuth refresh_token rotation on 401 (serialized across threads)
        if (
            resp.status_code == 401
            and not has_explicit_auth
            and resolved.can_refresh
            and resolved.stored is not None
            and norm_path != "/oauth/token"
        ):
            new_access_token: str | None = None
            with self._refresh_lock:
                latest = resolve_active_token(
                    self.profile_name,
                    token_override=token_override,
                    cli_token=self.cli_token,
                    config_dir=self.config_dir,
                )
                if latest.token and latest.token != resolved.token:
                    new_access_token = latest.token
                else:
                    stored_to_refresh = latest.stored or resolved.stored
                    token_url = (
                        stored_to_refresh.token_endpoint
                        or f"{self.profile.account_url.rstrip('/')}/oauth/token"
                    )
                    refresh_client = self._get_pooled_client(token_url)
                    refreshed = self._try_refresh_token(refresh_client, stored_to_refresh)
                    if refreshed is not None:
                        new_access_token = refreshed.access_token

            if new_access_token is not None:
                _rewind_files(files)
                req_headers["Authorization"] = f"Bearer {new_access_token}"
                resp = self._send_with_retries(
                    client,
                    upper_method,
                    url,
                    params=params,
                    json_body=json_body,
                    data=data,
                    files=files,
                    headers=req_headers,
                    allow_retry=allow_retry,
                )
            else:
                refresh_failed = True

        # Controlled redirect loop stripping Authorization & Cookie across distinct origins
        if follow_redirects:
            hops = 0
            cur_method = upper_method
            cur_url = str(resp.request.url)
            cur_headers = dict(req_headers)
            cur_json = json_body
            cur_data = data
            cur_files = files
            initial_origin = _origin_tuple(url)
            while resp.status_code in REDIRECT_STATUSES and hops < MAX_REDIRECT_HOPS:
                location = resp.headers.get("Location")
                if not location:
                    break
                next_url = urljoin(cur_url, location)
                cross_origin = _origin_tuple(next_url) != _origin_tuple(cur_url)
                if cross_origin:
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if k.lower() not in ("authorization", "cookie")
                    }
                if resp.status_code in (301, 302, 303) and cur_method != "HEAD":
                    cur_method = "GET"
                    cur_json = None
                    cur_data = None
                    cur_files = None
                    cur_headers = {
                        k: v
                        for k, v in cur_headers.items()
                        if k.lower() not in ("content-type", "content-length")
                    }
                else:
                    _rewind_files(cur_files)

                if _origin_tuple(next_url) != initial_origin or is_loopback_url(next_url) != is_loopback_url(url):
                    with self.new_external_http_client(target_url=next_url) as hop_client:
                        resp = self._send_with_retries(
                            hop_client,
                            cur_method,
                            next_url,
                            params=None,
                            json_body=cur_json,
                            data=cur_data,
                            files=cur_files,
                            headers=cur_headers,
                            allow_retry=cur_method in IDEMPOTENT_METHODS,
                        )
                else:
                    resp = self._send_with_retries(
                        client,
                        cur_method,
                        next_url,
                        params=None,
                        json_body=cur_json,
                        data=cur_data,
                        files=cur_files,
                        headers=cur_headers,
                        allow_retry=cur_method in IDEMPOTENT_METHODS,
                    )
                cur_url = next_url
                hops += 1

        if resp.status_code >= 400:
            raise build_error_for_response(resp, refresh_failed=refresh_failed)

        return resp

    def request_json(
        self,
        service: ServiceName,
        method: str,
        path: str,
        **kwargs: Any,
    ) -> Any:
        resp = self.request(service, method, path, **kwargs)
        if resp.status_code == 204 or not resp.content:
            return {}
        try:
            return resp.json()
        except ValueError as exc:
            raise CliError(
                f"Expected JSON response from {method.upper()} {path}, but received non-JSON payload.",
                ExitCode.ERROR,
            ) from exc
