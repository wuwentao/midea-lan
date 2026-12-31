"""Midea lan discover test."""

import logging
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from midealan.discover import (
    DEVICE_INFO_MSG,
    DISCOVERY_MIN_REPLY_LENGTH,
    SUPPORT_EXPERIMENTAL,
    SUPPORT_SUPPORTED,
    SUPPORT_UNSUPPORTED,
    _decode_ascii_or_hex,
    _decrypt_or_plaintext_reply,
    _device_package_exists,
    _extract_mac,
    _is_valid_reply,
    _parse_discover_response,
    _support_verdict,
    bytes2port,
    discover,
    enum_all_broadcast,
    get_device_info,
    get_id_from_response,
    probe_legacy_login,
)
from midealan.exceptions import ElementMissing, MessageWrongFormat
from midealan.legacy import build_login
from midealan.security import LocalSecurity

SSID = b"net_ac_XXXX"
SN_TYPE1 = b"000000000" + b"12345678" + b"abbccddeeff" + b"0000"
DEVICE_ID = 12345
DEVICE_IP = "192.168.1.100"
DEVICE_PORT = 6444


def _build_reply(
    ssid: bytes = SSID,
    sn: bytes = SN_TYPE1,
    mac: bytes = bytes.fromhex("aabbccddeeff"),
    tail: bytes = b"",
) -> bytes:
    """Build a decrypted v2/v3 discover reply payload.

    ``tail`` is appended after the 6-byte MAC (i.e. starting at offset 28 past
    the end of the SSID) to exercise the extended-field parser.
    """
    return (
        b"\x00" * 4
        + bytes([0x2C, 0x19, 0x00, 0x00])  # port 6444 little endian
        + sn
        + bytes([len(ssid)])
        + ssid
        + b"\x00" * 22  # pad up to mac_start = 63 + ssid_len
        + mac
        + tail
    )


def _build_v2_packet(
    device_id: int = DEVICE_ID,
    encrypt_data: bytes | None = None,
) -> bytes:
    """Build a v2 discover response packet."""
    if encrypt_data is None:
        encrypt_data = bytes(LocalSecurity().aes_encrypt(_build_reply()))
    header = bytearray(40)
    header[0:2] = b"\x5a\x5a"
    header[20:26] = device_id.to_bytes(6, "little")
    return bytes(header) + encrypt_data + b"\x00" * 16


def _build_v3_packet(device_id: int = DEVICE_ID, udp_id: bytes = bytes(16)) -> bytes:
    """Build a v3 discover response packet wrapping a v2 packet."""
    inner = bytearray(_build_v2_packet(device_id))
    inner[4:6] = len(inner).to_bytes(2, "little")
    return b"\x83\x70" + bytes(6) + inner + udp_id


def _mock_sock_with(data: bytes, ip: str = DEVICE_IP) -> MagicMock:
    """Return a socket mock whose recvfrom yields the given datagram."""
    sock = MagicMock()
    sock.recvfrom.return_value = (data, (ip, 6445))
    return sock


V1_XML = (
    b'<?xml version="1.0" encoding="utf-8"?><root><body>'
    b'<device port="6444" apc_sn="%s" apc_type="172"><pad/></device>'
    b"</body></root>"
)
ID_XML = (
    b'<?xml version="1.0" encoding="utf-8"?><root>'
    b'<smartDevice devId="12345678"><pad/></smartDevice></root>'
)


def _build_id_response(xml: bytes = ID_XML) -> bytearray:
    """Build a get_device_info response embedding an XML document."""
    return bytearray(b"\x00" * 64 + xml + b"\x00" * 16)


@pytest.mark.parametrize(
    ("reply", "ssid_len", "sn", "expected"),
    [
        # MAC taken from the reply bytes
        (_build_reply(), len(SSID), SN_TYPE1.decode(), "aabbccddeeff"),
        # Reply too short, 32-char serial: MAC from sn[16:28]
        (b"", 0, SN_TYPE1.decode(), "8abbccddeeff"),
        # Reply too short, 22-char serial: MAC not reported
        (b"", 0, "0" * 22, None),
        # Unknown serial number format
        (b"", 0, "bad_sn", None),
        # Extracted MAC is not a valid hex string
        (b"", 0, "0" * 16 + "ZZZZZZZZZZZZ" + "0000", None),
    ],
)
def test_extract_mac(
    reply: bytes,
    ssid_len: int,
    sn: str,
    expected: str | None,
) -> None:
    """Test _extract_mac branches."""
    assert _extract_mac(reply, ssid_len, sn) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (b"12345678", "12345678"),  # printable ASCII decodes as-is
        (b"\x80\x81\x82", "808182"),  # non-ASCII falls back to hex
    ],
)
def test_decode_ascii_or_hex(raw: bytes, expected: str) -> None:
    """Test _decode_ascii_or_hex ASCII path and hex fallback."""
    assert _decode_ascii_or_hex(raw) == expected


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (_build_reply(), True),  # well-formed reply
        (b"\x00" * 10, False),  # too short to hold the SSID-length byte
        (
            b"\x00" * 40 + b"\xff" + b"\x00" * 10,
            False,
        ),  # SSID length overruns the buffer
        (
            _build_reply(ssid=b"\x80\x81_ac_x"),
            False,
        ),  # SSID is not ASCII-decodable
        (
            _build_reply(ssid=b"netac"),
            False,
        ),  # SSID has no underscore-delimited type field
        (
            _build_reply(ssid=b"net_zz_x"),
            False,
        ),  # SSID type field is not hexadecimal
    ],
)
def test_is_valid_reply(reply: bytes, expected: bool) -> None:
    """Test _is_valid_reply structure and SSID-format checks."""
    assert _is_valid_reply(reply) is expected


