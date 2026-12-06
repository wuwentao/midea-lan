"""Test c8 device."""

from unittest.mock import Mock

import pytest

from midealan.const import ProtocolVersion
from midealan.devices import device_selector
from midealan.devices.c8 import DeviceAttributes, MideaAppliance, MideaC8Device
from midealan.exceptions import SocketException, ValueOutOfRange, ValueWrongType
from midealan.message import MessageType

from .message_c8_test import (
    COUNTERS_DEFROST,
    COUNTERS_FOUR_DAYS,
    COUNTERS_FOUR_DAYS_LATER,
    LOADS_COMPRESSOR,
    LOADS_OFF,
    STATUS_BEER,
    STATUS_MANUAL,
    STATUS_MANUAL_LATER,
    STATUS_TURBO,
    TEMPERATURE_IDLE,
    TEMPERATURE_STEADY,
    frame,
    report,
)

_SENT = "aa 64 c8 00 00 00 00 00 01 02 20 "


def _live_command(head: str, setpoint: str, tail: str, checksum: str) -> bytes:
    """Build the expected bytes of a command that was verified on the appliance."""
    return frame(
        _SENT
        + head
        + "00 " * 5
        + setpoint
        + "00 " * 14
        + "03 02 17 41 "
        + tail
        + "00 " * 58
        + checksum,
    )


def _zeros(count: int) -> str:
    return "00 " * count


