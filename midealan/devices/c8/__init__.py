"""Midea lan c8 (beverage cooler) device."""

import logging
import time
from enum import StrEnum
from threading import RLock
from typing import Any, Unpack

from midealan.const import DeviceType
from midealan.device import MideaDevice, MideaDeviceInitKwargs
from midealan.exceptions import ValueOutOfRange, ValueWrongType
from midealan.message import MessageType

from .message import (
    C8_PROTOCOL_VERSION,
    MODE_BYTE,
    MODE_NONE,
    MODE_SETPOINTS,
    MODES,
    SETPOINT_CELSIUS_BYTE,
    SETPOINT_FAHRENHEIT_BYTE,
    STATUS_BODY_LENGTH,
    TURBO_BYTE,
    TURBO_ON,
    TURBO_SETPOINT,
    C8StatusBody,
    MessageC8Response,
    MessageQueryBase,
    MessageQueryCounters,
    MessageQueryRawSensors,
    MessageQueryStatus,
    MessageQueryTemperature,
    MessageSet,
    celsius_to_fahrenheit_byte,
    decode_setpoint,
    encode_setpoint,
)

_LOGGER = logging.getLogger(__name__)

# Setpoint range from the user manual; -4 to 16 °C were tested live.
MIN_TEMPERATURE = -4
MAX_TEMPERATURE = 18
# The energy counter covers the compressor only. These are the powers of the two
# other loads, measured with a power meter on an MDRX150FGGGL03 at 127 V; with
# them the estimated total stayed within about 1 % of the meter per day.
AUX_LOAD_POWER_W = 16.7
DEFROST_HEATER_POWER_W = 10.8
SECONDS_PER_HOUR = 3600
# Minimum time between two counter reports to decide whether a load is running.
MIN_COUNTER_INTERVAL_S = 20
# The compressor level can lag a loads push by about 40 s. After this long
# without a push the level decides again, which recovers from a lost push.
LOADS_PUSH_GRACE_S = 120
# The appliance replies to a control within a second. A control without a reply
# stops being the base of the next one after this long.
PENDING_CONTROL_TIMEOUT_S = 5


class DeviceAttributes(StrEnum):
    """Midea c8 device attributes."""

    mode = "mode"
    target_temperature = "target_temperature"
    turbo = "turbo"
    current_temperature = "current_temperature"
    ambient_temperature = "ambient_temperature"
    compressor = "compressor"
    compressor_level = "compressor_level"
    fan = "fan"
    defrost = "defrost"
    aux_load = "aux_load"
    light = "light"
    compressor_energy = "compressor_energy"
    estimated_total_energy = "estimated_total_energy"
    uptime = "uptime"
    defrost_time = "defrost_time"
    aux_load_time = "aux_load_time"
    fan_time = "fan_time"
    light_time = "light_time"
    cabinet_sensor_raw = "cabinet_sensor_raw"
    defrost_sensor_raw = "defrost_sensor_raw"
    ambient_sensor_raw = "ambient_sensor_raw"


_WRITABLE_ATTRIBUTES = (
    DeviceAttributes.mode,
    DeviceAttributes.target_temperature,
    DeviceAttributes.turbo,
)


