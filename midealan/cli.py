"""Midea lan CLI."""

import asyncio
import contextlib
import inspect
import json
import logging
import sys
from argparse import SUPPRESS, ArgumentParser, BooleanOptionalAction, Namespace
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any, NoReturn

import aiohttp
import platformdirs
from colorlog import ColoredFormatter

from midealan.cloud import (
    SUPPORTED_CLOUDS,
    MideaAirCloud,
    MideaCloud,
    get_default_cloud,
    get_midea_cloud,
    get_preset_account_cloud,
    normalize_country_code,
)
from midealan.const import ProtocolVersion
from midealan.device import (
    AuthException,
    MideaDevice,
    NoSupportedProtocol,
    QueryTimeout,
)
from midealan.devices import device_selector
from midealan.diagnostics import ConnectionErrorCode
from midealan.discover import (
    SERIAL_TYPE1_LENGTH,
    SUPPORT_UNSUPPORTED,
    discover,
)
from midealan.exceptions import CloudError, SocketException
from midealan.setup_diagnostics import (
    CloudErrorCode,
    SetupFailure,
    SetupStage,
    capture_connection_errors,
    probe_failure,
    record_connection_error,
    summarize_connection_errors,
)
from midealan.tls import CertBundle
from midealan.version import __version__

_LOGGER = logging.getLogger("cli")

LOG_FORMAT = (
    "%(asctime)s.%(msecs)03d %(levelname)s (%(threadName)s) [%(name)s] %(message)s"
)

SN8_START = 9
SN8_LENGTH = 8
SYNTHETIC_SN_PREFIX_LENGTH = SN8_START
SYNTHETIC_SN_FILL = "0"


_CLOUD_HINT = (
    "Retry discover --cloud-control with your app account to query through the cloud."
)
_ERROR_HINTS: dict[str, str] = {
    CloudErrorCode.TOKEN_UNAVAILABLE: "No matching LAN token/key pair from the cloud. "
    + _CLOUD_HINT,
    CloudErrorCode.TOKEN_INVALID: "Missing or malformed LAN token/key from the cloud.",
    CloudErrorCode.TOKEN_INPUT_INVALID: "Check the supplied LAN token and key format.",
    ConnectionErrorCode.TOKEN_AUTH_FAILED: "Device rejected LAN token authentication. "
    + _CLOUD_HINT,
    ConnectionErrorCode.TOKEN_AUTH_TIMEOUT: "LAN token authentication timed out.",
    ConnectionErrorCode.TOKEN_AUTH_INVALID_RESPONSE: "Invalid token auth response.",
    ConnectionErrorCode.TOKEN_AUTH_VERIFICATION_FAILED: (
        "Could not verify the signature of the LAN token authentication reply."
    ),
    ConnectionErrorCode.LAN_QUERY_TIMEOUT: "The LAN status query timed out.",
    ConnectionErrorCode.LAN_TIMEOUT: "LAN timeout. Check device power and network.",
    ConnectionErrorCode.LAN_UNREACHABLE: "LAN device or network unreachable.",
    ConnectionErrorCode.LAN_CONNECTION_REFUSED: "The LAN connection was refused.",
    ConnectionErrorCode.LAN_CONNECTION_RESET: "The LAN connection was reset.",
    ConnectionErrorCode.LAN_CONNECTION_CLOSED: "LAN connection closed unexpectedly.",
    ConnectionErrorCode.LAN_PROTOCOL_UNSUPPORTED: "No supported LAN protocol found.",
    ConnectionErrorCode.LAN_UNKNOWN_ERROR: "Unknown LAN error. Check connectivity.",
    ConnectionErrorCode.LEGACY_LOGIN_INVALID_RESPONSE: "Invalid legacy login reply.",
    ConnectionErrorCode.TLS_HANDSHAKE_FAILED: "The LAN TLS handshake failed.",
    ConnectionErrorCode.TLS_HANDSHAKE_TIMEOUT: "The LAN TLS handshake timed out.",
    CloudErrorCode.TLS_CERT_UNAVAILABLE: "No LAN TLS certificate is available.",
    CloudErrorCode.TLS_CERT_FAILED: "Could not obtain a LAN TLS certificate.",
    CloudErrorCode.CLOUD_LOGIN_FAILED: "Cloud login failed. Check the app and account.",
    CloudErrorCode.CLOUD_API_ERROR: "The cloud API returned an error.",
    CloudErrorCode.CLOUD_UNAVAILABLE: "Could not reach the cloud service.",
    CloudErrorCode.CLOUD_TIMEOUT: "The cloud request timed out.",
    CloudErrorCode.CLOUD_INVALID_RESPONSE: "The cloud returned an invalid response.",
    CloudErrorCode.DEVICE_NOT_BOUND: "The device is not linked to this cloud account.",
    CloudErrorCode.CLOUD_QUERY_FAILED: "Cloud status query failed. Check the device.",
    CloudErrorCode.CLOUD_QUERY_TIMEOUT: "The cloud status query timed out.",
    CloudErrorCode.CLOUD_CONTROL_UNSUPPORTED: "Cloud control is unsupported.",
    CloudErrorCode.CLOUD_CONTROL_FAILED: "The cloud control request failed.",
    CloudErrorCode.CLOUD_CONTROL_TIMEOUT: "The cloud control request timed out.",
}


