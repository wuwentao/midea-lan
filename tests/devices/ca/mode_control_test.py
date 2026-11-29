"""Test Midea CA refrigerator mode control."""

import asyncio
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from midealan.const import DeviceType, ProtocolVersion
from midealan.device import MessageResult, MideaDevice
from midealan.devices.ca import (
    CAModeStatusUnavailableError,
    CAModeWritePendingError,
    DeviceAttributes,
    MideaCADevice,
)
from midealan.devices.ca.message import (
    MessageCAResponse,
    MessageQuery,
    build_ca_mode_body,
)
from midealan.exceptions import ValueWrongType
from midealan.message import ListTypes, MessageBase, MessageQuestCustom, MessageType

DEFAULT_CA_MODE_BODY_LENGTH = 61
LUA_CA_MODE_BODY_LENGTHS = (31, 40, 61, 120, 138)


def _device(
    model: str = "310Z999Z",
    subtype: int = 56,
    manufacturer_code: str = "1234",
    protocol_code: int | None = None,
) -> MideaCADevice:
    """Build a standard Midea CA refrigerator fixture."""
    device = MideaCADevice(
        name="CA refrigerator",
        device_id=1,
        ip_address="192.0.2.1",
        port=6444,
        token="AA",
        key="BB",
        device_protocol=ProtocolVersion.V3,
        model=model,
        subtype=subtype,
        customize="",
        manufacturer_code=manufacturer_code,
        protocol_code=protocol_code,
    )
    writer = MagicMock()
    loop = MagicMock()
    device._writer = writer
    device._stream_loop = loop
    loop.call_soon_threadsafe.side_effect = lambda callback, *args: callback(*args)
    # Most protocol tests need deterministic synchronous dispatch. Dedicated
    # asyncio ordering tests remove this instance override and exercise the
    # production deferred coroutine below.
    object.__setattr__(
        device,
        "_start_ca_mode_write",
        lambda pending, _writer, _loop: device._send_ca_mode_write(pending, None),
    )
    return device


def _status(
    mode: int = 0,
    message_type: MessageType = MessageType.query,
    body_type: ListTypes = ListTypes.X00,
    body_length: int = DEFAULT_CA_MODE_BODY_LENGTH,
) -> bytes:
    """Build a complete general-status response with a variable-length body."""
    body = bytearray(body_length)
    body[0] = body_type
    body[1] = mode
    body[2:] = bytes(range(2, body_length))
    header = bytearray(
        [0xAA, 0, 0, 0, 0, 0, 0, 0, ProtocolVersion.V3, message_type],
    )
    return bytes(header + body + bytearray([0]))


def _complete_send(*_args: object, **kwargs: object) -> None:
    """Run the transport acknowledgement used by synchronous send mocks."""
    on_sent = kwargs.get("on_sent")
    if callable(on_sent):
        on_sent()


@pytest.mark.parametrize(
    ("attribute", "mask"),
    [
        (DeviceAttributes.storage_mode, 0x01),
        (DeviceAttributes.freezing_mode, 0x02),
        (DeviceAttributes.holiday_mode, 0x10),
    ],
)
def test_mode_set_changes_only_requested_bit(
    attribute: DeviceAttributes,
    mask: int,
) -> None:
    """Each mode uses its documented bit and preserves all other bytes."""
    original = bytes([0, 0xA0, *range(2, DEFAULT_CA_MODE_BODY_LENGTH)])
    changed = build_ca_mode_body(original, mask, True)
    assert len(changed) == DEFAULT_CA_MODE_BODY_LENGTH
    assert changed[0] == 0
    assert changed[1] == original[1] | mask
    assert changed[2:] == original[2:]
    assert build_ca_mode_body(changed, mask, False) == original
    assert attribute.value in {"storage_mode", "freezing_mode", "holiday_mode"}


@pytest.mark.parametrize(
    ("attribute", "mask", "enabled_checksum"),
    [
        (DeviceAttributes.storage_mode, 0x01, 0x27),
        (DeviceAttributes.freezing_mode, 0x02, 0x26),
        (DeviceAttributes.holiday_mode, 0x10, 0x18),
    ],
)
@pytest.mark.parametrize("enabled", [False, True])
def test_production_setter_serializes_exact_mode_frame(
    attribute: DeviceAttributes,
    mask: int,
    enabled_checksum: int,
    enabled: bool,
) -> None:
    """Every writable mode and direction emits the exact CA SET frame."""
    initial_mode = 0xA0 if enabled else 0xA0 | mask
    expected_mode = initial_mode | mask if enabled else initial_mode & ~mask
    device = _device()
    device.process_message(_status(initial_mode))

    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(attribute.value, enabled)

    command = send.call_args.args[0]
    expected_body = bytes([0x00, expected_mode, *range(2, 61)])
    expected_frame = bytearray.fromhex("aa47ca00000000000002") + expected_body
    expected_frame.append(enabled_checksum if enabled else 0x28)
    assert command._message_type == MessageType.set
    assert bytes(command.serialize()) == bytes(expected_frame)


@pytest.mark.parametrize("body_length", LUA_CA_MODE_BODY_LENGTHS)
def test_mode_body_preserves_lua_revision_length(body_length: int) -> None:
    """Keep the complete SET length used by each standard Midea CA Lua family."""
    original = bytes([0, 0, *range(2, body_length)])
    changed = build_ca_mode_body(original, 0x10, True)
    assert len(changed) == body_length
    assert changed[1] == 0x10
    assert changed[2:] == original[2:]


def test_mode_body_zero_pads_to_protocol_set_length() -> None:
    """A shorter status body is padded without changing reported bytes."""
    original = bytes([0, 0, *range(2, 35)])
    changed = build_ca_mode_body(original, 0x10, True, 40)
    assert len(changed) == 40
    assert changed[:35] == bytes([0, 0x10, *range(2, 35)])
    assert changed[35:] == bytes(5)


def test_mode_body_trims_to_protocol_set_length() -> None:
    """A longer status body is trimmed to the generic Lua SET allocation."""
    original = bytes([0, 0, *range(2, 61)])
    changed = build_ca_mode_body(original, 0x02, True, 40)
    assert changed == bytes([0, 0x02, *range(2, 40)])


