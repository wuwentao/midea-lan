"""Legacy LAN transport of the SK-101 "NetHome" Wi-Fi module.

The SK-101 module answers XML discovery on UDP 20086 and accepts control on
TCP 20088. It does not use the little-endian ``5a5a0111`` envelope of the
current modules. The module uses this protocol:

1. A 40-byte header with big-endian fields.
2. A login (type 0x0004). The user is the module serial number and the
   password is the terminal password. The proof is
   ``MD5(header + user + password)``. The reply gives a result code, a
   session ID, a 16-byte session key and an XML description. Its last 16
   bytes repeat the proof of the request.
3. Data frames (type 0x0020) carry the plain appliance frame. The signature is
   ``MD5(header + data + session key)``. The reply carries the session ID, the
   result code and the appliance frame. Its signature is
   ``MD5(reply without signature + session key)``.

The captured replies use version 0x01 while requests use 0x15.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import md5

from .exceptions import MessageWrongFormat

# Factory default of the module, printed in the SK-101 manual; not a secret.
LEGACY_DEFAULT_PASSWORD = "12345678"  # noqa: S105

LEGACY_HEADER_LENGTH = 40
LEGACY_SIGNATURE_LENGTH = 16
LEGACY_RESULT_LENGTH = 4
LEGACY_SESSION_ID_LENGTH = 4
LEGACY_SESSION_KEY_LENGTH = 16
LEGACY_MIN_FRAME_LENGTH = (
    LEGACY_HEADER_LENGTH + LEGACY_RESULT_LENGTH + LEGACY_SIGNATURE_LENGTH
)

LEGACY_MAGIC = b"\x5a\x5a"
LEGACY_VERSION = 0x15
LEGACY_REPLY_VERSION = 0x01
LEGACY_DATA_FLAG = 0x01
LEGACY_DATA_MARK = 0xC0
LEGACY_LOGIN_TYPE = 0x0004
LEGACY_DATA_TYPE = 0x0020
LEGACY_REPLY_BIT = 0x8000
LEGACY_LOGIN_REPLY_TYPE = LEGACY_LOGIN_TYPE | LEGACY_REPLY_BIT
LEGACY_DATA_REPLY_TYPE = LEGACY_DATA_TYPE | LEGACY_REPLY_BIT
LEGACY_RESULT_OK = 0
LEGACY_NO_APPLIANCE_RESULT = 6044
LEGACY_LOGIN_TIMEOUT_MS = 1000
LEGACY_DATA_TIMEOUT_MS = 3000
# The module sends an empty reply about 9.6 s after a query that the appliance
# does not answer, and it handles one query at a time. Wait past that delay.
LEGACY_QUERY_TIMEOUT = 12

_VERSION_OFFSET = 2
_FLAG_OFFSET = 3
_LENGTH_SLICE = slice(4, 6)
_TYPE_SLICE = slice(6, 8)
_MESSAGE_ID_SLICE = slice(8, 12)
_TIME_SLICE = slice(12, 20)
_TIMEOUT_SLICE = slice(26, 28)
_MARK_OFFSET = 36
_RESULT_SLICE = slice(LEGACY_HEADER_LENGTH, LEGACY_HEADER_LENGTH + LEGACY_RESULT_LENGTH)
_PAYLOAD_START = LEGACY_HEADER_LENGTH + LEGACY_RESULT_LENGTH
_SESSION_KEY_START = _PAYLOAD_START + LEGACY_SESSION_ID_LENGTH
_LOGIN_XML_START = _SESSION_KEY_START + LEGACY_SESSION_KEY_LENGTH
_CENTURY = 100


@dataclass(frozen=True)
class LegacySession:
    """Session that a successful legacy login returns."""

    session_id: bytes
    key: bytes


class LegacyLoginRejected(MessageWrongFormat):
    """A structurally valid login reply explicitly rejected the login."""


def _time_bytes(now: datetime) -> bytes:
    return bytes(
        [
            0,
            now.second,
            now.minute,
            now.hour,
            now.day,
            now.month,
            now.year // _CENTURY,
            now.year % _CENTURY,
        ],
    )


def _build_header(
    length: int,
    msg_type: int,
    timeout_ms: int,
    now: datetime,
) -> bytearray:
    header = bytearray(LEGACY_HEADER_LENGTH)
    header[: len(LEGACY_MAGIC)] = LEGACY_MAGIC
    header[_VERSION_OFFSET] = LEGACY_VERSION
    header[_LENGTH_SLICE] = length.to_bytes(2, "big")
    header[_TYPE_SLICE] = msg_type.to_bytes(2, "big")
    header[_TIME_SLICE] = _time_bytes(now)
    header[_TIMEOUT_SLICE] = timeout_ms.to_bytes(2, "big")
    return header


def _md5(*parts: bytes) -> bytes:
    digest = md5(usedforsecurity=False)
    for part in parts:
        digest.update(part)
    return digest.digest()


def build_login(
    user: str,
    password: str = LEGACY_DEFAULT_PASSWORD,
    now: datetime | None = None,
) -> bytes:
    """Build the login frame for one module."""
    header = _build_header(
        LEGACY_HEADER_LENGTH + LEGACY_SIGNATURE_LENGTH,
        LEGACY_LOGIN_TYPE,
        LEGACY_LOGIN_TIMEOUT_MS,
        now or datetime.now(tz=UTC),
    )
    proof = _md5(bytes(header), (user + password).encode())
    return bytes(header) + proof


def build_data(
    session: LegacySession,
    data: bytes,
    now: datetime | None = None,
) -> bytes:
    """Wrap one appliance frame in a signed data frame."""
    header = _build_header(
        LEGACY_HEADER_LENGTH + len(data) + LEGACY_SIGNATURE_LENGTH,
        LEGACY_DATA_TYPE,
        LEGACY_DATA_TIMEOUT_MS,
        now or datetime.now(tz=UTC),
    )
    header[_FLAG_OFFSET] = LEGACY_DATA_FLAG
    header[_MESSAGE_ID_SLICE] = session.session_id
    header[_MARK_OFFSET] = LEGACY_DATA_MARK
    signature = _md5(bytes(header), data, session.key)
    return bytes(header) + data + signature


def frame_length(header: bytes) -> int:
    """Return the total frame length that a header declares."""
    return int.from_bytes(header[_LENGTH_SLICE], "big")


def frame_result(frame: bytes) -> int:
    """Return the result code of a reply frame."""
    return int.from_bytes(frame[_RESULT_SLICE], "big")


def _frame_type(frame: bytes) -> int:
    return int.from_bytes(frame[_TYPE_SLICE], "big")


def is_login_reply_header(header: bytes) -> bool:
    """Identify a big-endian V1 legacy login reply, excluding plain 5a5a0111."""
    return (
        header.startswith(LEGACY_MAGIC)
        and len(header) > _FLAG_OFFSET
        and header[_VERSION_OFFSET] == LEGACY_REPLY_VERSION
        and header[_FLAG_OFFSET] in (0, LEGACY_DATA_FLAG)
        and _frame_type(header) == LEGACY_LOGIN_REPLY_TYPE
    )


def _check_reply_structure(frame: bytes, msg_type: int) -> None:
    if len(frame) < LEGACY_MIN_FRAME_LENGTH or frame_length(frame) != len(frame):
        msg = f"legacy reply of {len(frame)} bytes has a wrong length"
        raise MessageWrongFormat(msg)
    if (
        not frame.startswith(LEGACY_MAGIC)
        or frame[_VERSION_OFFSET] != LEGACY_REPLY_VERSION
        or (msg_type == LEGACY_LOGIN_REPLY_TYPE and not is_login_reply_header(frame))
        or _frame_type(frame) != msg_type
    ):
        msg = f"frame is not a legacy reply of type {msg_type:#06x}"
        raise MessageWrongFormat(msg)


def parse_login_reply(frame: bytes, request: bytes) -> LegacySession:
    """Return the session of a successful login reply to the login request.

    Raises MessageWrongFormat if the frame has a wrong structure, if it does
    not repeat the proof of the request, or if the login failed.
    """
    _check_reply_structure(frame, LEGACY_LOGIN_REPLY_TYPE)
    if frame[-LEGACY_SIGNATURE_LENGTH:] != request[-LEGACY_SIGNATURE_LENGTH:]:
        raise MessageWrongFormat("legacy login reply to another request")
    result = frame_result(frame)
    if result != LEGACY_RESULT_OK:
        msg = f"legacy login rejected, result {result}"
        raise LegacyLoginRejected(msg)
    if len(frame) < _LOGIN_XML_START + LEGACY_SIGNATURE_LENGTH:
        raise MessageWrongFormat("legacy login reply has no session fields")
    return LegacySession(
        session_id=bytes(frame[_PAYLOAD_START:_SESSION_KEY_START]),
        key=bytes(frame[_SESSION_KEY_START:_LOGIN_XML_START]),
    )


def fetch_frames(buffer: bytes) -> tuple[list[bytes], bytes]:
    """Split a receive buffer into whole frames and the remaining bytes."""
    frames = []
    while len(buffer) >= LEGACY_HEADER_LENGTH:
        if buffer[: len(LEGACY_MAGIC)] != LEGACY_MAGIC:
            raise MessageWrongFormat("not a legacy 5a5a frame")
        length = frame_length(buffer)
        # A declared length below the minimum would never consume the buffer.
        if length < LEGACY_MIN_FRAME_LENGTH:
            raise MessageWrongFormat("legacy frame length below minimum")
        if len(buffer) < length:
            break
        frames.append(bytes(buffer[:length]))
        buffer = buffer[length:]
    return frames, bytes(buffer)


def is_data_reply(frame: bytes) -> bool:
    """Identify a data reply before interpreting its result."""
    return _frame_type(frame) == LEGACY_DATA_REPLY_TYPE


def frame_payload(frame: bytes, session: LegacySession) -> bytes | None:
    """Return the appliance frame of a successful data reply.

    Only a payload-free 6044 reports a missing appliance reply (empty bytes).
    Return None for other module results, empty successes and unrelated frames.
    Raises MessageWrongFormat if a data reply has
    a wrong structure, another session ID or a wrong signature.
    """
    if not is_data_reply(frame):
        return None
    _check_reply_structure(frame, LEGACY_DATA_REPLY_TYPE)
    if frame[_MESSAGE_ID_SLICE] != session.session_id:
        raise MessageWrongFormat("legacy reply of another session")
    body = frame[:-LEGACY_SIGNATURE_LENGTH]
    result = frame_result(frame)
    payload = body[_PAYLOAD_START:]
    # The module's 6044 timeout reply has no payload and no known signature.
    # Every other reply must be authenticated before its result is trusted.
    if result == LEGACY_NO_APPLIANCE_RESULT and not payload:
        return b""
    if _md5(body, session.key) != frame[-LEGACY_SIGNATURE_LENGTH:]:
        raise MessageWrongFormat("legacy reply with a wrong signature")
    if result != LEGACY_RESULT_OK or not payload:
        return None
    return bytes(payload)
