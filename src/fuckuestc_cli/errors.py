"""Frozen exit codes and structured CLI exception types."""

from __future__ import annotations

from enum import IntEnum
from typing import Any


class ExitCode(IntEnum):
    """Standardized CLI exit codes (0..8)."""

    OK = 0
    ERROR = 1
    USAGE = 2
    AUTH = 3
    PERMISSION = 4
    NOT_FOUND = 5
    CONFLICT = 6
    RATE_LIMITED = 7
    INCOMPLETE = 8


class CliError(Exception):
    """Structured CLI exception mapped to deterministic exit codes."""

    def __init__(
        self,
        message: str,
        exit_code: int = ExitCode.ERROR,
        *,
        hint: str | None = None,
        payload: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        try:
            self.exit_code: int = ExitCode(int(exit_code))
        except ValueError:
            self.exit_code = int(exit_code)
        self.hint = hint
        self.payload = payload