@pytest.mark.parametrize("body_length", [0, 1, 2, 24, 30])
def test_body_rejects_incomplete_lua_status(body_length: int) -> None:
    """Bodies shorter than the oldest complete CA Lua status are unsafe."""
    with pytest.raises(ValueError, match="at least 31 bytes"):
        build_ca_mode_body(bytes(body_length), 0x01, True)


def test_missing_or_stale_status_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """Absent and older-than-two-minutes status bodies request a fresh read."""
    device = _device()
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        with pytest.raises(CAModeStatusUnavailableError, match="fresh device status"):
            device.set_attribute(DeviceAttributes.storage_mode.value, True)
        send.assert_not_called()

        clock = [100.0]
        monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: clock[0])
        device.process_message(_status(0x00))
        clock[0] += 121.0
        with pytest.raises(CAModeStatusUnavailableError, match="fresh device status"):
            device.set_attribute(DeviceAttributes.storage_mode.value, True)
        send.assert_not_called()


def test_invalid_status_body_is_not_cached() -> None:
    """A short CA response does not create a writable status cache."""
    device = _device()
    short_body = bytes(
        [0xAA, 0, 0, 0, 0, 0, 0, 0, ProtocolVersion.V3, MessageType.query, 0, 0],
    )
    device.process_message(short_body)
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        with pytest.raises(CAModeStatusUnavailableError, match="fresh device status"):
            device.set_attribute(DeviceAttributes.holiday_mode.value, True)
        send.assert_not_called()


def test_parse_message_always_clears_receive_marker() -> None:
    """CA receipt metadata is scoped to one parsed transport frame."""
    device = _device()
    device._message_received()

    with patch.object(
        MideaDevice,
        "parse_message",
        return_value=MessageResult.SUCCESS,
    ) as parse:
        assert device.parse_message(b"frame") == MessageResult.SUCCESS

    parse.assert_called_once_with(b"frame")
    assert device._ca_mode_received_event_order is None
    assert device._ca_mode_received_at is None


def test_parse_message_clears_receive_marker_when_dispatch_fails() -> None:
    """Malformed input cannot leak receipt ordering into the next frame."""
    device = _device()
    device._message_received()

    with (
        patch.object(MideaDevice, "parse_message", side_effect=ValueError("bad")),
        pytest.raises(ValueError, match="bad"),
    ):
        device.parse_message(b"frame")

    assert device._ca_mode_received_event_order is None
    assert device._ca_mode_received_at is None


def test_partial_frame_retains_its_first_read_marker() -> None:
    """A split frame keeps the order of the read that supplied its first byte."""
    device = _device()
    device._message_received()
    first_order = device._ca_mode_received_event_order
    first_received_at = device._ca_mode_received_at
    device._buffer = b"partial transport frame"

    with patch.object(
        MideaDevice,
        "parse_message",
        return_value=MessageResult.PADDING,
    ):
        assert device.parse_message(b"first") == MessageResult.PADDING

    device._message_received()
    assert device._ca_mode_received_event_order == first_order
    assert device._ca_mode_received_at == first_received_at

    device._buffer = b""
    with patch.object(
        MideaDevice,
        "parse_message",
        return_value=MessageResult.SUCCESS,
    ):
        assert device.parse_message(b"last") == MessageResult.SUCCESS
    assert device._ca_mode_received_event_order is None
    assert device._ca_mode_received_at is None


def test_closed_connection_invalidates_remaining_batch_reports() -> None:
    """A report decoded after its connection closes cannot repopulate state."""
    device = _device()
    device._message_received()
    device.process_message(_status(0x01))

    device.close_socket()
    assert device.process_message(_status(0x02)) == {}
    assert device._ca_mode_status is None
    device._message_dispatch_complete()


def test_same_connection_batch_reports_remain_eligible() -> None:
    """Later reports in an active decoded batch can replace earlier state."""
    device = _device()
    device._message_received()
    device.process_message(_status(0x01))
    device.process_message(_status(0x02))
    device._message_dispatch_complete()

    assert device._ca_mode_status is not None
    assert device._ca_mode_status.body[1] == 0x02


def test_unsupported_and_invalid_mode_writes_are_rejected() -> None:
    """Only boolean writes to verified mode attributes reach the transport."""
    device = _device()
    device.set_attribute("unknown", True)
    with pytest.raises(ValueWrongType, match="Expected bool"):
        device.set_attribute(DeviceAttributes.storage_mode.value, 1.0)


def test_toshiba_write_return_path_remains_a_no_op() -> None:
    """A Toshiba write cannot fall through into the Midea mode implementation."""
    device = _device()
    device._toshiba_protocol = True
    with patch.object(device, "reject_toshiba_write"):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    assert vars(device)["_ca_mode_pending"] is None


def test_toshiba_query_path_is_preserved() -> None:
    """Toshiba devices continue to use their family-specific query builder."""
    device = _device()
    device._toshiba_protocol = True
    with patch.object(device, "build_toshiba_query", return_value=[]) as query:
        assert device.build_query() == []
    query.assert_called_once_with()


def test_midea_query_path_is_preserved() -> None:
    """Midea CA devices retain the normal MessageQuery request."""
    device = _device()
    queries = device.build_query()
    assert len(queries) == 1
    assert isinstance(queries[0], MessageQuery)


@pytest.mark.parametrize(
    ("model", "subtype", "protocol_code", "status_length", "set_length"),
    [
        ("LEGACY-CA5", 1, 5, 31, 31),
        ("LEGACY-CA5", 1, 5, 40, 31),
        ("LOCAL-CA16", 2, 16, 35, 40),
        ("LOCAL-CA16", 2, 16, 61, 40),
        ("GENERIC-CA21", 3, 21, 40, 61),
        ("GENERIC-CA21", 3, 21, 80, 61),
        ("310A1586", 1, 21, 35, 35),
        ("310A1792", 1, 21, 40, 40),
        ("310A2111", 56, 21, 120, 120),
        ("UNKNOWN", 3, 99, 35, 35),
    ],
)
def test_standard_midea_ca_models_use_their_lua_set_length(
    model: str,
    subtype: int,
    protocol_code: int | None,
    status_length: int,
    set_length: int,
) -> None:
    """Use generic fixed lengths while retaining model-specific wire lengths."""
    device = _device(
        model=model,
        subtype=subtype,
        manufacturer_code="0000",
        protocol_code=protocol_code,
    )
    device.process_message(_status(body_length=status_length))

    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)

    command = send.call_args.args[0]
    assert len(command.body) == set_length
    assert command.body[1] == 0x01
    preserved_length = min(status_length, set_length)
    assert command.body[2:preserved_length] == bytes(range(2, preserved_length))
    assert command.body[preserved_length:] == bytes(set_length - preserved_length)


