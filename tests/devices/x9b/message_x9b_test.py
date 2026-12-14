"""Test x9b messages."""

import pytest

from midealan.const import ProtocolVersion
from midealan.devices.x9b.message import (
    CookingStep,
    MessageQuery,
    MessageQueryCameraOta,
    MessageQuerySystemTime,
    MessageSetCooking,
    MessageSetParam,
    MessageSetState,
    MessageSetSystemTime,
    MessageX9BBase,
    MessageX9BResponse,
    X9BProtocol,
    X9BStatusBody,
)
from midealan.exceptions import ValueOutOfRange
from midealan.message import ListTypes, MessageType


def _frame(message_type: int, body: list[int]) -> bytes:
    """Build a full x9b response frame: header + body + trailing checksum."""
    header = [0xAA, 0x00, 0x9B, 0x00, 0x00, 0x00, 0x00, 0x00, ProtocolVersion.V3]
    header.append(message_type)
    return bytes(header + body + [0x00])


def _status_body() -> list[int]:
    """Return a fully populated status body (sub-command 0x01)."""
    body = [0xFF] * 60
    body[0] = 0x01
    body[1] = 0x00  # execute -> ok
    body[2] = 0x00
    body[3] = 0x01
    body[4] = 0x02  # cloudmenuid = 258
    body[5] = 0x23  # totalstep=2 stepnum=3
    body[6] = 0b0000_1010  # probe bit1, turntable bit3
    body[7] = 0x51
    body[8] = 0x00  # work_mode above_tube
    body[9] = 1
    body[10] = 30
    body[11] = 0  # hour/min/sec set
    body[12] = 0x0A  # fire_power high
    body[13] = 0x00
    body[14] = 200  # temperature_above 200
    body[15] = 0x00
    body[16] = 0x00  # temperature_underside 0
    body[17] = 0x00
    body[18] = 0x50  # probe_temperature 80
    body[19] = 3  # steam_quantity
    body[20] = 5  # weight 50 / people 5
    body[22] = 0
    body[23] = 10
    body[24] = 5  # work time
    body[25] = 0
    body[26] = 150  # cur_temperature_above 150
    body[27] = 0
    body[28] = 0  # cur_temperature_underside 0
    body[29] = 0
    body[30] = 70  # cur_probe_temperature 70
    body[31] = 0x03  # work_status work
    body[32] = 0b0010_0011  # lock, door, preheat
    body[33] = 0b0000_0100  # furnace_light on
    body[34] = 0b0010_0000  # ramadan
    body[35] = 0b0010_0000  # hot_wind
    body[47] = 1
    body[48] = 2
    body[49] = 3  # cbs_version V1.2.3
    body[56] = 0b1100_0000  # clean_scale, ota
    body[58] = 0b0000_0011  # clean_sink_ponding, dissipate_heat
    return body


def _camera_status_body(error_count: int = 1) -> list[int]:
    """Return a camera-profile status body with a shiftable error tail."""
    shift = 2 * (max(error_count, 1) - 1)
    body = [0x00] * (69 + shift)
    body[0] = 0x01
    body[1] = 0x00
    body[2:5] = [0x00, 0x01, 0x02]
    body[5] = 0x23
    body[7:9] = [0x51, 0x00]
    body[9:12] = [1, 30, 5]
    body[12] = 5
    body[13:17] = [0, 200, 0, 180]
    body[19] = 0x43  # steam=3, mouthfeel=crisp
    body[20] = 15  # weight=150 g
    body[22:25] = [0, 10, 5]
    body[25:29] = [0, 150, 0, 140]
    body[31] = 0x03
    body[32] = 0b0010_0011
    body[33] = 0b0001_0100
    body[34] = 0b1000_0000
    body[39] = error_count
    for index in range(error_count):
        body[40 + index * 2 : 42 + index * 2] = [0xA0 + index, index + 1]
    body[42 + shift] = 0x04
    body[47 + shift : 50 + shift] = [1, 2, 3]
    body[56 + shift] = 0b1100_0000
    body[57 + shift] = 0b1111_1111
    body[58 + shift] = 0b0111_0011
    body[63 + shift : 69 + shift] = [26, 11, 12, 13, 14, 15]
    return body


class TestX9BRequests:
    """Test x9b request messages."""

    def test_query_body(self) -> None:
        """Status query body is a single sub-command byte."""
        message = MessageQuery(ProtocolVersion.V3)
        assert message.body_type == ListTypes.X01
        assert list(message.body) == [0x01]

    def test_query_system_time_body(self) -> None:
        """System-time query body is a single sub-command byte."""
        message = MessageQuerySystemTime(ProtocolVersion.V3)
        assert message.body_type == ListTypes.X04
        assert list(message.body) == [0x04]

    def test_query_camera_ota_body(self) -> None:
        """Camera firmware state uses its distinctive read-only query."""
        message = MessageQueryCameraOta(ProtocolVersion.V3)
        assert message.body_type == ListTypes.X65
        assert list(message.body) == [0x65, 0x00, 0x02]
        assert message.serialize().hex() == "aa0d9b00000000000303650002eb"

    def test_base_body_not_implemented(self) -> None:
        """The abstract base raises for a missing body."""
        message = MessageX9BBase(
            ProtocolVersion.V3,
            MessageType.query,
            ListTypes.X01,
        )
        with pytest.raises(NotImplementedError):
            _ = message.body


