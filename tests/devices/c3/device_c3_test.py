"""Test C3 Device."""

from unittest.mock import patch

import pytest

from midealan.const import ProtocolVersion
from midealan.devices.c3 import (
    DeviceAttributes,
    MideaC3Device,
)
from midealan.devices.c3.message import (
    C3_X00_TELEMETRY_MODEL,
    C3DeviceMode,
    MessageQuery171000AURunPara,
    MessageQueryBasic,
    MessageQueryDiagnostic,
    MessageQueryDisinfect,
    MessageQueryECO,
    MessageQuerySilence,
)
from midealan.message import ListTypes, MessageBase, MessageQuestCustom, MessageType

# Real 51-byte 0x01 query reply captured from a 171000AU pool heat pump:
# modeValue=heat, tsValue=30 degC, t5sMax/Min=40/10 degC, compSta set.
C3_171000AU_X01_REPLY = (
    "aa3dc300000000000003010101414b2d3f370f23372528c00000802323281700640700"
    "280000002700000280000001400a8203c0005335df0047000001d5"
)
# Synthetic 51-byte 0x02 reply built from T_0000_C3_171000AU_2024010201.lua
# offsets: t4Temp=21, twinTemp=26, twoutTemp=28 degC (biased by +35),
# muteLev=1, mute flag set plus an unrelated bit 0x04 in byte 42.
C3_171000AU_X02_REPLY = (
    "aa3dc30000000000000302010000000000000000000000000000000000000000380000"
    "3d3f00000000000000000000000000000105000000000000000040"
)


