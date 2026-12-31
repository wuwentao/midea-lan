"""Midea lan AC device."""

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from threading import RLock
from typing import TYPE_CHECKING, Any, ClassVar, Unpack, cast

from midealan.const import MAX_BYTE_VALUE, DeviceType
from midealan.device import MideaDevice, MideaDeviceInitKwargs, _running_loop
from midealan.exceptions import MideaLanError
from midealan.message import (
    ListTypes,
    MessageRequest,
    MessageType,
    ToshibaFrame,
    ToshibaMessageRequest,
)

from .message import (
    _B1_MAX_CAPABILITY_BATCHES,
    _B1_MAX_PROPERTIES_PER_BATCH,
    AIR_RECORD_POWER_OFF,
    AIR_RECORD_POWER_ON,
    AIR_RECORD_SPEED_INDEX,
    AIR_RECORD_SPEEDS,
    B5_BREEZE_MODE_SUPPORTED,
    BB_AIRFLOW_DIRECTION_CODES,
    BB_DRY_MODES,
    BB_FRESH_AIR_LINK_MASK,
    BB_FRESH_AIR_LINK_MODES,
    BB_FRESH_AIR_VENTILATION_MODES,
    BB_NEW_WIND_MACHINE_MASK,
    BB_SPECIAL_VENTILATION_MODES,
    BB_STANDARD_FRESH_AIR_DEFAULT_SPEED,
    BB_STANDARD_FRESH_AIR_OFF,
    BB_STANDARD_FRESH_AIR_ON,
    BB_SWITCHES,
    BB_WIND,
    BB_WIRED_FOLLOW_ME_MASK,
    BB_X20_EXTENSION_MASKS,
    BB_X20_FRESH_AIR_MAX_SPEED,
    BREEZE_MODE_CODES,
    FRESH_AIR_1_RECORD_LENGTH,
    FRESH_AIR_LENGTH,
    CapabilitiesAdditionalQuery,
    CapabilitiesQuery,
    CapabilityTag,
    CapabilityValue,
    DisplayToggleMode,
    GroupOneQuery,
    GroupSevenQuery,
    GroupThreeQuery,
    GroupTwoQuery,
    GroupZeroQuery,
    HumidityQuery,
    MessageACResponse,
    MessageSubProtocolSet,
    PowerFormats,
    PowerQuery,
    PropertiesAirQuery,
    PropertiesCapsQuery,
    PropertiesCapsQuery1,
    PropertiesCapsQuery2,
    PropertiesDefaultQuery,
    PropertiesSet,
    StateQuery,
    StateSet,
    SubProtocolFreshAirSet,
    SubProtocolQuery,
    SubProtocolQuery10,
    SubProtocolQuery11,
    SubProtocolQuery30,
    SubProtocolWiredFollowMeSet,
    ToggleDisplay,
    _PropertiesCapsQueryBase,
    decode_toshiba_ac_status,
    format_property_tags,
    is_empty_b1_reply,
)

if TYPE_CHECKING:
    from asyncio import StreamWriter

_LOGGER = logging.getLogger(__name__)
CAPABILITY_QUERY_RETRY_INTERVAL = 60.0
PENDING_MODE_STATE_TIMEOUT = 5.0
BREEZE_WRITE_GRACE_PERIOD = 5.0
WIRED_FOLLOW_ME_WRITE_GRACE_PERIOD = 5.0
BB_AIRFLOW_WRITE_GRACE_PERIOD = 5.0
BB_STANDARD_FRESH_AIR_WRITE_GRACE_PERIOD = 5.0

ACQuery = (
    SubProtocolQuery
    | StateQuery
    | PropertiesDefaultQuery
    | PropertiesCapsQuery
    | PropertiesCapsQuery1
    | PropertiesCapsQuery2
    | PowerQuery
    | HumidityQuery
    | GroupZeroQuery
    | GroupOneQuery
    | GroupTwoQuery
    | GroupThreeQuery
    | GroupSevenQuery
    | CapabilitiesQuery
    | CapabilitiesAdditionalQuery
)

# AC mode constants
DRY_MODE = 3
# Both electric aux-heat modes run the unit in heat (vendor lua forces
# modeValue=BYTE_MODE_HEAT for "single_elecheat" and "heat_elecheat").
HEAT_MODE = 4

# Electric auxiliary heat (PTC) is a tri-state, following the vendor lua which
# distinguishes two independent flags:
#   - PTCValue (aux_heating): ordinary electric aux-heat assisting the heat pump
#     (vendor lua "heat_elecheat": modeValue=HEAT + PTCValue=0x08).
#   - independent_ptc: "single" electric aux-heat, electric heating only
#     (vendor lua "single_elecheat": modeValue=HEAT + independent_ptc=0x08).
# These never make sense together, so they are exposed as one option attribute
# rather than two overlapping booleans. The legacy aux_heating boolean stays for
# backward compatibility; aux_heat_mode is the richer control.
AUX_HEAT_MODE_OFF = "off"
AUX_HEAT_MODE_AUX_HEAT = "aux_heat"  # heat_elecheat: heat pump + PTC
AUX_HEAT_MODE_AUX_ONLY = "aux_only"  # single_elecheat: electric heat only
AUX_HEAT_MODES = (
    AUX_HEAT_MODE_OFF,
    AUX_HEAT_MODE_AUX_HEAT,
    AUX_HEAT_MODE_AUX_ONLY,
)

# Maps the reported mode value to the capabilities["temperature"] range key.
# auto=1, cool=2, dry=3, heat=4, fan=5; dry and fan reuse the cool range.
TEMPERATURE_LIMIT_MODE_KEYS = {1: "auto", 2: "cool", 3: "cool", 4: "heat", 5: "cool"}
# Fallback range key for an unknown mode (e.g. 0 when the unit is off).
TEMPERATURE_LIMIT_DEFAULT_KEY = "cool"


class DeviceAttributes(StrEnum):
    """Midea AC device attributes."""

    prompt_tone = "prompt_tone"
    power = "power"
    follow_me = "follow_me"
    mode = "mode"
    target_temperature = "target_temperature"
    min_temperature = "min_temperature"
    max_temperature = "max_temperature"
    fan_speed = "fan_speed"
    swing_vertical = "swing_vertical"
    swing_horizontal = "swing_horizontal"
    boost_mode = "boost_mode"
    power_saving = "power_saving"
    smart_eye = "smart_eye"
    dry = "dry"
    eco_mode = "eco_mode"
    aux_heating = "aux_heating"
    aux_heat_mode = "aux_heat_mode"
    sleep_mode = "sleep_mode"
    natural_wind = "natural_wind"
    temp_fahrenheit = "temp_fahrenheit"
    screen_display = "screen_display"
    screen_display_alternate = "screen_display_alternate"
    full_dust = "full_dust"
    frost_protect = "frost_protect"
    comfort_mode = "comfort_mode"
    indoor_temperature = "indoor_temperature"
    outdoor_temperature = "outdoor_temperature"
    indirect_wind = "indirect_wind"
    cool_hot_sense = "cool_hot_sense"
    nobody_energy_save = "nobody_energy_save"
    wind_straight = "wind_straight"
    wind_avoid = "wind_avoid"
    indoor_humidity = "indoor_humidity"
    indoor_pm25 = "indoor_pm25"
    indoor_tvoc = "indoor_tvoc"
    indoor_co2 = "indoor_co2"
    humidify = "humidify"
    target_humidity = "target_humidity"
    purify = "purify"
    auxiliary_fan_mode = "auxiliary_fan_mode"
    breezeless = "breezeless"
    breeze_mode = "breeze_mode"
    fresh_air_link = "fresh_air_link"
    fresh_air_remove_odor = "fresh_air_remove_odor"
    fresh_air_power = "fresh_air_power"
    fresh_air_fan_speed = "fresh_air_fan_speed"
    fresh_air_mode = "fresh_air_mode"
    fresh_air_ventilation_mode = "fresh_air_ventilation_mode"
    fresh_air_1 = "fresh_air_1"
    fresh_air_2 = "fresh_air_2"
    fresh_air_exhaust_power = "fresh_air_exhaust_power"
    fresh_air_exhaust_speed = "fresh_air_exhaust_speed"
    fresh_air_exhaust_mode = "fresh_air_exhaust_mode"
    total_energy_consumption = "total_energy_consumption"
    total_operating_consumption = "total_operating_consumption"
    current_energy_consumption = "current_energy_consumption"
    realtime_power = "realtime_power"
    electrify_time = "electrify_time"
    total_operating_time = "total_operating_time"
    current_operating_time = "current_operating_time"
    wind_lr_angle = "wind_lr_angle"
    wind_ud_angle = "wind_ud_angle"
    rate_select = "rate_select"
    out_silent = "out_silent"
    anion = "anion"
    sound = "sound"
    self_clean = "self_clean"
    degerming = "degerming"
    light_sensitive = "light_sensitive"
    power_on_timer = "power_on_timer"
    power_off_timer = "power_off_timer"
    ieco = "ieco"
    cool_power_saving = "cool_power_saving"
    pmv = "pmv"
    error_code = "error_code"
    # group 1: compressor and refrigerant circuit
    compressor_frequency = "compressor_frequency"
    target_compressor_frequency = "target_compressor_frequency"
    compressor_current = "compressor_current"
    compressor_voltage = "compressor_voltage"
    indoor_ambient_temperature = "indoor_ambient_temperature"  # T1
    indoor_coil_temperature = "indoor_coil_temperature"  # T2
    outdoor_coil_temperature = "outdoor_coil_temperature"  # T3
    outdoor_ambient_temperature = "outdoor_ambient_temperature"  # T4
    discharge_pipe_temperature = "discharge_pipe_temperature"  # TP
    # group 2: indoor fan and condensate pump
    indoor_fan_speed = "indoor_fan_speed"
    target_indoor_fan_speed = "target_indoor_fan_speed"
    water_pump_running = "water_pump_running"
    # group 5: defrost state and compressor runtime
    defrosting = "defrosting"
    defrost_phase = "defrost_phase"
    compressor_cumulative_hours = "compressor_cumulative_hours"
    outdoor_fan_target_speed = "outdoor_fan_target_speed"
    compressor_current_runtime = "compressor_current_runtime"
    outdoor_fan_actual_speed = "outdoor_fan_actual_speed"
    # group 7: real time compressor power
    compressor_power = "compressor_power"


CLIMATE_PRESETS = (
    DeviceAttributes.boost_mode,
    DeviceAttributes.sleep_mode,
    DeviceAttributes.frost_protect,
    DeviceAttributes.comfort_mode,
    DeviceAttributes.eco_mode,
)
EXCLUSIVE_MODES = (*CLIMATE_PRESETS, DeviceAttributes.power_saving)
SWING_AXES = (DeviceAttributes.swing_vertical, DeviceAttributes.swing_horizontal)
STATE_SET_CONTROLS = (
    *SWING_AXES,
    DeviceAttributes.natural_wind,
    DeviceAttributes.smart_eye,
    DeviceAttributes.anion,
    DeviceAttributes.temp_fahrenheit,
)
BB_FRESH_AIR_SWITCHES = {
    DeviceAttributes.fresh_air_link: "has_fresh_air_link",
    DeviceAttributes.fresh_air_remove_odor: "has_remove_odor",
}
BB_FRESH_AIR_SILENT_SPEED = 20
BB_FRESH_AIR_DEFAULT_SPEED = 60
# The BB exhaust preset map has no "medium" (60) entry; use the first
# advertised non-silent exhaust mode when a power-on command has no prior speed.
BB_FRESH_AIR_EXHAUST_DEFAULT_SPEED = 80
C0_TEMPERATURE_FIX_KEYS = frozenset(
    {
        ("220F4047", 8),  # midea_ac_lan#998
    },
)
C0_OUTDOOR_TEMPERATURE_PLACEHOLDERS = frozenset({0x20})
C0_INDOOR_TEMPERATURE_INDEX = 11
C0_OUTDOOR_TEMPERATURE_INDEX = 12
C0_TEMPERATURE_DECIMAL_INDEX = 15
C0_TEMPERATURE_DECIMAL_MIN_BODY_LENGTH = 20
C0_TEMPERATURE_DIVISOR = 2
C0_TEMPERATURE_DECIMAL_FACTOR = 0.1


AIR_QUALITY_ATTRIBUTES = (
    DeviceAttributes.indoor_pm25,
    DeviceAttributes.indoor_tvoc,
    DeviceAttributes.indoor_co2,
)
BB_AIRFLOW_AXES = (
    (DeviceAttributes.swing_vertical, DeviceAttributes.wind_ud_angle),
    (DeviceAttributes.swing_horizontal, DeviceAttributes.wind_lr_angle),
)


@dataclass(frozen=True)
class ACModelCapabilities:
    """Capabilities verified for an exact AC model and subtype."""

    attributes: frozenset[DeviceAttributes] = frozenset()
    uses_bb_protocol: bool = False
    has_bb_fresh_air: bool = False
    has_bb_wired_follow_me: bool = False
    # COLMO-class micro-climate air records (purify/humidify shared blower).
    # The hardware answers isolated B1 queries for these tags but never
    # advertises them in B5, so the feature is force-enabled per model/subtype
    # instead of being capability-driven.
    supports_air_records: bool = False
    has_bb_airflow: bool = False
    has_standard_bb_fresh_air: bool = False
    bb_control_masks: bytes = b""


# These confirmed model/SN8 identifiers use the dedicated 0x41/0x61
# display-toggle body. Other AC models retain the legacy display command until
# their control path is verified.
LUA_DISPLAY_TOGGLE_61_MODELS = frozenset(
    {
        "00000Q11",
        "00000Q13",
        "00000Q14",
        "00000Q15",
        "00000Q17",
        "00000Q18",
        "00000Q19",
        "00000Q1B",
        "00000Q1C",
        "00000Q1E",
        "00000Q1F",
        "20601026",
    },
)
LUA_DISPLAY_TOGGLE_C1_MODELS = frozenset(
    {
        "22012997",
        "22040023",
        "22040047",
        "22040055",
        "22270021",
        "22270043",
        # midea-lua PR #36 uses KEY_BUZZER in the 0x41/0xC1 body.
        "22390001",
        "22390003",
    },
)
# These Lua models decode A0 screenDisplayNowValue from byte 11 bits 0-2.
# Their C0 decoder still uses byte 14 bits 4-6 like the other AC families.
A0_SCREEN_DISPLAY_BYTE11_MODELS = frozenset(
    {
        "22012997",
        "22013005",
        "22013133",
        "22013279",
        "22013303",
        "22019053",
        "22019061",
        "22040023",
        "22040047",
        "22040055",
        "22040079",
        "220F4047",
        "22251637",
        "22251649",
        "22270021",
        "22270043",
        # midea-lua PR #36 reads screenDisplayNowValue from A0 byte 11.
        "22390001",
        "22390003",
    },
)
A0_SCREEN_DISPLAY_BYTE11_INDEX = 11
A0_SCREEN_DISPLAY_STATUS_MASK = 0x07
A0_SCREEN_DISPLAY_OFF_VALUE = 0x07

DEFAULT_AC_MODEL_CAPABILITIES = ACModelCapabilities()
CENTRAL_AC_BB_AIRFLOW_CAPABILITIES = ACModelCapabilities(
    uses_bb_protocol=True,
    has_bb_airflow=True,
)
# The X11 status length does not identify the Lua X20 control layout.
BB_X20_51_FRESH_AIR_CAPABILITIES = ACModelCapabilities(
    uses_bb_protocol=True,
    has_standard_bb_fresh_air=True,
    bb_control_masks=BB_X20_EXTENSION_MASKS[51],
)
# These BB fields use model-specific offsets and command payloads observed on
# exact model/subtype pairs. Keep unrelated devices hidden from attributes and
# commands whose bytes may have a different meaning on other firmware.
AC_MODEL_CAPABILITIES = {
    # These three exact model Lua files define the same BB airflow fields.
    ("22396559", 1): CENTRAL_AC_BB_AIRFLOW_CAPABILITIES,
    ("22396563", 1): CENTRAL_AC_BB_AIRFLOW_CAPABILITIES,
    ("22396569", 1): CENTRAL_AC_BB_AIRFLOW_CAPABILITIES,
    ("22396923", 1): CENTRAL_AC_BB_AIRFLOW_CAPABILITIES,
    ("24296529", 0): BB_X20_51_FRESH_AIR_CAPABILITIES,
    ("24296529", 1): BB_X20_51_FRESH_AIR_CAPABILITIES,
    ("24296693", 1): ACModelCapabilities(
        uses_bb_protocol=True,
        has_standard_bb_fresh_air=True,
        bb_control_masks=BB_X20_EXTENSION_MASKS[66],
    ),
    ("22396713", 1): ACModelCapabilities(
        uses_bb_protocol=True,
        has_standard_bb_fresh_air=True,
    ),
    ("23096633", 1): ACModelCapabilities(
        attributes=frozenset(
            {
                DeviceAttributes.fresh_air_exhaust_power,
                DeviceAttributes.fresh_air_exhaust_speed,
                DeviceAttributes.fresh_air_exhaust_mode,
            },
        ),
        uses_bb_protocol=True,
        has_bb_fresh_air=True,
        has_bb_wired_follow_me=True,
    ),
    # COLMO air conditioner (see supports_air_records). Add further verified
    # model/subtype rows here to extend air-record support.
    # https://github.com/wuwentao/midea_ac_lan/issues/1158
    ("22019023", 44204): ACModelCapabilities(supports_air_records=True),
}

# Capability flags seeded for supports_air_records models so the air controls
# are offered (see __init__; customize can still override them).
_AIR_CAPABILITY_FLAGS: tuple[str, ...] = (
    CapabilityTag.purify.name,
    CapabilityTag.fresh_air_1.name,
    CapabilityTag.humidify.name,
)

