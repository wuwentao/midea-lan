"""Test asynchronous Midea CA refrigerator mode control."""

import asyncio
from unittest.mock import patch

import pytest

from midealan.const import ProtocolVersion
from midealan.devices.ca import (
    CAModeStatusUnavailableError,
    DeviceAttributes,
    MideaCADevice,
)
from midealan.devices.ca.message import build_ca_mode_body
from midealan.exceptions import SocketException, ValueWrongType
from midealan.message import ListTypes, MessageQuestCustom, MessageType

MODE_LENGTHS = (31, 40, 61, 120, 138)
MODES = (
    (DeviceAttributes.storage_mode, 0x01, 0x28, 0x27),
    (DeviceAttributes.freezing_mode, 0x02, 0x28, 0x26),
    (DeviceAttributes.holiday_mode, 0x10, 0x28, 0x18),
)


def _device(model: str = "310Z999Z", protocol_code: int | None = None) -> MideaCADevice:
    """Build a standard Midea CA refrigerator fixture."""
    return MideaCADevice(
        name="CA refrigerator",
        device_id=1,
        ip_address="192.0.2.1",
        port=6444,
        token="AA",
        key="BB",
        device_protocol=ProtocolVersion.V3,
        model=model,
        subtype=56,
        customize="",
        manufacturer_code="1234",
        protocol_code=protocol_code,
    )


def _status(
    mode: int = 0,
    *,
    message_type: MessageType = MessageType.query,
    body_type: ListTypes = ListTypes.X00,
    body_length: int = 61,
) -> bytes:
    """Build a CA status response with a variable-length body."""
    body = bytearray(body_length)
    body[0] = body_type
    body[1] = mode
    body[2:] = bytes(range(2, body_length))
    header = bytearray(
        [0xAA, 0, 0, 0, 0, 0, 0, 0, ProtocolVersion.V3, message_type],
    )
    return bytes(header + body + bytearray([0]))


@pytest.mark.parametrize(("attribute", "mask", "disabled_sum", "enabled_sum"), MODES)
@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.asyncio
async def test_async_set_attribute_sends_exact_mode_frame(
    attribute: DeviceAttributes,
    mask: int,
    disabled_sum: int,
    enabled_sum: int,
    enabled: bool,
) -> None:
    """A confirmed write changes only its mode bit and preserves the Lua body."""
    device = _device()
    original_mode = 0xA0 if enabled else 0xA0 | mask
    confirmed_mode = original_mode | mask if enabled else original_mode & ~mask
    captures: list[MessageQuestCustom] = []
    bodies = [bytes([ListTypes.X00, original_mode, *range(2, 61)])]

    async def query_body() -> bytes:
        return bodies.pop(0)

    with (
        patch.object(device, "_query_mode_body", side_effect=query_body),
        patch.object(
            device,
            "build_send",
            side_effect=lambda cmd, **_: captures.append(cmd),
        ),
    ):
        await device.async_set_attribute(attribute.value, enabled)

    expected = bytearray.fromhex("aa47ca00000000000002")
    expected.extend([ListTypes.X00, confirmed_mode, *range(2, 61)])
    expected.append(enabled_sum if enabled else disabled_sum)
    assert len(captures) == 1
    assert bytes(captures[0].serialize()) == bytes(expected)


@pytest.mark.parametrize("body_length", MODE_LENGTHS)
def test_mode_body_supports_all_lua_lengths(body_length: int) -> None:
    """Control bodies retain each fixed or reported Lua SET length."""
    body = bytes(body_length)
    result = build_ca_mode_body(body, 0x02, True)
    assert len(result) == body_length
    assert result[0] == ListTypes.X00
    assert result[1] == 0x02
    assert result[2:] == body[2:]


@pytest.mark.parametrize(
    ("protocol_code", "expected_length"),
    [(5, 31), (16, 40), (21, 61)],
)
@pytest.mark.asyncio
async def test_async_set_uses_protocol_specific_lua_length(
    protocol_code: int,
    expected_length: int,
) -> None:
    """Known Lua versions use their defined SET length."""
    device = _device(protocol_code=protocol_code)
    body = bytes([ListTypes.X00, 0x00, *([0xAA] * 59)])
    captures: list[MessageQuestCustom] = []
    with (
        patch.object(device, "_query_mode_body", AsyncMockBodies(body)),
        patch.object(
            device,
            "build_send",
            side_effect=lambda cmd, **_: captures.append(cmd),
        ),
    ):
        await device.async_set_attribute("storage_mode", True)
    assert len(captures[0]._cmd_body) == expected_length


class AsyncMockBodies:
    """Return a setup body and count template queries."""

    def __init__(self, body: bytes) -> None:
        """Initialize the body sequence."""
        self.body = body
        self.calls = 0

    async def __call__(self) -> bytes:
        """Return the complete template body."""
        self.calls += 1
        return self.body


@pytest.mark.asyncio
async def test_async_set_returns_after_sending_without_confirmation() -> None:
    """A mode write relies on normal status updates instead of extra queries."""
    device = _device()
    body = bytes([ListTypes.X00, 0x00, *([0xAA] * 59)])
    captures: list[MessageQuestCustom] = []
    with (
        patch.object(device, "_query_mode_body", return_value=body) as query,
        patch.object(
            device,
            "build_send",
            side_effect=lambda command, **_: captures.append(command),
        ),
    ):
        await device.async_set_attribute("storage_mode", True)
    assert len(captures) == 1
    assert captures[0].message_type == MessageType.set
    query.assert_awaited_once_with()
    assert device.attributes[DeviceAttributes.storage_mode] is None


