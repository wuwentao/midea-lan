"""Test c3 message."""

import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar, cast
from unittest.mock import Mock, patch

import pytest

from midealan.const import ProtocolVersion
from midealan.devices.c3 import DeviceAttributes as A
from midealan.devices.c3 import MideaC3Device
from midealan.devices.c3.message import (
    BASIC_SIZES,
    CAPABILITY_TABLES,
    CONTROL_TABLES,
    ENERGY_TABLES,
    FEATURE_ENERGY_ATTRIBUTES,
    SLOW_TABLES,
    BasicTag,
    C3DeviceMode,
    C3QuintupleBasicBody,
    C3QuintupleEnergyBody,
    C3SilentLevel,
    FeatureSetting,
    MessageC3Base,
    MessageC3Response,
    MessageQuery,
    MessageQuery2F12,
    MessageQuery2010,
    MessageQueryBasic,
    MessageQueryDiagnostic,
    MessageQueryDisinfect,
    MessageQueryECO,
    MessageQueryHMIPara,
    MessageQueryInstall,
    MessageQuerySilence,
    MessageQueryTable,
    MessageSet,
    MessageSet2010,
    MessageSetDisinfect,
    MessageSetECO,
    MessageSetSettings,
    MessageSetSilent,
    _parse_sn_block,
    decode_table,
)
from midealan.message import ListTypes, MessageType

S = FeatureSetting


class TestMessageC3Base:
    """Test C3 Message Base."""

    def test_body_not_implemented(self) -> None:
        """Test body not implemented."""
        msg = MessageC3Base(
            protocol_version=ProtocolVersion.V1,
            message_type=MessageType.query,
            body_type=ListTypes.X01,
        )
        with pytest.raises(NotImplementedError):
            _ = msg.body


