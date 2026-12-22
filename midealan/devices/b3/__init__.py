"""Midea lan B3 device."""

import logging
from enum import StrEnum
from typing import Any, ClassVar, Unpack

from midealan.const import DeviceType
from midealan.device import MideaDevice, MideaDeviceInitKwargs
from midealan.exceptions import ValueWrongType

from .message import (
    BOTTOM_MODE_BYTE,
    BOTTOM_STATUS_BYTE,
    LOCK_BYTE,
    MIDDLE_MODE_BYTE,
    MIDDLE_STATUS_BYTE,
    MODE_CODES,
    MODE_NAMES,
    STATUS_CODES,
    TOP_MODE_BYTE,
    TOP_STATUS_BYTE,
    MessageB3Response,
    MessageQuery,
    MessageSet,
)

_LOGGER = logging.getLogger(__name__)


class DeviceAttributes(StrEnum):
    """Midea lan B3 device attributes."""

    top_compartment_status = "top_compartment_status"
    top_compartment_mode = "top_compartment_mode"
    top_compartment_temperature = "top_compartment_temperature"
    top_compartment_remaining = "top_compartment_remaining"
    top_compartment_door = "top_compartment_door"
    top_compartment_preheating = "top_compartment_preheating"
    top_compartment_cooling = "top_compartment_cooling"
    middle_compartment_status = "middle_compartment_status"
    middle_compartment_mode = "middle_compartment_mode"
    middle_compartment_temperature = "middle_compartment_temperature"
    middle_compartment_remaining = "middle_compartment_remaining"
    middle_compartment_door = "middle_compartment_door"
    middle_compartment_preheating = "middle_compartment_preheating"
    middle_compartment_cooling = "middle_compartment_cooling"
    bottom_compartment_status = "bottom_compartment_status"
    bottom_compartment_mode = "bottom_compartment_mode"
    bottom_compartment_temperature = "bottom_compartment_temperature"
    bottom_compartment_remaining = "bottom_compartment_remaining"
    bottom_compartment_door = "bottom_compartment_door"
    bottom_compartment_preheating = "bottom_compartment_preheating"
    bottom_compartment_cooling = "bottom_compartment_cooling"
    lock = "lock"