class TestX9BSetState:
    """Test x9b state-control messages."""

    def test_power_on(self) -> None:
        """Power on writes 0x11 in the status byte."""
        message = MessageSetState(ProtocolVersion.V3)
        message.power = True
        assert list(message.body)[:2] == [0x02, 0x11]

    def test_power_off(self) -> None:
        """Power off writes 0x01 in the status byte."""
        message = MessageSetState(ProtocolVersion.V3)
        message.power = False
        assert list(message.body)[:2] == [0x02, 0x01]

    def test_work_status_known(self) -> None:
        """A known work status maps to its byte."""
        message = MessageSetState(ProtocolVersion.V3)
        message.work_status = "pause"
        assert list(message.body)[1] == 0x06

    def test_work_status_unknown(self) -> None:
        """An unknown work status falls back to 0xFF."""
        message = MessageSetState(ProtocolVersion.V3)
        message.work_status = "bogus"
        assert list(message.body)[1] == 0xFF

    def test_bool_and_int_controls(self) -> None:
        """Bool on/off and integer controls land at their offsets."""
        message = MessageSetState(ProtocolVersion.V3)
        message.lock = True
        message.furnace_light = False
        message.camera = True
        message.screen_luminance = 5
        message.volume = 7
        message.hot_wind = True
        body = list(message.body)
        assert body[2] == 0x01  # lock on
        assert body[3] == 0x00  # furnace_light off
        assert body[4] == 0x01  # camera on
        assert body[8] == 5  # screen luminance
        assert body[9] == 7  # volume
        assert body[12] == 0x01  # hot wind on

    def test_door_open_close_unset(self) -> None:
        """Door accepts open/close and defaults to unchanged."""
        opened = MessageSetState(ProtocolVersion.V3)
        opened.door = "open"
        assert list(opened.body)[5] == 0x01
        closed = MessageSetState(ProtocolVersion.V3)
        closed.door = "close"
        assert list(closed.body)[5] == 0x00
        unset = MessageSetState(ProtocolVersion.V3)
        assert list(unset.body)[5] == 0xFF

    def test_v4_power_on_raw_encoder_matches_lua(self) -> None:
        """The raw encoder emits the Lua powerStatus16 byte in an 8-byte frame.

        This is the faithful protocol contract; the device layer deliberately
        does not use ``message.power`` on V4 (the firmware ignores 0x11/0x01) and
        routes power through work_status instead -- see the device-level test.
        """
        message = MessageSetState(ProtocolVersion.V3, status_v4=True)
        message.power = True
        assert list(message.body) == [0x02, 0x11, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]

    def test_v4_power_off_raw_encoder_matches_lua(self) -> None:
        """The raw encoder writes 0x01 for power-off (Lua powerStatus16).

        Not used by the device layer on V4 (see the on-case docstring).
        """
        message = MessageSetState(ProtocolVersion.V3, status_v4=True)
        message.power = False
        assert list(message.body)[:2] == [0x02, 0x01]

    def test_v4_work_status_wins_over_power(self) -> None:
        """A V4 work status takes priority over power in the status byte."""
        message = MessageSetState(ProtocolVersion.V3, status_v4=True)
        message.work_status = "work"
        assert list(message.body)[:2] == [0x02, 0x03]

    def test_v4_lock_light_and_door(self) -> None:
        """V4 lock, oven light and door land at their 8-byte-frame offsets."""
        message = MessageSetState(ProtocolVersion.V3, status_v4=True)
        message.lock = True
        message.furnace_light = False
        message.door = "open"
        body = list(message.body)
        assert len(body) == 8
        assert body[2] == 0x01  # lock on
        assert body[3] == 0x00  # furnace light off
        assert body[5] == 0x01  # door open

    def test_v4_drops_non_v4_state_fields(self) -> None:
        """Camera, screen, volume and hot-wind have no slot in the V4 frame."""
        message = MessageSetState(ProtocolVersion.V3, status_v4=True)
        message.camera = True
        message.screen_luminance = 5
        message.volume = 7
        message.hot_wind = True
        # Byte 4 (camera) and the trailing two bytes stay fixed 0xFF.
        assert list(message.body) == [0x02, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]


