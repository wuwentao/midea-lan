"""Test AC Device."""

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from typing import cast
from unittest.mock import Mock, patch

import pytest

from midealan.const import DeviceType, ProtocolVersion
from midealan.crc8 import calculate
from midealan.device import MideaDevice
from midealan.devices.ac import (
    CAPABILITY_QUERY_RETRY_INTERVAL,
    DeviceAttributes,
    MideaACDevice,
)
from midealan.devices.ac.message import (
    AIR_RECORD_POWER_OFF,
    AIR_RECORD_POWER_ON,
    PROPERTIES_TAGS,
    CapabilitiesAdditionalQuery,
    CapabilitiesQuery,
    CapabilityTag,
    CapabilityValue,
    DisplayToggleMode,
    GroupOneQuery,
    GroupSevenQuery,
    GroupThreeQuery,
    GroupTwoQuery,
    GroupZeroQuery,
    HumidityQuery,
    MessageACBase,
    MessageACResponse,
    MessageSubProtocolSet,
    PowerFormats,
    PowerQuery,
    PropertiesAirQuery,
    PropertiesCapsQuery,
    PropertiesCapsQuery1,
    PropertiesCapsQuery2,
    PropertiesDefaultQuery,
    PropertiesSet,
    StateQuery,
    StateSet,
    SubProtocolFreshAirSet,
    SubProtocolQuery,
    SubProtocolQuery10,
    SubProtocolQuery11,
    SubProtocolQuery30,
    SubProtocolWiredFollowMeSet,
    ToggleDisplay,
)
from midealan.exceptions import MideaLanError, SocketException
from midealan.message import (
    ListTypes,
    MessageBase,
    MessageQueryAppliance,
    MessageType,
    ToshibaMessageRequest,
    encode_toshiba_frame,
)

# C0 body from the public capture in
# https://github.com/wuwentao/midea_ac_lan/issues/998
MODEL_220F4047_C0_BODY = bytes.fromhex(
    "c00150667f7f0000000c002e200b0003000000000000000058020000f0ff533d",
)

# Dedicated Toshiba layout: mode is the high nibble at byte 2, target is byte
# 4, temperatures are bytes 13/14, and their decimal nibbles are byte 15.
TOSHIBA_AC_C0_BODY = bytes.fromhex(
    "c001200030811e820f3c372164605035050000000000",
)


def _toshiba_ac_energy_body() -> bytes:
    """Build the v30 long A0 telemetry body."""
    body = bytearray(88)
    body[0] = ListTypes.A0
    body[81:85] = (12345).to_bytes(4, "big")
    body[85:88] = (678).to_bytes(3, "big")
    return bytes(body)


