"""Test DB Device."""

import asyncio
import logging
from unittest.mock import Mock, patch

import pytest

from midealan.const import DeviceType, ProtocolVersion
from midealan.device import MideaDeviceInitKwargs, SendTracker
from midealan.devices.db import DeviceAttributes, MideaDBDevice
from midealan.devices.db.message import (
    AIR_PROGRAMS,
    CYCLES,
    PROGRAM_OPTIONS,
    ControlAttributes,
    MessageParameters,
    MessagePower,
    MessageQuery,
    MessageStart,
    V66Controls,
    parameter_body,
)
from midealan.exceptions import SocketException, ValueWrongType
from midealan.message import MessageType, ToshibaMessageRequest, encode_toshiba_frame

DB_BODY = bytes.fromhex(
    "030101001f0520010300030400400000204f0000db5933b10000002d08080000"
    "02ffff000000ffffffffffffffff140101ffffffff01ff200000080000",
)
DB_RESERVED = bytes.fromhex(
    "040106001f0540060303020400427a01208a0000db5933b10000003f0c080000"
    "02ffff000000ffffffffffffffff140101ffffffff01ff200000080000",
)
# Real notify1 frames from a v41 washer-dryer (SN8 38123703, subtype 16695):
# drying status of a wash & dry cycle, then the end-of-cycle report (0405).
V41_DRYING = (
    "aa33db000000000000040401020002012101050000000000000010290000db37414c"
    "0000000403000000000000000000000000de"
)
V41_CONSUMPTION = (
    "aa33db000000000000040553017902090000ffffffffffffffffffffffffdb37414c"
    "ffffffffffffff0000000000000000000085"
)
# Real query response from the MD10L7PRO (SN8 38131780, subtype 13914),
# captured in midea_ac_lan issue #1140 (fast_wash_30, washing, dryer off).
# The device's cloud decoder reported the matching values used below.
V41_MD10L7PRO_STATUS = (
    "aa47db00000000000003"
    "0300000017022001030401000100000004010000db5a364c0000000f050000d0"
    "ffffffffffffffffffffffffffff000101ffffffffff0000ffff08ffff"
)
BASE_ARGS: MideaDeviceInitKwargs = {
    "name": "Test laundry appliance",
    "device_id": 1,
    "ip_address": "192.0.2.1",
    "port": 6444,
    "token": "00",
    "key": "00",
    "device_protocol": ProtocolVersion.V1,
    "model": "test",
    "subtype": 0,
}


def device_args(
    model: str,
    subtype: int,
    *,
    sn8: str | None = None,
) -> MideaDeviceInitKwargs:
    """Return typed connection arguments for a DB device."""
    args = BASE_ARGS.copy()
    args["model"] = model
    args["subtype"] = subtype
    if sn8 is not None:
        args["sn8"] = sn8
    return args


def frame(
    body: bytes | bytearray,
    message_type: MessageType = MessageType.query,
) -> bytes:
    """Use an identity-free header; direct decoders do not validate its checksum."""
    return bytes([0xAA] + [0] * 7 + [ProtocolVersion.V1, message_type]) + body + b"\x00"


def verified_washer(body: bytes | bytearray | None = None) -> MideaDBDevice:
    """Create the verified profile without opening a socket."""
    device = MideaDBDevice(
        customize="",
        **device_args("38131140", 13145),
    )
    if body is not None:
        device.process_message(frame(body))
    return device


def toshiba_body() -> bytearray:
    """Build a Toshiba DB base-status body."""
    body = bytearray(47)
    body[2] = 2
    body[3] = 1
    body[9] = 0x82
    body[11] = 10
    body[14] = 40
    body[18] = 0x02
    body[22] = 1
    body[23:27] = (125).to_bytes(4, "little")
    return body


