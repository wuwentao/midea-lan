"""Midea lan x9b device.

0x9B is a microwave + steam + convection combi oven (微蒸烤一体机). It reports a
rich status record (cooking mode, timers, oven/steam/probe temperatures, water
tank state, door/lock and maintenance flags) and accepts several command
groups: whole-appliance state controls, live parameter adjustment while a
program runs, structured start-cooking recipes and a system-time set.

The attribute list is derived from the message decoder (see
:data:`midealan.devices.x9b.message.ALL_ATTRIBUTES`) so it can never drift from
what the protocol actually reports.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Unpack

from midealan.const import DeviceType
from midealan.device import (
    MessageResult,
    MideaDevice,
    MideaDeviceInitKwargs,
)
from midealan.exceptions import ValueOutOfRange, ValueWrongType
from midealan.message import MessageRequest

from .message import (
    ALL_ATTRIBUTES,
    BYTE_MIN,
    FIRE_POWER_MAP,
    PARAM_INT_ATTRIBUTES,
    PARAM_TIME_ATTRIBUTES,
    PARAM_U16_ATTRIBUTES,
    SETTABLE_BYTE_MAX,
    STATE_INT_ATTRIBUTES,
    STATE_STR_ATTRIBUTES,
    U16_MAX,
    U16_MIN,
    WORK_STATUS_WRITE,
    MessageQuery,
    MessageQueryCameraOta,
    MessageSetParam,
    MessageSetState,
    MessageX9BResponse,
    X9BProtocol,
)

_LOGGER = logging.getLogger(__name__)

# Whole-appliance controls that map to a simple ``set_attribute`` call.
ATTR_POWER = "power"
ATTR_WORK_STATUS = "work_status"
ATTR_DOOR = "door"
ATTR_FIRE_POWER = "fire_power"

# VALUE_VERSION=4 has no working dedicated power command. The power sub-byte
# values (0x11 "on" / 0x01 "off") are silently ignored by the firmware: in the
# V4 work-status map they decode as ``ota_updating`` / ``save_power`` rather than
# a power toggle, so the oven never answers a power frame (issue #307 capture).
# The device's real on/off state is ``work_status``, so a V4 power write drives
# that instead -- standby for on, save_power for off -- mirroring how the decoder
# derives ``power`` from ``work_status``. Both values are WORK_STATUS_WRITE keys.
V4_POWER_ON_WORK_STATUS = "standby"
V4_POWER_OFF_WORK_STATUS = "save_power"

# Build the StrEnum from the decoder's attribute list so the two stay in
# lock-step, matching the pattern used by the 0x9C device.
DeviceAttributes = StrEnum(  # type: ignore[misc]
    "DeviceAttributes",
    {name: name for name in ALL_ATTRIBUTES},
)

# Fields decoded by the V1/V2 layout but not present in VALUE_VERSION=4. Clear
# them if a response enables the V4 status layout after standard data was seen.
STATUS_V4_UNSUPPORTED_ATTRIBUTES = (
    DeviceAttributes("probe"),
    DeviceAttributes("turntable"),
    DeviceAttributes("probe_temperature"),
    DeviceAttributes("cur_probe_temperature"),
    DeviceAttributes("high_temperature_lock"),
    DeviceAttributes("high_temperature"),
    DeviceAttributes("probe_mode"),
    DeviceAttributes("ramadan"),
    DeviceAttributes("hot_wind"),
)

# State attributes with no slot in the VALUE_VERSION=4 notWorkModeControl frame.
# ``camera`` belongs to the excluded camera (aiControl) path; hot-wind, screen
# brightness and volume simply do not exist in the shorter V4 state body, so a
# write is rejected on that layout instead of being mis-encoded into an
# unrelated byte.
STATUS_V4_REJECTED_STATE_ATTRIBUTES = (
    "camera",
    "hot_wind",
    "screen_luminance",
    "volume",
)

# A V4 single-field time write records the value it sent so a rapid follow-up
# sibling write merges it. Fire-and-forget writes get no ack, so a pending value
# is retired only when a status refresh reports the same value. A disagreeing
# refresh may be an older in-flight snapshot (refresh_status parses periodic
# replies asynchronously), so the value is kept across this many disagreements
# and only then given up -- a rejected or panel-changed write -- so a
# never-confirmed value cannot pin the time forever (issue #307).
PENDING_V4_TIME_MAX_UNCONFIRMED = 2


@dataclass
class _PendingV4Time:
    """A V4 time component just sent and awaiting confirmation (issue #307)."""

    value: int
    unconfirmed_refreshes: int = 0


class MideaX9BDevice(MideaDevice):
    """Midea 0x9B microwave-steam-convection combi oven."""

    def __init__(
        self,
        *,
        customize: str,  # noqa: ARG002
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea 0x9B device."""
        super().__init__(
            device_type=DeviceType.X9B,
            **kwargs,
            attributes=dict.fromkeys(ALL_ATTRIBUTES),
        )
        self._protocol_flags = dict.fromkeys(X9BProtocol, False)
        self._last_response_protocol: X9BProtocol | None = None
        self._active_probe_protocol: X9BProtocol | None = None
        self._probe_response_protocols: set[X9BProtocol] = set()
        # VALUE_VERSION=4 setControl has no leave-unchanged time sentinel, so a
        # single-field time write must resend all of hour/minute/second. These
        # are the time values most recently sent but not yet confirmed by a
        # status refresh: rapid consecutive single-field writes merge from here
        # instead of overwriting each other from the same stale decoded cache,
        # because fire-and-forget sends never update _attributes
        # (_seed_v4_sibling_time, issue #307).
        self._pending_v4_time: dict[str, _PendingV4Time] = {}

    @property
    def protocol_flags(self) -> dict[X9BProtocol, bool]:
        """Return a copy of the response-detected protocol capabilities."""
        return self._protocol_flags.copy()

    def supports_protocol(self, protocol: X9BProtocol) -> bool:
        """Return whether a response has enabled ``protocol``."""
        return self._protocol_flags[protocol]

    def build_query(self) -> list[MessageQuery | MessageQueryCameraOta]:
        """Build probes from response-detected capabilities.

        An unidentified device receives every known query family, with the
        common ``01`` status query first so a silent optional extension cannot
        delay the first usable state. A complete status response stops unknown
        extension probes on later refreshes. Only a positive ``65 00 02``
        response keeps the camera OTA query recurring.

        To add another 0x9B wire protocol, add its query here, recognize its
        response in :class:`MessageX9BResponse`, and add one independent
        :class:`X9BProtocol` flag. No model, SN8 or subtype table is involved.
        """
        queries: list[MessageQuery | MessageQueryCameraOta] = [
            MessageQuery(self._message_protocol_version),
        ]
        status_detected = self.supports_protocol(X9BProtocol.STATUS)
        camera_ota_detected = self.supports_protocol(X9BProtocol.CAMERA_OTA)
        if not status_detected or camera_ota_detected:
            queries.append(MessageQueryCameraOta(self._message_protocol_version))
        return queries

    def _power_save_silence_expected(self) -> bool:
        """0x9B keeps TCP + auth up but answers no query in power-save (issue #307).

        That silence is expected standby, not a missing protocol. Stay connected
        and available with the queries still armed, and recover on the first
        refresh after the oven is woken (cloud/panel), instead of churning
        through close + reconnect.
        """
        return True

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea 0x9B device process message."""
        message = MessageX9BResponse(
            msg,
            status_v4_protocol=self.supports_protocol(X9BProtocol.STATUS_V4),
        )
        new_status: dict[str, Any] = {}
        self._last_response_protocol = message.response_protocol
        self._probe_response_protocols.update(message.detected_protocols)
        status_v4_was_enabled = self.supports_protocol(X9BProtocol.STATUS_V4)
        for protocol in message.detected_protocols:
            if self.supports_protocol(protocol):
                continue
            self._protocol_flags[protocol] = True
            _LOGGER.debug(
                "[%s] Enabled x9b protocol flag %s from response: %s",
                self.device_id,
                protocol,
                message.protocol_evidence[protocol],
            )
        if not status_v4_was_enabled and self.supports_protocol(
            X9BProtocol.STATUS_V4,
        ):
            for attribute in STATUS_V4_UNSUPPORTED_ATTRIBUTES:
                self._attributes[attribute] = None
                new_status[attribute] = None
        self._message_protocol_version = message.protocol_version
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        for name, value in message.attributes.items():
            if name not in self._attributes:
                continue
            attribute = DeviceAttributes(name)
            self._attributes[attribute] = value
            new_status[attribute] = value
        # Retire any pending single-field V4 time write this refresh confirms;
        # a stale snapshot that merely contains the field does not count (see
        # _retire_confirmed_v4_time). #307
        self._retire_confirmed_v4_time(new_status)
        return new_status

    def _retire_confirmed_v4_time(self, new_status: dict[str, Any]) -> None:
        """Drop pending V4 time writes a status refresh has now confirmed.

        A fire-and-forget write gets no ack, so the only confirmation is a
        later status report. A periodic refresh parses replies asynchronously
        (see :meth:`MideaDevice.refresh_status`), so a report can be an older
        snapshot that predates the write and still shows the old value. Retire a
        pending field only when a refresh reports the value actually sent; keep
        it across a disagreeing refresh so a stale snapshot cannot resurrect an
        older sibling on the next merge, and give up after
        ``PENDING_V4_TIME_MAX_UNCONFIRMED`` disagreements so a rejected or
        panel-changed write cannot pin a stale value forever (issue #307).
        """
        for name, pending in list(self._pending_v4_time.items()):
            attribute = DeviceAttributes(name)
            if attribute not in new_status:
                continue
            if new_status[attribute] == pending.value:
                del self._pending_v4_time[name]
            else:
                pending.unconfirmed_refreshes += 1
                if pending.unconfirmed_refreshes >= PENDING_V4_TIME_MAX_UNCONFIRMED:
                    del self._pending_v4_time[name]

    def build_send(
        self,
        cmd: MessageRequest,
        query: bool = False,
        on_sent: Callable[[], None] | None = None,
    ) -> None:
        """Track probe replies before delegating to the base transport."""
        if query:
            self._last_response_protocol = None
            self._probe_response_protocols.clear()
            if isinstance(cmd, MessageQueryCameraOta):
                self._active_probe_protocol = X9BProtocol.CAMERA_OTA
            elif isinstance(cmd, MessageQuery):
                self._active_probe_protocol = X9BProtocol.STATUS
            else:
                self._active_probe_protocol = None
            _LOGGER.debug(
                "[%s] Sending x9b protocol probe %s, AA frame: %s",
                self.device_id,
                cmd.__class__.__name__,
                cmd.serialize().hex(),
            )
        super().build_send(cmd, query=query, on_sent=on_sent)

    def _query_reply_ready(self, result: MessageResult) -> bool:
        """Resolve a checked probe only on its matching business reply.

        While a probe targets a specific family, a bare heartbeat or a reply to
        a different family parses as SUCCESS but must not end the probe: keep
        reading until this family's own response is recorded in
        ``_probe_response_protocols``. With no active probe, fall back to the
        base rule (resolve on the first fully parsed frame).
        """
        expected = self._active_probe_protocol
        if expected is None:
            return super()._query_reply_ready(result)
        # One read can batch a valid status frame and a trailing ERROR: the
        # frame records its protocol, but the batch result is ERROR. Require
        # SUCCESS as well so a batch ending in ERROR keeps waiting (then raises
        # ResponseException) instead of counting the probe as answered.
        return result == MessageResult.SUCCESS and (
            expected in self._probe_response_protocols
        )

    def _is_query_response_valid(self, cmd: MessageRequest) -> bool:
        """Require a matching x9b business response, not only a heartbeat."""
        expected: X9BProtocol | None = None
        if isinstance(cmd, MessageQueryCameraOta):
            expected = X9BProtocol.CAMERA_OTA
        elif isinstance(cmd, MessageQuery):
            expected = X9BProtocol.STATUS
        if expected is None:
            return super()._is_query_response_valid(cmd)
        valid = expected in self._probe_response_protocols
        if not valid:
            _LOGGER.debug(
                "[%s] x9b probe %s had no matching %s business response",
                self.device_id,
                cmd.__class__.__name__,
                expected,
            )
        return valid

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Midea 0x9B device set attribute.

        The single-value controls (power, child lock, oven light, door,
        hot-wind, screen brightness, volume and work status) plus the live
        parameter adjustments are exposed as plain ``set_attribute`` writes.
        Structured start-cooking recipes take multiple coordinated fields and
        are issued through :class:`~midealan.devices.x9b.message.MessageSetCooking`.

        The VALUE_VERSION=4 layout is auto-detected from the status response
        (:data:`X9BProtocol.STATUS_V4`) and threaded into the set encoders, so
        the same calls build the shorter V4 frames. Attributes with no V4 slot
        (``camera``, ``hot_wind``, ``screen_luminance``, ``volume``) are
        rejected on that layout instead of being mis-encoded. On V4 a ``power``
        write is routed through ``work_status`` (standby for on, save_power for
        off) because the firmware ignores the dedicated power command (#307).
        """
        status_v4 = self.supports_protocol(X9BProtocol.STATUS_V4)
        if status_v4 and attr in STATUS_V4_REJECTED_STATE_ATTRIBUTES:
            _LOGGER.debug(
                "[%s] x9b attribute %s has no VALUE_VERSION=4 control slot",
                self.device_id,
                attr,
            )
            return
        message: MessageSetState | MessageSetParam | None = self._build_state_message(
            attr,
            value,
            status_v4=status_v4,
        )
        if message is None:
            message = self._build_param_message(attr, value, status_v4=status_v4)
        if message is not None:
            self.build_send(message)
            if status_v4 and attr in PARAM_TIME_ATTRIBUTES:
                # Record the value just sent so a rapid follow-up single-field
                # time write seeds this sibling from the pending value instead
                # of the stale decoded cache. Stored only after build_send
                # returns, so a failed send leaves no phantom pending value;
                # retired on a confirming status refresh (process_message). #307.
                self._pending_v4_time[attr] = _PendingV4Time(
                    int(getattr(message, attr)),
                )

    def _build_state_message(
        self,
        attr: str,
        value: bool | float | str,
        *,
        status_v4: bool = False,
    ) -> MessageSetState | None:
        """Build a state-control message for ``attr``, if it is one."""
        if (
            attr not in (ATTR_POWER, ATTR_WORK_STATUS, ATTR_DOOR)
            and attr not in STATE_STR_ATTRIBUTES
            and attr not in STATE_INT_ATTRIBUTES
        ):
            return None
        message = MessageSetState(
            self._message_protocol_version,
            status_v4=status_v4,
        )
        if attr == ATTR_POWER:
            if status_v4:
                # V4 firmware ignores the dedicated power command, so drive the
                # real on/off state machine (work_status) instead (issue #307).
                message.work_status = (
                    V4_POWER_ON_WORK_STATUS if bool(value) else V4_POWER_OFF_WORK_STATUS
                )
            else:
                message.power = bool(value)
        elif attr == ATTR_WORK_STATUS:
            message.work_status = str(value)
        elif attr == ATTR_DOOR:
            message.door = str(value)
        elif attr in STATE_STR_ATTRIBUTES:
            if not isinstance(value, bool):
                raise ValueWrongType(f"[x9b] {attr} expects a bool")
            setattr(message, attr, value)
        else:
            # screen_luminance and volume are encoded as a single byte whose
            # 0xFF sentinel means "leave unchanged", so 0xFF is not settable.
            coerced = self._coerce_int(attr, value, BYTE_MIN, SETTABLE_BYTE_MAX)
            setattr(message, attr, coerced)
        return message

    def _build_param_message(
        self,
        attr: str,
        value: bool | float | str,
        *,
        status_v4: bool = False,
    ) -> MessageSetParam | None:
        """Build a live-parameter message for ``attr``, if it is one."""
        if attr != ATTR_FIRE_POWER and attr not in PARAM_INT_ATTRIBUTES:
            return None
        message = MessageSetParam(
            self._message_protocol_version,
            status_v4=status_v4,
        )
        if attr == ATTR_FIRE_POWER:
            message.fire_power = str(value)
            return message
        if attr in PARAM_U16_ATTRIBUTES:
            coerced = self._coerce_int(attr, value, U16_MIN, U16_MAX)
        else:
            # Byte parameters (steam_quantity, hour/minute/second_set) use
            # the 0xFF "leave unchanged" sentinel, so 0xFF is not settable.
            coerced = self._coerce_int(attr, value, BYTE_MIN, SETTABLE_BYTE_MAX)
        if status_v4 and attr in PARAM_TIME_ATTRIBUTES:
            self._seed_v4_sibling_time(message, attr)
        setattr(message, attr, coerced)
        return message

    def _seed_v4_sibling_time(self, message: MessageSetParam, attr: str) -> None:
        """Preserve the other time components on a V4 single-field time write.

        The VALUE_VERSION=4 setControl time block is a full h/m/s set with no
        leave-unchanged sentinel (absent fields encode 0x00), so writing one
        time field alone would zero the others. Seed each sibling, preferring a
        pending value from a not-yet-confirmed sibling write over the decoded
        device time, so two rapid single-field writes merge instead of
        overwriting each other from the same stale cache (issue #307). The
        caller then overwrites ``attr`` itself. A sibling with neither a pending
        nor a decoded value is left for the encoder's 0x00 fallback.
        """
        for sibling in PARAM_TIME_ATTRIBUTES:
            if sibling == attr:
                continue
            pending = self._pending_v4_time.get(sibling)
            if pending is not None:
                setattr(message, sibling, pending.value)
                continue
            current = self._attributes.get(DeviceAttributes(sibling))
            if isinstance(current, int):
                setattr(message, sibling, current)

    @staticmethod
    def _coerce_int(
        attr: str,
        value: bool | float | str,
        low: int,
        high: int,
    ) -> int:
        """Coerce ``value`` to an int in ``[low, high]`` or raise.

        Raises
        ------
        ValueWrongType
            If ``value`` is not a non-bool number, or is a non-integral float.
        ValueOutOfRange
            If the coerced integer falls outside ``[low, high]``.

        """
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueWrongType(f"[x9b] {attr} expects a number")
        # Reject fractional values rather than silently truncating (42.7 -> 42),
        # which would send a different control value than the caller asked for.
        if isinstance(value, float) and not value.is_integer():
            raise ValueWrongType(f"[x9b] {attr} must be a whole number")
        coerced = int(value)
        if not low <= coerced <= high:
            raise ValueOutOfRange(f"[x9b] {attr} must be in [{low}, {high}]")
        return coerced


# Re-exported control classes and option maps for callers that need structured
# commands or want to build UI option lists (e.g. the Home Assistant integration).
__all__ = [
    "FIRE_POWER_MAP",
    "WORK_STATUS_WRITE",
    "DeviceAttributes",
    "MideaAppliance",
    "MideaX9BDevice",
    "X9BProtocol",
]


class MideaAppliance(MideaX9BDevice):
    """Midea 0x9B appliance."""
