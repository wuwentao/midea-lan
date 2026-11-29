"""Midea lan CA device."""

import asyncio
import logging
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, ClassVar, Unpack

from midealan.const import DeviceType
from midealan.device import (
    QUERY_TIMEOUT,
    MessageResult,
    MideaDevice,
    MideaDeviceInitKwargs,
)
from midealan.exceptions import ValueWrongType
from midealan.message import (
    ListTypes,
    MessageQuestCustom,
    MessageRequest,
    MessageType,
    ToshibaFrame,
)

from .message import (
    CA_MODE_BODY_LENGTHS,
    CA_MODE_BYTE_OFFSET,
    CA_MODE_CONFIRMATION_DELAY_SECONDS,
    CA_MODE_MASKS,
    CA_MODE_MAX_AGE_SECONDS,
    CA_MODE_MIN_BODY_LENGTH,
    CA_MODE_PENDING_TIMEOUT_SECONDS,
    MessageCAResponse,
    MessageQuery,
    build_ca_mode_body,
    decode_toshiba_ca_status,
)

_LOGGER = logging.getLogger(__name__)

SUBTYPE_310A2111 = 56
TOSHIBA_SHIFTED_MODEL = "0000000D"
# Model-specific CA Lua files rebuild SET from their reported ``hexLength``.
CA_DYNAMIC_BODY_MODELS = frozenset(("310A1586", "310A1792", "310A2111"))
FLEX_ZONE_MODE_BY_TEMPERATURE: dict[float, str] = {
    6.0: "baby",
    2.0: "treasure",
    0.0: "zero",
}


class DeviceAttributes(StrEnum):
    """Midea CA device attributes."""

    mode = "mode"
    code_mode = "code_mode"
    storage_mode = "storage_mode"
    freezing_mode = "freezing_mode"
    smart_mode = "smart_mode"
    energy_saving_mode = "energy_saving_mode"
    holiday_mode = "holiday_mode"
    moisturize_mode = "moisturize_mode"
    preservation_mode = "preservation_mode"
    acme_freezing_mode = "acme_freezing_mode"
    flood_light = "flood_light"
    freezing_ice_machine_power = "freezing_ice_machine_power"
    energy_consumption = "energy_consumption"
    refrigerator_actual_temp = "refrigerator_actual_temp"
    freezer_actual_temp = "freezer_actual_temp"
    flex_zone_actual_temp = "flex_zone_actual_temp"
    right_flex_zone_actual_temp = "right_flex_zone_actual_temp"
    refrigerator_setting_temp = "refrigerator_setting_temp"
    freezer_setting_temp = "freezer_setting_temp"
    flex_zone_setting_temp = "flex_zone_setting_temp"
    right_flex_zone_setting_temp = "right_flex_zone_setting_temp"
    refrigerator_door_overtime = "refrigerator_door_overtime"
    freezer_door_overtime = "freezer_door_overtime"
    bar_door_overtime = "bar_door_overtime"
    flex_zone_door_overtime = "flex_zone_door_overtime"
    refrigerator_door = "refrigerator_door"
    freezer_door = "freezer_door"
    bar_door = "bar_door"
    flex_zone_door = "flex_zone_door"
    microcrystal_fresh = "microcrystal_fresh"
    electronic_smell = "electronic_smell"
    humidity = "humidity"
    variable_mode = "variable_mode"


@dataclass(frozen=True, slots=True)
class _CAModeStatus:
    """Last accepted Midea CA general status body."""

    body: bytes
    received_at: float
    event_order: int


@dataclass(slots=True)
class _PendingCAModeWrite:
    """Mode request that must be confirmed by a later real status."""

    mask: int
    enabled: bool
    requested_at: float
    sent_order: int | None = None
    sent_at: float | None = None
    connection_generation: int | None = None
    writer: asyncio.StreamWriter | None = None
    template_query_order: int | None = None
    confirmation_order: int | None = None


@dataclass(slots=True)
class _PendingCAX00Query:
    """One X00 response expected on the current ordered TCP stream."""

    connection_generation: int
    timeout: asyncio.TimerHandle | None = None


