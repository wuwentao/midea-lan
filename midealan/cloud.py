"""Midea Lan cloud."""

import asyncio
import base64
import json
import logging
import re
import time
from asyncio import Lock
from collections.abc import AsyncIterator, Mapping
from contextlib import suppress
from datetime import UTC, datetime
from hashlib import sha256
from http import HTTPStatus
from pathlib import Path
from secrets import SystemRandom, token_hex
from typing import Any, cast
from weakref import WeakKeyDictionary, WeakValueDictionary

import aiofiles
from aiohttp import ClientConnectionError, ClientError, ClientSession, ClientTimeout

from midealan.exceptions import CloudAuthError, CloudError, ElementMissing

from .packet_builder import build_relay_packet, parse_relay_packet
from .security import (
    CloudSecurity,
    MeijuCloudSecurity,
    MideaAirSecurity,
    MSmartCloudSecurity,
    ToshibaIOLifeSecurity,
)
from .setup_diagnostics import (
    CloudErrorCode,
    SetupFailure,
    SetupStage,
    record_connection_error,
)
from .tls import CertBundle, build_csr, generate_ec_keypair

SN8_MIN_SERIAL_LENGTH = 17
# A failed request or malformed list cannot establish account membership.
_ACCOUNT_LOOKUP_ERRORS = (
    ClientError,
    TimeoutError,
    KeyError,
    TypeError,
    ValueError,
    AttributeError,
)
# IoLIFE SstKeyManager.deviceIdToUdpKeyId uses an eight-byte little-endian ID.
# Keep the existing six-byte candidates first when collecting setup credentials.
PRIMARY_UDP_ID_METHODS = (1, 2)
UDP_ID_METHODS = (*PRIMARY_UDP_ID_METHODS, 0)
# Local label only, never sent as a method to the cloud.
_DISCOVERY_UDP_ID = -1
_KeyCandidate = tuple[int, dict[str, str]]

# Login failures are commonly caused by a temporary cloud or account-side
# rejection. Retrying immediately can trigger account security controls,
# especially when several appliances share one account. Keep the retry schedule
# bounded and add a small jitter so concurrent devices do not synchronize.
CLOUD_LOGIN_BACKOFF_SECONDS = (30, 60, 120, 300, 900)
CLOUD_LOGIN_BACKOFF_JITTER = 0.1
_LOGIN_RANDOM = SystemRandom()
_LOGIN_BACKOFF_STATE: dict[tuple[str, str, str], tuple[int, float]] = {}
_LOGIN_LOCKS: WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    WeakValueDictionary[tuple[str, str, str], Lock],
] = WeakKeyDictionary()

# SmartHome and TSmartLife setting/region.js use countryCode and area from
# /v1/support/areas/retrive. English labels for offline use.  # codespell:ignore
COUNTRY_CODES: tuple[tuple[str, str], ...] = (
    ("AF", "Afghanistan"),
    ("AX", "Aland Islands"),
    ("AL", "Albania"),
    ("DZ", "Algeria"),
    ("AS", "American Samoa"),
    ("AD", "Andorra"),
    ("AO", "Angola"),
    ("AI", "Anguilla"),
    ("AQ", "Antarctica"),
    ("AG", "Antigua and Barbuda"),
    ("AR", "Argentina"),
    ("AM", "Armenia"),
    ("AW", "Aruba"),
    ("AC", "Ascension Island"),
    ("AU", "Australia"),
    ("AT", "Austria"),
    ("AZ", "Azerbaijan"),
    ("BS", "Bahamas"),
    ("BH", "Bahrain"),
    ("BD", "Bangladesh"),
    ("BB", "Barbados"),
    ("BY", "Belarus"),
    ("BE", "Belgium"),
    ("BZ", "Belize"),
    ("BJ", "Benin"),
    ("BM", "Bermuda"),
    ("BT", "Bhutan"),
    ("BO", "Bolivia"),
    ("BA", "Bosnia and Herzegovina"),
    ("BW", "Botswana"),
    ("BV", "Bouvet Island"),
    ("BR", "Brazil"),
    ("IO", "British Indian Ocean Territory"),
    ("BN", "Brunei"),
    ("BG", "Bulgaria"),
    ("BF", "Burkina Faso"),
    ("BI", "Burundi"),
    ("KH", "Cambodia"),
    ("CM", "Cameroon"),
    ("CA", "Canada"),
    ("IC", "Canary Islands"),
    ("CV", "Cape Verde"),
    ("KY", "Cayman Islands"),
    ("EA", "Ceuta and Melilla"),
    ("TD", "Chad"),
    ("CL", "Chile"),
    ("CX", "Christmas Island"),
    ("CP", "Clipperton Island"),
    ("CC", "Cocos (Keeling) Islands"),
    ("CO", "Colombia"),
    ("KM", "Comoros"),
    ("CG", "Congo-Brazzaville"),
    ("CD", "Congo-Kinshasa"),
    ("CK", "Cook Islands"),
    ("CR", "Costa Rica"),
    ("HR", "Croatia"),
    ("CU", "Cuba"),
    ("CW", "Curacao"),
    ("CY", "Cyprus"),
    ("CZ", "Czech Republic"),
    ("CI", "Côte d'Ivoire"),
    ("DK", "Denmark"),
    ("DG", "Diego Garcia"),
    ("DJ", "Djibouti"),
    ("DM", "Dominica"),
    ("DO", "Dominican Republic"),
    ("BQ", "Dutch Caribbean"),
    ("EC", "Ecuador"),
    ("EG", "Egypt"),
    ("SV", "El Salvador"),
    ("GQ", "Equatorial Guinea"),
    ("ER", "Eritrea"),
    ("EE", "Estonia"),
    ("SZ", "Eswatini"),
    ("ET", "Ethiopia"),
    ("FK", "Falkland Islands"),
    ("FO", "Faroe Islands"),  # codespell:ignore
    ("FJ", "Fiji"),
    ("FI", "Finland"),
    ("FR", "France"),
    ("GF", "French Guiana"),
    ("PF", "French Polynesia"),
    ("TF", "French Southern Territories"),
    ("GA", "Gabon"),
    ("GM", "Gambia"),
    ("GE", "Georgia"),
    ("DE", "Germany"),
    ("GH", "Ghana"),
    ("GI", "Gibraltar"),
    ("GR", "Greece"),
    ("GL", "Greenland"),
    ("GD", "Grenada"),
    ("GP", "Guadeloupe"),
    ("GU", "Guam"),
    ("GT", "Guatemala"),
    ("GG", "Guernsey"),
    ("GN", "Guinea"),
    ("GW", "Guinea-Bissau"),
    ("GY", "Guyana"),
    ("HT", "Haiti"),
    ("HM", "Heard Island and McDonald Islands"),
    ("HN", "Honduras"),
    ("HK", "Hong Kong (China)"),
    ("HU", "Hungary"),
    ("IS", "Iceland"),
    ("IN", "India"),
    ("ID", "Indonesia"),
    ("IR", "Iran"),
    ("IQ", "Iraq"),
    ("IE", "Ireland"),
    ("IM", "Isle of Man"),
    ("IL", "Israel"),
    ("IT", "Italy"),
    ("JM", "Jamaica"),
    ("JP", "Japan"),
    ("JE", "Jersey"),
    ("JO", "Jordan"),
    ("KZ", "Kazakhstan"),
    ("KE", "Kenya"),
    ("KI", "Kiribati"),
    ("XK", "Kosovo"),
    ("KW", "Kuwait"),
    ("KG", "Kyrgyzstan"),
    ("LA", "Laos"),
    ("LV", "Latvia"),
    ("LB", "Lebanon"),
    ("LS", "Lesotho"),
    ("LR", "Liberia"),
    ("LY", "Libya"),
    ("LI", "Liechtenstein"),
    ("LT", "Lithuania"),
    ("LU", "Luxembourg"),
    ("MO", "Macao (China)"),
    ("MG", "Madagascar"),
    ("MW", "Malawi"),
    ("MY", "Malaysia"),
    ("MV", "Maldives"),
    ("ML", "Mali"),
    ("MT", "Malta"),
    ("MH", "Marshall Islands"),
    ("MQ", "Martinique"),
    ("MR", "Mauritania"),
    ("MU", "Mauritius"),
    ("YT", "Mayotte"),
    ("MX", "Mexico"),
    ("FM", "Micronesia"),
    ("MD", "Moldova"),
    ("MC", "Monaco"),
    ("MN", "Mongolia"),
    ("ME", "Montenegro"),
    ("MS", "Montserrat"),
    ("MA", "Morocco"),
    ("MZ", "Mozambique"),
    ("MM", "Myanmar"),
    ("NA", "Namibia"),
    ("NR", "Nauru"),
    ("NP", "Nepal"),
    ("NL", "Netherlands"),
    ("NC", "New Caledonia"),
    ("NZ", "New Zealand"),
    ("NI", "Nicaragua"),
    ("NE", "Niger"),
    ("NG", "Nigeria"),
    ("NU", "Niue"),
    ("NF", "Norfolk Island"),
    ("KP", "North Korea"),
    ("MK", "North Macedonia"),
    ("MP", "Northern Mariana Islands"),
    ("NO", "Norway"),
    ("OM", "Oman"),
    ("PK", "Pakistan"),
    ("PW", "Palau"),
    ("PS", "Palestine"),
    ("PA", "Panama"),
    ("PG", "Papua New Guinea"),
    ("PY", "Paraguay"),
    ("PE", "Peru"),
    ("PH", "Philippines"),
    ("PN", "Pitcairn Islands"),
    ("PL", "Poland"),
    ("PT", "Portugal"),
    ("PR", "Puerto Rico"),
    ("QA", "Qatar"),
    ("RE", "Reunion"),
    ("RO", "Romania"),
    ("RU", "Russia"),
    ("RW", "Rwanda"),
    ("BL", "Saint Barthelemy"),
    ("SH", "Saint Helena"),
    ("KN", "Saint Kitts and Nevis"),
    ("LC", "Saint Lucia"),
    ("SX", "Saint Martin (Dutch part)"),
    ("MF", "Saint Martin (French part)"),
    ("PM", "Saint Pierre and Miquelon"),
    ("VC", "Saint Vincent and the Grenadines"),
    ("WS", "Samoa"),
    ("SM", "San Marino"),
    ("ST", "Sao Tome and Principe"),
    ("SA", "Saudi Arabia"),
    ("SN", "Senegal"),
    ("RS", "Serbia"),
    ("SC", "Seychelles"),
    ("SL", "Sierra Leone"),
    ("SG", "Singapore"),
    ("SK", "Slovakia"),
    ("SI", "Slovenia"),
    ("SB", "Solomon Islands"),
    ("SO", "Somalia"),
    ("ZA", "South Africa"),
    ("GS", "South Georgia and the South Sandwich Islands"),
    ("KR", "South Korea"),
    ("SS", "South Sudan"),
    ("ES", "Spain"),
    ("LK", "Sri Lanka"),
    ("SD", "Sudan"),
    ("SR", "Suriname"),
    ("SJ", "Svalbard and Jan Mayen"),
    ("SE", "Sweden"),
    ("CH", "Switzerland"),
    ("SY", "Syria"),
    ("TW", "Taiwan (China)"),
    ("TJ", "Tajikistan"),
    ("TZ", "Tanzania"),
    ("TH", "Thailand"),
    ("CF", "The Central African Republic"),
    ("TL", "Timor-Leste"),
    ("TG", "Togo"),
    ("TK", "Tokelau"),
    ("TO", "Tonga"),
    ("TT", "Trinidad and Tobago"),
    ("TA", "Tristan da Cunha"),
    ("TN", "Tunisia"),
    ("TR", "Turkey"),
    ("TM", "Turkmenistan"),
    ("TC", "Turks and Caicos Islands"),
    ("TV", "Tuvalu"),
    ("UM", "US Minor Outlying Islands"),
    ("UG", "Uganda"),
    ("UA", "Ukraine"),
    ("AE", "United Arab Emirates"),
    ("GB", "United Kingdom"),
    ("US", "United States"),
    ("UY", "Uruguay"),
    ("UZ", "Uzbekistan"),
    ("VU", "Vanuatu"),
    ("VA", "Vatican City"),
    ("VE", "Venezuela"),
    ("VN", "Vietnam"),
    ("VG", "Virgin Islands (British)"),
    ("VI", "Virgin Islands (U.S.)"),
    ("WF", "Wallis and Futuna"),
    ("EH", "Western Sahara"),
    ("YE", "Yemen"),
    ("ZM", "Zambia"),
    ("ZW", "Zimbabwe"),
)
COUNTRY_CODE_VALUES = frozenset(code for code, _ in COUNTRY_CODES)