class TestMideaACDevice:
    """Test Midea AC Device."""

    device: MideaACDevice

    @pytest.fixture(autouse=True)
    def _setup_device(self) -> None:
        """Midea AC Device setup."""
        self.device = MideaACDevice(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="test_model",
            subtype=1,
            customize='{"temperature_step": 1, "power_analysis_method": 2}',
        )

    def test_initial_attributes(self) -> None:
        """Test initial attributes."""
        assert self.device.attributes[DeviceAttributes.prompt_tone]
        assert not self.device.attributes[DeviceAttributes.power]
        assert self.device.attributes[DeviceAttributes.mode] == 0
        assert self.device.attributes[DeviceAttributes.target_temperature] == 24.0
        assert self.device.attributes[DeviceAttributes.fan_speed] == 102
        assert not self.device.attributes[DeviceAttributes.swing_vertical]
        assert not self.device.attributes[DeviceAttributes.swing_horizontal]
        assert not self.device.attributes[DeviceAttributes.follow_me]
        assert not self.device.attributes[DeviceAttributes.power_saving]
        assert not self.device.attributes[DeviceAttributes.out_silent]
        assert self.device.temperature_step == 1
        assert self.device.fresh_air_fan_speeds is not None
        assert DeviceAttributes.compressor_frequency in self.device.attributes
        assert not self.device.fresh_air_exhaust_fan_speeds

    @pytest.mark.parametrize(
        "model",
        [
            "00000Q11",
            "00000Q13",
            "00000Q14",
            "00000Q15",
            "00000Q17",
            "00000Q18",
            "00000Q19",
            "00000Q1B",
            "00000Q1C",
            "00000Q1E",
            "00000Q1F",
            "20601026",
        ],
    )
    def test_lua_fahrenheit_setpoint_models(self, model: str) -> None:
        """Apply the vendor lookup to every AC model with a matching profile."""
        device = self._make_device(model, 0)
        device._attributes[DeviceAttributes.temp_fahrenheit] = True

        assert device.uses_fahrenheit_setpoint
        assert device.target_temperature_for_display(16.5) == 61.0
        assert device.target_temperature_from_display(65) == 18.5

    def test_lua_fahrenheit_reverse_table_and_limits(self) -> None:
        """Honor explicit duplicate mappings and reported Celsius limits."""
        device = self._make_device("00000Q15", 0)
        device._attributes[DeviceAttributes.temp_fahrenheit] = True

        assert device.target_temperature_from_display(54) == 12.0
        assert device.target_temperature_from_display(59) == 15.0
        assert device.target_temperature_from_display(73) == 23.0
        assert device.target_temperature_from_display(82) == 28.0
        assert device.target_temperature_from_display(46) == 10.0

        device._attributes[DeviceAttributes.min_temperature] = 16.5
        device._attributes[DeviceAttributes.max_temperature] = 27.5
        assert device.target_temperature_from_display(60) == 16.5
        assert device.target_temperature_from_display(82) == 27.5

        device._attributes[DeviceAttributes.max_temperature] = 28.0
        assert device.target_temperature_from_display(82) == 28.0

        # A reported/customized range that does not overlap the Lua profile
        # must not push the converted value outside the vendor range.
        device._attributes[DeviceAttributes.min_temperature] = 40.0
        device._attributes[DeviceAttributes.max_temperature] = 45.0
        assert device.target_temperature_from_display(68) == 20.0

    def test_lua_fahrenheit_fallbacks_and_model_gate(self) -> None:
        """Use arithmetic fallbacks and leave unrelated profiles unchanged."""
        device = self._make_device("00000Q15", 0)
        device._attributes[DeviceAttributes.temp_fahrenheit] = True
        assert device.target_temperature_for_display(32.0) == pytest.approx(89.6)
        assert device.target_temperature_from_display(100) == 31.5

        # T_0000_AC_24.lua has no model/SN8 field and must not enable a lookup.
        variant_only_profile = self._make_device("24", 0)
        variant_only_profile._attributes[DeviceAttributes.temp_fahrenheit] = True
        assert not variant_only_profile.uses_fahrenheit_setpoint
        assert variant_only_profile.target_temperature_from_display(54) == 54

        extended_profile = self._make_device("20601026", 0)
        extended_profile._attributes[DeviceAttributes.temp_fahrenheit] = True
        assert extended_profile.target_temperature_from_display(46) == 8.0
        extended_profile._attributes[DeviceAttributes.min_temperature] = None
        extended_profile._attributes[DeviceAttributes.max_temperature] = None
        assert extended_profile.target_temperature_from_display(46) == 8.0

        standard_profile = self._make_device("00000Q15", 0)
        standard_profile._attributes[DeviceAttributes.temp_fahrenheit] = True
        assert standard_profile.target_temperature_from_display(46) == 10.0

        # Filename suffixes are Lua versions, not subtypes; the model alone
        # gates this behavior.
        other_subtype = self._make_device("00000Q15", 1234)
        other_subtype._attributes[DeviceAttributes.temp_fahrenheit] = True
        assert other_subtype.uses_fahrenheit_setpoint
        assert other_subtype.target_temperature_from_display(65) == 18.5

        device._attributes[DeviceAttributes.temp_fahrenheit] = False
        assert not device.uses_fahrenheit_setpoint
        assert device.target_temperature_for_display(20.0) == 20.0
        assert device.target_temperature_from_display(68.0) == 68.0

        unrelated = self._make_device("22259015", 0)
        unrelated._attributes[DeviceAttributes.temp_fahrenheit] = True
        assert not unrelated.uses_fahrenheit_setpoint
        assert unrelated.target_temperature_for_display(20.0) == 20.0
        assert unrelated.target_temperature_from_display(68.0) == 68.0

    @staticmethod
    def _make_device(
        model: str,
        subtype: int,
        *,
        sn8: str | None = None,
    ) -> MideaACDevice:
        """Create a model-specific AC device."""
        return MideaACDevice(
            name="Model Device",
            device_id=2,
            ip_address="192.168.1.2",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model=model,
            sn8=sn8,
            subtype=subtype,
            customize="",
        )

    @staticmethod
    def _response(body: bytearray, message_type: int = 3) -> bytes:
        """Wrap an AC response body in a complete query/notify frame."""
        header = bytearray([0xAA, 0, 0xAC, 0, 0, 0, 0, 0, 1, message_type])
        header[1] = len(header) + len(body)
        frame = header + body
        frame.append(MessageBase.checksum(frame[1:]))
        return bytes(frame)

    @pytest.mark.parametrize("model", ["00000Q1B", "20601026", "UNKNOWN"])
    @pytest.mark.parametrize(
        ("raw", "mode", "command"),
        [
            (0, "off", 1),
            (1, "off", 1),
            (2, "breeze_away", 2),
            (3, "breeze_mild", 3),
            (4, "breezeless", 4),
        ],
    )
    def test_combined_breeze_modes(
        self,
        model: str,
        raw: int,
        mode: str,
        command: int,
    ) -> None:
        """Negotiate Breeze from capabilities and convert its state and controls."""
        device = self._make_device(model, 8)
        capability = bytearray([ListTypes.B5, 1, 0x43, 0, 1, 1])
        device.process_message(self._response(capability))
        assert device.get_attribute(DeviceAttributes.breeze_mode) is None
        assert any(
            CapabilityTag.gentle_wind_sense in query.properties
            for query in device.build_query()
            if isinstance(query, PropertiesCapsQuery | PropertiesCapsQuery1)
        )

        body = bytearray([ListTypes.B1, 1, 0x43, 0, 0, 1, raw])
        status = device.process_message(self._response(body))
        assert status[DeviceAttributes.breeze_mode] == mode
        assert status[DeviceAttributes.indirect_wind] is (raw == 2)
        assert status[DeviceAttributes.breezeless] is (raw == 4)

        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.breeze_mode, mode)
        sent = send.call_args.args[0]
        assert isinstance(sent, PropertiesSet)
        assert sent._body[0] == 2  # Breeze property plus prompt_tone.
        assert bytes([0x43, 0, 1, command]) in sent._body
        assert bytes([0x18, 0, 1]) not in sent._body
        assert bytes([0x42, 0, 1]) not in sent._body

    @pytest.mark.parametrize("flag", [None, 0, 2])
    def test_combined_breeze_requires_capability(self, flag: int | None) -> None:
        """The live tag alone does not advertise all four modes."""
        if flag is not None:
            body = bytearray([ListTypes.B5, 1, 0x43, 0, 1, flag])
            self.device.process_message(self._response(body))
        body = bytearray([ListTypes.B1, 1, 0x43, 0, 0, 1, 3])
        self.device.process_message(self._response(body))
        assert self.device.get_attribute(DeviceAttributes.breeze_mode) is None
        with patch.object(self.device, "build_send") as send:
            with pytest.raises(ValueError, match="Breeze mode is unavailable"):
                self.device.set_attribute(DeviceAttributes.breeze_mode, "breeze_mild")
            self.device.set_attribute(DeviceAttributes.breezeless, True)
        send.assert_called_once()
        assert bytes([0x18, 0, 1, 1]) in send.call_args.args[0]._body

    def test_combined_breeze_preserves_legacy_state_and_control(self) -> None:
        """Old properties cannot overwrite an established combined mode."""
        device = self.device
        capability = bytearray([ListTypes.B5, 1, 0x43, 0, 1, 1])
        device.process_message(self._response(capability))
        body = bytearray([ListTypes.B0, 1, 0x43, 0, 0, 1, 4])
        device.process_message(self._response(body, MessageType.set))
        old = bytearray([ListTypes.B1, 2, 0x18, 0, 0, 1, 0, 0x42, 0, 0, 1, 2])
        device.process_message(self._response(old))
        assert device.get_attribute(DeviceAttributes.breeze_mode) == "breezeless"
        assert device.get_attribute(DeviceAttributes.breezeless) is True
        assert device.get_attribute(DeviceAttributes.indirect_wind) is False

        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.indirect_wind, False)
            send.assert_not_called()
            device.set_attribute(DeviceAttributes.breezeless, False)
            assert bytes([0x43, 0, 1, 1]) in send.call_args.args[0]._body
            device.set_attribute(DeviceAttributes.indirect_wind, True)
            assert bytes([0x43, 0, 1, 2]) in send.call_args.args[0]._body
            with pytest.raises(ValueError, match="Unknown breeze mode"):
                device.set_attribute(DeviceAttributes.breeze_mode, "invalid")
        assert device.get_attribute(DeviceAttributes.breeze_mode) == "breezeless"

        device._attributes[DeviceAttributes.power] = True
        disabled = bytearray([ListTypes.B5, 1, 0x43, 0, 1, 0])
        status = device.process_message(self._response(disabled))
        assert status[DeviceAttributes.breeze_mode] is None
        assert status[DeviceAttributes.breezeless] is None
        assert status[DeviceAttributes.indirect_wind] is None
        status = device.process_message(self._response(old))
        assert status[DeviceAttributes.breezeless] is False
        assert status[DeviceAttributes.indirect_wind] is True

    def test_combined_breeze_tracks_commands_until_status_confirms_them(self) -> None:
        """Cancel the latest legacy mode without changing the displayed state."""
        device = self.device
        capability = bytearray([ListTypes.B5, 1, 0x43, 0, 1, 1])
        device.process_message(self._response(capability))
        status = bytearray([ListTypes.B1, 1, 0x43, 0, 0, 1, 1])
        device.process_message(self._response(status))

        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.indirect_wind, True)
            device.set_attribute(DeviceAttributes.indirect_wind, False)
            assert send.call_count == 2
            assert bytes([0x43, 0, 1, 1]) in send.call_args.args[0]._body
            assert device.get_attribute(DeviceAttributes.breeze_mode) == "off"

            status[-1] = 2
            device.process_message(self._response(status))
            device.set_attribute(DeviceAttributes.breeze_mode, "breezeless")
            device.set_attribute(DeviceAttributes.indirect_wind, False)
            assert send.call_count == 3
            assert bytes([0x43, 0, 1, 4]) in send.call_args.args[0]._body
            assert device.get_attribute(DeviceAttributes.breeze_mode) == "breeze_away"

            status[-1] = 4
            device.process_message(self._response(status))
            assert device._pending_breeze_mode is None

    def test_combined_breeze_pending_command_expires_and_clears_on_disconnect(
        self,
    ) -> None:
        """A missed confirmation or reconnect restores the reported mode for writes."""
        device = self.device
        capability = bytearray([ListTypes.B5, 1, 0x43, 0, 1, 1])
        device.process_message(self._response(capability))
        status = bytearray([ListTypes.B1, 1, 0x43, 0, 0, 1, 2])
        device.process_message(self._response(status))

        with (
            patch.object(device, "build_send") as send,
            patch("midealan.devices.ac.time.monotonic", return_value=0) as clock,
        ):
            device.set_attribute(DeviceAttributes.breeze_mode, "breezeless")
            clock.return_value = 60
            device.set_attribute(DeviceAttributes.indirect_wind, False)
            assert send.call_count == 2
            assert bytes([0x43, 0, 1, 1]) in send.call_args.args[0]._body
            device.reset_init_query()
            assert device._pending_breeze_mode is None

            send.side_effect = OSError("write failed")
            with pytest.raises(OSError, match="write failed"):
                device.set_attribute(DeviceAttributes.breeze_mode, "breeze_mild")
            assert device._pending_breeze_mode is None

    @pytest.mark.parametrize("value", [[], [5], [3, 4]])
    def test_combined_breeze_ignores_invalid_status(self, value: list[int]) -> None:
        """Absent and invalid TLVs must not reset the last confirmed mode."""
        device = self.device
        capability = bytearray([ListTypes.B5, 1, 0x43, 0, 1, 1])
        device.process_message(self._response(capability))
        body = bytearray([ListTypes.B1, 1, 0x43, 0, 0, 1, 3])
        device.process_message(self._response(body))
        malformed = bytearray([ListTypes.B1, 1, 0x43, 0, 0, len(value), *value])
        device.process_message(self._response(malformed))
        assert device.get_attribute(DeviceAttributes.breeze_mode) == "breeze_mild"

    @pytest.mark.parametrize("enabled", [True, False])
    def test_air_magic_uses_legacy_anion_control(self, enabled: bool) -> None:
        """Air Magic round-trips through C0 and survives an unrelated write."""
        device = self._make_device("00000Q18", 8)
        capability = bytearray([ListTypes.B5, 1, 0x1E, 2, 1, 1])
        device.process_message(self._response(capability))
        assert device.capabilities["anion"] is True
        assert device.get_attribute(DeviceAttributes.anion) is False
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.anion, enabled)
            sent = send.call_args.args[0]
            assert isinstance(sent, StateSet)
            assert bool(sent._body[8] & 0x20) is enabled

            # Public C0 capture from midea_ac_lan issue 728.
            body = bytearray.fromhex(
                "c00146667f7f00000020005d6e0a000500000000000000045802000088f0",
            )
            body[9] = 0x20 if enabled else 0
            status = device.process_message(self._response(body))
            assert status[DeviceAttributes.anion] is enabled
            device.set_target_temperature(23.0, None)
            assert bool(send.call_args.args[0]._body[8] & 0x20) is enabled

    @staticmethod
    def _b5_capability_response(*tags: int) -> bytes:
        """Build a B5 capability-query response advertising the given tags."""
        body = bytearray([ListTypes.B5, len(tags)])
        for tag in tags:
            body += bytes([tag & 0xFF, tag >> 8, 0x01, 0x01])
        body.append(0x00)
        header = bytearray([0xAA, 0, 0xAC, 0, 0, 0, 0, 0, 1, 3])
        header[1] = len(header) + len(body)
        frame = header + body
        frame.append(MessageBase.checksum(frame[1:]))
        return bytes(frame)

    def test_air_records_decode_from_a_live_notification(self) -> None:
        """Decode purify/humidify switches and the shared blower speed."""
        device = self._make_device("22019023", 44204)
        status = device.process_message(
            bytes.fromhex(
                "aa34ac00000000000105"
                "b5042700003202090150001e001e001d0033020a0250000058028a022a02"
                "3502070150002d2d4639011730",
            ),
        )
        # Current CO2 (0x022a), not the start/stop thresholds 600 and 650.
        assert status["indoor_co2"] == 554
        assert status["humidify"] is False
        assert status["purify"] is False
        assert status["fresh_air_power"] is True
        # 0x0233 (fresh_air) power byte is 0x02 -> on, so the shared speed is
        # published; byte 1 == 0x50 (80) -> "high".
        assert status["auxiliary_fan_mode"] == "high"
        assert status["fresh_air_mode"] == "high"
        # The raw records are cached verbatim for echo-on-set.
        assert device._air_records[CapabilityTag.purify] == bytes.fromhex(
            "0150001e001e001d00",
        )
        assert device._air_records[CapabilityTag.humidify] == bytes.fromhex(
            "0150002d2d4639",
        )

    @pytest.mark.parametrize(
        ("attr", "value", "prefix"),
        [
            ("fresh_air_power", False, "0128"),
            ("fresh_air_mode", "high", "0250"),
            ("fresh_air_fan_speed", 60, "023c"),
            ("auxiliary_fan_mode", "high", "0250"),
        ],
    )
    def test_fresh_air_set_preserves_mode_and_co2(
        self,
        attr: str,
        value: bool | str | int,
        prefix: str,
    ) -> None:
        """Both direct and shared controls preserve the 0x0233 payload."""
        device = self._make_device("22019023", 44204)
        tail = "010258028a022a02"
        device.process_message(
            self._response(bytearray.fromhex(f"b50133020a0228{tail}0100"), 5),
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute(attr, value)
        body = bytes(send.call_args.args[0].body)
        assert body.count(bytes.fromhex("33020a")) == 1
        assert bytes.fromhex(f"33020a{prefix}{tail}") in body

    def test_fresh_air_tail_tracks_latest_full_record(self) -> None:
        """Silent speed still reports settings, while short reports omit them."""
        device = self._make_device("22019023", 44204)
        for record in ("0a0228000058028a022a02", "0a0214010259028b022b02", "020214"):
            device.process_message(
                self._response(bytearray.fromhex(f"b5013302{record}0100"), 5),
            )
        message = device.make_newprotocol_message_set("fresh_air_mode", "high")
        expected = bytes.fromhex("33020a0250010259028b022b02")
        assert expected in bytes(message.body)
        with patch.object(device, "build_send") as send:
            device.set_attribute("auxiliary_fan_mode", "high")
        assert expected in bytes(send.call_args.args[0].body)

    def test_fresh_air_silent_power_updates_shared_cache(self) -> None:
        """A shared speed change must not restart fresh air after an off report."""
        device = self._make_device("22019023", 44204)
        for record in ("0a0228000058028a022a02", "020114"):
            status = device.process_message(
                self._response(bytearray.fromhex(f"b5013302{record}0100"), 5),
            )
        assert status["auxiliary_fan_mode"] == "off"
        with patch.object(device, "build_send") as send:
            device.set_attribute("auxiliary_fan_mode", "high")
            send.assert_not_called()
            device.process_message(
                self._response(bytearray.fromhex("b50133020202140100"), 5),
            )
            assert device.get_attribute("fresh_air_fan_speed") == 20
            device.set_attribute("auxiliary_fan_mode", "high")
        assert bytes.fromhex("33020a0250000058028a022a02") in bytes(
            send.call_args.args[0].body,
        )

    def test_silent_speed_is_specific_to_fresh_air(self) -> None:
        """A purify record at speed 20 cannot enable shared fan writes."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            self._response(bytearray.fromhex("b5013202090214001e001e001d000100"), 5),
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute("auxiliary_fan_mode", "high")
        send.assert_not_called()

    def test_incomplete_fresh_air_record_is_ignored(self) -> None:
        """A lone power byte must not replace a complete 0x0233 report."""
        device = self._make_device("22019023", 44204)
        for record in ("0a0228000058028a022a02", "0101"):
            device.process_message(
                self._response(bytearray.fromhex(f"b5013302{record}0100"), 5),
            )
        assert device.get_attribute("fresh_air_power") is True
        message = device.make_newprotocol_message_set("fresh_air_mode", "high")
        assert bytes.fromhex("33020a0250000058028a022a02") in bytes(message.body)

    def test_shared_speed_keeps_unknown_fresh_air_layout(self) -> None:
        """A longer record must not be truncated to a cached ten-byte layout."""
        device = self._make_device("test_model", 1)
        for record in ("0a0228000058028a022a02", "0b0228010259028b022b0203"):
            device.process_message(
                self._response(bytearray.fromhex(f"b5013302{record}0100"), 5),
            )
        with patch.object(device, "build_send") as send:
            device.set_attribute("auxiliary_fan_mode", "high")
        expected = bytes.fromhex("33020b0250010259028b022b0203")
        assert expected in bytes(send.call_args.args[0].body)

    def test_fresh_air_short_report_keeps_legacy_padding(self) -> None:
        """No mode or CO2 values are available for the two-byte variant."""
        device = self._make_device("test_model", 1)
        device.process_message(
            self._response(bytearray.fromhex("b50133020202280100"), 5),
        )
        message = device.make_newprotocol_message_set("fresh_air_mode", "high")
        assert bytes.fromhex("33020a0250") + bytes(8) in bytes(message.body)

    def test_air_set_preserves_reported_sensor_fields(self) -> None:
        """Echo the device record and change only the power byte on a switch."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            bytes.fromhex(
                "aa1aac00000000000105b5013202090228001e001e001c0001a21c",
            ),
        )
        assert device.get_attribute("purify") is True
        assert device.get_attribute("auxiliary_fan_mode") == "low"
        with patch.object(device, "build_send") as send:
            device.set_attribute("purify", False)
        message = send.call_args.args[0]
        assert message.body[0] == ListTypes.B0
        # Only the power byte flips 0x02 -> 0x01; speed and CO2/PM bytes stay.
        # The packed purify record (tag 0x0232, len 9) is echoed verbatim
        # except for that one byte.
        assert bytes.fromhex("3202090128001e001e001c00") in bytes(message.body)

    def test_shared_speed_write_targets_only_active_records(self) -> None:
        """Rewrite the shared speed byte of every currently-on record."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            bytes.fromhex(
                "aa34ac00000000000105"
                "b5042700003202090150001e001e001d0033020a0250000058028a022a02"
                "3502070150002d2d4639011730",
            ),
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute("auxiliary_fan_mode", "low")
        message = send.call_args.args[0]
        body = bytes(message.body)
        # Only fresh_air (0x0233) reports power 0x02 (on); purify/humidify are
        # 0x01 (off). So just the fresh_air record carries the new shared speed
        # 0x28 (40 -> "low"), and its sensor bytes are preserved.
        assert bytes.fromhex("33020a0228000058028a022a02") in body
        # The inactive records are not rewritten/sent.
        assert bytes.fromhex("320209") not in body
        assert bytes.fromhex("350207") not in body

    def test_shared_speed_write_noop_when_all_air_off(self) -> None:
        """Send nothing when no air function is active to carry the speed."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            bytes.fromhex(
                "aa34ac00000000000103b103320200090164001e001e001f00"
                "3302000a0164000058028a023602350200070164002d2d463900bb00",
            ),
        )
        # Every record reports power 0x02 (B1 fresh_air encoding) but the
        # purify/humidify records use 0x01=off; shared-speed with no active
        # record sends nothing.
        with patch.object(device, "build_send") as send:
            device.set_attribute("auxiliary_fan_mode", "medium")
        send.assert_not_called()

    def test_air_capability_enabled_by_b5_advertisement(self) -> None:
        """Enable the air options on any model that advertises them in B5.

        This is the default capability-driven path, kept for generality: a model
        that is not force-enabled in AC_MODEL_CAPABILITIES still gains the
        controls if its B5 reply advertises the flags. The three air attributes
        are always declared regardless.
        """
        device = self._make_device("test_model", 1)
        assert "humidify" in device.attributes
        assert "purify" in device.attributes
        assert "auxiliary_fan_mode" in device.attributes
        # An ungated model with no advertisement offers no shared-blower options.
        assert device.auxiliary_fan_modes == []
        device.process_message(
            self._b5_capability_response(
                CapabilityTag.purify,
                CapabilityTag.fresh_air_1,
                CapabilityTag.humidify,
            ),
        )
        assert device.capabilities.get("purify")
        assert device.capabilities.get("humidify")
        assert device.auxiliary_fan_modes == ["low", "medium", "high", "full"]

    def test_air_capabilities_seeded_for_colmo_model(self) -> None:
        """Force-enable the air flags for the verified model without any B5.

        The COLMO hardware (22019023 / 44204) never advertises these flags, so
        the model gate seeds them at init and the controls become usable.
        """
        device = self._make_device("22019023", 44204)
        assert device.capabilities.get("purify")
        assert device.capabilities.get("fresh_air_1")
        assert device.capabilities.get("humidify")
        assert device.auxiliary_fan_modes == ["low", "medium", "high", "full"]

    def test_air_isolated_query_appended_for_colmo(self) -> None:
        """Append the isolated air query only for the gated model."""
        device = self._make_device("22019023", 44204)
        queries = device.build_query()
        air_queries = [q for q in queries if isinstance(q, PropertiesAirQuery)]
        assert len(air_queries) == 1
        assert air_queries[0].properties == (
            int(CapabilityTag.purify),
            int(CapabilityTag.humidify),
        )
        # The air tags never ride in the shared dynamic batches; see
        # https://github.com/wuwentao/midea_ac_lan/issues/987.
        for query in queries:
            if isinstance(query, (PropertiesCapsQuery, PropertiesCapsQuery1)):
                assert int(CapabilityTag.purify) not in query.properties
                assert int(CapabilityTag.humidify) not in query.properties

    def test_air_feature_absent_on_other_models(self) -> None:
        """Leave other models untouched: no seeding and no isolated query."""
        device = self._make_device("test_model", 1)
        assert not device.capabilities.get("purify")
        assert not device.capabilities.get("humidify")
        assert not device.capabilities.get("fresh_air_1")
        assert device.auxiliary_fan_modes == []
        assert not any(isinstance(q, PropertiesAirQuery) for q in device.build_query())
        # The shared attributes still exist, at their defaults.
        assert device.get_attribute("purify") is None
        assert device.get_attribute("auxiliary_fan_mode") is None

    def test_air_customize_can_disable_seeded_capability(self) -> None:
        """Keep customize able to override a seeded air flag (high priority)."""
        device = MideaACDevice(
            name="COLMO Custom Device",
            device_id=2,
            ip_address="192.168.1.2",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="22019023",
            subtype=44204,
            customize='{"capabilities": {"purify": false}}',
        )
        # Customize overrides the seed for purify; humidify/fresh_air remain, so
        # the shared blower options stay available.
        assert not device.capabilities.get("purify")
        assert device.capabilities.get("humidify")
        assert device.auxiliary_fan_modes == ["low", "medium", "high", "full"]

    def test_air_set_noop_without_a_reported_record(self) -> None:
        """Send nothing for a switch whose record the device never reported."""
        device = self._make_device("22019023", 44204)
        # Only the humidify record was reported; a purify set has nothing to
        # echo, so no frame is built.
        device.process_message(
            bytes.fromhex("aa15ac00000000000105b50135020602282d2d463943"),
        )
        assert device.get_attribute("humidify") is True
        with patch.object(device, "build_send") as send:
            device.set_attribute("purify", True)
            # An unknown shared-blower mode has no matching speed, so nothing
            # is sent either.
            device.set_attribute("auxiliary_fan_mode", "turbo")
        send.assert_not_called()

    def test_humidify_set_sends_air_frame_for_gated_model(self) -> None:
        """Humidify is settable through the air dispatch, not silently dropped.

        humidify is a read-only sensor name on plain ACs, so it used to sit in
        the set_attribute exclusion list; the air feature reuses the name as a
        writable switch, so the exclusion was removed and the set must now reach
        _make_air_record_set and emit a frame.
        """
        device = self._make_device("22019023", 44204)
        device.process_message(
            bytes.fromhex("aa15ac00000000000105b50135020602282d2d463943"),
        )
        assert device.get_attribute("humidify") is True
        with patch.object(device, "build_send") as send:
            device.set_attribute("humidify", False)
        message = send.call_args.args[0]
        # The humidify record (tag 0x0235) is echoed with only the power byte
        # flipped 0x02 -> 0x01; the shared speed and sensor bytes are preserved.
        assert bytes.fromhex("35020601282d2d4639") in bytes(message.body)

    def test_humidify_set_noop_on_plain_ac(self) -> None:
        """Setting humidify on a model with no air record stays a no-op."""
        device = self._make_device("test_model", 1)
        with patch.object(device, "build_send") as send:
            device.set_attribute("humidify", True)
        send.assert_not_called()

    def test_air_query_armed_by_b5_advertisement_on_other_models(self) -> None:
        """A non-gated model that advertises the flags gets the isolated query.

        This is the default "query capabilities then enable" path: once B5
        reports purify/humidify, build_query appends the isolated air query so
        the exposed auxiliary_fan_modes control has a record to act on, instead
        of showing a control that can never take effect.
        """
        device = self._make_device("test_model", 1)
        # Before any advertisement there is nothing to query.
        assert not any(isinstance(q, PropertiesAirQuery) for q in device.build_query())
        device.process_message(
            self._b5_capability_response(
                CapabilityTag.purify,
                CapabilityTag.humidify,
            ),
        )
        air_queries = [
            q for q in device.build_query() if isinstance(q, PropertiesAirQuery)
        ]
        assert len(air_queries) == 1
        assert air_queries[0].properties == (
            int(CapabilityTag.purify),
            int(CapabilityTag.humidify),
        )

    def test_enable_uses_active_shared_speed_not_stale_record(self) -> None:
        """Enabling a function adopts the live shared speed of an active record.

        The purify/fresh_air/humidify records share one physical blower. With
        fresh air running at 40 and a stale purify record cached at 80, enabling
        purify must write the live 40, not shove the shared blower back to 80.
        """
        device = self._make_device("22019023", 44204)
        device._air_records[CapabilityTag.fresh_air_1] = bytearray(
            bytes.fromhex("0228000058028a022a02"),  # on, speed 0x28 (40)
        )
        device._air_records[CapabilityTag.purify] = bytearray(
            bytes.fromhex("0150001e001e001d00"),  # off, stale speed 0x50 (80)
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute("purify", True)
        body = bytes(send.call_args.args[0].body)
        # purify powered on at the live shared speed 0x28 (40), not stale 0x50.
        assert bytes.fromhex("3202090228001e001e001d00") in body
        assert bytes.fromhex("3202090250001e001e001d00") not in body

    def test_enable_uses_own_speed_when_all_air_off(self) -> None:
        """Enabling a function with every record off keeps the record's own speed.

        With no air function currently running there is no live shared speed to
        adopt, so _effective_air_speed falls back to the record's own last
        reported speed rather than inventing one.
        """
        device = self._make_device("22019023", 44204)
        device._air_records[CapabilityTag.purify] = bytearray(
            bytes.fromhex("0150001e001e001d00"),  # off, own speed 0x50 (80)
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute("purify", True)
        body = bytes(send.call_args.args[0].body)
        # Powered on at its own reported speed 0x50: no active record to borrow.
        assert bytes.fromhex("3202090250001e001e001d00") in body

    def test_followup_air_set_builds_on_commanded_state(self) -> None:
        """A rapid second air set sees the state the first set just commanded.

        _make_air_record_set echoes the cached records; without mirroring a
        just-sent frame into the cache, setting purify off then changing the
        shared speed before a status reply would re-send purify as powered on.
        """
        device = self._make_device("22019023", 44204)
        device._air_records[CapabilityTag.purify] = bytearray(
            bytes.fromhex("0250001e001e001d00"),  # purify on, speed 80
        )
        device._air_records[CapabilityTag.fresh_air_1] = bytearray(
            bytes.fromhex("0250000058028a022a02"),  # fresh_air on, speed 80
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute("purify", False)
            device.set_attribute("auxiliary_fan_mode", "low")
        # The second (speed) frame must not re-power purify: the first set's
        # commanded off-state was mirrored into the cache, so only the still-on
        # fresh_air record carries the new shared speed.
        second = bytes(send.call_args_list[1].args[0].body)
        assert bytes.fromhex("320209") not in second
        assert bytes.fromhex("3302") in second

    @pytest.mark.parametrize(
        ("attr", "value", "power", "speed"),
        [
            ("fresh_air_power", True, True, 80),
            ("fresh_air_power", False, False, 80),
            ("fresh_air_mode", "off", False, 80),
            ("fresh_air_mode", False, False, 80),
            ("fresh_air_fan_speed", 0, False, 80),
            ("fresh_air_mode", "medium", True, 60),
            ("fresh_air_fan_speed", 40, True, 40),
        ],
    )
    def test_fresh_air_after_shared_speed_change(
        self,
        attr: str,
        value: bool | str | int,
        power: bool,
        speed: int,
    ) -> None:
        """A second command before read-back must not undo the pending gear."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            self._response(bytearray.fromhex("b50133020a0228000058028a022a020100"), 5),
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute("auxiliary_fan_mode", "high")
            device.set_attribute(attr, value)
        assert send.call_args.args[0].fresh_air_1 == [power, speed]

    def test_failed_shared_speed_change_preserves_fresh_air_speed(self) -> None:
        """A failed send must not update either source of the next command."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            self._response(bytearray.fromhex("b50133020a0228000058028a022a020100"), 5),
        )
        with (
            patch.object(device, "build_send", side_effect=SocketException),
            pytest.raises(SocketException),
        ):
            device.set_attribute("auxiliary_fan_mode", "high")
        assert device._air_records[CapabilityTag.fresh_air_1][1] == 40
        assert device.get_attribute("fresh_air_fan_speed") == 40

    def test_latest_active_air_speed_survives_partial_replies(self) -> None:
        """A fresh-air update changes the blower even when purify arrived first."""
        device = self._make_device("22019023", 44204)
        for body, expected in (
            ("b5013202090228001e001e001d000100", "low"),
            ("b50133020a0228000058028a022a020100", "low"),
            ("b50133020a0250000058028a022a020100", "high"),
            ("b5013502070128002d2d46390100", "high"),
            ("b50133020a0150000058028a022a020100", "high"),
        ):
            status = device.process_message(self._response(bytearray.fromhex(body), 5))
            assert status["auxiliary_fan_mode"] == expected
        with patch.object(device, "build_send") as send:
            device.set_attribute("humidify", True)
        assert send.call_args.args[0].air_records[CapabilityTag.humidify][1] == 80

    def test_fresh_air_command_updates_other_active_air_records(self) -> None:
        """A rapid enable uses the new fresh-air gear before read-back."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            self._response(
                bytearray.fromhex(
                    "b5033202090228001e001e001d0033020a0228000058028a022a02"
                    "3502070128002d2d46390100",
                ),
                5,
            ),
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute("fresh_air_mode", "high")
            device.set_attribute("humidify", True)
        assert send.call_args.args[0].air_records[CapabilityTag.humidify][1] == 80

    @pytest.mark.parametrize("active", [True, False])
    def test_purify_reply_updates_running_fresh_air(self, active: bool) -> None:
        """Only running fresh air follows a purify-only speed report."""
        device = self._make_device("22019023", 44204)
        power = "02" if active else "01"
        device.process_message(
            self._response(
                bytearray.fromhex(f"b50133020a{power}28000058028a022a020100"),
                5,
            ),
        )
        status = device.process_message(
            self._response(bytearray.fromhex("b5013202090250001e001e001d000100"), 5),
        )
        if active:
            assert status["fresh_air_fan_speed"] == 80
            assert status["fresh_air_mode"] == "high"
        else:
            assert device.get_attribute("fresh_air_mode") == "off"
            assert device._air_records[CapabilityTag.fresh_air_1][1] == 40
        with patch.object(device, "build_send") as send:
            device.set_attribute("fresh_air_power", True)
        assert send.call_args.args[0].fresh_air_1 == [True, 80 if active else 40]

    def test_inactive_air_reply_does_not_override_running_speed(self) -> None:
        """An isolated purify reply cannot change the speed of running fresh air."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            self._response(bytearray.fromhex("b50133020a0228000058028a022a020100"), 5),
        )
        status = device.process_message(
            self._response(bytearray.fromhex("b5013202090150001e001e001d000100"), 5),
        )
        assert status["auxiliary_fan_mode"] == "low"

    @pytest.mark.parametrize("attr", ["purify", "humidify"])
    def test_silent_is_not_a_shared_gear(self, attr: str) -> None:
        """Fresh air accepts 20, but enabling another function needs a valid gear."""
        device = self._make_device("22019023", 44204)
        device.process_message(
            self._response(
                bytearray.fromhex(
                    "b5033202090150001e001e001d0033020a0228000058028a022a02"
                    "3502070150002d2d46390100",
                ),
                5,
            ),
        )
        with patch.object(device, "build_send") as send:
            device.set_attribute("fresh_air_mode", "silent")
            assert send.call_args.args[0].fresh_air_1 == [True, 20]
            device.set_attribute("fresh_air_power", True)
            assert send.call_args.args[0].fresh_air_1 == [True, 20]
            device.set_attribute(attr, True)
        assert send.call_args.args[0].air_records[CapabilityTag[attr]][1] == 40

    def test_air_cache_unchanged_when_send_fails(self) -> None:
        """A failed air send leaves the record cache untouched (no optimism).

        The cache is mirrored only after build_send returns, so a send that
        raises must not leave the commanded state committed.
        """
        device = self._make_device("22019023", 44204)
        device._air_records[CapabilityTag.purify] = bytearray(
            bytes.fromhex("0250001e001e001d00"),  # purify on
        )
        with (
            patch.object(device, "build_send", side_effect=SocketException),
            pytest.raises(SocketException),
        ):
            device.set_attribute("purify", False)
        # Still powered on: the optimistic update never ran.
        assert device._air_records[CapabilityTag.purify][0] == AIR_RECORD_POWER_ON

    def test_fresh_air_write_mirrors_cached_shared_record(self) -> None:
        """A fresh-air write folds its sent power/speed into the 0x0233 record.

        fresh_air_power/fresh_air_mode write the fresh_air_1 field, not
        air_records, yet 0x0233 shares the one blower. Mirroring the sent
        power/speed keeps _effective_air_speed and the "all air off" check in
        step with the command until the next device report arrives.
        """
        device = self._make_device("22019023", 44204)
        device._fresh_air_version = DeviceAttributes.fresh_air_1
        device._air_records[CapabilityTag.fresh_air_1] = bytearray(
            bytes.fromhex("0228000058028a022a02"),  # on, speed 0x28 (40)
        )
        # Raising the shared speed mirrors on/80 into the cached record,
        # preserving the trailing sensor bytes.
        with patch.object(device, "build_send"):
            device.set_attribute("fresh_air_mode", "high")
        assert bytes(device._air_records[CapabilityTag.fresh_air_1]) == bytes.fromhex(
            "0250000058028a022a02",  # still on, speed now 0x50 (80), tail kept
        )
        # Turning fresh air off mirrors the off power byte, so it stops counting
        # as an active shared-blower record.
        with patch.object(device, "build_send") as send:
            device.set_attribute("fresh_air_power", False)
        assert send.call_args.args[0].fresh_air_1 == [False, 80]
        assert device._air_records[CapabilityTag.fresh_air_1][0] == AIR_RECORD_POWER_OFF

    def test_customize_accepts_bcd_energy_binary_power_format(self) -> None:
        """Test customize can select BCD energy with binary realtime power."""
        device = MideaACDevice(
            name="Custom Power Format Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="test_model",
            subtype=1,
            customize='{"power_analysis_method": 101}',
        )

        assert device._power_analysis_method == PowerFormats.BCD_ENERGY_BINARY_POWER

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [
            ("00000Q16", 16),
            ("00000Q1B", 16),
            ("00000Q1F", 16),
            ("00000Q15", 0),
            ("00000Q15", 8),
        ],
    )
    def test_binary_power_analysis_is_default_for_model_subtype_pair(
        self,
        model: str,
        subtype: int,
    ) -> None:
        """Apply method 12 only to explicitly supported model/subtype pairs."""
        device = self._make_device(model, subtype)

        assert device._default_power_analysis_method == PowerFormats.BINARY1
        assert device._power_analysis_method == PowerFormats.BINARY1

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [("00000Q1B", 0), ("00000Q1F", 44204), ("00000Q1B", 44204)],
    )
    def test_unverified_power_analysis_pairs_keep_bcd_default(
        self,
        model: str,
        subtype: int,
    ) -> None:
        """Keep BCD for variants without binary-format evidence."""
        device = self._make_device(model, subtype)

        assert device._default_power_analysis_method == PowerFormats.BCD
        assert device._power_analysis_method == PowerFormats.BCD

    def test_power_analysis_customize_overrides_model_default(self) -> None:
        """Keep an explicit power analysis customization over the model default."""
        device = MideaACDevice(
            name="Customized Power Format Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="00000Q1B",
            subtype=16,
            customize='{"power_analysis_method": 1}',
        )

        assert device._default_power_analysis_method == PowerFormats.BINARY1
        assert device._power_analysis_method == PowerFormats.BCD

    def test_power_analysis_customize_can_enable_binary_for_other_subtype(self) -> None:
        """Allow users to opt into binary decoding for another subtype."""
        device = MideaACDevice(
            name="Customized Power Format Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="00000Q1F",
            subtype=44204,
            customize='{"power_analysis_method": 12}',
        )

        assert device._default_power_analysis_method == PowerFormats.BCD
        assert device._power_analysis_method == PowerFormats.BINARY1

    def test_set_attribute(self) -> None:
        """Test set attribute."""
        with (
            patch.object(self.device, "send_message_v2") as mock_build_send,
            patch(
                "midealan.devices.ac.MessageACResponse",
            ) as mock_message_response,
        ):
            self.device.set_attribute(DeviceAttributes.power.value, True)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.power.value, False)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.mode.value, 2)
            mock_build_send.assert_called()

            self.device.set_target_temperature(26, 2)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.prompt_tone.value, False)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.screen_display.value, False)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.breezeless.value, False)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.indirect_wind.value, False)
            mock_build_send.assert_called()

            self.device.set_attribute(
                DeviceAttributes.screen_display_alternate.value,
                False,
            )
            mock_build_send.assert_called()

            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = True
            mock_message.timer = 30
            mock_message.fresh_air_power = False
            mock_message.fresh_air_1 = 1

            self.device.process_message(b"")

            self.device.set_attribute(DeviceAttributes.fresh_air_power.value, True)
            mock_build_send.assert_called()

            mock_message.fresh_air_1 = None
            mock_message.fresh_air_2 = 1
            self.device.process_message(b"")

            self.device.set_attribute(DeviceAttributes.fresh_air_mode.value, "Medium")
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.fresh_air_fan_speed.value, 50)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.comfort_mode.value, True)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.power_saving.value, True)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.fresh_air_mode.value, False)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.out_silent.value, True)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.out_silent.value, False)
            mock_build_send.assert_called()

    def test_set_attribute_angles_and_rate_select(self) -> None:
        """Test set attribute for wind angles and rate select."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.wind_lr_angle.value, "left")
            message = mock_build_send.call_args[0][0]
            assert message.wind_lr_angle == 1

            self.device.set_attribute(DeviceAttributes.wind_ud_angle.value, "up")
            message = mock_build_send.call_args[0][0]
            assert message.wind_ud_angle == 1

            # 5-level device: "40" maps back to raw value 40
            self.device._capabilities["rate_select"] = 2
            self.device.set_attribute(DeviceAttributes.rate_select.value, "40")
            message = mock_build_send.call_args[0][0]
            assert message.rate_select == 40

            # 2-level device: only 50/75/100 are valid gears
            self.device._capabilities["rate_select"] = 1
            self.device.set_attribute(DeviceAttributes.rate_select.value, "75")
            message = mock_build_send.call_args[0][0]
            assert message.rate_select == 75

            # Value not in the active level map resolves to None
            self.device.set_attribute(DeviceAttributes.rate_select.value, "40")
            message = mock_build_send.call_args[0][0]
            assert message.rate_select is None

    @pytest.mark.parametrize(
        ("capability_value", "expected_byte"),
        [(0x01, 0x01), (0x02, 0x02), (0x03, 0x03), (True, 0x03), (None, 0x03)],
    )
    def test_out_silent_uses_capability_activation_value(
        self,
        capability_value: int | bool | None,
        expected_byte: int,
    ) -> None:
        """Test out_silent uses a numeric B5 value and keeps the legacy fallback."""
        if capability_value is not None:
            self.device._capabilities[DeviceAttributes.out_silent.value] = (
                capability_value
            )

        message = self.device.make_newprotocol_message_set(
            DeviceAttributes.out_silent,
            True,
        )

        # prompt_tone is packed first; the 0xCD value is the second property.
        assert message.body[9] == expected_byte

    def test_set_attribute_fresh_air_mode_named_speed(self) -> None:
        """Test set attribute for fresh air mode with a named fan speed."""
        self.device._fresh_air_version = DeviceAttributes.fresh_air_1
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.fresh_air_mode.value, "medium")
            message = mock_build_send.call_args[0][0]
            assert message.fresh_air_1 == [True, 60]

            self.device.set_attribute(DeviceAttributes.fresh_air_mode.value, "off")
            message = mock_build_send.call_args[0][0]
            assert message.fresh_air_1 == [False, 0]

    def test_newprotocol_fresh_air_without_detected_version(self) -> None:
        """Fresh-air controls remain unset until a protocol version is detected."""
        self.device._fresh_air_version = None

        power = self.device.make_newprotocol_message_set(
            DeviceAttributes.fresh_air_power,
            True,
        )
        speed = self.device.make_newprotocol_message_set(
            DeviceAttributes.fresh_air_fan_speed,
            60,
        )

        assert power.fresh_air_1 is None
        assert power.fresh_air_2 is None
        assert speed.fresh_air_1 is None
        assert speed.fresh_air_2 is None

    def test_fresh_air_mode_full_speed(self) -> None:
        """A speed at the highest threshold exhausts the preset lookup."""
        assert (
            self.device._fresh_air_mode(
                True,
                100,
                MideaACDevice._fresh_air_fan_speeds,
            )
            == "full"
        )

    def test_set_screen_display_is_idempotent(self) -> None:
        """screen_display toggles only when the requested state differs.

        The firmware exposes a toggle-only command, so setting the switch to
        its current state must send nothing; only a differing request emits a
        single ToggleDisplay.
        https://github.com/wuwentao/midea_ac_lan/issues/623
        """
        with patch.object(self.device, "build_send") as mock_build_send:
            # Currently off: turning off again is a no-op.
            self.device._attributes[DeviceAttributes.screen_display] = False
            self.device.set_attribute(DeviceAttributes.screen_display.value, False)
            mock_build_send.assert_not_called()

            # Currently off: turning on sends one toggle.
            self.device.set_attribute(DeviceAttributes.screen_display.value, True)
            mock_build_send.assert_called_once()
            assert isinstance(mock_build_send.call_args[0][0], ToggleDisplay)

            mock_build_send.reset_mock()

            # Currently on: turning on again is a no-op.
            self.device._attributes[DeviceAttributes.screen_display] = True
            self.device.set_attribute(DeviceAttributes.screen_display.value, True)
            mock_build_send.assert_not_called()

            # Currently on: turning off sends one toggle.
            self.device.set_attribute(DeviceAttributes.screen_display.value, False)
            mock_build_send.assert_called_once()
            assert isinstance(mock_build_send.call_args[0][0], ToggleDisplay)
            assert mock_build_send.call_args[0][0].mode == DisplayToggleMode.LEGACY

    @pytest.mark.parametrize(
        ("model", "sn8"),
        [("00000Q13", None), ("marketing-name", "00000Q13")],
    )
    def test_set_screen_display_uses_lua_frame_for_q13(
        self,
        model: str,
        sn8: str | None,
    ) -> None:
        """Models with a verified Lua toggle use its dedicated body."""
        self.device._model = model
        self.device._sn8 = sn8
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device._attributes[DeviceAttributes.screen_display] = False
            self.device.set_attribute(DeviceAttributes.screen_display.value, True)
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, ToggleDisplay)
            assert message.mode == DisplayToggleMode.LUA_61

    @pytest.mark.parametrize(
        ("model", "sn8"),
        [
            ("22040023", None),
            ("marketing-name", "22040023"),
            ("22390001", None),
            ("marketing-name", "22390001"),
            ("22390003", None),
            ("marketing-name", "22390003"),
        ],
    )
    def test_set_screen_display_uses_c1_lua_frame(
        self,
        model: str,
        sn8: str | None,
    ) -> None:
        """Models with a C1 Lua toggle select its longer display body."""
        self.device._model = model
        self.device._sn8 = sn8
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device._attributes[DeviceAttributes.screen_display] = False
            self.device.set_attribute(DeviceAttributes.screen_display.value, True)
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, ToggleDisplay)
            assert message.mode == DisplayToggleMode.LUA_C1

    @pytest.mark.parametrize(
        ("model", "sn8"),
        [
            ("24", None),
            ("marketing-name", "24"),
            ("75", None),
            ("marketing-name", "75"),
        ],
    )
    def test_lua_protocol_ids_do_not_select_display_frame(
        self,
        model: str,
        sn8: str | None,
    ) -> None:
        """Lua protocol IDs are not device model/SN8 routing keys."""
        self.device._model = model
        self.device._sn8 = sn8
        assert self.device._display_toggle_mode() == DisplayToggleMode.LEGACY

    def test_set_attribute_eco_mode_resets_exclusive_modes(self) -> None:
        """Test eco mode set resets comfort and frost protect on general set."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.eco_mode.value, True)
            message = mock_build_send.call_args[0][0]
            assert message.eco_mode is True
            assert message.boost_mode is False
            assert message.sleep_mode is False
            assert message.comfort_mode is False
            assert message.frost_protect is False

    def test_set_aux_heat_mode_aux_only(self) -> None:
        """aux_only sets independent_ptc and forces heat + power on."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "aux_only",
            )
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, StateSet)
            assert message.independent_ptc is True
            assert message.aux_heating is False
            assert message.power is True
            assert message.mode == 4  # HEAT_MODE

    def test_set_aux_heat_mode_aux_heat(self) -> None:
        """aux_heat sets PTCValue (aux_heating), not independent_ptc."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "aux_heat",
            )
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, StateSet)
            assert message.aux_heating is True
            assert message.independent_ptc is False
            assert message.power is True
            assert message.mode == 4  # HEAT_MODE

    def test_set_aux_heat_mode_from_dry_clears_dry_and_fan(self) -> None:
        """Forcing heat from DRY clears the dry flag and forces fan to AUTO."""
        self.device._attributes[DeviceAttributes.mode] = 3  # DRY_MODE
        self.device._attributes[DeviceAttributes.dry] = True
        self.device._attributes[DeviceAttributes.fan_speed] = 40
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "aux_only",
            )
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, StateSet)
            assert message.mode == 4  # HEAT_MODE
            assert message.dry is False
            assert message.fan_speed == 102
        # The cache mirrors the dry/fan_speed actually sent, so a follow-up
        # write rebuilt from the cache does not resend the stale DRY state.
        assert self.device.attributes[DeviceAttributes.dry] is False
        assert self.device.attributes[DeviceAttributes.fan_speed] == 102

    def test_set_aux_heat_mode_off(self) -> None:
        """Turn off clears both electric aux-heat flags without forcing heat."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.aux_heat_mode.value, "off")
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, StateSet)
            assert message.aux_heating is False
            assert message.independent_ptc is False

    def test_set_aux_heat_mode_unknown_is_ignored(self) -> None:
        """An unknown aux_heat_mode value sends nothing."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "bogus",
            )
            mock_build_send.assert_not_called()

    def test_set_aux_heat_mode_syncs_cache_after_send(self) -> None:
        """A successful aux_only send updates the cache so a follow-up keeps it."""
        with patch.object(self.device, "build_send"):
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "aux_only",
            )
        # Cache now reflects the commanded state ...
        assert self.device.attributes[DeviceAttributes.aux_heat_mode] == "aux_only"
        assert self.device.attributes[DeviceAttributes.power] is True
        assert self.device.attributes[DeviceAttributes.mode] == 4  # HEAT_MODE
        # ... so an unrelated full-state write rebuilt from the cache keeps the
        # independent_ptc bit instead of clearing it.
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_target_temperature(24, None)
            follow_up = mock_build_send.call_args[0][0]
            assert isinstance(follow_up, StateSet)
            assert follow_up.independent_ptc is True

    def test_aux_heat_supersedes_pending_power_off(self) -> None:
        """Forcing heat must supersede an unconfirmed turn-off."""
        self.device._attributes[DeviceAttributes.power] = True
        with patch.object(self.device, "build_send") as send:
            self.device.set_attribute(DeviceAttributes.power, False)
            self.device.set_attribute(DeviceAttributes.aux_heat_mode, "aux_heat")
            self.device.set_target_temperature(24, None)
            assert send.call_args.args[0].power
            assert send.call_args.args[0].mode == 4

    def test_aux_heating_does_not_confirm_pending_fan(self) -> None:
        """A legacy PTC write carries fan speed without publishing it as confirmed."""
        with patch.object(self.device, "build_send") as send:
            self.device.set_attribute(DeviceAttributes.fan_speed, 40)
            self.device.set_attribute(DeviceAttributes.aux_heating, True)
            assert send.call_args.args[0].fan_speed == 40
            assert self.device.attributes[DeviceAttributes.fan_speed] == 102

    def test_set_aux_heat_mode_not_cached_when_send_fails(self) -> None:
        """A failed send must not commit power/mode to the cache."""
        self.device._attributes[DeviceAttributes.power] = False
        self.device._attributes[DeviceAttributes.mode] = 1
        with (
            patch.object(self.device, "build_send", side_effect=OSError("send failed")),
            pytest.raises(OSError, match="send failed"),
        ):
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "aux_only",
            )
        assert self.device.attributes[DeviceAttributes.aux_heat_mode] == "off"
        assert self.device.attributes[DeviceAttributes.power] is False
        assert self.device.attributes[DeviceAttributes.mode] == 1

    def test_legacy_aux_heating_overrides_aux_only(self) -> None:
        """An explicit aux_heating=False clears a cached aux_only state."""
        with patch.object(self.device, "build_send"):
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "aux_only",
            )
        assert self.device.attributes[DeviceAttributes.aux_heat_mode] == "aux_only"
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.aux_heating.value, False)
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, StateSet)
            assert message.independent_ptc is False
            assert message.aux_heating is False
        # The cache follows the legacy command, so aux_only is cleared.
        assert self.device.attributes[DeviceAttributes.aux_heat_mode] == "off"

    def test_set_aux_heat_mode_aux_only_subprotocol_fallback(self) -> None:
        """The BB subprotocol has no independent_ptc, so aux_only uses PTC."""
        self.device._used_subprotocol = True
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "aux_only",
            )
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, MessageSubProtocolSet)
            # No independent_ptc field on the subprotocol frame; the ordinary
            # PTC flag is enabled instead so electric heat still turns on.
            assert message.aux_heating is True
            assert not hasattr(message, "independent_ptc")
            assert message.power is True
            assert message.mode == 4  # HEAT_MODE

    def test_set_aux_heat_mode_aux_heat_subprotocol(self) -> None:
        """aux_heat on the BB subprotocol uses the ordinary PTC flag only."""
        self.device._used_subprotocol = True
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(
                DeviceAttributes.aux_heat_mode.value,
                "aux_heat",
            )
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, MessageSubProtocolSet)
            # The subprotocol frame has no independent_ptc field; aux_heat maps
            # to the ordinary PTC flag and does not trigger the aux_only
            # fallback branch.
            assert message.aux_heating is True
            assert not hasattr(message, "independent_ptc")
            assert message.power is True
            assert message.mode == 4  # HEAT_MODE

    def test_legacy_aux_heating_subprotocol_no_independent_ptc(self) -> None:
        """Legacy aux_heating on the subprotocol frame skips independent_ptc."""
        self.device._used_subprotocol = True
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.aux_heating.value, True)
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, MessageSubProtocolSet)
            # No independent_ptc attribute exists to clear on the subprotocol
            # frame, but the cache is still resynced from the command.
            assert message.aux_heating is True
            assert not hasattr(message, "independent_ptc")
        assert self.device.attributes[DeviceAttributes.aux_heat_mode] == "aux_heat"

    def test_process_message_derives_aux_heat_mode(self) -> None:
        """aux_heat_mode is derived from the two status flags, aux_only wins."""
        with patch("midealan.devices.ac.MessageACResponse") as mock_response:
            mock_message = mock_response.return_value
            mock_message.used_subprotocol = False
            mock_message.fresh_air_power = False
            mock_message.independent_ptc = True
            mock_message.aux_heating = True
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.aux_heat_mode.value] == "aux_only"

    @pytest.mark.parametrize("combined", [False, True])
    def test_set_attribute_mode_change_from_dry(self, combined: bool) -> None:
        """Keep the DRY exit flags in follow-up writes before a status arrives."""
        self.device._attributes[DeviceAttributes.mode] = 3  # DRY_MODE
        self.device._attributes[DeviceAttributes.dry] = True
        self.device._attributes[DeviceAttributes.fan_speed] = 40
        with patch.object(self.device, "build_send") as mock_build_send:
            if combined:
                self.device.set_target_temperature(23, 1)
            else:
                self.device.set_attribute(DeviceAttributes.mode.value, 1)
            message = mock_build_send.call_args[0][0]
            assert message.mode == 1
            assert message.power is True
            assert message.dry is False
            assert message.fan_speed == 102
            self.device.set_swing(True, False)
            follow_up = mock_build_send.call_args.args[0]
            assert not follow_up.dry
            assert follow_up.fan_speed == 102

    def test_set_attribute_mode_change_refreshes_temperature_limits(self) -> None:
        """Refresh mode-dependent limits before a follow-up temperature write."""
        self.device._attributes[DeviceAttributes.mode] = 2  # cool
        self.device._capabilities["temperature"] = {
            "cool": {"min": 16, "max": 30},
            "heat": {"min": 20, "max": 26},
        }
        self.device._refresh_temperature_limits()
        assert self.device.attributes[DeviceAttributes.min_temperature] == 16
        assert self.device.attributes[DeviceAttributes.max_temperature] == 30

        with patch.object(self.device, "build_send"):
            self.device.set_attribute(DeviceAttributes.mode.value, 4)

        assert self.device.attributes[DeviceAttributes.min_temperature] == 20
        assert self.device.attributes[DeviceAttributes.max_temperature] == 26

    def test_set_attribute_same_mode_preserves_temperature_limits(self) -> None:
        """Do not refresh mode limits when the requested mode is unchanged."""
        self.device._attributes[DeviceAttributes.mode] = 2
        self.device._attributes[DeviceAttributes.min_temperature] = 17
        self.device._attributes[DeviceAttributes.max_temperature] = 28
        self.device._capabilities["temperature"] = {
            "cool": {"min": 16, "max": 30},
        }

        with patch.object(self.device, "build_send"):
            self.device.set_attribute(DeviceAttributes.mode.value, 2)

        assert self.device.attributes[DeviceAttributes.min_temperature] == 17
        assert self.device.attributes[DeviceAttributes.max_temperature] == 28

    @pytest.mark.parametrize("speed", [60, "60"])
    def test_pending_fan_survives_swing_until_confirmed(self, speed: int | str) -> None:
        """A stale C0 must not undo a fan write in the following swing packet."""
        device = self._make_device("22040057", 44204)
        body = bytearray(32)
        # Fan only, 26 C, low fan, swing off, no presets.
        body[:4] = bytes((ListTypes.C0, 1, 0xAA, 40))
        device.process_message(self._response(body))
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.fan_speed, speed)
            assert device.attributes[DeviceAttributes.fan_speed] == 40
            device.process_message(self._response(body))
            device.set_swing(True, False)
            swing = send.call_args.args[0].body
            assert swing[3] == 60
            assert swing[7] == 0x3C

            # Confirm just the fan, then accept a remote change immediately.
            body[3] = 60
            device.process_message(self._response(body))
            body[3] = 80
            device.process_message(self._response(body))
            device.set_target_temperature(25, None)
            following = send.call_args.args[0].body
            assert following[3] == 80
            assert following[7] == 0x3C

    @pytest.mark.parametrize("subprotocol", [False, True])
    def test_pending_target_and_fan_writes(self, subprotocol: bool) -> None:
        """Keep an explicit mode and the latest fractional setpoint across writes."""
        self.device._used_subprotocol = subprotocol
        with patch.object(self.device, "build_send") as send:
            self.device.set_target_temperature(23, 2)
            self.device.set_attribute(DeviceAttributes.fan_speed, 60)
            assert send.call_args.args[0].target_temperature == 23
            self.device.set_target_temperature(24.5, None)
            assert send.call_args.args[0].fan_speed == 60
            self.device.set_attribute(DeviceAttributes.fan_speed, 40)
            message = send.call_args.args[0]
            assert message.power
            assert message.mode == 2
            assert message.target_temperature == 24.5
            assert message.fan_speed == 40

    def test_pending_preset_preserves_device_fan_change(self) -> None:
        """Only protect preset fields, allowing a unit to change its own fan."""
        body = bytearray(32)
        body[:4] = bytes((ListTypes.C0, 1, 0x4A, 60))
        self.device.process_message(self._response(body))
        with patch.object(self.device, "build_send") as send:
            self.device.set_attribute(DeviceAttributes.eco_mode, True)
            body[3] = 40
            self.device.process_message(self._response(body))
            self.device.set_swing(False, True)
            assert send.call_args.args[0].eco_mode
            assert send.call_args.args[0].fan_speed == 40
            self.device.set_attribute(DeviceAttributes.comfort_mode, True)
            # A status without presets followed by the older ECO command's reply.
            self.device.process_message(self._response(body))
            body[9] = 0x10
            self.device.process_message(self._response(body))
            assert self.device.attributes[DeviceAttributes.eco_mode]
            self.device.set_target_temperature(25, None)
            message = send.call_args.args[0]
            assert not message.body[9] & 0x80
            assert message.body[22] & 0x01
            assert message.swing_horizontal

    @pytest.mark.parametrize(
        ("preset", "offset", "mask"),
        [
            (DeviceAttributes.eco_mode, 9, 0x10),
            (DeviceAttributes.comfort_mode, 22, 0x01),
            (DeviceAttributes.boost_mode, 8, 0x20),
            (DeviceAttributes.sleep_mode, 10, 0x01),
            (DeviceAttributes.frost_protect, 21, 0x80),
        ],
    )
    def test_clear_pending_preset(
        self,
        preset: DeviceAttributes,
        offset: int,
        mask: int,
    ) -> None:
        """Cancel an unconfirmed preset once and preserve the cancellation."""
        with patch.object(self.device, "build_send") as send:
            self.device.set_attribute(preset, True)
            assert getattr(send.call_args.args[0], preset)
            self.device.clear_climate_preset()
            self.device.clear_climate_preset()
            assert send.call_count == 2
            assert not getattr(send.call_args.args[0], preset)
            body = bytearray(32)
            body[:4] = bytes((ListTypes.C0, 1, 0x4A, 60))
            body[offset] = mask
            self.device.process_message(self._response(body))
            assert self.device.attributes[preset]
            self.device.clear_climate_preset()
            assert send.call_count == 2
            self.device.set_swing(True, False)
            assert not getattr(send.call_args.args[0], preset)

    def test_clear_reported_climate_preset(self) -> None:
        """A confirmed preset also clears without waiting for the next report."""
        self.device._attributes[DeviceAttributes.eco_mode] = True
        with patch.object(self.device, "build_send") as send:
            self.device.clear_climate_preset()
            self.device.clear_climate_preset()
            send.assert_called_once()
            assert not send.call_args.args[0].eco_mode

    def test_clear_pending_preset_ignores_other_controls_and_expiry(self) -> None:
        """Neither power saving nor an expired preset warrants a preset cancel."""
        with (
            patch.object(self.device, "build_send") as send,
            patch("midealan.devices.ac.time.monotonic", return_value=0) as clock,
        ):
            self.device.set_attribute(DeviceAttributes.power_saving, True)
            self.device.clear_climate_preset()
            assert send.call_count == 1
            self.device.set_attribute(DeviceAttributes.eco_mode, True)
            clock.return_value = 6
            self.device.clear_climate_preset()
            assert send.call_count == 2

    def test_pending_switches_survive_follow_up_write(self) -> None:
        """Carry each pending switch into the next serialized state packet."""
        with patch.object(self.device, "build_send") as send:
            self.device.set_attribute(DeviceAttributes.natural_wind, True)
            self.device.set_attribute(DeviceAttributes.smart_eye, True)
            self.device.set_attribute(DeviceAttributes.anion, True)
            self.device.set_attribute(DeviceAttributes.temp_fahrenheit, True)
            self.device.set_swing(True, False)
            body = send.call_args.args[0].body
            assert body[9] & 0x21 == 0x21
            assert body[10] & 0x04
            assert body[17] & 0x40

    def test_pending_controls_respect_subprotocol_fields(self) -> None:
        """Carry ECO across BB detection without adding unsupported fields."""
        self.device._attributes[DeviceAttributes.power_saving] = True
        with patch.object(self.device, "build_send") as send:
            self.device.set_attribute(DeviceAttributes.eco_mode, True)
            self.device._used_subprotocol = True
            self.device.set_target_temperature(25, None)
            message = send.call_args.args[0]
            assert isinstance(message, MessageSubProtocolSet)
            assert message.eco_mode
            assert not hasattr(message, "power_saving")

    def test_pending_controls_expire_independently(self) -> None:
        """Carrying an unconfirmed value forward must not extend its lifetime."""
        with (
            patch.object(self.device, "build_send") as send,
            patch("midealan.devices.ac.time.monotonic", return_value=0) as clock,
        ):
            self.device.set_target_temperature(21, None)
            clock.return_value = 4
            self.device.set_attribute(DeviceAttributes.fan_speed, 60)
            assert send.call_args.args[0].target_temperature == 21
            clock.return_value = 6
            self.device.set_swing(True, False)
            assert send.call_args.args[0].target_temperature == 24
            assert send.call_args.args[0].fan_speed == 60
            self.device.reset_init_query()
            self.device.set_target_temperature(22, None)
            assert send.call_args.args[0].fan_speed == 102
            assert not send.call_args.args[0].swing_vertical

    def test_failed_fan_write_preserves_previous_request(self) -> None:
        """Keep the last successful request when enqueueing a replacement fails."""
        with patch.object(self.device, "build_send") as send:
            self.device.set_attribute(DeviceAttributes.fan_speed, 60)
            send.side_effect = OSError("write failed")
            with pytest.raises(OSError, match="write failed"):
                self.device.set_attribute(DeviceAttributes.fan_speed, 80)
            send.side_effect = None
            self.device.set_swing(True, False)
            assert send.call_args.args[0].fan_speed == 60

    def test_pending_power_survives_follow_up_write(self) -> None:
        """Keep explicit power changes in follow-up writes in both directions."""
        with patch.object(self.device, "build_send") as send:
            self.device.set_attribute(DeviceAttributes.power, True)
            self.device.set_target_temperature(25, None)
            assert send.call_args.args[0].power
            self.device.set_attribute(DeviceAttributes.power, False)
            self.device.set_swing(True, False)
            assert not send.call_args.args[0].power
            self.device.set_attribute(DeviceAttributes.power, True)
            assert send.call_args.args[0].target_temperature == 25

    def test_concurrent_ac_writes_are_serialized(self) -> None:
        """A fan write being enqueued must precede a competing swing command."""
        started, blocked, release = Event(), Event(), Event()
        packets: list[bytes] = []
        lock = self.device._pending_mode_state_lock

        def acquire() -> None:
            if not lock.acquire(blocking=False):
                blocked.set()
                assert lock.acquire(timeout=5)

        def send(message: StateSet) -> None:
            if not message.swing_vertical:
                started.set()
                assert release.wait(timeout=5)
            packets.append(bytes(message.body))

        with (
            patch.object(self.device, "_pending_mode_state_lock") as observed,
            patch.object(self.device, "build_send", side_effect=send),
            ThreadPoolExecutor(max_workers=2) as executor,
        ):
            observed.__enter__.side_effect = acquire
            observed.__exit__.side_effect = lock.__exit__
            fan = executor.submit(
                self.device.set_attribute,
                DeviceAttributes.fan_speed,
                60,
            )
            try:
                assert started.wait(timeout=5)
                swing = executor.submit(self.device.set_swing, True, False)
                assert blocked.wait(timeout=5)
            finally:
                release.set()
            fan.result(timeout=5)
            swing.result(timeout=5)
        assert [(body[3], body[7]) for body in packets] == [(60, 0x30), (60, 0x3C)]

    def test_set_mode_then_temperature_keeps_unit_on(self) -> None:
        """A mode change followed immediately by a temperature write stays on.

        set_attribute("mode") only forced power=True on the outgoing packet, so
        a rapid follow-up set_target_temperature (built from make_message_uniq_set)
        reused the stale last-confirmed power=False and turned the unit back off.
        The mode change now optimistically caches power=True + the new mode.
        https://github.com/midea-lan/midea-local/issues/495
        """
        # Start from the confirmed "off" state, as after a fresh query.
        self.device._attributes[DeviceAttributes.power] = False
        self.device._attributes[DeviceAttributes.mode] = 0
        with patch.object(self.device, "build_send") as mock_build_send:
            # 1. set HVAC mode to cool (value 2)
            self.device.set_attribute(DeviceAttributes.mode.value, 2)
            mode_message = mock_build_send.call_args[0][0]
            assert mode_message.power is True
            assert mode_message.mode == 2
            # Cache reflects the commanded state before the device responds.
            assert self.device.attributes[DeviceAttributes.power] is True
            assert self.device.attributes[DeviceAttributes.mode] == 2

            # 2. immediately set target temperature (mode=None, as the climate
            #    entity does) - must not resurrect the stale power=False.
            self.device.set_target_temperature(21, None)
            temp_message = mock_build_send.call_args[0][0]
            assert temp_message.power is True
            assert temp_message.mode == 2
            assert temp_message.target_temperature == 21

    def test_stale_mode_status_does_not_overwrite_pending_mode(self) -> None:
        """Keep the requested mode when an older status arrives first."""
        self.device._attributes[DeviceAttributes.power] = False
        self.device._attributes[DeviceAttributes.mode] = 0
        with (
            patch.object(self.device, "build_send"),
            patch(
                "midealan.devices.ac.MessageACResponse",
            ) as response,
        ):
            response.return_value.used_subprotocol = False
            response.return_value.fresh_air_power = False
            response.return_value.fresh_air_fan_speed = 0
            response.return_value.power = False
            response.return_value.mode = 0
            self.device.set_attribute(DeviceAttributes.mode.value, 2)
            self.device.process_message(b"")

        assert self.device.attributes[DeviceAttributes.power] is True
        assert self.device.attributes[DeviceAttributes.mode] == 2
        with patch.object(self.device, "build_send") as build_send:
            self.device.set_target_temperature(21, None)
            message = build_send.call_args[0][0]
        assert message.power is True
        assert message.mode == 2
        assert message.target_temperature == 21

    @pytest.mark.parametrize(
        (
            "reported_power",
            "reported_mode",
            "elapsed",
            "expected_power",
            "expected_mode",
        ),
        [
            (True, 2, 0.0, True, 2),
            (False, 0, 6.0, False, 0),
        ],
    )
    def test_pending_mode_status_confirmation_and_timeout(
        self,
        reported_power: bool,
        reported_mode: int,
        elapsed: float,
        expected_power: bool,
        expected_mode: int,
    ) -> None:
        """Confirm matching status or accept device state after timeout."""
        self.device._attributes[DeviceAttributes.power] = False
        self.device._attributes[DeviceAttributes.mode] = 0
        with (
            patch.object(self.device, "build_send"),
            patch(
                "midealan.devices.ac.MessageACResponse",
            ) as response,
        ):
            response.return_value.used_subprotocol = False
            response.return_value.fresh_air_power = False
            response.return_value.fresh_air_fan_speed = 0
            response.return_value.power = reported_power
            response.return_value.mode = reported_mode
            with patch(
                "midealan.devices.ac.time.monotonic",
                side_effect=[0.0, elapsed, elapsed],
            ):
                self.device.set_attribute(DeviceAttributes.mode.value, 2)
                self.device.process_message(b"")

        assert self.device.attributes[DeviceAttributes.power] is expected_power
        assert self.device.attributes[DeviceAttributes.mode] == expected_mode

    def test_explicit_power_off_cancels_pending_mode(self) -> None:
        """A deliberate turn-off must override the pending mode intent."""
        with patch.object(self.device, "build_send"):
            self.device.set_attribute(DeviceAttributes.mode.value, 2)
            assert self.device._pending_mode_state
            self.device.set_attribute(DeviceAttributes.power.value, False)
        assert not self.device._pending_mode_state

    def test_explicit_temperature_mode_replaces_pending_mode(self) -> None:
        """A temperature command with mode confirms its newer mode intent."""
        with patch.object(self.device, "build_send"):
            self.device.set_attribute(DeviceAttributes.mode.value, 2)
            self.device.set_target_temperature(21, 4)

        with (
            patch.object(self.device, "build_send"),
            patch(
                "midealan.devices.ac.MessageACResponse",
            ) as response,
        ):
            response.return_value.used_subprotocol = False
            response.return_value.fresh_air_power = False
            response.return_value.fresh_air_fan_speed = 0
            response.return_value.power = True
            response.return_value.mode = 4
            self.device.process_message(b"")

        assert self.device.attributes[DeviceAttributes.power] is True
        assert self.device.attributes[DeviceAttributes.mode] == 4
        assert not self.device._pending_mode_state

    @pytest.mark.parametrize("setter", ["attribute", "temperature"])
    def test_failed_mode_send_restores_pending_state(self, setter: str) -> None:
        """A synchronous enqueue failure restores cache and older pending state."""
        with patch.object(self.device, "build_send"):
            self.device.set_attribute(DeviceAttributes.mode.value, 2)
        previous_power = self.device.attributes[DeviceAttributes.power]
        previous_mode = self.device.attributes[DeviceAttributes.mode]
        previous_pending = self.device._pending_mode_state.copy()
        with patch.object(self.device, "build_send", side_effect=RuntimeError):
            if setter == "attribute":
                with pytest.raises(RuntimeError):
                    self.device.set_attribute(DeviceAttributes.mode.value, 4)
            else:
                with pytest.raises(RuntimeError):
                    self.device.set_target_temperature(21, 4)

        assert self.device.attributes[DeviceAttributes.power] is previous_power
        assert self.device.attributes[DeviceAttributes.mode] == previous_mode
        assert self.device._pending_mode_state == previous_pending

    def test_failed_temperature_send_without_mode_reraises(self) -> None:
        """A failed ordinary temperature write propagates without rollback."""
        with (
            patch.object(self.device, "build_send", side_effect=RuntimeError),
            pytest.raises(RuntimeError),
        ):
            self.device.set_target_temperature(21, None)

    def test_failed_older_mode_send_does_not_rollback_newer_mode(self) -> None:
        """A late failure cannot restore an overlapping newer mode command."""
        with patch.object(self.device, "build_send"):
            self.device.set_attribute(DeviceAttributes.mode.value, 2)
            previous = self.device._set_pending_mode_state(4)
            self.device._set_pending_mode_state(6)
            self.device._restore_pending_mode_state(previous)

        assert self.device.attributes[DeviceAttributes.power] is True
        assert self.device.attributes[DeviceAttributes.mode] == 6
        assert self.device._pending_mode_state[DeviceAttributes.mode][0] == 6

    def test_failed_power_off_restores_pending_mode_guard(self) -> None:
        """A failed power-off does not discard a pending mode command."""
        with patch.object(self.device, "build_send"):
            self.device.set_attribute(DeviceAttributes.mode.value, 2)
            previous = self.device._clear_pending_mode_state()
            self.device._restore_pending_mode_state(previous)

        assert self.device._pending_mode_state[DeviceAttributes.mode][0] == 2

    def test_customize_temperature_limits(self) -> None:
        """Test customize min/max temperature limits."""
        self.device.set_customize('{"min_temperature": 17, "max_temperature": 28}')
        assert self.device.attributes[DeviceAttributes.min_temperature] == 17
        assert self.device.attributes[DeviceAttributes.max_temperature] == 28

    def test_capability_temperature_limits_missing_range(self) -> None:
        """Test capability limits fall back when the mode range is absent.

        The nested ``temperature`` map may lack the entry for the current mode
        (e.g. a malformed B5 payload). The resolver must return None instead of
        raising, so the consumer keeps its own default range.
        """
        self.device._attributes[DeviceAttributes.mode] = 2  # -> "cool"
        # temperature dict is present but has no "cool" key.
        self.device._capabilities["temperature"] = {"heat": {"min": 16, "max": 30}}
        assert self.device._capability_temperature_limits() is None

    def test_capability_temperature_limits_missing_min_max(self) -> None:
        """Test capability limits return None when min/max keys are missing.

        A range entry that is a dict but lacks the ``min``/``max`` keys must not
        raise a KeyError; the resolver returns None instead.
        """
        self.device._attributes[DeviceAttributes.mode] = 2  # -> "cool"
        self.device._capabilities["temperature"] = {"cool": {"min": 16}}
        assert self.device._capability_temperature_limits() is None

    def test_refresh_temperature_limits_returns_only_changes(self) -> None:
        """Only changed min/max keys are returned, so repeat calls stay empty.

        An unrelated status frame re-evaluates the limits for every message,
        but must not carry redundant min/max entries in its update when the
        resolved values have not changed.
        """
        self.device._attributes[DeviceAttributes.mode] = 2  # -> "cool"
        self.device._capabilities["temperature"] = {"cool": {"min": 16, "max": 30}}

        # First resolution publishes both keys.
        first = self.device._refresh_temperature_limits()
        assert first == {
            DeviceAttributes.min_temperature.value: 16,
            DeviceAttributes.max_temperature.value: 30,
        }

        # A second call with identical inputs returns nothing to update.
        assert self.device._refresh_temperature_limits() == {}

        # Only the key whose value changed is republished.
        self.device._capabilities["temperature"] = {"cool": {"min": 16, "max": 31}}
        assert self.device._refresh_temperature_limits() == {
            DeviceAttributes.max_temperature.value: 31,
        }

    def test_build_query(self) -> None:
        """Test build query."""
        self.device._used_subprotocol = True
        queries = self.device.build_query()
        assert len(queries) == 3
        assert isinstance(queries[0], SubProtocolQuery)
        assert isinstance(queries[1], SubProtocolQuery)
        assert isinstance(queries[2], SubProtocolQuery)

        self.device._used_subprotocol = False
        queries = self.device.build_query()
        # The new-protocol query is now split into PropertiesDefaultQuery +
        # optional PropertiesCapsQuery/PropertiesCapsQuery1 batches. Capability
        # queries are no longer part of the recurring status cycle; they are
        # returned by build_init_query().
        assert len(queries) >= 9  # At least 9, more if capability queries added
        assert isinstance(queries[0], StateQuery)
        assert isinstance(queries[1], PropertiesDefaultQuery)
        # queries[2..N] may be PropertiesCapsQuery/...1 if capabilities exist
        # Find the index of PowerQuery to verify remaining queries
        power_idx = next(i for i, q in enumerate(queries) if isinstance(q, PowerQuery))
        assert isinstance(queries[power_idx], PowerQuery)
        assert isinstance(queries[power_idx + 1], HumidityQuery)
        assert isinstance(queries[power_idx + 2], GroupZeroQuery)
        assert isinstance(queries[power_idx + 3], GroupOneQuery)
        assert isinstance(queries[power_idx + 4], GroupTwoQuery)
        assert isinstance(queries[power_idx + 5], GroupThreeQuery)
        assert isinstance(queries[power_idx + 6], GroupSevenQuery)
        assert not any(
            isinstance(q, CapabilitiesQuery | CapabilitiesAdditionalQuery)
            for q in queries
        )

    def test_toshiba_query_reuses_ac_body_and_decoder(self) -> None:
        """Wrap the AC state query and decode C0 status through shared framing."""
        device = MideaACDevice(
            name="Toshiba AC",
            device_id=1,
            ip_address="192.0.2.1",
            port=6444,
            token="00",
            key="00",
            device_protocol=ProtocolVersion.V1,
            model="test",
            subtype=0,
            manufacturer_code="0008",
            customize="",
        )
        query = device.build_query()[0]
        assert isinstance(query, ToshibaMessageRequest)
        assert len(query.body) == 22
        assert query.body[:20] == StateQuery(0).body[:20]
        assert query.serialize()[:4] == bytes.fromhex("55aacc33")
        assert device.build_init_query() == []
        assert device.build_query_fallback() == []
        status = device.process_message(
            bytes(
                encode_toshiba_frame(
                    DeviceType.AC,
                    MessageType.query,
                    TOSHIBA_AC_C0_BODY,
                ),
            ),
        )
        assert status[DeviceAttributes.power] is True
        assert status[DeviceAttributes.mode] == 2
        assert status[DeviceAttributes.target_temperature] == 24.0
        assert status[DeviceAttributes.fan_speed] == 0
        assert status[DeviceAttributes.indoor_temperature] == 23.5
        assert status[DeviceAttributes.outdoor_temperature] == 15.3
        assert status[DeviceAttributes.indoor_humidity] == 55
        assert status[DeviceAttributes.swing_horizontal] is True
        assert status[DeviceAttributes.swing_vertical] is True
        assert status[DeviceAttributes.eco_mode] is True
        assert status[DeviceAttributes.dry] is True
        assert status[DeviceAttributes.power_on_timer] == 90
        assert status[DeviceAttributes.power_off_timer] == 135
        assert device._is_query_response_valid(MessageQueryAppliance(DeviceType.AC))
        with (
            patch.object(device, "build_send") as send,
            pytest.raises(ValueError, match="hardware verification"),
        ):
            device.set_attribute(DeviceAttributes.power, True)
        send.assert_not_called()

        with pytest.raises(ValueError, match="hardware verification"):
            device.set_countdown_timer(DeviceAttributes.power_on_timer, 30)
        with pytest.raises(ValueError, match="hardware verification"):
            device.set_target_temperature(24, None)
        with pytest.raises(ValueError, match="hardware verification"):
            device.set_swing(True, False)

    @pytest.mark.parametrize(
        ("frame_type", "body_type"),
        [
            (MessageType.query, ListTypes.C0),
            (MessageType.set, ListTypes.C0),
            (MessageType.notify2, ListTypes.D0),
        ],
    )
    def test_toshiba_base_status_frames(
        self,
        frame_type: MessageType,
        body_type: ListTypes,
    ) -> None:
        """Decode the C0 query/set replies and D0 notification layout."""
        body = bytearray(TOSHIBA_AC_C0_BODY)
        body[0] = body_type
        frame = encode_toshiba_frame(DeviceType.AC, frame_type, body)
        status = self.device.process_message(bytes(frame))
        assert status[DeviceAttributes.mode] == 2
        assert status[DeviceAttributes.target_temperature] == 24.0
        assert status[DeviceAttributes.indoor_temperature] == 23.5

    def test_toshiba_temperature_and_energy_notifications(self) -> None:
        """Decode A1 temperatures and the v30 long A0 energy report."""
        temperatures = bytearray(19)
        temperatures[0] = ListTypes.A1
        temperatures[13] = 0x60
        temperatures[14] = 0x50
        temperatures[18] = 0x35
        frame = encode_toshiba_frame(
            DeviceType.AC,
            MessageType.notify1,
            temperatures,
        )
        assert self.device.process_message(bytes(frame)) == {
            DeviceAttributes.indoor_temperature: 23.0,
            DeviceAttributes.outdoor_temperature: 15.0,
        }

        temperatures[13] = 0
        temperatures[14] = 0xFF
        frame = encode_toshiba_frame(
            DeviceType.AC,
            MessageType.notify1,
            temperatures,
        )
        assert self.device.process_message(bytes(frame)) == {}
        query = self.device.build_toshiba_query()[0]
        assert self.device._is_query_response_valid(query) is True

        frame = encode_toshiba_frame(
            DeviceType.AC,
            MessageType.notify1,
            _toshiba_ac_energy_body(),
        )
        assert self.device.process_message(bytes(frame)) == {
            DeviceAttributes.total_energy_consumption: 123.45,
            DeviceAttributes.realtime_power: 6.78,
        }

    def test_toshiba_base_negative_temperature_decimal(self) -> None:
        """Apply the positive decimal nibble to a negative C0 base value."""
        body = bytearray(TOSHIBA_AC_C0_BODY)
        body[13] = 45
        body[14] = 49
        body[15] = 0x33
        frame = encode_toshiba_frame(DeviceType.AC, MessageType.query, body)
        status = self.device.process_message(bytes(frame))
        assert status[DeviceAttributes.indoor_temperature] == pytest.approx(-2.2)
        assert status[DeviceAttributes.outdoor_temperature] == pytest.approx(-0.2)

    def test_toshiba_base_unavailable_temperature_and_disabled_timers(self) -> None:
        """Publish unavailable temperatures and disarmed timers explicitly."""
        body = bytearray(TOSHIBA_AC_C0_BODY)
        body[5] = 1
        body[7] = 2
        body[13] = 0xFF
        body[14] = 0xFF
        frame = encode_toshiba_frame(DeviceType.AC, MessageType.query, body)
        status = self.device.process_message(bytes(frame))
        assert status[DeviceAttributes.indoor_temperature] is None
        assert status[DeviceAttributes.outdoor_temperature] is None
        assert status[DeviceAttributes.power_on_timer] == 0
        assert status[DeviceAttributes.power_off_timer] == 0

    @pytest.mark.parametrize(
        ("raw_swing", "horizontal", "vertical"),
        [(0x01, True, False), (0x10, False, True)],
    )
    def test_toshiba_swing_nibbles(
        self,
        raw_swing: int,
        horizontal: bool,
        vertical: bool,
    ) -> None:
        """Keep Toshiba horizontal and vertical swing nibbles distinct."""
        body = bytearray(TOSHIBA_AC_C0_BODY)
        body[11] = raw_swing
        frame = encode_toshiba_frame(DeviceType.AC, MessageType.query, body)
        status = self.device.process_message(bytes(frame))
        assert status[DeviceAttributes.swing_horizontal] is horizontal
        assert status[DeviceAttributes.swing_vertical] is vertical

    def test_toshiba_power_off_clears_derived_ac_state(self) -> None:
        """Clear display and indirect wind when Toshiba C0 reports power off."""
        self.device._attributes[DeviceAttributes.screen_display] = True
        self.device._attributes[DeviceAttributes.indirect_wind] = True
        body = bytearray(TOSHIBA_AC_C0_BODY)
        body[1] = 0
        body[11] = 0
        frame = encode_toshiba_frame(DeviceType.AC, MessageType.query, body)
        status = self.device.process_message(bytes(frame))
        assert status[DeviceAttributes.power] is False
        assert status[DeviceAttributes.screen_display] is False
        assert status[DeviceAttributes.indirect_wind] is False
        assert self.device.attributes[DeviceAttributes.screen_display] is False
        assert self.device.attributes[DeviceAttributes.indirect_wind] is False

    def test_build_query_fallback_uses_bb_family(self) -> None:
        """A silent B5 family is followed by the BB subprotocol family."""
        self.device._message_protocol_version = 8
        fallback = self.device.build_query_fallback()
        assert isinstance(fallback[0], ToshibaMessageRequest)
        assert [type(q) for q in fallback[1:]] == [
            SubProtocolQuery10,
            SubProtocolQuery11,
            SubProtocolQuery30,
        ]
        stages = self.device.build_query_fallback_stages()
        assert len(stages) == 2
        assert isinstance(stages[0][0], ToshibaMessageRequest)
        assert [type(q) for q in stages[1]] == [
            SubProtocolQuery10,
            SubProtocolQuery11,
            SubProtocolQuery30,
        ]

        self.device._used_subprotocol = True
        assert self.device.build_query_fallback() == []
        assert self.device.build_query_fallback_stages() == []
        assert [type(q) for q in self.device.build_query()] == [
            SubProtocolQuery10,
            SubProtocolQuery11,
            SubProtocolQuery30,
        ]

    def test_toshiba_fallback_requires_a_supported_valid_status(self) -> None:
        """Select Toshiba fallback only after a valid AC body is decoded."""
        fallback = self.device.build_query_fallback()[0]
        assert isinstance(fallback, ToshibaMessageRequest)

        invalid = encode_toshiba_frame(
            DeviceType.AC,
            MessageType.query,
            TOSHIBA_AC_C0_BODY,
        )
        invalid[-1] ^= 1
        assert self.device.process_message(bytes(invalid)) == {}
        assert self.device._is_query_response_valid(fallback) is False
        assert self.device.toshiba_protocol is False

        wrong_type = encode_toshiba_frame(
            DeviceType.BF,
            MessageType.query,
            TOSHIBA_AC_C0_BODY,
        )
        assert self.device.process_message(bytes(wrong_type)) == {}
        assert self.device.toshiba_protocol is False

        for unsupported_body in (
            b"\xff",
            bytes.fromhex("b1010100"),
            bytes.fromhex("b1010100000101"),
        ):
            unsupported = encode_toshiba_frame(
                DeviceType.AC,
                MessageType.query,
                unsupported_body,
            )
            assert self.device.process_message(bytes(unsupported)) == {}
            assert self.device.toshiba_protocol is False

        valid = encode_toshiba_frame(
            DeviceType.AC,
            MessageType.query,
            TOSHIBA_AC_C0_BODY,
        )
        assert self.device.process_message(bytes(valid))[DeviceAttributes.power] is True
        assert self.device._is_query_response_valid(fallback) is True
        assert self.device.toshiba_protocol is True

    @pytest.mark.parametrize(
        ("frame_type", "body", "accepted"),
        [
            (MessageType.query, bytes([ListTypes.B5]), False),
            (MessageType.notify1, _toshiba_ac_energy_body(), True),
            (
                MessageType.notify2,
                bytes([ListTypes.D0]) + TOSHIBA_AC_C0_BODY[1:],
                True,
            ),
            (MessageType.notify2, _toshiba_ac_energy_body(), False),
        ],
    )
    def test_toshiba_frame_body_combinations(
        self,
        frame_type: MessageType,
        body: bytes,
        accepted: bool,
    ) -> None:
        """Accept only frame/body combinations documented by Toshiba Lua."""
        frame = encode_toshiba_frame(DeviceType.AC, frame_type, body)
        status = self.device.process_message(bytes(frame))
        assert bool(status) is accepted

    @pytest.mark.parametrize(
        ("frame_type", "body"),
        [
            (MessageType.query, b""),
            (MessageType.query, TOSHIBA_AC_C0_BODY[:-1]),
            (MessageType.notify1, _toshiba_ac_energy_body()[:-1]),
            (MessageType.notify1, bytes([ListTypes.A1]) + bytes(17)),
            (
                MessageType.notify2,
                bytes([ListTypes.D0]) + TOSHIBA_AC_C0_BODY[1:-1],
            ),
        ],
    )
    def test_toshiba_rejects_incomplete_status_bodies(
        self,
        frame_type: MessageType,
        body: bytes,
    ) -> None:
        """Reject empty or truncated Toshiba AC bodies."""
        frame = encode_toshiba_frame(DeviceType.AC, frame_type, body)
        assert self.device.process_message(bytes(frame)) == {}

    def test_explicit_non_toshiba_identity_skips_toshiba_fallback(self) -> None:
        """Do not probe Toshiba framing for a known different manufacturer."""
        device = MideaACDevice(
            name="Other AC",
            device_id=2,
            ip_address="192.0.2.2",
            port=6444,
            token="00",
            key="00",
            device_protocol=ProtocolVersion.V1,
            model="test",
            subtype=0,
            manufacturer_code="1234",
            customize="",
        )
        assert not any(
            isinstance(query, ToshibaMessageRequest)
            for query in device.build_query_fallback()
        )

    def test_query_probe_hooks_validate_bb_and_defer_b5(self) -> None:
        """BB replies are validated and timed-out B5 probes get a cooldown."""
        self.device._message_protocol_version = 8
        bb_query = SubProtocolQuery10(8)
        assert self.device._is_query_response_valid(bb_query) is False
        self.device._used_subprotocol = True
        assert self.device._is_query_response_valid(bb_query) is True
        assert self.device._is_query_response_valid(CapabilitiesQuery(8)) is True
        assert self.device._should_defer_query(CapabilitiesQuery(8)) is True
        assert self.device._should_defer_query(bb_query) is False

        self.device._used_subprotocol = False
        with patch("midealan.devices.ac.time.monotonic", return_value=100.0):
            self.device._defer_query(CapabilitiesQuery(8))
            assert self.device.build_init_query() == []
        with patch(
            "midealan.devices.ac.time.monotonic",
            return_value=100.0 + CAPABILITY_QUERY_RETRY_INTERVAL,
        ):
            assert [type(q) for q in self.device.build_init_query()] == [
                CapabilitiesQuery,
            ]
            retry_at = self.device._capability_query_retry_at
            assert retry_at == 100.0 + 2 * CAPABILITY_QUERY_RETRY_INTERVAL
            assert self.device.build_init_query() == []

        self.device._capability_query = False
        self.device._capability_addition_query = True
        with patch("midealan.devices.ac.time.monotonic", return_value=200.0):
            self.device._defer_query(CapabilitiesAdditionalQuery(8))
            assert self.device.build_init_query() == []
        with patch(
            "midealan.devices.ac.time.monotonic",
            return_value=200.0 + CAPABILITY_QUERY_RETRY_INTERVAL,
        ):
            assert [type(q) for q in self.device.build_init_query()] == [
                CapabilitiesAdditionalQuery,
            ]
            assert self.device.build_init_query() == []

        self.device._defer_query(object())

    def test_bb_fallback_replies_select_and_parse_bb_family(self) -> None:
        """Captured BB-only replies select the fallback family and parse status."""
        device = self._make_device("223J6397", 1)
        device._message_protocol_version = 8

        indoor = device.process_message(bytes.fromhex(_BB_QUERY_10_REPLY))
        basic = device.process_message(bytes.fromhex(_BB_QUERY_11_REPLY))
        outdoor = device.process_message(bytes.fromhex(_BB_QUERY_30_REPLY))

        assert indoor[DeviceAttributes.indoor_temperature] == 29.5
        assert indoor[DeviceAttributes.indoor_humidity] == 53
        assert basic[DeviceAttributes.mode] == 1
        assert basic[DeviceAttributes.target_temperature] == 25.5
        assert basic[DeviceAttributes.fan_speed] == 102
        assert not basic[DeviceAttributes.power]
        assert outdoor[DeviceAttributes.outdoor_temperature] == 25.5
        assert device._used_subprotocol is True
        assert device.build_query_fallback() == []

    def test_build_init_query_capability_lifecycle(self) -> None:
        """Test build_init_query arms/clears the one-shot B5 capability probes."""
        self.device._used_subprotocol = False
        # Basic query is armed at construction; additional is not yet.
        assert self.device._capability_query is True
        assert self.device._capability_addition_query is False
        init = self.device.build_init_query()
        assert len(init) == 1
        assert isinstance(init[0], CapabilitiesQuery)
        assert not isinstance(init[0], CapabilitiesAdditionalQuery)

        # After the basic reply advertises a second frame, only the additional
        # query is due.
        self.device._capability_query = False
        self.device._capability_addition_query = True
        init = self.device.build_init_query()
        assert len(init) == 1
        assert isinstance(init[0], CapabilitiesAdditionalQuery)

        # Once both are resolved, no capability query is sent.
        self.device._capability_addition_query = False
        assert self.device.build_init_query() == []

        # Subprotocol (BB) devices never use B5 capability probes.
        self.device._used_subprotocol = True
        self.device._capability_query = True
        self.device._capability_addition_query = True
        assert self.device.build_init_query() == []

    def test_build_query_omits_optional_tags_until_capability_confirmed(self) -> None:
        """Test optional tags stay out of the B1 query until capabilities confirm them.

        Before any B5 capabilities response is seen, `_capabilities` is empty, so
        the query built for the device must not ask for rate_select or self_clean.
        With the new split query structure, these would only appear in
        PropertiesCapsQuery batches, not in PropertiesDefaultQuery.
        """
        self.device._used_subprotocol = False
        assert self.device.capabilities == {}
        queries = self.device.build_query()
        # Should only have PropertiesDefaultQuery, no PropertiesCapsQuery batches
        caps_queries = [
            q
            for q in queries
            if isinstance(
                q,
                (PropertiesCapsQuery, PropertiesCapsQuery1),
            )
        ]
        # With empty capabilities, no capability queries should be generated
        assert len(caps_queries) == 0

        self.device._capabilities["rate_select"] = True
        self.device._capabilities["self_clean"] = True
        queries = self.device.build_query()
        # Now should have at least one capability query
        caps_queries = [
            q
            for q in queries
            if isinstance(
                q,
                (PropertiesCapsQuery, PropertiesCapsQuery1),
            )
        ]
        assert len(caps_queries) >= 1
        # Check that rate_select and self_clean appear in at least one caps query
        all_caps_bodies = b"".join(q._body for q in caps_queries)
        assert CapabilityTag.rate_select in all_caps_bodies
        assert CapabilityTag.self_clean in all_caps_bodies

    def test_customize_capabilities_override_query_and_property(self) -> None:
        """Test a customize capabilities entry forces an optional tag on.

        A user can enable a feature the B5 query never advertised; the merged
        capabilities property and the B1 query both reflect the override.
        """
        self.device._used_subprotocol = False
        self.device.set_customize('{"capabilities": {"self_clean": true}}')
        assert self.device.capabilities["self_clean"] is True
        queries = self.device.build_query()
        # Should have at least one capability query with self_clean
        caps_queries = [
            q
            for q in queries
            if isinstance(
                q,
                (PropertiesCapsQuery, PropertiesCapsQuery1),
            )
        ]
        assert len(caps_queries) >= 1
        all_caps_bodies = b"".join(q._body for q in caps_queries)
        assert CapabilityTag.self_clean in all_caps_bodies

    def test_customize_capabilities_disable_overrides_reported_value(self) -> None:
        """Test a customize false value overrides a B5-reported capability."""
        self.device._used_subprotocol = False
        self.device._capabilities["rate_select"] = 2
        self.device.set_customize('{"capabilities": {"rate_select": false}}')
        assert self.device.capabilities["rate_select"] is False
        queries = self.device.build_query()
        # Should not have rate_select in any capability query
        caps_queries = [
            q
            for q in queries
            if isinstance(
                q,
                (PropertiesCapsQuery, PropertiesCapsQuery1),
            )
        ]
        if caps_queries:
            all_caps_bodies = b"".join(q._body for q in caps_queries)
            assert CapabilityTag.rate_select not in all_caps_bodies

    def test_customize_capabilities_reset_when_absent(self) -> None:
        """Test customize capabilities clear when a later customize omits them."""
        self.device.set_customize('{"capabilities": {"self_clean": true}}')
        assert self.device._customize_capabilities == {"self_clean": True}
        self.device.set_customize('{"temperature_step": 1}')
        assert self.device._customize_capabilities == {}

    def test_customize_capabilities_ignores_non_dict(self) -> None:
        """Test a non-dict capabilities value is ignored, not applied."""
        self.device.set_customize('{"capabilities": "self_clean"}')
        assert self.device._customize_capabilities == {}

    def test_customize_capabilities_override_priority(self) -> None:
        """Test customize override wins when both B5 and customize set the same key.

        When _capabilities and _customize_capabilities both have a key, the
        merged capabilities property must return the customize value (higher
        priority), ensuring users can correct wrong B5 reports.
        """
        self.device._capabilities["rate_select"] = 1
        self.device._capabilities["self_clean"] = False
        self.device.set_customize(
            '{"capabilities": {"rate_select": 2, "self_clean": true}}',
        )
        merged = self.device.capabilities
        assert merged["rate_select"] == 2  # customize wins over B5 value 1
        assert merged["self_clean"] is True  # customize wins over B5 value False

    def test_customize_capabilities_publishes_event_on_enable(self) -> None:
        """Test set_customize emits a capabilities event when enabling an override.

        When set_customize applies a capability override, it must notify listeners
        (e.g., Home Assistant) via update_all so they see the merged capabilities
        immediately, not after the next B5 query (which is one-shot).
        """
        with patch.object(self.device, "update_all") as update_all_mock:
            self.device.set_customize('{"capabilities": {"self_clean": true}}')
            # Verify update_all was called with the merged capabilities dict
            calls = [call.args[0] for call in update_all_mock.call_args_list]
            # Should have at least one call with capabilities key
            capabilities_updates = [c for c in calls if "capabilities" in c]
            assert len(capabilities_updates) > 0
            # The published capabilities should include the override
            published_caps = capabilities_updates[-1]["capabilities"]
            assert published_caps["self_clean"] is True

    def test_q13_fan_mode_speed_support(self, caplog: pytest.LogCaptureFixture) -> None:
        """Decode the Q13 B5 capture from #435 without changing the fan profile."""
        frame = bytes.fromhex(
            "aa43ac00000000000803b50d100201051f020100300001001302010119020101"
            "39000100930001009400010191000100950001009800010016020100ce0001010000e3b4",
        )
        self.device.process_message(frame)
        assert self.device.capabilities["fan_mode_speed_support"] == 1
        assert "fan_speeds" in self.device.capabilities
        assert "Unknown capability tag" not in caplog.text

    def test_customize_capabilities_publishes_event_on_clear(self) -> None:
        """Test set_customize emits a capabilities event when clearing overrides.

        When set_customize is called with no capabilities key (or empty customize),
        it resets _customize_capabilities to {}. This must still publish the merged
        capabilities so listeners know the overrides are gone and the effective map
        has reverted to B5-only values.
        """
        # First set an override
        self.device.set_customize('{"capabilities": {"rate_select": 3}}')
        assert self.device._customize_capabilities == {"rate_select": 3}
        # Now clear it by calling set_customize with no capabilities key
        with patch.object(self.device, "update_all") as update_all_mock:
            self.device.set_customize('{"temperature_step": 1}')
            # Verify update_all was called with capabilities
            calls = [call.args[0] for call in update_all_mock.call_args_list]
            capabilities_updates = [c for c in calls if "capabilities" in c]
            assert len(capabilities_updates) > 0
            # The published capabilities should not have rate_select override
            published_caps = capabilities_updates[-1]["capabilities"]
            assert "rate_select" not in published_caps or not published_caps.get(
                "rate_select",
            )

    def test_bb_model_builds_distinct_queries_and_attributes(self) -> None:
        """Test verified BB model starts with independent BB queries."""
        device = self._make_device("23096633", 1)

        queries = device.build_query()

        assert [type(query) for query in queries] == [
            SubProtocolQuery10,
            SubProtocolQuery11,
            SubProtocolQuery30,
        ]
        assert DeviceAttributes.compressor_frequency in device.attributes
        assert DeviceAttributes.target_compressor_frequency in device.attributes
        assert DeviceAttributes.fresh_air_exhaust_power in device.attributes
        assert device.fresh_air_fan_speeds == [
            "off",
            "low",
            "medium",
            "high",
            "full",
        ]
        assert device.fresh_air_exhaust_fan_speeds == [
            "off",
            "silent",
            "high",
            "full",
        ]

    # Isolate BB commands from the shared AC message ID rollover counter.
    @pytest.mark.parametrize(
        ("model", "subtype", "length"),
        [("24296529", 0, 51), ("24296529", 1, 51), ("24296693", 1, 66)],
    )
    @patch.object(MessageACBase, "_message_serial", 0)
    def test_extended_bb_fresh_air(self, model: str, subtype: int, length: int) -> None:
        """Use shared presets with an independent byte 4 power flag."""
        device = self._make_device(model, subtype)
        assert any(
            isinstance(query, SubProtocolQuery11) for query in device.build_query()
        )
        body = bytearray(30)
        body[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x10
        body[21:23] = bytes((1, 100))
        status = device.process_message(self._response(body))
        assert status[DeviceAttributes.fresh_air_power] is False
        assert status[DeviceAttributes.fresh_air_mode] == "off"
        assert status[DeviceAttributes.fresh_air_fan_speed] == 100
        with patch.object(MideaDevice, "build_send", autospec=True) as send:
            device.set_attribute(DeviceAttributes.fresh_air_mode, "high")
            enabled = send.call_args.args[1].body
            assert len(enabled) == length + 8
            assert enabled[5] == ListTypes.X20
            assert enabled[10] == 0x18
            assert enabled[21:23] == bytes((1, 80))
            body[10] = 0x18
            body[21:23] = bytes((6, 80))
            status = device.process_message(self._response(body))
            assert status[DeviceAttributes.fresh_air_power] is True
            assert status[DeviceAttributes.fresh_air_mode] == "high"
            device.set_attribute(DeviceAttributes.fresh_air_fan_speed, 60)
            assert send.call_args.args[1].body[21:23] == bytes((6, 60))
            device.set_attribute(DeviceAttributes.fresh_air_power, False)
            disabled = send.call_args.args[1].body
            assert disabled[10] == 0x10
            assert disabled[21:23] == bytes((6, 80))

    @pytest.mark.parametrize(
        ("model", "length", "switches"),
        [("24296529", 51, 0x18), ("24296693", 66, 0x98)],
    )
    @patch.object(MessageACBase, "_message_serial", 0)
    def test_x20_temperature_preserves_extension(
        self,
        model: str,
        length: int,
        switches: int,
    ) -> None:
        """Keep timers across short X20 reports and mask capability bits."""
        device = self._make_device(model, 1)
        body = bytearray(6 + 66 + 1)
        body[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[21:23] = bytes((1, 103))
        body[43] = 0x10
        body[51] = 0x98
        body[54:57] = bytes((1, 2, 3))
        body[61] = 0x90
        body[68:70] = bytes((0x94, 0xBC))
        device.process_message(self._response(body))
        short = body[:52]
        short[5] = ListTypes.X20
        short[51] = 0xFF
        device.process_message(self._response(short))
        with patch.object(MideaDevice, "build_send", autospec=True) as send:
            device.set_target_temperature(23, None)
        payload = send.call_args.args[1].body[6:-2]
        assert payload[16] == 103
        assert payload[37] == 0x10
        assert payload[45] == switches
        assert payload[48:51] == bytes((1, 2, 3))
        assert len(payload) == length
        if length == 66:
            assert payload[55] == 0x10
            assert payload[62:64] == bytes((20, 60))

    def test_standard_bb_fresh_air_model_uses_regular_queries(self) -> None:
        """Use X11 status for the exact central fresh-air model, not X12."""
        device = self._make_device("22396713", 1)

        assert [type(query) for query in device.build_query()] == [
            SubProtocolQuery10,
            SubProtocolQuery11,
            SubProtocolQuery30,
        ]

    @pytest.mark.parametrize(("mode", "speed"), [(0, 20), (1, 80)])
    def test_process_standard_bb_fresh_air(
        self,
        mode: int,
        speed: int,
    ) -> None:
        """Publish the exact Lua's X11 fresh-air mode and speed fields."""
        device = self._make_device("22396713", 1)
        body = bytearray(30)
        body[:6] = bytearray([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[21] = mode
        body[22] = speed

        status = device.process_message(self._response(body))

        assert status[DeviceAttributes.fresh_air_power] is bool(mode)
        assert status[DeviceAttributes.fresh_air_fan_speed] == speed
        assert status[DeviceAttributes.fresh_air_mode] == ("high" if mode else "off")

    def test_standard_bb_fresh_air_is_exact_model_gated(self) -> None:
        """Do not decode the model-specific X11 offsets for nearby identities."""
        device = self._make_device("22396717", 1)
        body = bytearray(30)
        body[:6] = bytearray([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[21:23] = bytes((1, 80))

        status = device.process_message(self._response(body))

        assert DeviceAttributes.fresh_air_power not in status
        assert DeviceAttributes.fresh_air_fan_speed not in status

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [("unknown", 1), ("23096633", 8), ("22390001", 1)],
    )
    def test_model_attribute_gating(self, model: str, subtype: int) -> None:
        """Test BB fresh-air commands require an exact model/subtype pair."""
        device = self._make_device(model, subtype)

        assert DeviceAttributes.fresh_air_exhaust_power not in device.attributes
        queries = device.build_query()
        assert isinstance(queries[0], StateQuery)
        assert not any(
            isinstance(
                query,
                SubProtocolQuery10 | SubProtocolQuery11 | SubProtocolQuery30,
            )
            for query in queries
        )
        with patch.object(device, "build_send") as build_send:
            device.set_attribute(
                DeviceAttributes.fresh_air_exhaust_power,
                True,
            )
            build_send.assert_not_called()

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [
            ("00000Q11", 0),
            ("00000Q11", 44204),
            ("00000Q11", 8),
            ("00000Q13", 0),
            ("00000Q1F", 8),
            ("20601026", 1),
            ("unknown", 1),
        ],
    )
    def test_group5_attributes_are_optional_for_all_models(
        self,
        model: str,
        subtype: int,
    ) -> None:
        """Offer diagnostics without requiring an exact model/subtype pair."""
        device = self._make_device(model, subtype)

        for attr in (
            DeviceAttributes.defrost_phase,
            DeviceAttributes.compressor_cumulative_hours,
            DeviceAttributes.outdoor_fan_target_speed,
            DeviceAttributes.compressor_current_runtime,
        ):
            assert device.attributes[attr] is None

        frame = bytes.fromhex(
            "aa20ac00000000000203c1210145004aae356400000000501a1200cc9c0001820f",
        )
        report = device.process_message(frame)
        assert report[DeviceAttributes.defrost_phase] == "inactive"
        assert report[DeviceAttributes.compressor_cumulative_hours] == 4634
        assert report[DeviceAttributes.outdoor_fan_target_speed] == 800
        assert report[DeviceAttributes.compressor_current_runtime] == 5120

    @pytest.mark.parametrize(
        ("decimal", "expected_temperature"),
        [(0x03, 23.3), (0x08, 23.8)],
    )
    def test_220f4047_c0_temperature_uses_model_specific_encoding(
        self,
        decimal: int,
        expected_temperature: float,
    ) -> None:
        """Decode the C0 temperatures reported by model 220F4047 subtype 8."""
        device = self._make_device("220F4047", 8)
        body = bytearray(MODEL_220F4047_C0_BODY)
        body[15] = decimal

        status = device.process_message(self._response(body))

        assert status[DeviceAttributes.indoor_temperature.value] == expected_temperature
        assert status[DeviceAttributes.outdoor_temperature.value] is None

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [("220F4047", 1), ("other", 8)],
    )
    def test_220f4047_c0_temperature_encoding_is_exactly_gated(
        self,
        model: str,
        subtype: int,
    ) -> None:
        """Keep the standard C0 decoder for every other model/subtype pair."""
        device = self._make_device(model, subtype)

        status = device.process_message(
            self._response(bytearray(MODEL_220F4047_C0_BODY)),
        )

        assert status[DeviceAttributes.indoor_temperature.value] == -2.3
        assert status[DeviceAttributes.outdoor_temperature.value] == -9.0

    def test_c0_temperature_fix_keeps_non_placeholder_outdoor_temperature(
        self,
    ) -> None:
        """Keep the parsed outdoor temperature when it is not a placeholder."""
        device = self._make_device("220F4047", 8)
        body = bytearray(MODEL_220F4047_C0_BODY)
        body[12] = 0x50

        status = device.process_message(self._response(body))

        assert status[DeviceAttributes.indoor_temperature.value] == 23.3
        assert status[DeviceAttributes.outdoor_temperature.value] == 15.0

    def test_c0_temperature_fix_ignores_short_body(self) -> None:
        """Ignore malformed C0 bodies before reading temperature indexes."""
        device = self._make_device("220F4047", 8)
        message = SimpleNamespace(
            body_type=ListTypes.C0,
            body=bytearray(12),
            indoor_temperature="unchanged",
            outdoor_temperature="unchanged",
        )

        device._fix_c0_temperature(cast("MessageACResponse", message))

        assert message.indoor_temperature == "unchanged"
        assert message.outdoor_temperature == "unchanged"

    def test_actual_frequency_only_model_gating(self) -> None:
        """Test the naturally detected BB model exposes only actual frequency."""
        actual_only = self._make_device("23096725", 1)

        assert DeviceAttributes.compressor_frequency in actual_only.attributes
        assert DeviceAttributes.target_compressor_frequency in actual_only.attributes

    def test_process_bb_airflow_and_frequency(self) -> None:
        """Test verified BB model publishes airflow and compressor frequency."""
        device = self._make_device("23096633", 1)
        basic_body = bytearray(56)
        basic_body[:6] = bytearray([0xBB, 0, 0, 0, 0, 0x11])
        basic_body[51] = 0x01
        basic_body[52] = 60
        basic_body[53] = 100
        outdoor_body = bytearray(24)
        outdoor_body[:6] = bytearray([0xBB, 0, 0, 0, 0, 0x30])
        outdoor_body[16] = 49
        outdoor_body[17] = 47

        airflow = device.process_message(self._response(basic_body))
        frequency = device.process_message(self._response(outdoor_body))

        assert airflow[DeviceAttributes.fresh_air_power] is True
        assert airflow[DeviceAttributes.fresh_air_fan_speed] == 60
        assert airflow[DeviceAttributes.fresh_air_mode] == "medium"
        assert airflow[DeviceAttributes.fresh_air_exhaust_power] is False
        assert airflow[DeviceAttributes.fresh_air_exhaust_speed] == 100
        assert airflow[DeviceAttributes.fresh_air_exhaust_mode] == "off"
        assert frequency[DeviceAttributes.compressor_frequency] == 47
        assert frequency[DeviceAttributes.target_compressor_frequency] == 49

    def test_bb_wired_follow_me_leaves_indoor_readings_unchanged(self) -> None:
        """Use the wired status bit without changing normal X10 telemetry."""
        device = self._make_device("23096633", 1)
        basic = bytearray(75)
        basic[:6] = bytearray([0xBB, 0, 0, 0, 0, 0x11])
        indoor = bytearray(115)
        indoor[:6] = bytearray([0xBB, 0, 0, 0, 0, 0x10])
        indoor[13:15] = (1700).to_bytes(2, "little")
        indoor[36] = 35
        assert device.attributes[DeviceAttributes.follow_me] is None
        basic[10] = 0x40
        status = device.process_message(self._response(basic))
        assert status[DeviceAttributes.follow_me] is True
        status = device.process_message(self._response(indoor))
        assert status[DeviceAttributes.indoor_temperature] == 17.0
        assert status[DeviceAttributes.indoor_humidity] == 35
        assert DeviceAttributes.follow_me not in status

        basic[10] = 0
        basic[14] = 0x80  # Different field on non-wired models.
        status = device.process_message(self._response(basic))
        assert status[DeviceAttributes.follow_me] is False
        indoor[13:15] = (3150).to_bytes(2, "little")
        indoor[36] = 38
        status = device.process_message(self._response(indoor))
        assert status[DeviceAttributes.indoor_temperature] == 31.5
        assert status[DeviceAttributes.indoor_humidity] == 38
        assert DeviceAttributes.follow_me not in status
        c0 = bytearray(MODEL_220F4047_C0_BODY)
        c0[8] = 0x80
        assert DeviceAttributes.follow_me not in device.process_message(
            self._response(c0),
        )

        for model, subtype in (("23096633", 8), ("23096725", 1)):
            other = self._make_device(model, subtype)
            status = other.process_message(self._response(basic))
            assert status[DeviceAttributes.follow_me] is True

    @pytest.mark.parametrize(
        ("enabled", "trailer"),
        [(False, "dae14c"), (True, "caf03d")],
    )
    def test_bb_wired_follow_me_uses_vendor_single_control(
        self,
        enabled: bool,
        trailer: str,
    ) -> None:
        """Send the Lua C0/02 command without a speculative state change."""
        device = self._make_device("23096633", 1)
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.follow_me, enabled)
        send.assert_called_once()
        command = send.call_args.args[0]
        assert isinstance(command, SubProtocolWiredFollowMeSet)
        # Body from the vendor Lua's single_control and follow_body_sense_enable.
        expected = (
            "aa6800ffffc0000101000000000000000001c0025410"
            + ("10" if enabled else "00")
            + "00" * 78
            + trailer
        )
        assert command.body == bytearray.fromhex(expected)
        assert device.attributes[DeviceAttributes.follow_me] is None

    def test_bb_wired_follow_me_survives_a_target_temperature_write(self) -> None:
        """Keep follow_body_sense in the model's regular BB full-state writes."""
        device = self._make_device("23096633", 1)
        basic = bytearray(75)
        basic[:6] = bytearray([0xBB, 0, 0, 0, 0, 0x11])
        basic[10] = 0x40
        device.process_message(self._response(basic))
        with patch.object(device, "build_send") as send:
            device.set_target_temperature(21, mode=None)
        command = send.call_args.args[0]
        assert isinstance(command, MessageSubProtocolSet)
        assert command.body[10] == 0x40
        assert command.body[14] == 0x32

    def test_bb_full_write_preserves_bus_new_wind_and_remove_odor(self) -> None:
        """Preserve bus-shared new_wind_machine and fresh_air_remove_odor bits."""
        device = self._make_device("22397077", 1)
        x11 = bytearray(90)
        x11[:6] = bytearray([0xBB, 0x60, 0x00, 0xFF, 0xFF, 0x11])
        x11[6 + 4] = 0x08  # new_wind_machine on
        x11[6 + 36] = 0x80  # fresh_air_remove_odor on
        device.process_message(self._response(x11))

        # Unrelated BB status group (X10) must not clear cached aux flags.
        x10 = bytearray(90)
        x10[:6] = bytearray([0xBB, 0x78, 0x00, 0xFF, 0xFF, 0x10])
        device.process_message(self._response(x10))

        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.power, False)
        command = send.call_args.args[0]
        assert isinstance(command, MessageSubProtocolSet)
        assert command.body[10] == 0x08
        assert command.body[42] == 0x88

    def test_standard_bb_fresh_air_write_uses_latest_aux_flags(self) -> None:
        """Keep shared flags across short reports until X20 explicitly clears them."""
        device = self._make_device("22396713", 1)
        body = bytearray(6 + 38)
        body[:6] = bytearray([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x08
        body[42] = 0x80
        device.process_message(self._response(body))

        # In a short X20 the last byte is the trailer, not remove-odor state.
        body[5] = ListTypes.X20
        body[10] = 0x09
        body[42] = 0
        device.process_message(self._response(body[:-1]))
        command = device.make_standard_bb_fresh_air_set(
            DeviceAttributes.fresh_air_mode,
            "high",
        )
        assert command.body[10] == 0x09
        assert command.body[21:23] == bytes((1, 80))
        assert command.body[42] == 0x88

        body[10] = 0
        device.process_message(self._response(body))
        command = device.make_subprotocol_message_set()
        assert command.body[10] == 0
        assert command.body[42] == 0x08

    def test_bb_wired_follow_me_toggle_keeps_other_byte4_flags(self) -> None:
        """Turning wired follow_me off must not clear bus-shared byte-4 bits."""
        device = self._make_device("23096633", 1)
        basic = bytearray(75)
        basic[:6] = bytearray([0xBB, 0, 0, 0, 0, 0x11])
        basic[10] = 0x48  # follow_body_sense (0x40) | new_wind_machine (0x08)
        device.process_message(self._response(basic))

        with (
            patch.object(device, "build_send"),
            patch("midealan.devices.ac.time.monotonic", return_value=100.0),
        ):
            device.set_attribute(DeviceAttributes.follow_me, False)
            command = device.make_subprotocol_message_set()
            assert command.body[10] == 0x08

    @pytest.mark.parametrize("enabled", [False, True])
    def test_bb_wired_follow_me_pending_write_survives_stale_report(
        self,
        enabled: bool,
    ) -> None:
        """Do not echo an old value into a BB full write after a toggle."""
        device = self._make_device("23096633", 1)
        basic = bytearray(75)
        basic[:6] = bytearray([0xBB, 0, 0, 0, 0, 0x11])
        basic[10] = 0 if enabled else 0x40
        device.process_message(self._response(basic))

        with (
            patch.object(device, "build_send") as send,
            patch("midealan.devices.ac.time.monotonic", return_value=100.0),
        ):
            device.set_attribute(DeviceAttributes.follow_me, enabled)
            assert device.attributes[DeviceAttributes.follow_me] is not enabled
            device.process_message(self._response(basic))
            device.set_target_temperature(21, mode=None)

        assert bool(send.call_args.args[0].body[10] & 0x40) is enabled
        basic[10] = 0x40 if enabled else 0
        device.process_message(self._response(basic))
        assert device.attributes[DeviceAttributes.follow_me] is enabled
        assert device._pending_wired_follow_me is None

    def test_bb_wired_follow_me_pending_write_expires_without_confirmation(
        self,
    ) -> None:
        """Fall back to the reported state if the requested value never arrives."""
        device = self._make_device("23096633", 1)
        with (
            patch.object(device, "build_send") as send,
            patch("midealan.devices.ac.time.monotonic", return_value=100.0),
        ):
            device.set_attribute(DeviceAttributes.follow_me, True)
            device.set_target_temperature(21, mode=None)
            assert send.call_args.args[0].body[10] & 0x40

        assert device.attributes[DeviceAttributes.follow_me] is None
        with patch("midealan.devices.ac.time.monotonic", return_value=106.0):
            assert not device.make_subprotocol_message_set().body[10] & 0x40

    @pytest.mark.parametrize("group", [0x11, 0x20, 0xF1])
    def test_bb_wired_follow_me_status_requires_complete_payload(
        self,
        group: int,
    ) -> None:
        """Accept complete notifications without treating the trailer as data."""
        body = bytearray(23)
        body[:6] = bytearray([0xBB, 0, 0, 0, 0, group])
        body[10] = 0x40
        device = self._make_device("23096633", 1)
        status = device.process_message(self._response(body[:22], message_type=5))
        assert DeviceAttributes.follow_me not in status
        status = device.process_message(self._response(body, message_type=5))
        assert status[DeviceAttributes.follow_me] is True

        if group == 0xF1:
            assert DeviceAttributes.mode not in status
            assert DeviceAttributes.fan_speed not in status
            other = self._make_device("23096725", 1)
            assert DeviceAttributes.follow_me not in other.process_message(
                self._response(body, message_type=5),
            )

    def test_bb_wired_follow_me_control_reply_does_not_replace_status(self) -> None:
        """Wait for a real status reply rather than treating the ACK as state."""
        device = self._make_device("23096633", 1)
        body = bytearray(75)
        body[:6] = bytearray([0xBB, 0, 0, 0, 0, 0x11])
        body[10] = 0x40
        device.process_message(self._response(body))
        with (
            patch.object(device, "build_send"),
            patch("midealan.devices.ac.time.monotonic", return_value=100.0),
        ):
            device.set_attribute(DeviceAttributes.follow_me, False)
            body[5:10] = bytes([0xC0, 0, 1, 0xC0, 0x02])
            body[10] = 0
            status = device.process_message(self._response(body, message_type=2))
            assert DeviceAttributes.follow_me not in status

            legacy = bytearray(MODEL_220F4047_C0_BODY)
            legacy[8] = 0
            status = device.process_message(self._response(legacy))
            assert DeviceAttributes.follow_me not in status
            assert device.attributes[DeviceAttributes.follow_me] is True
            assert not device.make_subprotocol_message_set().body[10] & 0x40

    def test_process_c1_frequency(self) -> None:
        """Test verified C1 model publishes compressor frequency."""
        device = self._make_device("22390001", 8)
        body = bytearray(15)
        body[0] = 0xC1
        body[3] = 0x41
        body[4] = 47
        body[5] = 49
        body[7] = 3
        body[8] = 229

        status = device.process_message(self._response(body))

        assert status[DeviceAttributes.compressor_frequency] == 47
        assert status[DeviceAttributes.target_compressor_frequency] == 49
        assert status[DeviceAttributes.compressor_current] == 3
        assert status[DeviceAttributes.compressor_voltage] == 229

    def test_bb_fresh_air_set_attribute(self) -> None:
        """Test BB model sends intake and exhaust single-control commands."""
        device = self._make_device("23096633", 1)
        with patch.object(device, "build_send") as build_send:
            device.set_attribute(DeviceAttributes.fresh_air_mode, "medium")
            intake = build_send.call_args.args[0]
            assert isinstance(intake, SubProtocolFreshAirSet)
            assert intake.power is True
            assert intake.speed == 60
            assert intake.exhaust is False

            device.set_attribute(DeviceAttributes.fresh_air_exhaust_mode, "high")
            exhaust = build_send.call_args.args[0]
            assert isinstance(exhaust, SubProtocolFreshAirSet)
            assert exhaust.power is True
            assert exhaust.speed == 80
            assert exhaust.exhaust is True

            device.set_attribute(DeviceAttributes.fresh_air_exhaust_power, False)
            exhaust_off = build_send.call_args.args[0]
            assert exhaust_off.power is False
            assert exhaust_off.exhaust is True

    def test_standard_bb_fresh_air_set_attribute(self) -> None:
        """Write the exact Lua's full BB mode and speed fields."""
        device = self._make_device("22396713", 1)
        with patch.object(device, "build_send") as build_send:
            device.set_attribute(DeviceAttributes.fresh_air_mode, "high")
            enabled = build_send.call_args.args[0]
            assert isinstance(enabled, MessageSubProtocolSet)
            assert enabled._subprotocol_body[15:17] == bytes((1, 80))

            device.set_attribute(DeviceAttributes.fresh_air_power, False)
            disabled = build_send.call_args.args[0]
            assert disabled._subprotocol_body[15:17] == bytes((0, 1))

            device.set_attribute(DeviceAttributes.fresh_air_mode, "off")
            mode_off = build_send.call_args.args[0]
            assert mode_off._subprotocol_body[15:17] == bytes((0, 1))

            device.set_attribute(DeviceAttributes.fresh_air_fan_speed, 150)
            clamped = build_send.call_args.args[0]
            assert clamped._subprotocol_body[15:17] == bytes((1, 100))

            device.set_attribute(DeviceAttributes.fresh_air_fan_speed, 0)
            stopped = build_send.call_args.args[0]
            assert stopped._subprotocol_body[15:17] == bytes((0, 1))

        unknown = device.make_standard_bb_fresh_air_set(
            DeviceAttributes.fresh_air_mode,
            "unknown",
        )
        assert unknown._subprotocol_body[15:17] == bytes((0, 1))

    @pytest.mark.parametrize("model", ["24296529", "24296693"])
    @pytest.mark.parametrize("info_first", [False, True])
    def test_fresh_air_switches(self, model: str, *, info_first: bool) -> None:
        """X10 capability order, independent control bits and delayed state reports."""
        device = self._make_device(model, 1)
        link = DeviceAttributes.fresh_air_link
        odor = DeviceAttributes.fresh_air_remove_odor
        info = bytearray(99)
        info[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X10])
        info[93] = 0x20
        info[96] = 0x10
        status = bytearray(58)
        status[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        status[10] = 0x8C
        status[21:23] = bytes((2, 73))
        if info_first:
            device.process_message(self._response(info))
            assert device.attributes[link] is None
            device.process_message(self._response(status))
        else:
            device.process_message(self._response(status))
            assert link not in device.attributes
            device.process_message(self._response(info))
        assert device.attributes[link] is False
        assert device.attributes[odor] is False
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_attribute(link, True)
            command = send.call_args.args[0].body
            assert command[10] == 0x9C
            assert command[21:23] == bytes((4, 73))
            assert command[42] == 0x08
            device.process_message(self._response(status))
            device.set_attribute(odor, True)
            command = send.call_args.args[0].body
            assert command[10] == 0x9C
            assert command[21:23] == bytes((4, 73))
            assert command[42] == 0x88
            device.process_message(self._response(status))
            device.set_attribute(DeviceAttributes.fresh_air_fan_speed, 60)
            assert send.call_args.args[0].body[42] == 0x88
            status[10] = 0x9C
            status[21:23] = bytes((4, 60))
            status[42] = 0x80
            update = device.process_message(self._response(status))
            assert update[link] is True
            assert update[odor] is True
            assert not device._pending_fresh_switches
            device.set_attribute(odor, False)
            assert send.call_args.args[0].body[42] == 0x08
            device.set_attribute(link, False)
            command = send.call_args.args[0].body
            assert command[10] == 0x8C
            assert command[21:23] == bytes((4, 60))
            assert command[42] == 0x08
        with patch("midealan.devices.ac.time.monotonic", return_value=float("inf")):
            assert device.make_subprotocol_message_set().body[10] == 0x9C
            device.process_message(self._response(status))
            assert not device._pending_fresh_switches
        info[93] = info[96] = 0
        device.process_message(self._response(info))
        assert link not in device.attributes
        assert odor not in device.attributes

    def test_fresh_air_switch_guards(self) -> None:
        """Short frames, unavailable power and unrelated models cannot enable writes."""
        device = self._make_device("24296693", 1)
        info = bytearray(99)
        info[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X10])
        info[93] = 0x20
        info[96] = 0x10
        link = DeviceAttributes.fresh_air_link
        odor = DeviceAttributes.fresh_air_remove_odor
        other = self._make_device("22396713", 1)
        other.process_message(self._response(info))
        assert link not in other.attributes
        assert odor not in other.attributes
        device.process_message(self._response(info[:98]))
        assert link not in device.attributes
        assert device.attributes[odor] is None
        status = bytearray(30)
        status[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        status[21:23] = bytes((6, 40))
        status[10] = 0x10
        device.process_message(self._response(status))
        assert device.attributes[odor] is None
        info[93] = 0
        device.process_message(self._response(info))
        assert odor not in device.attributes
        with patch.object(MideaDevice, "build_send") as send:
            device.set_attribute(odor, True)
            device.set_attribute(link, "on")
            device.set_attribute(link, True)
            send.assert_not_called()
        status[10] = 0x18
        device.process_message(self._response(status))
        assert device.attributes[link] is True
        status[21] = 1
        device.process_message(self._response(status))
        assert device.attributes[link] is False
        with patch.object(MideaDevice, "build_send"):
            device.set_attribute(link, False)
            assert not device._pending_fresh_switches

    def test_standard_bb_fresh_air_requires_initial_status(self) -> None:
        """Reject unrelated full writes until fresh-air state is known."""
        device = self._make_device("22396713", 1)

        with pytest.raises(MideaLanError, match="Fresh-air state is unknown"):
            device.set_target_temperature(23, None)

    def test_standard_bb_fresh_air_pending_intent_is_preserved(self) -> None:
        """Keep a successful fresh-air intent in subsequent full writes."""
        device = self._make_device("22396713", 1)

        def confirm_send(
            _device: MideaDevice,
            _cmd: object,
            _query: bool = False,
            on_sent: Callable[[], None] | None = None,
        ) -> None:
            if on_sent is not None:
                on_sent()

        with patch.object(MideaDevice, "build_send", autospec=True) as base_send:
            base_send.side_effect = confirm_send
            device.set_attribute(DeviceAttributes.fresh_air_mode, "high")
            device.set_target_temperature(23, None)

        follow_up = base_send.call_args.args[1]
        assert isinstance(follow_up, MessageSubProtocolSet)
        assert follow_up._subprotocol_body[15:17] == bytes((1, 80))

        stale = bytearray(30)
        stale[:6] = bytearray([0xBB, 0, 0, 0, 0, ListTypes.X11])
        stale[21:23] = bytes((0, 20))
        status = device.process_message(self._response(stale))
        assert DeviceAttributes.fresh_air_power not in status

        confirmed = bytearray(stale)
        confirmed[21:23] = bytes((1, 80))
        status = device.process_message(self._response(confirmed))
        assert status[DeviceAttributes.fresh_air_power] is True
        assert device._pending_standard_fresh_air is None

    @patch.object(MessageACBase, "_message_serial", 0)
    def test_extended_bb_requires_status_before_fresh_air_write(self) -> None:
        """Do not send constructor defaults in a full X20 control."""
        device = self._make_device("24296529", 1)
        with patch.object(MideaDevice, "build_send") as send:
            with pytest.raises(MideaLanError, match="Fresh-air state is unknown"):
                device.set_attribute(DeviceAttributes.fresh_air_power, True)
            send.assert_not_called()

    @pytest.mark.parametrize("model", ["24296529", "24296693"])
    @pytest.mark.parametrize(
        ("power", "speed", "preset"),
        [
            (False, 10, "off"),
            (True, 0, "off"),
            (True, 1, "silent"),
            (True, 19, "silent"),
            (True, 20, "silent"),
            (True, 39, "silent"),
            (True, 40, "low"),
            (True, 103, "full"),
        ],
    )
    def test_extended_fresh_air_presets(
        self,
        model: str,
        power: bool,
        speed: int,
        preset: str,
    ) -> None:
        """Keep raw speeds independent of the displayed preset."""
        device = self._make_device(model, 1)
        body = bytearray(30)
        body[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x08 if power else 0
        body[21:23] = bytes((1, speed))
        status = device.process_message(self._response(body))
        assert status[DeviceAttributes.fresh_air_mode] == preset
        assert device.get_attribute(DeviceAttributes.fresh_air_fan_speed) == speed
        assert device.make_subprotocol_message_set().body[22] == max(1, speed)

    @pytest.mark.parametrize("capabilities_first", [False, True])
    def test_special_fresh_air_menu(self, *, capabilities_first: bool) -> None:
        """Select the four-mode menu by X10 type, even after the first X11."""
        device = self._make_device("24296693", 1)
        attr = DeviceAttributes.fresh_air_ventilation_mode
        info = bytearray(67)
        info[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X10])
        info[64] = 0x9F
        body = bytearray(30)
        body[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x8C
        body[21:23] = bytes((7, 60))
        if capabilities_first:
            device.process_message(self._response(info))
            device.process_message(self._response(body))
        else:
            device.process_message(self._response(body))
            assert device.get_attribute(attr) is None
            device.process_message(self._response(info))
        assert device.get_attribute(attr) == "boost"
        info[64] = 0
        device.process_message(self._response(info[:66]))
        assert device.fresh_air_ventilation_modes == [
            "heat_exchange",
            "boost",
            "holiday",
            "auto",
        ]
        with patch.object(MideaDevice, "build_send", autospec=True) as send:
            device.set_attribute(attr, "rapid_intake")
            send.assert_not_called()
            for name, code in (
                ("holiday", 8),
                ("boost", 7),
                ("auto", 4),
                ("heat_exchange", 1),
            ):
                device.set_attribute(attr, name)
                command = send.call_args.args[1].body
                assert command[10] == 0x8C
                assert command[21:23] == bytes((code, 60))
                body[21] = code
                assert device.process_message(self._response(body))[attr] == name
        info[64] = 0x20
        device.process_message(self._response(info))
        assert "boost" not in device.fresh_air_ventilation_modes
        assert "rapid_intake" in device.fresh_air_ventilation_modes

    def test_short_x20_ignores_special_type(self) -> None:
        """The 51-byte control Lua only accepts modes 0 through 6."""
        device = self._make_device("24296529", 1)
        info = bytearray(96)
        info[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X10])
        info[64] = 0x10
        device.process_message(self._response(info))
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.fresh_air_ventilation_mode, "holiday")
            send.assert_not_called()

    def test_reported_recirculation_before_capabilities(self) -> None:
        """Show active recirculation without granting writes from X11 alone."""
        device = self._make_device("24296529", 1)
        attr = DeviceAttributes.fresh_air_ventilation_mode
        body = bytearray(30)
        body[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x08
        body[21:23] = bytes((5, 60))
        assert device.process_message(self._response(body))[attr] == "recirculation"
        assert "recirculation" in device.fresh_air_ventilation_modes
        with patch.object(device, "build_send") as send:
            device.set_attribute(attr, "recirculation")
            send.assert_not_called()
        body[21] = 1
        device.process_message(self._response(body))
        assert "recirculation" not in device.fresh_air_ventilation_modes

    @patch.object(MessageACBase, "_message_serial", 0)
    def test_bb_fresh_air_ventilation_modes(self) -> None:
        """Round-trip the plugin modes while preserving power, speed and other flags."""
        device = self._make_device("24296529", 1)
        assert not self._make_device("test", 1).fresh_air_ventilation_modes
        attr = DeviceAttributes.fresh_air_ventilation_mode
        with patch.object(device, "build_send") as send:
            device.set_attribute(attr, "recirculation")
            send.assert_not_called()
        info = bytearray(96)
        info[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X10])
        info[93] = 0x10
        device.process_message(self._response(info))
        body = bytearray(30)
        body[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x18
        body[21:23] = bytes((0, 80))
        device.process_message(self._response(body))
        modes = {
            "heat_exchange": (1, 0x18),
            "rapid_intake": (2, 0x1C),
            "rapid_exhaust": (3, 0x9C),
            "gentle_intake": (2, 0x98),
            "gentle_exhaust": (3, 0x18),
            "recirculation": (5, 0x18),
            "auto": (4, 0x18),
        }
        assert set(device.fresh_air_ventilation_modes) == set(modes)
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            for name, (code, flags) in modes.items():
                device.set_attribute(attr, name)
                command = send.call_args.args[0].body
                assert command[10] == flags
                assert command[21:23] == bytes((code, 80))
                device.process_message(self._response(body))
                device.set_attribute(DeviceAttributes.fresh_air_fan_speed, 80)
                assert send.call_args.args[0].body[21] == code
                assert send.call_args.args[0].body[10] == flags
                body[10] = flags
                body[21] = code
                assert device.process_message(self._response(body))[attr] == name

    def test_fresh_air_ventilation_snapshot_across_expiry(self) -> None:
        """An ignored status can refresh unrelated flags but not exhaust strength."""
        device = self._make_device("24296529", 1)
        body = bytearray(30)
        body[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x88
        body[21:23] = bytes((3, 80))
        device.process_message(self._response(body))
        device._pending_standard_fresh_air = (True, 60, 10, "heat_exchange")
        body[10] = 0x18
        body[21] = 2
        with patch("midealan.devices.ac.time.monotonic", return_value=9):
            device.process_message(self._response(body))
        with patch("midealan.devices.ac.time.monotonic", side_effect=[9, 10]):
            pending = device.make_standard_bb_fresh_air_set(
                DeviceAttributes.fresh_air_power,
                True,
            )
            expired = device.make_subprotocol_message_set()
        assert pending.body[21:23] == bytes((1, 60))
        assert expired.body[21:23] == bytes((3, 80))
        assert expired.body[10] == 0x98

    def test_extended_bb_pending_speed_survives_power_toggle(self) -> None:
        """Queue speed and power before either command reaches the stream loop."""
        device = self._make_device("24296693", 1)
        device._writer = Mock()
        loop = Mock()
        device._stream_loop = loop
        body = bytearray(30)
        body[:6] = bytes([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x08
        body[21:23] = bytes((6, 80))
        device.process_message(self._response(body))
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_attribute(DeviceAttributes.fresh_air_fan_speed, 60)
            device.set_attribute(DeviceAttributes.fresh_air_power, False)
            send.assert_not_called()
            assert device._pending_standard_fresh_air is None
            for queued in loop.call_soon_threadsafe.call_args_list:
                callback, *args = queued.args
                callback(*args)
        first, second = (call.args[0].body for call in send.call_args_list)
        assert first[10] == 0x08
        assert second[10] == 0
        assert first[21:23] == second[21:23] == bytes((6, 60))

    def test_failed_standard_bb_fresh_air_write_is_not_pending(self) -> None:
        """Commit pending fresh-air intent only after the transport writes."""
        device = self._make_device("22396713", 1)

        with (
            patch.object(
                MideaDevice,
                "build_send",
                side_effect=MideaLanError("send failed"),
            ),
            pytest.raises(MideaLanError, match="send failed"),
        ):
            device.set_attribute(DeviceAttributes.fresh_air_power, True)

        assert device._pending_standard_fresh_air is None

    def test_confirmed_standard_bb_fresh_air_is_preserved(self) -> None:
        """Use confirmed state after pending intent expires or is absent."""
        device = self._make_device("22396713", 1)
        body = bytearray(30)
        body[:6] = bytearray([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[21:23] = bytes((1, 80))
        device.process_message(self._response(body))
        device._pending_standard_fresh_air = (False, 20, 0, None)

        with patch.object(MideaDevice, "build_send") as base_send:
            device.set_target_temperature(23, None)

        message = base_send.call_args.args[0]
        assert isinstance(message, MessageSubProtocolSet)
        assert message._subprotocol_body[15:17] == bytes((1, 80))

    def test_standard_bb_fresh_air_forwards_send_callback(self) -> None:
        """Run a caller callback after recording the successful intent."""
        device = self._make_device("22396713", 1)
        message = device.make_standard_bb_fresh_air_set(
            DeviceAttributes.fresh_air_power,
            True,
        )
        callback = Mock()

        def confirm_send(
            _device: MideaDevice,
            _cmd: object,
            _query: bool = False,
            on_sent: Callable[[], None] | None = None,
        ) -> None:
            assert on_sent is not None
            on_sent()

        with patch.object(
            MideaDevice,
            "build_send",
            autospec=True,
            side_effect=confirm_send,
        ):
            device.build_send(message, on_sent=callback)

        callback.assert_called_once_with()

    def test_bb_fresh_air_exhaust_power_defaults_to_advertised_speed(self) -> None:
        """Test exhaust power-on uses a speed exposed by the preset list."""
        device = self._make_device("23096633", 1)

        with patch.object(device, "build_send") as build_send:
            device.set_attribute(DeviceAttributes.fresh_air_exhaust_power, True)

        message = build_send.call_args.args[0]
        assert isinstance(message, SubProtocolFreshAirSet)
        assert message.power is True
        assert message.speed == 80
        assert message.exhaust is True

    def test_bb_fresh_air_set_attribute_speed(self) -> None:
        """Test BB model sends intake and exhaust numeric speed commands."""
        device = self._make_device("23096633", 1)
        with patch.object(device, "build_send") as build_send:
            device.set_attribute(DeviceAttributes.fresh_air_fan_speed, 55)
            intake = build_send.call_args.args[0]
            assert isinstance(intake, SubProtocolFreshAirSet)
            assert intake.power is True
            assert intake.speed == 55
            assert intake.exhaust is False

            device.set_attribute(DeviceAttributes.fresh_air_exhaust_speed, 30)
            exhaust = build_send.call_args.args[0]
            assert isinstance(exhaust, SubProtocolFreshAirSet)
            assert exhaust.power is True
            assert exhaust.speed == 30
            assert exhaust.exhaust is True

            # Out-of-range values clamp to [0, 100]; 0 powers off and falls
            # back to the current speed. set_attribute does not itself
            # mutate _attributes, so the "current" exhaust speed used as a
            # fallback remains the model's advertised default.
            device.set_attribute(DeviceAttributes.fresh_air_exhaust_speed, 150)
            clamped = build_send.call_args.args[0]
            assert clamped.speed == 100

            device.set_attribute(DeviceAttributes.fresh_air_exhaust_speed, 0)
            zero_speed = build_send.call_args.args[0]
            assert zero_speed.power is False
            assert zero_speed.speed == 80

    def test_bb_fresh_air_unknown_mode_keeps_current_state(self) -> None:
        """An unknown preset leaves the existing intake state unchanged."""
        device = self._make_device("23096633", 1)

        message = device.make_subprotocol_fresh_air_set(
            DeviceAttributes.fresh_air_mode,
            "unknown",
        )

        assert message.power is False
        assert message.speed == 60

    def test_bb_fresh_air_unrelated_attribute_keeps_current_state(self) -> None:
        """An unrelated attribute falls through without changing intake state."""
        device = self._make_device("23096633", 1)

        message = device.make_subprotocol_fresh_air_set("unknown", True)

        assert message.power is False
        assert message.speed == 60

    @pytest.mark.parametrize("decoded", [True, False])
    def test_empty_b1_diagnostic(
        self,
        caplog: pytest.LogCaptureFixture,
        *,
        decoded: bool,
    ) -> None:
        """Exercise both transport dispatch paths with the Q13 reply from #435."""
        frame = bytes.fromhex(
            "aa2eac00000000000803b10842000000180000001500110017001100"
            "330211004b0011000a00110009001100007c67",
        )
        self.device._appliance_query = False
        self.device._attributes[DeviceAttributes.power] = True
        before = self.device.attributes
        with (
            caplog.at_level(logging.DEBUG),
            patch.object(self.device, "update_all") as update,
        ):
            if decoded:
                self.device._dispatch_decoded_message(frame)
            else:
                self.device._dispatch_appliance_frame(bytearray(frame))
        update.assert_not_called()
        assert self.device.attributes == before
        assert "B1 reply contains no property values" in caplog.text
        assert "Unidentified protocol" not in caplog.text

    @pytest.mark.parametrize(
        "payload",
        [
            "04a20000000000",  # Unknown notification.
            "03b1",  # Missing count and trailer.
            "03a20000000000",  # Unrelated query.
            "03b100000000",  # No records declared.
            "03b10242000000000000",  # Missing second record.
            "03b10142000001000000",  # Missing value.
            "03b101ffff000101000000",  # Unknown tag with data.
        ],
    )
    def test_other_empty_status_diagnostic(
        self,
        payload: str,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Keep the original diagnostic for unknown and incomplete frames."""
        with caplog.at_level(logging.DEBUG):
            self.device._log_empty_status(bytes.fromhex("aa00ac000000000008" + payload))
        assert "Unidentified protocol" in caplog.text

    def test_wind_angle_and_rate_select_properties(self) -> None:
        """Test wind angle and rate select option lists."""
        assert self.device.wind_lr_angles == [
            "off",
            "left",
            "left_mid",
            "middle",
            "right_mid",
            "right",
        ]
        assert self.device.wind_ud_angles == [
            "off",
            "up",
            "up_mid",
            "middle",
            "down_mid",
            "down",
        ]
        # No rate_select capability reported yet: no options offered
        assert self.device.rate_selects == []

        # 2-level device (b5_electricity value 1) reports 50/75/100 gears
        self.device._capabilities["rate_select"] = 1
        assert self.device.rate_selects == ["50", "75", "100"]

        # 5-level device (b5_electricity value 2 or 3) reports the full ladder
        self.device._capabilities["rate_select"] = 2
        assert self.device.rate_selects == ["1", "20", "40", "60", "80", "100"]
        self.device._capabilities["rate_select"] = 3
        assert self.device.rate_selects == ["1", "20", "40", "60", "80", "100"]

    def test_supported_aux_heat_modes_gated_on_ptc_capability(self) -> None:
        """aux_heat_mode options depend on the B5 ptc capability flag."""
        # No ptc capability reported yet: only "off" is offered so the consumer
        # can hide the control (len == 1).
        assert self.device.supported_aux_heat_modes == ["off"]

        # Device advertises ptc (0x0219): both aux-heat modes become available.
        self.device._capabilities["ptc"] = 1
        assert self.device.supported_aux_heat_modes == [
            "off",
            "aux_heat",
            "aux_only",
        ]

        # A falsy ptc value is treated as unsupported.
        self.device._capabilities["ptc"] = 0
        assert self.device.supported_aux_heat_modes == ["off"]

    def test_process_message_decodes_rate_select_per_level(self) -> None:
        """Test an incoming rate_select value decodes via the reported gear map.

        Regression for the "stays unknown" symptom: the raw value must be
        mapped through the level-specific gear map instead of a fixed table.
        """
        with patch("midealan.devices.ac.MessageACResponse") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = False
            mock_message.fresh_air_power = False
            mock_message.rate_select = 75

            # 2-level device: raw 75 -> gear "75" (the value from issue #980)
            self.device._capabilities["rate_select"] = 1
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.rate_select.value] == "75"

            # 5-level device: 75 is not a valid gear, so it decodes to None
            self.device._capabilities["rate_select"] = 2
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.rate_select.value] is None

            # 5-level device: raw 40 -> gear "40"
            mock_message.rate_select = 40
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.rate_select.value] == "40"

            # No capability reported: no gear map, decodes to None
            self.device._capabilities["rate_select"] = 0
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.rate_select.value] is None

    def test_capabilities_property_updates_from_b5_response(self) -> None:
        """Test B5 capability flags accumulate into the capabilities property."""
        assert self.device.capabilities == {}
        body = bytearray([0xB5, 0x03])
        body += bytearray([0x14, 0x02, 0x01, 7])  # b5_mode
        body += bytearray([0x12, 0x02, 0x01, 1])  # b5_eco
        body += bytearray([0x1E, 0x02, 0x01, 1])  # b5_anion

        self.device.process_message(self._response(body))

        assert self.device.capabilities == {
            "modes": ["heat", "cool", "auto"],
            "eco": True,
            "anion": True,
        }

    def test_b5_response_publishes_capabilities_in_status(self) -> None:
        """Test the merged capabilities dict is pushed through update_all.

        The HA integration reads ``device.capabilities`` on each status update,
        so process_message must surface the decoded dict rather than only
        caching it internally.
        """
        body = bytearray([0xB5, 0x02])
        body += bytearray([0x14, 0x02, 0x01, 7])  # b5_mode
        body += bytearray([0x12, 0x02, 0x01, 1])  # b5_eco

        # process_message's return value is what parse_message forwards verbatim
        # to update_all(), so the dict here is what listeners receive.
        status = self.device.process_message(self._response(body))

        assert "capabilities" in status
        assert "heat" in status["capabilities"]["modes"]
        assert status["capabilities"] == self.device.capabilities
        # It is a copy, not the internal dict, so listeners cannot corrupt it.
        assert status["capabilities"] is not self.device.capabilities

    def test_non_b5_response_omits_capabilities_from_status(self) -> None:
        """Test non-capability responses do not carry a capabilities key."""
        # A plain C0 state body has no capabilities.
        body = bytearray([0xC0]) + bytearray(20)
        status = self.device.process_message(self._response(body))

        assert "capabilities" not in status

    def test_reset_init_query_re_arms_capability_probes(self) -> None:
        """Test close_socket re-arms the B5 probes like the appliance query.

        A reconnected device must re-probe capabilities from scratch instead of
        reusing the previous result.
        """
        basic = bytearray.fromhex(
            "aa3dac00000000000803b50a1202010114020101150201001e020101170201021a"
            "02010110020101250207203c203c203c00240201014800010101199831",
        )
        additional = bytearray.fromhex(
            "aa2fac00000000000803b5081f0201002c020101160201043900010151000101e3"
            "00010113020101cd000103001a6910",
        )
        self.device.process_message(bytes(basic))
        self.device.process_message(bytes(additional))
        # Snapshot into locals: mypy narrows an asserted attribute to a literal
        # and can't see the opaque reset_init_query() below flips it back, so a
        # direct `is True`/`is False` pair would be reported unreachable.
        probed = (
            self.device._capability_query,
            self.device._support_capability,
            self.device._support_capability_addition,
        )
        assert probed == (False, True, True)

        # A socket close re-arms the basic probe (additional stays disarmed until
        # a fresh basic frame advertises it again).
        self.device._capability_query_retry_at = 100.0
        self.device._capability_addition_query_retry_at = 100.0
        self.device.reset_init_query()
        rearmed: tuple[bool, bool, bool, bool, float | None, float | None] = (
            self.device._capability_query,
            self.device._capability_addition_query,
            self.device._support_capability,
            self.device._support_capability_addition,
            self.device._capability_query_retry_at,
            self.device._capability_addition_query_retry_at,
        )
        assert rearmed == (True, False, False, False, None, None)
        assert [type(q) for q in self.device.build_init_query()] == [CapabilitiesQuery]

    def test_capability_query_lifecycle_stops_after_both_frames(self) -> None:
        """Test the two B5 probes run once then stop, merging both frames.

        The basic frame advertises a second frame, which arms the additional
        query; once the additional frame is parsed, both flags are cleared so no
        capability query is ever sent again.
        """
        basic = bytearray.fromhex(
            "aa3dac00000000000803b50a1202010114020101150201001e020101170201021a"
            "02010110020101250207203c203c203c00240201014800010101199831",
        )
        additional = bytearray.fromhex(
            "aa2fac00000000000803b5081f0201002c020101160201043900010151000101e3"
            "00010113020101cd000103001a6910",
        )

        # Initial state: only the basic probe is armed. Snapshot into a local so
        # mypy's warn_unreachable does not treat the later contradicting asserts
        # (after the opaque process_message calls) as unreachable.
        initial = (
            self.device._capability_query,
            self.device._capability_addition_query,
            self.device._support_capability,
            self.device._support_capability_addition,
        )
        assert initial == (True, False, False, False)
        assert [type(q) for q in self.device.build_init_query()] == [CapabilitiesQuery]

        # Basic frame: records support, clears the basic probe, arms additional.
        self.device._capability_query_retry_at = 100.0
        self.device.process_message(bytes(basic))
        after_basic: tuple[bool, bool, bool, float | None] = (
            self.device._support_capability,
            self.device._capability_query,
            self.device._capability_addition_query,
            self.device._capability_query_retry_at,
        )
        assert after_basic == (True, False, True, None)
        assert [type(q) for q in self.device.build_init_query()] == [
            CapabilitiesAdditionalQuery,
        ]

        # Additional frame: records support and clears the additional probe.
        self.device._capability_addition_query_retry_at = 100.0
        self.device.process_message(bytes(additional))
        after_additional: tuple[bool, bool, float | None] = (
            self.device._support_capability_addition,
            self.device._capability_addition_query,
            self.device._capability_addition_query_retry_at,
        )
        assert after_additional == (True, False, None)
        assert self.device.build_init_query() == []

        # Both frames merged into a single capability dict. rate_select carries
        # the raw B5 b5_electricity level count (4 in this frame), not a bool.
        assert self.device.capabilities["rate_select"] == 4
        modes = self.device.capabilities["modes"]
        assert isinstance(modes, list)
        assert "cool" in modes

    def test_process_message(self) -> None:
        """Test process message."""
        with patch("midealan.devices.ac.MessageACResponse") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = False
            mock_message.prompt_tone = False
            mock_message.power = True
            mock_message.mode = 1
            mock_message.target_temperature = 25.0
            mock_message.fan_speed = 102
            mock_message.swing_vertical = True
            mock_message.swing_horizontal = True
            mock_message.smart_eye = True
            mock_message.dry = True
            mock_message.aux_heating = True
            mock_message.boost_mode = True
            mock_message.power_saving = True
            mock_message.sleep_mode = True
            mock_message.frost_protect = True
            mock_message.comfort_mode = True
            mock_message.eco_mode = True
            mock_message.natural_wind = True
            mock_message.temp_fahrenheit = True
            mock_message.screen_display = True
            mock_message.screen_display_alternate = True
            mock_message.full_dust = True
            mock_message.indoor_temperature = None
            mock_message.outdoor_temperature = None
            mock_message.indoor_humidity = None
            mock_message.breezeless = True
            mock_message.total_energy_consumption = None
            mock_message.current_energy_consumption = None
            mock_message.realtime_power = None
            mock_message.fresh_air_power = True
            mock_message.fresh_air_fan_speed = 0
            mock_message.fresh_air_1 = 1
            mock_message.fresh_air_2 = 1
            mock_message.out_silent = True

            result = self.device.process_message(b"")
            assert result[DeviceAttributes.power.value]
            assert not result[DeviceAttributes.prompt_tone.value]
            assert result[DeviceAttributes.mode.value] == 1
            assert result[DeviceAttributes.target_temperature.value] == 25.0
            assert result[DeviceAttributes.fan_speed.value] == 102
            assert result[DeviceAttributes.swing_vertical.value]
            assert result[DeviceAttributes.swing_horizontal.value]
            assert result[DeviceAttributes.smart_eye.value]
            assert result[DeviceAttributes.dry.value]
            assert result[DeviceAttributes.aux_heating.value]
            assert result[DeviceAttributes.boost_mode.value]
            assert result[DeviceAttributes.power_saving.value]
            assert result[DeviceAttributes.sleep_mode.value]
            assert result[DeviceAttributes.frost_protect.value]
            assert result[DeviceAttributes.comfort_mode.value]
            assert result[DeviceAttributes.eco_mode.value]
            assert result[DeviceAttributes.natural_wind.value]
            assert result[DeviceAttributes.temp_fahrenheit.value]
            assert result[DeviceAttributes.screen_display.value]
            assert result[DeviceAttributes.screen_display_alternate.value]
            assert result[DeviceAttributes.full_dust.value]
            assert result[DeviceAttributes.indoor_temperature.value] is None
            assert result[DeviceAttributes.outdoor_temperature.value] is None
            assert result[DeviceAttributes.indoor_humidity.value] is None
            assert result[DeviceAttributes.breezeless.value]
            assert result[DeviceAttributes.total_energy_consumption.value] is None
            assert result[DeviceAttributes.current_energy_consumption.value] is None
            assert result[DeviceAttributes.realtime_power.value] is None
            assert result[DeviceAttributes.fresh_air_power.value]
            assert result[DeviceAttributes.fresh_air_mode.value] == "off"
            assert result[DeviceAttributes.fresh_air_1.value] == 1
            assert result[DeviceAttributes.fresh_air_2.value] == 1
            assert result[DeviceAttributes.out_silent.value]

            mock_message.fresh_air_fan_speed = 55
            mock_message.fresh_air_1 = None
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.fresh_air_mode.value] == "low"

            mock_message.fresh_air_fan_speed = 100
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.fresh_air_mode.value] == "full"

            mock_message.fresh_air_power = False
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.fresh_air_mode.value] == "off"

            mock_message.power = False
            result = self.device.process_message(b"")
            assert not result[DeviceAttributes.screen_display.value]
            assert not self.device.attributes[DeviceAttributes.screen_display]

    def test_process_message_group_data(self) -> None:
        """Test that group 1/2/7 data is stored in the device attributes."""
        with patch("midealan.devices.ac.MessageACResponse") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = False
            mock_message.power = True
            mock_message.fresh_air_power = False
            mock_message.fresh_air_fan_speed = 0
            mock_message.fresh_air_1 = None
            mock_message.fresh_air_2 = None
            mock_message.swing_vertical = False
            # group 1
            mock_message.compressor_frequency = 28
            mock_message.target_compressor_frequency = 25
            mock_message.compressor_current = 1
            mock_message.compressor_voltage = 232
            mock_message.indoor_ambient_temperature = 20.5
            mock_message.indoor_coil_temperature = 4.0
            mock_message.outdoor_coil_temperature = 26.0
            mock_message.outdoor_ambient_temperature = 19.0
            mock_message.discharge_pipe_temperature = 36
            # group 2
            mock_message.indoor_fan_speed = 424
            mock_message.target_indoor_fan_speed = 416
            mock_message.water_pump_running = False
            mock_message.outdoor_fan_actual_speed = 792
            # group 5
            mock_message.defrosting = True
            # group 7
            mock_message.compressor_power = 269

            result = self.device.process_message(b"")

            assert result[DeviceAttributes.compressor_frequency.value] == 28
            assert result[DeviceAttributes.target_compressor_frequency.value] == 25
            assert result[DeviceAttributes.compressor_current.value] == 1
            assert result[DeviceAttributes.compressor_voltage.value] == 232
            assert result[DeviceAttributes.indoor_ambient_temperature.value] == 20.5
            assert result[DeviceAttributes.indoor_coil_temperature.value] == 4.0
            assert result[DeviceAttributes.outdoor_coil_temperature.value] == 26.0
            assert result[DeviceAttributes.outdoor_ambient_temperature.value] == 19.0
            assert result[DeviceAttributes.discharge_pipe_temperature.value] == 36
            assert result[DeviceAttributes.indoor_fan_speed.value] == 424
            assert result[DeviceAttributes.target_indoor_fan_speed.value] == 416
            assert result[DeviceAttributes.water_pump_running.value] is False
            assert result[DeviceAttributes.outdoor_fan_actual_speed.value] == 792
            assert result[DeviceAttributes.defrosting.value] is True
            assert result[DeviceAttributes.compressor_power.value] == 269

    def test_set_attribute_group_data_is_read_only(self) -> None:
        """Test that group data attributes never send a set message."""
        with patch.object(self.device, "build_send") as mock_build_send:
            for attr in [
                DeviceAttributes.compressor_frequency,
                DeviceAttributes.target_compressor_frequency,
                DeviceAttributes.compressor_current,
                DeviceAttributes.compressor_voltage,
                DeviceAttributes.indoor_ambient_temperature,
                DeviceAttributes.indoor_coil_temperature,
                DeviceAttributes.outdoor_coil_temperature,
                DeviceAttributes.outdoor_ambient_temperature,
                DeviceAttributes.discharge_pipe_temperature,
                DeviceAttributes.indoor_fan_speed,
                DeviceAttributes.target_indoor_fan_speed,
                DeviceAttributes.water_pump_running,
                DeviceAttributes.defrosting,
                DeviceAttributes.defrost_phase,
                DeviceAttributes.compressor_cumulative_hours,
                DeviceAttributes.outdoor_fan_target_speed,
                DeviceAttributes.compressor_current_runtime,
                DeviceAttributes.outdoor_fan_actual_speed,
                DeviceAttributes.compressor_power,
            ]:
                assert attr in self.device.attributes
                self.device.set_attribute(attr.value, 1)
            mock_build_send.assert_not_called()

    def test_c1_group5_diagnostics_invalid_values_clear_device_state(self) -> None:
        """A short reply preserves diagnostics, explicit unknowns clear them."""
        frame = bytearray.fromhex(
            "aa20ac00000000000203c1210145004aae356400000000501a1200cc9c0001820f",
        )
        device = self._make_device("unknown", 1)
        device.process_message(bytes(frame))

        short = frame[:21]
        short.append(calculate(short[10:]))
        short[1] = len(short)
        short.append(MessageBase.checksum(short[1:]))
        reported = device.process_message(bytes(short))
        assert DeviceAttributes.defrost_phase not in reported
        assert DeviceAttributes.compressor_cumulative_hours not in reported
        assert DeviceAttributes.outdoor_fan_target_speed not in reported
        assert DeviceAttributes.compressor_current_runtime not in reported
        assert device.attributes[DeviceAttributes.compressor_current_runtime] == 5120
        assert device.attributes[DeviceAttributes.outdoor_fan_target_speed] == 800
        assert device.attributes[DeviceAttributes.defrost_phase] == "inactive"
        assert device.attributes[DeviceAttributes.compressor_cumulative_hours] == 4634

        frame[18] = 0xFF  # All fan bytes are numeric until a sentinel is documented.
        frame[20] = 0xFF
        frame[24:26] = bytes.fromhex("ffff")
        frame[-2] = calculate(frame[10:-2])
        frame[-1] = MessageBase.checksum(frame[1:-1])
        reported = device.process_message(bytes(frame))
        assert reported[DeviceAttributes.defrosting] is True
        assert reported[DeviceAttributes.outdoor_fan_target_speed] == 2040
        assert reported[DeviceAttributes.defrost_phase] is None
        assert reported[DeviceAttributes.compressor_cumulative_hours] is None
        assert device.attributes[DeviceAttributes.defrost_phase] is None
        assert device.attributes[DeviceAttributes.compressor_cumulative_hours] is None

    def test_c1_group5_current_runtime_wraps(self) -> None:
        """Report each step across the device counter wrap."""
        frame = bytearray.fromhex(
            "aa20ac00000000000203c1210145004aae356400000000501a1200cc9c0001820f",
        )
        device = self._make_device("00000Q11", 0)
        attr = DeviceAttributes.compressor_current_runtime
        for raw, seconds in ((0xFE, 16256), (0xFF, 16320), (0x00, 0), (0x01, 64)):
            frame[23] = raw
            frame[-2] = calculate(frame[10:-2])
            frame[-1] = MessageBase.checksum(frame[1:-1])
            report = device.process_message(bytes(frame))

            assert report[attr] == seconds
            assert device.attributes[attr] == seconds

    @pytest.mark.parametrize(
        ("raw_phase", "expected_phase"),
        [(0, "inactive"), (1, "starting"), (2, "active"), (3, "ending")],
    )
    def test_c1_group5_defrost_phase_uses_semantic_state(
        self,
        raw_phase: int,
        expected_phase: str,
    ) -> None:
        """Translate the Lua defrostingStep register at the device boundary."""
        frame = bytearray.fromhex(
            "aa20ac00000000000203c1210145004aae356400000000501a1200cc9c0001820f",
        )
        frame[20] = raw_phase
        frame[-2] = calculate(frame[10:-2])
        frame[-1] = MessageBase.checksum(frame[1:-1])
        device = self._make_device("unknown", 1)

        report = device.process_message(bytes(frame))

        assert report[DeviceAttributes.defrost_phase] == expected_phase
        assert device.attributes[DeviceAttributes.defrost_phase] == expected_phase

    @staticmethod
    def _c0_with_timers(on_slot: int, off_slot: int, minutes: int) -> bytearray:
        body = bytearray(24)
        body[0] = 0xC0
        body[1] = 0x01  # power on
        body[4], body[5], body[6] = on_slot, off_slot, minutes
        return body

    def test_c0_timers_update_attributes(self) -> None:
        """Test C0 status timer bytes update the timer attributes."""
        status = self.device.process_message(
            self._response(self._c0_with_timers(0x7F, 0x88, 0xFF)),
        )
        assert status[DeviceAttributes.power_off_timer.value] == 120
        assert status[DeviceAttributes.power_on_timer.value] == 0

    def test_set_attribute_timer_uses_state_set(self) -> None:
        """Test a timer set on a fixed-header device sends a StateSet."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power_off_timer.value, 120)
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, StateSet)
            assert message.power_off_timer == 120
            assert message.power_on_timer == 0

    def test_set_attribute_timer_keeps_other_slot(self) -> None:
        """Test setting one slot re-sends the other armed slot."""
        self.device.process_message(
            self._response(self._c0_with_timers(0x96, 0x7F, 0xFF)),
        )
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power_off_timer.value, 0)
            message = mock_build_send.call_args[0][0]
            assert message.power_on_timer == 330
            assert message.power_off_timer == 0

    def test_state_set_carries_armed_timers(self) -> None:
        """Test routine StateSets keep an armed timer instead of clearing it."""
        assert self.device.make_message_set().power_off_timer is None
        self.device.process_message(
            self._response(self._c0_with_timers(0x7F, 0x88, 0xFF)),
        )
        message = self.device.make_message_set()
        assert message.power_off_timer == 120
        assert message.power_on_timer == 0

    def test_target_temperature_set_preserves_follow_me(self) -> None:
        """A full-state target write must echo the remote's active Follow Me bit."""
        c0_body = bytearray.fromhex(
            "c00185507f7f00308000005e3000000000000000000000c3",
        )
        self.device.process_message(self._response(c0_body))

        with patch.object(self.device, "build_send") as send:
            self.device.set_target_temperature(20, mode=None)

        message = send.call_args.args[0]
        assert isinstance(message, StateSet)
        assert message.follow_me is True
        assert message.body[8] & 0x80

    def test_explicit_follow_me_write_updates_full_state_cache(self) -> None:
        """A successful explicit Follow Me write survives the next full set."""
        with patch.object(self.device, "build_send"):
            self.device.set_attribute(DeviceAttributes.follow_me, True)

        assert self.device.attributes[DeviceAttributes.follow_me] is True
        assert self.device.make_message_set().follow_me is True

    def test_power_set_clears_timers(self) -> None:
        """Test a power command clears armed timers, like the vendor app."""
        self.device.process_message(
            self._response(self._c0_with_timers(0x7F, 0x88, 0xFF)),
        )
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power.value, False)
            message = mock_build_send.call_args[0][0]
            assert message.power_off_timer is None
            assert message.body[4:7] == bytearray([0x00, 0x00, 0x00])
        # The cache is cleared too, so the next StateSet doesn't re-arm.
        assert self.device.attributes[DeviceAttributes.power_off_timer] == 0
        assert self.device.make_message_set().power_off_timer is None

    def test_power_set_without_change_keeps_timers(self) -> None:
        """Test a turn-on of a running unit doesn't disarm its off-timer."""
        self.device.process_message(
            self._response(self._c0_with_timers(0x7F, 0x88, 0xFF)),
        )
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power.value, True)
            message = mock_build_send.call_args[0][0]
            assert message.power_off_timer == 120
        assert self.device.attributes[DeviceAttributes.power_off_timer] == 120

    def test_state_set_carries_new_protocol_timers(self) -> None:
        """Test a 0x7e-reported timer is carried in the fixed-header bytes."""
        self.device._timers_in_new_protocol = True
        self.device._attributes[DeviceAttributes.power_off_timer] = 5
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_target_temperature(23.0, None)
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, StateSet)
            # 5 min: armed slot 0x80, power-off nibble 15 - 5 = 0x0A.
            assert message.body[4:7] == bytearray([0x7F, 0x80, 0xFA])

    def test_set_attribute_timer_uses_properties_set(self) -> None:
        """Test timers reported in the 0x7e payload are set via PropertiesSet."""
        self.device._timers_in_new_protocol = True
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power_on_timer.value, 30)
            message = mock_build_send.call_args[0][0]
            assert isinstance(message, PropertiesSet)
            assert message.power_on_timer == 30
            assert message.power_off_timer is None

    def test_c0_timers_ignored_after_new_protocol_timers(self) -> None:
        """Test the 0x7e payload stays the timer source once it was seen."""
        self.device._timers_in_new_protocol = True
        self.device._attributes[DeviceAttributes.power_off_timer] = 60
        status = self.device.process_message(
            self._response(self._c0_with_timers(0x7F, 0x7F, 0xFF)),
        )
        assert DeviceAttributes.power_off_timer.value not in status
        assert self.device.attributes[DeviceAttributes.power_off_timer] == 60

    def test_set_attribute_timer_unsupported_on_subprotocol(self) -> None:
        """Test the BB subprotocol path sends nothing for timers."""
        self.device._used_subprotocol = True
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power_off_timer.value, 120)
            mock_build_send.assert_not_called()
        assert self.device.attributes[DeviceAttributes.power_off_timer] is None

    @pytest.mark.parametrize("new_protocol", [False, True])
    def test_set_attribute_timer_updates_cache(self, new_protocol: bool) -> None:
        """Test a timer set updates the cached value before the next reply."""
        self.device._timers_in_new_protocol = new_protocol
        with (
            patch.object(self.device, "build_send"),
            patch.object(self.device, "update_all") as mock_update_all,
        ):
            self.device.set_attribute(DeviceAttributes.power_off_timer.value, 5)
            mock_update_all.assert_called_once_with(
                {DeviceAttributes.power_off_timer.value: 5},
            )
        assert self.device.attributes[DeviceAttributes.power_off_timer] == 5

    def test_set_attribute_timer_ignores_bool(self) -> None:
        """Test a boolean is not taken as a 1-minute timer."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power_off_timer.value, True)
            mock_build_send.assert_not_called()

    def test_set_target_temperature(self) -> None:
        """Test set target temperature."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_target_temperature(22.5, 1)
            mock_build_send.assert_called_once()
            message = mock_build_send.call_args[0][0]
            assert message.target_temperature == 22.5
            assert message.mode == 1
            assert message.power
            self.device._used_subprotocol = True
            self.device.set_target_temperature(22.5, 1)

    def test_process_message_ignores_stale_c0_temperatures_after_new_protocol(
        self,
    ) -> None:
        """After 0x7e temperatures are seen, stale C0 temperatures are ignored."""
        new_protocol_msg = SimpleNamespace(
            body_type=ListTypes.B5,
            has_new_protocol_temperature=True,
            power=True,
            target_temperature=27.0,
            indoor_temperature=28.8,
            outdoor_temperature=None,
        )
        stale_c0_msg = SimpleNamespace(
            body_type=ListTypes.C0,
            power=True,
            target_temperature=16.0,
            indoor_temperature=4.2,
            outdoor_temperature=None,
        )

        with patch(
            "midealan.devices.ac.MessageACResponse",
            side_effect=[new_protocol_msg, stale_c0_msg],
        ):
            first = self.device.process_message(b"")
            assert first[DeviceAttributes.target_temperature.value] == 27.0
            assert first[DeviceAttributes.indoor_temperature.value] == 28.8

            second = self.device.process_message(b"")
            assert DeviceAttributes.target_temperature.value not in second
            assert DeviceAttributes.indoor_temperature.value not in second
            assert self.device.attributes[DeviceAttributes.target_temperature] == 27.0
            assert self.device.attributes[DeviceAttributes.indoor_temperature] == 28.8

    @pytest.mark.parametrize("model", ["00000Q1B", "00000Q1F"])
    def test_process_message_ignores_stale_a0_screen_display(
        self,
        model: str,
    ) -> None:
        """Keep C0 display state while accepting other A0 attributes."""
        device = self._make_device(model, 44204)
        c0_off_message = SimpleNamespace(
            body_type=ListTypes.C0,
            power=True,
            screen_display=False,
        )
        stale_a0_message = SimpleNamespace(
            body_type=ListTypes.A0,
            power=True,
            target_temperature=25.0,
            screen_display=True,
        )
        b1_message = SimpleNamespace(
            body_type=ListTypes.B1,
            screen_display_alternate=True,
        )
        c0_on_message = SimpleNamespace(
            body_type=ListTypes.C0,
            power=True,
            screen_display=True,
        )

        with patch(
            "midealan.devices.ac.MessageACResponse",
            side_effect=[
                c0_off_message,
                stale_a0_message,
                b1_message,
            ],
        ):
            c0_off = device.process_message(b"")
            stale_a0 = device.process_message(b"")
            b1 = device.process_message(b"")

        assert c0_off[DeviceAttributes.screen_display.value] is False
        assert DeviceAttributes.screen_display.value not in stale_a0
        assert stale_a0[DeviceAttributes.target_temperature.value] == 25.0
        assert b1[DeviceAttributes.screen_display_alternate.value]
        with patch.object(device, "build_send") as mock_build_send:
            device.set_attribute(DeviceAttributes.screen_display.value, True)
            mock_build_send.assert_called_once()
            assert isinstance(mock_build_send.call_args[0][0], ToggleDisplay)

        with patch(
            "midealan.devices.ac.MessageACResponse",
            return_value=c0_on_message,
        ):
            c0_on = device.process_message(b"")

        assert c0_on[DeviceAttributes.screen_display.value]
        assert device.attributes[DeviceAttributes.screen_display]
        with patch.object(device, "build_send") as mock_build_send:
            device.set_attribute(DeviceAttributes.screen_display.value, True)
            mock_build_send.assert_not_called()

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [("other_model", 44204), ("00000Q1B", 1), ("00000Q1F", 1)],
    )
    def test_process_message_accepts_a0_display_for_other_models(
        self,
        model: str,
        subtype: int,
    ) -> None:
        """Keep A0 display updates enabled outside exact affected keys."""
        device = self._make_device(model, subtype)
        a0_message = SimpleNamespace(
            body_type=ListTypes.A0,
            power=True,
            screen_display=True,
        )

        with patch(
            "midealan.devices.ac.MessageACResponse",
            return_value=a0_message,
        ):
            status = device.process_message(b"")

        assert status[DeviceAttributes.screen_display.value]
        assert device.attributes[DeviceAttributes.screen_display]

    @pytest.mark.parametrize(
        ("model", "sn8"),
        [
            ("22019053", None),
            ("marketing-name", "22019053"),
            ("22390001", None),
            ("marketing-name", "22390001"),
            ("22390003", None),
            ("marketing-name", "22390003"),
        ],
    )
    def test_process_message_uses_lua_a0_byte11_display_layout(
        self,
        model: str,
        sn8: str | None,
    ) -> None:
        """Newer Lua families read A0 display state from byte 11 low bits."""
        device = self._make_device(model, 1)
        device._sn8 = sn8
        off_body = bytearray(18)
        off_body[11] = 0x07
        on_body = bytearray(18)
        on_body[14] = 0x70
        off_message = SimpleNamespace(
            body_type=ListTypes.A0,
            body=off_body,
            power=True,
            screen_display=True,
        )
        on_message = SimpleNamespace(
            body_type=ListTypes.A0,
            body=on_body,
            power=True,
            screen_display=False,
        )

        with patch(
            "midealan.devices.ac.MessageACResponse",
            side_effect=[off_message, on_message],
        ):
            off_status = device.process_message(b"")
            on_status = device.process_message(b"")

        assert off_status[DeviceAttributes.screen_display.value] is False
        assert on_status[DeviceAttributes.screen_display.value] is True

    def test_process_message_ignores_incomplete_lua_a0_display_body(self) -> None:
        """Do not publish display state when the A0 body was not decoded."""
        device = self._make_device("22390001", 1)
        device._attributes[DeviceAttributes.power] = True
        device._attributes[DeviceAttributes.screen_display] = True
        incomplete_message = SimpleNamespace(
            body_type=ListTypes.A0,
            body=bytearray(12),
        )

        with patch(
            "midealan.devices.ac.MessageACResponse",
            return_value=incomplete_message,
        ):
            status = device.process_message(b"")

        assert DeviceAttributes.screen_display.value not in status
        assert device.attributes[DeviceAttributes.screen_display] is True

    @staticmethod
    def _new_protocol_temperature_response() -> bytes:
        """Build a B1 query frame carrying a valid 0x7e temperature payload."""
        body = bytearray(62)
        body[0] = 0xB1
        body[1] = 0x01  # one property
        body[2] = 0x7E  # tag 0x7e, low byte
        body[3] = 0x00  # tag 0x7e, high byte
        body[4] = 0x00  # fixed byte of the 5-byte pack
        body[5] = 0x38  # payload length: 56
        payload = bytearray(56)
        payload[1] = 0x1D  # 26.0 C setpoint
        payload[40] = 0x6A  # 28.8 C indoor temperature
        payload[41] = 0x08
        body[6 : 6 + len(payload)] = payload
        header = bytearray([0xAA, 0, 0xAC, 0, 0, 0, 0, 0, 1, 3])
        header[1] = len(header) + len(body)
        frame = header + body
        frame.append(MessageBase.checksum(frame[1:]))
        return bytes(frame)

    def test_sn8_temperature_layout_preserves_display(self) -> None:
        """For 22013279, 0x7e byte 1 bit 0 belongs to the setpoint."""
        device = self._make_device("marketing-name", 8, sn8="22013279")
        device._attributes[DeviceAttributes.power] = True
        device._attributes[DeviceAttributes.screen_display] = False

        status = device.process_message(self._new_protocol_temperature_response())

        assert DeviceAttributes.screen_display.value not in status
        assert device.attributes[DeviceAttributes.screen_display] is False
        assert device._prefer_new_protocol_temperature
        with patch.object(device, "build_send") as send:
            device.set_attribute(DeviceAttributes.screen_display.value, True)
            send.assert_called_once()
            assert isinstance(send.call_args.args[0], ToggleDisplay)

    def test_process_message_0x7e_temperatures_are_gated_by_model(self) -> None:
        """22013279 latches 0x7e temperatures; other models read dual-path."""
        frame = self._new_protocol_temperature_response()

        # The gate is deliberately model-only, including subtype 1 which was
        # not among the prior subtype allowlist values.
        for subtype in (0, 1, 8):
            device = self._make_device("22013279", subtype)
            status = device.process_message(frame)
            assert status[DeviceAttributes.target_temperature.value] == 26.0
            assert status[DeviceAttributes.indoor_temperature.value] == 28.8
            assert device._prefer_new_protocol_temperature

        # The known 22251759 / 32773 device reads the 0x7e temperatures
        # dual-path: they are exposed as an additional update source, but no
        # latch is set, so its C0 temperatures (including the outdoor reading
        # not available from the 0x7e response) keep updating as well.
        other = self._make_device("22251759", 32773)
        status = other.process_message(frame)
        assert status[DeviceAttributes.target_temperature.value] == 26.0
        assert status[DeviceAttributes.indoor_temperature.value] == 28.8
        assert not other._prefer_new_protocol_temperature

        # A later C0 response still updates the C0-sourced temperatures -
        # including the outdoor reading the 0x7e payload never carries -
        # because reading 0x7e temperatures on this model does not latch.
        status = other.process_message(
            self._response(bytearray(MODEL_220F4047_C0_BODY)),
        )
        assert status[DeviceAttributes.target_temperature.value] == 16.5
        assert status[DeviceAttributes.indoor_temperature.value] == -2.3
        assert status[DeviceAttributes.outdoor_temperature.value] == -9.0
        assert not other._prefer_new_protocol_temperature

    def test_power_saving_control(self) -> None:
        """Test power saving control and preset exclusivity."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power_saving, True)
            message = mock_build_send.call_args[0][0]
            assert message.power_saving
            assert not message.boost_mode
            assert not message.sleep_mode
            assert not message.eco_mode
            assert not message.comfort_mode
            assert not message.frost_protect

            self.device._attributes[DeviceAttributes.power_saving] = True
            self.device.set_target_temperature(22.5, None)
            message = mock_build_send.call_args[0][0]
            assert message.power_saving

            self.device.set_attribute(DeviceAttributes.boost_mode, True)
            message = mock_build_send.call_args[0][0]
            assert message.boost_mode
            assert not message.power_saving

    def test_power_saving_unsupported_for_subprotocol(self) -> None:
        """Test power saving is not sent with the unsupported subprotocol."""
        self.device._used_subprotocol = True
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.power_saving, True)
            mock_build_send.assert_not_called()

    @pytest.mark.parametrize(
        ("model", "subtype"),
        [("22396923", 1), ("22396559", 1), ("UNKNOWN", 42)],
    )
    def test_bb_air_quality(self, model: str, subtype: int) -> None:
        """Replay the 22396923 X10 sample from integration issue 506."""
        device = self._make_device(model, subtype)
        assert DeviceAttributes.indoor_pm25 not in device.attributes
        body = bytearray.fromhex(
            "bb600000001080808080050000fc0800005014002a000000008023008000"
            "1500a001d9023e526402273cec13da1700003b0000011208000082140000"
            "0000ba130000000000002f25090e000000000000000000280a00313030303030000a3030",
        )
        frame = self._response(body)
        status = device.process_message(frame)
        assert status["indoor_humidity"] == 62
        with patch.object(device, "send_message_v2") as send:
            for attr, expected in (
                (DeviceAttributes.indoor_pm25, 21),
                (DeviceAttributes.indoor_tvoc, 416),
                (DeviceAttributes.indoor_co2, 729),
            ):
                assert status[attr] == expected
                assert attr not in device.process_message(self._response(body[:37]))
                device.set_attribute(attr, 10)
            send.assert_not_called()
        body[30:36] = bytes(6)
        assert device.process_message(self._response(body))["indoor_pm25"] == 0

    def test_bb_air_quality_detection(self) -> None:
        """Ignore missing channels, partial X10 samples and unrelated BB groups."""
        device = self._make_device("OTHER", 8)
        device.process_message(bytes.fromhex(_BB_QUERY_10_REPLY))
        assert "indoor_pm25" not in device.attributes
        body = bytearray([0xBB, 0x28, 0, 0, 0, 0x30]) + bytearray(34)
        body[30:36] = bytes.fromhex("0000ffffd902")
        device.process_message(self._response(body))
        assert "indoor_co2" not in device.attributes
        body[5] = 0x10
        status = device.process_message(self._response(body))
        assert status["indoor_co2"] == 729
        assert "indoor_pm25" not in device.attributes
        assert "indoor_tvoc" not in device.attributes
        body[34:36] = bytes.fromhex("ffff")
        assert device.process_message(self._response(body))["indoor_co2"] is None

    @pytest.mark.parametrize(
        ("message_type", "body"),
        [
            (2, "b0020b02000301020173000002d902"),
            (3, "b1020b02000301020173000002d902"),
            (5, "b5020b0203010201730002d902"),
        ],
    )
    def test_split_air_quality(self, message_type: int, body: str) -> None:
        """Decode dedicated properties independently of the model or subtype."""
        device = self._make_device("UNKNOWN", 9)
        status = device.process_message(
            self._response(bytearray.fromhex(body), message_type),
        )
        assert status["indoor_pm25"] == 258
        assert status["indoor_co2"] == 729
        assert "indoor_tvoc" not in device.attributes
        with patch.object(device, "build_send") as send:
            device.set_attribute("indoor_co2", 500)
            device.set_attribute("indoor_pm25", 10)
            send.assert_not_called()

    def test_split_air_quality_invalid_records(self) -> None:
        """Ignore malformed values and preserve zero as a valid dedicated reading."""
        device = self._make_device("UNKNOWN", 9)
        for body in (
            "b1020b02000201027300000101",
            "b10173000002d9",
            "b10173000002ffff",
        ):
            device.process_message(self._response(bytearray.fromhex(body)))
        assert "indoor_co2" not in device.attributes
        assert "indoor_pm25" not in device.attributes
        device.process_message(self._response(bytearray.fromhex("b1010b020003010000")))
        assert device.attributes["indoor_pm25"] == 0
        device.process_message(self._response(bytearray.fromhex("b1010b02000301ffff")))
        assert device.attributes["indoor_pm25"] is None

    @pytest.mark.parametrize("model", ["UNKNOWN", "220F4047"])
    def test_e0_air_quality(self, model: str) -> None:
        """Decode E0 density, not the separate TVOC level or intake temperature."""
        device = self._make_device("AC", 8, sn8=model)
        body = (
            bytearray.fromhex("b101e0000015")
            + bytearray(17)
            + bytearray.fromhex("1500a001")
        )
        status = device.process_message(self._response(body))
        assert status["indoor_pm25"] == 21
        assert status["indoor_tvoc"] == 416
        body[1] = 2
        body.extend(bytes.fromhex("0b020003011600"))
        assert device.process_message(self._response(body))["indoor_pm25"] == 22
        assert not any(isinstance(q, PropertiesCapsQuery) for q in device.build_query())

    @pytest.mark.parametrize("model", ["UNKNOWN", "22040079"])
    def test_e0_notify_only(self, model: str) -> None:
        """Older E0 profiles only report TVOC on B5 notifications."""
        device = self._make_device(model, 1)
        data = bytearray(17) + bytearray.fromhex("1500a0012301")
        reply = bytearray.fromhex("b101e0000017") + data
        assert "indoor_tvoc" not in device.process_message(self._response(reply))
        notify = bytearray.fromhex("b501e00017") + data
        status = device.process_message(self._response(notify, 5))
        assert status["indoor_tvoc"] == 291
        assert "indoor_pm25" not in status

    @pytest.mark.parametrize("size", [10, 20, 22, 24])
    def test_unknown_e0_layout(self, size: int) -> None:
        """Ignore iECO and unexpected lengths even for known sensor models."""
        device = self._make_device("220F4047", 1)
        body = bytearray.fromhex("b501e000") + bytes([size]) + bytes(size)
        device.process_message(self._response(body, 5))
        assert "indoor_tvoc" not in device.attributes
        assert "indoor_pm25" not in device.attributes

    def test_fresh_air_co2(self) -> None:
        """Use current CO2 unless a dedicated measurement is available."""
        device = self._make_device("UNKNOWN", 1)
        body = bytearray.fromhex("b1013302000a023c0000e80320032a02")
        assert device.process_message(self._response(body))["indoor_co2"] == 554
        body[1] = 2
        body.extend(bytes.fromhex("73000002d902"))
        assert device.process_message(self._response(body))["indoor_co2"] == 729

    def test_air_quality_capabilities(self) -> None:
        """Poll only advertised tags alongside existing B1 properties."""
        device = self._make_device("UNKNOWN", 1)
        assert not any(isinstance(q, PropertiesCapsQuery) for q in device.build_query())
        device.process_message(
            self._b5_capability_response(0x0039, 0x020B, 0x0073, 0x00E0),
        )
        assert "indoor_pm25" not in device.attributes
        assert "indoor_co2" not in device.attributes
        queries = device.build_query()
        batch = next(q for q in queries if isinstance(q, PropertiesCapsQuery))
        assert batch.properties == (0x39, 0x73, 0xE0, 0x20B)
        default = next(q for q in queries if isinstance(q, PropertiesDefaultQuery))
        assert set(default.properties).isdisjoint(batch.properties)
        device.set_customize('{"capabilities":{"e0_query":false}}')
        batch = next(
            q for q in device.build_query() if isinstance(q, PropertiesCapsQuery)
        )
        assert batch.properties == (0x39, 0x73, 0x20B)

    def test_all_capability_batches(self) -> None:
        """Include every supported property once even when all are advertised."""
        device = self._make_device("UNKNOWN", 1)
        device._capabilities = {
            CapabilityTag(tag).name: True for tag in PROPERTIES_TAGS
        }
        queries = device.build_query()
        batches = [
            q.properties
            for q in queries
            if isinstance(
                q,
                (PropertiesCapsQuery, PropertiesCapsQuery1, PropertiesCapsQuery2),
            )
        ]
        assert [len(batch) for batch in batches] == [9, 9, 1]
        default = next(q for q in queries if isinstance(q, PropertiesDefaultQuery))
        assert sorted(
            (*default.properties, *batches[0], *batches[1], *batches[2]),
        ) == sorted(PROPERTIES_TAGS)

    def test_set_swing(self) -> None:
        """Test set swing."""
        with patch.object(self.device, "send_message_v2") as mock_build_send:
            self.device.set_swing(True, False)
            mock_build_send.assert_called()

    def test_set_swing_subprotocol(self) -> None:
        """Test set swing with subprotocol device."""
        self.device._used_subprotocol = True
        with patch.object(self.device, "send_message_v2") as mock_build_send:
            self.device.set_swing(True, False)
            mock_build_send.assert_called()

    @pytest.mark.parametrize(
        ("wire", "mode", "option"),
        [(2, 1, None), (1, 3, "dry"), (6, 6, "dryconstant"), (7, 7, "dryauto")],
    )
    def test_bb_modes(self, wire: int, mode: int, option: str | None) -> None:
        """Keep Auto distinct from the two optional humidity modes."""
        device = self._make_device("22396923", 1)
        body = bytearray.fromhex(
            "bb2800ffff1100000000000352663200000000010001010001640f5232660004000000000000bdff",
        )
        body[11] = wire
        status = device.process_message(self._response(body))
        assert status["mode"] == mode
        assert "dry_mode" not in status
        assert device.dry_modes == ["dry", "dryconstant", "dryauto"]
        assert device.make_subprotocol_message_set().body[11] == wire
        with patch.object(device, "build_send") as send:
            device.set_attribute("mode", "invalid")
            send.assert_not_called()
            if option:
                device.set_attribute("mode", option)
                assert send.call_args.args[0].body[11] == wire
                assert send.call_args.args[0].body[6] & 1
        other = self._make_device("unknown", 2)
        other.process_message(self._response(body))
        assert other.dry_modes == device.dry_modes
        incompatible = self._make_device("22259015", 1)
        incompatible.process_message(self._response(body))
        assert not incompatible.dry_modes

    def test_bb_extended_mode_capabilities(self) -> None:
        """Respect explicit X11 options even after a shorter X20."""
        device = self._make_device("22396923", 1)
        body = bytearray([0xBB, 0x52, 0, 0xFF, 0xFF, 0x11]) + bytearray(76)
        body[11] = 5  # Standby has no active climate mode.
        body[78] = 2
        body[64] = 0xC0
        assert device.process_message(self._response(body))["mode"] == 0
        assert device.dry_modes == ["dry", "dryconstant"]
        body[78:80] = bytes([0, 32])
        device.process_message(self._response(body))
        body[5] = 0x20
        body[1] = 40
        device.process_message(self._response(body[:40]))
        assert device.dry_modes == ["dry", "dryauto"]
        assert "cool_hot_sense" not in device.attributes
        with patch.object(device, "build_send") as send:
            device.set_attribute("mode", 6)
            device.set_attribute("cool_hot_sense", True)
            send.assert_not_called()

    def test_bb_controls_require_status(self) -> None:
        """Ignore unconfirmed echoes, unknown modes and padded status packets."""
        device = self._make_device("unknown", 3)
        body = bytearray([0xBB, 0x28, 0, 0xFF, 0xFF, 0x20]) + bytearray(34)
        body[26] = 15
        device.process_message(self._response(body))
        body[5] = 0x11
        body[11] = 255
        device.process_message(self._response(body))
        body[11] = 0
        body[26] = 0
        device.process_message(self._response(body))
        assert not device.dry_modes
        assert "cool_hot_sense" not in device.attributes

    @pytest.mark.parametrize(
        ("key", "offset", "mask"),
        [
            ("breezeless", 0, 8),
            ("wind_straight", 2, 4),
            ("wind_avoid", 2, 8),
            ("self_clean", 2, 64),
            ("cool_hot_sense", 2, 1),
            ("nobody_energy_save", 3, 2),
        ],
    )
    def test_bb_controls(self, key: str, offset: int, mask: int) -> None:
        """Preserve shared controls on subsequent BB writes."""
        device = self._make_device("22396923", 1)
        device._writer = Mock()
        body = bytearray([0xBB, 0x28, 0, 0xFF, 0xFF, 0x11]) + bytearray(34)
        body[26] = 15
        body[6:14] = bytes([1, 0, 0x80, 1, 0, 3, 82, 102])
        body[14:20] = bytes([50, 0, 0, 0, 0, 1])
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.process_message(self._response(body[:36]))
            device.set_attribute(key, True)
            send.assert_not_called()
            assert device.process_message(self._response(body))[key] is False
            device.set_attribute(key, True)
            frame = send.call_args.args[0].body
            assert frame[5] == 0x20
            assert frame[6 + offset] & mask
            assert frame[8] & 0x80
            assert frame[9] & 1
            assert frame[14:20] == body[14:20]
            device.set_target_temperature(25, None)
            assert send.call_args.args[0].body[6 + offset] & mask
            body[6 + offset] |= mask
            assert device.process_message(self._response(body))[key] is True
            device.set_attribute(key, False)
            assert not send.call_args.args[0].body[6 + offset] & mask

    def test_bb_wind_exclusion(self) -> None:
        """Switching wind programs clears swing and vice versa."""
        device = self._make_device("22396923", 1)
        body = bytearray([0xBB, 0x28, 0, 0xFF, 0xFF, 0x11]) + bytearray(34)
        body[26] = 15
        body[6:14] = bytes([1, 15, 0, 0, 0, 3, 82, 102])
        device.process_message(self._response(body))
        device._writer = Mock()
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_attribute("wind_avoid", True)
            assert send.call_args.args[0].body[7] & 15 == 0
            device.set_attribute("breezeless", True)
            assert send.call_args.args[0].body[8] & 12 == 0
            device.set_swing(True, False)
            assert send.call_args.args[0].body[6] & 8 == 0

    @pytest.mark.parametrize("model", ["22396559", "22396563", "22396569", "22396923"])
    @pytest.mark.parametrize("data_type", [0x11, 0x20, 0xF1])
    def test_central_airflow_status(self, model: str, data_type: int) -> None:
        """Decode the model's BB swing and fixed directions."""
        body = bytearray([0xBB, 0x50, 0, 0xFF, 0xFF, data_type]) + bytearray(74)
        body[7] = 0x81
        body[35] = 0x73
        frame = self._response(body)
        device = self._make_device(model, 1)
        assert any(
            isinstance(query, SubProtocolQuery11) for query in device.build_query()
        )
        status = device.process_message(frame)
        assert status["swing_vertical"] is True
        assert status["swing_horizontal"] is False
        assert status["wind_ud_angle"] == "up_mid"
        assert status["wind_lr_angle"] == "right_mid"
        assert "swing_vertical" not in self._make_device(model, 2).process_message(
            frame,
        )
        assert "swing_vertical" not in device.process_message(
            self._response(body[:36]),
        )
        assert "swing_vertical" not in device.process_message(
            self._response(bytearray([0xC0]) + bytearray(25)),
        )

    @pytest.mark.parametrize("model", ["22396559", "22396563", "22396569", "22396923"])
    @pytest.mark.parametrize(
        ("vertical", "horizontal", "mask", "direction"),
        [
            (False, False, 0x00, 0x91),
            (True, False, 0x03, 0x90),
            (False, True, 0x0C, 0x01),
            (True, True, 0x0F, 0x00),
        ],
    )
    def test_central_airflow_swing(
        self,
        model: str,
        vertical: bool,
        horizontal: bool,
        mask: int,
        direction: int,
    ) -> None:
        """Use BB SET for each climate swing setting."""
        device = self._make_device(model, 1)
        body = bytearray([0xBB, 0x50, 0, 0xFF, 0xFF, 0x11]) + bytearray(74)
        body[35] = 0x91
        device.process_message(self._response(body))
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_swing(vertical, horizontal)
            frame = send.call_args.args[0].body
            assert frame[5] == 0x20
            assert frame[7] & 0x0F == mask
            assert frame[35] == direction

    def test_central_airflow_follow_up_writes(self) -> None:
        """Carry unconfirmed axes across angle, swing and temperature writes."""
        device = self._make_device("22396569", 1)
        device._writer = Mock()
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_attribute(DeviceAttributes.swing_vertical, True)
            device.set_attribute(DeviceAttributes.swing_horizontal, True)
            assert send.call_args.args[0].body[7] & 0x0F == 0x0F
            assert device.get_attribute(DeviceAttributes.swing_vertical) is False

            device.set_attribute(DeviceAttributes.wind_ud_angle, "middle")
            frame = send.call_args.args[0].body
            assert frame[7] & 0x0F == 0x0C
            assert frame[35] == 0x05

            device.set_attribute(DeviceAttributes.wind_lr_angle, "left_mid")
            device.set_target_temperature(22.5, None)
            frame = send.call_args.args[0].body
            assert frame[7] & 0x0F == 0x00
            assert frame[35] == 0x35

            send.reset_mock()
            device.set_attribute(DeviceAttributes.wind_lr_angle, "auto")
            send.assert_not_called()

    def test_central_airflow_confirmation_timeout_and_failure(self) -> None:
        """Retire confirmed or expired writes and keep intent when sending fails."""
        device = self._make_device("22396569", 1)
        device._writer = Mock()
        body = bytearray([0xBB, 0x50, 0, 0xFF, 0xFF, 0x11]) + bytearray(74)
        vertical = DeviceAttributes.swing_vertical
        horizontal = DeviceAttributes.swing_horizontal
        with (
            patch.object(
                MideaDevice,
                "_build_send",
                side_effect=self._confirm_central_airflow_send,
            ) as send,
            patch("midealan.devices.ac.time.monotonic", return_value=100) as clock,
        ):
            device.set_swing(True, True)
            device.process_message(self._response(body))
            assert set(device._pending_bb_airflow) == {vertical, horizontal}
            body[7] = 0x03
            device.process_message(self._response(body))
            assert set(device._pending_bb_airflow) == {horizontal}

            send.side_effect = ConnectionResetError
            with pytest.raises(ConnectionResetError):
                device.set_attribute(horizontal, False)
            send.side_effect = self._confirm_central_airflow_send
            device.set_target_temperature(22.5, None)
            assert send.call_args.args[0].body[7] & 0x0F == 0x0F

            clock.return_value = 110
            device.set_target_temperature(22.5, None)
            assert send.call_args.args[0].body[7] & 0x0F == 0x03
            device.process_message(self._response(body))
            assert not device._pending_bb_airflow

    def test_central_airflow_queued_write_refreshes_shared_flags(self) -> None:
        """A queued swing write must not restart fresh air after an X20 update."""
        device = self._make_device("22396569", 1)
        device._writer = Mock()
        loop = Mock()
        device._stream_loop = loop
        body = bytearray(6 + 38)
        body[:6] = bytearray([0xBB, 0, 0, 0, 0, ListTypes.X11])
        body[10] = 0x08
        body[42] = 0x80
        device.process_message(self._response(body))

        with patch.object(MideaDevice, "_build_send") as send:
            device.set_swing(True, True)
            callback, *args = loop.call_soon_threadsafe.call_args.args
            send.assert_not_called()
            body[5] = ListTypes.X20
            body[10] = 0x01
            body[42] = 0
            device.process_message(self._response(body))
            callback(*args)

        command = send.call_args.args[0]
        assert command.body[10] == 0x01
        assert command.body[42] == 0x08
        assert command.body[7] & 0x0F == 0x0F

    def test_central_airflow_stale_connection_drops_queued_write(self) -> None:
        """A command queued on an old stream cannot affect a later stream."""
        device = self._make_device("22396569", 1)
        old_writer = Mock()
        loop = Mock()
        device._writer = old_writer
        device._stream_loop = loop
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_swing(True, True)
            callback, *args = loop.call_soon_threadsafe.call_args.args
            send.assert_not_called()

            device._writer = Mock()
            device._stream_loop = None
            callback(*args)
            send.assert_not_called()
            device.set_target_temperature(22.5, None)
            assert send.call_args.args[0].body[7] & 0x0F == 0

    def test_central_airflow_scheduled_write_failure(self) -> None:
        """Close a failing stream and carry only writes it has sent."""
        device = self._make_device("22396569", 1)
        device._writer = Mock()
        loop = Mock()
        device._stream_loop = loop
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_swing(True, True)
            callback, *args = loop.call_soon_threadsafe.call_args.args
            with patch("midealan.devices.ac._running_loop", return_value=loop):
                callback(*args)
                assert send.call_args.args[0].body[7] & 0x0F == 0x0F
                device.set_target_temperature(22.5, None)
                assert send.call_args.args[0].body[7] & 0x0F == 0x0F

            send.side_effect = ConnectionResetError
            device.set_swing(False, False)
            callback, *args = loop.call_soon_threadsafe.call_args.args
            with patch.object(device, "close_socket") as close:
                callback(*args)
                close.assert_called_once()

    def test_central_airflow_cloud_does_not_reuse_queued_intent(self) -> None:
        """A deferred cloud submission cannot change a later full-state write."""
        device = self._make_device("22396569", 1)
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_swing(True, True)
            assert send.call_args.args[0].body[7] & 0x0F == 0x0F
            device.set_target_temperature(22.5, None)
            assert send.call_args.args[0].body[7] & 0x0F == 0

    def test_central_airflow_preserves_unlisted_grade(self) -> None:
        """Preserve the reported nibble through an unrelated full-state write."""
        device = self._make_device("22396569", 1)
        body = bytearray([0xBB, 0x50, 0, 0xFF, 0xFF, 0x11]) + bytearray(74)
        body[35] = 0x68
        device.process_message(self._response(body))
        assert device.get_attribute(DeviceAttributes.wind_lr_angle) is None
        assert device.get_attribute(DeviceAttributes.wind_ud_angle) is None
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.set_target_temperature(22.5, None)
            assert send.call_args.args[0].body[35] == 0x68

    @staticmethod
    def _confirm_central_airflow_send(
        _message: MessageSubProtocolSet,
        _query: bool,
        on_sent: Callable[[], None] | None,
        **_kwargs: bool,
    ) -> None:
        if on_sent is not None:
            on_sent()

    def test_central_airflow_lan_callback_keeps_newer_write(self) -> None:
        """A chained write sees earlier intent and owns the new pending state."""
        device = self._make_device("22396569", 1)
        device._writer = Mock()
        cmd = device.make_subprotocol_message_set()
        cmd.swing_vertical = True
        with patch.object(
            MideaDevice,
            "_build_send",
            side_effect=self._confirm_central_airflow_send,
        ) as send:
            device.build_send(
                cmd,
                on_sent=lambda: device.set_attribute(
                    DeviceAttributes.swing_horizontal,
                    True,
                ),
            )
            assert send.call_args.args[0].body[7] & 0x0F == 0x0F
            device.set_target_temperature(22.5, None)
            assert send.call_args.args[0].body[7] & 0x0F == 0x0F

    def test_central_airflow_lan_write_cannot_fall_back_to_cloud(self) -> None:
        """Only the LAN transport may send an already-scheduled LAN command."""
        device = self._make_device("22396569", 1)
        device._writer = Mock()
        device._cloud_send_factory = Mock()
        with patch.object(device, "send_message") as send:
            device.set_swing(True, True)
            send.assert_called_once()
            device._cloud_send_factory.assert_not_called()

    def test_self_clean_syncs_from_self_clean_active(self) -> None:
        """Test that self_clean attribute tracks self_clean_active status reports."""
        with patch("midealan.devices.ac.MessageACResponse") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = False
            mock_message.power = False
            mock_message.fresh_air_power = False
            mock_message.fresh_air_fan_speed = 0
            mock_message.fresh_air_1 = None
            mock_message.fresh_air_2 = None
            mock_message.swing_vertical = False
            mock_message.indoor_temperature = None
            mock_message.outdoor_temperature = None
            mock_message.indoor_humidity = None
            mock_message.total_energy_consumption = None
            mock_message.current_energy_consumption = None
            mock_message.realtime_power = None

            mock_message.self_clean_active = True
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.self_clean.value] is True
            assert self.device.attributes[DeviceAttributes.self_clean] is True

            mock_message.self_clean_active = False
            result = self.device.process_message(b"")
            assert result[DeviceAttributes.self_clean.value] is False
            assert self.device.attributes[DeviceAttributes.self_clean] is False

    def test_self_clean_ignores_stale_status_after_set(self) -> None:
        """Test stale self-clean status does not undo a pending command."""
        with patch("midealan.devices.ac.MessageACResponse") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = False
            mock_message.power = False
            mock_message.fresh_air_power = False
            mock_message.fresh_air_fan_speed = 0
            mock_message.fresh_air_1 = None
            mock_message.fresh_air_2 = None
            mock_message.swing_vertical = False
            mock_message.indoor_temperature = None
            mock_message.outdoor_temperature = None
            mock_message.indoor_humidity = None
            mock_message.total_energy_consumption = None
            mock_message.current_energy_consumption = None
            mock_message.realtime_power = None
            del mock_message.self_clean

            self.device._pending_self_clean = (True, 100.0)
            mock_message.self_clean_active = False
            with patch("midealan.devices.ac.time.monotonic", return_value=101.0):
                result = self.device.process_message(b"")

            assert DeviceAttributes.self_clean.value not in result
            assert self.device.attributes[DeviceAttributes.self_clean] is False
            assert self.device._pending_self_clean == (True, 100.0)

            mock_message.self_clean_active = True
            with patch("midealan.devices.ac.time.monotonic", return_value=102.0):
                result = self.device.process_message(b"")

            assert result[DeviceAttributes.self_clean.value] is True
            assert self.device.attributes[DeviceAttributes.self_clean] is True
            assert self.device._pending_self_clean is None

    def test_self_clean_accepts_status_after_refresh_interval(self) -> None:
        """Test stale-status guard expires after the configured refresh interval."""
        with patch("midealan.devices.ac.MessageACResponse") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = False
            mock_message.power = False
            mock_message.fresh_air_power = False
            mock_message.fresh_air_fan_speed = 0
            mock_message.fresh_air_1 = None
            mock_message.fresh_air_2 = None
            mock_message.swing_vertical = False
            mock_message.indoor_temperature = None
            mock_message.outdoor_temperature = None
            mock_message.indoor_humidity = None
            mock_message.total_energy_consumption = None
            mock_message.current_energy_consumption = None
            mock_message.realtime_power = None
            del mock_message.self_clean

            self.device.set_refresh_interval(5)
            self.device._pending_self_clean = (True, 100.0)
            mock_message.self_clean_active = False
            with patch("midealan.devices.ac.time.monotonic", return_value=106.0):
                result = self.device.process_message(b"")

            assert result[DeviceAttributes.self_clean.value] is False
            assert self.device.attributes[DeviceAttributes.self_clean] is False
            assert self.device._pending_self_clean is None

    def test_self_clean_accepts_status_at_refresh_interval_boundary(self) -> None:
        """Test stale-status guard expires exactly at the refresh interval."""
        with patch("midealan.devices.ac.MessageACResponse") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = False
            mock_message.power = False
            mock_message.fresh_air_power = False
            mock_message.fresh_air_fan_speed = 0
            mock_message.fresh_air_1 = None
            mock_message.fresh_air_2 = None
            mock_message.swing_vertical = False
            mock_message.indoor_temperature = None
            mock_message.outdoor_temperature = None
            mock_message.indoor_humidity = None
            mock_message.total_energy_consumption = None
            mock_message.current_energy_consumption = None
            mock_message.realtime_power = None
            del mock_message.self_clean

            self.device.set_refresh_interval(5)
            self.device._pending_self_clean = (True, 100.0)
            mock_message.self_clean_active = False
            with patch("midealan.devices.ac.time.monotonic", return_value=105.0):
                result = self.device.process_message(b"")

            assert result[DeviceAttributes.self_clean.value] is False
            assert self.device.attributes[DeviceAttributes.self_clean] is False
            assert self.device._pending_self_clean is None

    def test_set_self_clean_updates_status_after_send(self) -> None:
        """Test self-clean command publishes its requested state after sending."""
        updates: list[dict[str, bool]] = []
        self.device.register_update(updates.append)

        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.self_clean, True)

        mock_build_send.assert_called_once()
        assert self.device.attributes[DeviceAttributes.self_clean] is True
        assert updates == [{DeviceAttributes.self_clean.value: True}]
        assert self.device._pending_self_clean is not None
        assert self.device._pending_self_clean[0] is True

    def test_set_self_clean_does_not_update_when_send_fails(self) -> None:
        """Test a failed self-clean command does not publish the requested state."""
        updates: list[dict[str, bool]] = []
        self.device.register_update(updates.append)

        with (
            patch.object(
                self.device,
                "build_send",
                side_effect=OSError("send failed"),
            ),
            pytest.raises(OSError, match="send failed"),
        ):
            self.device.set_attribute(DeviceAttributes.self_clean, True)

        assert self.device.attributes[DeviceAttributes.self_clean] is False
        assert updates == []
        assert self.device._pending_self_clean is None

    def test_ieco_in_initial_attributes(self) -> None:
        """Test iECO defaults to off and gear 1."""
        assert self.device.attributes[DeviceAttributes.ieco] is False
        assert self.device._ieco_number == 1

    def test_set_ieco_echoes_reported_number(self) -> None:
        """Test setting iECO builds a PropertiesSet echoing the last gear."""
        self.device._ieco_number = 3
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.ieco.value, True)

        message = mock_build_send.call_args[0][0]
        assert message.ieco is True
        assert message.ieco_number == 3

    def test_set_ieco_off(self) -> None:
        """Test turning iECO off builds a PropertiesSet with ieco False."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.ieco.value, False)

        message = mock_build_send.call_args[0][0]
        assert message.ieco is False

    def test_set_cool_power_saving(self) -> None:
        """Test the vendor 0x0089 cool power saving property set."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.cool_power_saving.value, True)
        message = mock_build_send.call_args[0][0]
        assert isinstance(message, PropertiesSet)
        assert message.cool_power_saving is True

    def test_process_message_captures_ieco_state_and_number(self) -> None:
        """Test process_message publishes iECO state and records its gear."""
        with patch("midealan.devices.ac.MessageACResponse") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.used_subprotocol = False
            mock_message.fresh_air_power = False
            mock_message.ieco = True
            mock_message.ieco_number = 5

            result = self.device.process_message(b"")

        assert result[DeviceAttributes.ieco.value] is True
        assert self.device._ieco_number == 5

    def test_invalid_customize_format(self) -> None:
        """Test invalid customize format."""
        self.device.set_customize("{")

    def test_customize_capabilities_legacy_dict_format(self) -> None:
        """Test customize with legacy dict format converts to array format."""
        customize_str = """{
            "capabilities": {
                "modes": {"heat": true, "cool": true, "dry": false, "auto": true},
                "fan_speeds": {
                    "silent": false, "low": true, "medium": true, "high": true
                },
                "swing_modes": {"vertical": true, "horizontal": false, "both": true}
            }
        }"""
        self.device.set_customize(customize_str)

        # Legacy dict format should be converted to array format
        assert self.device.capabilities["modes"] == ["heat", "cool", "auto"]
        assert self.device.capabilities["fan_speeds"] == ["low", "medium", "high"]
        assert self.device.capabilities["swing_modes"] == ["vertical", "both"]

    def test_customize_capabilities_array_format(self) -> None:
        """Test customize with array format works directly."""
        customize_str = """{
            "capabilities": {
                "modes": ["heat", "cool"],
                "fan_speeds": ["low", "high", "auto"],
                "swing_modes": ["vertical"]
            }
        }"""
        self.device.set_customize(customize_str)

        # Array format should be used as-is
        assert self.device.capabilities["modes"] == ["heat", "cool"]
        assert self.device.capabilities["fan_speeds"] == ["low", "high", "auto"]
        assert self.device.capabilities["swing_modes"] == ["vertical"]

    def test_customize_capabilities_invalid_format_skipped(self) -> None:
        """Test customize with invalid format is skipped with warning."""
        customize_str = """{
            "capabilities": {
                "modes": "invalid_string_not_dict_or_list",
                "fan_speeds": 123,
                "other_capability": true
            }
        }"""
        self.device.set_customize(customize_str)

        # Invalid formats should be skipped and not set
        assert "modes" not in self.device._customize_capabilities
        assert "fan_speeds" not in self.device._customize_capabilities
        # Other valid capabilities should still be set
        assert self.device._customize_capabilities.get("other_capability") is True

    def test_customize_capabilities_mixed_valid_invalid(self) -> None:
        """Test customize with mix of valid and invalid capability formats."""
        customize_str = """{
            "capabilities": {
                "modes": ["heat", "cool"],
                "fan_speeds": "invalid",
                "other_capability": true
            }
        }"""
        self.device.set_customize(customize_str)

        # Valid formats should be applied
        assert self.device.capabilities["modes"] == ["heat", "cool"]
        # Other capabilities should remain as-is
        assert self.device.capabilities["other_capability"] is True

    def test_customize_capabilities_array_with_non_string_elements(self) -> None:
        """Test customize rejects arrays containing non-string elements."""
        customize_str = """{
            "capabilities": {
                "modes": ["heat", 123, "cool"],
                "fan_speeds": [1, 2, 3],
                "other_capability": true
            }
        }"""
        self.device.set_customize(customize_str)

        # Arrays with non-string elements should be rejected and not set
        assert "modes" not in self.device._customize_capabilities
        assert "fan_speeds" not in self.device._customize_capabilities
        # Other valid capabilities should still be set
        assert self.device._customize_capabilities.get("other_capability") is True

    def test_a5_telemetry_never_sets_realtime_power(self) -> None:
        """Test A5 frequency/temperature telemetry does not report power."""
        device = self._make_device("00000Q1A", 0)
        a5 = bytearray.fromhex(
            "a539003900000000da07000000000000030050004b000075231900000000006692",
        )
        status = device.process_message(self._response(a5, message_type=4))
        assert status[DeviceAttributes.target_compressor_frequency] == 57
        assert status[DeviceAttributes.compressor_frequency] == 57
        assert DeviceAttributes.realtime_power not in status
        assert device.attributes[DeviceAttributes.realtime_power] is None

        group44 = bytearray.fromhex(
            "c1210144005eb8004b6200000000000000000000017a",
        )
        status = device.process_message(self._response(group44))
        assert status[DeviceAttributes.realtime_power] == 0
        assert device.attributes[DeviceAttributes.realtime_power] == 0

        status = device.process_message(self._response(a5, message_type=4))
        assert DeviceAttributes.realtime_power not in status
        assert device.attributes[DeviceAttributes.realtime_power] == 0

    def test_c1_group44_power_remains_the_only_power_source(self) -> None:
        """Test A5 never overrides C1 group 0x44 power, zero or non-zero."""
        device = self._make_device("00000Q11", 3)
        group44 = bytearray.fromhex(
            "c1210144005eb8004b6200000000000000000000017a",
        )
        group44[18] = 0x50
        status = device.process_message(self._response(group44))
        assert status[DeviceAttributes.realtime_power] == 5.0
        assert device.attributes[DeviceAttributes.realtime_power] == 5.0

        a5 = bytearray.fromhex(
            "a539003900000000da07000000000000030050004b000075231900000000006692",
        )
        status = device.process_message(self._response(a5, message_type=4))
        assert DeviceAttributes.realtime_power not in status
        assert device.attributes[DeviceAttributes.realtime_power] == 5.0

        group41_off = bytearray.fromhex(
            "c121014100000001da055250424109000000000001a6",
        )
        status = device.process_message(self._response(group41_off))
        assert DeviceAttributes.realtime_power not in status
        assert device.attributes[DeviceAttributes.realtime_power] == 5.0

        group44[18] = 0
        status = device.process_message(self._response(group44))
        assert status[DeviceAttributes.realtime_power] == 0
        assert device.attributes[DeviceAttributes.realtime_power] == 0

        a5_off = bytearray.fromhex(
            "a500000000000000da01000000000000030000004b0000824029000000000052bc",
        )
        status = device.process_message(self._response(a5_off, message_type=4))
        assert DeviceAttributes.realtime_power not in status
        assert device.attributes[DeviceAttributes.realtime_power] == 0


