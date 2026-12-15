"""Midea lan security test."""

from hashlib import md5, sha256

import pytest
from Crypto.Util.strxor import strxor

from midealan.const import MAX_DOUBLE_BYTE_VALUE
from midealan.exceptions import (
    CannotAuthenticate,
    DataSignDoesntMatch,
    DataSignWrongType,
    DataUnexpectedLength,
    MessageWrongFormat,
)
from midealan.security import (
    MSGTYPE_ENCRYPTED_REQUEST,
    MSGTYPE_ENCRYPTED_RESPONSE,
    MSGTYPE_HANDSHAKE_REQUEST,
    MSGTYPE_HANDSHAKE_RESPONSE,
    MSGTYPE_PLAINTEXT,
    CloudSecurity,
    LocalSecurity,
    MeijuCloudSecurity,
    MideaAirSecurity,
    MSmartCloudSecurity,
    ToshibaIOLifeSecurity,
)

_TOSHIBA_APP_KEY = "09c4d09f0da1513bb62dc7b6b0af9c11"
_TOSHIBA_ACCESS_TOKEN = (
    "bd18a46bb4d681f5142bca381d56924a86aad13f1f9870157f22b7c924ddb431"
)
_TOSHIBA_ENCRYPTED_SN = (
    "e1f17526c18d049e4862e19f5d6cd269"
    "df9b09edd41d4b2627b35dbb2d47b963"
    "a433df71998b41d4dc354e9bdf78902a"
)
_TOSHIBA_EXPECTED_SN = "0008AC0000000000000000000000BEEF"