class TestMideaDBDevice:
    """Test Midea DB Device."""

    device: MideaDBDevice

    @pytest.fixture(autouse=True)
    def _setup_device(self) -> None:
        """Midea DB Device setup."""
        self.device = MideaDBDevice(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="test_model",
            subtype=1,
            customize="",
        )

    def test_initial_attributes(self) -> None:
        """Test initial attributes."""
        assert self.device.attributes[DeviceAttributes.power] is False
        assert self.device.attributes[DeviceAttributes.start] is False
        assert self.device.attributes[DeviceAttributes.status] is None
        assert self.device.attributes[DeviceAttributes.mode] is None
        assert self.device.attributes[DeviceAttributes.program] is None
        assert self.device.attributes[DeviceAttributes.water_level] is None
        assert self.device.attributes[DeviceAttributes.temperature] is None
        assert self.device.attributes[DeviceAttributes.dehydration_speed] is None
        assert self.device.attributes[DeviceAttributes.wash_time] is None
        assert self.device.attributes[DeviceAttributes.dehydration_time] is None
        assert self.device.attributes[DeviceAttributes.detergent] is None
        assert self.device.attributes[DeviceAttributes.softener] is None
        assert self.device.attributes[DeviceAttributes.washing_data] == bytearray([])
        assert self.device.attributes[DeviceAttributes.progress] is None
        assert self.device.attributes[DeviceAttributes.stains] is None
        assert self.device.attributes[DeviceAttributes.time_remaining] is None
        assert self.device.attributes[DeviceAttributes.wash_time_value] is None
        assert self.device.attributes[DeviceAttributes.dehydration_time_value] is None
        assert self.device.attributes[DeviceAttributes.dirty_degree] is None

    def test_build_query(self) -> None:
        """Test build query."""
        queries = self.device.build_query()
        assert len(queries) == 1
        assert isinstance(queries[0], MessageQuery)

    @pytest.mark.parametrize(
        "identity",
        [
            {"manufacturer_code": "0008"},
            {"manufacturer_code": "0008", "cloud_name": "Toshiba Iolife"},
            {"manufacturer_code": "0008", "cloud_name": "TSmartLife"},
        ],
    )
    def test_toshiba_query_status_and_read_only_policy(
        self,
        identity: dict[str, str],
    ) -> None:
        """Select, decode, and keep the Toshiba DB profile read-only."""
        args = device_args("toshiba", 0)
        args["manufacturer_code"] = identity["manufacturer_code"]
        if "cloud_name" in identity:
            args["cloud_name"] = identity["cloud_name"]
        device = MideaDBDevice(customize="", **args)
        assert device._controls is None
        query = device.build_query()[0]
        assert isinstance(query, ToshibaMessageRequest)
        assert query.serialize() == bytes.fromhex(
            "55aacc330f0001db000000000000030000e687",
        )
        status = device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())),
        )
        assert status[DeviceAttributes.power] is True
        assert status[DeviceAttributes.status] == "power_on"
        assert status[DeviceAttributes.mode] == "wash"
        assert status[DeviceAttributes.program] == "standard"
        assert status[DeviceAttributes.wash_time] == 120
        assert DeviceAttributes.progress not in status
        assert device.attributes[DeviceAttributes.progress] is None
        assert status[DeviceAttributes.time_remaining] == 125
        with (
            patch.object(device, "build_send") as send,
            pytest.raises(ValueError, match="hardware verification"),
        ):
            device.set_attribute(DeviceAttributes.power, True)
        send.assert_not_called()

        body = toshiba_body()
        body[18] = 0x20
        status = device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, 3, body)),
        )
        assert DeviceAttributes.progress not in status
        assert device.attributes[DeviceAttributes.progress] is None

        body[9] = 30
        body[18] = 0
        status = device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, 3, body)),
        )
        assert status[DeviceAttributes.wash_time] == 30
        assert DeviceAttributes.progress not in status
        assert device.attributes[DeviceAttributes.progress] is None
        assert (
            device.process_message(
                bytes(encode_toshiba_frame(DeviceType.DB, 3, b"\x00")),
            )
            == {}
        )

    def test_toshiba_fallback_switches_only_after_valid_status(self) -> None:
        """Keep the primary protocol until a complete Toshiba status is parsed."""
        device = MideaDBDevice(customize="", **device_args("unknown", 0))
        primary = device.build_query()[0]
        assert device._is_query_response_valid(primary) is True
        fallback = device.build_query_fallback()[0]
        assert isinstance(fallback, ToshibaMessageRequest)
        invalid = encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())
        invalid[-1] ^= 1
        assert device.process_message(bytes(invalid)) == {}
        assert device._is_query_response_valid(fallback) is False
        assert isinstance(device.build_query()[0], MessageQuery)

        device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())),
        )
        assert device._is_query_response_valid(fallback) is True
        assert isinstance(device.build_query()[0], ToshibaMessageRequest)

    def test_toshiba_fallback_skips_known_non_toshiba_identity(self) -> None:
        """Do not probe Toshiba framing for an explicit different manufacturer."""
        args = device_args("known-midea", 0)
        args["manufacturer_code"] = "1234"
        device = MideaDBDevice(customize="", **args)
        assert isinstance(device.build_query()[0], MessageQuery)
        assert device.build_query_fallback() == []
        assert device.build_query_fallback_stages() == []

    @pytest.mark.parametrize(
        ("frame_type", "accepted"),
        [
            (MessageType.set, True),
            (MessageType.query, True),
            (MessageType.notify1, True),
            (MessageType.notify2, False),
        ],
    )
    def test_toshiba_base_status_frame_types(
        self,
        frame_type: MessageType,
        accepted: bool,
    ) -> None:
        """Accept only the frame types used for DB base status in the Lua protocol."""
        args = device_args("toshiba", 0)
        args["manufacturer_code"] = "0008"
        device = MideaDBDevice(customize="", **args)
        status = device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, frame_type, toshiba_body())),
        )
        assert bool(status) is accepted

    def test_toshiba_fallback_removes_incompatible_verified_controls(self) -> None:
        """Drop profile-specific Midea controls after Toshiba is selected."""
        device = verified_washer()
        controls = device._controls
        assert controls is not None
        control_attributes = set(controls.attributes)
        status = device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())),
        )
        assert device._controls is None
        assert all(status[str(attr)] is None for attr in control_attributes)
        assert all(attr not in device.attributes for attr in control_attributes)

    def test_toshiba_fallback_clears_stale_midea_progress_once(self) -> None:
        """Publish one clear when validated Toshiba traffic replaces Midea state."""
        device = MideaDBDevice(customize="", **device_args("unknown", 0))
        body = bytearray(31)
        body[0] = 0x03
        body[16] = 0x01
        device.process_message(frame(body))
        assert device.attributes[DeviceAttributes.progress] == "spin"

        status = device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())),
        )
        assert status[DeviceAttributes.progress] is None
        assert device.attributes[DeviceAttributes.progress] is None

        repeated = device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())),
        )
        assert DeviceAttributes.progress not in repeated
        assert device.attributes[DeviceAttributes.progress] is None

    @pytest.mark.parametrize(
        "message_type",
        [MessageType.query, MessageType.set],
    )
    def test_query_set_response(self, message_type: MessageType) -> None:
        """Test query/set response with mapped values."""
        header = bytearray(
            [0xAA] + ([0x0] * 7) + [ProtocolVersion.V1] + [message_type],
        )
        body = bytearray(31)
        body[0] = 0x03  # Body type
        body[1] = 0x01  # power
        body[2] = 0x02  # status start
        body[3] = 0x00  # mode normal
        body[4] = 0x02  # program fast_wash
        body[5] = 0x03  # water level High
        body[7] = 0x04  # temperature 40
        body[8] = 0x05  # dehydration speed 1200
        body[9] = 0x28  # wash time
        body[10] = 0x0A  # dehydration time
        body[11] = 0x01  # detergent
        body[12] = 0x02  # softener
        body[16] = 0x01  # progress Spin
        body[17] = 30  # time remaining low byte
        body[18] = 1  # time remaining high byte
        body[26] = 0x03  # stains
        body[27] = 0x28  # wash time value
        body[28] = 0x0A  # dehydration time value
        body[30] = 0x04  # dirty degree
        crc = bytearray([0x00])
        self.device.process_message(bytes(header + body + crc))
        assert self.device.attributes[DeviceAttributes.power] is True
        assert self.device.attributes[DeviceAttributes.start] is True
        assert self.device.attributes[DeviceAttributes.status] == "start"
        assert self.device.attributes[DeviceAttributes.mode] == "normal"
        assert self.device.attributes[DeviceAttributes.program] == "fast_wash"
        assert self.device.attributes[DeviceAttributes.water_level] == "high"
        assert self.device.attributes[DeviceAttributes.temperature] == "40"
        assert self.device.attributes[DeviceAttributes.dehydration_speed] == "1200"
        assert self.device.attributes[DeviceAttributes.wash_time] == 0x28
        assert self.device.attributes[DeviceAttributes.dehydration_time] == 0x0A
        assert self.device.attributes[DeviceAttributes.detergent] == 1
        assert self.device.attributes[DeviceAttributes.softener] == 2
        assert self.device.attributes[DeviceAttributes.washing_data] == body[3:16]
        assert self.device.attributes[DeviceAttributes.progress] == "spin"
        assert self.device.attributes[DeviceAttributes.stains] == 3
        assert self.device.attributes[DeviceAttributes.time_remaining] == 286
        assert self.device.attributes[DeviceAttributes.wash_time_value] == 0x28
        assert self.device.attributes[DeviceAttributes.dehydration_time_value] == 0x0A
        assert self.device.attributes[DeviceAttributes.dirty_degree] == 4

    def test_notify1_response_unmapped_values(self) -> None:
        """Test notify1 response with unmapped values."""
        header = bytearray(
            [0xAA] + ([0x0] * 7) + [ProtocolVersion.V1] + [MessageType.notify1],
        )
        body = bytearray(31)
        body[0] = 0x04  # Body type
        body[2] = 9  # unmapped status
        body[3] = 5  # unmapped mode
        body[4] = 0x41  # unmapped program
        body[5] = 0x06  # unmapped water level
        body[7] = 0x10  # unmapped temperature
        body[8] = 0x09  # unmapped dehydration speed
        crc = bytearray([0x00])
        self.device.process_message(bytes(header + body + crc))
        assert self.device.attributes[DeviceAttributes.power] is False
        assert self.device.attributes[DeviceAttributes.start] is False
        assert self.device.attributes[DeviceAttributes.status] == 9
        assert self.device.attributes[DeviceAttributes.mode] == 5
        assert self.device.attributes[DeviceAttributes.program] == 0x41
        assert self.device.attributes[DeviceAttributes.water_level] == 6
        assert self.device.attributes[DeviceAttributes.temperature] == 0x10
        assert self.device.attributes[DeviceAttributes.dehydration_speed] == 9
        assert self.device.attributes[DeviceAttributes.progress] == "idle"
        assert self.device.attributes[DeviceAttributes.time_remaining] is None

    def test_unexpected_response(self) -> None:
        """Test notify1 response with unexpected body type updates no attribute."""
        header = bytearray(
            [0xAA] + ([0x0] * 7) + [ProtocolVersion.V1] + [MessageType.notify1],
        )
        body = bytearray(31)
        body[0] = 0x03  # unexpected body type for notify1
        crc = bytearray([0x00])
        new_status = self.device.process_message(bytes(header + body + crc))
        assert new_status == {}

    def test_set_attribute_power(self) -> None:
        """Test set attribute power sends a power message."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power.value, True)
            mock_build_send.assert_called_once()
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, MessagePower)
            assert message.power is True

    def test_set_attribute_start(self) -> None:
        """Test set attribute start sends a start message."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.start.value, True)
            mock_build_send.assert_called_once()
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, MessageStart)
            assert message.start is True
            assert message.washing_data == bytearray([])

    @pytest.mark.parametrize("start", [True, False])
    @pytest.mark.parametrize(
        ("model", "sn8"),
        [("38124206", None), ("marketing name", "38124206")],
    )
    def test_issue_402_v41_status_and_safe_start(
        self,
        start: bool,
        model: str,
        sn8: str | None,
    ) -> None:
        """Decode MF200DWB v41 fields and keep Start/Pause settings-neutral."""
        device = MideaDBDevice(
            customize="",
            **device_args(model, 0, sn8=sn8),
        )
        device.process_message(frame(DB_BODY))
        assert device.get_attribute(DeviceAttributes.program) == "water_mixed_wash"
        assert device.get_attribute(DeviceAttributes.dryer) == 0
        assert DeviceAttributes.parameter_control_supported not in device.attributes

        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.start, start)
        assert send.call_count == 2
        message = send.call_args_list[0].args[0]
        assert isinstance(message, MessageParameters)
        assert message.body == bytes([0x02, 0xFF, int(start)]) + b"\xff" * 19
        assert isinstance(send.call_args_list[1].args[0], MessageQuery)

    def test_issue_402_rejects_invalid_start(self) -> None:
        """Reject non-boolean Start values before sending any command."""
        device = MideaDBDevice(customize="", **device_args("38124206", 0))
        with (
            patch.object(device, "build_send") as send,
            pytest.raises(ValueWrongType, match="Expected bool"),
        ):
            device.set_attribute(DeviceAttributes.start, "on")
        send.assert_not_called()

    @pytest.mark.parametrize("attr", [DeviceAttributes.start, DeviceAttributes.power])
    def test_issue_402_toshiba_fallback(self, attr: DeviceAttributes) -> None:
        """Recheck the active protocol even after recognizing MF200DWB."""
        device = MideaDBDevice(customize="", **device_args("38124206", 0))
        device.process_message(
            bytes(encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())),
        )
        with (
            patch.object(device, "build_send") as send,
            pytest.raises(ValueError, match="Toshiba"),
        ):
            device.set_attribute(attr, True)
        send.assert_not_called()

    @pytest.mark.parametrize("power", [True, False])
    def test_issue_402_preserves_power(self, power: bool) -> None:
        """Keep the original MF200DWB Power command after adding v41 status."""
        device = MideaDBDevice(customize="", **device_args("38124206", 0))
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.power, power)
        send.assert_called_once()
        message = send.call_args.args[0]
        assert isinstance(message, MessagePower)
        assert message.body == bytes([0x02, int(power)]) + b"\xff" * 20

    @pytest.mark.parametrize("start", [True, False])
    @pytest.mark.parametrize("with_status", [True, False])
    def test_issue_703_start_does_not_replay_status_flags(
        self,
        start: bool,
        with_status: bool,
    ) -> None:
        """Use the no-change start frame for the reported DB washer identity."""
        device = MideaDBDevice(
            customize="",
            **device_args("38124205", 298),
        )
        if with_status:
            device.process_message(frame(DB_BODY))
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.start, start)
        assert send.call_count == 2
        message = send.call_args_list[0].args[0]
        assert isinstance(message, MessageParameters)
        assert message.body == bytes([0x02, 0xFF, int(start)]) + b"\xff" * 19
        assert isinstance(send.call_args_list[1].args[0], MessageQuery)

    def test_issue_703_does_not_enable_complete_v33_controls(self) -> None:
        """Keep the issue identity outside the complete v33 write profile."""
        device = MideaDBDevice(
            customize="",
            **device_args("38124205", 298),
        )
        assert device.get_parameter_options(DeviceAttributes.program_control) == []
        assert DeviceAttributes.parameter_control_supported not in device.attributes

    def test_set_attribute_not_supported(self) -> None:
        """Test set attribute with an unsupported attribute does not send."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.detergent.value, True)
            mock_build_send.assert_not_called()

    def test_set_attribute_wrong_type(self) -> None:
        """Test set attribute with a non-bool value raises and does not send."""
        with (
            patch.object(self.device, "build_send") as mock_build_send,
            pytest.raises(ValueWrongType),
        ):
            self.device.set_attribute(DeviceAttributes.power.value, 5)
        mock_build_send.assert_not_called()

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [("other", 13145), ("38131140", 13146), ("38132386", 1)],
    )
    def test_unverified_profiles_keep_legacy_attributes(
        self,
        model: str,
        subtype: int,
    ) -> None:
        """Do not infer controls from the shared DB device type or Lua family."""
        device = MideaDBDevice(
            customize="",
            **device_args(model, subtype),
        )
        assert DeviceAttributes.parameter_control_supported not in device.attributes
        assert DeviceAttributes.appointment_control_supported not in device.attributes
        assert device.get_parameter_options(DeviceAttributes.program_control) == []

    def test_verified_profile_exposes_controls_for_model_or_sn8(self) -> None:
        """Require the verified subtype and accept its identity from model or SN8."""
        for model, sn8 in (
            ("38131140", None),
            ("marketing name", "38131140"),
        ):
            device = MideaDBDevice(
                customize="",
                **device_args(model, 13145, sn8=sn8),
            )
            assert (
                device.get_attribute(DeviceAttributes.parameter_control_supported)
                is True
            )
            assert (
                device.get_attribute(DeviceAttributes.parameter_controls_available)
                is False
            )
            assert (
                device.get_attribute(DeviceAttributes.appointment_control_supported)
                is True
            )
            assert (
                len(
                    device.get_parameter_options(DeviceAttributes.program_control),
                )
                == 30
            )

    @pytest.mark.parametrize(
        ("model", "subtype", "sn8", "manufacturer_code", "tag"),
        [
            ("38131140", 13145, None, None, "v33-write"),
            ("38132386", 0, None, None, "v41-readonly"),
            ("38130798", 12376, None, None, "v66-write"),
            ("unknown", 12376, "38130798", None, "v66-write"),
            ("38130798", 12376, None, "0008", "legacy"),
            ("38124206", 0, None, None, "v41-basic"),
            ("unknown", 99, None, None, "legacy"),
            ("toshiba", 0, None, "0008", "legacy"),
        ],
    )
    def test_profile_tag_is_logged_for_each_identity(
        self,
        model: str,
        subtype: int,
        sn8: str | None,
        manufacturer_code: str | None,
        tag: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Log the recognized profile at init."""
        args = device_args(model, subtype, sn8=sn8)
        if manufacturer_code is not None:
            args["manufacturer_code"] = manufacturer_code
        with caplog.at_level(logging.DEBUG, logger="midealan.devices.db"):
            MideaDBDevice(customize="", **args)
        assert f"DB profile tag={tag}" in caplog.text

    @pytest.mark.parametrize(
        ("model", "sn8"),
        [("38132386", None), ("marketing name", "38132386")],
    )
    def test_v41_profile_decodes_read_only_status(
        self,
        model: str,
        sn8: str | None,
    ) -> None:
        """Decode v41 status for model or SN8 without exposing controls."""
        device = MideaDBDevice(
            customize="",
            **device_args(model, 0, sn8=sn8),
        )
        body = bytearray(DB_BODY)
        body[4], body[7], body[8] = (0x6F, 0x08, 0x07)
        device.process_message(frame(body))
        assert device.get_attribute(DeviceAttributes.program) == "greatwaves"
        assert device.get_attribute(DeviceAttributes.temperature) == "90"
        assert device.get_attribute(DeviceAttributes.dehydration_speed) == "1600"
        assert DeviceAttributes.program_control not in device.attributes
        assert DeviceAttributes.temperature_control not in device.attributes
        assert DeviceAttributes.spin_speed_control not in device.attributes
        assert DeviceAttributes.rinse_count not in device.attributes
        assert DeviceAttributes.wash_time_control not in device.attributes
        assert DeviceAttributes.forget_free not in device.attributes
        assert DeviceAttributes.appointment_control_supported not in device.attributes
        assert device.get_parameter_options(DeviceAttributes.program_control) == []
        for attr in (DeviceAttributes.power, DeviceAttributes.start):
            with (
                patch.object(device, "build_send") as send,
                pytest.raises(ValueWrongType, match="read-only"),
            ):
                device.set_attribute(attr, True)
            send.assert_not_called()
        with (
            patch.object(device, "build_send") as send,
            pytest.raises(ValueWrongType),
        ):
            device.set_attribute(DeviceAttributes.temperature_control, "50")
        send.assert_not_called()

    @pytest.mark.parametrize(
        ("model", "subtype", "temperature"),
        [
            ("other", 0, 0x08),
            ("other", 0, 0x09),
            ("38131140", 13145, 0x08),
            ("38131140", 13145, 0x09),
        ],
    )
    def test_v41_temperature_values_are_profile_scoped(
        self,
        model: str,
        subtype: int,
        temperature: int,
    ) -> None:
        """Keep v41-only temperature codes raw on unrelated DB profiles."""
        device = MideaDBDevice(customize="", **device_args(model, subtype))
        body = bytearray(DB_BODY)
        body[7] = temperature
        device.process_message(frame(body))
        assert device.get_attribute(DeviceAttributes.temperature) == temperature

    def test_verified_response_updates_control_attributes(self) -> None:
        """Publish decoded controls and the profile-specific program name together."""
        device = verified_washer(DB_BODY)
        assert device.get_attribute(DeviceAttributes.program) == "water_mixed_wash"
        assert (
            device.get_attribute(DeviceAttributes.parameter_controls_available) is True
        )
        assert device.get_attribute(DeviceAttributes.temperature_control) == "cold"
        assert device.get_parameter_options(DeviceAttributes.spin_time_control) == [
            "8",
            "9",
            "10",
            "11",
            "12",
        ]

    def test_verified_set_attribute_dispatches_parameter_and_query(self) -> None:
        """Route supported controls through the model helper and refresh real state."""
        device = verified_washer(DB_BODY)
        before = dict(device.attributes)
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.temperature_control, "20")
        assert len(send.call_args_list) == 2
        assert isinstance(send.call_args_list[0].args[0], MessageParameters)
        assert isinstance(send.call_args_list[1].args[0], MessageQuery)
        assert device.attributes == before

    def test_verified_control_error_does_not_send(self) -> None:
        """Validate a supported control before sending either command or query."""
        device = verified_washer()
        with (
            patch.object(device, "build_send") as send,
            pytest.raises(ValueError, match="standby"),
        ):
            device.set_attribute(DeviceAttributes.program_control, "cotton")
        send.assert_not_called()

    def test_verified_reservation_response_merges_device_and_control_state(
        self,
    ) -> None:
        """Publish legacy cycle state and reservation controls from one response."""
        device = verified_washer(DB_RESERVED)
        assert device.get_attribute(DeviceAttributes.start) is True
        assert device.get_attribute(DeviceAttributes.status) == "delay"
        assert device.get_attribute(DeviceAttributes.time_remaining) == 138
        assert device.get_attribute(DeviceAttributes.appointment) is True
        assert (
            device.get_attribute(DeviceAttributes.parameter_controls_available) is False
        )
        assert (
            device.get_attribute(DeviceAttributes.appointment_controls_available)
            is True
        )

    def test_verified_start_preserves_parameters(self) -> None:
        """Start without replaying the stale snapshot that reset spin/time.

        The verified v33 washer restored program-default spin speed and
        minutes when start replayed MessageStart.washing_data. The profile
        now sends a no-change parameter body with only the start status and
        the current function flags (byte 13), so confirmed parameters stay.
        """
        device = verified_washer(DB_BODY)
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.start, True)
        assert len(send.call_args_list) == 2
        message = send.call_args_list[0].args[0]
        assert isinstance(message, MessageParameters)
        assert isinstance(send.call_args_list[1].args[0], MessageQuery)
        body = message._body
        # Status byte set to start; all parameters no-change; flags preserved.
        assert body[1] == 0x01
        assert body[12] == DB_BODY[13]
        assert all(byte == 0xFF for i, byte in enumerate(body) if i not in (1, 12))

    def test_verified_pause_preserves_parameters(self) -> None:
        """Pause sends a no-change body with the pause status (not a snapshot)."""
        device = verified_washer(DB_BODY)
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.start, False)
        message = send.call_args_list[0].args[0]
        assert isinstance(message, MessageParameters)
        assert message._body[1] == 0x00

    def test_verified_start_without_status_raises(self) -> None:
        """Reject start before the washer has reported a real status."""
        device = verified_washer()
        with (
            patch.object(device, "build_send") as send,
            pytest.raises(ValueError, match="powered on"),
        ):
            device.set_attribute(DeviceAttributes.start, True)
        send.assert_not_called()

    @pytest.mark.parametrize(
        ("model", "sn8"),
        [("38123703", None), ("MF200D80WB/T-A1", "38123703")],
    )
    def test_v41_washer_dryer_profile_publishes_lua_fields(
        self,
        model: str,
        sn8: str | None,
    ) -> None:
        """Expose drying, option, error and consumption fields for the profile."""
        device = MideaDBDevice(customize="", **device_args(model, 16695, sn8=sn8))
        assert DeviceAttributes.dryer in device.attributes
        assert device.get_attribute(DeviceAttributes.dryer) is None
        status = device.process_message(bytes.fromhex(V41_DRYING))
        assert status[DeviceAttributes.program] == "fast_wash"
        assert status[DeviceAttributes.progress] == "dry"
        assert status[DeviceAttributes.dryer] == 1
        assert status[DeviceAttributes.wind_dispel] is False
        assert status[DeviceAttributes.remote_control_flag] is False
        report = device.process_message(bytes.fromhex(V41_CONSUMPTION))
        assert report == {
            DeviceAttributes.water_consumption: 339,
            DeviceAttributes.power_consumption: 633,
            DeviceAttributes.wash_count: 9,
        }
        assert device.get_attribute(DeviceAttributes.dryer) == 1
        assert device.get_attribute(DeviceAttributes.progress) == "dry"

    @pytest.mark.parametrize(
        ("model", "sn8"),
        [("38131780", None), ("MD10L7PRO", "38131780")],
    )
    def test_v41_md10l7pro_profile_decodes_real_frame(
        self,
        model: str,
        sn8: str | None,
    ) -> None:
        """Decode the MD10L7PRO (#1140) real status frame as the v41 profile.

        Values match the device cloud decoder in the issue debug log.
        """
        device = MideaDBDevice(customize="", **device_args(model, 13914, sn8=sn8))
        assert DeviceAttributes.dryer in device.attributes
        status = device.process_message(bytes.fromhex(V41_MD10L7PRO_STATUS))
        assert status[DeviceAttributes.program] == "fast_wash_30"
        assert status[DeviceAttributes.progress] == "wash"
        assert status[DeviceAttributes.dryer] == 0
        assert status[DeviceAttributes.soak_count] == 2
        assert status[DeviceAttributes.speedy] is False
        assert status[DeviceAttributes.lock] is False
        assert status[DeviceAttributes.appointment_time] == 0
        assert status[DeviceAttributes.error_code] == 0
        assert status[DeviceAttributes.beforehand_wash] is False
        assert status[DeviceAttributes.steam_wash] is False
        assert status[DeviceAttributes.add_rinse] is False
        assert status[DeviceAttributes.wind_dispel] is False
        assert status[DeviceAttributes.remote_control_flag] is False

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [("38123703", 0), ("other", 16695), ("other", 0)],
    )
    def test_v41_fields_are_profile_scoped(self, model: str, subtype: int) -> None:
        """Keep legacy DB profiles free of v41-only attributes."""
        device = MideaDBDevice(customize="", **device_args(model, subtype))
        status = device.process_message(bytes.fromhex(V41_DRYING))
        assert DeviceAttributes.dryer not in device.attributes
        assert DeviceAttributes.dryer not in status
        assert device.process_message(bytes.fromhex(V41_CONSUMPTION)) == {}