# Status before and control sent, each one accepted by the appliance.
VERIFIED_CONTROLS = (
    # manual to red wine
    (
        frame(
            "aa 64 c8 ac 00 00 00 00 00 02 20 "
            + _zeros(6)
            + "02 24 "
            + _zeros(14)
            + "03 02 17 41 09 0f 0b 0f "
            + _zeros(59)
            + "51 ",
        ),
        DeviceAttributes.mode,
        "red_wine",
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 "
            + _zeros(6)
            + "02 24 "
            + _zeros(14)
            + "03 02 17 41 09 0f 0b 0f 01 "
            + _zeros(58)
            + "fb ",
        ),
    ),
    # red wine to white wine
    (
        frame(
            "aa 64 c8 ac 00 00 bb 00 00 04 22 "
            + _zeros(6)
            + "10 3d "
            + _zeros(14)
            + "03 02 17 41 09 0f 11 0f 01 "
            + _zeros(58)
            + "64 ",
        ),
        DeviceAttributes.mode,
        "white_wine",
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 "
            + _zeros(6)
            + "10 3d "
            + _zeros(14)
            + "03 02 17 41 09 0f 11 0f 03 "
            + _zeros(58)
            + "cc ",
        ),
    ),
    # white wine to sparkling
    (
        frame(
            "aa 64 c8 ac 00 00 bc 00 00 04 22 "
            + _zeros(6)
            + "09 30 "
            + _zeros(14)
            + "03 02 17 41 09 0f 17 0f 02 "
            + _zeros(58)
            + "70 ",
        ),
        DeviceAttributes.mode,
        "sparkling",
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 "
            + _zeros(6)
            + "09 30 "
            + _zeros(14)
            + "03 02 17 41 09 0f 17 0f 06 "
            + _zeros(58)
            + "d7 ",
        ),
    ),
    # sparkling to beer
    (
        frame(
            "aa 64 c8 ac 00 00 bd 00 00 04 22 "
            + _zeros(6)
            + "06 2b "
            + _zeros(14)
            + "03 02 17 41 09 0f 1d 0f 04 "
            + _zeros(58)
            + "6f ",
        ),
        DeviceAttributes.mode,
        "beer",
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 "
            + _zeros(6)
            + "06 2b "
            + _zeros(14)
            + "03 02 17 41 09 0f 1d 0f 0c "
            + _zeros(58)
            + "d3 ",
        ),
    ),
    # beer to red wine
    (
        frame(
            "aa 64 c8 ac 00 00 be 00 00 04 22 "
            + _zeros(6)
            + "84 19 "
            + _zeros(14)
            + "03 02 17 41 09 0f 23 0f 08 "
            + _zeros(58)
            + "f8 ",
        ),
        DeviceAttributes.mode,
        "red_wine",
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 "
            + _zeros(6)
            + "84 19 "
            + _zeros(14)
            + "03 02 17 41 09 0f 23 0f 09 "
            + _zeros(58)
            + "64 ",
        ),
    ),
    # red wine to beer
    (
        frame(
            "aa 64 c8 ac 00 00 bf 00 00 04 22 "
            + _zeros(6)
            + "10 3d "
            + _zeros(14)
            + "03 02 17 41 09 0f 2a 0f 01 "
            + _zeros(58)
            + "47 ",
        ),
        DeviceAttributes.mode,
        "beer",
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 "
            + _zeros(6)
            + "10 3d "
            + _zeros(14)
            + "03 02 17 41 09 0f 2a 0f 09 "
            + _zeros(58)
            + "ad ",
        ),
    ),
    # setpoint while in a preset
    (
        frame(
            "aa 64 c8 ac 00 00 c2 00 00 04 22 "
            + _zeros(6)
            + "10 3d "
            + _zeros(14)
            + "03 02 17 41 09 0f 3b 0f 01 "
            + _zeros(58)
            + "33 ",
        ),
        DeviceAttributes.target_temperature,
        12,
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 "
            + _zeros(6)
            + "0c 36 "
            + _zeros(14)
            + "03 02 17 41 09 0f 3b 0f 01 "
            + _zeros(58)
            + "af ",
        ),
    ),
    # preset while in turbo
    (
        frame(
            "aa 64 c8 ac 00 00 c5 00 00 04 22 01 00 00 00 00 00 84 19 "
            + _zeros(14)
            + "03 02 17 41 09 10 11 0f "
            + _zeros(59)
            + "09 ",
        ),
        DeviceAttributes.mode,
        "beer",
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 01 00 00 00 00 00 84 19 "
            + _zeros(14)
            + "03 02 17 41 09 10 11 0f 08 "
            + _zeros(58)
            + "75 ",
        ),
    ),
    # setpoint while in turbo
    (
        frame(
            "aa 64 c8 ac 00 00 c8 00 00 04 22 01 00 00 00 00 00 84 19 "
            + _zeros(14)
            + "03 02 17 41 09 10 23 0f "
            + _zeros(59)
            + "f4 ",
        ),
        DeviceAttributes.target_temperature,
        10,
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 01 00 00 00 00 00 0a 32 "
            + _zeros(14)
            + "03 02 17 41 09 10 23 0f "
            + _zeros(59)
            + "cc ",
        ),
    ),
    # turbo off
    (
        frame(
            "aa 64 c8 ac 00 00 cb 00 00 04 22 01 00 00 00 00 00 84 19 "
            + _zeros(14)
            + "03 02 17 41 09 10 35 0f "
            + _zeros(59)
            + "df ",
        ),
        DeviceAttributes.turbo,
        False,
        frame(
            "aa 64 c8 00 00 00 00 00 01 02 20 "
            + _zeros(6)
            + "84 19 "
            + _zeros(14)
            + "03 02 17 41 09 10 35 0f "
            + _zeros(59)
            + "5a ",
        ),
    ),
)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _make_device(*statuses: bytes) -> MideaC8Device:
    """Build a device that records what it sends instead of using the network."""
    device = MideaC8Device(
        name="c8",
        device_id=1,
        ip_address="192.0.2.1",
        port=6444,
        token="00" * 32,
        key="00" * 32,
        device_protocol=ProtocolVersion.V3,
        model="test",
        subtype=56,
        customize="",
    )
    device.build_send = Mock()  # type: ignore[method-assign]
    device._clock = _Clock()
    for status in statuses:
        device.process_message(status)
    return device


def _sent(device: MideaC8Device, index: int = -1) -> bytes:
    send = device.build_send
    assert isinstance(send, Mock)
    return bytes(send.call_args_list[index].args[0].serialize())


def _sent_count(device: MideaC8Device) -> int:
    send = device.build_send
    assert isinstance(send, Mock)
    return send.call_count


def _advance(device: MideaC8Device, now: float) -> None:
    clock = device._clock
    assert isinstance(clock, _Clock)
    clock.now = now


