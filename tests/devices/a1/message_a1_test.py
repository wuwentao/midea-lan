"""Test a1 message."""

import pytest

from midealan.const import ProtocolVersion
from midealan.devices.a1.message import (
    GroupOneQuery,
    MessageA1Base,
    MessageA1Response,
    MessageQuery,
    MessageSet,
    NewProtocolQuery,
    NewProtocolSet,
    NewProtocolTags,
)
from midealan.message import ListTypes, MessageType


class TestMessageA1Base:
    """Test A1 Message Base."""

    def test_message_id_increment(self) -> None:
        """Test message Id Increment."""
        msg = MessageA1Base(
            protocol_version=ProtocolVersion.V1,
            message_type=MessageType.query,
            body_type=ListTypes.X01,
        )
        msg2 = MessageA1Base(
            protocol_version=ProtocolVersion.V1,
            message_type=MessageType.query,
            body_type=ListTypes.X01,
        )
        assert msg2._message_id == msg._message_id + 1
        # test reset
        for _ in range(100 - msg2._message_id):
            msg = MessageA1Base(
                protocol_version=ProtocolVersion.V1,
                message_type=MessageType.query,
                body_type=ListTypes.X01,
            )
        assert msg._message_id == 1

    def test_body_not_implemented(self) -> None:
        """Test body not implemented."""
        msg = MessageA1Base(
            protocol_version=ProtocolVersion.V1,
            message_type=MessageType.query,
            body_type=ListTypes.X01,
        )
        with pytest.raises(NotImplementedError):
            _ = msg.body


