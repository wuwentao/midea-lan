"""Midea lan B3 message."""

from midealan.const import MAX_BYTE_VALUE, DeviceType
from midealan.message import (
    ListTypes,
    MessageBody,
    MessageRequest,
    MessageResponse,
    MessageType,
)

X21_BOTTOM_COMPARTMENT_REMAINING_BYTE = 18
X21_MIDDLE_COMPARTMENT_REMAINING_BYTE = 19
X21_TOP_COMPARTMENT_REMAINING_BYTE = 17
X31_BOTTOM_COMPARTMENT_REMAINING_BYTE = 24
X31_MIDDLE_COMPARTMENT_REMAINING_BYTE = 25
X31_TOP_COMPARTMENT_REMAINING_BYTE = 23

# Control frame (MessageType.set / ListTypes.X21) byte offsets relative to
# MessageSet._body (body[0] is the body_type 0x21, so _body[0] == body[1]).
# Verified against lua/0xB3/T_0000_B3_0090Q15S_2022012701.lua
# (assembleByteFromControlJson) and live V3 frames from model 0090Q15S.
CONTROL_UNSET = 0xFF  # 0xFF means "leave this byte unchanged" on the appliance
CONTROL_BODY_LENGTH = 19  # msgBytes[12..30] of the Lua control frame
TOP_STATUS_BYTE = 0
TOP_MODE_BYTE = 1
BOTTOM_STATUS_BYTE = 5
BOTTOM_MODE_BYTE = 6
MIDDLE_STATUS_BYTE = 11
MIDDLE_MODE_BYTE = 12
LOCK_BYTE = 10

# Work-status values accepted in the control frame's status bytes.
STATUS_CODES: dict[str, int] = {
    "off": 0x00,
    "standby": 0x01,
    "working": 0x02,
}

# Program codes calibrated from live frames of model 0090Q15S.
# The Lua protocol only carries a raw mode byte; the human labels below are
# specific to this dish sterilizer and are exposed as select options by
# midea_ac_lan.
MODE_NAMES: dict[int, str] = {
    0x00: "off",
    0x02: "dry",
    0x03: "high_temp_disinfect",
    0x17: "clean",
    0x1A: "long_storage",
}
MODE_CODES: dict[str, int] = {name: code for code, name in MODE_NAMES.items()}


class MessageB3Base(MessageRequest):
    """B3 message base."""

    def __init__(
        self,
        protocol_version: int,
        message_type: MessageType,
        body_type: ListTypes,
    ) -> None:
        """Initialize B3 message base."""
        super().__init__(
            device_type=DeviceType.B3,
            protocol_version=protocol_version,
            message_type=message_type,
            body_type=body_type,
        )

    @property
    def _body(self) -> bytearray:
        raise NotImplementedError


class MessageQuery(MessageB3Base):
    """B3 message query."""

    def __init__(self, protocol_version: int) -> None:
        """Initialize B3 message query."""
        super().__init__(
            protocol_version=protocol_version,
            message_type=MessageType.query,
            body_type=ListTypes.X31,
        )

    @property
    def _body(self) -> bytearray:
        return bytearray([])


class MessageSet(MessageB3Base):
    """B3 control message (set / X21).

    The 19-byte body maps to ``msgBytes[12..30]`` of the Lua protocol.  Every
    byte defaults to ``0xFF`` ("unchanged") so a control frame only modifies
    the specific fields supplied in ``values``, keyed by their byte offset.
    """

    def __init__(
        self,
        protocol_version: int,
        values: dict[int, int] | None = None,
    ) -> None:
        """Initialize B3 message set with optional {offset: value} overrides."""
        super().__init__(
            protocol_version=protocol_version,
            message_type=MessageType.set,
            body_type=ListTypes.X21,
        )
        self._values = bytearray([CONTROL_UNSET] * CONTROL_BODY_LENGTH)
        for offset, value in (values or {}).items():
            if not 0 <= offset < CONTROL_BODY_LENGTH:
                msg = f"[b3] control offset out of range: {offset}"
                raise ValueError(msg)
            self._values[offset] = value

    @property
    def _body(self) -> bytearray:
        return self._values