def _control(device: MideaC8Device, index: int = -1) -> tuple[int, int, int]:
    """Return the turbo, setpoint and mode bytes of a sent control."""
    body = _sent(device, index)[10:-1]
    return body[1], body[7], body[31]


def test_queries_use_one_class_each() -> None:
    """The base device disables unsupported queries by class name."""
    names = [type(query).__name__ for query in _make_device().build_query()]

    assert len(names) == len(set(names)) == 4


def test_preset_modes() -> None:
    """The modes are listed for selection."""
    assert _make_device().preset_modes == [
        "none",
        "red_wine",
        "white_wine",
        "sparkling",
        "beer",
    ]


def test_device_selector() -> None:
    """The device is loaded the way an application loads it."""
    device = device_selector(
        name="c8",
        device_id=1,
        device_type=0xC8,
        ip_address="192.0.2.1",
        port=6444,
        token="00",
        key="00",
        device_protocol=ProtocolVersion.V3,
        model="test",
        subtype=56,
        customize="",
        mac=None,
        serial_number=None,
    )

    assert isinstance(device, MideaAppliance)


def test_process_message() -> None:
    """Parsed values are stored and returned."""
    device = _make_device()

    status = device.process_message(STATUS_BEER)

    assert status == {"target_temperature": -4, "mode": "beer", "turbo": False}
    assert device.attributes[DeviceAttributes.mode] == "beer"
    assert device.process_message(report(bytes([0x99, 0]))) == {}


@pytest.mark.parametrize(
    ("status", "attr", "value", "expected"),
    [
        (
            STATUS_MANUAL,
            DeviceAttributes.target_temperature,
            6,
            _live_command("00 ", "06 2b ", "12 10 2e 0f 00 ", "c4"),
        ),
        (
            STATUS_MANUAL_LATER,
            DeviceAttributes.turbo,
            True,
            _live_command("01 ", "05 29 ", "12 1a 1a 0f 00 ", "d0"),
        ),
        (
            STATUS_MANUAL_LATER,
            DeviceAttributes.mode,
            "beer",
            _live_command("00 ", "05 29 ", "12 1a 1a 0f 08 ", "c9"),
        ),
        (
            STATUS_MANUAL_LATER,
            DeviceAttributes.target_temperature,
            -2,
            _live_command("00 ", "82 1c ", "12 1a 1a 0f 00 ", "61"),
        ),
    ],
)
def test_commands_verified_on_the_appliance(
    status: bytes,
    attr: str,
    value: bool | float | str,
    expected: bytes,
) -> None:
    """Controls match byte for byte the ones checked on the front panel."""
    device = _make_device(status)

    device.set_attribute(attr, value)

    assert _sent(device) == expected


@pytest.mark.parametrize(("status", "attr", "value", "expected"), VERIFIED_CONTROLS)
def test_one_field_controls_accepted_by_the_appliance(
    status: bytes,
    attr: str,
    value: bool | float | str,
    expected: bytes,
) -> None:
    """Changing only the requested field is what the appliance follows."""
    device = _make_device(status)

    device.set_attribute(attr, value)

    assert _sent(device) == expected


@pytest.mark.parametrize(
    ("status", "attr", "value"),
    [
        (STATUS_MANUAL, DeviceAttributes.target_temperature, 5),
        (STATUS_MANUAL, DeviceAttributes.mode, "none"),
        (STATUS_MANUAL, DeviceAttributes.turbo, False),
        (STATUS_BEER, DeviceAttributes.mode, "beer"),
        (STATUS_BEER, DeviceAttributes.turbo, False),
        (STATUS_TURBO, DeviceAttributes.turbo, True),
    ],
)
def test_nothing_to_change_sends_nothing(
    status: bytes,
    attr: str,
    value: bool | float | str,
) -> None:
    """A request already met is not sent."""
    device = _make_device(status)

    device.set_attribute(attr, value)

    assert _sent_count(device) == 0
    assert device._pending_body is None


@pytest.mark.parametrize("status", [STATUS_BEER, STATUS_TURBO])
def test_mode_none_leaves_preset_and_turbo(status: bytes) -> None:
    """Mode none clears the mode and turbo."""
    device = _make_device(status)

    device.set_attribute(DeviceAttributes.mode, "none")

    turbo, _, mode = _control(device)
    assert (turbo, mode) == (0, 0)


