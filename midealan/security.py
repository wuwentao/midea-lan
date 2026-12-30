"""Midea lan security."""

import hmac
from enum import IntEnum
from hashlib import md5, sha256
from typing import Any, cast
from urllib.parse import unquote_plus, urlencode, urlparse

from Crypto.Cipher import AES
from Crypto.Random import get_random_bytes
from Crypto.Util.Padding import pad, unpad
from Crypto.Util.strxor import strxor

from .const import MAX_DOUBLE_BYTE_VALUE
from .exceptions import (
    CannotAuthenticate,
    DataSignDoesntMatch,
    DataSignWrongType,
    DataUnexpectedLength,
    MessageWrongFormat,
)

Buffer = bytes | bytearray | memoryview  # alias from Crypto.Cipher.AES

HEADER_8370_1ST_BYTE = 0x83
HEADER_8370_2ND_BYTE = 0x70
HEADER_8370_4TH_BYTE = 0x20
MIN_DECODE_8370_DATA_LENGTH = 6
COUNTER_8370_LENGTH = 2
SIGNATURE_8370_LENGTH = 32
AES_BLOCK_SIZE = AES.block_size
AES_BLOCK_MASK = AES_BLOCK_SIZE - 1
MSGTYPE_HANDSHAKE_REQUEST = 0x0
MSGTYPE_HANDSHAKE_RESPONSE = 0x1
MSGTYPE_ENCRYPTED_RESPONSE = 0x3
MSGTYPE_ENCRYPTED_REQUEST = 0x6
MSGTYPE_PLAINTEXT = 0xF
TCP_KEY_RESPONSE_LENGTH = 64
AES_KEY_LENGTH = 16
# luaGetCbc derives a 16-byte key and 16-byte IV from a sha256 hex digest:
# key = digest[:AES_KEY_LENGTH], iv = digest[AES_KEY_LENGTH:LUA_CBC_IV_END].
LUA_CBC_IV_END = 32


class UdpIdMethod(IntEnum):
    """Udp Id format method."""

    REVERSED_BIG = 0
    BIG = 1
    LITTLE = 2