class TestX9BSetParam:
    """Test x9b live-parameter messages."""

    def test_no_params(self) -> None:
        """With nothing set the TLV list is empty."""
        message = MessageSetParam(ProtocolVersion.V3)
        assert list(message.body) == [0x03, 0x01, 0x00]

    def test_steam_and_time(self) -> None:
        """Steam and time params are appended with their type bytes.

        A single-field time write leaves the omitted hour/second as the 0xFF
        "unchanged" sentinel so the device does not reset them to zero.
        """
        message = MessageSetParam(ProtocolVersion.V3)
        message.steam_quantity = 4
        message.minute_set = 30
        body = list(message.body)
        assert body[:3] == [0x03, 0x01, 0x02]  # two params
        assert body[3:5] == [0x00, 4]  # steam
        assert body[5:9] == [0x01, 0xFF, 30, 0xFF]  # time h/m/s (h/s unchanged)

    def test_time_all_fields_set(self) -> None:
        """When every clock field is set they are all encoded verbatim."""
        message = MessageSetParam(ProtocolVersion.V3)
        message.hour_set = 10
        message.minute_set = 20
        message.second_set = 30
        body = list(message.body)
        assert body[3:7] == [0x01, 10, 20, 30]

    def test_fire_power_known_and_unknown(self) -> None:
        """Fire power maps known names and defaults unknown to 0xFF."""
        known = MessageSetParam(ProtocolVersion.V3)
        known.fire_power = "medium_power"
        assert list(known.body)[3:5] == [0x02, 0x05]
        unknown = MessageSetParam(ProtocolVersion.V3)
        unknown.fire_power = "nope"
        assert list(unknown.body)[3:5] == [0x02, 0xFF]

    def test_temperature_params(self) -> None:
        """Temperature params encode as big-endian two-byte values."""
        message = MessageSetParam(ProtocolVersion.V3)
        message.temperature = 300  # 0x012C
        message.probe_temperature = 80
        message.temperature_above = 200
        message.temperature_underside = 150
        body = list(message.body)
        assert body[2] == 4  # four params
        assert body[3:7] == [0x03, 0x00, 0x01, 0x2C]  # temperature 300
        assert body[7:11] == [0x04, 0x00, 0x00, 80]  # probe
        assert body[11:17] == [0x05, 0x00, 0x00, 0x00, 0x00, 200]  # above
        assert body[17:23] == [0x05, 0x00, 0x00, 0x01, 0x00, 150]  # underside

    def test_v4_time_fills_zero_for_absent_fields(self) -> None:
        """V4 setControl fills absent clock fields with 0x00, not the sentinel."""
        message = MessageSetParam(ProtocolVersion.V3, status_v4=True)
        message.minute_set = 30
        body = list(message.body)
        assert body[:3] == [0x03, 0x01, 0x01]  # one param
        assert body[3:7] == [0x01, 0x00, 30, 0x00]  # hour/second filled with 0x00

    def test_v4_fire_power_level_name(self) -> None:
        """V4 firePower16 resolves the camera fire_power_N level names."""
        message = MessageSetParam(ProtocolVersion.V3, status_v4=True)
        message.fire_power = "fire_power_5"
        assert list(message.body)[3:5] == [0x02, 0x05]

    def test_v4_fire_power_accepts_legacy_name(self) -> None:
        """V4 firePower16 also accepts the legacy low/medium/high names."""
        message = MessageSetParam(ProtocolVersion.V3, status_v4=True)
        message.fire_power = "high_power"
        assert list(message.body)[3:5] == [0x02, 0x0A]

    def test_v4_temperature_matches_v2(self) -> None:
        """V4 temperature params keep the big-endian two-byte encoding."""
        message = MessageSetParam(ProtocolVersion.V3, status_v4=True)
        message.temperature = 180
        assert list(message.body)[3:7] == [0x03, 0x00, 0x00, 0xB4]


