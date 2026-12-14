"""Midea Lan E2 device."""

import json
import logging
import math
from enum import IntEnum, StrEnum
from typing import Any, Unpack

from midealan.const import DeviceType
from midealan.device import MideaDevice, MideaDeviceInitKwargs

from .message import (
    MessageE2Response,
    MessagePower,
    MessageQuery,
    MessageSet,
    NewProtocolSet,
)


class OldProtocol(StrEnum):
    """Old protocol."""

    auto = "auto"
    true = "true"
    false = "false"


class E2SubType(IntEnum):
    """E2 sub type."""

    T82 = 82
    T85 = 85
    T123 = 123
    T255 = 255
    T36353 = 36353


_LOGGER = logging.getLogger(__name__)

# T_0000_E2_24.lua labels body byte 26 bit 0 as bottom_heat and bit 1 as
# top_heat. Model 510003CN subtype 255 reports those two heater states in the
# opposite physical order. Keep the correction limited to the verified device.
# https://github.com/wuwentao/midea_ac_lan/issues/1264
TANK_HEAT_REVERSED_KEYS = frozenset({("510003CN", E2SubType.T255)})

# The SmartHome plugin maps 510003BJ to its ed3 profile. Its power and
# temperature controls are separate; this opt-in refresh is only for the
# firmware identified in midea_ac_lan issue 1292.
POWER_ON_TEMPERATURE_REFRESH_KEYS = frozenset({("510003BJ", E2SubType.T255)})
E2_TEMPERATURE_MIN = 30.0
E2_TEMPERATURE_MAX = 75.0

# The official plugin exposes model 51032DV5 subtype 123 through its doubleTank
# control. T_0000_E2_24.lua maps that control to one_egg/two_egg (property 0x19)
# instead of half_heat/whole_heat (property 0x04).
# https://github.com/wuwentao/midea_ac_lan/issues/427
DOUBLE_TANK_MODE_KEYS = frozenset({("51032DV5", E2SubType.T123)})


class DeviceAttributes(StrEnum):
    """Midea E2 device attributes."""

    power = "power"
    heating = "heating"
    keep_warm = "keep_warm"
    protection = "protection"
    current_temperature = "current_temperature"
    target_temperature = "target_temperature"
    whole_tank_heating = "whole_tank_heating"
    variable_heating = "variable_heating"
    heating_time_remaining = "heating_time_remaining"
    water_consumption = "water_consumption"
    heating_power = "heating_power"
    fast_hot_power = "fast_hot_power"
    water_flow = "water_flow"
    sterilization = "sterilization"
    heat_water_level = "heat_water_level"
    eplus = "eplus"
    memory = "memory"
    fast_wash = "fast_wash"
    half_heat = "half_heat"
    summer = "summer"
    winter = "winter"
    efficient = "efficient"
    night = "night"
    screen_off = "screen_off"
    sleep = "sleep"
    cloud = "cloud"
    appoint_wash = "appoint_wash"
    now_wash = "now_wash"
    smart_sterilize = "smart_sterilize"
    sterilize_high_temp = "sterilize_high_temp"
    uv_sterilize = "uv_sterilize"
    discharge_status = "discharge_status"
    top_temp = "top_temp"
    bottom_heat = "bottom_heat"
    top_heat = "top_heat"
    water_cyclic = "water_cyclic"
    water_system = "water_system"
    in_temperature = "in_temperature"
    day_water_consumption = "day_water_consumption"
    volume = "volume"
    rate = "rate"