class CloudSecurity:
    """Cloud security."""

    def __init__(
        self,
        login_key: str,
        iot_key: str | None,
        hmac_key: str | None,
        fixed_key: int | None = None,
        fixed_iv: int | None = None,
    ) -> None:
        """Initialize cloud security."""
        self._login_key = login_key
        self._iot_key = iot_key
        self._hmac_key = hmac_key
        self._aes_key: bytes
        self._aes_iv: bytes
        self._fixed_key = format(fixed_key, "x").encode("ascii") if fixed_key else None
        self._fixed_iv = format(fixed_iv, "x").encode("ascii") if fixed_iv else None

    @property
    def session_key(self) -> bytes | None:
        """Return the per-session AES key, or ``None`` before login.

        The key is set by :meth:`set_aes_keys` during login; for first-party
        OBM accounts it doubles as the ECB key that decrypts the AP private key
        value (MSmartPrivateKeyVerify's non-open path).
        """
        return getattr(self, "_aes_key", None)

    def sign(self, url: str, data: dict[str, Any] | str, random: str) -> str | None:  # noqa: ARG002
        """Sign cloud data."""
        msg: str = self._iot_key or ""
        msg += str(data)
        msg += random
        if not self._hmac_key:
            return None
        sign = hmac.new(self._hmac_key.encode("ascii"), msg.encode("ascii"), sha256)
        return sign.hexdigest()

    def encrypt_password(self, login_id: str, data: str) -> str:
        """Encrypt password.

        ``data`` is the user account password and may contain non-ASCII
        characters, so it is encoded as UTF-8. For ASCII-only passwords UTF-8
        produces identical bytes, keeping the resulting hash backward
        compatible.
        """
        m = sha256()
        m.update(data.encode("utf-8"))
        login_hash = login_id + m.hexdigest() + self._login_key
        m = sha256()
        m.update(login_hash.encode("utf-8"))
        return m.hexdigest()

    def encrypt_iam_password(self, login_id: str, data: str) -> str:
        """Encrypt IAM password."""
        raise NotImplementedError

    @staticmethod
    def get_deviceid(username: str) -> str:
        """Get device ID."""
        return sha256(f"Hello, {username}!".encode("ascii")).hexdigest()[:16]

    @staticmethod
    def get_udp_id(appliance_id: int, method: int = 0) -> str | None:
        """Get udp id."""
        if method == UdpIdMethod.REVERSED_BIG:
            bytes_id = bytes(reversed(appliance_id.to_bytes(8, "big")))
        elif method == UdpIdMethod.BIG:
            bytes_id = appliance_id.to_bytes(6, "big")
        elif method == UdpIdMethod.LITTLE:
            bytes_id = appliance_id.to_bytes(6, "little")
        else:
            return None
        data = bytearray(sha256(bytes_id).digest())
        for i in range(16):
            data[i] ^= data[i + 16]
        return data[0:16].hex()

    def set_aes_keys(self, key: bytes | str, iv: bytes | str) -> None:
        """Set AES keys."""
        if isinstance(key, str):
            key = key.encode("ascii")
        if isinstance(iv, str):
            iv = iv.encode("ascii")
        self._aes_key = key
        self._aes_iv = iv

    def aes_encrypt_with_fixed_key(self, data: bytes) -> bytes:
        """Encrypt AES with fixed key."""
        return self.aes_encrypt(data, self._fixed_key, self._fixed_iv)

    def aes_decrypt_with_fixed_key(self, data: str) -> str:
        """Decrypt AES with fixed key."""
        return self.aes_decrypt(data, self._fixed_key, self._fixed_iv)

    def aes_encrypt(
        self,
        data: str | bytes,
        key: bytes | None = None,
        iv: bytes | None = None,
    ) -> bytes:
        """Encrypt AES."""
        if len(data) == 0:
            return b""
        if key is not None:
            aes_key = key
            aes_iv = iv
        else:
            aes_key = self._aes_key
            aes_iv = self._aes_iv
        if aes_key is None:
            raise ValueError("Encrypt need a key")
        if isinstance(data, str):
            data = bytes.fromhex(data)
        if aes_iv is None or aes_iv == b"0":  # ECB
            return AES.new(aes_key, AES.MODE_ECB).encrypt(pad(data, AES.block_size))
        # CBC
        return AES.new(aes_key, AES.MODE_CBC, iv=aes_iv).encrypt(
            pad(data, AES.block_size),
        )

    def aes_decrypt_bytes(
        self,
        data: str | bytes,
        key: bytes | None = None,
        iv: bytes | None = None,
    ) -> bytes:
        """Decrypt AES and return raw bytes."""
        if len(data) == 0:
            return b""
        if key is not None:
            aes_key = key
            aes_iv = iv
        else:
            aes_key = self._aes_key
            aes_iv = self._aes_iv
        if aes_key is None:
            raise ValueError("Encrypt need a key")
        if isinstance(data, str):
            data = bytes.fromhex(data)
        if aes_iv is None or aes_iv == b"0":  # ECB
            return unpad(
                AES.new(aes_key, AES.MODE_ECB).decrypt(data),
                AES.block_size,
            )
        return unpad(
            AES.new(aes_key, AES.MODE_CBC, iv=aes_iv).decrypt(data),
            AES.block_size,
        )

    def aes_decrypt(
        self,
        data: str | bytes,
        key: bytes | None = None,
        iv: bytes | None = None,
    ) -> str:
        """Decrypt AES."""
        return self.aes_decrypt_bytes(data, key, iv).decode()


