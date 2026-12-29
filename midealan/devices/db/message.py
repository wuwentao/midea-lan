"""Midea DB messages and model-specific parameter encoding."""

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import ClassVar, NamedTuple

from midealan.const import DeviceType
from midealan.exceptions import ValueWrongType
from midealan.message import (
    ListTypes,
    MessageBody,
    MessageRequest,
    MessageResponse,
    MessageType,
)

MINIMUM_STATUS_LENGTH = 31
UNCHANGED = 0xFF
PARAMETER_BODY_LENGTH = 22
POWER_OFFSET = 1
STATUS_OFFSET = 2
PROGRAM_OFFSET = 4
STATUS_BODY_TYPES = (0x03, 0x04)
APPOINTMENT_TIME_OFFSET = 14
APPOINTMENT_TIME_END = 16
REMAINING_TIME_OFFSET = 17
REMAINING_TIME_END = 19
MINUTES_PER_DAY = 1440
SECONDS_PER_MINUTE = 60
START_COMMAND = 1
PAUSE_COMMAND = 0

type ControlValue = bool | int | str | None


# Write support is gated separately from shared v41 status decoding.
# Do not enable writes solely because the model has a v41 decoder.
# Protocols in wuwentao/midea-lua, lua/0xDB: T_0000_DB_33.lua,
# T_0000_DB_41.lua and T_0000_DB_12376_2023092001.lua.
PROFILE_MODEL = "38131140"
PROFILE_SUBTYPE = 13145
# Verified v33 write-control identities, as a frozenset of (model/sn8, subtype)
# pairs mirroring V41_PROFILES. Add future verified v33 models here rather than
# widening the gate; an identity here enables the complete write surface, so
# never auto-detect it.
V33_PROFILES = frozenset({(PROFILE_MODEL, PROFILE_SUBTYPE)})
# MF200DWB (#402) matches T_0000_DB_41.lua status and accepts a 22-byte
# Start/Pause command with all other fields set to 0xFF.
PROFILE_V41_MF200DWB = ("38124206", 0)
# These identities keep legacy Power and use only the no-change Start/Pause
# encoder. Neither has a verified complete parameter write profile.
SAFE_START_ONLY_PROFILES = frozenset({("38124205", 298), PROFILE_V41_MF200DWB})
PROFILE_V41_MODEL = "38132386"
PROFILE_V41_SUBTYPE = 0
# Front-load washer-dryer MF200D80WB/T-A1 (South America). Its cloud plugin
# downloads the same T_0000_DB_41.lua; status frames verified against a device.
PROFILE_V41_WASHER_DRYER_MODEL = "38123703"
PROFILE_V41_WASHER_DRYER_SUBTYPE = 16695
# Washer-dryer MD10L7PRO (China, Meiju). Its cloud download returns the same
# T_0000_DB_41.lua, so it reuses the v41 read-only decode and program maps.
PROFILE_V41_MD10L7PRO_MODEL = "38131780"
PROFILE_V41_MD10L7PRO_SUBTYPE = 13914
# TD100MS93ILZ uses Meiju T_0000_DB_12376_2023092001.lua (VALUE_VERSION 66).
# The SmartHome v41 preset lacks the subcycle and fresh-air timer fields.
V66_PROFILES = frozenset({("38130798", 12376)})
V41_PROFILES = frozenset(
    {
        PROFILE_V41_MF200DWB,
        (PROFILE_V41_MODEL, PROFILE_V41_SUBTYPE),
        (PROFILE_V41_WASHER_DRYER_MODEL, PROFILE_V41_WASHER_DRYER_SUBTYPE),
        (PROFILE_V41_MD10L7PRO_MODEL, PROFILE_V41_MD10L7PRO_SUBTYPE),
    },
)
STATUS_IDLE = 0
STATUS_STANDBY = 1
STATUS_END = 4
TEMPERATURE_OFFSET = 7
SPIN_SPEED_OFFSET = 8
WATER_LEVEL_OFFSET = 5
DETERGENT_OFFSET = 11
MODE_OFFSET = 3
NORMAL_MODE = 0
RINSE_OFFSET = 6
NIBBLE_SHIFT = 4
KEEP_DRYER_NIBBLE = 0x0F
WASH_REQUEST_OFFSET = 9
SPIN_REQUEST_OFFSET = 10
WASH_MINUTES_OFFSET = 27
SPIN_MINUTES_OFFSET = 28
MINUTE_SENTINEL = 254
# Request codes select adjustments to the program's default, not minutes.
# Mixed wash reports 42/45/50/55/60 minutes cold, but 11/14/19/24/29 at 30 C;
# derive that default from the current request and actual-minute report.
WASH_MINUTE_OFFSETS = (0, 5, 10, 15, -3)
# Measured 8/9/10/11/12-minute spin options map to request codes 3/4/0/1/2.
SPIN_MINUTE_OFFSETS = (0, 1, 2, -2, -1)
FRESH_STATUS_LENGTH = 56
# Forget-free is fresh_anion_switch, not the legacy wind_dispel flag.
FRESH_REPORT_OFFSET = 55
FRESH_REPORT_MASK = 0x20
FRESH_BODY_LENGTH = 54
V2_CONTROL_OFFSET = 22
V2_CONTROL_VERSION = 2
FRESH_CONTROL_OFFSET = 24
FRESH_OFF = 0x3F
FRESH_ON = 0x7F
BASIC_PARAMETER_START = 3
BASIC_PARAMETER_END = 16
CLOUD_PROGRAM_START = 36
CLOUD_PROGRAM_END = 38
STATUS_DELAY = 6
STATUS_DELAY_PAUSE = 8
APPOINTMENT_REPORT_OFFSET = 13
APPOINTMENT_REPORT_MASK = 0x02
APPOINTMENT_CONTROL_OFFSET = 35
APPOINTMENT_OFF = 0xF3
APPOINTMENT_ON = 0xF7
# Start/pause control byte. The verified v33 washer reports its packed function
# flags (e.g. the quick/speedy bit) at this offset; a start command must carry
# the current flags back unchanged, so the appliance keeps the confirmed
# spin/time parameters instead of restoring a stale start snapshot.
FUNCTION_FLAGS_OFFSET = 13
RUNNING_STATUSES = (2, 6)

