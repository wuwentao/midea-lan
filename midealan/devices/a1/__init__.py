"""Midea lan A1 device."""

import json
import logging
from enum import StrEnum
from typing import Any, ClassVar, Unpack

from midealan.const import DeviceType
from midealan.device import MideaDevice, MideaDeviceInitKwargs

from .message import (
    MIN_TARGET_HUMIDITY,
    GroupOneQuery,
    MessageA1Response,
    MessageQuery,
    MessageSet,
)

_LOGGER = logging.getLogger(__name__)

INITIAL_FAN_SPEED = 60
DEFAULT_HUMIDITY_STEP = 1.0
MAX_TARGET_HUMIDITY = 85.0
GROUP_ONE_PROFILE_MODEL = "00000Q1A"
GROUP_ONE_PROFILE_SUBTYPE = 41377


class DeviceAttributes(StrEnum):
    """Device A1 attributes."""

    power = "power"
    prompt_tone = "prompt_tone"
    child_lock = "child_lock"
    mode = "mode"
    fan_speed = "fan_speed"
    swing = "swing"
    target_humidity = "target_humidity"
    anion = "anion"
    pump = "pump"
    tank = "tank"
    water_level_set = "water_level_set"
    tank_full = "tank_full"
    current_humidity = "current_humidity"
    current_temperature = "current_temperature"
    filter_cleaning_reminder = "filter_cleaning_reminder"
    compressor = "compressor"
    evaporator_temperature = "evaporator_temperature"
    # Write-only: clears the filter cleaning reminder; never reported back.
    filter_reset = "filter_reset"