class TestC3MessageQuery:
    """Test C3 message query."""

    def test_query_body(self) -> None:
        """Test query body."""
        msg: MessageQuery = MessageQueryBasic(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray([0x1])
        assert msg.body == expected_body

        msg = MessageQueryDisinfect(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray([0x9])
        assert msg.body == expected_body

        msg = MessageQuerySilence(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray([0x5])
        assert msg.body == expected_body

        msg = MessageQueryECO(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray([0x7])
        assert msg.body == expected_body

        msg = MessageQueryDiagnostic(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray([0xD])
        assert msg.body == expected_body

        msg = MessageQueryInstall(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray([0x8])
        assert msg.body == expected_body

        msg = MessageQueryHMIPara(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray([0xA])
        assert msg.body == expected_body


class TestC3MessageSet:
    """Test C3 message set."""

    def test_set_body(self) -> None:
        """Test set body."""
        msg = MessageSet(protocol_version=ProtocolVersion.V1)
        msg.zone1_power = True
        msg.zone2_power = True
        msg.dhw_power = True
        msg.mode = C3DeviceMode.COOL
        msg.zone_target_temp = [23.0, 22.0]
        msg.dhw_target_temp = 45
        msg.room_target_temp = 24.0
        msg.zone1_curve = True
        msg.zone2_curve = True
        msg.tbh = True
        msg.fast_dhw = True

        expected_body = bytearray(
            [
                msg.body_type,
                0x1 | 0x2 | 0x4,
                0x2,
                23,
                22,
                45,
                24 * 2,
                0x1 | 0x2 | 0x4 | 0x8,
            ],
        )
        assert msg.body == expected_body


class TestC3MessageSetSilent:
    """Test C3 message set silent."""

    def test_set_silent_body(self) -> None:
        """Test set silent body."""
        msg = MessageSetSilent(protocol_version=ProtocolVersion.V1)
        expected_body_off = bytearray([0x5] + [0x0] * 9)
        expected_body_silent = bytearray([0x5, 0x1] + [0x0] * 8)
        expected_body_super_silent = bytearray([0x5, 0x3] + [0x0] * 8)
        assert msg.body == expected_body_off
        msg.silent_mode = True
        assert msg.body == expected_body_off  # mode true and level unset

        msg.silent_level = C3SilentLevel.SILENT
        assert msg.body == expected_body_silent
        msg.silent_mode = False
        assert msg.body == expected_body_off  # mode false and level silent

        msg.silent_level = C3SilentLevel.SUPER_SILENT
        assert msg.body == expected_body_off  # mode false and level super silent
        msg.silent_mode = True
        assert msg.body == expected_body_super_silent


class TestC3MessageSetECO:
    """Test C3 message set ECO."""

    def test_set_eco_body(self) -> None:
        """Test set ECO body."""
        msg = MessageSetECO(protocol_version=ProtocolVersion.V1)
        expected_body_off = bytearray([0x7] + [0x0] * 6)
        expected_body_eco = bytearray([0x7, 0x1] + [0x0] * 5)

        assert msg.body == expected_body_off
        msg.eco_mode = True
        assert msg.body == expected_body_eco


class TestC3MessageSetDisinfect:
    """Test C3 message set disinfect."""

    def test_set_disinfect_body(self) -> None:
        """Test set disinfect body."""
        msg = MessageSetDisinfect(protocol_version=ProtocolVersion.V1)
        expected_body_off = bytearray([0x9] + [0x0] * 4)
        expected_body_on = bytearray([0x9, 0x1] + [0x0] * 3)

        assert msg.body == expected_body_off
        msg.disinfect = True
        assert msg.body == expected_body_on


class TestMessageC3Response:
    """Test Message C3 Response."""

    @pytest.fixture(autouse=True)
    def _setup_header(self) -> None:
        """Do setup header."""
        self.header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x01,
                0x00,  # message type
            ],
        )

    @pytest.mark.parametrize(
        ("message", "tank_actual_temperature", "outdoor_temperature"),
        [
            (
                (
                    "aa7cc300000000000004002010ff1cffff00ffff01ff0103015e7fff00f001fe"
                    "01ff00000000010101000000000000000000010202028a015e00fa0032022600"
                    "fa00fa0032012c00aa025800c801fe00010105ff010130000000002f00000000"
                    "0000000000000000000001005a0001ffff001a0a0c1437ffffffff0009"
                ),
                51.0,
                9.0,
            ),
            (
                (
                    "aa7cc300000000000004002010ff1cffff00ffff01ff0103015e7fff00f001fe"
                    "01ff00000000010101000000000000000000010202028a015e00fa0032022600"
                    "fa00fa0032012c00aa025800c801fd00010105ff010130000000002f00000000"
                    "0000000000000000000001005a0001ffff001a0a0c143bffffffff0006"
                ),
                50.9,
                9.0,
            ),
            (
                (
                    "aa7cc300000000000004002010ff1cffff00ffff01ff0103015e7fff00f001fe"
                    "01ff00000000010101000000000000000000010202028a015e00fa0032022600"
                    "fa00fa0032012c00aa025800c801fc00010105ff010130000000002f00000000"
                    "000000000000000000000100500001ffff001a0a0c150fffffffff003c"
                ),
                50.8,
                8.0,
            ),
        ],
    )
    def test_message_2010_response(
        self,
        message: str,
        tank_actual_temperature: float,
        outdoor_temperature: float,
    ) -> None:
        """Test the read-only basic state used by C3 model 17100007."""
        response = MessageC3Response(
            bytes.fromhex(message),
            model="17100007",
        )

        assert response.body_type == ListTypes.X00
        assert response.idu_t1s1 == 35.0
        assert response.dhw_target_temp == 51.0
        assert response.tank_actual_temperature == tank_actual_temperature
        assert response.temp_t4 == outdoor_temperature
        assert response.outdoor_temperature == outdoor_temperature

    @pytest.mark.parametrize(
        ("message", "expected"),
        [
            (
                (
                    "aabac3000000000000040020b0ff1cffff00ffff00130000020000550050"
                    "00dc013b013bffff0700000000000000d801e00c010000000000000100"
                    "00000000000000000000000001000000ff010100010000000000000000"
                    "0000000000000001010001000000013affff011801230183ffffffffff"
                    "ff28006a000a00a002000037008c015e7fff0052000000000000005000"
                    "0000003c000000510000012b000000510000012b000000060000000000"
                    "0000f4000000000000000014"
                ),
                {
                    "comp_run_freq": 0,
                    "compressor_on": False,
                    "fan_speed": 0,
                    "odu_comp_current": 0,
                    "odu_voltage": 216,
                    "temp_t3": 8.5,
                    "temp_t4": 8.0,
                    "outdoor_temperature": 8.0,
                    "temp_tp": 22.0,
                    "temp_tw_in": 31.5,
                    "temp_tw_out": 31.5,
                    "temp_t1": 31.4,
                    "temp_t2": 28.0,
                    "temp_t2b": 29.1,
                    "temp_t5": 38.7,
                    "pressure_high": 1060,
                    "temp_th": 16.0,
                    "temp_tf": 14.0,
                    "idu_t1s1": 35.0,
                    "water_flower": 0.82,
                    "current_unit_capacity": 0.0,
                    "total_energy_consumption": 81,
                    "pump_i_pwm": 60,
                    "odu_model": 12,
                    "exv_current": 480,
                },
            ),
            (
                (
                    "aabac3000000000000040020b0ff1cffff00ffff1b1301ea0203003c0050"
                    "018601040116ffff0700000000000100da01280c010000000000000000"
                    "00000000000000000000000001000000ff010100010100000000000000"
                    "01000000000000000001010000000116ffff01160169012cffffffffffff"
                    "2800bb000a003c021c3c3200b4015e7fff00ba00000189000000500000"
                    "000000000000510000012b000000510000012b0000005e000001450000"
                    "00f4000000000000000005"
                ),
                {
                    "comp_run_freq": 27,
                    "compressor_on": True,
                    "fan_speed": 490,
                    "odu_comp_current": 1,
                    "odu_voltage": 218,
                    "temp_t3": 6.0,
                    "temp_t4": 8.0,
                    "outdoor_temperature": 8.0,
                    "temp_tp": 39.0,
                    "temp_tw_in": 26.0,
                    "temp_tw_out": 27.8,
                    "temp_t1": 27.8,
                    "temp_t2": 27.8,
                    "temp_t2b": 36.1,
                    "temp_t5": 30.0,
                    "pressure_high": 1870,
                    "temp_th": 6.0,
                    "temp_tf": 18.0,
                    "idu_t1s1": 35.0,
                    "water_flower": 1.86,
                    "current_unit_capacity": 3.93,
                    "total_energy_consumption": 81,
                    "pump_i_pwm": 0,
                    "odu_model": 12,
                    "exv_current": 296,
                },
            ),
            (
                (
                    "aac0c300000000000004002f10ff1cffff00ffff0000000055005000dc"
                    "013b013b000000d8013affff011801230184ffff006a000a00a000008c"
                    "015e7fff0052000000000000000000510000012b000000510000012b00"
                    "00000600000000000000f4000000373c03130000000000000000000000"
                    "000000000000000000000000000000010c0000003701e0000000000000"
                    "ffffffffffff022600000001000101000000000000000000003900000091"
                    "0000000000000000000000000000000001f8"
                ),
                {
                    "comp_run_freq": 0,
                    "compressor_on": False,
                    "fan_speed": 0,
                    "odu_comp_current": 0,
                    "odu_voltage": 216,
                    "temp_t3": 8.5,
                    "temp_t4": 8.0,
                    "outdoor_temperature": 8.0,
                    "temp_tp": 22.0,
                    "temp_tw_in": 31.5,
                    "temp_tw_out": 31.5,
                    "temp_t1": 31.4,
                    "temp_t2": 28.0,
                    "temp_t2b": 29.1,
                    "temp_t5": 38.8,
                    "pressure_high": 1060,
                    "temp_th": 16.0,
                    "temp_tf": 14.0,
                    "idu_t1s1": 35.0,
                    "water_flower": 0.82,
                    "current_unit_capacity": 0.0,
                    "total_energy_consumption": 81,
                    "comp_run_time": 0,
                    "comp_total_run_time": 55,
                    "pump_i_pwm": 60,
                    "odu_model": 12,
                    "exv_current": 480,
                    "dc_bus_voltage": 550,
                    "dc_current": 0.0,
                    "sv1_open": False,
                    "sv2_open": True,
                    "pump_i_running": True,
                    "pump_o_running": True,
                    "pump_d_running": False,
                    "fan_total_run_time": 57,
                    "pump_i_total_run_time": 145,
                },
            ),
            (
                (
                    "aac0c300000000000004002f10ff1cffff00ffff1b01ea003c00500186010401"
                    "16000100da0116ffff01160169012cffff00bb000a003c1c00b4015e7fff00ba"
                    "018900000000000000510000012b000000510000012b0000005e000001450000"
                    "00f4000000380003130000000000000000000000000000000000000000000000"
                    "000300010c000000380128000000000000ffffffffffff01f402580100000100"
                    "0000000000000000000039000000920000000000000000000000000000000001"
                    "f8"
                ),
                {
                    "comp_run_freq": 27,
                    "compressor_on": True,
                    "fan_speed": 490,
                    "odu_comp_current": 1,
                    "odu_voltage": 218,
                    "temp_t3": 6.0,
                    "temp_t4": 8.0,
                    "outdoor_temperature": 8.0,
                    "temp_tp": 39.0,
                    "temp_tw_in": 26.0,
                    "temp_tw_out": 27.8,
                    "temp_t1": 27.8,
                    "temp_t2": 27.8,
                    "temp_t2b": 36.1,
                    "temp_t5": 30.0,
                    "pressure_high": 1870,
                    "temp_th": 6.0,
                    "temp_tf": 18.0,
                    "idu_t1s1": 35.0,
                    "water_flower": 1.86,
                    "current_unit_capacity": 3.93,
                    "total_energy_consumption": 81,
                    "comp_run_time": 3,
                    "comp_total_run_time": 56,
                    "pump_i_pwm": 0,
                    "odu_model": 12,
                    "exv_current": 296,
                    "dc_bus_voltage": 500,
                    "dc_current": 6.0,
                    "sv1_open": True,
                    "sv2_open": False,
                    "pump_i_running": True,
                    "pump_o_running": False,
                    "pump_d_running": False,
                    "fan_total_run_time": 57,
                    "pump_i_total_run_time": 146,
                },
            ),
        ],
        ids=["20b0_idle", "20b0_running", "2f10_idle", "2f10_running"],
    )
    def test_message_x00_sensor_telemetry_response(
        self,
        message: str,
        expected: dict[str, object],
    ) -> None:
        """Test sensor telemetry used by C3 model 17100007."""
        response = MessageC3Response(
            bytes.fromhex(message),
            model="17100007",
        )

        assert response.body_type == ListTypes.X00
        for name, value in expected.items():
            assert getattr(response, name) == value, name

    @pytest.mark.parametrize(
        ("command", "body_length", "temperature_offset"),
        [("20b0", 26, 16), ("2f10", 23, 13)],
    )
    def test_message_x00_sensor_telemetry_handles_signed_and_invalid_temps(
        self,
        command: str,
        body_length: int,
        temperature_offset: int,
    ) -> None:
        """Test C3 X00 sensor telemetry temperature edge values."""
        self.header[-1] = MessageType.notify1
        body = bytearray(body_length)
        body[1:3] = bytes.fromhex(command)
        body[temperature_offset : temperature_offset + 10] = bytes.fromhex(
            "fff4ffff000000110022",
        )

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert response.temp_t3 == -1.2
        assert response.temp_t4 is None
        assert response.outdoor_temperature is None
        assert response.temp_tp == 0.0
        assert response.temp_tw_in == 1.7
        assert response.temp_tw_out == 3.4

    @pytest.mark.parametrize(
        ("command", "body_length", "temperature_offset"),
        [("20b0", 26, 24), ("2f10", 23, 21)],
        ids=["20b0", "2f10"],
    )
    def test_message_x00_telemetry_exact_minimum_length(
        self,
        command: str,
        body_length: int,
        temperature_offset: int,
    ) -> None:
        """Test literal minimum lengths include the complete last temperature."""
        self.header[-1] = MessageType.notify1
        body = bytearray(body_length)
        body[1:3] = bytes.fromhex(command)
        body[temperature_offset : temperature_offset + 2] = bytes.fromhex("0123")

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert response.temp_tw_out == 29.1
        assert not hasattr(response, "odu_comp_current")
        assert not hasattr(response, "total_energy_consumption")

    @pytest.mark.parametrize(
        ("command", "body_length"),
        [("20b0", 25), ("2f10", 22)],
        ids=["20b0", "2f10"],
    )
    def test_message_x00_telemetry_one_byte_short_is_not_decoded(
        self,
        command: str,
        body_length: int,
    ) -> None:
        """Test truncated X00 telemetry does not expose partial attributes."""
        self.header[-1] = MessageType.notify1
        body = bytearray(body_length)
        body[1:3] = bytes.fromhex(command)
        body[-1] = 0x01

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        for attribute in (
            "temp_t3",
            "temp_t4",
            "temp_tp",
            "temp_tw_in",
            "temp_tw_out",
            "comp_run_freq",
        ):
            assert not hasattr(response, attribute)

    @pytest.mark.parametrize(
        ("command", "body_length"),
        [("20b0", 144), ("2f10", 165)],
        ids=["20b0", "2f10"],
    )
    @pytest.mark.parametrize("model", [None, "17100003", "171000AU", "171H120F"])
    def test_message_x00_telemetry_is_scoped_to_model_17100007(
        self,
        command: str,
        body_length: int,
        model: str | None,
    ) -> None:
        """Test X00 telemetry is not decoded for other C3 protocol layouts."""
        self.header[-1] = MessageType.notify1
        body = bytearray(body_length)
        body[1:3] = bytes.fromhex(command)

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model=model,
        )

        assert not hasattr(response, "idu_t1s1")
        assert not hasattr(response, "temp_t3")
        assert not hasattr(response, "comp_run_freq")

    @pytest.mark.parametrize(
        "model",
        [None, "17100003", "17100007"],
    )
    def test_message_2010_exact_minimum_length(
        self,
        model: str | None,
    ) -> None:
        """Test 99-byte 0x2010 bodies retain legacy fields for every model."""
        self.header[-1] = MessageType.notify1
        body = bytearray(99)
        body[1:3] = bytes.fromhex("2010")
        body[14:16] = bytes.fromhex("015e")
        body[20:22] = bytes.fromhex("01fe")
        body[67:69] = bytes.fromhex("0184")
        body[97:99] = bytes.fromhex("0050")

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model=model,
        )

        assert response.dhw_target_temp == 51.0
        assert response.tank_actual_temperature == 38.8
        assert response.temp_t4 == 8.0
        assert response.outdoor_temperature == 8.0
        if model == "17100007":
            assert response.idu_t1s1 == 35.0
        else:
            assert not hasattr(response, "idu_t1s1")

    @pytest.mark.parametrize("model", [None, "17100007"])
    def test_message_2010_one_byte_short_is_not_decoded(
        self,
        model: str | None,
    ) -> None:
        """Test a truncated 0x2010 body does not expose partial state."""
        self.header[-1] = MessageType.notify1
        body = bytearray(98)
        body[1:3] = bytes.fromhex("2010")
        body[-1] = 0x01

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model=model,
        )

        assert not hasattr(response, "idu_t1s1")
        assert not hasattr(response, "outdoor_temperature")
        assert not hasattr(response, "tank_actual_temperature")

    @pytest.mark.parametrize(
        ("command", "offset", "raw", "attribute", "expected"),
        [
            ("20b0", 33, "1234", "odu_comp_current", 0x1234),
            ("20b0", 35, "1234", "odu_voltage", 0x1234),
            ("20b0", 37, "1234", "exv_current", 0x1234),
            ("20b0", 39, "0c", "odu_model", 12),
            ("20b0", 59, "00", "defrost_state", False),
            ("20b0", 59, "01", "defrost_state", True),
            ("20b0", 59, "02", "defrost_state", None),
            ("20b0", 59, "ff", "defrost_state", None),
            ("20b0", 82, "00", "sv3_open", False),
            ("20b0", 82, "01", "sv3_open", True),
            ("20b0", 82, "02", "sv3_open", None),
            ("20b0", 82, "ff", "sv3_open", None),
            ("20b0", 90, "00", "ibh2_on", False),
            ("20b0", 90, "01", "ibh2_on", True),
            ("20b0", 90, "02", "ibh2_on", None),
            ("20b0", 90, "ff", "ibh2_on", None),
            ("20b0", 91, "00", "ibh1_on", False),
            ("20b0", 91, "01", "ibh1_on", True),
            ("20b0", 91, "02", "ibh1_on", None),
            ("20b0", 91, "ff", "ibh1_on", None),
            ("20b0", 92, "0123", "temp_t1", 29.1),
            ("20b0", 94, "0123", "temp_tw2", 29.1),
            ("20b0", 96, "0123", "temp_t2", 29.1),
            ("20b0", 98, "0123", "temp_t2b", 29.1),
            ("20b0", 100, "0123", "temp_t5", 29.1),
            ("20b0", 102, "0123", "temp_ta", 29.1),
            ("20b0", 104, "0123", "temp_tb_t1", 29.1),
            ("20b0", 106, "0123", "temp_tb_t2", 29.1),
            ("20b0", 109, "1234", "pressure_high", 46600),
            ("20b0", 113, "0123", "temp_th", 29.1),
            ("20b0", 119, "0123", "temp_tf", 29.1),
            ("20b0", 121, "015e", "idu_t1s1", 35.0),
            ("20b0", 125, "0123", "water_flower", 2.91),
            ("20b0", 129, "0123", "current_unit_capacity", 2.91),
            ("20b0", 139, "3c", "pump_i_pwm", 60),
            ("20b0", 139, "3c", "pwm_pump_out", 60),
            ("20b0", 140, "12345678", "total_energy_consumption", 0x12345678),
            ("2f10", 23, "1234", "odu_comp_current", 0x1234),
            ("2f10", 25, "1234", "odu_voltage", 0x1234),
            ("2f10", 27, "0123", "temp_t1", 29.1),
            ("2f10", 29, "0123", "temp_tw2", 29.1),
            ("2f10", 31, "0123", "temp_t2", 29.1),
            ("2f10", 33, "0123", "temp_t2b", 29.1),
            ("2f10", 35, "0123", "temp_t5", 29.1),
            ("2f10", 37, "0123", "temp_ta", 29.1),
            ("2f10", 39, "1234", "pressure_high", 46600),
            ("2f10", 43, "0123", "temp_th", 29.1),
            ("2f10", 46, "0123", "temp_tf", 29.1),
            ("2f10", 48, "015e", "idu_t1s1", 35.0),
            ("2f10", 52, "0123", "water_flower", 2.91),
            ("2f10", 54, "0123", "current_unit_capacity", 2.91),
            ("2f10", 60, "23456789", "total_energy_consumption", 0x23456789),
            ("2f10", 88, "3456789a", "comp_total_run_time", 0x3456789A),
            ("2f10", 92, "3c", "pump_i_pwm", 60),
            ("2f10", 92, "3c", "pwm_pump_out", 60),
            ("2f10", 118, "1234", "comp_run_time", 0x1234),
            ("2f10", 122, "0c", "odu_model", 12),
            ("2f10", 127, "1234", "exv_current", 0x1234),
            ("2f10", 137, "0123", "temp_tb_t1", 29.1),
            ("2f10", 141, "1234", "dc_bus_voltage", 0x1234),
            ("2f10", 143, "0258", "dc_current", 6.0),
            ("2f10", 145, "01", "sv1_open", True),
            ("2f10", 146, "01", "sv2_open", True),
            ("2f10", 147, "00", "sv3_open", False),
            ("2f10", 147, "01", "sv3_open", True),
            ("2f10", 147, "02", "sv3_open", None),
            ("2f10", 147, "ff", "sv3_open", None),
            ("2f10", 153, "00", "ibh1_on", False),
            ("2f10", 153, "01", "ibh1_on", True),
            ("2f10", 153, "02", "ibh1_on", None),
            ("2f10", 153, "ff", "ibh1_on", None),
            ("2f10", 154, "00", "ibh2_on", False),
            ("2f10", 154, "01", "ibh2_on", True),
            ("2f10", 154, "02", "ibh2_on", None),
            ("2f10", 154, "ff", "ibh2_on", None),
            ("2f10", 148, "01", "pump_i_running", True),
            ("2f10", 149, "01", "pump_o_running", True),
            ("2f10", 150, "01", "pump_d_running", True),
            ("2f10", 157, "456789ab", "fan_total_run_time", 0x456789AB),
            ("2f10", 161, "56789abc", "pump_i_total_run_time", 0x56789ABC),
            ("2f10", 165, "00000000", "ibh1_total_run_time", 0),
            ("2f10", 165, "12345678", "ibh1_total_run_time", 0x12345678),
            ("2f10", 165, "fffffffe", "ibh1_total_run_time", 0xFFFFFFFE),
            ("2f10", 165, "ffffffff", "ibh1_total_run_time", None),
            ("2f10", 169, "00000000", "ibh2_total_run_time", 0),
            ("2f10", 169, "12345678", "ibh2_total_run_time", 0x12345678),
            ("2f10", 169, "fffffffe", "ibh2_total_run_time", 0xFFFFFFFE),
            ("2f10", 169, "ffffffff", "ibh2_total_run_time", None),
        ],
    )
    @pytest.mark.parametrize("complete", [False, True], ids=["short", "complete"])
    def test_message_x00_optional_field_boundaries(
        self,
        command: str,
        offset: int,
        raw: str,
        attribute: str,
        expected: object,
        *,
        complete: bool,
    ) -> None:
        """Test each optional field requires its full bytes, not the frame tail."""
        self.header[-1] = MessageType.notify1
        value = bytes.fromhex(raw)
        body = bytearray(offset + len(value))
        body[1:3] = bytes.fromhex(command)
        body[offset:] = value
        if not complete:
            body = body[:-1]

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert response.temp_tw_out == 0.0
        if complete:
            assert getattr(response, attribute) == expected
        else:
            assert not hasattr(response, attribute)

    @pytest.mark.parametrize(("command", "offset"), [("20b0", 82), ("2f10", 147)])
    @pytest.mark.parametrize(
        ("model", "format_code", "message_type"),
        [
            ("17100007", 1, MessageType.notify1),
            ("17100007", 2, MessageType.notify1),
            ("17100003", 0, MessageType.notify1),
            ("17100007", 0, MessageType.set),
        ],
    )
    def test_message_x00_sv3_ignores_unverified_layouts(
        self,
        command: str,
        offset: int,
        model: str,
        format_code: int,
        message_type: MessageType,
    ) -> None:
        """Only sequential status telemetry for the verified model carries SV3."""
        self.header[-1] = message_type
        body = bytearray(offset + 1)
        body[1:3] = bytes.fromhex(command)
        body[7] = format_code
        body[offset] = 1
        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model=model,
        )
        assert not hasattr(response, "sv3_open")

    @pytest.mark.parametrize(
        ("command", "offset"),
        [("20b0", 91), ("2f10", 154)],
    )
    @pytest.mark.parametrize(
        ("model", "format_code", "message_type"),
        [
            ("17100007", 1, MessageType.notify1),
            ("17100007", 2, MessageType.notify1),
            ("17100003", 0, MessageType.notify1),
            ("17100007", 0, MessageType.set),
        ],
    )
    def test_message_x00_ibh_ignores_unverified_layouts(
        self,
        command: str,
        offset: int,
        model: str,
        format_code: int,
        message_type: MessageType,
    ) -> None:
        """Only verified sequential status frames may report IBH outputs."""
        self.header[-1] = message_type
        body = bytearray(offset + 1)
        body[1:3] = bytes.fromhex(command)
        body[7] = format_code
        body[offset - 1 : offset + 1] = bytes([1, 1])
        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model=model,
        )
        assert not hasattr(response, "ibh1_on")
        assert not hasattr(response, "ibh2_on")

    @pytest.mark.parametrize(
        ("command", "offset"),
        [("20b0", 121), ("2f10", 48)],
    )
    @pytest.mark.parametrize("raw", ["7fff", "ffff"])
    def test_message_x00_invalid_idu_t1s1_is_not_decoded(
        self,
        command: str,
        offset: int,
        raw: str,
    ) -> None:
        """Test the invalid setpoint sentinel does not overwrite the 2010 echo."""
        self.header[-1] = MessageType.notify1
        body = bytearray(offset + 2)
        body[1:3] = bytes.fromhex(command)
        body[offset:] = bytes.fromhex(raw)

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert response.temp_tw_out == 0.0
        assert not hasattr(response, "idu_t1s1")

    @pytest.mark.parametrize(
        ("command", "offset", "attribute"),
        [
            ("20b0", 94, "temp_tw2"),
            ("20b0", 102, "temp_ta"),
            ("20b0", 104, "temp_tb_t1"),
            ("20b0", 106, "temp_tb_t2"),
            ("2f10", 29, "temp_tw2"),
            ("2f10", 37, "temp_ta"),
            ("2f10", 137, "temp_tb_t1"),
        ],
    )
    @pytest.mark.parametrize("raw", ["7fff", "ffff"])
    def test_message_x00_invalid_zone_sensor_is_unavailable(
        self,
        command: str,
        offset: int,
        attribute: str,
        raw: str,
    ) -> None:
        """Test both Lua sensor sentinels are published as unavailable."""
        self.header[-1] = MessageType.notify1
        body = bytearray(offset + 2)
        body[1:3] = bytes.fromhex(command)
        body[offset:] = bytes.fromhex(raw)

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert getattr(response, attribute) is None

    @pytest.mark.parametrize(
        ("command", "offset", "attribute"),
        [
            ("20b0", 104, "temp_tb_t1"),
            ("20b0", 106, "temp_tb_t2"),
            ("2f10", 137, "temp_tb_t1"),
        ],
    )
    @pytest.mark.parametrize(("raw", "expected"), [("0000", 0.0), ("fff6", -1.0)])
    def test_message_x00_buffer_temperatures_preserve_valid_values(
        self,
        command: str,
        offset: int,
        attribute: str,
        raw: str,
        expected: float,
    ) -> None:
        """Test installed buffer probes preserve valid zero and negative readings."""
        self.header[-1] = MessageType.notify1
        body = bytearray(offset + 2)
        body[1:3] = bytes.fromhex(command)
        body[offset:] = bytes.fromhex(raw)

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert getattr(response, attribute) == expected

    def test_message_x00_negative_th_uses_twos_complement(self) -> None:
        """Test the Lua Temp conversion decodes the reported FFFB TH as -0.5 C."""
        self.header[-1] = MessageType.notify1
        body = bytearray(115)
        body[1:3] = bytes.fromhex("20b0")
        body[113:] = bytes.fromhex("fffb")

        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert response.temp_th == -0.5

    @pytest.mark.parametrize("body_hex", ["00", "0020", "002f"])
    def test_message_x00_incomplete_command_is_not_decoded(
        self,
        body_hex: str,
    ) -> None:
        """Test missing inner-command bytes do not accidentally match a decoder."""
        self.header[-1] = MessageType.notify1
        response = MessageC3Response(
            bytes(self.header + bytes.fromhex(body_hex) + bytes([0x00])),
            model="17100007",
        )

        assert not hasattr(response, "temp_t3")
        assert not hasattr(response, "dhw_target_temp")

    @pytest.mark.parametrize("command", ["20b1", "2f11", "ffff"])
    def test_message_x00_unknown_command_is_not_decoded(self, command: str) -> None:
        """Test unverified push layouts cannot update mapped telemetry."""
        self.header[-1] = MessageType.notify1
        body = bytearray(165)
        body[1:3] = bytes.fromhex(command)
        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert not hasattr(response, "temp_t3")
        assert not hasattr(response, "comp_run_freq")
        assert not hasattr(response, "total_energy_consumption")

    @pytest.mark.parametrize("command", ["20b0", "2f10"])
    @pytest.mark.parametrize("message_type", [MessageType.set])
    def test_message_x00_wrong_message_type_is_not_decoded(
        self,
        command: str,
        message_type: MessageType,
    ) -> None:
        """Test set replies cannot be mistaken for operating telemetry."""
        self.header[-1] = message_type
        body = bytearray(165)
        body[1:3] = bytes.fromhex(command)
        response = MessageC3Response(
            bytes(self.header + body + bytes([0x00])),
            model="17100007",
        )

        assert not hasattr(response, "temp_t3")
        assert not hasattr(response, "dhw_target_temp")

    def test_message_generic_response(self) -> None:
        """Test message generic response."""
        body = bytearray(
            [
                ListTypes.X01,
                0x01
                | 0x04
                | 0x08
                | 0x20
                | 0x80,  # BYTE 1: zone1_power+dhw_power+zone1_curve+tbh+remote_onoff
                0x30
                | 0x01
                | 0x04
                | 0x40,  # BYTE 2: temp_type + heat + dhw + room_thermal_support
                0x2 | 0x8 | 0x1 | 0x4,  # BYTE 3: silent+eco+time_set+holiday
                0x3,  # BYTE 4: Mode HEAT
                0x2,  # BYTE 5: Mode Auto COOL
                21,  # BYTE 6: Zone1 Target Temp
                22,  # BYTE 7: Zone2 Target Temp
                42,  # BYTE 8: DHW Target Temp
                45,  # BYTE 9: Room Target Temp * 2
                30,  # BYTE 10: zone1_heating_temp_max
                20,  # BYTE 11: zone1_heating_temp_min
                25,  # BYTE 12: zone1_cooling_temp_max
                16,  # BYTE 13: zone1_cooling_temp_min
                35,  # BYTE 14: zone2_heating_temp_max
                20,  # BYTE 15: zone2_heating_temp_min
                30,  # BYTE 16: zone2_cooling_temp_max
                18,  # BYTE 17: zone2_cooling_temp_min
                61,  # BYTE 18: room_temp_max / 2
                32,  # BYTE 19: room_temp_min / 2
                50,  # BYTE 20: dhw_temp_max
                34,  # BYTE 21: dhw_temp_min
                44,  # BYTE 22: tank_actual_temperature
                0x0,  # BYTE 23; error_code
                0x80 | 0x20 | 0x40,  # BYTE 24: tbh_control+sys/hmi_energy_ana_en
                0x0,  # CRC
            ],
        )

        for message_type in (
            MessageType.set,
            MessageType.query,
            MessageType.notify1,
            MessageType.notify2,
        ):
            self.header[-1] = message_type
            response = MessageC3Response(bytes(self.header + body))

            assert response.body_type == ListTypes.X01
            assert hasattr(response, "zone1_power")
            assert response.zone1_power is True
            assert hasattr(response, "zone2_power")
            assert response.zone2_power is False
            assert hasattr(response, "dhw_power")
            assert response.dhw_power is True
            assert hasattr(response, "zone1_curve")
            assert response.zone1_curve is True
            assert hasattr(response, "zone2_curve")
            assert response.zone2_curve is False
            assert hasattr(response, "tbh")
            assert response.tbh is True
            assert hasattr(response, "fast_dhw")
            assert response.fast_dhw is False
            assert hasattr(response, "zone_temp_type")
            assert response.zone_temp_type == [True, True]
            assert hasattr(response, "silent_mode")
            assert response.silent_mode is True
            assert hasattr(response, "eco_mode")
            assert response.eco_mode is True
            assert hasattr(response, "mode")
            assert response.mode == C3DeviceMode.HEAT
            assert hasattr(response, "mode_auto")
            assert response.mode_auto == C3DeviceMode.COOL
            assert hasattr(response, "zone_target_temp")
            assert response.zone_target_temp == [21.0, 22.0]
            assert hasattr(response, "dhw_target_temp")
            assert response.dhw_target_temp == 42.0
            assert hasattr(response, "room_target_temp")
            assert response.room_target_temp == 22.5
            assert hasattr(response, "zone_heating_temp_max")
            assert response.zone_heating_temp_max == [30.0, 35.0]
            assert hasattr(response, "zone_heating_temp_min")
            assert response.zone_heating_temp_min == [20.0, 20.0]
            assert hasattr(response, "zone_cooling_temp_max")
            assert response.zone_cooling_temp_max == [25.0, 30.0]
            assert hasattr(response, "zone_cooling_temp_min")
            assert response.zone_cooling_temp_min == [16.0, 18.0]
            assert hasattr(response, "room_temp_max")
            assert response.room_temp_max == 30.5
            assert hasattr(response, "room_temp_min")
            assert response.room_temp_min == 16.0
            assert hasattr(response, "dhw_temp_max")
            assert response.dhw_temp_max == 50
            assert hasattr(response, "dhw_temp_min")
            assert response.dhw_temp_min == 34
            assert hasattr(response, "tank_actual_temperature")
            assert response.tank_actual_temperature == 44
            assert hasattr(response, "error_code")
            assert response.error_code == 0x0
            assert hasattr(response, "remote_onoff")
            assert response.remote_onoff is True
            assert hasattr(response, "heat")
            assert response.heat is True
            assert hasattr(response, "cool")
            assert response.cool is False
            assert hasattr(response, "dhw")
            assert response.dhw is True
            assert hasattr(response, "double_zone")
            assert response.double_zone is False
            assert hasattr(response, "room_thermal_support")
            assert response.room_thermal_support is True
            assert hasattr(response, "room_thermal_state")
            assert response.room_thermal_state is False
            assert hasattr(response, "time_set")
            assert response.time_set is True
            assert hasattr(response, "holiday_on")
            assert response.holiday_on is True
            assert hasattr(response, "tbh_control")
            assert response.tbh_control is True
            assert hasattr(response, "sys_energy_ana_en")
            assert response.sys_energy_ana_en is True
            assert hasattr(response, "hmi_energy_ana_set_en")
            assert response.hmi_energy_ana_set_en is True

    def test_message_unit_para_response(self) -> None:
        """Test message unit-parameter response."""
        header = bytearray(self.header)
        header[-1] = 0x02
        body = bytearray(90)
        body[0] = ListTypes.X10
        body[1] = 7
        body[2] = 3
        body[3] = 4  # fan_speed / 10
        body[4] = 2  # not fan_speed, must not leak into it
        body[6] = 11
        body[7] = 12
        body[8] = 13
        body[9] = 14
        body[10] = 15
        body[11] = 16
        body[12] = 17
        body[13] = 18
        body[17] = 1
        body[18] = 2
        body[19] = 3
        body[20] = 4
        body[21] = 5
        body[33] = 19
        body[34] = 20
        body[35] = 21
        body[36] = 22
        body[37] = 23
        body[38] = 24
        body[39] = 25
        body[40] = 26
        body[41] = 27
        body[42] = 28
        body[43] = 29
        body[44] = 30
        body[45] = 31
        body[46] = 32
        body[47] = 33
        body[48] = 34
        body[49] = 35
        body[51] = 36
        body[52] = 37
        body[53] = 38
        body[54] = 39
        body[55] = 40
        body[56] = 41
        body[57] = 42
        body[59] = 43
        body[60] = 44
        body[61] = 45
        body[63] = 46
        body[66] = 0
        body[67] = 1
        body[68] = 2
        body[69] = 3
        body[70] = 4
        body[71] = 5
        body[72] = 6
        body[73] = 7
        body[74] = 8
        body[75] = 9
        body[76] = 10
        body[77] = 11
        body[78] = 12
        body[79] = 13
        body[80] = 14
        body[81] = 15
        body[82] = 16
        body[83] = 17

        response = MessageC3Response(bytes(header + body + bytearray([0x00])))

        assert response.body_type == ListTypes.X10
        assert response.__dict__["comp_run_freq"] == 7
        assert response.__dict__["unit_mode_run"] == 3
        assert response.__dict__["fan_speed"] == 40

    def test_message_unhandled_body_type_falls_through(self) -> None:
        """Test response dispatch when body type is not handled."""
        header = bytearray(self.header)
        header[-1] = 0x02
        body = bytearray([0x08, 0x00, 0x00])
        response = MessageC3Response(bytes(header + body))
        assert response.body_type == 0x08

    def test_message_notify1_x04_response(self) -> None:
        """Test message notify1 x04 response."""
        self.header[-1] = MessageType.notify1
        body = bytearray(
            [
                ListTypes.X04,
                0x01 | 0x02 | 0x04,  # BYTE 1: status_dhw+status_heating+status_cool
                0x32,  # BYTE 2: total_energy_consumption
                0x1A,  # BYTE 3: total_energy_consumption
                0xB3,  # BYTE 4: total_energy_consumption
                0xC2,  # BYTE 5: total_energy_consumption
                21,  # BYTE 6: total_produced_energy
                22,  # BYTE 7: total_produced_energy
                42,  # BYTE 8: total_produced_energy
                45,  # BYTE 9: total_produced_energy
                30,  # BYTE 10: outdoor_temperature is  t4
                40,  # BYTE 12: zone1_temp_set
                50,  # BYTE 13: zone2_temp_set
                45,  # BYTE 14: t5s
                55,  # BYTE 15: tas
                0x0,  # CRC
            ],
        )
        response = MessageC3Response(bytes(self.header + body))
        assert response.body_type == ListTypes.X04
        assert hasattr(response, "status_tbh")
        assert response.status_tbh is False
        assert hasattr(response, "status_dhw")
        assert response.status_dhw is True
        assert hasattr(response, "status_ibh")
        assert response.status_ibh is False
        assert hasattr(response, "status_heating")
        assert response.status_heating is True
        assert hasattr(response, "status_cool")
        assert response.status_cool is True
        assert hasattr(response, "total_energy_consumption")
        assert response.total_energy_consumption == 840610754
        assert hasattr(response, "total_produced_energy")
        assert response.total_produced_energy == 353774125
        assert hasattr(response, "outdoor_temperature")
        assert response.outdoor_temperature == 30
        assert hasattr(response, "zone1_temp_set")
        assert response.zone1_temp_set == 40
        assert hasattr(response, "zone2_temp_set")
        assert response.zone2_temp_set == 50
        assert hasattr(response, "t5s")
        assert response.t5s == 45
        assert hasattr(response, "tas")
        assert response.tas == 55

        body[10] = 253
        response = MessageC3Response(bytes(self.header + body))
        assert hasattr(response, "outdoor_temperature")
        assert response.outdoor_temperature == -3

    def test_message_silence_response(self) -> None:
        """Test message silence response."""
        self.header[-1] = MessageType.query
        body = bytearray(
            [
                ListTypes.X05,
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
        response = MessageC3Response(bytes(self.header + body))
        assert hasattr(response, "silent_mode")
        assert response.silent_mode is False
        assert hasattr(response, "silent_level")
        assert response.silent_level == "off"

        body[1] = 0x1
        response = MessageC3Response(bytes(self.header + body))
        assert hasattr(response, "silent_mode")
        assert response.silent_mode is True
        assert hasattr(response, "silent_level")
        assert response.silent_level == "silent"

        body[1] = 0x8
        response = MessageC3Response(bytes(self.header + body))
        assert hasattr(response, "silent_mode")
        assert response.silent_mode is False
        assert hasattr(response, "silent_level")
        assert response.silent_level == "off"

        body[1] = 0x9
        response = MessageC3Response(bytes(self.header + body))
        assert hasattr(response, "silent_mode")
        assert response.silent_mode is True
        assert hasattr(response, "silent_level")
        assert response.silent_level == "super_silent"

    def test_message_eco_response(self) -> None:
        """Test message ECO response."""
        self.header[-1] = MessageType.query
        body = bytearray([ListTypes.X07, 0x03, 0x00])
        response = MessageC3Response(bytes(self.header + body))
        assert response.body_type == ListTypes.X07
        assert hasattr(response, "eco_function_state")
        assert response.eco_function_state is True
        assert hasattr(response, "eco_timer_state")
        assert response.eco_timer_state is True

        body[1] = 0x0
        response = MessageC3Response(bytes(self.header + body))
        assert hasattr(response, "eco_function_state")
        assert response.eco_function_state is False
        assert hasattr(response, "eco_timer_state")
        assert response.eco_timer_state is False

    def test_message_eco_short_set_ack(self) -> None:
        """A set ACK without a state byte must not raise or report ECO state.

        171H120F acknowledges the ECO set with a body holding only the body
        type 0x07 (issue #365).
        """
        self.header[-1] = MessageType.set
        # Frame from the issue log: aa0bc3000000000000020729 (body 07, checksum 29).
        body = bytearray([ListTypes.X07, 0x29])
        response = MessageC3Response(bytes(self.header + body))
        assert response.body_type == ListTypes.X07
        assert not hasattr(response, "eco_function_state")
        assert not hasattr(response, "eco_timer_state")

    def test_message_eco_reply_tagged_as_x05(self) -> None:
        """A short query 0x05 reply is an ECO frame some firmware mistags.

        171H120F answers the 0x07 ECO query with a 6-byte body tagged as body
        type 0x05. It must decode as ECO, never as silence, otherwise
        silent_mode/silent_level flip on every poll (issue #300).
        """
        self.header[-1] = MessageType.query
        # 6-byte body (ECO frame from the issue log: state on, timer off,
        # window 08:00-19:00), i.e. no optional eco_curve_type byte.
        body = bytearray(
            [
                ListTypes.X05,  # BYTE 0: body type (mistagged by firmware)
                0x01,  # BYTE 1: eco_function_state on, eco_timer_state off
                0x08,  # BYTE 2: eco_timer_starthour
                0x00,  # BYTE 3: eco_timer_startmin
                0x13,  # BYTE 4: eco_timer_endhour
                0x00,  # BYTE 5: eco_timer_endmin
                0x00,  # CRC
            ],
        )
        response = MessageC3Response(bytes(self.header + body))
        assert response.body_type == ListTypes.X05
        assert hasattr(response, "eco_function_state")
        assert response.eco_function_state is True
        assert hasattr(response, "eco_timer_state")
        assert response.eco_timer_state is False
        # The silence attributes must not be touched by the ECO frame.
        assert not hasattr(response, "silent_mode")
        assert not hasattr(response, "silent_level")

        # 7-byte variant: same frame plus the optional eco_curve_type byte,
        # with both ECO flags set. Still shorter than a silence reply.
        body = bytearray(
            [
                ListTypes.X05,
                0x03,  # eco_function_state and eco_timer_state both on
                0x08,
                0x00,
                0x13,
                0x00,
                0x03,  # BYTE 6: eco_curve_type
                0x00,  # CRC
            ],
        )
        response = MessageC3Response(bytes(self.header + body))
        assert hasattr(response, "eco_function_state")
        assert response.eco_function_state is True
        assert hasattr(response, "eco_timer_state")
        assert response.eco_timer_state is True
        assert not hasattr(response, "silent_mode")

    def test_message_disinfect_response(self) -> None:
        """Test message disinfect response."""
        self.header[-1] = MessageType.query
        body = bytearray(
            [
                ListTypes.X09,
                0x03,  # BYTE 1: disinfect + disinfect_run
                5,  # BYTE 2: disinfect_set_weekday
                10,  # BYTE 3: disinfect_start_hour
                30,  # BYTE 4: disinfect_start_minutes
                0x00,  # CRC
            ],
        )
        response = MessageC3Response(bytes(self.header + body))
        assert response.body_type == ListTypes.X09
        assert hasattr(response, "disinfect")
        assert response.disinfect is True
        assert hasattr(response, "disinfect_run")
        assert response.disinfect_run is True
        assert hasattr(response, "disinfect_set_weekday")
        assert response.disinfect_set_weekday == 5
        assert hasattr(response, "disinfect_start_hour")
        assert response.disinfect_start_hour == 10
        assert hasattr(response, "disinfect_start_minutes")
        assert response.disinfect_start_minutes == 30

    def test_message_unitpara_response(self) -> None:
        """Test message unit parameters response."""
        self.header[-1] = MessageType.query
        body = bytearray(88)  # body type + 86 data bytes + CRC
        body[0] = ListTypes.X10
        body[1] = 50  # comp_run_freq
        body[2] = 2  # unit_mode_run
        body[3] = 8  # fan_speed / 10
        body[4] = 2  # not fan_speed, must not leak into it
        body[5] = 9  # fg_capacity_need
        body[6] = 3  # tempset, disabled in the lua; must not leak into it
        body[8] = 30  # temp_t4
        body[10] = 40  # temp_tw_in
        body[11] = 35  # temp_tw_out
        body[12] = 60  # temp_tsolar
        body[13] = 7  # hydbox_subtype
        body[18] = 1  # odu_voltage high byte
        body[19] = 44  # odu_voltage low byte
        body[22] = 5  # odu_model
        body[35] = 65  # temp_tw2
        body[38] = 66  # temp_t5
        body[39] = 67  # temp_ta
        body[40] = 68  # temp_tb_t1
        body[41] = 69  # temp_tb_t2
        body[42] = 200  # hydrobox_capacity
        body[43] = 2  # pressure_high high byte
        body[45] = 3  # pressure_low high byte
        body[46] = 232  # pressure_low low byte
        body[48] = 8  # machine_type
        body[50] = 6  # dc_current
        body[51] = 37  # dc_bus_voltage raw byte (x10 -> 370 V)
        body[53] = 45  # idu_t1s1
        body[54] = 46  # idu_t1s2
        body[55] = 1  # water_flower high byte
        body[56] = 44  # water_flower low byte
        body[58] = 9  # current_unit_capacity high byte
        body[59] = 250  # current_unit_capacity low byte
        body[62] = 2  # water_pressure high byte
        body[63] = 44  # water_pressure low byte
        body[64] = 55  # room_rel_hum
        body[70] = 10  # total_electricity0 low byte
        body[83] = 1  # instant_power0 high byte
        body[84] = 244  # instant_power0 low byte
        body[85] = 0  # instant_renew_power0 high byte
        body[86] = 180  # instant_renew_power0 low byte
        response = MessageC3Response(bytes(self.header + body))
        assert response.body_type == ListTypes.X10
        assert hasattr(response, "comp_run_freq")
        assert response.comp_run_freq == 50
        assert hasattr(response, "unit_mode_run")
        assert response.unit_mode_run == 2
        assert hasattr(response, "fan_speed")
        assert response.fan_speed == 80
        assert hasattr(response, "fg_capacity_need")
        assert response.fg_capacity_need == 9
        assert hasattr(response, "temp_t4")
        assert response.temp_t4 == 30
        assert hasattr(response, "temp_tw_in")
        assert response.temp_tw_in == 40
        assert hasattr(response, "temp_tw_out")
        assert response.temp_tw_out == 35
        assert hasattr(response, "odu_voltage")
        assert response.odu_voltage == 300
        assert hasattr(response, "odu_model")
        assert response.odu_model == 5
        assert hasattr(response, "pressure_high")
        assert response.pressure_high == 512
        assert hasattr(response, "total_electricity0")
        assert response.total_electricity0 == 10
        assert hasattr(response, "instant_power0")
        assert response.instant_power0 == 5000  # raw 500 x 10 W
        assert hasattr(response, "compressor_on")
        assert response.compressor_on is True
        assert hasattr(response, "dc_bus_voltage")
        assert response.dc_bus_voltage == 370
        assert hasattr(response, "temp_tsolar")
        assert response.temp_tsolar == 60
        assert hasattr(response, "hydbox_subtype")
        assert response.hydbox_subtype == 7
        assert hasattr(response, "temp_tw2")
        assert response.temp_tw2 == 65
        assert hasattr(response, "temp_t5")
        assert response.temp_t5 == 66
        assert hasattr(response, "temp_ta")
        assert response.temp_ta == 67
        assert hasattr(response, "temp_tb_t1")
        assert response.temp_tb_t1 == 68
        assert hasattr(response, "temp_tb_t2")
        assert response.temp_tb_t2 == 69
        assert hasattr(response, "hydrobox_capacity")
        assert response.hydrobox_capacity == 200
        assert hasattr(response, "pressure_low")
        assert response.pressure_low == 1000
        assert hasattr(response, "machine_type")
        assert response.machine_type == 8
        assert hasattr(response, "dc_current")
        assert response.dc_current == 6
        assert hasattr(response, "idu_t1s1")
        assert response.idu_t1s1 == 45
        assert hasattr(response, "idu_t1s2")
        assert response.idu_t1s2 == 46
        assert hasattr(response, "water_flower")
        assert response.water_flower == 300
        assert hasattr(response, "current_unit_capacity")
        assert response.current_unit_capacity == 2554
        assert hasattr(response, "water_pressure")
        assert response.water_pressure == 556
        assert hasattr(response, "room_rel_hum")
        assert response.room_rel_hum == 55
        assert hasattr(response, "instant_renew_power0")
        assert response.instant_renew_power0 == 180


class TestC3UnitParaFanSpeed:
    """Regression tests for the X10 (UNITPARA) outdoor fan speed offset.

    The frames below are taken from LAN captures of a Hyundai HYHC-V30W/D2RN8
    monobloc heat pump (OEM-equivalent Midea MHC-V30W/D2RN8, device type 0xC3,
    protocol version 3, Wi-Fi module 171H120F). Only the first four X10 data
    bytes are pinned, because those are the ones the capture confirms:

    * data[0] - compressor running frequency in Hz
    * data[1] - unit running mode (2 = cooling)
    * data[2] - outdoor fan speed in RPM / 10
    * data[3] - a different, near-constant quantity that the pre-fix parser
      mistakenly reported as the fan speed

    The remaining data bytes are left at zero; this test intentionally asserts
    only on the fields the captures verify.
    """

    HEADER = bytearray(
        [
            0xAA,
            0x00,
            0xC3,
            0x00,
            0x00,
            0x00,
            0x00,
            0x00,
            0x03,  # protocol version 3
            MessageType.query,
        ],
    )

    @staticmethod
    def _build_response(data_head: bytes) -> MessageC3Response:
        """Build an X10 query response whose payload starts with data_head."""
        body = bytearray(88)  # body type + 86 data bytes + CRC
        body[0] = ListTypes.X10
        body[1 : 1 + len(data_head)] = data_head
        return MessageC3Response(
            bytes(TestC3UnitParaFanSpeed.HEADER + body),
        )

    @pytest.mark.parametrize(
        ("data_head", "comp_run_freq", "fan_speed"),
        [
            # Cooling at 57 Hz, fan command 0x40 -> 640 RPM (Super Silent).
            (b"\x39\x02\x40\x02", 57, 640),
            # Cooling at 35 Hz, fan command 0x3f -> 630 RPM (Super Silent).
            (b"\x23\x02\x3f\x02", 35, 630),
            # Compressor thermo-off: the outdoor fan keeps running for a short
            # post-run at 0x4a -> 740 RPM while the compressor is already at 0.
            (b"\x00\x02\x4a\x02", 0, 740),
            # Post-run finished: fan command 0 and the fans physically stopped.
            (b"\x00\x02\x00\x02", 0, 0),
        ],
        ids=["cooling_57hz", "cooling_35hz", "thermo_off_fan_post_run", "fan_stopped"],
    )
    def test_fan_speed_is_read_after_unit_mode_run(
        self,
        data_head: bytes,
        comp_run_freq: int,
        fan_speed: int,
    ) -> None:
        """Test fan speed comes from the byte right after the running mode."""
        response = self._build_response(data_head)

        assert response.body_type == ListTypes.X10
        assert hasattr(response, "comp_run_freq")
        assert hasattr(response, "unit_mode_run")
        assert hasattr(response, "fan_speed")
        assert response.comp_run_freq == comp_run_freq
        assert response.unit_mode_run == C3DeviceMode.COOL
        assert response.unit_mode_run == 2
        assert response.fan_speed == fan_speed

    def test_fan_speed_is_independent_of_compressor_state(self) -> None:
        """Test a stopped compressor does not force the fan speed to zero."""
        running = self._build_response(b"\x39\x02\x40\x02")
        post_run = self._build_response(b"\x00\x02\x4a\x02")
        stopped = self._build_response(b"\x00\x02\x00\x02")
        assert hasattr(running, "comp_run_freq")
        assert hasattr(post_run, "comp_run_freq")
        assert hasattr(post_run, "fan_speed")
        assert hasattr(stopped, "comp_run_freq")
        assert hasattr(stopped, "fan_speed")

        assert running.comp_run_freq > 0
        assert post_run.comp_run_freq == 0
        assert post_run.fan_speed > 0
        assert stopped.comp_run_freq == 0
        assert stopped.fan_speed == 0


class TestC3Energy32BitCounters:
    """The 32 bit energy counters against the official C3 lua protocol.

    Reference: `T_0000_C3_171H120F_2023062601.lua`. Every one of these counters
    is built as `_bodyBytes[n] * 16777216 + _bodyBytes[n+1] * 65536 +
    _bodyBytes[n+2] * 256 + _bodyBytes[n+3]`, so the most significant byte is
    shifted by 24, not 32. The bug only shows once a counter passes 2 ** 24,
    which is why the existing fixtures never caught it.
    """

    HEADER = bytearray([0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, 0x00])

    def _response(self, msg_type: int, values: dict[int, int]) -> MessageC3Response:
        """Build a C3 response with the given body bytes set."""
        header = bytearray(self.HEADER)
        header[-1] = msg_type
        body = bytearray(96)
        body[0] = ListTypes.X04 if msg_type == MessageType.notify1 else ListTypes.X10
        for index, value in values.items():
            body[index] = value
        return MessageC3Response(bytes(header + body))

    def test_notify_energy_counters_are_32_bit(self) -> None:
        """Test the notify1 0x04 totals use a 24 bit shift on the top byte."""
        response = self._response(
            MessageType.notify1,
            {2: 0x01, 3: 0x02, 4: 0x03, 5: 0x04, 6: 0x0A, 7: 0x0B, 8: 0x0C, 9: 0x0D},
        )
        assert hasattr(response, "total_energy_consumption")
        assert hasattr(response, "total_produced_energy")
        assert response.total_energy_consumption == 0x01020304
        assert response.total_produced_energy == 0x0A0B0C0D

    def test_unit_para_energy_counters_are_32_bit(self) -> None:
        """Test the X10 totals use a 24 bit shift on the top byte."""
        response = self._response(
            MessageType.query,
            {
                67: 0x01,
                68: 0x02,
                69: 0x03,
                70: 0x04,
                71: 0x05,
                72: 0x06,
                73: 0x07,
                74: 0x08,
                75: 0x09,
                76: 0x0A,
                77: 0x0B,
                78: 0x0C,
                79: 0x0D,
                80: 0x0E,
                81: 0x0F,
                82: 0x10,
            },
        )
        assert hasattr(response, "total_electricity0")
        assert hasattr(response, "total_thermal0")
        assert hasattr(response, "heat_elec_total_consum0")
        assert hasattr(response, "heat_elec_total_capacity0")
        assert response.total_electricity0 == 0x01020304
        assert response.total_thermal0 == 0x05060708
        assert response.heat_elec_total_consum0 == 0x090A0B0C
        assert response.heat_elec_total_capacity0 == 0x0D0E0F10


class TestC3UnitParaNotify:
    """The MSG_TYPE_UP_UNITPARA notify body (message type 0x04, body 0x05).

    The frame below is a real capture from a Hyundai HYHC-V30W/D2RN8
    (OEM-equivalent Midea MHC-V30W/D2RN8, protocol 3, module 171H120F). The
    unit pushes this message unsolicited between polls; 41 of them appeared
    alongside 782 X10 query responses in the same session.

    Every value asserted here was cross-checked against the X10 query response
    captured immediately before it, and agreed to within sampling drift.
    """

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.notify1],
    )

    BODY = bytes.fromhex(
        "05213f24264d0d0b0400e10b1909081919041000640b2237ffff0000000000000000"
        "002fa000000000000000000000000001010000000000000b94630200000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000"
        "00000000000000000000000000000000000000000000000000000000000000000000"
        "00",
    )

    def test_notify_unit_para_is_parsed(self) -> None:
        """Test the notify body decodes into the shared runtime attributes."""
        response = MessageC3Response(bytes(self.HEADER + self.BODY + bytes([0x00])))

        assert response.body_type == ListTypes.X05
        assert hasattr(response, "unit_mode_run")
        assert hasattr(response, "comp_run_freq")
        assert hasattr(response, "fan_speed")
        assert hasattr(response, "temp_t3")
        assert hasattr(response, "temp_t4")
        assert hasattr(response, "temp_tp")
        assert hasattr(response, "temp_tw_in")
        assert hasattr(response, "temp_tw_out")
        assert hasattr(response, "odu_comp_current")
        assert hasattr(response, "odu_voltage")
        assert hasattr(response, "temp_t1")
        assert hasattr(response, "temp_t2")
        assert hasattr(response, "temp_t2b")
        assert hasattr(response, "pressure_high")
        assert hasattr(response, "pressure_low")
        assert hasattr(response, "odu_target_fre")
        assert hasattr(response, "temp_tf")
        assert hasattr(response, "total_electricity0")
        assert hasattr(response, "pump_i_pwm")
        assert hasattr(response, "pwm_pump_out")
        assert hasattr(response, "compressor_on")
        assert response.compressor_on is True
        assert response.comp_run_freq == 33
        assert response.fan_speed == 630
        assert response.unit_mode_run == C3DeviceMode.COOL
        assert response.temp_t3 == 36
        assert response.temp_t4 == 38
        assert response.temp_tp == 77
        assert response.temp_tw_in == 13
        assert response.temp_tw_out == 11
        assert response.odu_comp_current == 4
        assert response.odu_voltage == 225
        assert response.temp_t1 == 11
        assert response.temp_t2 == 9
        assert response.temp_t2b == 8
        assert response.pressure_high == 1040
        assert response.pressure_low == 100
        assert response.odu_target_fre == 34
        assert response.temp_tf == 55
        assert response.total_electricity0 == 12192
        assert response.pump_i_pwm == 99
        assert response.pwm_pump_out == 99

    def test_comp_total_run_time_from_captured_frame(self) -> None:
        """Test the compressor hour counter decodes from the real capture."""
        response = MessageC3Response(bytes(self.HEADER + self.BODY + bytes([0x00])))

        assert hasattr(response, "comp_total_run_time")
        assert response.comp_total_run_time == 2964

    def test_notify_flow_and_capacity_keep_raw_u16_values(self) -> None:
        """Test legacy notify fields retain both bytes without X00 scaling."""
        body = bytearray(self.BODY)
        body[26:28] = bytes.fromhex("012c")
        body[28:30] = bytes.fromhex("022c")
        response = MessageC3Response(bytes(self.HEADER + body + bytes([0x00])))

        assert response.water_flower == 300
        assert response.current_unit_capacity == 556

    def test_comp_total_run_time_is_16_bit_big_endian(self) -> None:
        """Test the counter is lua _bodyBytes[57..58], not a single byte."""
        body = bytearray(self.BODY)
        body[57] = 0x12
        body[58] = 0x34
        response = MessageC3Response(bytes(self.HEADER + bytes(body) + bytes([0x00])))

        assert response.comp_total_run_time == 0x1234

    def test_comp_total_run_time_does_not_shift_unit_mode_run(self) -> None:
        """Test the added counter leaves the neighbouring mode byte alone."""
        body = bytearray(self.BODY)
        body[57] = 0xFF
        body[58] = 0xFF
        response = MessageC3Response(bytes(self.HEADER + bytes(body) + bytes([0x00])))

        assert response.comp_total_run_time == 0xFFFF
        assert response.unit_mode_run == C3DeviceMode.COOL

    def test_query_x05_is_still_the_silence_body(self) -> None:
        """Test a query 0x05 still parses as silence, not as unit parameters."""
        header = bytearray(self.HEADER)
        header[-1] = MessageType.query
        body = bytearray.fromhex("050b170016320e001100")
        response = MessageC3Response(bytes(header + body + bytes([0x00])))

        assert response.body_type == ListTypes.X05
        assert hasattr(response, "silent_mode")
        assert response.silent_mode is True
        assert not hasattr(response, "comp_run_freq")


