"""Midea lan c8 (beverage cooler) messages.

No Lua protocol is published for this appliance type, so the layout below was
reverse engineered from the LAN traffic of an MDRX150FGGGL03 (subtype 56) and
confirmed with live commands:
https://github.com/wuwentao/midea_ac_lan/issues/1051

Offsets are relative to the message body, so ``body[0]`` is the body type.
"""

from midealan.const import DeviceType
from midealan.message import (
    ListTypes,
    MessageBody,
    MessageRequest,
    MessageResponse,
    MessageType,
)

# The 0xA0 reply reports protocol version 0, but only version 1 was tested.
C8_PROTOCOL_VERSION = 1

# Body types.
STATUS_BODY_TYPE = 0x20  # query, set and set reply
STATUS_PUSH_BODY_TYPE = 0x22  # pushed on every change
TEMPERATURE_BODY_TYPE = 0x21
LOADS_BODY_TYPE = 0x24
COUNTERS_BODY_TYPE = 0x18
RAW_SENSORS_BODY_TYPE = 0x04

# A control message is the whole status body echoed back, so it is only built
# from a status of the known length.
STATUS_BODY_LENGTH = 90

# Status body (0x20 / 0x22).
TURBO_BYTE = 1
TURBO_ON = 0x01
SETPOINT_CELSIUS_BYTE = 7  # sign-magnitude
SETPOINT_FAHRENHEIT_BYTE = 8
MODE_BYTE = 31  # one-hot
SIGN_BIT = 0x80
MAGNITUDE_MASK = 0x7F
MODE_NONE = 0x00
MODES: dict[int, str] = {
    MODE_NONE: "none",  # manual setpoint
    0x01: "red_wine",  # +16 °C
    0x02: "white_wine",  # +9 °C
    0x04: "sparkling",  # +6 °C
    0x08: "beer",  # -4 °C
}
# Setpoint the appliance takes by itself in each preset and in turbo.
MODE_SETPOINTS: dict[int, int] = {0x01: 16, 0x02: 9, 0x04: 6, 0x08: -4}
TURBO_SETPOINT = -4

# Temperature body (0x21).
COMPRESSOR_LEVEL_BYTE = 18
LIGHT_BYTE = 20
LIGHT_ON = 0x80
AMBIENT_TEMPERATURE_BYTE = 25
CABINET_TEMPERATURE_BYTE = 27  # sensor used by the thermostat
TEMPERATURE_OFFSET = 100
TEMPERATURE_SCALE = 2

# Loads body (0x24).
LOADS_BYTE = 1
COMPRESSOR_ON = 0x01
FAN_ON = 0x02

# Counters body (0x18): 3-byte little-endian counters, reset on power loss.
UPTIME_BYTE = 3  # seconds
COMPRESSOR_ENERGY_BYTE = 9  # Wh, compressor only
DEFROST_TIME_BYTE = 15  # seconds of the defrost heater
AUX_LOAD_TIME_BYTE = 21  # seconds of an auxiliary load without a status bit
FAN_TIME_BYTE = 27  # seconds
LIGHT_TIME_BYTE = 33  # seconds
COUNTER_WIDTH = 3

# Raw sensors body (0x04): 10-bit ADC readings of the three NTC sensors.
CABINET_RAW_BYTE = 1
DEFROST_RAW_BYTE = 9
AMBIENT_RAW_BYTE = 13
RAW_WIDTH = 2

STATUS_MIN_LENGTH = MODE_BYTE + 1
TEMPERATURE_MIN_LENGTH = CABINET_TEMPERATURE_BYTE + 1
LOADS_MIN_LENGTH = LOADS_BYTE + 1
COUNTERS_MIN_LENGTH = LIGHT_TIME_BYTE + COUNTER_WIDTH
RAW_SENSORS_MIN_LENGTH = AMBIENT_RAW_BYTE + RAW_WIDTH

type C8Value = bool | int | float | str | None