TD100_MIXED = bytes.fromhex(
    "030101001f052003030102040140000020320000db58304c0000000e0a000040"
    "ffffffffffffffffffffffffffffff0101ffffffffff0000ffff08ffff",
)


@pytest.mark.parametrize(
    ("model", "sn8"),
    [("38130798", None), ("unknown", "38130798")],
)
def test_td100_identity_and_readback(model: str, sn8: str | None) -> None:
    """Allow writes only for this model and subtype, without reservations."""
    device = MideaDBDevice(customize="", **device_args(model, 12376, sn8=sn8))
    assert len(device.get_parameter_options("program_control")) == 50
    assert "appointment_control_supported" not in device.attributes
    assert device.get_parameter_options("wash_time_control") == []
    assert device.get_parameter_options("spin_speed_control") == []
    device.process_message(frame(TD100_MIXED))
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
def test_td100_standby_edits(attr: str, label: str, offset: int, code: int) -> None:
    """Only one field changes. Power and start stay FF."""
    controls = V66Controls()
    controls.update(bytearray(TD100_MIXED))
    expected = parameter_body()
    expected[offset] = code
    assert controls.make_message(attr, label, 0).body == expected


def test_td100_all_cycles() -> None:
    """Round-trip every program and verify the V2 air selector."""
    controls = V66Controls()
    b = bytearray(TD100_MIXED)
    controls.update(b)
    for code in CYCLES:
        name = PROGRAM_OPTIONS[code]
        assert controls.make_message("program_control", name, 0).body[4] == code
        b[4] = code
        assert controls.update(b)[ControlAttributes.program_control] == name
    for code, name in AIR_PROGRAMS.items():
        expected = parameter_body(54)
        expected[4] = 21
        expected[22] = 2
        expected[36] = code
        assert controls.make_message("program_control", name, 0).body == expected
        b[4] = 21
        b[36] = code
        status = controls.update(b)
        assert status[ControlAttributes.program_control] == name
        assert status[ControlAttributes.forget_free] is None
        assert controls.options("rinse_count") == []
    assert controls.update(b[:31])[ControlAttributes.program_control] is None