class B3MessageBody00(MessageBody):
    """B3 message body 001."""

    def __init__(self, body: bytearray) -> None:
        """Initialize B3 message body 00."""
        super().__init__(body)
        # top
        self.top_compartment_status = body[1]
        self.top_compartment_mode = body[2]
        self.top_compartment_temperature = body[3]
        _top_hour = body[4] * 60 if body[4] != MAX_BYTE_VALUE else 0  # minutes
        _top_minutes = body[5] if body[5] != MAX_BYTE_VALUE else 0
        _top_seconds = body[6] / 60 if body[6] != MAX_BYTE_VALUE else 0  # minutes
        self.top_compartment_remaining = _top_hour + _top_minutes + _top_seconds
        # bottom
        self.bottom_compartment_status = body[10]
        self.bottom_compartment_mode = body[11]
        self.bottom_compartment_temperature = body[12]
        _bottom_hour = body[13] * 60 if body[13] != MAX_BYTE_VALUE else 0  # minutes
        _bottom_minutes = body[14] if body[14] != MAX_BYTE_VALUE else 0
        _bottom_seconds = body[15] / 60 if body[15] != MAX_BYTE_VALUE else 0  # minutes
        self.bottom_compartment_remaining = (
            _bottom_hour + _bottom_minutes + _bottom_seconds
        )
        # middle
        self.middle_compartment_status = body[19]
        self.middle_compartment_mode = body[20]
        self.middle_compartment_temperature = body[21]
        _middle_hour = body[22] * 60 if body[22] != MAX_BYTE_VALUE else 0  # minutes
        _middle_minutes = body[23] if body[23] != MAX_BYTE_VALUE else 0
        _middle_seconds = body[24] / 60 if body[24] != MAX_BYTE_VALUE else 0  # minutes
        self.middle_compartment_remaining = (
            _middle_hour + _middle_minutes + _middle_seconds
        )
        # lock
        self.lock = body[30] & 0x01 > 0  # locked
        self.bottom_compartment_door = body[30] & 0x02 > 0  # door_middlestair
        self.top_compartment_door = body[30] & 0x04 > 0  # door_upstair
        self.middle_compartment_door = body[30] & 0x08 > 0  # door_middlestair
        # preheat
        self.bottom_compartment_preheating = body[31] & 0x01 > 0
        self.top_compartment_preheating = body[31] & 0x02 > 0
        self.middle_compartment_preheating = body[31] & 0x10 > 0
        # cooling
        self.bottom_compartment_cooling = body[31] & 0x04 > 0
        self.top_compartment_cooling = body[31] & 0x08 > 0
        self.middle_compartment_cooling = body[31] & 0x20 > 0


class B3MessageBody31(MessageBody):
    """B3 message body 31."""

    def __init__(self, body: bytearray) -> None:
        """Initialize B3 message body 31."""
        super().__init__(body)
        self.top_compartment_status = body[1]
        self.top_compartment_mode = body[2]
        self.top_compartment_temperature = body[3]
        self.top_compartment_remaining = (
            body[23] * 3600
            if len(body) > X31_TOP_COMPARTMENT_REMAINING_BYTE
            and body[23] != MAX_BYTE_VALUE
            else (
                0 + body[4] * 60
                if body[4] != MAX_BYTE_VALUE
                else 0 + body[5]
                if body[5] != MAX_BYTE_VALUE
                else 0
            )
        )
        self.bottom_compartment_status = body[6]
        self.bottom_compartment_mode = body[7]
        self.bottom_compartment_temperature = body[8]
        self.bottom_compartment_remaining = (
            body[24] * 3600
            if len(body) > X31_BOTTOM_COMPARTMENT_REMAINING_BYTE
            and body[24] != MAX_BYTE_VALUE
            else (
                0 + body[9] * 60
                if body[9] != MAX_BYTE_VALUE
                else 0 + body[10]
                if body[10] != MAX_BYTE_VALUE
                else 0
            )
        )
        self.middle_compartment_status = body[17]
        self.middle_compartment_mode = body[18]
        self.middle_compartment_temperature = body[19]
        self.middle_compartment_remaining = (
            body[25] * 3600
            if len(body) > X31_MIDDLE_COMPARTMENT_REMAINING_BYTE
            and body[25] != MAX_BYTE_VALUE
            else (
                0 + body[20] * 60
                if body[20] != MAX_BYTE_VALUE
                else 0 + body[21]
                if body[21] != MAX_BYTE_VALUE
                else 0
            )
        )
        self.lock = body[11] & 0x01 > 0
        self.bottom_compartment_door = body[11] & 0x02 > 0
        self.top_compartment_door = body[11] & 0x04 > 0
        self.middle_compartment_door = body[11] & 0x10 > 0
        self.bottom_compartment_preheating = body[16] & 0x01 > 0
        self.top_compartment_preheating = body[16] & 0x02 > 0
        self.middle_compartment_preheating = body[16] & 0x10 > 0
        self.bottom_compartment_cooling = body[16] & 0x04 > 0
        self.top_compartment_cooling = body[16] & 0x08 > 0
        self.middle_compartment_cooling = body[16] & 0x20 > 0