class TestMessageQuery:
    """Test Message Query."""

    def test_query_body(self) -> None:
        """Test query body."""
        query = MessageQuery(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray(
            [
                0x41,
                0x81,
                0x00,
                0xFF,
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
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
            ],
        )
        assert query.body[:-2] == expected_body


class TestGroupOneQuery:
    """Test the A1 compressor and evaporator group query."""

    def test_query_body(self) -> None:
        """Test the exact group-one request body."""
        query = GroupOneQuery(protocol_version=ProtocolVersion.V1)
        assert query.body[:-2] == bytearray([0x41, 0x21, 0x01, 0x41, 0x00, 0x01])


class TestNewProtocolQuery:
    """Test Message New Protocol Query."""

    def test_new_protocol_query_body(self) -> None:
        """Test new protocol query body."""
        query = NewProtocolQuery(protocol_version=ProtocolVersion.V1)
        expected_body = bytearray(
            [0xB1, 1, NewProtocolTags.light & 0xFF, NewProtocolTags.light >> 8],
        )
        assert query.body[:-2] == expected_body

    def test_new_protocol_query_body_without_light(self) -> None:
        """Test new protocol query body without light in the response."""
        header = bytearray(
            [
                0xAA,
                0x00,
                0xA1,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x01,
                0x03,
            ],
        )
        body = bytearray(10)
        body[0] = 0xB0
        body[1] = 0x01
        body[2] = 0x34
        body[3] = 0x12
        body[5] = 0x01
        body[6] = 0x01
        response = MessageA1Response(header + body)
        assert not hasattr(response, "light")


class TestMessageSet:
    """Test Message Set."""

    def test_set_body(self) -> None:
        """Test set body."""
        msg_set = MessageSet(protocol_version=ProtocolVersion.V1)
        msg_set.anion = True
        msg_set.pump = True
        msg_set.pump_enable = True

        expected_body = bytearray([msg_set.body_type]) + bytearray(
            [
                msg_set.power | msg_set.prompt_tone | 0x02,
                msg_set.mode,
                msg_set.fan_speed,
                0x00,
                0x00,
                0x00,
                msg_set.target_humidity,
                msg_set.child_lock,
                0x58,
                msg_set.swing,
                0x00,
                0x00,
                msg_set.water_level_set,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
            ],
        )
        assert msg_set.body[:-2] == expected_body

    def test_set_body_filter_reset(self) -> None:
        """Test the filter reset flag sets only byte 9 bit 7."""
        msg_set = MessageSet(protocol_version=ProtocolVersion.V1)
        msg_set.anion = True
        baseline = msg_set.body[:-2]
        assert baseline[9] & 0x80 == 0

        msg_set.filter_reset = True
        reset_body = msg_set.body[:-2]
        assert reset_body[9] == baseline[9] | 0x80
        assert reset_body[:9] == baseline[:9]
        assert reset_body[10:] == baseline[10:]


class TestNewProtocolSet:
    """Test Message New Protocol Set."""

    def test_new_protocol_set_body(self) -> None:
        """Test new protocol set body."""
        msg_set = NewProtocolSet(protocol_version=ProtocolVersion.V1)
        msg_set.light = True
        expected_body = bytearray(b"\xb0\x01[\x00\x01\x01")
        assert msg_set.body[:-2] == expected_body
        msg_set.light = False
        expected_body = bytearray(b"\xb0\x01[\x00\x01\x00")
        assert msg_set.body[:-2] == expected_body
        msg_set.light = None
        expected_body = bytearray(b"\xb0\x00")
        assert msg_set.body[:-2] == expected_body


class TestMessageA1Response:
    """Test Message A1 Response."""

    def test_a1_general_response(self) -> None:
        """Test general response."""
        header = bytearray(
            [
                0xAA,
                0x00,
                0xA1,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x01,
                0x03,
            ],
        )
        body = bytearray(21)
        body[0] = 0xA0
        body[1] = 0b00000001  # Power on (1)
        body[2] = 0b00000010  # Mode (2)
        body[3] = 0b00000100  # Fan speed (4)
        body[7] = 40  # Target humidity (40)
        body[8] = 0b10000000  # Child lock on (128)
        body[9] = 0b01011000  # Anion on (64), pump enabled (16), pump on (8)
        body[10] = 0b00111111  # Tank (63)
        body[15] = 50  # Water level set (50)
        body[16] = 45  # Current humidity (45)
        body[17] = 100  # Current temperature (75 degrees C, since (100 - 50) / 2 = 25)
        body[19] = 0b00100000  # Swing on (32)
        response = MessageA1Response(header + body)
        assert hasattr(response, "power")
        assert hasattr(response, "mode")
        assert response.mode == 2
        assert hasattr(response, "fan_speed")
        assert response.fan_speed == 1
        assert hasattr(response, "target_humidity")
        assert response.target_humidity == 40
        assert hasattr(response, "child_lock")
        assert hasattr(response, "anion")
        assert hasattr(response, "pump")
        assert hasattr(response, "pump_enable")
        assert hasattr(response, "tank")
        assert response.tank == 63
        assert hasattr(response, "water_level_set")
        assert response.water_level_set == 50
        assert hasattr(response, "current_humidity")
        assert response.current_humidity == 45
        assert hasattr(response, "current_temperature")
        assert response.current_temperature == 25
        assert hasattr(response, "swing")

    @pytest.mark.parametrize(
        ("message_hex", "compressor", "evaporator_temperature"),
        [
            (
                "aa1fa100000000000803c82101c13200000000004e340000000000000036b3ed",
                True,
                1.0,
            ),
            (
                "aa1fa100000000000803c82101c10000000000004c4400000000000000415960",
                False,
                9.0,
            ),
        ],
    )
    def test_a1_group_one_response(
        self,
        message_hex: str,
        compressor: bool,
        evaporator_temperature: float,
    ) -> None:
        """Test captured running and idle group-one replies."""
        response = MessageA1Response(bytearray.fromhex(message_hex))
        assert response.compressor is compressor
        assert response.evaporator_temperature == evaporator_temperature
        assert not hasattr(response, "power")

    def test_a1_short_group_one_response_is_ignored(self) -> None:
        """Test a truncated group reply does not enter the general C8 decoder."""
        header = bytearray([0xAA, 0, 0xA1, 0, 0, 0, 0, 0, 1, 3])
        response = MessageA1Response(
            header + bytearray([0xC8, 0x21, 0x01, 0xC1, 0]),
        )
        assert not hasattr(response, "compressor")
        assert not hasattr(response, "power")

    def test_a1_general_c8_response_uses_standard_decoder(self) -> None:
        """Test an ordinary C8 status is not mistaken for group telemetry."""
        message = bytearray.fromhex(
            "aa23a100000000000803c80101507f7f005500000000000000003d60000000000040eafd",
        )
        response = MessageA1Response(message)
        assert hasattr(response, "power")
        assert hasattr(response, "mode")
        assert hasattr(response, "target_humidity")
        assert response.power is True
        assert response.mode == 1
        assert response.target_humidity == 85
        assert not hasattr(response, "compressor")

    def test_a1_new_protocol_message_query(self) -> None:
        """Test A1 new protocol message query."""
        header = bytearray(
            [
                0xAA,
                0x00,
                0xA1,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x01,
                0x03,
            ],
        )
        body = bytearray(8)
        body[0] = 0xB0  # Body type
        body[1] = 0x01  # param count
        body[2] = 0x5B  # light param low byte
        body[3] = 0x00  # light param high byte
        body[5] = 0x01  # light value length
        body[6] = 0x01  # light value
        response = MessageA1Response(header + body)
        assert hasattr(response, "light")
        assert response.light

    def test_a1_notify2_ignored_when_body_type_is_not_a0(self) -> None:
        """Test notify2 messages with non-A0 bodies fall through unchanged."""
        header = bytearray(
            [
                0xAA,
                0x00,
                0xA1,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x01,
                0x05,
            ],
        )
        body = bytearray(8)
        body[0] = 0xB0
        body[1] = 0x01
        body[2] = 0x5B
        body[3] = 0x00
        body[5] = 0x01
        body[6] = 0x01
        response = MessageA1Response(header + body)
        assert not hasattr(response, "light")
        assert not hasattr(response, "power")

    def test_a1_general_notify_response(self) -> None:
        """Test general notify response."""
        header = bytearray(
            [
                0xAA,
                0x00,
                0xA1,
                0x00,
                0x00,
                0x00,
                0x00,
                0x00,
                0x01,
                0x05,
            ],
        )
        body = bytearray(21)
        body[0] = 0xA0  # Body type
        body[1] = 0b00000001  # Power on (1)
        body[2] = 0b00000010  # Mode (2)
        body[3] = 0b00000110  # Fan speed (6)
        body[7] = 40  # Target humidity (40)
        body[8] = 0b10000000  # Child lock on (128)
        body[9] = 0b01010000  # Anion on (64), pump enabled (16), pump off (0)
        body[10] = 0b00111111  # Tank (63)
        body[15] = 50  # Water level set (50)
        body[16] = 45  # Current humidity (45)
        body[17] = 100  # Current temperature (75 degrees C, since (100 - 50) / 2 = 25)
        body[19] = 0b00100000  # Swing on (32)
        response = MessageA1Response(header + body)
        assert hasattr(response, "power")
        assert hasattr(response, "mode")
        assert response.mode == 2
        assert hasattr(response, "fan_speed")
        assert response.fan_speed == 6
        assert hasattr(response, "target_humidity")
        assert response.target_humidity == 40
        assert hasattr(response, "child_lock")
        assert hasattr(response, "anion")
        assert hasattr(response, "pump")
        assert hasattr(response, "pump_enable")
        assert hasattr(response, "tank")
        assert response.tank == 63
        assert hasattr(response, "water_level_set")
        assert response.water_level_set == 50
        assert hasattr(response, "current_humidity")
        assert response.current_humidity == 45
        assert hasattr(response, "current_temperature")
        assert response.current_temperature == 25
        assert hasattr(response, "swing")