def test_fractional_setpoint_is_rounded() -> None:
    """A converted Fahrenheit value is rounded to the appliance step."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.target_temperature, -3.89)

    assert _control(device) == (0, 0x84, 0)


def test_read_only_attribute_is_ignored() -> None:
    """Only mode, setpoint and turbo are writable."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.light, True)

    assert _sent_count(device) == 0


@pytest.mark.parametrize(
    "statuses",
    [(), (report(STATUS_MANUAL[10:-2]),)],
)
def test_control_needs_a_status_of_the_known_length(
    statuses: tuple[bytes, ...],
) -> None:
    """Nothing is sent without a status, or with an unknown status layout."""
    device = _make_device(*statuses)

    device.set_attribute(DeviceAttributes.target_temperature, 5)

    assert _sent_count(device) == 0


@pytest.mark.parametrize(
    ("attr", "value", "error"),
    [
        (DeviceAttributes.turbo, 1, ValueWrongType),
        (DeviceAttributes.mode, 8, ValueWrongType),
        (DeviceAttributes.mode, "cider", ValueOutOfRange),
        (DeviceAttributes.target_temperature, True, ValueWrongType),
        (DeviceAttributes.target_temperature, "5", ValueWrongType),
        (DeviceAttributes.target_temperature, -5, ValueOutOfRange),
        (DeviceAttributes.target_temperature, 19, ValueOutOfRange),
    ],
)
def test_invalid_values(
    attr: str,
    value: bool | float | str,
    error: type[Exception],
) -> None:
    """Invalid values raise and nothing is sent."""
    device = _make_device(STATUS_MANUAL)

    with pytest.raises(error):
        device.set_attribute(attr, value)

    assert _sent_count(device) == 0


def test_second_control_builds_on_the_expected_state() -> None:
    """Before the reply, the next control follows what the first one does."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.mode, "red_wine")
    device.set_attribute(DeviceAttributes.mode, "white_wine")
    # Red wine is expected to be on, so white wine is added to it.
    assert _control(device) == (0, 16, 0x03)

    device.set_attribute(DeviceAttributes.mode, "beer")
    assert _control(device) == (0, 9, 0x0A)


@pytest.mark.parametrize(
    ("attr", "value", "expected"),
    [
        (DeviceAttributes.target_temperature, 8, (0, 8, 0)),
        (DeviceAttributes.turbo, True, (1, 0x84, 0)),
        (DeviceAttributes.mode, "sparkling", (0, 6, 0x04)),
    ],
)
def test_expected_state_after_a_control(
    attr: str,
    value: bool | float | str,
    expected: tuple[int, int, int],
) -> None:
    """The pending state is what the appliance takes, not the bytes sent."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(attr, value)

    body = device._pending_body
    assert body is not None
    assert (body[1], body[7], body[31]) == expected


@pytest.mark.parametrize(
    ("attr", "value"),
    [(DeviceAttributes.turbo, False), (DeviceAttributes.mode, "none")],
)
def test_leaving_returns_to_the_manual_setpoint(
    attr: str,
    value: bool | float | str,
) -> None:
    """After turbo or a preset ends, the last manual setpoint is expected."""
    device = _make_device(STATUS_MANUAL, STATUS_TURBO)

    device.set_attribute(attr, value)
    # Asking again changes nothing while the reply is pending.
    device.set_attribute(attr, value)

    assert _sent_count(device) == 1
    assert device._pending_body is not None
    assert device._pending_body[7] == 5


def test_leaving_without_a_known_manual_setpoint() -> None:
    """Connected while in turbo, the manual setpoint is not known yet."""
    device = _make_device(STATUS_TURBO)

    device.set_attribute(DeviceAttributes.turbo, False)

    assert _control(device) == (0, 0x84, 0)
    assert device._pending_body is not None
    assert device._pending_body[7] == 0x84
    # Asking again changes nothing while the reply is pending.
    device.set_attribute(DeviceAttributes.turbo, False)
    assert _sent_count(device) == 1
    assert device._pending_guess