class TestCloudSecurity:
    """Test CloudSecurity."""

    def test_sign_without_hmac_key(self) -> None:
        """Test sign returns None when no hmac key is set."""
        security = CloudSecurity("login_key", None, None)
        assert security.sign("http://url", "data", "random") is None

    def test_sign_with_hmac_key(self) -> None:
        """Test sign returns an HMAC-SHA256 digest when a hmac key is set."""
        security = CloudSecurity("login_key", "iot_key", "hmac_key")
        assert (
            security.sign("http://url", {"a": 1}, "random")
            == "b38fc0eb59f2e81489420451ffeb61bc264db68e94bd84e527b888232c2261c7"
        )

    def test_encrypt_password(self) -> None:
        """Test encrypt_password returns the double SHA256 digest."""
        security = CloudSecurity("login_key", None, None)
        assert (
            security.encrypt_password("login_id", "password")
            == "00ddd4c28473e3982eba98c7817a115f28ff8b81f210a1afcdb225daa85b1694"
        )

    def test_encrypt_password_non_ascii(self) -> None:
        """Test encrypt_password handles a non-ASCII password via UTF-8."""
        security = CloudSecurity("login_key", None, None)
        assert (
            security.encrypt_password("login_id", "pässwörd")
            == "4f1f577a7398ebbca50c296d6ffce05b8581351a67c8e8029f3c2cf44b4c3da6"
        )

    def test_get_deviceid(self) -> None:
        """Test get_deviceid derives a stable id from the username."""
        assert CloudSecurity.get_deviceid("user") == "aab054edd91d7082"

    def test_encrypt_iam_password_unimplemented(self) -> None:
        """Test encrypt_iam_password is not implemented in base class."""
        security = CloudSecurity("login_key", None, None)
        with pytest.raises(NotImplementedError):
            security.encrypt_iam_password("login_id", "password")

    def test_get_udp_id(self) -> None:
        """Test get_udp_id for every method."""
        assert (
            CloudSecurity.get_udp_id(123456789, 0) == "c0df1eef309df487f3061c8189f35c79"
        )
        assert (
            CloudSecurity.get_udp_id(123456789, 1) == "505407553cbc909df7d36b82967ace2e"
        )
        assert (
            CloudSecurity.get_udp_id(123456789, 2) == "8011a3aa5116c19f17161815770eb6e4"
        )
        assert CloudSecurity.get_udp_id(123456789, 3) is None

    def test_aes_encrypt_decrypt_empty_data(self) -> None:
        """Test AES encrypt/decrypt with empty data."""
        security = CloudSecurity("login_key", None, None)
        assert security.aes_encrypt(b"") == b""
        assert security.aes_decrypt(b"") == ""

    def test_aes_encrypt_decrypt_missing_key(self) -> None:
        """Test AES encrypt/decrypt raise when no key is available."""
        security = CloudSecurity("login_key", None, None)
        security._aes_key = None  # type: ignore[assignment]
        security._aes_iv = None  # type: ignore[assignment]
        with pytest.raises(ValueError, match="Encrypt need a key"):
            security.aes_encrypt(b"data")
        with pytest.raises(ValueError, match="Encrypt need a key"):
            security.aes_decrypt(b"data")

    def test_aes_encrypt_decrypt_instance_keys(self) -> None:
        """Test AES CBC round trip with instance keys set from strings."""
        security = CloudSecurity("login_key", None, None)
        security.set_aes_keys("0123456789abcdef", "fedcba9876543210")
        encrypted = security.aes_encrypt(b"hello world")
        assert security.aes_decrypt(encrypted) == "hello world"
        assert security.aes_decrypt_bytes(encrypted) == b"hello world"

    def test_aes_decrypt_bytes_preserves_binary_data(self) -> None:
        """Test raw AES decryption preserves non-text bytes."""
        security = CloudSecurity("login_key", None, None)
        security.set_aes_keys(b"0123456789abcdef", b"fedcba9876543210")
        raw = bytes(range(256))
        encrypted = security.aes_encrypt(raw)
        assert security.aes_decrypt_bytes(encrypted) == raw

    def test_set_aes_keys_with_bytes(self) -> None:
        """Test AES keys can be provided as bytes."""
        security = CloudSecurity("login_key", None, None)
        security.set_aes_keys(b"0123456789abcdef", b"fedcba9876543210")
        assert security._aes_key == b"0123456789abcdef"
        assert security._aes_iv == b"fedcba9876543210"

    def test_aes_ecb_with_fixed_key(self) -> None:
        """Test AES ECB round trip with a fixed key and no IV."""
        security = CloudSecurity(
            "login_key",
            None,
            None,
            fixed_key=10864842703515613082,
        )
        encrypted = security.aes_encrypt_with_fixed_key(b"hello world")
        assert security.aes_decrypt_with_fixed_key(encrypted.hex()) == "hello world"

    def test_aes_encrypt_hex_string_data(self) -> None:
        """Test AES encrypt accepts hex string data."""
        security = CloudSecurity(
            "login_key",
            None,
            None,
            fixed_key=10864842703515613082,
        )
        from_string = security.aes_encrypt(
            b"hello world".hex(),
            key=security._fixed_key,
        )
        from_bytes = security.aes_encrypt_with_fixed_key(b"hello world")
        assert from_string == from_bytes


class TestMeijuCloudSecurity:
    """Test MeijuCloudSecurity."""

    def test_encrypt_iam_password(self) -> None:
        """Test encrypt_iam_password returns the double MD5 digest."""
        security = MeijuCloudSecurity("login_key", "iot_key", "hmac_key")
        assert (
            security.encrypt_iam_password("login_id", "password")
            == "696d29e0940a4957748fe3fc9efd22a3"
        )

    def test_encrypt_iam_password_non_ascii(self) -> None:
        """Test encrypt_iam_password handles a non-ASCII password via UTF-8."""
        security = MeijuCloudSecurity("login_key", "iot_key", "hmac_key")
        assert (
            security.encrypt_iam_password("login_id", "pässwörd")
            == "b90755aff3972e4e1d8ffb1e495a054e"
        )