class CAModeWritePendingError(RuntimeError):
    """A CA mode write is waiting for a newer real device status."""


class CAModeStatusUnavailableError(RuntimeError):
    """A CA mode write needs a fresh complete device status first."""


class MideaCADevice(MideaDevice):
    """Midea CA device."""

    TOSHIBA_SUPPORTED = True
    TOSHIBA_RESPONSE_FRAME_TYPES = frozenset(
        (MessageType.query, MessageType.notify1),
    )

    _variable_mode: ClassVar[dict[int, str]] = {
        0x00: "none",
        0x01: "soft_freezing",
        0x02: "zero_fresh",
        0x03: "cold_drink",
        0x04: "fresh_product",
        0x05: "partial_freezing",
        0x06: "dry_zone",
        0x07: "freeze_warm",
        0x08: "partial_freezing",
    }

    _humidity: ClassVar[dict[int, str]] = {
        0x10: "high",
        0x20: "low",
    }

    def __init__(
        self,
        *,
        customize: str,  # noqa: ARG002
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea CA device."""
        super().__init__(
            device_type=DeviceType.CA,
            **kwargs,
            attributes={
                # Read-only parser values; None means no general status received.
                DeviceAttributes.mode: None,
                DeviceAttributes.code_mode: None,
                DeviceAttributes.storage_mode: None,
                DeviceAttributes.freezing_mode: None,
                DeviceAttributes.smart_mode: None,
                DeviceAttributes.energy_saving_mode: None,
                DeviceAttributes.holiday_mode: None,
                DeviceAttributes.moisturize_mode: None,
                DeviceAttributes.preservation_mode: None,
                DeviceAttributes.acme_freezing_mode: None,
                DeviceAttributes.flood_light: None,
                DeviceAttributes.freezing_ice_machine_power: None,
                DeviceAttributes.energy_consumption: None,
                DeviceAttributes.refrigerator_actual_temp: None,
                DeviceAttributes.freezer_actual_temp: None,
                DeviceAttributes.flex_zone_actual_temp: None,
                DeviceAttributes.right_flex_zone_actual_temp: None,
                DeviceAttributes.refrigerator_setting_temp: None,
                DeviceAttributes.freezer_setting_temp: None,
                DeviceAttributes.flex_zone_setting_temp: None,
                DeviceAttributes.right_flex_zone_setting_temp: None,
                DeviceAttributes.refrigerator_door_overtime: False,
                DeviceAttributes.freezer_door_overtime: False,
                DeviceAttributes.bar_door_overtime: False,
                DeviceAttributes.flex_zone_door_overtime: False,
                DeviceAttributes.refrigerator_door: False,
                DeviceAttributes.freezer_door: False,
                DeviceAttributes.bar_door: False,
                DeviceAttributes.flex_zone_door: False,
                DeviceAttributes.microcrystal_fresh: False,
                DeviceAttributes.electronic_smell: False,
                DeviceAttributes.humidity: None,
                DeviceAttributes.variable_mode: None,
            },
        )
        self._modes = [""]
        self._ca_mode_lock = threading.RLock()
        self._ca_mode_event_lock = threading.Lock()
        self._ca_mode_event_order = 0
        self._ca_mode_received_event_order: int | None = None
        self._ca_mode_received_at: float | None = None
        self._ca_mode_received_generation: int | None = None
        self._ca_mode_connection_generation = 0
        self._ca_mode_status: _CAModeStatus | None = None
        self._ca_mode_pending: _PendingCAModeWrite | None = None
        self._ca_x00_queries: deque[_PendingCAX00Query] = deque()
        self._ca_x00_idle = asyncio.Event()
        self._ca_x00_idle.set()

    def build_query(self) -> list[MessageRequest]:
        """Midea CA device build query."""
        if self.toshiba_protocol:
            return self.build_toshiba_query()
        return [MessageQuery(self._message_protocol_version)]

    def build_send(
        self,
        cmd: MessageRequest,
        query: bool = False,
        on_sent: Callable[[], None] | None = None,
    ) -> None:
        """Track CA X00 queries and pause periodic ones during a mode exchange."""
        if query and isinstance(cmd, MessageQuery) and on_sent is None:
            with self._ca_mode_lock:
                if self._ca_mode_pending is not None:
                    _LOGGER.debug(
                        "[%s] Skipping periodic CA X00 query during mode exchange",
                        self.device_id,
                    )
                    return
            on_sent = self._ca_x00_query_sent
        super().build_send(cmd, query=query, on_sent=on_sent)

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea CA device process message."""
        with self._ca_mode_lock:
            received_generation = self._ca_mode_received_generation
            current_generation = self._ca_mode_connection_generation
        if (
            received_generation is not None
            and received_generation != current_generation
        ):
            _LOGGER.debug(
                "[%s] Ignoring CA report from a closed connection",
                self.device_id,
            )
            return {}
        status = self.process_toshiba_message(msg)
        if status is not None:
            return status
        with self._ca_mode_lock:
            event_order = self._ca_mode_received_event_order
            received_at = self._ca_mode_received_at
            received_generation = self._ca_mode_received_generation
        if event_order is None:
            event_order = self._next_ca_mode_event_order()
        if received_at is None:
            received_at = time.monotonic()
        if received_generation is None:
            received_generation = current_generation
        message = MessageCAResponse(msg)
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        accepted = self._remember_ca_mode_status(
            message,
            event_order,
            received_at,
            received_generation,
        )
        if not accepted:
            return {}
        if (
            getattr(message, "message_type", None),
            getattr(message, "body_type", None),
        ) == (
            MessageType.set,
            ListTypes.X00,
        ):
            # A SET response may echo the requested payload even when the
            # appliance delays or rejects it. Publish only query/X02 truth.
            return {}
        with self._ca_mode_lock:
            if received_generation != self._ca_mode_connection_generation:
                return {}
            new_status = {}
            for attr in self._attributes:
                if hasattr(message, str(attr)):
                    value = getattr(message, str(attr))
                    # variable_mode
                    if attr == DeviceAttributes.variable_mode:
                        self._attributes[attr] = MideaCADevice._variable_mode.get(value)
                    # humidity
                    elif attr == DeviceAttributes.humidity:
                        self._attributes[attr] = MideaCADevice._humidity.get(value)
                    else:
                        self._attributes[attr] = value
                    new_status[str(attr)] = self._attributes[attr]
            if (
                self.model == "310A2111"
                and self.subtype == SUBTYPE_310A2111
                and (
                    DeviceAttributes.flex_zone_setting_temp in new_status
                    or DeviceAttributes.variable_mode in new_status
                )
            ):
                # This model reports its preset through the setting temperature,
                # not the generic variable-mode byte. Emit the derived attribute
                # as well so consumers refresh on temperature-only updates.
                temperature = self._attributes[DeviceAttributes.flex_zone_setting_temp]
                mode = (
                    FLEX_ZONE_MODE_BY_TEMPERATURE.get(temperature)
                    if isinstance(temperature, (int, float))
                    and not isinstance(temperature, bool)
                    else None
                )
                self._attributes[DeviceAttributes.variable_mode] = mode
                new_status[DeviceAttributes.variable_mode] = mode
        return new_status

    def parse_message(self, msg: bytes) -> MessageResult:
        """Parse a frame and retain its first-read marker across fragments."""
        try:
            return super().parse_message(msg)
        finally:
            if not self._buffer:
                self._message_dispatch_complete()

    def _message_received(self) -> None:
        """Record the first read contributing bytes to the buffered frame."""
        with self._ca_mode_lock:
            if self._ca_mode_received_event_order is not None:
                return
            self._ca_mode_received_event_order = self._next_ca_mode_event_order()
            self._ca_mode_received_at = time.monotonic()
            self._ca_mode_received_generation = self._ca_mode_connection_generation

    def _message_dispatch_complete(self) -> None:
        """Clear the receive marker after the decoded batch is dispatched."""
        with self._ca_mode_lock:
            self._ca_mode_received_event_order = None
            self._ca_mode_received_at = None
            self._ca_mode_received_generation = None

    def close_socket(self) -> None:
        """Clear cached mode state when the transport is disconnected."""
        try:
            super().close_socket()
        finally:
            with self._ca_mode_lock:
                # Keep the active batch marker until parse_message() finishes.
                # Its old generation makes any remaining report in that batch
                # ineligible after a callback closes this connection.
                self._ca_mode_connection_generation += 1
                self._ca_mode_status = None
                self._ca_mode_pending = None
                while self._ca_x00_queries:
                    query = self._ca_x00_queries.popleft()
                    if query.timeout is not None:
                        query.timeout.cancel()
                self._ca_x00_idle.set()

    def process_toshiba_frame(self, frame: ToshibaFrame) -> dict[str, Any] | None:
        """Decode and publish a Toshiba CA base status."""
        status = decode_toshiba_ca_status(
            frame,
            shifted=self.model == TOSHIBA_SHIFTED_MODEL,
        )
        if status is None:
            return None
        self._attributes.update(status)
        return dict(status)

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Midea CA device set attribute."""
        if self.toshiba_protocol:
            del attr, value
            self.reject_toshiba_write()
            return
        mask = CA_MODE_MASKS.get(attr)
        if mask is None:
            return
        if not isinstance(value, bool):
            raise ValueWrongType("[ca] Expected bool")

        now = time.monotonic()
        with self._ca_mode_lock:
            pending = self._ca_mode_pending
            if pending is not None:
                pending_expired = (
                    now - pending.requested_at > CA_MODE_PENDING_TIMEOUT_SECONDS
                )
                if pending_expired:
                    self._ca_mode_pending = None
                    self._ca_mode_status = None
                    self.queue_refresh()
                    raise CAModeStatusUnavailableError(
                        "[ca] mode write confirmation timed out; refreshing status",
                    )
                raise CAModeWritePendingError(
                    "[ca] mode write refused: waiting for device status",
                )
            status = self._fresh_ca_mode_status()
            if status is None:
                self.queue_refresh()
                raise CAModeStatusUnavailableError(
                    "[ca] mode write refused: waiting for fresh device status",
                )
            if bool(status.body[CA_MODE_BYTE_OFFSET] & mask) == value:
                return
            pending = _PendingCAModeWrite(
                mask=mask,
                enabled=value,
                requested_at=now,
            )
            self._ca_mode_pending = pending

        try:
            writer, loop = self._require_stream_connection(b"CA mode request")
            loop.call_soon_threadsafe(
                self._start_ca_mode_write,
                pending,
                writer,
                loop,
            )
        except Exception:
            with self._ca_mode_lock:
                if self._ca_mode_pending is pending:
                    self._ca_mode_pending = None
            raise

    def _start_ca_mode_write(
        self,
        pending: _PendingCAModeWrite,
        expected_writer: asyncio.StreamWriter,
        loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Start one deferred CA mode write on the stream event loop."""
        if self._writer is not expected_writer:
            self._release_ca_mode_write(pending)
            return
        loop.create_task(self._deferred_ca_mode_write(pending, expected_writer))

    async def _deferred_ca_mode_write(
        self,
        pending: _PendingCAModeWrite,
        expected_writer: asyncio.StreamWriter,
    ) -> None:
        """Request a fresh SET template after earlier refresh work completes."""
        try:
            # A periodic query may have been sent immediately before this
            # executor-originated request. Hold the refresh lock until every
            # earlier X00 response is fully parsed; TCP preserves this order, so
            # the next response can then belong only to our template query.
            async with self._refresh_lock:
                await asyncio.sleep(0)
                async with asyncio.timeout(QUERY_TIMEOUT):
                    while True:
                        with self._ca_mode_lock:
                            if not self._ca_x00_queries:
                                break
                        await self._ca_x00_idle.wait()
                self._request_ca_mode_template(pending, expected_writer)
        except Exception:
            self._release_ca_mode_write(pending)
            _LOGGER.debug(
                "[%s] Deferred CA mode write failed",
                self.device_id,
                exc_info=True,
            )
            self.close_socket()

    def _request_ca_mode_template(
        self,
        pending: _PendingCAModeWrite,
        expected_writer: asyncio.StreamWriter,
    ) -> None:
        """Query one fresh complete body before serializing the mode SET."""
        with self._ca_mode_lock:
            if (
                self._ca_mode_pending is not pending
                or self._writer is not expected_writer
            ):
                return
            pending.writer = expected_writer
            pending.connection_generation = self._ca_mode_connection_generation
            self.build_send(
                MessageQuery(self._message_protocol_version),
                query=True,
                on_sent=lambda: self._ca_mode_template_query_sent(pending),
            )

    def _ca_mode_template_query_sent(self, pending: _PendingCAModeWrite) -> None:
        """Record the ordering point for the pre-SET template query."""
        self._ca_x00_query_sent(pending)
        template_query_order = self._next_ca_mode_event_order()
        with self._ca_mode_lock:
            if self._ca_mode_pending is pending:
                pending.template_query_order = template_query_order

    def _send_ca_mode_write(
        self,
        pending: _PendingCAModeWrite,
        expected_writer: asyncio.StreamWriter | None,
    ) -> None:
        """Build and write one CA SET from the newest eligible template."""
        with self._ca_mode_lock:
            if self._ca_mode_pending is not pending:
                return
            if expected_writer is not None and self._writer is not expected_writer:
                self._ca_mode_pending = None
                return
            status = self._fresh_ca_mode_status()
            if status is None:
                self._ca_mode_pending = None
                self.queue_refresh()
                return
            if bool(status.body[CA_MODE_BYTE_OFFSET] & pending.mask) == pending.enabled:
                self._ca_mode_pending = None
                return
            target_length = None
            if (
                self.model not in CA_DYNAMIC_BODY_MODELS
                and self.protocol_code is not None
            ):
                target_length = CA_MODE_BODY_LENGTHS.get(self.protocol_code)
            body = build_ca_mode_body(
                status.body,
                pending.mask,
                pending.enabled,
                target_length,
            )
            command = MessageQuestCustom(
                DeviceType.CA,
                self._message_protocol_version,
                MessageType.set,
                bytearray(body),
            )
            self.build_send(
                command,
                on_sent=lambda: self._ca_mode_write_sent(
                    pending,
                    expected_writer,
                ),
            )

    def _ca_mode_write_sent(
        self,
        pending: _PendingCAModeWrite,
        expected_writer: asyncio.StreamWriter | None = None,
    ) -> None:
        """Record the mode SET only after its stream write runs on the device loop."""
        sent_at = time.monotonic()
        sent_order = self._next_ca_mode_event_order()
        with self._ca_mode_lock:
            if self._ca_mode_pending is pending:
                pending.sent_order = sent_order
                pending.sent_at = sent_at
                pending.connection_generation = self._ca_mode_connection_generation
                pending.writer = expected_writer
                loop = self._stream_loop
                if loop is not None and expected_writer is not None:
                    loop.call_later(
                        CA_MODE_CONFIRMATION_DELAY_SECONDS,
                        self._request_ca_mode_confirmation,
                        pending,
                        expected_writer,
                    )

    def _remember_ca_mode_status(
        self,
        message: MessageCAResponse,
        event_order: int,
        received_at: float,
        connection_generation: int | None = None,
    ) -> bool:
        """Store real status bodies and return whether the report may publish."""
        if self.toshiba_protocol:
            return True
        with self._ca_mode_lock:
            if connection_generation is None:
                connection_generation = self._ca_mode_connection_generation
            if connection_generation != self._ca_mode_connection_generation:
                return False
        message_type = getattr(message, "message_type", None)
        body_type = getattr(message, "body_type", None)
        if (message_type, body_type) == (MessageType.set, ListTypes.X00):
            self._acknowledge_ca_mode_write(
                event_order,
                received_at,
                bytes(getattr(message, "body", bytearray())),
                connection_generation,
            )
            return True
        if (message_type, body_type) in (
            (MessageType.query, ListTypes.X00),
            (MessageType.notify1, ListTypes.X02),
        ):
            if message_type == MessageType.query:
                self._ca_x00_query_received()
            body = getattr(message, "body", bytearray())
            if len(body) >= CA_MODE_MIN_BODY_LENGTH:
                # Vendor CA Lua revisions use different complete X00 SET lengths:
                # 31 bytes (v5), 40 (v16), 61 (v21), or the reported status length
                # (newer model-specific files). Preserve this appliance's full body.
                return self._store_ca_mode_status(
                    bytes(body),
                    event_order,
                    received_at,
                    connection_generation,
                )
        return True

    def _store_ca_mode_status(
        self,
        raw_body: bytes,
        event_order: int,
        received_at: float,
        connection_generation: int,
    ) -> bool:
        """Store one complete status and start a waiting mode write."""
        pending_to_send: _PendingCAModeWrite | None = None
        pending_writer: asyncio.StreamWriter | None = None
        with self._ca_mode_lock:
            if connection_generation != self._ca_mode_connection_generation:
                return False
            current = self._ca_mode_status
            if current is not None and event_order < current.event_order:
                return False
            self._ca_mode_status = _CAModeStatus(
                body=raw_body,
                received_at=received_at,
                event_order=event_order,
            )
            pending = self._ca_mode_pending
            if (
                pending is not None
                and pending.sent_order is None
                and pending.template_query_order is not None
                and pending.connection_generation == connection_generation
                and event_order > pending.template_query_order
            ):
                pending_to_send = pending
                pending_writer = pending.writer
            # Require both receipt time and dispatch order to follow the wire write.
            if (
                pending is not None
                and pending.sent_order is not None
                and pending.sent_at is not None
                and pending.connection_generation == connection_generation
                and received_at >= pending.sent_at
                and event_order > pending.sent_order
            ):
                confirmed = (
                    bool(raw_body[CA_MODE_BYTE_OFFSET] & pending.mask)
                    == pending.enabled
                )
                if confirmed:
                    self._ca_mode_pending = None
                elif (
                    pending.confirmation_order is not None
                    and event_order > pending.confirmation_order
                ):
                    _LOGGER.debug(
                        "[%s] CA mode write was not confirmed by device status",
                        self.device_id,
                    )
                    self._ca_mode_pending = None
        if pending_to_send is not None and pending_writer is not None:
            try:
                self._send_ca_mode_write(pending_to_send, pending_writer)
            except Exception:
                self._release_ca_mode_write(pending_to_send)
                _LOGGER.debug(
                    "[%s] CA mode SET failed after template query",
                    self.device_id,
                    exc_info=True,
                )
                self.close_socket()
                return False
        return True

    def _acknowledge_ca_mode_write(
        self,
        event_order: int,
        received_at: float,
        response_body: bytes,
        connection_generation: int,
    ) -> None:
        """Use a SET response only to request authoritative confirmation."""
        with self._ca_mode_lock:
            pending = self._ca_mode_pending
            if (
                pending is None
                or pending.sent_order is None
                or pending.sent_at is None
                or pending.connection_generation != connection_generation
                or received_at < pending.sent_at
                or event_order <= pending.sent_order
            ):
                return
            if (
                len(response_body) > CA_MODE_BYTE_OFFSET
                and bool(response_body[CA_MODE_BYTE_OFFSET] & pending.mask)
                != pending.enabled
            ):
                _LOGGER.debug(
                    "[%s] CA mode write processed but requested value was not "
                    "confirmed by SET response; querying device status",
                    self.device_id,
                )
            else:
                _LOGGER.debug(
                    "[%s] CA mode SET response received; querying device status",
                    self.device_id,
                )
            writer = pending.writer
        if writer is not None:
            self._request_ca_mode_confirmation(pending, writer)

    def _request_ca_mode_confirmation(
        self,
        pending: _PendingCAModeWrite,
        expected_writer: asyncio.StreamWriter,
    ) -> None:
        """Send one X00 query after SET so device truth releases the guard."""
        with self._ca_mode_lock:
            if (
                self._ca_mode_pending is not pending
                or self._writer is not expected_writer
                or pending.confirmation_order is not None
            ):
                return
            try:
                self.build_send(
                    MessageQuery(self._message_protocol_version),
                    query=True,
                    on_sent=lambda: self._ca_mode_confirmation_query_sent(pending),
                )
            except Exception:
                if self._ca_mode_pending is pending:
                    self._ca_mode_pending = None
                _LOGGER.debug(
                    "[%s] CA mode confirmation query failed",
                    self.device_id,
                    exc_info=True,
                )
                self.close_socket()

    def _ca_mode_confirmation_query_sent(
        self,
        pending: _PendingCAModeWrite,
    ) -> None:
        """Record the ordering point for the post-SET confirmation query."""
        self._ca_x00_query_sent(pending)
        confirmation_order = self._next_ca_mode_event_order()
        with self._ca_mode_lock:
            if self._ca_mode_pending is pending:
                pending.confirmation_order = confirmation_order

    def _ca_x00_query_sent(
        self,
        mode_pending: _PendingCAModeWrite | None = None,
    ) -> None:
        """Register one ordered X00 reply after its query reaches the stream."""
        with self._ca_mode_lock:
            query = _PendingCAX00Query(self._ca_mode_connection_generation)
            self._ca_x00_queries.append(query)
            self._ca_x00_idle.clear()
            loop = self._stream_loop
            if mode_pending is not None and loop is not None:
                query.timeout = loop.call_later(
                    QUERY_TIMEOUT,
                    self._ca_x00_query_timed_out,
                    query,
                )

    def _ca_x00_query_received(self) -> None:
        """Consume the oldest expected X00 response on the ordered stream."""
        with self._ca_mode_lock:
            if not self._ca_x00_queries:
                return
            query = self._ca_x00_queries.popleft()
            if query.timeout is not None:
                query.timeout.cancel()
            if not self._ca_x00_queries:
                self._ca_x00_idle.set()

    def _ca_x00_query_timed_out(self, query: _PendingCAX00Query) -> None:
        """Reset a stream whose mode query can no longer be correlated safely."""
        with self._ca_mode_lock:
            if (
                not any(current is query for current in self._ca_x00_queries)
                or query.connection_generation != self._ca_mode_connection_generation
            ):
                return
        _LOGGER.debug(
            "[%s] CA X00 mode query timed out; resetting connection",
            self.device_id,
        )
        self.close_socket()

    def _release_ca_mode_write(self, pending: _PendingCAModeWrite) -> None:
        """Release only the specified mode request."""
        with self._ca_mode_lock:
            if self._ca_mode_pending is pending:
                self._ca_mode_pending = None

    async def complete_pending_write(self) -> None:
        """Drive a bounded mode exchange when no supervisor owns the reader."""
        if self._is_run:
            return
        with self._ca_mode_lock:
            pending = self._ca_mode_pending
        if pending is None:
            return
        try:
            async with asyncio.timeout(CA_MODE_PENDING_TIMEOUT_SECONDS):
                while True:
                    with self._ca_mode_lock:
                        if self._ca_mode_pending is not pending:
                            break
                    await self._await_query_reply()
        except Exception as exc:
            self._release_ca_mode_write(pending)
            raise CAModeWritePendingError(
                "[ca] mode write exchange did not complete",
            ) from exc
        with self._ca_mode_lock:
            status = self._ca_mode_status
            replacement = self._ca_mode_pending
        if (
            replacement is not None
            or status is None
            or bool(status.body[CA_MODE_BYTE_OFFSET] & pending.mask) != pending.enabled
        ):
            raise CAModeWritePendingError(
                "[ca] mode write was not confirmed by device status",
            )

    def _next_ca_mode_event_order(self) -> int:
        """Return an ordering point assigned at actual receipt or completed SET."""
        with self._ca_mode_event_lock:
            self._ca_mode_event_order += 1
            return self._ca_mode_event_order

    def _fresh_ca_mode_status(self) -> _CAModeStatus | None:
        """Return a recent complete status body, if one is available."""
        status = self._ca_mode_status
        if status is None:
            return None
        if time.monotonic() - status.received_at > CA_MODE_MAX_AGE_SECONDS:
            return None
        return status


class MideaAppliance(MideaCADevice):
    """Midea CA appliance."""