def test_decrypt_or_plaintext_reply_encrypted() -> None:
    """Test an AES-encrypted body is decrypted."""
    reply = _build_reply()
    encrypt_data = bytes(LocalSecurity().aes_encrypt(reply))
    assert _decrypt_or_plaintext_reply(LocalSecurity(), encrypt_data) == bytearray(
        reply,
    )


def test_decrypt_or_plaintext_reply_plaintext() -> None:
    """Test a plaintext body is returned unchanged."""
    reply = _build_reply()
    assert _decrypt_or_plaintext_reply(LocalSecurity(), reply) == bytearray(reply)


def test_decrypt_or_plaintext_reply_invalid() -> None:
    """Test a body that is neither decryptable nor valid plaintext."""
    assert _decrypt_or_plaintext_reply(LocalSecurity(), b"\xde\xad" * 40) is None


class TestParseDiscoverResponse:
    """_parse_discover_response test case."""

    @pytest.mark.parametrize(
        ("data", "protocol"),
        [
            (_build_v2_packet(), 2),
            (_build_v3_packet(), 3),
        ],
    )
    def test_parse_v2_v3(self, data: bytes, protocol: int) -> None:
        """Test parsing valid v2 and v3 responses."""
        device_id, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device_id == DEVICE_ID
        assert device == {
            "device_id": DEVICE_ID,
            "type": 0xAC,
            "ip_address": DEVICE_IP,
            "port": DEVICE_PORT,
            "model": "12345678",
            "sn": SN_TYPE1.decode(),
            "protocol": protocol,
            "mac": "aabbccddeeff",
            # The zero-filled tail of the fixture yields these extended fields
            # up to the point the reply becomes too short for the next one.
            "udp_version": 0,
            "protocol_code": 0,
            "is_master_gateway": False,
            "manufacturer_code": 0,
            "device_subtype": 0,
            # 0xAC has a device package and udp_version < 4, so it is fully
            # supported with no reason attached.
            "support": "supported",
            "support_reason": "",
        }

    def test_discovered_udp_id(self, caplog: pytest.LogCaptureFixture) -> None:
        """Preserve leading zeros and wire order without logging the identifier."""
        udp_id = bytes(range(16))
        data = _build_v3_packet(udp_id=udp_id)
        with caplog.at_level("DEBUG"):
            device_id, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device is not None
        assert device["udp_id"] == udp_id.hex()
        assert udp_id.hex() not in caplog.text
        duplicate = _build_v3_packet(udp_id=bytes(reversed(udp_id)))
        assert _parse_discover_response(
            _mock_sock_with(duplicate),
            {device_id: device},
        ) == (0, None)

    def test_inconsistent_inner_length(self) -> None:
        """Keep a decodable device even if its trailer cannot be identified."""
        data = bytearray(_build_v3_packet(udp_id=bytes(range(16))))
        data[12:14] = bytes(2)
        _, device = _parse_discover_response(_mock_sock_with(bytes(data)), {})
        assert device is not None
        assert "udp_id" not in device

    @pytest.mark.parametrize("size", [0, 1, 15, 17])
    def test_incomplete_udp_id(self, size: int) -> None:
        """A missing or misaligned trailer must not expose inner frame bytes."""
        data = _build_v3_packet(udp_id=bytes(range(1, size + 1)))
        _, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device is None or "udp_id" not in device

    def test_parse_extended_fields(self) -> None:
        """Test every extended identity field decodes at the right offset.

        Builds a reply whose tail region (relative to the end of the SSID)
        carries a distinct value in each field, then checks the decoded
        device dict against the official MSDeviceScanResult layout.
        """
        base = DISCOVERY_MIN_REPLY_LENGTH + len(SSID)
        reply = bytearray(_build_reply())
        reply.extend(b"\x00" * (base + 53 - len(reply)))  # room for all fields
        # Offsets are relative to ``base`` (end of the SSID).
        reply[base + 4 : base + 8] = (2).to_bytes(4, "little")  # udp_version
        reply[base + 8] = 0x42  # protocol_code
        reply[base + 11] = 0x81  # is_master_gateway (0x81 & 0x81 == 0x81)
        reply[base + 12 : base + 14] = (0x1234).to_bytes(2, "little")  # mfr code
        reply[base + 16 : base + 18] = (0x0056).to_bytes(2, "little")  # subtype
        reply[base + 28 : base + 34] = bytes.fromhex("010203040506")  # proto ver
        reply[base + 34] = 1  # server_connected
        reply[base + 35] = 7  # max_tcp_count
        reply[base + 36] = 3  # current_tcp_count
        reply[base + 37 : base + 53] = bytes(range(16))  # random_code

        data = _build_v2_packet(encrypt_data=bytes(reply))
        _, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device is not None
        assert device["udp_version"] == 2
        assert device["protocol_code"] == 0x42
        assert device["is_master_gateway"] is True
        assert device["manufacturer_code"] == 0x1234
        assert device["device_subtype"] == 0x0056
        assert device["protocol_version"] == "010203040506"
        assert device["server_connected"] is True
        assert device["max_tcp_count"] == 7
        assert device["current_tcp_count"] == 3
        assert device["random_code"] == bytes(range(16)).hex()

    def test_parse_extended_fields_truncated(self) -> None:
        """Test a short reply yields only the fields it can hold.

        The default fixture tail reaches the MAC (base + 28), so the fields
        past that point must be absent rather than guessed or zero-filled.
        """
        _, device = _parse_discover_response(
            _mock_sock_with(_build_v2_packet()),
            {},
        )
        assert device is not None
        assert "device_subtype" in device  # min_len 22, present
        assert "protocol_version" not in device  # min_len 34, absent
        assert "random_code" not in device  # min_len 53, absent

    def test_parse_master_gateway_false_for_partial_bits(self) -> None:
        """Test the master-gateway flag needs every masked bit set."""
        base = DISCOVERY_MIN_REPLY_LENGTH + len(SSID)
        reply = bytearray(_build_reply())
        reply[base + 11] = 0x01  # only one of the 0x81 bits set
        data = _build_v2_packet(encrypt_data=bytes(reply))
        _, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device is not None
        assert device["is_master_gateway"] is False

    def test_parse_duplicate_device(self) -> None:
        """Test a device already in found_devices is skipped."""
        sock = _mock_sock_with(_build_v2_packet())
        assert _parse_discover_response(sock, {DEVICE_ID: {}}) == (0, None)

    def test_parse_unknown_header(self) -> None:
        """Test 5a5a at offset 8 but unknown leading bytes."""
        data = b"\xff" * 8 + _build_v2_packet()
        assert _parse_discover_response(_mock_sock_with(data), {}) == (0, None)

    def test_parse_unexpected_8370_payload(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test 8370 responses without an inner 5a5a packet are rejected."""
        data = b"\x83\x70" + b"\x00" * 118
        assert _parse_discover_response(_mock_sock_with(data), {}) == (0, None)
        assert "Unexpected 8370 discovery response" in caplog.text
        assert data.hex() not in caplog.text

    def test_parse_decrypt_failure(self) -> None:
        """Test undecryptable encrypt_data is reported as unsupported."""
        data = _build_v2_packet(encrypt_data=b"\xde\xad" * 40)
        assert _parse_discover_response(_mock_sock_with(data), {}) == (0, None)

    def test_parse_plaintext_broadcast(self) -> None:
        """Test a plaintext (unencrypted) broadcast body is parsed.

        Newer appliances send the reply body as plaintext instead of
        AES-ECB ciphertext. The body cannot be decrypted, but it is itself
        a valid reply and must be parsed directly.
        """
        reply = _build_reply()
        data = _build_v2_packet(encrypt_data=reply)
        device_id, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device_id == DEVICE_ID
        assert device is not None
        assert device["type"] == 0xAC
        assert device["port"] == DEVICE_PORT
        assert device["model"] == "12345678"
        assert device["sn"] == SN_TYPE1.decode()

    def test_parse_secure_udp_v4_device(self) -> None:
        """Test a UDP discovery v4 (TLS) device.

        A ``udp_version >= 4`` device broadcasts a bare 5a5a datagram, but its
        serial/model bytes are PBKDF2-encrypted (undecryptable without the
        app's AP private key) and its TCP control channel needs the cert/ECDH
        transport. So the identity is dropped and the reported connection
        generation is promoted from V2 to V3.
        """
        binary_sn = bytes(range(0x80, 0xA0))  # encrypted, non-ASCII serial bytes
        reply = bytearray(_build_reply(sn=binary_sn))
        tail_start = DISCOVERY_MIN_REPLY_LENGTH + len(SSID)
        reply[tail_start + 4 : tail_start + 8] = (4).to_bytes(4, "little")
        data = _build_v2_packet(encrypt_data=bytes(reply))
        device_id, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device_id == DEVICE_ID
        assert device is not None
        assert device["type"] == 0xAC
        assert device["sn"] == ""
        assert device["model"] == ""
        assert device["udp_version"] == 4
        assert device["protocol"] == 3
        assert device["sn_encrypted"] is True
        assert "udp_id" not in device
        # 0xAC has a package, but udp_version >= 4 means the TLS transport, so
        # the verdict is experimental rather than fully supported.
        assert device["support"] == SUPPORT_EXPERIMENTAL
        assert "TLS" in device["support_reason"]

    def test_parse_unsupported_device_type_surfaced(self) -> None:
        """Test a reachable device with no package is surfaced, not dropped.

        A device whose type has no ``devices/<hextype>`` package must still be
        returned by the parser, tagged ``unsupported`` with a reason, so the
        user can see it (and why it can't be driven) instead of it silently
        vanishing from the scan.
        """
        # 0x99 has no device package in midealan.
        reply = _build_reply(ssid=b"net_99_XXXX")
        data = _build_v2_packet(encrypt_data=reply)
        device_id, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device_id == DEVICE_ID
        assert device is not None
        assert device["type"] == 0x99
        assert device["support"] == SUPPORT_UNSUPPORTED
        assert "0x99" in device["support_reason"]

    def test_parse_unknown_frame_logs_reason(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test G1: an unrecognized frame logs its source and header.

        A datagram long enough to inspect but matching no known frame header
        must be skipped with a logged reason rather than dropped silently. It
        logs at debug: a stray non-Midea datagram on a shared port is likely
        LAN noise, so it must not raise a warning.
        """
        data = b"\xaa" * DISCOVERY_MIN_REPLY_LENGTH + b"\xbb" * 70
        with caplog.at_level("DEBUG", logger="midealan.discover"):
            assert _parse_discover_response(_mock_sock_with(data), {}) == (0, None)
        records = [
            r for r in caplog.records if "unrecognized discovery datagram" in r.message
        ]
        assert len(records) == 1
        # Assert the level itself, not just the captured text: a regression back
        # to WARNING on this shared-port noise path must fail the test.
        assert records[0].levelno == logging.DEBUG
        assert DEVICE_IP in caplog.text

    def test_parse_undecryptable_body_logs_reason(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test G2: an undecryptable 5a5a body logs its source, then skips.

        Logged at info: the body is a real Midea frame we could not decode, so
        it is worth surfacing to the user without alarming them.
        """
        data = _build_v2_packet(encrypt_data=b"\xde\xad" * 40)
        with caplog.at_level("INFO", logger="midealan.discover"):
            assert _parse_discover_response(_mock_sock_with(data), {}) == (0, None)
        records = [r for r in caplog.records if "could not be" in r.message]
        assert len(records) == 1
        # A real but undecodable Midea frame is worth surfacing at INFO; assert
        # the level so it cannot silently drop to DEBUG or rise to WARNING.
        assert records[0].levelno == logging.INFO
        assert DEVICE_IP in caplog.text


class TestSupportVerdict:
    """_support_verdict / _device_package_exists test case."""

    def test_package_exists_known_type(self) -> None:
        """Test a type with a package is recognized (0xAC -> devices/ac)."""
        assert _device_package_exists(0xAC) is True

    def test_package_exists_low_type_prefixed(self) -> None:
        """Test a type < 0xA0 maps to the x-prefixed package (0x13 -> x13)."""
        assert _device_package_exists(0x13) is True

    def test_package_missing_unknown_type(self) -> None:
        """Test a type with no package is reported missing (0x99)."""
        assert _device_package_exists(0x99) is False

    @pytest.mark.parametrize("device_type", [-5, 0x100, 0x7FFFFFFF])
    def test_package_out_of_range_type(self, device_type: int) -> None:
        """Test a type outside the single-byte range is rejected up front.

        A malformed reply can parse to a negative or oversized value; it must be
        reported missing without ever building a bogus module name or calling
        find_spec.
        """
        with patch("midealan.discover.importlib_util.find_spec") as find_spec:
            assert _device_package_exists(device_type) is False
            find_spec.assert_not_called()

    def test_package_exists_parent_missing(self) -> None:
        """Test a ModuleNotFoundError from find_spec is treated as missing.

        ``find_spec`` raises ``ModuleNotFoundError`` when a parent package can't
        be imported; that must be reported as "no package" rather than
        propagating and aborting the scan.
        """
        with patch(
            "midealan.discover.importlib_util.find_spec",
            side_effect=ModuleNotFoundError,
        ):
            assert _device_package_exists(0xAC) is False

    def test_verdict_supported(self) -> None:
        """Test a known type on the classic transport is fully supported."""
        support, reason = _support_verdict(0xAC, udp_version=0)
        assert support == SUPPORT_SUPPORTED
        assert reason == ""

    def test_verdict_experimental_tls(self) -> None:
        """Test a known type on the TLS transport is experimental."""
        support, reason = _support_verdict(0xAC, udp_version=4)
        assert support == SUPPORT_EXPERIMENTAL
        assert "TLS" in reason

    def test_verdict_unsupported_no_package(self) -> None:
        """Test an unknown type is unsupported regardless of udp_version."""
        support, reason = _support_verdict(0x99, udp_version=0)
        assert support == SUPPORT_UNSUPPORTED
        assert "0x99" in reason

    def test_parse_garbage(self) -> None:
        """Test a datagram matching no known protocol."""
        data = b"\xff" * 120
        assert _parse_discover_response(_mock_sock_with(data), {}) == (0, None)

    @pytest.mark.parametrize(
        ("sn", "model"),
        [
            (SN_TYPE1.decode(), "12345678"),
            ("ABC" + "12345678" + "00000000000", "12345678"),
            ("odd_length_sn", ""),
        ],
    )
    def test_parse_v1(self, sn: str, model: str) -> None:
        """Test parsing a v1 XML broadcast response."""
        data = V1_XML % sn.encode()
        sock = _mock_sock_with(data)
        with patch(
            "midealan.discover.get_device_info",
            return_value=_build_id_response(),
        ) as mock_info:
            device_id, device = _parse_discover_response(sock, {})
        mock_info.assert_called_once_with(DEVICE_IP, DEVICE_PORT, sn, deadline=None)
        assert device_id == 0x78563412
        assert device == {
            "device_id": 0x78563412,
            "type": 0xAC,
            "ip_address": DEVICE_IP,
            "port": DEVICE_PORT,
            "model": model,
            "sn": sn,
            "protocol": 1,
            "mac": "8abbccddeeff" if len(sn) == 32 else None,
            "support": "supported",
            "support_reason": "",
        }

    def test_parse_v1_missing_id(self) -> None:
        """Keep the UDP metadata for ordinary V1 devices that do not answer."""
        with patch("midealan.discover.get_device_info", return_value=bytearray()):
            sock = _mock_sock_with(V1_XML % SN_TYPE1)
            device_id, device = _parse_discover_response(sock, {})
        assert device is not None
        assert device_id == device["device_id"] == 0
        assert device["sn"] == SN_TYPE1.decode()
        assert device["model"] == "12345678"

    def test_parse_v1_login_missing_id(self) -> None:
        """A successful SK-101 login without a usable ID must be skipped."""
        reply = _accepted_login().replace(b"12345678", b"00000000")
        with patch("midealan.discover.get_device_info", return_value=bytearray(reply)):
            sock = _mock_sock_with(V1_XML % SN_TYPE1)
            with pytest.raises(ElementMissing):
                _parse_discover_response(sock, {})

    def test_parse_v1_missing_element(self) -> None:
        """Test a v1 XML response without a body/device element."""
        data = b'<?xml version="1.0" encoding="utf-8"?><root><body/></root>'
        with pytest.raises(ElementMissing):
            _parse_discover_response(_mock_sock_with(data), {})

    def test_parse_v1_childless_device_element(self) -> None:
        """Test a `<device .../>` element with no subelements is found.

        The element is present (root.find() does not return None) even
        though it has no subelements of its own, so it must be parsed
        successfully rather than raising ElementMissing.
        """
        data = (
            b'<?xml version="1.0" encoding="utf-8"?><root><body>'
            b'<device port="6444" apc_sn="%s" apc_type="172"/>'
            b"</body></root>" % SN_TYPE1
        )
        with patch(
            "midealan.discover.get_device_info",
            return_value=_build_id_response(),
        ):
            device_id, device = _parse_discover_response(_mock_sock_with(data), {})
        assert device_id == 0x78563412
        assert device is not None
        assert device["sn"] == SN_TYPE1.decode()


def _patch_discover_sockets(
    send_sock: MagicMock,
    recv_socks: list[MagicMock] | None = None,
) -> Any:  # noqa: ANN401
    """Patch socket.socket so discover() gets its send + fixed receive sockets.

    discover() creates one ephemeral send socket (via a context manager) and one
    bound socket per RECEIVE_BROADCAST_PORTS entry. Returning ``send_sock`` first
    (as a context manager) and then the receive sockets reproduces that order.
    """
    recv_socks = recv_socks or [MagicMock() for _ in range(2)]
    send_ctx = MagicMock()
    send_ctx.__enter__.return_value = send_sock
    return patch(
        "midealan.discover.socket.socket",
        side_effect=[send_ctx, *recv_socks],
    )


class TestDiscover:
    """discover test case."""

    def test_discover_found_devices(self) -> None:
        """Test discovery finding one supported device then timing out."""
        send_sock = MagicMock()
        send_sock.recvfrom.side_effect = [
            (_build_v2_packet(), (DEVICE_IP, 6445)),
            (_build_v2_packet(), (DEVICE_IP, 6445)),  # duplicate: parsed as None
        ]
        with (
            _patch_discover_sockets(send_sock),
            patch(
                "midealan.discover.enum_all_broadcast",
                return_value=["192.168.1.255"],
            ),
            patch(
                "midealan.discover.select.select",
                side_effect=[
                    ([send_sock], [], []),
                    ([send_sock], [], []),
                    ([], [], []),
                ],
            ),
        ):
            result = discover()
        assert list(result) == [DEVICE_ID]
        assert result[DEVICE_ID]["type"] == 0xAC
        # 2 broadcast ports (6445, 20086) on the single send socket.
        assert send_sock.sendto.call_count == 2

    def test_discover_surfaces_unsupported_device(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test an unsupported device is still returned, with a logged reason.

        A device whose type has no package (0x99) must appear in the result so
        the user can see it, and the receive loop must log why it isn't fully
        supported instead of silently adding it as "supported".
        """
        reply = _build_reply(ssid=b"net_99_XXXX")
        packet = _build_v2_packet(encrypt_data=reply)
        send_sock = MagicMock()
        send_sock.recvfrom.side_effect = [(packet, (DEVICE_IP, 6445))]
        with (
            _patch_discover_sockets(send_sock),
            patch(
                "midealan.discover.select.select",
                side_effect=[([send_sock], [], []), ([], [], [])],
            ),
            caplog.at_level("INFO", logger="midealan.discover"),
        ):
            result = discover(ip_address=["192.168.1.255"])
        assert list(result) == [DEVICE_ID]
        assert result[DEVICE_ID]["support"] == SUPPORT_UNSUPPORTED
        assert "unsupported" in caplog.text

    def test_discover_type_filter(self) -> None:
        """Test a device with a non-matching type is not returned."""
        send_sock = MagicMock()
        send_sock.recvfrom.side_effect = [(_build_v2_packet(), (DEVICE_IP, 6445))]
        with (
            _patch_discover_sockets(send_sock),
            patch(
                "midealan.discover.select.select",
                side_effect=[([send_sock], [], []), ([], [], [])],
            ),
        ):
            result = discover(discover_type=[0xFF], ip_address=["192.168.1.255"])
        assert result == {}

    @pytest.mark.parametrize("bad_xml", [False, True])
    def test_discover_skips_unparsable_response(
        self,
        caplog: pytest.LogCaptureFixture,
        *,
        bad_xml: bool,
    ) -> None:
        """Skip both invalid device types and malformed device-info XML.

        A V1 XML reply whose ``apc_type`` is not an integer makes
        ``int(m["apc_type"])`` raise ValueError. The scan must swallow it
        and still return the valid device that arrives afterwards.
        """
        bad_reply = (
            b'<?xml version="1.0" encoding="utf-8"?><root><body>'
            b'<device port="6444" apc_sn="0000AC00" apc_type="xyz"><pad/></device>'
            b"</body></root>"
        )
        if bad_xml:
            bad_reply = V1_XML % SN_TYPE1
        good_device_id = DEVICE_ID + 1
        send_sock = MagicMock()
        send_sock.recvfrom.side_effect = [
            (bad_reply, (DEVICE_IP, 6445)),
            (_build_v2_packet(device_id=good_device_id), (DEVICE_IP, 6445)),
        ]
        with (
            _patch_discover_sockets(send_sock),
            patch(
                "midealan.discover.get_device_info",
                return_value=_build_id_response(b'<?xml version="1.0"?><broken>'),
            ),
            patch(
                "midealan.discover.select.select",
                side_effect=[
                    ([send_sock], [], []),
                    ([send_sock], [], []),
                    ([], [], []),
                ],
            ),
        ):
            result = discover(ip_address=["192.168.1.255"])
        assert list(result) == [good_device_id]
        assert "Skipping an unparsable discovery response" in caplog.text

    def test_discover_receives_on_fixed_ports(self) -> None:
        """Test devices answering on the fixed 7083/15000 ports are found."""
        recv_7083 = MagicMock()
        recv_7083.recvfrom.side_effect = [(_build_v2_packet(), (DEVICE_IP, 7083))]
        recv_15000 = MagicMock()
        recv_15000.recvfrom.side_effect = [
            (_build_v2_packet(device_id=DEVICE_ID + 1), (DEVICE_IP, 15000)),
        ]
        send_sock = MagicMock()
        with (
            _patch_discover_sockets(send_sock, [recv_7083, recv_15000]),
            patch(
                "midealan.discover.select.select",
                side_effect=[
                    ([recv_7083], [], []),
                    ([recv_15000], [], []),
                    ([], [], []),
                ],
            ),
        ):
            result = discover(ip_address=["192.168.1.255"])
        assert sorted(result) == [DEVICE_ID, DEVICE_ID + 1]
        # Both fixed ports were bound.
        recv_7083.bind.assert_called_once_with(("", 7083))
        recv_15000.bind.assert_called_once_with(("", 15000))

    def test_discover_survives_bind_failure(self) -> None:
        """Test a receive port that can't be bound is skipped, not fatal."""
        recv_7083 = MagicMock()
        recv_7083.bind.side_effect = OSError("port in use")
        recv_15000 = MagicMock()
        recv_15000.recvfrom.side_effect = [(_build_v2_packet(), (DEVICE_IP, 15000))]
        send_sock = MagicMock()
        with (
            _patch_discover_sockets(send_sock, [recv_7083, recv_15000]),
            patch(
                "midealan.discover.select.select",
                side_effect=[([recv_15000], [], []), ([], [], [])],
            ),
        ):
            result = discover(ip_address=["192.168.1.255"])
        assert list(result) == [DEVICE_ID]
        # The failed socket is closed, not leaked.
        recv_7083.close.assert_called_once()

    def test_discover_send_and_socket_errors(self) -> None:
        """Test sendto OSError and a select OSError are both survived."""
        send_sock = MagicMock()
        send_sock.sendto.side_effect = OSError("network unreachable")
        with (
            _patch_discover_sockets(send_sock),
            patch(
                "midealan.discover.select.select",
                side_effect=OSError("bad select"),
            ),
        ):
            result = discover(ip_address=["192.168.1.255"])
        assert result == {}

    def test_discover_stops_when_time_budget_elapsed(self) -> None:
        """Test the receive loop exits once the overall time budget is spent."""
        send_sock = MagicMock()
        with (
            _patch_discover_sockets(send_sock),
            patch("midealan.discover.DISCOVERY_TIMEOUT", 0.0),
            patch("midealan.discover.select.select") as mock_select,
        ):
            result = discover(ip_address=["192.168.1.255"])
        assert result == {}
        # Budget already elapsed, so select is never consulted.
        mock_select.assert_not_called()

    def test_discover_parse_oserror_is_survived(self) -> None:
        """Test an OSError from one recvfrom doesn't abort the scan."""
        send_sock = MagicMock()
        send_sock.recvfrom.side_effect = [
            OSError("bad recv"),
            (_build_v2_packet(), (DEVICE_IP, 6445)),
        ]
        with (
            _patch_discover_sockets(send_sock),
            patch(
                "midealan.discover.select.select",
                side_effect=[
                    ([send_sock], [], []),
                    ([send_sock], [], []),
                    ([], [], []),
                ],
            ),
        ):
            result = discover(ip_address=["192.168.1.255"])
        assert list(result) == [DEVICE_ID]


class TestGetIdFromResponse:
    """get_id_from_response test case."""

    def test_get_id(self) -> None:
        """Test extracting the device ID from an XML response."""
        assert get_id_from_response(_build_id_response()) == 0x78563412

    def test_get_id_missing_element(self) -> None:
        """Test an XML response without a smartDevice element."""
        xml = b'<?xml version="1.0" encoding="utf-8"?><root><other/></root>'
        with pytest.raises(ElementMissing):
            get_id_from_response(_build_id_response(xml))

    def test_get_id_childless_smartdevice_element(self) -> None:
        """Test a `<smartDevice devId="..."/>` element with no subelements.

        Mirrors test_parse_v1_childless_device_element: the element is
        present even though it has no subelements of its own, so the
        device ID must be extracted rather than raising ElementMissing.
        """
        xml = (
            b'<?xml version="1.0" encoding="utf-8"?><root>'
            b'<smartDevice devId="12345678"/></root>'
        )
        assert get_id_from_response(_build_id_response(xml)) == 0x78563412

    def test_get_id_not_xml(self) -> None:
        """Test a response without an embedded XML document."""
        assert get_id_from_response(bytearray(120)) == 0


@pytest.mark.parametrize(
    ("value_bytes", "expected"),
    [
        (None, 0),
        (b"", 0),
        (b"\x2c\x19", 6444),
        (bytes([0x2C, 0x19, 0x00, 0x00]), 6444),
        (bytearray([0x01, 0x00, 0x00, 0x01]), 0x01000001),
    ],
)
def test_bytes2port(value_bytes: bytes | bytearray | None, expected: int) -> None:
    """Test bytes2port."""
    assert bytes2port(value_bytes) == expected


def _device_info_reply(result: int) -> bytes:
    return bytes(40) + result.to_bytes(4, "big") + bytes(16)


def _legacy_device_info_reply(result: int) -> bytes:
    reply = bytearray(60)
    reply[:4] = b"\x5a\x5a\x01\x01"
    reply[4:6] = (60).to_bytes(2, "big")
    reply[6:8] = b"\x80\x04"
    reply[40:44] = result.to_bytes(4, "big")
    return bytes(reply)


_LOGIN = build_login("SN")


def _accepted_login() -> bytes:
    reply = _build_id_response()
    reply[:8] = _legacy_device_info_reply(0)[:8]
    reply[4:6] = len(reply).to_bytes(2, "big")
    reply[-16:] = _LOGIN[-16:]
    return bytes(reply)


class TestGetDeviceInfo:
    """get_device_info test case."""

    @staticmethod
    def _get_device_info(
        sn: str | None,
        replies: list[bytes],
    ) -> tuple[bytearray, MagicMock]:
        sock = MagicMock()
        sock.recv.side_effect = replies
        mock_socket = MagicMock()
        mock_socket.__enter__.return_value = sock
        with (
            patch("midealan.discover.socket.socket", return_value=mock_socket),
            patch(
                "midealan.discover.build_login",
                return_value=_LOGIN,
            ),
        ):
            response = get_device_info(DEVICE_IP, DEVICE_PORT, sn)
        return response, sock

    @pytest.mark.parametrize("sn", [None, "SN"])
    def test_get_device_info(self, sn: str | None) -> None:
        """An ordinary V1 module gets only DEVICE_INFO_MSG, as before."""
        reply = _device_info_reply(0)
        response, sock = self._get_device_info(sn, [reply])
        assert response == bytearray(reply)
        sock.connect.assert_called_once_with((DEVICE_IP, DEVICE_PORT))
        sock.sendall.assert_called_once_with(bytes(DEVICE_INFO_MSG))

    @pytest.mark.parametrize(
        ("reply", "expected"),
        [
            (b"", False),
            (_legacy_device_info_reply(11)[:-1], False),
            (
                _legacy_device_info_reply(11)[:3]
                + b"\x11"
                + _legacy_device_info_reply(11)[4:],
                False,
            ),
            (_legacy_device_info_reply(11), True),
            (_accepted_login(), False),
            (_accepted_login()[:-16] + bytes(DEVICE_INFO_MSG[-16:]), True),
        ],
    )
    def test_probe_legacy_login(self, reply: bytes, *, expected: bool) -> None:
        """A shared 5a5a prefix or an unrelated login cannot select signed control."""
        with (
            patch("midealan.discover.time.monotonic", return_value=10),
            patch(
                "midealan.discover._request_device_info",
                return_value=bytearray(reply),
            ) as info,
        ):
            assert probe_legacy_login(DEVICE_IP, DEVICE_PORT) is expected
        info.assert_called_once_with(
            DEVICE_IP,
            DEVICE_PORT,
            bytes(DEVICE_INFO_MSG),
            deadline=12,
            failure_level=logging.DEBUG,
        )

    def test_get_device_info_sk101(self) -> None:
        """If the module rejects DEVICE_INFO_MSG, the serial number login follows."""
        rejected = _legacy_device_info_reply(11)
        accepted = _accepted_login()
        response, sock = self._get_device_info("SN", [rejected, accepted])
        assert response == bytearray(accepted)
        assert get_id_from_response(response) == 0x78563412
        first, second = (call.args[0] for call in sock.sendall.call_args_list)
        assert first == bytes(DEVICE_INFO_MSG)
        # The login frame (type 0x0004) carries the MD5 proof of the serial.
        assert second[6:8] == b"\x00\x04"
        assert second != first

    def test_get_device_info_rejects_unrelated_login(self) -> None:
        """Even valid XML must belong to this request."""
        unrelated = _accepted_login()[:-16] + bytes([1]) * 16
        with pytest.raises(MessageWrongFormat, match="another request"):
            self._get_device_info("SN", [_legacy_device_info_reply(11), unrelated])

    def test_parse_v1_unanswered_login(self) -> None:
        """An unanswered SK-101 retry must not register device ID zero."""
        with patch(
            "midealan.discover._request_device_info",
            side_effect=[bytearray(_legacy_device_info_reply(11)), bytearray()],
        ):
            sock = _mock_sock_with(V1_XML % SN_TYPE1)
            with pytest.raises(MessageWrongFormat, match="wrong length"):
                _parse_discover_response(sock, {}, deadline=10.0)

    def test_get_device_info_limits_retry(self) -> None:
        """The retry cannot consume all remaining discovery time."""
        with patch("midealan.discover.time.monotonic", return_value=10):
            _, sock = self._get_device_info(
                "SN",
                [_legacy_device_info_reply(11), _accepted_login()],
            )
        assert sock.settimeout.call_args_list == [call(8)] * 3 + [call(4)] * 3

    def test_get_device_info_coalesced_replies(self) -> None:
        """A following frame cannot invalidate either login exchange."""
        rejected = _legacy_device_info_reply(11)
        accepted = _accepted_login()
        response, sock = self._get_device_info(
            "SN",
            [rejected + accepted, accepted + rejected],
        )
        assert response == accepted
        assert sock.sendall.call_count == 2

    def test_get_device_info_reads_split_legacy_reply(self) -> None:
        """A split legacy rejection is assembled before the fallback decision."""
        rejected = bytearray(60)
        rejected[:2] = b"\x5a\x5a"
        rejected[2] = 0x01
        rejected[4:6] = (60).to_bytes(2, "big")
        rejected[6:8] = b"\x80\x04"
        rejected[40:44] = (11).to_bytes(4, "big")
        accepted = _accepted_login()
        response, sock = self._get_device_info(
            "SN",
            [bytes(rejected[:4]), bytes(rejected[4:]), bytes(accepted)],
        )
        assert response == accepted
        assert sock.sendall.call_count == 2

    def test_get_device_info_reads_split_plain_v1_reply(self) -> None:
        """A split normal V1 envelope uses its little-endian declared length."""
        reply = bytearray(60)
        reply[:4] = b"\x5a\x5a\x01\x11"
        reply[4:6] = len(reply).to_bytes(2, "little")
        response, sock = self._get_device_info(
            "SN",
            [bytes(reply[:8]), bytes(reply[8:])],
        )
        assert response == reply
        sock.sendall.assert_called_once_with(bytes(DEVICE_INFO_MSG))

    def test_get_device_info_does_not_retry_incomplete_rejection(self) -> None:
        """A declared but incomplete rejection cannot trigger another login."""
        reply = bytearray(_legacy_device_info_reply(11))[:44]
        response, sock = self._get_device_info("SN", [bytes(reply), b""])
        assert response == reply
        sock.sendall.assert_called_once_with(bytes(DEVICE_INFO_MSG))

    def test_get_device_info_uses_one_read_deadline(self) -> None:
        """Repeated partial reads share one eight-second exchange deadline."""
        reply = _legacy_device_info_reply(11)
        sock = MagicMock()
        sock.recv.side_effect = [reply[:20], reply[20:40]]
        mock_socket = MagicMock()
        mock_socket.__enter__.return_value = sock
        with (
            patch("midealan.discover.socket.socket", return_value=mock_socket),
            patch(
                "midealan.discover.time.monotonic",
                side_effect=[10, 10, 10, 11, 16, 19],
            ),
        ):
            response = get_device_info(DEVICE_IP, DEVICE_PORT, "SN")
        assert response == reply[:40]
        assert sock.recv.call_count == 2
        assert sock.settimeout.call_args_list[-2:] == [call(7), call(2)]

    @pytest.mark.parametrize(
        ("sn", "reply"),
        [
            (None, _legacy_device_info_reply(11)),
            ("SN", b"\x12\x34"),
            ("SN", _legacy_device_info_reply(0)),
            ("SN", _legacy_device_info_reply(12)),
        ],
        ids=["no serial number", "no result code", "success", "other error"],
    )
    def test_get_device_info_no_fallback(self, sn: str | None, reply: bytes) -> None:
        """Only the known SK-101 rejection with a serial permits a retry."""
        response, sock = self._get_device_info(sn, [reply])
        assert response == bytearray(reply)
        sock.sendall.assert_called_once_with(bytes(DEVICE_INFO_MSG))

    @pytest.mark.parametrize("exception", [TimeoutError, OSError])
    def test_get_device_info_errors(
        self,
        exception: type[Exception],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test timeout and socket errors return an empty response."""
        sock = MagicMock()
        sock.connect.side_effect = exception
        mock_socket = MagicMock()
        mock_socket.__enter__.return_value = sock
        with (
            patch("midealan.discover.socket.socket", return_value=mock_socket),
            caplog.at_level(logging.DEBUG, logger="midealan.discover"),
        ):
            assert get_device_info(DEVICE_IP, DEVICE_PORT, "SN") == bytearray(0)
            assert caplog.records[0].levelno == logging.WARNING
            failure = caplog.messages[0]
            caplog.clear()
            assert not probe_legacy_login(DEVICE_IP, DEVICE_PORT)
            assert failure in caplog.messages
            assert all(record.levelno == logging.DEBUG for record in caplog.records)


def _mock_ip(
    ip: str,
    network_prefix: int = 24,
    *,
    is_ipv4: bool = True,
) -> MagicMock:
    """Build an ifaddr IP mock."""
    mock = MagicMock()
    mock.is_IPv4 = is_ipv4
    mock.ip = ip
    mock.network_prefix = network_prefix
    return mock


def test_enum_all_broadcast() -> None:
    """Test enumerating broadcast addresses of all adapters."""
    adapter = MagicMock()
    adapter.ips = [
        _mock_ip("192.168.1.5"),  # valid
        _mock_ip("192.168.1.6"),  # same network: duplicate broadcast
        _mock_ip("10.0.0.1", network_prefix=8),  # valid
        _mock_ip("127.0.0.1", network_prefix=8),  # loopback
        _mock_ip("169.254.1.1", network_prefix=16),  # link local
        _mock_ip("8.8.8.8"),  # not private
        _mock_ip("192.168.2.1", network_prefix=32),  # prefix too long
        _mock_ip("fe80::1", is_ipv4=False),  # not IPv4
    ]
    with patch(
        "midealan.discover.ifaddr.get_adapters",
        return_value=[adapter],
    ):
        assert enum_all_broadcast() == ["192.168.1.255", "10.255.255.255"]