class TestMSmartCloudSecurity:
    """Test MSmartCloudSecurity."""

    def test_encrypt_iam_password(self) -> None:
        """Test encrypt_iam_password combines MD5 and SHA256 digests."""
        security = MSmartCloudSecurity("login_key", "iot_key", "hmac_key")
        assert (
            security.encrypt_iam_password("login_id", "password")
            == "81d4397408a49d9c17345197932e141110671cbb27961a6d733c0f5843b50571"
        )

    def test_encrypt_iam_password_non_ascii(self) -> None:
        """Test encrypt_iam_password handles a non-ASCII password via UTF-8."""
        security = MSmartCloudSecurity("login_key", "iot_key", "hmac_key")
        assert (
            security.encrypt_iam_password("login_id", "pässwörd")
            == "cc061e6c3d44e7a3b222c62221ac0ee88e922d0e872e1d1206e9edc9802d3521"
        )

    def test_set_aes_keys(self) -> None:
        """Test set_aes_keys decrypts key and iv with login key material."""
        security = MSmartCloudSecurity("login_key", "iot_key", "hmac_key")
        key_digest = sha256(b"login_key").hexdigest()
        tmp_key = key_digest[:16].encode("ascii")
        tmp_iv = key_digest[16:32].encode("ascii")
        encrypted_key = security.aes_encrypt(b"secret_aes_key00", tmp_key, tmp_iv).hex()
        encrypted_iv = security.aes_encrypt(b"secret_aes_iv000", tmp_key, tmp_iv).hex()
        security.set_aes_keys(encrypted_key, encrypted_iv)
        assert security._aes_key == b"secret_aes_key00"
        assert security._aes_iv == b"secret_aes_iv000"

    def test_encrypt_account(self) -> None:
        """Test encrypt_account AES-CBC encrypts with the sha256(app_key) vectors.

        The account router receives the account name encrypted with a key/IV
        derived from ``sha256(app_key)``; the expected ciphertext is pinned so
        a change to the derivation cannot pass silently.
        """
        security = MSmartCloudSecurity("login_key", "iot_key", "hmac_key")
        assert (
            security.encrypt_account("user@example.com")
            == "73fe41a2150d4b8fa13c30fa5ae6e5906a2174fa83dd6fdcbabe26719ad99022"
        )

    def test_encrypt_account_ignores_session_keys(self) -> None:
        """Test encrypt_account uses app-key vectors, not the per-session keys.

        The result must stay identical after ``set_aes_keys`` installs the
        session keys, proving the account cipher is derived from the app key
        alone (so re-routing works before any AES key exchange).
        """
        security = MSmartCloudSecurity("login_key", "iot_key", "hmac_key")
        before = security.encrypt_account("user@example.com")
        key_digest = sha256(b"login_key").hexdigest()
        tmp_key = key_digest[:16].encode("ascii")
        tmp_iv = key_digest[16:32].encode("ascii")
        security.set_aes_keys(
            security.aes_encrypt(b"secret_aes_key00", tmp_key, tmp_iv).hex(),
            security.aes_encrypt(b"secret_aes_iv000", tmp_key, tmp_iv).hex(),
        )
        assert security.encrypt_account("user@example.com") == before


class TestMideaAirSecurity:
    """Test Midea Air security."""

    def test_sign_wrong_type(self) -> None:
        """Test sign raises with a string payload."""
        security = MideaAirSecurity("login_key")
        with pytest.raises(DataSignWrongType):
            security.sign("http://url", "data", "random")

    def test_sign_valid(self) -> None:
        """Test sign hashes the url path with the sorted payload."""
        security = MideaAirSecurity("login_key")
        assert (
            security.sign("http://host/v1/path", {"b": "2", "a": "1"}, "random")
            == "caf39a6385856d05eeb52e12657c753c95199834960a6b8ffdd69cd2c0b9c195"
        )

    def test_decrypt_appliance_lua(self) -> None:
        """Test the legacy lua blob decrypts with the md5(app_key) ECB key."""
        security = MideaAirSecurity("login_key")
        # md5 mirrors the production key derivation; not used for security here.
        key = md5(b"login_key").hexdigest()[:16].encode("ascii")  # noqa: S324
        encrypted = security.aes_encrypt(b"function test() return 1 end", key).hex()
        assert (
            security.decrypt_appliance_lua(encrypted) == "function test() return 1 end"
        )

    def test_decrypt_appliance_lua_cbc(self) -> None:
        """Test the current lua blob decrypts with the sha256(app_key) CBC key."""
        security = MideaAirSecurity("login_key")
        digest = sha256(b"login_key").hexdigest()
        key = digest[:16].encode("ascii")
        iv = digest[16:32].encode("ascii")
        encrypted = security.aes_encrypt(
            b"function test() return 1 end",
            key,
            iv,
        ).hex()
        assert (
            security.decrypt_appliance_lua_cbc(encrypted)
            == "function test() return 1 end"
        )


