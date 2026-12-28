"""TD100MS93ILZ washer-dryer settings verified with standby LAN read-back."""

from typing import ClassVar, NamedTuple

from midealan.message import ListTypes

from .message import (
    CLOUD_PROGRAM_START,
    FRESH_BODY_LENGTH,
    FRESH_STATUS_LENGTH,
    KEEP_DRYER_NIBBLE,
    MINUTE_SENTINEL,
    PROGRAM_OFFSET,
    PROGRAMS,
    RINSE_OFFSET,
    STATUS_STANDBY,
    TIME_FIELDS,
    V2_CONTROL_OFFSET,
    V2_CONTROL_VERSION,
    V41_ERROR_CODE_OFFSET,
    ControlValue,
    DBControls,
    ParameterField,
    option_label,
    parameter_body,
)
from .message import ControlAttributes as Key

TD100_MODEL = "38130798"
TD100_SUBTYPE = 12376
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


class TD100Controls(DBControls):
    """Expose the model-specific settings without enabling scheduled starts."""

    reservations = False
    editable_statuses = (STATUS_STANDBY,)
    fields: ClassVar[dict[Key, ParameterField]] = {
        **DBControls.fields,
        Key.program_control: ParameterField(PROGRAM_OFFSET, PROGRAM_OPTIONS),
        Key.softener_control: ParameterField(SOFTENER_OFFSET, SOFTENER),
        Key.drying_control: ParameterField(RINSE_OFFSET, DRYING),
        Key.stain_control: ParameterField(STAINS_REQUEST, {0: "off", **STAINS}),
    }
    attribute_keys = (
        *DBControls.attribute_keys,
        Key.softener_control,
        Key.drying_control,
        Key.stain_control,
        Key.fresh_air_time,
    )

    def update(self, body: bytearray) -> dict[Key, ControlValue]:
        """Suspend edits on a set acknowledgement until the next status."""
        if body and body[0] == ListTypes.X02:
            self.body = b""
            self.attributes[Key.parameter_controls_available] = False
            return {Key.parameter_controls_available: False}
        return super().update(body)

    def is_editable(self) -> bool:
        """Require normal standby and a complete, fault-free status."""
        return (
            super().is_editable()
            and len(self.body) >= FRESH_STATUS_LENGTH
            and not self.appointment_enabled()
            and not self.body[V41_ERROR_CODE_OFFSET]
        )

    def allowed(self, key: Key) -> tuple[int, ...]:
        """Apply per-program ranges and the stain/temperature interlock."""
        cycle = CYCLES.get(self.body[PROGRAM_OFFSET])
        if not cycle:
            return ()
        return {
            Key.temperature_control: ()
            if self.body[STAINS_REPORT]
            else cycle.temperatures,
            Key.spin_speed_control: cycle.speeds,
            Key.rinse_count: cycle.rinses,
            Key.water_level_control: cycle.levels,
            Key.detergent_control: cycle.detergent,
            Key.softener_control: cycle.softener,
            Key.drying_control: cycle.drying,
            Key.stain_control: cycle.stains,
        }[key]

    def minute_codes(self, attr: Key) -> dict[str, int]:
        """Derive durations from reported minutes and the zero-based level."""
        if not self.body:
            return {}
        cycle = CYCLES.get(self.body[PROGRAM_OFFSET])
        if not cycle:
            return {}
        if attr == Key.wash_time_control:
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
        key = Key(attr)
        if key == Key.program_control:
            return [*(PROGRAM_OPTIONS[n] for n in CYCLES), *AIR_PROGRAMS.values()]
        if key == Key.fresh_air_time:
            return list(FRESH_HOURS) if self.attributes[key] is not None else []
        if key in TIME_FIELDS:
            return list(self.minute_codes(key))
        if key not in self.fields or not self.body:
            return []
        return [self.fields[key].options[n] for n in self.allowed(key)]

    def decode(self) -> dict[Key, ControlValue]:
        """Decode packed dryer/soak_count, stains and two-part air cycles."""
        values = super().decode()
        program = self.body[PROGRAM_OFFSET]
        if program == AIR_WASH:
            values[Key.program_control] = (
                AIR_PROGRAMS.get(self.body[CLOUD_PROGRAM_START])
                if len(self.body) > CLOUD_PROGRAM_START
                else None
            )
        values[Key.drying_control] = DRYING.get(
            self.body[RINSE_OFFSET] & KEEP_DRYER_NIBBLE,
        )
        values[Key.stain_control] = self.fields[Key.stain_control].options.get(
            self.body[STAINS_REPORT],
        )
        if program not in CYCLES or program in NO_FRESH:
            values[Key.forget_free] = None
        # fresh_air_time is meaningful only while fresh_anion_switch is set.
        if values[Key.forget_free] and len(self.body) > FRESH_TIME_REPORT:
            hours = str(self.body[FRESH_TIME_REPORT])
            if hours in FRESH_HOURS:
                values[Key.fresh_air_time] = hours
        for key in self.fields:
            if key != Key.program_control and values[key] not in self.options(key):
                values[key] = None
        return values

    def encode(self, attr: Key, value: bool | float | str) -> bytearray:
        """Write one setting. Air wash uses the V2 cloud_cycle_low selector."""
        if attr == Key.program_control and value in AIR_PROGRAMS.values():
            body = parameter_body(FRESH_BODY_LENGTH)
            body[V2_CONTROL_OFFSET] = V2_CONTROL_VERSION
            body[PROGRAM_OFFSET] = AIR_WASH
            body[CLOUD_PROGRAM_START] = next(
                code for code, name in AIR_PROGRAMS.items() if name == value
            )
            return body
        if attr == Key.fresh_air_time:
            hours = option_label(value)
            if hours not in self.options(attr):
                raise ValueError("Unsupported forget-free duration")
            body = self.encode_fresh(True)
            body[FRESH_TIME_REQUEST] = int(hours)
            return body
        body = super().encode(attr, value)
        if attr == Key.drying_control:
            body[RINSE_OFFSET] |= DRYER_KEEP_RINSES
        return body