class TestX9BSetCooking:
    """Test x9b start-cooking messages."""

    def test_single_step_defaults(self) -> None:
        """An empty recipe still produces a single-step frame."""
        message = MessageSetCooking(ProtocolVersion.V3)
        body = list(message.body)
        assert body[0] == 0x01  # sub-command
        assert body[4] == 0x11  # single-step flag
        assert body[-1] == 0x00

    def test_single_step_full(self) -> None:
        """A fully described single step encodes all its fields."""
        step = CookingStep()
        step.pre_heat = True
        step.turntable = True
        step.hot_wind = True
        step.work_mode = "above_tube"
        step.work_hour = 1
        step.work_minute = 30
        step.work_second = 15
        step.fire_power = "high_power"
        step.temperature = 200
        step.probe_temperature = 80
        step.steam_quantity = 3
        step.weight = 500
        message = MessageSetCooking(ProtocolVersion.V3)
        message.cloudmenuid = 258
        message.steps = [step]
        body = list(message.body)
        assert body[1:4] == [0x00, 0x01, 0x02]  # cloudmenuid 258
        flags = body[5]
        assert flags & 0x01  # pre_heat
        assert flags & 0x02  # probe present
        assert flags & 0x08  # turntable
        assert flags & 0x10  # hot_wind
        assert body[6:8] == [0x51, 0x00]  # work_mode above_tube
        assert body[11] == 0x0A  # fire power high
        assert body[12:16] == [0x00, 200, 0x00, 200]  # both temp pairs
        assert body[19] == 50  # weight / 10

    def test_split_temperatures_and_people(self) -> None:
        """Above/underside overrides and people_number encode correctly."""
        step = CookingStep()
        step.work_mode = "double_tube"
        step.temperature_above = 210
        step.temperature_underside = 160
        step.people_number = 4
        message = MessageSetCooking(ProtocolVersion.V3)
        message.steps = [step]
        body = list(message.body)
        assert body[12:16] == [0x00, 210, 0x00, 160]
        assert body[19] == 4  # people number

    def test_multi_step(self) -> None:
        """A multi-step recipe packs total/start in body[4] and workend."""
        step1 = CookingStep()
        step1.work_mode = "above_tube"
        step1.workend = "wait_next"
        step2 = CookingStep()
        step2.work_mode = "underside_tube"
        message = MessageSetCooking(ProtocolVersion.V3)
        message.stepnum_start = 1
        message.steps = [step1, step2]
        body = list(message.body)
        assert body[4] == (2 << 4) | 1  # total=2, start=1
        # first step workend byte
        assert body[5 + 15] == 0x01  # wait_next in step 1 block

    def test_unknown_work_mode(self) -> None:
        """An unknown work mode encodes as 0xFFFF."""
        step = CookingStep()
        step.work_mode = "does_not_exist"
        message = MessageSetCooking(ProtocolVersion.V3)
        message.steps = [step]
        body = list(message.body)
        assert body[6:8] == [0xFF, 0xFF]

    def test_v4_single_step_defaults(self) -> None:
        """A V4 empty recipe produces a 27-byte single-step frame."""
        message = MessageSetCooking(ProtocolVersion.V3, status_v4=True)
        body = list(message.body)
        assert len(body) == 27
        assert body[0] == 0x01  # sub-command
        assert body[4] == 0x11  # single-step flag
        assert body[5] == 0x00  # no pre-heat / probe flags
        assert body[6:8] == [0xFF, 0xFF]  # unset work mode
        assert body[8:11] == [0xFF, 0xFF, 0xFF]  # unset work h/m/s
        assert body[16:18] == [0x00, 0x00]  # probe pair defaults to zero
        assert body[18] == 0xFF  # steam unset
        assert body[25:27] == [0x00, 0x00]  # fixed tail

    def test_v4_single_step_full(self) -> None:
        """A fully described V4 step encodes each field at its offset."""
        step = CookingStep()
        step.pre_heat = True
        step.work_mode = "hot_wind_tube_fan"
        step.work_hour = 0
        step.work_minute = 20
        step.work_second = 0
        step.fire_power = "fire_power_5"
        step.temperature = 180
        step.probe_temperature = 80
        step.steam_quantity = 3
        step.weight = 500
        message = MessageSetCooking(ProtocolVersion.V3, status_v4=True)
        message.cloudmenuid = 258
        message.steps = [step]
        body = list(message.body)
        assert body[1:4] == [0x00, 0x01, 0x02]  # cloudmenuid 258
        assert body[5] == 0x03  # pre_heat + probe present
        assert body[6:8] == [0x54, 0x00]  # hot_wind_tube_fan
        assert body[8:11] == [0x00, 20, 0x00]  # work h/m/s
        assert body[11] == 0x05  # fire_power_5
        assert body[12:14] == [0x00, 180]  # above / overall temperature
        assert body[14:16] == [0xFF, 0xFF]  # underside unset
        assert body[16:18] == [0x00, 80]  # probe temperature present
        assert body[18] == 3  # steam quantity
        assert body[19] == 50  # weight / 10

    def test_v4_fixed_temperature_mode_and_crisp(self) -> None:
        """A fixed-temperature mode overrides temperature; crisp sets steam bit 6."""
        step = CookingStep()
        step.work_mode = "pastry_steam"
        step.steam_quantity = 4
        step.mouthfeel = "crisp"
        message = MessageSetCooking(ProtocolVersion.V3, status_v4=True)
        message.steps = [step]
        body = list(message.body)
        assert body[6:8] == [0xA5, 0x01]  # pastry_steam work mode
        assert body[12:14] == [0x00, 100]  # forced 100, caller temperature ignored
        assert body[18] == 0x44  # steam 4 with the crisp bit 6 set

    def test_v4_split_temperatures_and_people(self) -> None:
        """V4 above/underside overrides and people_number encode correctly."""
        step = CookingStep()
        step.work_mode = "double_tube"
        step.temperature_above = 210
        step.temperature_underside = 160
        step.people_number = 4
        message = MessageSetCooking(ProtocolVersion.V3, status_v4=True)
        message.steps = [step]
        body = list(message.body)
        assert body[12:14] == [0x00, 210]  # above override
        assert body[14:16] == [0x00, 160]  # underside override
        assert body[19] == 4  # people number

    def test_v4_crisp_without_steam_quantity(self) -> None:
        """Crisp mouthfeel still encodes (0x40) when no steam quantity is set."""
        step = CookingStep()
        step.mouthfeel = "crisp"
        message = MessageSetCooking(ProtocolVersion.V3, status_v4=True)
        message.steps = [step]
        body = list(message.body)
        assert body[18] == 0x40  # crisp bit 6 on a zero steam quantity

    def test_v4_rejects_multi_step_recipe(self) -> None:
        """A V4 multi-step recipe is rejected, not silently truncated to step one."""
        message = MessageSetCooking(ProtocolVersion.V3, status_v4=True)
        message.steps = [CookingStep(), CookingStep()]
        with pytest.raises(ValueOutOfRange):
            _ = message.body


