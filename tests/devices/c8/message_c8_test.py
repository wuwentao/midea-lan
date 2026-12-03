"""Test c8 messages.

The frames were captured from an MDRX150FGGGL03 (subtype 56).
"""

import pytest

from midealan.devices.c8.message import (
    STATUS_BODY_LENGTH,
    MessageC8Base,
    MessageC8Response,
    MessageQueryCounters,
    MessageQueryRawSensors,
    MessageQueryStatus,
    MessageQueryTemperature,
    MessageSet,
    celsius_to_fahrenheit_byte,
    decode_setpoint,
    encode_setpoint,
)
from midealan.message import MessageType


def _zeros(count: int) -> str:
    return "00 " * count


def frame(hex_string: str) -> bytes:
    """Convert a captured frame written as spaced hex."""
    return bytes.fromhex(hex_string.replace(" ", ""))


def _status(prefix: str, setpoint: str, tail: str, checksum: str) -> bytes:
    return frame(
        prefix + _zeros(5) + setpoint + _zeros(14) + tail + _zeros(58) + checksum,
    )


_PUSH = "aa 64 c8 ac 00 00 {} 00 00 04 22 "
_QUERY_REPLY = "aa 64 c8 ac 00 00 00 00 00 03 20 "

STATUS_WINE = _status(
    _PUSH.format("ed") + "00 ",
    "10 3d ",
    "03 02 17 41 14 39 0c 0f 01 ",
    "02",
)
STATUS_BEER = _status(
    _PUSH.format("e8") + "00 ",
    "84 19 ",
    "03 02 17 41 14 32 27 0f 08 ",
    "9c",
)
STATUS_TURBO = _status(
    _PUSH.format("e4") + "01 ",
    "84 19 ",
    "03 02 17 41 14 2d 24 0f 00 ",
    "af",
)
STATUS_SPARKLING = _status(
    _PUSH.format("ee") + "00 ",
    "06 2b ",
    "03 02 17 41 14 39 19 0f 04 ",
    "0d",
)
STATUS_WHITE_WINE = _status(
    _PUSH.format("ef") + "00 ",
    "09 30 ",
    "03 02 17 41 14 39 1f 0f 02 ",
    "00",
)
STATUS_MANUAL = _status(
    _QUERY_REPLY + "00 ",
    "05 29 ",
    "03 02 17 41 12 10 2e 0f 00 ",
    "1b",
)
STATUS_MANUAL_LATER = _status(
    _QUERY_REPLY + "00 ",
    "05 29 ",
    "03 02 17 41 12 1a 1a 0f 00 ",
    "25",
)

TEMPERATURE_IDLE = frame(
    "aa 5e c8 96 00 00 00 00 00 03 21 00 00 00 00 05 29 "
    + _zeros(18)
    + "98 00 6e 00 00 00 00 00 00 00 03 02 "
    + _zeros(47)
    + "e7",
)
TEMPERATURE_TURBO_LIGHT = frame(
    "aa 5e c8 96 00 00 00 00 00 03 21 01 00 00 00 84 19 "
    + _zeros(11)
    + "0c 00 80 "
    + _zeros(4)
    + "9c 00 6c "
    + _zeros(7)
    + "03 02 "
    + _zeros(47)
    + "e9",
)
TEMPERATURE_STEADY = frame(
    "aa 5e c8 96 00 00 00 00 00 03 21 00 00 00 00 04 27 "
    + _zeros(11)
    + "06 00 00 "
    + _zeros(4)
    + "9c 00 82 "
    + _zeros(7)
    + "03 02 "
    + _zeros(47)
    + "cc",
)

LOADS_COMPRESSOR = frame("aa 0e c8 c6 00 00 b1 00 00 04 24 01 00 00 8a")
LOADS_OFF = frame("aa 0e c8 c6 00 00 b0 00 00 04 24 00 00 00 8c")
LOADS_FAN = frame("aa 0e c8 c6 00 00 b5 00 00 04 24 02 00 00 85")
LOADS_BOTH = frame("aa 0e c8 c6 00 00 02 00 00 04 24 03 00 00 37")

COUNTERS_FOUR_DAYS = frame(
    "aa 35 c8 fd 00 00 00 00 00 03 18 00 01 a2 39 05 00 0a b1 8c 07 00 00 "
    "15 08 b9 18 00 00 29 0e 19 56 04 00 36 01 48 17 03 00 3c 02 88 "
    + _zeros(9)
    + "c5",
)
# The same query, 25 s later.
COUNTERS_FOUR_DAYS_LATER = frame(
    "aa 35 c8 fd 00 00 00 00 00 03 18 00 01 bb 39 05 00 0a b1 8d 07 00 00 "
    "15 08 b9 18 00 00 29 0e 32 56 04 00 36 01 62 17 03 00 3c 02 88 "
    + _zeros(9)
    + "78",
)