def test_unknown_manual_setpoint_reply_uses_the_reported_temperature() -> None:
    """A turbo-off reply can reveal a previously unknown manual setpoint."""
    device = _make_device(STATUS_TURBO)
    device.set_attribute(DeviceAttributes.turbo, False)

    device.process_message(report(STATUS_MANUAL[10:-1], MessageType.set))

    assert device._pending_body is None
    assert device._manual_setpoint == 5


def test_unknown_manual_setpoint_echo_waits_for_a_report() -> None:
    """A command echo cannot reveal an unknown restored setpoint."""
    device = _make_device(STATUS_TURBO)
    device.set_attribute(DeviceAttributes.turbo, False)

    status = device.process_message(_sent(device))

    assert status == {}
    assert device._pending_body is None
    assert device._status_body is None
    assert device._manual_setpoint is None
    assert device._needs_fresh_status


def test_unknown_manual_setpoint_does_not_hide_a_temperature() -> None:
    """The setpoint the appliance returns to is a guess, so -4 may be news."""
    device = _make_device(STATUS_TURBO)
    device.set_attribute(DeviceAttributes.turbo, False)

    device.set_attribute(DeviceAttributes.target_temperature, -4)

    assert _sent_count(device) == 2
    assert _control(device) == (0, 0x84, 0)
    assert not device._pending_guess


def test_manual_setpoint_follows_a_pending_temperature() -> None:
    """A temperature sent before the reply is the one the appliance returns to."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.target_temperature, 8)
    device.set_attribute(DeviceAttributes.mode, "beer")
    device.set_attribute(DeviceAttributes.mode, "none")
    assert device._pending_body is not None
    assert device._pending_body[7] == 8

    # The old temperature is not already set, so it is sent.
    device.set_attribute(DeviceAttributes.target_temperature, 5)

    assert _sent_count(device) == 4
    assert _control(device)[1] == 5


def test_report_before_the_replies_keeps_the_pending_setpoint() -> None:
    """A report that may predate the controls does not replace their setpoint."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 8)

    device.process_message(STATUS_MANUAL)
    assert device._manual_setpoint == 8

    device.process_message(_sent(device, 0))
    assert device._manual_setpoint == 8
    # With nothing pending, a report is the truth again.
    device.process_message(STATUS_MANUAL)
    assert device._manual_setpoint == 5


def test_report_after_an_expired_control_updates_the_setpoint() -> None:
    """The next report after expiration establishes the current setpoint."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 8)
    _advance(device, 5)

    device.process_message(STATUS_MANUAL)
    manual_setpoint = device._manual_setpoint
    assert manual_setpoint is None
    device.process_message(STATUS_MANUAL)

    assert device._manual_setpoint == 5
    assert device._pending_body is None


def test_replies_end_the_pending_control() -> None:
    """After every reply the reported status is the base again."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.target_temperature, 8)
    device.set_attribute(DeviceAttributes.target_temperature, 9)
    # A report from before the controls does not replace them.
    device.process_message(STATUS_MANUAL)
    device.process_message(_sent(device, 0))
    assert device._pending_body is not None
    device.process_message(_sent(device, 1))

    assert device._pending_body is None


def test_reply_at_timeout_preserves_the_ordered_queue() -> None:
    """A delayed first reply gives the remaining replies a new deadline."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 8)
    device.set_attribute(DeviceAttributes.target_temperature, 9)
    first_reply = _sent(device, 0)
    second_reply = _sent(device, 1)
    _advance(device, 5)

    device.process_message(first_reply)

    assert device._pending_count == 1
    pending = device._pending_body
    assert pending is not None
    assert pending[7] == 9

    device.process_message(second_reply)

    assert device._pending_body is None
    assert device._manual_setpoint == 9


@pytest.mark.parametrize("resulting_state", [False, True])
def test_command_echo_or_result_confirms_pending(resulting_state: bool) -> None:
    """The appliance may reply with the command or the state it produces."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.mode, "red_wine")
    expected = device._pending_body
    assert expected is not None
    reply = report(expected, MessageType.set) if resulting_state else _sent(device)

    device.process_message(reply)

    assert device._pending_body is None
    assert device._manual_setpoint == 5