class TestMideaC3Device:
    """Test Midea C3 Device."""

    device: MideaC3Device

    @pytest.fixture(autouse=True)
    def _setup_device(self) -> None:
        """Midea C3 Device setup."""
        self.device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="test_model",
            subtype=1,
            customize='{"temperature_step": 1}',
        )

    def test_initial_attributes(self) -> None:
        """Test initial attributes."""
        assert self.device.attributes[DeviceAttributes.zone1_power] is False
        assert self.device.attributes[DeviceAttributes.zone2_power] is False
        assert self.device.attributes[DeviceAttributes.dhw_power] is False
        assert self.device.attributes[DeviceAttributes.zone1_curve] is False
        assert self.device.attributes[DeviceAttributes.zone2_curve] is False
        assert self.device.attributes[DeviceAttributes.disinfect] is False
        assert self.device.attributes[DeviceAttributes.fast_dhw] is False
        assert self.device.attributes[DeviceAttributes.zone_temp_type] == [False, False]
        assert self.device.attributes[DeviceAttributes.zone1_room_temp_mode] is False
        assert self.device.attributes[DeviceAttributes.zone2_room_temp_mode] is False
        assert self.device.attributes[DeviceAttributes.zone1_water_temp_mode] is False
        assert self.device.attributes[DeviceAttributes.zone2_water_temp_mode] is False
        assert self.device.attributes[DeviceAttributes.silent_mode] is False
        assert self.device.attributes[DeviceAttributes.silent_level] == "off"
        assert self.device.attributes[DeviceAttributes.eco_mode] is False
        assert self.device.attributes[DeviceAttributes.tbh] is False
        assert self.device.attributes[DeviceAttributes.mode] == 1
        assert self.device.attributes[DeviceAttributes.mode_auto] == 1
        assert self.device.attributes[DeviceAttributes.zone_target_temp] == [25, 25]
        assert self.device.attributes[DeviceAttributes.dhw_target_temp] == 25
        assert self.device.attributes[DeviceAttributes.room_target_temp] == 30
        assert self.device.attributes[DeviceAttributes.zone_heating_temp_max] == [
            55,
            55,
        ]
        assert self.device.attributes[DeviceAttributes.zone_heating_temp_min] == [
            25,
            25,
        ]
        assert self.device.attributes[DeviceAttributes.zone_cooling_temp_max] == [
            25,
            25,
        ]
        assert self.device.attributes[DeviceAttributes.zone_cooling_temp_min] == [5, 5]
        assert self.device.attributes[DeviceAttributes.room_temp_max] == 60
        assert self.device.attributes[DeviceAttributes.room_temp_min] == 34
        assert self.device.attributes[DeviceAttributes.dhw_temp_max] == 60
        assert self.device.attributes[DeviceAttributes.dhw_temp_min] == 20
        assert self.device.attributes[DeviceAttributes.tank_actual_temperature] is None
        assert self.device.attributes[DeviceAttributes.target_temperature] == [25, 25]
        assert self.device.attributes[DeviceAttributes.temperature_max] == [0, 0]
        assert self.device.attributes[DeviceAttributes.temperature_min] == [0, 0]
        assert self.device.attributes[DeviceAttributes.total_energy_consumption] is None
        assert self.device.attributes[DeviceAttributes.status_heating] is None
        assert self.device.attributes[DeviceAttributes.status_dhw] is None
        assert self.device.attributes[DeviceAttributes.status_tbh] is None
        assert self.device.attributes[DeviceAttributes.status_ibh] is None
        assert self.device.attributes[DeviceAttributes.total_produced_energy] is None
        assert self.device.attributes[DeviceAttributes.outdoor_temperature] is None
        assert self.device.attributes[DeviceAttributes.error_code] == 0
        assert self.device.attributes[DeviceAttributes.remote_onoff] is None
        assert self.device.attributes[DeviceAttributes.heat] is None
        assert self.device.attributes[DeviceAttributes.cool] is None
        assert self.device.attributes[DeviceAttributes.dhw] is None
        assert self.device.attributes[DeviceAttributes.double_zone] is None
        assert self.device.attributes[DeviceAttributes.room_thermal_support] is None
        assert self.device.attributes[DeviceAttributes.room_thermal_state] is None
        assert self.device.attributes[DeviceAttributes.time_set] is None
        assert self.device.attributes[DeviceAttributes.holiday_on] is None
        assert self.device.attributes[DeviceAttributes.tbh_control] is None
        assert self.device.attributes[DeviceAttributes.sys_energy_ana_en] is None
        assert self.device.attributes[DeviceAttributes.hmi_energy_ana_set_en] is None
        assert self.device.attributes[DeviceAttributes.status_cool] is None
        assert self.device.attributes[DeviceAttributes.zone1_temp_set] is None
        assert self.device.attributes[DeviceAttributes.zone2_temp_set] is None
        assert self.device.attributes[DeviceAttributes.t5s] is None
        assert self.device.attributes[DeviceAttributes.tas] is None
        assert self.device.attributes[DeviceAttributes.eco_function_state] is None
        assert self.device.attributes[DeviceAttributes.eco_timer_state] is None
        assert self.device.attributes[DeviceAttributes.disinfect_run] is None
        assert self.device.attributes[DeviceAttributes.disinfect_set_weekday] is None
        assert self.device.attributes[DeviceAttributes.disinfect_start_hour] is None
        assert self.device.attributes[DeviceAttributes.disinfect_start_minutes] is None
        assert self.device.attributes[DeviceAttributes.temp_t4] is None
        assert self.device.attributes[DeviceAttributes.temp_t5] is None
        assert self.device.attributes[DeviceAttributes.temp_ta] is None
        assert self.device.attributes[DeviceAttributes.temp_tw2] is None
        assert self.device.attributes[DeviceAttributes.temp_tb_t1] is None
        assert self.device.attributes[DeviceAttributes.temp_tb_t2] is None
        assert self.device.attributes[DeviceAttributes.temp_tsolar] is None
        assert self.device.attributes[DeviceAttributes.hydbox_subtype] is None
        assert self.device.attributes[DeviceAttributes.hydrobox_capacity] is None
        assert self.device.attributes[DeviceAttributes.machine_type] is None
        assert self.device.attributes[DeviceAttributes.odu_model] is None
        assert self.device.attributes[DeviceAttributes.dc_current] is None
        assert self.device.attributes[DeviceAttributes.idu_t1s1] is None
        assert self.device.attributes[DeviceAttributes.idu_t1s2] is None
        assert self.device.attributes[DeviceAttributes.water_flower] is None
        assert self.device.attributes[DeviceAttributes.water_pressure] is None
        assert self.device.attributes[DeviceAttributes.room_rel_hum] is None
        assert self.device.attributes[DeviceAttributes.current_unit_capacity] is None
        assert self.device.attributes[DeviceAttributes.instant_renew_power0] is None
        assert self.device.attributes[DeviceAttributes.dc_bus_voltage] is None
        assert self.device.attributes[DeviceAttributes.compressor_on] is None
        assert self.device.attributes[DeviceAttributes.comp_run_time] is None
        assert self.device.attributes[DeviceAttributes.fan_total_run_time] is None
        assert self.device.attributes[DeviceAttributes.pump_i_total_run_time] is None
        assert self.device.attributes[DeviceAttributes.pump_i_pwm] is None
        assert self.device.temperature_step == 1
        assert len(self.device.silent_modes) == 3

    def test_set_attribute(self) -> None:
        """Test set attribute."""
        with patch.object(self.device, "send_message_v2") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.zone1_power.value, True)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.zone1_power.value, False)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.eco_mode.value, True)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.disinfect.value, True)
            mock_build_send.assert_called()

            self.device.set_attribute(DeviceAttributes.silent_mode.value, True)
            mock_build_send.assert_called()

            self.device.set_attribute(
                DeviceAttributes.silent_level.value,
                "silent",
            )

    def test_build_query(self) -> None:
        """Test build query."""
        queries = self.device.build_query()
        assert len(queries) == 5
        assert isinstance(queries[0], MessageQueryBasic)
        assert isinstance(queries[1], MessageQueryDisinfect)
        assert isinstance(queries[2], MessageQuerySilence)
        assert isinstance(queries[3], MessageQueryECO)

    def test_build_query_171000au_uses_lua_queries(self) -> None:
        """Test 171000AU polls only queries its Lua defines as status reads."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )

        queries = device.build_query()

        assert [type(query) for query in queries] == [
            MessageQueryBasic,
            MessageQuery171000AURunPara,
        ]
        assert queries[1].serialize()[10:-1] == bytes([0x02])
        assert device.temperature_step == 1.0

    def test_171000au_51_byte_status_and_run_para(self) -> None:
        """Test real 171000AU 51-byte replies update DHW state and sensors."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=0,
            customize="",
        )

        status = device.process_message(bytes.fromhex(C3_171000AU_X01_REPLY))
        run_para = device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        assert status["dhw_power"] is True
        assert status["dhw_target_temp"] == 30.0
        assert status["dhw_temp_max"] == 40.0
        assert status["dhw_temp_min"] == 10.0
        assert status["zone1_power"] is False
        assert status["compressor_on"] is True
        assert status["error_code"] == 0
        assert status["total_energy_consumption"] == 137.91
        assert run_para["tank_actual_temperature"] == 26.0
        assert run_para["temp_tw_out"] == 28.0
        assert run_para["outdoor_temperature"] == 21.0
        assert device.attributes[DeviceAttributes.tank_actual_temperature] == 26.0

    @staticmethod
    def _171000au_device() -> MideaC3Device:
        return MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=0,
            customize="",
        )

    def test_171000au_set_waits_for_run_parameters(self) -> None:
        """Test no SET is sent until both 0x01 and 0x02 replies are known."""
        device = self._171000au_device()
        device.process_message(bytes.fromhex(C3_171000AU_X01_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp, 31)

        send_command.assert_not_called()

    def test_171000au_set_target_echoes_settings(self) -> None:
        """Test a target write changes tsValue only and echoes other settings."""
        device = self._171000au_device()
        device.process_message(bytes.fromhex(C3_171000AU_X01_REPLY))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))
        status = bytes.fromhex(C3_171000AU_X01_REPLY)[10:-1]

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp, 31)

        send_command.assert_called_once()
        cmd_type, body = send_command.call_args.args
        assert cmd_type == MessageType.set
        assert len(body) == 51
        assert body[:4] == bytes([0x01, 0x01, 0x01, 31 + 35])
        assert body[4:10] == status[18:24]
        assert body[10:15] == status[26:31]
        assert body[15] == 0x01
        assert body[16] == 0x01
        assert body[17] == status[24]
        assert body[18] == status[25]
        assert body[19:] == bytes(32)

    def test_171000au_set_target_is_clamped(self) -> None:
        """Test a target outside t5sMin..t5sMax is clamped."""
        device = self._171000au_device()
        device.process_message(bytes.fromhex(C3_171000AU_X01_REPLY))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp, 99)
            device.set_attribute(DeviceAttributes.dhw_target_temp, 2)

        assert send_command.call_args_list[0].args[1][3] == 40 + 35
        assert send_command.call_args_list[1].args[1][3] == 10 + 35

    def test_171000au_set_power_restores_last_mode(self) -> None:
        """Test power off sends mode off and power on restores the last mode."""
        device = self._171000au_device()
        cool_status = bytearray.fromhex(C3_171000AU_X01_REPLY)
        cool_status[12] = 0x03  # modeValue = cool
        device.process_message(bytes(cool_status))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_power, False)
            device.set_attribute(DeviceAttributes.dhw_power, True)
            device.set_attribute(DeviceAttributes.tbh, True)

        assert send_command.call_count == 2
        assert send_command.call_args_list[0].args[1][2] == 0x00
        assert send_command.call_args_list[1].args[1][2] == 0x03

    def test_171000au_power_on_defaults_to_heat(self) -> None:
        """Test power on from an off status uses heat; other replies are ignored."""
        device = self._171000au_device()
        off_status = bytearray.fromhex(C3_171000AU_X01_REPLY)
        off_status[12] = 0x00  # modeValue = off
        device.process_message(bytes(off_status))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))
        other = bytearray(10 + 51 + 1)
        other[0:10] = bytes.fromhex("aa3dc300000000000003")
        other[10:12] = bytes([0x09, 0x01])
        device.process_message(bytes(other))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_power, True)

        assert send_command.call_args.args[1][2] == 0x01

    def test_171000au_early_ack_remembers_mode(self) -> None:
        """Test an active SET ack is remembered before the first status."""
        device = self._171000au_device()
        device.process_message(self._171000au_ack(0x03, 31))
        off_status = bytearray.fromhex(C3_171000AU_X01_REPLY)
        off_status[12] = 0x00
        device.process_message(bytes(off_status))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_power, True)

        assert send_command.call_args.args[1][2] == 0x03

    def test_171000au_rapid_writes_keep_pending_mode(self) -> None:
        """Test a target write after power-off keeps the pending OFF mode."""
        device = self._171000au_device()
        device.process_message(bytes.fromhex(C3_171000AU_X01_REPLY))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_power, False)
            device.set_attribute(DeviceAttributes.dhw_target_temp, 33)

        assert send_command.call_args_list[0].args[1][2] == 0x00
        assert send_command.call_args_list[1].args[1][2] == 0x00
        assert send_command.call_args_list[1].args[1][3] == 33 + 35

    def test_171000au_pending_values_clear_on_matching_replies(self) -> None:
        """Test matching SET and status replies clear pending write values."""
        device = self._171000au_device()
        invalid_ack = bytearray(self._171000au_ack(0x01, 31))
        invalid_ack[10] = 0x02
        device.process_message(bytes(invalid_ack))
        device.process_message(bytes.fromhex(C3_171000AU_X01_REPLY))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp, 33)
        device.process_message(self._171000au_ack(0x01, 33))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp, 32)
        matching_status = bytearray.fromhex(C3_171000AU_X01_REPLY)
        matching_status[12] = 0x01
        matching_status[13] = 32 + 35
        device.process_message(bytes(matching_status))

        assert send_command.call_args.args[1][3] == 32 + 35

    def test_171000au_set_ack_updates_mode_and_target(self) -> None:
        """Test the SET reply applies only modeValue and tsValue."""
        device = self._171000au_device()
        device.process_message(bytes.fromhex(C3_171000AU_X01_REPLY))
        ack = bytearray(10 + 51 + 1)
        ack[0:10] = bytes.fromhex("aa3dc300000000000002")
        ack[10:14] = bytes([0x01, 0x01, 0x00, 32 + 35])
        ack[14] = 0x23  # ptcTemp in the SET layout, not t5sMax

        status = device.process_message(bytes(ack))

        assert status["dhw_power"] is False
        assert status["dhw_target_temp"] == 32.0
        assert "dhw_temp_max" not in status
        assert device.attributes[DeviceAttributes.dhw_temp_max] == 40.0

    @pytest.mark.parametrize(
        ("mode", "expected"),
        [(0x02, 0x02), (0x04, 0x04), (0x07, 0x01)],
    )
    def test_171000au_power_on_restores_any_active_mode(
        self,
        mode: int,
        expected: int,
    ) -> None:
        """Test DHW/water-pump modes are restored; unknown modes are ignored."""
        device = self._171000au_device()
        status = bytearray.fromhex(C3_171000AU_X01_REPLY)
        status[12] = mode
        device.process_message(bytes(status))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_power, True)

        assert send_command.call_args.args[1][2] == expected

    @staticmethod
    def _171000au_ack(mode: int, target: int) -> bytes:
        ack = bytearray(10 + 51 + 1)
        ack[0:10] = bytes.fromhex("aa3dc300000000000002")
        ack[10:14] = bytes([0x01, 0x01, mode, target + 35])
        return bytes(ack)

    def test_171000au_ack_updates_cache_for_next_write(self) -> None:
        """Test a SET ack's mode/target are reused by the next write."""
        device = self._171000au_device()
        device.process_message(bytes.fromhex(C3_171000AU_X01_REPLY))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))
        status = bytes.fromhex(C3_171000AU_X01_REPLY)[10:-1]
        device.process_message(self._171000au_ack(0x00, 30))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp, 33)
        body = send_command.call_args.args[1]
        assert body[2] == 0x00  # stays off
        assert body[3] == 33 + 35
        assert body[4:10] == status[18:24]  # other settings still echoed

        device.process_message(self._171000au_ack(0x03, 33))
        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_power, False)
            device.set_attribute(DeviceAttributes.dhw_power, True)
        assert send_command.call_args_list[0].args[1][3] == 33 + 35
        assert send_command.call_args_list[1].args[1][2] == 0x03

    def test_171000au_ack_before_status_is_ignored_for_cache(self) -> None:
        """Test a SET ack without a cached status does not create one."""
        device = self._171000au_device()
        device.process_message(self._171000au_ack(0x01, 31))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp, 31)

        send_command.assert_not_called()

    def test_171000au_other_message_types_do_not_update_cache(self) -> None:
        """Test 51-byte replies of other message types leave the cache alone."""
        device = self._171000au_device()
        notify2 = bytearray.fromhex(C3_171000AU_X01_REPLY)
        notify2[9] = MessageType.notify2
        device.process_message(bytes(notify2))
        device.process_message(bytes.fromhex(C3_171000AU_X02_REPLY))

        with patch.object(device, "send_command") as send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp, 31)

        send_command.assert_not_called()

    @pytest.mark.parametrize("model", ["17100003"])
    def test_build_query_short_models_add_diagnostic_poll(self, model: str) -> None:
        """Test supported short-protocol models poll X0D diagnostic data."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model=model,
            subtype=1,
            customize="",
        )

        queries = device.build_query()

        assert len(queries) == 6
        assert isinstance(queries[-1], MessageQueryDiagnostic)
        assert device.temperature_step == 1.0

    def test_build_query_17100007_uses_2010_protocol(self) -> None:
        """Test this model uses its confirmed query instead of legacy X01."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="17100007",
            subtype=1,
            customize="",
        )

        queries = device.build_query()

        assert len(queries) == 6
        assert queries[0].body == bytes.fromhex("002010ffffffff00ffff")
        assert queries[1].body == bytes.fromhex("002080ffffffff00ffff")
        assert queries[2].body == bytes.fromhex("002f12ffffffff00ffff")
        assert not any(isinstance(query, MessageQueryDiagnostic) for query in queries)
        assert device.temperature_step == 0.5

    def test_short_protocol_setpoint_uses_cached_x01_body(self) -> None:
        """Test 171000 SET mirrors the cached short X01 body."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )
        header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x03,
                MessageType.query,
            ],
        )
        body = bytearray(50)
        body[0] = ListTypes.X01
        body[2] = 0x02
        body[3] = 105
        body[4] = 105
        device.process_message(bytes(header + body + bytearray([0x00])))

        with patch.object(device, "send_command") as mock_send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp.value, 68.0)

        mock_send_command.assert_called_once()
        cmd_type, cmd_body = mock_send_command.call_args.args
        assert cmd_type == MessageType.set
        assert cmd_body[0] == ListTypes.X01
        assert cmd_body[3] == 103
        assert len(cmd_body) == 50

    def test_short_protocol_dhw_power_uses_cached_x01_body(self) -> None:
        """Test 171000 DHW power writes toggle the short-protocol power bit."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )
        header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x03,
                MessageType.query,
            ],
        )
        body = bytearray(50)
        body[0] = ListTypes.X01
        body[2] = 0x02
        body[4] = 105
        device.process_message(bytes(header + body + bytearray([0x00])))

        with patch.object(device, "send_command") as mock_send_command:
            device.set_attribute(DeviceAttributes.dhw_power.value, False)

        cmd_body = mock_send_command.call_args.args[1]
        assert cmd_body[2] == 0x00

    def test_short_protocol_dhw_power_on_uses_cached_x01_body(self) -> None:
        """Test 171000 DHW power-on writes set the short-protocol power bit."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )
        header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x03,
                MessageType.query,
            ],
        )
        body = bytearray(50)
        body[0] = ListTypes.X01
        body[4] = 105
        device.process_message(bytes(header + body + bytearray([0x00])))

        with patch.object(device, "send_command") as mock_send_command:
            device.set_attribute(DeviceAttributes.dhw_power.value, True)

        cmd_body = mock_send_command.call_args.args[1]
        assert cmd_body[2] == 0x02

    def test_short_protocol_unsupported_attribute_does_not_fall_through(
        self,
    ) -> None:
        """Test 171000 unsupported writes never use the standard SET layout."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )

        with (
            patch.object(device, "send_command") as mock_send_command,
            patch.object(device, "build_send") as mock_build_send,
        ):
            device.set_attribute(DeviceAttributes.zone1_power.value, True)
            device.set_attribute("unknown_attribute", True)

        mock_send_command.assert_not_called()
        mock_build_send.assert_not_called()

    def test_short_protocol_send_short_set_reports_unsupported_attr(self) -> None:
        """Test the short SET helper reports unsupported enum attributes."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )

        assert device._send_short_set(DeviceAttributes.zone1_power, True) is False

    def test_short_protocol_ignores_non_x01_cache_candidates(self) -> None:
        """Test 171000 cache ignores short bodies that are not X01 responses."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )
        header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x03,
                MessageType.query,
            ],
        )
        body = bytearray(52)
        body[0] = ListTypes.X0D
        device.process_message(bytes(header + body + bytearray([0x00])))

        with patch.object(device, "send_command") as mock_send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp.value, 68.0)

        mock_send_command.assert_not_called()

    def test_short_protocol_tbh_uses_cached_x01_body(self) -> None:
        """Test 171000 TBH writes toggle the observed short-protocol bit."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )
        header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x03,
                MessageType.query,
            ],
        )
        body = bytearray(50)
        body[0] = ListTypes.X01
        body[4] = 105
        device.process_message(bytes(header + body + bytearray([0x00])))

        with patch.object(device, "send_command") as mock_send_command:
            device.set_attribute(DeviceAttributes.tbh.value, True)

        cmd_body = mock_send_command.call_args.args[1]
        assert cmd_body[24] == 0x10

    def test_short_protocol_tbh_off_uses_cached_x01_body(self) -> None:
        """Test 171000 TBH off writes clear the observed short-protocol bit."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )
        header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x03,
                MessageType.query,
            ],
        )
        body = bytearray(50)
        body[0] = ListTypes.X01
        body[4] = 105
        body[24] = 0x10
        device.process_message(bytes(header + body + bytearray([0x00])))

        with patch.object(device, "send_command") as mock_send_command:
            device.set_attribute(DeviceAttributes.tbh.value, False)

        cmd_body = mock_send_command.call_args.args[1]
        assert cmd_body[24] == 0x00

    def test_short_protocol_write_without_cached_body_is_ignored(self) -> None:
        """Test 171000 supported writes wait for the first short X01 response."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )

        with patch.object(device, "send_command") as mock_send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp.value, 68.0)

        mock_send_command.assert_not_called()

    def test_short_protocol_caches_set_x01_response(self) -> None:
        """Test 171000 caches set echoes as well as query responses."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )
        header = bytearray(
            [
                0xAA,
                0x00,
                0xC3,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x03,
                MessageType.set,
            ],
        )
        body = bytearray(50)
        body[0] = ListTypes.X01
        body[4] = 105
        device.process_message(bytes(header + body + bytearray([0x00])))

        with patch.object(device, "send_command") as mock_send_command:
            device.set_attribute(DeviceAttributes.dhw_target_temp.value, 67.0)

        cmd_body = mock_send_command.call_args.args[1]
        assert cmd_body[3] == 102

    def test_short_protocol_raw_build_send_logs_then_delegates(self) -> None:
        """Test raw short commands still use the normal transport path."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="171000AU",
            subtype=1,
            customize="",
        )
        cmd = MessageQuestCustom(
            device_type=device.device_type,
            protocol_version=ProtocolVersion.V1,
            cmd_type=MessageType.set,
            cmd_body=bytearray([ListTypes.X01, 0x00]),
        )

        with patch.object(device, "send_message") as mock_send_message:
            device.build_send(cmd)

        mock_send_message.assert_called_once()

    def test_process_message(self) -> None:
        """Test process message."""
        with patch("midealan.devices.c3.MessageC3Response") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.zone1_power = True
            mock_message.zone2_power = False
            mock_message.dhw_power = True
            mock_message.zone1_curve = False
            mock_message.zone2_curve = True
            mock_message.disinfect = False
            mock_message.fast_dhw = True
            mock_message.zone_temp_type = [True, False]
            mock_message.zone1_room_temp_mode = True
            mock_message.zone2_room_temp_mode = False
            mock_message.zone1_water_temp_mode = False
            mock_message.zone2_water_temp_mode = True
            mock_message.mode = 2
            mock_message.mode_auto = C3DeviceMode.COOL
            mock_message.zone_target_temp = [25, 30]
            mock_message.dhw_target_temp = 40
            mock_message.room_target_temp = 22
            mock_message.zone_heating_temp_max = [55, 55]
            mock_message.zone_heating_temp_min = [25, 25]
            mock_message.zone_cooling_temp_max = [25, 25]
            mock_message.zone_cooling_temp_min = [5, 5]
            mock_message.room_temp_max = 60
            mock_message.room_temp_min = 34
            mock_message.dhw_temp_max = 60
            mock_message.dhw_temp_min = 20
            mock_message.tank_actual_temperature = 50
            mock_message.target_temperature = [25, 25]
            mock_message.temperature_max = [0, 0]
            mock_message.temperature_min = [0, 0]
            mock_message.total_energy_consumption = 100
            mock_message.status_heating = 1
            mock_message.status_dhw = 1
            mock_message.status_tbh = 0
            mock_message.status_ibh = 0
            mock_message.total_produced_energy = 200
            mock_message.outdoor_temperature = 18
            mock_message.error_code = 0

            result = self.device.process_message(b"")

            assert result[DeviceAttributes.zone1_power.value] is True
            assert result[DeviceAttributes.zone2_power.value] is False
            assert result[DeviceAttributes.dhw_power.value] is True
            assert result[DeviceAttributes.zone1_curve.value] is False
            assert result[DeviceAttributes.zone2_curve.value] is True
            assert result[DeviceAttributes.disinfect.value] is False
            assert result[DeviceAttributes.fast_dhw.value] is True
            assert result[DeviceAttributes.zone_temp_type.value] == [True, False]
            assert result[DeviceAttributes.zone1_room_temp_mode.value] is False
            assert result[DeviceAttributes.zone2_room_temp_mode.value] is False
            assert result[DeviceAttributes.zone1_water_temp_mode.value] is True
            assert result[DeviceAttributes.zone2_water_temp_mode.value] is False
            assert result[DeviceAttributes.mode.value] == 2
            assert result[DeviceAttributes.mode_auto.value] == 2
            assert result[DeviceAttributes.zone_target_temp.value] == [25, 30]
            assert result[DeviceAttributes.dhw_target_temp.value] == 40
            assert result[DeviceAttributes.room_target_temp.value] == 22
            assert result[DeviceAttributes.zone_heating_temp_max.value] == [55, 55]
            assert result[DeviceAttributes.zone_heating_temp_min.value] == [25, 25]
            assert result[DeviceAttributes.zone_cooling_temp_max.value] == [25, 25]
            assert result[DeviceAttributes.zone_cooling_temp_min.value] == [5, 5]
            assert result[DeviceAttributes.room_temp_max.value] == 60
            assert result[DeviceAttributes.room_temp_min.value] == 34
            assert result[DeviceAttributes.dhw_temp_max.value] == 60
            assert result[DeviceAttributes.dhw_temp_min.value] == 20
            assert result[DeviceAttributes.tank_actual_temperature.value] == 50
            assert result[DeviceAttributes.total_energy_consumption.value] == 100
            assert result[DeviceAttributes.status_heating.value] == 1
            assert result[DeviceAttributes.status_dhw.value] == 1
            assert result[DeviceAttributes.status_tbh.value] == 0
            assert result[DeviceAttributes.status_ibh.value] == 0
            assert result[DeviceAttributes.total_produced_energy.value] == 200
            assert result[DeviceAttributes.outdoor_temperature.value] == 18
            assert result[DeviceAttributes.error_code.value] == 0
            mock_message_response.assert_called_with(b"", model="test_model")

            mock_message.zone2_power = True
            mock_message.zone_temp_type = [False, True]
            mock_message.mode = C3DeviceMode.HEAT
            mock_message.mode_auto = C3DeviceMode.HEAT

            result = self.device.process_message(b"")

            assert result[DeviceAttributes.zone1_room_temp_mode.value] is True
            assert result[DeviceAttributes.zone2_room_temp_mode.value] is False
            assert result[DeviceAttributes.zone1_water_temp_mode.value] is False
            assert result[DeviceAttributes.zone2_water_temp_mode.value] is True

            mock_message.zone1_power = False
            mock_message.zone2_power = False

            result = self.device.process_message(b"")

            assert result[DeviceAttributes.mode.value] == 3

    @pytest.mark.parametrize("power", [0x00, 0x03], ids=["off", "on"])
    @pytest.mark.parametrize(
        ("mode", "mode_auto", "lower", "upper"),
        [
            (3, 2, 25, 55),  # HEAT with a stale COOL result
            (2, 3, 5, 25),  # COOL with a stale HEAT result
            (1, 2, 5, 25),  # AUTO cooling
            (1, 3, 25, 55),  # AUTO heating
            (1, 0, 0, 0),  # AUTO without a resolved mode
        ],
    )
    def test_basic_zone_temperature_limits(
        self,
        power: int,
        mode: int,
        mode_auto: int,
        lower: int,
        upper: int,
    ) -> None:
        """Only AUTO uses runmode_under_auto for water temperature limits."""
        self.device._model = "171H120F"
        # Synthetic X01 reply. Zone 1 controls water and zone 2 controls room air.
        frame = (
            bytes.fromhex("aa23c300000000000303")
            + bytes([ListTypes.X01, power, 0x18, 0, mode, mode_auto])
            + bytes([35, 30, 55, 43])  # Zone targets, DHW and room (half degrees)
            + bytes([55, 25, 25, 5, 50, 20, 20, 7])  # Heat/cool max/min per zone
            + bytes([60, 34, 65, 30, 45, 0, 0])
        )
        self.device.process_message(frame + bytes([MessageBase.checksum(frame[1:])]))

        attrs = self.device.attributes
        assert attrs[DeviceAttributes.temperature_min] == [lower, 17]
        assert attrs[DeviceAttributes.temperature_max] == [upper, 30]
        assert attrs[DeviceAttributes.target_temperature] == [35, 21.5]

    def test_process_message_without_zone_temp_type(self) -> None:
        """Test process message without zone temperature metadata."""

        class FakeMessage:
            zone1_power = True
            zone2_power = False
            dhw_power = True

        with patch("midealan.devices.c3.MessageC3Response") as mock_message_response:
            mock_message_response.return_value = FakeMessage()

            result = self.device.process_message(b"")

        assert result[DeviceAttributes.zone1_power.value] is True
        assert DeviceAttributes.zone_temp_type.value not in result

    def test_process_message_without_any_known_attributes(self) -> None:
        """Test process message when no known attributes are present."""

        class FakeMessage:
            pass

        with patch("midealan.devices.c3.MessageC3Response") as mock_message_response:
            mock_message_response.return_value = FakeMessage()
            result = self.device.process_message(b"")

        assert result == {}

    def test_set_target_temperature(self) -> None:
        """Test set target temperature."""
        with pytest.raises(ValueError):  # noqa: PT011
            self.device.set_target_temperature(22.5, 1)
        with patch("midealan.devices.c3.MessageC3Response") as mock_message_response:
            mock_message = mock_message_response.return_value
            mock_message.zone_temp_type = [True, False]
            self.device.process_message(b"")

        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_target_temperature(22.5, 1, 0)
            mock_build_send.assert_called_once()
            message = mock_build_send.call_args[0][0]
            assert message.mode == 1
            assert message.zone1_power

        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_target_temperature(23, 1, 1)
            mock_build_send.assert_called_once()
            message = mock_build_send.call_args[0][0]
            assert message.room_target_temp == 23
            assert message.mode == 1
            assert message.zone2_power

    def test_set_mode(self) -> None:
        """Test set mode."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_mode(0, C3DeviceMode.COOL)
            mock_build_send.assert_called_once()
            message = mock_build_send.call_args[0][0]
            assert message.zone1_power is True
            assert message.mode == C3DeviceMode.COOL

        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_mode(1, C3DeviceMode.HEAT)
            mock_build_send.assert_called_once()
            message = mock_build_send.call_args[0][0]
            assert message.zone2_power is True
            assert message.mode == C3DeviceMode.HEAT

    def test_set_mode_none_target_uses_existing_zone_state(self) -> None:
        """Test set target temperature without mode keeps power untouched."""
        self.device._attributes[DeviceAttributes.mode] = C3DeviceMode.HEAT
        self.device._attributes[DeviceAttributes.zone2_power] = True
        existing_zone2_power = self.device._attributes[DeviceAttributes.zone2_power]
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_target_temperature(23, None, 1)
            mock_build_send.assert_called_once()
            message = mock_build_send.call_args[0][0]
            assert message.room_target_temp == 23
            assert message.mode == C3DeviceMode.HEAT
            assert message.zone2_power == existing_zone2_power

    def test_set_attribute_unknown_value_is_ignored(self) -> None:
        """Unknown attributes do not build a message."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute("unknown_attribute", True)
        mock_build_send.assert_not_called()

    def test_set_silent_level_ignores_non_string_value(self) -> None:
        """Silent level updates ignore non-string inputs."""
        with patch.object(self.device, "build_send") as mock_build_send:
            self.device.set_attribute(DeviceAttributes.silent_level.value, True)
        mock_build_send.assert_not_called()

    def test_set_customize_without_temperature_step(self) -> None:
        """Customize JSON without temperature_step still updates defaults."""
        with patch.object(self.device, "update_all") as mock_update_all:
            self.device.set_customize('{"other": 1}')
        mock_update_all.assert_called_once_with(
            {"temperature_step": self.device._default_temperature_step},
        )
        assert self.device.temperature_step == self.device._default_temperature_step

    def test_set_customize_empty_string_keeps_default(self) -> None:
        """Empty customize input resets to default without updating state."""
        with patch.object(self.device, "update_all") as mock_update_all:
            self.device.set_customize("")
        mock_update_all.assert_not_called()
        assert self.device.temperature_step == self.device._default_temperature_step

    def test_invalid_customize_format(self) -> None:
        """Test invalid customize format."""
        self.device.set_customize("{")
        self.device.set_customize('{"temperature_step":"10"}')

    def test_process_message_unit_para_exposes_odu_runtime(self) -> None:
        """Test X10 outdoor-unit runtime values reach the device attributes."""
        # Real-device X10 (UNITPARA) frame: compressor 0x39 = 57 Hz, mode
        # 0x02 = cooling, outdoor fan 0x40 = 640 RPM.
        header = bytearray(
            [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, 0x03],
        )
        body = bytearray(88)  # body type + 86 data bytes + CRC
        body[0] = 0x10
        body[1:5] = b"\x39\x02\x40\x02"

        new_status = self.device.process_message(bytes(header + body))

        assert new_status[DeviceAttributes.comp_run_freq.value] == 57
        assert new_status[DeviceAttributes.unit_mode_run.value] == C3DeviceMode.COOL
        assert new_status[DeviceAttributes.fan_speed.value] == 640
        assert self.device.attributes[DeviceAttributes.comp_run_freq] == 57
        assert self.device.attributes[DeviceAttributes.unit_mode_run] == 2
        assert self.device.attributes[DeviceAttributes.fan_speed] == 640

    def test_process_message_unit_para_exposes_odu_telemetry(self) -> None:
        """Test the X10 telemetry values reach the device attributes.

        Real capture from a Hyundai HYHC-V30W/D2RN8 (OEM-equivalent Midea
        MHC-V30W/D2RN8, protocol 3, module 171H120F). The unit serial in the
        tail of the frame has been replaced with zeroes; no parsed field is
        affected.
        """
        header = bytearray(
            [0xAA, 0x00, 0xC3, 0x00, 0x00, 0x00, 0x00, 0x00, 0x03, 0x03],
        )
        body = bytes.fromhex(
            "1021023f0205002426500d0b7f070000000300e200881e0100000000040081482048"
            "0b190a0919197f7f64042400640f03220c3536ffff00000000000000000000006300"
            "002fa000000000000008c90000000000e600000000000000000015172d2d2d2d2d2d"
            "2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d"
            "2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d2d30303030303030303030"
            "303030303030303030303030303030303030303030300000000000000000",
        )

        new_status = self.device.process_message(bytes(header + body + bytes(1)))

        expected = {
            "comp_run_freq": 33,
            "unit_mode_run": 2,
            "fan_speed": 630,
            "fg_capacity_need": 5,
            "temp_t3": 36,
            "temp_tp": 80,
            "temp_tw_in": 13,
            "temp_tw_out": 11,
            "odu_comp_current": 3,
            "odu_voltage": 226,
            "exv_current": 136,
            "temp_t1": 11,
            "temp_t2": 10,
            "temp_t2b": 9,
            "pressure_high": 1060,
            "pressure_low": 100,
            "temp_th": 15,
            "odu_target_fre": 34,
            "temp_tf": 54,
        }
        for name, value in expected.items():
            assert new_status[name] == value, name
            assert self.device.attributes[DeviceAttributes[name]] == value, name

    def test_process_message_17100007_keeps_setpoint_on_invalid_telemetry(
        self,
    ) -> None:
        """Test a 2F10 0x7FFF idu_t1s1 sentinel keeps the 2010 setpoint echo."""
        self.device._model = C3_X00_TELEMETRY_MODEL
        basic = bytes.fromhex(
            "aa7cc300000000000003002010ff1cffff00ffff01ff000301187fff00f001f4"
            "00ff00000000010101000000000000000000020202022600fa00fa0032022600"
            "fa00fa0032012c00aa025800c801f900010002ff010130000000002f00000000"
            "000000000000000000000100500000ffff001a0b041603ff0000ff006f",
        )
        telemetry = bytes.fromhex(
            "aac0c300000000000003002f10ff1cffff00ffff000000005a0050015e010601"
            "04000000f10104000000f8012e01f90000006800d200960000be7fff7fff0039"
            "0000000000000000086d000015ca00000840000014de00000004000000000000"
            "0f960000055c2a03030000000000000000000000000000000000000000000000"
            "00000001080000055c01e0000000000000000000000000014a00000001000101"
            "000000000000000000054600000cf20000009400000008000000080000000001"
            "e6",
        )

        self.device.process_message(basic)
        assert self.device.attributes[DeviceAttributes.idu_t1s1] == 28.0

        new_status = self.device.process_message(telemetry)

        assert "idu_t1s1" not in new_status
        assert self.device.attributes[DeviceAttributes.idu_t1s1] == 28.0
        assert self.device.attributes[DeviceAttributes.temp_t1] == 26.0

    def test_process_message_x00_exposes_model_17100007_telemetry(self) -> None:
        """Test confirmed 0x2F10 telemetry reaches the device attributes."""
        self.device._model = C3_X00_TELEMETRY_MODEL
        message = bytes.fromhex(
            "aac0c300000000000004002f10ff1cffff00ffff1b01ea003c00500186010401"
            "16000100da0116ffff01160169012cffff00bb000a003c1c00b4015e7fff00ba"
            "018900000000000000510000012b000000510000012b0000005e000001450000"
            "00f4000000380003130000000000000000000000000000000000000000000000"
            "000300010c000000380128000000000000ffffffffffff01f402580100000100"
            "0000000000000000000039000000920000000000000000000000000000000001"
            "f8",
        )

        new_status = self.device.process_message(message)

        expected = {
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
            "temp_tw2": None,
            "temp_t2": 27.8,
            "temp_t2b": 36.1,
            "temp_t5": 30.0,
            "temp_ta": None,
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
        }
        for name, value in expected.items():
            assert new_status[name] == value, name
            assert self.device.attributes[DeviceAttributes[name]] == value, name

    def test_quintuple_ibh1_source_priority(self) -> None:
        """Use fresh valid 2F10, then 20B0, and expire both sources."""
        device = MideaC3Device(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="17100007",
            subtype=1,
            customize="",
        )
        header = bytes.fromhex("aa00c300000000000004")
        body20 = bytearray(92)
        body20[1:3] = bytes.fromhex("20b0")
        body2f = bytearray(155)
        body2f[1:3] = bytes.fromhex("2f10")
        with patch("midealan.devices.c3.monotonic", return_value=100.0) as clock:
            body20[90:92] = bytes([1, 1])
            status = device.process_message(header + body20 + bytes(1))
            assert status["ibh1_on"] is True
            assert status["ibh2_on"] is True

            clock.return_value = 110.0
            status = device.process_message(header + body2f + bytes(1))
            assert status["ibh1_on"] is False
            assert status["ibh2_on"] is False

            clock.return_value = 120.0
            status = device.process_message(header + body20 + bytes(1))
            assert status["ibh1_on"] is False
            assert status["ibh2_on"] is True

            clock.return_value = 130.0
            body2f[153] = 0xFF
            status = device.process_message(header + body2f + bytes(1))
            assert status["ibh1_on"] is True
            assert status["ibh2_on"] is False

            clock.return_value = 140.0
            body2f[153] = 0
            device.process_message(header + body2f + bytes(1))

            clock.return_value = 441.0
            status = device.process_message(header + body20 + bytes(1))
            assert status["ibh1_on"] is True
            assert device.attributes[DeviceAttributes.ibh1_on] is True

            clock.return_value = 742.0
            status = device.process_message(header + body20[:90] + bytes(1))
            assert status["ibh1_on"] is None
            assert device.attributes[DeviceAttributes.ibh1_on] is None
            assert "ibh2_on" not in status

    def test_process_message_legacy_query_preserves_notify_pump_pwm(self) -> None:
        """Test unpopulated X10 PWM cannot overwrite an X05 push reading."""
        self.device._model = "171H120F"
        notify_header = bytes.fromhex("aa00c300000000000304")
        notify_body = bytes.fromhex(
            "05213f24264d0d0b0400e10b1909081919041000640b2237ffff0000000000000000"
            "002fa000000000000000000000000001010000000000000b94630200000000000000",
        )
        self.device.process_message(notify_header + notify_body + bytes(1))
        assert self.device.attributes[DeviceAttributes.pump_i_pwm] == 99

        query_header = bytes.fromhex("aa00c300000000000303")
        query_body = bytes.fromhex(
            "1021023f0205002426500d0b7f070000000300e200881e0100000000040081482048"
            "0b190a0919197f7f64042400640f03220c3536ffff00000000000000000000006300"
            "002fa000000000000008c90000000000e60000000000000000001517",
        )
        new_status = self.device.process_message(
            query_header + query_body + bytes(1),
        )
        assert "pump_i_pwm" not in new_status
        assert self.device.attributes[DeviceAttributes.pump_i_pwm] == 99
        assert new_status["fan_speed"] == 630

    @pytest.mark.parametrize(
        ("command", "length", "temperature_offset", "tail_attribute"),
        [
            ("20b0", 144, 24, DeviceAttributes.total_energy_consumption),
            ("2f10", 165, 21, DeviceAttributes.pump_i_total_run_time),
        ],
    )
    def test_process_message_x00_truncated_tail_preserves_previous_value(
        self,
        command: str,
        length: int,
        temperature_offset: int,
        tail_attribute: DeviceAttributes,
    ) -> None:
        """Test incomplete trailing counters never overwrite last known state."""
        self.device._model = "17100007"
        header = bytes.fromhex("aa00c300000000000004")
        body = bytearray(length)
        body[1:3] = bytes.fromhex(command)
        body[temperature_offset : temperature_offset + 2] = bytes.fromhex("0123")
        body[-4:] = bytes.fromhex("12345678")
        self.device.process_message(header + body + bytes([0x00]))

        body[temperature_offset : temperature_offset + 2] = bytes.fromhex("0134")
        new_status = self.device.process_message(header + body[:-1] + bytes([0x00]))

        assert new_status["temp_tw_out"] == 30.8
        assert self.device.attributes[DeviceAttributes.temp_tw_out] == 30.8
        assert tail_attribute not in new_status
        assert self.device.attributes[tail_attribute] == 0x12345678

    @pytest.mark.parametrize("model", ["17100003", "171000AU", "171H120F"])
    def test_process_message_x00_does_not_update_other_models(
        self,
        model: str,
    ) -> None:
        """Test unverified X00 layouts do not alter another model's state."""
        self.device._model = model
        header = bytes.fromhex("aa00c300000000000004")
        body = bytearray(165)
        body[1:3] = bytes.fromhex("2f10")

        assert self.device.process_message(header + body + bytes([0x00])) == {}
        assert self.device.attributes[DeviceAttributes.temp_tw_out] is None
        assert self.device.attributes[DeviceAttributes.comp_run_time] is None