def _failure_details(failure: SetupFailure) -> str:
    """Keep diagnostic codes visible even when the hint is unavailable."""
    hint = _ERROR_HINTS.get(failure.code, "Check the reported stage and error code.")
    return (
        f"stage={failure.stage} error={failure.code} method={failure.method} "
        f"api_code={failure.cloud_error_code}. {hint}"
    )


def _query_failure(
    exc: Exception,
    cloud_only: bool,
    method: int | None,
) -> SetupFailure:
    """Distinguish a failed query from an earlier successful authentication."""
    timed_out = isinstance(exc, (TimeoutError, QueryTimeout))
    if cloud_only:
        return SetupFailure(
            SetupStage.CLOUD_QUERY,
            CloudErrorCode.CLOUD_QUERY_TIMEOUT
            if timed_out
            else CloudErrorCode.CLOUD_QUERY_FAILED,
        )
    if timed_out:
        code = ConnectionErrorCode.LAN_QUERY_TIMEOUT
    elif isinstance(exc, NoSupportedProtocol):
        code = ConnectionErrorCode.LAN_PROTOCOL_UNSUPPORTED
    elif isinstance(exc, SocketException):
        code = ConnectionErrorCode.LAN_CONNECTION_CLOSED
    else:
        code = ConnectionErrorCode.LAN_UNKNOWN_ERROR
    return SetupFailure(SetupStage.STATUS_QUERY, code, method)