def test_turbo_off_echo_publishes_the_predicted_result() -> None:
    """A turbo-off echo confirms the known restored manual setpoint."""
    device = _make_device(STATUS_MANUAL, STATUS_TURBO)
    device.set_attribute(DeviceAttributes.turbo, False)

    status = device.process_message(_sent(device))

    assert status[DeviceAttributes.target_temperature] == 5
    assert device._status_body is not None
    assert device._status_body[7] == 5
    assert device._manual_setpoint == 5
    device.set_attribute(DeviceAttributes.target_temperature, -4)
    assert _sent_count(device) == 2


def test_late_expired_reply_does_not_confirm_a_new_control() -> None:
    """A reply from an expired generation cannot clear the current request."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 8)
    old_reply = _sent(device)
    _advance(device, 5)
    # Expiration invalidates reports that may predate the old control.
    device.set_attribute(DeviceAttributes.target_temperature, 9)
    assert _sent_count(device) == 1
    device.process_message(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 9)
    new_reply = _sent(device)

    device.process_message(old_reply)

    assert device._pending_count == 1
    pending = device._pending_body
    assert pending is not None
    assert pending[7] == 9
    assert device._manual_setpoint == 9

    device.process_message(new_reply)

    assert device._pending_body is None
    assert device._manual_setpoint == 9


def test_control_without_reply_requires_a_fresh_status() -> None:
    """A stale report is not reused after an unconfirmed control expires."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.target_temperature, 8)
    device.process_message(STATUS_BEER)
    _advance(device, 5)
    device.set_attribute(DeviceAttributes.turbo, True)

    assert _sent_count(device) == 1
    assert device._status_body is None
    assert device._manual_setpoint is None

    device.process_message(STATUS_BEER)
    device.set_attribute(DeviceAttributes.turbo, True)

    assert _sent_count(device) == 2
    assert _control(device) == (1, 0x84, 0x08)


def test_mismatched_reply_at_timeout_does_not_become_the_control_base() -> None:
    """An ambiguous late set reply cannot establish the current state."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 8)
    mismatched = bytearray(STATUS_MANUAL[10:-1])
    mismatched[7] = 9
    _advance(device, 5)

    device.process_message(report(bytes(mismatched), MessageType.set))

    assert device._pending_body is None
    assert device._status_body is None
    assert device._manual_setpoint is None


def test_late_set_replies_stay_invalid_until_a_fresh_report() -> None:
    """Expired controls cannot be confirmed later by an ambiguous set reply."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 8)
    device.set_attribute(DeviceAttributes.target_temperature, 9)
    old_reply = _sent(device, 0)
    _advance(device, 5)

    device.set_attribute(DeviceAttributes.target_temperature, 7)
    device.process_message(old_reply)
    device.set_attribute(DeviceAttributes.target_temperature, 8)

    assert _sent_count(device) == 2
    assert device._status_body is None
    assert device._needs_fresh_status

    short_status = report(STATUS_MANUAL[10 : 10 + 32])
    device.process_message(short_status)
    device.process_message(old_reply)

    assert device._status_body is None
    assert device._needs_fresh_status

    device.process_message(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 8)

    assert _sent_count(device) == 3
    assert not device._needs_fresh_status