def normalize_country_code(value: str | None) -> str | None:
    """Normalize and validate an optional country-router code."""
    country_code = (value or "").strip().upper()
    if country_code in {"", "AUTO"}:
        return None
    if country_code not in COUNTRY_CODE_VALUES:
        raise ValueError(f"Unsupported country code: {country_code}")
    return country_code


def _normalize_model_number(value: object) -> int | str:
    """Keep numeric model numbers numeric and preserve model identifiers."""
    if value is None or value == "":
        return 0
    try:
        return int(cast("int | float | str", value))
    except ValueError:
        return value if isinstance(value, str) else 0
    except TypeError:
        return 0


# udp_version>=4 "TLS" appliances replace the per-device LAN token/key with an
# application certificate the official app provisions from the Midea cloud: it
# fetches a keyId + AP private key, generates an EC key pair and a PKCS#10 CSR,
# and exchanges it for a signed certificate chain (``applyCertByP10``). Both
# calls ride the same MAS ``?alias=`` proxy + sign pipeline the LAN ``getToken``
# already uses.
#
# The private-key alias the cloud exposes depends on the account's Midea "work
# mode" (getMsmartPrivateKeyUrl):
#   - first-party OBM accounts -- the personal 美的美居 / MSmartHome logins this
#     library uses -- answer ``/v1/appliance/AKA/privateKey``;
#   - OEM / open-platform accounts answer ``/v2/open/sdk/appliance/privateKey2``.
# Every cloud in SUPPORTED_CLOUDS is a first-party OBM login, so the AKA path is
# the default. An OEM/open integration would override ``_cert_private_key_alias``
# with the ``privateKey2`` endpoint; the response shape is identical either way.
CERT_PRIVATE_KEY_ALIAS = "/v1/appliance/AKA/privateKey"
CERT_PRIVATE_KEY_ALIAS_OEM = "/v2/open/sdk/appliance/privateKey2"
CERT_APPLY_ALIAS = "/cert/pki/applyCertByP10"
# The privateKey response returns the AP private key under this name; it keys the
# frame MD5 signature (SecurityUtils.encodeMD5WithDefaultKey). The datakey entry
# carries the plaintext keyId that seeds the CSR subject common name.
AP_PRIVATE_KEY_NAME = "msmartAP"
# The CSR template the Midea CA expects (MSmartCertKeyVerify.applyCertByP10).
CERT_TEMPLATE_POLICY_ID = "app_ecdsa"
CERT_TYPE_APP = 8
# superiorCert in the applyCertByP10 response carries [root, center].
CERT_SUPERIOR_ROOT = 0
CERT_SUPERIOR_CENTER = 1
CERT_SUPERIOR_MIN = 2
# privateKey2 CBC scheme: key = sha256(accessToken[7:])[:16], the first 16 bytes
# (32 hex chars) of the value are the IV.
CERT_TOKEN_PREFIX_LENGTH = 7
CERT_CBC_IV_HEX_LENGTH = 32

# E3 gas water heaters report water and gas consumption only in the cloud: the
# official app requests the dayReportV2 usage report through the per-cloud
# proxy alias below, authenticated with the user access token (the LAN
# token/key are rejected).
DAY_REPORT_ALIAS = "/cfhrs/e3/v1/api"
DAY_REPORT_MESSAGE = "dayReportV2"
DAY_REPORT_TIMEOUT = ClientTimeout(20)
# Codes the gateway answers when the access token is missing, rejected or not a
# user token; callers log in again instead of retrying the same token.
AUTH_ERROR_CODES = frozenset({40001, 40002, 44001})
# Authentication request and response bodies contain account identifiers,
# password material, access tokens, or session identifiers. Log only that the
# exchange completed, including in cloud-specific request overrides.
SENSITIVE_AUTH_ENDPOINTS = frozenset(
    {
        "/v1/user/login/id/get",
        "/v1/user/login",
        "/v1/user/login/new",
        "/v1/appliance/transparent/send",
        "/v1/appliance/transparent/send/new",
        "/mj/user/login",
        "/v1/iot/secure/getToken",
        "/v2/iot/secure/getToken",
    },
)

# udp_version>=4 "TLS" appliances (and many newer devices) are controlled by the
# official app over the cloud rather than the LAN: it posts the same plaintext
# appliance frame the LAN path would send to the per-cloud proxy alias below,
# AES-encrypted under the login session key. The documented app behavior is the
# weex luaControl/luaQuery ``mode:0`` = "prefer LAN, else WAN transparent": the
# frame is identical, only the transport differs, so one primitive serves both
# query and control for every device type.
TRANSPARENT_SEND_ALIAS = "/v1/appliance/transparent/send"
# The cloud ``order``/``reply`` wrap each frame as a comma-joined list of SIGNED
# decimal bytes (Java ``byte``: -128..127) encoded UTF-8, then AES. These bounds
# name that signed-byte range for the (de)serialization helpers below.
SIGNED_BYTE_MIN = -128
SIGNED_BYTE_MAX = 127
SIGNED_BYTE_MODULUS = 256

_LOGGER = logging.getLogger(__name__)

SUPPORTED_CLOUDS: dict[str, Any] = {
    "美的美居": {
        "class_name": "MeijuCloud",
        "app_id": "900",
        "app_key": "46579c15",
        "login_key": "ad0ee21d48a64bf49f4fb583ab76e799",
        "iot_key": bytes.fromhex(
            format(9795516279659324117647275084689641883661667, "x"),
        ).decode(),
        "hmac_key": bytes.fromhex(
            format(117390035944627627450677220413733956185864939010425, "x"),
        ).decode(),
        "api_url": "https://mp-prod.smartmidea.net/mas/v5/app/proxy?alias=",
    },
    "SmartHome": {
        # The preset account works on both overseas backends. Prefer SmartHome
        # because it supports regional routing, model-specific Lua, and plugins.
        "default": True,
        "class_name": "SmartHomeCloud",
        "app_id": "1010",
        "app_key": "ac21b9f9cbfe4ca5a88562ef25e2b768",
        "iot_key": bytes.fromhex(format(7882822598523843940, "x")).decode(),
        "hmac_key": bytes.fromhex(
            format(117390035944627627450677220413733956185864939010425, "x"),
        ).decode(),
        "api_url": "https://mp-prod.appsmb.com/mas/v5/app/proxy?alias=",
    },
    "Midea Air": {
        "class_name": "MideaAirCloud",
        "app_id": "1117",
        "app_key": "ff0cf6f5f0c3471de36341cab3f7a9af",
        "api_url": "https://mapp.appsmb.com",  # codespell:ignore
    },
    "NetHome Plus": {
        "class_name": "MideaAirCloud",
        "app_id": "1017",
        "app_key": "3742e9e5842d4ad59c2db887e12449f9",
        "api_url": "https://mapp.appsmb.com",  # codespell:ignore
    },
    "Ariston Clima": {
        "class_name": "MideaAirCloud",
        "app_id": "1005",
        "app_key": "434a209a5ce141c3b726de067835d7f0",
        "api_url": "https://mapp.appsmb.com",  # codespell:ignore
    },
    # TSmartLife (Toshiba's "oversea"/non-Japan-domestic market app,
    # com.midea.ai.toshiba.oversea.inhouse) for the GR-RF900WI-PMV(06)-MG
    # refrigerator (device type 0xCA). Confirmed a separate cloud
    # deployment from Toshiba's other app, IOLife (see "Toshiba Iolife"
    # entry below) -- two unrelated TSmartLife accounts were both
    # rejected with code 3102 when pointed at IOLife's endpoint; see
    # home-assistant/core#182840.
    #
    # api_url is REAL, confirmed via three independent methods on
    # 2026-10-10: (1) a literal string match in the TSmartLife APK's
    # classes.dex, (2) a live PCAPdroid capture of the real app connecting
    # to this exact host, (3) DNS/TLS inspection (resolves to an Alibaba
    # Cloud ALB, ap-southeast-1; TLS cert verifies OK). The URL/path shape
    # (`/mas/v5/app/proxy?alias=`) matches SmartHomeCloud's convention
    # exactly -- hence class_name below reuses SmartHomeCloud's flow via a
    # thin subclass.
    #
    # app_id/app_key/iot_key/hmac_key below are the 4 shared, app-level
    # constants every copy of the TSmartLife "oversea" app ships with --
    # NOT personal account credentials, NOT a specific user's login, and
    # NOT any individual appliance's LAN token/key (those remain
    # per-user/per-device and are never published anywhere). Confirmed,
    # against a real production Toshiba GR-RF900WI-PMV(06)-MG fridge,
    # that this exact class, unmodified, successfully authenticates,
    # discovers the appliance, and returns a LAN V3 token/key pair that
    # midea_ac_lan uses for live local control (see issue #364 for the
    # full investigation). These 4 values are taken directly from the
    # maintainer-approved published default at
    # https://github.com/jaspweowaale/toshiba-tsmartlife-local/blob/main/src/toshiba_tsmartlife_local/vietnam_defaults.py
    # -- see that repo's docs/APP_CREDENTIAL_SECURITY.md for the full
    # classification/risk analysis behind publishing them. Direct
    # precedent: SUPPORTED_CLOUDS above already publishes 5 other
    # clouds' equivalent 4 constants in plaintext the same way.
    "TSmartLife": {
        "class_name": "TSmartLifeCloud",
        "app_id": "1020",
        "app_key": "d1ba2a7513bef7bbcd58478b678ff655",
        "iot_key": "meicloud",
        "hmac_key": "PROD_VnoClJI9aikS8dyy",
        "api_url": "https://mp-jp-prod.appsmb.com/mas/v5/app/proxy?alias=",
        # 0008 is Toshiba's manufacturer/enterprise code (shipped in-app
        # as APP_ENTERPRISE, prefixes every T_0008_* Lua protocol file --
        # this device's family: T_0008_CA_{21,22,24,25,27,28,29}.lua).
        "manufacturer_code": "0008",
    },
    "Toshiba Iolife": {
        "class_name": "ToshibaIOLife",
        "app_id": "1203",
        "app_key": "09c4d09f0da1513bb62dc7b6b0af9c11",
        "api_url": "https://app.iolife.toshiba-lifestyle.com",
        "app_version": "3.4.0",
        # The API does not return an enterpriseCode, so this is the fallback.
        # 0x0008 is Toshiba's code: the app ships it as APP_ENTERPRISE
        # and it prefixes every T_0008_* protocol file.
        "manufacturer_code": "0008",
    },
}

DEFAULT_KEYS = {
    99: {
        "token": "ee755a84a115703768bcc7c6c13d3d629aa416f1e2fd798beb9f78cbb1381d09"
        "1cc245d7b063aad2a900e5b498fbd936c811f5d504b2e656d4f33b3bbc6d1da3",
        "key": "ed37bd31558a4b039aaf4e7a7a59aa7a75fd9101682045f69baf45d28380ae5c",
    },
}

PRESET_ACCOUNT_DATA = [
    39182118275972017797890111985649342047468653967530949796945843010512,
    39182118275980892824833804202177448991093361348247890162501600564413,
    39182118275972017797890111985649342050088014265865102175083010656997,
]


def get_default_cloud() -> str:
    """Return default cloud."""
    for key, value in SUPPORTED_CLOUDS.items():
        if value.get("default"):
            return key
    raise ElementMissing


def get_preset_account_cloud() -> dict[str, str]:
    """Return preset account data for cloud login."""
    username: str = bytes.fromhex(
        format((PRESET_ACCOUNT_DATA[0] ^ PRESET_ACCOUNT_DATA[1]), "X"),
    ).decode("utf-8", errors="ignore")
    password: str = bytes.fromhex(
        format((PRESET_ACCOUNT_DATA[0] ^ PRESET_ACCOUNT_DATA[2]), "X"),
    ).decode("utf-8", errors="ignore")

    return {
        "username": username,
        "password": password,
        "cloud_name": get_default_cloud(),
    }