def test_td100_program_restrictions() -> None:
    """Fail closed for incompatible controls, invalid time codes and faults."""
    c = V66Controls()
    b = bytearray(TD100_MIXED)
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
    assert status[ControlAttributes.stain_control] == "sauce"
    assert status[ControlAttributes.drying_control] == "auto_low"
    assert status[ControlAttributes.rinse_count] == "3"
    assert c.options("temperature_control") == []
    assert c.options("wash_time_control") == []
    assert c.options("forget_free") == []
    b[26] = 0
    b[9] = 4
    c.update(b)
    assert c.options("wash_time_control") == []
    for offset, code in [(1, 0), (2, 2), (2, 3), (2, 6), (3, 1), (13, 2), (24, 1)]:
        b = bytearray(TD100_MIXED)
        b[offset] = code
        c.update(b)
        with pytest.raises(ValueError, match="standby"):
            c.make_message("program_control", "fast_wash", 0)


def test_td100_forget_free_hours() -> None:
    """Enable duration edits only on a confirmed active forget-free setting."""
    c = V66Controls()
    b = bytearray(TD100_MIXED)
    c.update(b)
    assert c.options("fresh_air_time") == []
    b[55] = 32
    c.update(b)
    assert c.options("fresh_air_time") == ["2", "4", "6", "8"]
    assert c.attributes[ControlAttributes.fresh_air_time] == "8"
    for value in c.options("fresh_air_time"):
        expected = c.encode_fresh(True)
        expected[26] = int(value)
        assert c.make_message("fresh_air_time", value, 0).body == expected
    with pytest.raises(ValueError, match="duration"):
        c.make_message("fresh_air_time", "3", 0)
    b[58] = 255
    c.update(b)
    assert c.attributes[ControlAttributes.fresh_air_time] is None