class TestToshibaIOLifeSecurity:
    """Test Toshiba IOLife security."""

    def test_decrypt_appliance_sn(self) -> None:
        """Test Toshiba SN decryption through the security helper."""
        security = ToshibaIOLifeSecurity(_TOSHIBA_APP_KEY)
        assert (
            security.decrypt_appliance_sn(
                _TOSHIBA_ENCRYPTED_SN,
                _TOSHIBA_ACCESS_TOKEN,
            )
            == _TOSHIBA_EXPECTED_SN
        )

    @pytest.mark.parametrize(
        ("encrypted_sn", "access_token"),
        [
            ("deadbeef" * 4, _TOSHIBA_ACCESS_TOKEN),
            ("nothexatall", _TOSHIBA_ACCESS_TOKEN),
            (_TOSHIBA_ENCRYPTED_SN, "nothexatall"),
        ],
    )
    def test_decrypt_appliance_sn_invalid_data(
        self,
        encrypted_sn: str,
        access_token: str,
    ) -> None:
        """Test Toshiba SN decryption raises for invalid inputs."""
        security = ToshibaIOLifeSecurity(_TOSHIBA_APP_KEY)
        with pytest.raises(
            ValueError,
            match=r"Data must be padded|Padding is incorrect|non-hexadecimal",
        ):
            security.decrypt_appliance_sn(encrypted_sn, access_token)


