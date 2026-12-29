"""Test asynchronous Midea CA refrigerator mode control."""

import asyncio
from collections.abc import Callable
from unittest.mock import Mock, patch

import pytest

from midealan.const import ProtocolVersion
from midealan.devices.ca import (
    CAModeStatusUnavailableError,
    DeviceAttributes,
    MideaCADevice,
)
from midealan.devices.ca.message import (
    MessageCAResponse,
    MessageQuery,
    build_ca_mode_body,
)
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


def test_mode_body_rejects_short_template_and_pads_short_target() -> None:
    """Reject incomplete status and zero-fill an explicitly longer Lua body."""
    with pytest.raises(ValueError, match="at least"):
        build_ca_mode_body(bytes(30), 0x01, True)
    result = build_ca_mode_body(bytes(31), 0x01, True, target_length=40)
    assert len(result) == 40
    assert result[1] == 0x01
    assert result[31:] == bytes(9)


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


def test_build_query_uses_standard_query_unless_toshiba() -> None:
    """Standard CA devices query X00, while Toshiba delegates its query."""
    device = _device()
    device._toshiba_protocol = False
    assert isinstance(device.build_query()[0], MessageQuery)

    device._toshiba_protocol = True
    with patch.object(device, "build_toshiba_query", return_value=[]) as query:
        assert device.build_query() == []
    query.assert_called_once_with()


def test_build_send_tracks_periodic_query_only_with_running_loop() -> None:
    """Periodic X00 queries register on write; other sends keep normal behavior."""
    device = _device()
    loop = Mock()
    loop.is_running.return_value = True
    future = Mock()
    loop.create_future.return_value = future
    device._stream_loop = loop
    with patch("midealan.device.MideaDevice.build_send") as send:
        query = MessageQuery(device._message_protocol_version)
        device.build_send(query, query=True)
        kwargs = send.call_args.kwargs
        assert kwargs["on_sent"] is not None
        kwargs["on_sent"]()
        assert list(device._ca_x00_queries) == [future]
        device.build_send(query, query=False)
        device.build_send(query, query=True, on_sent=lambda: None)
        device.build_send(Mock(), query=True)
    assert send.call_count == 4


def test_build_send_skips_periodic_registration_without_running_loop() -> None:
    """A query sent before the stream loop runs keeps the base send path."""
    device = _device()
    loop = Mock()
    loop.is_running.return_value = False
    device._stream_loop = loop
    query = MessageQuery(device._message_protocol_version)
    with patch("midealan.device.MideaDevice.build_send") as send:
        device.build_send(query, query=True)
    send.assert_called_once_with(
        query,
        query=True,
        on_sent=None,
    )


def test_close_socket_clears_waiters_without_loop() -> None:
    """A close without an active stream loop clears pending futures directly."""
    device = _device()
    loop = asyncio.new_event_loop()
    future = loop.create_future()
    completed = loop.create_future()
    completed.set_result(b"already received")
    device._ca_x00_queries.extend((future, completed))
    try:
        device.close_socket()
    finally:
        loop.close()
    assert future.cancelled()
    assert completed.result() == b"already received"
    assert not device._ca_x00_queries


def test_scheduled_send_failure_runs_ca_close_cleanup() -> None:
    """Conditional transport teardown still cancels CA reply waiters."""
    device = _device()
    loop = asyncio.new_event_loop()
    future = loop.create_future()
    writer = Mock()
    writer.write.side_effect = RuntimeError("transport closed")
    device._writer = writer
    device._ca_x00_queries.append(future)
    try:
        device._run_scheduled_send(writer, lambda: b"frame")
    finally:
        loop.close()
    assert future.cancelled()
    assert not device._ca_x00_queries
    writer.close.assert_called_once_with()


@pytest.mark.asyncio
async def test_conditional_close_clears_waiters_when_update_raises() -> None:
    """An availability callback failure cannot strand a detached CA waiter."""
    device = _device()
    writer = Mock()
    device._writer = writer
    device._stream_loop = asyncio.get_running_loop()
    device._is_run = True
    device._available = True
    future = device._stream_loop.create_future()
    device._ca_x00_queries.append(future)
    device.register_update(Mock(side_effect=RuntimeError("update failed")))

    with pytest.raises(RuntimeError, match="update failed"):
        device._close_socket(expected_writer=writer)

    writer.close.assert_called_once_with()
    assert future.cancelled()
    assert not device._ca_x00_queries
    assert device._writer is None