def test_td100_standby_snapshot_and_fallback() -> None:
    """Keep legacy start framing and require a new snapshot after a set reply."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with patch.object(device, "build_send") as send:
        device.set_attribute("start", True)
        assert isinstance(send.call_args.args[0], MessageStart)
        send.call_args.kwargs["on_sent"]()
        ack = bytearray(TD100_MIXED)
        ack[0] = 2
        ack[2] = 2
        device.process_message(frame(ack, MessageType.set))
        assert device.get_attribute("parameter_controls_available") is False
        with pytest.raises(ValueError, match="standby"):
            device.set_attribute("softener_control", "l2")
    device.process_message(frame(TD100_MIXED))
    assert device.get_attribute("parameter_controls_available") is True
    device.process_message(
        bytes(encode_toshiba_frame(DeviceType.DB, 3, toshiba_body())),
    )
    assert "dryer" not in device.attributes
    assert "stain_control" not in device.attributes


def test_v66_waits_for_confirmation_between_edits() -> None:
    """Reject rapid edits and starts until the washer reports fresh settings."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    status = bytearray(TD100_MIXED)
    status[55] = 32
    device.process_message(frame(status))
    assert device.get_parameter_options("fresh_air_time") == ["2", "4", "6", "8"]
    with patch.object(device, "build_send") as send:
        device.set_attribute("program_control", "fast_wash")
        assert device.get_attribute("parameter_controls_available") is False
        assert device.get_parameter_options("fresh_air_time") == []
        assert device.get_attribute("fresh_air_time") == "8"
        with pytest.raises(ValueError, match="standby"):
            device.set_attribute("wash_time_control", "29")
        with pytest.raises(ValueError, match="before start"):
            device.set_attribute("start", True)
        assert send.call_count == 2
        ack = bytearray(status)
        ack[0] = 2
        device.process_message(frame(ack, MessageType.set))
        assert device.get_parameter_options("fresh_air_time") == []
        assert device.get_attribute("fresh_air_time") == "8"
        with pytest.raises(ValueError, match="before start"):
            device.set_attribute("start", True)
        device.set_attribute("start", False)
        assert send.call_count == 3
        send.call_args_list[0].kwargs["on_sent"]()
        send.call_args.kwargs["on_sent"]()
        device.process_message(frame(status))
        assert device.get_parameter_options("wash_time_control") == []
        assert "fast_wash" in device.get_parameter_options("program_control")
        with pytest.raises(ValueError, match="selected program"):
            device.set_attribute("fresh_air_time", "2")
        with pytest.raises(ValueError, match="before start"):
            device.set_attribute("start", True)
        status[4] = 2
        device.process_message(frame(status))
        device.set_attribute("fresh_air_time", "2")
        assert send.call_count == 5


