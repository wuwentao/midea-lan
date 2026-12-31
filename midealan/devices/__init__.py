"""Midea lan devices."""

from collections.abc import Callable, Coroutine
from importlib import import_module
from typing import Any, cast

from midealan.const import DeviceType, ProtocolVersion
from midealan.device import MideaDevice
from midealan.tls import CertBundle

# These identities can be reported as CE but speak AC BB. The Lua X20
# control length cannot be inferred from the length of an X11 status.
AC_BB_X20_LENGTHS = {
    ("24296529", 0): 51,
    ("24296529", 1): 51,
    ("24296693", 1): 66,
}


def device_selector(
    name: str,
    device_id: int,
    device_type: int,
    ip_address: str,
    port: int,
    token: str,
    key: str,
    device_protocol: ProtocolVersion,
    model: str,
    subtype: int,
    customize: str,
    mac: str | None = None,
    serial_number: str | None = None,
    sn8: str | None = None,
    manufacturer_code: str | None = None,
    cloud_name: str | None = None,
    cert_bundle: CertBundle | None = None,
    cloud_send_factory: (
        Callable[[bytes], Coroutine[Any, Any, bytes | None]] | None
    ) = None,
    cloud_only: bool = False,
    protocol_code: int | None = None,
) -> MideaDevice:
    """Select and load device."""
    try:
        if device_type == DeviceType.CE and (model, subtype) in AC_BB_X20_LENGTHS:
            device_type = DeviceType.AC
        if device_type < DeviceType.A0:
            device_path = f".{f'x{device_type:02x}'}"
        else:
            device_path = f".{f'{device_type:02x}'}"
        module = import_module(device_path, __package__)
        device = module.MideaAppliance(
            name=name,
            device_id=device_id,
            ip_address=ip_address,
            port=port,
            token=token,
            key=key,
            device_protocol=device_protocol,
            model=model,
            subtype=subtype,
            customize=customize,
            mac=mac,
            serial_number=serial_number,
            sn8=sn8,
            manufacturer_code=manufacturer_code,
            cloud_name=cloud_name,
            protocol_code=protocol_code,
        )
        # Provision the udp_version>=4 TLS certificate bundle after
        # construction; device subclasses forward MideaDeviceInitKwargs and do
        # not accept cert_bundle as a constructor argument.
        device.apply_cert_bundle(cert_bundle)
        # Install the optional cloud transparent-control coroutine factory the
        # same way (also kept off the constructor so subclasses need not forward
        # it).
        device.set_cloud_send_factory(cloud_send_factory)
        # Opt the device into cloud-only run mode (no LAN socket, cloud-driven
        # refresh). Only meaningful together with cloud_send_factory; defaults
        # off so LAN devices are unaffected.
        device.set_cloud_only(cloud_only)
    except ModuleNotFoundError:
        device = None
    return cast("MideaDevice", device)