def test_flex_zone_status_derives_variable_mode() -> None:
    """The existing 310A2111 temperature-derived mode remains published."""
    device = _device()
    device._model = "310A2111"
    device._subtype = 56
    status = bytearray(_status())
    status[10 + 3] = 25
    with patch.object(
        device,
        "process_toshiba_message",
        return_value=None,
    ):
        result = device.process_message(bytes(status))
    assert result[DeviceAttributes.variable_mode] == "baby"


def test_toshiba_status_dispatch_returns_before_midea_parser() -> None:
    """Decoded Toshiba statuses bypass Midea CA mode status handling."""
    device = _device()
    expected = {"power": True}
    with patch.object(device, "process_toshiba_message", return_value=expected):
        assert device.process_message(b"frame") == expected


def test_toshiba_frame_status_is_still_decoded() -> None:
    """The CA Toshiba decoder remains available after mode-cache additions."""
    device = _device()
    device._toshiba_protocol = True
    with patch.object(device, "process_toshiba_message", return_value={"power": True}):
        assert device.process_message(b"frame") == {"power": True}


def test_set_requires_status_and_waits_for_next_status() -> None:
    """Writes require a fresh status and a later status releases the guard."""
    device = _device()
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        with pytest.raises(CAModeStatusUnavailableError, match="fresh device status"):
            device.set_attribute(DeviceAttributes.storage_mode.value, True)
        send.assert_not_called()

        device.process_message(_status(0x00))
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        send.assert_called_once()
        command = send.call_args.args[0]
        assert isinstance(command, MessageQuestCustom)
        expected = bytes([0x00, 0x01, *range(2, 61)])
        assert command.serialize()[10:-1] == expected

        with pytest.raises(CAModeWritePendingError, match="waiting for device"):
            device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 1

        device.process_message(_status(0x01))
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 2


def test_notify02_general_status_is_a_valid_set_template() -> None:
    """General-status notifications preserve existing mode bits."""
    device = _device()
    device.process_message(_status(0x01, MessageType.notify1, ListTypes.X02))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
    command = send.call_args.args[0]
    assert command.serialize()[10:-1] == bytes([0x00, 0x03, *range(2, 61)])


def test_mismatched_status_notification_is_not_a_set_template() -> None:
    """Only query/X00 and notify1/X02 general statuses are writable templates."""
    device = _device()
    device.process_message(_status(0x01, MessageType.query, ListTypes.X02))
    with (
        patch.object(device, "build_send", side_effect=_complete_send) as send,
        pytest.raises(CAModeStatusUnavailableError, match="fresh device status"),
    ):
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
    send.assert_not_called()


def test_non_status_message_type_is_not_a_set_template() -> None:
    """SET responses never become a read-modify-write status template."""
    device = _device()
    device.process_message(_status(0x01, MessageType.set, ListTypes.X00))
    with (
        patch.object(device, "build_send", side_effect=_complete_send) as send,
        pytest.raises(CAModeStatusUnavailableError, match="fresh device status"),
    ):
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
    send.assert_not_called()


def test_set_response_does_not_publish_optimistic_state() -> None:
    """A SET echo cannot change public state before authoritative confirmation."""
    device = _device()
    device.process_message(_status(0x00))
    attributes = dict(device.attributes)

    status = device.process_message(_status(0x01, MessageType.set, ListTypes.X00))

    assert status == {}
    assert device.attributes == attributes


def test_set_response_waits_for_authoritative_query_before_next_write() -> None:
    """A SET response neither releases the guard nor becomes a template."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        pending = device._ca_mode_pending
        assert pending is not None
        assert pending.sent_order is not None
        assert pending.sent_at is not None

        device.process_message(_status(0x01, MessageType.set, ListTypes.X00))
        assert device._ca_mode_pending is pending
        assert device._ca_mode_status is not None
        assert device._ca_mode_status.body[1] == 0x00

        pending.confirmation_order = pending.sent_order + 1
        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x01)),
            event_order=pending.confirmation_order + 1,
            received_at=pending.sent_at + 1,
        )
        assert vars(device)["_ca_mode_pending"] is None
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 2
        assert send.call_args.args[0].body[1] == 0x03


def test_set_response_does_not_replace_newer_device_status() -> None:
    """A SET echo cannot overwrite an authoritative post-write query."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        pending = device._ca_mode_pending
        assert pending is not None
        assert pending.sent_order is not None
        assert pending.sent_at is not None
        device.process_message(_status(0x00))
        assert device._ca_mode_status is not None

        device.process_message(_status(0x01, MessageType.set, ListTypes.X00))
        assert device._ca_mode_pending is pending
        assert device._ca_mode_status.body[1] == 0x00


def test_rejected_set_response_releases_guard_and_reports_mismatch(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A fresh post-SET query releases a rejected mode without a long delay."""
    caplog.set_level(logging.DEBUG, logger="midealan.devices.ca")
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.holiday_mode.value, True)
        pending = device._ca_mode_pending
        assert pending is not None
        assert pending.sent_order is not None
        assert pending.sent_at is not None
        device.process_message(_status(0x00, MessageType.set, ListTypes.X00))
        assert device._ca_mode_pending is pending
        pending.confirmation_order = pending.sent_order + 1
        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x00)),
            event_order=pending.confirmation_order + 1,
            received_at=pending.sent_at + 1,
        )
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)

    device_state = vars(device)
    assert device_state["_ca_mode_status"].body[1] == 0x00
    assert send.call_count == 2
    assert send.call_args.args[0].body[1] == 0x02
    assert "requested value was not confirmed" in caplog.text


def test_rejected_set_response_sends_immediate_confirmation_query() -> None:
    """A rejected SET is resolved by one immediate authoritative X00 query."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.holiday_mode.value, True)
        pending = device._ca_mode_pending
        assert pending is not None
        assert pending.sent_order is not None
        assert pending.sent_at is not None
        pending.writer = device._writer

        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x00, MessageType.set, ListTypes.X00)),
            event_order=pending.sent_order + 1,
            received_at=pending.sent_at + 0.1,
        )

        assert send.call_count == 2
        assert isinstance(send.call_args.args[0], MessageQuery)
        assert pending.confirmation_order is not None
        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x00)),
            event_order=pending.confirmation_order + 1,
            received_at=pending.sent_at + 0.2,
        )

    assert vars(device)["_ca_mode_pending"] is None


