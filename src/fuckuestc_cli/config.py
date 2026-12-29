"""Profile and configuration management (~/.config/fuckuestc/config.toml)."""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import tomllib
from typing import Any
from urllib.parse import urlsplit

from .errors import CliError, ExitCode

DEFAULT_PROFILE_NAME = "prod"
DEFAULT_ACCOUNT_URL = "https://account.fuckuestc.com"
DEFAULT_WIKI_URL = "https://fuckuestc.com"
DEFAULT_BBS_URL = "https://bbs.fuckuestc.com"

VALID_FORMATS = ("auto", "table", "json", "jsonl", "markdown", "plain")
PROFILE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def is_no_proxy_env() -> bool:
    """Return True when FUCKUESTC_NO_PROXY disables environment proxy usage."""
    val = os.environ.get("FUCKUESTC_NO_PROXY", "").strip().lower()
    return val in ("1", "true", "yes", "on")


def validate_profile_name(name: str) -> str:
    """Validate profile name to prevent path traversal or TOML key ambiguity."""
    cleaned = (name or "").strip()
    if not cleaned or not PROFILE_NAME_RE.fullmatch(cleaned):
        raise CliError(
            f"Invalid profile name '{name}'. Use 1-64 alphanumeric, '.', '_', or '-' characters.",
            ExitCode.USAGE,
        )
    return cleaned


