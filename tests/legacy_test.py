"""Midea lan legacy (SK-101) transport test."""

from datetime import UTC, datetime
from hashlib import md5

import pytest

from midealan.exceptions import MessageWrongFormat
from midealan.legacy import (
    LEGACY_DATA_TYPE,
    LEGACY_REPLY_BIT,
    LegacySession,
    build_data,
    build_login,
    fetch_frames,
    frame_length,
    frame_payload,
    frame_result,
    parse_login_reply,
)

_NOW = datetime(2026, 12, 17, 18, 30, 45, tzinfo=UTC)
_SN = "K00DLFF2BV01500000000000"
_SESSION = LegacySession(session_id=b"\x00\x04\x11\xcc", key=bytes(range(16)))


def _reply(msg_type: int, result: int, payload: bytes = b"") -> bytes:
    """Build a module reply frame: header, result, payload, signature."""
    length = 40 + 4 + len(payload) + 16
    header = bytearray(40)
    header[0:2] = b"\x5a\x5a"
    header[4:6] = length.to_bytes(2, "big")
    header[6:8] = msg_type.to_bytes(2, "big")
    return bytes(header) + result.to_bytes(4, "big") + payload + bytes(16)


def _login_reply(result: int = 0) -> bytes:
    """Build a login reply frame with a session and an XML description."""
    xml = b'<?xml version="1.0" ?><response><smartDevice devId="7F0104000000"/>'
    return _reply(0x8004, result, _SESSION.session_id + _SESSION.key + xml)


class TestLegacy:
    """Test the SK-101 login, data frames, and reply parsing."""

    def test_build_login(self) -> None:
        """The login frame has the NetHome header and the MD5 proof."""
        frame = build_login(_SN, "12345678", _NOW)
        # magic, version, flag, length, type, message ID, time, source, timeout.
        assert frame[:28].hex() == (
            "5a5a15000038000400000000002d1e12110c141a00000000000003e8"
        )
        assert frame[28:40] == bytes(12)
        proof = md5(frame[:40] + (_SN + "12345678").encode(), usedforsecurity=False)
        assert frame[40:] == proof.digest()

    def test_build_login_uses_current_time(self) -> None:
        """Without a time, the login frame uses the current time."""
        assert len(build_login(_SN)) == 56

    def test_build_data(self) -> None:
        """A data frame carries the session ID, the frame, and the signature."""
        data = bytes.fromhex("aa20ac000000000000034181")
        frame = build_data(_SESSION, data, _NOW)
        assert frame_length(frame) == len(frame) == 40 + len(data) + 16
        assert frame[2:4] == b"\x15\x01"
        assert frame[6:8] == LEGACY_DATA_TYPE.to_bytes(2, "big")
        assert frame[8:12] == _SESSION.session_id
        assert frame[26:28] == (3000).to_bytes(2, "big")
        assert frame[36] == 0xC0
        assert frame[40:-16] == data
        signature = md5(frame[:40] + data + _SESSION.key, usedforsecurity=False)
        assert frame[-16:] == signature.digest()
        assert len(build_data(_SESSION, data)) == len(frame)

    def test_parse_login_reply(self) -> None:
        """A successful login reply gives the session ID and key."""
        assert parse_login_reply(_login_reply()) == _SESSION

    @pytest.mark.parametrize(
        "frame",
        [_login_reply(11), _reply(0x8004, 11), _reply(0x8004, 0), b"\x5a\x5a"],
    )
    def test_parse_login_reply_rejects(self, frame: bytes) -> None:
        """A failed, short, or empty login reply raises MessageWrongFormat."""
        with pytest.raises(MessageWrongFormat):
            parse_login_reply(frame)

    def test_fetch_frames(self) -> None:
        """Whole frames are split off, and a partial frame stays in the buffer."""
        first = _reply(0x8020, 0, b"\xaa\x01")
        second = _reply(0x8020, 0, b"\xaa\x02")
        frames, rest = fetch_frames(first + second[:30])
        assert frames == [first]
        assert rest == second[:30]
        frames, rest = fetch_frames(first + second[:50])
        assert frames == [first]
        assert rest == second[:50]
        assert fetch_frames(rest + second[50:]) == ([second], b"")

    @pytest.mark.parametrize(
        ("frame", "message"),
        [
            (b"\xaa" * 40, "not a legacy"),
            (b"\x5a\x5a\x15\x00\x00\x00" + bytes(34), "below minimum"),
        ],
    )
    def test_fetch_frames_rejects(self, frame: bytes, message: str) -> None:
        """A wrong start or a too small length raises MessageWrongFormat."""
        with pytest.raises(MessageWrongFormat, match=message):
            fetch_frames(frame)

    def test_frame_payload(self) -> None:
        """Only a successful data reply with a payload gives an appliance frame."""
        reply_type = LEGACY_DATA_TYPE | LEGACY_REPLY_BIT
        assert frame_payload(_reply(reply_type, 0, b"\xaa\x22")) == b"\xaa\x22"
        # An empty payload: the appliance did not answer the query.
        assert frame_payload(_reply(reply_type, 0)) == b""
        assert frame_payload(_reply(reply_type, 6044)) == b""
        assert frame_payload(_reply(0x8004, 0, b"\xaa\x22")) is None
        assert frame_result(_reply(reply_type, 11)) == 11