# DB v41 read-only status fields, named after T_0000_DB_41.lua
# (updateGlobalPropertyValueByByte / assembleJsonByGlobalProperty).
# The Lua decoder reads them from dataType 0202, 0303 and 0404 bodies.
V41_STATUS_BODY_TYPES = (0x02, 0x03, 0x04)
V41_DRYER_OFFSET = 6  # low nibble: dryer, high nibble: soakCount
V41_DRYER_MASK = 0x0F
V41_SOAK_COUNT_MASK = 0xF0
V41_FUNCTION_OFFSET = 13  # byte13
V41_SPEEDY_MASK = 0x08
V41_LOCK_MASK = 0x20
V41_ERROR_CODE_OFFSET = 24
V41_WASH_OPTION_OFFSET = 25  # byte25
V41_BEFOREHAND_WASH_MASK = 0x01
V41_STEAM_WASH_MASK = 0x10
V41_CARE_OPTION_OFFSET = 29  # byte29
V41_ADD_RINSE_MASK = 0x04
V41_WIND_DISPEL_MASK = 0x40
V41_DEVICE_FLAG_OFFSET = 31  # byte31, absent from 31-byte status bodies
V41_REMOTE_CONTROL_MASK = 0x04
# dataType 0405: per-cycle report sent with the end status.
V41_CONSUMPTION_LENGTH = 5
V41_WATER_CONSUMPTION_OFFSET = 1
V41_POWER_CONSUMPTION_OFFSET = 3
# wash_count is not decoded by T_0000_DB_41.lua; the official app plugin for
# 0xDB reads it from the same 0405 report (bit offset 120, 16 bits).
V41_WASH_COUNT_OFFSET = 5
V41_WASH_COUNT_END = 7


class DBProfile(StrEnum):
    """Tag identifying which protocol profile a washer was recognized as."""

    legacy = "legacy"
    v33_write = "v33-write"
    v66_write = "v66-write"
    v41_basic = "v41-basic"
    v41_readonly = "v41-readonly"


class ControlAttributes(StrEnum):
    """Additional washer controls, separate from legacy sensor keys."""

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
    appointment_control_supported = "appointment_control_supported"
    appointment_controls_available = "appointment_controls_available"
    appointment = "appointment"
    appointment_finish = "appointment_finish"


class V41Attributes(StrEnum):
    """Read-only DB v41 status fields, named after T_0000_DB_41.lua keys."""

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


type V41Status = dict[V41Attributes, bool | int]


class ParameterField(NamedTuple):
    """Body offset and the verified raw-code to option-label mapping."""

    offset: int
    options: dict[int, str]


PROGRAMS = {
    31: "water_mixed_wash",
    2: "fast_wash",
    9: "single_dehytration",
    10: "rinsing_dehydration",
    23: "fast_wash_30",
    11: "big",
    100: "tub_clean",
    163: "deep_tub_clean",
    15: "down_jacket",
    30: "new_water_cotton",
    20: "baby_clothes",
    24: "shirt",
    103: "wool",
    34: "water_underwear",
    56: "silk",
    62: "jacket",
    55: "new_clothes_wash",
    54: "jean",
    32: "water_fiber",
    36: "water_eco",
    25: "water_intelligent",
    26: "water_steep",
    97: "water_cold_wash",
    6: "sterilization_wash",
    99: "water_remove_mite_wash",
    112: "disinfection_wash",
    132: "stain_wash",
    8: "sport_clothes",
    147: "yoga",
    145: "quick_drying_clothes",
}

V41_PROGRAMS = {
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
    0x0D: "underwear",
    0x0E: "outdoor",
    0x0F: "down_jacket",
    0x10: "color",
    0x11: "intelligent",
    0x12: "quick_wash",
    0x13: "kids",
    0x14: "water_cotton",
    0x15: "air_wash",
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
    0x50: "diy0",
    0x51: "diy1",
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
    0x6F: "greatwaves",
    0x70: "sterilize_wash",
    0x71: "wash45",
    0x72: "quick12",
    0x73: "bulky",
    0x74: "whites",
    0x75: "towels",
    0x76: "delicates",
    0x77: "drum_clean",
    0x80: "wash_and_dry",
    0x81: "auto_dry",
    0x82: "time_dry",
    0xFE: "love",
}

# Both v41 and v66 map 0x08 to 90 C and 0x09 to 50 C.
V41_TEMPERATURES = {
    0x08: "90",
    0x09: "50",
}

TOSHIBA_PROGRAMS = {
    0x00: "none",
    0x01: "standard",
    0x02: "tub_clean",
    0x03: "fast",
    0x04: "careful",
    0x05: "sixty_wash",
    0x06: "blanket",
    0x07: "delicate",
    0x08: "tub_clean_dry",
    0x09: "memory",
    0x0A: "sterilization",
    0x0B: "mute",
    0x0C: "soft",
    0x0D: "delicate_dryer",
    0x0E: "soak",
    0x0F: "odor_eliminating",
    0x10: "empty",
    0x11: "degerm",
    0x12: "auto_care",
    0x13: "auto_twice_wash",
    0x14: "prewash_plus",
    0x15: "uv_wash_and_dry",
    0x16: "uv_dry_with_rotation",
    0x17: "uv_dry_without_rotation",
    0x18: "forty_five_wash",
    0x1C: "fragrant_and_delicate",
    0x1D: "tick_extermination",
    0x1E: "pollen",
    0x21: "app_course_1",
    0x22: "app_course_2",
    0x23: "app_course_3",
    0x24: "app_course",
    0x25: "uv_wash",
    0x26: "uv_without_rotation",
    0x27: "uv_with_rotation",
    0x28: "uv_deodorize_without_rotation",
    0x29: "uv_deodorize_with_rotation",
    0x30: "60_tub_clean",
    0x32: "tub_clean_wash_dry",
    0x36: "tub_clean_2",
    0x37: "tub_clean_tub_dry",
    0x38: "tub_dry",
    0x3A: "wrinkle_care",
    0x3B: "60_tub_clean_2",
    0x51: "sheets",
    0x52: "lace_curtain",
    0x53: "towel",
    0x54: "fleece",
    0x55: "school_uniform_or_washable",
    0x56: "slacks_skirt",
    0x57: "jeans",
    0x58: "cap",
    0x59: "down_jacket",
    0x5A: "bet_putt",
    0x5B: "functional_underwear",
    0x5C: "reusable_bag",
    0x5D: "duvet",
    0x5E: "t_shirt_recovery",
    0x5F: "sports_wear",
    0x81: "light_dirt",
    0x82: "wash_thoroughly_and_rinse",
    0x83: "quick_wash_and_dry",
    0x84: "yellowing_off",
    0x85: "disinfection_clothing",
    0x86: "keep_water_temperature",
    0x87: "prewash",
    0x88: "tick_care",
    0x91: "super_concentrated_soak",
    0x92: "no_rinse_and_delicate",
    0x93: "t_shirt_recovery_pro",
    0xA0: "customize",
}

TIME_FIELDS = {
    ControlAttributes.wash_time_control: (
        WASH_REQUEST_OFFSET,
        WASH_MINUTES_OFFSET,
        WASH_MINUTE_OFFSETS,
    ),
    ControlAttributes.spin_time_control: (
        SPIN_REQUEST_OFFSET,
        SPIN_MINUTES_OFFSET,
        SPIN_MINUTE_OFFSETS,
    ),
}