def _counters_push(counters: str, checksum: str) -> bytes:
    return frame(
        "aa 3b c8 f3 00 00 " + counters + _zeros(16) + checksum,
    )


# Pushes every 10 minutes around a defrost, as (minute, frame).
COUNTERS_DEFROST = (
    (
        0,
        _counters_push(
            "73 00 00 04 18 00 01 c3 56 00 00 0a b8 86 00 00 00 15 08 3c 00 00 00 "
            "29 0e 2b 44 00 00 36 01 69 32 00 00 3c 02 ",
            "0a",
        ),
    ),
    (
        10,
        _counters_push(
            "76 00 00 04 18 00 01 1b 59 00 00 0a b3 86 00 00 00 15 08 3c 00 00 00 "
            "29 0e 83 46 00 00 36 01 99 32 00 00 3c 02 ",
            "27",
        ),
    ),
    (
        20,
        _counters_push(
            "7a 00 00 04 18 00 01 72 5b 00 00 0a b8 87 00 00 00 15 08 8f 02 00 00 "
            "29 0e 8c 46 00 00 36 01 ed 34 00 00 3c 02 ",
            "10",
        ),
    ),
    (
        30,
        _counters_push(
            "7c 00 00 04 18 00 01 cb 5d 00 00 0a b6 87 00 00 00 15 08 e7 04 00 00 "
            "29 0e da 48 00 00 36 01 e0 36 00 00 3c 02 ",
            "16",
        ),
    ),
    (
        40,
        _counters_push(
            "7f 00 00 04 18 00 01 23 60 00 00 0a b1 8a 00 00 00 15 08 26 06 00 00 "
            "29 0e 32 4b 00 00 36 01 62 37 00 00 3c 02 ",
            "9b",
        ),
    ),
    (
        50,
        _counters_push(
            "82 00 00 04 18 00 01 7b 62 00 00 0a b7 92 00 00 00 15 08 26 06 00 00 "
            "29 0e 8a 4d 00 00 36 01 ba 39 00 00 3c 02 ",
            "7c",
        ),
    ),
)

RAW_SENSORS = frame(
    "aa 31 c8 f9 00 00 00 00 00 03 04 12 02 "
    + _zeros(6)
    + "5e 01 00 01 f5 01 "
    + _zeros(24)
    + "9d",
)

CAPTURED_FRAMES = (
    STATUS_WINE,
    STATUS_BEER,
    STATUS_TURBO,
    STATUS_SPARKLING,
    STATUS_WHITE_WINE,
    STATUS_MANUAL,
    STATUS_MANUAL_LATER,
    TEMPERATURE_IDLE,
    TEMPERATURE_TURBO_LIGHT,
    TEMPERATURE_STEADY,
    LOADS_COMPRESSOR,
    LOADS_OFF,
    LOADS_FAN,
    LOADS_BOTH,
    COUNTERS_FOUR_DAYS,
    COUNTERS_FOUR_DAYS_LATER,
    *(data for _, data in COUNTERS_DEFROST),
    RAW_SENSORS,
)


def report(body: bytes, message_type: int = MessageType.query) -> bytes:
    """Wrap a body in a c8 response frame."""
    data = bytearray(
        [0xAA, 10 + len(body), 0xC8, 0, 0, 0, 0, 0, 0, message_type],
    )
    data.extend(body)
    data.append(-sum(data[1:]) & 0xFF)
    return bytes(data)


@pytest.mark.parametrize("data", CAPTURED_FRAMES)
def test_captured_frames_are_intact(data: bytes) -> None:
    """The length byte and checksum of every fixture must match."""
    assert data[1] + 1 == len(data)
    assert sum(data[1:]) & 0xFF == 0


@pytest.mark.parametrize(
    ("data", "setpoint", "mode", "turbo"),
    [
        (STATUS_WINE, 16, "red_wine", False),
        (STATUS_BEER, -4, "beer", False),
        (STATUS_TURBO, -4, "none", True),
        (STATUS_SPARKLING, 6, "sparkling", False),
        (STATUS_WHITE_WINE, 9, "white_wine", False),
        (STATUS_MANUAL, 5, "none", False),
    ],
)
def test_status(data: bytes, setpoint: int, mode: str, turbo: bool) -> None:
    """Status pushes and query replies are parsed."""
    message = MessageC8Response(data)

    assert message.attributes == {
        "target_temperature": setpoint,
        "mode": mode,
        "turbo": turbo,
    }
    assert message.status_body == data[10:-1]
    assert len(message.status_body) == STATUS_BODY_LENGTH


def test_unknown_mode_byte() -> None:
    """A mode byte outside the known set has no name."""
    body = bytearray(STATUS_MANUAL[10:-1])
    body[31] = 0x10

    assert MessageC8Response(report(bytes(body))).attributes["mode"] is None