@pytest.mark.parametrize(("attribute", "value"), [("start", True), ("power", False)])
def test_v66_transition_consumes_standby(attribute: str, value: bool) -> None:
    """No edits may follow a start or power-off on the same standby report."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with patch.object(device, "build_send") as send:
        device.set_attribute(attribute, value)
        with pytest.raises(ValueError, match="standby"):
            device.set_attribute("softener_control", "l2")
        send.assert_called_once()


def test_v66_failed_dispatch_and_failed_query() -> None:
    """Only a synchronous pre-write failure can restore the consumed report."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with pytest.raises(SocketException):
        device.set_attribute("softener_control", "l2")
    assert device.get_attribute("parameter_controls_available") is True
    assert device.get_parameter_options("wash_time_control") == [
        "11",
        "14",
        "19",
        "24",
        "29",
    ]
    with (
        patch.object(device, "build_send", side_effect=[None, SocketException()]),
        pytest.raises(SocketException),
    ):
        device.set_attribute("softener_control", "l2")
    assert device.get_attribute("parameter_controls_available") is False
    assert device.get_parameter_options("wash_time_control") == []


def test_v66_failed_dispatch_keeps_new_report() -> None:
    """A synchronous status callback during dispatch supersedes the old report."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))

    def fail_after_report(_command: MessageParameters, *, on_sent: SendTracker) -> None:
        assert isinstance(on_sent, SendTracker)
        newer = bytearray(TD100_MIXED)
        newer[2] = 2
        device.process_message(frame(newer))
        raise SocketException

    with (
        patch.object(device, "build_send", side_effect=fail_after_report),
        pytest.raises(SocketException),
    ):
        device.set_attribute("softener_control", "l2")
    assert device.get_attribute("parameter_controls_available") is False
    with pytest.raises(ValueError, match="standby"):
        device.set_attribute("softener_control", "l2")


def test_v66_reports_before_stream_write_cannot_confirm_edit() -> None:
    """An earlier report or callback cannot reopen the gate for a queued write."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with (
        patch.object(device, "_writer", Mock()),
        patch.object(device, "build_send") as send,
    ):
        device.set_attribute("softener_control", "l2")
        sent = send.call_args_list[0].kwargs["on_sent"]
        device.process_message(frame(TD100_MIXED))
        assert device.get_attribute("parameter_controls_available") is False
        with pytest.raises(ValueError, match="standby"):
            device.set_attribute("program_control", "fast_wash")
        with pytest.raises(ValueError, match="before start"):
            device.set_attribute("start", True)
        device.set_attribute("start", False)
        paused = send.call_args.kwargs["on_sent"]
        sent()
        device.process_message(frame(TD100_MIXED))
        assert device.get_attribute("parameter_controls_available") is False
        paused()
        assert device.get_attribute("parameter_controls_available") is False
        device.process_message(frame(TD100_MIXED))
        assert device.get_attribute("parameter_controls_available") is True


