"""Midea lan x26 device."""

import logging
import math
from enum import StrEnum
from typing import Any, ClassVar, Unpack

from midealan.const import DeviceType
from midealan.device import MideaDevice, MideaDeviceInitKwargs

from .message import Message26Response, MessageQuery, MessageSet

_LOGGER = logging.getLogger(__name__)

DIRECTION_MIN_VALUE = 60
DIRECTION_MAX_VALUE = 120


class DeviceAttributes(StrEnum):
    """Midea x26 device attributes."""

    main_light = "main_light"
    main_light_brightness = "main_light_brightness"
    night_light = "night_light"
    night_light_brightness = "night_light_brightness"
    radar_induction_enable = "radar_induction_enable"
    radar_induction_closing_time = "radar_induction_closing_time"
    light_intensity_threshold = "light_intensity_threshold"
    radar_sensitivity = "radar_sensitivity"
    mode = "mode"
    direction = "direction"
    current_humidity = "current_humidity"
    current_radar = "current_radar"
    current_temperature = "current_temperature"
    delay_enable = "delay_enable"
    delay_time = "delay_time"
    soft_wind_enable = "soft_wind_enable"
    windless_enable = "windless_enable"
    anion_enable = "anion_enable"
    smelly_enable = "smelly_enable"
    smelly_threshold = "smelly_threshold"


class Midea26Device(MideaDevice):
    """Midea x26 device."""

    _modes: ClassVar[list[str]] = [
        "off",
        "heat_high",
        "heat_low",
        "bath",
        "blow",
        "ventilation",
        "dry",
    ]
    _directions: ClassVar[list[str]] = [
        "60",
        "70",
        "80",
        "90",
        "100",
        "110",
        "120",
        "oscillate",
    ]

    def __init__(
        self,
        *,
        customize: str,  # noqa: ARG002
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea x26 device."""
        super().__init__(
            device_type=DeviceType.X26,
            **kwargs,
            attributes={
                DeviceAttributes.main_light: False,
                DeviceAttributes.main_light_brightness: None,
                DeviceAttributes.night_light: False,
                DeviceAttributes.night_light_brightness: None,
                DeviceAttributes.radar_induction_enable: None,
                DeviceAttributes.radar_induction_closing_time: None,
                DeviceAttributes.light_intensity_threshold: None,
                DeviceAttributes.radar_sensitivity: None,
                DeviceAttributes.mode: None,
                DeviceAttributes.direction: None,
                DeviceAttributes.current_humidity: None,
                DeviceAttributes.current_radar: None,
                DeviceAttributes.current_temperature: None,
                DeviceAttributes.delay_enable: None,
                DeviceAttributes.delay_time: None,
                DeviceAttributes.soft_wind_enable: None,
                DeviceAttributes.windless_enable: None,
                DeviceAttributes.anion_enable: None,
                DeviceAttributes.smelly_enable: None,
                DeviceAttributes.smelly_threshold: None,
            },
        )
        self._fields: dict[str, Any] = {}

    @staticmethod
    def _convert_to_midea_direction(direction: str) -> int:
        if direction == "oscillate":
            result = 0xFD
        else:
            result = (
                Midea26Device._directions.index(direction) * 10 + 60
                if direction in Midea26Device._directions
                else 0xFD
            )
        return result

    @staticmethod
    def _convert_from_midea_direction(direction: int) -> int:
        if direction > DIRECTION_MAX_VALUE or direction < DIRECTION_MIN_VALUE:
            result = 7
        else:
            result = math.floor((direction - 60 + 5) / 10)
        return result

    @property
    def preset_modes(self) -> list[str]:
        """Midea x26 device preset modes."""
        return Midea26Device._modes

    @property
    def directions(self) -> list[str]:
        """Midea x26 device directions."""
        return Midea26Device._directions

    def build_query(self) -> list[MessageQuery]:
        """Midea x26 device build query."""
        return [MessageQuery(self._message_protocol_version)]

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea x26 device process message."""
        message = Message26Response(msg)
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        new_status = {}
        # Message26Response only populates `.fields` for body_type 0x01;
        # for any other body type, keep the last known fields instead of
        # raising AttributeError.
        self._fields = getattr(message, "fields", self._fields)
        for status in self._attributes:
            if hasattr(message, str(status)):
                value = getattr(message, str(status))
                if status == DeviceAttributes.mode:
                    self._attributes[status] = Midea26Device._modes[value]
                elif status == DeviceAttributes.direction:
                    self._attributes[status] = Midea26Device._directions[
                        self._convert_from_midea_direction(value)
                    ]
                else:
                    self._attributes[status] = value
                new_status[str(status)] = self._attributes[status]
        return new_status

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Midea x26 device set attribute."""
        settable_fields: dict[str, str] = {
            DeviceAttributes.main_light_brightness.value: "MAIN_LIGHT_BRIGHTNESS",
            DeviceAttributes.night_light_brightness.value: "NIGHT_LIGHT_BRIGHTNESS",
            DeviceAttributes.radar_induction_enable.value: "RADAR_INDUCTION_ENABLE",
            (
                DeviceAttributes.radar_induction_closing_time.value
            ): "RADAR_INDUCTION_CLOSING_TIME",
            (
                DeviceAttributes.light_intensity_threshold.value
            ): "LIGHT_INTENSITY_THRESHOLD",
            DeviceAttributes.radar_sensitivity.value: "RADAR_SENSITIVITY",
            DeviceAttributes.delay_enable.value: "DELAY_ENABLE",
            DeviceAttributes.delay_time.value: "DELAY_TIME",
            DeviceAttributes.soft_wind_enable.value: "SOFT_WIND_ENABLE",
            DeviceAttributes.windless_enable.value: "WINDLESS_ENABLE",
            DeviceAttributes.anion_enable.value: "ANION_ENABLE",
            DeviceAttributes.smelly_enable.value: "SMELLY_ENABLE",
            DeviceAttributes.smelly_threshold.value: "SMELLY_THRESHOLD",
        }
        if (
            attr
            in [
                DeviceAttributes.main_light,
                DeviceAttributes.night_light,
                DeviceAttributes.mode,
                DeviceAttributes.direction,
            ]
            or attr in settable_fields
        ):
            message = MessageSet(self._message_protocol_version)
            message.fields = self._fields
            message.main_light = self._attributes[DeviceAttributes.main_light]
            message.night_light = self._attributes[DeviceAttributes.night_light]
            message.mode = Midea26Device._modes.index(
                self._attributes[DeviceAttributes.mode],
            )
            message.direction = self._convert_to_midea_direction(
                self._attributes[DeviceAttributes.direction],
            )
            if attr in [DeviceAttributes.main_light, DeviceAttributes.night_light]:
                message.main_light = False
                message.night_light = False
                setattr(message, str(attr), value)
            elif attr == DeviceAttributes.mode:
                message.mode = Midea26Device._modes.index(str(value))
            elif attr == DeviceAttributes.direction:
                message.direction = self._convert_to_midea_direction(str(value))
            elif attr in settable_fields:
                message.fields[settable_fields[attr]] = int(value)
            else:
                _LOGGER.warning(
                    "[%s] Unsupported settable attribute: %s",
                    self.device_id,
                    attr,
                )
            self.build_send(message)
            if attr in (DeviceAttributes.main_light, DeviceAttributes.night_light):
                self._attributes[attr] = bool(value)
        else:
            _LOGGER.warning("[%s] Unsupported attribute: %s", self.device_id, attr)


class MideaAppliance(Midea26Device):
    """Midea x26 appliance."""