block = "*"


def _mask_token(token: str) -> str:
    """Mask token but keep first 5 chars."""
    if not token:
        return token

    visible = token[:5]
    return visible + block * max(0, len(token) - len(visible))


def _redact_data(data: str) -> str:
    """Redact sensitive data."""
    # Mask credential / PII field values first (before the pattern scan
    # below): these carry LAN tokens, cloud session-key material, and the raw
    # login account, so a request/response must never reach the log in full.
    # Handles both JSON (``"token": "abc"``) and dict-repr (``'key': 'abc'``)
    # shapes reaching this function via ``str(raw)`` / ``str(data)``.
    # ``[A-Za-z]*(?:token|key)`` also covers ``accessToken`` / ``accessKey``;
    # the ``privateKey2`` cert response carries ``privateKeyValue`` (the
    # encrypted AP private key that keys the frame MD5 signature) and ``keyId``;
    # ``randomData`` is the login response's session IV material; and
    # ``loginAccount`` is the raw email / phone / username, which the pattern
    # scan below misses for plain (non-email, non-phone) usernames.
    #
    # The value's closing quote is matched to its opening quote via the ``\3``
    # backreference, and the value body consumes escape units
    # (``\\.``) or any non-closing, non-backslash char. A value that contains
    # the opposite quote char (e.g. ``o'brien@x.com``, which ``str(dict)``
    # wraps in double quotes) or an escaped same quote therefore no longer
    # terminates the match early and leak its tail. ``\2`` does the same for
    # the field-name quotes.
    data = re.sub(
        r"((['\"])(?:[A-Za-z]*(?:token|key)|privateKeyValue|keyId"
        r"|randomData|loginAccount)\2"
        r"\s*:\s*(['\"]))((?:\\.|(?!\3)[^\\])*)\3",
        lambda m: m.group(1) + _mask_token(m.group(4)) + m.group(3),
        data,
        flags=re.IGNORECASE,
    )
    # The account router sends the account name as reversible hex ciphertext
    # under ``userName``; mask it in full (it matches none of the patterns
    # below and carries no debug value). Same quote-matching rules as above.
    data = re.sub(
        r"((['\"])userName\2\s*:\s*(['\"]))((?:\\.|(?!\3)[^\\])*)\3",
        lambda m: m.group(1) + block * len(m.group(4)) + m.group(3),
        data,
        flags=re.IGNORECASE,
    )
    patterns = [
        # Email
        r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
        # Phone number
        r"(?:\+?\d{1,3})?[-.\s]?(?:\(?\d{2,4}\)?[-.\s]?)?\d{3,4}[-.\s]?\d{4}",
        # Credit card
        r"\b(?:\d[ -]*?){13,19}\b",
        # BTC address
        r"\b(?:bc1|[13])[a-zA-HJ-NP-Z0-9]{25,62}\b",
        # IPv4
        r"\b(?:\d{1,3}\.){3}\d{1,3}\b",
        # Simple street address
        (
            r"\b\d{1,5}\s+[A-Za-z0-9\s]{3,40}"
            r"(?:Street|St|Avenue|Ave|Road|Rd|Drive|Dr|Lane|Ln|Way|Boulevard|Blvd)\b"
        ),
    ]

    for pattern in patterns:
        data = re.sub(
            pattern,
            lambda m: _mask_token(m.group(0)),
            data,
            flags=re.IGNORECASE,
        )

    return data


def _day_report_error(code: object, message: object) -> CloudError:
    """Return the error matching a dayReportV2 error payload."""
    error_code = code if isinstance(code, int) else -1
    text = f"{error_code}: {message}"
    if error_code in AUTH_ERROR_CODES:
        return CloudAuthError(text)
    return CloudError(text)


def _request_failure(error: Exception) -> CloudErrorCode:
    """Separate an unreachable service from a malformed reply."""
    if isinstance(error, TimeoutError):
        return CloudErrorCode.CLOUD_TIMEOUT
    if isinstance(error, ClientConnectionError):
        return CloudErrorCode.CLOUD_UNAVAILABLE
    return CloudErrorCode.CLOUD_INVALID_RESPONSE


def _hex_pair(token: str, key: str) -> bool:
    """Check that both fields decode to nonempty byte strings."""
    return all(re.fullmatch(r"(?:[a-fA-F0-9]{2})+", value) for value in (token, key))


def _parse_token_list(
    response: dict[str, Any] | None,
    udp_id: str | None,
    *,
    require_hex: bool,
) -> dict[str, str] | None:
    """Return the last matching token/key pair without logging credentials."""
    tokens = response.get("tokenlist") if isinstance(response, Mapping) else None
    if not isinstance(tokens, list):
        tokens = []
    _LOGGER.debug("get_cloud_keys() returned %s token entries", len(tokens))
    result = None
    for entry in tokens:
        # A malformed later response must not invalidate earlier candidates.
        if not isinstance(entry, Mapping) or entry.get("udpId") != udp_id:
            continue
        token = entry.get("token")
        key = entry.get("key")
        if isinstance(token, str) and isinstance(key, str):
            # A malformed primary pair cannot be probed and must not suppress
            # later homes or the v1 fallback during discovery.
            if require_hex and not _hex_pair(token, key):
                continue
            result = {"token": token.lower(), "key": key.lower()}
    return result


def bytes_to_dec_string(data: bytes) -> bytes:
    """Encode an appliance frame as the cloud ``order`` plaintext.

    Each byte is rendered as a SIGNED decimal (Java ``byte``: -128..127),
    comma-joined and UTF-8 encoded -- the exact plaintext the cloud expects
    before AES, mirroring the app's ``bytesToDecString``. The result is returned
    as ``bytes`` so it is fed to :meth:`CloudSecurity.aes_encrypt` as-is (a
    ``str`` there would be hex-decoded instead).
    """
    return ",".join(
        str(b - SIGNED_BYTE_MODULUS if b > SIGNED_BYTE_MAX else b) for b in data
    ).encode("utf-8")


def dec_string_to_bytes(dec_string: str) -> bytes:
    """Decode a cloud ``reply`` plaintext back into an appliance frame.

    Inverse of :func:`bytes_to_dec_string`: the decrypted reply is a comma-joined
    list of signed decimals; parse each, clamp to the signed-byte range and mask
    to an unsigned byte (mirrors the app's ``decStringToBytes``). An empty string
    yields an empty frame.
    """
    if not dec_string:
        return b""
    result = bytearray()
    for value in dec_string.split(","):
        number = int(value.strip())
        number = max(SIGNED_BYTE_MIN, min(SIGNED_BYTE_MAX, number))
        result.append(number & (SIGNED_BYTE_MODULUS - 1))
    return bytes(result)