def test_late_set_reply_is_rejected_after_a_fresh_report() -> None:
    """An old set reply cannot replace a newer queried control base."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.target_temperature, 8)
    old_reply = _sent(device)
    _advance(device, 5)
    device.set_attribute(DeviceAttributes.target_temperature, 9)
    device.process_message(STATUS_MANUAL)

    status = device.process_message(old_reply)

    assert status == {}
    assert device.attributes[DeviceAttributes.target_temperature] == 5
    assert device._status_body == STATUS_MANUAL[10:-1]
    device.set_attribute(DeviceAttributes.target_temperature, 8)
    assert _sent_count(device) == 2


def test_failed_send_records_nothing() -> None:
    """A control that was not sent leaves no trace."""
    device = _make_device(STATUS_MANUAL)
    device.build_send = Mock(side_effect=SocketException)  # type: ignore[method-assign]

    with pytest.raises(SocketException):
        device.set_attribute(DeviceAttributes.turbo, True)

    assert device._pending_body is None
    assert device._pending_count == 0


def test_disconnect_discards_connection_state() -> None:
    """Controls wait for a status from the new connection."""
    device = _make_device(STATUS_MANUAL, LOADS_COMPRESSOR, COUNTERS_FOUR_DAYS)
    device.set_attribute(DeviceAttributes.target_temperature, 8)

    device.close_socket()
    device.set_attribute(DeviceAttributes.target_temperature, 9)

    assert _sent_count(device) == 1
    assert device._pending_body is None
    assert not device._needs_fresh_status
    assert device._manual_setpoint is None
    assert device._counters_base is None
    assert device._loads_pushed_at is None


def test_reconnect_does_not_reuse_a_hidden_manual_setpoint() -> None:
    """A manual temperature may change while the connection is closed."""
    device = _make_device(STATUS_MANUAL)
    device.close_socket()
    device.process_message(STATUS_TURBO)

    device.set_attribute(DeviceAttributes.turbo, False)
    device.set_attribute(DeviceAttributes.target_temperature, 5)

    assert _sent_count(device) == 2
    assert not device._pending_guess


def test_counters_around_a_defrost() -> None:
    """Growing counters tell which loads are running."""
    device = _make_device()
    seen = []

    for minute, data in COUNTERS_DEFROST:
        _advance(device, minute * 60)
        status = device.process_message(data)
        seen.append(
            (status.get("defrost"), status.get("aux_load"), status.get("fan")),
        )

    assert seen == [
        (None, None, None),
        (False, True, True),
        (True, True, True),
        (True, True, True),
        (True, True, True),
        (False, True, True),
    ]
    # 146 Wh + 16.7 W x 19850 s + 10.8 W x 1574 s
    assert device.attributes[DeviceAttributes.estimated_total_energy] == 243


def test_close_counter_reports_decide_nothing() -> None:
    """Two reports need to be at least 20 s apart."""
    device = _make_device(COUNTERS_FOUR_DAYS)

    _advance(device, 10)
    early = device.process_message(COUNTERS_FOUR_DAYS_LATER)
    _advance(device, 25)
    late = device.process_message(COUNTERS_FOUR_DAYS_LATER)

    assert "defrost" not in early
    assert (late["defrost"], late["aux_load"]) == (False, True)


def test_power_loss_restarts_the_counter_base() -> None:
    """Counters going back to zero do not mean the loads stopped."""
    device = _make_device(COUNTERS_FOUR_DAYS)

    _advance(device, 600)
    after_loss = device.process_message(COUNTERS_DEFROST[0][1])
    _advance(device, 1200)
    next_report = device.process_message(COUNTERS_DEFROST[1][1])

    assert "aux_load" not in after_loss
    assert next_report["aux_load"] is True


def test_fan_push_wins_over_an_overlapping_counter_interval() -> None:
    """The counter only decides the fan for intervals after the last push."""
    device = _make_device(COUNTERS_DEFROST[0][1])

    _advance(device, 300)
    device.process_message(LOADS_OFF)
    _advance(device, 600)
    device.process_message(COUNTERS_DEFROST[1][1])
    assert device.attributes[DeviceAttributes.fan] is False

    # The counter grew over an interval fully after the push: a push was lost.
    _advance(device, 1200)
    device.process_message(COUNTERS_DEFROST[2][1])
    assert device.attributes[DeviceAttributes.fan] is True


def test_compressor_from_level_and_pushes() -> None:
    """A recent push wins; later the level recovers from a lost one."""
    device = _make_device(TEMPERATURE_STEADY)
    assert device.attributes[DeviceAttributes.compressor] is True
    device.process_message(TEMPERATURE_IDLE)
    assert device.attributes[DeviceAttributes.compressor] is False

    device.process_message(LOADS_COMPRESSOR)
    _advance(device, 30)
    status = device.process_message(TEMPERATURE_IDLE)
    assert "compressor" not in status
    assert device.attributes[DeviceAttributes.compressor] is True

    _advance(device, 150)
    device.process_message(TEMPERATURE_IDLE)
    assert device.attributes[DeviceAttributes.compressor] is False