class TestC3CompressorOnDerivation:
    """Test compressor_on derivation.

    `compressor_on` is derived from `comp_run_freq > 0` in both C3 bodies
    that carry compressor frequency: the X10 query response and the
    MSG_TYPE_UP_UNITPARA notify.
    """

    QUERY_HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )
    NOTIFY_HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.notify1],
    )

    def test_compressor_on_false_when_freq_is_zero(self) -> None:
        """Test compressor_on is False while comp_run_freq is zero."""
        body = bytearray(88)
        body[0] = ListTypes.X10
        response = MessageC3Response(bytes(self.QUERY_HEADER + body))
        assert hasattr(response, "compressor_on")
        assert response.compressor_on is False

    def test_compressor_on_true_when_freq_is_nonzero(self) -> None:
        """Test compressor_on is True as soon as comp_run_freq is nonzero."""
        body = bytearray(88)
        body[0] = ListTypes.X10
        body[1] = 1  # comp_run_freq
        response = MessageC3Response(bytes(self.QUERY_HEADER + body))
        assert hasattr(response, "compressor_on")
        assert response.compressor_on is True

    def test_compressor_on_from_notify_body(self) -> None:
        """Test compressor_on is also derived in the notify (X05) body."""
        body = bytearray(96)
        body[0] = ListTypes.X05
        response = MessageC3Response(bytes(self.NOTIFY_HEADER + body))
        assert hasattr(response, "compressor_on")
        assert response.compressor_on is False

        body[1] = 12  # comp_run_freq
        response = MessageC3Response(bytes(self.NOTIFY_HEADER + body))
        assert hasattr(response, "compressor_on")
        assert response.compressor_on is True


