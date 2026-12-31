"""Midea lan device."""

import asyncio
import contextlib
import logging
import time
import traceback
from collections.abc import Callable, Coroutine
from enum import IntEnum, StrEnum
from pathlib import Path
from threading import Lock
from typing import Any, ClassVar, NotRequired, TypedDict, Unpack

from typing_extensions import deprecated

from .const import DeviceType, ProtocolVersion
from .diagnostics import (
    ConnectionErrorCode,
    ConnectionErrorInfo,
    ConnectionStage,
    lan_error_code,
)
from .discover import probe_legacy_login
from .exceptions import MessageWrongFormat, MideaLanError, SocketException
from .legacy import (
    LEGACY_HEADER_LENGTH,
    LEGACY_NO_APPLIANCE_RESULT,
    LEGACY_QUERY_TIMEOUT,
    LegacyLoginRejected,
    LegacySession,
    build_data,
    build_login,
    fetch_frames,
    frame_length,
    frame_payload,
    frame_result,
    is_data_reply,
    parse_login_reply,
)
from .message import (
    TOSHIBA_FRAME_MAGIC,
    MessageApplianceResponse,
    MessageQueryAppliance,
    MessageQuestCustom,
    MessageRequest,
    MessageType,
    ToshibaFrame,
    ToshibaMessageRequest,
    decode_toshiba_frame,
)
from .packet_builder import PacketBuilder
from .security import (
    HEADER_8370_1ST_BYTE,
    HEADER_8370_2ND_BYTE,
    HEADER_8370_4TH_BYTE,
    MSGTYPE_ENCRYPTED_REQUEST,
    MSGTYPE_HANDSHAKE_REQUEST,
    MSGTYPE_HANDSHAKE_RESPONSE,
    MSGTYPE_PLAINTEXT,
    LocalSecurity,
)
from .tls import (
    FRAME_MAGIC,
    HEADER_LENGTH,
    MSG_TYPE_DATA_TRANSMIT,
    MSG_TYPE_DATA_TRANSMIT_RESPONSE,
    MSG_TYPE_HEARTBEAT,
    MSG_TYPE_HEARTBEAT_RESPONSE,
    SIGNATURE_LENGTH,
    CertBundle,
    MSDatagram,
    TLSSession,
)

# V3 (8370) handshake reply: a fixed 72-byte frame whose bytes [8:72] are the
# 64-byte key material fed to tcp_key(). StreamReader.read() may return it in
# pieces, so authenticate() reads exactly this many bytes (see readexactly).
AUTH_RESPONSE_LENGTH = 72
AUTH_KEY_OFFSET = 8
AUTH_ERROR_RESPONSE_LENGTH = 13
AUTH_HEADER_LENGTH = 6
# Upper bound for a single stream read of the classic (non-TLS) frame batch; a
# device answers a query with at most a few hundred bytes, far under this.
STREAM_READ_LIMIT = 512
MIN_MSG_LENGTH = 56
MESSAGE_TYPE_INDEX = 9  # offset of the message-type byte in the 10-byte header
MIN_V2_FACTUAL_MSG_LENGTH = 6
# The MSDatagram length lives in header bytes [4:6] (little-endian); a complete
# TLS frame is at least the 40-byte header plus its 16-byte trailing signature.
TLS_LENGTH_OFFSET = 4
TLS_MIN_FRAME_LENGTH = HEADER_LENGTH + SIGNATURE_LENGTH
# A device answers a data-transmit query (0x0020) with the high-bit reply type
# 0x8020 (MSG_TYPE_DATA_TRANSMIT_RESPONSE); both carry an appliance payload we
# must dispatch, so the TLS body filter accepts either.
TLS_DATA_TRANSMIT_TYPES = frozenset(
    {MSG_TYPE_DATA_TRANSMIT, MSG_TYPE_DATA_TRANSMIT_RESPONSE},
)
# A TLS handshake reply can exceed the classic 512-byte recv window because it
# carries the module certificate chain.
TLS_RECV_BUFFER = 4096
RESPONSE_TIMEOUT = 12  # main loop socket recv timeout, 12 * 10s = 120s
# A V1 (SK-101) session gets a status query at least this often, well before
# the RESPONSE_TIMEOUT read limit closes the connection.
LEGACY_KEEPALIVE_INTERVAL = 60
SOCKET_TIMEOUT = 10  # socket connection default timeout
# fix https://github.com/wuwentao/midea_ac_lan/issues/658#issuecomment-4555804288
QUERY_TIMEOUT = (
    5  # default is 1s, 0xAC have more queries, set to 2s, latest: increase to 5s
)
PERIODIC_QUERY_DELAY = 0.1
# A single timeout during the checked protocol probe blacklists the command for
# the whole connection, even when the device was merely slow or not yet ready
# rather than genuinely unsupported. Give every probe reply one more chance
# before recording it in _unsupported_protocol.
QUERY_PROBE_RETRIES = 2
# A failed TCP dial can mean a seasonal appliance is unplugged (#1355).
# Keep reachable devices with failed protocol probes (#658) and cloud
# probes on the shorter retry schedule.
INITIAL_RECONNECT_SLEEP = 5
MAX_OFFLINE_SLEEP = 600
MAX_RECONNECT_SLEEP = 60
# Cloud-only run mode pays a much larger and more variable round-trip than a LAN
# frame: every query/control is an HTTPS POST to the Midea cloud (the library
# cloud client bounds each POST with its own retrying ClientTimeout), and the
# first call additionally pays a one-off lazy cloud-login round-trip. Bounding
# the reply wait by QUERY_TIMEOUT (tuned for a fast LAN reply) would cancel the
# reply future while that POST is still in flight and mis-record the protocol as
# unsupported, so cloud-only mode widens the per-query reply budget to cover a
# cold login plus a transparent send over a slow network.
CLOUD_QUERY_TIMEOUT = 40
# Cloud-only run mode has no socket heartbeat to prove liveness, so availability
# is derived from how recently a cloud reply arrived. A device is marked
# unavailable only after this many refresh intervals pass with no reply, which
# tolerates one or two dropped cloud round-trips before flapping. Expressed as a
# multiple of the user-configured refresh interval (not a fixed number of
# seconds) so it scales with the chosen poll cadence.
CLOUD_STALE_REFRESH_LIMIT = 3

_LOGGER = logging.getLogger(__name__)

type _V1TransportSnapshot = tuple[
    asyncio.StreamWriter | None,
    asyncio.AbstractEventLoop | None,
    LegacySession | None,
]


class SendTracker:
    """Track a deferred stream write or cloud request through completion."""

    def __init__(self, complete: Callable[[bool], None]) -> None:
        """Start unbound until a deferred LAN send captures its writer."""
        self.writer: asyncio.StreamWriter | None = None
        self._complete: Callable[[bool], None] | None = complete

    def __call__(self) -> None:
        """Confirm transmission before processing a synchronous cloud reply."""
        self._finish(True)

    def cloud_finished(self, _future: object) -> None:
        """Release failed or cancelled requests, including pre-start cancellation."""
        self._finish(False)

    def _finish(self, success: bool) -> None:
        complete, self._complete = self._complete, None
        if complete is not None:
            complete(success)


def _bind_writer(
    callback: Callable[[], None] | None,
    writer: asyncio.StreamWriter,
) -> None:
    """Bind the writer captured by the transport for this send."""
    if isinstance(callback, SendTracker):
        callback.writer = writer


def _running_loop() -> asyncio.AbstractEventLoop | None:
    """Return the loop running in this thread, or None when off-loop.

    ``set_attribute`` stays synchronous and may be invoked from a Home Assistant
    executor thread; this lets ``send_message_v2`` tell whether it must marshal
    the write onto the device's loop instead of writing from the wrong thread.
    """
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return None


def _is_appliance_message(frame: bytes) -> bool:
    return len(frame) > MESSAGE_TYPE_INDEX and frame[MESSAGE_TYPE_INDEX] in MessageType


async def _read_legacy_frame(reader: asyncio.StreamReader) -> bytes:
    header = await asyncio.wait_for(
        reader.readexactly(LEGACY_HEADER_LENGTH),
        timeout=SOCKET_TIMEOUT,
    )
    body = await asyncio.wait_for(
        reader.readexactly(frame_length(header) - LEGACY_HEADER_LENGTH),
        timeout=SOCKET_TIMEOUT,
    )
    return header + body


class AuthException(Exception):
    """Authentication exception."""


class ResponseException(Exception):
    """Response exception."""


class NoSupportedProtocol(Exception):
    """Query device failed exception."""


class QueryTimeout(NoSupportedProtocol):
    """No status query received a reply during a checked pass."""


class DeviceAttributes(StrEnum):
    """Device attributes."""


class _NoApplianceReplyError(TimeoutError):
    """The Wi-Fi module reports that the appliance did not answer."""


class MessageResult(IntEnum):
    """Parse message result."""

    PADDING = 0
    SUCCESS = 1
    MODULE_REPLY = 2
    UNKNOWN = 96
    UNEXPECTED = 97
    TIMEOUT = 98
    ERROR = 99


class MideaDeviceInitKwargs(TypedDict):
    """Connection/identity kwargs forwarded by device subclasses to MideaDevice.

    Every device subclass's ``__init__`` accepts these via ``**kwargs`` and
    forwards them unchanged to ``MideaDevice.__init__``. Keeping them in one
    place means adding a field here (e.g. ``mac``, ``serial_number``) is
    enough for every subclass to accept and forward it, with no per-subclass
    signature changes required.
    """

    name: str
    device_id: int
    ip_address: str
    port: int
    token: str
    key: str
    device_protocol: ProtocolVersion
    model: str
    subtype: int
    mac: NotRequired[str | None]
    serial_number: NotRequired[str | None]
    sn8: NotRequired[str | None]
    manufacturer_code: NotRequired[str | None]
    cloud_name: NotRequired[str | None]
    protocol_code: NotRequired[int | str | None]