class MideaCLI:
    """Midea CLI."""

    session: aiohttp.ClientSession
    namespace: Namespace
    # The last successfully logged-in user cloud, captured during key/cert
    # provisioning so discover() can build a cloud transparent-control fallback
    # sender without a second login. None until a user login succeeds.
    _cloud: MideaCloud | None = None
    # One certificate serves every TLS device in a scan; discover() provisions
    # it at most once and caches the result (including a failed None) here.
    _shared_cert_bundle: CertBundle | None = None
    _cert_bundle_loaded: bool = False

    def _has_user_credentials(self) -> bool:
        """Return whether the user supplied their own cloud account.

        Without all three of ``--cloud``, ``--username`` and
        ``--password``, :meth:`_get_cloud` silently falls back to the shared
        preset account, which authenticates but does not list the user's own
        devices.
        """
        return bool(
            self.namespace.cloud_name
            and self.namespace.username
            and self.namespace.password,
        )

    async def _get_cloud(self) -> MideaCloud:
        """Get cloud instance."""
        if not hasattr(self, "session"):
            self.session = aiohttp.ClientSession()

        if not self._has_user_credentials():
            default_cloud = get_preset_account_cloud()
            default_cloud_name = get_default_cloud()
            _LOGGER.info("Using preset account.")
            return get_midea_cloud(
                cloud_name=default_cloud_name,
                session=self.session,
                account=default_cloud["username"],
                password=default_cloud["password"],
            )

        return get_midea_cloud(
            cloud_name=self.namespace.cloud_name,
            session=self.session,
            account=self.namespace.username,
            password=self.namespace.password,
            country_code=getattr(self.namespace, "country_code", None),
        )

    async def _get_keys(
        self,
        device_id: int,
        udp_id: str | None = None,
        *,
        validate: bool = False,
    ) -> AsyncIterator[tuple[int, dict[str, Any]]]:
        """Keep raw bulk lookups compatible. Discovery requests decodable keys."""
        cloud = await self._get_cloud()
        default_keys = await cloud.get_default_keys()
        if not await cloud.login():
            record_connection_error(
                cloud.login_failure,
            )
            _LOGGER.warning(
                "Failed to authenticate to the cloud. Using only default keys.",
            )
        else:
            self._cloud = cloud
            if udp_id:
                async for candidate in cloud.iter_cloud_keys(device_id, udp_id):
                    yield candidate
            else:
                keys = (
                    await cloud.get_cloud_keys(device_id, validate=True)
                    if validate
                    else await cloud.get_cloud_keys(device_id)
                )
                for candidate in keys.items():
                    yield candidate
        for candidate in default_keys.items():
            yield candidate

    async def _get_cert_bundle(self) -> CertBundle | None:
        """Provision a LAN-control certificate for udp_version>=4 devices.

        TLS devices do not use a token/key handshake; they need an app
        certificate fetched from the user's own cloud account. Without user
        credentials the preset account cannot provision one, so return None; the
        caller then skips that device (there is no token fallback for TLS).
        """
        if not self._has_user_credentials():
            _LOGGER.error(
                "This is a TLS (udp_version>=4) device: LAN control needs a "
                "certificate from your cloud account. Re-run with --cloud, "
                "--username and --password.",
            )
            return None
        cloud = await self._get_cloud()
        if not await cloud.login():
            record_connection_error(
                cloud.login_failure,
            )
            _LOGGER.warning("Failed to authenticate to the cloud for cert apply.")
            return None
        # Login succeeded: keep this cloud so discover() can reuse it to build a
        # cloud transparent-control fallback sender (no second login).
        self._cloud = cloud
        return await cloud.apply_cert()

    async def _ensure_cloud_for_control(self) -> bool:
        """Authenticate the cloud once for --cloud-control, else report + abort.

        Cloud-only control drives the device entirely over the cloud with no
        LAN socket, so it needs an authenticated cloud session for the
        transparent-control factory. Returns True when discovery may proceed
        (not cloud-control, or the cloud is newly logged in) and False when a
        required cloud login failed -- the caller must then stop rather than
        silently fall back to a LAN socket a cloud-only device never answers.
        Logging in here also gives a V2/non-V3 device -- whose per-device branch
        never logs in -- a cloud sender under --cloud-control. It runs once per
        discover(), before the per-device loop populates self._cloud, so there
        is no already-authenticated session to reuse here.
        """
        if not getattr(self.namespace, "cloud_control", False):
            return True
        if not self._has_user_credentials():
            _LOGGER.error("Cloud control requires --cloud, --username and --password.")
            return False
        cloud = await self._get_cloud()
        if isinstance(cloud, MideaAirCloud):
            cloud.enable_cloud_control()
        if not await cloud.login():
            failure = cloud.login_failure
            _LOGGER.error(
                "Cloud control requires a cloud login. %s No LAN fallback.",
                _failure_details(failure),
            )
            return False
        self._cloud = cloud
        return True

    async def _resolve_device_keys(
        self,
        device: dict[str, Any],
        *,
        cloud_control: bool,
    ) -> AsyncIterator[tuple[CertBundle | None, int | None, dict[str, Any]]]:
        """Resolve credentials only as the caller requests another LAN probe."""
        empty = {"token": "", "key": ""}
        if cloud_control:
            # Cloud-only control opens no LAN socket and drives the device
            # entirely over the cloud, so it reuses neither the LAN token/key
            # nor the TLS certificate. Probe exactly once with a single
            # empty-credential entry (cloud transport ignores token/key), so one
            # appliance yields one device.
            yield None, None, empty
        elif device.get("sn_encrypted"):
            # TLS (udp_version>=4): provision one certificate for the whole scan
            # (cached, including a failed None) and drive control through it with
            # an empty token/key.
            if not self._cert_bundle_loaded:
                self._shared_cert_bundle = await self._get_cert_bundle()
                self._cert_bundle_loaded = True
            if self._shared_cert_bundle is not None:
                yield self._shared_cert_bundle, None, empty
            else:
                record_connection_error(
                    SetupFailure(
                        SetupStage.TLS_CERT,
                        CloudErrorCode.TLS_CERT_FAILED,
                    ),
                )
        elif device["protocol"] == ProtocolVersion.V3:
            async for method, pair in self._get_keys(
                device["device_id"],
                device.get("udp_id"),
                validate=True,
            ):
                yield None, method, pair
        else:
            yield None, None, empty

    async def discover(self) -> list[MideaDevice]:
        """Discover device information."""
        device_list: list[MideaDevice] = []

        devices = discover(ip_address=self.namespace.host)

        if len(devices) == 0:
            _LOGGER.error("No devices found.")
            return device_list

        # Dump only basic device info from the base class
        _LOGGER.info("Found %d devices.", len(devices))
        # get sn
        if getattr(self.namespace, "get_sn", False):
            _LOGGER.info(
                "Found devices: %s",
                {
                    i: {k: v for k, v in d.items() if k != "udp_id"}
                    for i, d in devices.items()
                },
            )
            for device in devices.values():
                if device.get("sn_encrypted"):
                    _LOGGER.warning(
                        "Device %s (%s) is a TLS device: its serial is "
                        "encrypted on the LAN and cannot be read here. Use the "
                        "cloud-provided serial instead.",
                        device["device_id"],
                        device["ip_address"],
                    )
            return device_list
        # A single certificate serves every TLS device in the scan, so
        # _resolve_device_keys provisions it at most once and caches the result
        # (including a failed None) on these instance attributes; reset them here
        # so a repeat discover() on the same CLI re-provisions rather than
        # reusing a stale bundle.
        self._shared_cert_bundle = None
        self._cert_bundle_loaded = False
        # --cloud-control needs an authenticated cloud session before the
        # per-device loop (see _ensure_cloud_for_control); a required login that
        # fails aborts instead of silently opening a LAN socket a cloud-only
        # device never answers.
        cloud_control = getattr(self.namespace, "cloud_control", False)
        if not await self._ensure_cloud_for_control():
            return device_list
        for device in devices.values():
            # Surface the identity fields discover() already parsed (type,
            # subtype, model, manufacturer code, protocol) so they are in the
            # log/output for direct later use -- e.g. feeding subtype/model to
            # download or setattr -- without a second scan or a cloud round-trip.
            _LOGGER.info(
                "Discovered device %s at %s: type 0x%02x, subtype %s, model %s, "
                "manufacturer_code %s, protocol %s",
                device["device_id"],
                device.get("ip_address"),
                device.get("type", 0),
                device.get("device_subtype"),
                device.get("model"),
                device.get("manufacturer_code"),
                device.get("protocol"),
            )
            # discover() now surfaces devices midealan has no package for so the
            # user can see them (and the reason) in the scan. Those can't be
            # instantiated, so report the reason and move on instead of trying
            # to open a socket to a device we can't drive.
            if device.get("support") == SUPPORT_UNSUPPORTED:
                _LOGGER.warning(
                    "Skipping unsupported device (type 0x%02x) at %s: %s",
                    device.get("type", 0),
                    device.get("ip_address"),
                    device.get("support_reason") or "no device package",
                )
                continue
            with capture_connection_errors() as attempts:
                found = await self._probe_device(device, cloud_control)
            if found is not None:
                device_list.append(found)
                continue
            failure = summarize_connection_errors(attempts)
            _LOGGER.warning("Device setup failed %s", _failure_details(failure))
        return device_list

    async def _probe_device(
        self,
        device: dict[str, Any],
        cloud_control: bool,
    ) -> MideaDevice | None:
        """Stop at the first successful status reply, keeping failures per device."""
        # Resolve the cert bundle and candidate LAN keys for this device
        # (cloud-only, TLS-cert, or plain token/key).
        async for cert_bundle, method, key in self._resolve_device_keys(
            device,
            cloud_control=cloud_control,
        ):
            # When the user is logged in, install a cloud transparent-control
            # coroutine factory bound to this appliance. build_send only uses it
            # when the LAN socket is unavailable, so LAN-reachable devices are
            # unaffected.
            _cloud = self._cloud
            cloud_send_factory = (
                (
                    lambda frame, _id=device["device_id"], _c=_cloud: (
                        _c.send_transparent(
                            _id,
                            frame,
                        )
                    )
                )
                if _cloud is not None
                else None
            )
            # Cloud-only run mode (setattr --cloud-control): drive the device
            # over the cloud factory with no LAN socket. Only meaningful when a
            # cloud factory is installed (user logged in).
            cloud_only = cloud_control and cloud_send_factory is not None
            dev = device_selector(
                name=device["device_id"],
                device_id=device["device_id"],
                device_type=device["type"],
                ip_address=device["ip_address"],
                port=device["port"],
                token=key["token"],
                key=key["key"],
                device_protocol=device["protocol"],
                model=device["model"],
                # Reuse the subtype discover() already decoded instead of 0,
                # so the instantiated device matches the real appliance (and
                # its 0xA0 reply no longer looks like a subtype mismatch).
                subtype=device.get("device_subtype", 0),
                customize="",
                mac=device["mac"],
                serial_number=device["sn"],
                manufacturer_code=f"{device.get('manufacturer_code') or 0:04x}",
                cloud_name=getattr(self.namespace, "cloud_name", None),
                protocol_code=device.get("protocol_code"),
                cert_bundle=cert_bundle,
                cloud_send_factory=cloud_send_factory,
                cloud_only=cloud_only,
            )
            if not cloud_only and not await dev.connect():
                record_connection_error(probe_failure(dev, method))
                continue
            success = False
            try:
                await dev.refresh_status(True)
                success = True
            except (
                AuthException,
                SocketException,
                NoSupportedProtocol,
                OSError,
                CloudError,
            ) as exc:
                record_connection_error(_query_failure(exc, cloud_only, method))
            finally:
                if not success:
                    dev.close_socket()
            if success:
                _LOGGER.info("Found device:\n%s", dev.attributes)
                return dev
        return None

    def message(self) -> None:
        """Load message into device."""
        device_type = int(self.namespace.message[2])

        device = device_selector(
            device_id=0,
            name="",
            device_type=device_type,
            ip_address="192.168.192.168",
            port=6664,
            device_protocol=ProtocolVersion.V2,
            model="0000",
            token="",
            key="",
            subtype=0,
            customize="",
        )

        result = device.process_message(self.namespace.message)

        _LOGGER.info("Parsed message: %s", result)

    def save(self) -> None:
        """Save credentials to config file."""
        data = {
            "username": self.namespace.username,
            "password": self.namespace.password,
            "cloud_name": self.namespace.cloud_name,
            "country_code": self.namespace.country_code,
        }
        json_data = json.dumps(data)
        file = get_config_file_path(not self.namespace.user)
        with file.open(mode="w+", encoding="utf-8") as f:
            f.write(json_data)

    async def _download_device(
        self,
        cloud: MideaCloud,
        device_type: int,
        device_sn: str,
        model_number: int | str | None,
        manufacturer_code: str = "0000",
        *,
        download_plugin: bool = True,
    ) -> None:
        """Download the lua and plugin files for a single device."""
        _LOGGER.debug(
            "Download lua file for %s [%s] %s",
            device_sn,
            hex(device_type),
            model_number,
        )
        # A plain error (no traceback) is the right output for the expected
        # NotImplementedError limitations below, so TRY400 (use
        # logging.exception) does not apply to those handlers.
        try:
            lua = await cloud.download_lua(
                str(Path()),
                device_type,
                device_sn,
                model_number,
                manufacturer_code,
            )
            _LOGGER.info("Downloaded lua file: %s", lua)
        except NotImplementedError:
            # Defensive: every supported cloud now implements lua download
            # (美的美居, SmartHome, and the MideaAirCloud variants), so only the
            # abstract base class reaches here. Without lua there is no point
            # attempting the plugin, so report and stop.
            _LOGGER.error(  # noqa: TRY400
                "The '%s' cloud does not support downloading lua files.",
                self.namespace.cloud_name,
            )
            return
        except Exception:
            _LOGGER.exception(
                "Failed to download lua file for %s [%s].",
                device_sn,
                hex(device_type),
            )
            return

        if not download_plugin:
            _LOGGER.warning(
                "Lua download attempted, but an exact plugin cannot be selected "
                "without the device model (the 8-character SN8/appModel).",
            )
            return

        _LOGGER.debug(
            "Download plugin file for %s [%s]",
            device_sn,
            hex(device_type),
        )
        try:
            plugin = await cloud.download_plugin(str(Path()), device_type, device_sn)
            _LOGGER.info("Downloaded plugin file: %s", plugin)
        except NotImplementedError:
            # The legacy MideaAirCloud backend serves lua files but not plugins,
            # so the lua download above still succeeds; report the plugin gap
            # without discarding the lua result.
            _LOGGER.warning(
                "The '%s' cloud does not support downloading plugin files; "
                "lua file downloaded only.",
                self.namespace.cloud_name,
            )
        except Exception:
            _LOGGER.exception(
                "Failed to download plugin file for %s [%s].",
                device_sn,
                hex(device_type),
            )

    async def _resolve_cloud_serial(
        self,
        cloud: MideaCloud,
        device_id: int,
        device_type: int,
    ) -> tuple[str, int | str | None, str] | None:
        """Resolve (serial, modelNumber, manufacturer_code) from the cloud.

        TLS devices report no usable LAN serial, so the discovery result only
        carries the device id and type. Match the account entry by id first --
        every cloud keys its appliance dict by the same id the discovery reply
        reports (Meiju's ``applianceCode``; ``id`` for SmartHome, MideaAir and
        Toshiba) -- so this pins the exact appliance. Fall back to a unique
        device-type match when the id is absent from the account; if that is
        missing or ambiguous, log an actionable error and return None so the
        caller stops instead of downloading with an empty serial.
        """
        appliances = await cloud.list_appliances(home_id=None) or {}
        if (appliance := appliances.get(device_id)) is not None:
            return (
                appliance["sn"],
                appliance.get("model_number"),
                appliance["manufacturer_code"],
            )
        matches = [a for a in appliances.values() if a["type"] == device_type]
        if len(matches) == 1:
            return (
                matches[0]["sn"],
                matches[0].get("model_number"),
                matches[0]["manufacturer_code"],
            )
        if not matches:
            _LOGGER.error(
                "This device's serial is encrypted on the LAN and no device of "
                "type %s was found in the cloud account; cannot download.",
                hex(device_type),
            )
        else:
            _LOGGER.error(
                "This device's serial is encrypted on the LAN and %d devices of "
                "type %s exist in the cloud account; cannot pick one. Re-run with "
                "--sn instead of --host to choose the serial explicitly.",
                len(matches),
                hex(device_type),
            )
        return None

    async def _download_by_host(self, cloud: MideaCloud) -> None:
        """Download for the single device discovered at ``--host``.

        The device type and serial come from the LAN discovery reply, except
        for TLS devices whose serial is PBKDF2-encrypted and so resolved from
        the cloud account instead (see :meth:`_resolve_cloud_serial`).
        """
        devices = discover(ip_address=self.namespace.host)
        if len(devices) == 0:
            _LOGGER.error("No devices found.")
            return
        _, device = devices.popitem()
        device_sn = device["sn"]
        model_number = device.get("device_subtype")
        manufacturer_code = f"{device.get('manufacturer_code', 0):04x}"
        # TLS (udp_version >= 4) devices expose no usable LAN serial/model: the
        # bytes are PBKDF2-encrypted, so discover() returns them empty and flags
        # the result. Resolve a real serial from the cloud account before
        # downloading, otherwise both cloud methods receive an empty serial and
        # derive an empty model.
        if device.get("sn_encrypted"):
            # The serial can only come from the user's own cloud account; the
            # preset fallback account does not list their devices. Stop with
            # guidance rather than querying an account that cannot contain this
            # device.
            if not self._has_user_credentials():
                _LOGGER.error(
                    "This device's serial is encrypted on the LAN and can only "
                    "be resolved from your cloud account. Re-run with "
                    "--cloud, --username and --password so the serial can "
                    "be fetched from the cloud.",
                )
                return
            resolved = await self._resolve_cloud_serial(
                cloud,
                device["device_id"],
                device["type"],
            )
            if resolved is None:
                return
            device_sn, model_number, manufacturer_code = resolved
        await self._download_device(
            cloud,
            device["type"],
            device_sn,
            model_number,
            manufacturer_code,
        )

    @staticmethod
    def _synthetic_serial(device_type: int, device_model: str | None) -> str:
        """Build the SN-shaped lookup key expected by Midea cloud APIs.

        The cloud reads the appliance model (SN8/appModel) from bytes 9..16 of
        the serial. The remaining serial bytes are not part of lua/plugin
        selection, but the API still validates the complete 32-character
        shape, so fill them deterministically when the real serial is unknown.
        """
        model = device_model or SYNTHETIC_SN_FILL * SN8_LENGTH
        prefix = f"0000{device_type:02X}000"
        suffix = SYNTHETIC_SN_FILL * (
            SERIAL_TYPE1_LENGTH - SYNTHETIC_SN_PREFIX_LENGTH - SN8_LENGTH
        )
        return f"{prefix}{model}{suffix}"

    async def _download_by_identity(self, cloud: MideaCloud) -> None:
        """Download with an explicit type plus model and/or subtype."""
        if not self.namespace.device_type:
            _LOGGER.error(
                "--type is required when downloading without --host or --sn.",
            )
            return
        device_type = int.from_bytes(self.namespace.device_type)
        device_model = self.namespace.device_model
        if device_model is not None and len(device_model) != SN8_LENGTH:
            _LOGGER.error(
                "--model must be the 8-character SN8/appModel value.",
            )
            return
        device_sn = self._synthetic_serial(device_type, device_model)
        await self._download_device(
            cloud,
            device_type,
            device_sn,
            self.namespace.device_subtype,
            download_plugin=device_model is not None,
        )

    async def _download_by_sn(self, cloud: MideaCloud, device_sn: str) -> None:
        """Download for a single serial number.

        Device type is resolved with the following precedence, chosen to keep
        the legacy behavior intact while fixing device types the serial number
        cannot express:

        1. an explicit ``--type`` argument;
        2. the device's entry in the cloud account -- authoritative, and needed
           because some serials (e.g. air conditioners) carry ``00`` where the
           type byte would be;
        3. parsing the serial number itself -- the legacy fallback, which keeps
           download-by-SN working for devices absent from the account.
        """
        # 1. explicit device type: legacy path, no cloud account lookup needed
        if self.namespace.device_type:
            device_type = int.from_bytes(self.namespace.device_type)
            await self._download_device(
                cloud,
                device_type,
                device_sn,
                self.namespace.device_subtype,
            )
            return

        # 2. resolve type/subtype from the cloud account (fixes AC-style serials)
        appliances = await cloud.list_appliances(home_id=None) or {}
        appliance = next(
            (a for a in appliances.values() if a["sn"] == device_sn),
            None,
        )
        if appliance is not None:
            await self._download_device(
                cloud,
                appliance["type"],
                device_sn,
                (
                    self.namespace.device_subtype
                    if self.namespace.device_subtype is not None
                    else appliance.get("model_number")
                ),
                appliance["manufacturer_code"],
            )
            return

        # 3. legacy fallback: derive the type from the serial number
        device_type = 0
        if len(device_sn) == SERIAL_TYPE1_LENGTH:
            with contextlib.suppress(ValueError):
                device_type = int.from_bytes(bytes.fromhex(device_sn[4:6]))
        await self._download_device(
            cloud,
            device_type,
            device_sn,
            self.namespace.device_subtype,
        )

    async def download(self) -> None:
        """Download lua and plugin files from the cloud.

        The target device(s) are resolved in one of four ways:

        * ``--host``: discover the device on the LAN; its type, model, and
          subtype come from the discovery reply.
        * ``--sn``: download a single device by serial number (see
          :meth:`_download_by_sn` for how the device type is resolved).
        * ``--type`` with model/subtype metadata: synthesize the lookup
          serial shape without requiring the real serial.
        * no identity arguments: download every device in the cloud account.
        """
        cloud = await self._get_cloud()
        _LOGGER.debug("Try to authenticate to the cloud.")
        if not await cloud.login():
            _LOGGER.error("Failed to authenticate to the cloud.")
            return

        # download with host ip: LAN discovery provides the device type
        if self.namespace.host:
            await self._download_by_host(cloud)
            return

        # download with SN
        if self.namespace.device_sn:
            await self._download_by_sn(cloud, str(self.namespace.device_sn))
            return

        # explicit identity without a complete serial: synthesize only the SN
        # shape the cloud validates. Lua matching uses type + modelNumber
        # (subtype) and/or the SN8 at serial positions 9..16; plugin matching
        # uses type + SN8.
        if (
            self.namespace.device_type
            or self.namespace.device_model is not None
            or self.namespace.device_subtype is not None
        ):
            await self._download_by_identity(cloud)
            return

        # no host and no SN: download every device in the cloud account
        appliances = await cloud.list_appliances(home_id=None) or {}
        if not appliances:
            _LOGGER.error("No devices found in the cloud account.")
            return
        _LOGGER.info("Found %d device(s) in the cloud account.", len(appliances))
        for appliance in appliances.values():
            await self._download_device(
                cloud,
                appliance["type"],
                appliance["sn"],
                appliance.get("model_number"),
                appliance["manufacturer_code"],
            )

    async def info(self) -> None:
        """Print the cloud account appliances grouped by home (group).

        Logs in to the cloud account and lists every appliance under the home
        it belongs to, so an account with several homes shows each home's
        devices beneath its own header instead of merged into one flat list.
        For each device it prints the fields that identify and locate it: name,
        device type, model, sn8, Wi-Fi module version, and online state. The
        Wi-Fi version is only returned by the Meiju cloud's per-device info
        endpoint; other clouds fall back to the list entry, which does not carry
        it.
        """
        cloud = await self._get_cloud()
        _LOGGER.debug("Try to authenticate to the cloud.")
        if not await cloud.login():
            _LOGGER.error("Failed to authenticate to the cloud.")
            return

        # Appliances are scoped to a home (group): list_home() returns every
        # home keyed by its id, and list_appliances(home_id) filters to one
        # home. Iterate per home so a multi-home account keeps its devices
        # grouped instead of flattening them into a single list that discards
        # which home each device belongs to. Clouds with no real home concept
        # return one synthetic home, so they still print a single group.
        homes = await cloud.list_home() or {}
        total = 0
        for home_id, home_name in homes.items():
            total += await self._print_home_appliances(cloud, home_id, home_name)
        if total == 0:
            _LOGGER.error("No devices found in the cloud account.")
            return
        _LOGGER.info(
            "Found %d device(s) across %d home(s) in the cloud account.",
            total,
            len(homes),
        )

    async def _print_home_appliances(
        self,
        cloud: MideaCloud,
        home_id: int,
        home_name: object,
    ) -> int:
        """List and print one home's appliances; return the device count.

        Prints a header line for the home followed by one indented line per
        device. The home header is emitted even when the home is empty so the
        account's full home layout stays visible.
        """
        appliances = await cloud.list_appliances(home_id=str(home_id)) or {}
        _LOGGER.info("Home %s (%s): %d device(s)", home_id, home_name, len(appliances))
        for device_id, appliance in appliances.items():
            # get_device_info returns a richer per-device record (including the
            # Wi-Fi module version on Meiju); fall back to the list entry when
            # the cloud has no dedicated info endpoint or the lookup fails.
            device_info = await cloud.get_device_info(device_id) or appliance
            _LOGGER.info(
                "  Device %s: name %s, type 0x%02X, model %s, sn8 %s, "
                "wifi_version %s, online %s",
                device_id,
                device_info.get("name"),
                device_info.get("type", 0),
                device_info.get("model"),
                device_info.get("sn8"),
                device_info.get("wifi_version"),
                device_info.get("online"),
            )
        return len(appliances)

    async def set_attribute(self) -> None:
        """Set attribute for device."""
        device_list = await self.discover()
        try:
            if len(device_list) != 1:
                return

            device = device_list[0]
            # Derive the run mode from the discovered device, not the raw
            # --cloud-control flag: discover() yields a cloud-only device only
            # when a cloud login succeeded, so this never opens a cloud path for
            # a device that fell back to the LAN (or vice versa).
            if device.cloud_only:
                # Start the service task so cloud sends use this event loop.
                await device.open()
            _LOGGER.info(
                "Setting attribute %s for %s [%s]",
                self.namespace.attribute,
                device.device_id,
                device.device_type,
            )
            await device.async_set_attribute(
                self.namespace.attribute,
                self._cast_attr_value(),
            )
            await device_list[0].refresh_status(True)
            _LOGGER.info("New device status:\n%s", device_list[0].attributes)
        finally:
            for dev in device_list:
                if dev.cloud_only:
                    # close() cancels the cloud supervisor started by open();
                    # it also closes the (absent) socket.
                    await dev.close()
                else:
                    dev.close_socket()

    def _cast_attr_value(self) -> int | bool | str:
        if self.namespace.attr_type == "bool":
            return self.namespace.value not in ["false", "False", "0", ""]
        if self.namespace.attr_type == "int":
            return int(self.namespace.value)
        return str(self.namespace.value)

    def run(self, namespace: Namespace) -> None:
        """Do setup logging, validate args and execute the desired function."""
        self.namespace = namespace
        # Configure logging
        if self.namespace.debug:
            logging.basicConfig(level=logging.DEBUG)
            # Keep httpx as info level
            logging.getLogger("asyncio").setLevel(logging.INFO)
            logging.getLogger("charset_normalizer").setLevel(logging.INFO)
        else:
            logging.basicConfig(level=logging.INFO)
            # Set httpx to warning level
            logging.getLogger("asyncio").setLevel(logging.WARNING)
            logging.getLogger("charset_normalizer").setLevel(logging.WARNING)

        fmt = LOG_FORMAT
        colorfmt = f"%(log_color)s{fmt}%(reset)s"
        logging.getLogger().handlers[0].setFormatter(
            ColoredFormatter(
                colorfmt,
                datefmt="%Y-%m-%d %H:%M:%S",
                reset=True,
                log_colors={
                    "DEBUG": "cyan",
                    "INFO": "green",
                    "WARNING": "yellow",
                    "ERROR": "red",
                    "CRITICAL": "red",
                },
            ),
        )

        with contextlib.suppress(KeyboardInterrupt):
            if inspect.iscoroutinefunction(self.namespace.func):
                asyncio.run(self.namespace.func())
            else:
                self.namespace.func()

        if hasattr(self, "session") and self.session:
            asyncio.run(self.session.close())