class TestC3UnitParaSignedTemperatures:
    """Test signed-byte temperatures for the 171H120F legacy protocol."""

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )

    @pytest.mark.parametrize(
        ("message_type", "body_type", "offsets"),
        [
            (MessageType.query, ListTypes.X10, (7, 8, 47, 52, 36)),
            (MessageType.notify1, ListTypes.X05, (3, 4, 21, 23, 13)),
        ],
        ids=["x10-query", "x05-notify"],
    )
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            (0x00, 0),
            (0x7F, 127),
            (0x80, -128),
            (0xF9, -7),
            (0xFD, -3),
            (0xFE, -2),
            (0xFF, -1),
        ],
    )
    def test_protocol_signed_fields_including_tf_and_t2(
        self,
        message_type: MessageType,
        body_type: ListTypes,
        offsets: tuple[int, int, int, int, int],
        raw: int,
        expected: int,
    ) -> None:
        """Decode T2/T3/T4/TH/TF as signed 8-bit temperatures."""
        header = bytearray(self.HEADER)
        header[-1] = message_type
        body = bytearray(96)
        body[0] = body_type
        temp_t3, temp_t4, temp_th, temp_tf, temp_t2 = offsets
        body[temp_t3] = raw
        body[temp_t4] = raw
        body[temp_th] = raw
        body[temp_tf] = raw
        body[temp_t2] = raw

        response = MessageC3Response(bytes(header + body))

        assert response.temp_t3 == expected
        assert response.temp_t4 == expected
        assert response.temp_th == expected
        assert response.temp_tf == expected
        assert response.temp_t2 == expected


class TestC3ProbeSentinels:
    """Test uninstalled-probe sentinel handling.

    Uninstalled probes/curves report a fixed sentinel byte instead of a
    real reading. Confirmed on a Galmet Prima 06 GT: a wired-HMI reading
    sheet transcribed at the same timestamps as a LAN capture shows "-"
    (not installed) for every one of these fields, exactly when the LAN
    byte reads the sentinel below -- so the sentinel means "not present",
    not a literal 127 degC reading or an active curve setpoint.
    """

    QUERY_HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )
    NOTIFY_HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.notify1],
    )

    def test_query_temp_probe_sentinels_map_to_none(self) -> None:
        """Test 0x7F temp probes are None in the X10 query body."""
        body = bytearray(88)
        body[0] = ListTypes.X10
        body[12] = 0x7F  # temp_tsolar
        body[35] = 0x7F  # temp_tw2
        body[39] = 0x7F  # temp_ta
        body[40] = 0x7F  # temp_tb_t1
        body[41] = 0x7F  # temp_tb_t2
        response = MessageC3Response(bytes(self.QUERY_HEADER + body))
        assert hasattr(response, "temp_tsolar")
        assert response.temp_tsolar is None
        assert hasattr(response, "temp_tw2")
        assert response.temp_tw2 is None
        assert hasattr(response, "temp_ta")
        assert response.temp_ta is None
        assert hasattr(response, "temp_tb_t1")
        assert response.temp_tb_t1 is None
        assert hasattr(response, "temp_tb_t2")
        assert response.temp_tb_t2 is None

    def test_query_curve_setpoint_sentinels_map_to_none(self) -> None:
        """Test 0xFF curve setpoints are None in the X10 query body."""
        body = bytearray(88)
        body[0] = ListTypes.X10
        body[53] = 0xFF  # idu_t1s1
        body[54] = 0xFF  # idu_t1s2
        response = MessageC3Response(bytes(self.QUERY_HEADER + body))
        assert hasattr(response, "idu_t1s1")
        assert response.idu_t1s1 is None
        assert hasattr(response, "idu_t1s2")
        assert response.idu_t1s2 is None

    def test_notify_probe_sentinels_map_to_none(self) -> None:
        """Test the same sentinels are honoured in the notify (X05) body."""
        body = bytearray(96)
        body[0] = ListTypes.X05
        body[12] = 0x7F  # temp_tw2
        body[16] = 0x7F  # temp_ta
        body[24] = 0xFF  # idu_t1s1
        body[25] = 0xFF  # idu_t1s2
        response = MessageC3Response(bytes(self.NOTIFY_HEADER + body))
        assert hasattr(response, "temp_tw2")
        assert response.temp_tw2 is None
        assert hasattr(response, "temp_ta")
        assert response.temp_ta is None
        assert hasattr(response, "idu_t1s1")
        assert response.idu_t1s1 is None
        assert hasattr(response, "idu_t1s2")
        assert response.idu_t1s2 is None

    def test_sentinel_neighbour_byte_is_not_affected(self) -> None:
        """Test a non-sentinel value at the same offsets passes through."""
        body = bytearray(88)
        body[0] = ListTypes.X10
        body[12] = 60  # temp_tsolar, a real-looking reading
        body[53] = 45  # idu_t1s1, a real-looking setpoint
        response = MessageC3Response(bytes(self.QUERY_HEADER + body))
        assert hasattr(response, "temp_tsolar")
        assert response.temp_tsolar == 60
        assert hasattr(response, "idu_t1s1")
        assert response.idu_t1s1 == 45


class TestC3UnitParaLuaOffsets:
    """Offsets in the X10 body checked against the official C3 lua protocol.

    Reference: `T_0000_C3_171H120F_2023062601.lua`, `MSG_TYPE_QUERY_UNITPARA`.
    The lua is 1-indexed, so `_bodyBytes[N]` is `body[data_offset + N - 1]`.
    Each case places a distinct decoy on the byte the parser used to read, so
    a regression cannot pass by picking up the neighbouring value.
    """

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )

    @staticmethod
    def _build_response(values: dict[int, int]) -> MessageC3Response:
        """Build an X10 query response with the given body bytes set."""
        body = bytearray(96)
        body[0] = ListTypes.X10
        for index, value in values.items():
            body[index] = value
        return MessageC3Response(bytes(TestC3UnitParaLuaOffsets.HEADER + body))

    def test_fg_capacity_need_lua_byte_5(self) -> None:
        """Test fg_capacity_need is lua _bodyBytes[5], not the tempset byte."""
        response = self._build_response({5: 9, 6: 3})
        assert hasattr(response, "fg_capacity_need")
        assert response.fg_capacity_need == 9

    def test_current_unit_capacity_is_16_bit(self) -> None:
        """Test current_unit_capacity uses both lua bytes 58-59."""
        response = self._build_response({58: 2, 59: 44})
        assert hasattr(response, "current_unit_capacity")
        assert response.current_unit_capacity == 556

    def test_pwm_pump_out_lua_byte_65(self) -> None:
        """Test pwm_pump_out is lua _bodyBytes[65], decoded independently."""
        response = self._build_response({64: 46, 65: 80, 66: 99})
        assert hasattr(response, "room_rel_hum")
        assert not hasattr(response, "pump_i_pwm")
        assert hasattr(response, "pwm_pump_out")
        assert response.room_rel_hum == 46
        assert response.pwm_pump_out == 80

    def test_total_renew_power0_is_32_bit(self) -> None:
        """Test total_renew_power0 is lua _bodyBytes[87..90], not [85..86]."""
        response = self._build_response({85: 1, 86: 244, 89: 1, 90: 2})
        assert hasattr(response, "instant_renew_power0")
        assert hasattr(response, "total_renew_power0")
        assert response.instant_renew_power0 == 500
        assert response.total_renew_power0 == 258

    def test_short_body_does_not_raise(self) -> None:
        """Test a body that stops at the old maximum still parses."""
        body = bytearray(88)  # body type + 86 data bytes + CRC
        body[0] = ListTypes.X10
        response = MessageC3Response(bytes(self.HEADER + body))
        assert hasattr(response, "total_renew_power0")
        assert response.total_renew_power0 == 0


class TestC3UnitParaLoadOutput:
    """The LOAD_OUTPUT bitmap in the X10 body.

    Authoritative source: Midea Modbus doc V4.7, register 129 (Load output).
    The low byte sits at body[data_offset + 32] and carries BIT0..BIT7; BIT8
    (mixed water loop pump, zone 2) is the low bit of the adjacent byte at
    body[data_offset + 31]. Cross-checked against the wired HMI during a
    pump test.
    """

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )

    @staticmethod
    def _build_response(values: dict[int, int]) -> MessageC3Response:
        """Build an X10 query response with the given body bytes set."""
        body = bytearray(96)
        body[0] = ListTypes.X10
        for index, value in values.items():
            body[index] = value
        return MessageC3Response(bytes(TestC3UnitParaLoadOutput.HEADER + body))

    @pytest.mark.parametrize(
        ("attribute", "mask"),
        [
            ("ibh1_on", 0x01),
            ("ibh2_on", 0x02),
            ("load_output_tbh", 0x04),
            ("pump_i_running", 0x08),
            ("sv1_open", 0x10),
            ("sv2_open", 0x20),
            ("pump_o_running", 0x40),
            ("pump_d_running", 0x80),
        ],
    )
    def test_each_low_byte_bit_maps_to_its_flag(
        self,
        attribute: str,
        mask: int,
    ) -> None:
        """Test every documented low-byte bit drives exactly one flag."""
        response = self._build_response({33: mask})

        assert hasattr(response, attribute)
        assert getattr(response, attribute) is True
        others = [
            "ibh1_on",
            "ibh2_on",
            "load_output_tbh",
            "pump_i_running",
            "sv1_open",
            "sv2_open",
            "pump_o_running",
            "pump_d_running",
        ]
        for other in others:
            if other != attribute:
                assert getattr(response, other) is False

    def test_all_flags_clear_when_byte_is_zero(self) -> None:
        """Test an idle unit reports every load output off."""
        response = self._build_response({33: 0x00})

        assert response.ibh1_on is False
        assert response.pump_i_running is False
        assert response.sv1_open is False
        assert response.pump_d_running is False
        assert response.pump_c_running is False

    def test_combined_flags_from_pump_test(self) -> None:
        """Test the pump-test combination decodes as observed on the HMI."""
        response = self._build_response({33: 0x18})

        assert response.pump_i_running is True
        assert response.sv1_open is True
        assert response.ibh1_on is False
        assert response.sv2_open is False

    def test_pump_c_comes_from_the_adjacent_byte(self) -> None:
        """Test BIT8 is read from the byte before the low byte."""
        response = self._build_response({32: 0x01, 33: 0x00})

        assert response.pump_c_running is True
        assert response.pump_i_running is False

    def test_low_byte_does_not_leak_into_pump_c(self) -> None:
        """Test a fully set low byte leaves BIT8 clear."""
        response = self._build_response({33: 0xFF})

        assert response.pump_d_running is True
        assert response.pump_c_running is False

    def test_reserved_high_bits_are_not_exposed(self) -> None:
        """Test bits 9-15 do not affect any decoded flag."""
        response = self._build_response({32: 0xFE, 33: 0x00})

        assert response.pump_c_running is False
        assert response.ibh1_on is False

    def test_bitmap_does_not_disturb_neighbouring_fields(self) -> None:
        """Test the added reads leave the surrounding X10 offsets alone."""
        response = self._build_response({31: 96, 32: 0x01, 33: 0xFF, 34: 21})

        assert response.temp_t1 == 21
        assert response.pump_d_running is True


class TestC3UnitParaOutdoorTelemetryOffsets:
    """Pin the X10 body offsets for the outdoor-unit telemetry fields.

    Each case sets the field's byte(s) and puts a different decoy on each
    neighbouring byte, so a regression that shifts an offset by one cannot
    pass. Offsets match `T_0000_C3_171H120F_2023062601.lua`
    (`MSG_TYPE_QUERY_UNITPARA`) and were cross-checked against a real-device
    capture; the unit for the two pressures is still unconfirmed, as the lua
    applies no scaling and names none.
    """

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )

    @staticmethod
    def _build_response(values: dict[int, int]) -> MessageC3Response:
        """Build an X10 query response with the given body bytes set."""
        body = bytearray(96)
        body[0] = ListTypes.X10
        for index, value in values.items():
            body[index] = value
        return MessageC3Response(
            bytes(TestC3UnitParaOutdoorTelemetryOffsets.HEADER + body),
        )

    @pytest.mark.parametrize(
        ("attribute", "values", "expected"),
        [
            ("temp_t3", {6: 99, 7: 33, 8: 88}, 33),
            ("temp_tp", {8: 88, 9: 41, 10: 77}, 41),
            ("odu_comp_current", {16: 99, 17: 12, 18: 88}, 12),
            ("exv_current", {19: 99, 20: 1, 21: 200, 22: 88}, 456),
            ("temp_t1", {33: 99, 34: 21, 35: 88}, 21),
            ("temp_t2", {35: 99, 36: 7, 37: 88}, 7),
            ("temp_t2b", {36: 99, 37: 9, 38: 88}, 9),
            ("pressure_low", {44: 99, 45: 2, 46: 10, 47: 88}, 522),
            ("temp_th", {46: 99, 47: 25, 48: 88}, 25),
            ("odu_target_fre", {48: 99, 49: 60, 50: 88}, 60),
            ("temp_tf", {51: 99, 52: 44, 53: 88}, 44),
        ],
    )
    def test_field_is_read_from_its_offset(
        self,
        attribute: str,
        values: dict[int, int],
        expected: int,
    ) -> None:
        """Test each telemetry field decodes from the expected body offset."""
        response = self._build_response(values)
        assert hasattr(response, attribute)
        assert getattr(response, attribute) == expected


class TestC3LoadOutputHighByte:
    """Register 129 high byte and the adjacent lua run-state byte.

    The X10 body carries register 129 (Load output) across two bytes. The
    low byte at ``body[data_offset + 32]`` is covered by
    ``TestC3UnitParaLoadOutput``; this covers the high byte at
    ``body[data_offset + 31]`` (Modbus doc V4.7 BIT8-BIT15) and the
    run-state byte at ``body[data_offset + 30]``.

    The run-state byte is not in the Modbus map. Its bit names come from
    the 171H120F lua, which fills bits 1-7 and leaves bit 0 unnamed.

    The frame below is a real X10 response from a Galmet Prima 06 GT
    captured while the compressor was running at 17 Hz during a DHW
    cycle. Byte 31 reads 32 (run valve) and byte 30 reads 96 (DHW run
    plus the heating request), which is what the wired HMI showed.
    """

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )

    BODY = bytes.fromhex(
        "1011032302030015151f2f2f7f000000000100eb01e0060100000000040876"
        "60201c2e191d1e30197f7f14074e08341b022401251bffff00570000ec0000"
        "00000000340000392e00002ab0000016f100002ab000cd0000000017770000"
        "000e402d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d"
        "2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d"
        "2d2d2d2d2d3030303043333331303137314831323046323431313431303031"
        "32334d4e4a320000000000000000",
    )

    HIGH_BYTE_BITS: ClassVar[list[tuple[int, str]]] = [
        (0x01, "pump_c_running"),
        (0x02, "sv3_open"),
        (0x04, "crankcase_heater_on"),
        (0x08, "pump_s_running"),
        (0x10, "alarm_on"),
        (0x20, "run_valve_on"),
        (0x40, "aux_heat_on"),
        (0x80, "defrost_valve_on"),
    ]

    RUN_STATE_BITS: ClassVar[list[tuple[int, str]]] = [
        (0x02, "fact_req_solar_on"),
        (0x04, "fact_req_ther_cool_on"),
        (0x08, "cool_run"),
        (0x10, "heat_run"),
        (0x20, "dhw_run"),
        (0x40, "fact_req_ther_heat_on"),
        (0x80, "edge_version_type"),
    ]

    # BODY indices. The X10 response has data_offset = 1, so the register
    # 129 high byte at body[data_offset + 31] is BODY[32] and the lua
    # run-state byte at body[data_offset + 30] is BODY[31].
    HIGH_BYTE_INDEX = 32
    RUN_STATE_INDEX = 31

    def _response(self, index: int, value: int) -> MessageC3Response:
        """Build a response with one body byte overridden."""
        body = bytearray(self.BODY)
        body[index] = value
        return MessageC3Response(bytes(self.HEADER + bytes(body) + bytes([0x00])))

    @pytest.mark.parametrize(("mask", "attribute"), HIGH_BYTE_BITS)
    def test_high_byte_bit_drives_one_flag(self, mask: int, attribute: str) -> None:
        """Test each register 129 high bit sets its flag and no other."""
        response = self._response(self.HIGH_BYTE_INDEX, mask)

        assert getattr(response, attribute) is True

        for other_mask, other_attribute in self.HIGH_BYTE_BITS:
            if other_mask != mask:
                assert getattr(response, other_attribute) is False

    @pytest.mark.parametrize(("mask", "attribute"), RUN_STATE_BITS)
    def test_run_state_bit_drives_one_flag(self, mask: int, attribute: str) -> None:
        """Test each lua run-state bit sets its flag and no other."""
        response = self._response(self.RUN_STATE_INDEX, mask)

        assert getattr(response, attribute) is True

        for other_mask, other_attribute in self.RUN_STATE_BITS:
            if other_mask != mask:
                assert getattr(response, other_attribute) is False

    def test_all_high_byte_flags_clear_when_byte_is_zero(self) -> None:
        """Test a zero high byte leaves every register 129 flag off."""
        response = self._response(self.HIGH_BYTE_INDEX, 0x00)

        for _, attribute in self.HIGH_BYTE_BITS:
            assert getattr(response, attribute) is False

    def test_all_run_state_flags_clear_when_byte_is_zero(self) -> None:
        """Test a zero run-state byte leaves every lua flag off."""
        response = self._response(self.RUN_STATE_INDEX, 0x00)

        for _, attribute in self.RUN_STATE_BITS:
            assert getattr(response, attribute) is False

    def test_run_state_bit0_is_not_decoded(self) -> None:
        """Test the unnamed lua bit 0 drives none of the run-state flags."""
        response = self._response(self.RUN_STATE_INDEX, 0x01)

        for _, attribute in self.RUN_STATE_BITS:
            assert getattr(response, attribute) is False

    def test_captured_compressor_run(self) -> None:
        """Test the captured frame decodes the state the HMI showed.

        The high byte is 32 and the run-state byte is 96 on this frame:
        the run valve is open with the compressor at 17 Hz, and the unit
        is in DHW with the heating request set. Across the 229 captured
        frames the high byte bit 5 was set in all 66 frames with a running
        compressor and in none of the 163 with it stopped.
        """
        response = MessageC3Response(
            bytes(self.HEADER + self.BODY + bytes([0x00])),
        )

        assert response.run_valve_on is True
        assert response.dhw_run is True
        assert response.fact_req_ther_heat_on is True

        assert response.sv3_open is False
        assert response.alarm_on is False
        assert response.aux_heat_on is False
        assert response.defrost_valve_on is False
        assert response.cool_run is False
        assert response.heat_run is False

    def test_neighbouring_fields_still_decode(self) -> None:
        """Test the bytes either side of the pair are untouched."""
        response = MessageC3Response(
            bytes(self.HEADER + self.BODY + bytes([0x00])),
        )

        assert response.load_output_tbh is True
        assert response.pump_i_running is True
        assert response.sv1_open is True
        assert response.ibh1_on is False
        assert response.temp_t1 == 46