class MideaA1Device(MideaDevice):
    """Midea A1 Device."""

    _default_modes: ClassVar[dict[int, str]] = {
        1: "manual",
        2: "continuous",
        3: "auto",
        4: "clothes_dry",
        5: "shoes_dry",
    }
    _default_speeds: ClassVar[dict[int, str]] = {
        1: "lowest",
        40: "low",
        INITIAL_FAN_SPEED: "medium",
        80: "high",
        102: "auto",
        127: "off",
    }
    _water_level_sets: ClassVar[list[str]] = ["25", "50", "75", "100"]
    _group_one_attributes: ClassVar[tuple[DeviceAttributes, ...]] = (
        DeviceAttributes.compressor,
        DeviceAttributes.evaporator_temperature,
    )

    def __init__(
        self,
        *,
        customize: str,
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea A1 device."""
        sn8 = kwargs.get("sn8")
        normalized_sn8 = (sn8.strip("\x00").strip() or None) if sn8 else None
        profile_identifiers = (kwargs["model"], normalized_sn8)
        self._supports_group_one = (
            kwargs["subtype"] == GROUP_ONE_PROFILE_SUBTYPE
            and GROUP_ONE_PROFILE_MODEL in profile_identifiers
        )
        attributes = {
            DeviceAttributes.power: False,
            DeviceAttributes.prompt_tone: True,
            DeviceAttributes.child_lock: False,
            DeviceAttributes.mode: None,
            DeviceAttributes.fan_speed: "medium",
            DeviceAttributes.swing: False,
            DeviceAttributes.target_humidity: 35,
            DeviceAttributes.anion: False,
            DeviceAttributes.pump: False,
            DeviceAttributes.tank: 0,
            DeviceAttributes.water_level_set: 50,
            DeviceAttributes.tank_full: None,
            DeviceAttributes.current_humidity: None,
            DeviceAttributes.current_temperature: None,
            DeviceAttributes.filter_cleaning_reminder: False,
        }
        if self._supports_group_one:
            attributes.update(
                {
                    DeviceAttributes.compressor: None,
                    DeviceAttributes.evaporator_temperature: None,
                },
            )
        super().__init__(
            device_type=DeviceType.A1,
            **kwargs,
            attributes=attributes,
        )
        self._pump_enable = False
        self._speeds = self._default_speeds
        self._modes = self._default_modes
        self._humidity_step = DEFAULT_HUMIDITY_STEP
        self.set_customize(customize)

    @property
    def modes(self) -> list[str]:
        """Midea A1 device modes."""
        return list(self._modes.values())

    @property
    def fan_speeds(self) -> list[str]:
        """Midea A1 device fan speeds."""
        return list(self._speeds.values())

    @property
    def water_level_sets(self) -> list[str]:
        """Midea A1 device water level options."""
        return MideaA1Device._water_level_sets

    @property
    def humidity_step(self) -> float:
        """Midea A1 target humidity step (for UI / customize)."""
        return self._humidity_step

    def build_query(self) -> list[MessageQuery | GroupOneQuery]:
        """Midea A1 device build query."""
        queries: list[MessageQuery | GroupOneQuery] = [
            MessageQuery(self._message_protocol_version),
        ]
        if self._supports_group_one:
            queries.append(GroupOneQuery(self._message_protocol_version))
        return queries

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea A1 device process message."""
        message = MessageA1Response(bytearray(msg))
        self._message_protocol_version = message.protocol_version
        # Preserve the hidden pump capability bit for future set packets.
        if hasattr(message, "pump_enable"):
            self._pump_enable = message.pump_enable
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        if self._supports_group_one and hasattr(
            message,
            DeviceAttributes.compressor,
        ):
            group_status = {}
            for status in self._group_one_attributes:
                value = getattr(message, status)
                self._attributes[status] = value
                group_status[status.value] = value
            return group_status
        new_status = {}
        for status in self._attributes:
            if hasattr(message, str(status)):
                value = getattr(message, str(status))
                if status == DeviceAttributes.mode:
                    if value in self._modes:
                        self._attributes[status] = self._modes.get(value)
                    else:
                        self._attributes[status] = None
                elif status == DeviceAttributes.fan_speed:
                    if value in self._speeds:
                        self._attributes[status] = self._speeds.get(value)
                    else:
                        self._attributes[status] = None
                elif status == DeviceAttributes.water_level_set:
                    self._attributes[status] = str(value)
                else:
                    self._attributes[status] = value
                tank_full = self._attributes[DeviceAttributes.tank_full]
                tank = self._attributes[DeviceAttributes.tank]
                water_level = int(self._attributes[DeviceAttributes.water_level_set])
                tank_full_calculated = tank >= water_level if bool(tank) else False
                _LOGGER.debug(
                    "Device - tank: %s, tank_full: %s, \
                                     water_level: %s, tank_full_calculated: %s",
                    tank,
                    tank_full,
                    water_level,
                    tank_full_calculated,
                )
                if tank_full is None or tank_full != tank_full_calculated:
                    self._attributes[DeviceAttributes.tank_full] = tank_full_calculated
                    new_status[str(DeviceAttributes.tank_full)] = tank_full_calculated
                new_status[str(status)] = self._attributes[status]
                _LOGGER.debug(
                    "Device after - new_status: %s, tank_full: %s",
                    new_status,
                    self._attributes[DeviceAttributes.tank_full],
                )
        return new_status

    def make_message_set(self) -> MessageSet:
        """Midea A1 device make message set."""
        message = MessageSet(self._message_protocol_version)
        message.power = self._attributes[DeviceAttributes.power]
        message.prompt_tone = self._attributes[DeviceAttributes.prompt_tone]
        message.child_lock = self._attributes[DeviceAttributes.child_lock]
        if self._attributes[DeviceAttributes.mode] in self._modes.values():
            message.mode = {v: k for k, v in self._modes.items()}[
                self._attributes[DeviceAttributes.mode]
            ]
        else:
            message.mode = 1
        if self._attributes[DeviceAttributes.fan_speed] in self._speeds.values():
            message.fan_speed = {v: k for k, v in self._speeds.items()}[
                self._attributes[DeviceAttributes.fan_speed]
            ]
        else:
            message.fan_speed = 40
        target_humidity = self._attributes[DeviceAttributes.target_humidity]
        if isinstance(target_humidity, int | float) and not isinstance(
            target_humidity,
            bool,
        ):
            target_humidity = self._normalize_target_humidity(target_humidity)
        message.target_humidity = target_humidity
        message.swing = self._attributes[DeviceAttributes.swing]
        message.anion = self._attributes[DeviceAttributes.anion]
        message.pump = self._attributes[DeviceAttributes.pump]
        message.pump_enable = self._pump_enable
        message.water_level_set = int(
            self._attributes[DeviceAttributes.water_level_set],
        )
        return message

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Midea A1 device set attribute."""
        if attr in self._group_one_attributes:
            return
        if attr == DeviceAttributes.filter_reset:
            if value:
                self.reset_filter()
            return
        if attr == DeviceAttributes.prompt_tone:
            self._attributes[DeviceAttributes.prompt_tone] = value
            self.update_all({DeviceAttributes.prompt_tone.value: value})
        else:
            message = self.make_message_set()
            if attr == DeviceAttributes.mode:
                if value in self._modes.values():
                    message.mode = {v: k for k, v in self._modes.items()}[str(value)]
            elif attr == DeviceAttributes.fan_speed:
                if value in self._speeds.values():
                    message.fan_speed = {v: k for k, v in self._speeds.items()}[
                        str(value)
                    ]
            elif attr == DeviceAttributes.water_level_set:
                if value in MideaA1Device._water_level_sets:
                    message.water_level_set = int(value)
            elif (
                attr == DeviceAttributes.target_humidity
                and isinstance(
                    value,
                    int | float,
                )
                and not isinstance(value, bool)
            ):
                # Some A1 dehumidifiers accept target humidity only in 5% steps.
                # Round before serializing byte 7 so direct library callers and
                # integrations without native humidifier-step support behave the
                # same way.
                message.target_humidity = self._normalize_target_humidity(value)
            else:
                setattr(message, str(attr), value)
            self.build_send(message)

    def _normalize_target_humidity(self, value: float) -> int:
        """Round a numeric target humidity to the configured whole-percent step."""
        step = int(self._humidity_step)
        humidity = int((float(value) / step) + 0.5) * step
        if step > DEFAULT_HUMIDITY_STEP:
            minimum = int(MIN_TARGET_HUMIDITY)
            maximum = int(MAX_TARGET_HUMIDITY)
            first_valid_step = ((minimum + step - 1) // step) * step
            last_valid_step = (maximum // step) * step
            humidity = max(first_valid_step, min(last_valid_step, humidity))
        return humidity

    def reset_filter(self) -> None:
        """Send the one-shot filter cleaning reminder reset command.

        The packet carries the current cached settings, so only the filter
        control bit (Lua ``filter_value``) changes on the appliance.
        """
        message = self.make_message_set()
        message.filter_reset = True
        self.build_send(message)

    def set_customize(self, customize: str) -> None:
        """Midea A1 Device set customize."""
        self._speeds = self._default_speeds
        self._humidity_step = DEFAULT_HUMIDITY_STEP
        if customize and len(customize) > 0:
            try:
                params = json.loads(customize)
                if params:
                    to_update: dict[str, Any] = {}
                    if "speeds" in params:
                        self._speeds = {}
                        speeds = {}
                        for k, v in params.get("speeds").items():
                            speeds[int(k)] = v
                        keys = sorted(speeds.keys())
                        for k in keys:
                            self._speeds[k] = speeds[k]
                        to_update["speeds"] = self._speeds
                    if "modes" in params:
                        self._modes = {}
                        modes = {}
                        for k, v in params.get("modes").items():
                            modes[int(k)] = v
                        keys = sorted(modes.keys())
                        for k in keys:
                            self._modes[k] = modes[k]
                        to_update["modes"] = self._modes
                    if isinstance(params.get("prompt_tone"), bool):
                        prompt_tone = params["prompt_tone"]
                        self._attributes[DeviceAttributes.prompt_tone] = prompt_tone
                        to_update[DeviceAttributes.prompt_tone.value] = prompt_tone
                    if "humidity_step" in params:
                        step = params.get("humidity_step")
                        if (
                            isinstance(step, int | float)
                            and not isinstance(step, bool)
                            and float(step).is_integer()
                            and float(step) >= DEFAULT_HUMIDITY_STEP
                            and float(step) <= MAX_TARGET_HUMIDITY
                        ):
                            self._humidity_step = float(step)
                            to_update["humidity_step"] = self._humidity_step
                        else:
                            _LOGGER.error(
                                "[%s] Unsupported humidity_step for A1: %s",
                                self.device_id,
                                step,
                            )
                    if to_update:
                        self.update_all(to_update)
                if (
                    self._attributes[DeviceAttributes.fan_speed]
                    == self._default_speeds[INITIAL_FAN_SPEED]
                    and INITIAL_FAN_SPEED in self._speeds
                ):
                    self._attributes[DeviceAttributes.fan_speed] = self._speeds[
                        INITIAL_FAN_SPEED
                    ]
            except Exception:
                _LOGGER.exception(
                    "[%s] Set customize error - %s",
                    self.device_id,
                    customize,
                )


class MideaAppliance(MideaA1Device):
    """Midea A1 Appliance."""