class B3MessageBody21(MessageBody):
    """B3 message body 21."""

    def __init__(self, body: bytearray) -> None:
        """Initialize B3 message body 21."""
        super().__init__(body)
        self.top_compartment_status = body[1]
        self.top_compartment_mode = body[2]
        self.top_compartment_temperature = body[3]
        self.top_compartment_remaining = (
            body[17] * 3600
            if len(body) > X21_TOP_COMPARTMENT_REMAINING_BYTE
            and body[17] != MAX_BYTE_VALUE
            else (
                0 + body[4] * 60
                if body[4] != MAX_BYTE_VALUE
                else 0 + body[5]
                if body[5] != MAX_BYTE_VALUE
                else 0
            )
        )
        self.bottom_compartment_status = body[6]
        self.bottom_compartment_mode = body[7]
        self.bottom_compartment_temperature = body[8]
        self.bottom_compartment_remaining = (
            body[18] * 3600
            if len(body) > X21_BOTTOM_COMPARTMENT_REMAINING_BYTE
            and body[18] != MAX_BYTE_VALUE
            else (
                0 + body[9] * 60
                if body[9] != MAX_BYTE_VALUE
                else 0 + body[10]
                if body[10] != MAX_BYTE_VALUE
                else 0
            )
        )
        self.middle_compartment_status = body[12]
        self.middle_compartment_mode = body[13]
        self.middle_compartment_temperature = body[14]
        self.middle_compartment_remaining = (
            body[19] * 3600
            if len(body) > X21_MIDDLE_COMPARTMENT_REMAINING_BYTE
            and body[19] != MAX_BYTE_VALUE
            else (
                0 + body[15] * 60
                if body[15] != MAX_BYTE_VALUE
                else 0 + body[16]
                if body[16] != MAX_BYTE_VALUE
                else 0
            )
        )
        self.lock = body[11] & 0x01 > 0


class B3MessageBody24(MessageBody):
    """B3 message body 24."""

    def __init__(self, body: bytearray) -> None:
        """Initialize B3 message body 24."""
        super().__init__(body)
        self.top_compartment_status = body[5]
        self.top_compartment_mode = body[6]
        self.top_compartment_temperature = body[7]
        self.top_compartment_remaining = (
            body[8] * 60
            if body[8] != MAX_BYTE_VALUE
            else 0 + body[9]
            if body[9] != MAX_BYTE_VALUE
            else 0
        )
        self.bottom_compartment_status = body[10]
        self.bottom_compartment_mode = body[11]
        self.bottom_compartment_temperature = body[12]
        self.bottom_compartment_remaining = (
            body[13] * 60
            if body[13] != MAX_BYTE_VALUE
            else 0 + body[14]
            if body[14] != MAX_BYTE_VALUE
            else 0
        )
        self.bottom_compartment_status = body[15]
        self.bottom_compartment_mode = body[16]
        self.bottom_compartment_temperature = body[17]
        self.bottom_compartment_remaining = (
            body[18] * 60
            if body[18] != MAX_BYTE_VALUE
            else 0 + body[19]
            if body[19] != MAX_BYTE_VALUE
            else 0
        )


class MessageB3Response(MessageResponse):
    """B3 message response."""

    def __init__(self, message: bytes) -> None:
        """Initialize B3 message response."""
        super().__init__(bytearray(message))
        # body_type X31/X41
        if (
            self.message_type == MessageType.query
            and self.body_type == ListTypes.X31
            or self.message_type == MessageType.notify1
            and self.body_type == ListTypes.X41
        ):
            self.set_body(B3MessageBody31(super().body))
        # body_type X00
        elif (
            self.message_type == MessageType.query
            and self.body_type == ListTypes.X00
            or self.message_type == MessageType.notify1
            and self.body_type == ListTypes.X00
        ):
            self.set_body(B3MessageBody00(super().body))
        elif (
            self.message_type == MessageType.set
            and self.body_type == ListTypes.X21
            or self.message_type == MessageType.set
            and self.body_type == ListTypes.X24
        ):
            self.set_body(B3MessageBody21(super().body))
        self.set_attr()