def test_incomplete_set_response_waits_for_confirmation_query() -> None:
    """An incomplete SET result cannot release or replace device status."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        pending = device._ca_mode_pending
        assert pending is not None
        assert pending.sent_order is not None
        assert pending.sent_at is not None
        device.process_message(
            _status(
                0x01,
                MessageType.set,
                ListTypes.X00,
                body_length=30,
            ),
        )
        assert device._ca_mode_pending is pending
        assert device._ca_mode_status is not None
        assert device._ca_mode_status.body[1] == 0x00
        pending.confirmation_order = pending.sent_order + 1
        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x00)),
            event_order=pending.confirmation_order + 1,
            received_at=pending.sent_at + 1,
        )

    assert vars(device)["_ca_mode_pending"] is None
    send.assert_called_once()


@pytest.mark.parametrize(
    ("model", "protocol_code", "body_length"),
    [
        ("310Z999Z", 21, 61),
        ("310A1586", None, 120),
    ],
)
def test_set_response_length_never_makes_it_a_write_template(
    model: str,
    protocol_code: int | None,
    body_length: int,
) -> None:
    """SET results of any length wait for a later query or notification."""
    device = _device(model=model, protocol_code=protocol_code)
    device.process_message(_status(0x00, body_length=body_length))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        pending = device._ca_mode_pending
        assert pending is not None
        assert pending.sent_order is not None
        assert pending.sent_at is not None
        assert len(send.call_args.args[0].body) == body_length

        device.process_message(
            _status(
                0x01,
                MessageType.set,
                ListTypes.X00,
                body_length=31,
            ),
        )
        assert device._ca_mode_pending is pending
        pending.confirmation_order = pending.sent_order + 1
        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x01, body_length=body_length)),
            event_order=pending.confirmation_order + 1,
            received_at=pending.sent_at + 1,
        )

    assert vars(device)["_ca_mode_pending"] is None
    send.assert_called_once()


def test_older_set_response_cannot_replace_newer_cached_status() -> None:
    """Delayed SET dispatch preserves a newer query as device truth."""
    device = _device()
    device.process_message(_status(0x02))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        pending = device._ca_mode_pending
        assert pending is not None
        assert pending.sent_order is not None
        assert pending.sent_at is not None

        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x10)),
            event_order=pending.sent_order + 2,
            received_at=pending.sent_at + 2,
        )
        assert device._ca_mode_pending is not None

        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x01, MessageType.set, ListTypes.X00)),
            event_order=pending.sent_order + 1,
            received_at=pending.sent_at + 1,
        )
        assert device._ca_mode_pending is pending
        assert device._ca_mode_status is not None
        assert device._ca_mode_status.body[1] == 0x10

        pending.confirmation_order = pending.sent_order + 3
        device._remember_ca_mode_status(
            MessageCAResponse(_status(0x11)),
            event_order=pending.confirmation_order + 1,
            received_at=pending.sent_at + 3,
        )
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)

    assert send.call_count == 2
    assert send.call_args.args[0].body[1] == 0x13


def test_pre_write_set_receipt_cannot_release_pending_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A SET frame received before the wire write is not its acknowledgement."""
    device = _device()
    clock = [90.0]
    monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: clock[0])
    device.process_message(_status(0x00))
    clock[0] = 100.0
    device._message_received()
    with patch.object(device, "build_send", side_effect=_complete_send):
        clock[0] = 101.0
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        clock[0] = 102.0
        device.process_message(_status(0x01, MessageType.set, ListTypes.X00))
        device._message_dispatch_complete()

    assert device._ca_mode_pending is not None


@pytest.mark.asyncio
async def test_set_response_before_deferred_stream_write_cannot_release_guard() -> None:
    """A SET response cannot release either an unsent or sent request."""
    device = _device()
    del device._start_ca_mode_write
    device.process_message(_status(0x00))
    writer = MagicMock()
    loop = asyncio.get_running_loop()
    device._device_protocol_version = ProtocolVersion.V2
    device._writer = writer
    device._stream_loop = loop

    device.set_attribute(DeviceAttributes.storage_mode.value, True)
    device.process_message(_status(0x01, MessageType.set, ListTypes.X00))
    assert device._ca_mode_pending is not None
    assert device._ca_mode_pending.sent_order is None

    for _ in range(4):
        await asyncio.sleep(0)
    writer.write.assert_called_once()
    pending = device._ca_mode_pending
    assert pending is not None
    assert pending.sent_order is None
    assert pending.template_query_order is not None

    device.process_message(_status(0x00))
    assert writer.write.call_count == 2
    pending = device._ca_mode_pending
    assert pending is not None
    assert pending.sent_order is not None

    device.process_message(_status(0x01, MessageType.set, ListTypes.X00))
    assert device._ca_mode_pending is pending

    device.process_message(_status(0x01))
    assert device._ca_mode_pending is None


@pytest.mark.asyncio
async def test_one_shot_mode_write_reads_until_authoritative_confirmation() -> None:
    """A caller without the supervisor completes the full query/SET exchange."""
    device = _device()
    del device._start_ca_mode_write
    device.process_message(_status(0x00))
    device._device_protocol_version = ProtocolVersion.V2
    device._writer = MagicMock()
    device._stream_loop = asyncio.get_running_loop()
    device._reader = AsyncMock()
    device._reader.read.side_effect = [b"template", b"set", b"confirmation"]
    responses = [
        _status(0x00),
        _status(0x01, MessageType.set, ListTypes.X00),
        _status(0x01),
    ]

    def parse_response(_msg: bytes) -> MessageResult:
        try:
            device.process_message(responses.pop(0))
            return MessageResult.SUCCESS
        finally:
            device._message_dispatch_complete()

    with patch.object(device, "parse_message", side_effect=parse_response):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        for _ in range(4):
            await asyncio.sleep(0)
        await device.complete_pending_write()

    assert responses == []
    assert device._ca_mode_pending is None
    assert device.attributes[DeviceAttributes.storage_mode] is True
    assert device._writer.write.call_count == 3


