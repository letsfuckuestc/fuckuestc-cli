"""Shared pytest fixtures for fuckuestc_cli unit tests."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from fuckuestc_cli.http_client import set_test_sleep, set_test_transport
from fuckuestc_cli.oauth_flow import set_test_browser_opener
from fuckuestc_cli.updater import set_test_auto_update_check

ISOLATED_ENV_VARS = (
    "FUCKUESTC_TOKEN",
    "FUCKUESTC_PROFILE",
    "FUCKUESTC_ACCOUNT_URL",
    "FUCKUESTC_WIKI_URL",
    "FUCKUESTC_BBS_URL",
    "FUCKUESTC_NO_PROXY",
    "FUCKUESTC_NO_UPDATE_CHECK",
    "CI",
    "ALL_PROXY",
    "all_proxy",
    "HTTPS_PROXY",
    "https_proxy",
    "HTTP_PROXY",
    "http_proxy",
    "NO_PROXY",
    "no_proxy",
    "DISPLAY",
    "WAYLAND_DISPLAY",
    "SSH_CONNECTION",
    "SSH_CLIENT",
    "SSH_TTY",
)


@pytest.fixture(autouse=True)
def isolated_cli_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Any:
    """Isolate config/credentials to tmp_path and disable real sleeps in all tests."""
    cfg_dir = tmp_path / "fuckuestc-config"
    monkeypatch.setenv("FUCKUESTC_CONFIG_DIR", str(cfg_dir))
    for var in ISOLATED_ENV_VARS:
        monkeypatch.delenv(var, raising=False)

    set_test_transport(None)
    set_test_sleep(lambda _sec: None)
    set_test_browser_opener(None)
    set_test_auto_update_check(False)
    yield cfg_dir
    set_test_transport(None)
    set_test_sleep(None)
    set_test_browser_opener(None)
    set_test_auto_update_check(False)


@pytest.fixture
def config_dir(isolated_cli_environment: Path) -> Path:
    """Return the isolated configuration directory Path for the current test."""
    return isolated_cli_environment


@pytest.fixture
def cli_runner() -> CliRunner:
    """Return a Typer CliRunner instance."""
    return CliRunner()


@pytest.fixture
def install_mock_transport() -> Callable[[Callable[[httpx.Request], httpx.Response]], httpx.MockTransport]:
    """Helper fixture to register an httpx.MockTransport handler for the active test."""

    def _install(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
        transport = httpx.MockTransport(handler)
        set_test_transport(transport)
        return transport

    return _install