# Real HMI serial captured from a Hyundai HYHC-V30W/D2RN8 (Midea
# MHC-V30W/D2RN8, device type 0xC3, protocol 3, Wi-Fi module 171H120F). The
# lua splits the frame tail into three fixed 32-byte blocks: iduSNCode at
# _bodyBytes[96..127], oduSNCode at [128..159] and hmiSNCode at [160..191].
# On this unit the first two are dash-filled and the value below fills the
# HMI block exactly. The offsets are pinned here on purpose: a change to
# SN_BLOCK_LENGTH or HMI_SN_BLOCK_OFFSET must break these tests.
CAPTURED_HMI_SN = b"0000C3310171H120F24114100123MNJ2"
SN_BLOCK_LEN = 32
HMI_SN_OFFSET = 159


def _sn_block(serial: bytes = CAPTURED_HMI_SN) -> bytes:
    """Build one fixed-width serial-number block.

    A serial shorter than the block is NUL-terminated and dash-padded, which
    is how the unit fills a partially used slot.
    """
    if len(serial) >= SN_BLOCK_LEN:
        return serial[:SN_BLOCK_LEN]
    return serial + b"\x00" + b"-" * (SN_BLOCK_LEN - len(serial) - 1)


def _body_with_sn(
    block: bytes,
    *,
    data_offset: int = 1,
    size: int = 200,
) -> bytearray:
    """Place a serial-number block at its fixed offset in a message body."""
    body = bytearray(size)
    start = data_offset + HMI_SN_OFFSET
    body[start : start + len(block)] = block
    return body


class TestParseSnBlock:
    """Unit tests for the fixed-offset serial-number block decoder."""

    def test_captured_serial_is_decoded(self) -> None:
        """Test the real captured HMI serial is returned verbatim."""
        body = _body_with_sn(_sn_block())
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) == CAPTURED_HMI_SN.decode()

    def test_block_is_read_relative_to_data_offset(self) -> None:
        """Test a decoy at another offset is not picked up."""
        body = _body_with_sn(_sn_block(), data_offset=33, size=240)
        decoy = _sn_block(b"DECOY")
        body[1 + HMI_SN_OFFSET : 1 + HMI_SN_OFFSET + SN_BLOCK_LEN] = decoy
        assert _parse_sn_block(body, 33, HMI_SN_OFFSET) == CAPTURED_HMI_SN.decode()
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) == "DECOY"

    def test_padding_only_block_is_rejected(self) -> None:
        """A block holding nothing but a terminator and padding decodes to None."""
        block = b"\x00" + b"-" * (SN_BLOCK_LEN - 1)
        body = _body_with_sn(block)
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_non_ascii_block_is_rejected(self) -> None:
        """Bytes outside ASCII make the record untrustworthy, not a mojibake serial."""
        block = b"\xff\xfe\x00" + b"-" * (SN_BLOCK_LEN - 3)
        body = _body_with_sn(block)
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_non_printable_ascii_block_is_rejected(self) -> None:
        """Valid ASCII is still rejected when it carries a control character."""
        block = b"AB\x01CD\x00" + b"-" * (SN_BLOCK_LEN - 6)
        body = _body_with_sn(block)
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_nul_terminated_short_serial_is_decoded(self) -> None:
        """Test a serial shorter than the block stops at the terminator."""
        body = _body_with_sn(_sn_block(b"SHORT1"))
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) == "SHORT1"

    def test_all_dash_block_returns_none(self) -> None:
        """Test an unpopulated, dash-filled slot yields no identifier."""
        body = _body_with_sn(b"-" * SN_BLOCK_LEN)
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_leading_nul_block_returns_none(self) -> None:
        """Test a block terminated at its first byte yields no identifier."""
        body = _body_with_sn(b"\x00" * SN_BLOCK_LEN)
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_short_body_returns_none(self) -> None:
        """Test a frame ending inside the block is rejected, not truncated.

        The previous scanner returned whatever printable bytes it had when it
        ran off the end of the buffer; a partial block must yield None.
        """
        body = _body_with_sn(_sn_block())[:180]
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_dash_padded_block_without_terminator_returns_none(self) -> None:
        """Test a padded block with no NUL terminator is rejected.

        A short value followed by dash padding but never NUL-terminated is
        not a valid record -- the terminator is what marks the value as
        complete. Flagged by CodeRabbit on 89809e1.
        """
        block = b"SHORT1" + b"-" * (SN_BLOCK_LEN - 6)
        body = _body_with_sn(block)
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_bytes_after_terminator_returns_none(self) -> None:
        """Test non-padding bytes after the NUL terminator are rejected.

        Only dash padding may follow the terminator. A stray byte there
        means the block cannot be trusted, even though the bytes before the
        terminator look like a plausible serial. Flagged by CodeRabbit on
        89809e1.
        """
        block = b"SHORT1\x00\x07" + b"-" * (SN_BLOCK_LEN - 8)
        body = _body_with_sn(block)
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_full_length_serial_without_terminator_is_decoded(self) -> None:
        """Test a serial that exactly fills the block needs no terminator.

        A 32-byte value with no dash padding and no NUL is not a partial
        record -- it simply has nothing left to pad. It must still decode.
        """
        block = CAPTURED_HMI_SN
        assert len(block) == SN_BLOCK_LEN
        body = _body_with_sn(block)
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) == CAPTURED_HMI_SN.decode()

    def test_non_ascii_block_returns_none(self) -> None:
        """Test non-ASCII bytes are rejected instead of raising."""
        body = _body_with_sn(b"\xff\xfe\xfd" + b"-" * (SN_BLOCK_LEN - 3))
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None

    def test_unprintable_block_returns_none(self) -> None:
        """Test a control character in the block is rejected."""
        body = _body_with_sn(b"AB\x07CD" + b"-" * (SN_BLOCK_LEN - 5))
        assert _parse_sn_block(body, 1, HMI_SN_OFFSET) is None


class TestC3UnitParaIdentification:
    """Firmware versions and the HMI serial number in the X10 body.

    The IDU / ODU software version bytes map to Modbus registers 130 and 1042
    and were cross-checked against the wired HMI, which displays them as
    "V<n>". Frames that stop before those offsets must keep parsing.
    """

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )

    @staticmethod
    def _build_response(
        values: dict[int, int] | None = None,
        *,
        with_sn: bool = True,
        size: int = 200,
    ) -> MessageC3Response:
        """Build an X10 query response, optionally carrying the SN block."""
        body = bytearray(size)
        body[0] = ListTypes.X10
        for index, value in (values or {}).items():
            body[index] = value
        if with_sn:
            block = _sn_block()
            start = 1 + HMI_SN_OFFSET
            body[start : start + len(block)] = block
        header = TestC3UnitParaIdentification.HEADER
        return MessageC3Response(bytes(header + body))

    def test_software_versions_are_read_from_their_offsets(self) -> None:
        """Test IDU and ODU versions come from body offsets 93 and 94.

        The offsets are relative to data_offset, which is 1 for an X10
        response, so the values below are written at body indices 94 and 95.
        """
        response = self._build_response({93: 0, 94: 12, 95: 30, 96: 0})
        assert hasattr(response, "idu_software_version")
        assert hasattr(response, "odu_software_version")
        assert response.idu_software_version == 12
        assert response.odu_software_version == 30

    def test_software_versions_are_formatted_for_display(self) -> None:
        """Test the string form matches the "V<n>" shown on the HMI."""
        response = self._build_response({94: 12, 95: 30})
        assert hasattr(response, "idu_software_version_str")
        assert hasattr(response, "odu_software_version_str")
        assert response.idu_software_version_str == "V12"
        assert response.odu_software_version_str == "V30"

    def test_short_body_leaves_versions_unset(self) -> None:
        """Test a frame stopping before the version bytes still parses."""
        body = bytearray(88)  # body type + 86 data bytes + CRC
        body[0] = ListTypes.X10
        response = MessageC3Response(bytes(self.HEADER + body))
        assert hasattr(response, "idu_software_version")
        assert response.idu_software_version is None
        assert response.odu_software_version is None
        assert response.idu_software_version_str is None
        assert response.odu_software_version_str is None

    def test_hmi_sn_code_is_exposed(self) -> None:
        """Test the SN block is surfaced as the HMI serial number."""
        response = self._build_response()
        assert hasattr(response, "hmi_sn_code")
        assert response.hmi_sn_code == CAPTURED_HMI_SN.decode()

    def test_hmi_sn_code_is_none_without_block(self) -> None:
        """Test a frame with an unpopulated block reports no serial."""
        response = self._build_response(with_sn=False)
        assert hasattr(response, "hmi_sn_code")
        assert response.hmi_sn_code is None

    def test_identification_does_not_disturb_existing_fields(self) -> None:
        """Test the added parsing leaves earlier X10 offsets untouched."""
        response = self._build_response({5: 9, 58: 2, 59: 44})
        assert response.fg_capacity_need == 9
        assert response.current_unit_capacity == 556


class TestC3EnergyBodyHasNoSnBlock:
    """The notify1 0x04 energy body must not report a serial number.

    Real X04 frames are 175 bytes and stop before the serial-number blocks,
    so decoding them there only ever produced None. The parsing was removed;
    these tests keep it from coming back.
    """

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.notify1],
    )

    @staticmethod
    def _build_response(*, with_sn: bool = False) -> MessageC3Response:
        """Build a notify1 0x04 response, optionally carrying an SN block."""
        body = bytearray(200)
        body[0] = ListTypes.X04
        if with_sn:
            block = _sn_block()
            start = 1 + HMI_SN_OFFSET
            body[start : start + len(block)] = block
        return MessageC3Response(bytes(TestC3EnergyBodyHasNoSnBlock.HEADER + body))

    def test_energy_body_does_not_expose_a_serial(self) -> None:
        """Test the notify body exposes no serial attribute."""
        response = self._build_response()
        assert response.body_type == ListTypes.X04
        assert not hasattr(response, "hmi_sn_code")

    def test_serial_bytes_in_the_frame_are_still_ignored(self) -> None:
        """Test an oversized notify frame is not mined for a serial."""
        response = self._build_response(with_sn=True)
        assert not hasattr(response, "hmi_sn_code")

    def test_energy_counters_still_parse(self) -> None:
        """Test the added parsing does not disturb the energy counters."""
        header = bytearray(TestC3EnergyBodyHasNoSnBlock.HEADER)
        body = bytearray(200)
        body[0] = ListTypes.X04
        for index, value in {
            2: 0x01,
            3: 0x02,
            4: 0x03,
            5: 0x04,
            6: 0x0A,
            7: 0x0B,
            8: 0x0C,
            9: 0x0D,
        }.items():
            body[index] = value
        response = MessageC3Response(bytes(header + body))
        assert response.total_energy_consumption == 0x01020304
        assert response.total_produced_energy == 0x0A0B0C0D


class TestC3ErrorCodeDescription:
    """Test C3 error_code_description derived from C3_ERROR_CODE_TABLE."""

    @pytest.fixture(autouse=True)
    def _setup_header(self) -> None:
        """Do setup header."""
        self.header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x01,
                0x00,  # message type
            ],
        )

    def _build_body(self, error_code: int) -> bytearray:
        """Build a minimal X01 body with the given error_code byte."""
        return bytearray(
            [
                ListTypes.X01,
                0x0,  # BYTE 1
                0x0,  # BYTE 2
                0x0,  # BYTE 3
                0x0,  # BYTE 4: Mode
                0x0,  # BYTE 5: Mode Auto
                0,  # BYTE 6: Zone1 Target Temp
                0,  # BYTE 7: Zone2 Target Temp
                0,  # BYTE 8: DHW Target Temp
                0,  # BYTE 9: Room Target Temp * 2
                0,  # BYTE 10
                0,  # BYTE 11
                0,  # BYTE 12
                0,  # BYTE 13
                0,  # BYTE 14
                0,  # BYTE 15
                0,  # BYTE 16
                0,  # BYTE 17
                0,  # BYTE 18
                0,  # BYTE 19
                0,  # BYTE 20
                0,  # BYTE 21
                0,  # BYTE 22: tank_actual_temperature
                error_code,  # BYTE 23: error_code
                0x0,  # BYTE 24; tbh_control
                0x0,  # CRC
            ],
        )

    def test_error_code_zero_is_no_error(self) -> None:
        """error_code 0 maps to the 'No error' description."""
        self.header[-1] = MessageType.query
        response = MessageC3Response(bytes(self.header + self._build_body(0)))

        assert response.error_code == 0
        assert response.error_code_description == "No error"

    def test_error_code_known_value_maps_to_table_entry(self) -> None:
        """A known error_code maps to its display code and description."""
        self.header[-1] = MessageType.query
        response = MessageC3Response(bytes(self.header + self._build_body(9)))

        assert response.error_code == 9
        assert response.error_code_description == ("E8: Water flow failure")

    def test_error_code_unknown_value_falls_back_to_raw(self) -> None:
        """An error_code with no table entry reports the raw value."""
        self.header[-1] = MessageType.query
        response = MessageC3Response(bytes(self.header + self._build_body(200)))

        assert response.error_code == 200
        assert response.error_code_description == "Unknown code (raw=200)"

    @pytest.mark.parametrize(
        ("error_code", "expected_description"),
        [
            (
                2,
                (
                    "E1: Phase loss, or neutral and live wire connected reversely "
                    "(three-phase units only)"
                ),
            ),
            (48, "H9: Outlet water temp. sensor for Zone 2 (Tw2) fault"),
            (49, "HA: Outlet water temp. sensor (Tw_out) fault"),
            (
                52,
                "Hd: Communication fault between hydraulic modules (parallel)",
            ),
            (
                53,
                "HE: Communication error: main board <-> thermostat transfer board",
            ),
            (136, "L2: DC generatrix high voltage protection"),
            (141, "L7: Phase sequence fault"),
            (142, "L8: Speed difference > 15Hz between front and back clock"),
            (143, "L9: Speed difference > 15Hz between real and setting speed"),
        ],
        ids=[
            "raw_2_E1",
            "raw_48_H9",
            "raw_49_HA",
            "raw_52_Hd",
            "raw_53_HE",
            "raw_136_L2",
            "raw_141_L7",
            "raw_142_L8",
            "raw_143_L9",
        ],
    )
    def test_error_code_corrected_entries_match_source_pdf(
        self,
        error_code: int,
        expected_description: str,
    ) -> None:
        """Regression test for entries fixed against Modbus V4.7 table 1.

        These nine raw codes previously either carried text shifted from a
        neighbouring row (2, 48, 49) or a placeholder "Unknown / description
        unclear in source document" (52, 53, 136, 142, 143), or an unsourced
        addition (141). Values are taken from Midea Modbus documentation
        V4.7 (0052003044313 V.E), "Error code table 1", page 11.
        """
        self.header[-1] = MessageType.query
        response = MessageC3Response(
            bytes(self.header + self._build_body(error_code)),
        )

        assert response.error_code == error_code
        assert response.error_code_description == expected_description


class TestC3ShortProtocol171000:
    """Regression tests for the 171000-series short C3 protocol."""

    HEADER = bytearray(
        [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, MessageType.query],
    )

    def test_short_x01_body_uses_water_heater_layout(self) -> None:
        """Test short X01 setpoint byte is not exposed as an invalid mode."""
        body = bytearray(50)
        body[0] = ListTypes.X01
        body[2] = 0x02
        body[3] = 105
        body[4] = 105
        body[16] = 0xA0
        body[24] = 0x10

        response = MessageC3Response(bytes(self.HEADER + body + bytearray([0x00])))

        assert response.mode == C3DeviceMode.HEAT
        assert response.mode_auto == C3DeviceMode.HEAT
        assert response.dhw_power is True
        assert response.dhw_target_temp == 70.0
        assert response.dhw_temp_min == 55.0
        assert response.dhw_temp_max == 70.0
        assert response.status_dhw is True
        assert response.status_heating is True
        assert response.compressor_on is True
        assert response.tbh is True
        assert not hasattr(response, "tank_actual_temperature")

    def test_notify2_short_length_non_x01_uses_standard_basic_layout(self) -> None:
        """Test notify2 short-body detection is restricted to X01 frames."""
        header = bytearray(self.HEADER)
        header[-1] = MessageType.notify2
        body = bytearray(50)
        body[0] = ListTypes.X07
        body[4] = 105
        body[21] = 20

        response = MessageC3Response(bytes(header + body + bytearray([0x00])))

        assert response.body_type == ListTypes.X07
        assert response.mode == 105
        assert response.dhw_temp_min == 20.0

    def test_x0d_diagnostic_body_updates_live_values(self) -> None:
        """Test X0D diagnostic frames expose tank temperature and power."""
        body = bytearray(52)
        body[0] = ListTypes.X0D
        body[7] = 0x02
        body[8] = 0xAE
        body[9] = 0x02
        body[10] = 0xBC
        body[18] = 0x12
        body[19] = 0x20
        body[29] = 0x01
        body[36] = 0x08
        body[37] = 0x7B
        body[38] = 0x4D

        response = MessageC3Response(bytes(self.HEADER + body + bytearray([0x00])))

        assert response.body_type == ListTypes.X0D
        assert response.temp_tw_out == 68.6
        assert response.tank_actual_temperature == 70.0
        assert response.instant_power0 == 4640
        assert response.status_dhw is True
        assert response.total_energy_consumption == 0x087B4D

    def test_x0d_zero_tank_temperature_falls_back_to_water_temperature(self) -> None:
        """Test active-heating X0D frames keep tank temperature useful."""
        body = bytearray(52)
        body[0] = ListTypes.X0D
        body[7] = 0x01
        body[8] = 0xF4
        body[29] = 0x01

        response = MessageC3Response(bytes(self.HEADER + body + bytearray([0x00])))

        assert response.temp_tw_out == 50.0
        assert response.tank_actual_temperature == 50.0
        assert response.status_dhw is True

    def test_x0d_non_boolean_dhw_status_is_ignored(self) -> None:
        """Test unknown X0D status bytes do not expose a boolean state."""
        body = bytearray(52)
        body[0] = ListTypes.X0D
        body[29] = 0x49

        response = MessageC3Response(bytes(self.HEADER + body + bytearray([0x00])))

        assert not hasattr(response, "status_dhw")


# Native model 17100007 protocol coverage.


# Query response received 57 ms after the vendor-generated query, 2026-10-30.
QUERY_REPLY = bytes.fromhex(
    "aa7cc300000000000003002010ff1cffff00ffff01ff0103014a7fff00f001e000ff"
    "00000000010101000000000001000000020202022600fa00fa0032022600fa00fa0032"
    "012c00aa025800c801b100010102ff010130000000002f000000000000000000000000"
    "000001005a0000ffff001a0a1f0022ffffffff006b",
)


def device() -> MideaC3Device:
    """Create an offline controller with no real credentials or connection."""
    return MideaC3Device(
        name="Test",
        device_id=1,
        ip_address="192.0.2.1",
        port=6444,
        token="AA",
        key="BB",
        device_protocol=ProtocolVersion.V1,
        model="17100007",
        subtype=195,
        customize="",
    )


def frame(body: bytes, kind: MessageType = MessageType.set) -> bytes:
    """Wrap a synthetic acknowledgement without making a network connection."""
    header = bytes((0xAA, 10 + len(body), 0xC3, 0, 0, 0, 0, 0, 0, kind))
    return header + body + bytes((-sum((header + body)[1:]) & 0xFF,))


