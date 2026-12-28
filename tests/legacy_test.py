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


_LOGIN = build_login(_SN, now=_NOW)


def _reply(
    msg_type: int,
    result: int,
    payload: bytes = b"",
    signature: bytes | None = None,
) -> bytes:
    # A real module replies with the version byte 0x01, not 0x15.
    length = 40 + 4 + len(payload) + 16
    header = bytearray(40)
    header[0:4] = b"\x5a\x5a\x01\x01"
    header[4:6] = length.to_bytes(2, "big")
    header[6:8] = msg_type.to_bytes(2, "big")
    if msg_type == LEGACY_DATA_TYPE | LEGACY_REPLY_BIT:
        header[8:12] = _SESSION.session_id
    body = bytes(header) + result.to_bytes(4, "big") + payload
    if signature is None:
        signature = md5(body + _SESSION.key, usedforsecurity=False).digest()
    return body + signature


def _login_reply(result: int = 0, request: bytes = _LOGIN) -> bytes:
    xml = b'<?xml version="1.0" ?><response><smartDevice devId="7F0104000000"/>'
    payload = _SESSION.session_id + _SESSION.key + xml
    # The module repeats the proof of the login request as the signature.
    return _reply(0x8004, result, payload, request[-16:])


def _replace(frame: bytes, offset: int, value: bytes) -> bytes:
    return frame[:offset] + value + frame[offset + len(value) :]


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
        assert parse_login_reply(_login_reply(), _LOGIN) == _SESSION

    @pytest.mark.parametrize(
        ("frame", "message"),
        [
            (_login_reply(11), "rejected, result 11"),
            (_reply(0x8004, 0, signature=_LOGIN[-16:]), "no session fields"),
            (b"\x5a\x5a", "wrong length"),
            (_login_reply()[:-1], "wrong length"),
            (_replace(_login_reply(), 0, b"\xaa\xaa"), "not a legacy reply"),
            (_replace(_login_reply(), 2, b"\x15"), "not a legacy reply"),
            (_replace(_login_reply(), 5, b"\x00"), "wrong length"),
            (_replace(_login_reply(), 6, b"\x80\x20"), "not a legacy reply"),
            (_login_reply(request=build_login("OTHER", now=_NOW)), "another request"),
        ],
        ids=[
            "rejected",
            "short",
            "truncated header",
            "truncated frame",
            "wrong magic",
            "wrong version",
            "wrong length",
            "wrong type",
            "wrong proof",
        ],
    )
    def test_parse_login_reply_rejects(self, frame: bytes, message: str) -> None:
        """A failed or malformed login reply raises MessageWrongFormat."""
        with pytest.raises(MessageWrongFormat, match=message):
            parse_login_reply(frame, _LOGIN)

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
        frame = _reply(reply_type, 0, b"\xaa\x22")
        assert frame_payload(frame, _SESSION) == b"\xaa\x22"
        # Only a payload-free 6044 signals that the appliance did not answer.
        assert frame_payload(_reply(reply_type, 0), _SESSION) is None
        assert frame_payload(_reply(reply_type, 6044, b"data"), _SESSION) is None
        assert (
            frame_payload(_reply(reply_type, 6044, signature=bytes(16)), _SESSION)
            == b""
        )
        assert frame_payload(_reply(reply_type, 11, b"\xaa", None), _SESSION) is None
        assert frame_payload(_reply(0x8004, 0, b"\xaa\x22"), _SESSION) is None
        assert frame_result(_reply(reply_type, 11)) == 11

    @pytest.mark.parametrize(
        ("frame", "message"),
        [
            (_reply(0x8020, 0, b"\xaa\x22", bytes(16)), "wrong signature"),
            (_reply(0x8020, 6044, b"\xaa\x22", bytes(16)), "wrong signature"),
            (_replace(_reply(0x8020, 0, b"\xaa\x22"), 8, bytes(4)), "another session"),
            (_reply(0x8020, 0, b"\xaa\x22")[:-1], "wrong length"),
        ],
        ids=["wrong signature", "wrong error signature", "other session", "truncated"],
    )
    def test_frame_payload_rejects(self, frame: bytes, message: str) -> None:
        """A data reply with a wrong signature, session or length raises."""
        with pytest.raises(MessageWrongFormat, match=message):
            frame_payload(frame, _SESSION)
