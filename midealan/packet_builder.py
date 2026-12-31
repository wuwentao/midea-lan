"""Midea lan packet builder."""

from datetime import UTC, datetime
from itertools import count
from struct import Struct

from .security import LocalSecurity

_RELAY_HEADER = Struct("<2sBBHHI8s6s14x")
_RELAY_DEVICE_ID_BYTES = 6
_RELAY_TRAILER = 16
_RELAY_COMMAND = 0x20
_RELAY_SEQUENCE = count(1)


def build_relay_packet(device_id: int, frame: bytes) -> bytes:
    """Wrap plaintext UART for direct cloud relay without LAN encryption."""
    now = datetime.now(tz=UTC).astimezone()
    # The relay timestamp uses the low millisecond byte and a zero-based month.
    stamp = bytes(
        (
            (now.microsecond // 1000) & 0xFF,
            now.second,
            now.minute,
            now.hour % 12,
            now.day,
            now.month - 1,
            now.year % 100,
            now.year // 100,
        ),
    )
    size = _RELAY_HEADER.size + len(frame) + _RELAY_TRAILER
    # The API uses the full appliance ID, but the datagram stores its low six bytes.
    header = _RELAY_HEADER.pack(
        b"ZZ",
        1,
        0,
        size,
        _RELAY_COMMAND,
        next(_RELAY_SEQUENCE) & 0xFFFFFFFF,
        stamp,
        device_id.to_bytes(8, "little")[:_RELAY_DEVICE_ID_BYTES],
    )
    return header + frame + bytes(_RELAY_TRAILER)


def parse_relay_packet(device_id: int, packet: bytes) -> bytes:
    """Validate the direct relay envelope before dispatching UART bytes."""
    if len(packet) <= _RELAY_HEADER.size + _RELAY_TRAILER:
        msg = "Truncated relay reply"
        raise ValueError(msg)
    magic, version, flags, size, _, _, _, target = _RELAY_HEADER.unpack_from(packet)
    if (
        magic != b"ZZ"
        or version != 1
        or flags
        or size != len(packet)
        or target != device_id.to_bytes(8, "little")[:_RELAY_DEVICE_ID_BYTES]
    ):
        msg = "Invalid relay reply"
        raise ValueError(msg)
    return packet[_RELAY_HEADER.size : -_RELAY_TRAILER]


class PacketBuilder:
    """Packet builder."""

    def __init__(self, device_id: int, command: bytes | bytearray) -> None:
        """Initialize packet builder."""
        self.command: bytes | bytearray
        self.security = LocalSecurity()
        # aa20ac00000000000003418100ff03ff000200000000000000000000000006f274
        # Init the packet with the header data.
        self.packet = bytearray(
            [
                # 2 bytes - StaicHeader
                0x5A,
                0x5A,
                # 2 bytes - mMessageType
                0x01,
                0x11,
                # 2 bytes - PacketLenght
                0x00,
                0x00,
                # 2 bytes
                0x20,
                0x00,
                # 4 bytes - MessageId
                0x00,
                0x00,
                0x00,
                0x00,
                # 8 bytes - Date&Time
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                # 6 bytes - mDeviceID
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                # 12 bytes
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
            ],
        )
        self.packet[12:20] = self.packet_time()
        self.packet[20:28] = device_id.to_bytes(8, "little")
        self.command = command

    def finalize(self, msg_type: int = 1) -> bytes:
        """Finalize packet builder."""
        if msg_type != 1:
            self.packet[3] = 0x10
            self.packet[6] = 0x7B
        else:
            self.packet.extend(self.security.aes_encrypt(self.command))
        # PacketLenght
        self.packet[4:6] = (len(self.packet) + 16).to_bytes(2, "little")
        # Append a basic checksum data(16 bytes) to the packet
        self.packet.extend(self.encode32(self.packet))
        return bytes(self.packet)

    def encode32(self, data: bytearray) -> bytes:
        """Encode 32."""
        return self.security.encode32_data(data)

    @staticmethod
    def checksum(data: bytes) -> int:
        """Packet builder checksum."""
        return (~sum(data) + 1) & 0xFF

    @staticmethod
    def packet_time() -> bytearray:
        """Packet builder packet time."""
        t = datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S%f")[:16]
        b = bytearray()
        for i in range(0, len(t), 2):
            d = int(t[i : i + 2])
            b.insert(0, d)
        return b