def sv3_frame(
    raw: int,
    command: str = "20b0",
    kind: MessageType = MessageType.notify1,
) -> bytes:
    """Construct an offline SV3 observation without other output fields."""
    offset = 82 if command == "20b0" else 147
    body = bytearray(offset + 1)
    body[1:3] = bytes.fromhex(command)
    body[offset] = raw
    return frame(bytes(body), kind)


def test_sv3_estimate_uses_valid_observations() -> None:
    """Track model-specific native observations without any control commands."""
    d = device()
    d.set_customize('{"sv3_travel_seconds": 80}')
    with patch("midealan.devices.c3.monotonic") as clock:
        for now in (0, 20, 40, 60, 80):
            clock.return_value = now
            d.process_message(sv3_frame(0))
        assert d.attributes[A.sv3_position_calibrated] is True
        assert d.attributes[A.sv3_estimated_angle] == 90
        assert d.attributes[A.sv3_estimated_percent] == 0
        clock.return_value = 81
        d.process_message(sv3_frame(1, "2f10"))
        clock.return_value = 101
        status = d.process_message(sv3_frame(1))
        assert status[A.sv3_estimated_angle] == 67.5
        assert status[A.sv3_estimated_percent] == 25
        assert status[A.sv3_current_command_duration] == 20
        assert d.attributes[A.sv3_last_closing_duration] == 81
        clock.return_value = 111
        d.process_message(sv3_frame(0))
        assert d.attributes[A.sv3_last_opening_duration] == 30
        clock.return_value = 112
        d.process_message(sv3_frame(255))
        assert d.attributes[A.sv3_position_calibrated] is False
        assert d.attributes[A.sv3_estimated_percent] is None


@pytest.mark.parametrize(
    "customize",
    [
        "",
        "{}",
        '{"sv3_travel_seconds": true}',
        '{"sv3_travel_seconds": 0}',
        '{"sv3_travel_seconds": -1}',
        '{"sv3_travel_seconds": "80"}',
        '{"sv3_travel_seconds": 80, "sv3_max_gap_seconds": 0}',
    ],
)
def test_sv3_estimate_requires_valid_opt_in(customize: str) -> None:
    """Missing or invalid timing does not turn on the estimator."""
    d = device()
    d.set_customize(customize)
    with patch("midealan.devices.c3.monotonic") as clock:
        for now in (0, 20, 40, 60, 80):
            clock.return_value = now
            status = d.process_message(sv3_frame(0))
            assert A.sv3_estimated_angle not in status
        assert d.attributes[A.sv3_position_calibrated] is None
        assert d.attributes[A.sv3_estimated_percent] is None


@pytest.mark.parametrize("reason", ["gap", "reset", "customize", "disable"])
def test_sv3_estimate_invalidates_on_loss_of_trust(reason: str) -> None:
    """Do not carry a calibrated position across gaps or reconfiguration."""
    d = device()
    d.set_customize('{"sv3_travel_seconds": 40, "sv3_max_gap_seconds": 25}')
    with patch("midealan.devices.c3.monotonic") as clock:
        for now in (0, 20, 40):
            clock.return_value = now
            d.process_message(sv3_frame(1))
        assert d.attributes[A.sv3_position_calibrated] is True
        clock.return_value = 66
        if reason == "gap":
            d.process_message(frame(bytes.fromhex("00ffff"), MessageType.query))
        elif reason == "reset":
            d.reset_init_query()
        elif reason == "customize":
            d.set_customize('{"sv3_travel_seconds": 80}')
        else:
            d.set_customize("{}")
        assert d.attributes[A.sv3_estimated_angle] is None
        assert d.attributes[A.sv3_estimated_percent] is None
        assert d.attributes[A.sv3_position_calibrated] is (
            None if reason == "disable" else False
        )


def test_sv3_reset_without_observations_is_silent() -> None:
    """Skip redundant callbacks while the estimate is already unknown."""
    d = device()
    d.set_customize('{"sv3_travel_seconds": 40}')
    with patch.object(d, "update_all") as update:
        d.reset_init_query()
        update.assert_not_called()


def test_sv3_estimate_ignores_set_and_missing_frames() -> None:
    """A settings acknowledgement cannot supply an observation."""
    d = device()
    d.set_customize('{"sv3_travel_seconds": 40}')
    with patch("midealan.devices.c3.monotonic") as clock:
        for now in (0, 20, 40):
            clock.return_value = now
            d.process_message(sv3_frame(0, kind=MessageType.set))
        assert d.attributes[A.sv3_position_calibrated] is False
        assert d.attributes[A.sv3_current_command_duration] is None


def ibh_frame(first: int, second: int, command: str = "2f10") -> bytes:
    """Create distinct synthetic heater output observations."""
    body = bytearray(155 if command == "2f10" else 92)
    body[1:3] = bytes.fromhex(command)
    if command == "2f10":
        body[153:155] = bytes((first, second))
    else:
        body[90:92] = bytes((second, first))
    return frame(bytes(body), MessageType.notify1)


def test_ibh1_reconnect_accepts_new_fallback() -> None:
    """Pre-disconnect 2F10 must not override a new 20B0 observation."""
    d = device()
    with patch("midealan.devices.c3.monotonic", return_value=10) as clock:
        assert d.process_message(ibh_frame(1, 0))["ibh1_on"] is True
        d.reset_init_query()
        assert d.attributes[A.ibh1_on] is None
        clock.return_value = 12
        assert d.process_message(ibh_frame(0, 0, "20b0"))["ibh1_on"] is False


@pytest.mark.parametrize("fail_notification", [False, True])
def test_c3_diagnostic_reset_cannot_interrupt_close(
    fail_notification: bool,
) -> None:
    """Complete resets and close the writer even when a subscriber fails."""
    d = device()
    d.set_customize(
        '{"sv3_travel_seconds":20,"ibh_runtime_enabled":true,"ibh1_power_kw":3}',
    )
    with patch("midealan.devices.c3.monotonic") as clock:
        for now in (0, 20):
            clock.return_value = now
            d.process_message(ibh_frame(1, 1))
        assert d.attributes[A.sv3_position_calibrated] is True
        assert d.attributes[A.ibh1_observed_runtime] == 20
        assert d.attributes[A.ibh2_observed_runtime] == 20

        snapshots: list[dict[str, Any]] = []

        def subscriber(status: dict[str, Any]) -> None:
            """Record callback-time state before optionally raising."""
            snapshots.append(
                {
                    "status": dict(status),
                    "ibh1_reports": dict(d._ibh1_reports),
                    "feature_query_index": d._feature_query_index,
                    "attributes": dict(d.attributes),
                },
            )
            if fail_notification:
                raise RuntimeError("subscriber failed")

        update = Mock(side_effect=subscriber)
        writer = Mock()
        d.register_update(update)
        d._buffer = b"partial frame"
        d._feature_query_index = 2
        with patch.object(d, "_writer", writer):
            d.close_socket()
            assert d._writer is None
        writer.close.assert_called_once_with()
        update.assert_called_once()
        # Assert outside the callback: teardown intentionally catches errors.
        assert len(snapshots) == 1
        snapshot = snapshots[0]
        status = snapshot["status"]
        assert status[A.ibh1_on] is None
        assert status[A.sv3_position_calibrated] is False
        assert status[A.ibh1_runtime_fresh] is False
        assert status[A.ibh2_runtime_fresh] is False
        assert not snapshot["ibh1_reports"]
        assert snapshot["feature_query_index"] == 0
        attributes = snapshot["attributes"]
        assert attributes[A.sv3_estimated_angle] is None
        assert attributes[A.ibh1_current_operation_duration] is None
        assert attributes[A.ibh2_current_operation_duration] is None
        assert d._buffer == b""
        assert d.attributes[A.ibh1_observed_runtime] == 20
        assert d.attributes[A.ibh2_observed_runtime] == 20


def test_ibh_partial_report_only_updates_present_stage() -> None:
    """A 2F10 report ending at IBH1 cannot advance IBH2 accounting."""
    d = device()
    d.set_customize('{"ibh_runtime_enabled":true}')
    with patch("midealan.devices.c3.monotonic", return_value=0) as clock:
        d.process_message(ibh_frame(1, 1))
        clock.return_value = 10
        body = ibh_frame(1, 1)[10:-2]
        d.process_message(frame(body, MessageType.notify1))
        assert d.attributes[A.ibh1_observed_runtime] == 10
        assert d.attributes[A.ibh2_observed_runtime] == 0


def test_ibh_accounting_uses_only_raw_2f10() -> None:
    """Fallback 20B0 and merged IBH1 states must not manufacture runtime."""
    d = device()
    d.set_customize('{"ibh_runtime_enabled":true,"ibh1_power_kw":3}')
    with patch("midealan.devices.c3.monotonic") as clock:
        for now, first, second, command in (
            (0, 0, 0, "2f10"),
            (10, 1, 0, "2f10"),
            (20, 1, 1, "20b0"),
            (40, 1, 1, "2f10"),
            (70, 0, 0, "2f10"),
        ):
            clock.return_value = now
            d.process_message(ibh_frame(first, second, command))
        assert d.attributes[A.ibh1_observed_runtime] == 60
        assert d.attributes[A.ibh2_observed_runtime] == 30
        assert d.attributes[A.ibh1_estimated_energy] == pytest.approx(0.05)
        assert d.attributes[A.ibh2_estimated_energy] is None
        assert d.attributes[A.ibh1_last_operation_duration] == 60
        clock.return_value = 80
        d.process_message(ibh_frame(1, 0, "20b0"))
        d.process_message(ibh_frame(255, 0))
        assert d.attributes[A.ibh1_on] is True
        assert d.attributes[A.ibh1_runtime_fresh] is False
        assert d.attributes[A.ibh1_observed_runtime] == 60


def test_ibh_accounting_keeps_session_on_reconnect() -> None:
    """Preserve settled totals on reconnect and identical configuration."""
    d = device()
    settings = '{"ibh_runtime_enabled":true,"ibh1_power_kw":3}'
    d.set_customize(settings)
    session = d.attributes[A.ibh_runtime_session]
    with patch("midealan.devices.c3.monotonic") as clock:
        for now in (0, 20):
            clock.return_value = now
            d.process_message(ibh_frame(1, 0))
        d.reset_init_query()
        assert d.attributes[A.ibh1_observed_runtime] == 20
        assert d.attributes[A.ibh1_runtime_fresh] is False
        d.set_customize(settings)
        assert d.attributes[A.ibh_runtime_session] == session
        clock.return_value = 100
        d.process_message(ibh_frame(1, 0))
        assert d.attributes[A.ibh1_observed_runtime] == 20
        d.set_customize('{"ibh_runtime_enabled":true,"ibh1_power_kw":6}')
        assert d.attributes[A.ibh_runtime_session] != session
        assert d.attributes[A.ibh1_observed_runtime] is None
        d.set_customize("{}")
        assert d.attributes[A.ibh_runtime_session] is None


@pytest.mark.parametrize(
    "customize",
    [
        "{}",
        '{"ibh_runtime_enabled":false,"ibh1_power_kw":3}',
        '{"ibh_runtime_enabled":true,"ibh1_power_kw":true}',
        '{"ibh_runtime_enabled":true,"ibh1_power_kw":0}',
        '{"ibh_runtime_enabled":true,"ibh_max_gap_seconds":true}',
        '{"ibh_runtime_enabled":true,"ibh_max_gap_seconds":0}',
    ],
)
def test_ibh_accounting_requires_valid_opt_in(customize: str) -> None:
    """Do not enable accounting from an absent or invalid configuration."""
    d = device()
    d.set_customize(customize)
    d.process_message(ibh_frame(1, 1))
    assert d.attributes[A.ibh_runtime_session] is None
    assert d.attributes[A.ibh1_observed_runtime] is None
    assert d.attributes[A.ibh2_observed_runtime] is None


def test_basic_query_matches_vendor_lua() -> None:
    """The tested UART query must remain byte-for-byte vendor compatible."""
    assert (
        MessageQuery2010().serialize().hex()
        == "aa14c300000000000003002010ffffffff00fffffc"
    )


@pytest.mark.parametrize(
    ("values", "expected"),
    [
        (
            {BasicTag.DHW_TEMPERATURE: 48},
            "aa19c300000000000002002010ffffffff01ffff00070201e00d",
        ),
        (
            {BasicTag.DHW_TEMPERATURE: 48.5},
            "aa19c300000000000002002010ffffffff01ffff00070201e508",
        ),
        (
            {BasicTag.DHW_POWER: True},
            "aa18c300000000000002002010ffffffff01ffff00020101f4",
        ),
        (
            {BasicTag.DHW_POWER: False},
            "aa18c300000000000002002010ffffffff01ffff00020100f5",
        ),
        (
            {BasicTag.ZONE1_TEMPERATURE: 33},
            "aa19c300000000000002002010ffffffff01ffff000402014aa6",
        ),
        (
            {BasicTag.ZONE1_POWER: False},
            "aa18c300000000000002002010ffffffff01ffff00000100f7",
        ),
    ],
)
def test_set_matches_vendor_lua(
    values: dict[BasicTag, bool | float | int],
    expected: str,
) -> None:
    """Literal packets were generated independently by the recovered vendor Lua."""
    assert MessageSet2010(values).serialize().hex() == expected


@pytest.mark.parametrize("value", [-1, float("nan"), float("inf"), 3276.7, 3276.69])
def test_invalid_temperature(value: float) -> None:
    """Reject values that cannot represent a valid target."""
    with pytest.raises(ValueError, match="temperature"):
        MessageSet2010({BasicTag.DHW_TEMPERATURE: value})


@pytest.mark.parametrize(
    "values",
    [{}, {99: True}, {BasicTag.DHW_POWER: "false"}, {BasicTag.MODE: 99}],
)
def test_invalid_controls(values: dict[Any, Any]) -> None:
    """Never silently coerce invalid controls into dangerous defaults."""
    with pytest.raises(ValueError, match=r"."):
        MessageSet2010(values)


def test_real_query_reply() -> None:
    """A synchronous query now exposes the actual controller state."""
    response = MessageC3Response(QUERY_REPLY, model="17100007")
    assert response.zone1_power is True
    assert response.zone2_power is None  # ff means invalid, not false.
    assert response.dhw_power is True
    assert response.mode == 3
    assert response.dhw_target_temp == 48
    assert response.room_target_temp == 24
    assert response.tank_actual_temperature == 43.3
    assert response.outdoor_temperature == 9
    assert response.dhw_temp_min == 20
    assert response.dhw_temp_max == 60
    assert response.quintuple_arrays["zone_target_temp"] == {0: 33}


def test_device_query_and_targets() -> None:
    """Translate water/room modes and limits into the existing HA-facing attributes."""
    d = device()
    assert len(d.build_query()) == 6
    status = d.process_message(QUERY_REPLY)
    assert status[A.target_temperature] == [33, 25]
    assert status[A.temperature_min][0] == 25
    assert status[A.temperature_max][0] == 55
    assert d.attributes[A.zone1_water_temp_mode] is True
    assert d.attributes[A.zone1_room_temp_mode] is False
    assert d._quintuple_ready is True


def test_controls_wait_for_status() -> None:
    """Prevent the old default room-temperature mode from selecting the wrong field."""
    d = device()
    with pytest.raises(ValueError, match="first 0x2010"):
        d.set_attribute(A.dhw_power, True)
    with pytest.raises(ValueError, match="first 0x2010"):
        d.set_target_temperature(33, None, 0)


@pytest.mark.parametrize(
    ("attr", "tag", "value"),
    [
        (A.zone1_power, BasicTag.ZONE1_POWER, False),
        (A.zone2_power, BasicTag.ZONE2_POWER, False),
        (A.dhw_power, BasicTag.DHW_POWER, True),
        (A.zone1_curve, BasicTag.ZONE1_CURVE, True),
        (A.zone2_curve, BasicTag.ZONE2_CURVE, False),
        (A.fast_dhw, BasicTag.FAST_DHW, True),
        (A.tbh, BasicTag.TANK_BOOSTER, False),
        (A.dhw_target_temp, BasicTag.DHW_TEMPERATURE, 48.5),
    ],
)
def test_attribute_routing(attr: A, tag: BasicTag, value: bool | float) -> None:
    """Every supported attribute writes only its own TLV."""
    d = device()
    d.process_message(QUERY_REPLY)
    d._attributes[A.double_zone] = True
    with patch.object(d, "build_send") as send:
        d.set_attribute(attr, value)
    assert (
        send.call_args.args[0].serialize() == MessageSet2010({tag: value}).serialize()
    )


def test_temperature_and_mode_routing() -> None:
    """Preserve half degrees and map HA auto (1) to vendor auto (5)."""
    d = device()
    d.process_message(QUERY_REPLY)
    d._attributes[A.double_zone] = True
    with patch.object(d, "build_send") as send:
        d.set_target_temperature(33.5, None, 0)
        assert (
            send.call_args.args[0].serialize()
            == MessageSet2010({BasicTag.ZONE1_TEMPERATURE: 33.5}).serialize()
        )
        d.set_mode(0, 1)
        assert (
            send.call_args.args[0].serialize()
            == MessageSet2010(
                {BasicTag.ZONE1_POWER: True, BasicTag.MODE: 5},
            ).serialize()
        )
        d.set_mode(0, 0)
        assert (
            send.call_args.args[0].serialize()
            == MessageSet2010(
                {BasicTag.ZONE1_POWER: False},
            ).serialize()
        )
        d.set_target_temperature(34, 3, 1)
        assert (
            send.call_args.args[0].serialize()
            == MessageSet2010(
                {
                    BasicTag.ZONE2_TEMPERATURE: 34,
                    BasicTag.ZONE2_POWER: True,
                    BasicTag.MODE: 3,
                },
            ).serialize()
        )
        d.set_target_temperature(34, 0, 1)
        assert (
            send.call_args.args[0].serialize()
            == MessageSet2010(
                {BasicTag.ZONE2_TEMPERATURE: 34, BasicTag.ZONE2_POWER: False},
            ).serialize()
        )


def test_sparse_ack_preserves_other_zone_and_refreshes_target() -> None:
    """A one-field reply must not reset other zones or power flags."""
    d = device()
    d.process_message(QUERY_REPLY)
    ack = frame(bytes.fromhex("002010ffffffff01ffff000402014f"))
    state = d.process_message(ack)
    assert state[A.target_temperature] == [33.5, 25]
    assert d.attributes[A.dhw_target_temp] == 48
    assert d.attributes[A.dhw_power] is True


def test_room_mode_and_cooling_limits() -> None:
    """Apply correct limits for cooling, auto and room-controlled zones."""
    d = device()
    d.process_message(QUERY_REPLY)
    d.process_message(frame(bytes.fromhex("002010ffffffff01ffff00030102")))
    assert d.attributes[A.temperature_max][0] == 25
    d.process_message(frame(bytes.fromhex("002010ffffffff01ffff00120101")))
    assert d.attributes[A.temperature_min][0] == 17
    assert d.attributes[A.temperature_max][0] == 30
    with patch.object(d, "build_send") as send:
        d.set_target_temperature(22.5, 1, 0)
    assert (
        send.call_args.args[0].serialize()
        == MessageSet2010(
            {
                BasicTag.ZONE1_TEMPERATURE: 22.5,
                BasicTag.ROOM_TEMPERATURE: 22.5,
                BasicTag.ZONE1_POWER: True,
                BasicTag.MODE: 5,
            },
        ).serialize()
    )


@pytest.mark.parametrize(
    "body",
    [
        b"",
        bytes(9),
        bytes.fromhex("002010ffffffff02ffff"),
        bytes.fromhex("002010ffffffff01ffff00"),
        bytes.fromhex("002010ffffffff01ffff00070201"),
        bytes.fromhex("002010ffffffff01ffff00070101"),
    ],
)
def test_malformed_bodies(body: bytes) -> None:
    """Malformed envelopes and TLVs cannot publish partial controls."""
    response = C3QuintupleBasicBody(bytearray(body))
    assert response.quintuple_basic is False
    assert not hasattr(response, "dhw_target_temp")


def test_unknown_tlv_and_invalid_temperature() -> None:
    """Skip unknown tags and unavailable probes without inventing values."""
    body = bytes.fromhex("002010ffffffff01ffff123401010007027fff000601ff")
    assert not C3QuintupleBasicBody(bytearray(body)).quintuple_basic
    body = bytes.fromhex("002010ffffffff01ffff123401010007027fff")
    response = C3QuintupleBasicBody(bytearray(body))
    assert response.quintuple_basic
    assert not hasattr(response, "dhw_target_temp")