class MeijuCloudSecurity(CloudSecurity):
    """Meiju Cloud Security."""

    def __init__(self, login_key: str, iot_key: str, hmac_key: str) -> None:
        """Initialize Meiju Cloud security."""
        super().__init__(login_key, iot_key, hmac_key, 10864842703515613082)

    def encrypt_iam_password(self, login_id: str, data: str) -> str:  # noqa: ARG002
        """Encrypt IAM password.

        ``data`` is the user account password and may contain non-ASCII
        characters, so it is encoded as UTF-8. For ASCII-only passwords UTF-8
        produces identical bytes, keeping the resulting hash backward
        compatible.
        """
        md = md5()
        md.update(data.encode("utf-8"))
        md_second = md5()
        md_second.update(md.hexdigest().encode("utf-8"))
        return md_second.hexdigest()


def _iam_digest(login_id: str, data: str, login_key: str) -> str:
    """Compute the IAM login field shared by SmartHome and Toshiba Iolife."""
    first = md5(data.encode(), usedforsecurity=False).hexdigest()
    second = md5(first.encode(), usedforsecurity=False).hexdigest()
    return sha256((login_id + second + login_key).encode()).hexdigest()


class MSmartCloudSecurity(CloudSecurity):
    """MSmart Cloud Security."""

    def __init__(self, login_key: str, iot_key: str, hmac_key: str) -> None:
        """Initialize MSmart Cloud Security."""
        super().__init__(
            login_key,
            iot_key,
            hmac_key,
            13101328926877700970,
            16429062708050928556,
        )

    def encrypt_account(self, account: str) -> str:
        """Encrypt the account name for the account-routing endpoint.

        The endpoint expects the account name AES-CBC encrypted with a key and
        IV derived from ``sha256(app_key)``: key = ``sha256(app_key)[:16]`` and
        IV = ``sha256(app_key)[16:32]`` (hex digest sliced as ASCII), where
        ``app_key`` is this security object's login key. These vectors are
        app-key-derived and independent of the per-session keys that
        :meth:`set_aes_keys` installs later.
        """
        key_digest = sha256(self._login_key.encode("ascii")).hexdigest()
        return self.aes_encrypt(
            account.encode("utf-8"),
            key_digest[:AES_KEY_LENGTH].encode("ascii"),
            key_digest[AES_KEY_LENGTH:LUA_CBC_IV_END].encode("ascii"),
        ).hex()

    def encrypt_iam_password(self, login_id: str, data: str) -> str:
        """Encrypt IAM password.

        ``data`` is the user account password and may contain non-ASCII
        characters, so it is encoded as UTF-8. For ASCII-only passwords UTF-8
        produces identical bytes, keeping the resulting hash backward
        compatible.
        """
        return _iam_digest(login_id, data, self._login_key)

    def set_aes_keys(
        self,
        encrypted_key: str | bytes,
        encrypted_iv: str | bytes,
    ) -> None:
        """Set AES keys."""
        key_digest = sha256(self._login_key.encode("ascii")).hexdigest()
        tmp_key = key_digest[:16].encode("ascii")
        tmp_iv = key_digest[16:32].encode("ascii")
        self._aes_key = self.aes_decrypt(encrypted_key, tmp_key, tmp_iv).encode("ascii")
        self._aes_iv = self.aes_decrypt(encrypted_iv, tmp_key, tmp_iv).encode("ascii")