class MideaDevice:
    """Midea device."""

    TOSHIBA_MANUFACTURER_CODE = "0008"
    # Identity selects the protocol; each family opts in its body decoder.
    TOSHIBA_SUPPORTED: ClassVar[bool] = False
    TOSHIBA_RESPONSE_FRAME_TYPES: ClassVar[frozenset[int]] = frozenset(
        (MessageType.query,),
    )

    def __init__(
        self,
        *,
        device_type: DeviceType,
        attributes: dict,
        **kwargs: Unpack[MideaDeviceInitKwargs],
    ) -> None:
        """Midea device initialization."""
        self._attributes = attributes or {}
        # asyncio stream endpoints replace the blocking socket: the device runs
        # as a single task on Home Assistant's event loop instead of its own OS
        # thread, so a per-connection reader/writer pair is all the transport
        # state the service loop needs.
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._last_dial_succeeded = False
        # Synchronous setters may inspect the connection from an executor while
        # the event loop connects or closes it. Protect endpoint/loop snapshots
        # and synchronous session publication/reset; never hold this lock while
        # writing or awaiting network I/O.
        self._stream_state_lock = Lock()
        self._ip_address = kwargs["ip_address"]
        self._port = kwargs["port"]
        self._security = LocalSecurity()
        self._token = bytes.fromhex(kwargs["token"])
        self._key = bytes.fromhex(kwargs["key"])
        self._buffer = b""
        self._device_name = kwargs["name"]
        self._device_id = kwargs["device_id"]
        self._device_type = device_type
        self._device_protocol_version = kwargs["device_protocol"]
        self._model = kwargs["model"]
        self._subtype = kwargs["subtype"]
        # The discovery protocol code selects the vendor Lua revision for
        # families whose SET layout is not identical to their status layout.
        protocol_code = kwargs.get("protocol_code")
        try:
            self._protocol_code = (
                int(protocol_code) if protocol_code is not None else None
            )
        except ValueError:
            self._protocol_code = None
        self._message_protocol_version: int = 0
        self._updates: list[Callable[[dict[str, Any]], None]] = []
        self._unsupported_protocol: list[str] = []
        self._is_run: bool = False
        self._available = False
        self._last_connection_error: ConnectionErrorInfo | None = None
        self._connect_attempt = 0
        self._appliance_query = True
        self._probe_answered = False
        self._refresh_interval = 30
        self._heartbeat_interval = SOCKET_TIMEOUT
        self._default_refresh_interval = 30
        self._previous_refresh = 0.0
        self._previous_heartbeat = 0.0
        self.name = self._device_name
        # The supervisor coroutine (connect loop + serve loop) started by
        # open() and cancelled by close(); the event loop it runs on, captured
        # at open() so a write arriving from an executor thread can be marshalled
        # back onto it; an optional refresh scheduled from inside message
        # handling (see queue_refresh); and a lock that serializes a periodic
        # refresh against one queued mid-connection so their query sends cannot
        # interleave on the same connection.
        self._task: asyncio.Task[None] | None = None
        # _loop proves the supervisor exists (queue_refresh gates on it);
        # _stream_loop is the loop that owns the live reader/writer and routes
        # off-loop writes. They coincide under open(), but a direct connect()
        # (no supervisor) sets only _stream_loop, so keep them separate.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stream_loop: asyncio.AbstractEventLoop | None = None
        self._refresh_task: asyncio.Task[None] | None = None
        self._refresh_lock = asyncio.Lock()
        # Serialize open()/close() so a reopen cannot slip in while a close is
        # still tearing down (which would leave _is_run True with no task).
        self._lifecycle_lock = asyncio.Lock()
        self.set_mac(kwargs.get("mac"))
        # Discovery may report a fixed-width serial padded with NUL bytes or an
        # empty ``apc_sn`` attribute; normalize these to None (mirrors set_mac).
        sn = kwargs.get("serial_number")
        self._serial_number = (sn.strip("\x00").strip() or None) if sn else None
        # sn8 and manufacturer_code come from the cloud at setup time; the cloud
        # defaults them to "00000000"/"0000" when absent. Normalize those
        # placeholders (and blanks) to None so the debug log and consumers can
        # distinguish "unknown" from a real value.
        sn8 = kwargs.get("sn8")
        self._sn8 = (
            (sn8.strip("\x00").strip() or None)
            if sn8 and sn8.strip("\x00").strip() != "00000000"
            else None
        )
        manufacturer_code = kwargs.get("manufacturer_code")
        self._manufacturer_code = (
            (manufacturer_code.strip("\x00").strip() or None)
            if manufacturer_code and manufacturer_code.strip("\x00").strip() != "0000"
            else None
        )
        # cloud_name records which Midea cloud account/service the user used to
        # add the device at setup time (it is not part of the device payload).
        cloud_name = kwargs.get("cloud_name")
        self._cloud_name = (cloud_name.strip() or None) if cloud_name else None
        self._toshiba_protocol = (
            self.manufacturer_code == self.TOSHIBA_MANUFACTURER_CODE
        )
        self._last_response_toshiba: bool | None = False
        self._selected_toshiba_wire_type: DeviceType | int | None = None
        # udp_version>=4 "TLS" transport: ``device_selector`` provisions the
        # certificate bundle after construction via ``apply_cert_bundle``
        # (device subclasses forward ``MideaDeviceInitKwargs`` and do not take
        # ``cert_bundle`` themselves). A provisioned bundle selects the 0x75
        # cert/ECDH handshake instead of the 8370 token handshake, and all
        # control frames become AES-128-CCM MSWifiDatagrams keyed by the
        # negotiated session key.
        self._cert_bundle: CertBundle | None = None
        self._tls_enabled = False
        self._tls_codec: MSDatagram | None = None
        self._legacy_session: LegacySession | None = None
        self._legacy_login_pending = False
        # Optional cloud control fallback: when the LAN socket is unavailable
        # (e.g. a udp_version>=4 "TLS" device whose data channel never answers),
        # ``device_selector`` can inject a coroutine factory via
        # ``set_cloud_send_factory``.  Calling the factory with a serialized
        # appliance frame returns a coroutine that posts the frame to the Midea
        # cloud transparent proxy and resolves to the decoded reply (or None).
        # ``build_send`` schedules that coroutine on the device event loop as a
        # fire-and-forget task. On the device loop (the refresh path) it awaits
        # the reply via ``_cloud_reply_future``; an off-loop caller with no
        # socket (``set_attribute`` from a Home Assistant executor thread)
        # marshals the send onto the captured loop only when the device runs in
        # cloud-only mode (``set_cloud_only``), and is otherwise rejected.
        self._cloud_send_factory: (
            Callable[[bytes], Coroutine[Any, Any, bytes | None]] | None
        ) = None
        # Set by build_send (on-loop cloud path) so _await_query_reply can wait
        # for the fire-and-forget task's outcome. The task resolves it with the
        # decoded reply frame, or with None when the cloud held no synchronous
        # answer or the send failed -- so _await_query_reply never mistakes an
        # unanswered or errored send for a received probe reply.
        self._cloud_reply_future: asyncio.Future[bytes | None] | None = None
        # Bumped by close_socket on every connection reset. build_send captures
        # it when it schedules a cloud task; the task drops its reply if the
        # value has moved on. The unchecked periodic refresh never awaits or
        # cancels its cloud future, so this is the only guard that stops a reply
        # scheduled before a reset from dispatching afterwards (which would clear
        # _appliance_query and make the next reconnect skip protocol detection).
        self._cloud_send_generation = 0
        # Cloud-only run mode: when True, _supervise drives the device entirely
        # over the cloud factory with no LAN socket (set by set_cloud_only, used
        # for udp_version>=4 "TLS" devices whose LAN data channel never answers).
        self._cloud_only = False
        # Monotonic timestamp of the most recent dispatched cloud reply. Cloud
        # mode has no socket heartbeat, so availability is derived from this (see
        # _update_cloud_availability); 0.0 means no reply has arrived yet.
        self._last_cloud_reply = 0.0
        # Per-query reply-wait budget. LAN replies are fast (QUERY_TIMEOUT);
        # set_cloud_only widens this to CLOUD_QUERY_TIMEOUT for cloud round-trips.
        self._query_timeout = QUERY_TIMEOUT

    def set_cloud_send_factory(
        self,
        factory: Callable[[bytes], Coroutine[Any, Any, bytes | None]] | None,
    ) -> None:
        """Install the cloud transparent-control coroutine factory.

        ``device_selector`` calls this right after construction (next to
        ``apply_cert_bundle``).  The factory takes one serialized appliance
        frame and returns a coroutine that posts the frame to the Midea cloud
        transparent proxy, resolving to the decoded reply frame (or None when
        the cloud held no synchronous answer).

        ``build_send`` uses it only as a fallback when the LAN socket is
        unavailable, so a LAN-reachable device is completely unaffected.
        """
        self._cloud_send_factory = factory

    def set_cloud_only(self, enabled: bool = True) -> None:
        """Run the device entirely over the cloud factory, with no LAN socket.

        ``device_selector`` calls this (next to ``set_cloud_send_factory``) for a
        device whose LAN data channel never answers -- the udp_version>=4 "TLS"
        appliances that complete the handshake but reply to no control frame.
        When enabled, ``_supervise`` never opens a socket: it probes the protocol
        once and then refreshes periodically through the cloud factory, and an
        off-loop ``set_attribute`` marshals its send onto the device loop instead
        of failing.

        This is an explicit opt-in: a device that merely has a cloud fallback
        factory installed (for LAN-first routing) is *not* forced cloud-only.
        """
        self._cloud_only = enabled
        # A cloud round-trip (and the first lazy login) outlasts a LAN reply, so
        # widen the per-query reply budget in cloud-only mode and restore the LAN
        # value when it is turned back off.
        self._query_timeout = CLOUD_QUERY_TIMEOUT if enabled else QUERY_TIMEOUT

    def apply_cert_bundle(self, cert_bundle: CertBundle | None) -> None:
        """Provision the udp_version>=4 "TLS" certificate bundle.

        ``device_selector`` calls this right after construction. Keeping it off
        the constructor lets device subclasses forward ``MideaDeviceInitKwargs``
        (a ``dict[str, str | None]``) without the bundle widening every caller's
        kwargs type. A non-None bundle selects the TLS transport: the device
        runs the 0x75 cert/ECDH handshake instead of the 8370 token handshake
        and control frames become AES-128-CCM MSWifiDatagrams.
        """
        self._cert_bundle = cert_bundle
        self._tls_enabled = cert_bundle is not None

    _fahrenheit_default: ClassVar[bool] = False

    @classmethod
    def get_dict_key_by_value(
        cls: type["MideaDevice"],
        dict_name: str,
        value: str,
    ) -> Any:  # noqa: ANN401
        """Get key by value from a specified class dictionary."""
        if hasattr(cls, dict_name) and isinstance(getattr(cls, dict_name), dict):
            target_dict: dict[Any, str] = getattr(cls, dict_name)
            for key, val in target_dict.items():
                if val == value:
                    return key
            return None  # if not found, return None
        raise ValueError(
            f"Class '{cls.__name__}' does not have a dict named '{dict_name}'.",
        )

    def celsius_to_fahrenheit(
        self,
        celsius: float,
        is_fahrenheit: bool | None = None,
    ) -> float:
        """Convert Celsius to Fahrenheit."""
        should_convert = (
            is_fahrenheit
            if is_fahrenheit is not None
            else getattr(self, "_fahrenheit", self._fahrenheit_default)
        )
        if should_convert:
            return celsius * 9.0 / 5.0 + 32
        return celsius  # Return Celsius if not converting

    def fahrenheit_to_celsius(
        self,
        fahrenheit: float,
        is_fahrenheit: bool | None = None,
    ) -> float:
        """Convert Fahrenheit to Celsius."""
        should_convert = (
            is_fahrenheit
            if is_fahrenheit is not None
            else getattr(self, "_fahrenheit", self._fahrenheit_default)
        )
        if should_convert:
            return (fahrenheit - 32.0) * 5.0 / 9.0
        return fahrenheit  # Return Fahrenheit if not converting

    @property
    def available(self) -> bool:
        """Device available."""
        return self._available

    @property
    def cloud_only(self) -> bool:
        """Whether the device runs entirely over the cloud (no LAN socket).

        Set via ``set_cloud_only`` for udp_version>=4 "TLS" appliances whose LAN
        data channel never answers. Exposed so an integration and its debug log
        can tell a cloud-driven device apart from a LAN one, since the two run on
        very different latency and failure models.
        """
        return self._cloud_only

    @property
    def device_id(self) -> int:
        """Device ID."""
        return self._device_id

    @property
    def device_type(self) -> DeviceType:
        """Device type."""
        return self._device_type

    @property
    def model(self) -> str:
        """Device model."""
        return self._model

    @property
    def subtype(self) -> int:
        """Device subtype."""
        return self._subtype

    @property
    def protocol_code(self) -> int | None:
        """Discovery protocol code identifying the vendor Lua revision."""
        return self._protocol_code

    @property
    def mac(self) -> str | None:
        """Device MAC address."""
        return self._mac

    @property
    def serial_number(self) -> str | None:
        """Device serial number."""
        return self._serial_number

    @property
    def sn8(self) -> str | None:
        """Device SN8 (8-char model identifier from the cloud)."""
        return self._sn8

    @property
    def manufacturer_code(self) -> str | None:
        """Device manufacturer (enterprise) code from the cloud."""
        return self._manufacturer_code

    @property
    def cloud_name(self) -> str | None:
        """Cloud account/service the device was added with."""
        return self._cloud_name

    @staticmethod
    def fetch_v2_message(msg: bytes) -> tuple[list, bytes]:
        """Fetch V2 message."""
        result = []
        while len(msg) > 0:
            factual_msg_len = len(msg)
            if factual_msg_len < MIN_V2_FACTUAL_MSG_LENGTH:
                break
            alleged_msg_len = msg[4] + (msg[5] << 8)
            # The length field itself lives at bytes [4:6], so a declared length
            # below the minimum frame size is corrupt. Reject it instead of
            # slicing: a declared length of 0 would append an empty frame and
            # leave `msg` unchanged, spinning this loop forever on the shared
            # event loop. Raising mirrors the TLS path ("TLS frame length below
            # minimum") and lets the serve/connect loop close_socket + reconnect.
            if alleged_msg_len < MIN_V2_FACTUAL_MSG_LENGTH:
                raise MessageWrongFormat("V2 frame length below minimum")
            if factual_msg_len >= alleged_msg_len:
                result.append(msg[:alleged_msg_len])
                msg = msg[alleged_msg_len:]
            else:
                break
        return result, msg

    def _require_current_stream(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        """Reject setup work after another connection replaced its stream."""
        with self._stream_state_lock:
            if self._reader is not reader or self._writer is not writer:
                raise SocketException("connection changed during setup")

    @property
    def last_connection_error(self) -> ConnectionErrorInfo | None:
        """Return the result of the latest started LAN attempt once complete."""
        return self._last_connection_error

    async def connect(self, check_protocol: bool = False) -> bool:
        """Connect to device."""
        stage = ConnectionStage.TCP_CONNECT
        failure = None
        connected = False
        stream_writer: asyncio.StreamWriter | None = None
        try:
            # The probe and control stream must target the same endpoint.
            with self._stream_state_lock:
                endpoint = self._ip_address, self._port
                self._connect_attempt += 1
                attempt = self._connect_attempt
            _LOGGER.debug("[%s] Connecting to %s:%s", self._device_id, *endpoint)
            legacy_login = await self._needs_legacy_login(endpoint)
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(*endpoint),
                timeout=SOCKET_TIMEOUT,
            )
            stream_writer = writer
            self._install_stream(endpoint, reader, writer, legacy_login=legacy_login)
            _LOGGER.debug("[%s] Connected", self._device_id)
            if self._tls_enabled:
                stage = ConnectionStage.TLS_HANDSHAKE
                await self.authenticate_tls()
            elif self._device_protocol_version == ProtocolVersion.V3:
                # Classic V3 authenticates the 8370 transport with token and key.
                stage = ConnectionStage.TOKEN_AUTH
                await self.authenticate()
            elif legacy_login:
                stage = ConnectionStage.LEGACY_LOGIN
                await self.authenticate_legacy()
            # A superseded login must never probe the replacement stream.
            self._require_current_stream(reader, writer)
            if check_protocol:
                stage = ConnectionStage.STATUS_QUERY
                await self.refresh_status(check_protocol=check_protocol)
            # Authentication and protocol probing may overlap an off-thread
            # close. Report success only if this exact stream is still the
            # active connection at the success linearization point.
            self._require_current_stream(reader, writer)
            connected = True
        except Exception as exc:  # noqa: BLE001 - keep the boolean API
            if isinstance(exc, QueryTimeout):
                code = ConnectionErrorCode.LAN_QUERY_TIMEOUT
            elif isinstance(exc, NoSupportedProtocol):
                code = ConnectionErrorCode.LAN_PROTOCOL_UNSUPPORTED
            else:
                code = lan_error_code(stage, exc)
            failure = ConnectionErrorInfo(stage, code)
            self._log_setup_failure(failure, exc)
        finally:
            self._last_dial_succeeded = stream_writer is not None
            # Failed logins stay pending until detachment, never briefly plain.
            if not connected:
                self._close_failed_connection(stream_writer)
        # A late failed attempt must not overwrite a newer connection's result.
        with self._stream_state_lock:
            if self._connect_attempt == attempt:
                self._last_connection_error = failure
            # The live stream may belong to an older dial that completed last.
            current = self._writer is (stream_writer if connected else None)
        if check_protocol and current:
            self.set_available(connected)
        return connected

    def _log_setup_failure(self, failure: ConnectionErrorInfo, exc: Exception) -> None:
        """Keep stack locations without exception text, local values or frames."""
        context = (str(self._device_id)[-4:], failure.stage, failure.code)
        message = "[***%s] LAN setup failed stage=%s error=%s"
        if isinstance(exc, (AuthException, NoSupportedProtocol)):
            _LOGGER.warning(message, *context)
        elif isinstance(exc, (OSError, SocketException)):
            _LOGGER.debug(message, *context)
        else:
            locations = " <- ".join(
                f"{Path(frame.filename).name}:{frame.lineno} {frame.name}"
                for frame in traceback.extract_tb(exc.__traceback__)
            )
            _LOGGER.error(
                "[***%s] LAN setup failed stage=%s error=%s exception=%s stack=%s",
                *context,
                type(exc).__name__,
                locations,
            )

    def _install_stream(
        self,
        endpoint: tuple[str, int],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        *,
        legacy_login: bool,
    ) -> None:
        """Publish the stream only if the endpoint survived the dial."""
        # Direct connect() also needs the owning loop for off-thread writes.
        stream_loop = asyncio.get_running_loop()
        with self._stream_state_lock:
            if endpoint != (self._ip_address, self._port):
                raise SocketException("endpoint changed during connect")
            self._reader = reader
            self._writer = writer
            self._stream_loop = stream_loop
            if (
                self._device_protocol_version == ProtocolVersion.V1
                and not self._tls_enabled
            ):
                self._legacy_session = None
                self._query_timeout = (
                    CLOUD_QUERY_TIMEOUT if self._cloud_only else QUERY_TIMEOUT
                )
                # Block sends until a requested V1 login selects its framing.
                self._legacy_login_pending = legacy_login

    def _close_failed_connection(self, writer: asyncio.StreamWriter | None) -> None:
        """Release only the failed attempt's stream after a reconnect."""
        if writer is None:
            with self._stream_state_lock:
                no_active_stream = self._writer is None
            if no_active_stream:
                self.close_socket()
        elif not self._close_socket(expected_writer=writer):
            with contextlib.suppress(OSError):
                writer.close()

    async def authenticate(self) -> None:
        """Authenticate to device. V3 only."""
        # A handshake always starts at counter zero. Without this reset, a
        # reconnect reused the previous session's request counter in the 0x0
        # frame and some modules rejected otherwise valid token/key material.
        with self._stream_state_lock:
            self._security.reset_8370_session()
            request = self._security.encode_8370(
                self._token,
                MSGTYPE_HANDSHAKE_REQUEST,
            )
            writer = self._writer
            reader = self._reader
        if writer is None or reader is None:
            _LOGGER.debug(
                "[%s] authenticate failure, device socket is none",
                self._device_id,
            )
            # raise exception to connect loop
            raise SocketException
        _LOGGER.debug("[%s] Authentication handshaking", self._device_id)
        writer.write(request)
        response = b""
        try:
            response = await asyncio.wait_for(
                self._recv_8370_auth_frame(reader),
                timeout=SOCKET_TIMEOUT,
            )
            # Socket teardown may run from an executor thread. Keep the final
            # stream check and key publication atomic with close_socket() so a
            # detached handshake cannot reinstall session state after reset.
            with self._stream_state_lock:
                if self._writer is not writer or self._reader is not reader:
                    raise SocketException(
                        "8370 auth response belongs to a stale stream",
                    )
                self._security.tcp_key(
                    response[AUTH_KEY_OFFSET:],
                    self._key,
                )
        except (asyncio.IncompleteReadError, MideaLanError) as exc:
            # Authentication frames can contain session material.
            raise AuthException from exc
        _LOGGER.debug("[%s] Authentication success", self._device_id)

    async def _needs_legacy_login(self, endpoint: tuple[str, int]) -> bool:
        """Probe XML-discovered V1 only, before opening the control stream."""
        if (
            self._device_protocol_version != ProtocolVersion.V1
            or self._tls_enabled
            or not self._serial_number
        ):
            return False
        # A partial probe or a late reply must never reach the control parser.
        needs_login = await asyncio.to_thread(probe_legacy_login, *endpoint)
        if endpoint != (self._ip_address, self._port):
            raise SocketException("V1 endpoint changed during discovery")
        return needs_login

    async def authenticate_legacy(self) -> None:
        """Log in to a V1 legacy module. See midealan.legacy.

        Only a verified login reply enables signed framing. Missing serials
        and complete login rejections keep plain V1.
        """
        with self._stream_state_lock:
            writer, reader = self._writer, self._reader
            if writer is None or reader is None:
                raise SocketException
            self._legacy_session = None
            self._query_timeout = (
                CLOUD_QUERY_TIMEOUT if self._cloud_only else QUERY_TIMEOUT
            )
            self._legacy_login_pending = True
        serial = self._serial_number
        if not serial:
            _LOGGER.debug("Using plain V1 framing (missing serial)")
            with self._stream_state_lock:
                if self._writer is not writer or self._reader is not reader:
                    raise SocketException("V1 login belongs to a stale stream")
                self._legacy_login_pending = False
            return
        _LOGGER.debug("V1 legacy reply detected, starting serial login")
        login = build_login(serial)
        with self._stream_state_lock:
            if self._writer is not writer or self._reader is not reader:
                raise SocketException("V1 login belongs to a stale stream")
            writer.write(login)
        session = await self._read_legacy_session(reader, login)
        if session is None:
            with self._stream_state_lock:
                if self._writer is writer:
                    self._legacy_login_pending = False
            return
        with self._stream_state_lock:
            if self._writer is not writer:
                raise SocketException("V1 login belongs to a stale stream")
            self._legacy_session = session
            self._legacy_login_pending = False
            self._query_timeout = LEGACY_QUERY_TIMEOUT
        _LOGGER.debug("V1 legacy login succeeded, using signed V1 framing")

    async def _read_legacy_session(
        self,
        reader: asyncio.StreamReader,
        login: bytes,
    ) -> LegacySession | None:
        try:
            reply = await _read_legacy_frame(reader)
            try:
                return parse_login_reply(reply, login)
            except LegacyLoginRejected:
                # Only a complete rejection leaves the stream safe to reuse.
                _LOGGER.debug(
                    "V1 legacy login rejected (result %s), using plain V1 framing",
                    frame_result(reply),
                )
                return None
        except (
            TimeoutError,
            asyncio.IncompleteReadError,
            ValueError,
            MideaLanError,
        ) as exc:
            # A partial reply can still be buffered. Do not retry on this stream.
            _LOGGER.debug(
                "V1 legacy login failed (%s), closing stream",
                type(exc).__name__,
            )
            raise AuthException("V1 login failed") from exc

    async def _recv_8370_auth_frame(
        self,
        reader: asyncio.StreamReader | None = None,
    ) -> bytes:
        """Read and validate one handshake response without consuming a next frame."""
        reader = reader or self._reader
        if reader is None:
            raise SocketException
        header = await reader.readexactly(AUTH_HEADER_LENGTH)
        if header[:2] != bytes((HEADER_8370_1ST_BYTE, HEADER_8370_2ND_BYTE)):
            raise MessageWrongFormat("not an 8370 auth response")
        if header[4] != HEADER_8370_4TH_BYTE or header[5] >> 4 != 0:
            raise MessageWrongFormat("invalid 8370 auth header")
        msgtype = header[5] & 0xF
        frame_length = int.from_bytes(header[2:4], "big") + 8
        expected_length = {
            MSGTYPE_HANDSHAKE_RESPONSE: AUTH_RESPONSE_LENGTH,
            MSGTYPE_PLAINTEXT: AUTH_ERROR_RESPONSE_LENGTH,
        }.get(msgtype)
        if expected_length is None:
            raise MessageWrongFormat(
                f"unexpected 8370 auth msgtype 0x{msgtype:x}",
            )
        if frame_length != expected_length:
            raise MessageWrongFormat("unexpected 8370 auth response length")
        frame = header + await reader.readexactly(frame_length - len(header))
        if msgtype == MSGTYPE_PLAINTEXT and frame[AUTH_KEY_OFFSET:] != b"ERROR":
            raise MessageWrongFormat("unexpected plaintext 8370 auth response")
        return frame

    async def authenticate_tls(self) -> None:
        """Run the udp_version>=4 cert/ECDH handshake and derive the session key.

        Unlike :meth:`authenticate`, this uses no device token/key: the session
        key is negotiated live from the provisioned app certificate and the
        device's module certificate (see :class:`midealan.tls.TLSSession`).
        """
        with self._stream_state_lock:
            writer = self._writer
        cert_bundle = self._cert_bundle
        if writer is None or cert_bundle is None:
            _LOGGER.debug(
                "[%s] authenticate_tls failure, socket or cert bundle is none",
                self._device_id,
            )
            raise SocketException
        session = TLSSession(cert_bundle, self._device_id)
        _LOGGER.debug("[%s] TLS handshake: sending cert request", self._device_id)
        try:
            # The stream writer buffers the whole handshake frame; a drain()
            # after each write flushes the (large) cert request so the peer is
            # not left waiting on a partially sent frame.
            writer.write(session.build_cert_request())
            await writer.drain()
            reply = await self._recv_tls_frame()
            _LOGGER.debug(
                "[%s] TLS handshake: cert response %d bytes",
                self._device_id,
                len(reply),
            )
            session.process_cert_response(reply)
            writer.write(session.build_finish())
            await writer.drain()
            finish_reply = await self._recv_tls_frame()
            _LOGGER.debug(
                "[%s] TLS handshake: finish response %d bytes",
                self._device_id,
                len(finish_reply),
            )
            session.process_finish(finish_reply)
        except MideaLanError as e:
            _LOGGER.warning(
                "[%s] TLS handshake failed: %s",
                self._device_id,
                type(e).__name__,
            )
            raise AuthException from e
        codec = MSDatagram(
            self._device_id,
            ap_private_key=cert_bundle.ap_private_key,
            session_key=session.session_key,
        )
        # A synchronous close may run from another thread while authentication
        # awaits network I/O. Publish the negotiated codec only if its stream is
        # still current; otherwise it could be reused briefly by a reconnect.
        with self._stream_state_lock:
            if self._writer is not writer:
                _LOGGER.debug(
                    "[%s] TLS handshake completed for a stale connection",
                    self._device_id,
                )
                raise SocketException
            self._tls_codec = codec
        _LOGGER.debug("[%s] TLS handshake success", self._device_id)

    async def _recv_tls_frame(self) -> bytes:
        """Read one complete MSWifiDatagram frame from the socket.

        A single read may return a partial frame (the cert chain is large) or
        several frames at once; read until the declared length arrives and keep
        any trailing bytes in the buffer for the next read.
        """
        if not self._reader:
            raise SocketException
        while True:
            if len(self._buffer) >= TLS_MIN_FRAME_LENGTH:
                if self._buffer[0:2] != FRAME_MAGIC:
                    raise MessageWrongFormat("not a 5a5a datagram")
                length = int.from_bytes(
                    self._buffer[TLS_LENGTH_OFFSET : TLS_LENGTH_OFFSET + 2],
                    "little",
                )
                if length < TLS_MIN_FRAME_LENGTH:
                    # A declared length below the header+signature floor is
                    # corrupt framing, not a short read; waiting for more bytes
                    # would spin forever, so reject the frame outright.
                    raise MessageWrongFormat("TLS frame length below minimum")
                if len(self._buffer) >= length:
                    frame = self._buffer[:length]
                    self._buffer = self._buffer[length:]
                    return frame
            chunk = await asyncio.wait_for(
                self._reader.read(TLS_RECV_BUFFER),
                timeout=SOCKET_TIMEOUT,
            )
            if len(chunk) == 0:
                raise SocketException
            self._buffer += chunk

    def send_message(
        self,
        data: bytes,
        query: bool = False,
        on_sent: Callable[[], None] | None = None,
        *,
        _v1_snapshot: _V1TransportSnapshot | None = None,
    ) -> None:
        """Send message."""
        if self._tls_enabled:
            if on_sent is None:
                self.send_message_tls(data, query=query)
            else:
                self.send_message_tls(data, query=query, on_sent=on_sent)
        elif self._device_protocol_version == ProtocolVersion.V3:
            if on_sent is None:
                self.send_message_v3(
                    data,
                    msg_type=MSGTYPE_ENCRYPTED_REQUEST,
                    query=query,
                )
            else:
                self.send_message_v3(
                    data,
                    msg_type=MSGTYPE_ENCRYPTED_REQUEST,
                    query=query,
                    on_sent=on_sent,
                )
        elif (
            self._device_protocol_version == ProtocolVersion.V1
            and _v1_snapshot is not None
            and _v1_snapshot[2] is not None
        ):
            self.send_message_legacy(
                data,
                on_sent=on_sent,
                _v1_snapshot=_v1_snapshot,
            )
        elif on_sent is None:
            if _v1_snapshot is None:
                self.send_message_v2(data, query=query)
            else:
                self.send_message_v2(
                    data,
                    query=query,
                    _v1_snapshot=_v1_snapshot,
                )
        elif _v1_snapshot is None:
            self.send_message_v2(data, query=query, on_sent=on_sent)
        else:
            self.send_message_v2(
                data,
                query=query,
                on_sent=on_sent,
                _v1_snapshot=_v1_snapshot,
            )

    def send_message_tls(
        self,
        data: bytes,
        query: bool = False,
        on_sent: Callable[[], None] | None = None,
    ) -> None:
        """Wrap a plaintext appliance frame as an AES-128-CCM MSWifiDatagram."""
        _ = query
        # Read codec, writer, and loop under one lock so a concurrent
        # close_socket cannot clear the codec between the connection check and
        # the deferred encode, leaving an off-loop send with a stale snapshot.
        with self._stream_state_lock:
            codec = self._tls_codec
            writer = self._writer
            loop = self._stream_loop
        if codec is None:
            _LOGGER.debug(
                "[%s] send_message_tls failure, TLS session not established",
                self._device_id,
            )
            raise SocketException
        if writer is None or loop is None:
            _LOGGER.debug(
                "[%s] send failure, device stream is incomplete, data: %s",
                self._device_id,
                data.hex(),
            )
            raise SocketException
        _bind_writer(on_sent, writer)
        if _running_loop() is not loop:
            # MSDatagram.encode advances per-session counters. Keep that state
            # change next to the write on the stream loop so heartbeat and
            # executor-originated commands cannot allocate counters in one
            # order and reach the wire in another.
            loop.call_soon_threadsafe(
                self._run_scheduled_tls_send,
                writer,
                codec,
                data,
                on_sent,
            )
            return
        frame = codec.encode(data, MSG_TYPE_DATA_TRANSMIT)
        writer.write(frame)
        if on_sent is not None:
            on_sent()

    def send_message_v2(
        self,
        data: bytes,
        query: bool = False,
        on_sent: Callable[[], None] | None = None,
        *,
        _v1_snapshot: _V1TransportSnapshot | None = None,
    ) -> None:
        """Send message V2.

        Stays synchronous so ``set_attribute`` and every device package that
        builds a frame keep their current (non-coroutine) shape. The payload is
        already encrypted by the caller's thread; only the stream write is
        loop-bound. ``set_attribute`` runs on a Home Assistant executor thread,
        where writing to the StreamWriter directly would corrupt its transport,
        so a write arriving off the device loop is marshalled onto it with
        ``call_soon_threadsafe``. A write issued from the loop itself (connect,
        probe, heartbeat, periodic refresh) goes straight through. The
        ``query`` flag no longer toggles a socket timeout -- that moved to the
        awaited read in the checked probe path -- but is kept for signature
        stability across the send helpers.
        """
        _ = query
        if self._device_protocol_version == ProtocolVersion.V1:
            with self._stream_state_lock:
                login_pending = self._legacy_login_pending
                session = self._legacy_session
                writer = self._writer
                loop = self._stream_loop
                if _v1_snapshot is not None:
                    expected_writer, expected_loop, expected_session = _v1_snapshot
                    if (
                        writer is not expected_writer
                        or loop is not expected_loop
                        or session is not expected_session
                    ):
                        raise SocketException("V1 transport changed before send")
            if login_pending:
                raise SocketException("V1 login is still pending")
            if session is not None:
                raise SocketException("V1 transport mode changed")
            if writer is None or loop is None:
                raise SocketException("V1 stream is not connected")
            self._send_v1_snapshot(data, writer, loop, None, on_sent)
            return
        writer, loop = self._require_stream_connection(data)
        _bind_writer(on_sent, writer)
        if _running_loop() is not loop:
            # Off the stream's owning loop (executor thread): asyncio transports
            # are not thread-safe, so hand the write to that loop. Capturing the
            # writer also prevents a delayed callback from reaching a replacement
            # connection after reconnect.
            loop.call_soon_threadsafe(
                self._run_scheduled_send,
                writer,
                lambda: data,
                on_sent,
            )
            return
        writer.write(data)
        if on_sent is not None:
            on_sent()

    def send_message_legacy(
        self,
        data: bytes,
        on_sent: Callable[[], None] | None = None,
        *,
        _v1_snapshot: _V1TransportSnapshot | None = None,
    ) -> None:
        """Sign one appliance frame for the V1 legacy session and send it."""
        # Read the session with its writer, so that a scheduled send after a
        # reconnect is dropped and cannot use the old session.
        with self._stream_state_lock:
            login_pending = self._legacy_login_pending
            session = self._legacy_session
            writer = self._writer
            loop = self._stream_loop
            if _v1_snapshot is not None:
                expected_writer, expected_loop, expected_session = _v1_snapshot
                if (
                    writer is not expected_writer
                    or loop is not expected_loop
                    or session is not expected_session
                ):
                    raise SocketException("V1 transport changed before send")
        if login_pending:
            raise SocketException("V1 login is still pending")
        if session is None or writer is None or loop is None:
            raise SocketException("the V1 session is closed")
        self._send_v1_snapshot(data, writer, loop, session, on_sent)

    def _send_v1_snapshot(
        self,
        data: bytes,
        writer: asyncio.StreamWriter,
        loop: asyncio.AbstractEventLoop,
        session: LegacySession | None,
        on_sent: Callable[[], None] | None,
    ) -> None:
        """Write one V1 frame only while its captured transport is current."""
        _bind_writer(on_sent, writer)
        if _running_loop() is not loop:
            loop.call_soon_threadsafe(
                self._run_scheduled_v1_send,
                writer,
                loop,
                session,
                data,
                on_sent,
            )
            return
        frame = self._build_current_v1_frame(writer, loop, session, data)
        if frame is None:
            return
        # Inline callers rely on synchronous write failures to trigger their
        # rollback. Only deferred, fire-and-forget sends suppress exceptions.
        writer.write(frame)
        if on_sent is not None:
            on_sent()

    def _run_scheduled_v1_send(
        self,
        expected_writer: asyncio.StreamWriter,
        expected_loop: asyncio.AbstractEventLoop,
        expected_session: LegacySession | None,
        data: bytes,
        on_sent: Callable[[], None] | None,
    ) -> None:
        """Revalidate the captured V1 mode and stream before writing."""
        frame = self._build_current_v1_frame(
            expected_writer,
            expected_loop,
            expected_session,
            data,
        )
        if frame is None:
            return
        # Reuse the normal deferred-send failure handling. In particular,
        # invoke on_sent outside the non-reentrant stream-state lock.
        self._run_scheduled_send(expected_writer, lambda: frame, on_sent)

    def _build_current_v1_frame(
        self,
        expected_writer: asyncio.StreamWriter,
        expected_loop: asyncio.AbstractEventLoop,
        expected_session: LegacySession | None,
        data: bytes,
    ) -> bytes | None:
        """Build a V1 frame only while its captured transport is current."""
        with self._stream_state_lock:
            if (
                self._writer is not expected_writer
                or self._stream_loop is not expected_loop
                or self._legacy_login_pending
                or self._legacy_session is not expected_session
            ):
                _LOGGER.debug("[%s] Dropping stale V1 send", self._device_id)
                return None
            return (
                build_data(expected_session, data)
                if expected_session is not None
                else data
            )

    def send_message_v3(
        self,
        data: bytes,
        msg_type: int = MSGTYPE_ENCRYPTED_REQUEST,
        query: bool = False,
        on_sent: Callable[[], None] | None = None,
    ) -> None:
        """Send message V3."""
        _ = query
        writer, loop = self._require_stream_connection(data)
        _bind_writer(on_sent, writer)
        if _running_loop() is not loop:
            # encode_8370 advances the request counter, so defer both encoding
            # and writing to the stream loop as one ordered operation.
            loop.call_soon_threadsafe(
                self._run_scheduled_send,
                writer,
                lambda: self._security.encode_8370(data, msg_type),
                on_sent,
            )
            return
        writer.write(self._security.encode_8370(data, msg_type))
        if on_sent is not None:
            on_sent()

    def _require_stream_connection(
        self,
        data: bytes,
    ) -> tuple[asyncio.StreamWriter, asyncio.AbstractEventLoop]:
        """Return one atomic writer/loop snapshot before mutating counters."""
        with self._stream_state_lock:
            writer = self._writer
            loop = self._stream_loop
        if writer is None or loop is None:
            _LOGGER.debug(
                "[%s] send failure, device stream is incomplete, data: %s",
                self._device_id,
                data.hex(),
            )
            raise SocketException
        return writer, loop

    def _run_scheduled_tls_send(
        self,
        expected_writer: asyncio.StreamWriter,
        expected_codec: MSDatagram,
        data: bytes,
        on_sent: Callable[[], None] | None,
    ) -> None:
        """Encode and write one TLS frame if its connection is still active."""
        if self._tls_codec is not expected_codec:
            _LOGGER.debug(
                "[%s] Dropping send from a stale TLS session",
                self._device_id,
            )
            return
        self._run_scheduled_send(
            expected_writer,
            lambda: expected_codec.encode(data, MSG_TYPE_DATA_TRANSMIT),
            on_sent,
        )

    def _run_scheduled_send(
        self,
        expected_writer: asyncio.StreamWriter,
        build_frame: Callable[[], bytes],
        on_sent: Callable[[], None] | None = None,
    ) -> None:
        """Build and write a frame on the stream loop for the active connection."""
        if self._writer is not expected_writer:
            _LOGGER.debug(
                "[%s] Dropping send from a stale connection",
                self._device_id,
            )
            return
        try:
            expected_writer.write(build_frame())
            if on_sent is not None:
                on_sent()
        except (MideaLanError, OSError, RuntimeError, ValueError):
            # A fire-and-forget executor send cannot return an exception to its
            # caller. Tear down only the captured connection and let the
            # supervisor reconnect; a concurrent replacement must stay open.
            _LOGGER.debug(
                "[%s] Scheduled send failed",
                self._device_id,
                exc_info=True,
            )
            if not self._close_socket(expected_writer=expected_writer):
                with contextlib.suppress(OSError):
                    expected_writer.close()

    def build_send(
        self,
        cmd: MessageRequest,
        query: bool = False,
        on_sent: Callable[[], None] | None = None,
    ) -> None:
        """Serialize and send, optionally acknowledging the stream write."""
        self._build_send(cmd, query, on_sent)

    def _build_send(
        self,
        cmd: MessageRequest,
        query: bool,
        on_sent: Callable[[], None] | None,
        *,
        lan_only: bool = False,
    ) -> None:
        data = cmd.serialize()
        _LOGGER.debug("[%s] Sending: %s, query is %s", self._device_id, cmd, query)
        # LAN-first fallback: use cloud only when there is genuinely no open
        # socket.  A connected device (self._reader is not None) always uses
        # the socket paths below, regardless of self._available, so a brief
        # window between connect() and check_protocol completing never
        # spuriously diverts a live connection to the cloud.
        if (
            not lan_only
            and self._cloud_send_factory is not None
            and self._reader is None
        ):
            tracker = on_sent if isinstance(on_sent, SendTracker) else None
            # Pick the loop that will run the cloud coroutine *before* creating
            # it, so no un-awaited coroutine is left behind on any early exit.
            # The cloud branch is only reached with no socket, and connect()/
            # close_socket() set and clear _reader and _stream_loop together, so
            # _stream_loop is always None here; the live event loop is whatever
            # is running this call (refresh_status awaits build_send on the
            # device loop). An off-loop caller (set_attribute from an executor
            # thread) with no socket has no loop to marshal the send onto -- that
            # socketless cloud-only run mode is a follow-up PR -- so reject it
            # explicitly instead of dropping the command. A LAN-reachable device
            # never enters this branch (self._reader is not None).
            loop = _running_loop()
            if loop is None:
                # Off the device event loop: a synchronous set_attribute from a
                # Home Assistant executor thread. With no socket to write to,
                # only a cloud-only device can honor the send -- marshal it onto
                # the captured device loop and return without waiting. The
                # executor thread must not block on the cloud round-trip, and a
                # set expects no synchronous reply (state refreshes on the next
                # periodic poll), so no _cloud_reply_future is created. A device
                # that is not cloud-only, has no captured loop, or has already
                # been closed (_is_run is False, e.g. a late set after close())
                # has nowhere to run the coroutine, so reject the send
                # explicitly rather than drop it.
                if self._cloud_only and self._is_run and self._loop is not None:
                    # Snapshot the generation under the same lock close_socket
                    # bumps it in, so a reply landing after a reset is dropped.
                    with self._stream_state_lock:
                        generation = self._cloud_send_generation
                    coro = self._cloud_send_factory(bytes(data))
                    # Fire-and-forget across threads. The returned
                    # concurrent.futures.Future is intentionally discarded:
                    # calling .result() would block the executor thread on the
                    # cloud round-trip.
                    future = asyncio.run_coroutine_threadsafe(
                        self._run_cloud_send_and_dispatch(
                            coro,
                            None,
                            generation,
                            tracker,
                        ),
                        self._loop,
                    )
                    if tracker is not None:
                        future.add_done_callback(tracker.cloud_finished)
                    return
                _LOGGER.debug(
                    "[%s] cloud send requested off the event loop with no "
                    "usable cloud loop (not cloud-only, already closed, or no "
                    "captured loop); rejecting",
                    self._device_id,
                )
                raise SocketException
            # On the device event loop (e.g. refresh_status -> _run_refresh).
            # Fire-and-forget: the task dispatches any reply and resolves
            # _cloud_reply_future so _await_query_reply can wait for the cloud
            # answer instead of immediately failing with SocketException.
            reply_future: asyncio.Future[bytes | None] = loop.create_future()
            self._cloud_reply_future = reply_future
            # Snapshot the connection generation so a reply that lands after an
            # intervening close_socket() is recognized as stale and dropped.
            generation = self._cloud_send_generation
            coro = self._cloud_send_factory(bytes(data))
            task = loop.create_task(
                self._run_cloud_send_and_dispatch(
                    coro,
                    reply_future,
                    generation,
                    tracker,
                ),
            )
            if tracker is not None:
                task.add_done_callback(tracker.cloud_finished)
            return
        if self._tls_enabled:
            # The TLS transport CCM-wraps the bare appliance frame directly; it
            # does not use the ``5a5a0111`` V1 transport envelope (that wrapper
            # would be an unrecognized inner payload the device drops silently).
            if on_sent is None:
                self.send_message_tls(bytes(data), query=query)
            else:
                self.send_message_tls(bytes(data), query=query, on_sent=on_sent)
            return
        if self._device_protocol_version == ProtocolVersion.V1:
            with self._stream_state_lock:
                login_pending = self._legacy_login_pending
                session = self._legacy_session
                writer = self._writer
                loop = self._stream_loop
            if login_pending:
                raise SocketException("V1 login is still pending")
            # Bind framing to this stream even if a reconnect selects the same mode.
            snapshot = (writer, loop, session)
            if session is not None:
                # Legacy signs the appliance frame directly (big-endian 0x0020).
                self.send_message(
                    bytes(data),
                    query=query,
                    on_sent=on_sent,
                    _v1_snapshot=snapshot,
                )
                return
            msg = PacketBuilder(self._device_id, data).finalize()
            if on_sent is None:
                self.send_message(
                    msg,
                    query=query,
                    _v1_snapshot=snapshot,
                )
            else:
                self.send_message(
                    msg,
                    query=query,
                    on_sent=on_sent,
                    _v1_snapshot=snapshot,
                )
            return
        msg = PacketBuilder(self._device_id, data).finalize()
        if on_sent is None:
            self.send_message(msg, query=query)
        else:
            self.send_message(msg, query=query, on_sent=on_sent)

    async def _run_cloud_send_and_dispatch(
        self,
        coro: Coroutine[Any, Any, bytes | None],
        reply_future: asyncio.Future[bytes | None] | None,
        generation: int,
        tracker: SendTracker | None = None,
    ) -> None:
        """Await the cloud-send coroutine, dispatch any reply, resolve the future.

        Run as a fire-and-forget task by ``build_send``. On the device event
        loop (the refresh path) ``reply_future`` is a real future resolved with
        the decoded reply frame, or with ``None`` when the cloud returned no
        synchronous answer or the send raised, so ``_await_query_reply`` can tell
        a genuine reply from an unanswered or failed send and never records the
        latter as a received probe reply. For an off-loop set marshalled across
        threads (``set_attribute`` in cloud-only mode) ``reply_future`` is
        ``None``: the set awaits no reply, so any decoded frame is still
        dispatched but no future is resolved. The future is resolved exactly
        once; a resend after a probe
        timeout installs a fresh future, and the stale task's result is dropped
        (the future it holds is already done), so overlapping attempts cannot
        cross-contaminate.

        A late reply is not dispatched once its future is cancelled (a probe
        that outran QUERY_TIMEOUT cancels the future it waited on) or once the
        connection generation has moved on (``close_socket`` ran since this send
        was scheduled). Both guard against a slow cloud round-trip mutating
        device state on behalf of an abandoned attempt; the generation check
        also covers the unchecked periodic refresh, whose future is never
        awaited or cancelled, so that a reply landing after a reset cannot clear
        ``_appliance_query`` and make the next reconnect skip protocol
        detection.
        """
        reply: bytes | None = None
        try:
            reply = await coro
            if tracker is not None:
                tracker()
            # Skip dispatch when the waiter already gave up (future cancelled on
            # probe timeout) or the connection was reset since scheduling (stale
            # generation); a reply from an abandoned attempt must not update
            # device state. An off-loop set has no future (None), so only the
            # cancelled check is skipped for it, never the generation check.
            if (
                reply
                and (reply_future is None or not reply_future.cancelled())
                and generation == self._cloud_send_generation
            ):
                _LOGGER.debug(
                    "[%s][cloud] reply dispatched (%d bytes)",
                    self._device_id,
                    len(reply),
                )
                self._dispatch_decoded_message(reply)
                # A current-generation reply that updated state proves the cloud
                # link is live; cloud-only availability is derived from this.
                self._mark_cloud_reply()
        except Exception:
            # A cloud transport/decode error must surface to the waiter as "no
            # reply" (handled like a LAN timeout), not propagate off the
            # detached task where no one retrieves it.
            _LOGGER.exception(
                "[%s][cloud] transparent send failed",
                self._device_id,
            )
            reply = None
        finally:
            # An off-loop set passes no future; there is nothing to resolve.
            if reply_future is not None and not reply_future.done():
                reply_future.set_result(reply)

    def _query_reply_ready(self, result: MessageResult) -> bool:
        """Return whether the current query's awaited reply has arrived.

        The default resolves on the first fully parsed frame (``SUCCESS``),
        which matches a family whose status query is answered by a single
        reply. A device that interleaves other frames before its business reply
        -- a heartbeat, or a reply to a different query family -- overrides this
        to keep reading until its own reply is seen, so a mere keep-alive does
        not end the probe prematurely.
        """
        return result == MessageResult.SUCCESS

    async def _await_query_reply(self) -> None:
        """Wait until the current query is answered (checked pass only).

        Reads from the stream until :meth:`_query_reply_ready` accepts the
        parsed result, bounded by QUERY_TIMEOUT across all reads of this reply.
        A PADDING result (partial frame) keeps reading; a fully parsed frame
        that is not yet the awaited reply also keeps reading; any other result
        raises ResponseException. A missing stream or a closed peer raises to
        the connect/main loop. A timeout propagates to the caller, which records
        the query as unsupported.

        When no LAN socket is present but a cloud send is in flight
        (``_cloud_reply_future`` is set), waits for that future instead of the
        socket. The cloud dispatch task resolves it with the decoded reply, or
        with None when the cloud held no synchronous answer or the send failed;
        a None outcome is treated as a timed-out reply (raises TimeoutError), so
        a failed or empty cloud send is never recorded as a received reply.
        """
        deadline = time.monotonic() + self._query_timeout
        # Cloud-only path: no open socket, but build_send fired a cloud task.
        if not self._reader:
            future = self._cloud_reply_future
            if future is not None:
                self._cloud_reply_future = None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    future.cancel()
                    raise TimeoutError
                # wait_for cancels the future on timeout; a stale task's late
                # result then has nowhere to land (its future is already done),
                # so it cannot satisfy a later probe attempt waiting on a fresh
                # future.
                reply = await asyncio.wait_for(future, timeout=remaining)
                if not reply:
                    # Sent, but no synchronous answer (offline/async) or the
                    # send failed: same signal as a LAN probe that never replied.
                    raise TimeoutError
                return
            _LOGGER.debug("[%s] device socket is none", self._device_id)
            # raise exception to connect/main loop
            raise SocketException
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError
            msg = await asyncio.wait_for(
                self._reader.read(STREAM_READ_LIMIT),
                timeout=remaining,
            )
            if len(msg) == 0:
                raise ConnectionResetError("Connection closed by peer.")
            self._message_received()
            result = self.parse_message(msg)
            if result == MessageResult.TIMEOUT:
                raise _NoApplianceReplyError
            if self._query_reply_ready(result):
                break
            # Prevent infinite loop: keep reading only while frames are still
            # arriving (a partial frame, or a non-matching frame a strict device
            # chooses to wait past); anything else is an unexpected reply.
            if result in (
                MessageResult.PADDING,
                MessageResult.MODULE_REPLY,
                MessageResult.SUCCESS,
            ):
                continue
            raise ResponseException

    async def _probe_query_reply(
        self,
        cmd: MessageRequest,
        real_cmds: list,
    ) -> tuple[int, bool]:
        """Wait for a checked-pass probe reply, retrying once when it times out.

        A single timeout is not proof that the protocol is unsupported: a
        device can miss one reply window while it is busy processing an earlier
        query (issue #1312), even after another probe has succeeded. Give every
        probe reply one more chance before recording the command as unsupported.
        Only reply waits that time out count as proof. A retry *send*
        that times out is a transport failure and is deliberately left to
        propagate to connection recovery, exactly like the initial send, which
        sits outside the checked-pass try. The decoder buffer is dropped before
        the resend so a partial frame left behind by the timed-out attempt
        cannot be prepended to the retry reply and make decode_8370 lose it.

        Returns the number of failures the caller must add to its error count
        and whether the command ended with repeated timeouts. The latter keeps
        a parse failure or an invalid response from selecting a different
        protocol family.
        """
        attempt = 1
        max_attempts = QUERY_PROBE_RETRIES
        while True:
            try:
                await self._await_query_reply()
            except TimeoutError as exc:
                # A V1 module that reports no appliance reply is final.
                if attempt < max_attempts and not isinstance(
                    exc,
                    _NoApplianceReplyError,
                ):
                    _LOGGER.debug(
                        "[%s] Probe for %s timed out (%s/%s), retrying",
                        self._device_id,
                        cmd.__class__.__name__,
                        attempt,
                        max_attempts,
                    )
                    attempt += 1
                    self._buffer = b""
                    self.build_send(cmd, query=True)
                    continue
                # The reply timed out on every attempt. Record the command as
                # unsupported, unless a subclass defers it for a later retry or is
                # an expected power-save sleeper (issue #307): blacklisting would
                # SKIP it forever and never re-probe a woken device.
                self._buffer = b""
                if self._should_defer_query(cmd):
                    self._defer_query(cmd)
                elif not self._power_save_silence_expected():
                    self._unsupported_protocol.append(cmd.__class__.__name__)
                _LOGGER.debug(
                    "[%s] Does not supports the protocol %s, cmd %s, ignored",
                    self._device_id,
                    cmd.__class__.__name__,
                    cmd,
                )
                return 1 if cmd in real_cmds else 0, True
            except ResponseException:
                # parse msg error
                _LOGGER.debug(
                    "[%s] refresh_status ResponseException %s, cmd %s",
                    self._device_id,
                    cmd.__class__.__name__,
                    cmd,
                )
                return 1 if cmd in real_cmds else 0, False
            self._probe_answered = True
            if not self._is_query_response_valid(cmd):
                _LOGGER.debug(
                    "[%s] Invalid response family for %s",
                    self._device_id,
                    cmd.__class__.__name__,
                )
                return 1 if cmd in real_cmds else 0, False
            return 0, False

    @property
    def _needs_appliance_query(self) -> bool:
        """Skip the AA probe for Toshiba cloud relays without disarming it for LAN."""
        return self._appliance_query and not (
            self._cloud_only and self.toshiba_protocol and self.TOSHIBA_SUPPORTED
        )

    def _advance_query_stage(
        self,
        cmds: list,
        queued: set[str],
        real_cmds: list,
        status_appended: bool,
    ) -> tuple[list, bool, bool]:
        """Append the next due query stage to ``cmds`` in dependency order.

        Queries are built lazily, one stage at a time, so each stage sees the
        state resolved by the previous stage's reply: the one-time init queries
        (e.g. the AC B5 capability probes, which need the protocol version the
        appliance reply reports) run first, offered until they are exhausted,
        then the recurring status queries (which may need the decoded
        capabilities). Commands already queued this refresh are filtered out, so
        a probe left armed after a timeout -- still reported by build_init_query
        but recorded in _unsupported_protocol -- is not queued a second time.

        Returns the status-query list (for the all-failed check), whether the
        status stage has been appended yet, and whether this call appended
        anything (the unchecked pass loops on it until every stage is queued).
        """
        # Prefer the message protocol version reported by the appliance reply.
        # Some devices do not answer MessageQueryAppliance but still answer init
        # and status queries with the default protocol version 0, so a recorded
        # appliance-query timeout must not block capability probes forever.
        appliance_query_resolved = (
            not self._needs_appliance_query
            or "MessageQueryAppliance" in self._unsupported_protocol
        )
        new_init = (
            [
                cmd
                for cmd in self.build_init_query()
                if cmd.__class__.__name__ not in queued
            ]
            if appliance_query_resolved
            else []
        )
        if new_init:
            for cmd in new_init:
                queued.add(cmd.__class__.__name__)
                cmds.append(cmd)
            return real_cmds, status_appended, True
        if not status_appended:
            real_cmds = self.build_query()
            for cmd in real_cmds:
                queued.add(cmd.__class__.__name__)
                cmds.append(cmd)
            return real_cmds, True, True
        return real_cmds, status_appended, False

    def _use_query_fallback(
        self,
        cmds: list,
        queued: set[str],
        candidates: list,
    ) -> list:
        """Append one alternative query-family stage to ``cmds`` and return it.

        Called from refresh_status() once every query of the primary family has
        timed out and before the device is declared unsupported. The fallback
        commands are appended and recorded in ``queued`` like any other stage,
        so an alternative family that is offered twice -- a subclass that
        cannot tell whether the device speaks it yet -- is still only sent
        once per connection. Returns the appended commands, empty when the
        device has no alternative family, in which case the caller keeps the
        primary result and raises NoSupportedProtocol as before.
        """
        fallback = [cmd for cmd in candidates if cmd.__class__.__name__ not in queued]
        for cmd in fallback:
            queued.add(cmd.__class__.__name__)
            cmds.append(cmd)
        return fallback

    def _use_next_query_fallback(
        self,
        cmds: list,
        queued: set[str],
        stages: list[list],
        stage_index: int,
    ) -> tuple[list, int]:
        """Append the next non-empty fallback stage and return its new index."""
        fallback = []
        while stage_index < len(stages):
            fallback = self._use_query_fallback(
                cmds,
                queued,
                stages[stage_index],
            )
            stage_index += 1
            if fallback:
                break
        return fallback, stage_index

    async def refresh_status(self, check_protocol: bool = False) -> None:
        """Refresh device status.

        Queries are built and sent in dependency order so each stage's reply
        can inform the next: the appliance query first (it reports the message
        protocol version); once answered, the one-time init/capability probes
        are built (they need that version) and sent; once those are answered,
        the recurring status queries are built (they may need the decoded
        capabilities) and sent. In the checked pass each stage's reply is
        awaited before the next stage is built, via _advance_query_stage(). In
        the unchecked periodic refresh no reply is awaited inline -- the serve
        loop parses them -- so any still-armed stage is built and sent back to
        back.

        The refresh lock serializes a periodic refresh against one queued from
        inside message handling (see queue_refresh), so their query sends cannot
        interleave on the same connection.
        """
        async with self._refresh_lock:
            await self._run_refresh(check_protocol=check_protocol)

    async def _run_refresh(self, check_protocol: bool = False) -> None:
        """Build and send the query stages for one refresh pass."""
        cmds: list = []
        real_cmds: list = []
        status_appended = False
        error_count = 0
        timeout_count = 0
        if check_protocol:
            self._probe_answered = False
        # Names already queued this refresh, so a stage command left armed after
        # a timeout (recorded in _unsupported_protocol) is not queued again.
        queued: set[str] = set()
        # Stage 1: the appliance query. When its reply will be awaited (checked
        # pass), later stages are appended only after it, so they see the
        # protocol version it reports. Otherwise they are seeded below.
        if self._needs_appliance_query:
            cmds.append(MessageQueryAppliance(self.device_type))
            queued.add("MessageQueryAppliance")
        if check_protocol:
            # Nothing to await first (appliance query already done): seed the
            # next stage now; its reply then drives the remaining stages.
            if not cmds:
                real_cmds, status_appended, _ = self._advance_query_stage(
                    cmds,
                    queued,
                    real_cmds,
                    status_appended,
                )
        else:
            # No inline replies: build every still-armed stage up front.
            advanced = True
            while advanced:
                real_cmds, status_appended, advanced = self._advance_query_stage(
                    cmds,
                    queued,
                    real_cmds,
                    status_appended,
                )
        _LOGGER.debug(
            "[%s] refresh_status seed cmds: %s, check_protocol %s, "
            "device %s, type %s, model %s, subtype %s, device_protocol: %s, "
            "message_protocol %s, unsupported_protocol: %s",
            self._device_id,
            cmds,
            check_protocol,
            self._device_name,
            self._device_type,
            self._model,
            self._subtype,
            self._device_protocol_version,
            self._message_protocol_version,
            self._unsupported_protocol,
        )
        # Index-based so the next stage, built only once the current reply is
        # parsed, can be appended and validated within this same checked pass.
        index = 0
        fallback_stages: list[list] | None = None
        fallback_stage_index = 0
        while index < len(cmds):
            cmd = cmds[index]
            index += 1
            query_sent = False
            if cmd.__class__.__name__ not in self._unsupported_protocol:
                # The checked pass awaits the reply with QUERY_TIMEOUT below;
                # build_send exception should be caught by connect/_supervise.
                self.build_send(cmd, query=True)
                query_sent = True
                # init check_protocol, skip timeout exception
                if check_protocol:
                    # only catch TimeoutError for check_protocol
                    # unexpected exception in read, catch by main loop
                    error, repeated_timeout = await self._probe_query_reply(
                        cmd,
                        real_cmds,
                    )
                    error_count += error
                    if repeated_timeout and cmd in real_cmds:
                        timeout_count += 1
                    # The reply (or its absence) may resolve the state the next
                    # stage depends on -- the appliance reply enables the
                    # capability probes, a capability reply the status queries.
                    # Append that stage now so it is sent and validated in this
                    # same checked pass, not deferred to an unchecked refresh
                    # where a timeout could never blacklist it.
                    real_cmds, status_appended, _ = self._advance_query_stage(
                        cmds,
                        queued,
                        real_cmds,
                        status_appended,
                    )
            else:
                _LOGGER.debug(
                    "[%s] refresh_status with cmd: %s, unsupported protocol, SKIP",
                    self._device_id,
                    cmd,
                )
                if cmd in real_cmds:
                    error_count += 1
                # A skipped (already-unsupported) stage command still resolves
                # its stage, so advance to the next one in the checked pass.
                if check_protocol:
                    real_cmds, status_appended, _ = self._advance_query_stage(
                        cmds,
                        queued,
                        real_cmds,
                        status_appended,
                    )
            if not check_protocol and query_sent and index < len(cmds):
                await asyncio.sleep(self.periodic_query_delay())
            # All the REAL status queries failed. The appliance query is excluded: it
            # answers even when the device serves no status protocol, so counting it
            # left error_count one short of len(cmds) and the failure was masked --
            # connect() returned True and the device came up available with no data.
            # `real_cmds and` keeps the check vacuously false for a device whose
            # build_query() is empty, which would otherwise raise on 0 == 0.
            if real_cmds and error_count == len(real_cmds):
                if check_protocol and timeout_count == len(real_cmds):
                    # Every query of the primary family is silent, which is not
                    # proof that the appliance serves no status protocol: it
                    # may answer a different family (see
                    # build_query_fallback()). Probe that family before giving
                    # up. This runs inside the same checked pass, so a device
                    # that was merely unreachable answers neither family,
                    # nothing switches and the primary family is probed again
                    # on the next connect.
                    if fallback_stages is None:
                        fallback_stages = self.build_query_fallback_stages()
                    fallback_cmds, fallback_stage_index = self._use_next_query_fallback(
                        cmds,
                        queued,
                        fallback_stages,
                        fallback_stage_index,
                    )
                    if fallback_cmds:
                        _LOGGER.debug(
                            "[%s] no reply to %s, probing the alternative "
                            "query family %s",
                            self._device_id,
                            real_cmds,
                            fallback_cmds,
                        )
                        real_cmds = fallback_cmds
                        error_count = 0
                        timeout_count = 0
                        continue
                # Nothing answered. A genuine standby times out on every real
                # query; an ERROR/invalid reply is a fault counted in error_count
                # but not timeout_count (issue #307).
                all_timed_out = timeout_count == len(real_cmds)
                self._finish_failed_queries(cmds, all_timed_out=all_timed_out)
                return

    def _finish_failed_queries(self, cmds: list, *, all_timed_out: bool) -> None:
        """Distinguish a silent standby from a failed status probe."""
        self._log_all_queries_failed(cmds, all_timed_out=all_timed_out)
        # Standby is only meaningful on a live LAN socket we can hold open;
        # without one (cloud-only, or a socketless cloud fallback) a None
        # reply is not proof of reachability (issue #307).
        live_lan_session = self._reader is not None and self._writer is not None
        if all_timed_out and live_lan_session and self._power_save_silence_expected():
            # Power-save standby (issue #307): the appliance keeps TCP +
            # auth up but answers no query while asleep. Return without
            # raising so connect() reports success and keeps the socket,
            # and the periodic refresh keeps probing; heartbeats hold the
            # read loop open and the first reply after wake recovers status.
            return
        if all_timed_out:
            raise QueryTimeout
        raise NoSupportedProtocol

    def _log_all_queries_failed(self, cmds: list, *, all_timed_out: bool) -> None:
        """Log why every query went unanswered before raising NoSupportedProtocol.

        A cloud probe, or a power-save appliance silent on every query after a
        timeout (issue #307), is an expected transient silence logged quietly; an
        ERROR/invalid reply is a reportable fault.
        """
        if self._cloud_only:
            # Transient over the cloud (lazy login not done / no sync answer);
            # _cloud_probe_protocol retries, so log quietly, not as a bug.
            _LOGGER.debug(
                "[%s][cloud] no reply to %s yet; will retry",
                self._device_id,
                cmds,
            )
        elif all_timed_out and self._power_save_silence_expected():
            # Expected standby, not a missing protocol (issue #307); see the hook.
            _LOGGER.debug(
                "[%s] no query answered; appliance appears to be in "
                "power-save/standby, will retry",
                self._device_id,
            )
        else:
            _LOGGER.warning(
                "[%s] all the query cmds failed %s, please report bug",
                self._device_id,
                cmds,
            )

    def pre_process_message(self, msg: bytearray) -> bool:
        """Pre process message."""
        if len(msg) <= MESSAGE_TYPE_INDEX:
            # Some devices answer a query with a payload shorter than the
            # header (observed: a 4-byte `01000000` from a 0xFA tower fan).
            # Indexing blindly raises IndexError, which aborts the whole status
            # parse and leaves every entity stuck at its last value.
            _LOGGER.debug(
                "[%s] Ignoring short message: %s",
                self._device_id,
                msg.hex(),
            )
            return False
        if msg[MESSAGE_TYPE_INDEX] == MessageType.query_appliance:
            message = MessageApplianceResponse(msg)
            self._appliance_query = False
            _LOGGER.debug("[%s] Appliance query Received: %s", self._device_id, message)
            self._message_protocol_version = message.protocol_version
            # The 0xA0 reply restates the device type + subtype inside the body;
            # the rest of the body is per-device encrypted Lua. Both values are
            # already known from discovery/cloud and the full body is dumped by
            # the "Appliance query Received" line above, so there is nothing new
            # to log when they agree -- the known value stays authoritative and
            # is reused as is. Only surface a divergence, and only at debug. The
            # body carries the appliance's self-reported identity, which can
            # legitimately differ from the Wi-Fi module / discovery values (a
            # 0xb0 module may report appliance type 0xb2, and a subtype the
            # broadcast did not), so a difference is expected, not an error, and
            # the known value is never overridden. A short body leaves the parsed
            # value None, which is not a divergence.
            if (
                message.info_device_type is not None
                and message.info_device_type != self._device_type
            ):
                _LOGGER.debug(
                    "[%s] 0xA0 body device type 0x%02x differs from known 0x%02x "
                    "(may be expected; debug reference only, not an error)",
                    self._device_id,
                    message.info_device_type,
                    self._device_type,
                )
            if (
                message.info_device_subtype is not None
                and message.info_device_subtype != self._subtype
            ):
                _LOGGER.debug(
                    "[%s] 0xA0 body subtype %s differs from known %s "
                    "(may be expected; debug reference only, not an error)",
                    self._device_id,
                    message.info_device_subtype,
                    self._subtype,
                )
            _LOGGER.debug(
                "[%s] device model %s subtype %s sn8 %s manufacturer_code %s "
                "cloud_name %s, device protocol %s, msg protocol %s",
                self._device_id,
                self._model,
                self._subtype,
                self._sn8,
                self._manufacturer_code,
                self._cloud_name,
                self._device_protocol_version,
                self._message_protocol_version,
            )
            return False
        return True

    def _dispatch_decoded_message(self, decrypted: bytes) -> None:
        """Pre-process and dispatch one decrypted appliance frame."""
        cont = True
        if self._needs_appliance_query:
            cont = self.pre_process_message(bytearray(decrypted))
        if not cont:
            return
        _LOGGER.debug(
            "[%s] process message %s for device %s,"
            "model %s, subtype %s, "
            "device protocol %s, message protocol %s",
            self._device_id,
            decrypted.hex(),
            self._device_name,
            self._model,
            self._subtype,
            self._device_protocol_version,
            self._message_protocol_version,
        )
        status = self.process_message(decrypted)
        if len(status) > 0:
            self.update_all(status)
        else:
            self._log_empty_status(decrypted)

    def _log_empty_status(self, _msg: bytes, /) -> None:
        """Let devices distinguish recognized replies with no status values."""
        _LOGGER.debug("[%s] Unidentified protocol", self._device_id)

    def _parse_tls_message(self, msg: bytes) -> MessageResult:
        """Decode buffered AES-128-CCM MSWifiDatagrams and dispatch each one.

        The decrypted body (after the 2-byte session counter is stripped by the
        codec) is the same plaintext appliance frame the non-TLS path produces,
        so it feeds the existing ``process_message`` pipeline unchanged.
        """
        if self._tls_codec is None:
            raise SocketException
        self._buffer += msg
        dispatched = False
        while len(self._buffer) >= TLS_MIN_FRAME_LENGTH:
            if self._buffer[0:2] != FRAME_MAGIC:
                _LOGGER.warning(
                    "[%s] Dropping non-5a5a TLS buffer: %s",
                    self._device_id,
                    self._buffer.hex(),
                )
                self._buffer = b""
                break
            length = int.from_bytes(
                self._buffer[TLS_LENGTH_OFFSET : TLS_LENGTH_OFFSET + 2],
                "little",
            )
            if length < TLS_MIN_FRAME_LENGTH:
                # Corrupt framing: a sub-minimum length can never complete, so
                # drop the buffer instead of retaining it and letting a chatty
                # peer grow it without bound (mirrors the bad-magic reset).
                _LOGGER.warning(
                    "[%s] Dropping TLS buffer with length below minimum: %s",
                    self._device_id,
                    self._buffer.hex(),
                )
                self._buffer = b""
                break
            if len(self._buffer) < length:
                # Valid length, frame not fully arrived yet: keep and wait.
                break
            frame = self._buffer[:length]
            self._buffer = self._buffer[length:]
            parsed = self._tls_codec.decode(frame)
            if parsed.msg_type == MSG_TYPE_HEARTBEAT_RESPONSE:
                # A heartbeat reply carries no appliance payload, but it proves
                # the device is alive; count it so run() resets its timeout
                # counter instead of eventually reconnecting an idle device.
                dispatched = True
                continue
            if parsed.msg_type not in TLS_DATA_TRANSMIT_TYPES or not parsed.body:
                # Handshake replies carry no appliance payload.
                continue
            try:
                self._dispatch_decoded_message(parsed.body)
                dispatched = True
            except Exception:
                _LOGGER.exception(
                    "[%s] Error in process TLS message %s",
                    self._device_id,
                    parsed.body.hex(),
                )
        return MessageResult.SUCCESS if dispatched else MessageResult.PADDING

    def _parse_legacy_message(
        self,
        msg: bytes,
        session: LegacySession,
    ) -> MessageResult:
        frames, self._buffer = fetch_frames(self._buffer + msg)
        result = MessageResult.PADDING
        for frame in frames:
            payload = frame_payload(frame, session)
            if payload == b"":
                # Only an empty 6044 ends a probe without another attempt.
                _LOGGER.debug(
                    "V1 legacy appliance did not reply (result %d)",
                    LEGACY_NO_APPLIANCE_RESULT,
                )
                if result != MessageResult.SUCCESS:
                    result = MessageResult.TIMEOUT
                continue
            # The module also forwards frames such as the 0x0D network status,
            # which no device message decodes.
            if payload is None or not _is_appliance_message(payload):
                # A verified module reply proves transport liveness only.
                if result == MessageResult.PADDING and is_data_reply(frame):
                    result = MessageResult.MODULE_REPLY
                _LOGGER.debug(
                    "Ignored V1 legacy module frame (%d bytes, result %d)",
                    len(frame),
                    frame_result(frame),
                )
            else:
                self._dispatch_appliance_frame(bytearray(payload))
                result = MessageResult.SUCCESS
        return result

    def _dispatch_appliance_frame(self, decrypted: bytearray) -> None:
        try:
            cont = True
            if self._needs_appliance_query:
                cont = self.pre_process_message(decrypted)
            if cont:
                _LOGGER.debug(
                    "[%s] process message %s for device %s,"
                    "model %s, subtype %s, "
                    "device protocol %s, message protocol %s",
                    self._device_id,
                    decrypted.hex(),
                    self._device_name,
                    self._model,
                    self._subtype,
                    self._device_protocol_version,
                    self._message_protocol_version,
                )
                frame = bytes(decrypted)
                status = self.process_message(frame)
                if len(status) > 0:
                    self.update_all(status)
                else:
                    self._log_empty_status(frame)
        except Exception:
            _LOGGER.exception(
                "[%s] Error in process message %s, "
                "model %s, subtype %s, "
                "device protocol %s, message protocol %s",
                self._device_id,
                decrypted.hex(),
                self._model,
                self._subtype,
                self._device_protocol_version,
                self._message_protocol_version,
            )

    def parse_message(self, msg: bytes) -> MessageResult:
        """Parse message."""
        if self._tls_enabled:
            return self._parse_tls_message(msg)
        # Both V1 formats start with 5a5a. Only legacy expects signed 0x8020.
        if self._device_protocol_version == ProtocolVersion.V1:
            session = self._legacy_session
            if session is not None:
                return self._parse_legacy_message(msg, session)
        if self._device_protocol_version == ProtocolVersion.V3:
            # Unwrap classic V3 before decoding the inner 5a5a packet.
            messages, self._buffer = self._security.decode_8370(self._buffer + msg)
        else:
            # Plain V1 and V2 share little-endian 5a5a framing without a token.
            messages, self._buffer = self.fetch_v2_message(self._buffer + msg)
        if len(messages) == 0:
            return MessageResult.PADDING
        for message in messages:
            if message == b"ERROR":
                return MessageResult.ERROR
            payload_len = message[4] + (message[5] << 8) - 56
            payload_type = message[2] + (message[3] << 8)
            if payload_type in [0x1001, 0x0001]:
                pass
            elif len(message) > MIN_MSG_LENGTH:
                cryptographic = bytes(message[40:-16])
                if payload_len % 16 == 0:
                    self._dispatch_appliance_frame(
                        self._security.aes_decrypt(cryptographic),
                    )
                else:
                    _LOGGER.warning(
                        "[%s] Illegal payload, "
                        "original message = %s, buffer = %s, "
                        "8370 decoded = %s, payload type = %s, "
                        "alleged payload length = %s, factual payload length = %s, ",
                        self._device_id,
                        msg.hex(),
                        self._buffer.hex(),
                        message.hex(),
                        payload_type,
                        payload_len,
                        len(cryptographic),
                    )
            else:
                _LOGGER.warning(
                    "[%s] Illegal message, "
                    "original message = %s, buffer = %s, "
                    "8370 decoded = %s, payload type = %s, "
                    "alleged payload length = %s, message length = %s, ",
                    self._device_id,
                    msg.hex(),
                    self._buffer.hex(),
                    message.hex(),
                    payload_type,
                    payload_len,
                    len(message),
                )
        return MessageResult.SUCCESS

    def build_query(self) -> list:
        """Build query."""
        raise NotImplementedError

    def periodic_query_delay(self) -> float:
        """Return the delay between periodic query sends."""
        return PERIODIC_QUERY_DELAY

    def _is_query_response_valid(self, cmd: MessageRequest) -> bool:
        """Return whether the received response belongs to the queried family."""
        if not self.TOSHIBA_SUPPORTED or isinstance(cmd, MessageQueryAppliance):
            return True
        if isinstance(cmd, ToshibaMessageRequest):
            return self._last_response_toshiba is True
        return self._last_response_toshiba is False

    def _should_defer_query(self, _cmd: MessageRequest) -> bool:
        """Return whether a timed-out query should be retried later."""
        return False

    def _defer_query(self, _cmd: MessageRequest) -> None:
        """Record a device-specific deferred query after a repeated timeout."""

    def _power_save_silence_expected(self) -> bool:
        """Return whether all-probe silence is an expected standby state.

        Default False treats an all-probe timeout as a missing protocol: the
        queries are blacklisted, NoSupportedProtocol is raised and logged as a
        fault, and the connect loop tears the socket down and reconnects.

        A subclass whose appliance keeps TCP + auth up but answers no query while
        asleep overrides this to True (issue #307). The silence is then a
        reachable standby: timed-out queries are not blacklisted (so the periodic
        refresh keeps probing), NoSupportedProtocol is not raised (so connect()
        reports success and the socket stays open and available), and the silence
        is logged quietly. The device's own heartbeats keep the read loop alive;
        status recovers on the first reply after it wakes.
        """
        return False

    def build_query_fallback(self) -> list:
        """Build an alternative query family to probe before giving up.

        refresh_status() sends build_query() first. An appliance that answers
        the appliance query and then none of those status queries may simply
        serve a different status family -- the AC BB subprotocol devices are
        one example (issue wuwentao/midea_ac_lan#658, model 223J6397/subtype 1
        answers every BB subprotocol query and times out on all B5 and 0x41
        queries). Before declaring the protocol unsupported, refresh_status()
        probes this list once per connection, so such a device is detected
        instead of being left unavailable until the integration is reloaded.
        Only families with a Toshiba body decoder opt in the Toshiba probe.
        Other families retain their previous behaviour.
        """
        if (
            self.TOSHIBA_SUPPORTED
            and self.manufacturer_code is None
            and not self.toshiba_protocol
        ):
            return self.build_toshiba_query()
        return []

    def build_query_fallback_stages(self) -> list[list]:
        """Return alternative query families in the order they should be probed."""
        fallback = self.build_query_fallback()
        return [fallback] if fallback else []

    def build_init_query(self) -> list:
        """Build one-time queries to run once at connect time.

        refresh_status() sends these after the appliance query and before the
        recurring build_query() status queries. A successful appliance reply can
        set the message protocol version before these probes are built; if the
        appliance query is unsupported, probes still run with the default
        protocol version 0. Their own replies are then processed before the
        status queries are built, so a status query can react to the result
        (e.g. the AC B5 capability probes decoded here). A device normally sends
        these once (their reply never changes); the subclass clears its own
        arming flags when the reply is parsed, and any query that times out is
        either recorded in _unsupported_protocol or deferred by the subclass.
        The subclass may return a follow-up query only after an earlier init
        reply is parsed (e.g. the AC additional-capability probe);
        refresh_status() keeps offering build_init_query() until it is
        exhausted. The base class has none.
        """
        return []

    def reset_init_query(self) -> None:
        """Re-arm the one-time init queries after the socket is closed.

        Called from close_socket() alongside the appliance-query re-arm so a
        reconnected device re-probes from scratch instead of reusing stale
        results. Subclasses that override build_init_query() reset their arming
        flags here. The base class has no init queries, so this is a no-op.
        """

    def process_message(self, msg: bytes) -> dict[str, Any]:
        """Process message."""
        raise NotImplementedError

    def _message_received(self) -> None:
        """Record that a stream read resumed before decoded dispatch.

        The hook runs immediately after ``StreamReader.read()`` returns. Device
        implementations that compare reads with deferred writes must still let
        already-runnable reads execute before constructing a control payload.
        """

    def send_command(self, cmd_type: MessageType, cmd_body: bytearray) -> None:
        """Send command."""
        cmd = MessageQuestCustom(
            self._device_type,
            self._message_protocol_version,
            cmd_type,
            cmd_body,
        )
        try:
            self.build_send(cmd)
        except OSError as e:
            _LOGGER.debug(
                "[%s] send_command failure, %s, cmd_type: %s, cmd_body: %s",
                self._device_id,
                repr(e),
                cmd_type,
                cmd_body.hex(),
            )

    def send_heartbeat(self) -> None:
        """Send heartbeat."""
        if self._tls_enabled:
            if self._tls_codec is None:
                raise SocketException
            # A TLS heartbeat is an empty-bodied MSWifiDatagram of type 0x7B.
            frame = self._tls_codec.encode(b"", MSG_TYPE_HEARTBEAT)
            self.send_message_v2(frame)
            return
        if self._device_protocol_version == ProtocolVersion.V1:
            with self._stream_state_lock:
                session, loop = self._legacy_session, self._stream_loop
            if session is not None:
                # Direct connect() owns a stream loop but has no supervisor.
                if loop is not None:
                    if _running_loop() is loop:
                        self._queue_legacy_keepalive(session)
                    else:
                        with contextlib.suppress(RuntimeError):
                            loop.call_soon_threadsafe(
                                self._queue_legacy_keepalive,
                                session,
                            )
                return
        msg = PacketBuilder(self._device_id, bytearray([0x00])).finalize(msg_type=0)
        self.send_message(msg)

    def _queue_legacy_keepalive(self, session: LegacySession) -> None:
        """Schedule one status query on the loop that owns this V1 legacy session."""
        if self._legacy_session is not session or (
            self._task is not None and not self._is_run
        ):
            return
        now = time.time()
        if now - self._previous_refresh < LEGACY_KEEPALIVE_INTERVAL:
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.create_task(self._queued_refresh(session))
        self._previous_refresh = now

    def register_update(self, update: Callable[[dict[str, Any]], None]) -> None:
        """Register update."""
        self._updates.append(update)

    def unregister_update(self, update: Callable[[dict[str, Any]], None]) -> None:
        """Unregister update."""
        if update in self._updates:
            self._updates.remove(update)

    def update_all(self, status: dict[str, Any]) -> None:
        """Update all."""
        _LOGGER.debug("[%s] Status update: %s", self._device_id, status)
        for update in self._updates:
            update(status)

    def set_available(self, available: bool = True) -> None:
        """Set available value."""
        _LOGGER.debug(
            "[%s] %s device",
            self._device_id,
            "Enabling" if available else "Disabling",
        )
        self._available = available
        status = {"available": available}
        self.update_all(status)

    @deprecated("enable_device is replaced by set_available")
    def enable_device(self, available: bool = True) -> None:
        """Enable device."""
        self.set_available(available)

    async def open(self) -> None:
        """Start the device service task on the running event loop."""
        async with self._lifecycle_lock:
            if not self._is_run:
                self._is_run = True
                # Capture the loop so a write arriving from a Home Assistant
                # executor thread (set_attribute) can be marshalled back onto it.
                self._loop = asyncio.get_running_loop()
                self._task = self._loop.create_task(self._supervise())

    async def close(self) -> None:
        """Stop the device service task and release the connection."""
        async with self._lifecycle_lock:
            if self._is_run:
                self._is_run = False
                # Cancel a refresh queued from message handling before the task,
                # so it cannot resend on a connection we are about to drop.
                await self._cancel_refresh()
                try:
                    if self._task is not None:
                        self._task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await self._task
                finally:
                    # Release the handle and stream even if the supervisor task
                    # exited with an error (e.g. an update callback raised): a
                    # second close() returns early, so this must not be skipped.
                    self._task = None
                    self.close_socket()

    def _should_run(self) -> bool:
        """Return whether the service loop should keep running.

        ``_is_run`` is flipped to False by ``close()``. Reading it through this
        method (instead of the bare attribute) keeps the loop-exit checks
        reachable to static analysis, which would otherwise narrow the
        attribute to True inside the loop.
        """
        return self._is_run

    def queue_refresh(self) -> None:
        """Schedule a status refresh from inside message handling.

        ``process_message`` is synchronous and runs inside the serve loop's
        parse, so a device that wants to re-read state after a control reply
        (e.g. 0x13) cannot await ``refresh_status`` directly. Scheduling it as a
        task runs it on the next loop iteration -- effectively immediately, as
        the serve loop is about to await its next read -- and the refresh lock
        keeps its sends from interleaving with a periodic refresh. A refresh
        already in flight is left to finish rather than stacking a second one.
        """
        loop = self._loop
        if loop is None:
            return
        if _running_loop() is not loop:
            try:
                loop.call_soon_threadsafe(self._queue_refresh_on_loop, loop)
            except RuntimeError:
                # The loop may close between reading _loop and dispatching.
                return
            return
        self._queue_refresh_on_loop(loop)

    def _queue_refresh_on_loop(
        self,
        expected_loop: asyncio.AbstractEventLoop,
    ) -> None:
        """Create one refresh task on the device loop."""
        # Keep the lifecycle and duplicate-task checks on the owning loop.
        # close() clears _is_run, then awaits _cancel_refresh(); a callback
        # delivered during that await must not start untracked socket work.
        if self._loop is not expected_loop or not self._is_run:
            return
        if self._refresh_task is not None and not self._refresh_task.done():
            return
        self._refresh_task = expected_loop.create_task(self._queued_refresh())

    async def _queued_refresh(self, session: LegacySession | None = None) -> None:
        """Run a queued refresh, logging transport errors instead of raising.

        A connection failure here is surfaced (and recovered) by the serve
        loop's own read, so swallow the expected transport exceptions rather
        than letting them escape to the loop's unhandled-task handler.
        """
        try:
            if session is None:
                await self.refresh_status()
            else:
                # A reconnect can supersede a keepalive while another query runs.
                async with self._refresh_lock:
                    if self._legacy_session is session:
                        await self._run_refresh()
        except (OSError, SocketException, NoSupportedProtocol, ResponseException):
            _LOGGER.debug("[%s] Queued refresh failed", self._device_id)

    async def _cancel_refresh(self) -> None:
        """Cancel a queued refresh task if one is pending."""
        task = self._refresh_task
        self._refresh_task = None
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    def close_socket(self) -> None:
        """Close the active stream and re-arm per-connection probe state."""
        self._close_socket()

    def _close_socket(
        self,
        *,
        expected_writer: asyncio.StreamWriter | None = None,
    ) -> bool:
        """Close the expected stream and re-arm per-connection probe state."""
        # Detach the connection first. A synchronous setter may be running in
        # an executor while the loop tears down; it must fail before recording
        # new pending state or scheduling work on this obsolete connection.
        with self._stream_state_lock:
            if expected_writer is not None and self._writer is not expected_writer:
                return False
            loop = self._stream_loop
            writer = self._writer
            self._reader = None
            self._writer = None
            self._stream_loop = None
            self._tls_codec = None
            self._legacy_session = None
            self._legacy_login_pending = False
            # Keep session teardown atomic with endpoint detachment and with
            # authenticate() publishing a newly derived classic-V3 key.
            self._security.reset_8370_session()
            # Invalidate any cloud reply scheduled on the connection being torn
            # down, so it cannot dispatch into the next connection's state.
            self._cloud_send_generation += 1
        try:
            self._finish_socket_close(writer)
        finally:
            self._on_stream_detached(loop)
        return True

    def _on_stream_detached(self, loop: asyncio.AbstractEventLoop | None) -> None:
        """Release device-specific waiters even when close callbacks raise."""

    def _finish_socket_close(self, writer: asyncio.StreamWriter | None) -> None:
        """Reset probe state and close a detached writer."""
        self._unsupported_protocol = []
        # Re-arm the appliance query too. It is cleared in pre_process_message
        # and was never set back, so a reconnected device would skip protocol
        # detection and re-probe with build_query() alone.
        self._appliance_query = True
        # Re-arm one-time init queries (e.g. AC B5 capability probes) so a
        # reconnected device re-probes instead of reusing stale results.
        self.reset_init_query()
        self._buffer = b""
        if writer is not None:
            # close() releases the transport synchronously on the next loop
            # iteration; wait_closed() is not needed for the fd to be freed, and
            # avoiding it keeps this method callable off a cancellation path.
            with contextlib.suppress(OSError):
                writer.close()
            _LOGGER.debug("[%s] Socket closed", self._device_id)
            # Publish the loss so a stale connection cannot leave the device
            # looking available. Guard on _available so one failed reconnect
            # cycle does not emit duplicate unavailable notifications; _is_run
            # keeps an explicit close() (which clears it first) silent.
            if self._is_run and self._available:
                self.set_available(False)

    def set_ip_address(self, ip_address: str) -> None:
        """Set IP address."""
        if self._ip_address != ip_address:
            _LOGGER.debug("[%s] Update IP address to %s", self._device_id, ip_address)
            with self._stream_state_lock:
                self._ip_address = ip_address
            self.close_socket()

    def set_mac(self, mac: str | None) -> None:
        """Set MAC."""
        self._mac = mac or None

    def set_refresh_interval(self, refresh_interval: int) -> None:
        """Set refresh interval."""
        self._refresh_interval = refresh_interval

    async def _check_refresh(self, now: float) -> None:
        if 0 < self._refresh_interval <= now - self._previous_refresh:
            await self.refresh_status()
            self._previous_refresh = now

    def _check_heartbeat(self, now: float) -> None:
        if now - self._previous_heartbeat >= self._heartbeat_interval:
            self.send_heartbeat()
            self._previous_heartbeat = now

    def _mark_cloud_reply(self) -> None:
        """Record that a cloud reply just dispatched (cloud-only liveness).

        Called from ``_run_cloud_send_and_dispatch`` for a current-generation,
        non-abandoned reply. ``_update_cloud_availability`` compares this
        timestamp against the refresh cadence to decide availability.
        """
        self._last_cloud_reply = time.monotonic()

    def _update_cloud_availability(self) -> None:
        """Derive cloud-only availability from how recent the last reply is.

        Cloud-only mode has no socket heartbeat, so a device counts as available
        while a reply arrived within ``CLOUD_STALE_REFRESH_LIMIT`` refresh
        intervals and unavailable once that many intervals pass silent. The
        transition is published only on a change -- mirroring ``close_socket``'s
        dedup -- so a steady state emits no repeated notifications. With refresh
        disabled (``_refresh_interval <= 0``) there is no expected cadence to
        judge staleness against, so availability is left as the initial probe
        set it.
        """
        if self._refresh_interval <= 0:
            return
        fresh = (
            time.monotonic() - self._last_cloud_reply
            < self._refresh_interval * CLOUD_STALE_REFRESH_LIMIT
        )
        if fresh != self._available:
            self.set_available(fresh)

    async def _connect_loop(self) -> None:
        """Retry until connected or stopped, warning once per outage."""
        sleep_time = 0
        while self._writer is None and self._should_run():
            _LOGGER.debug("[%s] Socket is None, try to connect", self._device_id)
            if await self.connect(check_protocol=True):
                if sleep_time:
                    _LOGGER.info("[%s] Connection restored", self._device_id)
                return

            limit = (
                MAX_RECONNECT_SLEEP if self._last_dial_succeeded else MAX_OFFLINE_SLEEP
            )
            log = _LOGGER.debug if sleep_time else _LOGGER.warning
            sleep_time = (
                min(sleep_time * 2, limit) if sleep_time else INITIAL_RECONNECT_SLEEP
            )
            log(
                "[%s] Unable to connect, sleep %s seconds and retry",
                self._device_id,
                sleep_time,
            )
            for _ in range(sleep_time):
                if not self._should_run() or self._writer is not None:
                    break
                await asyncio.sleep(1)

    async def _supervise(self) -> None:
        """Service task brief description.

        1. first/init connection, self._writer is None
            1.1 connect() device loop, pass, enable device
            1.2 auth for v3 device, MUST pass for v3 device
            1.3 init refresh_status, send query and check supported protocol
                1.3.1 the checked probe awaits each reply with QUERY_TIMEOUT
                1.3.2 get response and add timeout query cmd to not supported
                1.3.1 parse read response/status for supported protocol
        2. after device connected, check for heartbeat/refresh_status
        3. job1: check refresh_interval
            3.1 connection should exist
            3.2 send only supported query and refresh status in serve loop read
            3.3 each read is bounded by SOCKET_TIMEOUT
        4. job2: check heartbeat interval
            4.1 connection should exist
            4.2 send heartbeat packet to keep alive

        scenario/bug fix:
        1. a read bounded by SOCKET_TIMEOUT yields the loop instead of busy-waiting
        2. device running and power off become offline, status update
        3. device disconnected and power on, become online, status update
        4. set command call build_send, serve loop reads the reply and refreshes

        Only close() cancels this task; CancelledError (a BaseException) passes
        through every handler below and ends the task, while transient transport
        errors break the inner loop to reconnect.

        A cloud-only device never opens a socket, so it is driven by a dedicated
        supervisor instead of the connect/read loop below.
        """
        if self._cloud_only:
            await self._cloud_supervise()
            return
        # service loop
        while self._is_run:
            # connect loop until device online
            await self._connect_loop()
            if not self._should_run():
                break
            # read timeout counter
            timeout_counter = 0
            start = time.time()
            self._previous_refresh = self._previous_heartbeat = start
            # refresh/read msg loop after connected
            while True:
                try:
                    if not self._reader:
                        _LOGGER.debug("[%s] Socket is none", self._device_id)
                        raise SocketException  # noqa: TRY301
                    now = time.time()
                    # refresh_status only send supported query msg
                    await self._check_refresh(now)
                    self._check_heartbeat(now)
                    # each read is bounded by SOCKET_TIMEOUT
                    msg = await asyncio.wait_for(
                        self._reader.read(STREAM_READ_LIMIT),
                        timeout=SOCKET_TIMEOUT,
                    )
                    if len(msg) == 0:
                        raise ConnectionResetError("Connection closed by peer")  # noqa: TRY301
                    self._message_received()
                    # parse msg and update latest status
                    result = self.parse_message(msg)
                    if result in (
                        MessageResult.SUCCESS,
                        MessageResult.MODULE_REPLY,
                        MessageResult.TIMEOUT,
                    ):
                        timeout_counter = 0
                    if result == MessageResult.ERROR:
                        _LOGGER.debug("[%s] Message 'ERROR' received", self._device_id)
                        self.close_socket()
                        break
                except TimeoutError:
                    timeout_counter += 1
                    if timeout_counter >= RESPONSE_TIMEOUT:
                        _LOGGER.debug("[%s] Heartbeat timed out", self._device_id)
                        self.close_socket()
                        break
                except SocketException:  # refresh_status
                    _LOGGER.debug("[%s] Socket Exception", self._device_id)
                    self.close_socket()
                    break
                except NoSupportedProtocol:
                    # Drop the connection and reconnect, as every other exception
                    # here does. Continuing could never recover: once every
                    # command is in _unsupported_protocol, refresh_status takes
                    # the SKIP branch for all of them and performs NO I/O, so no
                    # transport error can ever be raised to break the loop and
                    # the device stayed stuck until Home Assistant restarted.
                    # close_socket() clears _unsupported_protocol and re-arms
                    # _appliance_query, so the reconnect is a genuine fresh probe
                    # -- the same effect as the user power-cycling the device.
                    _LOGGER.debug("[%s] No Supported protocol", self._device_id)
                    self.close_socket()
                    break
                except ConnectionResetError:  # refresh_status -> build_send exception
                    _LOGGER.debug("[%s] Connection reset by peer", self._device_id)
                    self.close_socket()
                    break
                except OSError:  # refresh_status
                    _LOGGER.debug("[%s] OS error", self._device_id)
                    self.close_socket()
                    break
                except Exception as e:
                    _LOGGER.exception(
                        "[%s] Unexpected error",
                        self._device_id,
                        exc_info=e,
                    )
                    self.close_socket()
                    break

    async def _cloud_probe_protocol(self) -> bool:
        """Probe the protocol over the cloud, retrying with capped backoff.

        There is no socket to open, so there is no ``_connect_loop``: the staged
        probe (``refresh_status(check_protocol=True)``) runs over the cloud
        factory because ``self._reader`` is None and this runs on the device
        loop. Each failed attempt re-arms the per-connection probe state via
        ``close_socket()`` (a no-op on the absent socket) and backs off with the
        same capped exponential cadence as ``_connect_loop``.

        Returns True once the device answers the probe, or False if ``close()``
        stopped the retries first.
        """
        connection_retries = 0
        while self._is_run:
            try:
                await self.refresh_status(check_protocol=True)
            except (NoSupportedProtocol, TimeoutError, SocketException, OSError):
                self.close_socket()
                # With no socket, close_socket() cannot flip availability, so a
                # cloud outage during the (re-)probe would otherwise leave the
                # device "available" forever. Re-derive it from reply freshness
                # each failed attempt: once replies go stale past the limit the
                # device is marked unavailable (gated and dedup'd, and a no-op
                # while refresh is disabled).
                self._update_cloud_availability()
                connection_retries += 1
                sleep_time = min(
                    5 * (2 ** (connection_retries - 1)),
                    MAX_RECONNECT_SLEEP,
                )
                _LOGGER.warning(
                    "[%s][cloud] protocol probe failed, sleep %s seconds and retry",
                    self._device_id,
                    sleep_time,
                )
                for _ in range(sleep_time):
                    if not self._should_run():
                        break
                    await asyncio.sleep(1)
                continue
            return True
        return False

    async def _cloud_supervise(self) -> None:
        """Service task for a cloud-only device (no LAN socket).

        A udp_version>=4 "TLS" device completes the LAN handshake but answers no
        control frame, so there is no socket to open. This mirrors ``_supervise``
        with the connect/read loop replaced by the cloud factory:

        1. Protocol detection (``_cloud_probe_protocol``): the same staged probe
           a LAN connect runs, except ``build_send`` routes each query to the
           cloud and ``_await_query_reply`` waits on the per-send future. Retried
           with backoff until it answers. On success the device is marked
           available.
        2. Periodic refresh: ``_check_refresh`` gates on ``_refresh_interval``
           exactly as the LAN loop does, so cloud polling keeps the same cadence;
           each query's reply is dispatched by its own fire-and-forget cloud
           task. ``_update_cloud_availability`` derives availability from reply
           freshness in place of the socket heartbeat. A transport/protocol
           error re-arms the probe state and loops back to phase 1.

        Only ``close()`` ends this task: the ``CancelledError`` it raises is a
        ``BaseException``, so it passes through the ``Exception`` handlers below
        and unwinds the task, exactly as in ``_supervise``.
        """
        if self._cloud_send_factory is None:
            _LOGGER.error(
                "[%s][cloud] cloud-only run mode requires a cloud send factory; "
                "the device will not start",
                self._device_id,
            )
            return
        # One-off mode marker so a debug log makes it unmistakable that this
        # device is driven over the cloud (not the LAN), and records the cloud
        # timing in effect -- the two behave very differently under latency.
        _LOGGER.debug(
            "[%s][cloud] cloud-only run mode started "
            "(refresh %ss, reply timeout %ss, stale after %sx refresh)",
            self._device_id,
            self._refresh_interval,
            self._query_timeout,
            CLOUD_STALE_REFRESH_LIMIT,
        )
        while self._is_run:
            # Phase 1: probe the protocol (re-armed by close_socket each pass).
            if not await self._cloud_probe_protocol():
                break  # close() stopped the retries
            if not self._should_run():
                break
            # The device answered the probe: it is up.
            self.set_available(True)
            # Phase 2: periodic cloud refresh + reply-driven availability until a
            # transport/protocol error forces a fresh probe.
            self._previous_refresh = time.time()
            while self._is_run:
                try:
                    now = time.time()
                    await self._check_refresh(now)
                    self._update_cloud_availability()
                    await asyncio.sleep(1)
                except (NoSupportedProtocol, SocketException, OSError):
                    _LOGGER.debug(
                        "[%s][cloud] refresh error, re-probing",
                        self._device_id,
                    )
                    self.close_socket()
                    break
                except Exception as e:
                    _LOGGER.exception(
                        "[%s][cloud] unexpected error",
                        self._device_id,
                        exc_info=e,
                    )
                    self.close_socket()
                    break

    def set_attribute(self, attr: str, value: bool | float | str) -> None:
        """Set attribute."""
        raise NotImplementedError

    async def async_set_attribute(
        self,
        attr: str,
        value: bool | float | str,
    ) -> None:
        """Set an attribute from an asyncio caller.

        Device families with an asynchronous transaction override this method;
        the default keeps existing synchronous device implementations intact.
        """
        await asyncio.to_thread(self.set_attribute, attr, value)

    def get_attribute(self, attr: str) -> bool | int | str | list[int] | None:
        """Get attribute."""
        return self._attributes.get(attr)

    def set_customize(self, customize: str) -> None:
        """Set customize."""

    @property
    def attributes(self) -> dict[str, Any]:
        """Attributes."""
        ret = {}
        for status in self._attributes:
            ret[str(status)] = self._attributes[status]
        return ret

    @property
    def toshiba_protocol(self) -> bool:
        """Return whether validated identity or traffic selected Toshiba framing."""
        return self._toshiba_protocol

    def toshiba_wire_device_type(self) -> DeviceType | int:
        """Return the device type written in Toshiba frames."""
        return self._selected_toshiba_wire_type or self.device_type

    def toshiba_wire_device_types(self) -> tuple[DeviceType | int, ...]:
        """Return accepted wire device types while detecting a profile."""
        if self._selected_toshiba_wire_type is not None:
            return (self._selected_toshiba_wire_type,)
        return (self.device_type,)

    def build_toshiba_query(self) -> list[MessageRequest]:
        """Build the common one-byte base query used by most Toshiba families."""
        return [
            ToshibaMessageRequest(
                self.device_type,
                self._message_protocol_version,
                b"\x00",
                wire_device_type=self.toshiba_wire_device_type(),
            ),
        ]

    def process_toshiba_message(self, msg: bytes) -> dict[str, Any] | None:
        """Validate, parse, and atomically select the Toshiba protocol family."""
        if not self.TOSHIBA_SUPPORTED:
            return None
        is_toshiba_frame = msg.startswith(TOSHIBA_FRAME_MAGIC)
        if not self.toshiba_protocol and not is_toshiba_frame:
            self._last_response_toshiba = False
            return None
        frame = None
        selected_wire_type: DeviceType | int | None = None
        for wire_type in self.toshiba_wire_device_types():
            frame = decode_toshiba_frame(
                msg,
                expected_device_type=self.device_type,
                allowed_frame_types=self.TOSHIBA_RESPONSE_FRAME_TYPES,
                wire_device_type=wire_type,
            )
            if frame is not None:
                selected_wire_type = wire_type
                break
        if frame is None:
            self._last_response_toshiba = None
            _LOGGER.debug("[%s] Ignored invalid Toshiba frame", self.device_id)
            return {}
        status = self.process_toshiba_frame(frame)
        if status is None:
            self._last_response_toshiba = None
            _LOGGER.debug(
                "[%s] Ignored unsupported Toshiba body %s",
                self.device_id,
                frame.body.hex(),
            )
            return {}
        self._last_response_toshiba = True
        self._selected_toshiba_wire_type = selected_wire_type
        self._toshiba_protocol = True
        return status

    def process_toshiba_frame(self, frame: ToshibaFrame) -> dict[str, Any] | None:
        """Parse a Toshiba body when the appliance family provides a decoder."""
        raise NotImplementedError

    def reject_toshiba_write(self) -> None:
        """Reject unverified writes while a device uses Toshiba framing."""
        if self.toshiba_protocol:
            raise ValueError("Toshiba device writes require hardware verification")