class TestHASupportProperties:
    """Test Home Assistant integration support properties."""

    @pytest.fixture(autouse=True)
    def _setup_device(self) -> None:
        """Set up test device."""
        self.device = MideaACDevice(
            name="Test AC",
            device_id=123456789012345,
            ip_address="192.168.1.100",
            port=6444,
            token="AA" * 40,
            key="BB" * 16,
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=0,
            customize="",
        )

    def test_supported_hvac_modes_all_modes(self) -> None:
        """Test supported_hvac_modes with all modes available."""
        self.device._capabilities = {
            "modes": ["auto", "cool", "heat", "dry"],
        }
        expected = ["off", "auto", "cool", "heat", "dry"]
        assert self.device.supported_hvac_modes == expected

    def test_supported_hvac_modes_partial_modes(self) -> None:
        """Test supported_hvac_modes with only some modes available."""
        self.device._capabilities = {
            "modes": ["cool", "heat"],
        }
        expected = ["off", "cool", "heat"]
        assert self.device.supported_hvac_modes == expected

    def test_supported_hvac_modes_no_cool(self) -> None:
        """Test supported_hvac_modes for heat-only device."""
        self.device._capabilities = {
            "modes": ["heat", "auto"],
        }
        expected = ["off", "auto", "heat"]
        assert self.device.supported_hvac_modes == expected

    def test_supported_hvac_modes_with_fan_only(self) -> None:
        """Test supported_hvac_modes includes fan_only when enabled in customize."""
        self.device._capabilities = {
            "modes": ["cool", "heat"],
        }
        self.device._customize_capabilities = {
            "fan_only": True,
        }
        expected = ["off", "cool", "heat", "fan_only"]
        assert self.device.supported_hvac_modes == expected

    def test_supported_hvac_modes_empty_capabilities(self) -> None:
        """Test supported_hvac_modes with empty capabilities.

        Returns default full set.
        """
        self.device._capabilities = {}
        expected = ["off", "auto", "cool", "heat", "dry"]
        assert self.device.supported_hvac_modes == expected

    def test_supported_hvac_modes_customize_override(self) -> None:
        """Test supported_hvac_modes respects customize overrides."""
        self.device._capabilities = {
            "modes": ["auto", "cool", "heat", "dry"],
        }
        self.device._customize_capabilities = {
            "modes": ["cool", "heat"],
        }
        # customize overrides B5 capabilities
        expected = ["off", "cool", "heat"]
        assert self.device.supported_hvac_modes == expected

    def test_supported_fan_modes_all_speeds(self) -> None:
        """Test supported_fan_modes with all speeds available."""
        self.device._capabilities = {
            "fan_speeds": ["auto", "silent", "low", "medium", "high", "custom"],
        }
        expected = ["auto", "silent", "low", "medium", "high", "custom"]
        assert self.device.supported_fan_modes == expected

    def test_supported_fan_modes_partial_speeds(self) -> None:
        """Test supported_fan_modes with only some speeds available."""
        self.device._capabilities = {
            "fan_speeds": ["auto", "low", "high"],
        }
        expected = ["auto", "low", "high"]
        assert self.device.supported_fan_modes == expected

    def test_supported_fan_modes_no_silent(self) -> None:
        """Test supported_fan_modes without silent speed."""
        self.device._capabilities = {
            "fan_speeds": ["auto", "low", "medium", "high"],
        }
        expected = ["auto", "low", "medium", "high"]
        assert self.device.supported_fan_modes == expected

    def test_supported_fan_modes_empty_capabilities(self) -> None:
        """Test supported_fan_modes with empty capabilities.

        Returns default full set.
        """
        self.device._capabilities = {}
        expected: list[str] = ["auto", "silent", "low", "medium", "high", "custom"]
        assert self.device.supported_fan_modes == expected

    def test_supported_fan_modes_customize_override(self) -> None:
        """Test supported_fan_modes respects customize overrides."""
        self.device._capabilities = {
            "fan_speeds": ["auto", "silent", "low", "medium", "high"],
        }
        self.device._customize_capabilities = {
            "fan_speeds": ["auto", "low", "high"],
        }
        # customize overrides B5 capabilities
        expected = ["auto", "low", "high"]
        assert self.device.supported_fan_modes == expected

    def test_supported_fan_modes_custom_returns_full_set(self) -> None:
        """Test supported_fan_modes returns full set when custom is present."""
        self.device._capabilities = {
            "fan_speeds": ["auto", "custom"],
        }
        # custom in list means return full set
        expected = ["auto", "silent", "low", "medium", "high", "custom"]
        assert self.device.supported_fan_modes == expected

    def test_supported_fan_modes_custom_in_customize(self) -> None:
        """Test supported_fan_modes with custom in customize returns only custom."""
        self.device._customize_capabilities = {
            "fan_speeds": ["custom"],
        }
        # custom in customize is explicit user config, only return what's specified
        expected = ["custom"]
        assert self.device.supported_fan_modes == expected

    def test_supported_swing_modes_both_directions(self) -> None:
        """Test supported_swing_modes with both directions available."""
        self.device._capabilities = {
            "swing_modes": ["vertical", "horizontal"],
        }
        expected = ["off", "vertical", "horizontal", "both"]
        assert self.device.supported_swing_modes == expected

    def test_supported_swing_modes_vertical_only(self) -> None:
        """Test supported_swing_modes with only vertical available."""
        self.device._capabilities = {
            "swing_modes": ["vertical"],
        }
        expected = ["off", "vertical"]
        assert self.device.supported_swing_modes == expected

    def test_supported_swing_modes_horizontal_only(self) -> None:
        """Test supported_swing_modes with only horizontal available."""
        self.device._capabilities = {
            "swing_modes": ["horizontal"],
        }
        expected = ["off", "horizontal"]
        assert self.device.supported_swing_modes == expected

    def test_supported_swing_modes_none(self) -> None:
        """Test supported_swing_modes with no swing support.

        Returns default full set.
        """
        self.device._capabilities = {}
        expected = ["off", "vertical", "horizontal", "both"]
        assert self.device.supported_swing_modes == expected

    def test_supported_swing_modes_customize_override(self) -> None:
        """Test supported_swing_modes respects customize overrides."""
        self.device._capabilities = {
            "swing_modes": ["vertical", "horizontal"],
        }
        self.device._customize_capabilities = {
            "swing_modes": ["vertical"],
        }
        # customize overrides B5 capabilities
        expected = ["off", "vertical"]
        assert self.device.supported_swing_modes == expected

    def test_supported_preset_modes_all_features(self) -> None:
        """Test supported_preset_modes with all features available."""
        self.device._capabilities = {
            "modes": ["auto", "cool", "heat"],  # B5 indicator
            "eco_mode": True,
            "turbo_cool": True,
            "turbo_heat": True,
            "sleep_mode": True,
            "comfort_mode": True,
        }
        expected = ["none", "comfort", "eco", "boost", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_eco_only(self) -> None:
        """Test supported_preset_modes with only eco available."""
        self.device._capabilities = {
            "modes": ["cool"],  # B5 indicator
            "eco_mode": True,
        }
        # comfort and sleep are always available (no B5 flag)
        expected = ["none", "comfort", "eco", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_ieco(self) -> None:
        """Test supported_preset_modes with ieco (independent preset)."""
        self.device._capabilities = {
            "modes": ["cool"],  # B5 indicator
            "ieco": True,
        }
        # comfort and sleep are always available (no B5 flag)
        # ieco is a separate preset from eco
        expected = ["none", "comfort", "sleep", "ieco"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_eco_and_ieco(self) -> None:
        """Test supported_preset_modes with both eco and ieco modes.

        eco_mode and ieco are independent presets (not the same).
        """
        self.device._capabilities = {
            "modes": ["cool"],  # B5 indicator
            "eco_mode": True,
            "ieco": True,
        }
        # comfort and sleep are always available (no B5 flag)
        # eco and ieco are both present as separate presets
        expected = ["none", "comfort", "eco", "sleep", "ieco"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_turbo_cool_only(self) -> None:
        """Test supported_preset_modes with only turbo_cool (maps to boost)."""
        self.device._capabilities = {
            "modes": ["cool"],  # B5 indicator
            "turbo_cool": True,
        }
        # comfort and sleep are always available (no B5 flag)
        expected = ["none", "comfort", "boost", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_turbo_heat_only(self) -> None:
        """Test supported_preset_modes with only turbo_heat (maps to boost)."""
        self.device._capabilities = {
            "modes": ["heat"],  # B5 indicator
            "turbo_heat": True,
        }
        # comfort and sleep are always available (no B5 flag)
        expected = ["none", "comfort", "boost", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_both_turbo(self) -> None:
        """Test supported_preset_modes with both turbo modes (single boost preset)."""
        self.device._capabilities = {
            "modes": ["cool", "heat"],  # B5 indicator
            "turbo_cool": True,
            "turbo_heat": True,
        }
        # comfort and sleep are always available (no B5 flag)
        expected = ["none", "comfort", "boost", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_empty_capabilities(self) -> None:
        """Test supported_preset_modes with empty capabilities.

        Returns default basic set (without B5-only presets).
        """
        self.device._capabilities = {}
        expected = ["none", "comfort", "eco", "boost", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_partial_features(self) -> None:
        """Test supported_preset_modes with some features available."""
        self.device._capabilities = {
            "modes": ["cool"],  # B5 indicator
            "eco_mode": True,
            "sleep_mode": True,
        }
        # comfort and sleep are always available (no B5 flag)
        expected = ["none", "comfort", "eco", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_customize_priority(self) -> None:
        """Test supported_preset_modes with customize override."""
        self.device._capabilities = {
            "modes": ["cool"],
            "eco_mode": True,
        }
        self.device._customize_capabilities = {
            "eco_mode": False,  # Disable eco via customize
            "turbo_cool": True,  # Enable boost via customize
        }
        # customize overrides B5 capabilities
        expected = ["none", "comfort", "boost", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_customize_with_ieco(self) -> None:
        """Test supported_preset_modes customize with ieco."""
        self.device._customize_capabilities = {
            "ieco": True,
            "comfort_mode": False,  # Disable comfort
        }
        # customize controls all presets
        expected = ["none", "sleep", "ieco"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_customize_enable_eco(self) -> None:
        """Test supported_preset_modes customize enables eco."""
        self.device._customize_capabilities = {
            "eco_mode": True,  # Enable eco via customize
            "sleep_mode": True,  # Explicitly enable sleep
        }
        # customize with eco and explicit sleep
        expected = ["none", "comfort", "eco", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_supported_preset_modes_customize_disable_sleep(self) -> None:
        """Test supported_preset_modes customize disables sleep."""
        self.device._customize_capabilities = {
            "sleep_mode": False,  # Explicitly disable sleep
        }
        # customize with sleep disabled
        expected = ["none", "comfort"]
        assert self.device.supported_preset_modes == expected

    def test_supported_hvac_modes_customize_with_fan_only(self) -> None:
        """Test supported_hvac_modes customize modes with fan_only enabled."""
        self.device._customize_capabilities = {
            "modes": ["cool", "heat"],
            "fan_only": True,
        }
        # customize modes + fan_only enabled
        expected = ["off", "cool", "heat", "fan_only"]
        assert self.device.supported_hvac_modes == expected

    def test_supported_hvac_modes_default_with_fan_only(self) -> None:
        """Test supported_hvac_modes default set with fan_only enabled."""
        self.device._capabilities = {}
        self.device._customize_capabilities = {
            "fan_only": True,
        }
        # default full set + fan_only (no modes in customize or B5)
        expected = ["off", "auto", "cool", "heat", "dry", "fan_only"]
        assert self.device.supported_hvac_modes == expected

    def test_supported_swing_modes_customize_horizontal_only(self) -> None:
        """Test supported_swing_modes customize with horizontal only."""
        self.device._customize_capabilities = {
            "swing_modes": ["horizontal"],
        }
        expected = ["off", "horizontal"]
        assert self.device.supported_swing_modes == expected

    def test_supported_swing_modes_customize_both(self) -> None:
        """Test supported_swing_modes customize with both directions."""
        self.device._customize_capabilities = {
            "swing_modes": ["vertical", "horizontal"],
        }
        expected = ["off", "vertical", "horizontal", "both"]
        assert self.device.supported_swing_modes == expected

    def test_supported_preset_modes_b5_without_modes_key(self) -> None:
        """Test supported_preset_modes B5 capabilities without modes key.

        Falls through to default basic set.
        """
        self.device._capabilities = {
            "eco_mode": True,  # capabilities present but no "modes" key
        }
        # No "modes" key means not a valid B5 preset indicator
        # falls through to default basic set
        expected = ["none", "comfort", "eco", "boost", "sleep"]
        assert self.device.supported_preset_modes == expected

    def test_build_query_single_capability_batch(self) -> None:
        """Test build_query builds one PropertiesCapsQuery for the real pool.

        The allowlist limits the dynamic pool to at most 11 tags today, so a
        realistic device fills only the first batch (PropertiesCapsQuery).
        """
        self.device._used_subprotocol = False
        capabilities = cast(
            "dict[str, CapabilityValue]",
            {
                "self_clean": True,
                "rate_select": True,
                "out_silent": True,
                "ieco": True,
                "sound": True,
                "anion": True,
                "gentle_wind_sense": True,
                "temperature": True,  # capability-only, excluded from B1
                "indirect_wind": True,  # default property, excluded
                "fresh_air_1": True,  # default property, excluded
            },
        )
        self.device._capabilities = capabilities
        queries = self.device.build_query()

        batch1 = [q for q in queries if isinstance(q, PropertiesCapsQuery)]
        batch2 = [q for q in queries if isinstance(q, PropertiesCapsQuery1)]
        assert len(batch1) == 1
        # Real pool never exceeds one batch, so batch 2 is not built.
        assert len(batch2) == 0
        # Decode the queried tags from the body: [count, lo, hi, lo, hi, ...].
        body = batch1[0]._body
        queried = {body[i] | (body[i + 1] << 8) for i in range(1, len(body), 2)}
        # Capability-only tag must never leak into the B1 query.
        assert int(CapabilityTag.temperature) not in queried
        assert int(CapabilityTag.self_clean) in queried

    def test_build_query_debug_log_lists_property_names(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test build_query debug logs list the actual property names per query."""
        self.device._used_subprotocol = False
        self.device._capabilities = cast(
            "dict[str, CapabilityValue]",
            {"self_clean": True, "sound": True},
        )
        with caplog.at_level(logging.DEBUG):
            self.device.build_query()

        debug_messages = [
            record.message
            for record in caplog.records
            if record.levelno == logging.DEBUG
        ]
        joined = "\n".join(debug_messages)
        # Default query logs count and each default property by name.
        assert "PropertiesDefaultQuery: 8 properties" in joined
        assert "indirect_wind(0x0042)" in joined
        # Capability batch logs count and its collected properties by name.
        assert "PropertiesCapsQuery: 2 properties" in joined
        assert "self_clean(0x0039)" in joined
        assert "sound(0x022C)" in joined

    def test_build_query_with_two_capability_batches(self) -> None:
        """Test build_query splits an oversized pool into two batches."""
        self.device._used_subprotocol = False
        self.device._capabilities = cast(
            "dict[str, CapabilityValue]",
            {"self_clean": True},
        )
        # 15 synthetic property tags -> batch 1 (9) + batch 2 (6).
        pool = list(range(0x0300, 0x0300 + 15))
        with patch(
            "midealan.devices.ac._PropertiesCapsQueryBase"
            ".collect_capability_properties",
            return_value=pool,
        ):
            queries = self.device.build_query()

        batch1 = [q for q in queries if isinstance(q, PropertiesCapsQuery)]
        batch2 = [q for q in queries if isinstance(q, PropertiesCapsQuery1)]
        assert len(batch1) == 1
        assert len(batch2) == 1
        assert batch1[0]._body[0] == 9  # first 9 properties
        assert batch2[0]._body[0] == 6  # remaining 6 properties

    def test_build_query_warns_on_excessive_properties(
        self,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """Test build_query warns when the pool exceeds total batch capacity."""
        self.device._used_subprotocol = False
        self.device._capabilities = cast(
            "dict[str, CapabilityValue]",
            {"self_clean": True},
        )
        # 30 synthetic tags exceed the 27-tag (3 x 9) capacity.
        pool = list(range(0x0300, 0x0300 + 30))
        with (
            patch(
                "midealan.devices.ac._PropertiesCapsQueryBase"
                ".collect_capability_properties",
                return_value=pool,
            ),
            caplog.at_level(logging.WARNING),
        ):
            queries = self.device.build_query()

        # Only three batches are built; excess tags are dropped.
        batch1 = [q for q in queries if isinstance(q, PropertiesCapsQuery)]
        batch2 = [q for q in queries if isinstance(q, PropertiesCapsQuery1)]
        assert len(batch1) == 1
        assert len(batch2) == 1
        warning_messages = [
            record.message
            for record in caplog.records
            if record.levelno == logging.WARNING
        ]
        assert any("exceed" in msg.lower() for msg in warning_messages)


# Frames captured from a BB-only 0xAC appliance (model 223J6397, subtype 1)
# that answers the subprotocol queries and no B5/0x41 query.
_BB_QUERY_10_REPLY = (
    "aa82ac00000000000803bb7800ffff10d4f7d4f7050000860b92099209007d00000000"
    "8000008000000000000000355164020eb5860b0000000000000001000000003cf60000"
    "000092090000000000000c0000000000000000000000ff280a00363030303030010430"
    "3004000000000000000000000000000045000100000000007c44"
)
_BB_QUERY_11_REPLY = (
    "aa5aac00000000000803bb5000ffff1100800000000251663200000000320001010001"
    "630c513266000400000000000000000000000000000000000000000000000000400000"
    "01e000004000030028280030000000000000a51c"
)
_BB_QUERY_30_REPLY = (
    "aa6aac00000000000803bb6000ffff3000ff050c03f609f609210000c00001a1000099"
    "000000000001000000f000a63e00f00000686700050000640080100000000000000000"
    "0000000000000000000000000000000000001700000000ff450000000000002d75"
)