def test_conditional_close_ignores_stale_writer_and_waiters() -> None:
    """A stale failure cannot close a replacement or cancel its waiter."""
    device = _device()
    loop = asyncio.new_event_loop()
    future = loop.create_future()
    stale_writer = Mock()
    replacement = Mock()
    device._writer = replacement
    device._ca_x00_queries.append(future)
    try:
        assert device._close_socket(expected_writer=stale_writer) is False
        assert not future.cancelled()
    finally:
        future.cancel()
        loop.close()
    assert device._writer is replacement
    stale_writer.close.assert_not_called()
    replacement.close.assert_not_called()


@pytest.mark.asyncio
async def test_close_socket_clears_waiters_on_current_loop() -> None:
    """A close on the owning loop cancels waiters synchronously."""
    device = _device()
    future = asyncio.get_running_loop().create_future()
    device._stream_loop = asyncio.get_running_loop()
    device._ca_x00_queries.append(future)
    device.close_socket()
    assert future.cancelled()
    assert not device._ca_x00_queries


def test_close_socket_schedules_waiter_cleanup_off_loop() -> None:
    """A close from a worker schedules cleanup on the recorded device loop."""
    device = _device()
    future_loop = asyncio.new_event_loop()
    future = future_loop.create_future()
    loop = Mock()
    loop.is_running.return_value = True
    loop.call_soon_threadsafe.side_effect = lambda callback: callback()
    device._stream_loop = loop
    device._ca_x00_queries.append(future)
    try:
        device.close_socket()
    finally:
        future_loop.close()
    loop.call_soon_threadsafe.assert_called_once_with(device._clear_ca_mode_queries)
    assert future.cancelled()


def test_process_toshiba_frame_handles_missing_and_decoded_status() -> None:
    """The Toshiba decoder may reject a frame or publish decoded attributes."""
    device = _device()
    with patch("midealan.devices.ca.decode_toshiba_ca_status", return_value=None):
        assert device.process_toshiba_frame(Mock()) is None

    status = {"storage_mode": True}
    with patch(
        "midealan.devices.ca.decode_toshiba_ca_status",
        return_value=status,
    ):
        assert device.process_toshiba_frame(Mock()) == status
    assert device.attributes[DeviceAttributes.storage_mode] is True


@pytest.mark.asyncio
async def test_query_body_accepts_registered_complete_reply() -> None:
    """A sent query returns its complete X00 reply and drains its FIFO entry."""
    device = _device()
    device._is_run = True
    complete = bytes([ListTypes.X00, 0, *range(2, 61)])

    def send(_: object, *, on_sent: Callable[[], None], **__: object) -> None:
        on_sent()
        device._resolve_ca_mode_query(MessageCAResponse(_status()))

    with patch.object(device, "build_send", side_effect=send):
        assert await device._query_mode_body() == complete
    assert not device._ca_x00_queries


@pytest.mark.asyncio
async def test_query_body_awaits_checked_reply_when_device_is_not_running() -> None:
    """The startup/check path waits for its parsed query reply before reading it."""
    device = _device()
    body = bytes([ListTypes.X00, 0, *range(2, 61)])

    async def await_reply() -> None:
        device._resolve_ca_mode_query(MessageCAResponse(_status()))

    with (
        patch.object(
            device,
            "build_send",
            side_effect=lambda *_args, **kwargs: kwargs["on_sent"](),
        ),
        patch.object(device, "_await_query_reply", side_effect=await_reply),
    ):
        assert await device._query_mode_body() == body
    assert not device._ca_x00_queries


@pytest.mark.asyncio
async def test_query_body_rejects_short_reply() -> None:
    """A syntactically received but incomplete X00 body cannot be a template."""
    device = _device()
    device._is_run = True

    def send(_: object, *, on_sent: Callable[[], None], **__: object) -> None:
        on_sent()
        device._ca_x00_queries[0].set_result(bytes([ListTypes.X00]))

    with (
        patch.object(device, "build_send", side_effect=send),
        pytest.raises(CAModeStatusUnavailableError, match="incomplete"),
    ):
        await device._query_mode_body()


