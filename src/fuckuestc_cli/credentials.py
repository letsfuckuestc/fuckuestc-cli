"""Secure 0600 credential storage and sensitive token redaction."""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import os
from pathlib import Path
import re
import time
from typing import Any, Mapping

from .config import ensure_config_dir, get_config_dir, validate_profile_name
from .errors import CliError, ExitCode

SENSITIVE_HEADER_NAMES = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-csrf-token",
        "x-api-key",
    }
)

TOKEN_PREFIX_PATTERNS = re.compile(
    r"\b(mcp_oauth_|mcp_refresh_|mcp_dev_|fuk_|bbs_)[A-Za-z0-9._~+/=-]{4,}"
)
BEARER_BASIC_PATTERN = re.compile(
    r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]+"
)
JSON_SECRET_FIELD_PATTERN = re.compile(
    r'(?i)("(?:access_token|refresh_token|device_code|client_secret|password|token|key)"\s*:\s*")([^"]+)(")'
)
FORM_SECRET_FIELD_PATTERN = re.compile(
    r"(?i)\b(access_token|refresh_token|device_code|client_secret|password)=([^&\s]+)"
)


def mask_token_preview(token: str | None) -> str | None:
    """Return a non-reversible short preview prefix for status display."""
    if not token:
        return None
    cleaned = token.strip()
    if not cleaned:
        return None
    for prefix in ("mcp_oauth_", "mcp_refresh_", "fuk_", "bbs_"):
        if cleaned.startswith(prefix):
            tail = cleaned[len(prefix) : len(prefix) + 4]
            return f"{prefix}{tail}..."
    if len(cleaned) <= 8:
        return "***"
    return f"{cleaned[:4]}..."


def redact_text(text: str) -> str:
    """Redact tokens, Bearer/Basic credentials, and secret fields from log strings."""
    if not text:
        return text
    out = BEARER_BASIC_PATTERN.sub(r"\1 [REDACTED]", text)
    out = TOKEN_PREFIX_PATTERNS.sub(r"\1[REDACTED]", out)
    out = JSON_SECRET_FIELD_PATTERN.sub(r"\1[REDACTED]\3", out)
    out = FORM_SECRET_FIELD_PATTERN.sub(r"\1=[REDACTED]", out)
    return out


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    """Return a copy of HTTP headers with all sensitive values redacted."""
    safe: dict[str, str] = {}
    for k, v in headers.items():
        if k.lower() in SENSITIVE_HEADER_NAMES:
            if k.lower() == "authorization" and " " in v:
                scheme = v.split(" ", 1)[0]
                safe[k] = f"{scheme} [REDACTED]"
            else:
                safe[k] = "[REDACTED]"
        else:
            safe[k] = redact_text(str(v))
    return safe


def infer_auth_kind(token: str, *, has_refresh: bool = False) -> str:
    if has_refresh or token.startswith("mcp_oauth_"):
        return "oauth"
    if token.startswith(("fuk_", "bbs_")):
        return "api_key"
    return "token"


@dataclass
class StoredCredentials:
    """Persisted per-profile credentials in credentials.<profile>.json (0600)."""

    access_token: str
    refresh_token: str | None = None
    token_type: str = "Bearer"
    auth_kind: str = "oauth"
    scope: str | None = None
    expires_at: float | None = None
    client_id: str | None = "fuckuestc-cli"
    token_endpoint: str | None = None
    issuer: str | None = None
    updated_at: float | None = None

    def is_expired(self, *, skew_seconds: float = 0.0) -> bool:
        if self.expires_at is None:
            return False
        return (time.time() + skew_seconds) >= self.expires_at

    @classmethod
    def from_oauth_response(
        cls,
        payload: Mapping[str, Any],
        *,
        existing: StoredCredentials | None = None,
        client_id: str = "fuckuestc-cli",
        token_endpoint: str | None = None,
        issuer: str | None = None,
        default_scope: str | None = None,
    ) -> StoredCredentials:
        access_token = str(payload.get("access_token") or "").strip()
        if not access_token:
            raise CliError("OAuth token response missing access_token.", ExitCode.AUTH)

        raw_refresh = payload.get("refresh_token")
        if isinstance(raw_refresh, str) and raw_refresh.strip():
            refresh_token: str | None = raw_refresh.strip()
        elif existing is not None:
            refresh_token = existing.refresh_token
        else:
            refresh_token = None

        now = time.time()
        expires_at: float | None = None
        raw_expires_in = payload.get("expires_in")
        if raw_expires_in is not None:
            try:
                expires_in = float(raw_expires_in)
                if expires_in > 0:
                    expires_at = now + expires_in
            except (TypeError, ValueError):
                expires_at = None

        scope_val = payload.get("scope")
        if isinstance(scope_val, str) and scope_val.strip():
            scope: str | None = scope_val.strip()
        elif existing is not None and existing.scope:
            scope = existing.scope
        else:
            scope = default_scope

        return cls(
            access_token=access_token,
            refresh_token=refresh_token,
            token_type=str(payload.get("token_type") or "Bearer"),
            auth_kind="oauth",
            scope=scope,
            expires_at=expires_at,
            client_id=client_id,
            token_endpoint=token_endpoint or (existing.token_endpoint if existing else None),
            issuer=issuer or (existing.issuer if existing else None),
            updated_at=now,
        )