class MideaE2Device(MideaDevice):
    """Midea E2 device."""

    def __init__(
        self,
        *,
        customize: str,
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea E2 device."""
        super().__init__(
            device_type=DeviceType.E2,
            **kwargs,
            attributes={
                DeviceAttributes.power: False,
                DeviceAttributes.heating: False,
                DeviceAttributes.keep_warm: False,
                DeviceAttributes.protection: False,
                DeviceAttributes.current_temperature: None,
                DeviceAttributes.target_temperature: 40.0,
                DeviceAttributes.whole_tank_heating: False,
                DeviceAttributes.variable_heating: False,
                DeviceAttributes.heating_time_remaining: 0,
                DeviceAttributes.water_consumption: None,
                DeviceAttributes.heating_power: None,
                DeviceAttributes.fast_hot_power: None,
                DeviceAttributes.water_flow: None,
                DeviceAttributes.sterilization: None,
                DeviceAttributes.heat_water_level: None,
                DeviceAttributes.eplus: None,
                DeviceAttributes.memory: None,
                DeviceAttributes.fast_wash: None,
                DeviceAttributes.half_heat: None,
                DeviceAttributes.summer: None,
                DeviceAttributes.winter: None,
                DeviceAttributes.efficient: None,
                DeviceAttributes.night: None,
                DeviceAttributes.screen_off: None,
                DeviceAttributes.sleep: None,
                DeviceAttributes.cloud: None,
                DeviceAttributes.appoint_wash: None,
                DeviceAttributes.now_wash: None,
                DeviceAttributes.smart_sterilize: None,
                DeviceAttributes.sterilize_high_temp: None,
                DeviceAttributes.uv_sterilize: None,
                DeviceAttributes.discharge_status: None,
                DeviceAttributes.top_temp: None,
                DeviceAttributes.bottom_heat: None,
                DeviceAttributes.top_heat: None,
                DeviceAttributes.water_cyclic: None,
                DeviceAttributes.water_system: None,
                DeviceAttributes.in_temperature: None,
                DeviceAttributes.day_water_consumption: None,
                DeviceAttributes.volume: None,
                DeviceAttributes.rate: None,
            },
        )
        self._default_old_protocol = OldProtocol.auto
        self._old_protocol = self._default_old_protocol
        # target_temperature step
        self._temperature_step: float | None = None
        self._default_temperature_step = 1.0
        self._precision_halves: bool | None = None
        self._default_precision_halves = False
        self._default_heating_power_multiplier = 1.0
        self._heating_power_multiplier = self._default_heating_power_multiplier
        self._power_on_temperature_refresh = False
        self.set_customize(customize)

    @property
    def precision_halves(self) -> bool | None:
        """Midea E2 device precision halves."""
        return self._precision_halves

    @property
    def temperature_step(self) -> float | None:
        """Midea E2 device target temperature step."""
        return self._temperature_step

    def _normalize_old_protocol(self, value: str | bool | int) -> OldProtocol:
        if isinstance(value, str):
            return_value = OldProtocol(value)
            if return_value == OldProtocol.auto:
                result = self.subtype <= E2SubType.T82 or self.subtype in [
                    E2SubType.T85,
                    E2SubType.T36353,
                ]
                return_value = OldProtocol.true if result else OldProtocol.false
        if isinstance(value, bool | int):
            return_value = OldProtocol.true if value else OldProtocol.false
        return return_value

    def build_query(self) -> list[MessageQuery]:
        """Midea E2 device build query."""
        return [MessageQuery(self._message_protocol_version)]

    def _fix_tank_heat(self, message: MessageE2Response) -> None:
        """Correct reversed tank-heater states for verified devices."""
        if (
            (str(self.model), int(self.subtype)) not in TANK_HEAT_REVERSED_KEYS
            or not hasattr(message, "bottom_heat")
            or not hasattr(message, "top_heat")
        ):
            return
        message.bottom_heat, message.top_heat = message.top_heat, message.bottom_heat

    def _fix_double_tank_mode(self, message: MessageE2Response) -> None:
        """Map one_egg/two_egg status to the public whole-tank attribute."""
        if (str(self.model), int(self.subtype)) not in DOUBLE_TANK_MODE_KEYS:
            return
        one_egg = getattr(message, "one_egg", None)
        two_egg = getattr(message, "two_egg", None)
        if one_egg or two_egg:
            message.whole_tank_heating = bool(two_egg)  # type: ignore[attr-defined]

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea E2 device process message."""
        message = MessageE2Response(msg)
        self._fix_tank_heat(message)
        self._fix_double_tank_mode(message)
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        new_status = {}
        for status in self._attributes:
            if hasattr(message, str(status)):
                value = getattr(message, str(status))
                if (
                    self._precision_halves
                    and value is not None
                    and status
                    in (
                        DeviceAttributes.current_temperature,
                        DeviceAttributes.target_temperature,
                    )
                ):
                    value = value / 2
                if (
                    status == DeviceAttributes.heating_power
                    and value is not None
                    and self._heating_power_multiplier != 1.0
                ):
                    value = round(value * self._heating_power_multiplier)
                self._attributes[status] = value
                new_status[str(status)] = value
        return new_status

    def make_message_set(self) -> MessageSet:
        """Midea E2 device make message set."""
        message = MessageSet(self._message_protocol_version)
        message.protection = self._attributes[DeviceAttributes.protection]
        message.whole_tank_heating = self._attributes[
            DeviceAttributes.whole_tank_heating
        ]
        message.target_temperature = self._attributes[
            DeviceAttributes.target_temperature
        ]
        message.variable_heating = self._attributes[DeviceAttributes.variable_heating]
        return message

    def _make_new_protocol_temperature(self, value: float) -> NewProtocolSet:
        """Build a plugin-compatible partial temperature command."""
        message = NewProtocolSet(self._message_protocol_version)
        message.target_temperature = value * 2 if self._precision_halves else value
        return message

    def _power_on_with_temperature_refresh(self) -> None:
        """Work around the verified 510003BJ power-on heating state machine."""
        power = MessagePower(self._message_protocol_version)
        power.power = True
        self.build_send(power)

        target = self._attributes[DeviceAttributes.target_temperature]
        if not isinstance(target, int | float) or not math.isfinite(target):
            _LOGGER.warning(
                "[%s] Cannot refresh target temperature after power-on: %r",
                self.device_id,
                target,
            )
            return
        step = self._temperature_step or self._default_temperature_step
        refreshed = target - step if target >= E2_TEMPERATURE_MAX else target + step
        refreshed = max(E2_TEMPERATURE_MIN, min(E2_TEMPERATURE_MAX, refreshed))
        if refreshed == target:
            _LOGGER.warning(
                "[%s] Cannot refresh target temperature at the configured limit: %s",
                self.device_id,
                target,
            )
            return
        self.build_send(self._make_new_protocol_temperature(refreshed))
        self.build_send(self._make_new_protocol_temperature(target))

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Midea E2 device set attribute."""
        message: MessagePower | MessageSet | NewProtocolSet | None = None
        if attr not in [
            DeviceAttributes.heating,
            DeviceAttributes.keep_warm,
            DeviceAttributes.current_temperature,
        ]:
            old_protocol = self._normalize_old_protocol(self._old_protocol)
            if self._precision_halves and attr == DeviceAttributes.target_temperature:
                value = value * 2
            if attr == DeviceAttributes.power:
                if (
                    bool(value)
                    and not self._attributes[DeviceAttributes.power]
                    and self._power_on_temperature_refresh
                    and self._normalize_old_protocol(self._old_protocol)
                    == OldProtocol.false
                    and (str(self.model), int(self.subtype))
                    in POWER_ON_TEMPERATURE_REFRESH_KEYS
                ):
                    self._power_on_with_temperature_refresh()
                    return
                message = MessagePower(self._message_protocol_version)
                message.power = bool(value)
            elif (
                attr == DeviceAttributes.whole_tank_heating
                and (str(self.model), int(self.subtype)) in DOUBLE_TANK_MODE_KEYS
            ):
                message = NewProtocolSet(self._message_protocol_version)
                message.double_tank_heating = bool(value)
            elif old_protocol == OldProtocol.true:
                message = self.make_message_set()
                if not hasattr(message, str(attr)):
                    # MessageSet only carries protection, whole_tank_heating,
                    # target_temperature and variable_heating. setattr() would
                    # happily create an unused attribute and the message would
                    # be sent without the requested change, so the command is
                    # silently lost. Ignore it instead, and tell the user how
                    # to opt in to the new protocol if the device supports it.
                    _LOGGER.warning(
                        "[%s] Attribute %s is not supported by the old protocol "
                        "and was ignored. If your device supports the new "
                        'protocol, set customize to {"old_protocol": false}.',
                        self.device_id,
                        attr,
                    )
                    return
                setattr(message, str(attr), value)
            else:
                message = NewProtocolSet(self._message_protocol_version)
                setattr(message, str(attr), value)
            self.build_send(message)

    def set_customize(self, customize: str) -> None:
        """Midea E2 device set customize."""
        self._old_protocol = self._default_old_protocol
        self._temperature_step = self._default_temperature_step
        self._precision_halves = self._default_precision_halves
        self._heating_power_multiplier = self._default_heating_power_multiplier
        self._power_on_temperature_refresh = False
        if customize and len(customize) > 0:
            try:
                params = json.loads(customize)
                if params and "old_protocol" in params:
                    self._old_protocol = self._normalize_old_protocol(
                        params["old_protocol"],
                    )
                if params and "temperature_step" in params:
                    self._temperature_step = float(params.get("temperature_step"))
                if params and "precision_halves" in params:
                    self._precision_halves = params.get("precision_halves")
                if params and "heating_power_multiplier" in params:
                    heating_power_multiplier = float(
                        params.get("heating_power_multiplier"),
                    )
                    if math.isfinite(heating_power_multiplier):
                        self._heating_power_multiplier = heating_power_multiplier
                if params and "power_on_temperature_refresh" in params:
                    self._power_on_temperature_refresh = (
                        params["power_on_temperature_refresh"] is True
                    )
            except Exception:
                _LOGGER.exception("[%s] Set customize error", self.device_id)
            self.update_all(
                {
                    "temperature_step": self._temperature_step,
                    "old_protocol": self._old_protocol,
                    "precision_halves": self._precision_halves,
                    "heating_power_multiplier": self._heating_power_multiplier,
                    "power_on_temperature_refresh": self._power_on_temperature_refresh,
                },
            )


class MideaAppliance(MideaE2Device):
    """Midea E2 appliance."""