@pytest.mark.asyncio
@pytest.mark.parametrize("handler_pops_waiter", [False, True])
async def test_query_drain_handles_resolved_periodic_reply(
    handler_pops_waiter: bool,
) -> None:
    """Draining an already-resolved waiter tolerates the handler popping it."""
    device = _device()
    device._is_run = True
    future = asyncio.get_running_loop().create_future()
    device._ca_x00_queries.append(future)

    def resolve_periodic_query() -> None:
        if handler_pops_waiter:
            device._resolve_ca_mode_query(MessageCAResponse(_status()))
        else:
            future.set_result(bytes([ListTypes.X00, 0, *range(2, 61)]))

    asyncio.get_running_loop().call_soon(resolve_periodic_query)

    def send(_: object, *, on_sent: Callable[[], None], **__: object) -> None:
        on_sent()
        device._resolve_ca_mode_query(MessageCAResponse(_status()))

    with patch.object(device, "build_send", side_effect=send):
        await device._query_mode_body()


def test_resolved_fifo_entry_is_consumed_without_setting_future_again() -> None:
    """A duplicate-completed waiter is popped without setting its result twice."""
    device = _device()
    loop = asyncio.new_event_loop()
    future = loop.create_future()
    future.set_result(b"old")
    device._ca_x00_queries.append(future)
    try:
        device._resolve_ca_mode_query(MessageCAResponse(_status(0x01)))
    finally:
        loop.close()
    assert future.result() == b"old"
    assert not device._ca_x00_queries


@pytest.mark.asyncio
async def test_set_attribute_ignores_unknown_and_schedules_on_device_loop() -> None:
    """The sync facade ignores unknown names and schedules on its active loop."""
    device = _device()
    device.set_attribute("unknown", True)
    device._stream_loop = asyncio.get_running_loop()
    called = asyncio.Event()

    async def set_mode(attr: str, value: bool | float | str) -> None:
        assert attr == "storage_mode"
        assert value is True
        called.set()

    with patch.object(device, "async_set_attribute", side_effect=set_mode):
        device.set_attribute("storage_mode", True)
        await asyncio.wait_for(called.wait(), 1)


def test_set_attribute_returns_when_no_loop_is_available() -> None:
    """The sync facade safely ignores writes before a device loop starts."""
    device = _device()
    device.set_attribute("storage_mode", True)


@pytest.mark.asyncio
async def test_set_attribute_uses_threadsafe_submission_for_other_loop() -> None:
    """The sync facade marshals calls when invoked outside its device loop."""
    device = _device()
    other_loop = Mock()
    other_loop.is_running.return_value = True
    device._stream_loop = other_loop
    submitted = Mock()
    with patch(
        "midealan.devices.ca.asyncio.run_coroutine_threadsafe",
        side_effect=lambda coroutine, loop: (
            coroutine.close(),
            submitted(coroutine, loop),
        )[1],
    ):
        device.set_attribute("storage_mode", True)
    submitted.assert_called_once()


@pytest.mark.parametrize("attribute", ["storage_mode", "freezing_mode", "holiday_mode"])
@pytest.mark.asyncio
async def test_async_set_requires_bool(attribute: str) -> None:
    """Mode switches reject non-boolean values before sending."""
    with pytest.raises(ValueWrongType, match="Expected bool"):
        await _device().async_set_attribute(attribute, 1)


@pytest.mark.asyncio
async def test_async_set_ignores_unrecognized_attributes() -> None:
    """Unmapped CA attributes do not issue a status query or command."""
    device = _device()
    with patch.object(device, "_query_mode_body") as query:
        await device.async_set_attribute("unknown", True)
    query.assert_not_awaited()


@pytest.mark.asyncio
async def test_async_set_rejects_toshiba_mode_write() -> None:
    """Mode writes remain disabled for unverified Toshiba framing."""
    device = _device()
    device._toshiba_protocol = True
    with pytest.raises(ValueError, match="hardware verification"):
        await device.async_set_attribute("storage_mode", True)


def test_sync_set_rejects_toshiba_mode_write() -> None:
    """The sync compatibility facade rejects Toshiba mode writes as well."""
    device = _device()
    device._toshiba_protocol = True
    with pytest.raises(ValueError, match="hardware verification"):
        device.set_attribute("storage_mode", True)