class TestX9BSetSystemTime:
    """Test x9b set-system-time messages."""

    def test_source_and_time(self) -> None:
        """Source name and hh:mm:ss encode with defaults for missing parts."""
        message = MessageSetSystemTime(ProtocolVersion.V3)
        message.sys_time_src = "app"
        message.sys_hour = 12
        body = list(message.body)
        assert body[0] == 0x04
        assert body[1] == 0x01  # app
        assert body[2:5] == [0, 0, 12]  # sec/min default 0, hour 12

    def test_all_unset(self) -> None:
        """With nothing set the time fields are all 0xFF."""
        message = MessageSetSystemTime(ProtocolVersion.V3)
        body = list(message.body)
        assert body[1] == 0xFF  # source unset
        assert body[2:5] == [0xFF, 0xFF, 0xFF]  # time unset
        assert body[5:] == [0xFF, 0xFF, 0xFF, 0xFF, 0xFF]

    def test_unknown_source_and_date(self) -> None:
        """An unknown source is 0xFF; date fields pass through."""
        message = MessageSetSystemTime(ProtocolVersion.V3)
        message.sys_time_src = "bogus"
        message.sys_week = 3
        message.sys_day = 15
        message.sys_month = 6
        message.sys_year = 25
        message.sys_timezone = 8
        body = list(message.body)
        assert body[1] == 0xFF
        assert body[5:] == [3, 15, 6, 25, 8]


