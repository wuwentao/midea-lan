"""Midea lan DB device."""

import logging
from enum import StrEnum
from threading import RLock
from typing import Any, ClassVar, Unpack

from midealan.const import DeviceType
from midealan.device import MideaDevice, MideaDeviceInitKwargs, SendTracker
from midealan.devices.toshiba import (
    TOSHIBA_WASHER_STATUS_RUNNING,
    decode_toshiba_washer_status,
)
from midealan.exceptions import SocketException, ValueWrongType
from midealan.message import MessageRequest, MessageType, ToshibaFrame

from .message import (
    SAFE_START_ONLY_PROFILES,
    TOSHIBA_PROGRAMS,
    V33_PROFILES,
    V41_PROFILES,
    V41_PROGRAMS,
    V41_TEMPERATURES,
    V66_PROFILES,
    ControlAttributes,
    DBControls,
    DBProfile,
    MessageDBResponse,
    MessagePower,
    MessageQuery,
    MessageStart,
    V41Attributes,
    V66Controls,
    decode_v41_consumption,
    decode_v41_status,
    safe_start_message,
)

_LOGGER = logging.getLogger(__name__)

# Only the common DB status fields observed on the TD100. The v41
# consumption reports and additional wash flags are not assumed here.
V66_STANDBY_STATUS = (
    V41Attributes.dryer,
    V41Attributes.soak_count,
    V41Attributes.error_code,
    V41Attributes.lock,
    V41Attributes.appointment_time,
)

TOSHIBA_DB24_SUBTYPE = 0x2400
TOSHIBA_QUERY_REPLY = 0x8003
TOSHIBA_PROCESS_DETAIL = 19
TOSHIBA_ERROR = 20
TOSHIBA_FLAGS = 27
TOSHIBA_POP_UP = 0x50
# DB24 process_detail, distinct from the Midea progress bit mask.
TOSHIBA_PHASES = {
    0: "idle",
    1: "wash",
    2: "wash",
    3: "wash",
    4: "rinse",
    5: "spin",
    6: "spin",
    7: "finish",
    10: "finish",
    11: "finish",
    12: "standby",
    13: "standby",
    16: "dry",
    17: "dry",
    18: "dry",
    19: "finish",
    20: "soft_keep",
    48: "finish",
    100: "pause",
}
TOSHIBA_MODE_OFFSET = 2
TOSHIBA_PROGRAM_OFFSET = 3
TOSHIBA_TEMPERATURE_OFFSET = 14


class DeviceAttributes(StrEnum):
    """Midea DB device attributes."""

    power = "power"
    start = "start"
    status = "status"
    mode = "mode"
    program = "program"
    water_level = "water_level"
    temperature = "temperature"
    dehydration_speed = "dehydration_speed"
    wash_time = "wash_time"
    wash_time_value = "wash_time_value"
    dehydration_time = "dehydration_time"
    dehydration_time_value = "dehydration_time_value"
    detergent = "detergent"
    softener = "softener"
    washing_data = "washing_data"
    progress = "progress"
    door_open = "door_open"
    drain_filter_clean = "drain_filter_clean"
    remain_time_adjust = "remain_time_adjust"
    over_capacity = "over_capacity"
    tub_water_exist = "tub_water_exist"
    time_remaining = "time_remaining"
    appointment_control_supported = "appointment_control_supported"
    appointment_controls_available = "appointment_controls_available"
    appointment = "appointment"
    appointment_finish = "appointment_finish"
    parameter_control_supported = "parameter_control_supported"
    parameter_controls_available = "parameter_controls_available"
    program_control = "program_control"
    temperature_control = "temperature_control"
    spin_speed_control = "spin_speed_control"
    water_level_control = "water_level_control"
    detergent_control = "detergent_control"
    softener_control = "softener_control"
    drying_control = "drying_control"
    stain_control = "stain_control"
    rinse_count = "rinse_count"
    wash_time_control = "wash_time_control"
    spin_time_control = "spin_time_control"
    forget_free = "forget_free"
    fresh_air_time = "fresh_air_time"
    stains = "stains"
    dirty_degree = "dirty_degree"
    # Read-only v41 profile fields (see V41Attributes).
    dryer = "dryer"
    soak_count = "soak_count"
    speedy = "speedy"
    lock = "lock"
    appointment_time = "appointment_time"
    error_code = "error_code"
    beforehand_wash = "beforehand_wash"
    steam_wash = "steam_wash"
    add_rinse = "add_rinse"
    wind_dispel = "wind_dispel"
    remote_control_flag = "remote_control_flag"
    water_consumption = "water_consumption"
    power_consumption = "power_consumption"
    wash_count = "wash_count"