@dataclass
class ResolvedToken:
    """Effective token after checking override -> flag -> env -> stored file."""

    token: str | None
    source: str  # "override" | "flag" | "env" | "file" | "none"
    stored: StoredCredentials | None = None

    @property
    def can_refresh(self) -> bool:
        return (
            self.source == "file"
            and self.stored is not None
            and bool(self.stored.refresh_token)
        )


def get_credentials_path(profile_name: str, config_dir: Path | None = None) -> Path:
    """Return path to credentials.<profile>.json."""
    safe_profile = validate_profile_name(profile_name)
    base = config_dir if config_dir is not None else get_config_dir()
    return base / f"credentials.{safe_profile}.json"


def load_credentials(
    profile_name: str, config_dir: Path | None = None
) -> StoredCredentials | None:
    """Load stored credentials for profile_name, or None if not logged in."""
    path = get_credentials_path(profile_name, config_dir)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CliError(
            f"Failed to read credentials file '{path}': {exc}",
            ExitCode.ERROR,
        ) from exc

    if not isinstance(raw, dict):
        return None
    access_token = str(raw.get("access_token") or "").strip()
    if not access_token:
        return None

    refresh_raw = raw.get("refresh_token")
    refresh_token = str(refresh_raw).strip() if isinstance(refresh_raw, str) and refresh_raw.strip() else None

    expires_raw = raw.get("expires_at")
    expires_at: float | None = None
    if expires_raw is not None:
        try:
            expires_at = float(expires_raw)
        except (TypeError, ValueError):
            expires_at = None

    updated_raw = raw.get("updated_at")
    updated_at: float | None = None
    if updated_raw is not None:
        try:
            updated_at = float(updated_raw)
        except (TypeError, ValueError):
            updated_at = None

    return StoredCredentials(
        access_token=access_token,
        refresh_token=refresh_token,
        token_type=str(raw.get("token_type") or "Bearer"),
        auth_kind=str(
            raw.get("auth_kind")
            or infer_auth_kind(access_token, has_refresh=bool(refresh_token))
        ),
        scope=str(raw["scope"]).strip() if isinstance(raw.get("scope"), str) and raw["scope"].strip() else None,
        expires_at=expires_at,
        client_id=str(raw["client_id"]) if isinstance(raw.get("client_id"), str) else "fuckuestc-cli",
        token_endpoint=str(raw["token_endpoint"]) if isinstance(raw.get("token_endpoint"), str) else None,
        issuer=str(raw["issuer"]) if isinstance(raw.get("issuer"), str) else None,
        updated_at=updated_at,
    )


def save_credentials(
    profile_name: str,
    creds: StoredCredentials,
    config_dir: Path | None = None,
) -> Path:
    """Persist credentials.<profile>.json atomically with strict 0700 dir / 0600 file modes."""
    safe_profile = validate_profile_name(profile_name)
    base = ensure_config_dir(config_dir)
    target = base / f"credentials.{safe_profile}.json"
    tmp_path = base / f".credentials.{safe_profile}.json.tmp.{os.getpid()}"

    if creds.updated_at is None:
        creds.updated_at = time.time()
    payload = json.dumps(asdict(creds), ensure_ascii=False, indent=2) + "\n"

    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, target)
    os.chmod(target, 0o600)
    return target


def delete_credentials(profile_name: str, config_dir: Path | None = None) -> bool:
    """Remove credentials.<profile>.json if present."""
    path = get_credentials_path(profile_name, config_dir)
    if not path.exists():
        return False
    path.unlink()
    return True


def resolve_active_token(
    profile_name: str,
    *,
    token_override: str | None = None,
    cli_token: str | None = None,
    config_dir: Path | None = None,
) -> ResolvedToken:
    """Resolve effective Bearer token according to precedence contract."""
    if token_override is not None and token_override.strip():
        return ResolvedToken(token=token_override.strip(), source="override")
    if cli_token is not None and cli_token.strip():
        return ResolvedToken(token=cli_token.strip(), source="flag")
    env_tok = os.environ.get("FUCKUESTC_TOKEN", "").strip()
    if env_tok:
        return ResolvedToken(token=env_tok, source="env")
    stored = load_credentials(profile_name, config_dir)
    if stored is not None and stored.access_token:
        return ResolvedToken(token=stored.access_token, source="file", stored=stored)
    return ResolvedToken(token=None, source="none")