@pytest.mark.parametrize(
    ("data", "expected"),
    [
        (TEMPERATURE_IDLE, (5.0, 26.0, 0, False)),
        (TEMPERATURE_TURBO_LIGHT, (4.0, 28.0, 12, True)),
        (TEMPERATURE_STEADY, (15.0, 28.0, 6, False)),
    ],
)
def test_temperature(data: bytes, expected: tuple[float, float, int, bool]) -> None:
    """Temperatures, compressor level and light are parsed."""
    message = MessageC8Response(data)

    assert message.attributes == dict(
        zip(
            (
                "current_temperature",
                "ambient_temperature",
                "compressor_level",
                "light",
            ),
            expected,
            strict=True,
        ),
    )
    assert message.status_body is None


@pytest.mark.parametrize(
    ("data", "compressor", "fan"),
    [
        (LOADS_COMPRESSOR, True, False),
        (LOADS_OFF, False, False),
        (LOADS_FAN, False, True),
        (LOADS_BOTH, True, True),
    ],
)
def test_loads(data: bytes, compressor: bool, fan: bool) -> None:
    """Compressor and fan pushes are parsed."""
    assert MessageC8Response(data).attributes == {
        "compressor": compressor,
        "fan": fan,
    }


def test_counters() -> None:
    """Energy and run time counters are parsed."""
    assert MessageC8Response(COUNTERS_FOUR_DAYS).attributes == {
        "uptime": 342434,
        "compressor_energy": 1932,
        "defrost_time": 6329,
        "aux_load_time": 284185,
        "fan_time": 202568,
        "light_time": 136,
    }


def test_raw_sensors() -> None:
    """Raw sensor readings are parsed."""
    assert MessageC8Response(RAW_SENSORS).attributes == {
        "cabinet_sensor_raw": 530,
        "defrost_sensor_raw": 350,
        "ambient_sensor_raw": 501,
    }


@pytest.mark.parametrize(
    ("body_type", "message_type", "length"),
    [
        (None, MessageType.query, 0),
        (0x20, MessageType.notify1, 90),
        (0x22, MessageType.query, 90),
        (0x20, MessageType.query, 31),
        (0x21, MessageType.set, 84),
        (0x21, MessageType.query, 27),
        (0x24, MessageType.query, 4),
        (0x24, MessageType.notify1, 1),
        (0x18, MessageType.set, 43),
        (0x18, MessageType.query, 35),
        (0x04, MessageType.notify1, 39),
        (0x04, MessageType.query, 14),
        (0x99, MessageType.query, 40),
    ],
)
def test_ignored_reports(
    body_type: int | None,
    message_type: int,
    length: int,
) -> None:
    """Unexpected message types, short bodies and unknown bodies are ignored."""
    body = b"" if body_type is None else bytes([body_type]) + bytes(length - 1)
    message = MessageC8Response(report(body, message_type))

    assert message.attributes == {}
    assert message.status_body is None


@pytest.mark.parametrize(
    ("celsius", "raw", "fahrenheit"),
    [(-4, 0x84, 25), (-2, 0x82, 28), (0, 0x00, 32), (5, 0x05, 41), (16, 0x10, 61)],
)
def test_setpoint_encoding(celsius: int, raw: int, fahrenheit: int) -> None:
    """Setpoints are sign-magnitude with a Fahrenheit mirror."""
    assert encode_setpoint(celsius) == raw
    assert decode_setpoint(raw) == celsius
    assert celsius_to_fahrenheit_byte(celsius) == fahrenheit


@pytest.mark.parametrize(
    ("query", "body_type"),
    [
        (MessageQueryStatus, 0x20),
        (MessageQueryTemperature, 0x21),
        (MessageQueryCounters, 0x18),
        (MessageQueryRawSensors, 0x04),
    ],
)
def test_queries(query: type[MessageQueryStatus], body_type: int) -> None:
    """Queries carry only the body type."""
    data = query(1).serialize()

    assert data[2] == 0xC8
    assert data[9] == MessageType.query
    assert data[10:-1] == bytes([body_type])


def test_status_query_frame() -> None:
    """The status query matches the frame sent to the appliance."""
    assert MessageQueryStatus(1).serialize() == frame(
        "aa 0b c8 00 00 00 00 00 01 03 20 09",
    )


def test_set_message_echoes_the_status_body() -> None:
    """A control carries the status body after its own body type byte."""
    body = STATUS_MANUAL[10:-1]

    assert MessageSet(1, body).serialize()[10:-1] == body


def test_base_body_is_abstract() -> None:
    """The base class has no body of its own."""
    message = MessageC8Base(1, MessageType.query, 0x20)

    with pytest.raises(NotImplementedError):
        _ = message.body