# The 0x7e new-protocol temperature payload layout is verified only for model
# 22013279, whose C0 temperature fields are stale. Model 22251759 / subtype
# 32773 has a useful C0 outdoor temperature; accepting its 0x7e response would
# replace that value with None and then suppress subsequent C0 temperatures.
# https://github.com/wuwentao/midea_ac_lan/issues/893
NEW_PROTOCOL_TEMPERATURE_MODELS = frozenset({"22013279"})

# These AC Lua profiles use lookup tables instead of arithmetic conversion for
# target temperatures when their Fahrenheit flag is active. Match only the
# device model/SN8 field; the following filename component is a version/date,
# not an AC subtype. T_0000_AC_24.lua has no model field, so it stays disabled
# until an issue identifies a matching device:
# https://github.com/wuwentao/midea-lua/blob/main/lua/0xAC/T_0000_AC_24.lua
_LUA_FAHRENHEIT_MIN_CELSIUS = {
    "00000Q11": 10.0,
    "00000Q13": 10.0,
    "00000Q14": 10.0,
    "00000Q15": 10.0,
    "00000Q17": 10.0,
    "00000Q18": 10.0,
    "00000Q19": 10.0,
    "00000Q1B": 10.0,
    "00000Q1C": 10.0,
    "00000Q1E": 10.0,
    "00000Q1F": 10.0,
    "20601026": 8.0,
}
_LUA_FAHRENHEIT_MAX_CELSIUS = 31.5
_LUA_CELSIUS_TO_FAHRENHEIT = {
    8.0: 46,
    8.5: 47,
    9.0: 48,
    9.5: 49,
    10.0: 50,
    10.5: 51,
    11.0: 52,
    11.5: 53,
    12.0: 54,
    12.5: 54,
    13.0: 55,
    13.5: 56,
    14.0: 57,
    14.5: 58,
    15.0: 59,
    15.5: 59,
    16.0: 60,
    16.5: 61,
    17.0: 62,
    17.5: 63,
    18.0: 64,
    18.5: 65,
    19.0: 66,
    19.5: 67,
    20.0: 68,
    20.5: 69,
    21.0: 70,
    21.5: 71,
    22.0: 72,
    22.5: 73,
    23.0: 73,
    23.5: 74,
    24.0: 75,
    24.5: 76,
    25.0: 77,
    25.5: 78,
    26.0: 79,
    26.5: 80,
    27.0: 81,
    27.5: 82,
    28.0: 82,
    28.5: 83,
    29.0: 84,
    29.5: 85,
    30.0: 86,
    30.5: 87,
    31.0: 88,
    31.5: 89,
}
# Keep the vendor reverse table explicit because duplicate forward values do
# not consistently select the last Celsius entry (for example, 54 F maps to
# 12 C, while 82 F maps to 28 C).
_LUA_FAHRENHEIT_TO_CELSIUS = {
    46: 8.0,
    47: 8.5,
    48: 9.0,
    49: 9.5,
    50: 10.0,
    51: 10.5,
    52: 11.0,
    53: 11.5,
    54: 12.0,
    55: 13.0,
    56: 13.5,
    57: 14.0,
    58: 14.5,
    59: 15.0,
    60: 16.0,
    61: 16.5,
    62: 17.0,
    63: 17.5,
    64: 18.0,
    65: 18.5,
    66: 19.0,
    67: 19.5,
    68: 20.0,
    69: 20.5,
    70: 21.0,
    71: 21.5,
    72: 22.0,
    73: 23.0,
    74: 23.5,
    75: 24.0,
    76: 24.5,
    77: 25.0,
    78: 25.5,
    79: 26.0,
    80: 26.5,
    81: 27.0,
    82: 28.0,
    83: 28.5,
    84: 29.0,
    85: 29.5,
    86: 30.0,
    87: 30.5,
    88: 31.0,
    89: 31.5,
}

STALE_C0_TEMPERATURE_ATTRIBUTES = (
    DeviceAttributes.target_temperature,
    DeviceAttributes.indoor_temperature,
    DeviceAttributes.outdoor_temperature,
)
# These models report an unreliable display state in A0 notifications while
# their C0 replies track the physical display. Ignore only the A0 display field
# and keep processing the notification's other state attributes.
# https://github.com/wuwentao/midea_ac_lan/issues/1147
STALE_A0_SCREEN_DISPLAY_MODELS = frozenset(
    {
        ("00000Q1B", 44204),
        ("00000Q1F", 44204),
    },
)
# These model/subtype pairs report C1/0x44 energy counters and realtime power
# as big-endian binary values. Other subtypes can use BCD; users can override
# the default with customize when their device differs.
# https://github.com/wuwentao/midea_ac_lan/issues/1294
# https://github.com/wuwentao/midea-lan/issues/382
# https://github.com/wuwentao/midea_ac_lan/issues/1324
POWER_ANALYSIS_METHOD_12_KEYS = frozenset(
    {
        ("00000Q16", 16),
        ("00000Q1B", 16),
        ("00000Q1F", 16),
        ("00000Q15", 0),
        ("00000Q15", 8),
    },
)
TIMER_ATTRIBUTES = (
    DeviceAttributes.power_on_timer,
    DeviceAttributes.power_off_timer,
)
BREEZE_LEGACY_MODES: dict[str, str] = {
    DeviceAttributes.indirect_wind: "breeze_away",
    DeviceAttributes.breezeless: "breezeless",
}
NEW_PROTOCOL_BODY_TYPES = (ListTypes.B0, ListTypes.B1, ListTypes.B5)