@pytest.mark.asyncio
async def test_one_shot_mode_write_reports_rejected_confirmation() -> None:
    """A one-shot caller does not report success for an unchanged device bit."""
    device = _device()
    del device._start_ca_mode_write
    device.process_message(_status(0x00))
    device._device_protocol_version = ProtocolVersion.V2
    device._writer = MagicMock()
    device._stream_loop = asyncio.get_running_loop()
    device._reader = AsyncMock()
    device._reader.read.side_effect = [b"template", b"set", b"confirmation"]
    responses = [
        _status(0x00),
        _status(0x00, MessageType.set, ListTypes.X00),
        _status(0x00),
    ]

    def parse_response(_msg: bytes) -> MessageResult:
        try:
            device.process_message(responses.pop(0))
            return MessageResult.SUCCESS
        finally:
            device._message_dispatch_complete()

    with patch.object(device, "parse_message", side_effect=parse_response):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        for _ in range(4):
            await asyncio.sleep(0)
        with pytest.raises(CAModeWritePendingError, match="not confirmed"):
            await device.complete_pending_write()

    assert responses == []
    assert device._ca_mode_pending is None


@pytest.mark.asyncio
async def test_one_shot_mode_write_releases_failed_exchange() -> None:
    """A read failure cannot leave a one-shot mode reservation behind."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)

    with (
        patch.object(
            device,
            "_await_query_reply",
            new_callable=AsyncMock,
            side_effect=TimeoutError,
        ),
        pytest.raises(CAModeWritePendingError, match="did not complete"),
    ):
        await device.complete_pending_write()

    assert device._ca_mode_pending is None


@pytest.mark.asyncio
async def test_supervisor_remains_the_only_mode_reply_reader() -> None:
    """Completion leaves reads to an active supervisor service task."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    pending = device._ca_mode_pending
    device._is_run = True

    await device.complete_pending_write()

    assert device._ca_mode_pending is pending


@pytest.mark.asyncio
async def test_one_shot_completion_without_pending_write_is_noop() -> None:
    """A no-op setter needs no reader exchange."""
    device = _device()
    await device.complete_pending_write()


def test_unchanged_mode_does_not_send() -> None:
    """A requested mode value already reported by the device is a no-op."""
    device = _device()
    device.process_message(_status(0x01))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    send.assert_not_called()


def test_post_set_unconfirmed_status_keeps_pending_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newer status with the old bit cannot release a full-body write guard."""
    device = _device()
    clock = [100.0]
    monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: clock[0])
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        clock[0] += 1.0
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        clock[0] += 1.0
        device.process_message(_status(0x00))
        with pytest.raises(CAModeWritePendingError, match="waiting for device"):
            device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 1


@pytest.mark.asyncio
async def test_deferred_write_uses_latest_status_template() -> None:
    """A ready report is incorporated before the queued SET is serialized."""
    device = _device()
    del device._start_ca_mode_write
    device.process_message(_status(0x00))
    writer = MagicMock()
    loop = asyncio.get_running_loop()
    device._device_protocol_version = ProtocolVersion.V2
    device._writer = writer
    device._stream_loop = loop

    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        assert device._ca_mode_pending is not None
        assert device._ca_mode_pending.sent_order is None

        for _ in range(4):
            await asyncio.sleep(0)
        assert isinstance(send.call_args.args[0], MessageQuery)

        # The fresh template query reports Fast Freeze enabled. The subsequent
        # Fast Cool SET must preserve that bit.
        device.process_message(_status(0x02))

    assert send.call_count == 2
    assert send.call_args.args[0].body[1] == 0x03


@pytest.mark.asyncio
async def test_older_in_flight_query_cannot_become_set_template() -> None:
    """A periodic X00 reply must finish before the dedicated template query."""
    device = _device()
    del device._start_ca_mode_write
    device.process_message(_status(0x00))
    device._device_protocol_version = ProtocolVersion.V2
    device._writer = MagicMock()
    device._stream_loop = asyncio.get_running_loop()
    device._ca_x00_query_sent()

    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        for _ in range(3):
            await asyncio.sleep(0)
        send.assert_not_called()

        # This response belongs to the older periodic query. It can refresh the
        # cache, but it cannot trigger the pending control's SET construction.
        device.process_message(_status(0x02))
        for _ in range(3):
            await asyncio.sleep(0)
        assert send.call_count == 1
        assert isinstance(send.call_args.args[0], MessageQuery)

        # Only the response to the serialized template query may build the SET.
        device.process_message(_status(0x02))

    assert send.call_count == 2
    assert isinstance(send.call_args.args[0], MessageQuestCustom)
    assert send.call_args.args[0].body[1] == 0x03


def test_ca_x00_timeout_resets_only_the_matching_connection() -> None:
    """An uncorrelatable late reply is discarded by resetting its stream."""
    device = _device()
    device._ca_x00_query_sent()
    query = device._ca_x00_queries[0]
    with patch.object(device, "close_socket") as close:
        device._ca_x00_query_timed_out(query)
    close.assert_called_once_with()

    device._ca_x00_queries.clear()
    with patch.object(device, "close_socket") as close:
        device._ca_x00_query_timed_out(query)
    close.assert_not_called()


def test_periodic_ca_query_is_paused_during_mode_exchange() -> None:
    """No unrelated X00 response can interleave with template confirmation."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    with patch.object(MideaDevice, "build_send") as send:
        device.build_send(MessageQuery(ProtocolVersion.V3), query=True)
    send.assert_not_called()


def test_periodic_ca_query_tracks_its_ordered_response() -> None:
    """A normal refresh registers its X00 response before the next exchange."""
    device = _device()
    with patch.object(MideaDevice, "build_send", side_effect=_complete_send) as send:
        device.build_send(MessageQuery(ProtocolVersion.V3), query=True)

    send.assert_called_once()
    assert len(device._ca_x00_queries) == 1
    assert not device._ca_x00_idle.is_set()