def test_v66_reconnect_discards_unsent_write() -> None:
    """A new connection can establish a fresh snapshot after a dropped send."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with (
        patch.object(device, "_writer", Mock()),
        patch.object(device, "build_send") as send,
    ):
        device.set_attribute("softener_control", "l2")
        sent = send.call_args_list[0].kwargs["on_sent"]
        sent.writer = device._writer
    device.process_message(frame(TD100_MIXED))
    sent()
    assert device.get_attribute("parameter_controls_available") is True


def test_v66_unconfirmed_selection_can_be_retried_or_reset() -> None:
    """An ignored program request must not lock out selection or a power cycle."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with patch.object(device, "build_send") as send:
        device.set_attribute("program_control", "air_down")
        send.call_args_list[0].kwargs["on_sent"]()
        status = bytearray(TD100_MIXED)
        status[4] = 21
        status[36] = 94
        device.process_message(frame(status))
        with pytest.raises(ValueError, match="before start"):
            device.set_attribute("start", True)
        device.set_attribute("program_control", "fast_wash")
        send.call_args_list[2].kwargs["on_sent"]()
        status[1] = 0
        device.process_message(frame(status))
        device.process_message(frame(TD100_MIXED))
        device.set_attribute("softener_control", "l2")


@pytest.mark.parametrize("written", [False, True])
def test_v66_reconnect_program_selection(written: bool) -> None:
    """Only a transmitted selection can require confirmation on a new stream."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with patch.object(device, "build_send") as send:
        with patch.object(device, "_writer", Mock()):
            device.set_attribute("program_control", "fast_wash")
            sent = send.call_args_list[0].kwargs["on_sent"]
            sent.writer = device._writer
            if written:
                sent()
            device.set_attribute("start", False)
            send.call_args.kwargs["on_sent"].writer = device._writer
        with patch.object(device, "_writer", Mock()):
            device.process_message(frame(TD100_MIXED))
            if not written:
                sent()  # A stale callback cannot resurrect a dropped selection.
            if written:
                with pytest.raises(ValueError, match="selected program"):
                    device.set_attribute("softener_control", "l2")
                with pytest.raises(ValueError, match="before start"):
                    device.set_attribute("start", True)
                fast = bytearray(TD100_MIXED)
                fast[4] = 2
                device.process_message(frame(fast))
            device.set_attribute("start", True)


def test_v66_inline_pause_cannot_release_queued_edit() -> None:
    """An inline pause can finish before an executor's earlier queued edit."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with (
        patch.object(device, "_writer", Mock()),
        patch.object(device, "build_send") as send,
    ):
        device.set_attribute("softener_control", "l2")
        sent = send.call_args_list[0].kwargs["on_sent"]
        device.set_attribute("start", False)
        send.call_args.kwargs["on_sent"]()
        device.process_message(frame(TD100_MIXED))
        with pytest.raises(ValueError, match="before start"):
            device.set_attribute("start", True)
        sent()
        device.process_message(frame(TD100_MIXED))
        device.set_attribute("start", True)