class TestLocalSecurity:
    """Test LocalSecurity."""

    security: LocalSecurity

    @pytest.fixture(autouse=True)
    def _setup_security(self) -> None:
        """Create security object for test."""
        self.security = LocalSecurity()

    def _authenticate(self) -> None:
        """Set the TCP key via a valid handshake response."""
        key = bytes(range(32))
        plain = bytes(range(32, 64))
        response = self.security.aes_cbc_encrypt(plain, key) + sha256(plain).digest()
        assert self.security.tcp_key(response, key) == strxor(plain, key)

    def _response_packet(
        self,
        data: bytes,
        *,
        count: int = 0,
        msgtype: int = MSGTYPE_ENCRYPTED_RESPONSE,
    ) -> bytes:
        """Build one device-to-client frame without using the client encoder."""
        plain = count.to_bytes(2, "big") + data
        padding = (-len(plain)) % 16
        padded = plain + bytes(padding)
        header = bytearray([0x83, 0x70])
        header += (len(padded) + 30).to_bytes(2, "big")
        header += bytearray([0x20, padding << 4 | msgtype])
        sign = sha256(header + padded).digest()
        assert self.security._tcp_key is not None
        encrypted = self.security.aes_cbc_encrypt(padded, self.security._tcp_key)
        return bytes(header + encrypted + sign)

    @staticmethod
    def _plain_packet(data: bytes, msgtype: int, *, count: int = 0) -> bytes:
        """Build one unencrypted 8370 frame."""
        header = bytearray([0x83, 0x70])
        header += len(data).to_bytes(2, "big")
        header += bytearray([0x20, msgtype])
        return bytes(header + count.to_bytes(2, "big") + data)

    def test_aes_encrypt_decrypt_roundtrip(self) -> None:
        """Test AES ECB encrypt/decrypt round trip."""
        raw = bytes(range(24))
        encrypted = self.security.aes_encrypt(raw)
        assert self.security.aes_decrypt(encrypted) == bytearray(raw)

    def test_aes_decrypt_invalid_data(self) -> None:
        """Test AES decrypt with malformed data returns an empty result."""
        assert self.security.aes_decrypt(bytes(10)) == bytearray(0)

    def test_aes_cbc_roundtrip(self) -> None:
        """Test AES CBC encrypt/decrypt round trip."""
        key = bytes(range(16))
        raw = bytes(range(32))
        encrypted = self.security.aes_cbc_encrypt(raw, key)
        assert self.security.aes_cbc_decrypt(encrypted, key) == raw

    def test_encode32_data(self) -> None:
        """Test encode32_data returns the salted MD5 digest."""
        assert (
            self.security.encode32_data(b"hello").hex()
            == "09a02ba1291000b060665e186676fc7a"
        )

    def test_tcp_key_error_response(self) -> None:
        """Test tcp_key with an error response."""
        with pytest.raises(CannotAuthenticate):
            self.security.tcp_key(b"ERROR", bytes(32))

    def test_tcp_key_wrong_length(self) -> None:
        """Test tcp_key with an unexpected response length."""
        with pytest.raises(DataUnexpectedLength):
            self.security.tcp_key(bytes(10), bytes(32))

    def test_tcp_key_sign_mismatch(self) -> None:
        """Test tcp_key with a wrong signature."""
        key = bytes(range(32))
        plain = bytes(range(32, 64))
        response = self.security.aes_cbc_encrypt(plain, key) + bytes(32)
        with pytest.raises(DataSignDoesntMatch):
            self.security.tcp_key(response, key)

    def test_tcp_key_valid(self) -> None:
        """Test tcp_key with a valid handshake response."""
        self._authenticate()
        assert self.security._request_count == 0
        assert self.security._response_count == -1

    def test_encode_8370_handshake(self) -> None:
        """Test the client encoder builds an unencrypted handshake request."""
        data = bytes(range(10))
        packet = self.security.encode_8370(data, MSGTYPE_HANDSHAKE_REQUEST)
        assert packet == b"\x83\x70\x00\x0a\x20\x00\x00\x00" + data

    def test_decode_8370_encrypted(self) -> None:
        """Test decoding an authenticated device response with padding."""
        self._authenticate()
        data = bytes(range(20))
        packet = self._response_packet(data)
        packets, incomplete = self.security.decode_8370(packet)
        assert packets == [data]
        assert incomplete == b""
        assert self.security._response_count == 0

    def test_decode_8370_encrypted_without_padding(self) -> None:
        """Test decoding an authenticated response that needs no padding."""
        self._authenticate()
        data = bytes(range(14))
        packet = self._response_packet(data)
        packets, incomplete = self.security.decode_8370(packet)
        assert packets == [data]
        assert incomplete == b""

    @pytest.mark.parametrize("payload_length", range(48))
    def test_encode_8370_encrypted_length(
        self,
        payload_length: int,
    ) -> None:
        """Test outbound encrypted lengths across padding and block boundaries."""
        self._authenticate()
        data = bytes(range(payload_length))
        packet = self.security.encode_8370(data, MSGTYPE_ENCRYPTED_REQUEST)
        padding = (-(payload_length + 2)) % 16
        assert len(packet) == 6 + 2 + payload_length + padding + 32
        assert int.from_bytes(packet[2:4], "big") + 8 == len(packet)
        assert packet[:2] == b"\x83\x70"
        assert packet[4] == 0x20
        assert packet[5] == (padding << 4) | MSGTYPE_ENCRYPTED_REQUEST
        assert self.security._tcp_key is not None
        plain = self.security.aes_cbc_decrypt(packet[6:-32], self.security._tcp_key)
        assert plain[:2] == b"\x00\x00"
        assert plain[2 : 2 + payload_length] == data
        assert packet[-32:] == sha256(packet[:6] + plain).digest()
        assert self.security._request_count == 1
        assert self.security._response_count == -1

    def test_encode_8370_request_count_rollover(self) -> None:
        """Test the request count rolls over at the maximum value."""
        self._authenticate()
        self.security._request_count = MAX_DOUBLE_BYTE_VALUE - 1
        self.security.encode_8370(bytes(range(20)), MSGTYPE_ENCRYPTED_REQUEST)
        assert self.security._request_count == 0

    def test_encode_8370_encrypted_requires_session_key(self) -> None:
        """An encrypted request cannot be emitted before key agreement."""
        with pytest.raises(CannotAuthenticate, match="not established"):
            self.security.encode_8370(b"payload", MSGTYPE_ENCRYPTED_REQUEST)

    @pytest.mark.parametrize("first_length", [14, 20])
    @pytest.mark.parametrize("second_length", [25, 30])
    def test_decode_8370_multiple_packets_and_incomplete(
        self,
        first_length: int,
        second_length: int,
    ) -> None:
        """Test decoding two concatenated packets plus an incomplete tail."""
        self._authenticate()
        data1 = bytes(range(first_length))
        data2 = bytes(range(20, 20 + second_length))
        packet1 = self._response_packet(data1)
        packet2 = self._response_packet(data2, count=1)
        packets, incomplete = self.security.decode_8370(packet1 + packet2 + b"\x83")
        assert packets == [data1, data2]
        assert incomplete == b"\x83"
        assert self.security._response_count == 1

    def test_decode_8370_short_data(self) -> None:
        """Test decoding data shorter than the minimum length."""
        assert self.security.decode_8370(b"\x83\x70") == ([], b"\x83\x70")

    def test_decode_8370_incomplete_packet(self) -> None:
        """Test decoding a packet shorter than its declared size."""
        self._authenticate()
        packet = self._response_packet(bytes(range(20)))
        truncated = packet[:-4]
        assert self.security.decode_8370(truncated) == ([], truncated)

    def test_decode_8370_wrong_header(self) -> None:
        """Test decoding a message without the 8370 header."""
        with pytest.raises(MessageWrongFormat, match="not an 8370 message"):
            self.security.decode_8370(bytes(8))

        with pytest.raises(MessageWrongFormat, match="not an 8370 message"):
            self.security.decode_8370(b"\x83\x00" + bytes(6))

    def test_decode_8370_wrong_byte_4(self) -> None:
        """Test decoding a message with a wrong 4th header byte."""
        packet = bytes([0x83, 0x70, 0x00, 0x00, 0x21, 0x00, 0x00, 0x00])
        with pytest.raises(MessageWrongFormat, match="missing byte 4"):
            self.security.decode_8370(packet)

    def test_decode_8370_sign_mismatch(self) -> None:
        """Test decoding an encrypted message with a tampered signature."""
        self._authenticate()
        packet = bytearray(self._response_packet(bytes(range(20))))
        packet[-1] ^= 0xFF
        with pytest.raises(DataSignDoesntMatch):
            self.security.decode_8370(bytes(packet))

    @pytest.mark.parametrize(
        "msgtype",
        [0x0, MSGTYPE_HANDSHAKE_RESPONSE, 0x2, 0x4, 0x5, 0x6, 0x7],
    )
    def test_decode_8370_rejects_non_response_msgtypes(self, msgtype: int) -> None:
        """Only type 0x3 is a valid encrypted inbound session message."""
        packet = self._plain_packet(b"payload", msgtype)
        with pytest.raises(MessageWrongFormat, match="unexpected inbound"):
            self.security.decode_8370(packet)

    def test_decode_8370_accepts_plaintext_error(self) -> None:
        """Type 0xF remains available only for the protocol ERROR value."""
        packet = self._plain_packet(b"ERROR", MSGTYPE_PLAINTEXT)
        assert self.security.decode_8370(packet) == ([b"ERROR"], b"")

    def test_decode_8370_rejects_other_plaintext(self) -> None:
        """An arbitrary type-0xF payload cannot bypass session authentication."""
        packet = self._plain_packet(b"payload", MSGTYPE_PLAINTEXT)
        with pytest.raises(MessageWrongFormat, match="unexpected plaintext"):
            self.security.decode_8370(packet)

    def test_decode_8370_rejects_plaintext_padding(self) -> None:
        """A plaintext frame cannot claim encrypted-payload padding."""
        packet = bytearray(self._plain_packet(b"ERROR", MSGTYPE_PLAINTEXT))
        packet[5] |= 0x10
        with pytest.raises(MessageWrongFormat, match="invalid plaintext"):
            self.security.decode_8370(bytes(packet))

    @pytest.mark.parametrize("cipher_length", [0, 17])
    def test_decode_8370_rejects_invalid_cipher_length(
        self,
        cipher_length: int,
    ) -> None:
        """Encrypted response ciphertext must contain whole AES blocks."""
        payload = bytes(cipher_length + 32)
        frame_length = 6 + len(payload)
        header = b"\x83\x70" + (frame_length - 8).to_bytes(2, "big") + b"\x20\x03"
        with pytest.raises(MessageWrongFormat, match="invalid encrypted"):
            self.security.decode_8370(header + payload)

    def test_decode_8370_encrypted_requires_session_key(self) -> None:
        """A well-formed encrypted response is unusable after session reset."""
        self._authenticate()
        packet = self._response_packet(b"payload")
        self.security.reset_8370_session()
        with pytest.raises(CannotAuthenticate, match="not established"):
            self.security.decode_8370(packet)

    def test_decode_8370_rejects_invalid_padding(self) -> None:
        """The padding nibble cannot consume the response counter."""
        self._authenticate()
        plain = bytes(16)
        header = b"\x83\x70\x00\x2e\x20\xf3"
        assert self.security._tcp_key is not None
        encrypted = self.security.aes_cbc_encrypt(plain, self.security._tcp_key)
        packet = header + encrypted + sha256(header + plain).digest()
        with pytest.raises(MessageWrongFormat, match="invalid 8370 padding"):
            self.security.decode_8370(packet)

    @pytest.mark.parametrize(
        "msgtype",
        [MSGTYPE_HANDSHAKE_RESPONSE, MSGTYPE_ENCRYPTED_RESPONSE, MSGTYPE_PLAINTEXT],
    )
    def test_encode_8370_rejects_non_client_msgtypes(self, msgtype: int) -> None:
        """The client encoder cannot emit response or plaintext frame types."""
        with pytest.raises(MessageWrongFormat, match="unexpected outbound"):
            self.security.encode_8370(b"payload", msgtype)

    def test_decode_8370_rejects_replayed_counter(self) -> None:
        """A duplicate or backward device counter is rejected."""
        self._authenticate()
        self.security.decode_8370(self._response_packet(b"first", count=4))
        with pytest.raises(MessageWrongFormat, match="replayed"):
            self.security.decode_8370(self._response_packet(b"duplicate", count=4))
        with pytest.raises(MessageWrongFormat, match="replayed"):
            self.security.decode_8370(self._response_packet(b"backward", count=3))

    def test_decode_8370_allows_forward_gap_and_rollover(self) -> None:
        """Match the SDK: forward gaps and the 65534-to-zero rollover are valid."""
        self._authenticate()
        self.security.decode_8370(self._response_packet(b"gap", count=10))
        # Preserve the SDK's explicit boundary exception as well: when its
        # incremented receive floor is 65534, it permits counter zero.
        self.security._response_count = MAX_DOUBLE_BYTE_VALUE - 2
        self.security.decode_8370(self._response_packet(b"boundary", count=0))
        self.security._response_count = MAX_DOUBLE_BYTE_VALUE - 1
        packets, incomplete = self.security.decode_8370(
            self._response_packet(b"rollover", count=0),
        )
        assert packets == [b"rollover"]
        assert incomplete == b""
        assert self.security._response_count == 0

    def test_decode_8370_rejects_duplicate_at_counter_maximum(self) -> None:
        """Reject 65534 replay even though the SDK's modulo check misses it."""
        self._authenticate()
        self.security._response_count = MAX_DOUBLE_BYTE_VALUE - 1
        with pytest.raises(MessageWrongFormat, match="replayed"):
            self.security.decode_8370(
                self._response_packet(
                    b"duplicate",
                    count=MAX_DOUBLE_BYTE_VALUE - 1,
                ),
            )

    def test_reset_8370_session(self) -> None:
        """Reset removes the key and restores both initial counters."""
        self._authenticate()
        self.security._request_count = 9
        self.security._response_count = 8
        self.security.reset_8370_session()
        assert self.security._tcp_key is None
        assert self.security._request_count == 0
        assert self.security._response_count == -1