class MideaCloud:
    """Midea Cloud."""

    def __init__(
        self,
        session: ClientSession,
        security: CloudSecurity,
        app_id: str,
        app_key: str,
        account: str,
        password: str,
        api_url: str,
    ) -> None:
        """Initialize Midea Cloud."""
        self._device_id = CloudSecurity.get_deviceid(account)
        self._session = session
        self._security = security
        self._api_lock = Lock()
        self._app_id = app_id
        self._app_key = app_key
        self._account = account
        self._password = password
        self._api_url = api_url
        self._access_token: str | None = None
        self._uid: str | None = None
        self._login_id = ""
        self._login_valid = False
        self._session_generation = 0
        self._last_api_code: int | None = None
        self._request_error: CloudErrorCode | None = None

    def _make_general_data(self) -> dict[Any, Any]:
        return {}

    @property
    def login_failure(self) -> SetupFailure:
        """Describe a failed login without issuing another request."""
        return self.request_failure(
            SetupStage.CLOUD_LOGIN,
            CloudErrorCode.CLOUD_LOGIN_FAILED,
        )

    def request_failure(
        self,
        stage: SetupStage,
        fallback: CloudErrorCode,
    ) -> SetupFailure:
        """Describe a failed operation without exposing the response body."""
        code = self._request_error or fallback
        if stage == SetupStage.CLOUD_QUERY and code == CloudErrorCode.CLOUD_TIMEOUT:
            code = CloudErrorCode.CLOUD_QUERY_TIMEOUT
        return SetupFailure(stage, code, cloud_error_code=self._last_api_code)

    def _token_result(
        self,
        response: dict[str, Any] | None,
        udp_id: str,
        method: int,
        *,
        bulk: bool,
    ) -> dict[str, str] | None:
        """Keep failed lookups distinct from a later default-key LAN probe."""
        pair = _parse_token_list(response, udp_id, require_hex=not bulk)
        if pair:
            return pair
        if response is None:
            code = self._request_error or (
                CloudErrorCode.CLOUD_API_ERROR
                if self._last_api_code
                else CloudErrorCode.CLOUD_INVALID_RESPONSE
            )
        elif not isinstance(response, Mapping) or not isinstance(
            response.get("tokenlist"),
            list,
        ):
            code = CloudErrorCode.CLOUD_INVALID_RESPONSE
        elif any(
            isinstance(item, Mapping) and item.get("udpId") == udp_id
            for item in response["tokenlist"]
        ):
            code = CloudErrorCode.TOKEN_INVALID
        else:
            code = CloudErrorCode.TOKEN_UNAVAILABLE
        record_connection_error(
            SetupFailure(
                SetupStage.TOKEN_LOOKUP,
                code,
                method,
                self._last_api_code,
            ),
        )
        return None

    @property
    def last_api_code(self) -> int | None:
        """Return the business code from the most recent API response."""
        return self._last_api_code

    @property
    def session_generation(self) -> int:
        """Return the generation of the currently installed login session."""
        return self._session_generation

    async def _api_request(
        self,
        endpoint: str,
        data: dict[str, Any],
        header: dict[str, Any] | None = None,
    ) -> dict | None:
        self._last_api_code = None
        self._request_error = None
        header = header or {}
        if not data.get("reqId"):
            data.update({"reqId": token_hex(16)})
        if not data.get("stamp"):
            data.update(
                {"stamp": datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S")},
            )
        random = str(int(time.time()))
        url = self._api_url + endpoint
        dump_data = json.dumps(data)
        sign = self._security.sign("", dump_data, random)
        header.update(
            {
                "content-type": "application/json; charset=utf-8",
                "secretVersion": "1",
                "sign": sign,
                "random": random,
            },
        )
        if self._uid is not None:
            header.update({"uid": self._uid})
        if self._access_token is not None:
            header.update({"accessToken": self._access_token})
        for _ in range(3):
            try:
                async with self._api_lock:
                    r = await self._session.request(
                        "POST",
                        url,
                        headers=header,
                        data=dump_data,
                        timeout=ClientTimeout(10),
                    )
                    raw = await r.read()
                    response = json.loads(raw)
                    self._request_error = None
                    break
            except (TimeoutError, ClientConnectionError, json.JSONDecodeError) as e:
                self._request_error = _request_failure(e)
                _LOGGER.warning(
                    "Cloud request failed endpoint=%s error=%s",
                    endpoint,
                    self._request_error,
                )
        else:
            return None

        if not isinstance(response, dict):
            _LOGGER.warning(
                "Invalid Midea cloud response for %s: expected a JSON object",
                endpoint,
            )
            return None
        raw_code = response.get("code")
        code = None
        if isinstance(raw_code, (int, str)) and not isinstance(raw_code, bool):
            with suppress(ValueError):
                code = int(raw_code)
        if code is None:
            _LOGGER.warning(
                "Invalid Midea cloud response for %s: 'code' must be an integer",
                endpoint,
            )
            return None
        self._last_api_code = code

        payload = response.get("data")
        if code == 0 and not isinstance(payload, dict):
            _LOGGER.warning(
                "Invalid Midea cloud response for %s: 'data' must be an object",
                endpoint,
            )
            return None

        if endpoint in SENSITIVE_AUTH_ENDPOINTS:
            # Login replies contain identifiers and session credentials.
            _LOGGER.debug("Midea cloud authentication response received")
        else:
            _LOGGER.debug(
                "Midea cloud API url: %s, \n data: %s, \n response: %s",
                url,
                _redact_data(str(data)),
                _redact_data(str(raw)),
            )
        return payload if code == 0 else None

    async def _get_login_id(self) -> str | None:
        data = self._make_general_data()
        data.update({"loginAccount": f"{self._account}"})
        if response := await self._api_request(
            endpoint="/v1/user/login/id/get",
            data=data,
        ):
            return response.get("loginId")
        return None

    async def login(self) -> bool:
        """Authenticate."""
        raise NotImplementedError

    async def login_with_backoff(self) -> bool:
        """Authenticate once, with account-safe backoff after failures.

        A cloud sender may ask for authentication from several appliance
        refresh tasks at once. Serialize those calls and suppress attempts
        during the capped backoff window so one rejected account cannot cause a
        tight login loop or a notification storm.
        """
        key = (type(self).__name__, self._account, self._password)
        loop_locks = _LOGIN_LOCKS.setdefault(
            asyncio.get_running_loop(),
            WeakValueDictionary(),
        )
        lock = loop_locks.setdefault(key, Lock())
        async with lock:
            if self._login_valid:
                return True
            failures, retry_at = _LOGIN_BACKOFF_STATE.get(key, (0, 0.0))
            remaining = retry_at - time.monotonic()
            if remaining > 0:
                _LOGGER.debug(
                    "Cloud login backoff active for %.1f seconds",
                    remaining,
                )
                return False
            success = await self.login()
            if success:
                self._login_valid = True
                self._session_generation += 1
                _LOGIN_BACKOFF_STATE.pop(key, None)
                return True
            index = min(
                failures,
                len(CLOUD_LOGIN_BACKOFF_SECONDS) - 1,
            )
            delay = CLOUD_LOGIN_BACKOFF_SECONDS[index]
            jitter = _LOGIN_RANDOM.uniform(0.0, delay * CLOUD_LOGIN_BACKOFF_JITTER)
            retry_at = time.monotonic() + delay + jitter
            _LOGIN_BACKOFF_STATE[key] = (
                failures + 1,
                retry_at,
            )
            return False

    def invalidate_login(self, expected_generation: int | None = None) -> bool:
        """Forget a session if it is still the one used by a failed request."""
        if (
            expected_generation is not None
            and expected_generation != self._session_generation
        ):
            return False
        self._login_valid = False
        return True

    @staticmethod
    async def get_default_keys() -> dict[int, dict[str, Any]]:
        """Get default cloud keys."""
        return DEFAULT_KEYS

    async def get_cloud_keys(
        self,
        appliance_id: int,
        *,
        validate: bool = False,
    ) -> dict[int, dict[str, Any]]:
        """Collect all derived candidates in the original compatibility order."""
        keys: dict[int, dict[str, Any]] = {}
        methods = self._udp_id_methods(appliance_id)
        async for method, pair in self._iter_cloud_keys(
            appliance_id,
            methods,
            bulk=True,
        ):
            # Keep the historical bulk API permissive for existing callers.
            if validate and not _hex_pair(pair["token"], pair["key"]):
                record_connection_error(
                    SetupFailure(
                        SetupStage.TOKEN_LOOKUP,
                        CloudErrorCode.TOKEN_INVALID,
                        method,
                    ),
                )
                continue
            keys.setdefault(method, pair)
        return {method: keys[method] for method in UDP_ID_METHODS if method in keys}

    def _udp_id_methods(self, appliance_id: int) -> dict[str, int]:
        """Keep the first method when derived IDs coincide."""
        methods: dict[str, int] = {}
        for method in UDP_ID_METHODS:
            derived = self._security.get_udp_id(appliance_id, method)
            if derived is not None:
                methods.setdefault(derived, method)
        return methods

    async def iter_cloud_keys(
        self,
        appliance_id: int,
        udp_id: str | None = None,
    ) -> AsyncIterator[_KeyCandidate]:
        """Yield credentials on demand. Stop consuming after LAN success.

        An advertised ID is an unverified hint. Keep its known method label
        when possible and never request an ID twice in one home/API scope.
        """
        methods = self._udp_id_methods(appliance_id)
        if (
            isinstance(udp_id, str)
            and re.fullmatch(r"[a-fA-F0-9]{32}", udp_id)
            and int(udp_id, 16)
        ):
            preferred = udp_id.lower()
            methods = {preferred: methods.get(preferred, _DISCOVERY_UDP_ID), **methods}
        seen: set[tuple[str, str]] = set()
        async for method, pair in self._iter_cloud_keys(
            appliance_id,
            methods,
            bulk=False,
        ):
            # Different homes or API versions can return the same credentials.
            identity = (pair["token"], pair["key"])
            if identity in seen:
                continue
            seen.add(identity)
            yield method, pair

    async def _iter_cloud_keys(
        self,
        appliance_id: int,
        methods: dict[str, int],
        *,
        bulk: bool,
    ) -> AsyncIterator[_KeyCandidate]:
        """Request one v1 candidate at a time."""
        for udp_id, method in methods.items():
            data = self._make_general_data()
            # The MSmartHome ("SmartHome") cloud rejects getToken with
            # 3004 "value is illegal" unless the appliance id is also sent as
            # `applianceCodes`; the official app includes it. Harmless on other
            # clouds, which ignore the extra field.
            data.update({"udpid": udp_id, "applianceCodes": str(appliance_id)})
            response = await self._api_request(
                endpoint="/v1/iot/secure/getToken",
                data=data,
            )
            if keys := self._token_result(response, udp_id, method, bulk=bulk):
                yield method, keys

    @property
    def _cert_private_key_alias(self) -> str:
        """Return the privateKey alias for this cloud's work mode.

        First-party OBM accounts (every cloud in SUPPORTED_CLOUDS) use the AKA
        path; an OEM/open-platform subclass overrides this with the
        ``privateKey2`` endpoint.
        """
        return CERT_PRIVATE_KEY_ALIAS

    def _decrypt_cert_value(self, value: str) -> str:
        """Decrypt a privateKey ``privateKeyValue`` field.

        MSmartPrivateKeyVerify decrypts this value differently per work mode:

        - first-party OBM accounts (personal 美的美居 / MSmartHome, the logins
          this library uses) key an AES-128-ECB blob with the per-session data
          key -- the same key ``set_aes_keys`` stores at login
          (``MSContext.getDataKeyBytes()`` is that key's UTF-8 bytes, with a
          ``null`` IV, i.e. ECB);
        - the open-platform (isInlandOpen) build keys an AES-128-CBC blob with
          ``sha256(accessToken[7:])[:16]`` and carries the IV in the first
          16 bytes;
        - the legacy data-key scheme uses the compiled-in fixed app key (ECB).

        Try the session-key ECB scheme first (the path these accounts take), then
        the token CBC scheme, then the legacy fixed-key ECB, so a value from any
        build decrypts. A wrong result is silent -- it only surfaces later as a
        rejected handshake signature -- so the session-key path must come first.
        """
        session_key = self._security.session_key
        if session_key is not None:
            try:
                return self._security.aes_decrypt(value, session_key, b"0")
            except (ValueError, UnicodeDecodeError):
                _LOGGER.debug("privateKey session-key decrypt failed, trying CBC")
        token = self._access_token or ""
        # CBC: key = sha256(accessToken[7:])[:16], iv = value[:16], ct = value[16:].
        has_token = len(token) > CERT_TOKEN_PREFIX_LENGTH
        has_iv = len(value) > CERT_CBC_IV_HEX_LENGTH
        if has_token and has_iv:
            try:
                digest = sha256(
                    token[CERT_TOKEN_PREFIX_LENGTH:].encode("ascii"),
                ).digest()
                key = digest[:16]
                iv = bytes.fromhex(value[:CERT_CBC_IV_HEX_LENGTH])
                return self._security.aes_decrypt(
                    value[CERT_CBC_IV_HEX_LENGTH:],
                    key,
                    iv,
                )
            except (ValueError, UnicodeDecodeError):
                _LOGGER.debug("privateKey CBC decrypt failed, trying ECB")
        # ECB: legacy data-key scheme (MSContext.getDataKeyBytes()).
        try:
            return self._security.aes_decrypt_with_fixed_key(value)
        except (ValueError, UnicodeDecodeError):
            # A malformed value exhausts every scheme; return the empty-string
            # failure sentinel so callers produce their established None result
            # instead of propagating a decode exception.
            _LOGGER.warning("privateKey2 decrypt failed for all schemes")
            return ""

    async def apply_cert(self) -> CertBundle | None:
        """Provision an app certificate for udp_version>=4 LAN control.

        Fetches the ``keyId`` and AP private key (the work-mode privateKey
        alias), generates a local EC key pair and PKCS#10 CSR, and exchanges it
        for a signed certificate chain (``applyCertByP10``). Returns the material
        the TLS handshake needs, or ``None`` when the cloud does not provision
        certs (for example the appsmb legacy backend).
        """
        if "alias=" not in self._api_url:
            _LOGGER.debug("Cloud %s does not provision certs", self._api_url)
            return None
        private_key = await self._get_cert_private_key()
        if private_key is None:
            return None
        key_id, ap_private_key = private_key
        ec_key = generate_ec_keypair()
        data = self._make_general_data()
        data.update(
            {
                "templatePolicyId": CERT_TEMPLATE_POLICY_ID,
                "certType": CERT_TYPE_APP,
                "requestId": token_hex(16),
                "appId": "",
                "p10": build_csr(ec_key, key_id),
            },
        )
        response = await self._api_request(
            endpoint=CERT_APPLY_ALIAS,
            data=data,
        )
        if not response:
            _LOGGER.warning("applyCertByP10 returned no certificate")
            return None
        cert = response.get("cert")
        superior = response.get("superiorCert") or []
        # Guard every entry we b64decode below: a chain like [None, cert] clears
        # the length check but raises inside base64.b64decode, and the CLI
        # provisioning caller does not catch it, so discovery would abort
        # instead of skipping the affected TLS device.
        if (
            not isinstance(cert, str)
            or len(superior) < CERT_SUPERIOR_MIN
            or not all(isinstance(entry, str) for entry in superior[:CERT_SUPERIOR_MIN])
        ):
            _LOGGER.warning("applyCertByP10 response missing cert chain")
            return None
        return CertBundle(
            cert_private_key=ec_key,
            app_cert=base64.b64decode(cert),
            center_cert=base64.b64decode(superior[CERT_SUPERIOR_CENTER]),
            root_cert=base64.b64decode(superior[CERT_SUPERIOR_ROOT]),
            ap_private_key=ap_private_key,
            key_id=key_id,
        )

    async def _get_cert_private_key(self) -> tuple[str, str] | None:
        """Return the ``(key_id, ap_private_key)`` pair from the privateKey API.

        First-party inland accounts request ``bizGroup = "msmart,datakey"``; the
        response carries the encrypted AP private key under the ``msmart`` array
        and the plaintext ``keyId`` under ``datakey`` (MSmartPrivateKeyVerify).
        """
        data = self._make_general_data()
        data.update({"bizGroup": "msmart,datakey"})
        response = await self._api_request(
            endpoint=self._cert_private_key_alias,
            data=data,
        )
        if not response:
            _LOGGER.warning("privateKey returned no data")
            return None
        datakey = response.get("datakey") or []
        # datakey[0] must be a mapping before we read keyId from it; a payload
        # like datakey=[None] clears the nonempty check but raises AttributeError
        # on .get(), and that escapes apply_cert and stops CLI discovery.
        if not datakey or not isinstance(datakey[0], Mapping):
            _LOGGER.warning("privateKey response missing datakey")
            return None
        # keyId is plaintext (it seeds the CSR common name); the AP private key
        # value is encrypted.
        key_id = datakey[0].get("keyId")
        ap_private_key = None
        for entry in response.get("msmart") or []:
            if entry.get("privateKeyName") == AP_PRIVATE_KEY_NAME:
                ap_private_key = self._decrypt_cert_value(
                    entry.get("privateKeyValue", ""),
                )
                break
        if not key_id or not ap_private_key:
            _LOGGER.warning("privateKey response missing keyId or AP private key")
            return None
        return key_id, ap_private_key

    @staticmethod
    async def get_cloud_servers() -> dict[int, str]:
        """Get available cloud servers."""
        return {i: cloud for i, cloud in enumerate(SUPPORTED_CLOUDS, start=1)}

    async def list_home(self) -> dict[int, Any] | None:
        """List homes."""
        return {1: "My home"}

    async def list_appliances(
        self,
        home_id: str | None,
    ) -> dict[int, dict[str, Any]] | None:
        """List appliances."""
        raise NotImplementedError

    async def get_device_info(self, device_id: int) -> dict[str, Any] | None:
        """Get device information."""
        if (response := await self.list_appliances(home_id=None)) and (
            int(device_id) in response
        ):
            return cast("dict", response[device_id])
        return None

    def set_access_token(self, access_token: str) -> None:
        """Use an externally obtained access token instead of logging in."""
        self._access_token = access_token

    async def get_day_report(self, appliance_id: int) -> dict[str, Any] | None:
        """Get the dayReportV2 usage report of an appliance.

        The report is served by the per-cloud proxy under
        :data:`DAY_REPORT_ALIAS` and requires a user access token: the LAN
        ``token``/``key`` are rejected with 40002.

        Returns
        -------
        dict[str, Any] | None
            The raw report result, or None when the cloud holds no report for
            the appliance.

        Raises
        ------
        CloudAuthError
            If no access token is available or the cloud rejected it.
        CloudError
            If the cloud does not provide usage reports, could not be reached,
            or answered with an error.

        """
        data = await self.request_signed_proxy(
            DAY_REPORT_ALIAS,
            {"msg": DAY_REPORT_MESSAGE, "params": {"applianceId": str(appliance_id)}},
        )
        error_code = data.get("code")
        if error_code is not None:
            raise _day_report_error(error_code, data.get("msg", ""))
        if str(data.get("retCode")) != "0":
            raise _day_report_error(0, data.get("desc", data.get("retCode")))
        result = data.get("result")
        return result if isinstance(result, dict) else None

    async def request_signed_proxy(
        self,
        alias: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Send a signed request using the current user access token."""
        if not self._access_token:
            msg = "No Midea cloud access token"
            raise CloudAuthError(msg)
        if "alias=" not in self._api_url:
            msg = "Midea cloud does not provide a signed proxy"
            raise CloudError(msg)
        url = f"{self._api_url}{alias}"
        # The proxy validates the same request signature as the rest of the cloud
        # API; without these headers it answers 44001 "sign is empty".
        random = str(int(time.time()))
        dump_data = json.dumps(payload)
        sign = self._security.sign("", dump_data, random)
        if sign is None:
            msg = "Midea cloud cannot sign the proxy request"
            raise CloudError(msg)
        headers = {
            "content-type": "application/json; charset=utf-8",
            "accessToken": self._access_token,
            "secretVersion": "1",
            "sign": sign,
            "random": random,
        }
        try:
            async with self._api_lock:
                response = await self._session.request(
                    "POST",
                    url,
                    headers=headers,
                    data=dump_data,
                    timeout=DAY_REPORT_TIMEOUT,
                    allow_redirects=False,
                )
                data: Any = await response.json(content_type=None)
        except (ClientError, TimeoutError, ValueError):
            msg = "Midea cloud proxy request failed"
            raise CloudError(msg) from None
        if not isinstance(data, dict):
            msg = "Unexpected Midea cloud proxy response"
            raise CloudError(msg)
        return data

    async def send_transparent(
        self,
        appliance_code: int | str,
        data: bytes,
    ) -> bytes | None:
        """Send one appliance frame to the device through the cloud.

        ``data`` is the same plaintext ``0xAA`` application frame the LAN path
        builds (``MessageRequest.serialize()``) -- for a query or a control set
        alike. It is encoded with :func:`bytes_to_dec_string` and AES-encrypted
        under the login session key to form the ``order``, then posted to
        :data:`TRANSPARENT_SEND_ALIAS`. The session key auto-selects ECB (Meiju
        inland) or CBC (MSmart/overseas) -- the same key path that already
        decrypts each appliance ``sn`` in ``list_appliances``.

        Returns
        -------
        bytes | None
            The decoded appliance response frame when the cloud returned one
            synchronously, otherwise None. A None reply means the command was
            accepted but no synchronous answer arrived (e.g. the device is
            offline, or the reply is delivered asynchronously -- the cloud
            answers business code 1306), which ``_api_request`` collapses to
            None; it is not an error for a best-effort send.

        Raises
        ------
        CloudAuthError
            If no access token is available.
        CloudError
            If the cloud does not expose the transparent proxy alias.

        """
        if not self._access_token:
            msg = "No Midea cloud access token"
            raise CloudAuthError(msg)
        if "alias=" not in self._api_url:
            msg = f"Cloud {self._api_url} does not support transparent control"
            raise CloudError(msg)
        order = self._security.aes_encrypt(bytes_to_dec_string(data)).hex()
        # Seed the per-cloud general fields first (like every other business
        # method), then add the transparent-send fields. Meiju's general data is
        # empty so its body is unchanged, while MSmart/SmartHome bodies gain the
        # clientType/appId/deviceId fields that cloud expects alongside the order.
        body = self._make_general_data()
        body.update(
            {
                "applianceCode": str(appliance_code),
                "order": order,
                "timestamp": "true",
                "isFull": "false",
            },
        )
        response = await self._api_request(
            endpoint=TRANSPARENT_SEND_ALIAS,
            data=body,
        )
        if response and (reply := response.get("reply")):
            return dec_string_to_bytes(self._security.aes_decrypt(reply))
        return None

    @staticmethod
    def _get_lua_download_metadata(
        path: str,
        response: dict[str, Any],
        sn: str,
    ) -> tuple[str, Path] | None:
        """Validate lua download metadata and build a safe destination path."""
        url = response.get("url")
        file_name_value = response.get("fileName")
        file_name = (
            Path(file_name_value).name if isinstance(file_name_value, str) else ""
        )
        if not isinstance(url, str) or not url or file_name in {"", ".."}:
            _LOGGER.warning("Invalid lua metadata for appliance %s.", sn)
            return None
        return url, Path(path) / file_name

    async def download_lua(
        self,
        path: str,
        device_type: int,
        sn: str,
        model_number: int | str | None = None,
        manufacturer_code: str = "0000",
    ) -> str | None:
        """Download lua integration."""
        raise NotImplementedError

    async def download_plugin(
        self,
        path: str,
        device_type: int,
        sn: str,
    ) -> str | None:
        """Download lua integration."""
        raise NotImplementedError


class MeijuCloud(MideaCloud):
    """Meiju Cloud."""

    def __init__(
        self,
        cloud_name: str,
        session: ClientSession,
        account: str,
        password: str,
    ) -> None:
        """Initialize Meiju Cloud."""
        cloud_data = SUPPORTED_CLOUDS[cloud_name]
        super().__init__(
            session=session,
            security=MeijuCloudSecurity(
                login_key=cloud_data["login_key"],
                iot_key=cloud_data["iot_key"],
                hmac_key=cloud_data["hmac_key"],
            ),
            app_id=cloud_data["app_id"],
            app_key=cloud_data["app_key"],
            account=account,
            password=password,
            api_url=cloud_data["api_url"],
        )

    def _make_general_data(self) -> dict[str, Any]:
        return {
            "src": self._app_id,
            "format": "2",
            "stamp": datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S"),
            "platformId": "1",
            "deviceId": self._device_id,
            "reqId": token_hex(16),
            "uid": self._uid,
            "clientType": "1",
            "appId": self._app_id,
            "language": "en_US",
        }

    async def login(self) -> bool:
        """Authenticate to Meiju Cloud."""
        if login_id := await self._get_login_id():
            self._login_id = login_id
            stamp = datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S")
            data = {
                "iotData": {
                    "clientType": 1,
                    "deviceId": self._device_id,
                    "iampwd": self._security.encrypt_iam_password(
                        self._login_id,
                        self._password,
                    ),
                    "iotAppId": self._app_id,
                    "loginAccount": self._account,
                    "password": self._security.encrypt_password(
                        self._login_id,
                        self._password,
                    ),
                    "reqId": token_hex(16),
                    "stamp": stamp,
                },
                "data": {
                    "appKey": self._app_key,
                    "deviceId": self._device_id,
                    "platform": 2,
                },
                "timestamp": stamp,
                "stamp": stamp,
            }
            if response := await self._api_request(
                endpoint="/mj/user/login",
                data=data,
            ):
                self._access_token = response["mdata"]["accessToken"]
                self._security.set_aes_keys(
                    self._security.aes_decrypt_with_fixed_key(response["key"]),
                    b"0",
                )

                return True
        _LOGGER.warning("Meiju Cloud login failed for device %s", self._device_id)
        return False

    async def list_home(self) -> dict[int, Any] | None:
        """List Meiju Cloud homes."""
        if response := await self._api_request(
            endpoint="/v1/homegroup/list/get",
            data={},
        ):
            homes = {}
            if not isinstance(response.get("homeList"), list):
                return None
            for home in response["homeList"]:
                homes.update({int(home["homegroupId"]): home["name"]})
            return homes
        return None

    async def _iter_cloud_keys(
        self,
        appliance_id: int,
        methods: dict[str, int],
        *,
        bulk: bool,
    ) -> AsyncIterator[_KeyCandidate]:
        """Get keys for device from the Meiju cloud.

        Meiju retired the `/v1/iot/secure/getToken` endpoint the base class uses:
        its gateway now answers `{"code": 40404}` / "the access address does not
        exist", so no keys come back at all and every V3 device fails to
        authenticate with "Can't get available token from Midea server".

        The replacement is `/v2/iot/secure/getToken`, which additionally requires
        `homegroupId` and expects `applianceCodes` as a list -- passing the plain
        string the v1 endpoint accepted makes it answer `1002 none parameter is
        found`.

        Falls back to the inherited v1 implementation when v2 yields no primary
        method, merging a method 0 result so v1 methods 1 and 2 remain available.
        """
        homes = await self.list_home()
        collected: dict[int, dict[str, str]] = {}
        primary = False
        for home_id in homes or {}:
            for udp_id, method in methods.items():
                data = self._make_general_data()
                data.update(
                    {
                        "homegroupId": str(home_id),
                        "udpid": udp_id,
                        "applianceCodes": [str(appliance_id)],
                    },
                )
                response = await self._api_request(
                    endpoint="/v2/iot/secure/getToken",
                    data=data,
                )
                if keys := self._token_result(response, udp_id, method, bulk=bulk):
                    primary |= method in PRIMARY_UDP_ID_METHODS
                    if bulk:
                        # Keep the last v2 result per method across homes.
                        collected[method] = keys
                    else:
                        yield method, keys
            # A method 0 or unknown ID must not hide a later home's primary IDs.
            if primary:
                break
        for candidate in collected.items():
            yield candidate
        if primary:
            return
        async for candidate in super()._iter_cloud_keys(
            appliance_id,
            methods,
            bulk=bulk,
        ):
            yield candidate

    async def list_appliances(
        self,
        home_id: str | None,
    ) -> dict[int, dict[str, Any]] | None:
        """List Meiju Cloud devices."""
        data = {"homegroupId": home_id}
        if response := await self._api_request(
            endpoint="/v1/appliance/home/list/get",
            data=data,
        ):
            appliances = {}
            if not isinstance(response.get("homeList"), list):
                return None
            for home in response["homeList"]:
                # Empty homes can omit roomList or return null.
                rooms = home.get("roomList")
                if rooms is None:
                    continue
                if not isinstance(rooms, list):
                    return None
                for room in rooms:
                    if not isinstance(room.get("applianceList"), list):
                        return None
                    for appliance in room["applianceList"]:
                        model_number = _normalize_model_number(
                            appliance.get("modelNumber"),
                        )
                        device_info = {
                            "name": appliance.get("name"),
                            "type": int(appliance.get("type"), 16),
                            "sn": (
                                self._security.aes_decrypt(appliance.get("sn"))
                                if appliance.get("sn")
                                else ""
                            ),
                            "sn8": appliance.get("sn8", "00000000"),
                            "model_number": model_number,
                            "manufacturer_code": appliance.get(
                                "enterpriseCode",
                                "0000",
                            ),
                            "model": appliance.get("productModel"),
                            "online": appliance.get("onlineStatus") == "1",
                        }
                        sn8 = device_info.get("sn8")
                        if not sn8 or len(sn8) == 0:
                            device_info["sn8"] = "00000000"
                        model = device_info.get("model")
                        if not model or len(model) == 0:
                            device_info["model"] = device_info["sn8"]
                        appliances[int(appliance["applianceCode"])] = device_info
            return appliances
        return None

    async def get_device_info(self, device_id: int) -> dict[str, Any] | None:
        """Get device information.

        API url: https://mp-prod.smartmidea.net/mas/v5/app/proxy?alias=/v1/appliance/info/get
        header:
        input: {'applianceCode': 21000***830**18,
            'reqId': 'b11bb9083be6d77906fe1c9f019cdea0', 'stamp': '20240710092728'}
        response: b'{"code":0,"msg":null,"data":{"id":null,
            "applianceCode":21000***830**18,
            "sn":"7105f17f36a6afcce272f8053e2be60fd74b1a4baca120afaad83011bb50e8d5f3678bf88e32ea11885394e1a32c9c0e",
            "onlineStatus":1,"type":"0xDB","modelNumber":"12877",
            "name":"device_name_bytearray",
            "des":null,"activeStatus":1,"activeTime":"2024-06-12 10:45:45",
            "masterId":null,"wifiVersion":"059009012205","enterprise":"0000",
            "isOtherEquipment":null,"attrs":null,"roomName":null,
            "btMac":"54B8740FA801","btToken":null,"hotspotName":null,
            "isBluetooth":0,"bindType":null,"ability":null,"nameChanged":null,
            "sn8":"38127874","supportWot":false,"templateOfTSL":null,
            "shadowLevel":null,"smartProductId":10004256,"brand":null}}'
        """
        data = {"applianceCode": device_id}
        if response := await self._api_request(
            endpoint="/v1/appliance/info/get",
            data=data,
        ):
            model_number = _normalize_model_number(response.get("modelNumber"))
            model_type = response.get("type")
            device_info = {
                "name": response.get("name"),
                "type": int(model_type, 16) if model_type else 0,
                "sn": self._security.aes_decrypt(response.get("sn") or ""),
                "sn8": response.get("sn8", "00000000"),
                "model_number": model_number,
                "manufacturer_code": response.get("enterpriseCode", "0000"),
                "model": response.get("productModel"),
                "online": response.get("onlineStatus") == "1",
                "des": response.get("des", None),
                "active_status": response.get("activeStatus", None),
                "active_time": response.get("activeTime", None),
                "master_id": response.get("masterId", None),
                "wifi_version": response.get("wifiVersion", None),
                "enterprise": response.get("enterprise", None),
                "is_other_equipment": response.get("isOtherEquipment", None),
                "attrs": response.get("attrs", None),
                "room_name": response.get("roomName", None),
                "bt_mac": response.get("btMac", None),
                "bt_token": response.get("btToken", None),
                "hotspot_name": response.get("hotspotName", None),
                "is_bluetooth": response.get("isBluetooth", None),
                "bind_type": response.get("bindType", None),
                "ability": response.get("ability", None),
                "name_changed": response.get("nameChanged", None),
                "support_wot": response.get("supportWot", None),
                "template_of_tsl": response.get("templateOfTSL", None),
                "shadow_level": response.get("shadowLevel", None),
                "smart_product_id": response.get("smartProductId", None),
                "brand": response.get("brand", None),
            }
            sn8 = device_info.get("sn8")
            if sn8 is None or len(sn8) == 0:
                device_info["sn8"] = "00000000"
            model = device_info.get("model")
            if model is None or len(model) == 0:
                device_info["model"] = device_info["sn8"]
            return device_info
        return None

    async def get_account_device_info(
        self,
        device_id: int,
    ) -> dict[str, Any] | None:
        """Find a device in any Meiju home, even after a partial outage.

        One match establishes membership. Only a complete scan can establish
        absence, so defer reporting a failed home until all others are checked.
        """
        msg = "Unable to verify appliance ownership"
        try:
            homes = await self.list_home()
        except _ACCOUNT_LOOKUP_ERRORS as exc:
            raise CloudError(msg) from exc
        if homes is None:
            raise CloudError(msg)
        incomplete = False
        for home_id in homes:
            try:
                appliances = await self.list_appliances(home_id=str(home_id))
            except CloudAuthError:
                raise
            except (*_ACCOUNT_LOOKUP_ERRORS, CloudError):
                appliances = None
            if appliances is None:
                incomplete = True
            elif device_id in appliances:
                return appliances[device_id]
        if incomplete:
            raise CloudError(msg)
        return None

    async def download_lua(
        self,
        path: str,
        device_type: int,
        sn: str,
        model_number: int | str | None = None,
        manufacturer_code: str = "0000",
    ) -> str | None:
        """Download lua integration."""
        data = {
            "applianceSn": sn,
            "applianceType": hex(device_type),
            "applianceMFCode": manufacturer_code,
            "version": "0",
            "iotAppId": self._app_id,
        }
        if model_number is not None:
            # Official SDK name: modelNumber is the numeric deviceSubType,
            # not the 8-character SN8/appModel embedded in applianceSn.
            data["modelNumber"] = str(model_number)
        fnm = None
        if (
            response := await self._api_request(
                endpoint="/v1/appliance/protocol/lua/luaGet",
                data=data,
            )
        ) and (metadata := self._get_lua_download_metadata(path, response, sn)):
            url, file_path = metadata
            res = await self._session.get(url, timeout=ClientTimeout(10))
            if res.status == HTTPStatus.OK:
                lua = await res.text()
                if lua:
                    stream = (
                        'local bit = require "bit"\n'
                        + self._security.aes_decrypt_with_fixed_key(lua)
                    )
                    stream = stream.replace("\r\n", "\n")
                    fnm = file_path
                    async with aiofiles.open(fnm, "w") as fp:
                        await fp.write(stream)
        return str(fnm) if fnm else None

    async def download_plugin(
        self,
        path: str,
        device_type: int,
        sn: str,
    ) -> str | None:
        """Download lua integration."""
        data = self._make_general_data()
        data.update(
            {
                "clientVersion": "201",
                "match": "1",
                "applianceList": [
                    {
                        "appModel": sn[9:17],
                        "appType": hex(device_type),
                        "modelNumber": "0",
                    },
                ],
            },
        )
        fnm = None
        if response := await self._api_request(
            endpoint="/v1/plugin/update/getplugin",
            data=data,
        ):
            # get file name from url
            _LOGGER.debug("response: %s, type: %s", response, type(response))
            file_name = response["list"][0]["url"].split("/")[-1]
            # download plugin from url
            res = await self._session.get(response["list"][0]["url"])
            if res.status == HTTPStatus.OK:
                # get the file content in binary mode
                plugin = await res.read()
                if plugin:
                    fnm = f"{path}/{file_name}"
                    async with aiofiles.open(fnm, "wb") as fp:
                        await fp.write(plugin)
        return str(fnm) if fnm else None


class SmartHomeCloud(MideaCloud):
    """MSmart Home Cloud."""

    _router_platform_id = 1

    # Narrow the base ``CloudSecurity`` attribute so ``encrypt_account`` (used
    # by ``_re_route``) resolves; the constructor always builds this subclass.
    _security: MSmartCloudSecurity

    def __init__(
        self,
        cloud_name: str,
        session: ClientSession,
        account: str,
        password: str,
        country_code: str | None = None,
    ) -> None:
        """Initialize MSmart Cloud."""
        cloud_data = cast("dict[str, Any]", SUPPORTED_CLOUDS[cloud_name])
        super().__init__(
            session=session,
            security=MSmartCloudSecurity(
                login_key=cloud_data["app_key"],
                iot_key=cloud_data["iot_key"],
                hmac_key=cloud_data["hmac_key"],
            ),
            app_id=cloud_data["app_id"],
            app_key=cloud_data["app_key"],
            account=account,
            password=password,
            api_url=cloud_data["api_url"],
        )
        self._country_code = normalize_country_code(country_code)
        self._configured_api_url = self._api_url
        self._auth_base = base64.b64encode(
            f"{self._app_key}:{cloud_data['iot_key']}".encode(
                "ascii",
            ),
        ).decode("ascii")

    def _make_general_data(self) -> dict[str, Any]:
        return {
            "src": self._app_id,
            "format": "2",
            "stamp": datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S"),
            "platformId": "1",
            "deviceId": self._device_id,
            "reqId": token_hex(16),
            "uid": self._uid,
            "clientType": "1",
            "appId": self._app_id,
            "language": "en_US",
        }

    async def _api_request(
        self,
        endpoint: str,
        data: dict[str, Any],
        header: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        header = header or {}
        header.update(
            {"x-recipe-app": self._app_id, "authorization": f"Basic {self._auth_base}"},
        )

        return await super()._api_request(endpoint, data, header)

    async def _re_route(self) -> None:
        # Always resolve from the configured host. ``login`` retains the last
        # region separately and uses it only as the final login-ID candidate.
        self._api_url = self._configured_api_url
        # Resolve the account's regional server first. The default host can
        # only report a route for accounts it hosts, so an account homed on
        # another cluster must be looked up through the account router, which
        # takes the web-client fields and the encrypted account name.
        data = self._make_general_data()
        data.update(
            {
                "clientType": 8,
                "clientSrc": 8,
                "userType": "0",
                "userName": self._security.encrypt_account(self._account),
            },
        )
        if (
            response := await self._api_request(
                endpoint="/v1/unitcenter/router/user/name",
                data=data,
            )
        ) and (api_url := response.get("masUrl")):
            self._api_url = api_url
            return

        # Fall back to the legacy route endpoint for accounts the router does
        # not resolve (preserves prior behavior).
        data = self._make_general_data()
        data.update({"userType": "0", "userName": f"{self._account}"})
        if (
            response := await self._api_request(
                endpoint="/v1/multicloud/platform/user/route",
                data=data,
            )
        ) and (api_url := response.get("masUrl")):
            self._api_url = api_url
            return

        # Use the app's account country only if both account lookups miss.
        if self._country_code:
            response = await self._api_request(
                endpoint="/v1/unitcenter/router/country",
                data={
                    **self._make_general_data(),
                    "countryCode": self._country_code,
                    "platformId": self._router_platform_id,
                },
            )
            if response and (api_url := response.get("masUrl")):
                self._api_url = api_url
                _LOGGER.debug(
                    "Country router selected a MAS endpoint for country %s",
                    self._country_code,
                )

    async def login(self) -> bool:
        """Authenticate to MSmart Cloud."""
        configured_url = self._configured_api_url
        previous_url = self._api_url
        await self._re_route()
        candidate_urls = list(
            dict.fromkeys((self._api_url, configured_url, previous_url)),
        )
        login_id: str | None = None
        for index, api_url in enumerate(candidate_urls):
            self._api_url = api_url
            if login_id := await self._get_login_id():
                break
            if index + 1 < len(candidate_urls):
                _LOGGER.debug(
                    "Server %s did not return a login ID, retrying on %s",
                    api_url,
                    candidate_urls[index + 1],
                )
        if login_id:
            self._login_id = login_id
            iot_data = self._make_general_data()
            iot_data.pop("uid")
            stamp = datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S")
            iot_data.update(
                {
                    "iampwd": self._security.encrypt_iam_password(
                        self._login_id,
                        self._password,
                    ),
                    "loginAccount": self._account,
                    "password": self._security.encrypt_password(
                        self._login_id,
                        self._password,
                    ),
                    "stamp": stamp,
                },
            )
            data = {
                "iotData": iot_data,
                "data": {
                    "appKey": self._app_key,
                    "deviceId": self._device_id,
                    "platform": "2",
                },
                "stamp": stamp,
            }
            if response := await self._api_request(
                endpoint="/mj/user/login",
                data=data,
            ):
                self._uid = response["uid"]
                self._access_token = response["mdata"]["accessToken"]
                self._security.set_aes_keys(
                    response["accessToken"],
                    response["randomData"],
                )
                return True
        _LOGGER.warning("SmartHome Cloud login failed for device %s", self._device_id)
        return False

    async def get_account_device_info(
        self,
        device_id: int,
    ) -> dict[str, Any] | None:
        """Get an account-owned device, distinguishing lookup failure.

        Returns ``None`` only after a successful appliance-list request proves
        the device is absent. A failed request raises ``CloudError`` so callers
        do not misreport a transient cloud failure as missing account binding.
        """
        msg = "Unable to verify appliance ownership"
        try:
            appliances = await self.list_appliances(home_id=None)
        except _ACCOUNT_LOOKUP_ERRORS as exc:
            raise CloudError(msg) from exc
        if appliances is None:
            raise CloudError(msg)
        return appliances.get(device_id)

    async def list_appliances(
        self,
        home_id: str | None,  # noqa: ARG002
    ) -> dict[int, dict[str, Any]] | None:
        """List MSmart Cloud Devices."""
        data = self._make_general_data()
        if response := await self._api_request(
            endpoint="/v1/appliance/user/list/get",
            data=data,
        ):
            appliances = {}
            if not isinstance(response.get("list"), list):
                return None
            for appliance in response["list"]:
                model_number = _normalize_model_number(appliance.get("modelNumber"))
                device_info = {
                    "name": appliance.get("name"),
                    "type": int(appliance.get("type"), 16),
                    "sn": self._security.aes_decrypt(appliance.get("sn") or ""),
                    "sn8": "",
                    "model_number": model_number,
                    "manufacturer_code": appliance.get("enterpriseCode", "0000"),
                    "model": "",
                    "online": appliance.get("onlineStatus") == "1",
                }
                serial_num = device_info.get("sn")
                device_info["sn8"] = (
                    serial_num[9:17]
                    if (serial_num and len(serial_num) > SN8_MIN_SERIAL_LENGTH)
                    else ""
                )
                device_info["model"] = device_info.get("sn8")
                appliances[int(appliance["id"])] = device_info
            return appliances
        return None

    async def download_lua(
        self,
        path: str,
        device_type: int,
        sn: str,
        model_number: int | str | None = None,
        manufacturer_code: str = "0000",
    ) -> str | None:
        """Download lua integration."""
        data = self._make_general_data()
        data.update(
            {
                "applianceMFCode": manufacturer_code,
                "applianceType": hex(device_type),
                "applianceSn": self._security.aes_encrypt_with_fixed_key(
                    sn.encode("ascii"),
                ).hex(),
                "version": "0",
                "encryptedType": "2",
            },
        )
        if model_number is not None:
            data["modelNumber"] = str(model_number)
        fnm = None
        if (
            response := await self._api_request(
                endpoint="/v2/luaEncryption/luaGet",
                data=data,
            )
        ) and (metadata := self._get_lua_download_metadata(path, response, sn)):
            url, file_path = metadata
            res = await self._session.get(url, timeout=ClientTimeout(10))
            if res.status == HTTPStatus.OK:
                lua = await res.text()
                if lua:
                    stream = (
                        'local bit = require "bit"\n'
                        + self._security.aes_decrypt_with_fixed_key(lua)
                    )
                    stream = stream.replace("\r\n", "\n")
                    fnm = file_path
                    async with aiofiles.open(fnm, "w") as fp:
                        await fp.write(stream)
        return str(fnm) if fnm else None

    async def download_plugin(
        self,
        path: str,
        device_type: int,
        sn: str,
    ) -> str | None:
        """Download lua integration."""
        data = self._make_general_data()
        data.update(
            {
                "clientVersion": "0",
                "applianceList": [
                    {
                        "appModel": sn[9:17],
                        "appType": hex(device_type),
                        "modelNumber": "0",
                    },
                ],
            },
        )
        fnm = None
        if response := await self._api_request(
            endpoint="/v1/plugin/update/overseas/get",
            data=data,
        ):
            # get file name from url
            _LOGGER.debug("response: %s, type: %s", response, type(response))
            file_name = response["result"][0]["url"].split("/")[-1]
            # download plugin from url
            res = await self._session.get(response["result"][0]["url"])
            if res.status == HTTPStatus.OK:
                # get the file content in binary mode
                plugin = await res.read()
                if plugin:
                    fnm = f"{path}/{file_name}"
                    async with aiofiles.open(fnm, "wb") as fp:
                        await fp.write(plugin)
        return str(fnm) if fnm else None


class MideaAirCloud(MideaCloud):
    """Midea Air Cloud."""

    def __init__(
        self,
        cloud_name: str,
        session: ClientSession,
        account: str,
        password: str,
        security: CloudSecurity | None = None,
    ) -> None:
        """Initialize Midea Air Cloud."""
        cloud_data = cast("dict[str, Any]", SUPPORTED_CLOUDS[cloud_name])
        super().__init__(
            session=session,
            security=security or MideaAirSecurity(login_key=cloud_data["app_key"]),
            app_id=cloud_data["app_id"],
            app_key=cloud_data["app_key"],
            account=account,
            password=password,
            api_url=cloud_data["api_url"],
        )
        self._session_id: str | None = None
        self._random_data: str | None = None
        self._modern_relay = False
        self._iolife_relay = False

    def enable_cloud_control(self) -> None:
        """Select paired login and relay endpoints before a cloud-only login."""
        self._iolife_relay = isinstance(self, ToshibaIOLife)
        self._modern_relay = not self._iolife_relay

    async def send_transparent(
        self,
        appliance_code: int | str,
        data: bytes,
    ) -> bytes | None:
        """Send a full unsigned datagram through the direct cloud API."""
        if not self._access_token:
            msg = "No relay session"
            raise CloudAuthError(msg)
        try:
            key, iv = cast("MideaAirSecurity", self._security).relay_keys(
                self._access_token,
                self._random_data,
                modern=self._modern_relay,
            )
        except (ValueError, TypeError) as exc:
            msg = "Invalid relay session"
            raise CloudAuthError(msg) from exc
        device_id = int(appliance_code)
        packet = build_relay_packet(device_id, data)
        body = self._make_general_data()
        body.update(
            {
                "applianceId": str(device_id),
                "funId": "0008",
                "order": self._security.aes_encrypt(
                    bytes_to_dec_string(packet),
                    key,
                    iv,
                ).hex(),
            },
        )
        result = await self._api_request(
            endpoint=TRANSPARENT_SEND_ALIAS + ("/new" if self._modern_relay else ""),
            data=body,
        )
        if not isinstance(result, dict) or not (reply := result.get("reply")):
            return None
        try:
            plain = self._security.aes_decrypt(reply, key, iv)
            return parse_relay_packet(device_id, dec_string_to_bytes(plain))
        except (ValueError, TypeError) as exc:
            msg = "Invalid direct cloud reply"
            raise CloudError(msg) from exc

    def _make_general_data(self) -> dict[str, Any]:
        data = {
            "src": self._app_id,
            "format": "2",
            "stamp": datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S"),
            "deviceId": self._device_id,
            "reqId": token_hex(16),
            "clientType": "1",
            "appId": self._app_id,
        }
        # Direct relay clients send the service source separately from appId.
        if self._iolife_relay:
            data.update({"src": "203", "language": "ja_JP"})
        elif self._modern_relay:
            data["src"] = "17"
        if self._session_id is not None:
            data.update({"sessionId": self._session_id})
        return data

    async def _api_request(
        self,
        endpoint: str,
        data: dict[str, Any],
        header: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        self._last_api_code = None
        self._request_error = None
        header = header or {}
        url = self._api_url + endpoint

        sign = self._security.sign(url, data, "")
        data.update({"sign": sign})
        if self._uid is not None:
            header.update({"uid": self._uid})
        if self._access_token is not None:
            header.update({"accessToken": self._access_token})
        # Track parse success separately: a reply that never arrived must not be
        # confused with a cloud that genuinely returns errorCode -1, so use None
        # for the absent-reply case rather than a cloud-controlled sentinel code.
        response: dict | None = None
        # A timed-out command may already have reached the appliance.
        attempts = 1 if endpoint.startswith(TRANSPARENT_SEND_ALIAS) else 3
        for _ in range(attempts):
            try:
                async with self._api_lock:
                    r = await self._session.request(
                        "POST",
                        url,
                        headers=header,
                        data=data,
                        timeout=ClientTimeout(10),
                    )
                    raw = await r.read()
                    if endpoint in SENSITIVE_AUTH_ENDPOINTS:
                        _LOGGER.debug("Midea cloud authentication response received")
                    else:
                        _LOGGER.debug(
                            "Midea cloud API url: %s, \n data: %s, \n response: %s",
                            url,
                            _redact_data(str(data)),
                            _redact_data(str(raw)),
                        )
                    response = json.loads(raw)
                    self._request_error = None
                    break
            except (TimeoutError, ClientConnectionError, json.JSONDecodeError) as e:
                self._request_error = _request_failure(e)
                _LOGGER.warning(
                    "Cloud request failed endpoint=%s error=%s",
                    endpoint,
                    self._request_error,
                )
        if response is None:
            # No reply arrived after all retries; already logged above.
            return None
        # A malformed reply for one UDP ID must not discard earlier matches.
        raw_code = response.get("errorCode") if isinstance(response, dict) else None
        if isinstance(raw_code, bool) or not isinstance(raw_code, (int, str)):
            return None
        try:
            error_code = int(raw_code)
        except ValueError:
            return None
        self._last_api_code = error_code
        if error_code == 0:
            if "result" in response:
                return cast("dict[str, Any]", response["result"])
            # The legacy lua endpoint returns its payload under "data" instead
            # of "result"; fall back to it so download_lua can read the url.
            if "data" in response:
                return cast("dict[str, Any]", response["data"])
        else:
            # Surface the cloud's own error for every parsed non-zero code. The
            # legacy appsmb.com backend now answers getToken with 9999 "system
            # error" for NetHome Plus / Midea Air / Ariston accounts: Midea
            # retired that service and this backend has no v2 endpoint to fall
            # back to, so the device must be re-paired under a SmartHome or
            # Meiju account instead.
            _LOGGER.warning(
                "Midea Air cloud API %s returned error %s: %s",
                endpoint,
                error_code,
                response.get("msg", ""),
            )
        return None

    async def login(self) -> bool:
        """Authenticate to Midea Air Cloud."""
        if login_id := await self._get_login_id():
            self._login_id = login_id
            data = self._make_general_data()
            data.update(
                {
                    "loginAccount": self._account,
                    "password": self._security.encrypt_password(
                        self._login_id,
                        self._password,
                    ),
                },
            )
            if self._iolife_relay:
                data.update(
                    {
                        "pushType": "4",
                        "pushToken": "false",
                        "iampwd": self._security.encrypt_iam_password(
                            self._login_id,
                            self._password,
                        ),
                    },
                )
            if self._modern_relay:
                data.update(
                    {"encryptVersion": "1", "pushToken": "false", "pushType": "5"},
                )
            if response := await self._api_request(
                endpoint="/v1/user/login/new"
                if self._modern_relay
                else "/v1/user/login",
                data=data,
            ):
                self._access_token = response["accessToken"]
                self._uid = response["userId"]
                self._session_id = response["sessionId"]
                self._random_data = response.get("randomData")
                return True
        _LOGGER.warning("Midea Air Cloud login failed for device %s", self._device_id)
        return False

    async def list_appliances(
        self,
        home_id: str | None,  # noqa: ARG002
    ) -> dict[int, dict[str, Any]] | None:
        """List Midea Air devices."""
        data = self._make_general_data()
        if response := await self._api_request(
            endpoint="/v1/appliance/user/list/get",
            data=data,
        ):
            appliances = {}
            for appliance in response["list"]:
                model_number = _normalize_model_number(appliance.get("modelNumber"))
                device_info = {
                    "name": appliance.get("name"),
                    "type": int(appliance.get("type"), 16),
                    "sn": appliance.get("sn"),
                    "sn8": "",
                    "model_number": model_number,
                    "manufacturer_code": appliance.get("enterpriseCode", "0000"),
                    "model": "",
                    "online": appliance.get("onlineStatus") == "1",
                }
                serial_num = device_info.get("sn")
                device_info["sn8"] = (
                    serial_num[9:17]
                    if (serial_num and len(serial_num) > SN8_MIN_SERIAL_LENGTH)
                    else ""
                )
                device_info["model"] = device_info.get("sn8")
                appliances[int(appliance["id"])] = device_info
            return appliances
        return None

    def _decrypt_appliance_lua(self, lua: str, sn: str) -> str | None:
        """Decrypt a downloaded appliance lua file.

        The current ``luaGetCbc`` endpoint serves AES-128-CBC content, while
        the legacy ``luaGet`` endpoint served AES-128-ECB. Try the current CBC
        scheme first and fall back to the legacy ECB scheme so a file from
        either endpoint decrypts correctly.
        """
        security = cast("MideaAirSecurity", self._security)
        try:
            return security.decrypt_appliance_lua_cbc(lua)
        except (ValueError, UnicodeDecodeError) as cbc_error:
            try:
                return security.decrypt_appliance_lua(lua)
            except (ValueError, UnicodeDecodeError) as ecb_error:
                _LOGGER.warning(
                    "Failed to decrypt lua for appliance %s (cbc: %s, ecb: %s)",
                    sn,
                    cbc_error,
                    ecb_error,
                )
                return None

    async def _fetch_lua_file(self, url: str, sn: str, endpoint: str) -> str | None:
        """Download the lua file body, swallowing transport errors.

        A failed download returns ``None`` so :meth:`download_lua` can fall
        back to the next endpoint instead of propagating the error.
        """
        try:
            res = await self._session.get(url, timeout=ClientTimeout(10))
            if res.status != HTTPStatus.OK:
                return None
            return str(await res.text())
        except (ClientError, TimeoutError) as e:
            _LOGGER.warning(
                "Failed to download lua for appliance %s from %s: %s",
                sn,
                endpoint,
                e,
            )
            return None

    async def _download_lua_from_endpoint(
        self,
        endpoint: str,
        path: str,
        data: dict[str, Any],
        sn: str,
    ) -> str | None:
        """Request lua metadata from one endpoint and download the file.

        ``_api_request`` adds a ``sign`` entry to ``data`` derived from its
        current contents, so each attempt is given a fresh copy to avoid
        signing over a previous attempt's ``sign`` (which the backend rejects
        with "Sign illegal").
        """
        response = await self._api_request(endpoint=endpoint, data=dict(data))
        if not response:
            return None
        metadata = self._get_lua_download_metadata(path, response, sn)
        if not metadata:
            return None
        url, file_path = metadata
        lua = await self._fetch_lua_file(url, sn, endpoint)
        if not lua:
            return None
        decrypted_lua = self._decrypt_appliance_lua(lua, sn)
        if decrypted_lua is None:
            return None
        stream = ('local bit = require "bit"\n' + decrypted_lua).replace("\r\n", "\n")
        async with aiofiles.open(file_path, "w") as fp:
            await fp.write(stream)
        return str(file_path)

    async def download_lua(
        self,
        path: str,
        device_type: int,
        sn: str,
        model_number: int | str | None = None,
        manufacturer_code: str = "0000",
    ) -> str | None:
        """Download lua integration.

        The current app requests lua files from the ``luaGetCbc`` endpoint
        (AES-128-CBC), while older firmware used the plain ``luaGet`` endpoint
        (AES-128-ECB). Try the current endpoint first and fall back to the
        legacy one; the file served by either is decrypted by
        :meth:`_decrypt_appliance_lua`.
        """
        data = self._make_general_data()
        data.update(
            {
                "applianceSn": sn,
                "applianceType": hex(device_type),
                "applianceMFCode": manufacturer_code,
                "version": "0",
            },
        )
        if model_number is not None:
            data["modelNumber"] = str(model_number)
        for endpoint in (
            "/v1/appliance/protocol/lua/luaGetCbc",
            "/v1/appliance/protocol/lua/luaGet",
        ):
            fnm = await self._download_lua_from_endpoint(endpoint, path, data, sn)
            if fnm:
                return fnm
        return None


class TSmartLifeCloud(SmartHomeCloud):
    """TSmartLife cloud (Toshiba oversea-market app).

    See https://github.com/wuwentao/midea_ac_lan/issues/364 for the full
    investigation. Reuses SmartHomeCloud's login/getToken flow unchanged --
    the confirmed real api_url (see SUPPORTED_CLOUDS["TSmartLife"] above)
    matches SmartHomeCloud's URL/path convention. The maintainer has
    confirmed any v1/v2 getToken variant is acceptable; the only goal is a
    working LAN V3 token for device type 0xCA.

    Live-verified, not just structurally plausible: with these exact
    app_id/app_key/iot_key/hmac_key values, this unmodified class has
    successfully logged in, listed appliances, and retrieved a working
    LAN V3 token/key for a real production Toshiba GR-RF900WI-PMV(06)-MG
    fridge -- see https://github.com/jaspweowaale/toshiba-tsmartlife-local
    for the companion tool that does this and the full verification
    write-up. download_lua/download_plugin are inherited from SmartHomeCloud
    but have NOT been live-verified against the real TSmartLife cloud
    (only against mocked responses, see tests/cloud_test.py) -- a
    separate, narrower, still-open gap, distinct from login/
    list_appliances/get_cloud_keys above.

    SUPPORTED_CLOUDS["TSmartLife"]'s app_id/app_key/iot_key/hmac_key are
    the real, published, shared app-level constants (see that entry's
    own comment for the classification and source). The __init__ guard
    below still refuses to construct if they were ever blanked out again
    (e.g. a fork for a different app variant), so an incomplete
    "TSmartLife" config fails immediately with a clear message instead
    of attempting a doomed login with empty credentials.
    """

    _router_platform_id = 2

    def __init__(
        self,
        cloud_name: str,
        session: ClientSession,
        account: str,
        password: str,
        country_code: str | None = None,
    ) -> None:
        """Initialize TSmartLife cloud."""
        cloud_data = cast("dict[str, Any]", SUPPORTED_CLOUDS[cloud_name])
        if not cloud_data.get("app_id") or not cloud_data.get("app_key"):
            raise ElementMissing(
                "TSmartLife cloud credentials (app_id/app_key) are unknown "
                "and must be supplied before this cloud can be used -- see "
                "https://github.com/wuwentao/midea_ac_lan/issues/364. "
                "Refusing to initialize with blank credentials.",
            )
        super().__init__(
            cloud_name=cloud_name,
            session=session,
            account=account,
            password=password,
            country_code=country_code,
        )

    async def _iter_cloud_keys(
        self,
        appliance_id: int,
        methods: dict[str, int],
        *,
        bulk: bool,
    ) -> AsyncIterator[_KeyCandidate]:
        """Get keys for device, trying the v2 endpoint before falling back to v1.

        Found both `/v1/iot/secure/getToken` and `/v2/iot/secure/getToken`
        as literal strings in the real TSmartLife APK, plus named
        constants for both (`URL_IOT_SECURE_GET_TOKEN`/`_V2`) -- with no
        confirmed call-site evidence for either. This class's own
        docstring already states any v1/v2 variant is acceptable, so this
        tries v2 first (matching the native `{"applianceCodes": [`
        list-form template found in the app's protection SDK) and falls
        back to the inherited v1 implementation when v2 yields no primary method,
        merging any method 0 result -- the same safety-net shape as
        MeijuCloud._iter_cloud_keys(), minus
        the `homegroupId` field: TSmartLife's real list-home endpoint is
        unconfirmed (SmartHomeCloud never overrides the inherited
        MideaCloud.list_home() static placeholder), so sending a
        homegroupId derived from it would be unverified invention, not a
        justified fix. (The real device that live-verified login/
        list_appliances/get_cloud_keys above used the v1 path, inherited
        unmodified -- this v2-first override is a defensive completeness
        addition for any TSmartLife deployment whose backend might only
        answer v2, not something the live verification itself exercised.)
        """
        primary = False
        for udp_id, method in methods.items():
            data = self._make_general_data()
            data.update({"udpid": udp_id, "applianceCodes": [str(appliance_id)]})
            try:
                response = await self._api_request(
                    endpoint="/v2/iot/secure/getToken",
                    data=data,
                )
            except (KeyError, TypeError, ValueError):
                response = None
            if keys := self._token_result(response, udp_id, method, bulk=bulk):
                primary |= method in PRIMARY_UDP_ID_METHODS
                yield method, keys
        if not primary:
            async for candidate in super()._iter_cloud_keys(
                appliance_id,
                methods,
                bulk=bulk,
            ):
                yield candidate


class ToshibaIOLife(MideaAirCloud):
    """Toshiba IOLife cloud."""

    def __init__(
        self,
        cloud_name: str,
        session: ClientSession,
        account: str,
        password: str,
    ) -> None:
        """Initialize Toshiba IOLife cloud."""
        cloud_data = cast("dict[str, Any]", SUPPORTED_CLOUDS[cloud_name])
        super().__init__(
            cloud_name=cloud_name,
            session=session,
            account=account,
            password=password,
            security=ToshibaIOLifeSecurity(cloud_data["app_key"]),
        )
        self._app_version: str = cloud_data["app_version"]
        self._manufacturer_code: str = cloud_data["manufacturer_code"]

    def _decrypt_sn(self, encrypted_sn: str) -> str:
        """Decrypt SN blob from home/page/list/info."""
        if not self._access_token or not encrypted_sn:
            return ""
        try:
            return cast("ToshibaIOLifeSecurity", self._security).decrypt_appliance_sn(
                encrypted_sn,
                self._access_token,
            )
        except (ValueError, UnicodeDecodeError):
            _LOGGER.debug("Failed to decrypt appliance SN")
            return ""

    async def list_appliances(
        self,
        home_id: str | None = None,  # noqa: ARG002
    ) -> dict[int, dict[str, Any]]:
        """Get Toshiba IOLife devices."""
        data = self._make_general_data()
        data["appVersion"] = self._app_version
        # home/page/list/info returns result as a bare list, not {list: [...]}
        page_list: Any = await self._api_request(
            endpoint="/v1/appliance/user/home/page/list/info",
            data=data,
        )
        if not isinstance(page_list, list):
            return {}

        appliances: dict[int, dict[str, Any]] = {}
        for appliance in page_list:
            if not isinstance(appliance, Mapping):
                continue
            # Skip virtual/batch devices.
            if (
                appliance.get("type") == "0x_BATCH_AC"
                or appliance.get("id") == "virtual_ag_0xAC"
            ):
                continue
            try:
                device_id = int(appliance["id"])
                device_type = int(appliance["type"], 16)
            except (KeyError, TypeError, ValueError):
                _LOGGER.debug("Skipping malformed appliance entry: %s", appliance)
                continue
            model_number = _normalize_model_number(appliance.get("modelNumber"))
            sn = self._decrypt_sn(str(appliance.get("sn") or ""))
            sn8 = sn[9:17] if len(sn) > SN8_MIN_SERIAL_LENGTH else ""
            appliances[device_id] = {
                "name": appliance.get("name"),
                "type": device_type,
                "sn": sn,
                "sn8": sn8,
                "model_number": model_number,
                "manufacturer_code": appliance.get(
                    "enterpriseCode",
                    self._manufacturer_code,
                ),
                "model": sn8,
                "online": appliance.get("onlineStatus") == "1",
            }

        return appliances


def get_midea_cloud(
    cloud_name: str,
    session: ClientSession,
    account: str,
    password: str,
    country_code: str | None = None,
) -> MideaCloud:
    """Get Midea Cloud implementation."""
    if cloud_name not in SUPPORTED_CLOUDS:
        raise ElementMissing(
            f"Unsupported Cloud specified: {cloud_name}",
        )

    cloud_data = cast("dict[str, Any]", SUPPORTED_CLOUDS[cloud_name])
    common_args = (cloud_name, session, account, password)
    cloud_class = globals()[cloud_data["class_name"]]
    if issubclass(cloud_class, SmartHomeCloud):
        return cast("MideaCloud", cloud_class(*common_args, country_code))
    return cast("MideaCloud", cloud_class(*common_args))
