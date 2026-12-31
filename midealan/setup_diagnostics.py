"""Credential-free diagnostics shared by discovery and runtime transports."""

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import StrEnum, auto


class SetupStage(StrEnum):
    """Operation in progress when a failure occurred."""

    CLOUD_LOGIN = auto()
    TOKEN_LOOKUP = auto()
    TLS_CERT = auto()
    CLOUD_QUERY = auto()
    CLOUD_CONTROL = auto()
    STATUS_QUERY = auto()


class CloudErrorCode(StrEnum):
    """Stable identifiers suitable for localization."""

    CLOUD_LOGIN_FAILED = auto()
    CLOUD_UNAVAILABLE = auto()
    CLOUD_TIMEOUT = auto()
    CLOUD_API_ERROR = auto()
    DEVICE_NOT_BOUND = auto()
    TOKEN_UNAVAILABLE = auto()
    TOKEN_INVALID = auto()
    TOKEN_INPUT_INVALID = auto()
    TLS_CERT_UNAVAILABLE = auto()
    TLS_CERT_FAILED = auto()
    CLOUD_CONTROL_UNSUPPORTED = auto()
    CLOUD_QUERY_FAILED = auto()
    CLOUD_QUERY_TIMEOUT = auto()
    CLOUD_INVALID_RESPONSE = auto()
    CLOUD_CONTROL_FAILED = auto()
    CLOUD_CONTROL_TIMEOUT = auto()


@dataclass(frozen=True, slots=True)
class SetupFailure:
    """Safe to retain after the socket and its credentials are discarded."""

    stage: str
    code: str
    method: int | None = None
    cloud_error_code: int | None = None


def probe_failure(device: object, method: int | None = None) -> SetupFailure:
    """Copy the optional per-device LAN result without importing its implementation."""
    failure = getattr(device, "last_connection_error", None)
    stage = getattr(failure, "stage", None)
    code = getattr(failure, "code", None)
    if isinstance(stage, str) and isinstance(code, str):
        return SetupFailure(str(stage), str(code), method)
    return SetupFailure("tcp_connect", "lan_unknown_error", method)


_LOGGER = logging.getLogger(__name__)
DEFAULT_METHOD = 99
_attempts: ContextVar[list[SetupFailure] | None] = ContextVar(
    "connection_attempts",
    default=None,
)


@contextmanager
def capture_connection_errors() -> Iterator[list[SetupFailure]]:
    """Collect one discovery operation's errors without changing key iterator APIs."""
    attempts: list[SetupFailure] = []
    token = _attempts.set(attempts)
    try:
        yield attempts
    finally:
        _attempts.reset(token)


def record_connection_error(error: SetupFailure) -> None:
    """Append only bounded metadata, never credentials or raw exception text."""
    attempts = _attempts.get()
    if attempts is not None:
        attempts.append(error)
    _LOGGER.debug(
        "stage=%s method=%s error=%s api_code=%s",
        error.stage,
        error.method,
        error.code,
        error.cloud_error_code,
    )


def summarize_connection_errors(
    attempts: list[SetupFailure],
) -> SetupFailure:
    """Prefer a real probe over lookup misses and a rejected built-in fallback.

    Only summarize after all candidates failed. Preserve the earliest failure
    within a stage so a later home or fallback cannot erase the primary error.
    """

    def priority(error: SetupFailure) -> int:
        if error.stage in {SetupStage.STATUS_QUERY, SetupStage.CLOUD_QUERY}:
            return 5
        if error.method == DEFAULT_METHOD:
            return 0
        if error.stage not in {
            SetupStage.TOKEN_LOOKUP,
            SetupStage.CLOUD_LOGIN,
            SetupStage.TLS_CERT,
        }:
            return 4
        if error.code == CloudErrorCode.TOKEN_UNAVAILABLE:
            return 1
        return 2

    return max(
        attempts,
        key=priority,
        default=SetupFailure(
            "tcp_connect",
            "lan_unknown_error",
        ),
    )
