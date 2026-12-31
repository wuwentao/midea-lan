"""Midea Lan device test."""

import asyncio
import contextlib
import errno
import logging
import threading
import time
from collections.abc import Iterator
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest
from Crypto.Random import get_random_bytes

from midealan.cloud import DEFAULT_KEYS
from midealan.const import DeviceType, ProtocolVersion
from midealan.device import (
    CLOUD_QUERY_TIMEOUT,
    MESSAGE_TYPE_INDEX,
    QUERY_TIMEOUT,
    RESPONSE_TIMEOUT,
    AuthException,
    MessageResult,
    MideaDevice,
    NoSupportedProtocol,
    QueryTimeout,
)
from midealan.diagnostics import ConnectionStage, lan_error_code
from midealan.exceptions import MessageWrongFormat, SocketException
from midealan.legacy import LEGACY_QUERY_TIMEOUT, LegacySession
from midealan.message import (
    MessageQueryAppliance,
    MessageRequest,
    MessageType,
    ToshibaFrame,
    ToshibaMessageRequest,
    encode_toshiba_frame,
)
from midealan.tls import (
    FRAME_MAGIC,
    MSG_TYPE_DATA_TRANSMIT,
    MSG_TYPE_DATA_TRANSMIT_RESPONSE,
    MSG_TYPE_HEARTBEAT,
    MSG_TYPE_HEARTBEAT_RESPONSE,
    CertBundle,
    MSDatagram,
)
from tests.legacy_test import _LOGIN, _login_reply
from tests.legacy_test import _SESSION as _LEGACY_SESSION
from tests.legacy_test import _reply as _legacy_reply
from tests.tls_test import _DEVICE_ID, _make_bundle, _SimulatedDevice

# A valid 72-byte V3 (8370) type-0x1 handshake reply. Its 64 bytes at [8:72]
# are key material that tcp_key() accepts for the shared test token/key.
_AUTH_RESPONSE = bytes(
    [0x83, 0x70, 0x00, 0x40, 0x20, 0x01]
    + [0x00] * (2 + 32)
    + [
        0xCE,
        0x8C,
        0xFB,
        0xF1,
        0x65,
        0x90,
        0xD1,
        0x07,
        0x6D,
        0xF8,
        0x3A,
        0x3B,
        0x67,
        0xCC,
        0x6B,
        0xB6,
        0x80,
        0xF6,
        0x0E,
        0x3D,
        0xFF,
        0xE7,
        0x74,
        0x92,
        0x14,
        0x4D,
        0xE9,
        0xD2,
        0xD5,
        0x74,
        0x7E,
        0x6F,
    ],
)
_AUTH_ERROR_RESPONSE = b"\x83\x70\x00\x05\x20\x0f\x00\x00ERROR"


class _DictDevice(MideaDevice):
    """MideaDevice subclass exposing a class-level dict for lookup tests."""

    modes: ClassVar[dict[int, str]] = {1: "auto", 2: "cool"}


class _ToshibaTestDevice(MideaDevice):
    """Concrete Toshiba device for shared protocol-selection tests."""

    TOSHIBA_SUPPORTED = True

    def process_toshiba_frame(self, frame: ToshibaFrame) -> dict[str, Any] | None:
        """Accept one test body and expose the selected wire type."""
        if frame.body != b"\x00":
            return None
        return {"body": frame.body}


class _TLSTestDevice(MideaDevice):
    """Concrete device exposing a trivial process_message for TLS tests."""

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Return an empty status for a single NUL byte, else echo the body."""
        if msg == b"\x00":
            return {}
        return {"body": msg.hex()}


def test_get_dict_key_by_value() -> None:
    """Test get_dict_key_by_value found, not-found and missing-dict cases."""
    assert _DictDevice.get_dict_key_by_value("modes", "cool") == 2
    assert _DictDevice.get_dict_key_by_value("modes", "unknown") is None
    with pytest.raises(ValueError, match="does not have a dict named 'missing'"):
        _DictDevice.get_dict_key_by_value("missing", "cool")


def test_fetch_v2_message() -> None:
    """Test fetch v2 message framing, incomplete-frame buffering and guards."""
    # Nothing buffered, or fewer than the 6-byte minimum: return unconsumed.
    assert MideaDevice.fetch_v2_message(bytes([])) == ([], bytes([]))
    assert MideaDevice.fetch_v2_message(bytes([0x1])) == ([], bytes([0x1]))
    # One whole frame: declared length (bytes [4:6], little-endian) == 6 == the
    # buffered length, so it is sliced out and nothing is left over.
    one_frame = bytes([0x0, 0x0, 0x0, 0x0, 0x6, 0x0])
    assert MideaDevice.fetch_v2_message(one_frame) == ([one_frame], bytes([]))
    # Two batched frames (declared 6 then 8) are split in order.
    frame_a = bytes([0x0, 0x0, 0x0, 0x0, 0x6, 0x0])
    frame_b = bytes([0x0, 0x0, 0x0, 0x0, 0x8, 0x0, 0x1, 0x2])
    assert MideaDevice.fetch_v2_message(frame_a + frame_b) == (
        [frame_a, frame_b],
        bytes([]),
    )
    # An incomplete frame (declares 10, only 8 buffered) is left whole for the
    # next read rather than mis-sliced.
    partial = bytes([0x0, 0x0, 0x0, 0x0, 0xA, 0x0, 0x1, 0x2])
    assert MideaDevice.fetch_v2_message(partial) == ([], partial)
    # A declared length of 0 would append an empty frame and never consume
    # input -> infinite loop; it must be rejected as a malformed frame.
    with pytest.raises(MessageWrongFormat):
        MideaDevice.fetch_v2_message(bytes([0x0] * 6 + [0x1] * 7))
    # Any declared length below the 6-byte minimum is corrupt likewise.
    with pytest.raises(MessageWrongFormat):
        MideaDevice.fetch_v2_message(bytes([0x0, 0x0, 0x0, 0x0, 0x5, 0x0] + [0x1] * 7))


def test_pre_process_message_short_message() -> None:
    """Test pre process message ignores messages shorter than the header."""
    # Some devices answer a query with fewer bytes than the 10-byte header
    # (observed: a 4-byte `01000000` from a 0xFA tower fan). Indexing the
    # message-type byte blindly raises IndexError, which aborts the whole
    # status parse, so short messages must be ignored instead.
    device = MideaDevice(
        name="Test Device",
        device_id=1,
        device_type=DeviceType.AC,
        ip_address="192.168.1.100",
        port=6444,
        token=DEFAULT_KEYS[99]["token"],
        key=DEFAULT_KEYS[99]["key"],
        device_protocol=ProtocolVersion.V3,
        model="test_model",
        subtype=1,
        attributes={},
        mac="1234567890ab",
    )
    for length in range(MESSAGE_TYPE_INDEX + 1):
        assert device.pre_process_message(bytearray([0x0] * length)) is False
        assert device._appliance_query is True


def test_parse_message_short_appliance_query_message_skips_process_message() -> None:
    """Test short appliance query messages are not processed as device status."""
    device = MideaDevice(
        name="Test Device",
        device_id=1,
        device_type=DeviceType.AC,
        ip_address="192.168.1.100",
        port=6444,
        token=DEFAULT_KEYS[99]["token"],
        key=DEFAULT_KEYS[99]["key"],
        device_protocol=ProtocolVersion.V3,
        model="test_model",
        subtype=1,
        attributes={},
        mac="1234567890ab",
    )
    encrypted_message = bytearray([0x0] * 72)
    encrypted_message[4] = 72
    with (
        patch.object(
            device._security,
            "decode_8370",
            return_value=([encrypted_message], b""),
        ),
        patch.object(
            device._security,
            "aes_decrypt",
            return_value=bytearray([0x01, 0x00, 0x00, 0x00]),
        ),
        patch.object(device, "process_message") as process_message_mock,
    ):
        assert device.parse_message(bytes([])) == MessageResult.SUCCESS

    process_message_mock.assert_not_called()
    assert device._appliance_query is True


def _make_appliance_device(
    device_type: DeviceType,
    subtype: int,
) -> MideaDevice:
    """Build a device for the 0xA0 appliance-query log tests."""
    return MideaDevice(
        name="Test Device",
        device_id=1,
        device_type=device_type,
        ip_address="192.168.1.100",
        port=6444,
        token=DEFAULT_KEYS[99]["token"],
        key=DEFAULT_KEYS[99]["key"],
        device_protocol=ProtocolVersion.V3,
        model="test_model",
        subtype=subtype,
        attributes={},
        mac="1234567890ab",
    )


def _appliance_frame(body: list[int]) -> bytearray:
    """Wrap a 0xA0 body in a frame: msg[9] is the type, body = frame[10:-1].

    The 10-byte header carries the 0xA0 message type at index 9; the trailing
    0x00 stands in for the CRC byte that ``body = frame[10:-1]`` strips off.
    """
    header = bytearray([0xAA, 0x0F, 0xAC, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, 0xA0])
    return header + bytearray(body) + bytearray([0x00])


def test_pre_process_message_appliance_query_consistent_no_mismatch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 0xA0 reply whose type/subtype match the known values logs no diff line."""
    # Known subtype 4660 == body subtype 0x1234, known type 0xAC == body 0xAC.
    device = _make_appliance_device(DeviceType.AC, 4660)
    frame = _appliance_frame([0xC0, 0xAC, 0x34, 0x12])
    with caplog.at_level(logging.DEBUG, logger="midealan.device"):
        assert device.pre_process_message(frame) is False

    assert device._appliance_query is False
    assert device._message_protocol_version == 3
    # No divergence, so no "differs from" line is emitted.
    assert not [r.message for r in caplog.records if "differs from" in r.message]
    # The parsed values and raw body are still visible in the query dump above.
    received = next(
        r.message for r in caplog.records if "Appliance query Received" in r.message
    )
    assert "info_device_type': 172" in received
    assert "info_device_subtype': 4660" in received
    assert "'body': 'c0ac3412'" in received


def test_pre_process_message_appliance_query_logs_mismatch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A 0xA0 reply that disagrees logs the type and subtype diff only."""
    # Known type 0xAC / subtype 1; body reports type 0xB0 / subtype 0x1234=4660.
    device = _make_appliance_device(DeviceType.AC, 1)
    frame = _appliance_frame([0xC0, 0xB0, 0x34, 0x12])
    with caplog.at_level(logging.DEBUG, logger="midealan.device"):
        assert device.pre_process_message(frame) is False

    messages = [r.message for r in caplog.records]
    assert any(
        "0xA0 body device type 0xb0 differs from known 0xac" in m for m in messages
    )
    assert any("0xA0 body subtype 4660 differs from known 1" in m for m in messages)


def test_pre_process_message_appliance_query_short_body_no_mismatch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A too-short 0xA0 body parses to None and logs no diff line (no crash)."""
    device = _make_appliance_device(DeviceType.AC, 1)
    # Body [0xC0] is shorter than the 3 bytes needed to decode type/subtype.
    frame = _appliance_frame([]) + bytearray([0xC0, 0x00])
    with caplog.at_level(logging.DEBUG, logger="midealan.device"):
        assert device.pre_process_message(frame) is False

    assert device._appliance_query is False
    assert not [r.message for r in caplog.records if "differs from" in r.message]


