"""Midea lan device selector tests."""

from midealan.const import DeviceType, ProtocolVersion
from midealan.devices import device_selector
from midealan.devices.ac import MideaACDevice
from midealan.devices.x13 import Midea13Device
from midealan.devices.x51 import MideaX51Device


class TestDeviceSelector:
    """Test device_selector."""

    def test_device_selector_high_type(self) -> None:
        """Test device_selector with a device type >= 0xA0."""
        device = device_selector(
            name="Test Device",
            device_id=1,
            device_type=DeviceType.AC,
            ip_address="192.168.1.100",
            port=6444,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            customize="",
            protocol_code=16,
        )
        assert isinstance(device, MideaACDevice)
        assert device.protocol_code == 16

    def test_device_selector_mqxf_cloud_ce_identity(self) -> None:
        """Select AC for MQXF devices reported as CE by the cloud."""
        device = device_selector(
            name="MQXF",
            device_id=1,
            device_type=DeviceType.CE,
            ip_address="192.0.2.1",
            port=6444,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V3,
            model="24296693",
            subtype=1,
            customize="",
        )
        assert isinstance(device, MideaACDevice)

    def test_device_selector_low_type(self) -> None:
        """Test device_selector with a device type < 0xA0 (x-prefixed module)."""
        device = device_selector(
            name="Test Device",
            device_id=1,
            device_type=DeviceType.X13,
            ip_address="192.168.1.100",
            port=6444,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            customize="",
            mac="1234567890ab",
        )
        assert isinstance(device, Midea13Device)

    def test_device_selector_unknown_type(self) -> None:
        """Test device_selector with an unknown device type."""
        device = device_selector(
            name="Test Device",
            device_id=1,
            device_type=DeviceType.X00,
            ip_address="192.168.1.100",
            port=6444,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            customize="",
        )
        assert device is None

    def test_device_selector_x51(self) -> None:
        """Load the 0x51 package through the low-type naming rule."""
        device = device_selector(
            name="0x51 Device",
            device_id=1,
            device_type=DeviceType.X51,
            ip_address="192.0.2.1",
            port=6444,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V1,
            model="test",
            subtype=0,
            customize="",
            manufacturer_code="0008",
        )
        assert isinstance(device, MideaX51Device)

    def test_device_selector_cloud_only(self) -> None:
        """cloud_only is forwarded to the device as the cloud-only run-mode flag."""
        device = device_selector(
            name="Test Device",
            device_id=1,
            device_type=DeviceType.AC,
            ip_address="192.168.1.100",
            port=6444,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            customize="",
            cloud_only=True,
        )
        assert isinstance(device, MideaACDevice)
        assert device._cloud_only is True