def get_config_file_path(relative: bool = False) -> Path:
    """Get the config file path."""
    local_path = Path("midea-lan.json")
    if relative or local_path.exists():
        return local_path
    return platformdirs.user_config_path(appname="midea-lan").joinpath(
        "midea-lan.json",
    )


def main() -> NoReturn:
    """Launch main entry."""
    cli = MideaCLI()
    # Define the main parser to select subcommands
    parser = ArgumentParser(description="Command line utility for midea-lan.")
    parser.add_argument(
        "-v",
        "--version",
        action="version",
        version=f"midea-lan version: {__version__}",
    )
    subparsers = parser.add_subparsers(title="Command", dest="command", required=True)

    # Define some common arguments
    common_parser = ArgumentParser(add_help=False)
    common_parser.add_argument(
        "-d",
        "--debug",
        help="Enable debug logging.",
        action="store_true",
    )
    common_parser.add_argument(
        "--username",
        "-u",
        type=str,
        help="Set cloud username",
    )
    common_parser.add_argument(
        "--password",
        "-p",
        type=str,
        help="Set cloud password",
    )
    common_parser.add_argument(
        "--cloud",
        "-cn",
        dest="cloud_name",
        type=str,
        help="Set Cloud name",
        choices=SUPPORTED_CLOUDS.keys(),
    )
    common_parser.add_argument(
        "--cloud-name",
        dest="cloud_name",
        type=str,
        help=SUPPRESS,
        choices=SUPPORTED_CLOUDS.keys(),
    )
    common_parser.add_argument(
        "--country-code",
        metavar="CODE",
        help="SmartHome/TSmartLife account region fallback: two-letter app country "
        "code (e.g. TR) or auto (default, overrides a saved country)",
    )

    # Setup discover parser
    discover_parser = subparsers.add_parser(
        "discover",
        description="Discover device(s) on the local network.",
        parents=[common_parser],
    )
    discover_parser.add_argument(
        "--host",
        help="Hostname or IP address of a single device to discover.",
        default=None,
    )
    discover_parser.add_argument(
        "--get_sn",
        help="Get device SN with host ip.",
        default=False,
        action=BooleanOptionalAction,
    )
    discover_parser.add_argument(
        "--cloud-control",
        action="store_true",
        help=(
            "Discover devices on the LAN, then query their status through the cloud "
            "using your app account."
        ),
    )
    discover_parser.set_defaults(func=cli.discover)

    decode_msg_parser = subparsers.add_parser(
        "decode",
        description="Decode a message received to a device.",
        parents=[common_parser],
    )
    decode_msg_parser.add_argument(
        "message",
        help="Received message",
        type=bytes.fromhex,
    )
    decode_msg_parser.set_defaults(func=cli.message)

    save_parser = subparsers.add_parser(
        "save",
        description="Save config file with cloud parameters.",
        parents=[common_parser],
    )
    save_parser.add_argument(
        "--user",
        help="Save config file in your user config folder.",
        action="store_true",
    )
    save_parser.set_defaults(func=cli.save)

    download_parser = subparsers.add_parser(
        "download",
        description="Download lua scripts and plugins from cloud.",
        parents=[common_parser],
    )
    download_parser.add_argument(
        "--type",
        dest="device_type",
        help="Hexadecimal device type.",
        type=bytes.fromhex,
    )
    download_parser.add_argument(
        "--device-type",
        dest="device_type",
        help=SUPPRESS,
        type=bytes.fromhex,
    )
    download_parser.add_argument(
        "--sn",
        dest="device_sn",
        help="Complete device serial number.",
    )
    download_parser.add_argument(
        "--device-sn",
        dest="device_sn",
        help=SUPPRESS,
    )
    download_parser.add_argument(
        "--model",
        dest="device_model",
        help="8-character device SN8/appModel (a full SN is not required).",
    )
    download_parser.add_argument(
        "--device-model",
        dest="device_model",
        help=SUPPRESS,
    )
    download_parser.add_argument(
        "--subtype",
        dest="device_subtype",
        help="Device subtype/cloud modelNumber.",
    )
    download_parser.add_argument(
        "--device-subtype",
        "--model-number",
        dest="device_subtype",
        help=SUPPRESS,
    )
    download_parser.add_argument(
        "--host",
        help="IP Address of the device.",
    )
    download_parser.set_defaults(func=cli.download)

    info_parser = subparsers.add_parser(
        "info",
        description="List cloud account appliances and their basic info.",
        parents=[common_parser],
    )
    info_parser.set_defaults(func=cli.info)

    attribute_parser = subparsers.add_parser(
        "setattr",
        description="Set device attribute after discover.",
        parents=[common_parser],
    )
    attribute_parser.add_argument(
        "host",
        help="Hostname or IP address of a single device.",
        default=None,
    )
    attribute_parser.add_argument(
        "attribute",
        help="Attribute name.",
        default=None,
    )
    attribute_parser.add_argument(
        "value",
        help="Attribute value.",
        default=None,
    )
    attribute_parser.add_argument(
        "--attr-type",
        help="Attribute type.",
        type=str,
        default="int",
        choices=["bool", "int", "str"],
    )
    attribute_parser.add_argument(
        "--cloud-control",
        help=(
            "Drive the device entirely over the Midea cloud (no LAN socket). "
            "Requires a logged-in account; use for udp_version>=4 'TLS' "
            "devices whose LAN data channel never answers."
        ),
        action="store_true",
    )
    attribute_parser.set_defaults(func=cli.set_attribute)

    config = get_config_file_path()
    namespace = parser.parse_args()
    if config.exists():
        with config.open(encoding="utf-8") as f:
            config_data = json.load(f)
            for key, value in config_data.items():
                if not getattr(namespace, key):
                    setattr(namespace, key, value)

    # Resolve explicit "auto" after merging so it overrides a saved country.
    try:
        namespace.country_code = normalize_country_code(namespace.country_code)
    except (AttributeError, ValueError):
        parser.error(
            "--country-code expects auto or a supported two-letter app country code",
        )

    # Run with args
    cli.run(namespace)
    sys.exit(0)


if __name__ == "__main__":
    main()