class TestX9BResponse:
    """Test x9b response decoding."""

    def test_status_query(self) -> None:
        """A status query response decodes every documented field."""
        response = MessageX9BResponse(_frame(MessageType.query, _status_body()))
        attrs = response.attributes
        assert attrs["execute"] == "ok"
        assert attrs["cloudmenuid"] == 258
        assert attrs["totalstep"] == 2
        assert attrs["stepnum"] == 3
        assert attrs["probe"] == 1
        assert attrs["turntable"] is True
        assert attrs["work_mode"] == "above_tube"
        assert attrs["hour_set"] == 1
        assert attrs["minute_set"] == 30
        assert attrs["fire_power"] == "high_power"
        assert attrs["temperature"] == 200
        assert attrs["temperature_above"] == 200
        assert attrs["probe_temperature"] == 80
        assert attrs["steam_quantity"] == 3
        assert attrs["weight"] == 50
        assert attrs["people_number"] == 5
        assert attrs["cur_temperature"] == 150
        assert attrs["work_status"] == "work"
        assert attrs["power"] is True
        assert attrs["lock"] is True
        assert attrs["door_open"] is True
        assert attrs["pre_heat"] == "work"
        assert attrs["furnace_light"] is True
        assert attrs["high_temperature_lock"] is True
        assert attrs["ramadan"] == 1
        assert attrs["hot_wind"] is True
        assert attrs["cbs_version"] == "V1.2.3"
        assert attrs["clean_scale"] == 1
        assert attrs["ota"] == 1
        assert attrs["clean_sink_ponding"] == 1
        assert attrs["dissipate_heat"] == "work"
        assert attrs["water_status"] == "normal"

    def test_execute_error_codes(self) -> None:
        """The execute byte maps its error codes."""
        for raw, expected in (
            (0x01, "status_nonsupport"),
            (0x02, "function_nonsupport"),
            (0x03, "param_range_error"),
        ):
            body = _status_body()
            body[1] = raw
            response = MessageX9BResponse(_frame(MessageType.query, body))
            assert response.attributes["execute"] == expected

    def test_temperature_underside_fallback(self) -> None:
        """When the above temperature is zero, underside is used."""
        body = _status_body()
        body[13] = 0x00
        body[14] = 0x00  # above 0
        body[15] = 0x00
        body[16] = 190  # underside 190
        body[25] = 0x00
        body[26] = 0x00  # cur above 0
        body[27] = 0x00
        body[28] = 170  # cur underside 170
        response = MessageX9BResponse(_frame(MessageType.query, body))
        assert response.attributes["temperature"] == 190
        assert response.attributes["cur_temperature"] == 170

    def test_water_status_variants(self) -> None:
        """Each water-tank flag maps to its status string."""
        for bit, expected in (
            (2, "lack_box"),
            (3, "lack_water"),
            (4, "change_water"),
        ):
            body = _status_body()
            body[32] = 1 << bit
            response = MessageX9BResponse(_frame(MessageType.query, body))
            assert response.attributes["water_status"] == expected

    def test_pre_heat_end(self) -> None:
        """The preheat-end bit takes priority over preheat."""
        body = _status_body()
        body[32] = 1 << 6  # preheat_end
        response = MessageX9BResponse(_frame(MessageType.query, body))
        assert response.attributes["pre_heat"] == "end"

    def test_missing_and_ff_values(self) -> None:
        """0xFF bytes decode to their documented sentinels."""
        body = _status_body()
        body[9] = 0xFF  # hour_set -> 0
        body[19] = 0xFF  # steam_quantity -> "ff"
        body[20] = 0xFF  # weight/people -> "ff"
        body[12] = 0xFF  # fire_power -> "ff"
        body[7] = 0xFF
        body[8] = 0xFF  # work_mode -> "ff"
        response = MessageX9BResponse(_frame(MessageType.query, body))
        attrs = response.attributes
        assert attrs["hour_set"] == 0
        assert attrs["steam_quantity"] == "ff"
        assert attrs["weight"] == "ff"
        assert attrs["people_number"] == "ff"
        assert attrs["fire_power"] == "ff"
        assert attrs["work_mode"] == "ff"

    def test_short_body_defaults(self) -> None:
        """A truncated status body falls back to version and tail defaults."""
        body = [0xFF] * 46
        body[0] = 0x01
        body[1] = 0x00
        response = MessageX9BResponse(_frame(MessageType.query, body))
        attrs = response.attributes
        assert attrs["cbs_version"] == "V0.0.0"
        assert attrs["clean_scale"] == 0
        assert attrs["ota"] == 0
        assert attrs["clean_sink_ponding"] == 0
        assert attrs["dissipate_heat"] == "off"

    def test_status_body_too_short_skips_decode(self) -> None:
        """A status body shorter than the fixed-offset span decodes to nothing."""
        response = MessageX9BResponse(_frame(MessageType.query, [0x01, 0x00, 0x00]))
        assert response.attributes == {}

    def test_status_decoder_short_body_skips_decode(self) -> None:
        """The decoder itself safely ignores a short body."""
        assert X9BStatusBody(bytearray([0x01, 0x00])).attributes == {}

    def test_minimum_fixed_status_does_not_select_v4(self) -> None:
        """The fixed-layout minimum has no V4 error-count field or tail."""
        body = [0x00] * 36
        body[0] = 0x01
        response = MessageX9BResponse(_frame(MessageType.query, body))
        assert response.detected_protocols == {X9BProtocol.STATUS}

    def test_system_time_body_too_short_skips_decode(self) -> None:
        """A truncated system-time body decodes to nothing rather than raising."""
        response = MessageX9BResponse(_frame(MessageType.query, [0x04, 0x01, 30]))
        assert response.attributes == {}

    def test_system_time_response(self) -> None:
        """A system-time response decodes each clock field."""
        body = [0x04, 0x01, 30, 45, 12, 3, 15, 6, 25, 8]
        response = MessageX9BResponse(_frame(MessageType.query, body))
        attrs = response.attributes
        assert attrs["sys_time_src"] == "app"
        assert attrs["sys_second"] == 30
        assert attrs["sys_hour"] == 12
        assert attrs["sys_timezone"] == 8

    def test_system_time_unknown_source_and_ff(self) -> None:
        """Unknown source and 0xFF fields decode to their sentinels."""
        body = [0x04, 0x09, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]
        response = MessageX9BResponse(_frame(MessageType.query, body))
        attrs = response.attributes
        assert attrs["sys_time_src"] == "ff"
        assert attrs["sys_second"] == "ff"

    def test_set_echo_is_status(self) -> None:
        """A set-type report is decoded as a full status record."""
        response = MessageX9BResponse(_frame(MessageType.set, _status_body()))
        assert response.attributes["work_mode"] == "above_tube"

    def test_notify_status(self) -> None:
        """A notify-type report is decoded as a full status record."""
        response = MessageX9BResponse(_frame(MessageType.notify1, _status_body()))
        assert response.attributes["work_status"] == "work"
        assert response.detected_protocols == {X9BProtocol.STATUS}

    def test_unhandled_message_type(self) -> None:
        """An unrelated message type yields no attributes."""
        response = MessageX9BResponse(_frame(MessageType.exception, [0x01, 0x00]))
        assert response.attributes == {}

    @pytest.mark.parametrize(
        ("error_count", "expected_errors"),
        [
            (0, []),
            (1, ["A001"]),
            (3, ["A001", "A102", "A203"]),
        ],
    )
    def test_camera_status_dynamic_tail(
        self,
        error_count: int,
        expected_errors: list[str],
    ) -> None:
        """Camera status follows its conflicting fields and shifted error tail."""
        response = MessageX9BResponse(
            _frame(MessageType.query, _camera_status_body(error_count)),
            status_v4_protocol=True,
        )
        attrs = response.attributes
        assert X9BProtocol.STATUS_V4 in response.detected_protocols
        assert attrs["report_type"] == "03"
        assert attrs["fire_power"] == "fire_power_5"
        assert attrs["temperature"] == 200
        assert attrs["steam_quantity"] == 3
        assert attrs["mouthfeel"] == "crisp"
        assert attrs["weight"] == 150
        assert attrs["people_number"] == 0
        assert attrs["app_control"] == 1
        assert attrs["error_values"] == expected_errors
        assert attrs["spread_sauce"] == 1
        assert attrs["cbs_version"] == "V1.2.3"
        assert attrs["clean_scale"] == 1
        assert attrs["ota"] == 1
        assert attrs["camera_status"] == "on"
        assert attrs["image_shoot_status"] == "on"
        assert attrs["food_material_recognition"] == "on"
        assert attrs["food_maturity_recognition"] == "on"
        assert attrs["live_video_status"] == "on"
        assert attrs["video_record_status"] == "on"
        assert attrs["video_record_mode"] == "auto"
        assert attrs["camera_ota_status"] == "work"
        assert attrs["clean_sink_ponding"] == 1
        assert attrs["dissipate_heat"] == "work"
        assert attrs["drain_humidity_control"] == 1
        assert attrs["replenish_humidity_control"] == 1
        assert attrs["supplementary_cooking"] == 1
        assert attrs["cook_id_timestamp"] == "20261112131415"

    def test_camera_status_idle_normalization_and_people(self) -> None:
        """Camera idle status clears stale cooking data and people portions."""
        body = _camera_status_body()
        body[20] = 4
        body[31] = 0x02
        response = MessageX9BResponse(
            _frame(MessageType.notify1, body),
            status_v4_protocol=True,
        )
        attrs = response.attributes
        assert attrs["work_status"] == "standby"
        assert attrs["cloudmenuid"] == 0
        assert attrs["temperature"] == 0
        assert attrs["weight"] == 0
        assert attrs["people_number"] == 0
        assert attrs["work_mode"] == "ff"
        assert attrs["mouthfeel"] == "ff"

    def test_camera_status_ff_and_short_optional_tail(self) -> None:
        """Camera sentinels and a missing optional tail retain safe defaults."""
        body = _camera_status_body()[:59]
        body[19] = 0xFF
        body[20] = 0xFF
        body[25:29] = [0xFF, 150, 0, 0xFF]
        response = MessageX9BResponse(
            _frame(MessageType.query, body),
            status_v4_protocol=True,
        )
        attrs = response.attributes
        assert attrs["steam_quantity"] == "ff"
        assert attrs["mouthfeel"] == "ff"
        assert attrs["weight"] == 0
        assert attrs["people_number"] == 0
        assert attrs["cur_temperature"] == 0
        assert attrs["cur_temperature_above"] == 0
        assert attrs["cur_temperature_underside"] == 0
        assert attrs["cook_id_timestamp"] == "ff"

    def test_camera_capability_adds_modes_without_changing_status_map(self) -> None:
        """Camera-only Lua modes decode only after capability selection."""
        body = _camera_status_body()
        body[7:9] = [0xA5, 0x03]
        camera = MessageX9BResponse(
            _frame(MessageType.query, body),
            status_v4_protocol=True,
        )
        legacy = MessageX9BResponse(_frame(MessageType.query, body[:60]))
        assert camera.attributes["work_mode"] == "air_blast_humidity_control"
        assert legacy.attributes["work_mode"] == "ff"

    @pytest.mark.parametrize(
        ("error_count", "expected_length"),
        [(0, 69), (1, 69), (3, 73), (7, 81)],
    )
    def test_complete_v4_status_enables_layout_capability(
        self,
        error_count: int,
        expected_length: int,
    ) -> None:
        """A complete dynamic status tail identifies only the V4 layout."""
        body = _camera_status_body(error_count)
        assert len(body) == expected_length
        response = MessageX9BResponse(_frame(MessageType.query, body))
        assert X9BProtocol.STATUS in response.detected_protocols
        assert X9BProtocol.STATUS_V4 in response.detected_protocols
        assert X9BProtocol.CAMERA_OTA not in response.detected_protocols
        assert response.response_protocol == X9BProtocol.STATUS
        evidence = response.protocol_evidence[X9BProtocol.STATUS_V4]
        assert f"body length {expected_length}" in evidence
        assert f"error count {error_count}" in evidence
        assert f"required length {expected_length}" in evidence
        assert response.attributes["fire_power"] == "fire_power_5"

    @pytest.mark.parametrize(
        ("body_length", "error_count"),
        [(69, 2), (81, 8)],
    )
    def test_truncated_v4_tail_does_not_select_layout(
        self,
        body_length: int,
        error_count: int,
    ) -> None:
        """A body shorter than its declared dynamic tail is not V4 evidence."""
        body = _camera_status_body(error_count)[:body_length]
        response = MessageX9BResponse(_frame(MessageType.query, body))
        assert response.detected_protocols == {X9BProtocol.STATUS}
        assert X9BProtocol.STATUS_V4 not in response.protocol_evidence

    def test_v4_unknown_error_count_and_appended_bytes_are_complete(self) -> None:
        """Lua's 0xFF count and future appended bytes keep one reserved slot."""
        body = _camera_status_body(0)
        body[39] = 0xFF
        body.extend([0xAA, 0x55])
        response = MessageX9BResponse(_frame(MessageType.notify1, body))
        assert X9BProtocol.STATUS_V4 in response.detected_protocols
        evidence = response.protocol_evidence[X9BProtocol.STATUS_V4]
        assert "body length 71" in evidence
        assert "error count 0" in evidence
        assert "required length 69" in evidence

    def test_camera_status_truncated_error_and_missing_tail(self) -> None:
        """A truncated error list and absent optional tail decode safely."""
        body = _camera_status_body(error_count=2)[:41]
        response = MessageX9BResponse(
            _frame(MessageType.query, body),
            status_v4_protocol=True,
        )
        attrs = response.attributes
        assert response.detected_protocols == {X9BProtocol.STATUS}
        assert attrs["error_values"] == []
        assert attrs["clean_scale"] == 0
        assert attrs["ota"] == 0
        assert attrs["camera_status"] == "off"
        assert attrs["clean_sink_ponding"] == 0

    @pytest.mark.parametrize(
        ("prompt", "attribute"),
        [
            (0x05, "add_sauce"),
            (0x06, "stir"),
            (0x07, "recipe_general_prompt"),
        ],
    )
    def test_camera_prompt_variants(self, prompt: int, attribute: str) -> None:
        """Each camera recipe prompt uses its own low-six-bit value."""
        body = _camera_status_body()
        body[42] = prompt
        response = MessageX9BResponse(
            _frame(MessageType.query, body),
            status_v4_protocol=True,
        )
        assert response.attributes[attribute] == 1

    def test_camera_fresh_mouthfeel_people_and_zero_timestamp(self) -> None:
        """Small portions, fresh mouthfeel and an empty timestamp follow Lua."""
        body = _camera_status_body()
        body[19] = 3
        body[20] = 4
        body[63:69] = [0, 0, 0, 0, 0, 0]
        response = MessageX9BResponse(
            _frame(MessageType.query, body),
            status_v4_protocol=True,
        )
        attrs = response.attributes
        assert attrs["mouthfeel"] == "fresh"
        assert attrs["weight"] == 0
        assert attrs["people_number"] == 4
        assert attrs["cook_id_timestamp"] == "ff"

    @pytest.mark.parametrize(
        ("download", "install", "expected"),
        [
            (1, 0, "downloading"),
            (2, 0, "download_success"),
            (3, 0, "download_failure"),
            (0, 1, "installing"),
            (0, 2, "install_success"),
            (0, 3, "install_failure"),
            (0, 0, "ff"),
        ],
    )
    def test_camera_ota_response(
        self,
        download: int,
        install: int,
        expected: str,
    ) -> None:
        """The distinctive camera OTA response promotes and decodes its state."""
        body = [0x65, 0x00, 0x02, 1, 2, 3, 0, 0, 0, 0, 88, download, install]
        response = MessageX9BResponse(_frame(MessageType.query, body))
        assert response.detected_protocols == {X9BProtocol.CAMERA_OTA}
        assert response.response_protocol == X9BProtocol.CAMERA_OTA
        assert X9BProtocol.STATUS_V4 not in response.detected_protocols
        assert response.attributes == {
            "ota_status_hardware": "camera",
            "camera_version": "V1.2.3",
            "download_progress": 88,
            "ota_status": expected,
            "report_type": "03",
        }

    def test_short_camera_ota_response_does_not_promote(self) -> None:
        """A prefix without the distinctive response fields is insufficient."""
        response = MessageX9BResponse(
            _frame(MessageType.query, [0x65, 0x00, 0x02]),
        )
        assert X9BProtocol.CAMERA_OTA not in response.detected_protocols
        assert response.attributes == {}

    def test_camera_ota_enables_camera_for_every_identity(self) -> None:
        """A valid camera response is sufficient for every 0x9B identity."""
        body = [0x65, 0x00, 0x02, 1, 2, 3, 0, 0, 0, 0, 88, 1, 0]
        response = MessageX9BResponse(
            _frame(MessageType.query, body),
            status_v4_protocol=False,
        )
        assert response.detected_protocols == {X9BProtocol.CAMERA_OTA}

    def test_camera_ota_prefix_in_set_response_does_not_promote(self) -> None:
        """Only Lua report types 0x03/0x04 identify a camera OTA response."""
        body = [0x65, 0x00, 0x02, 1, 2, 3, 0, 0, 0, 0, 88, 1, 0]
        response = MessageX9BResponse(_frame(MessageType.set, body))
        assert X9BProtocol.CAMERA_OTA not in response.detected_protocols

    def test_unknown_query_body_is_ignored(self) -> None:
        """An unknown query sub-command does not invent attributes."""
        unknown = MessageX9BResponse(_frame(MessageType.query, [0x66]))
        assert unknown.attributes == {}