def encode_setpoint(celsius: int) -> int:
    """Encode a setpoint in degrees Celsius as sign-magnitude.

    Returns
    -------
        The byte stored in the status body.

    """
    return celsius if celsius >= 0 else SIGN_BIT | -celsius


def decode_setpoint(raw: int) -> int:
    """Decode a sign-magnitude setpoint.

    Returns
    -------
        The setpoint in degrees Celsius.

    """
    magnitude = raw & MAGNITUDE_MASK
    return -magnitude if raw & SIGN_BIT else magnitude


def celsius_to_fahrenheit_byte(celsius: int) -> int:
    """Return the Fahrenheit mirror the appliance keeps next to the setpoint.

    Returns
    -------
        The setpoint in whole degrees Fahrenheit.

    """
    return round(celsius * 9 / 5 + 32)


def _little_endian(body: bytearray, start: int, width: int) -> int:
    return int.from_bytes(body[start : start + width], "little")


class MessageC8Base(MessageRequest):
    """C8 message base."""

    def __init__(
        self,
        protocol_version: int,
        message_type: MessageType,
        body_type: int,
    ) -> None:
        """Initialize C8 message base."""
        super().__init__(
            device_type=DeviceType.C8,
            protocol_version=protocol_version,
            message_type=message_type,
            body_type=ListTypes(body_type),
        )

    @property
    def _body(self) -> bytearray:
        raise NotImplementedError


# Each query has its own class because the base device records unsupported
# queries by class name.
class MessageQueryBase(MessageC8Base):
    """C8 query with an empty body after the body type."""

    query_body_type: int

    def __init__(self, protocol_version: int) -> None:
        """Initialize C8 query."""
        super().__init__(protocol_version, MessageType.query, self.query_body_type)

    @property
    def _body(self) -> bytearray:
        return bytearray()


class MessageQueryStatus(MessageQueryBase):
    """Query the full status."""

    query_body_type = STATUS_BODY_TYPE


class MessageQueryTemperature(MessageQueryBase):
    """Query temperatures, compressor level and interior light."""

    query_body_type = TEMPERATURE_BODY_TYPE


class MessageQueryCounters(MessageQueryBase):
    """Query the energy and run time counters."""

    query_body_type = COUNTERS_BODY_TYPE


class MessageQueryRawSensors(MessageQueryBase):
    """Query the raw sensor readings."""

    query_body_type = RAW_SENSORS_BODY_TYPE


class MessageSet(MessageC8Base):
    """Control message: a complete status body with the new values."""

    def __init__(self, protocol_version: int, status_body: bytes) -> None:
        """Initialize from a status body, whose first byte is the body type."""
        super().__init__(protocol_version, MessageType.set, STATUS_BODY_TYPE)
        self._status_body = bytearray(status_body[1:])

    @property
    def _body(self) -> bytearray:
        return self._status_body


class C8StatusBody(MessageBody):
    """Status body (0x20 / 0x22)."""

    def __init__(self, body: bytearray) -> None:
        """Parse setpoint, mode and turbo."""
        super().__init__(body)
        self.attributes: dict[str, C8Value] = {
            "target_temperature": decode_setpoint(body[SETPOINT_CELSIUS_BYTE]),
            "mode": MODES.get(body[MODE_BYTE]),
            "turbo": bool(body[TURBO_BYTE] & TURBO_ON),
        }


class C8TemperatureBody(MessageBody):
    """Temperature body (0x21)."""

    def __init__(self, body: bytearray) -> None:
        """Parse temperatures, compressor level and interior light."""
        super().__init__(body)
        self.attributes: dict[str, C8Value] = {
            "current_temperature": (body[CABINET_TEMPERATURE_BYTE] - TEMPERATURE_OFFSET)
            / TEMPERATURE_SCALE,
            "ambient_temperature": (body[AMBIENT_TEMPERATURE_BYTE] - TEMPERATURE_OFFSET)
            / TEMPERATURE_SCALE,
            "compressor_level": body[COMPRESSOR_LEVEL_BYTE],
            "light": bool(body[LIGHT_BYTE] & LIGHT_ON),
        }