def test_ca_query_tracker_drains_in_order_and_cancels_on_close() -> None:
    """Only an empty response queue is idle, and shutdown cancels timers."""
    device = _device()
    device._ca_x00_query_sent()
    device._ca_x00_query_sent()

    device._ca_x00_query_received()
    assert len(device._ca_x00_queries) == 1
    assert not device._ca_x00_idle.is_set()

    device._ca_x00_query_received()
    assert not device._ca_x00_queries
    assert device._ca_x00_idle.is_set()

    pending = MagicMock()
    device._ca_x00_query_sent()
    device._ca_x00_query_sent(pending)
    timeout = device._ca_x00_queries[1].timeout
    assert isinstance(timeout, MagicMock)
    with patch.object(MideaDevice, "close_socket"):
        device.close_socket()
    timeout.cancel.assert_called_once_with()
    assert not device._ca_x00_queries


def test_ca_x00_timeout_from_old_connection_is_ignored() -> None:
    """A timer retained by an old connection cannot close its replacement."""
    device = _device()
    device._ca_x00_query_sent()
    query = device._ca_x00_queries[0]
    device._ca_mode_connection_generation += 1

    with patch.object(device, "close_socket") as close:
        device._ca_x00_query_timed_out(query)

    close.assert_not_called()


def test_deferred_start_drops_request_from_replaced_connection() -> None:
    """A callback queued for an old writer cannot send on its replacement."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    pending = device._ca_mode_pending
    assert pending is not None
    del device._start_ca_mode_write
    old_writer = MagicMock()
    device._writer = MagicMock()

    device._start_ca_mode_write(pending, old_writer, MagicMock())

    assert device._ca_mode_pending is None


@pytest.mark.asyncio
async def test_deferred_send_failure_releases_request_and_disconnects() -> None:
    """An asynchronous serialization failure cannot leave a stuck guard."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    pending = device._ca_mode_pending
    assert pending is not None

    with (
        patch.object(
            device,
            "_request_ca_mode_template",
            side_effect=ValueError("bad"),
        ),
        patch.object(device, "close_socket") as close,
    ):
        await device._deferred_ca_mode_write(pending, MagicMock())

    assert device._ca_mode_pending is None
    close.assert_called_once_with()


def test_template_response_send_failure_releases_request_and_disconnects() -> None:
    """A SET failure after the template response cannot leave a stuck guard."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    pending = device._ca_mode_pending
    assert pending is not None
    pending.sent_order = None
    pending.sent_at = None
    pending.template_query_order = 1
    pending.connection_generation = device._ca_mode_connection_generation
    pending.writer = device._writer
    generation = device._ca_mode_connection_generation
    status = device._ca_mode_status
    assert status is not None

    with patch.object(device, "build_send", side_effect=OSError("offline")):
        accepted = device._remember_ca_mode_status(
            MessageCAResponse(_status(0x00)),
            event_order=2,
            received_at=status.received_at,
            connection_generation=generation,
        )

    assert accepted is False
    assert device._ca_mode_pending is None
    assert device._ca_mode_status is None
    assert device._ca_mode_connection_generation == generation + 1
    assert device._writer is None


def test_send_rechecks_request_connection_status_and_latest_value() -> None:
    """Every deferred write precondition is revalidated on the stream loop."""
    stale_request_device = _device()
    stale_request_device.process_message(_status(0x00))
    with patch.object(
        stale_request_device,
        "build_send",
        side_effect=_complete_send,
    ):
        stale_request_device.set_attribute(DeviceAttributes.storage_mode.value, True)
    stale_request = stale_request_device._ca_mode_pending
    assert stale_request is not None
    stale_request_device._ca_mode_pending = None
    stale_request_device._send_ca_mode_write(stale_request, None)

    replaced_device = _device()
    replaced_device.process_message(_status(0x00))
    with patch.object(replaced_device, "build_send", side_effect=_complete_send):
        replaced_device.set_attribute(DeviceAttributes.storage_mode.value, True)
    replaced_request = replaced_device._ca_mode_pending
    assert replaced_request is not None
    replaced_device._send_ca_mode_write(replaced_request, MagicMock())
    assert replaced_device._ca_mode_pending is None

    stale_status_device = _device()
    stale_status_device.process_message(_status(0x00))
    with patch.object(stale_status_device, "build_send", side_effect=_complete_send):
        stale_status_device.set_attribute(DeviceAttributes.storage_mode.value, True)
    stale_status_request = stale_status_device._ca_mode_pending
    assert stale_status_request is not None
    stale_status_device._ca_mode_status = None
    with patch.object(stale_status_device, "queue_refresh") as refresh:
        stale_status_device._send_ca_mode_write(stale_status_request, None)
    refresh.assert_called_once_with()
    assert stale_status_device._ca_mode_pending is None

    current_device = _device()
    current_device.process_message(_status(0x00))
    with patch.object(current_device, "build_send", side_effect=_complete_send):
        current_device.set_attribute(DeviceAttributes.storage_mode.value, True)
    current_request = current_device._ca_mode_pending
    current_status = current_device._ca_mode_status
    assert current_request is not None
    assert current_status is not None
    current_device._ca_mode_status = current_status.__class__(
        body=bytes([0x00, 0x01, *current_status.body[2:]]),
        received_at=current_status.received_at,
        event_order=current_status.event_order,
    )
    current_device._send_ca_mode_write(current_request, None)
    assert current_device._ca_mode_pending is None


def test_old_connection_status_is_not_cached() -> None:
    """Connection generation rejects delayed reports before parsing state."""
    device = _device()
    device._remember_ca_mode_status(
        MessageCAResponse(_status(0x01)),
        event_order=1,
        received_at=1.0,
        connection_generation=device._ca_mode_connection_generation - 1,
    )
    assert device._ca_mode_status is None


def test_confirmation_query_failure_clears_request_and_disconnects() -> None:
    """A failed post-SET query cannot leave the mode reservation stuck."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    pending = device._ca_mode_pending
    assert pending is not None
    writer = device._writer
    assert writer is not None

    with (
        patch.object(device, "build_send", side_effect=OSError("offline")),
        patch.object(device, "close_socket") as close,
    ):
        device._request_ca_mode_confirmation(pending, writer)

    assert device._ca_mode_pending is None
    close.assert_called_once_with()
    device._ca_mode_confirmation_query_sent(pending)
    device._release_ca_mode_write(pending)

    replacement_device = _device()
    replacement_device.process_message(_status(0x00))
    with patch.object(replacement_device, "build_send", side_effect=_complete_send):
        replacement_device.set_attribute(DeviceAttributes.storage_mode.value, True)
    old_pending = replacement_device._ca_mode_pending
    assert old_pending is not None
    replacement_writer = replacement_device._writer
    assert replacement_writer is not None
    replacement = MagicMock()

    def replace_then_fail(*_args: object, **_kwargs: object) -> None:
        replacement_device._ca_mode_pending = replacement
        raise OSError("offline")

    with (
        patch.object(replacement_device, "build_send", side_effect=replace_then_fail),
        patch.object(replacement_device, "close_socket"),
    ):
        replacement_device._request_ca_mode_confirmation(
            old_pending,
            replacement_writer,
        )
    assert replacement_device._ca_mode_pending is replacement