class MideaAirSecurity(CloudSecurity):
    """Midea Air Security."""

    def __init__(self, login_key: str) -> None:
        """Initialize Midea Air Security."""
        super().__init__(login_key, None, None)

    def sign(self, url: str, data: dict[str, Any] | str, random: str) -> str:  # noqa: ARG002
        """Sign Midea Air."""
        if isinstance(data, str):
            raise DataSignWrongType
        payload = unquote_plus(urlencode(sorted(data.items(), key=lambda x: x[0])))
        sha = sha256()
        sha.update((urlparse(url).path + payload + self._login_key).encode("ascii"))
        return sha.hexdigest()

    def relay_keys(
        self,
        token: str,
        random_data: str | None,
        *,
        modern: bool,
    ) -> tuple[bytes, bytes | None]:
        """Unwrap the session material with the login endpoint's key format."""
        digest = (
            sha256(self._login_key.encode()).hexdigest()
            if modern
            else md5(self._login_key.encode(), usedforsecurity=False).hexdigest()
        )
        key = digest[:AES_KEY_LENGTH].encode()
        iv = digest[AES_KEY_LENGTH:LUA_CBC_IV_END].encode() if modern else None
        session_key = self.aes_decrypt_bytes(token, key, iv)
        session_iv = (
            self.aes_decrypt_bytes(random_data, key, iv) if random_data else None
        )
        if len(session_key) != AES_KEY_LENGTH or (
            session_iv is not None and len(session_iv) != AES_KEY_LENGTH
        ):
            msg = "Invalid relay session material"
            raise ValueError(msg)
        return session_key, session_iv

    def decrypt_appliance_lua_cbc(self, data: str) -> str:
        """Decrypt an appliance lua file served by the ``luaGetCbc`` endpoint.

        The current NetHome Plus / Midea Air apps request lua files from
        ``/v1/appliance/protocol/lua/luaGetCbc`` and serve them as a
        hex-encoded AES-128-CBC blob. Both key and IV are derived from
        ``sha256(app_key)``: ``key = sha256(app_key)[:16]`` and
        ``iv = sha256(app_key)[16:32]`` (hex digest sliced as ASCII), where
        ``app_key`` is this security object's login key.
        """
        digest = sha256(self._login_key.encode("ascii")).hexdigest()
        key = digest[:AES_KEY_LENGTH].encode("ascii")
        iv = digest[AES_KEY_LENGTH:LUA_CBC_IV_END].encode("ascii")
        return unpad(
            AES.new(key, AES.MODE_CBC, iv=iv).decrypt(bytes.fromhex(data)),
            AES.block_size,
        ).decode()

    def decrypt_appliance_lua(self, data: str) -> str:
        """Decrypt a legacy appliance lua file.

        Unlike the Meiju/SmartHome clouds, the legacy ``luaGet`` endpoint
        serves lua files as a hex-encoded AES-128-ECB blob keyed by
        ``md5(app_key)[:16]``, where ``app_key`` is this security object's
        login key. Retained as a fallback for the current CBC scheme (see
        :meth:`decrypt_appliance_lua_cbc`).
        """
        # The legacy backend derives the AES key with MD5; not used as a
        # security hash.
        key = (
            md5(self._login_key.encode("ascii"), usedforsecurity=False)
            .hexdigest()[:16]
            .encode("ascii")
        )
        return unpad(
            AES.new(key, AES.MODE_ECB).decrypt(bytes.fromhex(data)),
            AES.block_size,
        ).decode()


class ToshibaIOLifeSecurity(MideaAirSecurity):
    """Toshiba IOLife security."""

    def encrypt_iam_password(self, login_id: str, data: str) -> str:
        """Return the additional password field for IoLIFE relay login."""
        return _iam_digest(login_id, data, self._login_key)

    def decrypt_appliance_sn(self, encrypted_sn: str, access_token: str) -> str:
        """Decrypt a Toshiba IOLife appliance serial number."""
        key = (
            md5(self._login_key.encode("ascii"), usedforsecurity=False)
            .hexdigest()[:16]
            .encode("ascii")
        )
        data_key = self.aes_decrypt_bytes(access_token, key)
        return self.aes_decrypt(encrypted_sn, data_key[:AES_KEY_LENGTH])