class MideaC8Device(MideaDevice):
    """Midea c8 device."""

    def __init__(
        self,
        *,
        customize: str,  # noqa: ARG002
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea c8 device."""
        super().__init__(
            device_type=DeviceType.C8,
            **kwargs,
            attributes=dict.fromkeys(DeviceAttributes),
        )
        # Reports run on the asyncio stream loop, while setters may run in an
        # executor thread. The lock covers state and frame construction only.
        self._lock = RLock()
        # Last reported status body.
        self._status_body: bytes | None = None
        # A control carries the whole status. Until the appliance replies, the
        # next control is built from the state the previous one leads to, and
        # not from the older reported state.
        self._pending_body: bytes | None = None
        self._pending_replies: list[tuple[bytes, bytes, bool]] = []
        self._pending_count = 0
        self._pending_since = 0.0
        self._needs_fresh_status = False
        # True when the setpoint in the pending body is a guess: the appliance
        # will restore a manual setpoint that has not been reported yet.
        self._pending_guess = False
        # The appliance goes back to this setpoint when a preset or turbo ends.
        self._manual_setpoint: int | None = None
        # Counter report used as the base to see which counters are growing.
        self._counters_base: tuple[float, dict[str, int]] | None = None
        self._loads_pushed_at: float | None = None
        self._clock = time.monotonic

    @property
    def preset_modes(self) -> list[str]:
        """Return the available modes."""
        return list(MODES.values())

    def build_query(self) -> list[MessageQueryBase]:
        """Midea c8 device build query."""
        return [
            MessageQueryStatus(C8_PROTOCOL_VERSION),
            MessageQueryTemperature(C8_PROTOCOL_VERSION),
            MessageQueryCounters(C8_PROTOCOL_VERSION),
            MessageQueryRawSensors(C8_PROTOCOL_VERSION),
        ]

    def reset_init_query(self) -> None:
        """Discard the state that belonged to the closed connection."""
        super().reset_init_query()
        with self._lock:
            self._status_body = None
            self._clear_pending()
            self._needs_fresh_status = False
            self._manual_setpoint = None
            self._counters_base = None
            self._loads_pushed_at = None

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea c8 device process message."""
        message = MessageC8Response(msg)
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        new_status: dict[str, Any] = {}
        with self._lock:
            attributes = message.attributes
            if message.status_body is not None:
                accepted = self._process_status(
                    message.status_body,
                    message.message_type,
                )
                if accepted is None:
                    attributes = {}
                elif accepted != message.status_body:
                    attributes = C8StatusBody(bytearray(accepted)).attributes
            for name, value in attributes.items():
                self._attributes[name] = value
                new_status[name] = value
            if DeviceAttributes.fan in message.attributes:
                self._loads_pushed_at = self._clock()
            if DeviceAttributes.compressor_energy in message.attributes:
                self._process_counters(new_status)
            if DeviceAttributes.compressor_level in message.attributes:
                self._process_compressor_level(new_status)
        return new_status

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Midea c8 device set attribute.

        The appliance compares a control with its own state and applies the
        first difference it finds: turbo, then the mode bits, then the
        setpoint. So a control is the current status with only the requested
        field changed, and the appliance updates the rest by itself.
        """
        if attr not in _WRITABLE_ATTRIBUTES:
            return
        new_value = self._validate(attr, value)
        with self._lock:
            base = self._control_base()
            if base is None or len(base) != STATUS_BODY_LENGTH:
                _LOGGER.warning(
                    "[%s] Cannot set %s: no status of the expected length yet",
                    self.device_id,
                    attr,
                )
                return
            guessed = self._pending_guess
            command, expected, known = self._build_control(
                bytes(base),
                attr,
                new_value,
            )
            # A guessed setpoint cannot show that a temperature is already set.
            repeated = command == base and not (
                guessed and attr == DeviceAttributes.target_temperature
            )
            if repeated:
                return
            self.build_send(MessageSet(C8_PROTOCOL_VERSION, command))
            # Recorded only once the send was accepted.
            self._pending_body = expected
            self._pending_guess = not known
            self._pending_replies.append((command, expected, not known))
            self._pending_count = len(self._pending_replies)
            self._pending_since = self._clock()
            if attr == DeviceAttributes.target_temperature:
                # A temperature always becomes the manual setpoint the
                # appliance returns to, even before it replies.
                self._manual_setpoint = new_value

    def _build_control(
        self,
        base: bytes,
        attr: str,
        value: int,
    ) -> tuple[bytes, bytes, bool]:
        """Build a control and the state the appliance takes after it.

        Returns
        -------
            The status body to send, the expected status body, and whether the
            expected setpoint is known.

        """
        command = bytearray(base)
        # Turbo and mode of the expected state; the setpoint is set per case.
        expected = bytearray(base)
        expected[TURBO_BYTE] = 0
        expected[MODE_BYTE] = MODE_NONE
        setpoint: int | None = self._manual_setpoint
        if attr == DeviceAttributes.target_temperature:
            self._write_setpoint(command, value)
            setpoint = value
        elif attr == DeviceAttributes.mode and value != MODE_NONE:
            # The new bit is added to the current one: clearing the current bit
            # first would only leave the preset.
            if value != base[MODE_BYTE]:
                command[MODE_BYTE] |= value
            expected[MODE_BYTE] = value
            setpoint = MODE_SETPOINTS[value]
        elif attr == DeviceAttributes.turbo and value:
            command[TURBO_BYTE] = TURBO_ON
            expected[TURBO_BYTE] = TURBO_ON
            setpoint = TURBO_SETPOINT
        else:
            # Leave turbo, or leave the preset and turbo.
            command[TURBO_BYTE] = 0
            if attr == DeviceAttributes.mode:
                command[MODE_BYTE] = MODE_NONE
        if setpoint is not None:
            self._write_setpoint(expected, setpoint)
        return bytes(command), bytes(expected), setpoint is not None

    @staticmethod
    def _validate(attr: str, value: bool | float | str) -> int:
        """Convert a requested value to the integer written in the status body.

        Returns
        -------
            Degrees Celsius, the mode byte, or 0/1 for turbo.

        Raises
        ------
            ValueWrongType: the value has the wrong type for the attribute.
            ValueOutOfRange: the setpoint or the mode is not supported.

        """
        if attr == DeviceAttributes.turbo:
            if not isinstance(value, bool):
                raise ValueWrongType("[c8] turbo expects a bool")
            return int(value)
        if attr == DeviceAttributes.mode:
            if not isinstance(value, str):
                raise ValueWrongType("[c8] mode expects a string")
            for code, name in MODES.items():
                if name == value:
                    return code
            raise ValueOutOfRange(f"[c8] unknown mode: {value}")
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ValueWrongType("[c8] target_temperature expects a number")
        # Rounded, not rejected: a Fahrenheit setpoint converted to Celsius by
        # the caller is rarely a whole number.
        celsius = round(value)
        if not MIN_TEMPERATURE <= celsius <= MAX_TEMPERATURE:
            raise ValueOutOfRange(
                f"[c8] target_temperature must be in "
                f"[{MIN_TEMPERATURE}, {MAX_TEMPERATURE}]",
            )
        return celsius

    @staticmethod
    def _write_setpoint(body: bytearray, celsius: int) -> None:
        body[SETPOINT_CELSIUS_BYTE] = encode_setpoint(celsius)
        body[SETPOINT_FAHRENHEIT_BYTE] = celsius_to_fahrenheit_byte(celsius)

    def _control_base(self) -> bytes | None:
        """Return the status body the next control must be built from.

        Returns
        -------
            The control still awaiting a reply, or the last reported status.

        """
        self._expire_pending()
        if self._pending_body is not None and not self._needs_fresh_status:
            return self._pending_body
        return None if self._needs_fresh_status else self._status_body

    def _expire_pending(self) -> bool:
        """Invalidate state after a control has waited too long for its reply."""
        if (
            self._pending_body is not None
            and self._clock() - self._pending_since >= PENDING_CONTROL_TIMEOUT_S
        ):
            self._clear_pending()
            # Reports received while the control was pending may predate it.
            # Require a new status before composing another full-body control.
            self._status_body = None
            self._manual_setpoint = None
            self._needs_fresh_status = True
            return True
        return False

    def _clear_pending(self) -> None:
        self._pending_body = None
        self._pending_replies.clear()
        self._pending_count = 0
        self._pending_guess = False

    @staticmethod
    def _matches_control(
        status_body: bytes,
        control_body: bytes,
        setpoint_unknown: bool,
    ) -> bool:
        """Return whether a reply has the control state sent or expected."""
        return (
            status_body[TURBO_BYTE] & TURBO_ON == control_body[TURBO_BYTE] & TURBO_ON
            and status_body[MODE_BYTE] == control_body[MODE_BYTE]
            and (
                setpoint_unknown
                or status_body[SETPOINT_CELSIUS_BYTE]
                == control_body[SETPOINT_CELSIUS_BYTE]
            )
        )

    def _process_status(
        self,
        status_body: bytes,
        message_type: MessageType,
    ) -> bytes | None:
        """Match a control reply and return the status safe to publish."""
        # A reply may echo the command or report the state that command causes.
        # Matching in send order keeps a late expired reply from confirming a
        # newer control.
        matched = False
        accepted: bytes | None = None
        complete = len(status_body) == STATUS_BODY_LENGTH
        if complete and message_type == MessageType.set and self._pending_replies:
            command, expected, setpoint_unknown = self._pending_replies[0]
            command_echo = self._matches_control(
                status_body,
                command,
                False,
            )
            resulting_state = (
                not command_echo
                and self._matches_control(
                    status_body,
                    expected,
                    setpoint_unknown,
                )
                if setpoint_unknown
                else self._matches_control(status_body, expected, False)
            )
            matched = command_echo or resulting_state
            if matched:
                self._pending_replies.pop(0)
                self._pending_count = len(self._pending_replies)
                if self._pending_replies:
                    self._pending_since = self._clock()
                else:
                    self._clear_pending()
                if resulting_state:
                    accepted = status_body
                elif not setpoint_unknown:
                    # An echo confirms delivery, but the predicted result is
                    # the state after presets or turbo finish.
                    accepted = expected
        expired = False if matched else self._expire_pending()
        # The report that triggers expiration may itself predate the control,
        # and late set replies remain ambiguous afterward. A later query or
        # push establishes a fresh control base.
        if complete and message_type != MessageType.set and not expired:
            accepted = status_body
        elif (
            complete
            and message_type == MessageType.set
            and not matched
            and not self._pending_replies
            and self._status_body is None
            and not self._needs_fresh_status
            and not expired
        ):
            # Some appliances send a set-shaped status on connection. It is
            # safe only before a control base or pending generation exists.
            accepted = status_body
        if accepted is not None:
            self._status_body = accepted
            self._needs_fresh_status = False
        elif matched and not self._pending_count:
            # An echo with an unknown restored setpoint confirms the command,
            # but only a later query or push can reveal the resulting state.
            self._status_body = None
            self._manual_setpoint = None
            self._needs_fresh_status = True
        # While controls wait for a reply, a report may predate them: the
        # setpoint of the last control stays until the last reply arrives.
        if (
            accepted is not None
            and not accepted[TURBO_BYTE] & TURBO_ON
            and accepted[MODE_BYTE] == MODE_NONE
            and not self._pending_count
        ):
            self._manual_setpoint = decode_setpoint(accepted[SETPOINT_CELSIUS_BYTE])
        return accepted

    def _process_counters(self, new_status: dict[str, Any]) -> None:
        """Estimate the total energy and find which counted loads are running."""
        attributes = self._attributes
        total = round(
            attributes[DeviceAttributes.compressor_energy]
            + AUX_LOAD_POWER_W
            * attributes[DeviceAttributes.aux_load_time]
            / SECONDS_PER_HOUR
            + DEFROST_HEATER_POWER_W
            * attributes[DeviceAttributes.defrost_time]
            / SECONDS_PER_HOUR,
        )
        attributes[DeviceAttributes.estimated_total_energy] = total
        new_status[DeviceAttributes.estimated_total_energy] = total

        now = self._clock()
        counters: dict[str, int] = {
            DeviceAttributes.defrost: attributes[DeviceAttributes.defrost_time],
            DeviceAttributes.aux_load: attributes[DeviceAttributes.aux_load_time],
            DeviceAttributes.fan: attributes[DeviceAttributes.fan_time],
            DeviceAttributes.uptime: attributes[DeviceAttributes.uptime],
        }
        if self._counters_base is None:
            self._counters_base = (now, counters)
            return
        base_time, base = self._counters_base
        if counters[DeviceAttributes.uptime] < base[DeviceAttributes.uptime]:
            # Power was lost and the counters restarted from zero.
            self._counters_base = (now, counters)
            return
        if now - base_time < MIN_COUNTER_INTERVAL_S:
            return
        running = [DeviceAttributes.defrost, DeviceAttributes.aux_load]
        pushed_at = self._loads_pushed_at
        # The fan also has a push. The counter only decides it when the whole
        # interval is later than the last push, which recovers from a lost one.
        if pushed_at is None or base_time > pushed_at:
            running.append(DeviceAttributes.fan)
        for attr in running:
            attributes[attr] = counters[attr] > base[attr]
            new_status[attr] = attributes[attr]
        self._counters_base = (now, counters)

    def _process_compressor_level(self, new_status: dict[str, Any]) -> None:
        """Derive the compressor state from its level when no push is recent."""
        pushed_at = self._loads_pushed_at
        if pushed_at is not None and self._clock() - pushed_at < LOADS_PUSH_GRACE_S:
            return
        running = self._attributes[DeviceAttributes.compressor_level] > 0
        self._attributes[DeviceAttributes.compressor] = running
        new_status[DeviceAttributes.compressor] = running


class MideaAppliance(MideaC8Device):
    """Midea c8 appliance."""