class C8LoadsBody(MessageBody):
    """Loads body (0x24), pushed when the compressor or the fan changes."""

    def __init__(self, body: bytearray) -> None:
        """Parse compressor and fan state."""
        super().__init__(body)
        self.attributes: dict[str, C8Value] = {
            "compressor": bool(body[LOADS_BYTE] & COMPRESSOR_ON),
            "fan": bool(body[LOADS_BYTE] & FAN_ON),
        }


class C8CountersBody(MessageBody):
    """Counters body (0x18)."""

    def __init__(self, body: bytearray) -> None:
        """Parse the energy and run time counters."""
        super().__init__(body)
        self.attributes: dict[str, C8Value] = {
            name: _little_endian(body, start, COUNTER_WIDTH)
            for name, start in (
                ("uptime", UPTIME_BYTE),
                ("compressor_energy", COMPRESSOR_ENERGY_BYTE),
                ("defrost_time", DEFROST_TIME_BYTE),
                ("aux_load_time", AUX_LOAD_TIME_BYTE),
                ("fan_time", FAN_TIME_BYTE),
                ("light_time", LIGHT_TIME_BYTE),
            )
        }


class C8RawSensorsBody(MessageBody):
    """Raw sensors body (0x04)."""

    def __init__(self, body: bytearray) -> None:
        """Parse the raw sensor readings."""
        super().__init__(body)
        self.attributes: dict[str, C8Value] = {
            name: _little_endian(body, start, RAW_WIDTH)
            for name, start in (
                ("cabinet_sensor_raw", CABINET_RAW_BYTE),
                ("defrost_sensor_raw", DEFROST_RAW_BYTE),
                ("ambient_sensor_raw", AMBIENT_RAW_BYTE),
            )
        }


class MessageC8Response(MessageResponse):
    """C8 message response."""

    def __init__(self, message: bytes) -> None:
        """Initialize C8 message response."""
        super().__init__(bytearray(message), allow_empty_body=True)
        self.attributes: dict[str, C8Value] = {}
        # Complete status body, the base of the next control message.
        self.status_body: bytes | None = None
        body = super().body
        parsed: (
            C8StatusBody
            | C8TemperatureBody
            | C8LoadsBody
            | C8CountersBody
            | C8RawSensorsBody
            | None
        ) = None
        queried = self.message_type == MessageType.query
        pushed = self.message_type == MessageType.notify1
        status = (
            self.body_type == STATUS_BODY_TYPE
            and (queried or self.message_type == MessageType.set)
        ) or (self.body_type == STATUS_PUSH_BODY_TYPE and pushed)
        if status and len(body) >= STATUS_MIN_LENGTH:
            parsed = C8StatusBody(body)
            self.status_body = bytes(body)
        elif (
            self.body_type == TEMPERATURE_BODY_TYPE
            and (queried or pushed)
            and len(body) >= TEMPERATURE_MIN_LENGTH
        ):
            parsed = C8TemperatureBody(body)
        elif (
            self.body_type == LOADS_BODY_TYPE
            and pushed
            and len(body) >= LOADS_MIN_LENGTH
        ):
            parsed = C8LoadsBody(body)
        elif (
            self.body_type == COUNTERS_BODY_TYPE
            and (queried or pushed)
            and len(body) >= COUNTERS_MIN_LENGTH
        ):
            parsed = C8CountersBody(body)
        elif (
            self.body_type == RAW_SENSORS_BODY_TYPE
            and queried
            and len(body) >= RAW_SENSORS_MIN_LENGTH
        ):
            parsed = C8RawSensorsBody(body)
        if parsed is not None:
            self.set_body(parsed)
            self.attributes = parsed.attributes