class LocalSecurity:
    """Evaluate local security."""

    def __init__(self) -> None:
        """Initialize security."""
        self.block_size = 16
        self.iv = b"\0" * 16
        self.aes_key = bytes.fromhex(
            format(141661095494369103254425781617665632877, "x"),
        )
        self.salt = bytes.fromhex(
            format(
                233912452794221312800602098970898185176935770387238278451789080441632479840061417076563,
                "x",
            ),
        )
        self._tcp_key: bytes | None = None
        self._request_count = 0
        # The official SDK resets recvCount to -1 when a TCP key is installed.
        # That lets the first authenticated response carry counter zero.
        self._response_count = -1

    def aes_decrypt(self, raw: bytes) -> bytearray:
        """Decrypt AES."""
        try:
            return cast(
                "bytearray",
                unpad(AES.new(self.aes_key, AES.MODE_ECB).decrypt(bytearray(raw)), 16),
            )
        except ValueError:
            return bytearray(0)

    def aes_encrypt(self, raw: bytes | bytearray) -> bytes:
        """Encrypt AES."""
        return AES.new(self.aes_key, AES.MODE_ECB).encrypt(
            bytearray(pad(bytes(raw), 16)),
        )

    def aes_cbc_decrypt(self, raw: bytes, key: Buffer) -> bytes:
        """Decrypt AES with CBC."""
        return AES.new(key=key, mode=AES.MODE_CBC, iv=self.iv).decrypt(raw)

    def aes_cbc_encrypt(self, raw: bytes, key: Buffer) -> bytes:
        """Encrypt AES with CBC."""
        return AES.new(key=key, mode=AES.MODE_CBC, iv=self.iv).encrypt(raw)

    def encode32_data(self, raw: bytes | bytearray) -> bytes:
        """Encode 32 data."""
        return md5(raw + self.salt).digest()

    def tcp_key(self, response: bytes, key: Buffer) -> bytes:
        """TCP key."""
        if response == b"ERROR":
            raise CannotAuthenticate
        if len(response) != TCP_KEY_RESPONSE_LENGTH:
            raise DataUnexpectedLength
        payload = response[:32]
        sign = response[32:]
        plain = self.aes_cbc_decrypt(payload, key)
        if sha256(plain).digest() != sign:
            raise DataSignDoesntMatch
        self._tcp_key = strxor(plain, bytes(key))
        self._request_count = 0
        self._response_count = -1
        return self._tcp_key

    def reset_8370_session(self) -> None:
        """Discard classic-V3 session state before a new TCP handshake."""
        self._tcp_key = None
        self._request_count = 0
        self._response_count = -1

    def encode_8370(self, data: bytes, msgtype: int) -> bytes:
        """Encode 8370 data."""
        if msgtype not in (MSGTYPE_HANDSHAKE_REQUEST, MSGTYPE_ENCRYPTED_REQUEST):
            raise MessageWrongFormat(
                f"unexpected outbound 8370 msgtype 0x{msgtype:x}",
            )
        header = bytearray([HEADER_8370_1ST_BYTE, HEADER_8370_2ND_BYTE])
        size, padding = len(data), 0
        if msgtype == MSGTYPE_ENCRYPTED_REQUEST:
            tcp_key = self._tcp_key
            if tcp_key is None:
                raise CannotAuthenticate("8370 session key is not established")
            if (size + COUNTER_8370_LENGTH) % AES_BLOCK_SIZE != 0:
                padding = AES_BLOCK_SIZE - (
                    (size + COUNTER_8370_LENGTH) & AES_BLOCK_MASK
                )
                size += padding
                data += get_random_bytes(padding)
            # The signature is present even when the payload needs no padding.
            size += SIGNATURE_8370_LENGTH
        header += size.to_bytes(2, "big")
        header += bytearray([HEADER_8370_4TH_BYTE, padding << 4 | msgtype])
        data = self._request_count.to_bytes(COUNTER_8370_LENGTH, "big") + data
        self._request_count += 1
        if self._request_count >= MAX_DOUBLE_BYTE_VALUE:
            self._request_count = 0
        if msgtype == MSGTYPE_ENCRYPTED_REQUEST:
            sign = sha256(header + data).digest()
            data = self.aes_cbc_encrypt(raw=data, key=cast("bytes", tcp_key)) + sign
        return bytes(header + data)

    def decode_8370(self, data: bytes) -> tuple[list, bytes]:
        """Decode complete inbound 8370 frames and retain an incomplete tail."""
        packets: list[bytes] = []
        while data:
            if len(data) < MIN_DECODE_8370_DATA_LENGTH:
                return packets, data
            header = data[:MIN_DECODE_8370_DATA_LENGTH]
            if header[0] != HEADER_8370_1ST_BYTE or header[1] != HEADER_8370_2ND_BYTE:
                raise MessageWrongFormat("not an 8370 message")
            if header[4] != HEADER_8370_4TH_BYTE:
                raise MessageWrongFormat("missing byte 4")
            size = int.from_bytes(header[2:4], "big") + 8
            if len(data) < size:
                return packets, data
            frame = data[:size]
            data = data[size:]
            packets.append(self._decode_8370_frame(frame))
        return packets, b""

    def _decode_8370_frame(self, frame: bytes) -> bytes:
        """Authenticate and decode one complete inbound 8370 frame."""
        header = frame[:MIN_DECODE_8370_DATA_LENGTH]
        padding = header[5] >> 4
        msgtype = header[5] & 0xF
        data = frame[MIN_DECODE_8370_DATA_LENGTH:]
        if msgtype == MSGTYPE_PLAINTEXT:
            if padding != 0:
                raise MessageWrongFormat("invalid plaintext 8370 frame")
            plain = data[COUNTER_8370_LENGTH:]
            # The official SDK recognizes type 0xF as plaintext. After key
            # agreement the only plaintext control value we need is ERROR;
            # accepting arbitrary appliance payloads here would bypass the
            # authenticated type-0x3 channel (midea-lan issue #346).
            if plain != b"ERROR":
                raise MessageWrongFormat("unexpected plaintext 8370 message")
            return plain
        if msgtype != MSGTYPE_ENCRYPTED_RESPONSE:
            raise MessageWrongFormat(
                f"unexpected inbound 8370 msgtype 0x{msgtype:x}",
            )
        encrypted_length = len(data) - SIGNATURE_8370_LENGTH
        if encrypted_length < AES_BLOCK_SIZE or encrypted_length % AES_BLOCK_SIZE:
            raise MessageWrongFormat("invalid encrypted 8370 frame length")
        if self._tcp_key is None:
            raise CannotAuthenticate("8370 session key is not established")
        sign = data[-SIGNATURE_8370_LENGTH:]
        encrypted = data[:-SIGNATURE_8370_LENGTH]
        plain = self.aes_cbc_decrypt(raw=encrypted, key=self._tcp_key)
        if sha256(header + plain).digest() != sign:
            raise DataSignDoesntMatch
        if padding:
            if padding >= len(plain) - COUNTER_8370_LENGTH + 1:
                raise MessageWrongFormat("invalid 8370 padding")
            plain = plain[:-padding]
        response_count = int.from_bytes(
            plain[:COUNTER_8370_LENGTH],
            "big",
        )
        self._validate_8370_response_count(response_count)
        return plain[COUNTER_8370_LENGTH:]

    def _validate_8370_response_count(self, response_count: int) -> None:
        """Reject backward/repeated counters while preserving the SDK rollover."""
        expected_floor = (self._response_count + 1) % MAX_DOUBLE_BYTE_VALUE
        rollover = expected_floor == MAX_DOUBLE_BYTE_VALUE - 1 and response_count == 0
        repeated = response_count == self._response_count
        if repeated or (response_count < expected_floor and not rollover):
            raise MessageWrongFormat("replayed 8370 response counter")
        self._response_count = response_count