@pytest.mark.parametrize(
    "error",
    [CAModeStatusUnavailableError("status unavailable"), SocketException()],
)
@pytest.mark.asyncio
async def test_async_set_ignores_unavailable_template(
    error: CAModeStatusUnavailableError | SocketException,
) -> None:
    """A missing template leaves the request unsent without failing the caller."""
    device = _device()
    with (
        patch.object(device, "_query_mode_body", side_effect=error),
        patch.object(device, "build_send") as send,
    ):
        await device.async_set_attribute("storage_mode", True)
    send.assert_not_called()


@pytest.mark.asyncio
async def test_async_set_ignores_disconnect_before_write() -> None:
    """A connection loss after the template query does not fail the caller."""
    device = _device()
    body = bytes([ListTypes.X00, 0x00, *([0xAA] * 59)])
    with (
        patch.object(device, "_query_mode_body", return_value=body),
        patch.object(device, "build_send", side_effect=SocketException),
    ):
        await device.async_set_attribute("storage_mode", True)


@pytest.mark.parametrize("existing_query", [False, True])
@pytest.mark.asyncio
async def test_query_timeout_closes_connection_and_clears_waiter(
    existing_query: bool,
) -> None:
    """A missed uncorrelated X00 reply resets the transport and its FIFO."""
    device = _device()
    future = asyncio.get_running_loop().create_future()
    device._is_run = True
    if existing_query:
        device._ca_x00_queries.append(future)
    with (
        patch.object(asyncio.get_running_loop(), "create_future", return_value=future),
        patch.object(device, "build_send", side_effect=lambda _, **kw: kw["on_sent"]()),
        patch("midealan.devices.ca.asyncio.wait_for", side_effect=TimeoutError),
        patch.object(
            device,
            "close_socket",
            side_effect=device._clear_ca_mode_queries,
        ) as close,
        pytest.raises(
            CAModeStatusUnavailableError,
            match="status query timed out",
        ),
    ):
        await device._query_mode_body()
    close.assert_called_once_with()
    assert not device._ca_x00_queries
    assert future.cancelled()


@pytest.mark.parametrize("existing_query", [False, True])
@pytest.mark.asyncio
async def test_query_cancellation_propagates_and_closes_connection(
    existing_query: bool,
) -> None:
    """Caller cancellation is preserved and clears the uncorrelated waiter."""
    device = _device()
    future = asyncio.get_running_loop().create_future()
    device._is_run = True
    if existing_query:
        device._ca_x00_queries.append(future)
    with (
        patch.object(asyncio.get_running_loop(), "create_future", return_value=future),
        patch.object(device, "build_send", side_effect=lambda _, **kw: kw["on_sent"]()),
        patch(
            "midealan.devices.ca.asyncio.wait_for",
            side_effect=asyncio.CancelledError,
        ),
        patch.object(
            device,
            "close_socket",
            side_effect=device._clear_ca_mode_queries,
        ) as close,
        pytest.raises(asyncio.CancelledError),
    ):
        await device._query_mode_body()
    close.assert_called_once_with()
    assert not device._ca_x00_queries
    assert future.cancelled()


@pytest.mark.asyncio
async def test_async_set_serializes_concurrent_mode_commands() -> None:
    """Overlapping mode changes run as separate ordered transactions."""
    device = _device()
    waiting = asyncio.Event()
    release = asyncio.Event()
    active = 0
    maximum_active = 0

    async def query_body() -> bytes:
        nonlocal active, maximum_active
        active += 1
        maximum_active = max(active, maximum_active)
        if active == 1:
            waiting.set()
            await release.wait()
        active -= 1
        return bytes([ListTypes.X00, 0, *([0] * 59)])

    with patch.object(device, "_query_mode_body", side_effect=query_body):
        first = asyncio.create_task(device.async_set_attribute("storage_mode", False))
        await waiting.wait()
        second = asyncio.create_task(device.async_set_attribute("freezing_mode", False))
        await asyncio.sleep(0)
        release.set()
        await asyncio.gather(first, second)
    assert maximum_active == 1


@pytest.mark.asyncio
async def test_query_response_resolves_fifo_and_never_set_echo() -> None:
    """Only a query/X00 response consumes the oldest outstanding query."""
    device = _device()
    loop = asyncio.get_running_loop()
    first = loop.create_future()
    second = loop.create_future()
    device._ca_x00_queries.extend((first, second))
    device.process_message(_status(0x01, message_type=MessageType.set))
    device.process_message(
        _status(0x01, message_type=MessageType.notify1, body_type=ListTypes.X02),
    )
    assert list(device._ca_x00_queries) == [first, second]
    device.process_message(_status(0x01))
    assert first.result()[1] == 0x01
    assert list(device._ca_x00_queries) == [second]


@pytest.mark.parametrize("attribute", ["storage_mode", "freezing_mode", "holiday_mode"])
@pytest.mark.asyncio
async def test_async_set_requires_bool(attribute: str) -> None:
    """Mode switches reject non-boolean values before sending."""
    with pytest.raises(ValueWrongType, match="Expected bool"):
        await _device().async_set_attribute(attribute, 1)