APPOINTMENT_ATTRIBUTES = (
    ControlAttributes.appointment,
    ControlAttributes.appointment_finish,
)


def decode_v41_status(body: bytearray) -> V41Status:
    """Decode v41-only fields of a full status body (dataType 0202/0303/0404)."""
    if len(body) < MINIMUM_STATUS_LENGTH or body[0] not in V41_STATUS_BODY_TYPES:
        return {}
    function = body[V41_FUNCTION_OFFSET]
    wash_option = body[V41_WASH_OPTION_OFFSET]
    care_option = body[V41_CARE_OPTION_OFFSET]
    status: V41Status = {
        # Drying level and soak count share one byte in the Lua decoder.
        V41Attributes.dryer: body[V41_DRYER_OFFSET] & V41_DRYER_MASK,
        V41Attributes.soak_count: (body[V41_DRYER_OFFSET] & V41_SOAK_COUNT_MASK)
        >> NIBBLE_SHIFT,
        V41Attributes.speedy: bool(function & V41_SPEEDY_MASK),
        V41Attributes.lock: bool(function & V41_LOCK_MASK),
        # appointment_time is a little-endian minute count (bytes 14-15).
        V41Attributes.appointment_time: int.from_bytes(
            body[APPOINTMENT_TIME_OFFSET:APPOINTMENT_TIME_END],
            "little",
        ),
        V41Attributes.error_code: body[V41_ERROR_CODE_OFFSET],
        V41Attributes.beforehand_wash: bool(wash_option & V41_BEFOREHAND_WASH_MASK),
        V41Attributes.steam_wash: bool(wash_option & V41_STEAM_WASH_MASK),
        V41Attributes.add_rinse: bool(care_option & V41_ADD_RINSE_MASK),
        # wind_dispel is the post-cycle fresh-air (anti-odour) option.
        V41Attributes.wind_dispel: bool(care_option & V41_WIND_DISPEL_MASK),
    }
    if len(body) > V41_DEVICE_FLAG_OFFSET:
        status[V41Attributes.remote_control_flag] = bool(
            body[V41_DEVICE_FLAG_OFFSET] & V41_REMOTE_CONTROL_MASK,
        )
    return status


def decode_v41_consumption(message_type: MessageType, body: bytearray) -> V41Status:
    """Decode the v41 end-of-cycle report (dataType 0405) as raw Lua counters."""
    if (
        message_type != MessageType.notify1
        or len(body) < V41_CONSUMPTION_LENGTH
        or body[0] != ListTypes.X05
    ):
        return {}
    report: V41Status = {
        V41Attributes.water_consumption: int.from_bytes(
            body[V41_WATER_CONSUMPTION_OFFSET:V41_POWER_CONSUMPTION_OFFSET],
            "little",
        ),
        V41Attributes.power_consumption: int.from_bytes(
            body[V41_POWER_CONSUMPTION_OFFSET:V41_CONSUMPTION_LENGTH],
            "little",
        ),
    }
    if len(body) >= V41_WASH_COUNT_END:
        report[V41Attributes.wash_count] = int.from_bytes(
            body[V41_WASH_COUNT_OFFSET:V41_WASH_COUNT_END],
            "little",
        )
    return report


def parameter_body(length: int = PARAMETER_BODY_LENGTH) -> bytearray:
    """Build a no-change body, including no change to power and start."""
    return bytearray([ListTypes.X02] + [UNCHANGED] * (length - 1))


def option_label(value: bool | float | str) -> str:
    """Normalize integer option values without accepting booleans as numbers."""
    if isinstance(value, bool):
        raise ValueWrongType("Laundry select parameters require an option, not bool")
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


class MessageDBBase(MessageRequest):
    """DB message base."""

    def __init__(
        self,
        protocol_version: int,
        message_type: MessageType,
        body_type: ListTypes,
    ) -> None:
        """Initialize DB message base."""
        super().__init__(
            device_type=DeviceType.DB,
            protocol_version=protocol_version,
            message_type=message_type,
            body_type=body_type,
        )

    @property
    def _body(self) -> bytearray:
        raise NotImplementedError


class MessageQuery(MessageDBBase):
    """DB message query."""

    def __init__(self, protocol_version: int) -> None:
        """Initialize DB message query."""
        super().__init__(
            protocol_version=protocol_version,
            message_type=MessageType.query,
            body_type=ListTypes.X03,
        )

    @property
    def _body(self) -> bytearray:
        return bytearray([])


class MessagePower(MessageDBBase):
    """DB message power."""

    def __init__(self, protocol_version: int) -> None:
        """Initialize DB message power."""
        super().__init__(
            protocol_version=protocol_version,
            message_type=MessageType.set,
            body_type=ListTypes.X02,
        )
        self.power = False

    @property
    def _body(self) -> bytearray:
        power = 0x01 if self.power else 0x00
        return bytearray(
            [
                power,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
                0xFF,
            ],
        )


class MessageStart(MessageDBBase):
    """DB message start."""

    def __init__(self, protocol_version: int) -> None:
        """Initialize DB message start."""
        super().__init__(
            protocol_version=protocol_version,
            message_type=MessageType.set,
            body_type=ListTypes.X02,
        )
        self.start = False
        self.washing_data = bytearray([])

    @property
    def _body(self) -> bytearray:
        if self.start:  # Pause
            return bytearray([0xFF, 0x01]) + self.washing_data
        # Pause
        return bytearray([0xFF, 0x00])


class DBGeneralMessageBody(MessageBody):
    """DB message general body."""

    def __init__(self, body: bytearray) -> None:
        """Initialize DB message general body."""
        super().__init__(body)
        self.power = body[1] > 0
        self.start = body[STATUS_OFFSET] in RUNNING_STATUSES
        self.washing_data = body[3:16]
        self.status = body[2]
        self.mode = body[3]
        self.program = body[4]
        self.water_level = body[5]
        self.temperature = body[7]
        self.dehydration_speed = body[8]
        self.wash_time = body[9]
        self.dehydration_time = body[10]
        self.detergent = body[11]
        self.softener = body[12]
        self.progress = 0
        # progress
        for i in range(7):
            if (body[16] & (1 << i)) > 0:
                self.progress = i + 1
                break
        self.stains = body[26]
        self.wash_time_value = body[27]
        self.dehydration_time_value = body[28]
        self.dirty_degree = body[30]
        self.time_remaining: float | None = None
        if self.power:
            self.time_remaining = body[17] + (body[18] << 8)