@pytest.mark.parametrize(
    "protocol",
    [ProtocolVersion.V1, ProtocolVersion.V2, ProtocolVersion.V3, None],
)
def test_v66_reconnect_during_dispatch(protocol: ProtocolVersion | None) -> None:
    """A reconnect during serialization must bind the replacement writer."""
    args = device_args("38130798", 12376)
    args["device_protocol"] = protocol or ProtocolVersion.V3
    device = MideaDBDevice(customize="", **args)
    device.process_message(frame(TD100_MIXED))
    writer = Mock()
    loop = Mock()
    original = MessageParameters.serialize

    def serialize(command: MessageParameters) -> bytearray:
        device._writer = writer
        return original(command)

    with (
        patch.object(device, "_writer", Mock()),
        patch.object(device, "_tls_enabled", protocol is None),
        patch.object(device, "_tls_codec", Mock()),
        patch.object(device, "_security", Mock()),
        patch.object(device, "_stream_loop", loop),
        patch.object(MessageParameters, "serialize", serialize),
    ):
        device.set_attribute("program_control", "fast_wash")
        callback, *args = loop.call_soon_threadsafe.call_args_list[0].args
        device.process_message(frame(TD100_MIXED))
        assert device.get_attribute("parameter_controls_available") is False
        callback(*args)
        writer.write.assert_called_once()
        device.process_message(frame(TD100_MIXED))
        with pytest.raises(ValueError, match="before start"):
            device.set_attribute("start", True)


@pytest.mark.asyncio
@pytest.mark.parametrize("executor", [True, False])
@pytest.mark.parametrize("outcome", ["sent", "failed", "cancelled"])
async def test_v66_cloud_write_blocks_early_query(executor: bool, outcome: str) -> None:
    """Only a report after cloud completion can authorize another edit."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    device.set_cloud_only()
    device._loop = asyncio.get_running_loop()
    device._is_run = True
    queried = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    original = SendTracker.cloud_finished

    def finish(tracker: SendTracker, future: object) -> None:
        original(tracker, future)
        finished.set()

    async def cloud(data: bytes) -> bytes | None:
        if data[9] == MessageType.query:
            device.process_message(frame(TD100_MIXED))
            queried.set()
            return None
        await release.wait()
        if outcome == "failed":
            raise OSError
        if outcome == "cancelled":
            raise asyncio.CancelledError
        return None

    device.set_cloud_send_factory(cloud)
    with patch.object(SendTracker, "cloud_finished", finish):
        async with asyncio.timeout(5):
            if executor:
                await asyncio.to_thread(
                    device.set_attribute,
                    "program_control",
                    "fast_wash",
                )
            else:
                device.set_attribute("program_control", "fast_wash")
            await queried.wait()
            assert device.get_attribute("parameter_controls_available") is False
            with pytest.raises(ValueError, match="standby"):
                device.set_attribute("softener_control", "l2")
            release.set()
            await finished.wait()
    assert device.get_attribute("parameter_controls_available") is False
    device.process_message(frame(TD100_MIXED))
    if outcome == "sent":
        with pytest.raises(ValueError, match="before start"):
            device.set_attribute("start", True)
    else:
        assert device.get_parameter_options("wash_time_control")


def test_v66_scheduling_error_discards_pending_write() -> None:
    """A failed scheduler cannot leave a permanent pending entry."""
    device = MideaDBDevice(customize="", **device_args("38130798", 12376))
    device.process_message(frame(TD100_MIXED))
    with (
        patch.object(device, "build_send", side_effect=RuntimeError),
        pytest.raises(RuntimeError),
    ):
        device.set_attribute("program_control", "fast_wash")
    assert device.get_attribute("parameter_controls_available") is False
    device.process_message(frame(TD100_MIXED))
    assert device.get_parameter_options("wash_time_control")


@pytest.mark.parametrize(
    ("detail", "phase", "status"),
    [
        (3, "wash", "running"),
        (4, "rinse", "running"),
        (5, "spin", "running"),
        (18, "dry", "running"),
        (20, "soft_keep", "running"),
        (7, "finish", "finish"),
        (100, "pause", "pause"),
        (255, None, "pop_up"),
    ],
)
def test_db24_relay_status(detail: int, phase: str | None, status: str) -> None:
    """Decode DB24 process detail without overriding other washer profiles."""
    args = device_args("0000000C", 9216)
    args["manufacturer_code"] = "0008"
    device = MideaDBDevice(customize="", **args)
    body = toshiba_body()
    body[19:28] = bytes([detail, 1, 2, 0x50, 125, 0, 0, 0, 0x67])
    result = device.process_message(
        bytes(encode_toshiba_frame(DeviceType.DB, 0x8003, body)),
    )
    assert result["progress"] == phase
    assert result["status"] == status
    assert result["start"] == (status == "running")
    assert result["error_code"] == 513
    assert result["time_remaining"] == 125
    for field in (
        "door_open",
        "drain_filter_clean",
        "remain_time_adjust",
        "over_capacity",
        "tub_water_exist",
    ):
        assert result[field] is True


@pytest.mark.asyncio
async def test_db24_cloud_refresh_uses_only_toshiba_queries() -> None:
    """Probe and refresh without sending a generic Midea appliance query."""
    args = device_args("0000000C", 9216)
    args["manufacturer_code"] = "0008"
    device = MideaDBDevice(customize="", **args)
    frames = []

    async def send(frame: bytes) -> bytes:
        frames.append(frame)
        return bytes(encode_toshiba_frame(DeviceType.DB, 0x8003, toshiba_body()))

    device.set_cloud_only()
    device.set_cloud_send_factory(send)
    await device.refresh_status(True)
    assert frames == [bytes.fromhex("55aacc330f0001db000000000000030000e687")]
    assert device.attributes[DeviceAttributes.status] == "power_on"
    device.set_cloud_only(False)
    assert device._needs_appliance_query


@pytest.mark.parametrize(
    ("mask", "active"),
    [
        (0x01, "door_open"),
        (0x02, "remain_time_adjust"),
        (0x04, "drain_filter_clean"),
        (0x20, "tub_water_exist"),
        (0x40, "over_capacity"),
        (0x18, None),
    ],
)
@pytest.mark.parametrize(("model", "subtype"), [("unknown", 9216), ("0000000C", 0)])
def test_db24_independent_flags(
    model: str,
    subtype: int,
    mask: int,
    active: str | None,
) -> None:
    """Select DB24 by either identifier and isolate the five status bits."""
    args = device_args(model, subtype)
    args["manufacturer_code"] = "0008"
    device = MideaDBDevice(customize="", **args)
    body = toshiba_body()
    body[27] = mask
    result = device.process_message(
        bytes(encode_toshiba_frame(DeviceType.DB, 0x8003, body)),
    )
    for field in (
        "door_open",
        "remain_time_adjust",
        "drain_filter_clean",
        "tub_water_exist",
        "over_capacity",
    ):
        assert result[field] is (field == active)
