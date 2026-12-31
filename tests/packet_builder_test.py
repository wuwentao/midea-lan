"""Midea lan packet builder test."""

from datetime import UTC, datetime
from unittest.mock import patch

import pytest

from midealan.packet_builder import (
    PacketBuilder,
    build_relay_packet,
    parse_relay_packet,
)
from midealan.security import LocalSecurity


class TestPacketBuilder:
    """Test PacketBuilder."""

    def test_finalize_default(self) -> None:
        """Test finalize with the default (encrypted) message type."""
        device_id = 0x1234567890AB
        command = bytearray([0xAA, 0x20, 0xAC] + [0x00] * 10)
        builder = PacketBuilder(device_id, command)
        packet = builder.finalize()

        # static header and message type
        assert packet[:4] == bytes([0x5A, 0x5A, 0x01, 0x11])
        # declared packet length matches the final packet length
        assert int.from_bytes(packet[4:6], "little") == len(packet)
        # device id is embedded little endian
        assert packet[20:28] == device_id.to_bytes(8, "little")
        # trailing 16 bytes are the salted MD5 of the rest of the packet
        assert packet[-16:] == LocalSecurity().encode32_data(packet[:-16])
        # the encrypted command round trips back to the original command
        assert LocalSecurity().aes_decrypt(packet[40:-16]) == command

    def test_finalize_other_message_type(self) -> None:
        """Test finalize with a non-default message type."""
        builder = PacketBuilder(1, bytearray([0xAA]))
        packet = builder.finalize(msg_type=0)

        assert packet[3] == 0x10
        assert packet[6] == 0x7B
        # no encrypted command appended: header (40) + checksum (16) only
        assert len(packet) == 56
        assert int.from_bytes(packet[4:6], "little") == len(packet)
        assert packet[-16:] == LocalSecurity().encode32_data(packet[:-16])

    def test_checksum(self) -> None:
        """Test the static checksum helper."""
        # despite the bytes annotation in the source, an int is returned
        assert PacketBuilder.checksum(bytes([0x01, 0x02, 0x03])) == 0xFA
        assert PacketBuilder.checksum(b"") == 0x00

    def test_packet_time(self) -> None:
        """Test packet time is 8 reversed two-digit values."""
        packet_time = PacketBuilder.packet_time()
        assert len(packet_time) == 8
        assert all(0 <= value <= 99 for value in packet_time)


def test_direct_relay_datagram() -> None:
    """Check time, sequence and wire ID against a fixed datagram layout."""
    device_id = 0x01020304050607
    with patch("midealan.packet_builder.datetime") as clock:
        clock.now.return_value.astimezone.return_value = datetime(
            2026,
            12,
            30,
            13,
            2,
            3,
            513000,
            tzinfo=UTC,
        )
        packet = build_relay_packet(device_id, b"abc")
        next_packet = build_relay_packet(device_id, b"abc")
    assert packet[:8] == bytes.fromhex("5a5a01003b002000")
    assert (
        int.from_bytes(next_packet[8:12], "little")
        == int.from_bytes(packet[8:12], "little") + 1
    )
    assert packet[12:20] == bytes([1, 3, 2, 1, 30, 11, 26, 20])
    assert packet[20:40] == bytes.fromhex("070605040302") + bytes(14)
    assert packet[40:] == b"abc" + bytes(16)
    reply = bytes.fromhex("5a5a01003b002080") + packet[8:40] + b"xyz" + bytes(16)
    assert parse_relay_packet(device_id, reply) == b"xyz"
    for index in (0, 2, 3, 4, 20):
        bad = bytearray(reply)
        bad[index] ^= 1
        with pytest.raises(ValueError, match="Invalid relay reply"):
            parse_relay_packet(device_id, bytes(bad))
