"""Credential-free diagnostics shared by discovery and runtime transports."""

import asyncio
import errno
from dataclasses import dataclass
from enum import StrEnum, auto

from .exceptions import (
    CannotAuthenticate,
    DataSignDoesntMatch,
    DataUnexpectedLength,
    MessageWrongFormat,
    SocketException,
)


class ConnectionStage(StrEnum):
    """Operation in progress when a failure occurred."""

    TCP_CONNECT = auto()
    TOKEN_AUTH = auto()
    LEGACY_LOGIN = auto()
    TLS_HANDSHAKE = auto()
    STATUS_QUERY = auto()


class ConnectionErrorCode(StrEnum):
    """Stable identifiers suitable for localization."""

    LAN_TIMEOUT = auto()
    LAN_UNREACHABLE = auto()
    LAN_CONNECTION_REFUSED = auto()
    LAN_CONNECTION_RESET = auto()
    LAN_CONNECTION_CLOSED = auto()
    TOKEN_AUTH_FAILED = auto()
    TOKEN_AUTH_TIMEOUT = auto()
    TOKEN_AUTH_INVALID_RESPONSE = auto()
    TOKEN_AUTH_VERIFICATION_FAILED = auto()
    LEGACY_LOGIN_INVALID_RESPONSE = auto()
    TLS_HANDSHAKE_FAILED = auto()
    TLS_HANDSHAKE_TIMEOUT = auto()
    LAN_QUERY_TIMEOUT = auto()
    LAN_PROTOCOL_UNSUPPORTED = auto()
    LAN_UNKNOWN_ERROR = auto()


@dataclass(frozen=True, slots=True)
class ConnectionErrorInfo:
    """Safe to retain after the socket and its credentials are discarded."""

    stage: ConnectionStage
    code: ConnectionErrorCode
    method: int | None = None
    cloud_error_code: int | None = None


def lan_error_code(stage: ConnectionStage, error: Exception) -> ConnectionErrorCode:
    """Classify a handshake cause without retaining exceptions or payloads."""
    cause = error if isinstance(error, OSError) else error.__cause__ or error
    if isinstance(cause, TimeoutError):
        return {
            ConnectionStage.TOKEN_AUTH: ConnectionErrorCode.TOKEN_AUTH_TIMEOUT,
            ConnectionStage.TLS_HANDSHAKE: ConnectionErrorCode.TLS_HANDSHAKE_TIMEOUT,
            ConnectionStage.STATUS_QUERY: ConnectionErrorCode.LAN_QUERY_TIMEOUT,
        }.get(stage, ConnectionErrorCode.LAN_TIMEOUT)
    if isinstance(cause, (OSError, SocketException)):
        return _socket_error(cause)
    if stage == ConnectionStage.LEGACY_LOGIN and isinstance(
        cause,
        (asyncio.IncompleteReadError, ValueError, MessageWrongFormat),
    ):
        return ConnectionErrorCode.LEGACY_LOGIN_INVALID_RESPONSE
    if stage == ConnectionStage.TLS_HANDSHAKE:
        return ConnectionErrorCode.TLS_HANDSHAKE_FAILED
    if stage == ConnectionStage.TOKEN_AUTH:
        return _token_error(cause)
    return ConnectionErrorCode.LAN_UNKNOWN_ERROR


def _token_error(cause: BaseException) -> ConnectionErrorCode:
    if isinstance(cause, CannotAuthenticate):
        return ConnectionErrorCode.TOKEN_AUTH_FAILED
    if isinstance(cause, DataSignDoesntMatch):
        return ConnectionErrorCode.TOKEN_AUTH_VERIFICATION_FAILED
    if isinstance(
        cause,
        (asyncio.IncompleteReadError, MessageWrongFormat, DataUnexpectedLength),
    ):
        return ConnectionErrorCode.TOKEN_AUTH_INVALID_RESPONSE
    return ConnectionErrorCode.LAN_UNKNOWN_ERROR


def _socket_error(cause: OSError | SocketException) -> ConnectionErrorCode:
    if isinstance(cause, ConnectionRefusedError):
        return ConnectionErrorCode.LAN_CONNECTION_REFUSED
    if isinstance(cause, ConnectionResetError):
        return ConnectionErrorCode.LAN_CONNECTION_RESET
    if isinstance(cause, OSError) and cause.errno in {
        errno.ENETUNREACH,
        errno.EHOSTUNREACH,
    }:
        return ConnectionErrorCode.LAN_UNREACHABLE
    if isinstance(cause, SocketException):
        return ConnectionErrorCode.LAN_CONNECTION_CLOSED
    return ConnectionErrorCode.LAN_UNKNOWN_ERROR