def test_invalid_measured_temperatures_clear_stale_readings() -> None:
    """Unavailable probes publish None while invalid targets remain unchanged."""
    d = device()
    d.process_message(QUERY_REPLY)
    assert d.attributes[A.tank_actual_temperature] == 43.3
    assert d.attributes[A.outdoor_temperature] == 9
    status = d.process_message(
        frame(
            bytes.fromhex(
                "002010ffffffff01ffff002902ffff0034027fff0007027fff",
            ),
        ),
    )
    assert status[A.tank_actual_temperature] is None
    assert status[A.outdoor_temperature] is None
    assert status[A.temp_t4] is None
    assert d.attributes[A.dhw_target_temp] == 48


@pytest.mark.parametrize(
    ("raw", "code", "description"),
    [(0, 0, "No error"), (7, 7, "Unknown code (raw=7)"), (0xFF, None, None)],
)
def test_quintuple_error_code_description(
    raw: int,
    code: int | None,
    description: str | None,
) -> None:
    """Native error codes update both the numeric and human-readable state."""
    response = C3QuintupleBasicBody(
        bytearray.fromhex(f"002010ffffffff01ffff002a01{raw:02x}"),
    )
    assert response.error_code == code
    assert response.error_code_description == description


def test_signed_temperature() -> None:
    """The Lua's Temp type is signed two's-complement tenths."""
    body = bytes.fromhex("002010ffffffff01ffff003402ffce")
    assert C3QuintupleBasicBody(bytearray(body)).outdoor_temperature == -5


def test_ffff_temperature_sentinel_is_tank_only() -> None:
    """Tank FFFF is unavailable without hiding a valid generic -0.1 C value."""
    body = bytes.fromhex("002010ffffffff01ffff002902ffff003402ffff")
    response = C3QuintupleBasicBody(bytearray(body))
    assert response.tank_actual_temperature is None
    assert response.outdoor_temperature == -0.1


@pytest.mark.parametrize(
    "operation",
    [
        lambda d: d.set_attribute("not_a_control", True),
        lambda d: d.set_attribute(A.dhw_power, "false"),
        lambda d: d.set_attribute(A.dhw_target_temp, 90),
        lambda d: d.set_target_temperature(80, None, 0),
        lambda d: d.set_target_temperature(30, None, 2),
        lambda d: d.set_target_temperature(30, 8, 0),
        lambda d: d.set_mode(2, 3),
        lambda d: d.set_mode(0, 8),
        lambda d: d.set_mode(1, 3),
        lambda d: d.set_target_temperature(34, None, 1),
        lambda d: d.set_attribute(A.zone2_power, True),
    ],
)
def test_rejected_controls_never_send(
    operation: Callable[[MideaC3Device], None],
) -> None:
    """Unsupported operations must never use the legacy whole-state command."""
    d = device()
    d.process_message(QUERY_REPLY)
    with patch.object(d, "build_send") as send, pytest.raises(ValueError, match=r"."):
        operation(d)
    send.assert_not_called()


def test_schema_reaches_outdoor_field() -> None:
    """Guard offsets across the ASCII fields before tag 52."""
    assert 10 + sum(BASIC_SIZES[:52]) == 97


def test_unknown_reply_preserves_ready_state() -> None:
    """Unrelated replies do not clear known targets or readiness."""
    d = device()
    d.process_message(QUERY_REPLY)
    assert d.process_message(frame(bytes.fromhex("00ffff"))) == {}
    assert d.attributes[A.target_temperature][0] == 33


def full_status(changes: dict[int, bytes]) -> bytes:
    """Change specific vendor tags in an otherwise valid sequential reply."""
    body = bytearray(QUERY_REPLY[10:-1])
    for tag, value in changes.items():
        assert len(value) == BASIC_SIZES[tag]
        start = 10 + sum(BASIC_SIZES[:tag])
        body[start : start + len(value)] = value
    return frame(bytes(body), MessageType.query)


@pytest.mark.parametrize(
    ("first", "second", "expected_first", "expected_second"),
    [(5, 6, 5, 6), (0, 8, 0, 8), (255, 2, None, 2), (3, 255, 3, None)],
)
def test_curve_types_sequential(
    first: int,
    second: int,
    expected_first: int | None,
    expected_second: int | None,
) -> None:
    """Curve numbers are raw U8 values, not the existing enable flags."""
    assert 10 + sum(BASIC_SIZES[:45]) == 72
    assert 10 + sum(BASIC_SIZES[:46]) == 73
    d = device()
    status = d.process_message(
        full_status(
            {8: bytes(1), 9: bytes((1,)), 45: bytes((first,)), 46: bytes((second,))},
        ),
    )
    assert status[A.zone1_curve_type] == expected_first
    assert status[A.zone2_curve_type] == expected_second
    assert status[A.zone1_curve] is False
    assert status[A.zone2_curve] is True


def test_curve_types_sparse_and_invalid() -> None:
    """Sparse valid fields update only their own zone; malformed TLVs do not."""
    d = device()
    d.process_message(full_status({45: bytes((5,)), 46: bytes((2,))}))
    envelope = "002010ffffffff01ffff"
    status = d.process_message(
        frame(bytes.fromhex(envelope + "002d0106"), MessageType.query),
    )
    assert status[A.zone1_curve_type] == 6
    assert A.zone2_curve_type not in status
    assert d.attributes[A.zone2_curve_type] == 2

    status = d.process_message(frame(bytes.fromhex(envelope + "002e01ff")))
    assert status[A.zone2_curve_type] is None
    assert d.attributes[A.zone1_curve_type] == 6
    for malformed in ("002d020005", "002d0107002e0100ff", "002e01"):
        status = d.process_message(frame(bytes.fromhex(envelope + malformed)))
        assert A.zone1_curve_type not in status
        assert A.zone2_curve_type not in status
    assert d.attributes[A.zone1_curve_type] == 6
    assert d.attributes[A.zone2_curve_type] is None


@pytest.mark.parametrize("model", ["17100003", "171000AU", "171H120F"])
def test_curve_types_other_models_unchanged(model: str) -> None:
    """Do not decode these model-specific curve numbers on other models."""
    response = MessageC3Response(
        full_status({45: bytes((5,)), 46: bytes((2,))}),
        model=model,
    )
    assert not hasattr(response, "zone1_curve_type")
    assert not hasattr(response, "zone2_curve_type")


def test_selectors_alone_cannot_enable_controls() -> None:
    """Mode/type TLVs must not authorize constructor temperature defaults."""
    d = device()
    d.process_message(frame(bytes.fromhex("002010ffffffff01ffff0003010300120100")))
    assert not d._quintuple_ready
    assert d.attributes[A.temperature_min][0] is None
    with (
        patch.object(d, "build_send") as send,
        pytest.raises(ValueError, match="first 0x2010"),
    ):
        d.set_target_temperature(33, None, 0)
    send.assert_not_called()


@pytest.mark.parametrize(
    ("mode", "water_type", "limit_tag"),
    [
        (3, 0, 29),
        (3, 0, 30),
        (2, 0, 31),
        (2, 0, 32),
        (5, 0, 31),
        (3, 1, 37),
        (3, 1, 38),
    ],
)
def test_full_reply_clears_selected_limits(
    mode: int,
    water_type: int,
    limit_tag: int,
) -> None:
    """An unavailable active limit revokes readiness and clears derived bounds."""
    d = device()
    d.process_message(QUERY_REPLY)
    assert bool(d._quintuple_ready)
    d.process_message(
        full_status(
            {
                3: bytes((mode,)),
                18: bytes((water_type,)),
                28: b"\x01",
                limit_tag: b"\x7f\xff",
            },
        ),
    )
    assert not bool(d._quintuple_ready)
    bounds = [d.attributes[A.temperature_min][0], d.attributes[A.temperature_max][0]]
    assert None in bounds
    with (
        patch.object(d, "build_send") as send,
        pytest.raises(ValueError, match="first 0x2010"),
    ):
        d.set_target_temperature(25, None, 0)
    send.assert_not_called()
    d.process_message(QUERY_REPLY)
    assert d._quintuple_ready


def test_sparse_ack_preserves_omitted_limits_and_clears_explicit_sentinel() -> None:
    """An omitted zone is preserved; an explicitly unavailable limit is not."""
    d = device()
    d.process_message(QUERY_REPLY)
    second = d.attributes[A.zone_heating_temp_max][1]
    d.process_message(frame(bytes.fromhex("002010ffffffff01ffff001d020226")))
    assert d.attributes[A.zone_heating_temp_max] == [55, second]
    assert d._quintuple_ready
    d.process_message(frame(bytes.fromhex("002010ffffffff01ffff001d027fff")))
    assert d.attributes[A.zone_heating_temp_max] == [None, second]
    assert not d._quintuple_ready


@pytest.mark.parametrize("tag", [39, 40])
def test_unknown_dhw_limits_block_temperature_writes(tag: int) -> None:
    """DHW cannot reuse default or stale limits when the controller clears them."""
    d = device()
    d.process_message(QUERY_REPLY)
    d.process_message(full_status({tag: b"\x7f\xff"}))
    with (
        patch.object(d, "build_send") as send,
        pytest.raises(ValueError, match="limits"),
    ):
        d.set_attribute(A.dhw_target_temp, 49)
    send.assert_not_called()


@pytest.mark.parametrize("tag", [3, 18])
def test_invalid_selectors_clear_readiness(tag: int) -> None:
    """Unknown modes and temperature types cannot retain prior write readiness."""
    d = device()
    d.process_message(QUERY_REPLY)
    d.process_message(full_status({tag: b"\xff"}))
    assert not d._quintuple_ready
    assert d.attributes[A.temperature_min][0] is None


def test_auto_mode_requires_reported_actual_mode() -> None:
    """Unavailable auto selection cannot silently select the heating defaults."""
    d = device()
    d.process_message(full_status({3: b"\x05", 28: b"\xff"}))
    assert not d._quintuple_ready


@pytest.mark.parametrize("tag", [31, 32])
def test_mode_change_checks_destination_limits(tag: int) -> None:
    """A valid current heating range does not authorize unknown cooling limits."""
    d = device()
    d.process_message(full_status({tag: b"\x7f\xff"}))
    assert d._quintuple_ready  # Heating's own limits are still valid.
    with (
        patch.object(d, "build_send") as send,
        pytest.raises(ValueError, match="limits"),
    ):
        d.set_target_temperature(20, 2, 0)
    send.assert_not_called()


def test_mode_change_rejects_target_outside_destination_range() -> None:
    """A 33 C heating target cannot be reused for cooling, whose upper bound is 25."""
    d = device()
    d.process_message(QUERY_REPLY)
    with (
        patch.object(d, "build_send") as send,
        pytest.raises(ValueError, match="limits"),
    ):
        d.set_target_temperature(33, 2, 0)
    send.assert_not_called()


@pytest.mark.parametrize(
    ("lower", "upper"),
    [(None, 55), (25, None), (55, 25), (float("nan"), 55), (25, float("inf"))],
)
def test_unusable_limit_pairs(lower: float | None, upper: float | None) -> None:
    """Reject missing, inverted and non-finite limits."""
    assert not device()._valid_quintuple_limits(lower, upper)


def test_both_configured_zones_require_limits() -> None:
    """Readiness includes the second zone only when reported as configured."""
    d = device()
    d.process_message(full_status({17: b"\x01", 33: b"\x7f\xff"}))
    assert not d._quintuple_ready


@pytest.mark.parametrize(
    "invalid_status",
    [
        frame(bytes.fromhex("002010ffffffff01ffff001101ff")),
        full_status({17: b"\xff"}),
    ],
)
def test_invalid_double_zone_revokes_zone2_controls(invalid_status: bytes) -> None:
    """An explicit invalid capability must not retain stale zone-2 authorization."""
    d = device()
    d.process_message(full_status({17: b"\x01"}))
    assert d.attributes[A.double_zone] is True
    d.process_message(invalid_status)
    assert d.attributes[A.double_zone] is None
    with (
        patch.object(d, "build_send") as send,
        pytest.raises(ValueError, match="Zone 2"),
    ):
        d.set_attribute(A.zone2_power, True)
    send.assert_not_called()


ENERGY_REPLY = bytes.fromhex(
    "aa9bc300000000000003002f12ff1cffff00ffff02ffffffff0258020b006b00"
    "000230000364c000030ffc0002ed380000ad0c00008e30000001f60000000000"
    "0000000000000000000000000054c400003e8000001edc00000113000002bc00"
    "0001f40000012c000000e90000157c00001068000007d000000113000054c400"
    "003e8000001edc00000113000054c400003e8000001edc0000011312",
)
EXPECTED = {
    "instant_power0": 1070,
    "instant_renew_power0": 5230,
    "current_unit_capacity": 6,
    "total_energy_consumption": 443,
    "total_produced_energy": 2224,
}


def test_energy_query_matches_vendor_lua() -> None:
    """The read-only query exactly matches vendor jsonToData output."""
    assert (
        MessageQuery2F12().serialize().hex()
        == "aa14c300000000000003002f12ffffffff00ffffeb"
    )


@pytest.mark.parametrize("kind", [MessageType.query, MessageType.notify1])
def test_real_energy_reply(kind: MessageType) -> None:
    """Live reply gives kW heat, watts electricity and kWh totals."""
    packet = bytearray(ENERGY_REPLY)
    packet[9] = kind
    response = MessageC3Response(bytes(packet), model="17100007")
    assert response.quintuple_energy is True
    for name, value in EXPECTED.items():
        assert getattr(response, name) == value
    d = device()
    status = d.process_message(bytes(packet))
    for name, value in EXPECTED.items():
        assert status[name] == value
        assert d.attributes[A(name)] == value
    assert d._quintuple_ready is False  # Energy is not basic control status.


@pytest.mark.parametrize(
    ("tag", "width", "name", "expected"),
    [
        (2, 2, "current_unit_capacity", 0.35),
        (3, 2, "instant_renew_power0", 350),
        (4, 2, "instant_power0", 350),
        (6, 4, "total_produced_energy", 0.35),
        (9, 4, "total_energy_consumption", 0.35),
    ],
)
def test_fractional_energy_precision(
    tag: int,
    width: int,
    name: str,
    expected: float,
) -> None:
    """Raw 35 must yield 0.35, not reciprocal multiplication's float artifact."""
    body = bytearray.fromhex("002f12ffffffff01ffff")
    body.extend(tag.to_bytes(2, "big") + bytes((width,)) + (35).to_bytes(width, "big"))
    parsed = C3QuintupleEnergyBody(body)
    assert getattr(parsed, name) == expected


@pytest.mark.parametrize(
    ("model", "kind"),
    [("17100003", MessageType.query), ("17100007", MessageType.set)],
)
def test_energy_dispatch_is_restricted(model: str, kind: MessageType) -> None:
    """Never reinterpret other models or control acknowledgements as energy."""
    response = MessageC3Response(frame(ENERGY_REPLY[10:-1], kind), model=model)
    assert not hasattr(response, "quintuple_energy")


@pytest.mark.parametrize(("fill", "expected"), [(0, 0), (255, None)])
def test_zero_and_unavailable(fill: int, expected: int | None) -> None:
    """Invalid counters clear the current state; genuine zeros remain numeric."""
    body = bytearray(ENERGY_REPLY[10:-1])
    body[10:] = bytes([fill]) * (len(body) - 10)
    response = C3QuintupleEnergyBody(body)
    for name in EXPECTED:
        assert getattr(response, name) == expected


def test_sparse_energy_and_malformed_tlv() -> None:
    """Partial updates preserve unrelated counters; malformed TLVs are atomic."""
    d = device()
    d.process_message(ENERGY_REPLY)
    envelope = bytes.fromhex("002f12ffffffff01ffff")
    d.process_message(
        frame(envelope + bytes.fromhex("0004020000"), MessageType.notify1),
    )
    assert d.attributes[A.instant_power0] == 0
    assert d.attributes[A.total_produced_energy] == 2224
    for tail in ["00", "00040200", "00040100", "000402006b00060200"]:
        parsed = C3QuintupleEnergyBody(bytearray(envelope + bytes.fromhex(tail)))
        assert parsed.quintuple_energy is False
        assert not hasattr(parsed, "instant_power0")
    unknown = C3QuintupleEnergyBody(bytearray(envelope + bytes.fromhex("ffff0100")))
    assert unknown.quintuple_energy is False


@pytest.mark.parametrize("length", [0, 9, 10, 48])
def test_truncated_energy(length: int) -> None:
    """Short sequential blocks must not produce plausible-looking power."""
    parsed = C3QuintupleEnergyBody(bytearray(ENERGY_REPLY[10:-1][:length]))
    assert parsed.quintuple_energy is False
    assert not hasattr(parsed, "instant_power0")


def test_minimum_energy_and_unknown_format() -> None:
    """A complete core block is enough; unsupported encodings are ignored."""
    body = bytearray(ENERGY_REPLY[10:-1][:49])
    assert C3QuintupleEnergyBody(body).instant_power0 == 1070
    body[7] = 2
    assert C3QuintupleEnergyBody(body).quintuple_energy is False


def test_other_telemetry_cannot_overwrite_energy() -> None:
    """Do not mix legacy raw counters/capacity with the authoritative 2F12 table."""
    d = device()
    d.process_message(QUERY_REPLY)
    d.process_message(ENERGY_REPLY)
    body = bytearray.fromhex("002f10ff1cffff00ffff") + bytearray(180)
    body[60:64] = bytes.fromhex("00000051")
    status = d.process_message(frame(bytes(body), MessageType.notify1))
    for name, value in EXPECTED.items():
        assert name not in status
        assert d.attributes[A(name)] == value
    assert "comp_run_freq" in status


FIXTURES = Path(__file__).parents[2] / "responses"
RESPONSES = json.loads((FIXTURES / "c3-17100007.json").read_text())["responses"]
WRITES = json.loads((FIXTURES / "c3-17100007-writes.json").read_text())


@pytest.mark.parametrize("record", RESPONSES, ids=lambda r: r["table"])
def test_vendor_decoded_curated_values(record: dict[str, Any]) -> None:
    """Sanitized packet layouts retain independently decoded, distinct field values."""
    d = device()
    status = d.process_message(bytes.fromhex(record["frame"]))
    for key, expected in record["expected"].items():
        assert status[key] == expected, key
        assert d.attributes[A(key)] == expected, key
    assert not any(str(key).startswith("c3_") for key in d.attributes)
    assert len(json.dumps(d.attributes).encode()) < 16384


def test_curated_attributes_do_not_replace_power_flags() -> None:
    """DHW electrical kW is separate from the DHW on/off boolean."""
    d = device()
    d.process_message(QUERY_REPLY)
    for record in RESPONSES:
        d.process_message(bytes.fromhex(record["frame"]))
    assert d.attributes[A.dhw_power] is True
    assert isinstance(d.attributes[A.dhw_power_consumption], float)
    assert len(FEATURE_ENERGY_ATTRIBUTES) == 56


@pytest.mark.parametrize("case", WRITES)
def test_native_settings_match_vendor(case: dict[str, Any]) -> None:
    """These literal packets came from the vendor encoder, not this implementation."""
    values = {S(key): value for key, value in case["values"].items()}
    assert MessageSetSettings(values).serialize().hex() == case["frame"]


@pytest.mark.parametrize(
    "values",
    [
        {},
        {"unknown": True},
        {S.ECO: True, S.SILENT_POWER: True},
        {S.ECO: "false"},
        {S.SILENT_LEVEL: "invalid"},
        {S.SILENT_LEVEL: True},
    ],
)
def test_setting_validation(values: dict[Any, Any]) -> None:
    """Never write unknown fields, multiple tables, or coerced switch values."""
    with pytest.raises(ValueError, match=r"."):
        MessageSetSettings(values)


def test_polling_and_independent_tracking() -> None:
    """Five recurring tables plus one rotating slow table limit polling volume."""
    d = device()
    slow_tables = set()
    kinds: set[str] = set()
    for _ in SLOW_TABLES:
        queries = d.build_query()
        assert len(queries) == 6
        assert int.from_bytes(queries[1].body[1:3], "big") in SLOW_TABLES
        assert [int.from_bytes(q.body[1:3], "big") for q in queries[3:6]] == list(
            ENERGY_TABLES,
        )
        slow_tables.add(int.from_bytes(queries[1].body[1:3], "big"))
        kinds.update(type(q).__name__ for q in queries)
    assert slow_tables == set(SLOW_TABLES)
    assert slow_tables == {*CAPABILITY_TABLES, *CONTROL_TABLES}
    assert len(kinds) == 9
    with pytest.raises(ValueError, match="Unknown"):
        MessageQueryTable(0xFFFF)


