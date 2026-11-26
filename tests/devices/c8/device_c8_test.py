"""Test c8 device."""

from unittest.mock import Mock

import pytest

from midealan.const import ProtocolVersion
from midealan.devices import device_selector
from midealan.devices.c8 import DeviceAttributes, MideaAppliance, MideaC8Device
from midealan.exceptions import SocketException, ValueOutOfRange, ValueWrongType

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
        (
            STATUS_MANUAL_LATER,
            DeviceAttributes.mode,
            "none",
            _live_command("00 ", "05 29 ", "12 1a 1a 0f 00 ", "d1"),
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


def test_manual_setpoint_clears_mode_and_turbo() -> None:
    """A preset or turbo would make the appliance ignore the setpoint."""
    device = _make_device(STATUS_TURBO)

    device.set_attribute(DeviceAttributes.target_temperature, 3)

    assert _control(device) == (0, 3, 0)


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


def test_turbo_off_restores_setpoint_and_mode() -> None:
    """The values from before turbo are sent back."""
    device = _make_device(STATUS_BEER)

    device.set_attribute(DeviceAttributes.turbo, True)
    device.process_message(STATUS_TURBO)
    device.set_attribute(DeviceAttributes.turbo, True)
    device.set_attribute(DeviceAttributes.turbo, False)

    assert _control(device) == (0, 0x84, 0x08)


def test_turbo_started_on_the_panel_is_remembered() -> None:
    """Turbo started outside the library is restored too."""
    device = _make_device(STATUS_MANUAL, STATUS_TURBO)

    device.set_attribute(DeviceAttributes.turbo, False)

    assert _control(device) == (0, 5, 0)


def test_turbo_stopped_on_the_panel_forgets_the_previous_values() -> None:
    """After turbo ends elsewhere, turning it off changes nothing else."""
    device = _make_device(STATUS_MANUAL, STATUS_TURBO, STATUS_BEER)

    device.set_attribute(DeviceAttributes.turbo, False)

    assert _control(device) == (0, 0x84, 0x08)
    assert device._before_turbo is None


def test_turbo_off_without_previous_values() -> None:
    """With nothing remembered only the turbo flag is cleared."""
    device = _make_device(STATUS_TURBO)

    device.set_attribute(DeviceAttributes.turbo, False)

    assert _control(device) == (0, 0x84, 0)


def test_turbo_ended_while_disconnected_is_forgotten() -> None:
    """The first status of a connection without turbo drops the old values."""
    device = _make_device(STATUS_MANUAL, STATUS_TURBO)

    device.close_socket()
    device.process_message(STATUS_BEER)

    assert device._before_turbo is None


def test_turbo_off_when_already_off_restores_nothing() -> None:
    """An unconfirmed turbo does not bring back old values later."""
    device = _make_device(STATUS_MANUAL)
    device.set_attribute(DeviceAttributes.turbo, True)
    device.process_message(STATUS_BEER)
    _advance(device, 5)

    device.set_attribute(DeviceAttributes.turbo, False)

    assert _control(device) == (0, 0x84, 0x08)


def test_quick_controls_build_on_each_other() -> None:
    """A second control must not undo one that has no reply yet."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.target_temperature, 8)
    device.set_attribute(DeviceAttributes.turbo, True)
    first = _sent(device, 0)
    assert _control(device) == (1, 8, 0)

    # A report from before the controls does not replace them.
    device.process_message(STATUS_MANUAL)
    # The reply to the first control still leaves the second one pending.
    device.process_message(first)
    device.set_attribute(DeviceAttributes.turbo, True)
    assert _control(device) == (1, 8, 0)


def test_replies_end_the_pending_control() -> None:
    """After every reply the reported status is the base again."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.target_temperature, 8)
    device.process_message(_sent(device))
    device.process_message(STATUS_BEER)
    device.set_attribute(DeviceAttributes.turbo, True)

    assert _control(device) == (1, 0x84, 0x08)


def test_control_without_reply_expires() -> None:
    """A lost reply does not keep an old control as the base."""
    device = _make_device(STATUS_MANUAL)

    device.set_attribute(DeviceAttributes.target_temperature, 8)
    device.process_message(STATUS_BEER)
    _advance(device, 5)
    device.set_attribute(DeviceAttributes.turbo, True)

    assert _control(device) == (1, 0x84, 0x08)


def test_failed_send_records_nothing() -> None:
    """A control that was not sent leaves no trace."""
    device = _make_device(STATUS_MANUAL)
    device.build_send = Mock(side_effect=SocketException)  # type: ignore[method-assign]

    with pytest.raises(SocketException):
        device.set_attribute(DeviceAttributes.turbo, True)

    assert device._pending_body is None
    assert device._pending_count == 0
    assert device._before_turbo is None


def test_disconnect_discards_connection_state() -> None:
    """Controls wait for a status from the new connection."""
    device = _make_device(STATUS_MANUAL, LOADS_COMPRESSOR, COUNTERS_FOUR_DAYS)
    device.set_attribute(DeviceAttributes.target_temperature, 8)

    device.close_socket()
    device.set_attribute(DeviceAttributes.target_temperature, 9)

    assert _sent_count(device) == 1
    assert device._pending_body is None
    assert device._counters_base is None
    assert device._loads_pushed_at is None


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