def test_confirmation_query_is_not_duplicated_or_sent_for_stale_request() -> None:
    """Only the current unconfirmed request may schedule one follow-up query."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    pending = device._ca_mode_pending
    assert pending is not None
    writer = device._writer
    assert writer is not None

    pending.confirmation_order = 1
    with patch.object(device, "build_send") as send:
        device._request_ca_mode_confirmation(pending, writer)
        device._request_ca_mode_template(pending, MagicMock())
        pending.confirmation_order = None
        device._ca_mode_pending = None
        device._request_ca_mode_confirmation(pending, writer)
        device._ca_mode_template_query_sent(pending)
    send.assert_not_called()


@pytest.mark.asyncio
async def test_checked_probe_marks_receipt_before_dispatch() -> None:
    """The checked-probe read records receipt before parsing its frame."""
    device = _device()
    reader = AsyncMock()
    reader.read.return_value = b"frame"
    device._reader = reader
    events: list[str] = []

    def parse_message(_msg: bytes) -> MessageResult:
        events.append("parsed")
        return MessageResult.SUCCESS

    with (
        patch.object(
            device,
            "_message_received",
            side_effect=lambda: events.append("received"),
        ),
        patch.object(
            device,
            "parse_message",
            side_effect=parse_message,
        ),
    ):
        await device._await_query_reply()

    assert events == ["received", "parsed"]


@pytest.mark.asyncio
async def test_supervisor_marks_receipt_before_dispatch() -> None:
    """The normal service read records receipt before parsing its frame."""
    device = _device()
    reader = AsyncMock()
    reader.read.side_effect = [b"frame", b""]
    device._reader = reader
    device._is_run = True
    events: list[str] = []

    def parse_message(_msg: bytes) -> MessageResult:
        events.append("parsed")
        device._is_run = False
        return MessageResult.SUCCESS

    with (
        patch.object(device, "_connect_loop", new_callable=AsyncMock),
        patch.object(device, "_check_refresh", new_callable=AsyncMock),
        patch.object(device, "_check_heartbeat"),
        patch.object(
            device,
            "_message_received",
            side_effect=lambda: events.append("received"),
        ),
        patch.object(device, "parse_message", side_effect=parse_message),
    ):
        await device._supervise()

    assert events == ["received", "parsed"]


def test_pre_set_status_with_delayed_dispatch_does_not_clear_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A frame received before SET cannot confirm it after delayed dispatch."""
    device = _device()
    clock = [90.0]
    monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: clock[0])
    device.process_message(_status(0x00))
    clock[0] = 100.0
    device._message_received()
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        clock[0] = 101.0
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        clock[0] = 102.0
        device.process_message(_status(0x01))
        device._message_dispatch_complete()
        with pytest.raises(CAModeWritePendingError):
            device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 1

        device.process_message(_status(0x01))
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 2


def test_pre_set_receipt_with_later_order_does_not_clear_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-write receipt cannot release the guard due to later dispatch order."""
    device = _device()
    clock = [100.0]
    monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: clock[0])
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)

    pending = device._ca_mode_pending
    assert pending is not None
    assert pending.sent_order is not None
    assert pending.sent_at == 100.0

    device._remember_ca_mode_status(
        MessageCAResponse(_status(0x01)),
        event_order=pending.sent_order + 1,
        received_at=99.0,
    )
    assert device._ca_mode_pending is pending

    device._remember_ca_mode_status(
        MessageCAResponse(_status(0x01)),
        event_order=pending.sent_order + 2,
        received_at=100.0,
    )
    assert device._ca_mode_pending is None


def test_confirming_status_clears_pending_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Receipt order confirms a write even when monotonic clock ticks are equal."""
    device = _device()
    monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: 100.0)
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        device.process_message(_status(0x01))
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 2


def test_status_freshness_uses_receive_time_when_dispatch_is_delayed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A delayed dispatch cannot make an old received status fresh again."""
    device = _device()
    clock = [100.0]
    monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: clock[0])

    device._message_received()
    clock[0] += 121.0
    device.process_message(_status(0x00))

    with (
        patch.object(device, "build_send", side_effect=_complete_send) as send,
        pytest.raises(CAModeStatusUnavailableError, match="fresh device status"),
    ):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    send.assert_not_called()


def test_disconnect_during_status_decode_cannot_cache_or_publish() -> None:
    """A report invalidated before the cache lock cannot repopulate old state."""
    device = _device()
    attributes = dict(device.attributes)
    generation = device._ca_mode_connection_generation

    class DisconnectingBody:
        """Invalidate the connection while the response body is copied."""

        def __len__(self) -> int:
            return DEFAULT_CA_MODE_BODY_LENGTH

        def __bytes__(self) -> bytes:
            device.close_socket()
            return bytes(DEFAULT_CA_MODE_BODY_LENGTH)

    message = MagicMock(
        message_type=MessageType.query,
        body_type=ListTypes.X00,
        body=DisconnectingBody(),
    )

    with patch("midealan.devices.ca.MessageCAResponse", return_value=message):
        status = device.process_message(b"")

    assert status == {}
    assert device.attributes == attributes
    assert device._ca_mode_status is None
    assert device._ca_mode_connection_generation == generation + 1


def test_disconnect_after_status_cache_cannot_publish_attributes() -> None:
    """A disconnect between cache and public update rejects the old report."""
    device = _device()
    attributes = dict(device.attributes)
    generation = device._ca_mode_connection_generation
    remember = device._remember_ca_mode_status

    def remember_then_disconnect(
        message: MessageCAResponse,
        event_order: int,
        received_at: float,
        connection_generation: int | None = None,
    ) -> bool:
        accepted = remember(
            message,
            event_order,
            received_at,
            connection_generation,
        )
        device.close_socket()
        return accepted

    with patch.object(
        device,
        "_remember_ca_mode_status",
        side_effect=remember_then_disconnect,
    ):
        status = device.process_message(_status(0x01))

    assert status == {}
    assert device.attributes == attributes
    assert device._ca_mode_status is None
    assert device._ca_mode_connection_generation == generation + 1


def test_older_status_cannot_replace_newer_cached_status() -> None:
    """Out-of-order status processing preserves the newest cached body."""
    device = _device()
    newer = MessageCAResponse(_status(0x02))
    older = MessageCAResponse(_status(0x01))

    with patch("midealan.devices.ca.time.monotonic", return_value=200.0):
        device._remember_ca_mode_status(newer, event_order=2, received_at=200.0)
        device._remember_ca_mode_status(older, event_order=1, received_at=100.0)

        with patch.object(device, "build_send", side_effect=_complete_send) as send:
            device.set_attribute(DeviceAttributes.holiday_mode.value, True)
    assert send.call_args.args[0].body[1] == 0x12


def test_pending_write_is_reported_before_confirmation_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A recent unresolved write rejects a second overlapping control."""
    device = _device()
    clock = [100.0]
    monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: clock[0])
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        clock[0] += 20.0
        with pytest.raises(CAModeWritePendingError, match="waiting for device"):
            device.set_attribute(DeviceAttributes.freezing_mode.value, True)


