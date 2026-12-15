"""Test x9b Device."""

from collections.abc import Awaitable, Mapping
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from midealan.const import ProtocolVersion
from midealan.device import MessageResult, ResponseException
from midealan.devices.x9b import (
    DeviceAttributes,
    MideaAppliance,
    MideaX9BDevice,
)
from midealan.devices.x9b.message import (
    MessageQuery,
    MessageQueryCameraOta,
    MessageSetCooking,
    MessageSetParam,
    MessageSetState,
    X9BProtocol,
)
from midealan.exceptions import SocketException, ValueOutOfRange, ValueWrongType


class TestMideaX9BDevice:
    """Test Midea x9b Device."""

    device: MideaX9BDevice

    @pytest.fixture(autouse=True)
    def _setup_device(self) -> None:
        """Midea x9b Device setup."""
        self.device = MideaX9BDevice(
            name="Test Device",
            device_id=1,
            ip_address="192.168.1.1",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V3,
            model="test_model",
            subtype=1,
            customize="test_customize",
        )

    def test_appliance_alias(self) -> None:
        """The MideaAppliance alias resolves to the device class."""
        assert issubclass(MideaAppliance, MideaX9BDevice)

    def test_power_save_silence_expected(self) -> None:
        """0x9B opts into power-save silence handling (issue #307)."""
        assert self.device._power_save_silence_expected() is True

    def test_initial_attributes(self) -> None:
        """All decoder attributes start as None."""
        assert "work_mode" in self.device.attributes
        assert self.device.attributes["work_mode"] is None
        assert DeviceAttributes("work_mode") == "work_mode"

    def test_build_query(self) -> None:
        """An unidentified device receives every known protocol probe."""
        queries = self.device.build_query()
        assert [type(query) for query in queries] == [
            MessageQuery,
            MessageQueryCameraOta,
        ]
        assert self.device.protocol_flags == {
            X9BProtocol.STATUS: False,
            X9BProtocol.STATUS_V4: False,
            X9BProtocol.CAMERA_OTA: False,
        }

    @pytest.mark.parametrize(
        ("model", "sn8", "subtype"),
        [
            ("test_model", "700ZG249", 1),
            ("S50E5", None, 99),
            ("70100277", None, 2),
            ("0BS5053W", None, 3),
            ("unlisted", None, 255),
        ],
    )
    def test_identity_does_not_select_protocol(
        self,
        model: str,
        sn8: str | None,
        subtype: int,
    ) -> None:
        """SN8, model and subtype never decide a wire protocol."""
        device = self._make_device(model=model, sn8=sn8, subtype=subtype)
        assert device.protocol_flags == {
            X9BProtocol.STATUS: False,
            X9BProtocol.STATUS_V4: False,
            X9BProtocol.CAMERA_OTA: False,
        }
        assert [type(query) for query in device.build_query()] == [
            MessageQuery,
            MessageQueryCameraOta,
        ]

    def test_status_capability_stops_unknown_camera_probe(self) -> None:
        """A standard response leaves only the standard query for refreshes."""
        self.device._protocol_flags[X9BProtocol.STATUS] = True
        assert [type(query) for query in self.device.build_query()] == [MessageQuery]

    def test_camera_ota_capability_keeps_both_queries(self) -> None:
        """A camera OTA response keeps its extension and common status queries."""
        self.device._protocol_flags[X9BProtocol.CAMERA_OTA] = True
        assert [type(query) for query in self.device.build_query()] == [
            MessageQuery,
            MessageQueryCameraOta,
        ]

    def test_process_message(self) -> None:
        """Status attributes and the status capability come from the response."""
        with patch("midealan.devices.x9b.MessageX9BResponse") as mock_response:
            instance = mock_response.return_value
            instance.protocol_version = ProtocolVersion.V3
            instance.response_protocol = X9BProtocol.STATUS
            instance.detected_protocols = {X9BProtocol.STATUS}
            instance.protocol_evidence = {X9BProtocol.STATUS: "status frame"}
            instance.attributes = {
                "work_mode": "above_tube",
                "lock": "on",
                "not_an_attribute": 1,
            }
            new_status = self.device.process_message(b"")
            self.device.process_message(b"")
        assert new_status == {"work_mode": "above_tube", "lock": "on"}
        assert self.device.attributes["work_mode"] == "above_tube"
        assert "not_an_attribute" not in self.device.attributes
        assert self.device.supports_protocol(X9BProtocol.STATUS)
        assert self.device._last_response_protocol == X9BProtocol.STATUS

    def test_distinctive_response_enables_camera_ota_flag(self) -> None:
        """A camera OTA response enables only its independent query capability."""
        with patch("midealan.devices.x9b.MessageX9BResponse") as mock_response:
            instance = mock_response.return_value
            instance.protocol_version = ProtocolVersion.V3
            instance.response_protocol = X9BProtocol.CAMERA_OTA
            instance.detected_protocols = {X9BProtocol.CAMERA_OTA}
            instance.protocol_evidence = {
                X9BProtocol.CAMERA_OTA: "camera OTA frame",
            }
            instance.attributes = {
                "ota_status_hardware": "camera",
                "camera_version": "V1.2.3",
            }
            self.device.process_message(b"camera response")
        assert self.device.supports_protocol(X9BProtocol.CAMERA_OTA)
        assert not self.device.supports_protocol(X9BProtocol.STATUS_V4)
        assert [type(query) for query in self.device.build_query()] == [
            MessageQuery,
            MessageQueryCameraOta,
        ]
        mock_response.assert_called_once_with(
            b"camera response",
            status_v4_protocol=False,
        )

    def test_status_v4_power_maps_to_work_status(self) -> None:
        """V4 power drives work_status (standby on / save_power off), issue #307.

        The firmware ignores the dedicated power command (0x11/0x01 decode as
        ota_updating/save_power in the V4 status map), so a V4 power write must
        set the status byte through work_status instead of ``message.power``.
        """
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        with patch.object(device, "build_send") as mock_send:
            device.set_attribute("power", value=True)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetState)
        assert message.power is None  # not the ignored dedicated power command
        assert message.work_status == "standby"
        assert message._status_v4 is True
        # standby -> 0x02 in the status byte, not the ignored power 0x11
        assert list(message.body) == [0x02, 0x02, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF, 0xFF]

        with patch.object(device, "build_send") as mock_send:
            device.set_attribute("power", value=False)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetState)
        assert message.work_status == "save_power"
        assert list(message.body)[:2] == [0x02, 0x01]  # save_power -> 0x01

    def test_status_v4_param_uses_v4_encoding(self) -> None:
        """A V4 numeric parameter threads the V4 flag into the param message."""
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        with patch.object(device, "build_send") as mock_send:
            device.set_attribute("fire_power", "fire_power_5")
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetParam)
        assert message._status_v4 is True
        assert list(message.body)[3:5] == [0x02, 0x05]

    def test_status_v4_time_write_preserves_other_components(self) -> None:
        """A V4 single time-field write keeps the device's current h/m/s."""
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        device._attributes["hour_set"] = 1
        device._attributes["second_set"] = 45
        with patch.object(device, "build_send") as mock_send:
            device.set_attribute("minute_set", 30)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetParam)
        assert (message.hour_set, message.minute_set, message.second_set) == (
            1,
            30,
            45,
        )
        assert list(message.body)[3:7] == [0x01, 1, 30, 45]  # full h/m/s preserved

    def test_status_v4_time_write_without_known_siblings_fills_zero(self) -> None:
        """Unknown sibling time components fall back to the encoder's 0x00."""
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        with patch.object(device, "build_send") as mock_send:
            device.set_attribute("minute_set", 30)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetParam)
        assert message.hour_set is None
        assert message.second_set is None
        assert list(message.body)[3:7] == [0x01, 0x00, 30, 0x00]

    def test_status_v4_time_write_merges_pending_sibling(self) -> None:
        """Two rapid single-field time writes merge, not clobber (issue #307).

        Fire-and-forget writes never refresh ``_attributes``, so the second
        write must seed the first field from the value just sent, not the stale
        decoded cache.
        """
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        device._attributes["hour_set"] = 0
        device._attributes["minute_set"] = 20
        device._attributes["second_set"] = 0
        # First write: hour_set -> 1. Siblings seed from the decoded cache.
        with patch.object(device, "build_send") as mock_send:
            device.set_attribute("hour_set", 1)
        first = mock_send.call_args.args[0]
        assert list(first.body)[3:7] == [0x01, 1, 20, 0]
        assert {k: v.value for k, v in device._pending_v4_time.items()} == {
            "hour_set": 1,
        }
        # Second write before any status refresh: minute_set -> 30. hour_set
        # must come from the pending first write (1), not the stale cache (0).
        with patch.object(device, "build_send") as mock_send:
            device.set_attribute("minute_set", 30)
        second = mock_send.call_args.args[0]
        assert (second.hour_set, second.minute_set, second.second_set) == (1, 30, 0)
        assert list(second.body)[3:7] == [0x01, 1, 30, 0]
        assert {k: v.value for k, v in device._pending_v4_time.items()} == {
            "hour_set": 1,
            "minute_set": 30,
        }

    def test_status_v4_time_refresh_clears_confirmed_pending(self) -> None:
        """A refresh reporting the sent value confirms and clears pending (#307)."""
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        with patch.object(device, "build_send"):
            device.set_attribute("hour_set", 5)
        assert device._pending_v4_time["hour_set"].value == 5
        # A response without time fields (camera OTA) leaves pending intact.
        with patch("midealan.devices.x9b.MessageX9BResponse") as mock_response:
            instance = mock_response.return_value
            instance.protocol_version = ProtocolVersion.V3
            instance.response_protocol = X9BProtocol.CAMERA_OTA
            instance.detected_protocols = {X9BProtocol.CAMERA_OTA}
            instance.protocol_evidence = {X9BProtocol.CAMERA_OTA: "camera OTA frame"}
            instance.attributes = {"camera_version": "V1.2.3"}
            device.process_message(b"camera response")
        assert device._pending_v4_time["hour_set"].value == 5
        # A status refresh reporting the same value confirms and clears it.
        self._feed_v4_status(
            device,
            {"hour_set": 5, "minute_set": 0, "second_set": 0},
        )
        assert device._pending_v4_time == {}

    @staticmethod
    def _feed_v4_status(
        device: MideaX9BDevice,
        attributes: Mapping[str, object],
    ) -> None:
        """Deliver a V4 status response carrying ``attributes`` to ``device``."""
        with patch("midealan.devices.x9b.MessageX9BResponse") as mock_response:
            instance = mock_response.return_value
            instance.protocol_version = ProtocolVersion.V3
            instance.response_protocol = X9BProtocol.STATUS
            instance.detected_protocols = {X9BProtocol.STATUS, X9BProtocol.STATUS_V4}
            instance.protocol_evidence = {
                X9BProtocol.STATUS: "status frame",
                X9BProtocol.STATUS_V4: "complete V4 status tail",
            }
            instance.attributes = dict(attributes)
            device.process_message(b"V4 status response")

    def test_status_v4_time_refresh_keeps_then_retires_unconfirmed(self) -> None:
        """A stale snapshot must not resurrect an older time sibling (issue #307).

        A periodic query reply can be an older snapshot that predates a write
        (refresh_status parses periodic replies asynchronously), so a refresh
        reporting a different value does not confirm the write: the pending
        value is kept so a following sibling write still merges it, and is
        retired only after repeated refreshes keep disagreeing (a rejected or
        panel-overridden write).
        """
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        device._attributes["hour_set"] = 0
        device._attributes["minute_set"] = 20
        device._attributes["second_set"] = 0
        # Write hour -> 1 (records pending hour 1), simulating a user change.
        with patch.object(device, "build_send"):
            device.set_attribute("hour_set", 1)
        assert device._pending_v4_time["hour_set"].value == 1
        # A stale in-flight snapshot still reporting hour 0 must not confirm it.
        self._feed_v4_status(
            device,
            {"hour_set": 0, "minute_set": 20, "second_set": 0},
        )
        assert device._pending_v4_time["hour_set"].value == 1
        # So a sibling write still merges the kept hour 1, not the stale 0.
        with patch.object(device, "build_send") as mock_send:
            device.set_attribute("minute_set", 30)
        merged = mock_send.call_args.args[0]
        assert list(merged.body)[3:7] == [0x01, 1, 30, 0]
        # A second disagreeing refresh retires the never-confirmed hour write.
        self._feed_v4_status(
            device,
            {"hour_set": 0, "minute_set": 30, "second_set": 0},
        )
        assert "hour_set" not in device._pending_v4_time

    def test_status_v4_set_commands_pass_through(self) -> None:
        """With the V4 gate removed, set and query frames reach the transport."""
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        with patch.object(device, "send_message") as mock_send:
            device.build_send(MessageSetCooking(ProtocolVersion.V3, status_v4=True))
            mock_send.assert_called_once()
            device.build_send(MessageQuery(ProtocolVersion.V3), query=True)
            assert mock_send.call_count == 2
            assert mock_send.call_args.kwargs == {"query": True}

    @pytest.mark.parametrize(
        ("attr", "value"),
        [
            ("camera", True),
            ("hot_wind", True),
            ("screen_luminance", 5),
            ("volume", 7),
        ],
    )
    def test_status_v4_rejects_non_v4_state_attributes(
        self,
        attr: str,
        value: bool | int,
    ) -> None:
        """Attributes absent from the V4 state frame are dropped, not mis-encoded."""
        device = self._make_device(model="unlisted")
        device._protocol_flags[X9BProtocol.STATUS_V4] = True
        with patch.object(device, "build_send") as mock_send:
            device.set_attribute(attr, value)
        mock_send.assert_not_called()

    @pytest.mark.parametrize(
        ("attr", "value"),
        [
            ("camera", True),
            ("hot_wind", True),
            ("screen_luminance", 5),
            ("volume", 7),
        ],
    )
    def test_non_v4_routes_those_state_attributes(
        self,
        attr: str,
        value: bool | int,
    ) -> None:
        """Without the V4 layout the same attributes still build a state frame."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute(attr, value)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetState)

    def test_camera_ota_alone_does_not_block_standard_set(self) -> None:
        """An OTA extension response alone does not select the V4 write layout."""
        self.device._protocol_flags[X9BProtocol.CAMERA_OTA] = True
        with patch.object(self.device, "send_message") as mock_send:
            self.device.build_send(MessageSetState(ProtocolVersion.V3))
        mock_send.assert_called_once()

    def test_status_v4_detection_clears_standard_only_attributes(self) -> None:
        """Values decoded before V4 layout detection do not survive the switch."""
        self.device._attributes["probe"] = 1
        with patch("midealan.devices.x9b.MessageX9BResponse") as mock_response:
            instance = mock_response.return_value
            instance.protocol_version = ProtocolVersion.V3
            instance.response_protocol = X9BProtocol.STATUS
            instance.detected_protocols = {
                X9BProtocol.STATUS,
                X9BProtocol.STATUS_V4,
            }
            instance.protocol_evidence = {
                X9BProtocol.STATUS: "status frame",
                X9BProtocol.STATUS_V4: "complete V4 status tail",
            }
            instance.attributes = {
                "ota_status_hardware": "camera",
                "camera_version": "V1.2.3",
            }
            status = self.device.process_message(b"V4 status response")
        assert status["probe"] is None
        assert self.device.attributes["probe"] is None
        assert [type(query) for query in self.device.build_query()] == [MessageQuery]

    def test_tcp_reconnect_preserves_detected_status_layout(self) -> None:
        """Socket recovery keeps positive flags and does not repeat silent probes."""
        self.device._protocol_flags[X9BProtocol.STATUS] = True
        self.device._protocol_flags[X9BProtocol.STATUS_V4] = True
        self.device._unsupported_protocol = ["MessageQueryCameraOta"]
        self.device.close_socket()
        assert self.device.protocol_flags == {
            X9BProtocol.STATUS: True,
            X9BProtocol.STATUS_V4: True,
            X9BProtocol.CAMERA_OTA: False,
        }
        assert self.device._unsupported_protocol == []
        assert [type(query) for query in self.device.build_query()] == [MessageQuery]

    def test_query_response_validation_uses_capability_response(self) -> None:
        """Heartbeats do not validate an x9b query without a matching flag."""
        self.device._last_response_protocol = None
        assert (
            self.device._is_query_response_valid(MessageQuery(ProtocolVersion.V3))
            is False
        )
        assert (
            self.device._is_query_response_valid(
                MessageQueryCameraOta(ProtocolVersion.V3),
            )
            is False
        )
        self.device._probe_response_protocols.add(X9BProtocol.STATUS)
        assert (
            self.device._is_query_response_valid(MessageQuery(ProtocolVersion.V3))
            is True
        )
        assert (
            self.device._is_query_response_valid(
                MessageQueryCameraOta(ProtocolVersion.V3),
            )
            is False
        )
        self.device._probe_response_protocols = {X9BProtocol.CAMERA_OTA}
        assert self.device._is_query_response_valid(
            MessageQueryCameraOta(ProtocolVersion.V3),
        )
        assert self.device._is_query_response_valid(
            MessageSetState(ProtocolVersion.V3),
        )

    @pytest.mark.asyncio
    async def test_probe_wait_ignores_heartbeat_until_matching_status_response(
        self,
    ) -> None:
        """A heartbeat does not finish a probe before its status frame arrives."""
        self.device._active_probe_protocol = X9BProtocol.STATUS
        self.device._probe_response_protocols.clear()
        reader = MagicMock()
        reader.read = AsyncMock(side_effect=[b"heartbeat", b"status"])
        self.device._reader = reader

        def parse_message(message: bytes) -> MessageResult:
            if message == b"status":
                self.device._probe_response_protocols.add(X9BProtocol.STATUS)
            return MessageResult.SUCCESS

        with patch.object(self.device, "parse_message", side_effect=parse_message):
            await self.device._await_query_reply()

        assert reader.read.call_count == 2
        assert self.device._is_query_response_valid(
            MessageQuery(ProtocolVersion.V3),
        )

    @pytest.mark.asyncio
    async def test_probe_wait_deadline_is_not_extended_by_heartbeat(self) -> None:
        """Repeated unrelated frames cannot extend a checked query indefinitely."""
        self.device._active_probe_protocol = X9BProtocol.STATUS
        self.device._probe_response_protocols.clear()
        reader = MagicMock()
        reader.read = AsyncMock(return_value=b"heartbeat")
        self.device._reader = reader
        # A heartbeat parses as SUCCESS but is not the awaited STATUS reply, so
        # the loop reads again against the SAME deadline. Drive the probe's own
        # clock: deadline at t=0, first read budgets the full QUERY_TIMEOUT, then
        # 3s elapse so the second read budgets only the remainder, then past the
        # deadline so it times out. Fake wait_for to record each per-read budget
        # and pass the frame through, so only the probe's clock is exercised --
        # the event loop's own loop.time() is never touched.
        clock = iter([0.0, 0.0, 3.0, 6.0])
        recorded_timeouts: list[float] = []

        # Mirrors asyncio.wait_for's signature exactly so it can replace it; the
        # `timeout` parameter name is required for that, hence the ASYNC109 skip.
        async def fake_wait_for(
            awaitable: Awaitable[bytes],
            timeout: float,  # noqa: ASYNC109
        ) -> bytes:
            recorded_timeouts.append(timeout)
            return await awaitable

        with (
            patch.object(
                self.device,
                "parse_message",
                return_value=MessageResult.SUCCESS,
            ),
            patch("midealan.device.time.monotonic", side_effect=lambda: next(clock)),
            patch("midealan.device.asyncio.wait_for", side_effect=fake_wait_for),
            pytest.raises(TimeoutError),
        ):
            await self.device._await_query_reply()

        # Two reads happened; the second's budget is strictly smaller than the
        # first (the deadline did not reset), and then the probe gave up.
        assert reader.read.await_count == 2
        assert recorded_timeouts == [5.0, 2.0]
        assert recorded_timeouts[1] < recorded_timeouts[0]

    @pytest.mark.asyncio
    async def test_probe_wait_propagates_parse_error_without_matching_response(
        self,
    ) -> None:
        """Malformed replies retain common transport error handling."""
        self.device._active_probe_protocol = X9BProtocol.STATUS
        self.device._probe_response_protocols.clear()
        reader = MagicMock()
        reader.read = AsyncMock(return_value=b"invalid")
        self.device._reader = reader
        with (
            patch.object(
                self.device,
                "parse_message",
                return_value=MessageResult.ERROR,
            ),
            pytest.raises(ResponseException),
        ):
            await self.device._await_query_reply()

    def test_query_reply_ready_falls_back_without_active_probe(self) -> None:
        """With no active probe, the common first-success rule applies."""
        self.device._active_probe_protocol = None
        # The base rule resolves on the first fully parsed frame only.
        assert self.device._query_reply_ready(MessageResult.SUCCESS) is True
        assert self.device._query_reply_ready(MessageResult.PADDING) is False

    def test_query_reply_ready_requires_success_result(self) -> None:
        """An active probe resolves only on a SUCCESS result for its family."""
        self.device._active_probe_protocol = X9BProtocol.STATUS
        self.device._probe_response_protocols = {X9BProtocol.STATUS}
        # The matching family was recorded, so a SUCCESS batch resolves it.
        assert self.device._query_reply_ready(MessageResult.SUCCESS) is True
        # A batch that parsed the family frame but ended in ERROR must keep
        # waiting (so it raises ResponseException) rather than count as answered.
        assert self.device._query_reply_ready(MessageResult.ERROR) is False
        # SUCCESS without the family's own response recorded is not enough.
        self.device._probe_response_protocols.clear()
        assert self.device._query_reply_ready(MessageResult.SUCCESS) is False

    def test_build_send_non_probe_query_clears_active_probe(self) -> None:
        """A non-protocol query does not inherit a preceding x9b probe family."""
        self.device._active_probe_protocol = X9BProtocol.STATUS
        with patch.object(self.device, "send_message"):
            self.device.build_send(MessageQuery(ProtocolVersion.V3), query=True)
            self.device.build_send(
                MessageQueryCameraOta(ProtocolVersion.V3),
                query=True,
            )
            self.device.build_send(
                MessageQuery(ProtocolVersion.V3),
                query=True,
            )
            self.device.build_send(
                MessageSetState(ProtocolVersion.V3),
                query=True,
            )
        assert self.device._active_probe_protocol is None

    @pytest.mark.asyncio
    async def test_probe_wait_raises_if_socket_is_missing_or_closed(self) -> None:
        """Socket failure remains visible to the common reconnect loop."""
        self.device._active_probe_protocol = X9BProtocol.STATUS
        self.device._reader = None
        with pytest.raises(SocketException):
            await self.device._await_query_reply()
        reader = MagicMock()
        reader.read = AsyncMock(return_value=b"")
        self.device._reader = reader
        with pytest.raises(ConnectionResetError):
            await self.device._await_query_reply()

    def test_build_send_non_query_uses_common_transport(self) -> None:
        """Standard SET traffic still uses the inherited transport path."""
        with patch.object(self.device, "send_message"):
            self.device.build_send(MessageSetState(ProtocolVersion.V3))

    def test_set_power(self) -> None:
        """Setting power sends a state message with the power flag."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("power", value=True)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetState)
        assert message.power is True

    def test_set_work_status(self) -> None:
        """Setting work status sends a state message."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("work_status", "pause")
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetState)
        assert message.work_status == "pause"

    def test_set_door(self) -> None:
        """Setting door sends a state message."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("door", "open")
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetState)
        assert message.door == "open"

    def test_set_bool_control(self) -> None:
        """A bool control (lock) routes through a state message."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("lock", value=True)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetState)
        assert message.lock is True

    def test_set_bool_control_wrong_type(self) -> None:
        """A non-bool value for a bool control raises."""
        with pytest.raises(ValueWrongType):
            self.device.set_attribute("hot_wind", 5)

    def test_set_int_control(self) -> None:
        """An int control (volume) routes through a state message."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("volume", 7)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetState)
        assert message.volume == 7

    def test_set_int_control_wrong_type(self) -> None:
        """A non-numeric value for an int control raises."""
        with pytest.raises(ValueWrongType):
            self.device.set_attribute("screen_luminance", value=True)

    def test_set_fire_power_param(self) -> None:
        """fire_power routes through a parameter message."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("fire_power", "high_power")
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetParam)
        assert message.fire_power == "high_power"

    def test_set_temp_param(self) -> None:
        """Temperature routes through a parameter message."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("temperature", 180)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetParam)
        assert message.temperature == 180

    def test_set_param_wrong_type(self) -> None:
        """A non-numeric value for a numeric parameter raises."""
        with pytest.raises(ValueWrongType):
            self.device.set_attribute("temperature", value=True)

    def test_set_u16_param_out_of_range(self) -> None:
        """A u16 parameter above 65535 raises instead of wrapping."""
        with pytest.raises(ValueOutOfRange):
            self.device.set_attribute("temperature", 70000)

    def test_set_u16_param_negative(self) -> None:
        """A negative u16 parameter raises instead of wrapping."""
        with pytest.raises(ValueOutOfRange):
            self.device.set_attribute("temperature", -1)

    def test_set_byte_param_out_of_range(self) -> None:
        """A single-byte parameter above the settable max raises before encoding."""
        with pytest.raises(ValueOutOfRange):
            self.device.set_attribute("steam_quantity", 300)

    def test_set_int_control_out_of_range(self) -> None:
        """A single-byte state control above the settable max raises."""
        with pytest.raises(ValueOutOfRange):
            self.device.set_attribute("volume", 256)

    def test_set_byte_param_rejects_sentinel(self) -> None:
        """0xFF (the leave-unchanged sentinel) is not a settable byte param."""
        with pytest.raises(ValueOutOfRange):
            self.device.set_attribute("steam_quantity", 0xFF)

    def test_set_int_control_rejects_sentinel(self) -> None:
        """0xFF (the leave-unchanged sentinel) is not a settable byte control."""
        with pytest.raises(ValueOutOfRange):
            self.device.set_attribute("volume", 0xFF)

    def test_set_byte_param_accepts_settable_max(self) -> None:
        """0xFE (one below the sentinel) is the largest settable byte value."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("steam_quantity", 0xFE)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetParam)
        assert message.steam_quantity == 0xFE

    def test_set_int_control_fractional(self) -> None:
        """A fractional value for an int control raises instead of truncating."""
        with pytest.raises(ValueWrongType):
            self.device.set_attribute("volume", 7.5)

    def test_set_param_fractional(self) -> None:
        """A fractional numeric parameter raises instead of truncating."""
        with pytest.raises(ValueWrongType):
            self.device.set_attribute("temperature", 42.7)

    def test_set_param_integral_float(self) -> None:
        """An integral float (180.0) is accepted and coerced to int."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("temperature", 180.0)
        message = mock_send.call_args.args[0]
        assert isinstance(message, MessageSetParam)
        assert message.temperature == 180

    def test_set_unknown_attribute_noop(self) -> None:
        """An unknown attribute sends nothing."""
        with patch.object(self.device, "build_send") as mock_send:
            self.device.set_attribute("does_not_exist", 1)
        mock_send.assert_not_called()

    @staticmethod
    def _make_device(
        *,
        model: str,
        sn8: str | None = None,
        subtype: int = 1,
    ) -> MideaX9BDevice:
        """Build a device with a selectable identity."""
        return MideaX9BDevice(
            name="Profile Device",
            device_id=2,
            ip_address="192.168.1.2",
            port=12345,
            token="AA",
            key="BB",
            device_protocol=ProtocolVersion.V3,
            model=model,
            subtype=subtype,
            sn8=sn8,
            customize="",
        )
