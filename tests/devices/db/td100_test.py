"""TD100MS93ILZ LAN standby read-back and parameter tests."""

from unittest.mock import patch

import pytest

from midealan.const import DeviceType
from midealan.devices.db import MideaDBDevice
from midealan.devices.db.message import ControlAttributes as Key
from midealan.devices.db.message import (
    MessageParameters,
    MessageQuery,
    MessageStart,
    parameter_body,
)
from midealan.devices.db.td100 import (
    AIR_PROGRAMS,
    CYCLES,
    PROGRAM_OPTIONS,
    TD100Controls,
)
from midealan.message import MessageType, encode_toshiba_frame

from .device_db_test import device_args, frame, toshiba_body

MIXED = bytes.fromhex(
    "030101001f052003030102040140000020320000db58304c0000000e0a000040"
    "ffffffffffffffffffffffffffffff0101ffffffffff0000ffff08ffff",
)


@pytest.mark.parametrize(
    ("model", "sn8"),
    [("38130798", None), ("unknown", "38130798")],
)
def test_identity_and_readback(model: str, sn8: str | None) -> None:
    """Allow writes only for this model and subtype, without reservations."""
    device = MideaDBDevice(customize="", **device_args(model, 12376, sn8=sn8))
    assert len(device.get_parameter_options("program_control")) == 50
    assert "appointment_control_supported" not in device.attributes
    assert device.get_parameter_options("wash_time_control") == []
    assert device.get_parameter_options("spin_speed_control") == []
    device.process_message(frame(MIXED))
    assert device.get_parameter_options("wash_time_control") == [
        "11",
        "14",
        "19",
        "24",
        "29",
    ]
    assert device.get_parameter_options("spin_time_control") == [
        "8",
        "9",
        "10",
        "11",
        "12",
    ]
    assert device.get_attribute("error_code") == 0
    assert device.get_attribute("dryer") == 0
    assert device.get_attribute("soak_count") == 2
    assert device.get_attribute("lock") is False
    assert device.get_attribute("appointment_time") == 0
    assert device.get_attribute("rinse_count") == "2"
    assert device.get_attribute("softener_control") == "smart"
    assert device.get_attribute("drying_control") == "off"
    assert device.get_attribute("stain_control") == "off"
    with patch.object(device, "build_send") as send:
        device.set_attribute("softener_control", "l2")
        command, query = send.call_args_list
        assert isinstance(command.args[0], MessageParameters)
        assert isinstance(query.args[0], MessageQuery)
        assert device.get_attribute("softener_control") == "smart"
    for wrong in (device_args("38130798", 12377), device_args("other", 12376)):
        assert MideaDBDevice(customize="", **wrong)._controls is None


@pytest.mark.parametrize(
    ("attr", "label", "offset", "code"),
    [
        ("program_control", "blue_oxygen", 4, 164),
        ("rinse_count", "3", 6, 0x3F),
        ("drying_control", "auto_low", 6, 0xF3),
        ("softener_control", "l2", 12, 3),
        ("stain_control", "sauce", 17, 83),
        ("wash_time_control", "29", 9, 4),
        ("spin_time_control", "8", 10, 0),
        ("detergent_control", "smart", 11, 4),
        ("temperature_control", "40", 7, 4),
        ("water_level_control", "l2", 5, 2),
        ("spin_speed_control", "1000", 8, 4),
    ],
)
def test_standby_edits(attr: str, label: str, offset: int, code: int) -> None:
    """Only one field changes. Power and start stay FF."""
    controls = TD100Controls()
    controls.update(bytearray(MIXED))
    expected = parameter_body()
    expected[offset] = code
    assert controls.make_message(attr, label, 0).body == expected


def test_all_cycles() -> None:
    """Round-trip every program and verify the V2 air selector."""
    controls = TD100Controls()
    b = bytearray(MIXED)
    controls.update(b)
    for code in CYCLES:
        name = PROGRAM_OPTIONS[code]
        assert controls.make_message("program_control", name, 0).body[4] == code
        b[4] = code
        assert controls.update(b)[Key.program_control] == name
    for code, name in AIR_PROGRAMS.items():
        expected = parameter_body(54)
        expected[4] = 21
        expected[22] = 2
        expected[36] = code
        assert controls.make_message("program_control", name, 0).body == expected
        b[4] = 21
        b[36] = code
        status = controls.update(b)
        assert status[Key.program_control] == name
        assert status[Key.forget_free] is None
        assert controls.options("rinse_count") == []
    assert controls.update(b[:31])[Key.program_control] is None


def test_program_restrictions() -> None:
    """Fail closed for incompatible controls, invalid time codes and faults."""
    c = TD100Controls()
    b = bytearray(MIXED)
    b[4] = 2
    b[27] = 2
    c.update(b)
    assert c.options("wash_time_control") == ["1", "2", "4", "6", "7"]
    assert c.options("spin_time_control") == []
    with pytest.raises(ValueError, match="Unsupported laundry"):
        c.make_message("spin_speed_control", "1400", 0)
    b[4] = 31
    b[26] = 83
    b[6] = 0x33
    status = c.update(b)
    assert status[Key.stain_control] == "sauce"
    assert status[Key.drying_control] == "auto_low"
    assert status[Key.rinse_count] == "3"
    assert c.options("temperature_control") == []
    assert c.options("wash_time_control") == []
    assert c.options("forget_free") == []
    b[26] = 0
    b[9] = 4
    c.update(b)
    assert c.options("wash_time_control") == []
    for offset, code in [(1, 0), (2, 2), (2, 3), (2, 6), (3, 1), (13, 2), (24, 1)]:
        b = bytearray(MIXED)
        b[offset] = code
        c.update(b)
        with pytest.raises(ValueError, match="standby"):
            c.make_message("program_control", "fast_wash", 0)


def test_forget_free_hours() -> None:
    """Enable duration edits only on a confirmed active forget-free setting."""
    c = TD100Controls()
    b = bytearray(MIXED)
    c.update(b)
    assert c.options("fresh_air_time") == []
    b[55] = 32
    c.update(b)
    assert c.options("fresh_air_time") == ["2", "4", "6", "8"]
    assert c.attributes[Key.fresh_air_time] == "8"
    for value in c.options("fresh_air_time"):
        expected = c.encode_fresh(True)
        expected[26] = int(value)
        assert c.make_message("fresh_air_time", value, 0).body == expected
    with pytest.raises(ValueError, match="duration"):
        c.make_message("fresh_air_time", "3", 0)
    b[58] = 255
    c.update(b)
    assert c.attributes[Key.fresh_air_time] is None


def test_standby_snapshot_and_fallback() -> None:
    """Keep legacy start framing and require a new snapshot after a set reply."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(MIXED))
    with patch.object(device, "build_send") as send:
        device.set_attribute("start", True)
        assert isinstance(send.call_args.args[0], MessageStart)
        ack = bytearray(MIXED)
        ack[0] = 2
        ack[2] = 2
        device.process_message(frame(ack, MessageType.set))
        assert device.get_attribute("parameter_controls_available") is False
        with pytest.raises(ValueError, match="standby"):
            device.set_attribute("softener_control", "l2")
    device.process_message(frame(MIXED))
    assert device.get_attribute("parameter_controls_available") is True
    device.process_message(
        bytes(encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())),
    )
    assert "dryer" not in device.attributes
    assert "stain_control" not in device.attributes