class TestMideaDevice:
    """Midea device test case."""

    device: MideaDevice

    @pytest.fixture(autouse=True)
    def _setup_device(self) -> None:
        """Midea A1 Device setup."""
        self.device = MideaDevice(
            name="Test Device",
            device_id=1,
            device_type=DeviceType.AC,
            ip_address="192.168.1.100",
            port=6444,
            token=DEFAULT_KEYS[99]["token"],
            key=DEFAULT_KEYS[99]["key"],
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            attributes={},
            mac="1234567890ab",
            serial_number="test_serial",
            sn8="9d52c159",
            manufacturer_code="1234",
            cloud_name="MSmartHome",
        )

    @staticmethod
    def _toshiba_device(
        manufacturer_code: str | None = None,
        cloud_name: str | None = None,
    ) -> _ToshibaTestDevice:
        """Build a shared Toshiba test device without opening a socket."""
        return _ToshibaTestDevice(
            name="Test Toshiba Device",
            device_id=1,
            device_type=DeviceType.DB,
            ip_address="192.0.2.1",
            port=6444,
            token=DEFAULT_KEYS[99]["token"],
            key=DEFAULT_KEYS[99]["key"],
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            attributes={},
            manufacturer_code=manufacturer_code,
            cloud_name=cloud_name,
        )

    @pytest.mark.parametrize(
        "identity",
        [
            {"manufacturer_code": "0008"},
            {"manufacturer_code": "0008", "cloud_name": "Toshiba Iolife"},
            {"manufacturer_code": "0008", "cloud_name": "TSmartLife"},
            {"manufacturer_code": "\x000008\x00"},
            {"manufacturer_code": " 0008 "},
        ],
    )
    def test_toshiba_identity_selects_protocol(self, identity: dict[str, str]) -> None:
        """Select Toshiba framing from the normalized manufacturer code."""
        device = self._toshiba_device(**identity)
        assert device.toshiba_protocol is True
        query = device.build_toshiba_query()[0]
        assert isinstance(query, ToshibaMessageRequest)
        assert device.build_query_fallback() == []
        with pytest.raises(ValueError, match="hardware verification"):
            device.reject_toshiba_write()

    @pytest.mark.parametrize("cloud_name", ["Toshiba Iolife", "TSmartLife"])
    @pytest.mark.parametrize(
        ("manufacturer_code", "fallback_count"),
        [("", 1), ("0000", 1), ("1234", 0)],
    )
    def test_cloud_name_does_not_replace_manufacturer_identity(
        self,
        cloud_name: str,
        manufacturer_code: str,
        fallback_count: int,
    ) -> None:
        """Use device identity rather than its account name to select framing."""
        device = self._toshiba_device(
            manufacturer_code=manufacturer_code,
            cloud_name=cloud_name,
        )
        assert device.toshiba_protocol is False
        assert len(device.build_query_fallback()) == fallback_count

    @pytest.mark.parametrize("manufacturer_code", ["0008", "1234"])
    def test_family_without_toshiba_decoder_preserves_original_query_behavior(
        self,
        manufacturer_code: str,
    ) -> None:
        """Identify Toshiba independently of an appliance family's body support."""
        device = MideaDevice(
            name="Test Device",
            device_id=1,
            device_type=DeviceType.A1,
            ip_address="192.0.2.1",
            port=6444,
            token=DEFAULT_KEYS[99]["token"],
            key=DEFAULT_KEYS[99]["key"],
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            attributes={},
            manufacturer_code=manufacturer_code,
        )
        assert device.toshiba_protocol is (manufacturer_code == "0008")
        assert device.build_query_fallback() == []
        assert device.build_query_fallback_stages() == []
        frame = encode_toshiba_frame(DeviceType.A1, MessageType.query, b"\x00")
        assert device.process_toshiba_message(bytes(frame)) is None
        with pytest.raises(NotImplementedError):
            device.process_toshiba_frame(
                ToshibaFrame(int(DeviceType.A1), MessageType.query, b"\x00"),
            )
        device._last_response_toshiba = None
        assert device._is_query_response_valid(MagicMock(spec=MessageRequest)) is True

    def test_toshiba_traffic_selects_and_validates_protocol(self) -> None:
        """Select Toshiba only after a complete supported status response."""
        device = self._toshiba_device()
        device.reject_toshiba_write()
        fallback = device.build_query_fallback()[0]
        assert isinstance(fallback, ToshibaMessageRequest)
        assert device._is_query_response_valid(fallback) is False
        assert device._is_query_response_valid(MagicMock(spec=MessageRequest)) is True
        assert device.process_toshiba_message(b"midea") is None

        invalid = encode_toshiba_frame(DeviceType.DB, MessageType.query, b"\x00")
        invalid[-1] ^= 1
        assert device.process_toshiba_message(bytes(invalid)) == {}
        assert device._is_query_response_valid(fallback) is False

        unsupported = encode_toshiba_frame(DeviceType.DB, MessageType.query, b"\x01")
        assert device.process_toshiba_message(bytes(unsupported)) == {}
        assert device.toshiba_protocol == False  # noqa: E712

        valid = encode_toshiba_frame(DeviceType.DB, MessageType.query, b"\x00")
        assert device.process_toshiba_message(bytes(valid)) == {"body": b"\x00"}
        assert device.toshiba_protocol is True
        assert device.toshiba_wire_device_type() == DeviceType.DB
        assert device.toshiba_wire_device_types() == (DeviceType.DB,)
        assert device._is_query_response_valid(fallback) is True
        assert device._is_query_response_valid(MessageQueryAppliance(DeviceType.DB))
        assert device._is_query_response_valid(MagicMock(spec=MessageRequest)) is False

    def test_initial_attributes(self) -> None:
        """Test initial attributes."""
        assert len(self.device.attributes) == 0
        assert self.device.name == "Test Device"
        assert self.device.device_id == 1
        assert self.device.device_type == 0xAC
        assert self.device.model == "test_model"
        assert self.device.subtype == 1
        assert self.device.mac == "1234567890ab"
        assert self.device.serial_number == "test_serial"
        assert self.device.sn8 == "9d52c159"
        assert self.device.manufacturer_code == "1234"
        assert self.device.cloud_name == "MSmartHome"

    def test_get_attribute(self) -> None:
        """Test get_attribute reads from the internal attributes dict."""
        self.device._attributes["power"] = True
        assert self.device.get_attribute("power") is True
        assert self.device.get_attribute("missing") is None

    def test_attributes_property(self) -> None:
        """Test attributes property stringifies keys from the internal dict."""
        self.device._attributes[DeviceType.AC] = True
        assert self.device.attributes == {str(DeviceType.AC): True}

    def test_celsius_to_fahrenheit(self) -> None:
        """Test celsius_to_fahrenheit conversion and pass-through branches."""
        assert self.device.celsius_to_fahrenheit(20, is_fahrenheit=True) == 68
        assert self.device.celsius_to_fahrenheit(20, is_fahrenheit=False) == 20
        # is_fahrenheit=None falls back to the class default (False), so the
        # value passes through unconverted.
        assert self.device.celsius_to_fahrenheit(20) == 20

    def test_fahrenheit_to_celsius(self) -> None:
        """Test fahrenheit_to_celsius conversion and pass-through branches."""
        assert self.device.fahrenheit_to_celsius(68, is_fahrenheit=True) == 20
        assert self.device.fahrenheit_to_celsius(68, is_fahrenheit=False) == 68
        assert self.device.fahrenheit_to_celsius(68) == 68

    @staticmethod
    def _stream_mocks(
        read_side_effect: object = None,
        readexactly_side_effect: object = None,
    ) -> tuple[MagicMock, MagicMock]:
        """Build (reader, writer) stand-ins for the asyncio stream pair.

        ``reader.read`` is an ``AsyncMock`` (the serve loop awaits it);
        ``reader.readexactly`` is an ``AsyncMock`` (the V3 handshake awaits it);
        ``writer.write`` is a plain synchronous ``MagicMock`` and
        ``writer.drain`` an ``AsyncMock`` (the TLS handshake awaits it).
        """
        reader = MagicMock()
        reader.read = AsyncMock(side_effect=read_side_effect)
        reader.readexactly = AsyncMock(side_effect=readexactly_side_effect)
        writer = MagicMock()
        writer.drain = AsyncMock()
        return reader, writer

    @pytest.mark.parametrize(
        ("dial_exc", "auth_exc", "refresh_exc", "result"),
        [
            # Dial fails: the stream is never installed, writer stays None.
            (TimeoutError, None, None, False),
            # Dial succeeds, then a later stage raises: close_socket() must run
            # and close the writer that connect() installed.
            (None, AuthException, None, False),
            (None, None, OSError, False),
            (None, None, SocketException, False),
            (None, None, NoSupportedProtocol, False),
            (None, None, QueryTimeout, False),
            # Full success keeps the stream open.
            (None, None, None, True),
        ],
    )
    @pytest.mark.asyncio
    async def test_connect(
        self,
        dial_exc: type[Exception] | None,
        auth_exc: type[Exception] | None,
        refresh_exc: type[Exception] | None,
        result: bool,
    ) -> None:
        """Test connect across dial / auth / refresh failures and success."""
        # Pre-populate buffer to confirm the failure path runs close_socket(),
        # which clears it (the old code only nulled the stream pair).
        self.device._buffer = b"stale"
        reader, writer = self._stream_mocks()
        if dial_exc is not None:
            open_connection = AsyncMock(side_effect=dial_exc)
        else:
            open_connection = AsyncMock(return_value=(reader, writer))
        with (
            patch("asyncio.open_connection", open_connection),
            patch.object(
                self.device,
                "authenticate",
                new_callable=AsyncMock,
                side_effect=auth_exc,
            ),
            patch.object(
                self.device,
                "refresh_status",
                new_callable=AsyncMock,
                side_effect=refresh_exc,
            ),
        ):
            assert await self.device.connect(check_protocol=True) is result
        assert self.device.available is result
        if result:
            # Success keeps the installed stream open for the serve loop.
            assert self.device._writer is writer
            writer.close.assert_not_called()
        else:
            # Every failure path releases the stream via close_socket(), which
            # also resets the buffer.
            assert self.device._writer is None
            assert self.device._buffer == b""
            if dial_exc is None:
                # The stream was installed before the later stage failed, so
                # close_socket() must have closed it.
                writer.close.assert_called_once()

    @pytest.mark.parametrize(
        ("reply", "code"),
        [
            (_AUTH_ERROR_RESPONSE, "token_auth_failed"),
            (_AUTH_RESPONSE[:40], "token_auth_invalid_response"),
            (
                _AUTH_RESPONSE[:-1] + bytes([_AUTH_RESPONSE[-1] ^ 1]),
                "token_auth_verification_failed",
            ),
        ],
    )
    @pytest.mark.asyncio
    async def test_connection_diagnostics(
        self,
        reply: bytes,
        code: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Keep the handshake reason without retaining frame contents."""
        caplog.set_level(logging.DEBUG)
        for response in (reply, _AUTH_RESPONSE):
            reader = asyncio.StreamReader()
            reader.feed_data(response)
            reader.feed_eof()
            with patch(
                "asyncio.open_connection",
                return_value=(reader, self._stream_mocks()[1]),
            ):
                connected = await self.device.connect()
            error = self.device.last_connection_error
            assert response.hex() not in caplog.text
            if response == reply:
                assert not connected
                assert error is not None
                assert error.code == code
                assert error.stage == ConnectionStage.TOKEN_AUTH
            else:
                assert connected
                assert error is None

    @pytest.mark.parametrize(
        ("stage", "exception", "code"),
        [
            (
                ConnectionStage.TCP_CONNECT,
                ConnectionRefusedError(),
                "lan_connection_refused",
            ),
            (
                ConnectionStage.TOKEN_AUTH,
                ConnectionResetError(),
                "lan_connection_reset",
            ),
            (
                ConnectionStage.TCP_CONNECT,
                OSError(errno.ENETUNREACH, "unreachable"),
                "lan_unreachable",
            ),
            (ConnectionStage.TLS_HANDSHAKE, TimeoutError(), "tls_handshake_timeout"),
            (
                ConnectionStage.TLS_HANDSHAKE,
                MessageWrongFormat(),
                "tls_handshake_failed",
            ),
            (ConnectionStage.TOKEN_AUTH, TimeoutError(), "token_auth_timeout"),
            (ConnectionStage.STATUS_QUERY, TimeoutError(), "lan_query_timeout"),
        ],
    )
    def test_connection_error_stage(
        self,
        stage: ConnectionStage,
        exception: Exception,
        code: str,
    ) -> None:
        """Distinguish timeouts and socket failures by stage."""
        assert lan_error_code(stage, exception) == code

    @pytest.mark.asyncio
    async def test_connect_generic_exception(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test connect with generic exception."""
        self.device._buffer = b"stale"
        open_connection = AsyncMock(side_effect=ValueError("sensitive-placeholder"))
        with patch("asyncio.open_connection", open_connection):
            assert await self.device.connect() is False
            assert self.device.available is False
            assert self.device._writer is None
            assert self.device._buffer == b""

        assert "exception=ValueError" in caplog.text
        assert "device.py:" in caplog.text
        assert "sensitive-placeholder" not in caplog.text

    @pytest.mark.asyncio
    async def test_overlapping_dial_owns_availability(self) -> None:
        """A newer timeout has diagnostics, but the live stream is available."""
        started = asyncio.Event()
        resume = asyncio.Event()
        reader, writer = self._stream_mocks()

        async def dial(
            *_args: object,
        ) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
            started.set()
            await resume.wait()
            return reader, writer

        with (
            patch("asyncio.open_connection", side_effect=dial),
            patch.object(self.device, "authenticate"),
            patch.object(self.device, "refresh_status"),
        ):
            first = asyncio.create_task(self.device.connect(check_protocol=True))
            await started.wait()
            with patch("asyncio.open_connection", side_effect=TimeoutError):
                assert not await self.device.connect(check_protocol=True)
            resume.set()
            assert await first
        assert self.device.available
        assert self.device.last_connection_error is not None
        assert self.device.last_connection_error.code == "lan_timeout"

    @pytest.mark.asyncio
    async def test_failed_dial_does_not_close_replacement_stream(self) -> None:
        """A dial failure cannot tear down a stream installed concurrently."""
        replacement = self._stream_mocks()[1]
        self.device._writer = replacement
        with patch("asyncio.open_connection", AsyncMock(side_effect=TimeoutError)):
            assert await self.device.connect() is False
        assert self.device._writer is replacement
        assert self.device.last_connection_error is not None
        assert self.device.last_connection_error.code == "lan_timeout"
        replacement.close.assert_not_called()

    @pytest.mark.asyncio
    async def test_connect_v2_without_protocol_check(self) -> None:
        """Test successful V2 connect skips auth and protocol checks."""
        reader, writer = self._stream_mocks()
        self.device._device_protocol_version = ProtocolVersion.V2
        with (
            patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))),
            patch.object(self.device, "authenticate") as authenticate_mock,
            patch.object(self.device, "refresh_status") as refresh_mock,
        ):
            assert await self.device.connect() is True

        authenticate_mock.assert_not_called()
        refresh_mock.assert_not_called()
        assert self.device.available is False

    @pytest.mark.asyncio
    async def test_connect_rejects_stream_detached_during_auth(self) -> None:
        """A concurrent close prevents connect from reporting stale success."""
        reader, writer = self._stream_mocks()

        async def close_during_auth() -> None:
            self.device.close_socket()

        with (
            patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))),
            patch.object(self.device, "authenticate", side_effect=close_during_auth),
        ):
            assert await self.device.connect() is False
        assert self.device._reader is None
        assert self.device._writer is None

    @pytest.mark.asyncio
    async def test_authenticate(self) -> None:
        """Test authenticate: no socket, a truncated reply, then success."""
        reader, writer = self._stream_mocks(
            # First a short header (peer closed early) -> AuthException; then
            # the full handshake frame in header/body reads -> success.
            readexactly_side_effect=[
                asyncio.IncompleteReadError(partial=b"\x00\x00", expected=6),
                _AUTH_RESPONSE[:6],
                _AUTH_RESPONSE[6:],
            ],
        )
        self.device._reader = None
        self.device._writer = None
        with pytest.raises(SocketException):
            await self.device.authenticate()

        self.device._reader = reader
        self.device._writer = writer
        with pytest.raises(AuthException):
            await self.device.authenticate()

        await self.device.authenticate()

    @pytest.mark.asyncio
    async def test_authenticate_reassembles_split_handshake_reply(self) -> None:
        """A handshake reply split across TCP chunks is read whole, then used."""
        reader = asyncio.StreamReader()
        self.device._reader = reader
        self.device._writer = self._stream_mocks()[1]

        # Deliver only the first chunk, then start authenticate and let it reach
        # the declared-length body read. It must keep waiting on 40 buffered
        # bytes; a plain read would return them and finish the task now (then
        # mis-key or error), so `not task.done()` proves reassembly before use.
        reader.feed_data(_AUTH_RESPONSE[:40])
        task = asyncio.create_task(self.device.authenticate())
        for _ in range(10):
            await asyncio.sleep(0)
        assert not task.done()

        # Now deliver the rest plus a trailing status byte that must survive for
        # the serve loop, and let auth finish.
        reader.feed_data(_AUTH_RESPONSE[40:] + b"\xaa")
        reader.feed_eof()
        await task

        # The extra byte is left for the next reader, proving auth read exactly
        # the handshake frame and no more.
        assert await reader.read(1) == b"\xaa"

    @pytest.mark.asyncio
    async def test_authenticate_truncated_handshake_reply_fails(self) -> None:
        """A reply shorter than the handshake frame raises AuthException."""
        reader = asyncio.StreamReader()
        reader.feed_data(_AUTH_RESPONSE[:40])
        reader.feed_eof()
        self.device._reader = reader
        self.device._writer = self._stream_mocks()[1]

        with pytest.raises(AuthException):
            await self.device.authenticate()

    @pytest.mark.asyncio
    async def test_authenticate_plaintext_error_fails_immediately(self) -> None:
        """A short framed type-0xF ERROR is parsed instead of waiting for 72 bytes."""
        reader = asyncio.StreamReader()
        reader.feed_data(_AUTH_ERROR_RESPONSE)
        self.device._reader = reader
        self.device._writer = self._stream_mocks()[1]

        with pytest.raises(AuthException):
            await self.device.authenticate()

    @pytest.mark.asyncio
    async def test_authenticate_rejects_other_plaintext(self) -> None:
        """A type-0xF auth frame is valid only when its body is ERROR."""
        reader = asyncio.StreamReader()
        reader.feed_data(b"\x83\x70\x00\x05\x20\x0f\x00\x00NOPE!")
        self.device._reader = reader
        self.device._writer = self._stream_mocks()[1]

        with pytest.raises(AuthException):
            await self.device.authenticate()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response",
        [
            b"\x00\x00\x00\x40\x20\x01",
            b"\x83\x70\x00\x40\x20\x03",
            b"\x83\x70\x00\x3f\x20\x01",
            b"\x83\x70\x00\x40\x21\x01",
            b"\x83\x70\x00\x40\x20\x11",
        ],
    )
    async def test_authenticate_rejects_invalid_header(self, response: bytes) -> None:
        """Bad magic, type, declared length, or byte four is an auth failure."""
        reader = asyncio.StreamReader()
        reader.feed_data(response)
        self.device._reader = reader
        self.device._writer = self._stream_mocks()[1]

        with pytest.raises(AuthException):
            await self.device.authenticate()

    @pytest.mark.asyncio
    async def test_recv_8370_auth_frame_without_reader(self) -> None:
        """The auth-frame reader requires an installed stream reader."""
        self.device._reader = None
        with pytest.raises(SocketException):
            await self.device._recv_8370_auth_frame()

    @pytest.mark.asyncio
    async def test_authenticate_resets_handshake_counter(self) -> None:
        """A reconnect emits a counter-zero handshake despite prior traffic."""
        reader = asyncio.StreamReader()
        reader.feed_data(_AUTH_RESPONSE)
        _, writer = self._stream_mocks()
        self.device._reader = reader
        self.device._writer = writer
        self.device._security._request_count = 42

        await self.device.authenticate()

        request = writer.write.call_args.args[0]
        assert request[6:8] == b"\x00\x00"
        assert self.device._security._request_count == 0

    @pytest.mark.asyncio
    async def test_authenticate_rejects_response_from_stale_stream(self) -> None:
        """A detached stream cannot install its handshake key into a new session."""
        reader, writer = self._stream_mocks()
        self.device._reader = reader
        self.device._writer = writer

        async def detach_stream(_reader: asyncio.StreamReader) -> bytes:
            self.device._reader = asyncio.StreamReader()
            return _AUTH_RESPONSE

        with (
            patch.object(
                self.device,
                "_recv_8370_auth_frame",
                side_effect=detach_stream,
            ),
            pytest.raises(AuthException),
        ):
            await self.device.authenticate()
        assert self.device._security._tcp_key is None

    @pytest.mark.asyncio
    async def test_authenticate_key_install_is_atomic_with_socket_close(self) -> None:
        """An off-thread close cannot reset then be overwritten by auth."""
        reader = asyncio.StreamReader()
        reader.feed_data(_AUTH_RESPONSE)
        _, writer = self._stream_mocks()
        self.device._reader = reader
        self.device._writer = writer
        close_started = threading.Event()
        close_finished = threading.Event()
        close_thread: threading.Thread | None = None
        original_tcp_key = self.device._security.tcp_key

        def install_while_closing(
            response: bytes,
            key: bytes | bytearray | memoryview,
        ) -> bytes:
            nonlocal close_thread

            def close_from_executor() -> None:
                close_started.set()
                self.device.close_socket()
                close_finished.set()

            close_thread = threading.Thread(target=close_from_executor)
            close_thread.start()
            assert close_started.wait(timeout=1)
            assert not close_finished.wait(timeout=0.05)
            return original_tcp_key(response, key)

        with patch.object(
            self.device._security,
            "tcp_key",
            side_effect=install_while_closing,
        ):
            await self.device.authenticate()

        assert close_thread is not None
        await asyncio.to_thread(close_thread.join, 1)
        assert close_finished.is_set()
        assert self.device._security._tcp_key is None

    @pytest.mark.asyncio
    async def test_send_message(self) -> None:
        """Test send message."""
        reader, writer = self._stream_mocks(
            readexactly_side_effect=[_AUTH_RESPONSE[:6], _AUTH_RESPONSE[6:]],
        )
        self.device._reader = reader
        self.device._writer = writer
        self.device._stream_loop = asyncio.get_running_loop()
        await self.device.authenticate()
        self.device.send_message(bytes([0x0] * 20))
        on_sent = MagicMock()
        self.device.send_message(bytes([0x0] * 20), on_sent=on_sent)
        on_sent.assert_called_once_with()
        self.device._device_protocol_version = ProtocolVersion.V2
        self.device.send_message(bytes([0x0] * 20))

    def test_send_message_v2_forwards_on_sent(self) -> None:
        """V2 transport receives the send acknowledgement callback."""
        on_sent = MagicMock()
        with patch.object(self.device, "send_message_v2") as send_v2:
            self.device._device_protocol_version = ProtocolVersion.V2
            self.device.send_message(b"frame", on_sent=on_sent)
        send_v2.assert_called_once_with(b"frame", query=False, on_sent=on_sent)

    def test_send_message_v2_socket_none(self) -> None:
        """Test send_message_v2 raises SocketException when the stream is gone."""
        self.device._writer = None
        with pytest.raises(SocketException):
            self.device.send_message_v2(bytes([0x0] * 20))

    def test_send_message_v2_loop_none(self) -> None:
        """A writer without an owning loop cannot authorize an inline write."""
        self.device._writer = self._stream_mocks()[1]
        self.device._stream_loop = None
        with pytest.raises(SocketException):
            self.device.send_message_v2(bytes([0x0] * 20))

    @pytest.mark.asyncio
    async def test_send_message_v2_writes_to_stream(self) -> None:
        """Test send_message_v2 writes the payload straight to the stream.

        Called on the device loop, the write goes directly to the StreamWriter;
        the ``query`` flag no longer toggles any socket timeout.
        """
        _, writer = self._stream_mocks()
        self.device._writer = writer
        self.device._stream_loop = asyncio.get_running_loop()
        payload = bytes([0x0] * 20)
        on_sent = MagicMock()
        self.device.send_message_v2(payload, query=True, on_sent=on_sent)
        writer.write.assert_called_once_with(payload)
        on_sent.assert_called_once_with()

    def test_send_message_v2_marshals_off_loop_write(self) -> None:
        """A write from off the device loop is handed to the owning loop.

        asyncio transports are not thread-safe, so a send arriving from a Home
        Assistant executor thread (set_attribute) must be scheduled on the
        device's loop with call_soon_threadsafe rather than written inline.
        """
        _, writer = self._stream_mocks()
        self.device._writer = writer
        loop = MagicMock()
        self.device._stream_loop = loop
        payload = bytes([0x0] * 20)
        # No running loop here, so _running_loop() is not the stream's loop:
        # the write must be marshalled, not issued inline.
        self.device.send_message_v2(payload)
        loop.call_soon_threadsafe.assert_called_once()
        writer.write.assert_not_called()

        callback, *args = loop.call_soon_threadsafe.call_args.args
        callback(*args)
        writer.write.assert_called_once_with(payload)

    def test_send_message_v3_encodes_and_writes_on_device_loop(self) -> None:
        """An off-loop V3 send assigns its counter in wire-write order."""
        _, writer = self._stream_mocks()
        self.device._writer = writer
        loop = MagicMock()
        self.device._stream_loop = loop
        payload = b"appliance-frame"
        encoded = b"\x83\x70encoded"
        events: list[tuple[str, bytes]] = []

        def encode_on_loop(data: bytes, _msg_type: int) -> bytes:
            events.append(("encode", data))
            return encoded

        with patch.object(
            self.device._security,
            "encode_8370",
            side_effect=encode_on_loop,
        ) as encode:
            writer.write.side_effect = lambda data: events.append(("write", data))
            on_sent = MagicMock(side_effect=lambda: events.append(("sent", b"")))
            self.device.send_message_v3(payload, on_sent=on_sent)

            encode.assert_not_called()
            writer.write.assert_not_called()
            callback, *args = loop.call_soon_threadsafe.call_args.args
            callback(*args)

        assert events == [("encode", payload), ("write", encoded), ("sent", b"")]
        on_sent.assert_called_once_with()

    def test_send_message_routes_callback_to_v3(self) -> None:
        """send_message forwards acknowledgements through the V3 route."""
        self.device._device_protocol_version = ProtocolVersion.V3
        on_sent = MagicMock()
        with patch.object(self.device, "send_message_v3") as v3_mock:
            self.device.send_message(b"frame", query=True, on_sent=on_sent)
        v3_mock.assert_called_once_with(
            b"frame",
            msg_type=0x6,
            query=True,
            on_sent=on_sent,
        )

    def test_send_message_v3_drops_stale_scheduled_send(self) -> None:
        """A queued command cannot encode or write after its writer is replaced."""
        _, writer = self._stream_mocks()
        self.device._writer = writer
        loop = MagicMock()
        self.device._stream_loop = loop
        with patch.object(self.device._security, "encode_8370") as encode:
            self.device.send_message_v3(b"old-connection-command")
            callback, *args = loop.call_soon_threadsafe.call_args.args
            self.device._writer = self._stream_mocks()[1]
            callback(*args)

        encode.assert_not_called()
        writer.write.assert_not_called()

    def test_send_message_v3_scheduled_failure_closes_connection(self) -> None:
        """A deferred encoding failure tears down the affected connection."""
        _, writer = self._stream_mocks()
        self.device._writer = writer
        loop = MagicMock()
        self.device._stream_loop = loop
        with patch.object(
            self.device._security,
            "encode_8370",
            side_effect=ValueError("invalid session key"),
        ):
            self.device.send_message_v3(b"command")
            callback, *args = loop.call_soon_threadsafe.call_args.args
            callback(*args)

        writer.write.assert_not_called()
        writer.close.assert_called_once_with()
        assert self.device._writer is None

    @pytest.mark.asyncio
    async def test_send_message_v2_writes_inline_on_device_loop(self) -> None:
        """A write issued from the stream's own loop goes straight through."""
        _, writer = self._stream_mocks()
        self.device._writer = writer
        # The running loop IS the stream's owning loop, so no marshalling.
        self.device._stream_loop = asyncio.get_running_loop()
        payload = bytes([0x0] * 20)
        self.device.send_message_v2(payload)
        writer.write.assert_called_once_with(payload)

    def test_build_send(self) -> None:
        """Test build_send serializes, packages and sends the command."""
        cmd = MagicMock()
        cmd.serialize.return_value = bytes([0x01, 0x02])
        with patch.object(self.device, "send_message") as send_mock:
            self.device.build_send(cmd, query=True)
        cmd.serialize.assert_called_once()
        send_mock.assert_called_once()
        assert send_mock.call_args.kwargs["query"] is True

    def test_build_send_forwards_on_sent(self) -> None:
        """build_send passes acknowledgements through to the transport."""
        cmd = MagicMock()
        cmd.serialize.return_value = bytes([0x01, 0x02])
        on_sent = MagicMock()
        with patch.object(self.device, "send_message") as send_mock:
            self.device.build_send(cmd, on_sent=on_sent)
        assert send_mock.call_args.kwargs["on_sent"] is on_sent

    @pytest.mark.asyncio
    async def test_async_set_attribute_uses_default_sync_setter(self) -> None:
        """The base async setter delegates legacy devices to an executor."""
        with patch.object(self.device, "set_attribute") as setter:
            await self.device.async_set_attribute("power", True)
        setter.assert_called_once_with("power", True)

    def test_set_cloud_send_factory(self) -> None:
        """set_cloud_send_factory stores the coroutine factory."""
        assert self.device._cloud_send_factory is None
        factory = MagicMock()
        self.device.set_cloud_send_factory(factory)
        assert self.device._cloud_send_factory is factory

    def test_build_send_cloud_off_loop_raises(self) -> None:
        """Off-loop, no socket, not cloud-only: build_send rejects the send.

        An off-loop caller (set_attribute from a Home Assistant executor thread)
        on a device with no open socket has no running loop to run the cloud
        coroutine on. Unless the device is explicitly in cloud-only run mode
        (which marshals the send onto its captured loop -- covered separately),
        build_send must raise rather than create a coroutine it cannot await.
        The factory must never be called, so no un-awaited coroutine is left
        behind and no command is silently dropped.
        """
        cmd = MagicMock()
        cmd.serialize.return_value = bytearray([0xAA, 0x0C])
        factory = MagicMock()
        self.device.set_cloud_send_factory(factory)
        # _reader is None (default) -> cloud branch; _running_loop None -> off-loop.
        with (
            patch("midealan.device._running_loop", return_value=None),
            patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock,
            pytest.raises(SocketException),
        ):
            self.device.build_send(cmd)
        factory.assert_not_called()
        dispatch_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_build_send_cloud_on_loop(self) -> None:
        """On-loop: build_send fires a task, dispatches the reply, resolves future.

        On the device event loop (the refresh_status path) a running loop exists
        even with no socket, so the cloud send runs as a fire-and-forget task
        that dispatches the decoded reply and resolves _cloud_reply_future -- no
        dependency on _stream_loop (which is None without a socket).
        """
        cmd = MagicMock()
        cmd.serialize.return_value = bytearray([0xAA, 0x0C])
        reply = bytes([0xAA, 0x1E])
        factory = AsyncMock(return_value=reply)
        self.device.set_cloud_send_factory(factory)
        # _reader is None (default) -> cloud path; _available is irrelevant.
        with (
            patch.object(self.device, "send_message") as send_mock,
            patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock,
        ):
            self.device.build_send(cmd)
            # The future must exist before we yield so _await_query_reply can
            # pick it up synchronously.
            future = self.device._cloud_reply_future
            assert future is not None
            # Yield inside the patch context so the task runs while
            # _dispatch_decoded_message is still mocked.
            await asyncio.sleep(0)
            factory.assert_called_once_with(bytes([0xAA, 0x0C]))
            dispatch_mock.assert_called_once_with(reply)
            assert future.result() == reply
            send_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_cloud_send_and_dispatch_reply(self) -> None:
        """Helper dispatches a reply frame and resolves the future with it."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()
        reply = bytes([0xAA, 0x1E])

        async def _coro() -> bytes | None:
            return reply

        with patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock:
            await self.device._run_cloud_send_and_dispatch(
                _coro(),
                future,
                self.device._cloud_send_generation,
            )
        dispatch_mock.assert_called_once_with(reply)
        assert future.result() == reply

    @pytest.mark.asyncio
    async def test_run_cloud_send_and_dispatch_none(self) -> None:
        """A None reply dispatches nothing and resolves the future with None."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()

        async def _coro() -> bytes | None:
            return None

        with patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock:
            await self.device._run_cloud_send_and_dispatch(
                _coro(),
                future,
                self.device._cloud_send_generation,
            )
        dispatch_mock.assert_not_called()
        assert future.result() is None

    @pytest.mark.asyncio
    async def test_run_cloud_send_and_dispatch_error(self) -> None:
        """A sender error is swallowed, logged, and resolves the future with None.

        The task is fire-and-forget: an exception must not propagate off it (it
        would otherwise surface as an unretrieved task exception), and the
        waiter must see the None outcome as an unanswered reply.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()

        async def _coro() -> bytes | None:
            error_message = "cloud boom"
            raise RuntimeError(error_message)

        with patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock:
            await self.device._run_cloud_send_and_dispatch(
                _coro(),
                future,
                self.device._cloud_send_generation,
            )
        dispatch_mock.assert_not_called()
        assert future.result() is None

    @pytest.mark.asyncio
    async def test_run_cloud_send_and_dispatch_future_already_done(self) -> None:
        """A late reply on a cancelled probe future is dropped, not dispatched.

        When a probe attempt times out, _await_query_reply cancels the future.
        A stale task that finishes afterwards must neither raise
        InvalidStateError resolving the already-done future nor dispatch its
        late reply into device state (that attempt was abandoned, and a retry
        may already own a fresh future).
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()
        future.cancel()  # waiter already gave up (wait_for timed out)
        reply = bytes([0xAA, 0x1E])

        async def _coro() -> bytes | None:
            return reply

        with patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock:
            # Must not raise on the already-cancelled future, and must not
            # dispatch the late reply.
            await self.device._run_cloud_send_and_dispatch(
                _coro(),
                future,
                self.device._cloud_send_generation,
            )
        dispatch_mock.assert_not_called()
        assert future.cancelled()

    @pytest.mark.asyncio
    async def test_run_cloud_send_and_dispatch_stale_generation(self) -> None:
        """A reply scheduled before a connection reset is dropped, not dispatched.

        close_socket bumps _cloud_send_generation while a cloud send is still in
        flight (most notably from the unchecked periodic refresh, whose future is
        never awaited or cancelled). The late reply must not dispatch into the
        next connection's state, where it would clear _appliance_query and make
        the reconnect skip protocol detection.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()
        reply = bytes([0xAA, 0x1E])

        async def _coro() -> bytes | None:
            # The connection is torn down while the cloud round-trip is in
            # flight; close_socket bumps the generation under the state lock.
            self.device._cloud_send_generation += 1
            return reply

        with patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock:
            # Scheduled at the pre-reset generation; the device's counter has
            # since moved on, so the reply is recognized as stale.
            await self.device._run_cloud_send_and_dispatch(_coro(), future, 0)
        dispatch_mock.assert_not_called()
        # The waiter still sees the outcome (it resolves with the reply bytes
        # even though dispatch was skipped -- the send itself succeeded).
        assert future.result() == reply

    def test_build_send_prefers_lan_when_reader_set(self) -> None:
        """A device with an open socket uses LAN even if _available is False."""
        cmd = MagicMock()
        cmd.serialize.return_value = bytearray([0xAA, 0x0C])
        factory = MagicMock()
        self.device.set_cloud_send_factory(factory)
        # Simulate a socket that is open but check_protocol has not finished yet.
        self.device._reader = MagicMock()
        self.device._available = False
        with patch.object(self.device, "send_message") as send_mock:
            self.device.build_send(cmd)
        factory.assert_not_called()
        send_mock.assert_called_once()

    def test_build_send_prefers_lan_when_available(self) -> None:
        """A LAN-reachable device with an open socket ignores the cloud factory."""
        cmd = MagicMock()
        cmd.serialize.return_value = bytearray([0xAA, 0x0C])
        factory = MagicMock()
        self.device.set_cloud_send_factory(factory)
        # Both _reader set and _available True: unambiguously LAN-reachable.
        self.device._reader = MagicMock()
        self.device._available = True
        with patch.object(self.device, "send_message") as send_mock:
            self.device.build_send(cmd)
        factory.assert_not_called()
        send_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_await_query_reply_cloud_future_reply(self) -> None:
        """_await_query_reply returns when the cloud future delivers a reply."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()
        self.device._reader = None
        self.device._cloud_reply_future = future
        # The dispatch task already delivered a reply before the waiter runs.
        future.set_result(bytes([0xAA, 0x1E]))
        # Returns normally (a real reply arrived): not SocketException/TimeoutError.
        await self.device._await_query_reply()
        # Future consumed; slot cleared.
        assert self.device._cloud_reply_future is None

    @pytest.mark.asyncio
    async def test_await_query_reply_cloud_future_none_is_timeout(self) -> None:
        """A None cloud outcome is treated as a timed-out (unanswered) reply.

        A failed or answer-less cloud send resolves the future with None; the
        waiter must raise TimeoutError so the probe records the command as
        unsupported instead of as answered.
        """
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()
        self.device._reader = None
        self.device._cloud_reply_future = future
        # Sent, but the cloud held no synchronous answer (or the send failed).
        future.set_result(None)
        with pytest.raises(TimeoutError):
            await self.device._await_query_reply()

    @pytest.mark.asyncio
    async def test_await_query_reply_cloud_future_timeout(self) -> None:
        """_await_query_reply raises TimeoutError when the future never resolves."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()
        self.device._reader = None
        self.device._cloud_reply_future = future
        with (
            patch("midealan.device.QUERY_TIMEOUT", 0.001),
            pytest.raises(TimeoutError),
        ):
            await self.device._await_query_reply()
        # wait_for cancels the pending future on timeout.
        assert future.cancelled()

    @pytest.mark.asyncio
    async def test_await_query_reply_cloud_future_already_expired(self) -> None:
        """Cloud-future path raises TimeoutError when the deadline is already past."""
        loop = asyncio.get_running_loop()
        future: asyncio.Future[bytes | None] = loop.create_future()
        self.device._reader = None
        self.device._cloud_reply_future = future
        # Make monotonic() return a value past the deadline on the second call.
        with patch("midealan.device.time") as mock_time:
            mock_time.monotonic.side_effect = [0.0, 999.0]
            with pytest.raises(TimeoutError):
                await self.device._await_query_reply()
        # The already-expired branch cancels the future before raising.
        assert future.cancelled()

    @pytest.mark.asyncio
    async def test_await_query_reply_lan_deadline_already_expired(self) -> None:
        """LAN loop raises TimeoutError when the deadline is past before the read."""
        reader, writer = self._stream_mocks(read_side_effect=[bytearray([0x0])])
        self.device._reader = reader
        self.device._writer = writer
        # First monotonic() call sets deadline; second returns a value past it.
        with patch("midealan.device.time") as mock_time:
            mock_time.monotonic.side_effect = [0.0, 999.0]
            with pytest.raises(TimeoutError):
                await self.device._await_query_reply()

    @pytest.mark.asyncio
    async def test_build_send_cloud_on_loop_no_reply(self) -> None:
        """On-loop cloud path, None reply: future resolves None, nothing dispatched."""
        cmd = MagicMock()
        cmd.serialize.return_value = bytearray([0xAA, 0x0C])
        factory = AsyncMock(return_value=None)
        self.device.set_cloud_send_factory(factory)
        with patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock:
            self.device.build_send(cmd)
            future = self.device._cloud_reply_future
            assert future is not None
            # Run the task while the dispatch patch is still active.
            await asyncio.sleep(0)
            dispatch_mock.assert_not_called()
            assert future.result() is None

    # -- Cloud-only run mode (no LAN socket) -------------------------------

    def test_set_cloud_only_enables(self) -> None:
        """set_cloud_only() opts the device into cloud-only run mode."""
        # The device starts on the LAN reply budget.
        assert self.device._query_timeout == QUERY_TIMEOUT
        self.device.set_cloud_only()
        assert self.device._cloud_only is True
        assert self.device.cloud_only is True
        # Cloud-only widens the per-query reply budget for slow cloud round-trips.
        assert self.device._query_timeout == CLOUD_QUERY_TIMEOUT

    def test_set_cloud_only_disables(self) -> None:
        """set_cloud_only(enabled=False) clears the cloud-only run-mode flag."""
        self.device.set_cloud_only()
        self.device.set_cloud_only(enabled=False)
        assert self.device._cloud_only is False
        assert self.device.cloud_only is False
        # Disabling restores the LAN reply budget.
        assert self.device._query_timeout == QUERY_TIMEOUT

    def test_build_send_cloud_off_loop_cloud_only_marshals(self) -> None:
        """Off-loop + cloud-only: the send is marshalled onto the device loop.

        A synchronous set_attribute from a Home Assistant executor thread has no
        running loop, but a cloud-only device captured one in open(). build_send
        must schedule the cloud send there via run_coroutine_threadsafe (with a
        None reply future, since a set awaits no reply) instead of raising, and
        must not block the executor thread on the result.
        """
        cmd = MagicMock()
        cmd.serialize.return_value = bytearray([0xAA, 0x0C])
        factory = MagicMock()
        self.device.set_cloud_send_factory(factory)
        self.device.set_cloud_only()
        self.device._is_run = True  # open() is running; a late set is accepted
        loop = MagicMock()
        self.device._loop = loop
        self.device._cloud_send_generation = 7
        with (
            patch("midealan.device._running_loop", return_value=None),
            patch(
                "midealan.device.asyncio.run_coroutine_threadsafe",
            ) as marshal_mock,
        ):
            self.device.build_send(cmd)
        # Scheduled onto the captured device loop, not rejected.
        marshal_mock.assert_called_once()
        scheduled_coro, target_loop = marshal_mock.call_args.args
        assert target_loop is loop
        # Close the coroutine the mock discarded so it is never awaited.
        scheduled_coro.close()
        # The factory was invoked once to build the cloud coroutine.
        factory.assert_called_once_with(bytes([0xAA, 0x0C]))

    def test_build_send_cloud_off_loop_cloud_only_no_loop_raises(self) -> None:
        """Cloud-only but no captured loop: still rejected (nowhere to marshal).

        open() captures the loop; if it never ran there is nothing to marshal
        onto, so build_send raises rather than drop the command.
        """
        cmd = MagicMock()
        cmd.serialize.return_value = bytearray([0xAA, 0x0C])
        factory = MagicMock()
        self.device.set_cloud_send_factory(factory)
        self.device.set_cloud_only()
        self.device._is_run = True  # running, so only the missing loop rejects
        self.device._loop = None
        with (
            patch("midealan.device._running_loop", return_value=None),
            pytest.raises(SocketException),
        ):
            self.device.build_send(cmd)
        factory.assert_not_called()

    def test_build_send_cloud_off_loop_cloud_only_closed_raises(self) -> None:
        """Cloud-only but already closed (_is_run False): the off-loop set is rejected.

        After close() the captured loop is still set but the device is no longer
        running, so a late set_attribute from an executor thread must not be
        marshalled onto a stopping loop -- build_send raises instead.
        """
        cmd = MagicMock()
        cmd.serialize.return_value = bytearray([0xAA, 0x0C])
        factory = MagicMock()
        self.device.set_cloud_send_factory(factory)
        self.device.set_cloud_only()
        self.device._loop = MagicMock()  # open() captured a loop...
        self.device._is_run = False  # ...but close() already stopped the device
        with (
            patch("midealan.device._running_loop", return_value=None),
            patch(
                "midealan.device.asyncio.run_coroutine_threadsafe",
            ) as marshal_mock,
            pytest.raises(SocketException),
        ):
            self.device.build_send(cmd)
        marshal_mock.assert_not_called()
        factory.assert_not_called()

    @pytest.mark.asyncio
    async def test_run_cloud_send_and_dispatch_none_future_dispatches(self) -> None:
        """An off-loop set (reply_future=None) still dispatches a decoded reply.

        A set marshalled across threads passes no reply future (it awaits no
        synchronous answer); any decoded frame is still dispatched and marks the
        cloud link live, and the None future resolve is skipped without error.
        """
        reply = bytes([0xAA, 0x1E])

        async def _coro() -> bytes | None:
            return reply

        with (
            patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock,
            patch.object(self.device, "_mark_cloud_reply") as mark_mock,
        ):
            await self.device._run_cloud_send_and_dispatch(
                _coro(),
                None,
                self.device._cloud_send_generation,
            )
        dispatch_mock.assert_called_once_with(reply)
        mark_mock.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_run_cloud_send_and_dispatch_none_future_none_reply(self) -> None:
        """Off-loop set with no cloud answer dispatches nothing and does not crash."""

        async def _coro() -> bytes | None:
            return None

        with patch.object(self.device, "_dispatch_decoded_message") as dispatch_mock:
            await self.device._run_cloud_send_and_dispatch(
                _coro(),
                None,
                self.device._cloud_send_generation,
            )
        dispatch_mock.assert_not_called()

    def test_mark_cloud_reply_records_timestamp(self) -> None:
        """_mark_cloud_reply stamps the monotonic clock for availability tracking."""
        assert self.device._last_cloud_reply == 0.0
        with patch("midealan.device.time") as mock_time:
            mock_time.monotonic.return_value = 123.0
            self.device._mark_cloud_reply()
        assert self.device._last_cloud_reply == 123.0

    def test_update_cloud_availability_disabled_refresh_is_noop(self) -> None:
        """With refresh disabled (interval<=0) availability is left untouched."""
        self.device._refresh_interval = 0
        self.device._available = True
        with patch.object(self.device, "set_available") as set_mock:
            self.device._update_cloud_availability()
        set_mock.assert_not_called()

    def test_update_cloud_availability_marks_available_on_fresh_reply(self) -> None:
        """A recent cloud reply flips an unavailable device back to available."""
        self.device._refresh_interval = 30
        self.device._available = False
        self.device._last_cloud_reply = 9.0
        with (
            patch("midealan.device.time") as mock_time,
            patch.object(self.device, "set_available") as set_mock,
        ):
            mock_time.monotonic.return_value = 10.0
            self.device._update_cloud_availability()
        set_mock.assert_called_once_with(True)

    def test_update_cloud_availability_marks_unavailable_when_stale(self) -> None:
        """No reply within CLOUD_STALE_REFRESH_LIMIT intervals marks it unavailable."""
        self.device._refresh_interval = 30
        self.device._available = True
        self.device._last_cloud_reply = 0.0
        with (
            patch("midealan.device.time") as mock_time,
            patch.object(self.device, "set_available") as set_mock,
        ):
            mock_time.monotonic.return_value = 1000.0
            self.device._update_cloud_availability()
        set_mock.assert_called_once_with(False)

    def test_update_cloud_availability_no_transition_is_quiet(self) -> None:
        """A steady availability state publishes no repeated notification."""
        self.device._refresh_interval = 30
        self.device._available = True
        self.device._last_cloud_reply = 9.0
        with (
            patch("midealan.device.time") as mock_time,
            patch.object(self.device, "set_available") as set_mock,
        ):
            mock_time.monotonic.return_value = 10.0
            self.device._update_cloud_availability()
        set_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_supervise_delegates_to_cloud_when_cloud_only(self) -> None:
        """A cloud-only device's _supervise delegates and skips the connect loop."""
        self.device._cloud_only = True
        self.device._is_run = True
        with (
            patch.object(
                self.device,
                "_cloud_supervise",
                new_callable=AsyncMock,
            ) as cloud_mock,
            patch.object(
                self.device,
                "_connect_loop",
                new_callable=AsyncMock,
            ) as connect_mock,
        ):
            await self.device._supervise()
        cloud_mock.assert_awaited_once_with()
        connect_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_cloud_supervise_missing_factory_returns(self) -> None:
        """Cloud-only with no factory logs an error and never starts probing."""
        self.device._cloud_send_factory = None
        self.device._is_run = True
        with patch.object(
            self.device,
            "_cloud_probe_protocol",
            new_callable=AsyncMock,
        ) as probe_mock:
            await self.device._cloud_supervise()
        probe_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_cloud_supervise_probes_then_refreshes(self) -> None:
        """Happy path: probe succeeds, device marked up, then periodic refresh."""
        self.device._cloud_send_factory = MagicMock()
        self.device._is_run = True

        async def stop_sleep(_seconds: float) -> None:
            # Simulate close() landing during the first Phase 2 tick.
            self.device._is_run = False

        with (
            patch.object(
                self.device,
                "_cloud_probe_protocol",
                new_callable=AsyncMock,
                return_value=True,
            ) as probe_mock,
            patch.object(self.device, "set_available") as set_mock,
            patch.object(
                self.device,
                "_check_refresh",
                new_callable=AsyncMock,
            ) as refresh_mock,
            patch.object(self.device, "_update_cloud_availability") as avail_mock,
            patch("midealan.device.asyncio.sleep", side_effect=stop_sleep),
        ):
            await self.device._cloud_supervise()
        probe_mock.assert_awaited_once_with()
        set_mock.assert_called_once_with(True)
        refresh_mock.assert_awaited_once()
        avail_mock.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_cloud_supervise_stops_when_probe_aborted(self) -> None:
        """If close() aborts the probe backoff, the supervisor exits without serving."""
        self.device._cloud_send_factory = MagicMock()
        self.device._is_run = True
        with (
            patch.object(
                self.device,
                "_cloud_probe_protocol",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch.object(self.device, "set_available") as set_mock,
            patch.object(
                self.device,
                "_check_refresh",
                new_callable=AsyncMock,
            ) as refresh_mock,
        ):
            await self.device._cloud_supervise()
        set_mock.assert_not_called()
        refresh_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_cloud_supervise_stops_if_closed_after_probe(self) -> None:
        """A close() between a successful probe and serving exits cleanly."""
        self.device._cloud_send_factory = MagicMock()
        self.device._is_run = True

        async def probe_then_stop() -> bool:
            self.device._is_run = False  # close() right after the probe answered
            return True

        with (
            patch.object(
                self.device,
                "_cloud_probe_protocol",
                side_effect=probe_then_stop,
            ),
            patch.object(self.device, "set_available") as set_mock,
            patch.object(
                self.device,
                "_check_refresh",
                new_callable=AsyncMock,
            ) as refresh_mock,
        ):
            await self.device._cloud_supervise()
        set_mock.assert_not_called()
        refresh_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_cloud_supervise_reprobes_on_refresh_error(self) -> None:
        """A transport error during cloud refresh re-arms the probe and loops back."""
        self.device._cloud_send_factory = MagicMock()
        self.device._is_run = True
        probe_results = [True, False]

        async def probe() -> bool:
            return probe_results.pop(0)

        with (
            patch.object(
                self.device,
                "_cloud_probe_protocol",
                side_effect=probe,
            ) as probe_mock,
            patch.object(self.device, "set_available"),
            patch.object(
                self.device,
                "_check_refresh",
                new_callable=AsyncMock,
                side_effect=SocketException,
            ),
            patch.object(self.device, "_update_cloud_availability") as avail_mock,
            patch.object(self.device, "close_socket") as close_mock,
        ):
            await self.device._cloud_supervise()
        assert probe_mock.await_count == 2
        close_mock.assert_called_once_with()
        # The error raised before the availability update was reached.
        avail_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_cloud_supervise_reprobes_on_unexpected_error(self) -> None:
        """Unexpected cloud-refresh error is logged and triggers a re-probe."""
        self.device._cloud_send_factory = MagicMock()
        self.device._is_run = True
        probe_results = [True, False]

        async def probe() -> bool:
            return probe_results.pop(0)

        with (
            patch.object(
                self.device,
                "_cloud_probe_protocol",
                side_effect=probe,
            ) as probe_mock,
            patch.object(self.device, "set_available"),
            patch.object(
                self.device,
                "_check_refresh",
                new_callable=AsyncMock,
                side_effect=RuntimeError("boom"),
            ),
            patch.object(self.device, "close_socket") as close_mock,
        ):
            await self.device._cloud_supervise()
        assert probe_mock.await_count == 2
        close_mock.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_cloud_probe_protocol_success(self) -> None:
        """A probe that answers immediately returns True without backoff."""
        self.device._is_run = True
        with (
            patch.object(
                self.device,
                "refresh_status",
                new_callable=AsyncMock,
            ) as refresh_mock,
            patch.object(self.device, "close_socket") as close_mock,
        ):
            result = await self.device._cloud_probe_protocol()
        assert result is True
        refresh_mock.assert_awaited_once_with(check_protocol=True)
        close_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_cloud_probe_protocol_retries_then_succeeds(self) -> None:
        """A failed probe backs off in 1 s increments, then a later probe answers."""
        self.device._is_run = True
        attempts = 0

        async def flaky(*, check_protocol: bool) -> None:
            nonlocal attempts
            assert check_protocol is True
            attempts += 1
            if attempts == 1:
                raise NoSupportedProtocol

        sleeps: list[float] = []

        async def record_sleep(seconds: float) -> None:
            sleeps.append(seconds)

        with (
            patch.object(self.device, "refresh_status", side_effect=flaky),
            patch.object(self.device, "close_socket") as close_mock,
            patch("midealan.device.asyncio.sleep", side_effect=record_sleep),
        ):
            result = await self.device._cloud_probe_protocol()
        assert result is True
        # Re-armed once after the failure; first backoff = 5 s, slept as 5x1 s.
        close_mock.assert_called_once_with()
        assert sleeps == [1, 1, 1, 1, 1]

    @pytest.mark.asyncio
    async def test_cloud_probe_protocol_marks_unavailable_when_stale(self) -> None:
        """A cloud outage during the (re-)probe flips availability on reply age.

        With no socket, close_socket() cannot change availability, so the probe
        re-derives it from reply freshness each failed attempt: a device that was
        available stays unavailable once its last reply ages past the limit,
        instead of being reported available through the whole outage.
        """
        self.device._is_run = True
        self.device._available = True  # was up before the outage
        self.device._last_cloud_reply = 0.0  # ...but no recent reply -> stale
        self.device._refresh_interval = 30
        attempts = 0

        async def flaky(*, check_protocol: bool) -> None:
            nonlocal attempts
            assert check_protocol is True
            attempts += 1
            if attempts == 1:
                raise NoSupportedProtocol

        with (
            patch("midealan.device.time") as mock_time,
            patch.object(self.device, "refresh_status", side_effect=flaky),
            patch.object(self.device, "close_socket"),
            patch("midealan.device.asyncio.sleep", new_callable=AsyncMock),
        ):
            # Pin the clock well past the stale window (_refresh_interval *
            # CLOUD_STALE_REFRESH_LIMIT = 90s) so staleness is deterministic
            # regardless of the host's monotonic epoch -- a bare real clock made
            # this flaky on runners whose monotonic() was below 90.
            mock_time.monotonic.return_value = 1000.0
            result = await self.device._cloud_probe_protocol()
        assert result is True
        # The failed attempt re-derived availability from the stale reply age.
        assert self.device._available is False

    @pytest.mark.asyncio
    async def test_cloud_probe_protocol_aborts_on_close(self) -> None:
        """close() during the backoff stops the retries and returns False."""
        self.device._is_run = True

        async def always_fail(*, check_protocol: bool) -> None:
            assert check_protocol is True
            raise TimeoutError

        async def stop_sleep(_seconds: float) -> None:
            self.device._is_run = False  # close() during the first backoff sleep

        with (
            patch.object(self.device, "refresh_status", side_effect=always_fail),
            patch.object(self.device, "close_socket"),
            patch("midealan.device.asyncio.sleep", side_effect=stop_sleep),
        ):
            result = await self.device._cloud_probe_protocol()
        assert result is False

    @pytest.mark.asyncio
    async def test_refresh_status(self) -> None:
        """Test refresh status."""
        with pytest.raises(NotImplementedError):
            await self.device.refresh_status()  # build_query not implemented

        reader, writer = self._stream_mocks(
            read_side_effect=[
                bytearray([]),
                bytearray([0x0]),
                bytearray([0x0]),
                bytearray([0x0]),
                bytearray([0x0]),
                TimeoutError(),
                TimeoutError(),
            ],
        )
        # One REAL status query rather than the appliance query, so the command count
        # per refresh_status is unchanged and the mock side_effects still line up.
        self.device._appliance_query = False
        real_cmd = MagicMock()
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[
                    MessageResult.SUCCESS,
                    MessageResult.PADDING,
                    MessageResult.SUCCESS,
                    MessageResult.ERROR,
                ],
            ),
        ):
            self.device._reader = None
            self.device._writer = None
            with pytest.raises(SocketException):
                await self.device.refresh_status(True)

            self.device._reader = reader
            self.device._writer = writer
            with pytest.raises(OSError, match=r"Connection closed by peer\."):
                await self.device.refresh_status(True)

            await self.device.refresh_status(True)  # SUCCESS
            await self.device.refresh_status(True)  # PADDING

            with pytest.raises(NoSupportedProtocol):
                await self.device.refresh_status(True)  # ERROR
            with pytest.raises(NoSupportedProtocol):
                await self.device.refresh_status(True)  # Timeout
            with pytest.raises(NoSupportedProtocol):
                await self.device.refresh_status(True)  # Unsupported protocol

    @pytest.mark.asyncio
    async def test_refresh_status_cloud_only_quiet_on_all_failed(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Cloud-only: an all-failed probe logs quietly, not "please report bug".

        Over the cloud a silent probe is routinely transient (the lazy login may
        not have completed, or no synchronous answer arrived); _cloud_probe_protocol
        retries it with backoff. The LAN "please report bug" warning would be
        misleading, so cloud-only mode logs a tagged debug line instead and still
        raises NoSupportedProtocol.
        """
        self.device._cloud_only = True
        self.device._appliance_query = False
        real_cmd = MagicMock()
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "_probe_query_reply",
                new=AsyncMock(return_value=(1, False)),
            ),
            caplog.at_level(logging.DEBUG, logger="midealan.device"),
            pytest.raises(NoSupportedProtocol),
        ):
            await self.device.refresh_status(True)
        messages = [r.message for r in caplog.records]
        assert not [m for m in messages if "please report bug" in m]
        assert any("[cloud] no reply to" in m for m in messages)

    @pytest.mark.asyncio
    async def test_refresh_status_power_save_quiet_on_all_failed(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A power-save all-failed probe logs quietly and does not raise (#307).

        The silence is a reachable standby, so refresh_status returns instead of
        raising NoSupportedProtocol -- connect() then reports success and keeps the
        socket, so the device stays available until it wakes.
        """
        # A live LAN session (socket present) is required to accept standby.
        self.device._reader = MagicMock()
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        real_cmd = MagicMock()
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "_probe_query_reply",
                # Genuine standby: every real query timed out (repeated_timeout).
                new=AsyncMock(return_value=(1, True)),
            ),
            patch.object(
                self.device,
                "_power_save_silence_expected",
                return_value=True,
            ),
            caplog.at_level(logging.DEBUG, logger="midealan.device"),
        ):
            await self.device.refresh_status(True)  # must not raise
        messages = [r.message for r in caplog.records]
        assert not [m for m in messages if "please report bug" in m]
        assert any("power-save/standby" in m for m in messages)

    @pytest.mark.asyncio
    async def test_power_save_invalid_reply_still_raises(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A power-save device given ERROR/invalid replies is a real fault (#307).

        Only an all-timeout silence is an expected standby. A non-timeout failure
        (repeated_timeout False) must still raise NoSupportedProtocol and warn, so a
        genuinely broken protocol is not hidden behind the power-save hook.
        """
        self.device._appliance_query = False
        real_cmd = MagicMock()
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "_probe_query_reply",
                # Invalid/ERROR reply, not a timeout: repeated_timeout is False.
                new=AsyncMock(return_value=(1, False)),
            ),
            patch.object(
                self.device,
                "_power_save_silence_expected",
                return_value=True,
            ),
            caplog.at_level(logging.DEBUG, logger="midealan.device"),
            pytest.raises(NoSupportedProtocol),
        ):
            await self.device.refresh_status(True)
        messages = [r.message for r in caplog.records]
        assert any("please report bug" in m for m in messages)
        assert not [m for m in messages if "power-save/standby" in m]

    @pytest.mark.asyncio
    async def test_power_save_cloud_only_all_timeout_still_raises(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A socketless (cloud) probe is excluded from the standby return (#307).

        Cloud-only has no LAN socket, so a None cloud reply that times out like LAN
        silence is not proof of reachability; even with the power-save hook on, the
        standby return requires a live LAN session, so it keeps raising to the cloud
        retry/freshness path and logs the cloud line.
        """
        self.device._cloud_only = True
        self.device._appliance_query = False
        real_cmd = MagicMock()
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "_probe_query_reply",
                # Realistic cloud silence: the None reply becomes a timeout.
                new=AsyncMock(return_value=(1, True)),
            ),
            patch.object(
                self.device,
                "_power_save_silence_expected",
                return_value=True,
            ),
            caplog.at_level(logging.DEBUG, logger="midealan.device"),
            pytest.raises(NoSupportedProtocol),
        ):
            await self.device.refresh_status(True)
        messages = [r.message for r in caplog.records]
        assert any("[cloud] no reply to" in m for m in messages)
        assert not [m for m in messages if "please report bug" in m]

    @pytest.mark.asyncio
    async def test_power_save_probe_timeout_keeps_queries_armed(self) -> None:
        """A power-save probe timeout must not blacklist the query (#307).

        A blacklisted query is SKIP'd on every later refresh, so a woken oven would
        never be re-probed. Keeping _unsupported_protocol empty lets the periodic
        refresh keep probing until the device answers.
        """
        primary = [type("PrimaryA", (), {})(), type("PrimaryB", (), {})()]
        # A live LAN session (reader + writer) is required to accept standby.
        self.device._reader = MagicMock()
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "_power_save_silence_expected",
                return_value=True,
            ),
            patch.object(
                self.device,
                "_await_query_reply",
                # QUERY_PROBE_RETRIES silent waits per query (two each).
                side_effect=[TimeoutError()] * 4,
            ),
        ):
            await self.device.refresh_status(True)  # must not raise
        # Power-save keeps the silent queries armed instead of blacklisting them.
        assert self.device._unsupported_protocol == []

    @pytest.mark.asyncio
    async def test_connect_power_save_stays_available_when_all_probes_silent(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A power-save oven with every probe silent still comes up available (#307).

        TCP + auth are up, so connect() reports success and keeps the socket open
        (heartbeats hold the serve loop); the device is marked available with no data
        and recovers on the first reply after it wakes, instead of churning through
        close + reconnect.
        """
        reader, writer = self._stream_mocks()
        real_cmd = MagicMock()
        self.device._appliance_query = False
        with (
            patch("asyncio.open_connection", AsyncMock(return_value=(reader, writer))),
            patch.object(self.device, "authenticate", new_callable=AsyncMock),
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "_power_save_silence_expected",
                return_value=True,
            ),
            patch.object(
                self.device,
                "_await_query_reply",
                # QUERY_PROBE_RETRIES silent waits for the one status query.
                side_effect=[TimeoutError()] * 2,
            ),
            caplog.at_level(logging.DEBUG, logger="midealan.device"),
        ):
            assert await self.device.connect(check_protocol=True) is True
        # Available with the socket kept open, nothing blacklisted, no bug warning.
        assert self.device.available is True
        assert self.device._writer is writer
        writer.close.assert_not_called()
        assert self.device._unsupported_protocol == []
        messages = [r.message for r in caplog.records]
        assert not [m for m in messages if "No supported query protocol" in m]
        assert any("power-save/standby" in m for m in messages)

    @pytest.mark.asyncio
    async def test_appliance_query_success_does_not_mask_failed_status_queries(
        self,
    ) -> None:
        """A successful appliance query must not hide every status query failing.

        The appliance query answers even when the device serves no status protocol.
        Counting it toward error_count left the total one short of len(cmds), so
        NoSupportedProtocol was never raised, connect() returned True, and the device
        came up available with data that never updated.
        """
        reader, writer = self._stream_mocks(
            read_side_effect=[bytearray([0x0]), TimeoutError(), TimeoutError()],
        )
        real_cmd = MagicMock()
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[MessageResult.SUCCESS],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            assert self.device._appliance_query is True
            with pytest.raises(NoSupportedProtocol):
                await self.device.refresh_status(True)

    @pytest.mark.asyncio
    async def test_appliance_query_failure_alone_does_not_fail_the_device(
        self,
    ) -> None:
        """A failed appliance query must not count against the status queries.

        Ungated, its timeout increments error_count to 1, which already equals
        len(real_cmds) on the first iteration -- so a device whose real status query
        works perfectly well would be declared to support no protocol at all.
        """
        reader, writer = self._stream_mocks(
            read_side_effect=[
                TimeoutError(),
                TimeoutError(),
                bytearray([0x0]),
            ],
        )
        real_cmd = MagicMock()
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[MessageResult.SUCCESS],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            assert self.device._appliance_query is True
            await self.device.refresh_status(True)  # must not raise
            # The timed-out appliance query must still be blacklisted, which is what
            # stops it being re-sent on the next refresh. close_socket() re-arms
            # _appliance_query, so this list is the only thing holding it back on a
            # device that never answers it.
            assert "MessageQueryAppliance" in self.device._unsupported_protocol

    @pytest.mark.asyncio
    async def test_garbled_appliance_reply_does_not_fail_the_device(self) -> None:
        """Third path into the same trap: a ResponseException on the appliance query.

        A V3 decode returning an error for the appliance reply raises
        ResponseException. Ungated that increments too, so with one real command the
        per-iteration check raises on the appliance iteration -- before the real query
        has even been sent -- tearing down a device whose status queries are fine.
        """
        reader, writer = self._stream_mocks(
            read_side_effect=[bytearray([0x0]), bytearray([0x0])],
        )
        real_cmd = MagicMock()
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "parse_message",
                # appliance reply is garbled, the real query answers cleanly
                side_effect=[MessageResult.ERROR, MessageResult.SUCCESS],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            await self.device.refresh_status(True)  # must not raise

    @pytest.mark.asyncio
    async def test_skipped_appliance_query_does_not_fail_the_device(self) -> None:
        """Same, via the "already unsupported, SKIP" branch.

        Once the appliance query is blacklisted it takes the SKIP path, which also
        increments error_count. Ungated that alone reaches len(real_cmds) and fails a
        healthy device.
        """
        reader, writer = self._stream_mocks(read_side_effect=[bytearray([0x0])])
        real_cmd = MagicMock()
        self.device._unsupported_protocol = ["MessageQueryAppliance"]
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[MessageResult.SUCCESS],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            await self.device.refresh_status(True)  # must not raise

    @pytest.mark.asyncio
    async def test_empty_build_query_does_not_raise(self) -> None:
        """A device with no status queries must not report every query as failed.

        With build_query() empty, error_count and len(real_cmds) are both 0. Without
        the `real_cmds and` guard that compares equal and raises, failing a connect
        whose only command -- the appliance query -- had succeeded.
        """
        reader, writer = self._stream_mocks(read_side_effect=[bytearray([0x0])])
        with (
            patch.object(self.device, "build_query", return_value=[]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[MessageResult.SUCCESS],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            await self.device.refresh_status(True)

    @pytest.mark.asyncio
    async def test_build_init_query_prepended_before_status_queries(self) -> None:
        """Init queries run after the appliance query and before status queries.

        build_init_query() (e.g. AC's one-shot B5 capability probes) must be
        prepended ahead of build_query() so their replies are processed before
        the recurring status queries, but still after the appliance query.
        """
        reader, writer = self._stream_mocks(read_side_effect=[bytearray([0x0])] * 3)
        init_cmd = MagicMock(name="init_cmd")
        real_cmd = MagicMock(name="real_cmd")
        init_cmd.__class__.__name__ = "InitQuery"
        real_cmd.__class__.__name__ = "StatusQuery"
        sent: list[object] = []

        def parse(_msg: bytes) -> MessageResult:
            # The appliance reply is what clears _appliance_query in production
            # (via pre_process_message); model that so the init stage is armed.
            if sent and sent[-1].__class__.__name__ == "MessageQueryAppliance":
                self.device._appliance_query = False
            return MessageResult.SUCCESS

        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_init_query", return_value=[init_cmd]),
            patch.object(
                self.device,
                "build_send",
                side_effect=lambda cmd, query=False: sent.append(cmd),  # noqa: ARG005
            ),
            patch.object(self.device, "parse_message", side_effect=parse),
        ):
            self.device._reader = reader
            self.device._writer = writer
            assert self.device._appliance_query is True
            await self.device.refresh_status(True)

        # appliance query first, then the init query, then the status query.
        assert sent[0].__class__.__name__ == "MessageQueryAppliance"
        assert sent[1] is init_cmd
        assert sent[2] is real_cmd

    @pytest.mark.asyncio
    async def test_appliance_query_timeout_still_runs_init_probes(self) -> None:
        """A failed appliance query must not block init/capability probes.

        Some devices do not answer MessageQueryAppliance, but still answer B5
        capability probes and status queries with the default protocol version
        0. Once the appliance query timeout is recorded as unsupported, the
        checked pass must continue to init probes before recurring status.
        """
        reader, writer = self._stream_mocks(
            read_side_effect=[
                TimeoutError(),
                TimeoutError(),
                bytearray([0x0]),
                bytearray([0x0]),
            ],
        )
        init_cmd = MagicMock(name="init_cmd")
        real_cmd = MagicMock(name="real_cmd")
        init_cmd.__class__.__name__ = "InitQuery"
        real_cmd.__class__.__name__ = "StatusQuery"
        sent: list[object] = []

        # Appliance query times out (no reply clears _appliance_query), then the
        # init probe and status query answer.
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_init_query", return_value=[init_cmd]),
            patch.object(
                self.device,
                "build_send",
                side_effect=lambda cmd, query=False: sent.append(cmd),  # noqa: ARG005
            ),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[
                    MessageResult.SUCCESS,
                    MessageResult.SUCCESS,
                    MessageResult.SUCCESS,
                ],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            assert self.device._appliance_query is True
            await self.device.refresh_status(True)

        # appliance query first, then the init probe, then the status query.
        assert sent[0].__class__.__name__ == "MessageQueryAppliance"
        assert sent[1].__class__.__name__ == "MessageQueryAppliance"
        assert sent[2] is init_cmd
        assert sent[3] is real_cmd
        assert "MessageQueryAppliance" in self.device._unsupported_protocol
        assert self.device._appliance_query is True

    @pytest.mark.asyncio
    async def test_skipped_appliance_query_still_runs_init_probes(self) -> None:
        """A blacklisted appliance query must still advance to init probes."""
        reader, writer = self._stream_mocks(read_side_effect=[bytearray([0x0])] * 2)
        init_cmd = MagicMock(name="init_cmd")
        real_cmd = MagicMock(name="real_cmd")
        init_cmd.__class__.__name__ = "InitQuery"
        real_cmd.__class__.__name__ = "StatusQuery"
        sent: list[object] = []
        self.device._unsupported_protocol = ["MessageQueryAppliance"]

        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_init_query", return_value=[init_cmd]),
            patch.object(
                self.device,
                "build_send",
                side_effect=lambda cmd, query=False: sent.append(cmd),  # noqa: ARG005
            ),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[
                    MessageResult.SUCCESS,
                    MessageResult.SUCCESS,
                ],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            assert self.device._appliance_query is True
            await self.device.refresh_status(True)

        assert sent == [init_cmd, real_cmd]
        assert self.device._appliance_query is True

    @pytest.mark.asyncio
    async def test_followup_init_query_spliced_into_checked_pass(self) -> None:
        """A reply that arms a follow-up init query gets it validated in-pass.

        The AC additional-capability probe is armed only after the basic frame's
        reply, i.e. after the command list was built. It must be sent and
        validated inside the same check_protocol pass, not deferred to an
        unchecked refresh where a timeout could never blacklist it.
        """
        reader, writer = self._stream_mocks(read_side_effect=[bytearray([0x0])] * 3)
        self.device._appliance_query = False

        class _Basic:
            pass

        class _Additional:
            pass

        basic = _Basic()
        additional = _Additional()
        real_cmd = MagicMock(name="real_cmd")
        real_cmd.__class__.__name__ = "StatusQuery"
        # Arm the follow-up only after the basic probe's reply is processed.
        armed = {"additional": False}
        sent: list[object] = []

        def build_init() -> list[object]:
            return [additional] if armed["additional"] else [basic]

        def parse(_msg: bytes) -> MessageResult:
            if sent and isinstance(sent[-1], _Basic):
                armed["additional"] = True
            return MessageResult.SUCCESS

        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_init_query", side_effect=build_init),
            patch.object(
                self.device,
                "build_send",
                side_effect=lambda cmd, query=False: sent.append(cmd),  # noqa: ARG005
            ),
            patch.object(self.device, "parse_message", side_effect=parse),
        ):
            self.device._reader = reader
            self.device._writer = writer
            await self.device.refresh_status(True)

        # basic probe, then the spliced additional probe, then the status query.
        assert sent[0] is basic
        assert sent[1] is additional
        assert sent[2] is real_cmd

    @pytest.mark.asyncio
    async def test_followup_init_query_blacklisted_on_timeout(self) -> None:
        """An armed follow-up probe that times out is recorded, not re-sent.

        Once the additional probe is spliced in and times out during the checked
        pass, it lands in _unsupported_protocol, so it is never queued again even
        though build_init_query() keeps reporting it as armed.
        """
        reader, writer = self._stream_mocks(
            read_side_effect=[
                bytearray([0x0]),
                TimeoutError(),
                bytearray([0x0]),
                bytearray([0x0]),
            ],
        )
        self.device._appliance_query = False

        class _Basic:
            pass

        class _Additional:
            pass

        basic = _Basic()
        additional = _Additional()
        real_cmd = MagicMock(name="real_cmd")
        real_cmd.__class__.__name__ = "StatusQuery"
        armed = {"additional": False}
        sent: list[object] = []

        def build_init() -> list[object]:
            return [additional] if armed["additional"] else [basic]

        def parse(_msg: bytes) -> MessageResult:
            if sent and isinstance(sent[-1], _Basic):
                armed["additional"] = True
            return MessageResult.SUCCESS

        # basic reply succeeds, additional probe times out, status query succeeds.
        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_init_query", side_effect=build_init),
            patch.object(
                self.device,
                "build_send",
                side_effect=lambda cmd, query=False: sent.append(cmd),  # noqa: ARG005
            ),
            patch.object(self.device, "parse_message", side_effect=parse),
        ):
            self.device._reader = reader
            self.device._writer = writer
            # must not raise (real query answered)
            await self.device.refresh_status(True)

        assert self.device._unsupported_protocol == []
        assert sum(isinstance(c, _Additional) for c in sent) == 2

    @pytest.mark.asyncio
    async def test_blacklisted_init_query_still_advances_stage_in_checked_pass(
        self,
    ) -> None:
        """A skipped (already-unsupported) init stage still advances to the next.

        When an init query is already in _unsupported_protocol its send is
        skipped, but its stage is still resolved: the checked pass must build and
        send the next stage (the status queries) rather than stalling on the
        skipped command.
        """
        reader, writer = self._stream_mocks(read_side_effect=[bytearray([0x0])])
        self.device._appliance_query = False

        class _Init:
            pass

        init_cmd = _Init()
        self.device._unsupported_protocol = ["_Init"]
        real_cmd = MagicMock(name="real_cmd")
        real_cmd.__class__.__name__ = "StatusQuery"
        armed = {"init": True}
        sent: list[object] = []

        def build_init() -> list[object]:
            return [init_cmd] if armed["init"] else []

        with (
            patch.object(self.device, "build_query", return_value=[real_cmd]),
            patch.object(self.device, "build_init_query", side_effect=build_init),
            patch.object(
                self.device,
                "build_send",
                side_effect=lambda cmd, query=False: sent.append(cmd),  # noqa: ARG005
            ),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[MessageResult.SUCCESS],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            await self.device.refresh_status(True)

        # The skipped init query is never sent, but the status stage still runs.
        assert init_cmd not in sent
        assert sent == [real_cmd]

    @pytest.mark.asyncio
    async def test_run_loop_reconnects_when_no_protocol_is_supported(self) -> None:
        """NoSupportedProtocol must drop the socket, like every other error here.

        Continuing on the same socket could never recover: once every command is in
        _unsupported_protocol, refresh_status takes the SKIP branch for all of them
        and performs no socket I/O, so no socket error can ever be raised to break
        the loop. The device stayed stuck until Home Assistant restarted.

        The discriminator is how many times the refresh is attempted: breaking out
        reconnects after one, whereas continuing spins on the same dead socket. A
        socket mock is required -- without one the loop raises SocketException at the
        top and never reaches this handler at all.
        """
        attempts = 0
        connects = 0

        def refresh(_now: float) -> None:
            nonlocal attempts
            attempts += 1
            # Guarantee termination if the break is ever removed. It has to be an
            # exception the loop does NOT handle: the inner `while True` never
            # consults _is_run, so clearing that would spin forever instead of
            # failing.
            if attempts > 3:
                raise SystemExit
            raise NoSupportedProtocol

        def connect_loop() -> None:
            # Let the outer loop run once more so the RECONNECT is observable, then
            # stop the service. Ending it inside close_socket() instead would exit
            # before _connect_loop() could be reached, which is what made the old
            # version of this test prove only that the socket was dropped.
            nonlocal connects
            connects += 1
            if connects == 2:
                self.device._is_run = False

        with (
            patch.object(self.device, "_connect_loop", side_effect=connect_loop),
            # _should_run() is deliberately NOT patched: the outer loop reads
            # _is_run directly, but the early `if not self._should_run(): break`
            # right after _connect_loop() is what lets connect_loop() stop the
            # service. Patching it to True would defer the stop by one refresh
            # cycle (the outer `while` still exits), failing `attempts == 1`.
            patch.object(self.device, "_check_refresh", side_effect=refresh),
            patch.object(self.device, "close_socket") as close_mock,
        ):
            self.device._reader = MagicMock()
            self.device._is_run = True
            with contextlib.suppress(SystemExit):
                await self.device._supervise()

        assert attempts == 1
        # The point of the fix: the socket is dropped AND the loop dials again.
        # Asserting only the first would pass even if recovery never happened.
        assert connects == 2
        close_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_one_failing_query_among_several_does_not_fail_the_device(
        self,
    ) -> None:
        """Only ALL the status queries failing may raise.

        Every other test here uses a single status query, which cannot tell
        accumulation apart from assignment: with `error_count = 1` instead of `+= 1`
        the check still passes for one command but can never be reached for a real
        device -- an AC builds eleven -- so the whole guard would be inert. And with
        the count over-incremented, "all failed" silently becomes "any failed", so one
        timed-out group query during the initial probe fails connect() and a working
        device never comes online.
        """
        # appliance ok, first real ok, second real times out once
        reader, writer = self._stream_mocks(
            read_side_effect=[
                bytearray([0x0]),
                bytearray([0x0]),
                TimeoutError(),
                bytearray([0x0]),
            ],
        )
        # Distinct classes on purpose: _unsupported_protocol keys off
        # cmd.__class__.__name__, so two MagicMocks would share a name and the second
        # would take the "already unsupported, SKIP" path instead of the one under
        # test.
        cmd_ok = type("QueryOk", (), {})()
        cmd_bad = type("QueryBad", (), {})()
        with (
            patch.object(
                self.device,
                "build_query",
                return_value=[cmd_ok, cmd_bad],
            ),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[
                    MessageResult.SUCCESS,
                    MessageResult.SUCCESS,
                    MessageResult.SUCCESS,
                ],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            await self.device.refresh_status(True)  # must not raise
            assert reader.read.call_count == 4

    @pytest.mark.asyncio
    async def test_all_queries_failing_among_several_raises(self) -> None:
        """The sibling of the above: every real query failing must still raise."""
        reader, writer = self._stream_mocks(
            read_side_effect=[
                bytearray([0x0]),
                TimeoutError(),
                TimeoutError(),
                TimeoutError(),
                TimeoutError(),
            ],
        )
        cmd_a = type("QueryA", (), {})()
        cmd_b = type("QueryB", (), {})()
        with (
            patch.object(self.device, "build_query", return_value=[cmd_a, cmd_b]),
            patch.object(self.device, "build_send", return_value=None),
            patch.object(
                self.device,
                "parse_message",
                side_effect=[MessageResult.SUCCESS],
            ),
        ):
            self.device._reader = reader
            self.device._writer = writer
            with pytest.raises(NoSupportedProtocol):
                await self.device.refresh_status(True)
            # Both status queries timed out twice before being classified.
            assert self.device._unsupported_protocol == ["QueryA", "QueryB"]
            assert reader.read.call_count == 5

    @pytest.mark.asyncio
    async def test_refresh_status_probes_fallback_query_family(self) -> None:
        """A silent primary family must be followed by the fallback family.

        Verified on AC model 223J6397: the appliance answers the appliance query
        and the BB subprotocol queries and none of the B5/0x41 status queries, so
        the whole primary family times out. Probing the fallback before raising
        NoSupportedProtocol is what keeps such a device available; without it the
        family is blacklisted and only a manual reload brings the device back.
        """
        primary = [type("PrimaryA", (), {})(), type("PrimaryB", (), {})()]
        fallback = [type("FallbackA", (), {})()]
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(self.device, "build_query_fallback", return_value=fallback),
            patch.object(self.device, "build_send") as build_send_mock,
            patch.object(
                self.device,
                "_await_query_reply",
                # QUERY_PROBE_RETRIES waits per query: two silent primary
                # queries, then the fallback answers on its only wait.
                side_effect=[
                    TimeoutError(),
                    TimeoutError(),
                    TimeoutError(),
                    TimeoutError(),
                    None,
                ],
            ),
        ):
            await self.device.refresh_status(True)  # must not raise

        # Each silent primary query is sent twice (QUERY_PROBE_RETRIES) before
        # the fallback family is tried, and the answered fallback query once.
        assert [call.args[0] for call in build_send_mock.call_args_list] == [
            primary[0],
            primary[0],
            primary[1],
            primary[1],
            *fallback,
        ]
        # The silent family stays blacklisted for the rest of the connection.
        assert self.device._unsupported_protocol == ["PrimaryA", "PrimaryB"]

    @pytest.mark.asyncio
    async def test_refresh_status_probes_fallback_families_in_stages(self) -> None:
        """A successful fallback stage prevents later families from being sent."""
        primary = [type("PrimaryA", (), {})()]
        first = [type("FirstFallback", (), {})()]
        second = [type("SecondFallback", (), {})()]
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(
                self.device,
                "build_query_fallback_stages",
                return_value=[first, second],
            ),
            patch.object(self.device, "build_send") as build_send_mock,
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[TimeoutError(), TimeoutError(), None],
            ),
        ):
            await self.device.refresh_status(True)

        assert [call.args[0] for call in build_send_mock.call_args_list] == [
            primary[0],
            primary[0],
            first[0],
        ]

    @pytest.mark.asyncio
    async def test_refresh_status_advances_after_silent_fallback_stage(self) -> None:
        """A later family is probed only after the previous stage times out."""
        primary = [type("PrimaryA", (), {})()]
        first = [type("FirstFallback", (), {})()]
        second = [type("SecondFallback", (), {})()]
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(
                self.device,
                "build_query_fallback_stages",
                return_value=[first, second],
            ),
            patch.object(self.device, "build_send") as build_send_mock,
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[
                    TimeoutError(),
                    TimeoutError(),
                    TimeoutError(),
                    TimeoutError(),
                    None,
                ],
            ),
        ):
            await self.device.refresh_status(True)

        assert [call.args[0] for call in build_send_mock.call_args_list] == [
            primary[0],
            primary[0],
            first[0],
            first[0],
            second[0],
        ]

    def test_query_fallback_skips_an_already_queued_stage(self) -> None:
        """Skip duplicate stages while retaining the next new query family."""
        duplicate = type("DuplicateFallback", (), {})()
        next_query = type("NextFallback", (), {})()
        commands: list[object] = []

        fallback, stage_index = self.device._use_next_query_fallback(
            commands,
            {"DuplicateFallback"},
            [[duplicate], [next_query]],
            0,
        )

        assert fallback == [next_query]
        assert commands == [next_query]
        assert stage_index == 2

    @pytest.mark.asyncio
    async def test_init_timeout_does_not_mask_status_family_fallback(self) -> None:
        """Init probe timeouts do not change the primary status result."""
        init = type("InitQuery", (), {})()
        primary = [type("PrimaryA", (), {})()]
        fallback = [type("FallbackA", (), {})()]
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(
                self.device,
                "build_init_query",
                return_value=[init],
            ),
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(self.device, "build_query_fallback", return_value=fallback),
            patch.object(self.device, "build_send") as build_send_mock,
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[
                    TimeoutError(),
                    TimeoutError(),
                    TimeoutError(),
                    TimeoutError(),
                    None,
                ],
            ),
        ):
            await self.device.refresh_status(True)

        assert [call.args[0] for call in build_send_mock.call_args_list] == [
            init,
            init,
            primary[0],
            primary[0],
            fallback[0],
        ]

    @pytest.mark.asyncio
    async def test_probe_success_does_not_disable_later_timeout_retries(self) -> None:
        """A successful probe does not make a later timeout permanent."""
        init = type("InitQuery", (), {})()
        primary = [type("PrimaryA", (), {})(), type("PrimaryB", (), {})()]
        fallback = [type("FallbackA", (), {})()]
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(
                self.device,
                "build_init_query",
                return_value=[init],
            ),
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(self.device, "build_query_fallback", return_value=fallback),
            patch.object(self.device, "build_send") as build_send_mock,
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[
                    None,
                    TimeoutError(),
                    TimeoutError(),
                    None,
                    None,
                ],
            ),
        ):
            await self.device.refresh_status(True)

        assert [call.args[0] for call in build_send_mock.call_args_list] == [
            init,
            primary[0],
            primary[0],
            primary[1],
        ]
        assert self.device._unsupported_protocol == ["PrimaryA"]

    @pytest.mark.asyncio
    async def test_probe_answered_state_resets_each_checked_pass(self) -> None:
        """A later checked pass still retries before blacklisting a query."""
        first_cmd = type("FirstPassQuery", (), {})()
        second_cmd = type("SecondPassQuery", (), {})()
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        queries = [[first_cmd], [second_cmd]]

        with (
            patch.object(self.device, "build_query", side_effect=queries),
            patch.object(self.device, "build_send") as build_send_mock,
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[
                    None,
                    TimeoutError(),
                    TimeoutError(),
                ],
            ),
        ):
            await self.device.refresh_status(True)
            with pytest.raises(NoSupportedProtocol):
                await self.device.refresh_status(True)

        assert [call.args[0] for call in build_send_mock.call_args_list] == [
            first_cmd,
            second_cmd,
            second_cmd,
        ]
        assert self.device._unsupported_protocol == ["SecondPassQuery"]

    @pytest.mark.asyncio
    async def test_late_power_query_timeout_is_retried(self) -> None:
        """A late PowerQuery timeout must not freeze periodic energy sensors.

        The connect pass has already received an earlier status reply when the
        device misses PowerQuery once. The retry must keep PowerQuery out of
        ``_unsupported_protocol`` so subsequent refreshes can send it again.
        """
        first_cmd = type("StateQuery", (), {})()
        power_cmd = type("PowerQuery", (), {})()
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        sent: list[object] = []

        with (
            patch.object(
                self.device,
                "build_query",
                return_value=[first_cmd, power_cmd],
            ),
            patch.object(
                self.device,
                "build_send",
                side_effect=lambda cmd, **_kwargs: sent.append(cmd),
            ),
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[None, TimeoutError(), None],
            ),
        ):
            await self.device.refresh_status(True)

        assert sent == [first_cmd, power_cmd, power_cmd]
        assert self.device._unsupported_protocol == []

    @pytest.mark.asyncio
    async def test_refresh_status_fallback_is_probed_only_once(self) -> None:
        """A fallback that is silent too must still fail the probe.

        Without the once-only guard a device that answers neither family would
        re-probe the fallback forever inside the same checked pass instead of
        letting connection recovery retry.
        """
        primary = [type("PrimaryA", (), {})()]
        fallback = [type("FallbackA", (), {})()]
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(
                self.device,
                "build_query_fallback",
                return_value=fallback,
            ) as fallback_mock,
            patch.object(self.device, "build_send"),
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[TimeoutError()] * 4,
            ),
            pytest.raises(NoSupportedProtocol),
        ):
            await self.device.refresh_status(True)

        fallback_mock.assert_called_once()
        assert self.device._unsupported_protocol == ["PrimaryA", "FallbackA"]

    @pytest.mark.asyncio
    async def test_refresh_status_without_fallback_keeps_previous_behaviour(
        self,
    ) -> None:
        """A device with no alternative family fails on the first total timeout."""
        primary = [type("PrimaryA", (), {})()]
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(self.device, "build_send"),
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[TimeoutError()] * 2,
            ),
            pytest.raises(NoSupportedProtocol),
        ):
            await self.device.refresh_status(True)

        assert self.device._unsupported_protocol == ["PrimaryA"]

    @pytest.mark.asyncio
    async def test_refresh_status_does_not_fallback_after_invalid_probe(self) -> None:
        """A parse or family error must not select an alternative protocol."""
        primary = [type("PrimaryA", (), {})()]
        fallback = [type("FallbackA", (), {})()]
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=primary),
            patch.object(self.device, "build_query_fallback", return_value=fallback),
            patch.object(self.device, "build_send"),
            patch.object(
                self.device,
                "_await_query_reply",
                return_value=None,
            ),
            patch.object(
                self.device,
                "_is_query_response_valid",
                return_value=False,
            ),
            pytest.raises(NoSupportedProtocol),
        ):
            await self.device.refresh_status(True)

        assert self.device._unsupported_protocol == []

    @pytest.mark.asyncio
    async def test_probe_retry_drops_partial_response_from_buffer(self) -> None:
        """A timed-out partial reply must not be glued onto the retry reply.

        The decoder keeps an incomplete frame in _buffer across read() calls. If
        the timed-out first attempt left one behind, appending the complete retry
        reply to it makes decode_8370 lose the frame, and the answered command is
        still blacklisted.
        """
        cmd = type("QueryPartial", (), {})()
        self.device._writer = MagicMock()
        self.device._appliance_query = False
        buffers_seen: list[bytes] = []

        def await_reply() -> None:
            buffers_seen.append(self.device._buffer)
            if len(buffers_seen) == 1:
                # The timed-out attempt delivered only part of the frame.
                self.device._buffer = b"\x83\x70partial"
                raise TimeoutError

        with (
            patch.object(self.device, "build_query", return_value=[cmd]),
            patch.object(self.device, "build_send") as build_send_mock,
            patch.object(self.device, "_await_query_reply", side_effect=await_reply),
        ):
            await self.device.refresh_status(True)  # must not raise

        # The retry (second wait) must start from an empty buffer.
        assert buffers_seen == [b"", b""]
        assert self.device._buffer == b""
        assert self.device._unsupported_protocol == []
        assert build_send_mock.call_count == 2

    @pytest.mark.asyncio
    async def test_probe_timeout_can_be_deferred_by_device_hook(self) -> None:
        """A device hook may defer a probe instead of blacklisting it."""
        cmd = type("DeferredQuery", (), {})()
        self.device._writer = MagicMock()
        with (
            patch.object(
                self.device,
                "_await_query_reply",
                side_effect=[TimeoutError(), TimeoutError()],
            ),
            patch.object(self.device, "build_send"),
            patch.object(self.device, "_should_defer_query", return_value=True),
            patch.object(self.device, "_defer_query") as defer_query,
        ):
            assert await self.device._probe_query_reply(cmd, []) == (0, True)

        defer_query.assert_called_once_with(cmd)
        assert self.device._unsupported_protocol == []

    @pytest.mark.asyncio
    async def test_probe_final_timeout_clears_partial_response(self) -> None:
        """A second timeout cannot leak a partial frame into the next query."""
        cmd = type("QueryPartialTimeout", (), {})()
        self.device._writer = MagicMock()

        def await_reply() -> None:
            self.device._buffer = b"\x83\x70partial"
            raise TimeoutError

        with (
            patch.object(self.device, "_await_query_reply", side_effect=await_reply),
            patch.object(self.device, "build_send"),
        ):
            assert await self.device._probe_query_reply(cmd, []) == (0, True)

        assert self.device._buffer == b""

    def test_close_socket_rearms_appliance_query(self) -> None:
        """close_socket must re-arm the appliance query for the next connection.

        _appliance_query is cleared in pre_process_message and was never set back, so
        a reconnected device skipped protocol detection entirely.
        """
        self.device._writer = None
        self.device._appliance_query = False
        self.device.close_socket()
        assert self.device._appliance_query is True

    @pytest.mark.asyncio
    async def test_refresh_status_without_appliance_or_protocol_check(self) -> None:
        """Test refresh_status can send queries without response validation."""
        cmd = MagicMock()
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=[cmd]),
            patch.object(self.device, "build_send") as build_send_mock,
        ):
            await self.device.refresh_status()

        build_send_mock.assert_called_once_with(cmd, query=True)

    @pytest.mark.asyncio
    async def test_unchecked_refresh_delays_between_queries(self) -> None:
        """Pause between periodic query sends."""
        commands = [type(f"Query{index}", (), {})() for index in range(3)]
        sent: list[object] = []
        self.device._appliance_query = False
        with (
            patch.object(self.device, "build_query", return_value=commands),
            patch.object(
                self.device,
                "build_send",
                side_effect=lambda cmd, query=False: sent.append(cmd),  # noqa: ARG005
            ),
            patch("midealan.device.asyncio.sleep") as sleep_mock,
        ):
            await self.device.refresh_status()

        assert sent == commands
        assert sleep_mock.call_count == 2
        sleep_mock.assert_called_with(0.1)

    @pytest.mark.asyncio
    async def test_checked_refresh_does_not_delay_between_queries(self) -> None:
        """Protocol checking remains reply-driven and is not delay-paced."""
        command = type("Query", (), {})()
        self.device._appliance_query = False
        reader, writer = self._stream_mocks()
        reader.read = AsyncMock(return_value=bytearray([0x0]))
        self.device._reader = reader
        self.device._writer = writer
        with (
            patch.object(self.device, "build_query", return_value=[command]),
            patch.object(self.device, "build_send"),
            patch.object(
                self.device,
                "parse_message",
                return_value=MessageResult.SUCCESS,
            ),
            patch("midealan.device.asyncio.sleep") as sleep_mock,
        ):
            await self.device.refresh_status(check_protocol=True)

        sleep_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_unchecked_refresh_skips_unsupported_query_without_advancing(
        self,
    ) -> None:
        """An unchecked refresh skips an unsupported query and sends the rest.

        With check_protocol=False no reply is awaited inline, so a command in
        _unsupported_protocol takes the SKIP branch and does not trigger a stage
        advance -- the periodic refresh must simply pass over it and still send
        the remaining, supported query.
        """
        supported = type("Supported", (), {})()
        unsupported = type("Unsupported", (), {})()
        self.device._appliance_query = False
        self.device._unsupported_protocol = ["Unsupported"]
        with (
            patch.object(
                self.device,
                "build_query",
                return_value=[unsupported, supported],
            ),
            patch.object(self.device, "build_send") as build_send_mock,
            patch("midealan.device.asyncio.sleep") as sleep_mock,
        ):
            await self.device.refresh_status()

        # Only the supported query is sent; the unsupported one is skipped.
        build_send_mock.assert_called_once_with(supported, query=True)
        sleep_mock.assert_not_called()

    def test_parse_message(self) -> None:
        """Test parse message."""
        with (
            patch.object(self.device._security, "decode_8370", return_value=([], b"")),
            patch.object(
                self.device._security,
                "aes_decrypt",
                return_value=bytearray([0x1] * 16),
            ),
            patch.object(
                self.device,
                "fetch_v2_message",
                side_effect=[
                    ([b"ERROR"], b""),
                    (
                        [
                            bytearray([0x0, 0x0, 0x01, 0x10, 0x0, 0x0]),
                            bytearray([0x0] * 4 + [0x8, 0x1] + [0x1] * 56),
                            bytearray([0x0] * 4 + [0x8, 0x1] + [0x1] * 56),
                            bytearray([0x0] * 4 + [0x8, 0x1] + [0x1] * 56),
                            bytearray([0x0] * 4 + [0x2, 0x1] + [0x1] * 56),
                            bytearray([0x1] * 50),
                        ],
                        b"",
                    ),
                ],
            ),
        ):
            assert self.device.parse_message(bytes([])) == MessageResult.PADDING
            self.device._device_protocol_version = ProtocolVersion.V2
            assert self.device.parse_message(bytes([])) == MessageResult.ERROR
            with patch.object(
                self.device,
                "process_message",
                side_effect=[{"power": True}, {}, NotImplementedError()],
            ):
                assert self.device.parse_message(bytes([])) == MessageResult.SUCCESS

    def test_parse_message_without_appliance_preprocess(self) -> None:
        """Test parse_message processes payload when appliance query is disabled."""
        message = bytearray([0x0] * 72)
        message[4] = 72
        self.device._appliance_query = False
        with (
            patch.object(
                self.device,
                "fetch_v2_message",
                return_value=([message], b""),
            ),
            patch.object(
                self.device._security,
                "aes_decrypt",
                return_value=bytearray([0x1] * 16),
            ),
            patch.object(
                self.device,
                "process_message",
                return_value={"power": True},
            ) as process_message_mock,
        ):
            self.device._device_protocol_version = ProtocolVersion.V2
            assert self.device.parse_message(bytes([])) == MessageResult.SUCCESS

        process_message_mock.assert_called_once()

    def test_pre_process_message(self) -> None:
        """Test pre process message."""
        assert self.device.pre_process_message(bytearray([0x0] * 10)) is True
        assert (
            self.device.pre_process_message(
                bytearray([0x0] * 9 + [MessageType.query_appliance] + [0x1] * 10),
            )
            is False
        )
        assert self.device._appliance_query is False

    def test_process_message(self) -> None:
        """Test process message."""
        with pytest.raises(NotImplementedError):
            self.device.process_message(bytes([]))

    def test_send_command(self) -> None:
        """Test send command."""
        with patch.object(self.device, "build_send", side_effect=[None, OSError()]):
            self.device.send_command(MessageType.query, bytearray([0x1] * 10))
            self.device.send_command(MessageType.query, bytearray([0x1] * 10))

    @pytest.mark.parametrize("protocol", list(ProtocolVersion))
    def test_classic_framing_without_sk101(self, protocol: ProtocolVersion) -> None:
        """Plain V1 uses V2 framing. V2 and V3 ignore stale V1 sessions."""
        self.device._device_protocol_version = protocol
        if protocol != ProtocolVersion.V1:
            self.device._legacy_session = _LEGACY_SESSION
        with (
            patch.object(self.device, "send_message") as send,
            patch.object(self.device, "_parse_legacy_message") as legacy,
            patch.object(
                self.device._security,
                "decode_8370",
                return_value=([], b""),
            ) as v3,
            patch.object(self.device, "fetch_v2_message", return_value=([], b"")) as v2,
        ):
            self.device.send_heartbeat()
            assert self.device.parse_message(b"partial") == MessageResult.PADDING
        send.assert_called_once()
        legacy.assert_not_called()
        assert v2.called == (protocol != ProtocolVersion.V3)
        assert v3.called == (protocol == ProtocolVersion.V3)

    def test_send_heartbeat(self) -> None:
        """Test send heartbeat."""
        with patch.object(self.device, "send_message"):
            self.device.send_heartbeat()

    def test_register_update(self) -> None:
        """Test register update."""
        upd = MagicMock()
        assert len(self.device._updates) == 0
        self.device.register_update(upd)
        assert len(self.device._updates) == 1
        self.device.update_all({"status": True})
        upd.assert_called()

    def test_unregister_update(self) -> None:
        """Test unregister update."""
        upd = MagicMock()
        other_upd = MagicMock()

        # Unregistering a callback that was never registered is a no-op
        self.device.unregister_update(upd)
        assert len(self.device._updates) == 0

        # Register two callbacks, then unregister one
        self.device.register_update(upd)
        self.device.register_update(other_upd)
        assert len(self.device._updates) == 2

        self.device.unregister_update(upd)
        assert len(self.device._updates) == 1
        assert upd not in self.device._updates
        assert other_upd in self.device._updates

        # Remaining callback is still called on update_all
        self.device.update_all({"status": True})
        upd.assert_not_called()
        other_upd.assert_called_once_with({"status": True})

        # Unregister the last callback
        self.device.unregister_update(other_upd)
        assert len(self.device._updates) == 0

    @pytest.mark.asyncio
    async def test_open(self) -> None:
        """Test open."""
        with (
            patch.object(self.device, "connect", return_value=False),
            patch.object(self.device, "_supervise"),
        ):
            await self.device.open()
            assert self.device._is_run is True
            # Let the supervise task created by open() start and finish so it is
            # not left pending when the event loop closes.
            await asyncio.sleep(0)
        await self.device.close()

    @pytest.mark.asyncio
    async def test_open_noop_when_already_running(self) -> None:
        """Test open does nothing when the service task is already running."""
        self.device._is_run = True
        with patch.object(self.device, "_supervise") as supervise_mock:
            await self.device.open()
        supervise_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_close(self) -> None:
        """Test close."""
        writer = MagicMock()
        self.device._writer = writer
        self.device._is_run = True
        await self.device.close()
        assert self.device._is_run is False
        writer.close.assert_called()

    @pytest.mark.asyncio
    async def test_close_noop_when_not_running(self) -> None:
        """Test close does nothing when the service is already stopped."""
        self.device._is_run = False
        with patch.object(self.device, "close_socket") as close_socket_mock:
            await self.device.close()
        close_socket_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_releases_stream_when_task_fails(self) -> None:
        """A supervisor task that errors on cancel still releases the stream.

        The task handle and the socket must be cleared in the finally block
        even when awaiting the cancelled task surfaces a non-CancelledError,
        otherwise a later close() would early-return and leak the connection.
        """

        async def failing_supervise() -> None:
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError as exc:
                # Re-raise as a different error so close()'s CancelledError
                # suppression does not swallow it; the finally must still run.
                raise RuntimeError("supervisor crashed") from exc

        self.device._is_run = True
        # Assign the task through a typed local so the attribute keeps its
        # ``| None`` union (the later ``is None`` check must stay reachable).
        task: asyncio.Task[None] | None = asyncio.get_running_loop().create_task(
            failing_supervise(),
        )
        self.device._task = task
        await asyncio.sleep(0)

        with (
            patch.object(
                self.device,
                "close_socket",
                wraps=self.device.close_socket,
            ) as close_socket_mock,
            pytest.raises(RuntimeError, match="supervisor crashed"),
        ):
            await self.device.close()

        assert self.device._is_run is False
        assert self.device._task is None
        # The finally block ran despite the task error: the stream was released.
        close_socket_mock.assert_called_once_with()

    @pytest.mark.asyncio
    async def test_queue_refresh_without_loop_is_noop(self) -> None:
        """A refresh queued before the loop is captured schedules nothing."""
        self.device._loop = None
        with patch.object(
            self.device,
            "refresh_status",
            new_callable=AsyncMock,
        ) as refresh_mock:
            self.device.queue_refresh()
            await asyncio.sleep(0)
        assert self.device._refresh_task is None
        refresh_mock.assert_not_called()

    def test_queue_refresh_marshals_from_an_executor_thread(self) -> None:
        """An off-loop recovery refresh is handed to the owning loop."""
        loop = MagicMock()
        self.device._loop = loop
        self.device._is_run = True

        with patch.object(self.device, "_queue_refresh_on_loop") as queue_on_loop:
            self.device.queue_refresh()

        loop.call_soon_threadsafe.assert_called_once_with(queue_on_loop, loop)
        queue_on_loop.assert_not_called()

    @pytest.mark.asyncio
    async def test_queue_refresh_runs_after_real_executor_dispatch(self) -> None:
        """A real worker thread safely creates the task on the owner loop."""
        self.device._loop = asyncio.get_running_loop()
        self.device._is_run = True
        with patch.object(
            self.device,
            "refresh_status",
            new_callable=AsyncMock,
        ) as refresh_mock:
            await asyncio.to_thread(self.device.queue_refresh)
            await asyncio.sleep(0)
            task = self.device._refresh_task
            assert task is not None
            await task
        refresh_mock.assert_awaited_once_with()

    def test_queue_refresh_ignores_closed_loop(self) -> None:
        """Shutdown may close the owner loop before thread-safe dispatch."""
        loop = MagicMock()
        loop.call_soon_threadsafe.side_effect = RuntimeError("closed")
        self.device._loop = loop
        self.device._is_run = True

        self.device.queue_refresh()

        assert self.device._refresh_task is None

    def test_queue_refresh_callback_ignores_replaced_loop(self) -> None:
        """A callback queued for an old lifecycle cannot create a new task."""
        old_loop = MagicMock()
        new_loop = MagicMock()
        self.device._loop = old_loop
        self.device._is_run = True
        self.device.queue_refresh()
        callback, expected_loop = old_loop.call_soon_threadsafe.call_args.args
        self.device._loop = new_loop

        callback(expected_loop)

        old_loop.create_task.assert_not_called()
        new_loop.create_task.assert_not_called()

    @pytest.mark.asyncio
    async def test_queue_refresh_skips_when_stopped(self) -> None:
        """A refresh queued after close() cleared _is_run schedules nothing."""
        # The loop is captured, but the service was stopped: the _is_run gate
        # must suppress the task so it cannot resend on a dropped connection.
        self.device._loop = asyncio.get_running_loop()
        self.device._is_run = False
        with patch.object(
            self.device,
            "refresh_status",
            new_callable=AsyncMock,
        ) as refresh_mock:
            self.device.queue_refresh()
            await asyncio.sleep(0)
        assert self.device._refresh_task is None
        refresh_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_queue_refresh_skips_when_one_already_pending(self) -> None:
        """A second queued refresh does not stack onto an in-flight one."""
        self.device._loop = asyncio.get_running_loop()
        self.device._is_run = True
        pending = asyncio.get_running_loop().create_task(asyncio.sleep(10))
        self.device._refresh_task = pending
        try:
            self.device.queue_refresh()
            # The in-flight task is left untouched; no replacement is scheduled.
            assert self.device._refresh_task is pending
        finally:
            await self.device._cancel_refresh()

    @pytest.mark.asyncio
    async def test_queue_refresh_schedules_refresh(self) -> None:
        """A queued refresh runs refresh_status on the device loop."""
        self.device._loop = asyncio.get_running_loop()
        self.device._is_run = True
        # The freshly built device has no pending refresh task.
        with patch.object(
            self.device,
            "refresh_status",
            new_callable=AsyncMock,
        ) as refresh_mock:
            self.device.queue_refresh()
            task = self.device._refresh_task
            assert task is not None
            await task
        refresh_mock.assert_awaited_once_with()

    @pytest.mark.asyncio
    async def test_queued_refresh_swallows_transport_error(self) -> None:
        """A transport failure in a queued refresh is logged, not raised."""
        with patch.object(
            self.device,
            "refresh_status",
            new_callable=AsyncMock,
            side_effect=SocketException,
        ):
            await self.device._queued_refresh()

    @pytest.mark.asyncio
    async def test_cancel_refresh_cancels_pending_task(self) -> None:
        """Cancelling a queued refresh stops the task and clears the handle."""
        pending = asyncio.get_running_loop().create_task(asyncio.sleep(10))
        self.device._refresh_task = pending
        await self.device._cancel_refresh()
        assert pending.cancelled()
        assert self.device._refresh_task is None

    @pytest.mark.asyncio
    async def test_cancel_refresh_without_task_is_noop(self) -> None:
        """Cancelling with no queued refresh does nothing."""
        self.device._refresh_task = None
        await self.device._cancel_refresh()
        assert self.device._refresh_task is None

    def test_close_socket_close_oserror(self) -> None:
        """Test close_socket swallows OSError raised by writer.close()."""
        writer = MagicMock()
        writer.close.side_effect = OSError("already closed")
        self.device._writer = writer
        self.device.close_socket()
        writer.close.assert_called_once()
        assert self.device._writer is None

    def test_close_socket_without_socket_clears_connection_state(self) -> None:
        """Test close_socket clears connection state when no socket exists."""
        self.device._writer = None
        self.device._buffer = b"stale"
        self.device._unsupported_protocol = ["old"]
        self.device._security._tcp_key = bytes(32)
        self.device._security._request_count = 9
        self.device._security._response_count = 8
        self.device.close_socket()
        assert self.device._buffer == b""
        assert self.device._unsupported_protocol == []
        tcp_key: object = self.device._security._tcp_key
        assert tcp_key is None
        assert self.device._security._request_count == 0
        assert self.device._security._response_count == -1

    def test_close_socket_detaches_stream_before_reset_hook(self) -> None:
        """A reset hook cannot queue new work on the connection being closed."""
        reader, writer = self._stream_mocks()
        loop = MagicMock()
        self.device._reader = reader
        self.device._writer = writer
        self.device._stream_loop = loop
        self.device._tls_codec = MagicMock()
        observed: list[tuple[object, object, object, object]] = []

        def observe_reset() -> None:
            observed.append(
                (
                    self.device._reader,
                    self.device._writer,
                    self.device._stream_loop,
                    self.device._tls_codec,
                ),
            )
            with pytest.raises(SocketException):
                self.device.send_message_v2(b"late-command")

        with patch.object(self.device, "reset_init_query", side_effect=observe_reset):
            self.device.close_socket()

        assert observed == [(None, None, None, None)]
        loop.call_soon_threadsafe.assert_not_called()
        writer.close.assert_called_once_with()

    @pytest.mark.parametrize("close_error", [None, OSError()])
    def test_close_socket_publishes_unavailable_before_reconnect(
        self,
        close_error: Exception | None,
    ) -> None:
        """Closing the active socket publishes its loss even if close raises."""
        writer: Any = MagicMock()
        writer.close.side_effect = close_error
        update = MagicMock()
        self.device._writer = writer
        self.device._is_run = True
        self.device._available = True
        self.device.register_update(update)

        self.device.close_socket()

        assert self.device._writer is None
        assert self.device.available is False
        update.assert_called_once_with({"available": False})
        self.device.set_available(True)
        assert update.call_args_list == [
            call({"available": False}),
            call({"available": True}),
        ]

    def test_close_socket_already_unavailable_does_not_republish(self) -> None:
        """Closing the socket on an already-unavailable device stays quiet."""
        writer: Any = MagicMock()
        update = MagicMock()
        self.device._writer = writer
        self.device._is_run = True
        self.device._available = False
        self.device.register_update(update)

        self.device.close_socket()

        assert self.device._writer is None
        assert self.device.available is False
        update.assert_not_called()

    @pytest.mark.asyncio
    async def test_close_socket_stopped_device_does_not_publish_unavailable(
        self,
    ) -> None:
        """An explicit service shutdown does not publish a connection loss."""
        writer: Any = MagicMock()
        self.device._writer = writer
        self.device._is_run = True
        # The device was available: close() clears _is_run first, so the
        # unavailable publish is suppressed by the _is_run guard, not merely
        # because the device was already unavailable.
        self.device._available = True
        update = MagicMock()
        self.device.register_update(update)

        await self.device.close()

        assert self.device._writer is None
        update.assert_not_called()

    def test_set_ip(self) -> None:
        """Test set ip."""
        writer = MagicMock()
        self.device._writer = writer
        assert self.device._ip_address == "192.168.1.100"
        self.device.set_ip_address("10.0.0.1")
        writer.close.assert_called()
        assert self.device._ip_address == "10.0.0.1"

    def test_set_ip_noop_when_unchanged(self) -> None:
        """Test set_ip_address does not close the socket when IP is unchanged."""
        with patch.object(self.device, "close_socket") as close_socket_mock:
            self.device.set_ip_address("192.168.1.100")
        close_socket_mock.assert_not_called()

    def test_set_mac(self) -> None:
        """Test set mac."""
        assert self.device.mac == "1234567890ab"
        self.device.set_mac("9234567890ab")
        assert self.device.mac == "9234567890ab"

    def test_enable_device(self) -> None:
        """Test deprecated enable_device delegates to set_available."""
        with pytest.warns(DeprecationWarning, match="enable_device"):
            self.device.enable_device(True)
        assert self.device.available is True
        with pytest.warns(DeprecationWarning, match="enable_device"):
            self.device.enable_device(False)
        assert self.device.available is False

    def test_should_run(self) -> None:
        """Test _should_run reflects _is_run."""
        self.device._is_run = True
        assert self.device._should_run() is True
        self.device._is_run = False
        assert self.device._should_run() is False

    def test_set_refresh_interval(self) -> None:
        """Test set_refresh_interval."""
        self.device.set_refresh_interval(60)
        assert self.device._refresh_interval == 60

    @pytest.mark.asyncio
    async def test_check_refresh(self) -> None:
        """Test _check_refresh triggers refresh_status once the interval elapses."""
        self.device._refresh_interval = 30
        self.device._previous_refresh = 0.0
        with patch.object(
            self.device,
            "refresh_status",
            new_callable=AsyncMock,
        ) as refresh_mock:
            # Not enough time elapsed yet: no refresh.
            await self.device._check_refresh(10.0)
            refresh_mock.assert_not_awaited()
            assert self.device._previous_refresh == 0.0

            # Interval elapsed: refresh triggered and previous_refresh updated.
            await self.device._check_refresh(30.0)
            refresh_mock.assert_awaited_once_with()
            assert self.device._previous_refresh == 30.0

    def test_check_heartbeat(self) -> None:
        """Test _check_heartbeat triggers send_heartbeat once the interval elapses."""
        self.device._heartbeat_interval = 10
        self.device._previous_heartbeat = 0.0
        with patch.object(self.device, "send_heartbeat") as heartbeat_mock:
            self.device._check_heartbeat(5.0)
            heartbeat_mock.assert_not_called()
            assert self.device._previous_heartbeat == 0.0

            self.device._check_heartbeat(10.0)
            heartbeat_mock.assert_called_once()
            assert self.device._previous_heartbeat == 10.0

    @pytest.mark.asyncio
    async def test_connect_loop(self) -> None:
        """Test _connect_loop retries with backoff and stops when told to."""
        self.device._is_run = True
        self.device._writer = None
        sleep_calls: list[float] = []

        async def fake_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            # Simulate close() happening concurrently during the backoff sleep.
            self.device._is_run = False

        with (
            patch.object(self.device, "connect", return_value=False),
            patch("midealan.device.asyncio.sleep", side_effect=fake_sleep),
        ):
            await self.device._connect_loop()

        assert sleep_calls == [1]
        assert self.device._writer is None

    @pytest.mark.asyncio
    async def test_connect_loop_does_not_close_socket_replaced_during_failed_connect(
        self,
    ) -> None:
        """Test _connect_loop failure handling keeps a concurrently replaced socket."""
        new_writer: Any = MagicMock()
        self.device._is_run = True
        self.device._writer = None
        self.device._buffer = b"active"
        self.device._unsupported_protocol = ["new"]

        async def failed_connect(**_kwargs: object) -> bool:
            self.device._writer = new_writer
            return False

        with (
            patch.object(self.device, "connect", side_effect=failed_connect),
            patch("midealan.device.asyncio.sleep"),
        ):
            await self.device._connect_loop()

        new_writer.close.assert_not_called()
        assert self.device._writer is new_writer
        assert self.device._buffer == b"active"
        assert self.device._unsupported_protocol == ["new"]

    @pytest.mark.asyncio
    async def test_connect_loop_skips_connect_after_stop_request(self) -> None:
        """Test _connect_loop skips connect if _should_run turns false."""
        self.device._is_run = True
        self.device._writer = None

        def stop_before_connect() -> bool:
            self.device._is_run = False
            return False

        with (
            patch.object(self.device, "_should_run", side_effect=stop_before_connect),
            patch.object(self.device, "connect") as connect_mock,
        ):
            await self.device._connect_loop()

        connect_mock.assert_not_called()

    @pytest.mark.asyncio
    async def test_connect_loop_sleep_backoff_can_finish_without_stop(self) -> None:
        """Test _connect_loop can finish the retry sleep without early stop."""
        self.device._is_run = True
        self.device._writer = None
        sleep_calls: list[float] = []

        async def finish_sleep(seconds: float) -> None:
            sleep_calls.append(seconds)
            if len(sleep_calls) == 5:
                self.device._writer = MagicMock()

        with (
            patch.object(self.device, "connect", return_value=False),
            patch("midealan.device.asyncio.sleep", side_effect=finish_sleep),
        ):
            await self.device._connect_loop()

        assert sleep_calls == [1, 1, 1, 1, 1]

    @pytest.mark.parametrize(
        ("dial_failures", "probe_failures", "expected"),
        [
            (0, 0, []),
            (9, 0, [5, 10, 20, 40, 80, 160, 320, 600, 600]),
            (0, 6, [5, 10, 20, 40, 60, 60]),
            (5, 1, [5, 10, 20, 40, 80, 60]),
        ],
    )
    @pytest.mark.asyncio
    async def test_connect_loop_caps_reconnect_backoff(
        self,
        caplog: pytest.LogCaptureFixture,
        dial_failures: int,
        probe_failures: int,
        expected: list[int],
    ) -> None:
        """Back off offline devices but retry reachable appliances promptly."""
        self.device._is_run = True
        self.device._writer = None
        delays: list[int] = []
        elapsed = 0

        async def tick(seconds: int) -> None:
            nonlocal elapsed
            elapsed += seconds

        async def dial(*_args: object) -> tuple[Any, Any]:
            nonlocal elapsed
            delays.append(elapsed)
            elapsed = 0
            if len(delays) <= dial_failures:
                raise TimeoutError
            return self._stream_mocks()

        with (
            caplog.at_level(logging.DEBUG, logger="midealan.device"),
            patch("asyncio.open_connection", side_effect=dial),
            patch.object(self.device, "authenticate"),
            patch.object(
                self.device,
                "refresh_status",
                side_effect=[TimeoutError] * probe_failures + [None],
            ),
            patch("midealan.device.asyncio.sleep", new=tick),
        ):
            await self.device._connect_loop()

        assert delays == [0, *expected]
        retries = [
            record.levelno
            for record in caplog.records
            if "Unable to connect" in record.message
        ]
        assert retries == [
            logging.DEBUG if index else logging.WARNING
            for index in range(len(expected))
        ]
        restored = [
            record.levelno
            for record in caplog.records
            if "Connection restored" in record.message
        ]
        assert restored == ([logging.INFO] if expected else [])

    @pytest.mark.asyncio
    async def test_run_breaks_when_stopped_during_connect_loop(self) -> None:
        """Test supervise exits immediately if closed while _connect_loop runs."""
        self.device._is_run = True

        async def stop() -> None:
            self.device._is_run = False

        with patch.object(self.device, "_connect_loop", side_effect=stop):
            await self.device._supervise()
        assert self.device._is_run is False

    @pytest.mark.asyncio
    async def test_run_socket_none_raises_socket_exception(self) -> None:
        """Test supervise treats a None socket mid-loop as a SocketException."""
        self.device._is_run = True
        self.device._reader = None

        def stop() -> None:
            self.device._is_run = False

        with (
            patch.object(self.device, "_connect_loop"),
            patch.object(
                self.device,
                "close_socket",
                side_effect=stop,
            ) as close_mock,
        ):
            await self.device._supervise()
        close_mock.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_message_loop_branches(self) -> None:
        """Test supervise's read/parse result handling and every exception branch."""
        self.device._is_run = True
        reader, writer = self._stream_mocks()
        self.device._reader = reader
        self.device._writer = writer

        connect_loop_calls = {"n": 0}

        async def fake_connect_loop() -> None:
            connect_loop_calls["n"] += 1
            if connect_loop_calls["n"] > 6:
                self.device._is_run = False

        # NoSupportedProtocol now closes the socket and breaks rather than continuing
        # on the same one, so it gets its own pass at the end -- if it stayed mid-pass
        # it would end that pass early and the SUCCESS/heartbeat-timeout script below
        # would never run.
        check_refresh_side_effect = (
            [None, None, None, None]  # passes 1-4: no refresh due
            + [None]  # pass 5, iter a: refresh ok, then SUCCESS read
            + [None] * RESPONSE_TIMEOUT  # pass 5, iters b..: timeouts
            + [NoSupportedProtocol()]  # pass 6: close_socket + break
        )
        read_side_effect = [
            b"",  # pass 1: empty -> ConnectionResetError
            b"\x01",  # pass 2: parsed as ERROR
            OSError("boom"),  # pass 3
            ValueError("boom"),  # pass 4
            b"\x01",  # pass 5, iter a: parsed as SUCCESS
            *([TimeoutError()] * RESPONSE_TIMEOUT),  # pass 5: hits the threshold
        ]
        reader.read = AsyncMock(side_effect=read_side_effect)
        parse_message_side_effect = [MessageResult.ERROR, MessageResult.SUCCESS]

        with (
            patch.object(self.device, "_connect_loop", side_effect=fake_connect_loop),
            patch.object(self.device, "close_socket"),
            patch.object(
                self.device,
                "_check_refresh",
                side_effect=check_refresh_side_effect,
            ),
            patch.object(self.device, "_check_heartbeat"),
            patch.object(
                self.device,
                "parse_message",
                side_effect=parse_message_side_effect,
            ),
        ):
            await self.device._supervise()

        assert connect_loop_calls["n"] == 7
        assert self.device._is_run is False

    def test_set_attribute(self) -> None:
        """Test set_attribute raises NotImplementedError."""
        with pytest.raises(NotImplementedError):
            self.device.set_attribute("power", True)

    @staticmethod
    def _make_device(
        serial_number: str | None,
        sn8: str | None = None,
        manufacturer_code: str | None = None,
        cloud_name: str | None = None,
        protocol_code: int | str | None = None,
    ) -> MideaDevice:
        return MideaDevice(
            name="Test Device",
            device_id=1,
            device_type=DeviceType.AC,
            ip_address="192.168.1.100",
            port=6444,
            token=DEFAULT_KEYS[99]["token"],
            key=DEFAULT_KEYS[99]["key"],
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            attributes={},
            mac="1234567890ab",
            serial_number=serial_number,
            sn8=sn8,
            manufacturer_code=manufacturer_code,
            cloud_name=cloud_name,
            protocol_code=protocol_code,
        )

    def test_serial_number_normalization(self) -> None:
        """Test serial_number normalization in __init__."""
        assert self._make_device("another_serial").serial_number == "another_serial"
        # Empty, NUL-padded or None serials normalize to None (mirrors mac).
        assert self._make_device("").serial_number is None
        assert self._make_device("\x00" * 32).serial_number is None
        assert self._make_device(None).serial_number is None
        assert self._make_device("ABC123\x00\x00").serial_number == "ABC123"

    def test_sn8_normalization(self) -> None:
        """Test sn8 normalization in __init__."""
        assert self._make_device(None, sn8="9d52c159").sn8 == "9d52c159"
        assert self._make_device(None, sn8="9d52c159\x00").sn8 == "9d52c159"
        # Empty, NUL-padded, None or the "00000000" placeholder normalize to None.
        assert self._make_device(None, sn8="").sn8 is None
        assert self._make_device(None, sn8="\x00" * 8).sn8 is None
        assert self._make_device(None, sn8="00000000").sn8 is None
        assert self._make_device(None, sn8=None).sn8 is None

    def test_manufacturer_code_normalization(self) -> None:
        """Test manufacturer_code normalization in __init__."""
        assert self._make_device(None, manufacturer_code="1234").manufacturer_code == (
            "1234"
        )
        # Empty, NUL-padded, None or the "0000" placeholder normalize to None.
        assert self._make_device(None, manufacturer_code="").manufacturer_code is None
        assert self._make_device(None, manufacturer_code="0000").manufacturer_code is (
            None
        )
        assert self._make_device(None, manufacturer_code=None).manufacturer_code is None

    def test_cloud_name_normalization(self) -> None:
        """Test cloud_name normalization in __init__."""
        assert self._make_device(None, cloud_name="MSmartHome").cloud_name == (
            "MSmartHome"
        )
        assert self._make_device(None, cloud_name="  MSmartHome  ").cloud_name == (
            "MSmartHome"
        )
        # Empty or None cloud names normalize to None.
        assert self._make_device(None, cloud_name="").cloud_name is None
        assert self._make_device(None, cloud_name=None).cloud_name is None

    def test_protocol_code_normalization(self) -> None:
        """Normalize discovered and persisted Lua revision identifiers."""
        assert self._make_device(None, protocol_code=16).protocol_code == 16
        assert self._make_device(None, protocol_code="21").protocol_code == 21
        assert self._make_device(None, protocol_code="invalid").protocol_code is None
        assert self._make_device(None, protocol_code=None).protocol_code is None


class _FakeTLSStream:
    """A StreamReader/StreamWriter stand-in that answers the 0x75 handshake.

    One object plays both halves of the ``asyncio.open_connection`` pair: the
    first ``write`` (the hello) queues the module cert reply and the second
    (the finished frame) queues the CCM-protected finish reply, so a real
    :meth:`MideaDevice.authenticate_tls` runs end to end over it.
    """

    def __init__(self, device: _SimulatedDevice) -> None:
        """Wire the fake stream to a simulated udp_version>=4 device."""
        self._device = device
        self._buf = bytearray()
        self._write_count = 0
        self.sent: list[bytes] = []

    def write(self, data: bytes) -> None:
        """Record the frame and queue the matching handshake reply."""
        self.sent.append(bytes(data))
        self._write_count += 1
        if self._write_count == 1:
            self._buf += self._device.respond_hello(bytes(data))
        elif self._write_count == 2:
            self._buf += self._device.respond_finish()

    async def drain(self) -> None:
        """Flush the write buffer (no-op for the fake)."""

    async def read(self, size: int) -> bytes:
        """Return up to ``size`` queued reply bytes."""
        chunk = bytes(self._buf[:size])
        self._buf = self._buf[size:]
        return chunk

    def close(self) -> None:
        """Ignore the close request (no-op for the fake)."""


class TestMideaDeviceTLS:
    """udp_version>=4 "TLS" transport: handshake, framing and dispatch."""

    @staticmethod
    def _tls_device(bundle: CertBundle) -> _TLSTestDevice:
        """Build a TLS-enabled device carrying a provisioned cert bundle."""
        device = _TLSTestDevice(
            name="TLS Device",
            device_id=_DEVICE_ID,
            device_type=DeviceType.AC,
            ip_address="192.168.1.100",
            port=6444,
            token=DEFAULT_KEYS[99]["token"],
            key=DEFAULT_KEYS[99]["key"],
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            attributes={},
            mac="1234567890ab",
        )
        # Provision the bundle through the same call device_selector uses.
        device.apply_cert_bundle(bundle)
        return device

    def _install_codec(
        self,
        device: _TLSTestDevice,
        bundle: CertBundle,
    ) -> MSDatagram:
        """Install a session codec on ``device`` and return a matching peer."""
        session_key = get_random_bytes(16)
        device._tls_codec = MSDatagram(
            _DEVICE_ID,
            ap_private_key=bundle.ap_private_key,
            session_key=session_key,
        )
        return MSDatagram(
            _DEVICE_ID,
            ap_private_key=bundle.ap_private_key,
            session_key=session_key,
        )

    def test_init_enables_tls_with_bundle(self) -> None:
        """A supplied cert bundle flips the device into TLS mode."""
        device = self._tls_device(_make_bundle())
        assert device._tls_enabled is True
        assert device._tls_codec is None

    @pytest.mark.asyncio
    async def test_authenticate_tls_success(self) -> None:
        """A full 0x75 handshake installs a codec with the shared session key."""
        bundle = _make_bundle()
        sim = _SimulatedDevice(bundle, _DEVICE_ID)
        stream = _FakeTLSStream(sim)
        device = self._tls_device(bundle)
        # One fake object plays both halves of the stream pair.
        device._reader = stream  # type: ignore[assignment]
        device._writer = stream  # type: ignore[assignment]

        await device.authenticate_tls()

        assert device._tls_codec is not None
        assert device._tls_codec._session_key == sim._session_key
        # Two frames were sent: the hello and the finished frame.
        assert len(stream.sent) == 2

    @pytest.mark.asyncio
    async def test_authenticate_tls_rejects_codec_after_stream_close(self) -> None:
        """A codec negotiated for a detached stream is never published."""
        bundle = _make_bundle()
        sim = _SimulatedDevice(bundle, _DEVICE_ID)
        stream = _FakeTLSStream(sim)
        device = self._tls_device(bundle)
        device._reader = stream  # type: ignore[assignment]
        device._writer = stream  # type: ignore[assignment]

        def close_before_publish(*_args: object, **_kwargs: object) -> MagicMock:
            device.close_socket()
            return MagicMock()

        with (
            patch("midealan.device.MSDatagram", side_effect=close_before_publish),
            pytest.raises(SocketException),
        ):
            await device.authenticate_tls()

        assert device._tls_codec is None
        assert device._writer is None

    @pytest.mark.asyncio
    async def test_authenticate_tls_no_socket(self) -> None:
        """Without a socket the handshake refuses to start."""
        device = self._tls_device(_make_bundle())
        device._writer = None
        with pytest.raises(SocketException):
            await device.authenticate_tls()

    @pytest.mark.asyncio
    async def test_authenticate_tls_no_bundle(self) -> None:
        """A missing cert bundle aborts even when a socket is present."""
        device = self._tls_device(_make_bundle())
        device._writer = MagicMock()
        device._cert_bundle = None
        with pytest.raises(SocketException):
            await device.authenticate_tls()

    @pytest.mark.asyncio
    async def test_authenticate_tls_handshake_failure_raises_auth(self) -> None:
        """A malformed cert response surfaces as AuthException."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        # Reply with a well-framed but wrong-type datagram so the session's
        # process_cert_response raises a MideaLanError that becomes AuthException.
        codec = MSDatagram(_DEVICE_ID, ap_private_key=bundle.ap_private_key)
        bad = codec.encode(
            bytes([1, 0, 0]),
            MSG_TYPE_DATA_TRANSMIT,
            encrypt_type=0,
        )
        reader = MagicMock()
        reader.read = AsyncMock(side_effect=[bad])
        writer = MagicMock()
        writer.drain = AsyncMock()
        device._reader = reader
        device._writer = writer
        with pytest.raises(AuthException):
            await device.authenticate_tls()

    @pytest.mark.asyncio
    async def test_recv_tls_frame_no_socket(self) -> None:
        """Reading a frame without a socket raises SocketException."""
        device = self._tls_device(_make_bundle())
        device._reader = None
        with pytest.raises(SocketException):
            await device._recv_tls_frame()

    @pytest.mark.asyncio
    async def test_recv_tls_frame_bad_magic(self) -> None:
        """A buffered non-5a5a frame of full length is rejected."""
        device = self._tls_device(_make_bundle())
        device._reader = MagicMock()
        device._buffer = b"\x00" * 80
        with pytest.raises(MessageWrongFormat):
            await device._recv_tls_frame()

    @pytest.mark.asyncio
    async def test_recv_tls_frame_closed_peer(self) -> None:
        """An empty read (peer closed) raises SocketException."""
        device = self._tls_device(_make_bundle())
        reader = MagicMock()
        reader.read = AsyncMock(return_value=b"")
        device._reader = reader
        with pytest.raises(SocketException):
            await device._recv_tls_frame()

    @pytest.mark.asyncio
    async def test_recv_tls_frame_partial_then_full(self) -> None:
        """A frame split across two reads is reassembled and returned."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        frame = peer.encode(b"\x01\x02\x03\x04", MSG_TYPE_DATA_TRANSMIT)
        reader = MagicMock()
        # First chunk is >=56 bytes but shorter than the whole frame.
        reader.read = AsyncMock(side_effect=[frame[:60], frame[60:]])
        device._reader = reader
        assert await device._recv_tls_frame() == frame

    @pytest.mark.asyncio
    async def test_recv_tls_frame_length_below_minimum(self) -> None:
        """A 5a5a header declaring a sub-minimum length is rejected."""
        device = self._tls_device(_make_bundle())
        device._reader = MagicMock()
        # Full-length buffer, valid magic, but declared length 0 (< minimum).
        buffer = bytearray(80)
        buffer[0:2] = FRAME_MAGIC
        device._buffer = bytes(buffer)
        with pytest.raises(MessageWrongFormat):
            await device._recv_tls_frame()

    def test_send_message_tls_no_codec(self) -> None:
        """Sending before the handshake completes raises SocketException."""
        device = self._tls_device(_make_bundle())
        device._tls_codec = None
        with pytest.raises(SocketException):
            device.send_message_tls(b"\xaa\x1e\xac\x00")

    def test_send_message_tls_no_writer(self) -> None:
        """Codec present but stream not yet open raises SocketException."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        # leave _writer and _stream_loop at None (default)
        with pytest.raises(SocketException):
            device.send_message_tls(b"\xaa\x1e\xac\x00")

    @pytest.mark.asyncio
    async def test_send_message_tls_success(self) -> None:
        """A plaintext frame is wrapped as a 5a5a CCM datagram and sent."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        writer = MagicMock()
        device._writer = writer
        device._stream_loop = asyncio.get_running_loop()
        on_sent = MagicMock()
        device.send_message_tls(b"\xaa\x1e\xac\x00", on_sent=on_sent)
        writer.write.assert_called_once()
        on_sent.assert_called_once_with()
        sent = writer.write.call_args.args[0]
        assert sent[0:2] == b"\x5a\x5a"

    def test_send_message_tls_deferred_ack_runs_after_write(self) -> None:
        """Off-loop TLS acknowledgement runs after the scheduled wire write."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        writer = MagicMock()
        device._writer = writer
        loop = MagicMock()
        device._stream_loop = loop
        events: list[str] = []
        writer.write.side_effect = lambda _frame: events.append("write")
        on_sent = MagicMock(side_effect=lambda: events.append("sent"))

        device.send_message_tls(b"frame", on_sent=on_sent)
        callback, *args = loop.call_soon_threadsafe.call_args.args
        callback(*args)

        assert events == ["write", "sent"]

    def test_send_message_tls_encodes_and_writes_on_device_loop(self) -> None:
        """An off-loop TLS send advances its session counters on the loop."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        codec = device._tls_codec
        assert codec is not None
        writer = MagicMock()
        device._writer = writer
        loop = MagicMock()
        device._stream_loop = loop
        payload = b"\xaa\x1e\xac\x00"

        with patch.object(codec, "encode", wraps=codec.encode) as encode:
            device.send_message_tls(payload)

            encode.assert_not_called()
            writer.write.assert_not_called()
            callback, *args = loop.call_soon_threadsafe.call_args.args
            callback(*args)

        encode.assert_called_once_with(payload, MSG_TYPE_DATA_TRANSMIT)
        writer.write.assert_called_once()
        assert writer.write.call_args.args[0][0:2] == b"\x5a\x5a"

    def test_send_message_tls_drops_stale_session(self) -> None:
        """A delayed TLS command cannot consume counters from a new session."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        codec = device._tls_codec
        assert codec is not None
        writer = MagicMock()
        device._writer = writer
        loop = MagicMock()
        device._stream_loop = loop

        with patch.object(codec, "encode", wraps=codec.encode) as encode:
            device.send_message_tls(b"\xaa\x1e\xac\x00")
            callback, *args = loop.call_soon_threadsafe.call_args.args
            self._install_codec(device, bundle)
            callback(*args)

        encode.assert_not_called()
        writer.write.assert_not_called()

    def test_send_message_routes_to_tls(self) -> None:
        """send_message dispatches to the TLS path when TLS is enabled."""
        device = self._tls_device(_make_bundle())
        with patch.object(device, "send_message_tls") as tls_mock:
            device.send_message(b"\xaa\x1e\xac\x00", query=True)
        tls_mock.assert_called_once_with(b"\xaa\x1e\xac\x00", query=True)
        on_sent = MagicMock()
        with patch.object(device, "send_message_tls") as tls_mock:
            device.send_message(
                b"\xaa\x1e\xac\x00",
                query=True,
                on_sent=on_sent,
            )
        tls_mock.assert_called_once_with(
            b"\xaa\x1e\xac\x00",
            query=True,
            on_sent=on_sent,
        )

    def test_build_send_tls_forwards_on_sent(self) -> None:
        """TLS build_send preserves the callback that acknowledges a wire write."""
        device = self._tls_device(_make_bundle())
        payload = b"\xaa\x1e\xe3\x00\x00\x00\x00\x00\x03\x03"
        cmd = MagicMock()
        cmd.serialize.return_value = payload
        on_sent = MagicMock()

        with patch.object(device, "send_message_tls") as tls_mock:
            device.build_send(cmd, query=True, on_sent=on_sent)

        tls_mock.assert_called_once_with(payload, query=True, on_sent=on_sent)

    @pytest.mark.asyncio
    async def test_build_send_tls_wraps_bare_frame(self) -> None:
        """build_send CCM-wraps the bare appliance frame, no 5a5a0111 envelope.

        The decoded CCM body must equal the raw ``cmd.serialize()`` bytes; the
        classic PacketBuilder ``5a5a0111`` transport wrapper would be an
        unrecognized inner payload the device drops silently.
        """
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        writer = MagicMock()
        device._writer = writer
        device._stream_loop = asyncio.get_running_loop()
        payload = b"\xaa\x1e\xe3\x00\x00\x00\x00\x00\x03\x03"
        cmd = MagicMock()
        cmd.serialize.return_value = payload
        device.build_send(cmd, query=True)
        writer.write.assert_called_once()
        sent = writer.write.call_args.args[0]
        assert sent[0:2] == b"\x5a\x5a"
        # The wire frame decodes straight back to the bare appliance payload.
        parsed = peer.decode(sent)
        assert parsed.msg_type == MSG_TYPE_DATA_TRANSMIT
        assert parsed.body == payload

    def test_parse_tls_message_no_codec(self) -> None:
        """Parsing before a session exists raises SocketException."""
        device = self._tls_device(_make_bundle())
        device._tls_codec = None
        with pytest.raises(SocketException):
            device.parse_message(b"\x5a\x5a" + b"\x00" * 60)

    def test_parse_tls_message_dispatches(self) -> None:
        """Two data frames dispatch through process_message."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        device._appliance_query = False
        updates: list[dict[str, Any]] = []
        device.register_update(updates.append)
        # First frame yields a non-empty status; second yields an empty one
        # (the "Unidentified protocol" branch).
        frame = peer.encode(b"\x01\x02\x03\x04", MSG_TYPE_DATA_TRANSMIT)
        frame += peer.encode(b"\x00", MSG_TYPE_DATA_TRANSMIT)
        assert device.parse_message(frame) == MessageResult.SUCCESS
        assert updates == [{"body": "01020304"}]

    def test_parse_tls_message_appliance_query_skips(self) -> None:
        """A short appliance-query body is skipped but still counts as handled."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        device._appliance_query = True
        frame = peer.encode(b"\x01\x02\x03\x04", MSG_TYPE_DATA_TRANSMIT)
        assert device.parse_message(frame) == MessageResult.SUCCESS

    def test_parse_tls_message_heartbeat_filtered(self) -> None:
        """A heartbeat request carries no payload and yields PADDING."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        frame = peer.encode(b"", MSG_TYPE_HEARTBEAT)
        assert device.parse_message(frame) == MessageResult.PADDING

    def test_parse_tls_message_heartbeat_response_is_liveness(self) -> None:
        """A heartbeat reply dispatches nothing but counts as SUCCESS."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        frame = peer.encode(b"", MSG_TYPE_HEARTBEAT_RESPONSE)
        assert device.parse_message(frame) == MessageResult.SUCCESS

    def test_parse_tls_message_bad_magic_clears_buffer(self) -> None:
        """A non-5a5a buffer of full length is dropped, leaving PADDING."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        assert device.parse_message(b"\x00" * 80) == MessageResult.PADDING
        assert device._buffer == b""

    def test_parse_tls_message_partial_buffers(self) -> None:
        """A partial frame is retained in the buffer and yields PADDING."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        frame = peer.encode(b"\x01\x02\x03\x04", MSG_TYPE_DATA_TRANSMIT)
        assert device.parse_message(frame[:60]) == MessageResult.PADDING
        assert device._buffer == frame[:60]

    def test_parse_tls_message_length_below_minimum_clears_buffer(self) -> None:
        """A 5a5a frame declaring a sub-minimum length is dropped, not retained."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        # Valid magic, full-length buffer, but declared length 0 (< minimum):
        # it can never complete, so the buffer must be cleared (not retained).
        buffer = bytearray(80)
        buffer[0:2] = FRAME_MAGIC
        assert device.parse_message(bytes(buffer)) == MessageResult.PADDING
        assert device._buffer == b""

    def test_parse_tls_message_accepts_data_transmit_response(self) -> None:
        """A 0x8020 data-transmit reply dispatches like a 0x0020 frame."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        device._appliance_query = False
        updates: list[dict[str, Any]] = []
        device.register_update(updates.append)
        frame = peer.encode(b"\x01\x02\x03\x04", MSG_TYPE_DATA_TRANSMIT_RESPONSE)
        assert device.parse_message(frame) == MessageResult.SUCCESS
        assert updates == [{"body": "01020304"}]

    def test_parse_tls_message_dispatch_error(self) -> None:
        """An exception in process_message is caught and yields PADDING."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        peer = self._install_codec(device, bundle)
        device._appliance_query = False
        frame = peer.encode(b"\x01\x02\x03\x04", MSG_TYPE_DATA_TRANSMIT)
        with patch.object(device, "process_message", side_effect=ValueError):
            assert device.parse_message(frame) == MessageResult.PADDING

    @pytest.mark.asyncio
    async def test_send_heartbeat_tls(self) -> None:
        """A TLS heartbeat is an empty-bodied 0x7B datagram."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        writer = MagicMock()
        device._writer = writer
        device._stream_loop = asyncio.get_running_loop()
        device.send_heartbeat()
        writer.write.assert_called_once()
        sent = writer.write.call_args.args[0]
        assert int.from_bytes(sent[6:8], "little") == MSG_TYPE_HEARTBEAT

    def test_send_heartbeat_tls_no_codec(self) -> None:
        """A heartbeat before the handshake completes raises SocketException."""
        device = self._tls_device(_make_bundle())
        device._tls_codec = None
        with pytest.raises(SocketException):
            device.send_heartbeat()

    @pytest.mark.asyncio
    async def test_connect_runs_tls_handshake(self) -> None:
        """connect() runs the cert handshake for a TLS device."""
        bundle = _make_bundle()
        sim = _SimulatedDevice(bundle, _DEVICE_ID)
        stream = _FakeTLSStream(sim)
        device = self._tls_device(bundle)
        # open_connection yields the reader/writer pair; one fake plays both.
        with patch(
            "midealan.device.asyncio.open_connection",
            AsyncMock(return_value=(stream, stream)),
        ):
            assert await device.connect() is True
        assert device._tls_codec is not None

    def test_close_socket_resets_tls_codec(self) -> None:
        """Closing the socket drops the negotiated session codec."""
        bundle = _make_bundle()
        device = self._tls_device(bundle)
        self._install_codec(device, bundle)
        device.close_socket()
        assert device._tls_codec is None


class TestMideaDeviceLegacy:
    """SK-101 (V1) login, send, and receive."""

    device: MideaDevice

    @pytest.fixture(autouse=True)
    def _setup_device(self) -> Iterator[None]:
        """Midea V1 (SK-101) device setup."""
        self.device = MideaDevice(
            name="Legacy",
            device_id=1,
            device_type=DeviceType.AC,
            ip_address="192.168.1.100",
            port=20088,
            token="",
            key="",
            device_protocol=ProtocolVersion.V1,
            model="DLFF2BV0",
            subtype=0,
            attributes={},
            serial_number="K00DLFF2BV01500000000000",
        )
        # The login reply repeats the proof, so the login must be known.
        with patch("midealan.device.build_login", return_value=_LOGIN):
            yield

    def _install_login_streams(self, reply: bytes) -> tuple[MagicMock, MagicMock]:
        reader = MagicMock()
        reader.readexactly = AsyncMock(side_effect=[reply[:40], reply[40:]])
        writer = MagicMock()
        self.device._reader = reader
        self.device._writer = writer
        return reader, writer

    @pytest.mark.asyncio
    async def test_authenticate_legacy(self) -> None:
        """A valid login installs the stream-specific session and timeout."""
        _, writer = self._install_login_streams(_login_reply())
        await self.device.authenticate_legacy()
        assert self.device._legacy_session == _LEGACY_SESSION
        # The module needs 9.6 s to report that the appliance did not answer.
        assert self.device._query_timeout == LEGACY_QUERY_TIMEOUT
        writer.write.assert_called_once_with(_LOGIN)
        self.device.close_socket()
        assert self.device._legacy_session is None

    @pytest.mark.asyncio
    async def test_authenticate_legacy_no_serial_rejects_stale_stream(self) -> None:
        """The no-login fallback cannot publish mode on a replacement stream."""
        self.device._serial_number = None
        self._install_login_streams(b"")
        replacement = MagicMock()

        def replace_stream(*_args: object) -> None:
            self.device._writer = replacement

        with (
            patch("midealan.device._LOGGER.debug", side_effect=replace_stream),
            pytest.raises(SocketException, match="stale stream"),
        ):
            await self.device.authenticate_legacy()

    @pytest.mark.asyncio
    async def test_authenticate_legacy_rejects_stale_stream_before_write(self) -> None:
        """A reconnect between login construction and write drops the old login."""
        _, writer = self._install_login_streams(b"")
        replacement = MagicMock()

        def replace_stream(_serial: str) -> bytes:
            self.device._writer = replacement
            return _LOGIN

        with (
            patch("midealan.device.build_login", side_effect=replace_stream),
            pytest.raises(SocketException, match="stale stream"),
        ):
            await self.device.authenticate_legacy()
        writer.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_authenticate_legacy_rejection_keeps_reconnect_pending(self) -> None:
        """An old rejected login cannot select plain mode for a reconnect."""
        self._install_login_streams(b"")
        replacement = MagicMock()

        async def replace_stream(*_args: object) -> None:
            self.device._writer = replacement
            self.device._legacy_login_pending = True

        with patch.object(
            self.device,
            "_read_legacy_session",
            side_effect=replace_stream,
        ):
            await self.device.authenticate_legacy()
        assert self.device._writer is replacement
        assert self.device._legacy_login_pending is True

    @pytest.mark.asyncio
    async def test_v1_send_is_rejected_while_login_waits_for_reply(self) -> None:
        """A command during the actual login await cannot use plain framing."""
        reader = MagicMock()
        writer = MagicMock()
        started = asyncio.Event()
        never = asyncio.Event()

        async def wait_for_reply(size: int) -> bytes:
            started.set()
            await never.wait()
            return bytes(size)

        reader.readexactly = AsyncMock(side_effect=wait_for_reply)
        self.device._reader = reader
        self.device._writer = writer
        self.device._stream_loop = asyncio.get_running_loop()
        task = asyncio.create_task(self.device.authenticate_legacy())
        await started.wait()
        with pytest.raises(SocketException, match="login is still pending"):
            self.device.build_send(MessageQueryAppliance(DeviceType.AC))
        writer.write.assert_called_once()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    def test_v1_queued_send_drops_after_reconnect(self) -> None:
        """A snapshot-selected plain send cannot target a replacement stream."""
        writer_a = MagicMock()
        writer_b = MagicMock()
        loop = MagicMock()
        self.device._writer = writer_a
        self.device._stream_loop = loop
        with patch("midealan.device._running_loop", return_value=None):
            self.device._send_v1_snapshot(b"payload", writer_a, loop, None, None)
        callback, *args = loop.call_soon_threadsafe.call_args.args
        self.device._writer = writer_b
        self.device._legacy_login_pending = True
        callback(*args)
        writer_a.write.assert_not_called()
        writer_b.write.assert_not_called()

    @pytest.mark.parametrize("signed", [False, True], ids=["plain", "signed"])
    def test_v1_build_send_binds_initial_transport_snapshot(
        self,
        signed: bool,
    ) -> None:
        """A reconnect between selection and helper dispatch rejects the send."""
        writer_a, writer_b = MagicMock(), MagicMock()
        loop_a, loop_b = MagicMock(), MagicMock()
        session_a = _LEGACY_SESSION if signed else None
        session_b = (
            LegacySession(
                session_id=_LEGACY_SESSION.session_id,
                key=_LEGACY_SESSION.key,
            )
            if signed
            else None
        )
        self.device._writer = writer_a
        self.device._stream_loop = loop_a
        self.device._legacy_session = session_a
        helper_name = "send_message_legacy" if signed else "send_message_v2"
        original_helper = getattr(self.device, helper_name)

        def reconnect_before_helper(*args: object, **kwargs: object) -> None:
            self.device._writer = writer_b
            self.device._stream_loop = loop_b
            self.device._legacy_session = session_b
            original_helper(*args, **kwargs)

        with (
            patch.object(
                self.device,
                helper_name,
                side_effect=reconnect_before_helper,
            ),
            pytest.raises(SocketException, match="transport changed before send"),
        ):
            self.device.build_send(MessageQueryAppliance(DeviceType.AC))

        writer_a.write.assert_not_called()
        writer_b.write.assert_not_called()

    def test_v1_send_callback_runs_outside_stream_lock(self) -> None:
        """A V1 send callback may safely re-enter stream-state operations."""
        writer = MagicMock()
        loop = MagicMock()
        self.device._writer = writer
        self.device._stream_loop = loop

        def on_sent() -> None:
            acquired = self.device._stream_state_lock.acquire(blocking=False)
            assert acquired
            self.device._stream_state_lock.release()

        self.device._run_scheduled_v1_send(writer, loop, None, b"frame", on_sent)
        writer.write.assert_called_once_with(b"frame")

    def test_v1_send_failure_does_not_close_replacement_stream(self) -> None:
        """A failed stale write closes its writer without closing a reconnect."""
        writer_a = MagicMock()
        writer_b = MagicMock()
        loop = MagicMock()
        self.device._writer = writer_a
        self.device._stream_loop = loop

        def replace_then_fail(_frame: bytes) -> None:
            self.device._writer = writer_b
            raise OSError

        writer_a.write.side_effect = replace_then_fail
        self.device._run_scheduled_v1_send(writer_a, loop, None, b"frame", None)

        assert self.device._writer is writer_b
        writer_a.close.assert_called_once_with()
        writer_b.close.assert_not_called()

    @pytest.mark.asyncio
    async def test_v1_inline_write_failure_propagates(self) -> None:
        """An on-loop V1 write failure remains visible to its caller."""
        writer = MagicMock()
        writer.write.side_effect = RuntimeError("transport closed")
        self.device._writer = writer
        self.device._stream_loop = asyncio.get_running_loop()

        with pytest.raises(RuntimeError, match="transport closed"):
            self.device.build_send(MessageQueryAppliance(DeviceType.AC))

        assert self.device._writer is writer
        writer.close.assert_not_called()

    @pytest.mark.asyncio
    async def test_v1_inline_send_drops_replaced_stream(self) -> None:
        """An inline send revalidates its snapshot immediately before writing."""
        writer_a, writer_b = MagicMock(), MagicMock()
        loop = asyncio.get_running_loop()
        self.device._writer = writer_a
        self.device._stream_loop = loop
        build_frame = self.device._build_current_v1_frame

        def replace_before_build(
            expected_writer: asyncio.StreamWriter,
            expected_loop: asyncio.AbstractEventLoop,
            expected_session: LegacySession | None,
            data: bytes,
        ) -> bytes | None:
            self.device._writer = writer_b
            return build_frame(
                expected_writer,
                expected_loop,
                expected_session,
                data,
            )

        with patch.object(
            self.device,
            "_build_current_v1_frame",
            side_effect=replace_before_build,
        ):
            self.device.send_message_v2(b"frame")

        writer_a.write.assert_not_called()
        writer_b.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_authenticate_legacy_fallback(self) -> None:
        """A whole login reply that rejects the login keeps the plain V1 transport."""
        _, writer = self._install_login_streams(_login_reply(11))
        await self.device.authenticate_legacy()
        assert self.device._legacy_session is None
        self.device._stream_loop = asyncio.get_running_loop()
        self.device.build_send(MessageQueryAppliance(DeviceType.AC))
        # The plain V1 frame: little-endian 5a5a0111 envelope.
        assert writer.write.call_args.args[0][:4] == b"\x5a\x5a\x01\x11"

    @pytest.mark.asyncio
    async def test_authenticate_legacy_rejects_malformed_rejection(self) -> None:
        """A malformed rejection cannot fall back on the partially read stream."""
        reply = bytearray(_login_reply(11))
        reply[:2] = b"\xaa\xaa"
        self._install_login_streams(bytes(reply))
        with pytest.raises(AuthException):
            await self.device.authenticate_legacy()
        assert self.device._legacy_session is None

    @pytest.mark.asyncio
    async def test_authenticate_legacy_rejects_incomplete_success(self) -> None:
        """A successful result without session fields cannot fall back to plain V1."""
        self._install_login_streams(_legacy_reply(0x8004, 0, signature=_LOGIN[-16:]))
        with pytest.raises(AuthException):
            await self.device.authenticate_legacy()
        assert self.device._legacy_session is None

    @pytest.mark.asyncio
    async def test_authenticate_legacy_resets_query_timeout_on_fallback(self) -> None:
        """Plain fallback restores the normal V1 query timeout."""
        self.device._query_timeout = LEGACY_QUERY_TIMEOUT
        self._install_login_streams(_login_reply(11))
        await self.device.authenticate_legacy()
        assert self.device._query_timeout == QUERY_TIMEOUT

    def test_build_send_rejects_legacy_login_pending(self) -> None:
        """V1 commands cannot use plain framing while legacy login is pending."""
        self.device._legacy_login_pending = True
        with pytest.raises(SocketException, match="login is still pending"):
            self.device.build_send(MessageQueryAppliance(DeviceType.AC))

    def test_v1_send_helpers_revalidate_transport_mode(self) -> None:
        """Direct V1 helpers reject a pending login or changed session mode."""
        self.device._writer = MagicMock()
        self.device._stream_loop = MagicMock()
        self.device._legacy_login_pending = True
        with pytest.raises(SocketException, match="login is still pending"):
            self.device.send_message_v2(b"frame")
        with pytest.raises(SocketException, match="login is still pending"):
            self.device.send_message_legacy(b"payload")

        self.device._legacy_login_pending = False
        self.device._legacy_session = _LEGACY_SESSION
        with pytest.raises(SocketException, match="transport mode changed"):
            self.device.send_message_v2(b"frame")

        self.device._legacy_session = None
        self.device._writer = None
        with pytest.raises(SocketException, match="stream is not connected"):
            self.device.send_message_v2(b"frame")

    def test_plain_v1_build_send_forwards_callback(self) -> None:
        """Plain V1 framing preserves the normal send callback contract."""
        on_sent = MagicMock()
        with patch.object(self.device, "send_message") as send:
            self.device.build_send(
                MessageQueryAppliance(DeviceType.AC),
                on_sent=on_sent,
            )
        send.assert_called_once()
        assert send.call_args.kwargs["on_sent"] is on_sent

    def test_plain_v1_bound_send_forwards_callback(self) -> None:
        """A real bound plain V1 send preserves its callback."""
        writer = MagicMock()
        loop = MagicMock()
        on_sent = MagicMock()
        self.device._writer = writer
        self.device._stream_loop = loop

        self.device.build_send(
            MessageQueryAppliance(DeviceType.AC),
            on_sent=on_sent,
        )
        callback, *args = loop.call_soon_threadsafe.call_args.args
        callback(*args)

        writer.write.assert_called_once()
        on_sent.assert_called_once_with()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "read_result",
        [
            TimeoutError,
            asyncio.IncompleteReadError(b"", 40),
            # A header that declares less than a header: readexactly(-40).
            [bytes(40), ValueError],
            # A reply to another login request.
            [
                _legacy_reply(0x8004, 0, bytes(30))[:40],
                _legacy_reply(0x8004, 0, bytes(30))[40:],
            ],
        ],
        ids=["timeout", "closed", "short length", "wrong proof"],
    )
    async def test_authenticate_legacy_fails(
        self,
        read_result: object,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """A login that can leave bytes in the stream raises AuthException."""
        reader, _ = self._install_login_streams(b"")
        reader.readexactly = AsyncMock(side_effect=read_result)
        with caplog.at_level(logging.DEBUG), pytest.raises(AuthException) as caught:
            await self.device.authenticate_legacy()
        code = lan_error_code(ConnectionStage.LEGACY_LOGIN, caught.value)
        assert code == (
            "lan_timeout"
            if read_result is TimeoutError
            else "legacy_login_invalid_response"
        )
        assert "V1 legacy login failed" in caplog.text
        assert _LOGIN[-16:].hex() not in caplog.text
        assert self.device._legacy_session is None

    @pytest.mark.asyncio
    async def test_authenticate_legacy_no_socket_or_serial(self) -> None:
        """No socket raises SocketException; no serial keeps plain V1."""
        with pytest.raises(SocketException):
            await self.device.authenticate_legacy()
        _, writer = self._install_login_streams(b"")
        self.device._serial_number = None
        await self.device.authenticate_legacy()
        assert self.device._legacy_session is None
        writer.write.assert_not_called()

    @pytest.mark.asyncio
    async def test_authenticate_legacy_stale_stream(self) -> None:
        """A login reply for a closed stream does not install the session."""
        reader, _ = self._install_login_streams(b"")
        reply = _login_reply()

        async def read_and_detach(size: int) -> bytes:
            if size == 40:
                return reply[:40]
            self.device._writer = MagicMock()
            return reply[40:]

        reader.readexactly = AsyncMock(side_effect=read_and_detach)
        with pytest.raises(SocketException):
            await self.device.authenticate_legacy()
        assert self.device._legacy_session is None

    @pytest.mark.asyncio
    async def test_probe_does_not_follow_ip_change(self) -> None:
        """A different endpoint must make its own transport selection."""

        def replace_ip(_ip: str, _port: int) -> bool:
            self.device._ip_address = "192.0.2.2"
            return True

        with (
            patch("midealan.device.probe_legacy_login", side_effect=replace_ip),
            patch("asyncio.open_connection") as dial,
        ):
            assert not await self.device.connect()
        dial.assert_not_called()

    @pytest.mark.asyncio
    async def test_endpoint_change_during_dial_discards_stream(self) -> None:
        """A V1 probe result cannot be reused after a concurrent IP update."""
        endpoint = self.device._ip_address, self.device._port
        reader, writer = MagicMock(), MagicMock()

        async def change_address(*_args: object) -> tuple[MagicMock, MagicMock]:
            self.device.set_ip_address("192.0.2.2")
            return reader, writer

        with (
            patch("midealan.device.probe_legacy_login", return_value=True) as probe,
            patch("asyncio.open_connection", side_effect=change_address) as dial,
        ):
            assert not await self.device.connect()
        probe.assert_called_once_with(*endpoint)
        dial.assert_awaited_once_with(*endpoint)
        writer.write.assert_not_called()
        writer.close.assert_called_once()
        assert self.device._writer is None

    @pytest.mark.asyncio
    async def test_failed_login_blocks_plain_send_until_close(self) -> None:
        """A failed handshake must never open a plain V1 send window."""
        reader, writer = MagicMock(), MagicMock()
        reader.readexactly = AsyncMock(side_effect=TimeoutError)
        close = self.device._close_failed_connection

        def check_pending(stream: asyncio.StreamWriter | None) -> None:
            with pytest.raises(SocketException, match="login is still pending"):
                self.device.build_send(MessageQueryAppliance(DeviceType.AC))
            close(stream)

        with (
            patch("midealan.device.probe_legacy_login", return_value=True),
            patch("asyncio.open_connection", return_value=(reader, writer)),
            patch.object(
                self.device,
                "_close_failed_connection",
                side_effect=check_pending,
            ),
        ):
            assert not await self.device.connect()
        writer.write.assert_called_once_with(_LOGIN)
        writer.close.assert_called_once()
        assert not self.device._legacy_login_pending

    @pytest.mark.asyncio
    async def test_superseded_login_preserves_availability(self) -> None:
        """A newer checked connection finishes while the first login waits."""
        first, second = MagicMock(), MagicMock()
        started, resume = asyncio.Event(), asyncio.Event()

        async def login(reader: object, _request: bytes) -> None:
            if reader is first:
                started.set()
                await resume.wait()

        with (
            patch("midealan.device.probe_legacy_login", return_value=True),
            patch(
                "asyncio.open_connection",
                side_effect=[(first, first), (second, second)],
            ),
            patch.object(self.device, "_read_legacy_session", side_effect=login),
            patch.object(self.device, "refresh_status") as refresh,
        ):
            older = asyncio.create_task(self.device.connect(check_protocol=True))
            await asyncio.wait_for(started.wait(), timeout=1)
            assert await self.device.connect(check_protocol=True)
            resume.set()
            assert not await older
        assert self.device.available
        assert self.device._writer is second
        first.close.assert_called_once()
        second.close.assert_not_called()
        refresh.assert_awaited_once_with(check_protocol=True)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("device_type", "model", "serial"),
        [
            (DeviceType.AC, "OTHER", "K00OTHER00000000000000"),
            (DeviceType.AC, "", "000DLFF2BV0" + "0" * 21),
            (DeviceType.AC, "", "K00DLFF2BV0"),
            (DeviceType.A1, "DLFF2BV0", "K00DLFF2BV01500000000000"),
        ],
    )
    async def test_plain_v1_with_serial_skips_login(
        self,
        device_type: DeviceType,
        model: str,
        serial: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An ordinary V1 device can receive commands without answering a login."""
        self.device._device_type = device_type
        self.device._model = model
        self.device._serial_number = serial
        caplog.set_level(logging.DEBUG, logger="midealan")
        reader, writer = MagicMock(), MagicMock()
        with (
            patch("asyncio.open_connection", return_value=(reader, writer)),
            patch(
                "midealan.discover._request_device_info",
                return_value=bytearray.fromhex("5a5a011108002000"),
            ),
        ):
            assert await self.device.connect()
        writer.write.assert_not_called()
        reader.readexactly.assert_not_called()
        assert "Using plain V1 framing" in caplog.text
        assert serial not in caplog.text
        self.device.build_send(MessageQueryAppliance(device_type))
        assert writer.write.call_args.args[0].startswith(b"\x5a\x5a\x01\x11")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("device_type", [DeviceType.AC, DeviceType.A1])
    async def test_connect_logs_in(self, device_type: DeviceType) -> None:
        """A legacy reply selects signed framing regardless of type or model."""
        self.device._model = "OTHER"
        self.device._sn8 = None
        self.device._serial_number = "UNKNOWN"
        self.device._device_type = device_type
        reader, writer = self._install_login_streams(_login_reply())
        with (
            patch("asyncio.open_connection", return_value=(reader, writer)),
            patch(
                "midealan.discover._request_device_info",
                return_value=bytearray(_login_reply(11)),
            ),
        ):
            assert await self.device.connect()
        writer.write.assert_called_once_with(_LOGIN)
        assert self.device._legacy_session == _LEGACY_SESSION

    @pytest.mark.asyncio
    @pytest.mark.parametrize("protocol", list(ProtocolVersion))
    async def test_only_v1_with_serial_probes(self, protocol: ProtocolVersion) -> None:
        """V2, V3, TLS and serial-less V1 keep their normal setup."""
        self.device._device_protocol_version = protocol
        with patch("midealan.device.probe_legacy_login") as probe:
            self.device._tls_enabled = True
            assert not await self.device._needs_legacy_login(
                (self.device._ip_address, self.device._port),
            )
            self.device._tls_enabled = False
            if protocol == ProtocolVersion.V1:
                self.device._serial_number = None
            assert not await self.device._needs_legacy_login(
                (self.device._ip_address, self.device._port),
            )
        probe.assert_not_called()

    @pytest.mark.asyncio
    async def test_build_send_wraps_frame(self) -> None:
        """With a session, build_send wraps the frame in a signed data frame."""
        writer = MagicMock()
        self.device._writer = writer
        self.device._stream_loop = asyncio.get_running_loop()
        self.device._legacy_session = _LEGACY_SESSION
        on_sent = MagicMock()
        self.device.build_send(MessageQueryAppliance(DeviceType.AC), on_sent=on_sent)
        frame = writer.write.call_args.args[0]
        assert frame[6:8] == b"\x00\x20"
        assert frame[8:12] == _LEGACY_SESSION.session_id
        on_sent.assert_called_once()
        self.device.send_message_legacy(b"\xaa")
        assert writer.write.call_count == 2

    def test_send_legacy_off_loop_drops_stale_session(self) -> None:
        """A send from another thread never reaches the stream of a new session."""
        writer, loop = MagicMock(), MagicMock()
        self.device._writer = writer
        self.device._stream_loop = loop
        self.device._legacy_session = _LEGACY_SESSION
        self.device.send_message_legacy(b"\xaa")
        callback, *args = loop.call_soon_threadsafe.call_args.args
        # A reconnect installs a new stream before the loop runs the send.
        self.device._writer = MagicMock()
        callback(*args)
        writer.write.assert_not_called()
        self.device._writer.write.assert_not_called()

    def test_send_legacy_without_session(self) -> None:
        """A send after close_socket raises SocketException."""
        with pytest.raises(SocketException):
            self.device.send_message_legacy(b"\xaa")

    def test_parse_legacy_message(self) -> None:
        """Data replies reach process_message; other frames are ignored."""
        self.device._legacy_session = _LEGACY_SESSION
        self.device._appliance_query = False
        status_frame = bytes.fromhex("aa22ac00000000000303c0")
        network_frame = bytes.fromhex("aa1eac0000000000030d01")
        replies = (
            _legacy_reply(0x8020, 0, status_frame)
            + _legacy_reply(0x8020, 0, network_frame)
            + _legacy_reply(0x8020, 0, b"\xaa\x01")
            + _legacy_reply(0x8020, 0)
            + _legacy_reply(0x8020, 6044)
        )
        with patch.object(
            self.device,
            "process_message",
            return_value={"power": True},
        ) as process:
            assert self.device.parse_message(replies[:30]) == MessageResult.PADDING
            assert self.device.parse_message(replies[30:]) == MessageResult.SUCCESS
            empty = _legacy_reply(0x8020, 0)
            timeout = _legacy_reply(0x8020, 6044)
            assert self.device.parse_message(empty) == MessageResult.MODULE_REPLY
            assert self.device.parse_message(empty + timeout) == MessageResult.TIMEOUT
            assert self.device.parse_message(timeout + empty) == MessageResult.TIMEOUT
            login = _legacy_reply(0x8004, 0)
            assert self.device.parse_message(login) == MessageResult.PADDING
        process.assert_called_once_with(status_frame)
        assert self.device._buffer == b""

    @pytest.mark.asyncio
    async def test_probe_module_only_replies_allow_retry(self) -> None:
        """Module-only replies neither complete a probe nor suppress its retry."""
        self.device._legacy_session = _LEGACY_SESSION
        self.device._reader = MagicMock()
        status = bytes.fromhex("aa22ac00000000000303c0")
        self.device._reader.read = AsyncMock(
            side_effect=[
                _legacy_reply(0x8020, 0),
                _legacy_reply(0x8020, 11, status),
                _legacy_reply(0x8020, 6044, status),
                _legacy_reply(0x8020, 0, bytes.fromhex("aa1eac0000000000030d01")),
                TimeoutError(),
                _legacy_reply(0x8020, 0, status),
            ],
        )
        cmd = MessageQueryAppliance(DeviceType.AC)
        with (
            patch.object(self.device, "build_send") as send,
            patch.object(self.device, "_dispatch_appliance_frame") as dispatch,
        ):
            assert await self.device._probe_query_reply(cmd, []) == (0, False)
        send.assert_called_once_with(cmd, query=True)
        dispatch.assert_called_once_with(status)
        assert not self.device._unsupported_protocol

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "reply",
        [
            _legacy_reply(0x8020, 6044),
            _legacy_reply(0x8020, 0, bytes.fromhex("aa1eac0000000000030d01")),
        ],
    )
    async def test_module_reply_keeps_stream_alive(self, reply: bytes) -> None:
        """A module reply resets the consecutive read timeout count."""
        self.device._legacy_session = _LEGACY_SESSION
        self.device._is_run = True
        self.device._reader = MagicMock()
        reads = [TimeoutError()] * (RESPONSE_TIMEOUT - 1) + [reply, TimeoutError(), b""]
        self.device._reader.read = AsyncMock(side_effect=reads)

        def stop() -> None:
            self.device._is_run = False

        with (
            patch.object(self.device, "_connect_loop"),
            patch.object(self.device, "_check_refresh"),
            patch.object(self.device, "_check_heartbeat"),
            patch.object(self.device, "close_socket", side_effect=stop),
        ):
            await self.device._supervise()
        assert self.device._reader.read.await_count == len(reads)

    def test_parse_legacy_message_rejects_signature(self) -> None:
        """A data reply with a wrong signature is not dispatched."""
        self.device._legacy_session = _LEGACY_SESSION
        reply = _legacy_reply(0x8020, 0, b"\xaa\x22", bytes(16))
        with (
            patch.object(self.device, "process_message") as process,
            pytest.raises(MessageWrongFormat, match="signature"),
        ):
            self.device.parse_message(reply)
        process.assert_not_called()

    @pytest.mark.asyncio
    async def test_probe_no_appliance_reply_is_final(self) -> None:
        """Only the module's explicit no-appliance report stops the probe."""
        self.device._legacy_session = _LEGACY_SESSION
        self.device._reader = MagicMock()
        self.device._reader.read = AsyncMock(return_value=_legacy_reply(0x8020, 6044))
        cmd = MessageQueryAppliance(DeviceType.AC)
        with patch.object(self.device, "build_send") as send:
            assert await self.device._probe_query_reply(cmd, []) == (0, True)
        send.assert_not_called()
        assert "MessageQueryAppliance" in self.device._unsupported_protocol

    @pytest.mark.asyncio
    @pytest.mark.parametrize("direct", [True, False])
    async def test_send_heartbeat_legacy(self, *, direct: bool) -> None:
        """Both direct and supervised connections schedule a due status query."""
        self.device._legacy_session = _LEGACY_SESSION
        self.device._stream_loop = asyncio.get_running_loop()
        if not direct:
            self.device._loop = asyncio.get_running_loop()
            self.device._is_run = True
        refreshed = asyncio.Event()
        with patch.object(
            self.device,
            "_run_refresh",
            side_effect=refreshed.set,
        ) as refresh:
            self.device._previous_refresh = time.time() - 30
            self.device.send_heartbeat()
            refresh.assert_not_awaited()
            self.device._previous_refresh = time.time() - 61
            await asyncio.to_thread(self.device.send_heartbeat)
            await asyncio.wait_for(refreshed.wait(), timeout=2)
            task = self.device._refresh_task
            assert task is not None
            await task
            self.device.send_heartbeat()
            assert self.device._refresh_task is task
            refresh.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_legacy_keepalive_drops_stale_work(self) -> None:
        """A queued refresh must not execute on a replacement connection."""
        self.device._legacy_session = _LEGACY_SESSION
        self.device._stream_loop = asyncio.get_running_loop()
        with patch.object(self.device, "_run_refresh") as refresh:
            self.device.send_heartbeat()
            task = self.device._refresh_task
            assert task is not None
            self.device._previous_refresh = 0
            self.device.send_heartbeat()
            assert self.device._previous_refresh == 0
            self.device._legacy_session = None
            self.device._queue_legacy_keepalive(_LEGACY_SESSION)
            await task
            refresh.assert_not_awaited()

    def test_direct_keepalive_closed_loop(self) -> None:
        """Failed scheduling must not defer another keepalive."""
        self.device._legacy_session = _LEGACY_SESSION
        self.device.send_heartbeat()
        assert self.device._previous_refresh == 0
        loop = MagicMock()
        loop.call_soon_threadsafe.side_effect = RuntimeError
        self.device._stream_loop = loop
        self.device.send_heartbeat()
        loop.call_soon_threadsafe.assert_called_once()
        assert self.device._previous_refresh == 0