class MessageDBResponse(MessageResponse):
    """DB message response."""

    def __init__(self, message: bytes) -> None:
        """Initialize DB message response."""
        super().__init__(bytearray(message))
        if (
            len(super().body) >= MINIMUM_STATUS_LENGTH
            and super().body[1] in (0, 1)
            and (
                self.message_type in [MessageType.query, MessageType.set]
                or (
                    self.message_type == MessageType.notify1
                    and self.body_type == ListTypes.X04
                )
            )
        ):
            self.set_body(DBGeneralMessageBody(super().body))
        self.set_attr()


class MessageParameters(MessageDBBase):
    """Frame a complete parameter body without appending a message ID."""

    def __init__(self, protocol_version: int, body: bytearray) -> None:
        """Copy the body; normal transport supplies header and checksum."""
        super().__init__(protocol_version, MessageType.set, ListTypes.X02)
        self._parameters = body[1:]

    @property
    def _body(self) -> bytearray:
        """Return parameters following the body type byte."""
        return self._parameters


class DBControls:
    """Decode confirmed washer parameters and validate complete commands."""

    reservations = True
    device_type = DeviceType.DB
    minimum_status_length = MINIMUM_STATUS_LENGTH
    editable_statuses: tuple[int, ...] = (STATUS_IDLE, STATUS_STANDBY, STATUS_END)
    appointment_statuses = (STATUS_DELAY, STATUS_DELAY_PAUSE)
    fields: ClassVar[dict[ControlAttributes, ParameterField]] = {
        ControlAttributes.program_control: ParameterField(PROGRAM_OFFSET, PROGRAMS),
        ControlAttributes.temperature_control: ParameterField(
            TEMPERATURE_OFFSET,
            {1: "cold", 2: "20", 3: "30", 4: "40", 5: "60", 6: "95"},
        ),
        ControlAttributes.spin_speed_control: ParameterField(
            SPIN_SPEED_OFFSET,
            {0: "0", 1: "400", 2: "600", 3: "800", 4: "1000", 5: "1200", 6: "1400"},
        ),
        ControlAttributes.water_level_control: ParameterField(
            WATER_LEVEL_OFFSET,
            {5: "auto", 1: "l1", 2: "l2", 3: "l3", 4: "l4"},
        ),
        ControlAttributes.detergent_control: ParameterField(
            DETERGENT_OFFSET,
            {4: "smart", 0: "off", 1: "l1", 2: "l2", 3: "l3", 5: "l4"},
        ),
        ControlAttributes.rinse_count: ParameterField(
            RINSE_OFFSET,
            {1: "1", 2: "2", 3: "3", 4: "4"},
        ),
    }
    attribute_keys = (
        *fields,
        ControlAttributes.wash_time_control,
        ControlAttributes.spin_time_control,
        ControlAttributes.forget_free,
    )

    def __init__(self) -> None:
        """Start without a fabricated parameter or operational state."""
        self.body = b""
        self.attributes: dict[ControlAttributes, ControlValue] = dict.fromkeys(
            self.attribute_keys,
        )
        self.attributes[ControlAttributes.parameter_control_supported] = True
        self.attributes[ControlAttributes.parameter_controls_available] = False
        if self.reservations:
            self.attributes.update(dict.fromkeys(APPOINTMENT_ATTRIBUTES))
            self.attributes[ControlAttributes.appointment_control_supported] = True
            self.attributes[ControlAttributes.appointment_controls_available] = False

    def supports(self, attr: str) -> bool:
        """Return whether an attribute is a writable parameter."""
        return attr in self.attribute_keys or (
            self.reservations and attr in APPOINTMENT_ATTRIBUTES
        )

    def update(self, body: bytearray) -> dict[ControlAttributes, ControlValue]:
        """Replace the snapshot only from complete status/query bodies."""
        if len(body) < self.minimum_status_length or body[0] not in STATUS_BODY_TYPES:
            return {}
        self.body = bytes(body)
        self.attributes.update(dict.fromkeys(self.attribute_keys))
        self.attributes.update(self.decode())
        self.attributes[ControlAttributes.parameter_controls_available] = (
            self.is_editable()
        )
        if self.reservations:
            self.attributes.update(self.decode_appointment())
            self.attributes[ControlAttributes.appointment_controls_available] = (
                self.appointment_available()
            )
        return dict(self.attributes)

    def _appointment_available(self) -> bool:
        """Allow reservation changes in standby or an existing reservation only."""
        # A queued reservation blocks ordinary parameter writes, but its
        # deadline and cancellation must remain independently editable.
        return bool(
            self.body
            and self.body[POWER_OFFSET] == 1
            and (
                self.is_editable()
                or (
                    self.body[STATUS_OFFSET] in self.appointment_statuses
                    and self.appointment_enabled() is True
                )
            ),
        )

    def remaining_minutes(self) -> int:
        """Read the verified profile's little-endian program duration in minutes."""
        return int.from_bytes(
            self.body[REMAINING_TIME_OFFSET:REMAINING_TIME_END],
            "little",
        )

    def decode_appointment(self) -> dict[ControlAttributes, ControlValue]:
        """Report a completion estimate only while a valid reservation is present."""
        enabled = self.appointment_enabled()
        wait = int.from_bytes(
            self.body[APPOINTMENT_TIME_OFFSET:APPOINTMENT_TIME_END],
            "little",
        )
        finish = None
        if enabled and 0 < wait < MINUTES_PER_DAY and self.remaining_minutes() > 0:
            finish = (
                datetime.now(UTC).replace(second=0, microsecond=0)
                + timedelta(minutes=wait + self.remaining_minutes())
            ).isoformat()
        return {
            ControlAttributes.appointment: enabled,
            ControlAttributes.appointment_finish: finish,
        }

    def appointment_message(
        self,
        key: ControlAttributes,
        value: bool | float | str,
    ) -> bytearray:
        """Register a future cycle or explicitly pause and cancel a reservation."""
        if not self.appointment_available():
            raise ValueError("Keep the appliance in standby or an existing reservation")
        if key == ControlAttributes.appointment:
            if value is not False:
                raise ValueError(
                    "Use appointment_finish to reserve; appointment=false to cancel",
                )
            return self.encode_appointment(enabled=False, wait=0)
        if not isinstance(value, str):
            raise ValueWrongType(
                "Completion time requires an ISO datetime with timezone",
            )
        target = datetime.fromisoformat(value)
        if target.tzinfo is None or target.second or target.microsecond:
            raise ValueError("Completion time requires a timezone and whole minutes")
        now = datetime.now(UTC)
        if not now < target <= now + timedelta(days=1):
            raise ValueError("Completion time must be within the next 24 hours")
        duration = self.remaining_minutes()
        wait = (
            int(target.timestamp() // SECONDS_PER_MINUTE)
            - int(
                now.timestamp() // SECONDS_PER_MINUTE,
            )
            - duration
        )
        if not 0 < duration < MINUTES_PER_DAY or not 0 < wait < MINUTES_PER_DAY:
            raise ValueError(
                "Completion time must leave a positive wait before the program starts",
            )
        return self.encode_appointment(enabled=True, wait=wait)

    def _is_editable(self) -> bool:
        """Return whether the latest real status permits parameter editing."""
        return bool(
            self.body
            and self.body[POWER_OFFSET] == 1
            and self.body[STATUS_OFFSET] in self.editable_statuses,
        )

    def _decode(self) -> dict[ControlAttributes, ControlValue]:
        """Read only verified codes; unsupported fields remain absent."""
        return {
            attr: field.options.get(self.body[field.offset])
            for attr, field in self.fields.items()
        }

    def _options(self, attr: str) -> list[str]:
        """List verified options for the currently supported parameter."""
        key = ControlAttributes(attr)
        if key not in self.fields or (
            key != ControlAttributes.program_control
            and self.attributes.get(key) is None
        ):
            return []
        return list(self.fields[key].options.values())

    def make_message(
        self,
        attr: str,
        value: bool | float | str,
        protocol_version: int,
    ) -> MessageParameters:
        """Validate current state and return a frame without optimistic updates."""
        key = ControlAttributes(attr)
        if self.reservations and key in APPOINTMENT_ATTRIBUTES:
            return MessageParameters(
                protocol_version,
                self.appointment_message(key, value),
            )
        if not self.is_editable():
            raise ValueError("Keep the appliance powered on and in standby")
        if (
            key != ControlAttributes.program_control
            and self.attributes.get(key) is None
        ):
            raise ValueError("This parameter is unavailable in the current program")
        return MessageParameters(
            protocol_version,
            self.encode(key, value),
        )

    def start_message(self, *, start: bool, protocol_version: int) -> MessageParameters:
        """Start or pause without overwriting the confirmed spin/time parameters.

        The legacy start command replayed a 13-byte status snapshot
        (MessageStart.washing_data), which on this washer restored the
        program-default spin speed and minutes instead of the parameters the
        user had just confirmed. Send a no-change parameter body that only
        sets the start/pause status and carries the current function flags
        (byte 13) back unchanged, so the appliance keeps its current state.
        """
        if not self.body:
            raise ValueError("Keep the appliance powered on before start")
        return safe_start_message(
            start=start,
            protocol_version=protocol_version,
            function_flags=self.body[FUNCTION_FLAGS_OFFSET],
        )

    def _encode(self, attr: ControlAttributes, value: bool | float | str) -> bytearray:
        """Encode a verified select option, preserving all other fields."""
        label = option_label(value)
        if label not in self.options(attr):
            raise ValueError(f"Unsupported laundry option: {label}")
        field = self.fields[attr]
        code = next(code for code, option in field.options.items() if option == label)
        body = parameter_body()
        body[field.offset] = code
        return body

    def is_editable(self) -> bool:
        """Only edit a standby washer in normal operating mode."""
        return self._is_editable() and self.body[MODE_OFFSET] == NORMAL_MODE

    def appointment_enabled(self) -> bool:
        """Read the washer's single-bit reservation flag."""
        return bool(self.body[APPOINTMENT_REPORT_OFFSET] & APPOINTMENT_REPORT_MASK)

    def appointment_available(self) -> bool:
        """Require the V2 cloud-cycle fields and normal operating mode."""
        return (
            self._appointment_available()
            and len(self.body) >= CLOUD_PROGRAM_END
            and self.body[MODE_OFFSET] == NORMAL_MODE
        )

    def encode_appointment(self, *, enabled: bool, wait: int) -> bytearray:
        """Register/cancel atomically, preserving the complete cloud program."""
        # Cancellation must pause AND clear the flag/wait in the same command:
        # clearing only the wait could start the selected cycle immediately.
        # V2 needs both the legacy flag and the byte-35 control field below.
        body = parameter_body(FRESH_BODY_LENGTH)
        body[BASIC_PARAMETER_START:BASIC_PARAMETER_END] = self.body[
            BASIC_PARAMETER_START:BASIC_PARAMETER_END
        ]
        body[STATUS_OFFSET] = START_COMMAND if enabled else PAUSE_COMMAND
        body[APPOINTMENT_REPORT_OFFSET] = self.body[
            APPOINTMENT_REPORT_OFFSET
        ] & ~APPOINTMENT_REPORT_MASK | (APPOINTMENT_REPORT_MASK if enabled else 0)
        body[APPOINTMENT_TIME_OFFSET:APPOINTMENT_TIME_END] = wait.to_bytes(
            APPOINTMENT_TIME_END - APPOINTMENT_TIME_OFFSET,
            "little",
        )
        body[V2_CONTROL_OFFSET] = V2_CONTROL_VERSION
        body[APPOINTMENT_CONTROL_OFFSET] = (
            APPOINTMENT_ON if enabled else APPOINTMENT_OFF
        )
        # FF is not "unchanged" for these selectors: preserve the real report
        # to avoid resetting the selected program's temperature/time presets.
        body[CLOUD_PROGRAM_START:CLOUD_PROGRAM_END] = self.body[
            CLOUD_PROGRAM_START:CLOUD_PROGRAM_END
        ]
        return body

    def minute_codes(self, attr: ControlAttributes) -> dict[str, int]:
        """Calculate options from effective minutes and the request level."""
        if not self.body:
            return {}
        request_offset, minutes_offset, offsets = TIME_FIELDS[attr]
        request, actual = self.body[request_offset], self.body[minutes_offset]
        if request >= len(offsets) or not 0 < actual < MINUTE_SENTINEL:
            return {}
        base = actual - offsets[request]
        if base + min(offsets) <= 0:
            return {}
        return {
            str(base + offsets[code]): code
            for code in sorted(range(len(offsets)), key=lambda code: offsets[code])
            if 0 < base + offsets[code] < MINUTE_SENTINEL
        }

    def decode(self) -> dict[ControlAttributes, ControlValue]:
        """Keep unsupported fields unknown and request codes separate from minutes."""
        values = self._decode()
        values[ControlAttributes.rinse_count] = self.fields[
            ControlAttributes.rinse_count
        ].options.get(self.body[RINSE_OFFSET] >> NIBBLE_SHIFT)
        for attr, (_, minutes_offset, _) in TIME_FIELDS.items():
            values[attr] = (
                str(self.body[minutes_offset]) if self.minute_codes(attr) else None
            )
        values[ControlAttributes.forget_free] = (
            bool(self.body[FRESH_REPORT_OFFSET] & FRESH_REPORT_MASK)
            if len(self.body) >= FRESH_STATUS_LENGTH
            else None
        )
        return values

    def options(self, attr: str) -> list[str]:
        """Return dynamic actual-minute options where the report supports them."""
        key = ControlAttributes(attr)
        if key in TIME_FIELDS:
            return list(self.minute_codes(key))
        return self._options(attr)

    def encode(self, attr: ControlAttributes, value: bool | float | str) -> bytearray:
        """Write one parameter without powering or starting the appliance."""
        if attr == ControlAttributes.forget_free:
            return self.encode_fresh(value)
        if attr in TIME_FIELDS:
            codes = self.minute_codes(attr)
            label = option_label(value)
            if label not in codes:
                raise ValueError(f"Unsupported time for the current program: {label}")
            body = parameter_body()
            body[TIME_FIELDS[attr][0]] = codes[label]
            return body
        body = self._encode(attr, value)
        if attr == ControlAttributes.rinse_count:
            # Only the upper nibble is rinse count; F preserves the drying flag.
            body[RINSE_OFFSET] = body[RINSE_OFFSET] << NIBBLE_SHIFT | KEEP_DRYER_NIBBLE
        return body

    def encode_fresh(self, value: bool | float | str) -> bytearray:
        """Use fresh_anion_switch, retaining complete parameters and cloud cycle."""
        # The full V2 frame preserves basic parameters and cloud selectors.
        # On-device toggles retained both default and custom 60/12-minute
        # wash/spin selections; verification never executed a washing cycle.
        if not isinstance(value, bool):
            raise ValueWrongType("Forget-free requires bool")
        body = parameter_body(FRESH_BODY_LENGTH)
        body[BASIC_PARAMETER_START:BASIC_PARAMETER_END] = self.body[
            BASIC_PARAMETER_START:BASIC_PARAMETER_END
        ]
        body[V2_CONTROL_OFFSET] = V2_CONTROL_VERSION
        body[FRESH_CONTROL_OFFSET] = FRESH_ON if value else FRESH_OFF
        # Unlike ordinary parameter bytes, FF here changes the selected cycle
        # and resets temperature/time defaults on this model.
        body[CLOUD_PROGRAM_START:CLOUD_PROGRAM_END] = self.body[
            CLOUD_PROGRAM_START:CLOUD_PROGRAM_END
        ]
        return body


def safe_start_message(
    *,
    start: bool,
    protocol_version: int,
    function_flags: int | None = None,
) -> MessageParameters:
    """Start or pause without replaying the washer's parameter snapshot.

    DB Lua profiles use 0xFF as the no-change sentinel. Replaying the 13-byte
    status slice used by ``MessageStart`` turns status and feature bits into a
    new parameter command (the failure reported in midea_ac_lan#703). The
    verified v33 profile may preserve its packed function byte; a start-only
    profile leaves that byte unchanged as well by retaining the 0xFF sentinel.
    """
    parameters = parameter_body()
    parameters[STATUS_OFFSET] = START_COMMAND if start else PAUSE_COMMAND
    if function_flags is not None:
        parameters[FUNCTION_FLAGS_OFFSET] = function_flags
    return MessageParameters(protocol_version, parameters)


# T_0000_DB_12376_2023092001.lua: bodyBytes[6] packs soakCount and dryer, [12] is
# softener and [17] is stains (messageBytes[26] on status). The V2
# cloud_cycle and fresh_air_time offsets below are model-specific and
# verified by querying the TD100MS93ILZ after each standby command.
AIR_WASH = 21
SOFTENER_OFFSET = 12
STAINS_REQUEST = 17
STAINS_REPORT = 26
FRESH_TIME_REQUEST = 26
FRESH_TIME_REPORT = 58
FRESH_HOURS = ("2", "4", "6", "8")
DRYER_KEEP_RINSES = 0xF0
NO_FRESH = (21, 22, 56, 100, 103, 163)
SPIN_STEPS = (0, 1, 2, 3, 4)

AIR_PROGRAMS = {
    99: "air_down",
    94: "air_deodorize",
    96: "air_suit",
    101: "air_wool_coat",
    103: "air_mink",
    104: "air_towels",
    105: "air_chiffon",
    106: "air_fur",
    107: "air_bedding",
    108: "air_silk_quilt",
    109: "air_pajamas",
    111: "air_baby",
    112: "air_jacket",
    113: "air_toys",
    97: "air_cotton",
    95: "air_shirt",
    102: "air_silk",
    98: "air_wool",
}
STAINS = {
    83: "sauce",
    84: "makeup",
    85: "fruit",
    96: "milk",
    80: "tea",
    6: "wine",
    1: "grass",
    2: "mud",
    3: "blood",
    5: "coffee",
    7: "sweat",
    81: "oil",
    82: "ketchup",
    86: "marker",
    87: "dragon_fruit",
    88: "bean_paste",
    89: "pastel",
    97: "egg",
    98: "curry",
    99: "strawberry",
    100: "hot_pot",
    101: "chili",
    102: "watermelon",
    103: "carrot",
    104: "iodine",
    94: "cola",
    95: "vinegar",
    90: "milk_tea",
    91: "urine",
    92: "baby_food",
}
DRYING = {
    0: "off",
    3: "auto_low",
    1: "auto_high",
    4: "30",
    5: "60",
    6: "90",
    7: "120",
    11: "180",
}
SOFTENER = {1: "smart", 0: "off", 2: "l1", 3: "l2", 4: "l3", 5: "l4"}
EXTRA_PROGRAMS = {
    22: "single_drying",
    37: "wash_drying_60",
    164: "blue_oxygen",
    131: "whites",
    134: "color_protect",
    50: "water_outdoor",
}


class Cycle(NamedTuple):
    """Allowed wire codes, with minute deltas from the lowest wash setting."""

    temperatures: tuple[int, ...] = ()
    speeds: tuple[int, ...] = (0, 1, 2, 3, 4, 5, 6)
    rinses: tuple[int, ...] = (1, 2, 3, 4)
    levels: tuple[int, ...] = (5, 1, 2, 3, 4)
    detergent: tuple[int, ...] = (4, 0, 1, 2, 3, 5)
    softener: tuple[int, ...] = tuple(SOFTENER)
    drying: tuple[int, ...] = ()
    stains: tuple[int, ...] = ()
    wash_steps: tuple[int, ...] = ()
    spin: bool = True


BASIC_STAINS = (0, 83, 85, 84)
MIXED_STEPS = (0, 3, 8, 13, 18)
FIVE_MINUTE_STEPS = (0, 5, 10, 15, 20)
QUICK_STEPS = (0, 1, 3, 5, 6)
# The TD100 reports a zero-based level. In contrast with v33, each
# cycle has its own wash duration increments, even at the same temperature.
CYCLES = {
    # water_mixed_wash
    31: Cycle(
        temperatures=(1, 2, 3, 4, 5, 6),
        drying=tuple(DRYING),
        stains=BASIC_STAINS,
        wash_steps=MIXED_STEPS,
    ),
    # fast_wash
    2: Cycle(
        temperatures=(1, 2, 3, 4),
        speeds=(0, 1, 2, 3),
        levels=(1, 2, 3, 4),
        drying=(0, 3, 1, 4, 5, 6),
        wash_steps=QUICK_STEPS,
        spin=False,
    ),
    # single_dehytration
    9: Cycle(rinses=(), levels=(), detergent=(), softener=()),
    # single_drying
    22: Cycle(
        speeds=(0, 3, 4, 5, 6),
        rinses=(),
        levels=(),
        detergent=(),
        softener=(),
        drying=(3, 1, 4, 5, 6, 7, 11),
        spin=False,
    ),
    # rinsing_dehydration
    10: Cycle(rinses=(1, 2, 3), levels=(1, 2, 3, 4), detergent=()),
    # fast_wash_30
    23: Cycle(
        temperatures=(1, 2, 3, 4),
        speeds=(0, 1, 2, 3),
        levels=(1, 2, 3, 4),
        drying=(0, 3, 1, 5, 6, 7),
        wash_steps=QUICK_STEPS,
        spin=False,
    ),
    # wash_drying_60
    37: Cycle(
        temperatures=(1, 2, 3, 4),
        speeds=(6,),
        levels=(1, 2, 3, 4),
        wash_steps=QUICK_STEPS,
        spin=False,
    ),
    # blue_oxygen
    164: Cycle(
        temperatures=(1, 2, 3, 4, 5),
        drying=(0, 3),
        wash_steps=FIVE_MINUTE_STEPS,
    ),
    # stain_wash
    132: Cycle(drying=tuple(DRYING), stains=tuple(STAINS)),
    # whites
    131: Cycle(
        temperatures=(1, 2, 3, 4, 5),
        drying=tuple(DRYING),
        wash_steps=MIXED_STEPS,
    ),
    # color_protect
    134: Cycle(levels=(1, 2, 3, 4)),
    # down_jacket
    15: Cycle(
        temperatures=(1, 2, 3, 4),
        speeds=(0, 1, 2, 3),
        levels=(1, 2, 3, 4),
        drying=(0, 3),
        wash_steps=(0, 2, 7, 12, 17),
    ),
    # wool
    103: Cycle(
        temperatures=(1, 2, 3, 4),
        speeds=(0, 1, 2, 3),
        levels=(4,),
        drying=(0, 3),
        wash_steps=(0, 3, 5, 7, 10),
    ),
    # big
    11: Cycle(
        temperatures=(1, 2, 3, 4, 5),
        levels=(1, 2, 3, 4),
        drying=tuple(DRYING),
        stains=BASIC_STAINS,
        wash_steps=(0, 5, 15, 20, 25),
    ),
    # new_water_cotton
    30: Cycle(
        temperatures=(1, 2, 3, 4, 5, 6),
        speeds=(0, 1, 2, 3, 4, 5),
        drying=tuple(DRYING),
        wash_steps=MIXED_STEPS,
    ),
    # jacket
    62: Cycle(
        temperatures=(1, 2, 3, 4),
        speeds=(0, 1, 2, 3),
        levels=(1, 2, 3, 4),
        detergent=(0, 1),
        wash_steps=FIVE_MINUTE_STEPS,
    ),
    # shirt
    24: Cycle(
        temperatures=(2, 3, 4, 5),
        speeds=(0, 1, 2, 3),
        drying=tuple(DRYING),
        stains=BASIC_STAINS,
        wash_steps=MIXED_STEPS,
    ),
    # baby_clothes
    20: Cycle(
        temperatures=(1, 2, 3, 4, 5, 6),
        speeds=(0, 1, 2, 3, 4, 5),
        drying=tuple(DRYING),
        stains=BASIC_STAINS,
        wash_steps=(0, 2, 4, 9, 14),
    ),
    # water_steep
    26: Cycle(
        temperatures=(1, 2, 3, 4, 5),
        speeds=(0, 1, 2, 3, 4, 5),
        rinses=(1, 2, 3),
        drying=tuple(DRYING),
        wash_steps=FIVE_MINUTE_STEPS,
    ),
    # water_remove_mite_wash
    99: Cycle(drying=tuple(DRYING), wash_steps=(0, 10, 20, 25, 30)),
    # disinfection_wash
    112: Cycle(drying=tuple(DRYING), wash_steps=(0, 10, 20, 25, 30)),
    # sterilization_wash
    6: Cycle(drying=tuple(DRYING), wash_steps=FIVE_MINUTE_STEPS),
    # water_underwear
    34: Cycle(
        temperatures=(1, 2, 3, 4, 5, 6),
        drying=tuple(DRYING),
        wash_steps=FIVE_MINUTE_STEPS,
    ),
    # new_clothes_wash
    55: Cycle(
        temperatures=(1, 2, 3, 4),
        speeds=(0, 1, 2, 3),
        rinses=(1, 2, 3),
        levels=(1, 2, 3, 4),
        wash_steps=QUICK_STEPS,
    ),
    # water_outdoor
    50: Cycle(
        temperatures=(1, 2, 3, 4, 5),
        drying=tuple(DRYING),
        wash_steps=MIXED_STEPS,
    ),
    # silk
    56: Cycle(
        temperatures=(1, 2, 3),
        speeds=(0, 1, 2),
        levels=(1, 2, 3, 4),
        drying=(0, 3),
        wash_steps=(0, 2, 4, 6, 14),
    ),
    # jean
    54: Cycle(
        temperatures=(1, 2, 3, 4, 5),
        levels=(1, 2, 3, 4),
        drying=tuple(DRYING),
        wash_steps=(0, 5, 15, 20, 25),
    ),
    # sport_clothes
    8: Cycle(temperatures=(1, 2, 3, 4), wash_steps=(0, 2, 4, 9, 14)),
    # water_fiber
    32: Cycle(
        temperatures=(1, 2, 3, 4, 5),
        speeds=(0, 1, 2, 3, 4, 5),
        rinses=(1, 2, 3),
        drying=tuple(DRYING),
        wash_steps=FIVE_MINUTE_STEPS,
    ),
    # water_cold_wash
    97: Cycle(drying=tuple(DRYING), wash_steps=(0, 4, 8, 12, 16)),
    # tub_clean
    100: Cycle(
        temperatures=(1, 6),
        speeds=(),
        rinses=(),
        levels=(),
        detergent=(),
        softener=(),
        spin=False,
    ),
    # deep_tub_clean
    163: Cycle(speeds=(), rinses=(), levels=(), detergent=(), softener=(), spin=False),
}
PROGRAM_OPTIONS = {n: (PROGRAMS | EXTRA_PROGRAMS)[n] for n in CYCLES}
PROGRAM_OPTIONS[AIR_WASH] = "air_wash"


class V66Controls(DBControls):
    """Expose the model-specific settings without enabling scheduled starts."""

    reservations = False
    editable_statuses = (STATUS_STANDBY,)
    fields: ClassVar[dict[ControlAttributes, ParameterField]] = {
        **DBControls.fields,
        ControlAttributes.program_control: ParameterField(
            PROGRAM_OFFSET,
            PROGRAM_OPTIONS,
        ),
        ControlAttributes.softener_control: ParameterField(SOFTENER_OFFSET, SOFTENER),
        ControlAttributes.drying_control: ParameterField(RINSE_OFFSET, DRYING),
        ControlAttributes.stain_control: ParameterField(
            STAINS_REQUEST,
            {0: "off", **STAINS},
        ),
    }
    attribute_keys = (
        *DBControls.attribute_keys,
        ControlAttributes.softener_control,
        ControlAttributes.drying_control,
        ControlAttributes.stain_control,
        ControlAttributes.fresh_air_time,
    )

    def suspend_edits(self) -> dict[ControlAttributes, ControlValue]:
        """Consume the snapshot before dispatch, even if the reply is delayed."""
        self.body = b""
        self.attributes[ControlAttributes.parameter_controls_available] = False
        return {ControlAttributes.parameter_controls_available: False}

    def update(self, body: bytearray) -> dict[ControlAttributes, ControlValue]:
        """Suspend edits on a set acknowledgement until the next status."""
        if body and body[0] == ListTypes.X02:
            return self.suspend_edits()
        return super().update(body)

    def is_editable(self) -> bool:
        """Require normal standby and a complete, fault-free status."""
        return (
            super().is_editable()
            and len(self.body) >= FRESH_STATUS_LENGTH
            and not self.appointment_enabled()
            and not self.body[V41_ERROR_CODE_OFFSET]
        )

    def allowed(self, key: ControlAttributes) -> tuple[int, ...]:
        """Apply per-program ranges and the stain/temperature interlock."""
        cycle = CYCLES.get(self.body[PROGRAM_OFFSET])
        if not cycle:
            return ()
        return {
            ControlAttributes.temperature_control: ()
            if self.body[STAINS_REPORT]
            else cycle.temperatures,
            ControlAttributes.spin_speed_control: cycle.speeds,
            ControlAttributes.rinse_count: cycle.rinses,
            ControlAttributes.water_level_control: cycle.levels,
            ControlAttributes.detergent_control: cycle.detergent,
            ControlAttributes.softener_control: cycle.softener,
            ControlAttributes.drying_control: cycle.drying,
            ControlAttributes.stain_control: cycle.stains,
        }[key]

    def minute_codes(self, attr: ControlAttributes) -> dict[str, int]:
        """Derive durations from reported minutes and the zero-based level."""
        if not self.body:
            return {}
        cycle = CYCLES.get(self.body[PROGRAM_OFFSET])
        if not cycle:
            return {}
        if attr == ControlAttributes.wash_time_control:
            steps = () if self.body[STAINS_REPORT] else cycle.wash_steps
        else:
            steps = SPIN_STEPS if cycle.spin else ()
        request, report, _ = TIME_FIELDS[attr]
        level = self.body[request]
        actual = self.body[report]
        if level >= len(steps) or not 0 < actual < MINUTE_SENTINEL:
            return {}
        base = actual - steps[level]
        if base <= 0 or base + steps[-1] >= MINUTE_SENTINEL:
            return {}
        return {str(base + delta): code for code, delta in enumerate(steps)}

    def options(self, attr: str) -> list[str]:
        """List only the ranges available on the selected cycle."""
        key = ControlAttributes(attr)
        if key == ControlAttributes.program_control:
            return [*(PROGRAM_OPTIONS[n] for n in CYCLES), *AIR_PROGRAMS.values()]
        if key == ControlAttributes.fresh_air_time:
            return (
                list(FRESH_HOURS)
                if self.body and self.attributes[key] is not None
                else []
            )
        if key in TIME_FIELDS:
            return list(self.minute_codes(key))
        if key not in self.fields or not self.body:
            return []
        return [self.fields[key].options[n] for n in self.allowed(key)]

    def decode(self) -> dict[ControlAttributes, ControlValue]:
        """Decode packed dryer/soak_count, stains and two-part air cycles."""
        values = super().decode()
        program = self.body[PROGRAM_OFFSET]
        if program == AIR_WASH:
            values[ControlAttributes.program_control] = (
                AIR_PROGRAMS.get(self.body[CLOUD_PROGRAM_START])
                if len(self.body) > CLOUD_PROGRAM_START
                else None
            )
        values[ControlAttributes.drying_control] = DRYING.get(
            self.body[RINSE_OFFSET] & KEEP_DRYER_NIBBLE,
        )
        values[ControlAttributes.stain_control] = self.fields[
            ControlAttributes.stain_control
        ].options.get(
            self.body[STAINS_REPORT],
        )
        if program not in CYCLES or program in NO_FRESH:
            values[ControlAttributes.forget_free] = None
        # fresh_air_time is meaningful only while fresh_anion_switch is set.
        if values[ControlAttributes.forget_free] and len(self.body) > FRESH_TIME_REPORT:
            hours = str(self.body[FRESH_TIME_REPORT])
            if hours in FRESH_HOURS:
                values[ControlAttributes.fresh_air_time] = hours
        for key in self.fields:
            if key != ControlAttributes.program_control and values[
                key
            ] not in self.options(key):
                values[key] = None
        return values

    def encode(self, attr: ControlAttributes, value: bool | float | str) -> bytearray:
        """Write one setting. Air wash uses the V2 cloud_cycle_low selector."""
        if attr == ControlAttributes.program_control and value in AIR_PROGRAMS.values():
            body = parameter_body(FRESH_BODY_LENGTH)
            body[V2_CONTROL_OFFSET] = V2_CONTROL_VERSION
            body[PROGRAM_OFFSET] = AIR_WASH
            body[CLOUD_PROGRAM_START] = next(
                code for code, name in AIR_PROGRAMS.items() if name == value
            )
            return body
        if attr == ControlAttributes.fresh_air_time:
            hours = option_label(value)
            if hours not in self.options(attr):
                raise ValueError("Unsupported forget-free duration")
            body = self.encode_fresh(True)
            body[FRESH_TIME_REQUEST] = int(hours)
            return body
        body = super().encode(attr, value)
        if attr == ControlAttributes.drying_control:
            body[RINSE_OFFSET] |= DRYER_KEEP_RINSES
        return body
