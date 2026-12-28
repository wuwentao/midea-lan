"""Midea lan CA device."""

import asyncio
import logging
from collections import deque
from collections.abc import Callable
from enum import StrEnum
from typing import Any, ClassVar, Unpack

from midealan.const import DeviceType
from midealan.device import QUERY_TIMEOUT, MideaDevice, MideaDeviceInitKwargs
from midealan.exceptions import SocketException, ValueWrongType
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
    CA_MODE_MASKS,
    CA_MODE_MIN_BODY_LENGTH,
    MessageCAResponse,
    MessageQuery,
    build_ca_mode_body,
    decode_toshiba_ca_status,
)

_LOGGER = logging.getLogger(__name__)

SUBTYPE_310A2111 = 56
SUBTYPE_310Z999Z = 56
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


class CAModeStatusUnavailableError(RuntimeError):
    """A CA mode write could not obtain a complete status template."""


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
        self._ca_mode_lock = asyncio.Lock()
        self._ca_x00_queries: deque[asyncio.Future[bytes]] = deque()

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
        """Track periodic X00 replies in stream order."""
        if query and isinstance(cmd, MessageQuery) and on_sent is None:
            loop = self._stream_loop
            if loop is not None and loop.is_running():
                future: asyncio.Future[bytes] = loop.create_future()

                def register_query() -> None:
                    self._register_mode_query(future)

                on_sent = register_query
        super().build_send(cmd, query=query, on_sent=on_sent)

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea CA device process message."""
        status = self.process_toshiba_message(msg)
        if status is not None:
            return status
        message = MessageCAResponse(msg)
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        self._resolve_ca_mode_query(message)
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
        new_status = {}
        for attr in self._attributes:
            if hasattr(message, str(attr)):
                value = getattr(message, str(attr))
                if attr == DeviceAttributes.variable_mode:
                    self._attributes[attr] = MideaCADevice._variable_mode.get(value)
                elif attr == DeviceAttributes.humidity:
                    self._attributes[attr] = MideaCADevice._humidity.get(value)
                else:
                    self._attributes[attr] = value
                new_status[str(attr)] = self._attributes[attr]
        if (
            self.model == "310Z999Z"
            and self.subtype == SUBTYPE_310Z999Z
            and message.message_type == MessageType.notify1
            and message.body_type == ListTypes.X02
        ):
            # This verified model reports refrigerator/freezer door flags in
            # notify1/X02 instead of the usual notify1/X00 door notification.
            for source, target in (
                ("refrigeration_door_power", DeviceAttributes.refrigerator_door),
                ("freezing_door_power", DeviceAttributes.freezer_door),
            ):
                if hasattr(message, source):
                    value = bool(getattr(message, source))
                    self._attributes[target] = value
                    new_status[target.value] = value
        if (
            self.model == "310A2111"
            and self.subtype == SUBTYPE_310A2111
            and (
                DeviceAttributes.flex_zone_setting_temp in new_status
                or DeviceAttributes.variable_mode in new_status
            )
        ):
            # This model reports its preset through temperature, not variable_mode.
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

    def _close_socket(
        self,
        *,
        expected_writer: asyncio.StreamWriter | None = None,
    ) -> bool:
        """Clear cached mode state when the transport is disconnected."""
        loop = self._stream_loop
        closed = False
        try:
            closed = super()._close_socket(expected_writer=expected_writer)
            return closed
        finally:
            if closed and loop is not None and loop.is_running():
                try:
                    running: asyncio.AbstractEventLoop | None = (
                        asyncio.get_running_loop()
                    )
                except RuntimeError:
                    running = None
                if running is not loop:
                    loop.call_soon_threadsafe(self._clear_ca_mode_queries)
                else:
                    self._clear_ca_mode_queries()
            elif closed:
                self._clear_ca_mode_queries()

    def _clear_ca_mode_queries(self) -> None:
        """Cancel outstanding response waiters on their owning event loop."""
        while self._ca_x00_queries:
            future = self._ca_x00_queries.popleft()
            if not future.done():
                future.cancel()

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

    async def async_set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Send a CA mode change built from the latest complete status."""
        if self.toshiba_protocol:
            self.reject_toshiba_write()
        mask = CA_MODE_MASKS.get(attr)
        if mask is None:
            return
        if not isinstance(value, bool):
            raise ValueWrongType("[ca] Expected bool")
        async with self._ca_mode_lock, self._refresh_lock:
            try:
                body = await self._query_mode_body()
            except (CAModeStatusUnavailableError, SocketException):
                _LOGGER.debug(
                    "[%s] CA mode %s=%s not sent without current device status",
                    self.device_id,
                    attr,
                    value,
                )
                return
            if bool(body[CA_MODE_BYTE_OFFSET] & mask) == value:
                return
            target_length = None
            if (
                self.model not in CA_DYNAMIC_BODY_MODELS
                and self.protocol_code is not None
            ):
                target_length = CA_MODE_BODY_LENGTHS.get(self.protocol_code)
            command = MessageQuestCustom(
                DeviceType.CA,
                self._message_protocol_version,
                MessageType.set,
                bytearray(build_ca_mode_body(body, mask, value, target_length)),
            )
            try:
                self.build_send(command)
            except SocketException:
                _LOGGER.debug(
                    "[%s] CA mode %s=%s not sent after the connection closed",
                    self.device_id,
                    attr,
                    value,
                )

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Compatibility facade; HA uses :meth:`async_set_attribute`."""
        if self.toshiba_protocol:
            self.reject_toshiba_write()
        if CA_MODE_MASKS.get(attr) is None:
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        loop = self._stream_loop or self._loop
        if loop is None or not loop.is_running():
            _LOGGER.debug(
                "[%s] CA mode write ignored without device loop",
                self.device_id,
            )
            return
        if running is loop:
            loop.create_task(self.async_set_attribute(attr, value))
            return
        future = asyncio.run_coroutine_threadsafe(
            self.async_set_attribute(attr, value),
            loop,
        )
        future.result()

    async def _query_mode_body(self) -> bytes:
        """Drain older periodic replies, then await one complete X00 reply."""
        while self._ca_x00_queries:
            future = self._ca_x00_queries[0]
            try:
                await asyncio.wait_for(asyncio.shield(future), QUERY_TIMEOUT)
            except TimeoutError as exc:
                # X00 replies have no request ID; reset the stream so a late
                # reply cannot be mistaken for a later query's status.
                self.close_socket()
                raise CAModeStatusUnavailableError(
                    "[ca] mode status query timed out",
                ) from exc
            except asyncio.CancelledError:
                self.close_socket()
                raise
            if self._ca_x00_queries and self._ca_x00_queries[0] is future:
                self._ca_x00_queries.popleft()
        loop = asyncio.get_running_loop()
        future = loop.create_future()
        self.build_send(
            MessageQuery(self._message_protocol_version),
            query=True,
            on_sent=lambda: self._register_mode_query(future),
        )
        try:
            if self._is_run:
                body = await asyncio.wait_for(
                    asyncio.shield(future),
                    QUERY_TIMEOUT,
                )
            else:
                await self._await_query_reply()
                body = await asyncio.wait_for(asyncio.shield(future), 0)
        except TimeoutError as exc:
            self.close_socket()
            raise CAModeStatusUnavailableError(
                "[ca] mode status query timed out",
            ) from exc
        except asyncio.CancelledError:
            self.close_socket()
            raise
        if len(body) < CA_MODE_MIN_BODY_LENGTH:
            raise CAModeStatusUnavailableError(
                "[ca] mode status response is incomplete",
            )
        return body

    def _register_mode_query(self, future: asyncio.Future[bytes]) -> None:
        """Register a mode query after its frame reaches the stream."""
        self._ca_x00_queries.append(future)

    def _resolve_ca_mode_query(self, message: MessageCAResponse) -> None:
        """Resolve the oldest X00 query from its ordered response."""
        message_type = getattr(message, "message_type", None)
        body_type = getattr(message, "body_type", None)
        body = bytes(getattr(message, "body", bytearray()))
        if (
            message_type == MessageType.query
            and body_type == ListTypes.X00
            and self._ca_x00_queries
        ):
            future = self._ca_x00_queries[0]
            self._ca_x00_queries.popleft()
            if not future.done():
                future.set_result(body)


class MideaAppliance(MideaCADevice):
    """Midea CA appliance."""