def test_pending_write_recovers_after_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreported write cannot block later writes indefinitely."""
    device = _device()
    clock = [100.0]
    monkeypatch.setattr("midealan.devices.ca.time.monotonic", lambda: clock[0])
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        clock[0] += 31.0
        with pytest.raises(CAModeStatusUnavailableError, match="timed out"):
            device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 1

        device.process_message(_status(0x00))
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 2


def test_disconnect_clears_pending_write_and_cached_status() -> None:
    """Reconnect requires a new status and does not retain a pending write."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
        device.close_socket()
        with pytest.raises(CAModeStatusUnavailableError, match="fresh device status"):
            device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 1

        writer = MagicMock()
        loop = MagicMock()
        loop.call_soon_threadsafe.side_effect = lambda callback, *args: callback(*args)
        device._writer = writer
        device._stream_loop = loop
        device.process_message(_status(0x00))
        device.set_attribute(DeviceAttributes.freezing_mode.value, True)
        assert send.call_count == 2


def test_disconnect_cleanup_runs_when_update_callback_raises() -> None:
    """Subscriber failures propagate after CA write state is invalidated."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send", side_effect=_complete_send):
        device.set_attribute(DeviceAttributes.storage_mode.value, True)
    generation = device._ca_mode_connection_generation
    device._is_run = True
    device._available = True
    device.register_update(MagicMock(side_effect=RuntimeError("subscriber")))

    with pytest.raises(RuntimeError, match="subscriber"):
        device.close_socket()

    assert device._ca_mode_pending is None
    assert device._ca_mode_status is None
    assert device._ca_mode_connection_generation == generation + 1


def test_failed_send_does_not_publish_state_or_leave_pending() -> None:
    """A failed transport does not update state or consume the status."""
    device = _device()
    device.process_message(_status(0x00))
    with (
        patch.object(device, "build_send", side_effect=OSError("offline")),
        pytest.raises(OSError, match="offline"),
    ):
        device.set_attribute(DeviceAttributes.holiday_mode.value, True)
    assert device.attributes[DeviceAttributes.holiday_mode] is False
    with patch.object(device, "build_send", side_effect=_complete_send) as send:
        device.set_attribute(DeviceAttributes.holiday_mode.value, True)
        send.assert_called_once()


def test_failed_send_preserves_a_replaced_pending_write() -> None:
    """An older send failure cannot clear pending state installed concurrently."""
    device = _device()
    device.process_message(_status(0x00))
    replacement = MagicMock()

    def replace_pending_then_fail(*_args: object, **_kwargs: object) -> None:
        device._ca_mode_pending = replacement
        raise OSError("offline")

    with (
        patch.object(device, "build_send", side_effect=replace_pending_then_fail),
        pytest.raises(OSError, match="offline"),
    ):
        device.set_attribute(DeviceAttributes.holiday_mode.value, True)
    assert device._ca_mode_pending is replacement


def test_stale_send_callback_cannot_restore_cleared_pending_write() -> None:
    """A delayed acknowledgement from an old connection is ignored."""
    device = _device()
    device.process_message(_status(0x00))
    with patch.object(device, "build_send") as send:
        device.set_attribute(DeviceAttributes.storage_mode.value, True)

    on_sent = send.call_args.kwargs["on_sent"]
    device.close_socket()
    on_sent()
    assert device._ca_mode_pending is None


def test_framing_has_body_only_and_valid_checksum() -> None:
    """The custom request is framed once by the existing Midea path."""
    body = bytes(range(DEFAULT_CA_MODE_BODY_LENGTH))
    command = MessageQuestCustom(
        DeviceType.CA,
        ProtocolVersion.V3,
        MessageType.set,
        bytearray(body),
    )
    serialized = bytes(command.serialize())
    assert serialized[10 : 10 + DEFAULT_CA_MODE_BODY_LENGTH] == body
    assert len(serialized) == 10 + DEFAULT_CA_MODE_BODY_LENGTH + 1
    assert serialized[-1] == MessageBase.checksum(serialized[1:-1])
    assert serialized[10] == 0


def test_toshiba_path_does_not_cache_or_write() -> None:
    """Toshiba CA remains on its existing read-only path."""
    device = _device()
    device._manufacturer_code = "0008"
    device._toshiba_protocol = True
    with pytest.raises(ValueError, match="hardware verification"):
        device.set_attribute(DeviceAttributes.holiday_mode.value, True)


def test_toshiba_general_frame_is_not_cached_as_midea_set_template() -> None:
    """Never reuse a Toshiba frame even when it resembles a Midea X00 status."""
    device = _device(manufacturer_code="0008")
    device._toshiba_protocol = True
    message = MessageCAResponse(_status())

    device._remember_ca_mode_status(message, event_order=1, received_at=1.0)

    assert device._ca_mode_status is None