@pytest.mark.parametrize(
    ("command", "tw2_offset", "ta_offset"),
    [("20b0", 94, 102), ("2f10", 29, 37)],
)
def test_optional_temperature_capabilities_clear_stale_values(
    command: str,
    tw2_offset: int,
    ta_offset: int,
) -> None:
    """Tw2 and Ta require confirmed independent hardware capabilities."""
    d = device()
    telemetry = bytearray(ta_offset + 2)
    telemetry[1:3] = bytes.fromhex(command)
    telemetry[tw2_offset : tw2_offset + 2] = bytes.fromhex("0123")
    telemetry[ta_offset : ta_offset + 2] = bytes.fromhex("00d7")

    # Telemetry cannot establish whether these optional sensors are fitted.
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[A.temp_tw2] is None
    assert status[A.temp_ta] is None

    d.process_message(frame(bytes.fromhex("002010ffffffff01ffff00110101")))
    d.process_message(frame(bytes.fromhex("002080ffffffff01ffff000b0101")))
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[A.temp_tw2] == 29.1
    assert status[A.temp_ta] == 21.5

    # Turning either capability off explicitly clears its previously cached value.
    status = d.process_message(frame(bytes.fromhex("002010ffffffff01ffff00110100")))
    assert status[A.temp_tw2] is None
    assert d.attributes[A.temp_tw2] is None
    status = d.process_message(frame(bytes.fromhex("002080ffffffff01ffff000b0100")))
    assert status[A.temp_ta] is None
    assert d.attributes[A.temp_ta] is None

    # Later non-zero telemetry cannot resurrect sensors disabled by configuration.
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[A.temp_tw2] is None
    assert status[A.temp_ta] is None


@pytest.mark.parametrize(
    ("command", "offset", "attribute", "capability_tag"),
    [
        ("20b0", 104, A.temp_tb_t1, 30),
        ("20b0", 106, A.temp_tb_t2, 19),
        ("2f10", 137, A.temp_tb_t1, 30),
    ],
)
def test_buffer_temperature_capabilities_clear_stale_values(
    command: str,
    offset: int,
    attribute: A,
    capability_tag: int,
) -> None:
    """Buffer temperatures require their independent Lua 2080 probe flags."""
    d = device()
    telemetry = bytearray(offset + 2)
    telemetry[1:3] = bytes.fromhex(command)
    telemetry[offset : offset + 2] = bytes.fromhex("0123")
    capability = "002080ffffffff01ffff"

    # A non-sentinel temperature cannot prove that an optional probe is installed.
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[attribute] is None

    d.process_message(
        frame(bytes.fromhex(f"{capability}{capability_tag:04x}0101")),
    )
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[attribute] == 29.1

    # Invalid capability data preserves the last explicit confirmation.
    d.process_message(
        frame(bytes.fromhex(f"{capability}{capability_tag:04x}01ff")),
    )
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[attribute] == 29.1

    # Explicit disable clears the cached value and blocks later telemetry.
    status = d.process_message(
        frame(bytes.fromhex(f"{capability}{capability_tag:04x}0100")),
    )
    assert status[attribute] is None
    assert d.attributes[attribute] is None
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[attribute] is None


def test_reconnect_reconfirms_buffer_probes_before_accepting_temperatures() -> None:
    """A new connection does not reuse stale buffer-probe capabilities."""
    d = device()
    capability = "002080ffffffff01ffff00130101001e0101"
    d.process_message(frame(bytes.fromhex(capability)))
    telemetry = bytearray(108)
    telemetry[1:3] = bytes.fromhex("20b0")
    telemetry[104:106] = bytes.fromhex("0123")
    telemetry[106:108] = bytes.fromhex("00d7")
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[A.temp_tb_t1] == 29.1
    assert status[A.temp_tb_t2] == 21.5
    d.build_query()

    d.reset_init_query()

    assert d._tbt1_probe_enabled is None
    assert d._tbt2_probe_enabled is None
    assert int.from_bytes(d.build_query()[1].body[1:3], "big") == 0x2080
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[A.temp_tb_t1] is None
    assert status[A.temp_tb_t2] is None
    d.process_message(frame(bytes.fromhex(capability)))
    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))
    assert status[A.temp_tb_t1] == 29.1
    assert status[A.temp_tb_t2] == 21.5


def test_invalid_room_sensor_capability_preserves_last_confirmation() -> None:
    """An invalid 2080 value does not revoke a previously confirmed sensor."""
    d = device()
    d.process_message(frame(bytes.fromhex("002080ffffffff01ffff000b0101")))
    d.process_message(frame(bytes.fromhex("002080ffffffff01ffff000b01ff")))
    telemetry = bytearray(39)
    telemetry[1:3] = bytes.fromhex("2f10")
    telemetry[37:39] = bytes.fromhex("0000")

    status = d.process_message(frame(bytes(telemetry), MessageType.notify1))

    assert status[A.temp_ta] == 0.0


def test_reconnect_reconfirms_room_sensor_before_accepting_ta() -> None:
    """A new connection does not reuse a stale installer capability."""
    d = device()
    d.process_message(frame(bytes.fromhex("002080ffffffff01ffff000b0101")))
    telemetry = bytearray(39)
    telemetry[1:3] = bytes.fromhex("2f10")
    telemetry[37:39] = bytes.fromhex("00d7")
    assert (
        d.process_message(frame(bytes(telemetry), MessageType.notify1))[A.temp_ta]
        == 21.5
    )
    d.build_query()

    d.reset_init_query()

    assert int.from_bytes(d.build_query()[1].body[1:3], "big") == 0x2080
    assert (
        d.process_message(frame(bytes(telemetry), MessageType.notify1))[A.temp_ta]
        is None
    )
    d.process_message(frame(bytes.fromhex("002080ffffffff01ffff000b0101")))
    assert (
        d.process_message(frame(bytes(telemetry), MessageType.notify1))[A.temp_ta]
        == 21.5
    )


@pytest.mark.parametrize(("raw", "expected"), [(0, False), (1, True)])
def test_sequential_room_sensor_capability(raw: int, *, expected: bool) -> None:
    """Decode the official 2080 prefix without exposing installer settings."""
    body = bytearray.fromhex("002080ffffffff00ffff") + bytearray(11) + bytes((raw,))

    assert decode_table(body) == {"_room_sensor_enabled": expected}


def test_sequential_buffer_probe_capabilities_remain_private() -> None:
    """Decode Lua 2080 probe flags without exposing installer settings."""
    body = bytearray.fromhex("002080ffffffff00ffff") + bytearray(31)
    body[10 + 19] = 1
    body[10 + 30] = 1

    assert decode_table(body) == {
        "_room_sensor_enabled": False,
        "_tbt2_probe_enabled": True,
        "_tbt1_probe_enabled": True,
    }


@pytest.mark.parametrize(
    ("command", "first_offset", "second_offset", "names"),
    [
        ("2f10", 165, 169, (A.ibh1_total_run_time, A.ibh2_total_run_time)),
        (
            "20a0",
            58,
            62,
            (A.ibh1_total_run_time_20a0_raw, A.ibh2_total_run_time_20a0_raw),
        ),
    ],
)
def test_ibh_runtime_counters(
    command: str,
    first_offset: int,
    second_offset: int,
    names: tuple[A, A],
) -> None:
    """Keep independent raw counts and distinguish missing and invalid fields."""
    d = device()
    body = bytearray(second_offset + 4)
    body[1:3] = bytes.fromhex(command)
    body[first_offset : first_offset + 4] = bytes.fromhex("12345678")
    body[second_offset : second_offset + 4] = bytes.fromhex("00000000")
    status = d.process_message(frame(bytes(body), MessageType.query))
    assert status[names[0]] == 0x12345678
    assert status[names[1]] == 0

    body[first_offset : first_offset + 4] = bytes.fromhex("ffffffff")
    body[second_offset : second_offset + 4] = bytes.fromhex("01020304")
    status = d.process_message(frame(bytes(body[:-1]), MessageType.notify1))
    assert names[1] not in status
    assert d.attributes[names[1]] == 0
    if command == "2f10":
        assert status[names[0]] is None
    else:
        assert names[0] not in status
        assert d.attributes[names[0]] == 0x12345678

    status = d.process_message(frame(bytes(body), MessageType.notify1))
    assert status[names[0]] is None
    assert status[names[1]] == 0x01020304
    assert d.attributes[names[0]] is None
    assert d.attributes[names[1]] == 0x01020304


@pytest.mark.parametrize("command", ["2f10", "20a0"])
def test_ibh_runtime_ignores_set_replies(command: str) -> None:
    """Read-only counter updates must not come from settings acknowledgements."""
    d = device()
    body = bytearray(173)
    body[1:3] = bytes.fromhex(command)
    status = d.process_message(frame(bytes(body), MessageType.set))
    assert A.ibh1_total_run_time not in status
    assert A.ibh2_total_run_time not in status
    assert A.ibh1_total_run_time_20a0_raw not in status
    assert A.ibh2_total_run_time_20a0_raw not in status


def test_ibh_runtime_rejects_nonsequential_2f10() -> None:
    """A TLV or unknown format cannot supply fixed-offset 2F10 counters."""
    d = device()
    body = bytearray(173)
    body[1:3] = bytes.fromhex("2f10")
    for fmt in (1, 2):
        body[7] = fmt
        status = d.process_message(frame(bytes(body), MessageType.notify1))
        assert A.ibh1_total_run_time not in status
        assert A.ibh2_total_run_time not in status


def test_ibh_runtime_20a0_sparse_tlv() -> None:
    """Use the native atomic TLV parser for explicitly tagged raw counts."""
    d = device()
    envelope = "0020a0ffffffff01ffff"
    status = d.process_message(
        frame(bytes.fromhex(envelope + "00050412345678"), MessageType.query),
    )
    assert status[A.ibh1_total_run_time_20a0_raw] == 0x12345678
    assert A.ibh2_total_run_time_20a0_raw not in status
    status = d.process_message(
        frame(
            bytes.fromhex(envelope + "0005040000000000060401"),
            MessageType.query,
        ),
    )
    assert A.ibh1_total_run_time_20a0_raw not in status
    assert d.attributes[A.ibh1_total_run_time_20a0_raw] == 0x12345678


@pytest.mark.parametrize(
    ("model", "command", "fmt", "kind"),
    [
        ("17100007", "20b0", 1, MessageType.query),
        ("17100007", "20b0", 2, MessageType.notify1),
        ("17100007", "20b0", 0, MessageType.set),
        ("17100003", "20b0", 0, MessageType.notify1),
        ("171000AU", "20b0", 0, MessageType.query),
        ("17100007", "2f10", 0, MessageType.notify1),
    ],
)
def test_defrost_state_rejects_unverified_frames(
    model: str,
    command: str,
    fmt: int,
    kind: MessageType,
) -> None:
    """Only verified sequential 20B0 reports supply defrost state."""
    body = bytearray(92)
    body[1:3] = bytes.fromhex(command)
    body[7] = fmt
    body[59] = 1
    response = MessageC3Response(frame(bytes(body), kind), model=model)
    assert not hasattr(response, "defrost_state")


def test_defrost_state_is_independent_of_valve_output() -> None:
    """Expose the operating state without overwriting the valve attribute."""
    d = device()
    body = bytearray(92)
    body[1:3] = bytes.fromhex("20b0")
    body[59] = 1
    status = d.process_message(frame(bytes(body), MessageType.query))
    assert status[A.defrost_state] is True
    assert A.defrost_valve_on not in status
    assert d.attributes[A.defrost_valve_on] is None

    status = d.process_message(frame(bytes(body[:59]), MessageType.notify1))
    assert A.defrost_state not in status
    assert d.attributes[A.defrost_state] is True

    body[59] = 0xFF
    status = d.process_message(frame(bytes(body), MessageType.notify1))
    assert status[A.defrost_state] is None

    body[59] = 0
    status = d.process_message(frame(bytes(body), MessageType.notify1))
    assert status[A.defrost_state] is False
    assert d.attributes[A.defrost_state] is False


def test_sparse_invalid_and_partial_fields() -> None:
    """Sparse acknowledgements preserve untouched state and clear invalid readings."""
    d = device()
    d.process_message(QUERY_REPLY)
    envelope = "002050ffffffff01ffff"
    d.process_message(frame(bytes.fromhex(envelope + "0000010100010102")))
    assert d.attributes[A.silent_mode] is True
    assert d.attributes[A.silent_level] == "level_3"
    d.process_message(frame(bytes.fromhex(envelope + "00000100")))
    assert d.attributes[A.silent_level] == "off"
    d.process_message(frame(bytes.fromhex(envelope + "00000101")))
    assert d.attributes[A.silent_level] == "level_3"
    d.process_message(frame(bytes.fromhex(envelope + "000101ff")))
    assert d.attributes[A.silent_level] is None
    d.process_message(frame(bytes.fromhex(envelope + "000001ff")))
    assert d.attributes[A.silent_level] is None
    for raw in (
        "",
        "00",
        "00ffff00000000000000",
        "002050ffffffff00ffff00",
        envelope + "0000010100010100ff",
    ):
        assert decode_table(bytearray.fromhex(raw)) == {}
    assert decode_table(bytearray.fromhex(envelope + "00000102"))["silent_mode"] is None
    assert (
        decode_table(bytearray.fromhex(envelope + "00010103"))["_silent_level"] is None
    )
    assert decode_table(bytearray.fromhex(envelope + "000001ff"))["silent_mode"] is None
    # Mapped energy sentinel must not become zero or billions of kWh.
    assert (
        decode_table(bytearray.fromhex("002f12ffffffff01ffff001204ffffffff"))[
            "dhw_total_energy_consumption"
        ]
        is None
    )
    for message in (
        SimpleNamespace(body_type=ListTypes.X01, message_type=MessageType.query),
        SimpleNamespace(body_type=ListTypes.X00, message_type=MessageType.notify2),
    ):
        d._parse_features(cast("MessageC3Response", message))


def test_settings_wait_and_native_routes() -> None:
    """Native switches and the level select use the same atomic sparse protocol."""
    d = device()
    with pytest.raises(ValueError, match="first 0x2010"):
        d.set_attribute(A.eco_mode, True)
    d.process_message(QUERY_REPLY)
    assert d.silent_modes == ["off", "level_1", "level_2", "level_3"]
    with patch.object(d, "build_send") as send:
        for attr in (A.eco_mode, A.disinfect, A.silent_mode):
            d.set_attribute(attr, True)
            assert isinstance(send.call_args.args[0], MessageSetSettings)
        send.reset_mock()
        d.set_attribute(A.silent_level, "level_2")
        send.assert_called_once()
        assert send.call_args.args[0].body.hex().endswith("0000010100010101")
        d.set_attribute(A.silent_level, "off")
        assert send.call_args.args[0].body.hex().endswith("00000100")
    invalid_settings: list[tuple[A, bool | float | str]] = [
        (A.silent_level, "invalid"),
        (A.silent_level, 2.0),
        (A.eco_mode, "false"),
    ]
    for attr, value in invalid_settings:
        with pytest.raises(ValueError, match=r"."):
            d.set_attribute(attr, value)


class TestC3InstantPowerWatts:
    """instant_power0 is reported in W although the wire value is in 10 W units.

    On a 171H120F the X10 query and the 0x04/0x05 UP_UNITPARA notify carry the
    electrical input power as a raw u16 in units of 10 W (0.01 kW). A live unit
    in heating mode read raw 74 at idle and raw 199 to 223 under load, while
    its own total_energy_consumption counter rose about 2 kWh per hour, so the
    values only make sense as 740 W and 1990 to 2230 W.
    """

    def test_captured_notify_power_is_in_watts(self) -> None:
        """Test the Hyundai notify capture (33 Hz, raw 257) decodes to 2570 W."""
        response = MessageC3Response(
            bytes(
                TestC3UnitParaNotify.HEADER + TestC3UnitParaNotify.BODY + bytes([0x00]),
            ),
        )

        assert response.body_type == ListTypes.X05
        assert hasattr(response, "comp_run_freq")
        assert response.comp_run_freq == 33
        assert response.instant_power0 == 2570

    def test_captured_query_power_is_in_watts(self) -> None:
        """Test the Galmet X10 capture (17 Hz, raw 205) decodes to 2050 W."""
        response = MessageC3Response(
            bytes(
                TestC3LoadOutputHighByte.HEADER
                + TestC3LoadOutputHighByte.BODY
                + bytes([0x00]),
            ),
        )

        assert response.body_type == ListTypes.X10
        assert hasattr(response, "comp_run_freq")
        assert response.comp_run_freq == 17
        assert response.instant_power0 == 2050

    def test_notify_and_query_use_the_same_unit(self) -> None:
        """Test one raw value decodes identically in both bodies."""
        raw = 0x00DE  # 222, the reading seen at roughly 2 kWh per hour
        query = bytearray(TestC3LoadOutputHighByte.BODY)
        query[1 + 82 : 1 + 84] = raw.to_bytes(2, "big")
        notify = bytearray(TestC3UnitParaNotify.BODY)
        notify[1 + 48 : 1 + 50] = raw.to_bytes(2, "big")

        from_query = MessageC3Response(
            bytes(TestC3LoadOutputHighByte.HEADER + query + bytes([0x00])),
        )
        from_notify = MessageC3Response(
            bytes(TestC3UnitParaNotify.HEADER + notify + bytes([0x00])),
        )

        assert from_query.instant_power0 == 2220
        assert from_notify.instant_power0 == 2220

    def test_zero_power_stays_zero(self) -> None:
        """Test an idle reading of zero is not offset by the scaling."""
        body = bytearray(TestC3UnitParaNotify.BODY)
        body[1 + 48 : 1 + 50] = bytes(2)

        response = MessageC3Response(
            bytes(TestC3UnitParaNotify.HEADER + body + bytes([0x00])),
        )

        assert response.instant_power0 == 0


class TestC3171000AUMessages:
    """Test 171000AU 51-byte replies (T_0000_C3_171000AU_2024010201.lua)."""

    HEADER = bytes.fromhex("aa3dc300000000000004")  # notify1 auto-report

    @staticmethod
    def _response(body: bytearray, model: str = "171000AU") -> MessageC3Response:
        return MessageC3Response(
            bytes(TestC3171000AUMessages.HEADER + body + bytes([0x00])),
            model=model,
        )

    def test_basic_off_with_error_and_heaters(self) -> None:
        """Test mode off, raw error code and status/pump bits decode."""
        body = bytearray(51)
        body[0:6] = bytes([0x01, 0x01, 0x00, 0x3D, 0x4B, 0x2D])
        body[15] = 0x07
        body[16] = 0x61  # sterilize + ibh1 + ibh2, compressor off
        body[44:48] = bytes([0x01, 0x02, 0x00, 0x10])
        body[50] = 0x03

        response = self._response(body)

        assert response.dhw_power is False
        assert hasattr(response, "heat")
        assert response.heat is False
        assert response.dhw_target_temp == 26.0
        assert response.error_code == 7
        assert response.error_code_description == "Unknown code (raw=7)"
        assert response.compressor_on is False
        assert response.ibh1_on is True
        assert response.ibh2_on is True
        assert hasattr(response, "status_ibh")
        assert response.status_ibh is True
        assert hasattr(response, "disinfect_run")
        assert response.disinfect_run is True
        assert response.total_energy_consumption == 2.58
        assert response.comp_total_run_time == 0x10
        assert response.pump_o_running is True
        assert response.pump_s_running is True

    def test_run_para_unused_probe_is_none(self) -> None:
        """Test an 0xFF temperature byte decodes as not installed."""
        body = bytearray(51)
        body[0:2] = bytes([0x02, 0x01])
        body[22] = 0xFF
        body[25] = 0x3D
        body[26] = 0xFF

        response = self._response(body)

        assert response.temp_tw_in == 26.0
        assert response.tank_actual_temperature == 26.0
        assert response.temp_tw_out is None
        assert response.outdoor_temperature is None

    def test_other_models_keep_generic_parser(self) -> None:
        """Test a 51-byte X01 from another model does not use this decoder."""
        body = bytearray(51)
        body[0:4] = bytes([0x01, 0x01, 0x00, 0x3D])

        response = self._response(body, model="171H120F")

        assert not hasattr(response, "pump_o_running")

    @pytest.mark.parametrize(
        ("header", "body_type"),
        [
            ("aa3dc300000000000002", 0x02),  # SET reply that is not 0x01
            ("aa3dc300000000000006", 0x01),  # notify2, not a status reply
            ("aa3dc300000000000003", 0x09),  # query reply of another type
        ],
    )
    def test_other_51_byte_replies_skip_171000au_decoders(
        self,
        header: str,
        body_type: int,
    ) -> None:
        """Test 51-byte replies outside the Lua status/SET paths fall through."""
        body = bytearray(51)
        body[0:2] = bytes([body_type, 0x01])

        response = MessageC3Response(
            bytes(bytes.fromhex(header) + body + bytes([0x00])),
            model="171000AU",
        )

        assert not hasattr(response, "pump_o_running")
        assert not hasattr(response, "temp_tw_out")