class MideaACDevice(MideaDevice):
    """Midea AC device."""

    TOSHIBA_SUPPORTED = True

    TOSHIBA_RESPONSE_FRAME_TYPES = frozenset(
        (
            MessageType.set,
            MessageType.query,
            MessageType.notify1,
            MessageType.notify2,
        ),
    )

    _fresh_air_fan_speeds: ClassVar[dict[int, str]] = {
        0: "off",
        BB_FRESH_AIR_SILENT_SPEED: "silent",
        40: "low",
        60: "medium",
        80: "high",
        100: "full",
    }

    # Shared blower speed for the micro-climate air functions (purify /
    # fresh_air / humidify). One physical blower, so every active air function
    # reads back the same gear. Mirrors AIR_RECORD_SPEEDS in message.py.
    _auxiliary_fan_speeds: ClassVar[dict[int, str]] = dict(AIR_RECORD_SPEEDS)

    _bb_fresh_air_fan_speeds: ClassVar[dict[int, str]] = {
        0: "off",
        40: "low",
        60: "medium",
        80: "high",
        100: "full",
    }

    _bb_fresh_air_exhaust_speeds: ClassVar[dict[int, str]] = {
        0: "off",
        20: "silent",
        80: "high",
        100: "full",
    }

    _wind_lr_angles: ClassVar[dict[int, str]] = {
        0: "off",
        1: "left",
        25: "left_mid",
        50: "middle",
        75: "right_mid",
        100: "right",
    }

    _wind_ud_angles: ClassVar[dict[int, str]] = {
        0: "off",
        1: "up",
        25: "up_mid",
        50: "middle",
        75: "down_mid",
        100: "down",
    }

    _rate_select_level5: ClassVar[dict[int, str]] = {
        1: "1",
        20: "20",
        40: "40",
        60: "60",
        80: "80",
        100: "100",
    }

    _rate_select_level2: ClassVar[dict[int, str]] = {
        50: "50",
        75: "75",
        100: "100",
    }

    _defrost_phases: ClassVar[dict[int, str]] = {
        0: "inactive",
        1: "starting",
        2: "active",
        3: "ending",
    }

    def __init__(
        self,
        *,
        customize: str,
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea AC device."""
        super().__init__(
            device_type=DeviceType.AC,
            **kwargs,
            attributes={
                DeviceAttributes.prompt_tone: True,
                DeviceAttributes.power: False,
                DeviceAttributes.follow_me: False,
                DeviceAttributes.mode: 0,
                DeviceAttributes.target_temperature: 24.0,
                DeviceAttributes.min_temperature: None,
                DeviceAttributes.max_temperature: None,
                DeviceAttributes.fan_speed: 102,
                DeviceAttributes.swing_vertical: False,
                DeviceAttributes.swing_horizontal: False,
                DeviceAttributes.smart_eye: False,
                DeviceAttributes.dry: False,
                DeviceAttributes.aux_heating: False,
                DeviceAttributes.aux_heat_mode: AUX_HEAT_MODE_OFF,
                DeviceAttributes.boost_mode: False,
                DeviceAttributes.power_saving: False,
                DeviceAttributes.sleep_mode: False,
                DeviceAttributes.frost_protect: False,
                DeviceAttributes.comfort_mode: False,
                DeviceAttributes.eco_mode: False,
                DeviceAttributes.natural_wind: False,
                DeviceAttributes.temp_fahrenheit: False,
                DeviceAttributes.screen_display: False,
                DeviceAttributes.screen_display_alternate: False,
                DeviceAttributes.full_dust: False,
                DeviceAttributes.indoor_temperature: None,
                DeviceAttributes.outdoor_temperature: None,
                DeviceAttributes.indirect_wind: False,
                DeviceAttributes.wind_straight: None,
                DeviceAttributes.wind_avoid: None,
                DeviceAttributes.indoor_humidity: None,
                DeviceAttributes.humidify: False,
                DeviceAttributes.target_humidity: None,
                DeviceAttributes.breezeless: False,
                DeviceAttributes.breeze_mode: None,
                DeviceAttributes.total_energy_consumption: None,
                DeviceAttributes.total_operating_consumption: None,
                DeviceAttributes.current_energy_consumption: None,
                DeviceAttributes.realtime_power: None,
                DeviceAttributes.electrify_time: None,
                DeviceAttributes.total_operating_time: None,
                DeviceAttributes.current_operating_time: None,
                DeviceAttributes.fresh_air_power: False,
                DeviceAttributes.fresh_air_fan_speed: 0,
                DeviceAttributes.fresh_air_mode: None,
                DeviceAttributes.fresh_air_1: None,
                DeviceAttributes.fresh_air_2: None,
                # Micro-climate air controls; None until the device reports a
                # record, which only supports_air_records models query (see
                # build_query). humidify reuses the attribute declared above.
                DeviceAttributes.purify: None,
                DeviceAttributes.auxiliary_fan_mode: None,
                DeviceAttributes.wind_lr_angle: None,
                DeviceAttributes.wind_ud_angle: None,
                DeviceAttributes.rate_select: None,
                DeviceAttributes.out_silent: False,
                DeviceAttributes.anion: False,
                DeviceAttributes.sound: True,
                DeviceAttributes.self_clean: False,
                DeviceAttributes.degerming: False,
                DeviceAttributes.light_sensitive: None,
                DeviceAttributes.power_on_timer: None,
                DeviceAttributes.power_off_timer: None,
                DeviceAttributes.ieco: False,
                DeviceAttributes.cool_power_saving: False,
                DeviceAttributes.pmv: None,
                DeviceAttributes.error_code: 0,
                DeviceAttributes.compressor_frequency: None,
                DeviceAttributes.target_compressor_frequency: None,
                DeviceAttributes.compressor_current: None,
                DeviceAttributes.compressor_voltage: None,
                DeviceAttributes.indoor_ambient_temperature: None,
                DeviceAttributes.indoor_coil_temperature: None,
                DeviceAttributes.outdoor_coil_temperature: None,
                DeviceAttributes.outdoor_ambient_temperature: None,
                DeviceAttributes.discharge_pipe_temperature: None,
                DeviceAttributes.indoor_fan_speed: None,
                DeviceAttributes.target_indoor_fan_speed: None,
                DeviceAttributes.water_pump_running: None,
                DeviceAttributes.defrosting: None,
                # Optional C1-45 diagnostics use the response layout, not the
                # model/subtype, to identify support; silent devices stay None.
                DeviceAttributes.defrost_phase: None,
                DeviceAttributes.compressor_cumulative_hours: None,
                DeviceAttributes.outdoor_fan_target_speed: None,
                DeviceAttributes.compressor_current_runtime: None,
                DeviceAttributes.outdoor_fan_actual_speed: None,
                DeviceAttributes.compressor_power: None,
            },
        )
        self._model_key = (str(self.model), int(self.subtype))
        # Raw air records keyed by tag, as last reported by the device, so a
        # set can echo them and rewrite only power/speed (see
        # _make_air_record_set).
        self._air_records: dict[int, bytearray] = {}
        self._model_capabilities = AC_MODEL_CAPABILITIES.get(
            self._model_key,
            DEFAULT_AC_MODEL_CAPABILITIES,
        )
        self._attributes.update(
            dict.fromkeys(self._model_capabilities.attributes),
        )
        if self._model_capabilities.has_bb_wired_follow_me:
            self._attributes[DeviceAttributes.follow_me] = None
        self._breeze_mode_lock = RLock()
        self._pending_breeze_mode: tuple[str, float] | None = None
        self._pending_wired_follow_me: tuple[bool, float] | None = None
        self._pending_bb_airflow: dict[DeviceAttributes, tuple[bool, int, float]] = {}
        self._has_inner_cycle = False
        self._ventilation_modes = BB_FRESH_AIR_VENTILATION_MODES
        self._pending_standard_fresh_air: tuple[bool, int, float, str | None] | None = (
            None
        )
        self._standard_fresh_air_state_known = False
        self._bb_settings: bytes | None = None
        self._dry_modes: list[str] = []
        self._bb_fresh_air_mode = BB_STANDARD_FRESH_AIR_ON
        self._bb_control_extension = bytearray(
            len(self._model_capabilities.bb_control_masks),
        )
        self._bb_airflow_writer: StreamWriter | None = None
        self._bb_airflow_raw_angles: dict[DeviceAttributes, int] = {}
        self._fresh_air_version: DeviceAttributes | None = None
        self._fresh_air_1_tail: bytes | None = None
        self._pending_self_clean: tuple[bool, float] | None = None
        self._pending_mode_state: dict[DeviceAttributes, tuple[bool | int, float]] = {}
        self._pending_mode_state_lock = RLock()
        self._pending_mode_state_generation = 0
        # An ordinary full-state write can reach the wire before the preceding
        # status report. Keep desired fields separate from observed attributes.
        self._pending_controls: dict[
            DeviceAttributes,
            tuple[bool | int | float, float],
        ] = {}
        # Set once a B0/B1/B5 body reports the countdown timers.
        self._timers_in_new_protocol = False
        # Current iECO gear the device reports; echoed back when setting iECO.
        self._ieco_number: int = 1
        self._default_temperature_step: float = 0.5
        self._temperature_step: float = 0.5
        self._used_subprotocol: bool = self._model_capabilities.uses_bb_protocol
        self._bb_sn8_flag: bool = False
        self._bb_timer: bool = False
        self._bb_aux_flags: int = 0
        self._bb_fresh_air_remove_odor: bool | None = None
        self._pending_fresh_switches: dict[str, tuple[bool, float]] = {}
        # decoded B5 capability flags (accumulated across B5 frames). Values are
        # mostly booleans, but some are ints (e.g. rate_select level count) or a
        # nested per-mode setpoint-limit map (the "temperature" key).
        self._capabilities: dict[str, CapabilityValue] = {}
        # Seed the air flags for supports_air_records models. B5 only merges
        # into this dict (never clears it), so an empty reply keeps the seed.
        if self._model_capabilities.supports_air_records:
            self._capabilities.update(dict.fromkeys(_AIR_CAPABILITY_FLAGS, True))
        # user-provided capability overrides from customize. Merged over the
        # B5-parsed values (see the capabilities property), so a user can force
        # a feature the B5 query missed, or disable one it reported in error.
        self._customize_capabilities: dict[str, CapabilityValue] = {}
        # B5 capability query control. A successful reply clears its flag because
        # the capability data is stable. A timeout leaves the flag armed and
        # schedules a bounded retry; the additional query is only armed after
        # the basic frame advertises a second frame.
        self._capability_query = True
        self._capability_addition_query = False
        self._support_capability = False
        self._support_capability_addition = False
        self._capability_query_retry_at: float | None = None
        self._capability_addition_query_retry_at: float | None = None
        # manual setpoint limits from customize (highest priority)
        self._customize_min_temperature: float | None = None
        self._customize_max_temperature: float | None = None
        self._default_power_analysis_method: int = (
            PowerFormats.BINARY1
            if (str(self.model), int(self.subtype)) in POWER_ANALYSIS_METHOD_12_KEYS
            else PowerFormats.BCD
        )
        self._power_analysis_method: int = self._default_power_analysis_method
        # 0x7e temperature decoding is restricted to verified models.
        self._uses_new_protocol_temperature = self._matches_model_identifier(
            NEW_PROTOCOL_TEMPERATURE_MODELS,
        )
        # Once 0x7e-derived temperatures are seen, ignore stale C0 temperature
        # fields to avoid brief UI flicker caused by query ordering.
        self._prefer_new_protocol_temperature: bool = False
        self.set_customize(customize)

    @property
    def temperature_step(self) -> float | None:
        """Midea AC device temperature step."""
        return self._temperature_step

    @property
    def uses_fahrenheit_setpoint(self) -> bool:
        """Whether the active model profile presents setpoints in Fahrenheit."""
        return str(self.model) in _LUA_FAHRENHEIT_MIN_CELSIUS and bool(
            self._attributes[DeviceAttributes.temp_fahrenheit],
        )

    def target_temperature_for_display(self, celsius: float) -> float:
        """Convert a Celsius setpoint to the model's displayed unit.

        Returns:
            The vendor-mapped Fahrenheit value when the matching profile and
            live Fahrenheit flag are active; otherwise the unchanged value.

        """
        if not self.uses_fahrenheit_setpoint:
            return celsius
        normalized = round(float(celsius) * 2) / 2
        profile_minimum = _LUA_FAHRENHEIT_MIN_CELSIUS[str(self.model)]
        mapped = (
            _LUA_CELSIUS_TO_FAHRENHEIT.get(normalized)
            if profile_minimum <= normalized <= _LUA_FAHRENHEIT_MAX_CELSIUS
            else None
        )
        if mapped is not None:
            return float(mapped)
        return self.celsius_to_fahrenheit(normalized, is_fahrenheit=True)

    def target_temperature_from_display(self, temperature: float) -> float:
        """Convert a displayed setpoint to the device's Celsius value.

        Returns:
            The vendor-mapped Celsius value constrained to the device's
            reported Celsius setpoint limits, or the unchanged value when the
            matching profile and live Fahrenheit flag are not active.

        """
        if not self.uses_fahrenheit_setpoint:
            return temperature
        profile_minimum = _LUA_FAHRENHEIT_MIN_CELSIUS[str(self.model)]
        mapped = _LUA_FAHRENHEIT_TO_CELSIUS.get(round(float(temperature)))
        if mapped is not None and not (
            profile_minimum <= mapped <= _LUA_FAHRENHEIT_MAX_CELSIUS
        ):
            mapped = None
        celsius = (
            float(mapped)
            if mapped is not None
            else self.fahrenheit_to_celsius(temperature, is_fahrenheit=True)
        )
        minimum = self._attributes[DeviceAttributes.min_temperature]
        maximum = self._attributes[DeviceAttributes.max_temperature]
        profile_maximum = _LUA_FAHRENHEIT_MAX_CELSIUS
        reported_minimum = (
            float(minimum) if isinstance(minimum, (int, float)) else profile_minimum
        )
        reported_maximum = (
            float(maximum) if isinstance(maximum, (int, float)) else profile_maximum
        )
        effective_minimum = max(profile_minimum, reported_minimum)
        effective_maximum = min(profile_maximum, reported_maximum)
        if effective_minimum > effective_maximum:
            # A customized/device range can be wholly outside the verified Lua
            # profile. Prefer the protocol range so conversion never emits an
            # invalid Lua setpoint; the conflicting range is ignored here.
            effective_minimum = profile_minimum
            effective_maximum = profile_maximum
        return max(effective_minimum, min(effective_maximum, celsius))

    @property
    def _has_bb_airflow(self) -> bool:
        return self._model_capabilities.has_bb_airflow or self._bb_settings is not None

    @property
    def dry_modes(self) -> list[str]:
        """Return BB dry variants after a complete status report."""
        return self._dry_modes.copy()

    @property
    def fresh_air_ventilation_modes(self) -> list[str]:
        """Include the current X11 mode even before X10 confirms write support."""
        if not self._model_capabilities.bb_control_masks:
            return []
        return [
            name
            for name in self._ventilation_modes
            if self._can_set_ventilation_mode(name)
            or name == self._attributes.get(DeviceAttributes.fresh_air_ventilation_mode)
        ]

    def _can_set_ventilation_mode(self, name: str) -> bool:
        """Only X10 has_inner_cycle authorizes writing recirculation."""
        return name != "recirculation" or self._has_inner_cycle

    @property
    def fresh_air_fan_speeds(self) -> list[str]:
        """Midea AC device fresh air fan speeds."""
        if self._model_capabilities.has_bb_fresh_air:
            return list(MideaACDevice._bb_fresh_air_fan_speeds.values())
        return list(MideaACDevice._fresh_air_fan_speeds.values())

    @property
    def auxiliary_fan_modes(self) -> list[str]:
        """Shared blower speeds, offered when any air capability is truthy.

        purify/fresh_air/humidify share one blower; the control stays hidden
        (empty list) until one of those capabilities is set.
        """
        if any(
            self.capabilities.get(tag.name)
            for tag in (
                CapabilityTag.purify,
                CapabilityTag.fresh_air_1,
                CapabilityTag.humidify,
            )
        ):
            return list(MideaACDevice._auxiliary_fan_speeds.values())
        return []

    @property
    def fresh_air_exhaust_fan_speeds(self) -> list[str]:
        """Midea AC device fresh-air exhaust fan speeds."""
        if self._model_capabilities.has_bb_fresh_air:
            return list(MideaACDevice._bb_fresh_air_exhaust_speeds.values())
        return []

    @property
    def wind_lr_angles(self) -> list[str]:
        """Midea AC device wind_lr_angle."""
        return list(MideaACDevice._wind_lr_angles.values())

    @property
    def wind_ud_angles(self) -> list[str]:
        """Midea AC device wind_ud_angle."""
        return list(MideaACDevice._wind_ud_angles.values())

    def _rate_select_map(self) -> dict[int, str]:
        """Return the rate_select value map for the device-reported level count.

        The electricity_capability reports a rate level count: 1 selects the
        2-gear map (50/75/100), 2 or 3 select the 5-gear map. Anything else
        (including 0/unsupported) yields an empty map so no options are offered.
        """
        _levels = cast("int", self.capabilities.get("rate_select", 0))
        if _levels in (2, 3):
            return MideaACDevice._rate_select_level5
        if _levels == 1:
            return MideaACDevice._rate_select_level2
        return {}

    @property
    def rate_selects(self) -> list[str]:
        """Midea AC device rate_select options."""
        return list(self._rate_select_map().values())

    @property
    def supported_aux_heat_modes(self) -> list[str]:
        """Electric aux-heat (PTC) modes the device advertises.

        The B5 capabilities carry the ptc flag (0x0219) when the unit has an
        electric auxiliary heater. Without that flag the device cannot do any
        electric aux-heat, so only "off" is offered and the consumer can hide
        the control (len == 1). When present, both the heat-pump-assist
        (aux_heat) and electric-only (aux_only) modes are available: the two
        share the same PTC hardware and the vendor lua drives them from the
        same keyP["independent_ptc"]/PTCValue pair, so there is no separate
        capability bit distinguishing them.
        """
        modes = [AUX_HEAT_MODE_OFF]
        if self.capabilities.get("ptc"):
            modes.append(AUX_HEAT_MODE_AUX_HEAT)
            modes.append(AUX_HEAT_MODE_AUX_ONLY)
        return modes

    def build_toshiba_query(self) -> list[MessageRequest]:
        """Wrap the standard AC state-query body in the Toshiba envelope."""
        state_query = StateQuery(self._message_protocol_version)
        return [
            ToshibaMessageRequest(
                DeviceType.AC,
                self._message_protocol_version,
                state_query.body,
            ),
        ]

    def _should_query_air_records(self) -> bool:
        """Whether to append the isolated purify/humidify air-record query.

        Armed for supports_air_records models (seeded flags) and for any model
        that reports purify/humidify, so a shown control always has a record to
        act on (matching auxiliary_fan_modes).
        """
        if self._model_capabilities.supports_air_records:
            return True
        return any(
            self.capabilities.get(tag.name)
            for tag in (CapabilityTag.purify, CapabilityTag.humidify)
        )

    def build_query(self) -> list[MessageRequest]:
        """Midea AC device build query."""
        if self.toshiba_protocol:
            return self.build_toshiba_query()
        if self._used_subprotocol:
            # BB responses are independent status groups. Query each group with
            # its own identity so an unsupported response for one group does not
            # suppress later status groups.
            return self._subprotocol_queries()

        # Split new-protocol queries into independent batches.
        default_query = PropertiesDefaultQuery(self._message_protocol_version)
        queries: list[MessageRequest] = [
            StateQuery(self._message_protocol_version),
            default_query,
        ]
        _LOGGER.debug(
            "[%s] PropertiesDefaultQuery: %d properties [%s]",
            self._device_id,
            len(default_query.properties),
            format_property_tags(default_query.properties),
        )

        # Dynamically build capability-based properties queries
        # Collect all capability properties and split into batches
        all_caps_properties = _PropertiesCapsQueryBase.collect_capability_properties(
            self.capabilities,
        )

        if all_caps_properties:
            capacity = _B1_MAX_PROPERTIES_PER_BATCH * _B1_MAX_CAPABILITY_BATCHES
            num_batches = min(
                (len(all_caps_properties) + _B1_MAX_PROPERTIES_PER_BATCH - 1)
                // _B1_MAX_PROPERTIES_PER_BATCH,
                _B1_MAX_CAPABILITY_BATCHES,
            )

            # One class per dynamic batch, in order. Their count defines the
            # capacity (_B1_MAX_CAPABILITY_BATCHES); extend both lists together
            # to add headroom for future property tags.
            batch_classes = (
                PropertiesCapsQuery,
                PropertiesCapsQuery1,
                PropertiesCapsQuery2,
            )
            for index in range(num_batches):
                start = index * _B1_MAX_PROPERTIES_PER_BATCH
                subset = all_caps_properties[
                    start : start + _B1_MAX_PROPERTIES_PER_BATCH
                ]
                batch_query = batch_classes[index](
                    self._message_protocol_version,
                    properties_subset=subset,
                )
                queries.append(batch_query)
                _LOGGER.debug(
                    "[%s] %s: %d properties [%s]",
                    self._device_id,
                    type(batch_query).__name__,
                    len(batch_query.properties),
                    format_property_tags(batch_query.properties),
                )

            # Warn if the pool exceeds total capacity; excess tags are dropped.
            if len(all_caps_properties) > capacity:
                _LOGGER.warning(
                    "[%s] Capability properties exceed %d (found %d), "
                    "truncating to %d batches: dropped [%s]",
                    self._device_id,
                    capacity,
                    len(all_caps_properties),
                    _B1_MAX_CAPABILITY_BATCHES,
                    format_property_tags(all_caps_properties[capacity:]),
                )
        else:
            _LOGGER.debug(
                "[%s] No capability properties to query (default properties only)",
                self._device_id,
            )

        # Append the isolated purify/humidify air query for models that need
        # it, kept apart from the dynamic batches so an empty air reply cannot
        # poison the shared default properties (see PropertiesAirQuery and
        # https://github.com/wuwentao/midea_ac_lan/issues/987).
        if self._should_query_air_records():
            air_query = PropertiesAirQuery(self._message_protocol_version)
            queries.append(air_query)
            _LOGGER.debug(
                "[%s] PropertiesAirQuery: %d properties [%s]",
                self._device_id,
                len(air_query.properties),
                format_property_tags(air_query.properties),
            )

        queries.extend(
            [
                PowerQuery(self._message_protocol_version),
                HumidityQuery(self._message_protocol_version),
                GroupZeroQuery(self._message_protocol_version),
                # Devices that do not answer a group query are detected during the
                # initial protocol check and the query is skipped from then on.
                GroupOneQuery(self._message_protocol_version),
                GroupTwoQuery(self._message_protocol_version),
                GroupThreeQuery(self._message_protocol_version),
                GroupSevenQuery(self._message_protocol_version),
                # Capability queries are not part of the recurring status cycle. They
                # run once at connect time via build_init_query() while the
                # _capability_query / _capability_addition_query flags are set.
            ],
        )

        return queries

    def _subprotocol_queries(self) -> list[MessageRequest]:
        """Build the independent BB subprotocol status queries."""
        return [
            SubProtocolQuery10(self._message_protocol_version),
            SubProtocolQuery11(self._message_protocol_version),
            SubProtocolQuery30(self._message_protocol_version),
        ]

    def build_query_fallback(self) -> list[MessageRequest]:
        """Probe Toshiba and BB families when the primary family is silent."""
        if self.toshiba_protocol or self._used_subprotocol:
            return []
        return super().build_query_fallback() + self._subprotocol_queries()

    def build_query_fallback_stages(self) -> list[list[MessageRequest]]:
        """Probe Toshiba before BB so a match stops the fallback sequence."""
        if self.toshiba_protocol or self._used_subprotocol:
            return []
        toshiba = super().build_query_fallback()
        return ([toshiba] if toshiba else []) + [self._subprotocol_queries()]

    def _is_query_response_valid(self, cmd: object) -> bool:
        """Accept a BB response only after it identifies the BB family."""
        if isinstance(cmd, SubProtocolQuery):
            return self._used_subprotocol
        return super()._is_query_response_valid(cast("MessageRequest", cmd))

    def _should_defer_query(self, cmd: object) -> bool:
        """Retry B5 capability probes instead of blacklisting them."""
        return isinstance(cmd, CapabilitiesQuery)

    def _defer_query(self, cmd: object) -> None:
        """Schedule a timed-out B5 capability probe for a later refresh."""
        retry_at = time.monotonic() + CAPABILITY_QUERY_RETRY_INTERVAL
        if isinstance(cmd, CapabilitiesAdditionalQuery):
            self._capability_addition_query_retry_at = retry_at
        elif isinstance(cmd, CapabilitiesQuery):
            self._capability_query_retry_at = retry_at

    def build_init_query(self) -> list[ACQuery]:
        """Return the B5 capability probes that are still due.

        The basic query is armed at construction; the additional query is armed
        only after the basic reply advertises a second frame. Each flag is
        cleared once its reply is parsed. A deferred retry advances its next
        deadline when queued, so a silent device is not probed every refresh.
        The subprotocol (BB) devices do not use B5.
        """
        if self.toshiba_protocol or self._used_subprotocol:
            return []
        queries: list[ACQuery] = []
        now = time.monotonic()
        if self._capability_query and (
            self._capability_query_retry_at is None
            or now >= self._capability_query_retry_at
        ):
            if self._capability_query_retry_at is not None:
                self._capability_query_retry_at = now + CAPABILITY_QUERY_RETRY_INTERVAL
            queries.append(CapabilitiesQuery(self._message_protocol_version))
        if self._capability_addition_query and (
            self._capability_addition_query_retry_at is None
            or now >= self._capability_addition_query_retry_at
        ):
            if self._capability_addition_query_retry_at is not None:
                self._capability_addition_query_retry_at = (
                    now + CAPABILITY_QUERY_RETRY_INTERVAL
                )
            queries.append(
                CapabilitiesAdditionalQuery(self._message_protocol_version),
            )
        return queries

    def reset_init_query(self) -> None:
        """Re-arm the B5 capability probes after a socket close.

        Mirrors the appliance-query re-arm: a reconnected device re-probes its
        capabilities from scratch rather than reusing the previous result. The
        additional probe stays disarmed until the fresh basic frame advertises a
        second frame again. Accumulated _capabilities are left in place so the
        HA integration keeps the last known set until the re-probe overwrites it.
        """
        self._capability_query = True
        self._capability_addition_query = False
        self._support_capability = False
        self._support_capability_addition = False
        self._capability_query_retry_at = None
        self._capability_addition_query_retry_at = None
        with self._breeze_mode_lock:
            self._pending_breeze_mode = None
        with self._pending_mode_state_lock:
            self._pending_controls.clear()

    def _fix_c0_temperature(self, message: MessageACResponse) -> None:
        """Correct C0 temperature encoding for verified model/subtype pairs."""
        if (
            self._model_key not in C0_TEMPERATURE_FIX_KEYS
            or message.body_type != ListTypes.C0
        ):
            return
        body = message.body
        if len(body) <= C0_OUTDOOR_TEMPERATURE_INDEX:
            return
        decimal = (
            body[C0_TEMPERATURE_DECIMAL_INDEX]
            if len(body) > C0_TEMPERATURE_DECIMAL_MIN_BODY_LENGTH
            else 0
        )
        indoor_temperature = body[C0_INDOOR_TEMPERATURE_INDEX]
        setattr(
            message,
            DeviceAttributes.indoor_temperature,
            (
                None
                if indoor_temperature == MAX_BYTE_VALUE
                else indoor_temperature / C0_TEMPERATURE_DIVISOR
                + (decimal & 0x0F) * C0_TEMPERATURE_DECIMAL_FACTOR
            ),
        )
        if body[C0_OUTDOOR_TEMPERATURE_INDEX] in C0_OUTDOOR_TEMPERATURE_PLACEHOLDERS:
            setattr(message, DeviceAttributes.outdoor_temperature, None)

    def _matches_model_identifier(self, models: frozenset[str]) -> bool:
        """Return whether the device model or cloud SN8 selects a Lua family."""
        return str(self.model) in models or self.sn8 in models

    def _display_toggle_mode(self) -> DisplayToggleMode:
        """Select the display-toggle body documented by the device Lua."""
        if self._matches_model_identifier(LUA_DISPLAY_TOGGLE_C1_MODELS):
            return DisplayToggleMode.LUA_C1
        if self._matches_model_identifier(LUA_DISPLAY_TOGGLE_61_MODELS):
            return DisplayToggleMode.LUA_61
        return DisplayToggleMode.LEGACY

    def _fix_a0_screen_display(self, message: MessageACResponse) -> None:
        """Decode the alternate A0 display layout used by newer Lua families."""
        if (
            message.body_type != ListTypes.A0
            or not self._matches_model_identifier(A0_SCREEN_DISPLAY_BYTE11_MODELS)
            or len(message.body) <= A0_SCREEN_DISPLAY_BYTE11_INDEX
            or not hasattr(message, DeviceAttributes.power)
        ):
            return
        setattr(
            message,
            DeviceAttributes.screen_display,
            (
                message.body[A0_SCREEN_DISPLAY_BYTE11_INDEX]
                & A0_SCREEN_DISPLAY_STATUS_MASK
            )
            != A0_SCREEN_DISPLAY_OFF_VALUE
            and bool(getattr(message, DeviceAttributes.power, False)),
        )

    def _log_empty_status(self, msg: bytes, /) -> None:
        """Report empty B1 replies separately from unrecognized messages."""
        if is_empty_b1_reply(msg):
            _LOGGER.debug("[%s] B1 reply contains no property values", self.device_id)
        else:
            super()._log_empty_status(msg)

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Route validated Toshiba frames before the regular AC decoder."""
        status = self.process_toshiba_message(msg)
        if status is not None:
            return status
        with self._pending_mode_state_lock:
            return self._process_midea_message(msg)

    def process_toshiba_frame(self, frame: ToshibaFrame) -> dict[str, Any] | None:
        """Decode Toshiba-specific status bodies verified against Lua."""
        status = decode_toshiba_ac_status(frame)
        if status is None:
            return None
        power = status.get(DeviceAttributes.power)
        if power is False or status.get(DeviceAttributes.swing_vertical) is True:
            status[DeviceAttributes.indirect_wind.value] = False
        if power is False:
            status[DeviceAttributes.screen_display.value] = False
        self._attributes.update(status)
        return dict(status)

    def _process_midea_message(  # noqa: C901, PLR0915
        self,
        msg: bytes,
    ) -> dict[str, Any]:
        """Midea AC device process message."""
        message = MessageACResponse(
            bytearray(msg),
            power_analysis_method=self._power_analysis_method,
            new_protocol_temperature=self._uses_new_protocol_temperature,
            wired_follow_me=self._model_capabilities.has_bb_wired_follow_me,
            bb_airflow=self._has_bb_airflow,
            # 22259015 writes mode at X20[0], not X20[5]. Dedicated
            # fresh-air writers also have their own frame preservation rules.
            standard_controls=(
                self._model_key[0] != "22259015"
                and not self._model_capabilities.has_bb_fresh_air
                and not self._model_capabilities.has_standard_bb_fresh_air
            ),
            bb_settings_known=self._bb_settings is not None,
            standard_fresh_air=(self._model_capabilities.has_standard_bb_fresh_air),
            bb_control_masks=self._model_capabilities.bb_control_masks,
        )
        self._fix_c0_temperature(message)
        self._fix_a0_screen_display(message)
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        new_status = {}
        has_fresh_air = False
        ignore_standard_fresh_air = False
        body_type = getattr(message, "body_type", None)

        if getattr(message, "has_new_protocol_temperature", False):
            self._prefer_new_protocol_temperature = True

        is_stale_c0_temperature = (
            self._prefer_new_protocol_temperature and body_type == ListTypes.C0
        )
        is_stale_a0_screen_display = (
            self._model_key in STALE_A0_SCREEN_DISPLAY_MODELS
            and body_type == ListTypes.A0
        )
        if body_type in NEW_PROTOCOL_BODY_TYPES and hasattr(
            message,
            "power_off_timer",
        ):
            # Timers reported in the 0x7e new-protocol payload: set them with
            # PropertiesSet and prefer this source over the C0 timer bytes.
            self._timers_in_new_protocol = True
        is_stale_c0_timer = self._timers_in_new_protocol and body_type == ListTypes.C0

        if isinstance(getattr(message, "bb_settings", None), bytes):
            self._bb_settings = message.bb_settings
            if hasattr(message, "bb_dry_modes"):
                self._dry_modes = message.bb_dry_modes
            # Only X11 advertises supported controls. Echoes cannot add them.
            if message.bb_is_status:
                for name in BB_SWITCHES:
                    if not hasattr(message, name):
                        continue
                    self._attributes.setdefault(DeviceAttributes(name), None)
        if hasattr(message, "used_subprotocol"):
            self._used_subprotocol = True
            if hasattr(message, "sn8_flag"):
                self._bb_sn8_flag = message.sn8_flag
            if hasattr(message, "timer"):
                self._bb_timer = message.timer
            if hasattr(message, "has_inner_cycle"):
                self._has_inner_cycle = message.has_inner_cycle
            if hasattr(message, "bb_aux_flags"):
                self._bb_aux_flags = message.bb_aux_flags
            if hasattr(message, "bb_fresh_air_remove_odor"):
                self._bb_fresh_air_remove_odor = message.bb_fresh_air_remove_odor
        if self._model_capabilities.has_bb_fresh_air and hasattr(
            message,
            "bb_fresh_air_power",
        ):
            response_attributes = vars(message)
            fresh_air_power = cast("bool", response_attributes["bb_fresh_air_power"])
            fresh_air_speed = cast(
                "int",
                response_attributes["bb_fresh_air_fan_speed"],
            )
            exhaust_power = cast(
                "bool",
                response_attributes["bb_fresh_air_exhaust_power"],
            )
            exhaust_speed = cast(
                "int",
                response_attributes["bb_fresh_air_exhaust_speed"],
            )
            fresh_air_status = {
                DeviceAttributes.fresh_air_power: fresh_air_power,
                DeviceAttributes.fresh_air_fan_speed: fresh_air_speed,
                DeviceAttributes.fresh_air_mode: self._fresh_air_mode(
                    fresh_air_power,
                    fresh_air_speed,
                    MideaACDevice._bb_fresh_air_fan_speeds,
                ),
                DeviceAttributes.fresh_air_exhaust_power: exhaust_power,
                DeviceAttributes.fresh_air_exhaust_speed: exhaust_speed,
                DeviceAttributes.fresh_air_exhaust_mode: self._fresh_air_mode(
                    exhaust_power,
                    exhaust_speed,
                    MideaACDevice._bb_fresh_air_exhaust_speeds,
                ),
            }
            self._attributes.update(fresh_air_status)
            new_status.update(
                {str(key): value for key, value in fresh_air_status.items()},
            )
        # Apply B5 capabilities before deriving state and temperature limits.
        new_status.update(self._update_capabilities(message))
        self._update_breeze_mode(message, new_status)
        has_breeze_mode = self._attributes[DeviceAttributes.breeze_mode] is not None

        self._decode_ventilation_mode(message)
        if self._model_capabilities.has_standard_bb_fresh_air and hasattr(
            message,
            "fresh_air_power",
        ):
            ignore_standard_fresh_air = self._ignore_stale_standard_fresh_air(
                bool(message.fresh_air_power),
                int(message.fresh_air_fan_speed),
                getattr(message, "fresh_air_ventilation_mode", None),
            )
            if not ignore_standard_fresh_air and hasattr(
                message,
                "bb_control_extension",
            ):
                data = vars(message)
                self._attributes.setdefault(
                    DeviceAttributes.fresh_air_ventilation_mode,
                    None,
                )
                self._bb_fresh_air_mode = cast("int", data["bb_fresh_air_mode"])
                # Keep the unreported suffix across partial X20 replies.
                extension = cast("bytes", data["bb_control_extension"])
                self._bb_control_extension[: len(extension)] = extension
        # Empty X10 slots are common on controllers without an air sensor.
        # Explicit property records can report zero even on the first update.
        for channel in AIR_QUALITY_ATTRIBUTES:
            reading = getattr(message, channel, None)
            if isinstance(reading, int) and (
                reading or body_type in NEW_PROTOCOL_BODY_TYPES
            ):
                self._attributes.setdefault(channel, None)
        for attr in self._attributes:
            if attr == DeviceAttributes.breeze_mode or (
                has_breeze_mode and attr in BREEZE_LEGACY_MODES
            ):
                continue
            if hasattr(message, str(attr)):
                if ignore_standard_fresh_air and attr in {
                    DeviceAttributes.fresh_air_ventilation_mode,
                    DeviceAttributes.fresh_air_power,
                    DeviceAttributes.fresh_air_fan_speed,
                }:
                    continue
                if (
                    self._model_capabilities.has_bb_wired_follow_me
                    and attr == DeviceAttributes.follow_me
                    and body_type != ListTypes.BB
                ):
                    continue
                if (
                    self._has_bb_airflow
                    and body_type != ListTypes.BB
                    and attr
                    in {
                        DeviceAttributes.swing_vertical,
                        DeviceAttributes.swing_horizontal,
                        DeviceAttributes.wind_ud_angle,
                        DeviceAttributes.wind_lr_angle,
                    }
                ):
                    continue
                if is_stale_c0_temperature and attr in STALE_C0_TEMPERATURE_ATTRIBUTES:
                    continue
                if (
                    is_stale_a0_screen_display
                    and attr == DeviceAttributes.screen_display
                ):
                    continue
                if is_stale_c0_timer and attr in TIMER_ATTRIBUTES:
                    continue
                value = getattr(message, str(attr))
                with self._pending_mode_state_lock:
                    control = self._pending_controls.get(attr)
                    if control is not None and (
                        control[0] == value or time.monotonic() >= control[1]
                    ):
                        del self._pending_controls[attr]
                    pending = self._pending_mode_state.get(attr)
                    if pending is not None:
                        expected, set_at = pending
                        if value == expected:
                            self._pending_mode_state.pop(attr, None)
                        elif time.monotonic() - set_at < PENDING_MODE_STATE_TIMEOUT:
                            _LOGGER.debug(
                                "[%s] Ignoring stale %s status %s while awaiting %s",
                                self.device_id,
                                attr,
                                value,
                                expected,
                            )
                            continue
                        else:
                            self._pending_mode_state.pop(attr, None)
                    if attr == DeviceAttributes.fresh_air_power:
                        has_fresh_air = True
                    # wind_lr_angle
                    if attr == DeviceAttributes.wind_lr_angle:
                        self._attributes[attr] = MideaACDevice._wind_lr_angles.get(
                            value,
                        )
                    # wind_ud_angle
                    elif attr == DeviceAttributes.wind_ud_angle:
                        self._attributes[attr] = MideaACDevice._wind_ud_angles.get(
                            value,
                        )
                    # rate_select
                    elif attr == DeviceAttributes.rate_select:
                        self._attributes[attr] = self._rate_select_map().get(value)
                    # Expose the Lua defrostingStep values as stable semantic states.
                    elif attr == DeviceAttributes.defrost_phase:
                        self._attributes[attr] = MideaACDevice._defrost_phases.get(
                            value,
                        )
                    else:
                        self._attributes[attr] = value
                    if attr in {DeviceAttributes.power, DeviceAttributes.mode}:
                        self._pending_mode_state_generation += 1
                    new_status[str(attr)] = self._attributes[attr]
        self._confirm_wired_follow_me(message)
        if self._has_bb_airflow:
            self._update_bb_airflow(message)
        if has_fresh_air:
            speed = self._attributes[DeviceAttributes.fresh_air_fan_speed]
            # Extended X11 reports continuous speeds below the first preset.
            # Keep byte 16 unchanged for subsequent full-state writes.
            if self._model_capabilities.bb_control_masks and speed > 0:
                speed = max(speed, BB_FRESH_AIR_SILENT_SPEED)
            preset = self._fresh_air_mode(
                self._attributes[DeviceAttributes.fresh_air_power],
                speed,
                self._fresh_air_fan_speeds,
            )
            self._attributes[DeviceAttributes.fresh_air_mode] = preset
            new_status[DeviceAttributes.fresh_air_mode.value] = preset
        if not has_breeze_mode and (
            not self._attributes[DeviceAttributes.power]
            or (
                DeviceAttributes.swing_vertical in new_status
                and self._attributes[DeviceAttributes.swing_vertical]
            )
        ):
            self._attributes[DeviceAttributes.indirect_wind] = False
            new_status[DeviceAttributes.indirect_wind.value] = False
        if not self._attributes[DeviceAttributes.power]:
            self._attributes[DeviceAttributes.screen_display] = False
            new_status[DeviceAttributes.screen_display.value] = False
        if self._attributes[DeviceAttributes.fresh_air_1] is not None:
            self._fresh_air_version = DeviceAttributes.fresh_air_1
        elif self._attributes[DeviceAttributes.fresh_air_2] is not None:
            self._fresh_air_version = DeviceAttributes.fresh_air_2
        # Derive the tri-state aux_heat_mode from the two independent electric
        # aux-heat flags the status body carries (aux_heating / PTCValue and
        # independent_ptc). independent_ptc ("single" electric heat) takes
        # precedence when both are set, matching the vendor lua decode order.
        if hasattr(message, "independent_ptc") or hasattr(message, "aux_heating"):
            independent_ptc = bool(getattr(message, "independent_ptc", False))
            aux_heating = bool(getattr(message, "aux_heating", False))
            if independent_ptc:
                aux_heat_mode = AUX_HEAT_MODE_AUX_ONLY
            elif aux_heating:
                aux_heat_mode = AUX_HEAT_MODE_AUX_HEAT
            else:
                aux_heat_mode = AUX_HEAT_MODE_OFF
            self._attributes[DeviceAttributes.aux_heat_mode] = aux_heat_mode
            new_status[DeviceAttributes.aux_heat_mode.value] = aux_heat_mode
        if hasattr(message, "ieco_number"):
            self._ieco_number = message.ieco_number
        if hasattr(message, "self_clean_active"):
            active = message.self_clean_active
            update_self_clean = True
            if self._pending_self_clean is not None:
                expected, set_at = self._pending_self_clean
                elapsed = time.monotonic() - set_at
                if active == expected or elapsed >= self._self_clean_pending_timeout:
                    self._pending_self_clean = None
                else:
                    _LOGGER.debug(
                        "[%s] Ignoring stale self-clean status %s while awaiting %s",
                        self.device_id,
                        active,
                        expected,
                    )
                    update_self_clean = False
            if update_self_clean:
                self._attributes[DeviceAttributes.self_clean] = active
                new_status[DeviceAttributes.self_clean.value] = active
        if hasattr(message, "degerming_active"):
            self._attributes[DeviceAttributes.degerming] = message.degerming_active
            new_status[DeviceAttributes.degerming.value] = message.degerming_active
        if hasattr(message, "light_sensitive_active"):
            self._attributes[DeviceAttributes.light_sensitive] = (
                message.light_sensitive_active
            )
            new_status[DeviceAttributes.light_sensitive.value] = (
                message.light_sensitive_active
            )
        if self._model_capabilities.bb_control_masks:
            with self._pending_mode_state_lock:
                new_status.update(self._update_fresh_air_switches(message))
        new_status.update(self._refresh_temperature_limits())
        new_status.update(self._process_air_records(message))
        return new_status

    def _decode_ventilation_mode(self, message: MessageACResponse) -> None:
        """Decode X11/X20 with the menu selected by X10, in either reply order."""
        if hasattr(message, "special_ventilation"):
            self._ventilation_modes = (
                BB_SPECIAL_VENTILATION_MODES
                if message.special_ventilation
                else BB_FRESH_AIR_VENTILATION_MODES
            )
            if not self._standard_fresh_air_state_known:
                return
            mode = self._bb_fresh_air_mode
        elif hasattr(message, "bb_fresh_air_mode"):
            mode = message.bb_fresh_air_mode
        else:
            return
        message.fresh_air_ventilation_mode = next(
            (
                name
                for name, (code, mask, bits) in self._ventilation_modes.items()
                if code == mode and self._bb_aux_flags & mask == bits
            ),
            None,
        )

    def _process_air_records(self, message: MessageACResponse) -> dict[str, Any]:
        """Cache raw air records and derive the shared auxiliary fan mode.

        ``auxiliary_fan_mode`` is the shared speed translated to a name; it
        reads "off" when no air function is active.
        """
        new_status: dict[str, Any] = {}
        if hasattr(message, "fresh_air_1_tail"):
            self._fresh_air_1_tail = message.fresh_air_1_tail
        records = getattr(message, "air_records", {})
        # A silent 0x0233 report still changes power. Keep the last shared
        # gear so a later speed command only targets active functions.
        fresh = self._air_records.get(CapabilityTag.fresh_air_1)
        if fresh is not None and hasattr(message, "fresh_air_1_power"):
            fresh[0] = message.fresh_air_1_power
        elif not records:
            return new_status
        self._air_records.update(records)
        # Only an active record in this reply can change the shared gear.
        for record in records.values():
            if record[0] == AIR_RECORD_POWER_ON:
                new_status.update(
                    self._sync_active_air_speed(record[AIR_RECORD_SPEED_INDEX]),
                )
                break
        mode = self._auxiliary_fan_speeds.get(self._effective_air_speed(0), "off")
        self._attributes[DeviceAttributes.auxiliary_fan_mode] = mode
        new_status[DeviceAttributes.auxiliary_fan_mode.value] = mode
        return new_status

    @property
    def _supports_breeze_mode(self) -> bool:
        """Use the combined Breeze control advertised by Lua's B5 0x0043."""
        return (
            not self.toshiba_protocol
            and not self._used_subprotocol
            and self.capabilities.get(CapabilityTag.gentle_wind_sense.name)
            == B5_BREEZE_MODE_SUPPORTED
        )

    def _update_breeze_mode(
        self,
        message: MessageACResponse,
        status: dict[str, Any],
    ) -> None:
        """Derive the legacy flags from the reported combined Breeze mode."""
        with self._breeze_mode_lock:
            attr = DeviceAttributes.breeze_mode
            previous = self._attributes[attr]
            reported = getattr(message, attr, None)
            mode = (reported or previous) if self._supports_breeze_mode else None
            pending = self._pending_breeze_mode
            if mode is None or (pending is not None and reported == pending[0]):
                self._pending_breeze_mode = None
            if mode == previous:
                return
            self._attributes[attr] = status[attr] = mode
            for legacy_attr, legacy_mode in BREEZE_LEGACY_MODES.items():
                # When combined support is withdrawn, await a legacy report.
                enabled = None if mode is None else mode == legacy_mode
                self._attributes[legacy_attr] = status[legacy_attr] = enabled

    @staticmethod
    def _fresh_air_mode(
        power: bool,
        speed: int,
        presets: dict[int, str],
    ) -> str:
        """Return the fresh-air preset represented by a reported speed."""
        if not power:
            return "off"
        mode = "off"
        for threshold, name in presets.items():
            if speed < threshold:
                break
            mode = name
        return mode

    def _confirm_wired_follow_me(self, message: MessageACResponse) -> None:
        """Clear the pending write when a BB status reports the requested value."""
        pending = self._pending_wired_follow_me
        if (
            pending is not None
            and message.body_type == ListTypes.BB
            and getattr(message, "follow_me", None) is pending[0]
        ):
            self._pending_wired_follow_me = None

    def _wired_follow_me_for_full_write(self) -> bool:
        """Keep a recent command in full writes until status catches up."""
        pending = self._pending_wired_follow_me
        if pending is not None and time.monotonic() < pending[1]:
            return pending[0]
        return bool(self._attributes[DeviceAttributes.follow_me])

    @property
    def _self_clean_pending_timeout(self) -> int:
        """Return the stale-status window for a pending self-clean command."""
        return (
            self._refresh_interval
            if self._refresh_interval > 0
            else self._default_refresh_interval
        )

    def _update_capabilities(self, message: MessageACResponse) -> dict[str, Any]:
        """Merge B5 capability flags and advance the capability query state.

        A B5 reply resolves the query it answered: the basic frame clears
        _capability_query (and arms the additional query when the device
        advertises a second frame), while the additional frame clears
        _capability_addition_query. Once cleared here, the successful query is
        never re-sent.

        Returns a status update carrying the merged ``capabilities`` dict so the
        consumer (e.g. the HA integration, which reads ``device.capabilities``)
        is notified as soon as a frame is decoded, instead of holding the empty
        dict seen at initialization. Returns an empty dict for non-B5 messages.
        """
        if not hasattr(message, "capabilities"):
            return {}
        self._capabilities.update(message.capabilities)

        additional_pending = self._capability_addition_query
        if additional_pending:
            # This reply answers the additional (all_second_frame) query.
            self._support_capability_addition = True
            self._capability_addition_query = False
            self._capability_addition_query_retry_at = None
        else:
            # This reply answers the basic (all_first_frame) query.
            self._support_capability = True
            self._capability_query = False
            self._capability_query_retry_at = None
            if getattr(message, "additional_capabilities", False):
                # Device advertises a second frame; arm the additional query so
                # the next refresh_status() prepends it.
                self._capability_addition_query = True

        _LOGGER.debug(
            "[%s] Capability state: support=%s support_addition=%s "
            "addition_pending=%s merged=%s",
            self.device_id,
            self._support_capability,
            self._support_capability_addition,
            self._capability_addition_query,
            self._capabilities,
        )
        # Publish the effective (merged) map so downstream consumers see the
        # customize overrides too; it is already a fresh dict per access.
        return {"capabilities": self.capabilities}

    @property
    def capabilities(self) -> dict[str, CapabilityValue]:
        """Return the effective capability flags for the device.

        This is the B5-parsed capability map overlaid with the user's customize
        overrides, so a customize entry wins over whatever the device reported
        (or failed to report).
        """
        return {**self._capabilities, **self._customize_capabilities}

    @property
    def supported_hvac_modes(self) -> list[str]:
        """Return list of supported HVAC modes for Home Assistant.

        Priority: customize > B5 capabilities > default full set.

        Maps device modes to HA climate entity modes:
        - off (always supported)
        - auto, cool, heat, dry, fan_only

        Returns:
            List of HA-compatible HVAC mode strings in canonical order.

        """
        # Priority 1: customize override (if "modes" explicitly set)
        if "modes" in self._customize_capabilities:
            modes = ["off"]
            customize_modes_raw = self._customize_capabilities["modes"]
            customize_modes = (
                customize_modes_raw if isinstance(customize_modes_raw, list) else []
            )
            mode_map = ["auto", "cool", "heat", "dry"]
            modes.extend(mode for mode in mode_map if mode in customize_modes)
            # fan_only: only if explicitly enabled in customize
            if self._customize_capabilities.get("fan_only"):
                modes.append("fan_only")
            return modes

        # Priority 2: B5 capabilities (if device reported B5 response)
        if "modes" in self._capabilities:
            modes = ["off"]
            device_modes_raw = self._capabilities.get("modes", [])
            device_modes = (
                device_modes_raw if isinstance(device_modes_raw, list) else []
            )
            mode_map = ["auto", "cool", "heat", "dry"]
            modes.extend(mode for mode in mode_map if mode in device_modes)
            # fan_only: only if explicitly enabled in customize
            if self._customize_capabilities.get("fan_only"):
                modes.append("fan_only")
            return modes

        # Priority 3: default full set (for devices without B5 support)
        modes = ["off", "auto", "cool", "heat", "dry"]
        # fan_only: only if explicitly enabled in customize
        if self._customize_capabilities.get("fan_only"):
            modes.append("fan_only")
        return modes

    @property
    def supported_fan_modes(self) -> list[str]:
        """Return list of supported fan modes for Home Assistant.

        Priority: customize > B5 capabilities > default full set.

        Maps device fan speeds to HA fan mode names in canonical order.
        Special case: if "custom" is in the list, return full set.

        Returns:
            List of HA-compatible fan mode strings.

        """
        fan_map = ["auto", "silent", "low", "medium", "high", "custom"]

        # Priority 1: customize override (if "fan_speeds" explicitly set)
        if "fan_speeds" in self._customize_capabilities:
            customize_speeds_raw = self._customize_capabilities["fan_speeds"]
            customize_speeds = (
                customize_speeds_raw if isinstance(customize_speeds_raw, list) else []
            )
            return [speed for speed in fan_map if speed in customize_speeds]

        # Priority 2: B5 capabilities (if device reported B5 response)
        if "fan_speeds" in self._capabilities:
            device_speeds_raw = self._capabilities.get("fan_speeds", [])
            device_speeds = (
                device_speeds_raw if isinstance(device_speeds_raw, list) else []
            )
            # If custom is in the list, return full set
            if "custom" in device_speeds:
                return fan_map
            return [speed for speed in fan_map if speed in device_speeds]

        # Priority 3: default full set (for devices without B5 support)
        return fan_map

    @property
    def supported_swing_modes(self) -> list[str]:
        """Return list of supported swing modes for Home Assistant.

        Priority: customize > B5 capabilities > default full set.

        Derives combined swing modes from device capabilities:
        - off (always supported - no swing)
        - vertical (if vertical in capabilities)
        - horizontal (if horizontal in capabilities)
        - both (if both vertical and horizontal supported)

        Returns:
            List of HA-compatible swing mode strings.

        """
        modes = ["off"]  # Always supported

        # Priority 1: customize override (if "swing_modes" explicitly set)
        if "swing_modes" in self._customize_capabilities:
            directions_raw = self._customize_capabilities["swing_modes"]
            directions = directions_raw if isinstance(directions_raw, list) else []
            has_vertical = "vertical" in directions
            has_horizontal = "horizontal" in directions
            if has_vertical:
                modes.append("vertical")
            if has_horizontal:
                modes.append("horizontal")
            if has_vertical and has_horizontal:
                modes.append("both")
            return modes

        # Priority 2: B5 capabilities (if device reported B5 response)
        if "swing_modes" in self._capabilities:
            directions_raw = self._capabilities.get("swing_modes", [])
            directions = directions_raw if isinstance(directions_raw, list) else []
            has_vertical = "vertical" in directions
            has_horizontal = "horizontal" in directions
            if has_vertical:
                modes.append("vertical")
            if has_horizontal:
                modes.append("horizontal")
            if has_vertical and has_horizontal:
                modes.append("both")
            return modes

        # Priority 3: default full set (for devices without B5 support)
        return ["off", "vertical", "horizontal", "both"]

    @property
    def supported_preset_modes(self) -> list[str]:
        """Return list of supported preset modes for Home Assistant.

        Priority: customize > B5 capabilities > default basic set.

        Default presets (always available):
        - none, comfort, eco, boost, sleep

        B5-only presets (only if reported by device):
        - ieco (if ieco in capabilities)

        Returns:
            List of HA-compatible preset mode strings.

        """
        # Priority 1: customize override
        # Check if customize has explicit preset feature flags
        has_customize_features = any(
            key in self._customize_capabilities
            for key in [
                "eco_mode",
                "ieco",
                "turbo_cool",
                "turbo_heat",
                "sleep_mode",
                "comfort_mode",
            ]
        )

        if has_customize_features:
            # Use merged capabilities (customize overrides B5)
            caps = {**self._capabilities, **self._customize_capabilities}
            presets = ["none"]
            if caps.get("comfort_mode", True):
                presets.append("comfort")
            if caps.get("eco_mode"):
                presets.append("eco")
            if caps.get("turbo_cool") or caps.get("turbo_heat"):
                presets.append("boost")
            if caps.get("sleep_mode", True):
                presets.append("sleep")
            if caps.get("ieco"):
                presets.append("ieco")
            return presets

        # Priority 2: B5 capabilities (if device reported B5 response)
        if self._capabilities:
            caps = self._capabilities
            # Check if we have modes (indicator of B5 support)
            if "modes" in caps:
                presets = ["none", "comfort"]  # always available
                if caps.get("eco_mode"):
                    presets.append("eco")
                if caps.get("turbo_cool") or caps.get("turbo_heat"):
                    presets.append("boost")
                presets.append("sleep")  # always available
                # B5-only presets
                if caps.get("ieco"):
                    presets.append("ieco")
                return presets

        # Priority 3: default basic set (for devices without B5 support)
        return ["none", "comfort", "eco", "boost", "sleep"]

    def _capability_temperature_limits(self) -> tuple[float, float] | None:
        """Return the capability setpoint limits for the current mode, if any.

        Reads the per-mode limits from the merged ``capabilities`` map (the
        nested ``temperature`` entry). An unknown mode (e.g. 0 when off) falls
        back to the cool range.
        """
        temperature = self.capabilities.get("temperature")
        if not isinstance(temperature, dict):
            return None
        mode = self._attributes[DeviceAttributes.mode]
        range_key = TEMPERATURE_LIMIT_MODE_KEYS.get(
            mode,
            TEMPERATURE_LIMIT_DEFAULT_KEY,
        )
        limits = temperature.get(range_key)
        if not isinstance(limits, dict):
            return None
        # Validate that both min and max keys exist before indexing
        if "min" not in limits or "max" not in limits:
            return None
        return (limits["min"], limits["max"])

    def _refresh_temperature_limits(self) -> dict[str, Any]:
        """Resolve min/max setpoint limits, returning only changed values.

        Priority: customize option > capability response > None (the consumer
        then falls back to its own default range).

        The limits depend on the merged capabilities and the current mode, so
        they are re-evaluated for every message. Only the keys whose value
        actually changed are returned, so an unrelated status frame (power,
        humidity, compressor power, ...) does not carry redundant min/max
        entries in its update.
        """
        capability_limits = self._capability_temperature_limits()
        minimum = self._customize_min_temperature
        if minimum is None and capability_limits is not None:
            minimum = capability_limits[0]
        maximum = self._customize_max_temperature
        if maximum is None and capability_limits is not None:
            maximum = capability_limits[1]
        changed: dict[str, Any] = {}
        if minimum != self._attributes[DeviceAttributes.min_temperature]:
            self._attributes[DeviceAttributes.min_temperature] = minimum
            changed[DeviceAttributes.min_temperature.value] = minimum
        if maximum != self._attributes[DeviceAttributes.max_temperature]:
            self._attributes[DeviceAttributes.max_temperature] = maximum
            changed[DeviceAttributes.max_temperature.value] = maximum
        return changed

    def _refresh_temperature_limits_after_mode_change(
        self,
        previous_mode: bool | float | str,
        new_mode: bool | float | str,
    ) -> dict[str, Any]:
        """Refresh limits only when the mode actually changes."""
        if previous_mode == new_mode:
            return {}
        return self._refresh_temperature_limits()

    def _apply_pending_controls(
        self,
        message: StateSet | MessageSubProtocolSet,
    ) -> None:
        """Carry only unconfirmed user changes into the next full-state frame."""
        with self._pending_mode_state_lock:
            if not self._pending_controls:
                return
            now = time.monotonic()
            for attr, (value, deadline) in self._pending_controls.copy().items():
                if now >= deadline:
                    del self._pending_controls[attr]
                elif hasattr(message, attr):
                    if value and attr in EXCLUSIVE_MODES:
                        self._reset_exclusive_modes(message, attr)
                    setattr(message, attr, value)

    def _remember_controls(
        self,
        message: StateSet | MessageSubProtocolSet,
        *fields: DeviceAttributes,
    ) -> None:
        """Record explicit fields only; later unrelated writes keep their deadline."""
        deadline = time.monotonic() + PENDING_MODE_STATE_TIMEOUT
        for attr in fields:
            if hasattr(message, attr):
                self._pending_controls[attr] = (getattr(message, attr), deadline)

    def _remember_attribute(
        self,
        message: StateSet | MessageSubProtocolSet,
        attr: str,
        previous_mode: int | None,
    ) -> None:
        """Include changes implied by the AC's existing mode and preset rules."""
        if attr == DeviceAttributes.mode:
            self._pending_controls.pop(DeviceAttributes.power, None)
            if previous_mode == DRY_MODE:
                self._remember_controls(message, DeviceAttributes.fan_speed)
            if self._attributes[DeviceAttributes.dry] or (
                DeviceAttributes.dry in self._pending_controls
            ):
                self._remember_controls(message, DeviceAttributes.dry)
        elif attr in EXCLUSIVE_MODES:
            # Carry the requested preset and any preset it actually cancelled.
            changed = (
                field
                for field in EXCLUSIVE_MODES
                if field == attr
                or self._attributes.get(field)
                or field in self._pending_controls
            )
            self._remember_controls(message, *changed)
        elif attr in (
            DeviceAttributes.power,
            DeviceAttributes.target_temperature,
            DeviceAttributes.fan_speed,
            DeviceAttributes.dry,
        ) or (isinstance(message, StateSet) and attr in STATE_SET_CONTROLS):
            # BB swing already has a per-writer guard for each airflow axis.
            self._remember_controls(message, DeviceAttributes(attr))

    def make_message_set(self) -> StateSet:
        """Midea AC device make message set."""
        message = StateSet(self._message_protocol_version)
        message.power = self._attributes[DeviceAttributes.power]
        message.follow_me = self._attributes[DeviceAttributes.follow_me]
        message.prompt_tone = self._attributes[DeviceAttributes.prompt_tone]
        message.mode = self._attributes[DeviceAttributes.mode]
        message.target_temperature = self._attributes[
            DeviceAttributes.target_temperature
        ]
        message.fan_speed = self._attributes[DeviceAttributes.fan_speed]
        message.swing_vertical = self._attributes[DeviceAttributes.swing_vertical]
        message.swing_horizontal = self._attributes[DeviceAttributes.swing_horizontal]
        message.boost_mode = self._attributes[DeviceAttributes.boost_mode]
        message.power_saving = self._attributes[DeviceAttributes.power_saving]
        message.smart_eye = self._attributes[DeviceAttributes.smart_eye]
        message.dry = self._attributes[DeviceAttributes.dry]
        message.eco_mode = self._attributes[DeviceAttributes.eco_mode]
        message.aux_heating = self._attributes[DeviceAttributes.aux_heating]
        # Carry the single electric aux-heat flag (independent_ptc) so a
        # StateSet built for an unrelated change does not clear it.
        message.independent_ptc = (
            self._attributes[DeviceAttributes.aux_heat_mode] == AUX_HEAT_MODE_AUX_ONLY
        )
        message.sleep_mode = self._attributes[DeviceAttributes.sleep_mode]
        message.natural_wind = self._attributes[DeviceAttributes.natural_wind]
        message.temp_fahrenheit = self._attributes[DeviceAttributes.temp_fahrenheit]
        message.frost_protect = self._attributes[DeviceAttributes.frost_protect]
        message.comfort_mode = self._attributes[DeviceAttributes.comfort_mode]
        message.anion = self._attributes[DeviceAttributes.anion]
        # Timer bytes 00 00 00 clear armed timers, so carry the armed ones
        # forward, as the vendor app does for every command except power
        # on/off. With no timer armed the bytes stay 00 00 00 as before.
        power_on_timer = self._attributes[DeviceAttributes.power_on_timer] or 0
        power_off_timer = self._attributes[DeviceAttributes.power_off_timer] or 0
        if power_on_timer > 0 or power_off_timer > 0:
            message.power_on_timer = power_on_timer
            message.power_off_timer = power_off_timer
        self._apply_pending_controls(message)
        return message

    def make_newprotocol_message_set(
        self,
        attr: str,
        value: bool | float | str,
    ) -> PropertiesSet:
        """Midea AC device make newprotocol message set."""
        message = PropertiesSet(self._message_protocol_version)

        # wind_lr_angle
        if attr == DeviceAttributes.wind_lr_angle:
            message.wind_lr_angle = MideaACDevice.get_dict_key_by_value(
                "_wind_lr_angles",
                str(value),
            )
        # wind_ud_angle
        elif attr == DeviceAttributes.wind_ud_angle:
            message.wind_ud_angle = MideaACDevice.get_dict_key_by_value(
                "_wind_ud_angles",
                str(value),
            )
        # fresh_air_power
        elif attr == DeviceAttributes.fresh_air_power:
            if self._fresh_air_version is not None:
                setattr(
                    message,
                    str(self._fresh_air_version),
                    [value, self._attributes[DeviceAttributes.fresh_air_fan_speed]],
                )
        # fresh_air_mode
        elif attr == DeviceAttributes.fresh_air_mode:
            if value in MideaACDevice._fresh_air_fan_speeds.values():
                speed = list(MideaACDevice._fresh_air_fan_speeds.keys())[
                    list(MideaACDevice._fresh_air_fan_speeds.values()).index(
                        str(value),
                    )
                ]
                fresh_air = (
                    [True, speed]
                    if speed > 0
                    else [
                        False,
                        self._attributes[DeviceAttributes.fresh_air_fan_speed],
                    ]
                )
                setattr(message, str(self._fresh_air_version), fresh_air)
            elif not value:
                setattr(
                    message,
                    str(self._fresh_air_version),
                    [False, self._attributes[DeviceAttributes.fresh_air_fan_speed]],
                )
        # fresh_air_fan_speed
        elif attr == DeviceAttributes.fresh_air_fan_speed:
            if self._fresh_air_version is not None:
                fresh_air = (
                    [True, int(value)]
                    if int(value) > 0
                    else [
                        False,
                        self._attributes[DeviceAttributes.fresh_air_fan_speed],
                    ]
                )
                setattr(message, str(self._fresh_air_version), fresh_air)
        # rate_select
        elif attr == DeviceAttributes.rate_select:
            rate_map = self._rate_select_map()
            message.rate_select = next(
                (key for key, val in rate_map.items() if val == str(value)),
                None,
            )
        # iECO on/off — echo the last reported gear number
        elif attr == DeviceAttributes.ieco:
            message.ieco = bool(value)
            message.ieco_number = self._ieco_number
        elif attr == DeviceAttributes.cool_power_saving:
            message.cool_power_saving = bool(value)
        elif attr == DeviceAttributes.out_silent:
            message.out_silent = bool(value)
            capability_value = self.capabilities.get(DeviceAttributes.out_silent.value)
            if (
                isinstance(capability_value, int)
                and not isinstance(capability_value, bool)
                and 0 < capability_value <= MAX_BYTE_VALUE
            ):
                message.out_silent_on_value = capability_value
        # indirect_wind, screen_display_alternate, breezeless, breeze_mode
        else:
            setattr(message, str(attr), value)
        if self._fresh_air_1_tail is not None:
            message.fresh_air_1_tail = self._fresh_air_1_tail
        # read current prompt_tone for current set action
        message.prompt_tone = self._attributes[DeviceAttributes.prompt_tone]

        return message

    def make_subprotocol_message_set(self) -> MessageSubProtocolSet:
        """Build a full BB write from one fresh-air snapshot."""
        message = self._base_subprotocol_message()
        if self._model_capabilities.has_standard_bb_fresh_air:
            fresh_air = self._standard_fresh_air_for_write(time.monotonic())
            if fresh_air is not None:
                self._apply_standard_fresh_air(message, *fresh_air)
        return message

    def _base_subprotocol_message(self) -> MessageSubProtocolSet:
        """Copy the shared BB fields before applying fresh-air controls."""
        message = MessageSubProtocolSet(self._message_protocol_version)
        message.power = self._attributes[DeviceAttributes.power]
        if self._model_capabilities.has_bb_wired_follow_me:
            message.wired_follow_me = self._wired_follow_me_for_full_write()
        else:
            message.follow_me = self._attributes[DeviceAttributes.follow_me]
        message.prompt_tone = self._attributes[DeviceAttributes.prompt_tone]
        message.aux_heating = self._attributes[DeviceAttributes.aux_heating]
        message.mode = self._attributes[DeviceAttributes.mode]
        message.target_temperature = self._attributes[
            DeviceAttributes.target_temperature
        ]
        message.fan_speed = self._attributes[DeviceAttributes.fan_speed]
        message.boost_mode = self._attributes[DeviceAttributes.boost_mode]
        message.dry = self._attributes[DeviceAttributes.dry]
        message.eco_mode = self._attributes[DeviceAttributes.eco_mode]
        message.sleep_mode = self._attributes[DeviceAttributes.sleep_mode]
        message.bb_airflow = self._has_bb_airflow
        message.bb_settings = self._bb_settings
        message.sn8_flag = self._bb_sn8_flag
        message.timer = self._bb_timer
        self._refresh_bb_aux_flags(message)
        self._apply_pending_controls(message)
        return message

    def _apply_standard_fresh_air(
        self,
        message: MessageSubProtocolSet,
        power: bool,
        speed: int,
        mode: str | None,
    ) -> None:
        """Encode power, speed and ventilation from the same snapshot."""
        message.fresh_air_fan_speed = speed
        if self._model_capabilities.bb_control_masks:
            message.fresh_air_mode = self._bb_fresh_air_mode
            # A stale report may update shared flags but cannot replace the
            # strength bit belonging to the last accepted ventilation mode.
            mode = mode or self._attributes.get(
                DeviceAttributes.fresh_air_ventilation_mode,
            )
            if mode is not None and mode in self._ventilation_modes:
                message.fresh_air_mode, mask, bits = self._ventilation_modes[mode]
                message.bb_aux_flags = (message.bb_aux_flags & ~mask) | bits
            message.bb_control_extension = bytes(self._bb_control_extension)
            message.bb_aux_flags &= ~BB_NEW_WIND_MACHINE_MASK
            if power:
                message.bb_aux_flags |= BB_NEW_WIND_MACHINE_MASK
            return
        message.fresh_air_mode = (
            BB_STANDARD_FRESH_AIR_ON if power else BB_STANDARD_FRESH_AIR_OFF
        )

    def _refresh_bb_aux_flags(self, message: MessageSubProtocolSet) -> None:
        """Preserve shared BB state while leaving wired Follow Me to its setter."""
        message.bb_aux_flags = self._bb_aux_flags
        if self._model_capabilities.has_bb_wired_follow_me:
            message.bb_aux_flags &= ~BB_WIRED_FOLLOW_ME_MASK
        message.fresh_air_remove_odor = bool(self._bb_fresh_air_remove_odor)
        for attr, (enabled, deadline) in self._pending_fresh_switches.copy().items():
            if time.monotonic() < deadline:
                self._apply_fresh_air_switch(message, attr, enabled)

    @staticmethod
    def _apply_fresh_air_switch(
        message: MessageSubProtocolSet,
        attr: str,
        enabled: bool,
    ) -> None:
        """Change only the requested X20 bit, preserving all other peripheral flags."""
        if attr == DeviceAttributes.fresh_air_link:
            message.bb_aux_flags &= ~BB_FRESH_AIR_LINK_MASK
            if enabled:
                message.bb_aux_flags |= BB_FRESH_AIR_LINK_MASK
        else:
            message.fresh_air_remove_odor = enabled

    def build_send(
        self,
        cmd: MessageRequest,
        query: bool = False,
        on_sent: Callable[[], None] | None = None,
    ) -> None:
        """Merge pending BB state immediately before serializing a full write."""
        if not isinstance(cmd, MessageSubProtocolSet) or not (
            cmd.bb_airflow or self._model_capabilities.has_standard_bb_fresh_air
        ):
            super().build_send(cmd, query, on_sent)
            return
        # Extended X20 rewrites the complete AC state, including timer fields.
        if (
            self._model_capabilities.bb_control_masks
            and not self._standard_fresh_air_state_known
        ):
            raise MideaLanError(
                "Fresh-air state is unknown; wait for the initial X11 status",
            )

        with self._stream_state_lock:
            writer = self._writer
            loop = self._stream_loop
        if writer is not None and loop is not None and _running_loop() is not loop:
            loop.call_soon_threadsafe(
                self._send_scheduled_bb_control,
                writer,
                cmd,
                query,
                on_sent,
            )
            return
        self._send_bb_control(writer, cmd, query, on_sent)

    def _send_standard_bb_fresh_air(
        self,
        cmd: MessageSubProtocolSet,
        query: bool,
        on_sent: Callable[[], None] | None,
    ) -> None:
        """Preserve confirmed or pending fresh-air state in every full BB write."""
        requested = cmd.requested_fresh_air
        current = self._standard_fresh_air_for_write(time.monotonic())
        if requested is not None:
            power, target_speed = requested
            speed = target_speed or (
                current[1] if current else BB_STANDARD_FRESH_AIR_DEFAULT_SPEED
            )
        elif current is not None:
            power, speed, _ = current
        else:
            raise MideaLanError(
                "Fresh-air state is unknown; wait for the initial X11 status",
            )
        mode = cmd.requested_fresh_air_ventilation_mode or (
            current[2] if current else None
        )
        change = cmd.bb_switch_change
        if change is not None:
            attr, enabled = change
            if not power or self._attributes.get(attr) is None:
                return
            self._apply_fresh_air_switch(cmd, attr, enabled)
        self._apply_standard_fresh_air(cmd, power, speed, mode)

        def confirm_write() -> None:
            with self._pending_mode_state_lock:
                if change is not None:
                    self._pending_fresh_switches[change[0]] = (
                        change[1],
                        time.monotonic() + BB_STANDARD_FRESH_AIR_WRITE_GRACE_PERIOD,
                    )
                self._pending_standard_fresh_air = (
                    power,
                    speed,
                    time.monotonic() + BB_STANDARD_FRESH_AIR_WRITE_GRACE_PERIOD,
                    mode,
                )
            if on_sent is not None:
                on_sent()

        super().build_send(
            cmd,
            query,
            confirm_write
            if requested or cmd.requested_fresh_air_ventilation_mode or change
            else on_sent,
        )

    def _limit_bb_fresh_air_speed(self, speed: int) -> int:
        """Keep the Lua speed range for extended X20 and percentages otherwise."""
        maximum = (
            BB_X20_FRESH_AIR_MAX_SPEED
            if self._model_capabilities.bb_control_masks
            else 100
        )
        return max(0, min(speed, maximum))

    def _standard_fresh_air_for_write(
        self,
        now: float,
    ) -> tuple[bool, int, str | None] | None:
        """Return pending intent, confirmed state, or None while state is unknown."""
        pending = self._pending_standard_fresh_air
        if pending is not None and now < pending[2]:
            return pending[0], pending[1], pending[3]
        if not self._standard_fresh_air_state_known:
            return None
        return (
            bool(self._attributes[DeviceAttributes.fresh_air_power]),
            max(
                BB_STANDARD_FRESH_AIR_DEFAULT_SPEED,
                self._limit_bb_fresh_air_speed(
                    int(self._attributes[DeviceAttributes.fresh_air_fan_speed] or 0),
                ),
            ),
            None,
        )

    def _ignore_stale_standard_fresh_air(
        self,
        power: bool,
        speed: int,
        mode: str | None = None,
    ) -> bool:
        """Ignore an old report while a successfully sent intent is pending."""
        with self._pending_mode_state_lock:
            self._standard_fresh_air_state_known = True
            pending = self._pending_standard_fresh_air
            if pending is None:
                return False
            expected_power, expected_speed, deadline, expected_mode = pending
            if (
                (power, speed) == (expected_power, expected_speed)
                and (expected_mode is None or expected_mode == mode)
            ) or (time.monotonic() >= deadline):
                self._pending_standard_fresh_air = None
                return False
            return True

    def _send_scheduled_bb_control(
        self,
        writer: "StreamWriter",
        cmd: MessageSubProtocolSet,
        query: bool,
        on_sent: Callable[[], None] | None,
    ) -> None:
        """Handle deferred LAN write failures on the device's stream loop."""
        try:
            self._send_bb_control(writer, cmd, query, on_sent)
        except (MideaLanError, OSError, RuntimeError, ValueError):
            _LOGGER.debug(
                "[%s] Scheduled BB control send failed",
                self.device_id,
                exc_info=True,
            )
            self.close_socket()

    def _send_bb_control(
        self,
        writer: "StreamWriter | None",
        cmd: MessageSubProtocolSet,
        query: bool,
        on_sent: Callable[[], None] | None,
    ) -> None:
        with self._pending_mode_state_lock:
            if self._writer is not writer:
                return
            # X11/X20 may have updated bytes 4 and 36 while this write was queued.
            self._refresh_bb_aux_flags(cmd)
            if self._model_capabilities.has_standard_bb_fresh_air:
                self._send_standard_bb_fresh_air(cmd, query, on_sent)
                return
            cmd.bb_settings = self._bb_settings
            now = time.monotonic()
            pending = (
                self._pending_bb_airflow.copy()
                if writer is not None and self._bb_airflow_writer is writer
                else {}
            )
            for swing_attr, angle_attr in BB_AIRFLOW_AXES:
                swing, angle = self._bb_airflow_for_write(
                    swing_attr,
                    angle_attr,
                    pending.get(swing_attr),
                    now,
                )
                requested_swing = getattr(cmd, swing_attr)
                requested_angle = getattr(cmd, angle_attr)
                if requested_swing is not None or requested_angle is not None:
                    # A fixed-direction request implicitly stops that axis.
                    swing = bool(requested_swing)
                    if requested_angle is not None:
                        angle = requested_angle
                    angle = 0 if swing else angle
                    pending[swing_attr] = (
                        swing,
                        angle,
                        now + BB_AIRFLOW_WRITE_GRACE_PERIOD,
                    )
                setattr(cmd, swing_attr, swing)
                setattr(cmd, angle_attr, angle)
            if writer is None:
                super().build_send(cmd, query, on_sent)
                return

            def confirm_write() -> None:
                # Publish before a callback can issue another full-state write.
                if cmd.bb_settings is not None:
                    # Keep subsequent writes on this stream from undoing a toggle.
                    self._bb_settings = bytes(cmd.body[6:-2])
                self._bb_airflow_writer = writer
                self._pending_bb_airflow = pending
                if on_sent is not None:
                    on_sent()

            self._build_send(cmd, query, confirm_write, lan_only=True)

    def _bb_airflow_for_write(
        self,
        swing_attr: DeviceAttributes,
        angle_attr: DeviceAttributes,
        pending: tuple[bool, int, float] | None,
        now: float,
    ) -> tuple[bool, int]:
        """Return the current intent for an axis, or its last reported state."""
        if pending is not None and now < pending[2]:
            return pending[0], pending[1]
        return (
            bool(self._attributes[swing_attr]),
            self._bb_airflow_raw_angles.get(angle_attr, 0),
        )

    def _update_fresh_air_switches(self, message: MessageACResponse) -> dict[str, Any]:
        """Combine X10 capabilities with X11/X20 state in either reply order."""
        status: dict[str, Any] = {}
        for attr, flag in BB_FRESH_AIR_SWITCHES.items():
            supported = getattr(message, flag, None)
            if supported is False:
                if attr in self._attributes:
                    del self._attributes[attr]
                    status[attr.value] = None
                self._pending_fresh_switches.pop(attr, None)
                continue
            if supported:
                self._attributes.setdefault(attr, None)
            if attr not in self._attributes or not self._standard_fresh_air_state_known:
                continue
            raw: bool | None
            active: bool | None
            if attr == DeviceAttributes.fresh_air_link:
                raw = bool(self._bb_aux_flags & BB_FRESH_AIR_LINK_MASK)
                # Meiju shows linkage only in Auto and the linked mode (6).
                active = raw and self._bb_fresh_air_mode in BB_FRESH_AIR_LINK_MODES
            else:
                raw = self._bb_fresh_air_remove_odor
                active = raw
            pending = self._pending_fresh_switches.get(attr)
            if pending is not None:
                if pending[0] != raw and time.monotonic() < pending[1]:
                    continue
                self._pending_fresh_switches.pop(attr)
            if active is not None:
                active = active and bool(
                    self._attributes[DeviceAttributes.fresh_air_power],
                )
            self._attributes[attr] = active
            status[attr.value] = active
        return status

    def _update_bb_airflow(self, message: MessageACResponse) -> None:
        """Keep raw grades for full writes and retire confirmed or expired axes."""
        now = time.monotonic()
        for swing_attr, angle_attr in BB_AIRFLOW_AXES:
            reported_angle = getattr(message, f"bb_{angle_attr}", None)
            if reported_angle is not None:
                # A grade outside the app's five presets still needs to survive
                # an unrelated full-state BB write.
                self._bb_airflow_raw_angles[angle_attr] = reported_angle
            pending = self._pending_bb_airflow.get(swing_attr)
            if pending is None:
                continue
            swing, angle, deadline = pending
            if now >= deadline or (
                getattr(message, swing_attr, None) == swing and reported_angle == angle
            ):
                self._pending_bb_airflow.pop(swing_attr)

    def make_subprotocol_fresh_air_set(
        self,
        attr: str,
        value: bool | float | str,
    ) -> SubProtocolFreshAirSet:
        """Build a BB fresh-air intake or exhaust single-control command."""
        exhaust = attr in {
            DeviceAttributes.fresh_air_exhaust_power,
            DeviceAttributes.fresh_air_exhaust_speed,
            DeviceAttributes.fresh_air_exhaust_mode,
        }
        power_attribute = (
            DeviceAttributes.fresh_air_exhaust_power
            if exhaust
            else DeviceAttributes.fresh_air_power
        )
        speed_attribute = (
            DeviceAttributes.fresh_air_exhaust_speed
            if exhaust
            else DeviceAttributes.fresh_air_fan_speed
        )
        mode_attribute = (
            DeviceAttributes.fresh_air_exhaust_mode
            if exhaust
            else DeviceAttributes.fresh_air_mode
        )
        current_speed = int(
            self._attributes[speed_attribute]
            or (
                # Intake can safely fall back to "medium"; exhaust must use a
                # speed present in _bb_fresh_air_exhaust_speeds.
                BB_FRESH_AIR_EXHAUST_DEFAULT_SPEED
                if exhaust
                else BB_FRESH_AIR_DEFAULT_SPEED
            ),
        )
        power = bool(self._attributes[power_attribute])
        speed = current_speed
        if attr == power_attribute:
            power = bool(value)
        elif attr == speed_attribute:
            requested_speed = max(0, min(int(value), 100))
            power = requested_speed > 0
            speed = requested_speed or current_speed
        elif attr == mode_attribute:
            requested_speed = self.get_dict_key_by_value(
                "_bb_fresh_air_exhaust_speeds"
                if exhaust
                else "_bb_fresh_air_fan_speeds",
                str(value),
            )
            if requested_speed is not None:
                power = requested_speed > 0
                speed = requested_speed or current_speed
        return SubProtocolFreshAirSet(
            self._message_protocol_version,
            power,
            speed,
            exhaust=exhaust,
        )

    def make_standard_bb_fresh_air_set(
        self,
        attr: str,
        value: bool | float | str,
    ) -> MessageSubProtocolSet:
        """Build the model-gated full BB fresh-air control frame."""
        message = self._base_subprotocol_message()
        power, current_speed, mode = self._standard_fresh_air_for_write(
            time.monotonic(),
        ) or (
            False,
            BB_STANDARD_FRESH_AIR_DEFAULT_SPEED,
            None,
        )
        requested_speed = None
        if attr == DeviceAttributes.fresh_air_power:
            power = bool(value)
        elif attr == DeviceAttributes.fresh_air_fan_speed:
            requested_speed = self._limit_bb_fresh_air_speed(int(value))
        else:
            requested_speed = self.get_dict_key_by_value(
                "_fresh_air_fan_speeds",
                str(value),
            )
        if requested_speed is not None:
            power = requested_speed > 0
        message.requested_fresh_air = (power, requested_speed or None)
        self._apply_standard_fresh_air(
            message,
            power,
            requested_speed or current_speed,
            mode,
        )
        return message

    def make_timer_message_set(
        self,
        attr: str,
        minutes: int,
    ) -> PropertiesSet | StateSet | None:
        """Midea AC device make countdown timer set (minutes, 0 = disarm)."""
        message: PropertiesSet | StateSet
        if self._timers_in_new_protocol:
            message = PropertiesSet(self._message_protocol_version)
        elif self._used_subprotocol:
            _LOGGER.debug(
                "[%s] Countdown timers are unsupported by the AC subprotocol",
                self.device_id,
            )
            return None
        else:
            # A StateSet sets both slots: keep the other one as reported.
            message = self.make_message_set()
            message.power_on_timer = (
                self._attributes[DeviceAttributes.power_on_timer] or 0
            )
            message.power_off_timer = (
                self._attributes[DeviceAttributes.power_off_timer] or 0
            )
        if attr == DeviceAttributes.power_on_timer:
            message.power_on_timer = minutes
        else:
            message.power_off_timer = minutes
        return message

    def set_countdown_timer(self, attr: str, value: bool | float | str) -> None:
        """Midea AC device set a countdown timer (minutes, 0 = disarm).

        ``value`` is the requested duration in minutes. The read side of the
        same attribute reports the *remaining* minutes (a live countdown), so a
        consumer that models these as entities should treat the set as a
        duration and the read as remaining time.

        Only timers this library armed, or decoded from a status frame, are
        tracked. A timer armed outside the library (remote or vendor app)
        before any status frame is seen is cleared by the next routine
        StateSet, which still sends ``00 00 00`` while no known timer is armed.
        """
        self.reject_toshiba_write()
        if isinstance(value, bool):
            _LOGGER.debug(
                "[%s] Ignoring boolean value for %s, expected minutes",
                self.device_id,
                attr,
            )
            return
        minutes = max(int(value), 0)
        with self._pending_mode_state_lock:
            message = self.make_timer_message_set(attr, minutes)
            if message is None:
                return
            self.build_send(message)
            # Keep the armed timer in subsequent full-state writes.
            self._attributes[DeviceAttributes(attr)] = minutes
        self.update_all({str(attr): minutes})

    def _make_aux_heat_mode_set(
        self,
        value: str,
    ) -> MessageSubProtocolSet | StateSet | None:
        """Build a StateSet for the tri-state electric aux-heat control.

        Maps the option to the two vendor lua flags:
          - "aux_heat"  -> PTCValue on, independent_ptc off  (heat_elecheat)
          - "aux_only"  -> independent_ptc on, PTCValue off   (single_elecheat)
          - "off"       -> both off
        Both active modes force heat + power on, as the vendor app does; the
        subprotocol (BB) family cannot express independent_ptc, so only the
        legacy aux_heating flag is honored there.
        """
        if value not in AUX_HEAT_MODES:
            _LOGGER.debug(
                "[%s] Ignoring unknown aux_heat_mode %r",
                self.device_id,
                value,
            )
            return None
        message = self.make_message_uniq_set()
        aux_heat = value == AUX_HEAT_MODE_AUX_HEAT
        aux_only = value == AUX_HEAT_MODE_AUX_ONLY
        message.aux_heating = aux_heat
        if isinstance(message, StateSet):
            message.independent_ptc = aux_only
        elif aux_only:
            # BB subprotocol has no independent_ptc field; fall back to the
            # ordinary PTC flag so "aux_only" still enables electric heat.
            message.aux_heating = True
        if aux_heat or aux_only:
            message.power = True
            message.mode = HEAT_MODE
            # Forcing heat mirrors the mode path in set_attribute: clear the
            # dry flag (byte 9, bit 0x04) so a cached DRY state cannot block
            # the mode change, and force fan_speed to AUTO when leaving DRY.
            message.dry = False
            if self._attributes[DeviceAttributes.mode] == DRY_MODE:
                message.fan_speed = 102
        # The cache is synchronized by _sync_aux_heat_cache after a successful
        # send, so a failed build_send does not leave power/mode committed.
        return message

    def _sync_aux_heat_cache(
        self,
        message: MessageSubProtocolSet | StateSet,
        *,
        force_heat: bool,
    ) -> None:
        """Mirror the commanded electric aux-heat state into the cache.

        make_message_set rebuilds aux_heating/independent_ptc from the cache, so
        a follow-up write (set_target_temperature, set_swing, ...) sent before
        the next status reply must see the heater state just commanded, not the
        stale last-confirmed value. Call this only after build_send succeeds.
        """
        aux_heating = bool(getattr(message, "aux_heating", False))
        independent_ptc = bool(getattr(message, "independent_ptc", False))
        if independent_ptc:
            aux_heat_mode = AUX_HEAT_MODE_AUX_ONLY
        elif aux_heating:
            aux_heat_mode = AUX_HEAT_MODE_AUX_HEAT
        else:
            aux_heat_mode = AUX_HEAT_MODE_OFF
        updates: dict[str, Any] = {
            DeviceAttributes.aux_heating.value: aux_heating,
            DeviceAttributes.aux_heat_mode.value: aux_heat_mode,
        }
        # Only the aux_heat_mode control forces heat + power on; the legacy
        # aux_heating switch leaves power/mode untouched (force_heat=False).
        if force_heat and aux_heat_mode != AUX_HEAT_MODE_OFF:
            # Only a forced mode change may reset the fan. A plain heater
            # toggle must never publish a pending fan speed as confirmed.
            self._remember_attribute(
                message,
                DeviceAttributes.mode,
                self._attributes[DeviceAttributes.mode],
            )
            updates[DeviceAttributes.dry.value] = False
            if self._attributes[DeviceAttributes.mode] == DRY_MODE:
                updates[DeviceAttributes.fan_speed.value] = message.fan_speed
            updates[DeviceAttributes.power.value] = True
            updates[DeviceAttributes.mode.value] = HEAT_MODE
        for key, cached in updates.items():
            self._attributes[DeviceAttributes(key)] = cached
        self.update_all(updates)

    def make_message_uniq_set(self) -> MessageSubProtocolSet | StateSet:
        """Midea AC device make message unique set."""
        message: MessageSubProtocolSet | StateSet
        if self._used_subprotocol:
            message = self.make_subprotocol_message_set()
        else:
            message = self.make_message_set()
        return message

    def _clear_timers_on_power_change(
        self,
        message: MessageSubProtocolSet | StateSet,
        attr: str,
        value: bool | float | str,
    ) -> None:
        """Clear both timers when a StateSet switches the power on or off.

        Like the vendor app, a power on/off command clears the timers. A power
        command that keeps the current state carries them like any other
        command, so a repeated turn-on doesn't disarm an off-timer.
        """
        if (
            attr != DeviceAttributes.power
            or not isinstance(message, StateSet)
            or bool(value) == bool(self._attributes[DeviceAttributes.power])
        ):
            return
        message.power_on_timer = None
        message.power_off_timer = None
        # Update the cache now, so a StateSet sent before the next status
        # reply doesn't re-arm the cleared timers.
        cleared = dict.fromkeys(TIMER_ATTRIBUTES, 0)
        self._attributes.update(cleared)
        self.update_all({str(key): value for key, value in cleared.items()})

    def _set_pending_mode_state(
        self,
        mode: int,
    ) -> tuple[Any, Any, dict[DeviceAttributes, tuple[bool | int, float]], int, int]:
        """Optimistically apply a mode and return state needed to roll it back."""
        with self._pending_mode_state_lock:
            previous = (
                self._attributes[DeviceAttributes.power],
                self._attributes[DeviceAttributes.mode],
                self._pending_mode_state.copy(),
                self._pending_mode_state_generation,
            )
            self._attributes[DeviceAttributes.power] = True
            self._attributes[DeviceAttributes.mode] = mode
            now = time.monotonic()
            self._pending_mode_state = {
                DeviceAttributes.power: (True, now),
                DeviceAttributes.mode: (mode, now),
            }
            self._pending_mode_state_generation += 1
            return (*previous, self._pending_mode_state_generation)

    def _clear_pending_mode_state(
        self,
    ) -> tuple[Any, Any, dict[DeviceAttributes, tuple[bool | int, float]], int, int]:
        """Clear pending mode state and return a guarded rollback snapshot."""
        with self._pending_mode_state_lock:
            previous = (
                self._attributes[DeviceAttributes.power],
                self._attributes[DeviceAttributes.mode],
                self._pending_mode_state.copy(),
                self._pending_mode_state_generation,
            )
            self._pending_mode_state.clear()
            self._pending_mode_state_generation += 1
            return (*previous, self._pending_mode_state_generation)

    def _restore_pending_mode_state(
        self,
        previous: tuple[
            Any,
            Any,
            dict[DeviceAttributes, tuple[bool | int, float]],
            int,
            int,
        ],
    ) -> None:
        """Restore mode state after failure without clobbering a newer update."""
        with self._pending_mode_state_lock:
            power, mode, pending, previous_generation, transaction_generation = previous
            if self._pending_mode_state_generation != transaction_generation:
                return
            self._attributes[DeviceAttributes.power] = power
            self._attributes[DeviceAttributes.mode] = mode
            self._pending_mode_state = pending
            self._pending_mode_state_generation = previous_generation + 1

    @staticmethod
    def _reset_exclusive_modes(
        message: MessageSubProtocolSet | StateSet,
        attr: str,
    ) -> None:
        """Clear modes that are mutually exclusive with the one being set.

        boost/power-saving/sleep/frost-protect/comfort/eco cannot be active at
        the same time, so setting one clears the others on the outgoing frame.
        """
        if attr not in EXCLUSIVE_MODES:
            return
        message.boost_mode = False
        if isinstance(message, StateSet):
            message.power_saving = False
        message.sleep_mode = False
        message.eco_mode = False
        if not isinstance(message, MessageSubProtocolSet):
            message.comfort_mode = False
            message.frost_protect = False

    @staticmethod
    def _apply_legacy_aux_heating(
        message: MessageSubProtocolSet | StateSet,
        attr: str,
    ) -> bool:
        """Reconcile an explicit legacy aux_heating command with aux-only mode.

        Electric-only heat (independent_ptc) and the ordinary PTC flag are the
        two mutually exclusive heater sources, so an explicit aux_heating
        command clears independent_ptc on the outgoing frame and overrides a
        cached "aux_only" status. Returns whether the aux-heat cache must be
        resynced from this frame after a successful send.
        """
        if attr != DeviceAttributes.aux_heating:
            return False
        if isinstance(message, StateSet):
            message.independent_ptc = False
        return True

    def _set_breeze_attribute(self, attr: str, value: bool | float | str) -> bool:
        """Return whether the combined control handled the requested attribute."""
        with self._breeze_mode_lock:
            current_mode = self._attributes[DeviceAttributes.breeze_mode]
            can_use_combined = current_mode is not None and self._supports_breeze_mode
            if attr == DeviceAttributes.breeze_mode:
                if not isinstance(value, str) or value not in BREEZE_MODE_CODES:
                    msg = f"Unknown breeze mode: {value}"
                    raise ValueError(msg)
                if not can_use_combined:
                    msg = "Breeze mode is unavailable"
                    raise ValueError(msg)
                mode = value
            else:
                if not can_use_combined:
                    return False
                legacy_mode = BREEZE_LEGACY_MODES[attr]
                pending = self._pending_breeze_mode
                if (
                    pending is not None
                    and time.monotonic() - pending[1] < BREEZE_WRITE_GRACE_PERIOD
                ):
                    # Use the newest write for cancellation while status catches up.
                    current_mode = pending[0]
                if not value and current_mode != legacy_mode:
                    return True
                mode = legacy_mode if value else "off"
            self.build_send(
                self.make_newprotocol_message_set(DeviceAttributes.breeze_mode, mode),
            )
            self._pending_breeze_mode = (mode, time.monotonic())
            return True

    def _sync_active_air_speed(self, speed: int) -> dict[str, Any]:
        """Keep the shared speed current across separately queried air records."""
        for record in self._air_records.values():
            if record[0] == AIR_RECORD_POWER_ON:
                record[AIR_RECORD_SPEED_INDEX] = speed
        fresh = self._air_records.get(CapabilityTag.fresh_air_1)
        if fresh is None or fresh[0] != AIR_RECORD_POWER_ON:
            return {}
        # Fresh-air power writes reuse the reported speed, even after a
        # purify-only or humidify-only reply changed the shared blower.
        mode = self._fresh_air_mode(True, speed, self._fresh_air_fan_speeds)
        self._attributes[DeviceAttributes.fresh_air_fan_speed] = speed
        self._attributes[DeviceAttributes.fresh_air_mode] = mode
        return {
            DeviceAttributes.fresh_air_fan_speed.value: speed,
            DeviceAttributes.fresh_air_mode.value: mode,
        }

    def _effective_air_speed(self, fallback: int) -> int:
        """Return the shared blower speed of whichever air record is on.

        Falls back to the given speed only when every air function is off.
        """
        for record in self._air_records.values():
            if record[0] == AIR_RECORD_POWER_ON:
                return record[AIR_RECORD_SPEED_INDEX]
        return fallback

    def _make_air_record_set(
        self,
        attr: str,
        value: bool | float | str,
    ) -> PropertiesSet | None:
        """Build an air set that echoes the reported records.

        purify/humidify toggle one record's power byte; auxiliary_fan_mode
        rewrites the shared speed byte of every active record. Returns None
        when the needed record was never reported, so no blind frame is sent.
        """
        tag_by_attr = {
            DeviceAttributes.purify: CapabilityTag.purify,
            DeviceAttributes.humidify: CapabilityTag.humidify,
        }
        records: dict[int, bytearray] = {}
        if attr == DeviceAttributes.auxiliary_fan_mode:
            speed = self.get_dict_key_by_value("_auxiliary_fan_speeds", str(value))
            if speed is None:
                return None
            # Every cached record was validated on decode (len >= 2, known
            # power/speed bytes), so only the power state is tested here.
            for tag, record in self._air_records.items():
                if record[0] == AIR_RECORD_POWER_ON:
                    echo = bytearray(record)
                    echo[AIR_RECORD_SPEED_INDEX] = speed
                    records[tag] = echo
        else:
            tag = tag_by_attr[DeviceAttributes(attr)]
            reported = self._air_records.get(tag)
            if reported is None:
                return None
            echo = bytearray(reported)
            echo[0] = AIR_RECORD_POWER_ON if value else AIR_RECORD_POWER_OFF
            if value:
                # Adopt the live shared speed if another function is running,
                # so enabling this one does not reset the blower to this
                # record's stale cached speed.
                echo[AIR_RECORD_SPEED_INDEX] = self._effective_air_speed(
                    reported[AIR_RECORD_SPEED_INDEX],
                )
            records[tag] = echo
        if not records:
            return None
        message = PropertiesSet(self._message_protocol_version)
        # A silent or short follow-up can leave the shared gear cache with
        # older or incomplete settings. Use the same tail as direct writes.
        fresh = records.get(CapabilityTag.fresh_air_1)
        if (
            fresh is not None
            and self._fresh_air_1_tail is not None
            and len(fresh) in {FRESH_AIR_LENGTH, FRESH_AIR_1_RECORD_LENGTH}
        ):
            fresh[FRESH_AIR_LENGTH:] = self._fresh_air_1_tail
        message.air_records = records
        message.prompt_tone = self._attributes[DeviceAttributes.prompt_tone]
        return message

    def _mirror_sent_air_records(self, message: MessageRequest) -> None:
        """Mirror a just-sent air frame into the record cache.

        Called only after build_send returns (a failed send raises, leaving the
        cache untouched). Lets a rapid follow-up set build on the commanded
        state; the next device report overwrites these optimistic values.
        """
        if not isinstance(message, PropertiesSet):
            return
        # purify/humidify/auxiliary_fan_mode write whole records.
        if message.air_records:
            self._air_records.update(message.air_records)
            # Fresh-air power/off commands reuse this speed before read-back.
            if fresh := message.air_records.get(CapabilityTag.fresh_air_1):
                self._attributes[DeviceAttributes.fresh_air_fan_speed] = fresh[
                    AIR_RECORD_SPEED_INDEX
                ]
        # Fresh-air writes the fresh_air_1 [power, speed] field rather than
        # air_records, so fold it into the cached 0x0233 record too; otherwise
        # the shared-blower checks keep seeing stale fresh-air state.
        sent_fresh_air = message.fresh_air_1
        cached_fresh_air = self._air_records.get(CapabilityTag.fresh_air_1)
        if sent_fresh_air and cached_fresh_air is not None:
            cached_fresh_air[0] = (
                AIR_RECORD_POWER_ON if sent_fresh_air[0] else AIR_RECORD_POWER_OFF
            )
            # Fresh-air-only speeds (e.g. silent) are not shared blower gears.
            speed = sent_fresh_air[AIR_RECORD_SPEED_INDEX]
            self._attributes[DeviceAttributes.fresh_air_fan_speed] = speed
            if speed in AIR_RECORD_SPEEDS:
                cached_fresh_air[AIR_RECORD_SPEED_INDEX] = speed
                if sent_fresh_air[0]:
                    self._sync_active_air_speed(speed)

    def _set_bb_switch(self, attr: str, value: bool | float | str) -> None:
        """Write a supported BB switch and clear swing for directional wind."""
        if (
            self._bb_settings is None
            or attr not in self._attributes
            or not isinstance(value, bool)
        ):
            return
        command = self.make_subprotocol_message_set()
        command.bb_switch_change = (attr, value)
        if value and attr in BB_WIND:
            command.swing_vertical = False
            command.swing_horizontal = False
            command.wind_ud_angle = 0
            command.wind_lr_angle = 0
        self.build_send(command)

    def clear_climate_preset(self) -> None:
        """Clear a reported or pending climate preset in one full-state write."""
        with self._pending_mode_state_lock:
            now = time.monotonic()
            for attr in CLIMATE_PRESETS:
                pending = self._pending_controls.get(attr)
                active = (
                    pending[0]
                    if pending and now < pending[1]
                    else self._attributes.get(attr)
                )
                if active:
                    self._set_attribute(attr, False)
                    return

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Serialize snapshot, enqueue and intent updates with incoming reports."""
        with self._pending_mode_state_lock:
            if attr == DeviceAttributes.fan_speed and isinstance(value, str):
                value = int(value)
            self._set_attribute(attr, value)

    def _set_attribute(self, attr: str, value: bool | float | str) -> None:  # noqa: C901
        self.reject_toshiba_write()
        if (
            attr == DeviceAttributes.breeze_mode or attr in BREEZE_LEGACY_MODES
        ) and self._set_breeze_attribute(attr, value):
            return
        if (
            self._model_capabilities.has_bb_wired_follow_me
            and attr == DeviceAttributes.follow_me
        ):
            enabled = bool(value)
            self.build_send(
                SubProtocolWiredFollowMeSet(self._message_protocol_version, enabled),
            )
            # Do not publish an optimistic state to listeners. Only use it to
            # avoid undoing this command in a subsequent full-state write.
            self._pending_wired_follow_me = (
                enabled,
                time.monotonic() + WIRED_FOLLOW_ME_WRITE_GRACE_PERIOD,
            )
            return
        if (
            attr == DeviceAttributes.mode
            and isinstance(value, str)
            and not value.isdecimal()
        ):
            if value not in self._dry_modes:
                return
            value = next(code for code, name in BB_DRY_MODES.items() if name == value)
        if (
            self._bb_settings is not None
            and attr == DeviceAttributes.mode
            and value in (6, 7)
            and BB_DRY_MODES[int(value)] not in self._dry_modes
        ):
            return
        if self._used_subprotocol and attr in BB_SWITCHES:
            self._set_bb_switch(attr, value)
            return
        # if nat a sensor
        message: (
            ToggleDisplay
            | PropertiesSet
            | SubProtocolFreshAirSet
            | MessageSubProtocolSet
            | StateSet
            | None
        ) = None
        optimistic_self_clean: bool | None = None
        temperature_limit_updates: dict[str, Any] = {}
        previous_mode: Any = None
        previous_mode_state: (
            tuple[
                Any,
                Any,
                dict[DeviceAttributes, tuple[bool | int, float]],
                int,
                int,
            ]
            | None
        ) = None
        # Resync the electric aux-heat cache from the outgoing frame after a
        # successful send; force_heat mirrors the power/mode forced by the
        # aux_heat_mode control but not by the plain aux_heating switch.
        aux_heat_cache_sync = False
        force_heat = False
        if attr not in [
            DeviceAttributes.indoor_temperature,
            DeviceAttributes.outdoor_temperature,
            DeviceAttributes.indoor_humidity,
            *AIR_QUALITY_ATTRIBUTES,
            # humidify is read-only on plain ACs, but air-capable models toggle
            # the humidify record through the air dispatch below, so it is not
            # excluded here; _make_air_record_set is a no-op (returns None) when
            # no humidify record was ever reported, keeping plain ACs unchanged.
            DeviceAttributes.target_humidity,
            DeviceAttributes.full_dust,
            DeviceAttributes.total_energy_consumption,
            DeviceAttributes.current_energy_consumption,
            DeviceAttributes.realtime_power,
            DeviceAttributes.compressor_frequency,
            DeviceAttributes.target_compressor_frequency,
            DeviceAttributes.compressor_current,
            DeviceAttributes.compressor_voltage,
            DeviceAttributes.indoor_ambient_temperature,
            DeviceAttributes.indoor_coil_temperature,
            DeviceAttributes.outdoor_coil_temperature,
            DeviceAttributes.outdoor_ambient_temperature,
            DeviceAttributes.discharge_pipe_temperature,
            DeviceAttributes.indoor_fan_speed,
            DeviceAttributes.target_indoor_fan_speed,
            DeviceAttributes.water_pump_running,
            DeviceAttributes.defrosting,
            DeviceAttributes.defrost_phase,
            DeviceAttributes.compressor_cumulative_hours,
            DeviceAttributes.outdoor_fan_target_speed,
            DeviceAttributes.compressor_current_runtime,
            DeviceAttributes.outdoor_fan_actual_speed,
            DeviceAttributes.compressor_power,
        ]:
            if attr == DeviceAttributes.power and not bool(value):
                previous_mode_state = self._clear_pending_mode_state()
            if attr == DeviceAttributes.prompt_tone:
                self._attributes[DeviceAttributes.prompt_tone] = value
                self.update_all({DeviceAttributes.prompt_tone.value: value})
            elif attr in BB_FRESH_AIR_SWITCHES:
                if self._attributes.get(attr) is not None and isinstance(value, bool):
                    message = self.make_subprotocol_message_set()
                    message.bb_switch_change = (attr, value)
                    if attr == DeviceAttributes.fresh_air_link:
                        # Meiju selects Auto on both edges of the link switch.
                        message.requested_fresh_air_ventilation_mode = "auto"
            elif attr == DeviceAttributes.screen_display:
                # The AC firmware only exposes a toggle command for the
                # display, so make the switch idempotent: toggle only when the
                # requested state differs from the last reported state.
                # Otherwise repeated turn_on/turn_off service calls alternate
                # the physical display instead of setting an absolute state.
                # https://github.com/wuwentao/midea_ac_lan/issues/623
                if bool(value) != bool(
                    self._attributes[DeviceAttributes.screen_display],
                ):
                    message = ToggleDisplay(
                        self._message_protocol_version,
                        mode=self._display_toggle_mode(),
                    )
                    message.prompt_tone = self._attributes[DeviceAttributes.prompt_tone]
            elif attr == DeviceAttributes.fresh_air_ventilation_mode:
                if (
                    value in self.fresh_air_ventilation_modes
                    and self._can_set_ventilation_mode(str(value))
                ):
                    message = self.make_subprotocol_message_set()
                    message.requested_fresh_air_ventilation_mode = str(value)
            elif self._model_capabilities.has_standard_bb_fresh_air and attr in {
                DeviceAttributes.fresh_air_power,
                DeviceAttributes.fresh_air_fan_speed,
                DeviceAttributes.fresh_air_mode,
            }:
                message = self.make_standard_bb_fresh_air_set(attr, value)
            elif self._model_capabilities.has_bb_fresh_air and attr in {
                DeviceAttributes.fresh_air_power,
                DeviceAttributes.fresh_air_fan_speed,
                DeviceAttributes.fresh_air_mode,
                DeviceAttributes.fresh_air_exhaust_power,
                DeviceAttributes.fresh_air_exhaust_speed,
                DeviceAttributes.fresh_air_exhaust_mode,
            }:
                message = self.make_subprotocol_fresh_air_set(attr, value)
            elif self._has_bb_airflow and attr in {
                DeviceAttributes.wind_ud_angle,
                DeviceAttributes.wind_lr_angle,
            }:
                angle = self.get_dict_key_by_value(f"_{attr}s", str(value))
                if angle is None:
                    return
                message = self.make_subprotocol_message_set()
                if attr == DeviceAttributes.wind_ud_angle:
                    message.wind_ud_angle = BB_AIRFLOW_DIRECTION_CODES[angle]
                else:
                    message.wind_lr_angle = BB_AIRFLOW_DIRECTION_CODES[angle]
            elif attr in [
                DeviceAttributes.indirect_wind,
                DeviceAttributes.wind_straight,
                DeviceAttributes.wind_avoid,
                DeviceAttributes.breezeless,
                DeviceAttributes.screen_display_alternate,
                DeviceAttributes.fresh_air_power,
                DeviceAttributes.fresh_air_fan_speed,
                DeviceAttributes.fresh_air_mode,
                DeviceAttributes.wind_lr_angle,
                DeviceAttributes.wind_ud_angle,
                DeviceAttributes.rate_select,
                DeviceAttributes.out_silent,
                DeviceAttributes.sound,
                DeviceAttributes.self_clean,
                DeviceAttributes.ieco,
                DeviceAttributes.cool_power_saving,
                DeviceAttributes.degerming,
                DeviceAttributes.light_sensitive,
            ]:
                message = self.make_newprotocol_message_set(attr=attr, value=value)
                if attr == DeviceAttributes.self_clean:
                    optimistic_self_clean = bool(value)
            elif attr in {
                DeviceAttributes.purify,
                DeviceAttributes.humidify,
                DeviceAttributes.auxiliary_fan_mode,
            }:
                message = self._make_air_record_set(attr, value)
            elif attr in TIMER_ATTRIBUTES:
                self.set_countdown_timer(attr, value)
            elif attr == DeviceAttributes.power_saving and self._used_subprotocol:
                _LOGGER.debug(
                    "[%s] Power saving is unsupported by the AC subprotocol",
                    self.device_id,
                )
            elif attr == DeviceAttributes.aux_heat_mode:
                message = self._make_aux_heat_mode_set(str(value))
                aux_heat_cache_sync = force_heat = message is not None
            elif attr in self._attributes:
                message = self.make_message_uniq_set()
                self._reset_exclusive_modes(message, attr)
                setattr(message, str(attr), value)
                aux_heat_cache_sync = self._apply_legacy_aux_heating(message, attr)
                self._clear_timers_on_power_change(message, attr, value)
                if attr == DeviceAttributes.mode:
                    previous_mode = self._attributes[DeviceAttributes.mode]
                    setattr(message, str(DeviceAttributes.power.value), True)
                    # Reset dry flag when changing mode to avoid conflicts
                    # The dry flag (byte 9, bit 0x04) can block mode changes
                    # when transitioning from DRY mode to other modes
                    message.dry = False
                    # Force fan_speed to AUTO when leaving DRY mode
                    if self._attributes[DeviceAttributes.mode] == DRY_MODE:
                        message.fan_speed = 102
                    # Optimistically reflect the commanded state in the cache so
                    # an immediate follow-up write (e.g. set_target_temperature,
                    # which serializes a full packet from make_message_uniq_set)
                    # is built from power=True and the new mode. Without this the
                    # follow-up reuses the stale last-confirmed power=False and
                    # turns the unit back off before the mode response arrives.
                    # https://github.com/midea-lan/midea-local/issues/495
                    previous_mode_state = self._set_pending_mode_state(int(value))
        if message is not None:
            try:
                self.build_send(message)
            except Exception:
                if previous_mode_state is not None:
                    self._restore_pending_mode_state(previous_mode_state)
                raise
            if isinstance(message, StateSet | MessageSubProtocolSet):
                self._remember_attribute(message, attr, previous_mode)
            self._mirror_sent_air_records(message)
            if attr == DeviceAttributes.mode:
                temperature_limit_updates = (
                    self._refresh_temperature_limits_after_mode_change(
                        previous_mode,
                        value,
                    )
                )
            if temperature_limit_updates:
                self.update_all(temperature_limit_updates)
            if attr == DeviceAttributes.follow_me:
                self._attributes[DeviceAttributes.follow_me] = bool(value)
                self.update_all({DeviceAttributes.follow_me.value: bool(value)})
            if aux_heat_cache_sync and isinstance(
                message,
                MessageSubProtocolSet | StateSet,
            ):
                self._sync_aux_heat_cache(message, force_heat=force_heat)
            if optimistic_self_clean is not None:
                self._pending_self_clean = (optimistic_self_clean, time.monotonic())
                self._attributes[DeviceAttributes.self_clean] = optimistic_self_clean
                self.update_all(
                    {DeviceAttributes.self_clean.value: optimistic_self_clean},
                )

    def set_target_temperature(
        self,
        target_temperature: float,
        mode: int | None,
        zone: int | None = None,  # noqa: ARG002
    ) -> None:
        """Midea AC device set target temperature."""
        with self._pending_mode_state_lock:
            self._set_target_temperature(target_temperature, mode)

    def _set_target_temperature(
        self,
        target_temperature: float,
        mode: int | None,
    ) -> None:
        self.reject_toshiba_write()
        message: MessageSubProtocolSet | StateSet = self.make_message_uniq_set()
        message.target_temperature = target_temperature
        previous_mode_state: (
            tuple[
                Any,
                Any,
                dict[DeviceAttributes, tuple[bool | int, float]],
                int,
                int,
            ]
            | None
        ) = None
        if mode is not None:
            message.power = True
            message.mode = mode
            # Mirror set_attribute(mode) when HA supplies mode and setpoint
            # together. Carrying the old DRY fan into the next write undoes it.
            message.dry = False
            if self._attributes[DeviceAttributes.mode] == DRY_MODE:
                message.fan_speed = 102
            previous_mode_state = self._set_pending_mode_state(mode)
        try:
            self.build_send(message)
        except Exception:
            if previous_mode_state is not None:
                self._restore_pending_mode_state(previous_mode_state)
            raise

        if previous_mode_state is not None:
            self._remember_attribute(
                message,
                DeviceAttributes.mode,
                previous_mode_state[1],
            )
        self._remember_controls(message, DeviceAttributes.target_temperature)

    def set_swing(self, swing_vertical: bool, swing_horizontal: bool) -> None:
        """Midea AC device set swing."""
        self.reject_toshiba_write()
        with self._pending_mode_state_lock:
            message = self.make_message_uniq_set()
            if isinstance(message, StateSet) or self._has_bb_airflow:
                message.swing_vertical = swing_vertical
                message.swing_horizontal = swing_horizontal
            self.build_send(message)
            if isinstance(message, StateSet):
                self._remember_controls(message, *SWING_AXES)

    def set_customize(self, customize: str) -> None:
        """Midea AC device set custommize."""
        self._temperature_step = self._default_temperature_step
        self._power_analysis_method = self._default_power_analysis_method
        self._customize_min_temperature = None
        self._customize_max_temperature = None
        self._customize_capabilities = {}
        if customize and len(customize) > 0:
            try:
                params = json.loads(customize)
                if params and "temperature_step" in params:
                    self._temperature_step = params.get("temperature_step")
                if params and "power_analysis_method" in params:
                    self._power_analysis_method = params.get("power_analysis_method")
                if params and "min_temperature" in params:
                    self._customize_min_temperature = params.get("min_temperature")
                if params and "max_temperature" in params:
                    self._customize_max_temperature = params.get("max_temperature")
                # Capability overrides let a user force a feature the B5 query
                # missed (or disable one it wrongly reported). Values follow the
                # capabilities map: truthy enables the tag, falsy disables it.
                if params and isinstance(params.get("capabilities"), dict):
                    caps_input = params["capabilities"]
                    # Normalize capabilities: convert legacy dict format to array
                    normalized_caps: dict[str, Any] = {}
                    for key, value in caps_input.items():
                        if key in ("modes", "fan_speeds", "swing_modes"):
                            if isinstance(value, dict):
                                # Legacy dict format: {"heat": true, "cool": true}
                                # Convert to array: ["heat", "cool"]
                                normalized_caps[key] = [
                                    k for k, v in value.items() if v
                                ]
                            elif isinstance(value, list):
                                # New array format: ["heat", "cool"]
                                # Validate all elements are strings
                                if all(isinstance(item, str) for item in value):
                                    normalized_caps[key] = value
                                else:
                                    # Invalid array elements, skip with warning
                                    _LOGGER.warning(
                                        "[%s] Invalid capability array for %s: "
                                        "contains non-string elements",
                                        self.device_id,
                                        key,
                                    )
                                    continue
                            else:
                                # Invalid format, skip with warning
                                _LOGGER.warning(
                                    "[%s] Invalid capability format for %s: %s",
                                    self.device_id,
                                    key,
                                    type(value).__name__,
                                )
                                continue
                        else:
                            # Other capabilities remain as-is
                            normalized_caps[key] = value
                    self._customize_capabilities = normalized_caps
            except Exception:
                _LOGGER.exception("[%s] Set customize error", self.device_id)
            self.update_all({"temperature_step": self._temperature_step})
            self.update_all(self._refresh_temperature_limits())
        # Publish the merged capabilities map so downstream consumers (e.g., Home
        # Assistant) are notified whenever customize overrides change it.
        self.update_all({"capabilities": self.capabilities})


class MideaAppliance(MideaACDevice):
    """Midea AC appliance."""