class MideaDBDevice(MideaDevice):
    """Midea DB device."""

    TOSHIBA_SUPPORTED = True

    TOSHIBA_RESPONSE_FRAME_TYPES = frozenset(
        (MessageType.set, MessageType.query, MessageType.notify1, TOSHIBA_QUERY_REPLY),
    )

    _status: ClassVar[dict[int, str]] = {
        0: "idle",
        1: "standby",
        2: "start",
        3: "pause",
        4: "end",
        5: "fault",
        6: "delay",
    }

    _mode: ClassVar[dict[int, str]] = {
        0: "normal",
        1: "factory_test",
        2: "service",
        3: "normal_continus",
    }

    _dehydration_speed: ClassVar[dict[int, str]] = {
        0x00: "0",
        0x01: "400",
        0x02: "600",
        0x03: "800",
        0x04: "1000",
        0x05: "1200",
        0x06: "1400",
        0x07: "1600",
        0x08: "1300",
        0xFF: "default",
    }

    _water_level: ClassVar[dict[int, str]] = {
        0x01: "low",
        0x02: "mid",
        0x03: "high",
        0x04: "4",
        0x05: "auto",
        0xFF: "default",
    }

    _program: ClassVar[dict[int, str]] = {
        0x00: "cotton",
        0x01: "eco",
        0x02: "fast_wash",
        0x03: "mixed_wash",
        0x04: "fiber",
        0x05: "wool",
        0x06: "enzyme",
        0x07: "ssp",
        0x08: "sport_clothes",
        0x09: "single_dehytration",
        0x0A: "rinsing_dehydration",
        0x0B: "big",
        0x0C: "baby_clothes",
        0x0D: "outdoor",
        0x0E: "air_wash",
        0x0F: "down_jacket",
        0x10: "color",
        0x11: "intelligent",
        0x12: "quick_wash",
        0x13: "kids",
        0x14: "water_cotton",
        0x15: "single_drying",
        0x16: "single_drying",
        0x17: "fast_wash_30",
        0x18: "fast_wash_60",
        0x19: "water_intelligent",
        0x1A: "water_steep",
        0x1B: "water_fast_wash_30",
        0x1C: "shirt",
        0x1D: "steep",
        0x1E: "new_water_cotton",
        0x1F: "water_mixed_wash",
        0x20: "water_fiber",
        0x21: "water_kids",
        0x22: "water_underwear",
        0x23: "specialist",
        0x24: "water_eco",
        0x25: "wash_drying_60",
        0x26: "self_wash_5",
        0x27: "fast_wash_min",
        0x28: "mixed_wash_min",
        0x29: "dehydration_min",
        0x2A: "self_wash_min",
        0x2B: "baby_clothes_min",
        0x2C: "prevent_allergy",
        0x2D: "cold_wash",
        0x2E: "soft_wash",
        0x2F: "remove_mite_wash",
        0x30: "water_intense_wash",
        0x31: "fast_dry",
        0x32: "water_outdoor",
        0x33: "spring_autumn_wash",
        0x34: "summer_wash",
        0x35: "winter_wash",
        0x36: "jean",
        0x37: "new_clothes_wash",
        0x38: "silk",
        0x39: "insight_wash",
        0x3A: "fitness_clothes",
        0x3B: "mink",
        0x3C: "fresh_air",
        0x3D: "bucket_dry",
        0x3E: "jacket",
        0x3F: "bath_towel",
        0x40: "night_fresh_wash",
        0x50: "water_fiber",
        0x51: "diy0",
        0x52: "diy2",
        0x60: "heart_wash",
        0x61: "water_cold_wash",
        0x62: "water_prevent_allergy",
        0x63: "water_remove_mite_wash",
        0x64: "water_ssp",
        0x65: "silk_wash",
        0x66: "standard",
        0x67: "green_wool",
        0x68: "cook_wash",
        0x69: "fresh_remove_wrinkle",
        0x6A: "steam_sterilize_wash",
        0x6B: "aromatherapy",
        0x6C: "eco_40_60",
        0x6D: "steam_care",
        0x6E: "allergy_care",
        0x70: "sterilize_wash",
        0x80: "wash_and_dry",
        0x82: "time_dry",
        0x73: "bulky",
        0xFE: "love",
        0xFF: "default",
    }

    _temperature: ClassVar[dict[int, str]] = {
        0x01: "0",
        0x02: "20",
        0x03: "30",
        0x04: "40",
        0x05: "60",
        0x06: "95",
        0x07: "70",
        0xFF: "default",
    }

    _progress: ClassVar[list[str]] = [
        "idle",
        "spin",
        "rinse",
        "wash",
        "pre_wash",
        "dry",
        "weight",
        "hi_speed_spin",
        "unknown",
    ]

    _toshiba_mode: ClassVar[dict[int, str]] = {
        0x00: "none",
        0x01: "wash_dry",
        0x02: "wash",
        0x03: "dry",
        0x04: "clean_care",
        0x05: "care",
    }

    _toshiba_status: ClassVar[dict[int, str]] = {
        0x00: "power_off",
        0x01: "power_on",
        0x02: "running",
        0x03: "pause",
        0x04: "finish",
        0x50: "pop_up",
    }

    def __init__(
        self,
        *,
        customize: str,  # noqa: ARG002
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea DB device."""
        super().__init__(
            device_type=DeviceType.DB,
            **kwargs,
            attributes={
                DeviceAttributes.power: False,
                DeviceAttributes.start: False,
                DeviceAttributes.status: None,
                DeviceAttributes.mode: None,
                DeviceAttributes.program: None,
                DeviceAttributes.water_level: None,
                DeviceAttributes.temperature: None,
                DeviceAttributes.dehydration_speed: None,
                DeviceAttributes.wash_time: None,
                DeviceAttributes.dehydration_time: None,
                DeviceAttributes.detergent: None,
                DeviceAttributes.softener: None,
                DeviceAttributes.washing_data: bytearray([]),
                DeviceAttributes.progress: None,
                DeviceAttributes.stains: None,
                DeviceAttributes.time_remaining: None,
                DeviceAttributes.wash_time_value: None,
                DeviceAttributes.dehydration_time_value: None,
                DeviceAttributes.dirty_degree: None,
            },
        )

        # HA setters can run in a worker while the stream loop decodes status.
        # Only synchronous validation and send scheduling hold this lock.
        self._control_lock = RLock()
        self._control_epoch = 0
        self._expected_program: str | None = None
        self._pending_writes: dict[int, SendTracker] = {}
        is_v41 = any(
            self.subtype == subtype and model in (self.model, self.sn8)
            for model, subtype in V41_PROFILES
        )
        is_v66_write = not self.toshiba_protocol and any(
            self.subtype == subtype and model in (self.model, self.sn8)
            for model, subtype in V66_PROFILES
        )
        self._is_v41_profile = is_v41
        self._safe_start_only_profile = not self.toshiba_protocol and any(
            self.subtype == subtype and model in (self.model, self.sn8)
            for model, subtype in SAFE_START_ONLY_PROFILES
        )
        self._profile_programs = V41_PROGRAMS if is_v41 else {}
        self._profile_temperatures = V41_TEMPERATURES if is_v41 or is_v66_write else {}
        if self._is_v41_profile:
            self._attributes.update(dict.fromkeys(V41Attributes))
        # Frame shape alone is insufficient to authorize writes.
        is_v33_write = not self.toshiba_protocol and any(
            self.subtype == subtype and model in (self.model, self.sn8)
            for model, subtype in V33_PROFILES
        )
        self._is_db24 = self.subtype == TOSHIBA_DB24_SUBTYPE or "0000000C" in (
            self.sn8,
            self.model,
        )
        if self.toshiba_protocol and self._is_db24:
            # Expose read-only capabilities before the first cloud refresh.
            self._attributes.update(
                dict.fromkeys(
                    (
                        DeviceAttributes.door_open,
                        DeviceAttributes.remain_time_adjust,
                        DeviceAttributes.drain_filter_clean,
                        DeviceAttributes.over_capacity,
                        DeviceAttributes.tub_water_exist,
                        DeviceAttributes.error_code,
                    ),
                ),
            )
        self._controls: DBControls | None = DBControls() if is_v33_write else None
        if is_v66_write:
            self._controls = V66Controls()
            self._attributes.update(dict.fromkeys(V66_STANDBY_STATUS))
        if self._controls is not None:
            self._attributes.update(self._controls.attributes)
            self._profile_programs = self._controls.fields[
                ControlAttributes.program_control
            ].options
        if is_v41:
            profile = (
                DBProfile.v41_basic
                if self._safe_start_only_profile
                else DBProfile.v41_readonly
            )
        elif is_v66_write:
            profile = DBProfile.v66_write
        elif is_v33_write:
            profile = DBProfile.v33_write
        else:
            profile = DBProfile.legacy
        _LOGGER.debug(
            "[%s] DB profile tag=%s (model=%s, sn8=%s, subtype=%s, toshiba=%s)",
            self.device_id,
            profile,
            self.model,
            self.sn8,
            self.subtype,
            self.toshiba_protocol,
        )

    def get_parameter_options(self, attr: str) -> list[str]:
        """Return verified model options, including actual-minute time choices."""
        with self._control_lock:
            if (
                self._expected_program is not None
                and attr != ControlAttributes.program_control
            ):
                return []
            return self._controls.options(attr) if self._controls is not None else []

    def build_query(self) -> list[MessageRequest]:
        """Midea DB device build query."""
        if self.toshiba_protocol:
            return self.build_toshiba_query()
        return [MessageQuery(self._message_protocol_version)]

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea DB device process message."""
        with self._control_lock:
            self._control_epoch += 1
            return self._process_db_message(msg)

    def _process_db_message(self, msg: bytes) -> dict[str, Any]:
        """Decode and publish one report as a single operation."""
        status = self.process_toshiba_message(msg)
        if status is not None:
            return status
        message = MessageDBResponse(msg)
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        new_status = {}
        for attr in self._attributes:
            if hasattr(message, str(attr)):
                value = getattr(message, str(attr))
                # parse mode
                if attr == DeviceAttributes.mode:
                    self._attributes[DeviceAttributes.mode] = MideaDBDevice._mode.get(
                        value,
                        value,
                    )
                # parse status
                elif attr == DeviceAttributes.status:
                    self._attributes[DeviceAttributes.status] = (
                        MideaDBDevice._status.get(value, value)
                    )
                # parse dehydration_speed
                elif attr == DeviceAttributes.dehydration_speed:
                    self._attributes[DeviceAttributes.dehydration_speed] = (
                        MideaDBDevice._dehydration_speed.get(value, value)
                    )
                # parse water_level
                elif attr == DeviceAttributes.water_level:
                    self._attributes[DeviceAttributes.water_level] = (
                        MideaDBDevice._water_level.get(value, value)
                    )
                # parse program
                elif attr == DeviceAttributes.program:
                    self._attributes[DeviceAttributes.program] = (
                        self._program | self._profile_programs
                    ).get(value, value)
                # parse temperature
                elif attr == DeviceAttributes.temperature:
                    self._attributes[DeviceAttributes.temperature] = (
                        MideaDBDevice._temperature | self._profile_temperatures
                    ).get(
                        value,
                        value,
                    )
                # parse progress
                elif attr == DeviceAttributes.progress:
                    self._attributes[attr] = MideaDBDevice._progress[value]
                else:
                    self._attributes[attr] = value
                new_status[str(attr)] = self._attributes[attr]
        if self._controls is not None and hasattr(message, "washing_data"):
            if self._pending_writes:
                # The transport drops callbacks for replaced connections. A
                # report on the current stream must follow all its writes.
                self._pending_writes = {
                    epoch: tracker
                    for epoch, tracker in self._pending_writes.items()
                    if tracker.writer is None or tracker.writer is self._writer
                }
                if self._pending_writes:
                    return new_status
            controls = self._controls.update(message.body)
            self._attributes.update(controls)
            new_status.update({str(attr): value for attr, value in controls.items()})
            if ControlAttributes.program_control in controls and isinstance(
                self._controls,
                V66Controls,
            ):
                if (
                    not self._attributes[DeviceAttributes.power]
                    or controls[ControlAttributes.program_control]
                    == self._expected_program
                ):
                    self._expected_program = None
                report = decode_v41_status(message.body)
                for field in V66_STANDBY_STATUS:
                    self._attributes[field] = report[field]
                    new_status[str(field)] = report[field]
        if self._is_v41_profile:
            v41_status = (
                decode_v41_status(message.body)
                if hasattr(message, "washing_data")
                else decode_v41_consumption(message.message_type, message.body)
            )
            self._attributes.update(v41_status)
            new_status.update({str(attr): value for attr, value in v41_status.items()})
        return new_status

    def process_toshiba_frame(self, frame: ToshibaFrame) -> dict[str, Any] | None:
        """Decode the base status shared by Toshiba DB versions 24 through 33."""
        body = frame.body
        base_status = decode_toshiba_washer_status(body)
        if base_status is None:
            return None
        values: dict[DeviceAttributes, Any] = {
            DeviceAttributes.power: base_status.machine_status != 0,
            DeviceAttributes.start: (
                base_status.machine_status == TOSHIBA_WASHER_STATUS_RUNNING
            ),
            DeviceAttributes.status: self._toshiba_status.get(
                base_status.machine_status,
                base_status.machine_status,
            ),
            DeviceAttributes.mode: self._toshiba_mode.get(
                body[TOSHIBA_MODE_OFFSET],
                body[TOSHIBA_MODE_OFFSET],
            ),
            DeviceAttributes.program: TOSHIBA_PROGRAMS.get(
                body[TOSHIBA_PROGRAM_OFFSET],
                body[TOSHIBA_PROGRAM_OFFSET],
            ),
            DeviceAttributes.temperature: body[TOSHIBA_TEMPERATURE_OFFSET],
            DeviceAttributes.wash_time: base_status.wash_time,
            DeviceAttributes.dehydration_time: base_status.dehydration_time,
            DeviceAttributes.washing_data: bytearray(body),
            DeviceAttributes.time_remaining: base_status.time_remaining,
        }
        removed: dict[str, Any] = {}
        if self._controls is not None:
            self._expected_program = None
            self._profile_programs = {}
            if isinstance(self._controls, V66Controls):
                for field in V66_STANDBY_STATUS:
                    self._attributes.pop(field, None)
                    removed[str(field)] = None
            for attr in self._controls.attributes:
                self._attributes.pop(attr, None)
                removed[str(attr)] = None
            self._controls = None
        if self._is_db24:
            # T_0008_DB_24: process_detail[19], error[20:22], flags[27].
            phase = TOSHIBA_PHASES.get(body[TOSHIBA_PROCESS_DETAIL])
            flags = body[TOSHIBA_FLAGS]
            values.update(
                {
                    DeviceAttributes.progress: phase,
                    DeviceAttributes.error_code: int.from_bytes(
                        body[TOSHIBA_ERROR : TOSHIBA_ERROR + 2],
                        "little",
                    ),
                    DeviceAttributes.door_open: bool(flags & 0x01),
                    DeviceAttributes.remain_time_adjust: bool(flags & 0x02),
                    DeviceAttributes.drain_filter_clean: bool(flags & 0x04),
                    DeviceAttributes.tub_water_exist: bool(flags & 0x20),
                    DeviceAttributes.over_capacity: bool(flags & 0x40),
                },
            )
            # machine_status can stay at 0x50 across an entire cycle.
            if base_status.machine_status == TOSHIBA_POP_UP and phase:
                running = phase in {"wash", "rinse", "spin", "dry", "soft_keep"}
                values[DeviceAttributes.start] = running
                values[DeviceAttributes.status] = "running" if running else phase
        elif self._attributes[DeviceAttributes.progress] is not None:
            self._attributes[DeviceAttributes.progress] = None
            removed[str(DeviceAttributes.progress)] = None
        self._attributes.update(values)
        removed.update({str(attr): value for attr, value in values.items()})
        return removed

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Midea DB device set attribute."""
        with self._control_lock:
            self._set_db_attribute(attr, value)

    def _dispatch_control(
        self,
        command: MessageRequest,
        *,
        program: str | None = None,
    ) -> None:
        """Invalidate v66 standby state for edits and operational transitions."""
        controls = self._controls
        if not isinstance(controls, V66Controls):
            self.build_send(command)
            return
        key = ControlAttributes.parameter_controls_available
        previous = controls.body
        available = controls.attributes[key]
        self._control_epoch += 1
        epoch = self._control_epoch
        self._attributes.update(controls.suspend_edits())

        def sent(success: bool) -> None:
            with self._control_lock:
                # A pause on the stream loop can finish before an earlier
                # queued edit. Only require a program that reached the wire.
                if (
                    self._pending_writes.pop(epoch, None) is not None
                    and success
                    and program is not None
                ):
                    self._expected_program = program

        tracker = SendTracker(sent)
        self._pending_writes[epoch] = tracker
        try:
            self.build_send(command, on_sent=tracker)
        except Exception as exc:
            self._pending_writes.pop(epoch, None)
            # A synchronous missing-stream error precedes the write. A failed
            # follow-up query or a newer callback must never roll back a send.
            if isinstance(exc, SocketException) and self._control_epoch == epoch:
                controls.body = previous
                controls.attributes[key] = available
                self._attributes[key] = available
            raise

    def _set_db_attribute(self, attr: str, value: bool | float | str) -> None:
        """Validate and schedule a command against the locked snapshot."""
        if (
            self._is_v41_profile
            and not self._safe_start_only_profile
            and attr in (DeviceAttributes.power, DeviceAttributes.start)
        ):
            raise ValueWrongType("[db] v41 profile is read-only")
        self.reject_toshiba_write()
        if self._controls is not None and self._controls.supports(attr):
            # A queued status can still describe the previous cycle. Let the
            # caller retry selection, but never derive edits from that report.
            if (
                self._expected_program is not None
                and attr != ControlAttributes.program_control
            ):
                raise ValueError("Wait for standby on the selected program")
            message_set = self._controls.make_message(
                attr,
                value,
                self._message_protocol_version,
            )
            self._dispatch_control(
                message_set,
                program=str(value)
                if attr == ControlAttributes.program_control
                else None,
            )
            self.build_send(MessageQuery(self._message_protocol_version))
            return
        if not isinstance(value, bool):
            raise ValueWrongType("[db] Expected bool")
        message: MessagePower | MessageStart | None = None
        if attr == DeviceAttributes.power:
            message = MessagePower(self._message_protocol_version)
            message.power = value
            self._dispatch_control(message)
        elif attr == DeviceAttributes.start:
            if self._controls is not None and not isinstance(
                self._controls,
                V66Controls,
            ):
                # Verified v33 profile: preserve the confirmed parameters
                # instead of replaying a stale start snapshot.
                self.build_send(
                    self._controls.start_message(
                        start=value,
                        protocol_version=self._message_protocol_version,
                    ),
                )
                self.build_send(MessageQuery(self._message_protocol_version))
                return
            if self._safe_start_only_profile:
                # This identity is verified only for the Start/Pause workaround;
                # leave every reported parameter at the protocol's no-change
                # sentinel rather than replaying a possibly stale status byte.
                self.build_send(
                    safe_start_message(
                        start=value,
                        protocol_version=self._message_protocol_version,
                    ),
                )
                self.build_send(MessageQuery(self._message_protocol_version))
                return
            if (
                value
                and isinstance(self._controls, V66Controls)
                and (not self._controls.body or self._expected_program is not None)
            ):
                raise ValueError("Wait for a confirmed washer status before start")
            message = MessageStart(self._message_protocol_version)
            message.start = value
            message.washing_data = self._attributes[DeviceAttributes.washing_data]
            self._dispatch_control(message)


class MideaAppliance(MideaDBDevice):
    """Midea DB appliance."""