class MideaB3Device(MideaDevice):
    """Midea lan B3 device."""

    _status: ClassVar[dict[int, str]] = {
        0x00: "off",
        0x01: "standby",
        0x02: "working",
        0x03: "delay",
        0x04: "finished",
    }

    # Calibrated program codes for model 0090Q15S (exposed by midea_ac_lan).
    MODE_NAMES: ClassVar[dict[int, str]] = MODE_NAMES
    MODE_CODES: ClassVar[dict[str, int]] = MODE_CODES
    # Compartment status bytes that may be commanded (off / standby / working).
    STATUS_CODES: ClassVar[dict[str, int]] = STATUS_CODES

    _MODE_STATUS_BYTES: ClassVar[dict[str, tuple[int, int]]] = {
        DeviceAttributes.top_compartment_status: (
            TOP_STATUS_BYTE,
            TOP_MODE_BYTE,
        ),
        DeviceAttributes.middle_compartment_status: (
            MIDDLE_STATUS_BYTE,
            MIDDLE_MODE_BYTE,
        ),
        DeviceAttributes.bottom_compartment_status: (
            BOTTOM_STATUS_BYTE,
            BOTTOM_MODE_BYTE,
        ),
    }

    def __init__(
        self,
        *,
        customize: str,  # noqa: ARG002
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Initialize Midea lan B3 device."""
        super().__init__(
            device_type=DeviceType.B3,
            **kwargs,
            attributes={
                DeviceAttributes.top_compartment_status: None,
                DeviceAttributes.top_compartment_mode: None,
                DeviceAttributes.top_compartment_temperature: None,
                DeviceAttributes.top_compartment_remaining: None,
                DeviceAttributes.top_compartment_door: False,
                DeviceAttributes.top_compartment_preheating: False,
                DeviceAttributes.top_compartment_cooling: False,
                DeviceAttributes.middle_compartment_status: None,
                DeviceAttributes.middle_compartment_mode: None,
                DeviceAttributes.middle_compartment_temperature: None,
                DeviceAttributes.middle_compartment_remaining: None,
                DeviceAttributes.middle_compartment_door: False,
                DeviceAttributes.middle_compartment_preheating: False,
                DeviceAttributes.middle_compartment_cooling: False,
                DeviceAttributes.bottom_compartment_status: None,
                DeviceAttributes.bottom_compartment_mode: None,
                DeviceAttributes.bottom_compartment_temperature: None,
                DeviceAttributes.bottom_compartment_remaining: None,
                DeviceAttributes.bottom_compartment_door: False,
                DeviceAttributes.bottom_compartment_preheating: False,
                DeviceAttributes.bottom_compartment_cooling: False,
                DeviceAttributes.lock: False,
            },
        )

    def build_query(self) -> list[MessageQuery]:
        """Midea lan B3 device build query."""
        return [MessageQuery(self._message_protocol_version)]

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Midea lan B3 process message."""
        message = MessageB3Response(msg)
        _LOGGER.debug("[%s] Received: %s", self.device_id, message)
        new_status = {}
        for status in self._attributes:
            if hasattr(message, str(status)):
                value = getattr(message, str(status))
                if status in [
                    DeviceAttributes.top_compartment_status,
                    DeviceAttributes.middle_compartment_status,
                    DeviceAttributes.bottom_compartment_status,
                ]:
                    if value in MideaB3Device._status:
                        self._attributes[status] = MideaB3Device._status.get(value)
                    else:
                        self._attributes[status] = None
                else:
                    self._attributes[status] = value
                new_status[str(status)] = self._attributes[status]
        return new_status

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Midea lan B3 device set attribute.

        Only the two bytes for the addressed compartment are written; every
        other byte stays ``0xFF`` ("unchanged") so a command never disturbs the
        other compartment or the middle compartment.
        """
        values: dict[int, int] = {}

        if attr == DeviceAttributes.lock:
            if not isinstance(value, bool):
                msg = "[b3] lock expects a bool"
                raise ValueWrongType(msg)
            values[LOCK_BYTE] = 0x01 if value else 0x00
        elif attr in self._MODE_STATUS_BYTES:
            status_byte, mode_byte = self._MODE_STATUS_BYTES[attr]
            if not isinstance(value, str) or value not in ("off", "standby"):
                msg = "[b3] compartment status expects 'off' or 'standby'"
                raise ValueWrongType(msg)
            values[status_byte] = STATUS_CODES[value]
        elif attr.endswith("_mode"):
            compartment = attr.removesuffix("_mode")
            status_attr = f"{compartment}_status"
            if status_attr not in self._MODE_STATUS_BYTES:
                msg = f"[b3] unsupported attribute: {attr}"
                raise ValueWrongType(msg)
            status_byte, mode_byte = self._MODE_STATUS_BYTES[status_attr]
            if isinstance(value, bool):
                msg = f"[b3] unsupported mode: {value}"
                raise ValueWrongType(msg)
            if isinstance(value, (int, float)):
                code = int(value)
                if code not in MODE_NAMES:
                    msg = f"[b3] unsupported mode code: {value}"
                    raise ValueWrongType(msg)
            elif isinstance(value, str) and value in MODE_CODES:
                code = MODE_CODES[value]
            else:
                msg = f"[b3] unsupported mode: {value}"
                raise ValueWrongType(msg)
            if code == 0x00:
                # Cancel a running program: return to standby with no mode.
                values[status_byte] = STATUS_CODES["standby"]
                values[mode_byte] = 0x00
            else:
                # Start the program: status 0x02 (working) + mode byte,
                # matching assembleByteFromControlJson in the Lua protocol.
                values[status_byte] = STATUS_CODES["working"]
                values[mode_byte] = code
        else:
            msg = f"[b3] unsupported attribute: {attr}"
            raise ValueWrongType(msg)

        self.build_send(MessageSet(self._message_protocol_version, values))


class MideaAppliance(MideaB3Device):
    """Midea lan B3 appliance."""