def normalize_base_url(url: str, *, field_name: str = "URL") -> str:
    """Validate an http(s) base URL and strip trailing slashes."""
    cleaned = (url or "").strip().rstrip("/")
    parsed = urlsplit(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CliError(
            f"Invalid {field_name} '{url}': must be an http:// or https:// URL.",
            ExitCode.USAGE,
        )
    return cleaned


def get_config_dir() -> Path:
    """Return the active fuckuestc configuration directory."""
    override = os.environ.get("FUCKUESTC_CONFIG_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "fuckuestc"
    return Path.home() / ".config" / "fuckuestc"


def ensure_config_dir(config_dir: Path | None = None) -> Path:
    """Ensure the configuration directory exists with 0700 permissions."""
    target = config_dir if config_dir is not None else get_config_dir()
    target.mkdir(parents=True, exist_ok=True)
    os.chmod(target, 0o700)
    return target


def get_config_path(config_dir: Path | None = None) -> Path:
    """Return path to config.toml."""
    base = config_dir if config_dir is not None else get_config_dir()
    return base / "config.toml"


@dataclass
class ProfileConfig:
    """Service base URLs for a named environment profile."""

    account_url: str = DEFAULT_ACCOUNT_URL
    wiki_url: str = DEFAULT_WIKI_URL
    bbs_url: str = DEFAULT_BBS_URL

    def service_url(self, service: str) -> str:
        key = service.lower()
        if key == "account":
            return self.account_url
        if key == "wiki":
            return self.wiki_url
        if key == "bbs":
            return self.bbs_url
        raise CliError(
            f"Unknown service '{service}'. Expected one of: account, wiki, bbs.",
            ExitCode.USAGE,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "account_url": self.account_url,
            "wiki_url": self.wiki_url,
            "bbs_url": self.bbs_url,
        }


@dataclass
class AppConfig:
    """Parsed representation of ~/.config/fuckuestc/config.toml."""

    current_profile: str = DEFAULT_PROFILE_NAME
    default_format: str = "auto"
    timeout: float = 20.0
    retries: int = 2
    auto_update_check: bool = True
    profiles: dict[str, ProfileConfig] = field(
        default_factory=lambda: {DEFAULT_PROFILE_NAME: ProfileConfig()}
    )

    def ensure_defaults(self) -> None:
        if DEFAULT_PROFILE_NAME not in self.profiles:
            self.profiles[DEFAULT_PROFILE_NAME] = ProfileConfig()
        if not self.current_profile:
            self.current_profile = DEFAULT_PROFILE_NAME


def _toml_quote(val: str) -> str:
    escaped = (
        val.replace("\\", "\\\\")
        .replace('"', '\\"')
        .replace("\n", "\\n")
        .replace("\r", "\\r")
        .replace("\t", "\\t")
    )
    return f'"{escaped}"'


def serialize_config_toml(cfg: AppConfig) -> str:
    """Serialize AppConfig deterministically to valid TOML."""
    cfg.ensure_defaults()
    lines = [
        f"current_profile = {_toml_quote(cfg.current_profile)}",
        f"default_format = {_toml_quote(cfg.default_format)}",
        f"timeout = {float(cfg.timeout)}",
        f"retries = {int(cfg.retries)}",
        f"auto_update_check = {'true' if cfg.auto_update_check else 'false'}",
    ]
    ordered_names = [DEFAULT_PROFILE_NAME] + sorted(
        k for k in cfg.profiles if k != DEFAULT_PROFILE_NAME
    )
    for name in ordered_names:
        prof = cfg.profiles[name]
        key_expr = name if re.fullmatch(r"[A-Za-z0-9_-]+", name) else _toml_quote(name)
        lines.append("")
        lines.append(f"[profiles.{key_expr}]")
        lines.append(f"account_url = {_toml_quote(prof.account_url)}")
        lines.append(f"wiki_url = {_toml_quote(prof.wiki_url)}")
        lines.append(f"bbs_url = {_toml_quote(prof.bbs_url)}")
    lines.append("")
    return "\n".join(lines)


def load_config(config_dir: Path | None = None) -> AppConfig:
    """Load config.toml from disk, returning defaults if missing."""
    path = get_config_path(config_dir)
    if not path.exists():
        return AppConfig()
    try:
        raw_bytes = path.read_bytes()
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise CliError(
            f"Failed to parse configuration file '{path}': {exc}",
            ExitCode.ERROR,
        ) from exc

    current_profile = str(parsed.get("current_profile") or DEFAULT_PROFILE_NAME)
    default_format = str(parsed.get("default_format") or "auto").lower()
    if default_format not in VALID_FORMATS:
        default_format = "auto"

    try:
        timeout = float(parsed.get("timeout", 20.0))
        if timeout <= 0:
            timeout = 20.0
    except (TypeError, ValueError):
        timeout = 20.0

    try:
        retries = int(parsed.get("retries", 2))
        if retries < 0:
            retries = 0
    except (TypeError, ValueError):
        retries = 2

    raw_auc = parsed.get("auto_update_check", True)
    if isinstance(raw_auc, bool):
        auto_update_check = raw_auc
    elif isinstance(raw_auc, str):
        auto_update_check = raw_auc.strip().lower() not in ("false", "0", "no", "off")
    else:
        auto_update_check = bool(raw_auc)

    profiles: dict[str, ProfileConfig] = {DEFAULT_PROFILE_NAME: ProfileConfig()}
    raw_profiles = parsed.get("profiles")
    if isinstance(raw_profiles, dict):
        for name, table in raw_profiles.items():
            if not isinstance(table, dict):
                continue
            valid_name = validate_profile_name(str(name))
            profiles[valid_name] = ProfileConfig(
                account_url=normalize_base_url(
                    str(table.get("account_url") or DEFAULT_ACCOUNT_URL),
                    field_name=f"profiles.{valid_name}.account_url",
                ),
                wiki_url=normalize_base_url(
                    str(table.get("wiki_url") or DEFAULT_WIKI_URL),
                    field_name=f"profiles.{valid_name}.wiki_url",
                ),
                bbs_url=normalize_base_url(
                    str(table.get("bbs_url") or DEFAULT_BBS_URL),
                    field_name=f"profiles.{valid_name}.bbs_url",
                ),
            )

    cfg = AppConfig(
        current_profile=validate_profile_name(current_profile),
        default_format=default_format,
        timeout=timeout,
        retries=retries,
        auto_update_check=auto_update_check,
        profiles=profiles,
    )
    cfg.ensure_defaults()
    return cfg


def save_config(cfg: AppConfig, config_dir: Path | None = None) -> Path:
    """Persist config.toml atomically inside a 0700 directory."""
    base = ensure_config_dir(config_dir)
    target = base / "config.toml"
    tmp_path = base / f".config.toml.tmp.{os.getpid()}"
    content = serialize_config_toml(cfg).encode("utf-8")
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, content)
    finally:
        os.close(fd)
    os.chmod(tmp_path, 0o600)
    os.replace(tmp_path, target)
    return target


def resolve_effective_profile(
    cfg: AppConfig,
    *,
    profile_override: str | None = None,
    account_url_override: str | None = None,
    wiki_url_override: str | None = None,
    bbs_url_override: str | None = None,
) -> tuple[str, ProfileConfig]:
    """Resolve effective profile name and URLs respecting flag > env > config precedence."""
    env_profile = os.environ.get("FUCKUESTC_PROFILE", "").strip() or None
    chosen_name = validate_profile_name(
        profile_override or env_profile or cfg.current_profile or DEFAULT_PROFILE_NAME
    )

    env_account = os.environ.get("FUCKUESTC_ACCOUNT_URL", "").strip() or None
    env_wiki = os.environ.get("FUCKUESTC_WIKI_URL", "").strip() or None
    env_bbs = os.environ.get("FUCKUESTC_BBS_URL", "").strip() or None
    has_any_url_override = any(
        (
            account_url_override,
            wiki_url_override,
            bbs_url_override,
            env_account,
            env_wiki,
            env_bbs,
        )
    )

    if chosen_name in cfg.profiles:
        base_prof = cfg.profiles[chosen_name]
    elif has_any_url_override:
        base_prof = ProfileConfig()
    else:
        raise CliError(
            f"Profile '{chosen_name}' is not configured.",
            ExitCode.NOT_FOUND,
            hint=f"Run 'fu config profile list' or 'fu config profile add {chosen_name} --account-url ...'.",
        )

    resolved = ProfileConfig(
        account_url=normalize_base_url(
            account_url_override or env_account or base_prof.account_url,
            field_name="account_url",
        ),
        wiki_url=normalize_base_url(
            wiki_url_override or env_wiki or base_prof.wiki_url,
            field_name="wiki_url",
        ),
        bbs_url=normalize_base_url(
            bbs_url_override or env_bbs or base_prof.bbs_url,
            field_name="bbs_url",
        ),
    )
    return chosen_name, resolved


def apply_config_setting(cfg: AppConfig, key: str, value: str, *, active_profile: str | None = None) -> dict[str, Any]:
    """Mutate a setting on AppConfig by key, validating types and allowed values."""
    cleaned_key = key.strip()
    raw_val = value.strip()

    if cleaned_key == "default_format":
        fmt = raw_val.lower()
        if fmt not in VALID_FORMATS:
            raise CliError(
                f"Invalid default_format '{value}'. Expected one of: {', '.join(VALID_FORMATS)}.",
                ExitCode.USAGE,
            )
        cfg.default_format = fmt
        return {"key": "default_format", "value": fmt}

    if cleaned_key == "timeout":
        try:
            t_val = float(raw_val)
        except ValueError as exc:
            raise CliError(f"Invalid timeout '{value}': must be a positive number.", ExitCode.USAGE) from exc
        if t_val <= 0:
            raise CliError("timeout must be greater than 0.", ExitCode.USAGE)
        cfg.timeout = t_val
        return {"key": "timeout", "value": t_val}

    if cleaned_key == "retries":
        try:
            r_val = int(raw_val)
        except ValueError as exc:
            raise CliError(f"Invalid retries '{value}': must be a non-negative integer.", ExitCode.USAGE) from exc
        if r_val < 0 or r_val > 10:
            raise CliError("retries must be between 0 and 10.", ExitCode.USAGE)
        cfg.retries = r_val
        return {"key": "retries", "value": r_val}

    if cleaned_key == "auto_update_check":
        lowered = raw_val.lower()
        if lowered in ("true", "1", "yes", "on"):
            cfg.auto_update_check = True
            return {"key": "auto_update_check", "value": True}
        if lowered in ("false", "0", "no", "off"):
            cfg.auto_update_check = False
            return {"key": "auto_update_check", "value": False}
        raise CliError(
            f"Invalid auto_update_check '{value}': expected true or false.",
            ExitCode.USAGE,
        )

    if cleaned_key == "current_profile":
        p_name = validate_profile_name(raw_val)
        if p_name not in cfg.profiles:
            raise CliError(f"Profile '{p_name}' does not exist.", ExitCode.NOT_FOUND)
        cfg.current_profile = p_name
        return {"key": "current_profile", "value": p_name}

    if cleaned_key in ("account_url", "wiki_url", "bbs_url"):
        prof_name = active_profile or cfg.current_profile or DEFAULT_PROFILE_NAME
        prof = cfg.profiles.setdefault(prof_name, ProfileConfig())
        norm = normalize_base_url(raw_val, field_name=cleaned_key)
        setattr(prof, cleaned_key, norm)
        return {"key": f"profiles.{prof_name}.{cleaned_key}", "value": norm}

    m = re.fullmatch(r"profiles\.([A-Za-z0-9._-]+)\.(account_url|wiki_url|bbs_url)", cleaned_key)
    if m:
        prof_name = validate_profile_name(m.group(1))
        url_field = m.group(2)
        prof = cfg.profiles.setdefault(prof_name, ProfileConfig())
        norm = normalize_base_url(raw_val, field_name=cleaned_key)
        setattr(prof, url_field, norm)
        return {"key": f"profiles.{prof_name}.{url_field}", "value": norm}

    raise CliError(
        f"Unknown config key '{key}'. Supported keys: default_format, timeout, retries, auto_update_check, current_profile, account_url, wiki_url, bbs_url, profiles.<name>.<account_url|wiki_url|bbs_url>.",
        ExitCode.USAGE,
    )
