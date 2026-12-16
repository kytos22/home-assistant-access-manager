import asyncio
import base64
import csv
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime, timedelta, timezone
from urllib.parse import urlencode, urlparse
from pathlib import Path
from collections.abc import Mapping
from contextlib import closing
from contextvars import ContextVar

from aiohttp import (
    ClientError,
    ClientSession,
    ClientTimeout,
    WSMsgType,
    WSServerHandshakeError,
    web,
)
from cryptography.fernet import Fernet, InvalidToken
from ruamel.yaml import YAML


PORT = 8099
# Supervisor's documented Ingress proxy, not a site-specific reader/host IP.
INGRESS_PROXY = ipaddress.ip_address("172.30.32.2")
DATA_DIR = Path("/data")
DB_PATH = DATA_DIR / "fingerprint_admin.db"
HA_API = "http://supervisor/core/api"
HA_WS = "ws://supervisor/core/websocket"
TOKEN = os.environ.get("SUPERVISOR_TOKEN", "")
# Set only after the existing Ingress/admin gate; never a global session cache.
DEVICE_BUILDER_INGRESS = ContextVar("device_builder_ingress", default=None)
DEVICE_BUILDER_METADATA = ContextVar("device_builder_metadata", default=None)
APP_VERSION = os.environ.get("ACCESS_MANAGER_VERSION") or "development"
READER_FIRMWARE_VERSION = "0.6.3"
READER_FIRMWARE_REF = f"firmware-v{READER_FIRMWARE_VERSION}"
READER_FIRMWARE_REPOSITORY = (
    "https://github.com/kytos22/home-assistant-access-manager"
)
READER_FIRMWARE_DIRECTORY = "esphome"
READER_FIRMWARE_PROJECT = "kytos22.fingerprint_access_reader"
READER_FIRMWARE_FILES = {
    "display": "esphome/access-reader.yaml",
    "reader_only": "esphome/reader-only.yaml",
}
OPTIONS_PATH = DATA_DIR / "options.json"
INDEX_PATH = Path(__file__).with_name("index.html")
ASSETS_PATH = Path(__file__).with_name("assets")
LOG_RETENTION_DAYS = (1, 7, 14, 30, 90, 180, 365)
LOG_CAPACITY = 10_000

LOG_LEVELS = {
    "debug": logging.DEBUG,
    "info": logging.INFO,
    "warning": logging.WARNING,
}


def configured_options(path=OPTIONS_PATH):
    try:
        options = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return options if isinstance(options, dict) else {}

def validate_esphome_base_url(value):
    value = str(value or "").strip().rstrip("/")
    parsed = urlparse(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Enter a valid HTTP or HTTPS Device Builder URL")
    return value


def validate_esphome_configuration(value):
    value = str(value or "").strip()
    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,126}\.ya?ml", value)
        or value.lower() == "secrets.yaml"
    ):
        raise ValueError("Enter a Device Builder YAML filename without a path")
    return value


def esphome_configuration_for_device(device_name, value=None):
    expected = validate_esphome_configuration(f"{str(device_name).strip().lower()}.yaml")
    requested = str(value or "").strip()
    if requested and requested != expected:
        raise ValueError(
            f"Configuration file must be {expected} for device {device_name}"
        )
    return expected

def configured_log_level(path=OPTIONS_PATH):
    options = configured_options(path)
    value = str(options.get("log_level", "info")).strip().lower()
    return value if value in LOG_LEVELS else "info"


LOG_LEVEL = configured_log_level()

LABELS = {
    "slot": ("Fingerprint ID", "ID huella a registrar"),
    "enroll": ("Enroll fingerprint", "Registrar huella"),
    "cancel": ("Cancel fingerprint enrollment", "Cancelar registro"),
    "delete": ("Delete selected fingerprint", "Borrar huella seleccionada"),
    "access_event": ("Fingerprint access event", "Evento huella"),
    "management_event": ("Fingerprint management event", "Evento gestion huella", "Evento gestión huella"),
    "name_registry": ("Fingerprint name registry", "Gestion nombres huella", "Gestión nombres huella"),
    "fingerprint_count": ("Stored fingerprints", "Huellas guardadas"),
    "reader_status": ("Reader status", "Estado lector"),
    "reader_capacity": ("Reader capacity", "Capacidad lector"),
    "last_finger_id": ("Last fingerprint ID", "Ultimo ID huella", "Último ID huella"),
    "last_confidence": ("Last confidence", "Ultima confianza", "Última confianza"),
    "device_status": ("Reader connection", "Estado conexion", "Estado conexión"),
    "assigned_door": ("Access Manager door ID",),
    "display_event": ("Access Manager display event",),
    "firmware_version": ("Fingerprint reader firmware version",),
    "display_language": ("Display language",),
}

DOMAINS = {
    "slot": "number",
    "enroll": "button",
    "cancel": "button",
    "delete": "button",
    "access_event": "sensor",
    "management_event": "sensor",
    "name_registry": "text",
    "fingerprint_count": "sensor",
    "reader_status": "sensor",
    "reader_capacity": "sensor",
    "last_finger_id": "sensor",
    "last_confidence": "sensor",
    "device_status": "binary_sensor",
    "assigned_door": "text",
    "display_event": "text",
    "firmware_version": "sensor",
    "display_language": "select",
}

FINGER_LABELS = {
    "left_thumb": "Left thumb",
    "left_index": "Left index",
    "left_middle": "Left middle",
    "left_ring": "Left ring",
    "left_pinky": "Left little finger",
    "right_thumb": "Right thumb",
    "right_index": "Right index",
    "right_middle": "Right middle",
    "right_ring": "Right ring",
    "right_pinky": "Right little finger",
}

logging.basicConfig(
    level=LOG_LEVELS[LOG_LEVEL],
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
LOGGER = logging.getLogger("fingerprint_admin")
DELETE_RETRY_SECONDS = 30
FIRMWARE_TERMINAL_STATUSES = (
    "completed", "completed_verified", "queued_update_armed", "version_not_confirmed",
    "device_did_not_reconnect", "compile_failed", "upload_failed",
    "validation_failed", "failed", "cancelled",
)
DOOR_ACTIONS = {
    "lock": ("open", "unlock", "lock"),
    "switch": ("turn_on",),
    "button": ("press",),
    "input_button": ("press",),
    "cover": ("open_cover",),
}
LOCK_OPEN_FEATURE = 1
READER_REQUESTED_ACTIONS = {"default", "open", "unlock", "lock"}
LOCAL_UNAUTHENTICATED_ACTIONS = {"lock"}
AUTOMATION_ID_PREFIX = "access_manager_"
AUTOMATION_ALIAS_PREFIX = "[Access Manager]"
AUTOMATION_DESCRIPTION_MARKER = "Managed by Access Manager."
AUTO_LOCK_DELAYS = (5, 10, 15, 20, 30, 60)
DOOR_OPEN_DELAYS = (1, 2, 5, 10, 15, 20, 30, 60)
DENIED_ATTEMPT_THRESHOLDS = (1, 2, 3, 5, 10)
DENIED_ATTEMPT_WINDOWS = (1, 2, 5, 10, 15, 30)
KEYPAD_PACKET_SETTLE_SECONDS = 0.1
KEYPAD_PACKET_MAX_SPAN_SECONDS = 2.0
# Allow the HA request timeout (15 s) plus a short MQTT reporting delay.
DOOR_COMMAND_CORRELATION_SECONDS = 20.0
DOOR_MOVEMENT_SECONDS = 30.0
DOOR_CREDENTIAL_TYPES = {"fingerprint", "keypad", "shared_keypad", "mobile_nfc"}
DISPLAY_EVENT_KINDS = {"door_opened", "credential_captured", "keypad_denied"}
DISPLAY_OPENING_ACTIONS = {"open", "unlock", "turn_on", "press", "open_cover"}


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalized(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    return "".join(char for char in text if not unicodedata.combining(char)).lower().strip()


def request_from_ingress(request):
    """Trust the TCP peer, never client-supplied forwarding headers."""
    transport = request.transport
    peer = transport.get_extra_info("peername") if transport else None
    if not isinstance(peer, tuple) or not peer:
        return False
    try:
        address = ipaddress.ip_address(peer[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        address = address.ipv4_mapped or address
    return address == INGRESS_PROXY


def esphome_secret_keys(payload):
    keys = {}
    for field, default in (
        ("wifi_ssid_secret", "wifi_ssid"),
        ("wifi_password_secret", "wifi_password"),
        ("api_encryption_key_secret", "api_encryption_key"),
        ("ota_password_secret", "ota_password"),
    ):
        value = str(payload.get(field, default)).strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,63}", value):
            raise ValueError(
                f"Invalid ESPHome secret key name for {field.replace('_', ' ')}"
            )
        keys[field] = value
    return keys


def esphome_reader_config(payload):
    profile = str(payload.get("profile", "reader_only")).strip().lower()
    if profile not in {"reader_only", "display"}:
        raise ValueError("Unsupported reader profile")
    install_mode = str(payload.get("install_mode", "new")).strip().lower()
    if install_mode not in {"new", "existing"}:
        raise ValueError("Unsupported installation mode")
    device_name = str(payload.get("device_name", "")).strip().lower()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,30}[a-z0-9]", device_name):
        raise ValueError("Device name must contain 2-32 lowercase letters, numbers or hyphens")
    friendly_name = str(payload.get("friendly_name", "")).strip()[:50]
    if not friendly_name or any(char in friendly_name for char in "\r\n"):
        raise ValueError("Invalid friendly name")
    secret_keys = esphome_secret_keys(payload)
    reader_id = str(payload.get("reader_id") or "").strip()
    if reader_id and not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", reader_id):
        raise ValueError("Invalid Access Manager reader ID")
    configuration = esphome_configuration_for_device(
        device_name, payload.get("configuration")
    )

    substitutions = {
        "device_name": device_name,
        "friendly_name": friendly_name,
    }
    if profile == "display":
        display_language = str(payload.get("display_language", "English")).strip()
        if display_language not in {"English", "Español"}:
            raise ValueError("Unsupported display language")
        substitutions["display_language"] = display_language

    package_file = "access-reader.yaml" if profile == "display" else "reader-only.yaml"
    if profile == "reader_only":
        board = str(payload.get("board", "esp32dev")).strip().lower()
        if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{1,63}", board):
            raise ValueError("Invalid ESPHome board ID")
        substitutions["board"] = board
        for key, default in (
            ("fingerprint_tx_pin", "GPIO17"),
            ("fingerprint_rx_pin", "GPIO16"),
        ):
            pin = str(payload.get(key, default)).strip().upper()
            if not re.fullmatch(r"(?:GPIO)?[0-9]{1,2}", pin):
                raise ValueError(f"Invalid {key.replace('_', ' ')}")
            substitutions[key] = pin
        if substitutions["fingerprint_tx_pin"] == substitutions["fingerprint_rx_pin"]:
            raise ValueError("UART TX and RX pins must be different")

    lines = [
        "# Generated by Access Manager.",
        "# ESPHome downloads the complete release-pinned firmware package below.",
    ]
    if reader_id:
        lines.append(f"# Access Manager reader ID: {reader_id}")
    if configuration:
        lines.append(f"# Canonical Device Builder configuration: {configuration}")
    if install_mode == "existing":
        lines.extend(
            [
                "# Existing device update: keep device_name and all existing secret",
                "# values unchanged or Home Assistant API/OTA access may need repair.",
            ]
        )
    else:
        lines.extend(
            [
                "# New device: import this file into ESPHome Device Builder, validate it,",
                "# and use Install. The first flash normally requires a USB connection.",
            ]
        )
    lines.extend(["", "substitutions:"])
    for key, value in substitutions.items():
        lines.append(f"  {key}: {json.dumps(value, ensure_ascii=False)}")
    lines.extend(
        [
            f"  wifi_ssid_value: !secret {secret_keys['wifi_ssid_secret']}",
            f"  wifi_password_value: !secret {secret_keys['wifi_password_secret']}",
            f"  api_encryption_key_value: !secret {secret_keys['api_encryption_key_secret']}",
            f"  ota_password_value: !secret {secret_keys['ota_password_secret']}",
        ]
    )
    lines.extend(
        [
            "",
            "packages:",
            "  fingerprint_access_reader:",
            f"    url: {READER_FIRMWARE_REPOSITORY}",
            f"    ref: {READER_FIRMWARE_REF}",
            "    files:",
            f"      - {READER_FIRMWARE_DIRECTORY}/{package_file}",
            "    refresh: 1d",
            "",
            "# Required keys in the ESPHome secrets.yaml file:",
            "# " + ", ".join(secret_keys.values()),
            "# Access Manager never requests, receives, or stores their values.",
            "",
        ]
    )
    return "\n".join(lines)


SEMVER_RE = re.compile(
    r"^v?(?P<core>(?:0|[1-9][0-9]*)(?:\.(?:0|[1-9][0-9]*))*)(?:-(?P<pre>[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+(?P<build>[0-9A-Za-z.-]+))?$"
)


def semantic_version(value):
    """Return a SemVer-compatible comparison key without assuming three parts."""
    match = SEMVER_RE.fullmatch(str(value or "").strip())
    if not match:
        return None
    core = tuple(int(part) for part in match.group("core").split("."))
    # 1.2 and 1.2.0 are equivalent for the firmware compatibility contract.
    core = core + (0,) * max(0, 3 - len(core))
    pre = match.group("pre")
    if pre is None:
        pre_key = (1,)
    else:
        identifiers = []
        for part in pre.split("."):
            identifiers.append((0, int(part)) if part.isdigit() else (1, part))
        pre_key = (0, tuple(identifiers))
    return core, pre_key


def compare_semantic_versions(left, right):
    left_key = semantic_version(left)
    right_key = semantic_version(right)
    if left_key is None or right_key is None:
        return None
    return (left_key > right_key) - (left_key < right_key)


def firmware_version_state(installed_version, target_version=READER_FIRMWARE_VERSION):
    comparison = compare_semantic_versions(installed_version, target_version)
    if comparison is None:
        return "unknown"
    if comparison < 0:
        return "update_available"
    if comparison > 0:
        return "newer_than_supported"
    return "up_to_date"


def _yaml_value(mapping, key, default=None):
    if isinstance(mapping, Mapping):
        return mapping.get(key, default)
    return default


def _package_files(package):
    files = _yaml_value(package, "files", [])
    if isinstance(files, str):
        files = [files]
    result = []
    if isinstance(files, list):
        for item in files:
            if isinstance(item, str):
                result.append(item)
            elif isinstance(item, Mapping):
                result.append(str(item.get("path") or item.get("file") or ""))
    return result


def managed_firmware_package(content, expected_profile=None):
    """Locate the one Access Manager package without serialising the YAML again."""
    yaml = YAML(typ="rt")
    yaml.preserve_quotes = True
    try:
        document = yaml.load(content)
    except Exception as error:
        raise ValueError("The canonical Device Builder YAML is invalid") from error
    if not isinstance(document, Mapping):
        raise ValueError("The canonical Device Builder YAML must be a mapping")
    project_name = _yaml_value(_yaml_value(document, "esphome", {}), "project", {})
    project_name = _yaml_value(project_name, "name")
    if project_name and str(project_name) != READER_FIRMWARE_PROJECT:
        raise ValueError("The YAML belongs to a different ESPHome project")
    packages = _yaml_value(document, "packages", {})
    if not isinstance(packages, Mapping):
        raise ValueError("No managed Access Manager package was found")
    expected_file = READER_FIRMWARE_FILES.get(expected_profile)
    candidates = []
    for package_key, package in packages.items():
        if not isinstance(package, Mapping):
            continue
        url = str(package.get("url") or "").rstrip("/")
        files = _package_files(package)
        matched_file = next(
            (item for item in files if item in READER_FIRMWARE_FILES.values()), None
        )
        if url != READER_FIRMWARE_REPOSITORY or not matched_file:
            continue
        if expected_file and matched_file != expected_file:
            raise ValueError("The managed package does not match this reader profile")
        if "ref" not in package:
            raise ValueError("The managed package has no immutable firmware ref")
        candidates.append((package_key, package, matched_file))
    if not candidates:
        raise ValueError("No managed Access Manager package was found")
    if len(candidates) != 1:
        raise ValueError("Several managed Access Manager packages were found")
    package_key, package, package_file = candidates[0]
    try:
        line, _column = package.lc.value("ref")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        raise ValueError("The managed firmware ref has no safe source position") from error
    return {
        "package_key": str(package_key),
        "package_file": package_file,
        "current_ref": str(package.get("ref") or "").strip(),
        "ref_line": int(line),
    }


def managed_ref_state(current_ref, target_ref=READER_FIRMWARE_REF):
    if current_ref == target_ref:
        return "managed_current"
    if not current_ref.startswith("firmware-v"):
        return "custom_ref"
    comparison = compare_semantic_versions(current_ref.removeprefix("firmware-v"), target_ref.removeprefix("firmware-v"))
    if comparison is None:
        return "custom_ref"
    if comparison > 0:
        return "newer_than_supported"
    return "managed_older"


def patch_managed_firmware_ref(content, target_ref, expected_profile=None):
    """Change only the ref scalar while preserving original text byte-for-byte elsewhere."""
    package = managed_firmware_package(content, expected_profile)
    lines = content.splitlines(keepends=True)
    if package["ref_line"] >= len(lines):
        raise ValueError("The managed firmware ref line is unavailable")
    original = lines[package["ref_line"]]
    match = re.match(
        r"^(?P<prefix>\s*ref\s*:\s*)(?:(?P<quote>['\"])(?P<quoted>.*?)\2|(?P<plain>[^#\r\n]*?))(?P<suffix>\s*(?:#.*)?)(?P<newline>\r?\n?)$",
        original,
    )
    if not match:
        raise ValueError("The managed firmware ref cannot be patched safely")
    current_ref = (match.group("quoted") if match.group("quote") else match.group("plain")).strip()
    if current_ref != package["current_ref"]:
        raise ValueError("The managed firmware ref changed while preparing the update")
    quote = match.group("quote") or ""
    replacement = (
        f"{match.group('prefix')}{quote}{target_ref}{quote}"
        f"{match.group('suffix')}{match.group('newline')}"
    )
    lines[package["ref_line"]] = replacement
    patched = "".join(lines)
    # Parse the result again before Device Builder sees it; no whole-document dump.
    verified = managed_firmware_package(patched, expected_profile)
    if verified["current_ref"] != target_ref:
        raise ValueError("The managed firmware ref patch could not be verified")
    package.update(
        patched_content=patched,
        changed_lines=[
            f"- {original.rstrip()}",
            f"+ {replacement.rstrip()}",
        ],
    )
    return package


class DeviceBuilderError(RuntimeError):
    def __init__(self, message, code="unavailable"):
        super().__init__(str(message or "Device Builder request failed"))
        self.code = str(code or "unavailable")


class _LegacyDashboardRequired(RuntimeError):
    """The Ingress endpoint is the legacy Dashboard, not Device Builder API."""


class DeviceBuilderTransport:
    """Transport boundary: no Device Builder command semantics live here."""

    server_info = None

    async def command(self, command, args=None, on_event=None, streaming=False):
        raise NotImplementedError


class DeviceBuilderProtocol:
    """The official multiplexed Device Builder protocol shared by all transports."""

    def __init__(self, transport):
        self.transport = transport

    @property
    def server_info(self):
        return self.transport.server_info or {}

    async def command(self, command, args=None, on_event=None, streaming=False):
        return await self.transport.command(command, args, on_event, streaming)

    async def test_connection(self):
        devices = await self.command("devices/list")
        preferences = await self.command("config/get_preferences")
        await self.command("firmware/get_jobs")
        if not isinstance(preferences, dict):
            raise DeviceBuilderError(
                "Device Builder returned invalid preferences", "incompatible_api"
            )
        return self.server_info, devices, preferences


class ExternalDeviceBuilderTransport(DeviceBuilderTransport):
    """Optional expert transport for a separately hosted Device Builder."""

    def __init__(self, base_url, token="", username="", password=""):
        self.base_url = validate_esphome_base_url(base_url)
        self.token = str(token or "").strip()
        self.username = str(username or "").strip()
        self.password = str(password or "")
        parsed = urlparse(self.base_url)
        websocket_scheme = "wss" if parsed.scheme == "https" else "ws"
        self.websocket_url = parsed._replace(
            scheme=websocket_scheme, path=f"{parsed.path.rstrip('/')}/ws"
        ).geturl()
        self.server_info = {}

    async def _receive_result(self, socket, message_id, on_event=None):
        async for message in socket:
            if message.type == WSMsgType.ERROR:
                raise DeviceBuilderError("Device Builder WebSocket failed")
            if message.type != WSMsgType.TEXT:
                continue
            try:
                event = json.loads(message.data)
            except (TypeError, json.JSONDecodeError):
                continue
            if event.get("message_id") != message_id:
                continue
            if event.get("error_code"):
                raise DeviceBuilderError(
                    event.get("details") or event["error_code"], event["error_code"]
                )
            if "result" in event:
                return event.get("result")
            event_name = str(event.get("event", ""))
            event_data = event.get("data")
            if on_event:
                callback_result = on_event(event_name, event_data)
                if asyncio.iscoroutine(callback_result):
                    await callback_result
            if event_name == "result":
                return event_data
        raise DeviceBuilderError("Device Builder closed the request unexpectedly")

    async def _send_command(self, socket, command, args, on_event=None):
        message_id = secrets.token_urlsafe(8)
        await socket.send_json(
            {"command": str(command), "message_id": message_id, "args": args or {}}
        )
        return await self._receive_result(socket, message_id, on_event)

    async def command(self, command, args=None, on_event=None, streaming=False):
        headers = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        timeout = ClientTimeout(
            total=None if streaming else 30,
            sock_connect=10,
            sock_read=None if streaming else 30,
        )
        try:
            async with ClientSession(timeout=timeout) as session:
                async with session.ws_connect(
                    self.websocket_url, headers=headers, heartbeat=30,
                    max_msg_size=4 * 1024 * 1024,
                ) as socket:
                    first = await socket.receive()
                    if first.type != WSMsgType.TEXT:
                        raise DeviceBuilderError("Device Builder did not send server information")
                    try:
                        self.server_info = json.loads(first.data)
                    except (TypeError, json.JSONDecodeError) as error:
                        raise DeviceBuilderError("Device Builder returned an invalid handshake") from error
                    if not isinstance(self.server_info, dict) or not any(
                        key in self.server_info
                        for key in ("server_version", "esphome_version", "requires_auth")
                    ):
                        raise DeviceBuilderError("The URL does not expose the supported Device Builder API")
                    if self.server_info.get("requires_auth") and not self.token:
                        if not self.username or not self.password:
                            raise DeviceBuilderError("Device Builder requires authentication", "requires_auth")
                        login = await self._send_command(
                            socket, "auth/login",
                            {"username": self.username, "password": self.password},
                        )
                        token = login.get("token") if isinstance(login, dict) else None
                        if not token:
                            raise DeviceBuilderError("Device Builder did not return an authentication token", "auth_failed")
                        self.token = str(token)
                        # Never retain an external password after the one login attempt.
                        self.password = ""
                    return await self._send_command(socket, command, args, on_event)
        except DeviceBuilderError:
            raise
        except (asyncio.TimeoutError, ClientError, OSError) as error:
            status = getattr(error, "status", None)
            code = "unauthorized" if status in {401, 403} else "unavailable"
            raise DeviceBuilderError("Could not connect to Device Builder", code) from error


class HomeAssistantIngressTransport(DeviceBuilderTransport):
    """Request-scoped browser capability, kept in memory only for its jobs."""

    KNOWN_SLUGS = {"a0d7b954_esphome", "esphome", "esphome_beta", "esphome_dev"}

    def __init__(self, home_assistant):
        self.home_assistant = home_assistant
        self.ingress_context = DEVICE_BUILDER_INGRESS.get()
        self.addon_info = DEVICE_BUILDER_METADATA.get()
        self.server_info = {}
        self.status = {"mode": "local_ingress", "status": "detecting"}
        # Jobs belong to the HA client lifetime, not a transient transport/follower.
        self.dashboard_jobs = getattr(home_assistant, "dashboard_jobs", {})

    @staticmethod
    def _unwrap(response):
        if isinstance(response, Mapping) and "data" in response:
            return response.get("data")
        return response

    @property
    def status(self):
        return self._status

    @status.setter
    def status(self, value):
        self._status = dict(value)
        if hasattr(self.home_assistant, "__dict__"):
            # Public metadata only: never retain the transport/capability here.
            self.home_assistant.local_device_builder_status = dict(value)

    async def _discover(self):
        self.status = {"mode": "local_ingress", "status": "detecting"}
        if not self.ingress_context:
            self.status = {"mode": "local_ingress", "status": "session_required"}
            raise DeviceBuilderError("Reconnect ESPHome from the Home Assistant panel", "session_required")
        user, slug, _session = self.ingress_context
        try:
            authorized = await self.home_assistant.ingress_user_is_admin(user)
        except Exception:
            raise DeviceBuilderError("Home Assistant authorization is unavailable", "unauthorized") from None
        if not authorized:
            raise DeviceBuilderError("The Device Builder user is no longer an administrator", "unauthorized")
        # Supervisor blocks ALL supervisor/* commands on an app's Core proxy,
        # including metadata reads. The already-authorized browser delegates
        # only this selected app's metadata; Supervisor validates the bearer.
        details = self.addon_info
        if not isinstance(details, Mapping):
            self.status = {"mode": "local_ingress", "status": "ingress_unavailable"}
            raise DeviceBuilderError("Could not read ESPHome Device Builder details", "ingress_unavailable")
        addon = {**details, "slug": slug}
        name = str(addon.get("name") or "").lower()
        repository = str(addon.get("repository") or "").lower()
        if not (slug in self.KNOWN_SLUGS or (
            ("esphome" in slug or "esphome" in name)
            and ("device builder" in name or "esphome" in repository)
        )):
            raise DeviceBuilderError("The selected app is not ESPHome Device Builder", "incompatible")
        if str(addon.get("state")) != "started":
            self.status = {
                "mode": "local_ingress", "status": "stopped", "addon": slug,
            }
            raise DeviceBuilderError("ESPHome Device Builder is stopped", "stopped")
        if not addon.get("ingress"):
            self.status = {"mode": "local_ingress", "status": "ingress_unavailable"}
            raise DeviceBuilderError("ESPHome Device Builder Ingress is unavailable", "ingress_unavailable")
        return addon

    @staticmethod
    def _ingress_token(addon):
        entry = str(addon.get("ingress_entry") or addon.get("ingress_url") or "").strip()
        parsed = urlparse(entry)
        parts = [part for part in parsed.path.split("/") if part]
        token = str(addon.get("ingress_token") or (parts[-1] if parts else "")).strip()
        if not token or not re.fullmatch(r"[A-Za-z0-9_-]{8,512}", token):
            raise DeviceBuilderError("ESPHome Device Builder Ingress token is unavailable", "ingress_unavailable")
        return token

    async def _session(self):
        if not self.ingress_context:
            raise DeviceBuilderError("Reconnect ESPHome from the Home Assistant panel", "session_required")
        return self.ingress_context[2]

    async def _websocket_command(
        self, command, args=None, on_event=None, streaming=False
    ):
        """Use the current Device Builder multiplexed API through Ingress."""
        addon = await self._discover()
        session_token = await self._session()
        ingress_token = self._ingress_token(addon)
        command_sent = False
        timeout = ClientTimeout(
            total=None if streaming else 30,
            sock_connect=10,
            sock_read=None if streaming else 30,
        )
        try:
            async with ClientSession(timeout=timeout) as session:
                async with session.ws_connect(
                    f"ws://supervisor/ingress/{ingress_token}/ws",
                    headers={"Cookie": f"ingress_session={session_token}"},
                    heartbeat=30,
                    max_msg_size=4 * 1024 * 1024,
                ) as socket:
                    first = await socket.receive()
                    if first.type != WSMsgType.TEXT:
                        raise _LegacyDashboardRequired
                    try:
                        server_info = json.loads(first.data)
                    except (TypeError, json.JSONDecodeError) as error:
                        raise _LegacyDashboardRequired from error
                    if not isinstance(server_info, Mapping) or not all(
                        key in server_info
                        for key in ("server_version", "esphome_version", "requires_auth")
                    ):
                        raise _LegacyDashboardRequired
                    if server_info.get("ha_addon") is not True:
                        self.status = {"mode": "local_ingress", "status": "incompatible"}
                        raise DeviceBuilderError(
                            "ESPHome Device Builder did not confirm the local add-on context",
                            "incompatible",
                        )
                    if server_info.get("requires_auth") is True:
                        self.status = {"mode": "local_ingress", "status": "unauthorized"}
                        raise DeviceBuilderError(
                            "ESPHome Device Builder still requires authentication through Ingress",
                            "unauthorized",
                        )
                    self.server_info = dict(server_info)
                    self.status = {
                        "mode": "local_ingress",
                        "status": "connected",
                        "addon": str(addon.get("slug") or ""),
                        "channel": str(addon.get("stage") or "stable"),
                        "api": "device_builder_ws",
                        "ingress_reported": bool(server_info.get("ha_ingress")),
                        "server_version": str(server_info.get("server_version") or ""),
                        "esphome_version": str(server_info.get("esphome_version") or ""),
                    }
                    message_id = secrets.token_urlsafe(8)
                    await socket.send_json(
                        {
                            "command": str(command),
                            "message_id": message_id,
                            "args": args or {},
                        }
                    )
                    command_sent = True
                    async for message in socket:
                        if message.type == WSMsgType.ERROR:
                            raise DeviceBuilderError(
                                "ESPHome Device Builder WebSocket failed"
                            )
                        if message.type != WSMsgType.TEXT:
                            continue
                        try:
                            event = json.loads(message.data)
                        except (TypeError, json.JSONDecodeError):
                            continue
                        if (
                            not isinstance(event, Mapping)
                            or event.get("message_id") != message_id
                        ):
                            continue
                        if event.get("error_code"):
                            raise DeviceBuilderError(
                                event.get("details") or event["error_code"],
                                event["error_code"],
                            )
                        if "result" in event:
                            return event.get("result")
                        event_name = str(event.get("event") or "")
                        if on_event:
                            callback_result = on_event(event_name, event.get("data"))
                            if asyncio.iscoroutine(callback_result):
                                await callback_result
                        if event_name == "result":
                            return event.get("data")
                    raise DeviceBuilderError(
                        "ESPHome Device Builder closed the request unexpectedly"
                    )
        except _LegacyDashboardRequired:
            raise
        except WSServerHandshakeError as error:
            if not command_sent and error.status in {200, 400, 404, 405}:
                raise _LegacyDashboardRequired from error
            code = "unauthorized" if error.status in {401, 403} else "unavailable"
            raise DeviceBuilderError(
                "ESPHome Device Builder WebSocket handshake failed", code
            ) from error
        except DeviceBuilderError:
            raise
        except (asyncio.TimeoutError, ClientError, OSError) as error:
            status = getattr(error, "status", None)
            code = "unauthorized" if status in {401, 403} else "unavailable"
            raise DeviceBuilderError(
                "Could not connect to local ESPHome Device Builder", code
            ) from error
        finally:
            session_token = ""
            ingress_token = ""

    async def _dashboard_context(self):
        """Create one ephemeral authenticated path to the current Dashboard API."""
        addon = await self._discover()
        session_token = await self._session()
        ingress_token = self._ingress_token(addon)
        self.server_info = {
            "api": "dashboard_http",
            "server_version": str(addon.get("version") or ""),
            "esphome_version": str(addon.get("version") or ""),
        }
        self.status = {
            "mode": "local_ingress", "status": "connected",
            "addon": str(addon.get("slug") or ""),
            "channel": str(addon.get("stage") or "stable"),
            "server_version": self.server_info["server_version"],
            "esphome_version": self.server_info["esphome_version"],
        }
        return (
            f"http://supervisor/ingress/{ingress_token}/",
            {"Cookie": f"ingress_session={session_token}"},
        )

    @staticmethod
    def _request_error(response_status, body):
        if response_status in {401, 403}:
            code = "unauthorized"
        elif response_status in {404, 405}:
            code = "incompatible_api"
        else:
            code = "unavailable"
        return DeviceBuilderError(
            f"ESPHome Dashboard request failed ({response_status})", code,
        )

    async def _dashboard_request(self, method, path, text_body=None, json_body=None):
        base_url, headers = await self._dashboard_context()
        timeout = ClientTimeout(total=30, sock_connect=10, sock_read=30)
        try:
            async with ClientSession(timeout=timeout) as session:
                async with session.request(
                    method, f"{base_url}{str(path).lstrip('/')}", headers=headers,
                    data=text_body, json=json_body,
                ) as response:
                    body = await response.text()
                    if response.status >= 400:
                        raise self._request_error(response.status, body)
                    content_type = response.headers.get("Content-Type", "").lower()
                    if "json" in content_type:
                        try:
                            return json.loads(body)
                        except json.JSONDecodeError as error:
                            raise DeviceBuilderError(
                                "ESPHome Dashboard returned invalid JSON", "incompatible_api"
                            ) from error
                    return body
        except DeviceBuilderError:
            raise
        except (asyncio.TimeoutError, ClientError, OSError) as error:
            raise DeviceBuilderError(
                "Could not connect to local ESPHome Dashboard", "unavailable"
            ) from error

    async def _dashboard_process(self, endpoint, spawn_args, on_event=None):
        if endpoint not in {"compile", "run", "validate"}:
            raise DeviceBuilderError("Unsupported ESPHome Dashboard process", "incompatible_api")
        base_url, headers = await self._dashboard_context()
        websocket_url = f"ws{base_url[4:]}{endpoint}"
        timeout = ClientTimeout(total=None, sock_connect=10, sock_read=None)
        try:
            async with ClientSession(timeout=timeout) as session:
                async with session.ws_connect(
                    websocket_url, headers=headers, heartbeat=30,
                    max_msg_size=4 * 1024 * 1024,
                ) as socket:
                    await socket.send_json({"type": "spawn", **spawn_args})
                    async for message in socket:
                        if message.type == WSMsgType.ERROR:
                            raise DeviceBuilderError("ESPHome Dashboard process failed")
                        if message.type != WSMsgType.TEXT:
                            continue
                        try:
                            event = json.loads(message.data)
                        except (TypeError, json.JSONDecodeError) as error:
                            raise DeviceBuilderError(
                                "ESPHome Dashboard returned an invalid process event",
                                "incompatible_api",
                            ) from error
                        if not isinstance(event, Mapping):
                            continue
                        if event.get("event") == "line" and on_event:
                            callback_result = on_event("output", event.get("data"))
                            if asyncio.iscoroutine(callback_result):
                                await callback_result
                        if event.get("event") == "exit":
                            raw_code = event.get("code")
                            if isinstance(raw_code, bool) or not isinstance(raw_code, (int, str)) or not re.fullmatch(r"-?[0-9]+", str(raw_code)):
                                raise DeviceBuilderError("Dashboard did not report a valid process exit code", "incompatible_api")
                            code = int(raw_code)
                            return {
                                "success": code == 0,
                                "status": "completed" if code == 0 else "failed",
                                "exit_code": code,
                                "install_completed": endpoint == "run" and code == 0,
                            }
                    raise DeviceBuilderError("ESPHome Dashboard closed the process unexpectedly")
        except DeviceBuilderError:
            raise
        except (asyncio.TimeoutError, ClientError, OSError) as error:
            raise DeviceBuilderError(
                "Could not connect to local ESPHome Dashboard", "unavailable"
            ) from error

    @staticmethod
    def _dashboard_job_id(endpoint, configuration):
        return f"dashboard:{endpoint}:{secrets.token_urlsafe(12)}:{validate_esphome_configuration(configuration)}"

    @staticmethod
    def _dashboard_job(job_id):
        match = re.fullmatch(r"dashboard:(compile|run):(?:[A-Za-z0-9_-]{16}:)?(.+)", str(job_id or ""))
        if not match:
            raise DeviceBuilderError("Unknown local ESPHome Dashboard job", "incompatible_api")
        return match.group(1), validate_esphome_configuration(match.group(2))

    async def _run_dashboard_job(self, job):
        async def publish(name, data):
            job["sequence"] += 1
            job["events"].append((job["sequence"], name, data))
            job["events"] = job["events"][-80:]
            job["changed"].set()

        try:
            args = {"configuration": job["configuration"]}
            if job["endpoint"] == "run":
                args["port"] = "OTA"
            job["result"] = await self._dashboard_process(job["endpoint"], args, publish)
        except asyncio.CancelledError:
            job["error"] = DeviceBuilderError(
                "Dashboard operation was interrupted; verify the device before starting another operation",
                "job_interrupted",
            )
        except DeviceBuilderError as error:
            job["error"] = DeviceBuilderError(str(error), "job_interrupted" if error.code == "unavailable" else error.code)
        except Exception:
            job["error"] = DeviceBuilderError("Dashboard operation failed", "job_failed")
        finally:
            self.ingress_context = None
            self.addon_info = None
            DEVICE_BUILDER_INGRESS.set(None)
            DEVICE_BUILDER_METADATA.set(None)
            job.pop("task", None)
            job["done"] = True
            job["changed"].set()

    async def _follow_dashboard_job(self, job_id, on_event=None):
        self._dashboard_job(job_id)
        job = self.dashboard_jobs.get(str(job_id))
        if job is None:
            # After a restart there is no supported way to reattach a legacy
            # spawn socket. Replaying a spawn here could flash a device twice.
            raise DeviceBuilderError(
                "The legacy Dashboard job cannot be resumed after restart; verify its result before retrying",
                "job_not_found",
            )
        sequence = 0
        while True:
            for number, name, data in tuple(job["events"]):
                if number <= sequence:
                    continue
                sequence = number
                if on_event:
                    result = on_event(name, data)
                    if asyncio.iscoroutine(result):
                        await result
            if job["done"]:
                if job.get("error"):
                    raise DeviceBuilderError(str(job["error"]), job["error"].code) from None
                return job["result"]
            job["changed"].clear()
            if job["sequence"] != sequence or job["done"]:
                continue
            await job["changed"].wait()

    async def _legacy_dashboard_command(
        self, command, args=None, on_event=None, streaming=False
    ):
        args = args if isinstance(args, Mapping) else {}
        configuration = str(args.get("configuration") or "").strip()
        if command == "devices/list":
            return await self._dashboard_request("GET", "devices")
        if command == "config/get_preferences":
            return {"transport": "dashboard_http"}
        if command == "firmware/get_jobs":
            return [
                {"job_id": job_id, "configuration": job["configuration"],
                 "status": "running" if not job["done"] else "completed" if not job.get("error") and (job.get("result") or {}).get("success") is True else "failed"}
                for job_id, job in self.dashboard_jobs.items()
                if not configuration or job["configuration"] == configuration
            ]
        if command == "config/get_secrets":
            return await self._dashboard_request("GET", "secret_keys")
        if command == "devices/get_config":
            configuration = validate_esphome_configuration(configuration)
            return await self._dashboard_request(
                "GET", f"edit?{urlencode({'configuration': configuration})}"
            )
        if command == "devices/update_config":
            configuration = validate_esphome_configuration(configuration)
            content = args.get("content")
            if not isinstance(content, str):
                raise DeviceBuilderError("Device Builder YAML content is missing", "invalid_request")
            return await self._dashboard_request(
                "POST", f"edit?{urlencode({'configuration': configuration})}",
                text_body=content,
            )
        if command == "devices/create":
            name = str(args.get("name") or "").strip().lower()
            content = args.get("file_content")
            if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", name) or not isinstance(content, str):
                raise DeviceBuilderError("Invalid new Device Builder configuration", "invalid_request")
            encoded_content = base64.b64encode(content.encode("utf-8")).decode("ascii")
            return await self._dashboard_request(
                "POST", "wizard",
                json_body={
                    "type": "upload",
                    "name": name,
                    "file_content": encoded_content,
                },
            )
        if command == "devices/validate":
            configuration = validate_esphome_configuration(configuration)
            return await self._dashboard_process(
                "validate", {"configuration": configuration}, on_event
            )
        if command in {"firmware/compile", "firmware/install"}:
            configuration = validate_esphome_configuration(configuration)
            endpoint = "run" if command == "firmware/install" else "compile"
            if any(not job["done"] and job["configuration"] == configuration for job in self.dashboard_jobs.values()):
                raise DeviceBuilderError("An operation is already running for this configuration", "job_busy")
            if len(self.dashboard_jobs) >= 128:
                for job_id in list(self.dashboard_jobs):
                    if self.dashboard_jobs[job_id]["done"]:
                        del self.dashboard_jobs[job_id]
                        break
                else:
                    raise DeviceBuilderError("Too many active Dashboard operations", "job_busy")
            job_id = self._dashboard_job_id(endpoint, configuration)
            job = {"endpoint": endpoint, "configuration": configuration, "sequence": 0,
                   "events": [], "changed": asyncio.Event(), "done": False, "result": None, "error": None}
            self.dashboard_jobs[job_id] = job
            job["task"] = asyncio.create_task(self._run_dashboard_job(job))
            return {"job_id": job_id}
        if command == "firmware/follow_job":
            return await self._follow_dashboard_job(args.get("job_id"), on_event)
        raise DeviceBuilderError("Unsupported local ESPHome Dashboard command", "incompatible_api")

    async def command(self, command, args=None, on_event=None, streaming=False):
        try:
            if command == "firmware/follow_job" and str((args or {}).get("job_id", "")).startswith("dashboard:"):
                return await self._legacy_dashboard_command(command, args, on_event, streaming)
            try:
                return await self._websocket_command(
                    command, args, on_event=on_event, streaming=streaming
                )
            except _LegacyDashboardRequired:
                return await self._legacy_dashboard_command(
                    command, args, on_event=on_event, streaming=streaming
                )
        except DeviceBuilderError as error:
            # Discovery/session failures happen before the socket handlers too.
            # Do not leave the panel stuck at "detecting" after a rejection.
            self.status = {**self.status, "status": error.code}
            raise


class DeviceBuilderClient(DeviceBuilderProtocol):
    """Backward-compatible external client name used by prior integrations and tests."""

    def __init__(self, base_url, token="", username="", password=""):
        super().__init__(ExternalDeviceBuilderTransport(base_url, token, username, password))


class ActivityQuery:
    """Bounded, read-only activity search shared by the panel and CSV download."""

    # Explicit public columns, also used as CSV headers. Future private
    # columns in either table must not become part of the export by default.
    projection = (
        "e.id, e.occurred_at, e.event_type, e.door_id, d.name AS door_name, e.entity_id, "
        "e.source, e.previous_state, e.new_state, e.slot, e.confidence, e.detail, "
        "e.credential_type"
    )
    tables = " FROM events e LEFT JOIN doors d ON d.id = e.door_id "

    def __init__(self, payload, cutoff):
        if not isinstance(payload, dict) or set(payload) - {
            "page", "page_size", "snapshot", "query", "event_type", "door_id",
            "start", "end", "translated_types",
        }:
            raise ValueError("Invalid activity filters")
        self.page = payload.get("page", 1)
        self.page_size = payload.get("page_size", 25)
        self.snapshot = payload.get("snapshot")
        if (type(self.page) is not int or not 1 <= self.page <= LOG_CAPACITY
                or type(self.page_size) is not int or self.page_size not in (10, 25, 50, 100)
                or ("snapshot" in payload and (
                    type(self.snapshot) is not int or not 0 <= self.snapshot <= 2**63 - 1
                ))):
            raise ValueError("Invalid activity page")
        for key in ("query", "event_type", "door_id", "start", "end"):
            value = payload.get(key, "")
            if not isinstance(value, str) or len(value) > 160 or re.search(r"[\x00\ud800-\udfff]", value):
                raise ValueError("Invalid activity filter")
        translated = payload.get("translated_types", [])
        if (not isinstance(translated, list) or len(translated) > 128
                or any(not isinstance(item, str) or len(item) > 128
                       or re.search(r"[\x00\ud800-\udfff]", item) for item in translated)):
            raise ValueError("Invalid activity labels")
        start, end = payload.get("start"), payload.get("end")
        for value in (start, end):
            if value:
                if not re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\+00:00", value):
                    raise ValueError("Invalid UTC date")
                datetime.fromisoformat(value)
        if start and end and start >= end:
            raise ValueError("Invalid date range")

        conditions = ["e.id <= ?", "e.occurred_at >= ?"]
        self.params = [max(start or "", cutoff)]
        if end:
            conditions.append("e.occurred_at < ?")
            self.params.append(end)
        for key in ("event_type", "door_id"):
            if payload.get(key):
                conditions.append(f"e.{key} = ?")
                self.params.append(payload[key])
        query = normalized(payload.get("query"))
        if query:
            # Use literal substring matching. A search for % or _ is not a wildcard.
            search = (
                "instr(activity_text(e.detail, e.door_id, d.name, e.entity_id, "
                "e.event_type, e.source, e.previous_state, e.new_state, e.slot, e.credential_type), ?)"
            )
            self.params.append(query)
            if translated:
                search += " OR e.event_type IN (" + ",".join("?" for _ in translated) + ")"
                self.params.extend(translated)
            conditions.append(f"({search})")
        self.where = " WHERE " + " AND ".join(conditions) + " ORDER BY e.id DESC"

    @staticmethod
    def csv_value(value):
        if isinstance(value, str):
            # Neutralize spreadsheet formulas even after leading whitespace.
            if re.match(r"^[\s\x00-\x1f\ufeff]*[=+\-@＝＋－＠]", value):
                return "'" + value
        return value

    def run(self, path, export=False):
        # A separate WAL snapshot keeps slow text scans and CSV formatting off the
        # event loop and never shares the registry's writable connection across threads.
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            db.create_function("activity_text", -1, lambda *values: normalized(
                " ".join(str(value) for value in values if value is not None)
            ))
            db.execute("BEGIN")
            latest = db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
            snapshot = latest if self.snapshot is None else min(self.snapshot, latest)
            params = [snapshot, *self.params]
            select = "SELECT " + self.projection + self.tables
            if export:
                output = io.StringIO(newline="")
                writer = csv.writer(output, quoting=csv.QUOTE_ALL)
                rows = db.execute(select + self.where, params)
                writer.writerow(column[0] for column in rows.description)
                for row in rows:
                    writer.writerow(self.csv_value(value) for value in row)
                return output.getvalue().encode("utf-8-sig")

            # Scan a maximum of 10,000 IDs once, then read details for just one page.
            ids = [row[0] for row in db.execute("SELECT e.id" + self.tables + self.where, params)]
            total = len(ids)
            page = min(self.page, max(1, (total + self.page_size - 1) // self.page_size))
            offset = (page - 1) * self.page_size
            page_ids = ids[offset:offset + self.page_size]
            events = []
            if page_ids:
                sql = select + " WHERE e.id IN (" + ",".join("?" for _ in page_ids) + ") ORDER BY e.id DESC"
                events = [dict(row) for row in db.execute(sql, page_ids)]
            return {
                "events": events, "page": page, "page_size": self.page_size,
                "total": total, "snapshot": snapshot,
            }


class Registry:
    def __init__(self, path):
        self._credential_cipher = None
        self._esphome_cipher = None
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self.path = Path(path).resolve()
        self.connection = sqlite3.connect(path)
        self.connection.row_factory = sqlite3.Row
        self.connection.executescript(
            """
            PRAGMA foreign_keys=ON;
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users (
                reader_id TEXT NOT NULL DEFAULT 'display1',
                slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 240),
                name TEXT NOT NULL,
                finger TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'active',
                enrolled_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(reader_id, slot)
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                occurred_at TEXT NOT NULL,
                event_type TEXT NOT NULL,
                slot INTEGER,
                confidence INTEGER,
                detail TEXT,
                door_id TEXT,
                entity_id TEXT,
                source TEXT,
                previous_state TEXT,
                new_state TEXT,
                credential_type TEXT
            );
            CREATE INDEX IF NOT EXISTS events_occurred_at ON events(occurred_at);
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS firmware_operations (
                id TEXT PRIMARY KEY,
                reader_id TEXT,
                configuration TEXT NOT NULL,
                install INTEGER NOT NULL DEFAULT 0,
                remote_job_id TEXT,
                remote_tail_job_id TEXT,
                status TEXT NOT NULL DEFAULT 'queued',
                step TEXT NOT NULL DEFAULT 'queued',
                progress INTEGER,
                logs_json TEXT NOT NULL DEFAULT '[]',
                error TEXT,
                target_version TEXT,
                update_kind TEXT NOT NULL DEFAULT 'create',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                finished_at TEXT
            );
            CREATE TABLE IF NOT EXISTS deletion_queue (
                reader_id TEXT NOT NULL DEFAULT 'display1',
                slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 240),
                state TEXT NOT NULL DEFAULT 'queued',
                attempts INTEGER NOT NULL DEFAULT 0,
                baseline_count INTEGER,
                expected_count INTEGER,
                last_error TEXT,
                requested_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(reader_id, slot)
            );
            CREATE TABLE IF NOT EXISTS people (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                normalized_name TEXT NOT NULL UNIQUE,
                ha_person_entity_id TEXT UNIQUE,
                ha_link_status TEXT NOT NULL DEFAULT 'unlinked',
                ha_auto_link_disabled INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'active',
                deletion_requested_at TEXT,
                archived_at TEXT,
                deletion_total INTEGER NOT NULL DEFAULT 0,
                deletion_completed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS doors (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                entity_id TEXT,
                door_sensor_entity TEXT NOT NULL DEFAULT '',
                open_action TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS readers (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                reader_type TEXT NOT NULL,
                door_id TEXT REFERENCES doors(id),
                enabled INTEGER NOT NULL DEFAULT 1,
                config_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS keypad_credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                person_id INTEGER NOT NULL REFERENCES people(id),
                reader_id TEXT NOT NULL REFERENCES readers(id),
                secret_hash TEXT NOT NULL,
                hash_version INTEGER NOT NULL DEFAULT 2,
                secret_ciphertext TEXT,
                code_hint TEXT NOT NULL,
                keypad_action TEXT NOT NULL,
                normalized_action TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(reader_id, secret_hash)
            );
            CREATE TABLE IF NOT EXISTS shared_keypad_credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                label TEXT NOT NULL,
                reader_id TEXT NOT NULL REFERENCES readers(id),
                secret_hash TEXT NOT NULL,
                hash_version INTEGER NOT NULL DEFAULT 2,
                secret_ciphertext TEXT NOT NULL,
                code_hint TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'active',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(reader_id, secret_hash)
            );
            CREATE TABLE IF NOT EXISTS managed_automations (
                id TEXT PRIMARY KEY,
                automation_type TEXT NOT NULL,
                door_id TEXT NOT NULL REFERENCES doors(id),
                ha_config_id TEXT NOT NULL UNIQUE,
                enabled INTEGER NOT NULL DEFAULT 1,
                config_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(automation_type, door_id)
            );
            CREATE TABLE IF NOT EXISTS mobile_nfc_tags (
                tag_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                door_id TEXT NOT NULL REFERENCES doors(id),
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mobile_nfc_permissions (
                person_id INTEGER NOT NULL REFERENCES people(id),
                door_id TEXT NOT NULL REFERENCES doors(id),
                enabled INTEGER NOT NULL DEFAULT 0,
                suspended INTEGER NOT NULL DEFAULT 0,
                ha_person_entity_id TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY(person_id, door_id)
            );
            CREATE TABLE IF NOT EXISTS mobile_nfc_event_ids (
                event_id TEXT PRIMARY KEY,
                occurred_at TEXT NOT NULL
            );
            """
        )
        users_schema = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'users'"
        ).fetchone()[0]
        users_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(users)").fetchall()
        }
        if "finger" not in users_columns:
            self.connection.execute(
                "ALTER TABLE users ADD COLUMN finger TEXT NOT NULL DEFAULT ''"
            )
        if "reader_id" not in users_columns:
            self.connection.executescript(
                """
                CREATE TABLE users_multi_reader (
                    reader_id TEXT NOT NULL DEFAULT 'display1',
                    slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 240),
                    name TEXT NOT NULL,
                    finger TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'active',
                    enrolled_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    person_id INTEGER,
                    PRIMARY KEY(reader_id, slot)
                );
                INSERT INTO users_multi_reader(
                    reader_id, slot, name, finger, status, enrolled_at, updated_at, person_id
                )
                SELECT 'display1', slot, name, finger, status, enrolled_at, updated_at,
                       NULL
                FROM users;
                DROP TABLE users;
                ALTER TABLE users_multi_reader RENAME TO users;
                """
            )
        users_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(users)").fetchall()
        }
        if "person_id" not in users_columns:
            self.connection.execute("ALTER TABLE users ADD COLUMN person_id INTEGER")
        deletion_columns = {
            row[1] for row in self.connection.execute(
                "PRAGMA table_info(deletion_queue)"
            ).fetchall()
        }
        if "reader_id" not in deletion_columns:
            self.connection.executescript(
                """
                CREATE TABLE deletion_queue_multi_reader (
                    reader_id TEXT NOT NULL DEFAULT 'display1',
                    slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 240),
                    state TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    baseline_count INTEGER,
                    expected_count INTEGER,
                    last_error TEXT,
                    requested_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(reader_id, slot)
                );
                INSERT INTO deletion_queue_multi_reader(
                    reader_id, slot, state, attempts, baseline_count, expected_count,
                    last_error, requested_at, updated_at
                )
                SELECT 'display1', slot, state, attempts, baseline_count, expected_count,
                       last_error, requested_at, updated_at
                FROM deletion_queue;
                DROP TABLE deletion_queue;
                ALTER TABLE deletion_queue_multi_reader RENAME TO deletion_queue;
                """
            )
        deletion_schema = self.connection.execute(
            """
            SELECT sql FROM sqlite_master
            WHERE type = 'table' AND name = 'deletion_queue'
            """
        ).fetchone()[0]
        if "BETWEEN 1 AND 50" in deletion_schema:
            self.connection.executescript(
                """
                CREATE TABLE deletion_queue_wide (
                    reader_id TEXT NOT NULL DEFAULT 'display1',
                    slot INTEGER NOT NULL CHECK(slot BETWEEN 1 AND 240),
                    state TEXT NOT NULL DEFAULT 'queued',
                    attempts INTEGER NOT NULL DEFAULT 0,
                    baseline_count INTEGER,
                    expected_count INTEGER,
                    last_error TEXT,
                    requested_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(reader_id, slot)
                );
                INSERT INTO deletion_queue_wide(
                    reader_id, slot, state, attempts, baseline_count,
                    expected_count, last_error, requested_at, updated_at
                )
                SELECT reader_id, slot, state, attempts, baseline_count,
                       expected_count, last_error, requested_at, updated_at
                FROM deletion_queue;
                DROP TABLE deletion_queue;
                ALTER TABLE deletion_queue_wide RENAME TO deletion_queue;
                """
            )
        door_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(doors)").fetchall()
        }
        if "open_action" not in door_columns:
            self.connection.execute(
                "ALTER TABLE doors ADD COLUMN open_action TEXT NOT NULL DEFAULT ''"
            )
        if "door_sensor_entity" not in door_columns:
            self.connection.execute(
                "ALTER TABLE doors ADD COLUMN door_sensor_entity TEXT NOT NULL DEFAULT ''"
            )
            automation_rows = self.connection.execute(
                """
                SELECT door_id, config_json
                FROM managed_automations
                WHERE automation_type IN ('door_open', 'auto_lock')
                ORDER BY CASE automation_type WHEN 'door_open' THEN 0 ELSE 1 END
                """
            ).fetchall()
            migrated_doors = set()
            for row in automation_rows:
                if row["door_id"] in migrated_doors:
                    continue
                try:
                    config = json.loads(row["config_json"] or "{}")
                except (TypeError, json.JSONDecodeError):
                    continue
                sensor_entity = str(config.get("door_sensor_entity", "")).strip()
                if not sensor_entity:
                    continue
                self.connection.execute(
                    "UPDATE doors SET door_sensor_entity = ? WHERE id = ?",
                    (sensor_entity, row["door_id"]),
                )
                migrated_doors.add(row["door_id"])
        event_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(events)").fetchall()
        }
        for column in (
            "door_id", "entity_id", "source", "previous_state", "new_state",
            "credential_type",
        ):
            if column not in event_columns:
                self.connection.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")
        people_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(people)").fetchall()
        }
        if "ha_person_entity_id" not in people_columns:
            self.connection.execute(
                "ALTER TABLE people ADD COLUMN ha_person_entity_id TEXT"
            )
            self.connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_people_ha_person ON people(ha_person_entity_id)"
            )
        people_columns = {
            row[1] for row in self.connection.execute("PRAGMA table_info(people)").fetchall()
        }
        people_migrations = {
            "ha_person_id": "TEXT",
            "ha_link_status": "TEXT NOT NULL DEFAULT 'unlinked'",
            "ha_auto_link_disabled": "INTEGER NOT NULL DEFAULT 0",
            "deletion_requested_at": "TEXT",
            "archived_at": "TEXT",
            "deletion_total": "INTEGER NOT NULL DEFAULT 0",
            "deletion_completed": "INTEGER NOT NULL DEFAULT 0",
        }
        for column, definition in people_migrations.items():
            if column not in people_columns:
                self.connection.execute(
                    f"ALTER TABLE people ADD COLUMN {column} {definition}"
                )
        self.connection.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_people_ha_person_id "
            "ON people(ha_person_id)"
        )
        self.connection.execute(
            """
            UPDATE people SET ha_link_status = CASE
                WHEN ha_person_entity_id IS NULL THEN 'unlinked'
                ELSE 'unknown'
            END
            WHERE ha_link_status NOT IN ('linked', 'missing', 'unknown', 'unlinked')
               OR (ha_person_entity_id IS NOT NULL AND ha_link_status = 'unlinked')
            """
        )
        mobile_permission_columns = {
            row[1] for row in self.connection.execute(
                "PRAGMA table_info(mobile_nfc_permissions)"
            ).fetchall()
        }
        if "suspended" not in mobile_permission_columns:
            self.connection.execute(
                "ALTER TABLE mobile_nfc_permissions "
                "ADD COLUMN suspended INTEGER NOT NULL DEFAULT 0"
            )
        if "ha_person_entity_id" not in mobile_permission_columns:
            self.connection.execute(
                "ALTER TABLE mobile_nfc_permissions ADD COLUMN ha_person_entity_id TEXT"
            )
            self.connection.execute(
                """
                UPDATE mobile_nfc_permissions
                SET ha_person_entity_id = (
                    SELECT people.ha_person_entity_id FROM people
                    WHERE people.id = mobile_nfc_permissions.person_id
                )
                WHERE enabled = 1
                """
            )
        keypad_credential_columns = {
            row[1] for row in self.connection.execute(
                "PRAGMA table_info(keypad_credentials)"
            ).fetchall()
        }
        migrated_plaintext_credentials = False
        if "hash_version" not in keypad_credential_columns:
            # Version 1 credentials included the keypad action in the HMAC.
            # Keep that scope so existing installations remain usable.
            self.connection.execute(
                "ALTER TABLE keypad_credentials "
                "ADD COLUMN hash_version INTEGER NOT NULL DEFAULT 1"
            )
        if "secret_ciphertext" not in keypad_credential_columns:
            self.connection.execute(
                "ALTER TABLE keypad_credentials ADD COLUMN secret_ciphertext TEXT"
            )
        if "secret_value" in keypad_credential_columns:
            # Migrate databases created by the pre-release plaintext draft.
            self.connection.execute("PRAGMA secure_delete = ON")
            rows = self.connection.execute(
                "SELECT id, secret_value FROM keypad_credentials "
                "WHERE secret_value IS NOT NULL AND secret_value != ''"
            ).fetchall()
            for row in rows:
                self.connection.execute(
                    "UPDATE keypad_credentials SET secret_ciphertext = ? WHERE id = ?",
                    (self.encrypt_keypad_secret(row["secret_value"]), row["id"]),
                )
            self.connection.execute(
                "UPDATE keypad_credentials SET secret_value = NULL"
            )
            migrated_plaintext_credentials = bool(rows)
        self.connection.execute(
            """
            INSERT INTO settings(key, value) VALUES ('initial_seed_complete', '1')
            ON CONFLICT(key) DO NOTHING
            """
        )
        self.connection.execute(
            """
            INSERT INTO settings(key, value) VALUES ('privacy_mode', '1')
            ON CONFLICT(key) DO NOTHING
            """
        )
        self.connection.execute(
            """
            INSERT INTO settings(key, value)
            SELECT 'last_access_event:display1', value FROM settings
            WHERE key = 'last_access_event'
            ON CONFLICT(key) DO NOTHING
            """
        )
        self.connection.execute(
            """
            INSERT INTO settings(key, value)
            SELECT 'last_management_event:display1', value FROM settings
            WHERE key = 'last_management_event'
            ON CONFLICT(key) DO NOTHING
            """
        )
        self.connection.execute(
            "UPDATE deletion_queue SET state = 'queued' WHERE state = 'sent'"
        )
        firmware_columns = {
            row[1] for row in self.connection.execute(
                "PRAGMA table_info(firmware_operations)"
            ).fetchall()
        }
        if "target_version" not in firmware_columns:
            self.connection.execute(
                "ALTER TABLE firmware_operations ADD COLUMN target_version TEXT"
            )
        if "update_kind" not in firmware_columns:
            self.connection.execute(
                "ALTER TABLE firmware_operations ADD COLUMN update_kind TEXT NOT NULL DEFAULT 'create'"
            )
        self.connection.commit()
        if migrated_plaintext_credentials:
            # Remove both old database pages and WAL frames that could retain
            # values from the pre-release plaintext draft.
            self.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.connection.execute("VACUUM")
        self.bootstrap_access_model()
        self.recover_person_deletions()
        self.purge_events()

    def bootstrap_access_model(self):
        with self.connection:
            rows = self.connection.execute(
                "SELECT reader_id, slot, name, person_id FROM users ORDER BY reader_id, slot"
            ).fetchall()
            for row in rows:
                person_id = row["person_id"] or self.ensure_person(row["name"], commit=False)
                self.connection.execute(
                    "UPDATE users SET person_id = ? WHERE reader_id = ? AND slot = ?",
                    (person_id, row["reader_id"], row["slot"]),
                )
            self.connection.execute(
                """
                UPDATE doors SET open_action = CASE
                    WHEN entity_id LIKE 'lock.%' THEN 'open'
                    WHEN entity_id LIKE 'switch.%' THEN 'turn_on'
                    WHEN entity_id LIKE 'button.%' OR entity_id LIKE 'input_button.%' THEN 'press'
                    WHEN entity_id LIKE 'cover.%' THEN 'open_cover'
                    ELSE open_action
                END
                WHERE open_action = ''
                """
            )
            # Existing private installations used automatic entity discovery for
            # the original reader. Mark only that legacy/incomplete configuration;
            # clean installations always store explicit entity mappings.
            legacy = self.connection.execute(
                """
                SELECT id, config_json FROM readers
                WHERE id = 'display1' AND reader_type = 'fingerprint'
                """
            ).fetchone()
            if legacy:
                try:
                    legacy_config = json.loads(legacy["config_json"] or "{}")
                except json.JSONDecodeError:
                    legacy_config = {}
                if not legacy_config.get("slot_entity"):
                    legacy_config["legacy_autodiscovery"] = True
                    self.connection.execute(
                        "UPDATE readers SET config_json = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(legacy_config), now_iso(), legacy["id"]),
                    )

    def ensure_person(self, name, commit=True):
        clean_name = str(name or "").strip()
        wanted = normalized(clean_name)
        if not wanted:
            raise ValueError("Name cannot be empty")
        row = self.connection.execute(
            "SELECT id FROM people WHERE normalized_name = ?", (wanted,)
        ).fetchone()
        if row:
            return row["id"]
        timestamp = now_iso()
        cursor = self.connection.execute(
            """
            INSERT INTO people(name, normalized_name, status, created_at, updated_at)
            VALUES (?, ?, 'active', ?, ?)
            """,
            (clean_name, wanted, timestamp, timestamp),
        )
        if commit:
            self.connection.commit()
        return cursor.lastrowid

    def users(self, reader_id=None):
        if reader_id:
            rows = self.connection.execute(
                "SELECT * FROM users WHERE reader_id = ? ORDER BY slot", (reader_id,)
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT * FROM users ORDER BY reader_id, slot"
            ).fetchall()
        return [dict(row) for row in rows]

    def user(self, slot, reader_id="display1"):
        row = self.connection.execute(
            "SELECT * FROM users WHERE reader_id = ? AND slot = ?",
            (reader_id, slot),
        ).fetchone()
        return dict(row) if row else None

    def put_user(self, slot, name, finger="", status="active", reader_id="display1"):
        timestamp = now_iso()
        person_id = self.ensure_person(name)
        if not self.person_access_allowed(person_id):
            raise ValueError("Identity is not active")
        self.connection.execute(
            """
            INSERT INTO users(
                reader_id, slot, name, finger, status, enrolled_at, updated_at, person_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(reader_id, slot) DO UPDATE SET
                name = excluded.name,
                finger = excluded.finger,
                status = excluded.status,
                updated_at = excluded.updated_at,
                person_id = excluded.person_id
            """,
            (reader_id, slot, name, finger, status, timestamp, timestamp, person_id),
        )
        self.connection.commit()

    def activate(self, slot, reader_id="display1"):
        timestamp = now_iso()
        cursor = self.connection.execute(
            """
            UPDATE users SET status = 'active', updated_at = ?
            WHERE reader_id = ? AND slot = ?
            """,
            (timestamp, reader_id, slot),
        )
        if cursor.rowcount == 0:
            self.put_user(slot, f"ID {slot}", "", "active", reader_id)
        else:
            self.connection.commit()

    def remove_user(self, slot, reader_id="display1"):
        self.connection.execute(
            "DELETE FROM users WHERE reader_id = ? AND slot = ?", (reader_id, slot)
        )
        self.connection.commit()

    def queue_delete(self, slot, reader_id="display1"):
        timestamp = now_iso()
        with self.connection:
            self.connection.execute(
                """
                UPDATE users SET status = 'deleting', updated_at = ?
                WHERE reader_id = ? AND slot = ?
                """,
                (timestamp, reader_id, slot),
            )
            self.connection.execute(
                """
                INSERT INTO deletion_queue(
                    reader_id, slot, state, attempts, requested_at, updated_at
                ) VALUES (?, ?, 'queued', 0, ?, ?)
                ON CONFLICT(reader_id, slot) DO UPDATE SET
                    state = CASE
                        WHEN deletion_queue.state = 'sent' THEN deletion_queue.state
                        ELSE 'queued'
                    END,
                    last_error = NULL,
                    updated_at = excluded.updated_at
                """,
                (reader_id, slot, timestamp, timestamp),
            )

    def deletion(self, slot, reader_id="display1"):
        row = self.connection.execute(
            "SELECT * FROM deletion_queue WHERE reader_id = ? AND slot = ?",
            (reader_id, slot),
        ).fetchone()
        return dict(row) if row else None

    def deletions(self):
        rows = self.connection.execute(
            "SELECT * FROM deletion_queue ORDER BY requested_at, reader_id, slot"
        ).fetchall()
        return [dict(row) for row in rows]

    def mark_delete_attempt(self, slot, baseline_count, reader_id="display1"):
        timestamp = now_iso()
        expected_count = max(0, baseline_count - 1)
        self.connection.execute(
            """
            UPDATE deletion_queue SET
                state = 'sent',
                attempts = attempts + 1,
                baseline_count = COALESCE(baseline_count, ?),
                expected_count = COALESCE(expected_count, ?),
                last_error = NULL,
                updated_at = ?
            WHERE reader_id = ? AND slot = ?
            """,
            (baseline_count, expected_count, timestamp, reader_id, slot),
        )
        self.connection.commit()

    def mark_delete_retry(self, slot, error, reader_id="display1"):
        self.connection.execute(
            """
            UPDATE deletion_queue SET state = 'retry', last_error = ?, updated_at = ?
            WHERE reader_id = ? AND slot = ?
            """,
            (str(error)[:240], now_iso(), reader_id, slot),
        )
        self.connection.commit()

    def complete_delete(self, slot, reader_id="display1"):
        deletion = self.deletion(slot, reader_id)
        if not deletion:
            return None
        user = self.user(slot, reader_id)
        person_id = user.get("person_id") if user else None
        with self.connection:
            self.connection.execute(
                "DELETE FROM deletion_queue WHERE reader_id = ? AND slot = ?",
                (reader_id, slot),
            )
            self.connection.execute(
                "DELETE FROM users WHERE reader_id = ? AND slot = ?",
                (reader_id, slot),
            )
            if person_id:
                self.connection.execute(
                    """
                    UPDATE people SET deletion_completed =
                        MIN(deletion_total, deletion_completed + 1),
                        updated_at = ?
                    WHERE id = ? AND status = 'deletion_pending'
                    """,
                    (now_iso(), person_id),
                )
        archived = self.try_archive_person(person_id) if person_id else False
        return (user | {"person_archived": archived}) if user else None

    def recover_person_deletions(self):
        """Restore every durable person deletion after an add-on restart."""
        rows = self.connection.execute(
            "SELECT id, name FROM people WHERE status = 'deletion_pending'"
        ).fetchall()
        archived = []
        for person in rows:
            fingerprints = self.connection.execute(
                "SELECT reader_id, slot FROM users WHERE person_id = ?",
                (person["id"],),
            ).fetchall()
            timestamp = now_iso()
            with self.connection:
                self.connection.execute(
                    "UPDATE keypad_credentials SET status = 'revoked', updated_at = ? "
                    "WHERE person_id = ? AND status != 'revoked'",
                    (timestamp, person["id"]),
                )
                self.connection.execute(
                    "UPDATE mobile_nfc_permissions SET enabled = 0, suspended = 1, "
                    "updated_at = ? WHERE person_id = ?",
                    (timestamp, person["id"]),
                )
                for fingerprint in fingerprints:
                    self.connection.execute(
                        "UPDATE users SET status = 'deleting', updated_at = ? "
                        "WHERE reader_id = ? AND slot = ?",
                        (timestamp, fingerprint["reader_id"], fingerprint["slot"]),
                    )
                    self.connection.execute(
                        """
                        INSERT INTO deletion_queue(
                            reader_id, slot, state, attempts, requested_at, updated_at
                        ) VALUES (?, ?, 'queued', 0, ?, ?)
                        ON CONFLICT(reader_id, slot) DO UPDATE SET
                            state = CASE WHEN deletion_queue.state = 'sent'
                                         THEN 'queued' ELSE deletion_queue.state END,
                            updated_at = excluded.updated_at
                        """,
                        (
                            fingerprint["reader_id"], fingerprint["slot"],
                            timestamp, timestamp,
                        ),
                    )
            if not fingerprints and self.try_archive_person(person["id"]):
                archived.append(person["name"])
        for name in archived:
            self.add_event(
                "person_archived",
                detail=f"{name} · restart recovery",
                source="access_manager",
            )

    def rename_user(self, slot, name, finger, reader_id="display1"):
        user = self.user(slot, reader_id)
        if not user:
            return
        timestamp = now_iso()
        person_id = user.get("person_id") or self.ensure_person(user["name"])
        with self.connection:
            self.connection.execute(
                """
                UPDATE people SET name = ?, normalized_name = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, normalized(name), timestamp, person_id),
            )
            self.connection.execute(
                "UPDATE users SET name = ?, updated_at = ? WHERE person_id = ?",
                (name, timestamp, person_id),
            )
            self.connection.execute(
                """
                UPDATE users SET finger = ?, updated_at = ?
                WHERE reader_id = ? AND slot = ?
                """,
                (finger, timestamp, reader_id, slot),
            )

    def finger_in_use(self, name, finger, reader_id="display1", exclude_slot=None):
        wanted_name = normalized(name)
        for user in self.users(reader_id):
            if exclude_slot is not None and user["slot"] == exclude_slot:
                continue
            if normalized(user["name"]) == wanted_name and user["finger"] == finger:
                return user
        return None

    def person(self, person_id):
        row = self.connection.execute(
            "SELECT * FROM people WHERE id = ?", (person_id,)
        ).fetchone()
        return dict(row) if row else None

    def person_by_name(self, name):
        row = self.connection.execute(
            "SELECT * FROM people WHERE normalized_name = ?", (normalized(name),)
        ).fetchone()
        return dict(row) if row else None

    def people(self):
        people = [
            dict(row) for row in self.connection.execute(
                "SELECT * FROM people WHERE status IN ('active', 'deletion_pending') "
                "ORDER BY name COLLATE NOCASE"
            ).fetchall()
        ]
        fingerprints = self.users()
        keypad_credentials = self.keypad_credentials()
        for person in people:
            person["ha_auto_link_disabled"] = bool(
                person.get("ha_auto_link_disabled")
            )
            person["ha_link_state"] = person.get("ha_link_status", "unknown")
            if person["status"] == "deletion_pending":
                total = int(person.get("deletion_total") or 0)
                done = int(person.get("deletion_completed") or 0)
                person["deletion"] = {
                    "total": total,
                    "done": done,
                    "pending": max(0, total - done),
                    "blocked_readers": [],
                }
            person["credentials"] = []
            for fingerprint in fingerprints:
                if fingerprint.get("person_id") != person["id"]:
                    continue
                person["credentials"].append(
                    {
                        "id": f"fingerprint:{fingerprint['reader_id']}:{fingerprint['slot']}",
                        "type": "fingerprint",
                        "reader_id": fingerprint["reader_id"],
                        "slot": fingerprint["slot"],
                        "finger": fingerprint["finger"],
                        "label": FINGER_LABELS.get(
                            fingerprint["finger"], fingerprint["finger"] or "Dedo sin asignar"
                        ),
                        "status": fingerprint["status"],
                    }
                )
            for credential in keypad_credentials:
                if credential["person_id"] != person["id"]:
                    continue
                legacy_action_scope = int(credential.get("hash_version", 1)) == 1
                ciphertext = credential.get("secret_ciphertext")
                display_value = None
                if ciphertext and not self.privacy_mode():
                    try:
                        display_value = self.decrypt_keypad_secret(ciphertext)
                    except ValueError:
                        display_value = None
                person["credentials"].append(
                    {
                        "id": f"keypad:{credential['id']}",
                        "type": "keypad",
                        "reader_id": credential["reader_id"],
                        "code_hint": credential["code_hint"],
                        "display_value": display_value,
                        "revealable": bool(ciphertext),
                        "label": credential["code_hint"],
                        "keypad_action": credential["keypad_action"],
                        "normalized_action": credential["normalized_action"],
                        "legacy_action_scope": legacy_action_scope,
                        "status": credential["status"],
                    }
                )
        return people

    def create_person(self, name):
        wanted = normalized(name)
        if not wanted:
            raise ValueError("Enter a name")
        existing = self.connection.execute(
            "SELECT id FROM people WHERE normalized_name = ?", (wanted,)
        ).fetchone()
        if existing:
            raise ValueError("A person with that name already exists")
        return self.ensure_person(name)

    def create_linked_person(self, name, entity_id, ha_person_id):
        if not normalized(name) or not str(entity_id).startswith("person.") or not ha_person_id:
            raise ValueError("A name and verified Home Assistant Person are required")
        timestamp = now_iso()
        try:
            with self.connection:
                cursor = self.connection.execute(
                    "INSERT INTO people(name, normalized_name, ha_person_entity_id, ha_person_id, "
                    "ha_link_status, created_at, updated_at) VALUES (?, ?, ?, ?, 'linked', ?, ?)",
                    (str(name).strip(), normalized(name), entity_id, str(ha_person_id), timestamp, timestamp),
                )
        except sqlite3.IntegrityError as error:
            raise ValueError("That name or Home Assistant Person is already linked") from error
        return cursor.lastrowid

    def link_ha_person(self, person_id, entity_id, ha_person_id=None):
        person = self.person(person_id)
        if not person:
            raise ValueError("Person not found")
        if person["status"] != "active":
            raise ValueError("Only an active identity can be linked")
        entity_id = str(entity_id).strip()
        if not entity_id.startswith("person."):
            raise ValueError("Invalid Home Assistant Person entity")
        previous = person.get("ha_person_entity_id")
        stable_id = str(ha_person_id or "").strip() or None
        if stable_id is None and previous == entity_id:
            stable_id = person.get("ha_person_id")
        identity_changed = (
            person.get("ha_person_id") is not None
            and person["ha_person_id"] != stable_id
        )
        suspended = 0
        try:
            with self.connection:
                if previous != entity_id or identity_changed:
                    cursor = self.connection.execute(
                        """
                        UPDATE mobile_nfc_permissions
                        SET suspended = CASE WHEN enabled = 1 THEN 1 ELSE suspended END,
                            updated_at = ?
                        WHERE person_id = ? AND enabled = 1
                        """,
                        (now_iso(), person_id),
                    )
                    suspended = cursor.rowcount
                self.connection.execute(
                    """
                    UPDATE people SET ha_person_entity_id = ?, ha_person_id = ?,
                        ha_link_status = 'linked', ha_auto_link_disabled = 0,
                        updated_at = ? WHERE id = ?
                    """,
                    (entity_id, stable_id, now_iso(), person_id),
                )
        except sqlite3.IntegrityError as error:
            raise ValueError(
                "That Home Assistant Person is already linked"
            ) from error
        return {
            "previous_entity_id": previous,
            "ha_person_entity_id": entity_id,
            "suspended_permissions": suspended,
        }

    def unlink_ha_person(self, person_id):
        person = self.person(person_id)
        if not person:
            raise ValueError("Person not found")
        if person["status"] != "active":
            raise ValueError("Only an active identity can be unlinked")
        previous = person.get("ha_person_entity_id")
        with self.connection:
            cursor = self.connection.execute(
                """
                UPDATE mobile_nfc_permissions
                SET suspended = CASE WHEN enabled = 1 THEN 1 ELSE suspended END,
                    updated_at = ?
                WHERE person_id = ? AND enabled = 1
                """,
                (now_iso(), person_id),
            )
            self.connection.execute(
                """
                UPDATE people SET ha_person_entity_id = NULL, ha_person_id = NULL,
                    ha_link_status = 'unlinked', ha_auto_link_disabled = 1,
                    updated_at = ? WHERE id = ?
                """,
                (now_iso(), person_id),
            )
        return {
            "previous_entity_id": previous,
            "suspended_permissions": cursor.rowcount,
        }

    @staticmethod
    def normalized_ha_people(ha_people):
        result = []
        for item in ha_people or []:
            if not isinstance(item, dict):
                continue
            entity_id = str(item.get("entity_id") or "").strip()
            if not entity_id.startswith("person."):
                continue
            result.append({
                "entity_id": entity_id,
                "ha_person_id": str(item.get("ha_person_id") or item.get("id") or "").strip() or None,
                "name": str(item.get("name") or entity_id.split(".", 1)[1]),
            })
        entity_counts = {}
        id_counts = {}
        for item in result:
            entity_counts[item["entity_id"]] = entity_counts.get(item["entity_id"], 0) + 1
            if item["ha_person_id"]:
                id_counts[item["ha_person_id"]] = id_counts.get(item["ha_person_id"], 0) + 1
        return [
            item for item in result
            if entity_counts[item["entity_id"]] == 1
            and (not item["ha_person_id"] or id_counts[item["ha_person_id"]] == 1)
        ]

    def reconcile_ha_people(self, ha_people, api_ready):
        """Match HA's immutable Person ID, allowing verified entity renames."""
        rows = self.connection.execute(
            "SELECT * FROM people WHERE status != 'archived'"
        ).fetchall()
        if not api_ready:
            with self.connection:
                for row in rows:
                    state = (
                        "unknown" if row["ha_person_entity_id"] else "unlinked"
                    )
                    if state != row["ha_link_status"]:
                        self.connection.execute(
                            "UPDATE people SET ha_link_status = ? WHERE id = ?",
                            (state, row["id"]),
                        )
            return
        items = self.normalized_ha_people(ha_people)
        available = {item["entity_id"]: item for item in items}
        by_id = {item["ha_person_id"]: item for item in items if item["ha_person_id"]}
        exact = {}
        for item in items:
            exact.setdefault(normalized(item["name"]), []).append(item)
        timestamp = now_iso()
        with self.connection:
            for row in rows:
                entity_id = row["ha_person_entity_id"]
                stable_id = row["ha_person_id"]
                # Never adopt a new identity merely because it reuses an entity ID.
                item = by_id.get(stable_id) if stable_id else available.get(entity_id)
                if (
                    row["status"] == "active"
                    and not entity_id
                    and not row["ha_auto_link_disabled"]
                ):
                    candidates = exact.get(normalized(row["name"]), [])
                    if len(candidates) == 1:
                        item = candidates[0]
                state = "missing" if entity_id else "unlinked"
                if item:
                    try:
                        self.connection.execute(
                            """
                            UPDATE people SET ha_person_entity_id = ?, ha_person_id = ?,
                                updated_at = ? WHERE id = ?
                                AND (ha_person_entity_id IS NOT ? OR ha_person_id IS NOT ?)
                            """,
                            (
                                item["entity_id"], item["ha_person_id"], timestamp, row["id"],
                                item["entity_id"], item["ha_person_id"],
                            ),
                        )
                    except sqlite3.IntegrityError:
                        # Another local identity already owns this binding.
                        pass
                    else:
                        state = "linked"
                        if stable_id and entity_id != item["entity_id"]:
                            # Only a verified rename carries existing NFC grants.
                            # Suspended/revoked grants remain suspended/revoked.
                            self.connection.execute(
                                """
                                UPDATE mobile_nfc_permissions
                                SET ha_person_entity_id = ?, updated_at = ?
                                WHERE person_id = ? AND ha_person_entity_id = ?
                                """,
                                (item["entity_id"], timestamp, row["id"], entity_id),
                            )
                if state != row["ha_link_status"]:
                    self.connection.execute(
                        "UPDATE people SET ha_link_status = ? WHERE id = ?",
                        (state, row["id"]),
                    )

    def auto_link_ha_people(self, ha_people):
        self.reconcile_ha_people(ha_people, True)

    def person_access_allowed(self, person_or_id):
        person = (
            person_or_id if isinstance(person_or_id, dict)
            else self.person(person_or_id)
        )
        return bool(person and person["status"] == "active")

    def mobile_nfc_eligible(self, person_id):
        person = self.person(person_id)
        return bool(
            person
            and person["status"] == "active"
            and person.get("ha_person_entity_id")
            and person.get("ha_link_status") == "linked"
        )

    def person_deletion_preview(self, person_id):
        person = self.person(person_id)
        if not person:
            raise ValueError("Person not found")
        fingerprints = [
            dict(row) for row in self.connection.execute(
                """
                SELECT users.reader_id, users.slot, users.finger, users.status,
                       readers.name AS reader_name, readers.enabled AS reader_enabled
                FROM users
                LEFT JOIN readers ON readers.id = users.reader_id
                WHERE users.person_id = ?
                ORDER BY users.reader_id, users.slot
                """,
                (person_id,),
            ).fetchall()
        ]
        for item in fingerprints:
            item["reader_enabled"] = bool(item.get("reader_enabled"))
            item["deletion"] = self.deletion(
                item["slot"], item["reader_id"]
            )
        keypads = [
            dict(row) for row in self.connection.execute(
                """
                SELECT keypad_credentials.id, keypad_credentials.reader_id,
                       keypad_credentials.code_hint, keypad_credentials.status,
                       readers.name AS reader_name
                FROM keypad_credentials
                LEFT JOIN readers
                    ON readers.id = keypad_credentials.reader_id
                WHERE keypad_credentials.person_id = ?
                ORDER BY keypad_credentials.reader_id, keypad_credentials.id
                """,
                (person_id,),
            ).fetchall()
        ]
        mobile = [
            dict(row) | {
                "enabled": bool(row["enabled"]),
                "suspended": bool(row["suspended"]),
            }
            for row in self.connection.execute(
                """
                SELECT mobile_nfc_permissions.*, doors.name AS door_name
                FROM mobile_nfc_permissions
                LEFT JOIN doors
                    ON doors.id = mobile_nfc_permissions.door_id
                WHERE mobile_nfc_permissions.person_id = ?
                ORDER BY mobile_nfc_permissions.door_id
                """,
                (person_id,),
            ).fetchall()
        ]
        blocked_readers = sorted({
            item["reader_id"] for item in fingerprints
            if not item["reader_enabled"]
            or (
                item.get("deletion")
                and item["deletion"].get("state") == "retry"
            )
        })
        return {
            "person": person,
            "fingerprints": fingerprints,
            "keypad_credentials": keypads,
            "mobile_nfc_permissions": mobile,
            "blocked_readers": blocked_readers,
            "counts": {
                "fingerprints": len(fingerprints),
                "keypad_credentials": len(keypads),
                "mobile_nfc_permissions": len(mobile),
            },
        }

    def begin_person_deletion(self, person_id):
        person = self.person(person_id)
        if not person:
            raise ValueError("Person not found")
        if person["status"] == "archived":
            return self.person_deletion_preview(person_id) | {
                "archived": True
            }
        if person["status"] == "deletion_pending":
            return self.person_deletion_preview(person_id) | {
                "archived": False
            }
        if person["status"] != "active":
            raise ValueError("Identity cannot be deleted")
        preview = self.person_deletion_preview(person_id)
        timestamp = now_iso()
        keypad_count = preview["counts"]["keypad_credentials"]
        mobile_count = preview["counts"]["mobile_nfc_permissions"]
        with self.connection:
            self.connection.execute(
                """
                UPDATE people SET status = 'deletion_pending',
                    deletion_requested_at = ?, deletion_total = ?,
                    deletion_completed = 0, updated_at = ?
                WHERE id = ?
                """,
                (
                    timestamp, len(preview["fingerprints"]),
                    timestamp, person_id,
                ),
            )
            self.connection.execute(
                """
                UPDATE keypad_credentials
                SET status = 'revoked', updated_at = ?
                WHERE person_id = ? AND status != 'revoked'
                """,
                (timestamp, person_id),
            )
            self.connection.execute(
                """
                UPDATE mobile_nfc_permissions
                SET enabled = 0, suspended = 1, updated_at = ?
                WHERE person_id = ?
                """,
                (timestamp, person_id),
            )
            for item in preview["fingerprints"]:
                self.connection.execute(
                    """
                    UPDATE users SET status = 'deleting', updated_at = ?
                    WHERE reader_id = ? AND slot = ?
                    """,
                    (timestamp, item["reader_id"], item["slot"]),
                )
                self.connection.execute(
                    """
                    INSERT INTO deletion_queue(
                        reader_id, slot, state, attempts,
                        requested_at, updated_at
                    )
                    VALUES (?, ?, 'queued', 0, ?, ?)
                    ON CONFLICT(reader_id, slot) DO UPDATE SET
                        state = CASE
                            WHEN deletion_queue.state = 'sent'
                            THEN deletion_queue.state ELSE 'queued'
                        END,
                        last_error = NULL,
                        updated_at = excluded.updated_at
                    """,
                    (
                        item["reader_id"], item["slot"],
                        timestamp, timestamp,
                    ),
                )
        self.add_event(
            "person_deletion_requested",
            detail=(
                f"{person['name']} · "
                f"{len(preview['fingerprints'])} fingerprints"
            ),
            source="access_manager",
        )
        if keypad_count:
            self.add_event(
                "person_keypad_credentials_revoked",
                detail=f"{person['name']} · {keypad_count}",
                source="access_manager",
            )
        if mobile_count:
            self.add_event(
                "person_mobile_nfc_permissions_revoked",
                detail=f"{person['name']} · {mobile_count}",
                source="access_manager",
            )
        archived = self.try_archive_person(person_id)
        return preview | {
            "person": self.person(person_id),
            "archived": archived,
        }

    def try_archive_person(self, person_id):
        if not person_id:
            return False
        person = self.person(person_id)
        if not person or person["status"] != "deletion_pending":
            return False
        remaining = self.connection.execute(
            "SELECT COUNT(*) FROM users WHERE person_id = ?",
            (person_id,),
        ).fetchone()[0]
        if remaining:
            return False
        timestamp = now_iso()
        with self.connection:
            self.connection.execute(
                "DELETE FROM keypad_credentials WHERE person_id = ?",
                (person_id,),
            )
            self.connection.execute(
                "DELETE FROM mobile_nfc_permissions WHERE person_id = ?",
                (person_id,),
            )
            cursor = self.connection.execute(
                """
                UPDATE people SET status = 'archived', archived_at = ?,
                    deletion_completed = deletion_total,
                    ha_person_entity_id = NULL, ha_person_id = NULL,
                    ha_link_status = 'unlinked',
                    ha_auto_link_disabled = 1, updated_at = ?
                WHERE id = ? AND status = 'deletion_pending'
                """,
                (timestamp, timestamp, person_id),
            )
        return cursor.rowcount > 0

    def rename_person(self, person_id, name):
        person = self.person(person_id)
        if not person or not normalized(name):
            raise ValueError("Invalid person or name")
        if person["status"] != "active":
            raise ValueError("Only an active identity can be renamed")
        timestamp = now_iso()
        with self.connection:
            self.connection.execute(
                """
                UPDATE people SET name = ?, normalized_name = ?, updated_at = ? WHERE id = ?
                """,
                (str(name).strip(), normalized(name), timestamp, person_id),
            )
            self.connection.execute(
                "UPDATE users SET name = ?, updated_at = ? WHERE person_id = ?",
                (str(name).strip(), timestamp, person_id),
            )

    def doors(self):
        doors = []
        for row in self.connection.execute(
            "SELECT * FROM doors ORDER BY name COLLATE NOCASE"
        ).fetchall():
            door = dict(row)
            door["default_action"] = door["open_action"]
            doors.append(door)
        return doors

    def mobile_nfc_tags(self):
        rows = self.connection.execute(
            "SELECT * FROM mobile_nfc_tags ORDER BY name COLLATE NOCASE, tag_id"
        ).fetchall()
        return [dict(row) | {"enabled": bool(row["enabled"])} for row in rows]

    def mobile_nfc_tag(self, tag_id):
        row = self.connection.execute(
            "SELECT * FROM mobile_nfc_tags WHERE tag_id = ?", (str(tag_id),)
        ).fetchone()
        return (dict(row) | {"enabled": bool(row["enabled"])}) if row else None

    def save_mobile_nfc_tag(self, tag_id, name, door_id, enabled=True):
        tag_id = str(tag_id).strip()
        name = str(name).strip()
        if not tag_id or len(tag_id) > 128 or not name or len(name) > 80:
            raise ValueError("Invalid Home Assistant tag")
        if not any(door["id"] == door_id for door in self.doors()):
            raise ValueError("Door not found")
        timestamp = now_iso()
        self.connection.execute(
            """
            INSERT INTO mobile_nfc_tags(tag_id, name, door_id, enabled, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(tag_id) DO UPDATE SET
                name = excluded.name,
                door_id = excluded.door_id,
                enabled = excluded.enabled,
                updated_at = excluded.updated_at
            """,
            (tag_id, name, door_id, int(bool(enabled)), timestamp, timestamp),
        )
        self.connection.commit()

    def delete_mobile_nfc_tag(self, tag_id):
        cursor = self.connection.execute(
            "DELETE FROM mobile_nfc_tags WHERE tag_id = ?", (str(tag_id),)
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def mobile_nfc_permissions(self, include_inactive=False):
        where = (
            "" if include_inactive
            else "WHERE enabled = 1 AND suspended = 0"
        )
        rows = self.connection.execute(
            f"""
            SELECT * FROM mobile_nfc_permissions
            {where}
            ORDER BY person_id, door_id
            """
        ).fetchall()
        return [
            dict(row) | {
                "enabled": bool(row["enabled"]),
                "suspended": bool(row["suspended"]),
                "requires_confirmation": bool(
                    row["enabled"] and row["suspended"]
                ),
            }
            for row in rows
        ]

    def mobile_nfc_allowed(self, person_id, door_id):
        row = self.connection.execute(
            """
            SELECT permissions.enabled
            FROM mobile_nfc_permissions AS permissions
            JOIN people ON people.id = permissions.person_id
            WHERE permissions.person_id = ? AND permissions.door_id = ?
              AND permissions.enabled = 1
              AND permissions.suspended = 0
              AND permissions.ha_person_entity_id =
                  people.ha_person_entity_id
              AND people.status = 'active'
              AND people.ha_link_status = 'linked'
            """,
            (person_id, door_id),
        ).fetchone()
        return bool(row and row["enabled"])

    def set_mobile_nfc_permission(self, person_id, door_id, enabled):
        person = self.person(person_id)
        if not person:
            raise ValueError("Person not found")
        if enabled and not self.mobile_nfc_eligible(person_id):
            raise ValueError(
                "Link the user to a confirmed Home Assistant Person first"
            )
        if not any(door["id"] == door_id for door in self.doors()):
            raise ValueError("Door not found")
        timestamp = now_iso()
        self.connection.execute(
            """
            INSERT INTO mobile_nfc_permissions(
                person_id, door_id, enabled, suspended,
                ha_person_entity_id, created_at, updated_at
            ) VALUES (?, ?, ?, 0, ?, ?, ?)
            ON CONFLICT(person_id, door_id) DO UPDATE SET
                enabled = excluded.enabled,
                suspended = 0,
                ha_person_entity_id = excluded.ha_person_entity_id,
                updated_at = excluded.updated_at
            """,
            (
                person_id, door_id, int(bool(enabled)),
                person.get("ha_person_entity_id"), timestamp, timestamp,
            ),
        )
        self.connection.commit()

    def claim_mobile_nfc_event(self, event_id):
        event_id = str(event_id or "").strip()
        if not event_id:
            return True
        try:
            with self.connection:
                self.connection.execute(
                    "INSERT INTO mobile_nfc_event_ids(event_id, occurred_at) VALUES (?, ?)",
                    (event_id, now_iso()),
                )
                self.connection.execute(
                    """
                    DELETE FROM mobile_nfc_event_ids
                    WHERE event_id NOT IN (
                        SELECT event_id FROM mobile_nfc_event_ids
                        ORDER BY occurred_at DESC LIMIT 1000
                    )
                    """
                )
            return True
        except sqlite3.IntegrityError:
            return False

    def doors_for_activity_entity(self, entity_id):
        rows = self.connection.execute(
            """
            SELECT * FROM doors
            WHERE entity_id = ? OR door_sensor_entity = ?
            ORDER BY name COLLATE NOCASE
            """,
            (entity_id, entity_id),
        ).fetchall()
        doors = []
        for row in rows:
            door = dict(row)
            door["default_action"] = door["open_action"]
            doors.append(door)
        return doors

    def readers(self):
        readers = []
        rows = self.connection.execute(
            "SELECT * FROM readers ORDER BY name COLLATE NOCASE"
        ).fetchall()
        for row in rows:
            reader = dict(row)
            try:
                reader["config"] = json.loads(reader.pop("config_json"))
            except (TypeError, json.JSONDecodeError):
                reader["config"] = {}
            reader["enabled"] = bool(reader["enabled"])
            readers.append(reader)
        return readers

    def reader(self, reader_id):
        return next((reader for reader in self.readers() if reader["id"] == reader_id), None)

    def create_door(
        self, door_id, name, entity_id, open_action, door_sensor_entity=""
    ):
        timestamp = now_iso()
        self.connection.execute(
            """
            INSERT INTO doors(
                id, name, entity_id, door_sensor_entity, open_action,
                created_at, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                door_id, name, entity_id, door_sensor_entity, open_action,
                timestamp, timestamp,
            ),
        )
        self.connection.commit()

    def update_door(
        self, door_id, name, entity_id, open_action, door_sensor_entity=None
    ):
        cursor = self.connection.execute(
            """
            UPDATE doors SET name = ?, entity_id = ?,
                   door_sensor_entity = COALESCE(?, door_sensor_entity),
                   open_action = ?, updated_at = ?
            WHERE id = ?
            """,
            (name, entity_id, door_sensor_entity, open_action, now_iso(), door_id),
        )
        self.connection.commit()
        if cursor.rowcount == 0:
            raise ValueError("Door not found")

    def set_door_sensor(self, door_id, door_sensor_entity):
        self.connection.execute(
            "UPDATE doors SET door_sensor_entity = ?, updated_at = ? WHERE id = ?",
            (door_sensor_entity, now_iso(), door_id),
        )
        self.connection.commit()

    def managed_automations(self):
        items = []
        rows = self.connection.execute(
            "SELECT * FROM managed_automations ORDER BY id"
        ).fetchall()
        for row in rows:
            item = dict(row)
            try:
                item["config"] = json.loads(item.pop("config_json"))
            except (TypeError, json.JSONDecodeError):
                item["config"] = {}
            item["enabled"] = bool(item["enabled"])
            items.append(item)
        return items

    def managed_automation(self, automation_id):
        return next(
            (item for item in self.managed_automations() if item["id"] == automation_id),
            None,
        )

    def upsert_managed_automation(
        self, automation_id, automation_type, door_id, ha_config_id, enabled, config,
    ):
        timestamp = now_iso()
        self.connection.execute(
            """
            INSERT INTO managed_automations(
                id, automation_type, door_id, ha_config_id, enabled, config_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                automation_type = excluded.automation_type,
                door_id = excluded.door_id,
                ha_config_id = excluded.ha_config_id,
                enabled = excluded.enabled,
                config_json = excluded.config_json,
                updated_at = excluded.updated_at
            """,
            (
                automation_id, automation_type, door_id, ha_config_id,
                1 if enabled else 0, json.dumps(config), timestamp, timestamp,
            ),
        )
        self.connection.commit()

    def delete_managed_automation(self, automation_id):
        cursor = self.connection.execute(
            "DELETE FROM managed_automations WHERE id = ?", (automation_id,)
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def update_reader(self, reader_id, name, door_id, enabled=True, config=None):
        if not self.reader(reader_id):
            raise ValueError("Reader not found")
        if door_id and not any(door["id"] == door_id for door in self.doors()):
            raise ValueError("Door not found")
        if config is None:
            self.connection.execute(
                """
                UPDATE readers SET name = ?, door_id = ?, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (name, door_id or None, 1 if enabled else 0, now_iso(), reader_id),
            )
        else:
            self.connection.execute(
                """
                UPDATE readers SET name = ?, door_id = ?, enabled = ?,
                    config_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    name, door_id or None, 1 if enabled else 0,
                    json.dumps(config), now_iso(), reader_id,
                ),
            )
        self.connection.commit()

    def create_reader(self, reader_id, name, reader_type, door_id, config, enabled=True):
        if reader_type not in {"fingerprint", "keypad"}:
            raise ValueError("Invalid reader type")
        if door_id and not any(door["id"] == door_id for door in self.doors()):
            raise ValueError("Door not found")
        timestamp = now_iso()
        self.connection.execute(
            """
            INSERT INTO readers(
                id, name, reader_type, door_id, enabled, config_json,
                created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reader_id, name, reader_type, door_id or None,
                1 if enabled else 0, json.dumps(config), timestamp, timestamp,
            ),
        )
        self.connection.commit()

    def credential_key(self):
        key = self.setting("credential_hmac_key")
        if not key:
            key = secrets.token_hex(32)
            self.set_setting("credential_hmac_key", key)
        return bytes.fromhex(key)

    def credential_cipher(self):
        if self._credential_cipher is not None:
            return self._credential_cipher
        key_path = DATA_DIR / "credential_encryption.key"
        try:
            key = key_path.read_bytes().strip()
        except FileNotFoundError:
            generated = Fernet.generate_key()
            try:
                descriptor = os.open(
                    key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                key = key_path.read_bytes().strip()
            else:
                try:
                    os.write(descriptor, generated + b"\n")
                finally:
                    os.close(descriptor)
                key = generated
        try:
            os.chmod(key_path, 0o600)
            self._credential_cipher = Fernet(key)
        except (OSError, ValueError) as error:
            raise RuntimeError("Credential encryption key is invalid") from error
        return self._credential_cipher

    def encrypt_keypad_secret(self, code):
        value = self.clean_keypad_secret(code)
        return self.credential_cipher().encrypt(value.encode("utf-8")).decode("ascii")

    def decrypt_keypad_secret(self, ciphertext):
        if not ciphertext:
            raise ValueError("This credential must be registered again before it can be viewed")
        try:
            return self.credential_cipher().decrypt(
                str(ciphertext).encode("ascii")
            ).decode("utf-8")
        except (InvalidToken, UnicodeDecodeError, ValueError) as error:
            raise ValueError("The encrypted credential could not be read") from error

    def reveal_keypad_credential(self, credential_id):
        row = self.connection.execute(
            "SELECT secret_ciphertext FROM keypad_credentials "
            "WHERE id = ? AND status = 'active'",
            (credential_id,),
        ).fetchone()
        if not row:
            raise LookupError("Credential not found")
        return self.decrypt_keypad_secret(row["secret_ciphertext"])

    def reveal_shared_keypad_credential(self, credential_id):
        row = self.connection.execute(
            "SELECT secret_ciphertext FROM shared_keypad_credentials "
            "WHERE id = ? AND status = 'active'",
            (credential_id,),
        ).fetchone()
        if not row:
            raise LookupError("Shared credential not found")
        return self.decrypt_keypad_secret(row["secret_ciphertext"])

    def privacy_mode(self):
        return self.setting("privacy_mode") != "0"

    def set_privacy_mode(self, enabled):
        self.set_setting("privacy_mode", "1" if enabled else "0")

    @staticmethod
    def clean_keypad_secret(code):
        value = "" if code is None else str(code).strip()
        if (
            not value
            or value.lower() in {"unknown", "unavailable"}
            or len(value) > 128
            or any(ord(char) < 32 or ord(char) == 127 for char in value)
        ):
            raise ValueError("Enter a valid code or tag up to 128 characters")
        return value

    def credential_hash(self, reader_id, code):
        value = self.clean_keypad_secret(code)
        message = f"v2\0{reader_id}\0{value}".encode("utf-8")
        return hmac.new(self.credential_key(), message, hashlib.sha256).hexdigest()

    def legacy_credential_hash(self, reader_id, code, keypad_action):
        value = self.clean_keypad_secret(code)
        message = f"{reader_id}\0{value}\0{keypad_action}".encode("utf-8")
        return hmac.new(self.credential_key(), message, hashlib.sha256).hexdigest()

    @staticmethod
    def code_hint(code):
        value = "" if code is None else str(code).strip()
        if value.startswith("+"):
            return f"Tag •••{value[-3:]}"
        return f"Code ••{value[-2:]}" if value else "Code"

    def keypad_credentials(self):
        return [
            dict(row) for row in self.connection.execute(
                """
                SELECT * FROM keypad_credentials WHERE status = 'active'
                ORDER BY reader_id, id
                """
            ).fetchall()
        ]

    def shared_keypad_credentials(self):
        credentials = []
        rows = self.connection.execute(
            """
            SELECT * FROM shared_keypad_credentials WHERE status = 'active'
            ORDER BY label COLLATE NOCASE, reader_id, id
            """
        ).fetchall()
        for row in rows:
            credential = dict(row)
            ciphertext = credential.pop("secret_ciphertext", None)
            credential.pop("secret_hash", None)
            credential["revealable"] = bool(ciphertext)
            credential["display_value"] = None
            if ciphertext and not self.privacy_mode():
                try:
                    credential["display_value"] = self.decrypt_keypad_secret(ciphertext)
                except ValueError:
                    pass
            credentials.append(credential)
        return credentials

    def keypad_digest_in_use(self, reader_id, digest):
        personal = self.connection.execute(
            """
            SELECT 1 FROM keypad_credentials
            WHERE reader_id = ? AND secret_hash = ? AND status = 'active'
            """,
            (reader_id, digest),
        ).fetchone()
        shared = self.connection.execute(
            """
            SELECT 1 FROM shared_keypad_credentials
            WHERE reader_id = ? AND secret_hash = ? AND status = 'active'
            """,
            (reader_id, digest),
        ).fetchone()
        return bool(personal or shared)

    def add_keypad_credential(self, person_id, reader_id, code):
        person = self.person(person_id)
        if not person:
            raise ValueError("Person not found")
        if person["status"] != "active":
            raise ValueError("Identity is not active")
        reader = self.reader(reader_id)
        if not reader or reader["reader_type"] != "keypad":
            raise ValueError("Keypad not found")
        value = self.clean_keypad_secret(code)
        digest = self.credential_hash(reader_id, value)
        if self.keypad_digest_in_use(reader_id, digest):
            raise ValueError("That code or tag is already linked to this keypad")
        timestamp = now_iso()
        try:
            cursor = self.connection.execute(
                """
                INSERT INTO keypad_credentials(
                    person_id, reader_id, secret_hash, hash_version, secret_ciphertext,
                    code_hint, keypad_action, normalized_action, status,
                    created_at, updated_at
                ) VALUES (?, ?, ?, 2, ?, ?, '', '', 'active', ?, ?)
                """,
                (
                    person_id, reader_id, digest,
                    self.encrypt_keypad_secret(value),
                    self.code_hint(value),
                    timestamp, timestamp,
                ),
            )
            self.connection.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError as error:
            raise ValueError("That code or tag is already linked to this keypad") from error

    def add_shared_keypad_credential(self, label, reader_id, code):
        label = str(label or "").strip()
        if not label or len(label) > 80 or any(char in label for char in "\r\n"):
            raise ValueError("Enter a shared credential label up to 80 characters")
        reader = self.reader(reader_id)
        if not reader or reader["reader_type"] != "keypad":
            raise ValueError("Keypad not found")
        value = self.clean_keypad_secret(code)
        digest = self.credential_hash(reader_id, value)
        if self.keypad_digest_in_use(reader_id, digest):
            raise ValueError("That code or tag is already linked to this keypad")
        timestamp = now_iso()
        try:
            cursor = self.connection.execute(
                """
                INSERT INTO shared_keypad_credentials(
                    label, reader_id, secret_hash, hash_version,
                    secret_ciphertext, code_hint, status, created_at, updated_at
                ) VALUES (?, ?, ?, 2, ?, ?, 'active', ?, ?)
                """,
                (
                    label, reader_id, digest, self.encrypt_keypad_secret(value),
                    self.code_hint(value), timestamp, timestamp,
                ),
            )
            self.connection.commit()
            return cursor.lastrowid
        except sqlite3.IntegrityError as error:
            raise ValueError("That code or tag is already linked to this keypad") from error

    def find_keypad_credential(self, reader_id, code, keypad_action):
        digest = self.credential_hash(reader_id, code)
        row = self.connection.execute(
            """
            SELECT * FROM keypad_credentials
            WHERE reader_id = ? AND secret_hash = ? AND hash_version = 2
              AND status = 'active'
            """,
            (reader_id, digest),
        ).fetchone()
        if row:
            return dict(row) | {"owner_type": "person"}
        shared = self.connection.execute(
            """
            SELECT * FROM shared_keypad_credentials
            WHERE reader_id = ? AND secret_hash = ? AND hash_version = 2
              AND status = 'active'
            """,
            (reader_id, digest),
        ).fetchone()
        if shared:
            return dict(shared) | {"owner_type": "shared"}
        legacy_digest = self.legacy_credential_hash(
            reader_id, code, keypad_action
        )
        row = self.connection.execute(
            """
            SELECT * FROM keypad_credentials
            WHERE reader_id = ? AND secret_hash = ? AND hash_version = 1
              AND status = 'active'
            """,
            (reader_id, legacy_digest),
        ).fetchone()
        return (dict(row) | {"owner_type": "person"}) if row else None

    def delete_keypad_credential(self, credential_id):
        cursor = self.connection.execute(
            "DELETE FROM keypad_credentials WHERE id = ?", (credential_id,)
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def delete_shared_keypad_credential(self, credential_id):
        cursor = self.connection.execute(
            "DELETE FROM shared_keypad_credentials WHERE id = ?", (credential_id,)
        )
        self.connection.commit()
        return cursor.rowcount > 0

    def add_reader_event(
        self, reader, event_type, credential_type, detail=None, slot=None, confidence=None,
    ):
        door_id = reader.get("door_id") if reader else None
        door = self.connection.execute(
            "SELECT entity_id FROM doors WHERE id = ?", (door_id,)
        ).fetchone()
        self.add_event(
            event_type, slot, confidence, detail, door_id=door_id,
            entity_id=door["entity_id"] if door else None,
            source="access_manager", credential_type=credential_type,
        )

    def add_event(
        self, event_type, slot=None, confidence=None, detail=None, *, door_id=None,
        entity_id=None, source=None, previous_state=None, new_state=None,
        credential_type=None,
    ):
        self.connection.execute(
            """
            INSERT INTO events(
                occurred_at, event_type, slot, confidence, detail, door_id,
                entity_id, source, previous_state, new_state, credential_type
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now_iso(), event_type, slot, confidence, detail, door_id,
                entity_id, source, previous_state, new_state,
                credential_type if credential_type in DOOR_CREDENTIAL_TYPES else None,
            ),
        )
        self.purge_events(commit=False)
        self.connection.commit()

    def events(self, limit=200):
        rows = self.connection.execute(
            "SELECT * FROM events WHERE occurred_at >= ? ORDER BY id DESC LIMIT ?",
            (self.activity_cutoff(), limit),
        ).fetchall()
        return [dict(row) for row in rows]

    def activity_cutoff(self, days=None):
        return (datetime.now(timezone.utc) - timedelta(days=days or self.log_retention_days())).isoformat(
            timespec="seconds"
        )

    def activity_summary(self):
        # IDs change on append or expiry, even when the record count stays at the cap.
        rows = self.connection.execute(
            "SELECT event_type, MIN(id), MAX(id) FROM events WHERE occurred_at >= ? "
            "GROUP BY event_type ORDER BY event_type", (self.activity_cutoff(),)
        ).fetchall()
        return {
            "first": min((row[1] for row in rows), default=0),
            "latest": max((row[2] for row in rows), default=0),
            "types": [row[0] for row in rows],
        }

    def log_retention_days(self):
        try:
            value = int(self.setting("log_retention_days") or 30)
        except (TypeError, ValueError):
            value = 30
        return value if value in LOG_RETENTION_DAYS else 30

    def set_log_retention_days(self, days):
        if type(days) is not int or days not in LOG_RETENTION_DAYS:
            raise ValueError("Unsupported log retention period")
        with self.connection:
            self.connection.execute(
                "INSERT INTO settings(key, value) VALUES ('log_retention_days', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(days),)
            )
            self.purge_events(commit=False)

    def purge_events(self, commit=True):
        self.connection.execute(
            "DELETE FROM events WHERE occurred_at < ?", (self.activity_cutoff(),)
        )
        # One primary-key range, including for registries with gaps in their IDs.
        self.connection.execute(
            "DELETE FROM events WHERE id <= "
            "(SELECT id FROM events ORDER BY id DESC LIMIT 1 OFFSET ?)", (LOG_CAPACITY,)
        )
        if commit:
            self.connection.commit()

    def setting(self, key):
        row = self.connection.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key, value):
        self.connection.execute(
            "INSERT INTO settings(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self.connection.commit()

    def esphome_secret_keys(self):
        try:
            saved = json.loads(self.setting("esphome_secret_keys") or "{}")
        except (TypeError, json.JSONDecodeError):
            saved = {}
        return esphome_secret_keys(saved if isinstance(saved, dict) else {})

    def set_esphome_secret_keys(self, payload):
        keys = esphome_secret_keys(payload)
        self.set_setting("esphome_secret_keys", json.dumps(keys))
        return keys

    def delete_setting(self, key):
        self.connection.execute("DELETE FROM settings WHERE key = ?", (key,))
        self.connection.commit()

    def esphome_cipher(self):
        if self._esphome_cipher is not None:
            return self._esphome_cipher
        key_path = DATA_DIR / "esphome_connection.key"
        try:
            key = key_path.read_bytes().strip()
        except FileNotFoundError:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            generated = Fernet.generate_key()
            try:
                descriptor = os.open(
                    key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
                )
            except FileExistsError:
                key = key_path.read_bytes().strip()
            else:
                try:
                    os.write(descriptor, generated + b"\n")
                finally:
                    os.close(descriptor)
                key = generated
        try:
            os.chmod(key_path, 0o600)
            self._esphome_cipher = Fernet(key)
        except (OSError, TypeError, ValueError) as error:
            raise RuntimeError("Invalid Device Builder encryption key") from error
        return self._esphome_cipher

    def esphome_connection(self, include_token=False):
        try:
            connection = json.loads(self.setting("esphome_connection") or "{}")
        except (TypeError, json.JSONDecodeError):
            connection = {}
        if not isinstance(connection, dict):
            connection = {}
        # Existing 0.14.0 URL/token records remain external automatically.
        mode = str(connection.get("mode") or ("external" if connection.get("base_url") else "local_ingress"))
        if mode not in {"local_ingress", "external", "manual"}:
            mode = "manual"
        connection["mode"] = mode
        # A login username is only input for an external auth/login request.
        # Do not expose or continue retaining it after the token is issued.
        if "username" in connection:
            connection.pop("username", None)
            self.set_setting("esphome_connection", json.dumps(connection))
        ciphertext = self.setting("esphome_token")
        token = ""
        if ciphertext:
            try:
                token = self.esphome_cipher().decrypt(
                    ciphertext.encode("ascii")
                ).decode("utf-8")
            except (InvalidToken, UnicodeDecodeError, ValueError):
                connection["status"] = "error"
                connection["last_error"] = "The encrypted Device Builder token could not be read"
        connection["configured"] = mode in {"local_ingress", "external"}
        connection["token_configured"] = bool(ciphertext)
        if include_token:
            connection["token"] = token
        return connection

    def save_esphome_connection(
        self, base_url, token, server_info, device_count, preferences=None, username=""
    ):
        timestamp = now_iso()
        connection = {
            "mode": "external",
            "base_url": validate_esphome_base_url(base_url),
            "status": "connected",
            "last_test_at": timestamp,
            "last_error": None,
            "server_version": str(server_info.get("server_version", ""))[:80],
            "esphome_version": str(server_info.get("esphome_version", ""))[:80],
            "ha_addon": bool(server_info.get("ha_addon")),
            "ha_ingress": bool(server_info.get("ha_ingress")),
            "requires_auth": bool(server_info.get("requires_auth")),
            "device_count": max(0, int(device_count)),
            "api_compatible": True,
            "version_history_enabled": bool(
                (preferences or {}).get("version_history_enabled", True)
            ),
        }
        token = str(token or "").strip()
        ciphertext = (
            self.esphome_cipher().encrypt(token.encode("utf-8")).decode("ascii")
            if token else None
        )
        with self.connection:
            self.connection.execute(
                """
                INSERT INTO settings(key, value) VALUES ('esphome_connection', ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value
                """,
                (json.dumps(connection),),
            )
            if ciphertext:
                self.connection.execute(
                    """
                    INSERT INTO settings(key, value) VALUES ('esphome_token', ?)
                    ON CONFLICT(key) DO UPDATE SET value = excluded.value
                    """,
                    (ciphertext,),
                )
            else:
                self.connection.execute(
                    "DELETE FROM settings WHERE key = 'esphome_token'"
                )
        return self.esphome_connection()

    def set_esphome_connection_mode(self, mode):
        mode = str(mode or "").strip()
        if mode not in {"local_ingress", "manual"}:
            raise ValueError("Invalid Device Builder connection mode")
        with self.connection:
            self.connection.execute(
                "INSERT INTO settings(key, value) VALUES ('esphome_connection', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (json.dumps({"mode": mode}),),
            )
            self.connection.execute("DELETE FROM settings WHERE key = 'esphome_token'")
        return self.esphome_connection()

    def mark_esphome_connection_error(self, error):
        connection = self.esphome_connection()
        if connection.get("mode") != "external" or not connection.get("base_url"):
            return
        connection.update(
            status="error", last_error=str(error)[:240], last_test_at=now_iso()
        )
        connection.pop("configured", None)
        connection.pop("token_configured", None)
        self.set_setting("esphome_connection", json.dumps(connection))

    def clear_esphome_connection(self):
        return self.set_esphome_connection_mode("manual")

    @staticmethod
    def public_firmware_operation(row):
        operation = dict(row)
        try:
            operation["logs"] = json.loads(operation.pop("logs_json") or "[]")
        except (TypeError, json.JSONDecodeError):
            operation["logs"] = []
        operation["install"] = bool(operation["install"])
        return operation

    def create_firmware_operation(
        self, operation_id, configuration, install, reader_id=None, remote_job_id=None,
        target_version=None, update_kind="create",
    ):
        timestamp = now_iso()
        self.connection.execute(
            """
            INSERT INTO firmware_operations(
                id, reader_id, configuration, install, remote_job_id,
                status, step, logs_json, target_version, update_kind, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'queued', 'queued', '[]', ?, ?, ?, ?)
            """,
            (
                operation_id, reader_id or None, configuration, int(bool(install)),
                remote_job_id, target_version, str(update_kind or "create"), timestamp, timestamp,
            ),
        )
        self.connection.commit()
        return self.firmware_operation(operation_id)

    def update_firmware_operation(self, operation_id, **changes):
        allowed = {
            "remote_job_id", "remote_tail_job_id", "status", "step",
            "progress", "logs", "error", "finished_at", "target_version", "update_kind",
        }
        assignments = []
        values = []
        for key, value in changes.items():
            if key not in allowed:
                continue
            column = "logs_json" if key == "logs" else key
            assignments.append(f"{column} = ?")
            values.append(json.dumps(value[-80:]) if key == "logs" else value)
        if not assignments:
            return self.firmware_operation(operation_id)
        assignments.append("updated_at = ?")
        values.extend((now_iso(), operation_id))
        self.connection.execute(
            f"UPDATE firmware_operations SET {', '.join(assignments)} WHERE id = ?",
            values,
        )
        self.connection.commit()
        return self.firmware_operation(operation_id)

    def firmware_operation(self, operation_id):
        row = self.connection.execute(
            "SELECT * FROM firmware_operations WHERE id = ?", (operation_id,)
        ).fetchone()
        return self.public_firmware_operation(row) if row else None

    def firmware_operations(self, pending_only=False, limit=50):
        placeholders = ",".join("?" for _ in FIRMWARE_TERMINAL_STATUSES)
        where = f"WHERE status NOT IN ({placeholders})" if pending_only else ""
        parameters = (*FIRMWARE_TERMINAL_STATUSES, limit) if pending_only else (limit,)
        rows = self.connection.execute(
            f"SELECT * FROM firmware_operations {where} "
            "ORDER BY created_at DESC LIMIT ?",
            parameters,
        ).fetchall()
        return [self.public_firmware_operation(row) for row in rows]

    def has_active_firmware_operation(self, configuration):
        placeholders = ",".join("?" for _ in FIRMWARE_TERMINAL_STATUSES)
        return self.connection.execute(
            f"SELECT 1 FROM firmware_operations WHERE configuration = ? "
            f"AND status NOT IN ({placeholders}) LIMIT 1",
            (configuration, *FIRMWARE_TERMINAL_STATUSES),
        ).fetchone() is not None


class HomeAssistant:
    def __init__(self, registry):
        self.registry = registry
        self.session = None
        self.states = {}
        self.entities = {}
        self.entity_candidates = {}
        self.connected = False
        self.management_message = ""
        self.names_synced = False
        self.state_change_handler = None
        self.tag_scan_handler = None
        self.people_api_ready = False
        self.people_storage = []
        self.people_storage_refreshed_at = 0.0
        self.people_storage_refreshed_iso = None
        self.people_refresh_attempted_at = 0.0
        self.people_refresh_task = None
        self.tags_api_ready = False
        self.tags_storage = []
        self.tags_storage_refreshed_at = None
        self.tag_refresh_task = None
        self.tag_scan_tasks = set()
        self.recent_door_commands = {}
        self.door_movements = {}
        self.dashboard_jobs = {}

    async def start(self):
        if not TOKEN:
            raise RuntimeError("SUPERVISOR_TOKEN is unavailable")
        self.session = ClientSession(
            headers={"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"},
            timeout=ClientTimeout(total=15),
        )
        try:
            await self.refresh_states()
            await self.replay_current_events()
            await self.sync_all_names()
            await self.sync_all_reader_doors()
            await self.refresh_people_storage_safely()
            try:
                await self.refresh_tags_storage()
                self.tags_api_ready = True
                LOGGER.info("Home Assistant Tag registry is available")
            except Exception as error:
                self.tags_api_ready = False
                LOGGER.warning("Home Assistant Tag registry is unavailable: %s", error)
        except Exception as error:
            self.connected = False
            LOGGER.warning("Home Assistant is not available yet: %s", error)

    async def close(self):
        dashboard_tasks = [job["task"] for job in self.dashboard_jobs.values() if not job["done"]]
        for task in dashboard_tasks:
            task.cancel()
        if dashboard_tasks:
            await asyncio.gather(*dashboard_tasks, return_exceptions=True)
        self.dashboard_jobs.clear()
        if self.people_refresh_task:
            self.people_refresh_task.cancel()
            await asyncio.gather(
                self.people_refresh_task, return_exceptions=True
            )
            self.people_refresh_task = None
        if self.tag_refresh_task:
            self.tag_refresh_task.cancel()
            await asyncio.gather(self.tag_refresh_task, return_exceptions=True)
            self.tag_refresh_task = None
        for task in self.tag_scan_tasks:
            task.cancel()
        if self.tag_scan_tasks:
            await asyncio.gather(*self.tag_scan_tasks, return_exceptions=True)
        self.tag_scan_tasks.clear()
        if self.session:
            await self.session.close()

    async def request(self, method, path, payload=None, allow_not_found=False):
        async with self.session.request(method, f"{HA_API}{path}", json=payload) as response:
            body = await response.text()
            if allow_not_found and response.status == 404:
                return None
            if response.status >= 400:
                raise RuntimeError(f"Home Assistant returned {response.status}: {body[:300]}")
            if not body:
                return None
            try:
                return json.loads(body)
            except json.JSONDecodeError:
                return body

    async def refresh_states(self):
        items = await self.request("GET", "/states")
        self.states = {item["entity_id"]: item for item in items}
        self.resolve_entities()
        self.connected = True

    async def replay_current_events(self):
        for reader in self.registry.readers():
            if reader["reader_type"] != "fingerprint" or not reader["enabled"]:
                continue
            access_id = self.reader_entity(reader["id"], "access_event", required=False)
            management_id = self.reader_entity(reader["id"], "management_event", required=False)
            if access_id and access_id in self.states:
                # Prime the deduplication value without executing a stale access
                # event after an add-on restart.
                current_access = self.states[access_id].get("state", "")
                if current_access:
                    self.registry.set_setting(
                        f"last_access_event:{reader['id']}", current_access
                    )
            if management_id and management_id in self.states:
                await self.process_management_event(
                    self.states[management_id].get("state", ""), reader["id"]
                )

    def resolve_entities(self):
        resolved = {}
        all_candidates = {}
        for key, labels in LABELS.items():
            domain = DOMAINS[key]
            candidates = []
            for entity_id, state in self.states.items():
                if not entity_id.startswith(f"{domain}."):
                    continue
                friendly = normalized(state.get("attributes", {}).get("friendly_name"))
                object_id = normalized(entity_id.split(".", 1)[1].replace("_", " "))
                for label in labels:
                    wanted = normalized(label)
                    if friendly.endswith(wanted) or object_id.endswith(wanted):
                        candidates.append(entity_id)
                        break
            if candidates:
                candidates.sort(key=lambda value: ("display1" not in value, len(value)))
                resolved[key] = candidates[0]
            all_candidates[key] = candidates
        self.entities = resolved
        self.entity_candidates = all_candidates

    def optional_reader_entity(self, config, key):
        """Resolve an optional managed entity without crossing reader devices."""
        config = config if isinstance(config, Mapping) else {}
        configured = str(config.get(f"{key}_entity") or "").strip()
        if configured:
            return configured
        candidates = list(self.entity_candidates.get(key) or ())
        if not candidates:
            return None
        profile = config.get("firmware_profile")
        device_name = str(
            config.get("device_name")
            or (profile.get("device_name") if isinstance(profile, Mapping) else "")
            or ""
        ).strip()
        if not device_name:
            return None
        marker = normalized(device_name.replace("-", " ").replace("_", " "))
        expected = {f"{marker} {normalized(label)}" for label in LABELS.get(key, ())}
        matching = []
        for entity_id in candidates:
            state = self.states.get(entity_id, {})
            friendly = normalized(state.get("attributes", {}).get("friendly_name"))
            object_id = normalized(entity_id.split(".", 1)[1].replace("_", " "))
            if object_id in expected or friendly in expected:
                matching.append(entity_id)
        # A single global candidate is not evidence that it belongs to this reader.
        return matching[0] if len(matching) == 1 else None

    async def call_service(self, domain, service, payload):
        return await self.request("POST", f"/services/{domain}/{service}", payload)

    async def automation_config(self, config_id):
        return await self.request(
            "GET", f"/config/automation/config/{config_id}",
            allow_not_found=True,
        )

    async def save_automation_config(self, config_id, config):
        return await self.request(
            "POST", f"/config/automation/config/{config_id}", config
        )

    async def delete_automation_config(self, config_id):
        return await self.request(
            "DELETE", f"/config/automation/config/{config_id}"
        )

    def automation_entity_id(self, config_id):
        for entity_id, state in self.states.items():
            if not entity_id.startswith("automation."):
                continue
            if str(state.get("attributes", {}).get("id", "")) == str(config_id):
                return entity_id
        return None

    def door_actions(self, entity_id):
        domain = str(entity_id).split(".", 1)[0]
        actions = list(DOOR_ACTIONS.get(domain, ()))
        if domain != "lock" or "open" not in actions:
            return actions
        state = self.states.get(entity_id, {})
        attributes = state.get("attributes", {})
        try:
            supported_features = int(attributes.get("supported_features", 0))
        except (TypeError, ValueError):
            supported_features = 0
        if not supported_features & LOCK_OPEN_FEATURE:
            actions.remove("open")
        return actions

    async def execute_door_action(self, door, action, *, credential_type=None):
        entity_id = door.get("entity_id") if door else None
        if not entity_id or entity_id not in self.states:
            raise RuntimeError("The configured door entity is unavailable")
        allowed = self.door_actions(entity_id)
        if action not in allowed:
            raise RuntimeError(
                f"Action {action or '(empty)'} is not supported by {entity_id}"
            )
        domain = entity_id.split(".", 1)[0]
        expected_states = {
            "open": {"open", "unlocked"},
            "unlock": {"open", "unlocked"},
            "lock": {"locked"},
        }.get(action, set())
        command = None
        if expected_states:
            # Register before awaiting HA: an MQTT state can precede the HTTP
            # response. Never keep a credential identifier or name here.
            command = {
                "expected_states": expected_states,
                "created_at": asyncio.get_running_loop().time(),
                "door_id": door.get("id"),
                "credential_type": credential_type,
            }
            self.recent_door_commands[entity_id] = command
        try:
            await self.call_service(domain, action, {"entity_id": entity_id})
        except (Exception, asyncio.CancelledError):
            # A late failure must not discard a newer request for this lock.
            if self.recent_door_commands.get(entity_id) is command:
                self.recent_door_commands.pop(entity_id, None)
            raise

    def lock_activity(self, entity_id, old_state, new_state):
        """Return one observed motor transition and its matching command, if any."""
        now = asyncio.get_running_loop().time()
        pending = self.recent_door_commands
        movements = self.door_movements
        command = pending.get(entity_id)
        if command and now - command["created_at"] > DOOR_COMMAND_CORRELATION_SECONDS:
            pending.pop(entity_id)
            command = None

        # A restore or reconnection is not evidence that the lock moved.
        missing = {"", "unknown", "unavailable"}
        if old_state in missing or new_state in missing:
            pending.pop(entity_id, None)
            movements.pop(entity_id, None)
            return None
        if old_state == new_state:
            return None

        moving = {"opening", "unlocking", "locking"}
        movement = movements.pop(entity_id, None)
        if old_state not in moving or not movement or now - movement[1] > DOOR_MOVEMENT_SECONDS:
            movement = (old_state, now)
        if new_state in moving:
            movements[entity_id] = movement
            return None

        # Nuki may unlatch an already unlocked door. Record the explicit
        # "open" immediately, then ignore its open -> [unlocking] -> unlocked
        # return. Do not consume a new command while the latch is settling.
        origin = movement[0]
        if origin == "open" and new_state == "unlocked":
            if old_state == "locking" and command and command["created_at"] <= movement[1]:
                pending.pop(entity_id)  # Aborted lock, not a latch settling.
            return None

        event_type = {
            "locked": "door_lock_closed",
            "unlocked": "door_lock_opened",
            "open": "door_lock_opened",
            "jammed": "door_lock_jammed",
        }.get(new_state)
        if not event_type:
            pending.pop(entity_id, None)
            return None
        pending.pop(entity_id, None)
        if command and new_state != "jammed" and new_state not in command["expected_states"]:
            command = None
        # Ignore a motor reversing back to its starting position, including
        # open -> unlocking -> open chatter. A new latch cycle is distinct.
        fresh_latch = new_state == "open" and (old_state == "opening" or command)
        if origin == new_state and not fresh_latch:
            return None
        return event_type, command

    async def emit_door_action_event(
        self, door, action, source, event_id, reader=None, local_only=False,
    ):
        reader_id = reader.get("id") if reader else None
        payload = {
            "event_id": str(event_id),
            "door_id": door.get("id") if door else None,
            "door_entity_id": door.get("entity_id") if door else None,
            "reader_id": reader_id,
            "reader_type": reader.get("reader_type") if reader else None,
            "source": source,
            "action": str(action or "").strip().lower(),
            "action_executed": False,
            "action_error": None,
        }
        try:
            if not door:
                raise RuntimeError("The reader has no door assigned")
            if local_only and payload["action"] not in LOCAL_UNAUTHENTICATED_ACTIONS:
                raise RuntimeError("Unauthenticated local controls may only lock a door")
            await self.execute_door_action(door, payload["action"])
            payload["action_executed"] = True
            event_type = (
                "local_lock_succeeded" if source == "display" else "door_test_succeeded"
            )
            detail = f"{door['name']} · {payload['action']}"
            if reader:
                detail += f" · {reader['name']}"
            self.registry.add_event(
                event_type, detail=detail, door_id=payload["door_id"],
                entity_id=payload["door_entity_id"], source="access_manager",
            )
        except Exception as error:
            payload["action_error"] = str(error)[:240]
            event_type = (
                "local_lock_failed" if source == "display" else "door_test_failed"
            )
            door_name = door.get("name") if door else "Unassigned door"
            detail = f"{door_name} · {payload['action']} · {error}"
            if reader:
                detail += f" · {reader['name']}"
            self.registry.add_event(
                event_type, detail=detail, door_id=payload["door_id"],
                entity_id=payload["door_entity_id"], source="access_manager",
            )
            LOGGER.error(
                "Door action failed: source=%s door=%s reader=%s action=%s error=%s",
                source, payload["door_id"], reader_id, payload["action"], error,
            )
        await self.fire_event("access_manager_door_action", payload)
        if payload["action_executed"] and payload["action"] in DISPLAY_OPENING_ACTIONS:
            await self.emit_display_event(
                payload["door_id"], "door_opened", payload["event_id"],
                reader["name"] if reader else door["name"],
            )
        return payload

    async def fire_event(self, event_type, payload):
        return await self.request("POST", f"/events/{event_type}", payload)

    async def websocket_command(self, command):
        async with asyncio.timeout(20):
            return await self._websocket_command_once(command)

    async def _websocket_command_once(self, command):
        async with self.session.ws_connect(HA_WS, heartbeat=30) as socket:
            message = await socket.receive_json()
            if message.get("type") != "auth_required":
                raise RuntimeError("Unexpected WebSocket response")
            await socket.send_json({"type": "auth", "access_token": TOKEN})
            message = await socket.receive_json()
            if message.get("type") != "auth_ok":
                raise RuntimeError("Home Assistant rejected WebSocket authentication")
            await socket.send_json({"id": 1, **command})
            while True:
                message = await socket.receive_json()
                if message.get("id") != 1:
                    continue
                if not message.get("success"):
                    error = message.get("error", {}).get("message", "Error WebSocket")
                    raise RuntimeError(error)
                return message.get("result")

    async def ingress_user_is_admin(self, user_id):
        """Resolve current HA privileges; do not retain grants after revocation."""
        users = await asyncio.wait_for(
            self.websocket_command({"type": "config/auth/list"}), timeout=10
        )
        if not isinstance(users, list):
            raise RuntimeError("Invalid Home Assistant authorization response")
        matches = [
            user for user in users
            if isinstance(user, dict) and user.get("id") == user_id
        ]
        if len(matches) != 1:
            return False
        user = matches[0]
        groups = user.get("group_ids")
        return (
            user.get("is_active") is True
            and user.get("system_generated") is False
            and (
                user.get("is_owner") is True
                or (isinstance(groups, list) and "system-admin" in groups)
            )
        )

    async def supervisor_api(self, method, endpoint, data=None):
        """Never send frontend-only Supervisor commands through the app proxy."""
        raise DeviceBuilderError("Supervisor requests require the browser administrator session", "session_required")

    def ha_people(self):
        people = []
        for entity_id, state in self.states.items():
            if not entity_id.startswith("person."):
                continue
            people.append(
                {
                    "entity_id": entity_id,
                    "ha_person_id": state.get("attributes", {}).get("id"),
                    "name": state.get("attributes", {}).get("friendly_name")
                    or entity_id.split(".", 1)[1],
                    "state": state.get("state"),
                    "picture": state.get("attributes", {}).get("entity_picture"),
                }
            )
        return sorted(people, key=lambda item: normalized(item["name"]))

    def ha_tags(self):
        tags = {}
        for item in self.tags_storage:
            tag_id = str(item.get("id", item.get("tag_id", ""))).strip()
            if not tag_id:
                continue
            tags[tag_id] = {
                "tag_id": tag_id,
                "name": str(item.get("name") or tag_id),
                "entity_id": None,
            }
        for entity_id, state in self.states.items():
            if not entity_id.startswith("tag."):
                continue
            attributes = state.get("attributes", {})
            tag_id = str(attributes.get("tag_id", "")).strip()
            if not tag_id:
                continue
            tags.setdefault(tag_id, {
                "tag_id": tag_id,
                "name": attributes.get("friendly_name") or entity_id.split(".", 1)[1],
                "entity_id": entity_id,
            })
        return sorted(tags.values(), key=lambda item: normalized(item["name"]))

    async def refresh_tags_storage(self):
        result = await self.websocket_command({"type": "tag/list"})
        if not isinstance(result, list):
            raise RuntimeError("Home Assistant returned an invalid Tag registry response")
        self.tags_storage = [item for item in result if isinstance(item, dict)]
        self.tags_storage_refreshed_at = asyncio.get_running_loop().time()
        self.tags_api_ready = True
        return self.tags_storage

    async def refresh_tags_storage_safely(self):
        try:
            await self.refresh_tags_storage()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.tags_api_ready = False
            LOGGER.warning("Could not refresh Home Assistant Tags: %s", error)
        finally:
            self.tag_refresh_task = None

    def schedule_tags_refresh(self):
        now = asyncio.get_running_loop().time()
        if (
            self.tag_refresh_task
            or (
                self.tags_storage_refreshed_at is not None
                and now - self.tags_storage_refreshed_at < 60
            )
        ):
            return
        # Set the timestamp before starting so a failing API cannot be retried
        # on every panel poll.
        self.tags_storage_refreshed_at = now
        self.tag_refresh_task = asyncio.create_task(
            self.refresh_tags_storage_safely()
        )

    async def refresh_people_storage(self):
        result = await self.websocket_command({"type": "person/list"})
        if isinstance(result, dict):
            items = []
            for key in ("storage", "config"):
                group = result.get(key, [])
                if not isinstance(group, list):
                    raise RuntimeError(
                        "Home Assistant returned an invalid People response"
                    )
                items.extend(group)
        elif isinstance(result, list):
            items = result
        else:
            items = None
        if not isinstance(items, list):
            raise RuntimeError(
                "Home Assistant returned an invalid People response"
            )
        self.people_storage = [
            item for item in items if isinstance(item, dict)
        ]
        self.people_storage_refreshed_at = (
            asyncio.get_running_loop().time()
        )
        self.people_storage_refreshed_iso = now_iso()
        self.people_api_ready = True
        return self.people_storage

    def person_entity_id(self, person_id):
        """Resolve the HA Person's stable ID without constructing an entity ID."""
        matches = [
            entity_id for entity_id, state in self.states.items()
            if entity_id.startswith("person.")
            and str(state.get("attributes", {}).get("id") or "") == str(person_id)
        ]
        return matches[0] if person_id and len(matches) == 1 else None

    def person_storage_id(self, entity_id):
        matches = [
            item["ha_person_id"] for item in self.storage_people()
            if item["entity_id"] == entity_id
        ]
        if len(matches) != 1:
            raise RuntimeError("The Home Assistant Person identity cannot be verified")
        return matches[0]

    def storage_people(self):
        result = []
        id_counts = {}
        for item in self.people_storage:
            person_id = str(item.get("id") or "").strip()
            id_counts[person_id] = id_counts.get(person_id, 0) + 1
        for item in self.people_storage:
            person_id = str(item.get("id") or "").strip()
            entity_id = self.person_entity_id(person_id)
            if not entity_id or id_counts[person_id] != 1:
                continue
            state = self.states.get(entity_id, {})
            result.append({
                "entity_id": entity_id,
                "ha_person_id": person_id,
                "name": str(
                    item.get("name")
                    or state.get("attributes", {}).get("friendly_name")
                    or person_id
                ),
                "state": state.get("state"),
                "picture": (
                    item.get("picture")
                    or state.get("attributes", {}).get("entity_picture")
                ),
            })
        return sorted(
            result, key=lambda item: normalized(item["name"])
        )

    async def refresh_people_storage_safely(self):
        self.people_refresh_attempted_at = (
            asyncio.get_running_loop().time()
        )
        try:
            await self.refresh_people_storage()
            self.people_api_ready = True
            self.registry.reconcile_ha_people(
                self.storage_people(), True
            )
            LOGGER.info(
                "Home Assistant People integration is available"
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.people_api_ready = False
            self.registry.reconcile_ha_people([], False)
            LOGGER.warning(
                "Home Assistant People API is unavailable: %s", error
            )
            return False
        finally:
            self.people_refresh_task = None

    async def ensure_people_storage_fresh(self, max_age=60):
        now = asyncio.get_running_loop().time()
        if (
            self.people_api_ready
            and self.people_storage_refreshed_at
            and now - self.people_storage_refreshed_at < max_age
        ):
            self.registry.reconcile_ha_people(self.storage_people(), True)
            return True
        if self.people_refresh_task:
            return await asyncio.shield(self.people_refresh_task)
        if (
            self.people_refresh_attempted_at
            and now - self.people_refresh_attempted_at < 10
        ):
            self.registry.reconcile_ha_people([], False)
            return False
        self.people_refresh_task = asyncio.create_task(
            self.refresh_people_storage_safely()
        )
        return await asyncio.shield(self.people_refresh_task)

    async def access_person_for_user_id(self, user_id):
        user_id = str(user_id or "").strip()
        if not user_id:
            return None
        if not await self.ensure_people_storage_fresh():
            return None
        matches = [
            candidate for candidate in self.people_storage
            if candidate.get("user_id") == user_id
        ]
        if len(matches) != 1 or not matches[0].get("id"):
            return None
        stable_id = str(matches[0]["id"])
        entity_id = self.person_entity_id(stable_id)
        if not entity_id:
            return None
        person = next(
            (
                person for person in self.registry.people()
                if person.get("ha_person_id") == stable_id
                and person.get("ha_person_entity_id") == entity_id
            ),
            None,
        )
        return (
            person
            if (
                person
                and person.get("status") == "active"
                and person.get("ha_link_status") == "linked"
            )
            else None
        )

    async def dispatch_tag_scan(self, event):
        if not self.tag_scan_handler:
            return
        try:
            await self.tag_scan_handler(event)
        except asyncio.CancelledError:
            raise
        except Exception:
            LOGGER.exception("Unexpected error while processing a mobile NFC scan")

    def schedule_tag_scan(self, event):
        task = asyncio.create_task(self.dispatch_tag_scan(event))
        self.tag_scan_tasks.add(task)
        task.add_done_callback(self.tag_scan_tasks.discard)

    def door_entities(self):
        result = []
        for entity_id, state in self.states.items():
            domain = entity_id.split(".", 1)[0]
            actions = self.door_actions(entity_id)
            if not actions:
                continue
            result.append(
                {
                    "entity_id": entity_id,
                    "name": state.get("attributes", {}).get("friendly_name") or entity_id,
                    "domain": domain,
                    "state": state.get("state"),
                    "actions": list(actions),
                }
            )
        return sorted(result, key=lambda item: normalized(item["name"]))

    def is_door_sensor(self, entity_id):
        state = self.states.get(entity_id)
        return bool(
            state
            and str(entity_id).startswith("binary_sensor.")
            and str(state.get("attributes", {}).get("device_class", "")).lower()
            == "door"
        )

    def door_sensor_entities(self):
        result = []
        for entity_id, state in self.states.items():
            if not self.is_door_sensor(entity_id):
                continue
            result.append(
                {
                    "entity_id": entity_id,
                    "name": state.get("attributes", {}).get("friendly_name") or entity_id,
                    "state": state.get("state"),
                }
            )
        return sorted(result, key=lambda item: normalized(item["name"]))

    def notification_entities(self):
        result = []
        for entity_id, state in self.states.items():
            if not str(entity_id).startswith("notify."):
                continue
            result.append(
                {
                    "entity_id": entity_id,
                    "name": state.get("attributes", {}).get("friendly_name") or entity_id,
                    "state": state.get("state"),
                }
            )
        return sorted(result, key=lambda item: normalized(item["name"]))

    def is_notification_entity(self, entity_id):
        return not entity_id or (
            str(entity_id).startswith("notify.") and entity_id in self.states
        )

    def manageable_entities(self):
        allowed = {"number", "button", "text", "sensor", "binary_sensor"}
        result = []
        for entity_id, state in self.states.items():
            domain = entity_id.split(".", 1)[0]
            if domain not in allowed:
                continue
            result.append(
                {
                    "entity_id": entity_id,
                    "name": state.get("attributes", {}).get("friendly_name") or entity_id,
                    "domain": domain,
                    "state": state.get("state"),
                }
            )
        return sorted(result, key=lambda item: normalized(item["name"]))

    async def create_ha_person(self, name):
        result = await self.websocket_command(
            {
                "type": "person/create",
                "name": name,
                "device_trackers": [],
            }
        )
        person_id = result.get("id") if isinstance(result, dict) else None
        if not person_id:
            raise RuntimeError("Home Assistant did not return the Person ID")
        await self.refresh_states()
        if not await self.refresh_people_storage_safely():
            raise RuntimeError("Person created, but its Home Assistant identity cannot be verified")
        entity_id = self.person_entity_id(person_id)
        if not entity_id:
            raise RuntimeError("Person created, but its Home Assistant entity is not available yet")
        return entity_id

    async def update_ha_person(self, entity_id, name):
        person_id = self.person_storage_id(entity_id)
        result = await self.websocket_command({"type": "person/list"})
        items = result.get("storage", []) if isinstance(result, dict) else []
        item = next((candidate for candidate in items if candidate.get("id") == person_id), None)
        if not item:
            raise RuntimeError("The Home Assistant Person cannot be edited")
        command = {
            "type": "person/update",
            "person_id": person_id,
            "name": name,
            "user_id": item.get("user_id"),
            "device_trackers": item.get("device_trackers", []),
            "picture": item.get("picture"),
        }
        await self.websocket_command(command)
        await self.refresh_states()
        await self.refresh_people_storage_safely()

    async def emit_credential_event(
        self, reader_id, person, credential_type, credential_id, action,
        source_event, authorized=True, credential_label=None,
    ):
        reader = self.registry.reader(reader_id)
        if person and not self.registry.person_access_allowed(person):
            authorized = False
        if not reader or not reader.get("enabled") or not reader.get("door_id"):
            LOGGER.warning("Reader %s has no active door assigned", reader_id)
            return
        payload = {
            "event_id": f"{reader_id}:{source_event}",
            "door_id": reader["door_id"],
            "reader_id": reader_id,
            "reader_type": reader["reader_type"],
            "person_id": person["id"] if person else None,
            "person_name": person["name"] if person else None,
            "ha_person_entity_id": person.get("ha_person_entity_id") if person else None,
            "credential_type": credential_type,
            "credential_id": str(credential_id),
            "credential_label": str(credential_label) if credential_label else None,
            "action": action,
            "authorized": bool(authorized),
        }
        door = next(
            (item for item in self.registry.doors() if item["id"] == reader["door_id"]),
            None,
        )
        requested_action = str(action or "default").strip().lower()
        default_action = door.get("default_action") if door else None
        resolved_action = (
            default_action if requested_action in {"", "default"} else requested_action
        )
        payload["requested_action"] = requested_action or "default"
        payload["action"] = resolved_action
        payload["door_entity_id"] = door.get("entity_id") if door else None
        payload["door_default_action"] = default_action
        payload["door_open_action"] = default_action
        payload["action_executed"] = False
        payload["action_error"] = None
        if authorized and door:
            try:
                await self.execute_door_action(
                    door, resolved_action, credential_type=credential_type
                )
                payload["action_executed"] = True
                self.registry.add_event(
                    "door_action_executed",
                    door_id=door["id"], entity_id=door["entity_id"],
                    source="access_manager", credential_type=credential_type,
                    detail=f"{door['name']} · {resolved_action}",
                )
            except Exception as error:
                payload["action_error"] = str(error)[:240]
                self.registry.add_event(
                    "door_action_failed",
                    door_id=door["id"], entity_id=door["entity_id"],
                    source="access_manager", credential_type=credential_type,
                    detail=f"{door['name']} · {resolved_action} · {error}",
                )
                LOGGER.error(
                    "Door action failed: door=%s entity=%s action=%s error=%s",
                    door["id"], door.get("entity_id"), resolved_action, error,
                )
        await self.fire_event("access_manager_credential", payload)
        if payload["action_executed"] and resolved_action in DISPLAY_OPENING_ACTIONS:
            await self.emit_display_event(
                payload["door_id"], "door_opened", payload["event_id"],
                payload["person_name"] or payload["credential_label"] or reader["name"],
            )
        elif not payload["authorized"] and credential_type == "keypad":
            await self.emit_display_event(
                payload["door_id"], "keypad_denied", payload["event_id"],
                reader["name"],
            )
        LOGGER.info(
            "Access event emitted: door=%s reader=%s owner=%s action=%s executed=%s",
            payload["door_id"], reader_id,
            payload["person_name"] or payload["credential_label"],
            resolved_action, payload["action_executed"],
        )
        return payload

    def reader_entity(self, reader_id, key, required=True):
        reader = self.registry.reader(reader_id)
        if not reader or reader["reader_type"] != "fingerprint":
            if required:
                raise RuntimeError("Fingerprint reader not found")
            return None
        config = dict(reader.get("config", {}))
        if config.get("legacy_autodiscovery"):
            profile = config.get("firmware_profile") or {}
            profile = profile if isinstance(profile, Mapping) else {}
            if not config.get("device_name") and not profile.get("device_name"):
                config["device_name"] = reader_id
            entity_id = self.optional_reader_entity(config, key)
        elif key in {"firmware_version", "display_language"}:
            entity_id = self.optional_reader_entity(config, key)
        else:
            config_key = {
                "slot": "slot_entity",
                "enroll": "enroll_entity",
                "cancel": "cancel_entity",
                "delete": "delete_entity",
                "name_registry": "name_registry_entity",
                "access_event": "access_event_entity",
                "management_event": "management_event_entity",
                "assigned_door": "assigned_door_entity",
                "display_event": "display_event_entity",
                "fingerprint_count": "fingerprint_count_entity",
                "reader_capacity": "reader_capacity_entity",
                "reader_status": "reader_status_entity",
                "device_status": "device_status_entity",
            }.get(key, f"{key}_entity")
            entity_id = reader.get("config", {}).get(config_key)
        if required and not entity_id:
            raise RuntimeError(f"Missing {key} entity for reader {reader_id}")
        return entity_id

    def reader_ready(self, reader_id):
        return all(
            self.reader_entity(reader_id, key, required=False) in self.states
            for key in ("slot", "enroll", "cancel", "delete", "name_registry")
        )

    async def set_slot(self, slot, reader_id="display1"):
        entity_id = self.reader_entity(reader_id, "slot")
        domain = entity_id.split(".", 1)[0]
        await self.call_service(domain, "set_value", {"entity_id": entity_id, "value": slot})

    async def press(self, key, reader_id="display1"):
        entity_id = self.reader_entity(reader_id, key)
        domain = entity_id.split(".", 1)[0]
        await self.call_service(domain, "press", {"entity_id": entity_id})

    @staticmethod
    def clean_name(name):
        value = (
            str(name)
            .replace("|", " ")
            .replace("\r", " ")
            .replace("\n", " ")
            .replace("\t", " ")
            .strip()[:24]
        )
        encoded = value.encode("utf-8")[:48]
        while encoded:
            try:
                return encoded.decode("utf-8")
            except UnicodeDecodeError:
                encoded = encoded[:-1]
        return ""

    async def sync_name(self, slot, name, finger="", reader_id="display1"):
        entity_id = self.reader_entity(reader_id, "name_registry")
        clean_name = self.clean_name(name)
        if not clean_name:
            raise RuntimeError("Name cannot be empty")
        await self.call_service(
            entity_id.split(".", 1)[0],
            "set_value",
            {
                "entity_id": entity_id,
                "value": f"set|{int(slot)}|{clean_name}|{finger}",
            },
        )

    @staticmethod
    def clean_display_field(value, max_bytes=48):
        text = (
            str(value or "")
            .replace("|", " ")
            .replace("\n", " ")
            .replace("\r", " ")
            .replace("\t", " ")
            .strip()
        )
        encoded = text.encode("utf-8")[:max_bytes]
        while encoded:
            try:
                return encoded.decode("utf-8")
            except UnicodeDecodeError:
                encoded = encoded[:-1]
        return ""

    async def sync_reader_door(self, reader_id):
        reader = self.registry.reader(reader_id)
        if not reader or reader["reader_type"] != "fingerprint":
            return False
        entity_id = self.reader_entity(reader_id, "assigned_door", required=False)
        if not entity_id or entity_id not in self.states:
            return False
        door_id = self.clean_display_field(reader.get("door_id"), max_bytes=64)
        if str(self.states[entity_id].get("state", "")) == door_id:
            return True
        try:
            await self.call_service(
                entity_id.split(".", 1)[0], "set_value",
                {"entity_id": entity_id, "value": door_id},
            )
            self.states[entity_id]["state"] = door_id
            return True
        except Exception as error:
            LOGGER.warning(
                "Could not synchronize door %s to display reader %s: %s",
                door_id or "(none)", reader_id, error,
            )
            return False

    async def sync_all_reader_doors(self):
        for reader in self.registry.readers():
            if reader["reader_type"] == "fingerprint":
                await self.sync_reader_door(reader["id"])

    async def emit_display_event(self, door_id, kind, event_id, detail=""):
        if kind not in DISPLAY_EVENT_KINDS or not door_id:
            return 0
        clean_event_id = self.clean_display_field(event_id, max_bytes=48)
        clean_door_id = self.clean_display_field(door_id, max_bytes=64)
        clean_detail = self.clean_display_field(detail, max_bytes=48)
        if not clean_event_id or not clean_door_id:
            return 0
        value = f"v1|{clean_event_id}|{clean_door_id}|{kind}|{clean_detail}"
        delivered = 0
        for reader in self.registry.readers():
            if (
                reader["reader_type"] != "fingerprint"
                or not reader["enabled"]
                or reader.get("door_id") != door_id
            ):
                continue
            display_entity = self.reader_entity(
                reader["id"], "display_event", required=False
            )
            if not display_entity or display_entity not in self.states:
                continue
            if not await self.sync_reader_door(reader["id"]):
                continue
            try:
                await self.call_service(
                    display_entity.split(".", 1)[0], "set_value",
                    {"entity_id": display_entity, "value": value},
                )
                delivered += 1
            except Exception as error:
                LOGGER.warning(
                    "Could not send display event %s to reader %s: %s",
                    kind, reader["id"], error,
                )
        return delivered

    async def sync_all_names(self):
        if self.names_synced:
            return
        for user in self.registry.users():
            entity_id = self.reader_entity(user["reader_id"], "name_registry", required=False)
            if (
                entity_id in self.states
                and user["status"] == "active"
                and 1 <= user["slot"] <= 50
            ):
                await self.sync_name(
                    user["slot"], user["name"], user["finger"], user["reader_id"]
                )
        self.names_synced = True
        LOGGER.info("Active names synchronized to ESP local memory")

    def device_online(self, reader_id="display1"):
        entity_id = self.reader_entity(reader_id, "device_status", required=False)
        state = self.states.get(entity_id, {}) if entity_id else {}
        if entity_id:
            return self.connected and state.get("state") == "on"
        access_id = self.reader_entity(reader_id, "access_event", required=False)
        return self.connected and access_id in self.states and self.states[access_id].get("state") != "unavailable"

    def fingerprint_count(self, reader_id="display1"):
        entity_id = self.reader_entity(reader_id, "fingerprint_count", required=False)
        state = self.states.get(entity_id, {}) if entity_id else {}
        try:
            return int(round(float(state.get("state"))))
        except (TypeError, ValueError):
            return None

    async def websocket_loop(self):
        while True:
            try:
                # The state stream has a gap. Do not assign a later manual
                # change to a command from a previous connection.
                self.recent_door_commands.clear()
                self.door_movements.clear()
                await self.refresh_states()
                await self.replay_current_events()
                await self.sync_all_names()
                await self.sync_all_reader_doors()
                async with self.session.ws_connect(HA_WS, heartbeat=30) as socket:
                    message = await socket.receive_json()
                    if message.get("type") != "auth_required":
                        raise RuntimeError("Unexpected WebSocket response")
                    await socket.send_json({"type": "auth", "access_token": TOKEN})
                    message = await socket.receive_json()
                    if message.get("type") != "auth_ok":
                        raise RuntimeError("Home Assistant rejected WebSocket authentication")
                    await socket.send_json({"id": 1, "type": "subscribe_events", "event_type": "state_changed"})
                    await socket.send_json({"id": 2, "type": "subscribe_events", "event_type": "tag_scanned"})
                    self.connected = True
                    LOGGER.info("Connected to Home Assistant WebSocket")
                    async for message in socket:
                        if message.type != WSMsgType.TEXT:
                            continue
                        payload = json.loads(message.data)
                        if payload.get("type") != "event":
                            continue
                        event = payload.get("event", {})
                        if payload.get("id") == 2 or event.get("event_type") == "tag_scanned":
                            if self.tag_scan_handler:
                                self.schedule_tag_scan(event)
                            continue
                        data = event.get("data", {})
                        entity_id = data.get("entity_id")
                        old_state = data.get("old_state")
                        state = data.get("new_state")
                        if not entity_id:
                            continue
                        self.update_cached_state(entity_id, state)
                        if state is None:
                            continue
                        if entity_id not in self.entities.values():
                            self.resolve_entities()
                        for reader in self.registry.readers():
                            if reader["reader_type"] != "fingerprint" or not reader["enabled"]:
                                continue
                            if entity_id == self.reader_entity(
                                reader["id"], "access_event", required=False
                            ):
                                await self.process_access_event(
                                    state.get("state", ""), reader["id"]
                                )
                            elif entity_id == self.reader_entity(
                                reader["id"], "management_event", required=False
                            ):
                                await self.process_management_event(
                                    state.get("state", ""), reader["id"]
                                )
                        if self.state_change_handler:
                            asyncio.create_task(
                                self.state_change_handler(entity_id, state, old_state)
                            )
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.connected = False
                LOGGER.warning("Home Assistant connection interrupted: %s", error)
                await asyncio.sleep(5)

    def update_cached_state(self, entity_id, state):
        if state is None:
            self.recent_door_commands.pop(entity_id, None)
            self.door_movements.pop(entity_id, None)
            self.states.pop(entity_id, None)
            self.resolve_entities()
        else:
            self.states[entity_id] = state
        if entity_id.startswith("person.") and self.people_api_ready:
            self.registry.reconcile_ha_people(self.storage_people(), True)

    @staticmethod
    def parse_event(raw):
        parts = str(raw).split("|")
        if len(parts) < 2:
            return None
        result = {"kind": parts[0], "sequence": parts[1], "raw": raw}
        try:
            result["slot"] = int(parts[2]) if len(parts) > 2 else None
        except ValueError:
            result["slot"] = None
        try:
            result["value"] = int(parts[3]) if len(parts) > 3 else None
        except ValueError:
            result["value"] = None
        if result["kind"] == "local_action":
            requested_action = parts[2].strip().lower() if len(parts) > 2 else "invalid"
        else:
            requested_action = parts[4].strip().lower() if len(parts) > 4 else "default"
        result["action"] = (
            requested_action if requested_action in READER_REQUESTED_ACTIONS else "invalid"
        )
        return result

    async def process_access_event(self, raw, reader_id="display1"):
        setting_key = f"last_access_event:{reader_id}"
        if not raw or self.registry.setting(setting_key) == raw:
            return
        event = self.parse_event(raw)
        if not event:
            return
        # Claim the monotonic reader event before any side effect. If firing the
        # HA audit event fails after the lock service succeeds, reconnecting must
        # not execute the same physical action a second time.
        self.registry.set_setting(setting_key, raw)
        kind = event["kind"]
        slot = event["slot"]
        confidence = event["value"]
        if kind == "local_action":
            reader = self.registry.reader(reader_id)
            door = next(
                (
                    item for item in self.registry.doors()
                    if reader and item["id"] == reader.get("door_id")
                ),
                None,
            )
            await self.emit_door_action_event(
                door, event["action"], "display",
                f"{reader_id}:{event['sequence']}", reader=reader, local_only=True,
            )
        elif kind == "matched":
            user = self.registry.user(slot, reader_id)
            name = user["name"] if user else f"Unregistered ID {slot}"
            reader = self.registry.reader(reader_id)
            detail = f"{name} · {reader['name'] if reader else reader_id}"
            if user and user.get("person_id"):
                person = self.registry.person(user["person_id"])
                authorized = bool(
                    person and person.get("status") == "active"
                )
                self.registry.add_reader_event(
                    reader, "access_granted" if authorized else "access_denied",
                    "fingerprint", detail, slot, confidence,
                )
                await self.emit_credential_event(
                    reader_id, person, "fingerprint", slot, event["action"],
                    event["sequence"], authorized=authorized,
                )
            else:
                self.registry.add_reader_event(
                    reader, "access_denied", "fingerprint", detail, slot, confidence
                )
        elif kind in {"unmatched", "invalid", "misplaced"}:
            self.registry.add_reader_event(
                self.registry.reader(reader_id), f"scan_{kind}", "fingerprint",
                slot=slot, confidence=confidence,
            )

    async def process_management_event(self, raw, reader_id="display1"):
        setting_key = f"last_management_event:{reader_id}"
        if not raw or self.registry.setting(setting_key) == raw:
            return
        event = self.parse_event(raw)
        if not event:
            return
        kind = event["kind"]
        slot = event["slot"]
        value = event["value"]
        messages = {
            "enroll_scan": f"Scan {value}/2 for ID {slot}",
            "enroll_done": f"Fingerprint enrolled at ID {slot}",
            "enroll_failed": f"Could not enroll ID {slot}",
            "enroll_cancelled": f"Enrollment cancelled for ID {slot}",
            "delete_requested": f"Deletion sent for ID {slot}",
            "delete_done": f"Fingerprint ID {slot} deleted and confirmed",
            "delete_failed": f"Could not delete ID {slot}; it will be retried",
        }
        self.management_message = messages.get(kind, raw)
        if kind == "enroll_done" and slot:
            self.registry.activate(slot, reader_id)
            user = self.registry.user(slot, reader_id)
            if user:
                try:
                    await self.sync_name(
                        slot, user["name"], user["finger"], reader_id
                    )
                except Exception as error:
                    LOGGER.warning("Could not store the name in the ESP: %s", error)
            self.registry.add_event("enrollment_done", slot)
        elif kind in {"enroll_failed", "enroll_cancelled"} and slot:
            user = self.registry.user(slot, reader_id)
            if user and user["status"] == "pending":
                self.registry.remove_user(slot, reader_id)
            self.registry.add_event(kind, slot)
        elif kind == "enroll_scan":
            self.registry.add_event("enrollment_scan", slot, detail=f"Scan {value}")
        elif kind == "delete_requested":
            self.registry.add_event("delete_requested", slot)
        elif kind == "delete_done" and slot:
            user = self.registry.complete_delete(slot, reader_id)
            if user:
                self.registry.add_event("user_deleted", slot, detail=user["name"])
                if user.get("person_archived"):
                    self.registry.add_event(
                        "person_archived",
                        detail=user["name"],
                        source="access_manager",
                    )
                LOGGER.info("ESP confirmed deletion for ID %d", slot)
        elif kind == "delete_failed" and slot:
            if self.registry.deletion(slot, reader_id):
                self.registry.mark_delete_retry(
                    slot, "The reader did not confirm deletion", reader_id
                )
                self.registry.add_event("delete_failed", slot)
                LOGGER.warning("Reader rejected deletion for ID %d", slot)
        self.registry.set_setting(setting_key, raw)


class FingerprintAdmin:
    def __init__(self):
        self.registry = Registry(DB_PATH)
        self.ha = HomeAssistant(self.registry)
        self.ha.state_change_handler = self.handle_state_change
        self.ha.tag_scan_handler = self.handle_mobile_tag_scan
        self.websocket_task = None
        self.deletion_task = None
        self.deletion_lock = asyncio.Lock()
        self.capture_sessions = {}
        self.keypad_learning_sessions = {}
        self.last_keypad_actions = {}
        self.keypad_packet_tasks = {}
        self.keypad_packet_buffers = {}
        self.recent_mobile_tag_scans = {}
        self.esphome_devices_cache = []
        self.firmware_tasks = set()
        self.firmware_update_locks = {}
        self.firmware_original_configs = {}
    async def handle_mobile_tag_scan(self, event):
        data = event.get("data", {}) if isinstance(event, dict) else {}
        context = event.get("context", {}) if isinstance(event, dict) else {}
        tag_id = str(data.get("tag_id", "")).strip()
        event_id = str(context.get("id", "")).strip()
        user_id = str(context.get("user_id", "")).strip()
        scanner_device_id = str(data.get("device_id", "")).strip()
        if not tag_id:
            return
        mapping = self.registry.mobile_nfc_tag(tag_id)
        if not mapping or not mapping.get("enabled"):
            return
        # Claim the authenticated Home Assistant event before any side effect.
        if not self.registry.claim_mobile_nfc_event(event_id):
            return
        door = next(
            (item for item in self.registry.doors() if item["id"] == mapping["door_id"]),
            None,
        )
        person = await self.ha.access_person_for_user_id(user_id)
        authorized = bool(
            door and person and scanner_device_id
            and self.registry.mobile_nfc_allowed(person["id"], mapping["door_id"])
        )
        source_id = event_id or f"{tag_id}:{now_iso()}"
        payload = {
            "event_id": f"mobile_nfc:{source_id}",
            "door_id": mapping["door_id"],
            "door_entity_id": door.get("entity_id") if door else None,
            "reader_id": "home_assistant_mobile_app",
            "reader_type": "mobile_nfc",
            "person_id": person["id"] if person else None,
            "person_name": person["name"] if person else None,
            "ha_person_entity_id": person.get("ha_person_entity_id") if person else None,
            "credential_type": "mobile_nfc",
            "credential_id": tag_id,
            "tag_name": mapping["name"],
            "scanner_device_id": scanner_device_id or None,
            "source": "home_assistant_mobile_app",
            "authorized": authorized,
            "requested_action": "default",
            "action": door.get("default_action") if door else None,
            "door_default_action": door.get("default_action") if door else None,
            "door_open_action": door.get("default_action") if door else None,
            "action_executed": False,
            "action_error": None,
        }
        if authorized:
            scan_key = (tag_id, user_id)
            now = asyncio.get_running_loop().time()
            previous = self.recent_mobile_tag_scans.get(scan_key)
            self.recent_mobile_tag_scans = {
                key: value for key, value in self.recent_mobile_tag_scans.items()
                if now - value < 10
            }
            if previous is not None and now - previous < 5:
                payload["authorized"] = False
                payload["action_error"] = "Duplicate mobile NFC scan"
            else:
                self.recent_mobile_tag_scans[scan_key] = now
                try:
                    await self.ha.execute_door_action(
                        door, payload["action"], credential_type="mobile_nfc"
                    )
                    payload["action_executed"] = True
                except Exception as error:
                    payload["action_error"] = str(error)[:240]
        reason = (
            "granted" if payload["action_executed"] else
            "duplicate" if payload["action_error"] == "Duplicate mobile NFC scan" else
            "unidentified_user" if not person else
            "invalid_source" if not scanner_device_id else
            "not_authorized" if not authorized else "action_failed"
        )
        payload["authorization_reason"] = reason
        self.registry.add_event(
            "mobile_nfc_granted" if payload["action_executed"] else "mobile_nfc_denied",
            detail=f"{mapping['name']} · {person['name'] if person else 'Unknown user'} · {reason}",
            door_id=mapping["door_id"],
            entity_id=door.get("entity_id") if door else None,
            source="home_assistant_mobile_app", credential_type="mobile_nfc",
        )
        await self.ha.fire_event("access_manager_credential", payload)
        if payload["action_executed"] and payload["action"] in DISPLAY_OPENING_ACTIONS:
            await self.ha.emit_display_event(
                mapping["door_id"], "door_opened", payload["event_id"], person["name"]
            )
        LOGGER.info(
            "Mobile NFC event: door=%s person=%s authorized=%s executed=%s reason=%s",
            mapping["door_id"], person["name"] if person else None,
            payload["authorized"], payload["action_executed"], reason,
        )

    async def startup(self, _app):
        await self.ha.start()
        self.websocket_task = asyncio.create_task(self.ha.websocket_loop())
        self.deletion_task = asyncio.create_task(self.deletion_loop())
        if self.registry.esphome_connection().get("configured"):
            task = asyncio.create_task(self.refresh_device_builder_cache())
            self.firmware_tasks.add(task)
            task.add_done_callback(self.firmware_tasks.discard)
        for operation in self.registry.firmware_operations(pending_only=True):
            self.start_firmware_follow(operation["id"])

    async def cleanup(self, _app):
        tasks = [task for task in (self.websocket_task, self.deletion_task) if task]
        tasks.extend(self.keypad_packet_tasks.values())
        tasks.extend(self.firmware_tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        await self.ha.close()

    def active_captures(self):
        now = asyncio.get_running_loop().time()
        expired = [
            reader_id for reader_id, session in self.capture_sessions.items()
            if session["expires_at"] <= now
        ]
        for reader_id in expired:
            self.capture_sessions.pop(reader_id, None)
        return [
            {
                "reader_id": reader_id,
                "owner_type": session.get("owner_type", "person"),
                "person_id": session.get("person_id"),
                "person_name": session.get("person_name"),
                "shared_label": session.get("shared_label"),
                "seconds_left": max(0, int(session["expires_at"] - now)),
            }
            for reader_id, session in self.capture_sessions.items()
        ]

    def active_keypad_learning(self):
        now = asyncio.get_running_loop().time()
        expired = [
            reader_id for reader_id, session in self.keypad_learning_sessions.items()
            if session["expires_at"] <= now
        ]
        for reader_id in expired:
            self.keypad_learning_sessions.pop(reader_id, None)
        return [
            {
                "reader_id": reader_id,
                "raw_action": session.get("raw_action"),
                "seconds_left": max(0, int(session["expires_at"] - now)),
            }
            for reader_id, session in self.keypad_learning_sessions.items()
        ]

    async def handle_state_change(self, entity_id, state, old_state=None):
        self.record_door_activity(entity_id, state, old_state)
        for reader in self.registry.readers():
            if not reader["enabled"] or reader["reader_type"] != "keypad":
                continue
            config = reader.get("config", {})
            packet_entities = {
                config.get("transaction_entity"),
                config.get("code_entity"),
                config.get("action_entity"),
            }
            if entity_id not in packet_entities:
                continue
            if entity_id == config.get("action_entity"):
                raw_action = str((state or {}).get("state", ""))
                learning = self.keypad_learning_sessions.get(reader["id"])
                if (
                    learning
                    and learning["expires_at"] > asyncio.get_running_loop().time()
                    and self.valid_keypad_value(raw_action)
                ):
                    self.record_learned_keypad_action(reader, raw_action, learning)
                    continue
            packet_field = next(
                (
                    field
                    for field, configured_entity in (
                        ("transaction", config.get("transaction_entity")),
                        ("code", config.get("code_entity")),
                        ("action", config.get("action_entity")),
                    )
                    if entity_id == configured_entity
                ),
                None,
            )
            value = str((state or {}).get("state", ""))
            if packet_field is None or not self.valid_keypad_value(value):
                # Zigbee2MQTT clears these short-lived entities after publishing
                # an attempt. Keep the valid event snapshot instead of replacing
                # it with the subsequent empty/unknown state.
                continue
            packet = self.keypad_packet_buffers.setdefault(
                reader["id"], {"values": {}, "observed": {}}
            )
            packet["values"][packet_field] = value
            packet["observed"][packet_field] = asyncio.get_running_loop().time()
            previous = self.keypad_packet_tasks.pop(reader["id"], None)
            if previous and not previous.done():
                previous.cancel()
            self.keypad_packet_tasks[reader["id"]] = asyncio.create_task(
                self.consume_keypad_packet(reader["id"])
            )

    def record_door_activity(self, entity_id, state, old_state):
        if not str(entity_id).startswith(("lock.", "binary_sensor.")):
            return
        doors = self.registry.doors_for_activity_entity(entity_id)
        if not doors:
            return
        new_value = str((state or {}).get("state", "")).strip().lower()
        old_value = str((old_state or {}).get("state", "")).strip().lower()
        if str(entity_id).startswith("lock."):
            change = self.ha.lock_activity(entity_id, old_value, new_value)
            if not change:
                return
            event_type, command = change
        else:
            # A contact reports physical movement independently of a motor
            # command, even when both arrive within the correlation window.
            command = None
            event_type = {
                ("off", "on"): "door_physically_opened",
                ("on", "off"): "door_physically_closed",
            }.get((old_value, new_value))
            if not event_type:
                return

        field = "entity_id" if entity_id.startswith("lock.") else "door_sensor_entity"
        for door in doors:
            if door.get(field) != entity_id:
                continue
            linked = command and command["door_id"] == door["id"]
            source = "access_manager" if linked else "external"
            self.registry.add_event(
                event_type,
                detail=f"{door['name']} · {source} · {old_value} → {new_value}",
                door_id=door["id"],
                entity_id=entity_id,
                source=source,
                previous_state=old_value,
                new_state=new_value,
                credential_type=command["credential_type"] if linked else None,
            )

    def record_learned_keypad_action(self, reader, raw_action, learning):
        learning["raw_action"] = str(raw_action)
        self.ha.management_message = (
            f"Detected keypad button {raw_action} on {reader['name']}"
        )
        self.registry.add_event(
            "keypad_button_detected", detail=f"{reader['name']} · {raw_action}"
        )

    @staticmethod
    def valid_keypad_value(value):
        return str(value or "") not in {"", "unknown", "unavailable"}

    async def consume_keypad_packet(self, reader_id):
        try:
            # Zigbee/MQTT integrations publish transaction, code and action in
            # one attempt, but Home Assistant exposes them as separate and very
            # short-lived state changes. Assemble the event snapshots without a
            # later REST refresh, which may only see their cleared values.
            await asyncio.sleep(KEYPAD_PACKET_SETTLE_SECONDS)
            packet = self.keypad_packet_buffers.get(reader_id)
            if not packet:
                return
            required = {"transaction", "code", "action"}
            if not required.issubset(packet["values"]):
                await asyncio.sleep(KEYPAD_PACKET_MAX_SPAN_SECONDS)
                if self.keypad_packet_buffers.get(reader_id) is packet:
                    self.keypad_packet_buffers.pop(reader_id, None)
                return
            observed = packet["observed"]
            latest = max(observed[field] for field in required)
            if any(
                latest - observed[field] > KEYPAD_PACKET_MAX_SPAN_SECONDS
                for field in required
            ):
                packet["values"] = {
                    field: value
                    for field, value in packet["values"].items()
                    if latest - observed[field] <= KEYPAD_PACKET_MAX_SPAN_SECONDS
                }
                packet["observed"] = {
                    field: timestamp
                    for field, timestamp in observed.items()
                    if latest - timestamp <= KEYPAD_PACKET_MAX_SPAN_SECONDS
                }
                await asyncio.sleep(KEYPAD_PACKET_MAX_SPAN_SECONDS)
                if self.keypad_packet_buffers.get(reader_id) is packet:
                    self.keypad_packet_buffers.pop(reader_id, None)
                return
            snapshot = dict(packet["values"])
            self.keypad_packet_buffers.pop(reader_id, None)
            current = asyncio.current_task()
            if self.keypad_packet_tasks.get(reader_id) is current:
                self.keypad_packet_tasks.pop(reader_id, None)
            await self.process_keypad_packet(reader_id, snapshot)
        except asyncio.CancelledError:
            return
        except Exception as error:
            LOGGER.warning("Could not assemble keypad packet for %s: %s", reader_id, error)
        finally:
            current = asyncio.current_task()
            if self.keypad_packet_tasks.get(reader_id) is current:
                self.keypad_packet_tasks.pop(reader_id, None)

    async def process_keypad_packet(self, reader_id, packet=None):
        reader = self.registry.reader(reader_id)
        if not reader or not reader["enabled"] or reader["reader_type"] != "keypad":
            return False
        config = reader.get("config", {})
        if packet is None:
            transaction = self.ha.states.get(
                config.get("transaction_entity"), {}
            ).get("state")
            code = self.ha.states.get(config.get("code_entity"), {}).get("state")
            keypad_action = self.ha.states.get(
                config.get("action_entity"), {}
            ).get("state")
        else:
            transaction = packet.get("transaction")
            code = packet.get("code")
            keypad_action = packet.get("action")
        if not all(
            self.valid_keypad_value(value)
            for value in (transaction, code, keypad_action)
        ):
            return False
        setting_key = f"reader_transaction:{reader_id}"
        if self.registry.setting(setting_key) == str(transaction):
            return False
        # Do not consume an incomplete transaction. A later code/action state
        # change must still be able to complete this exact keypad packet.
        self.registry.set_setting(setting_key, str(transaction))
        self.last_keypad_actions[reader_id] = {
            "raw_action": str(keypad_action),
            "observed_at": now_iso(),
        }
        learning = self.keypad_learning_sessions.get(reader_id)
        if learning and learning["expires_at"] > asyncio.get_running_loop().time():
            self.record_learned_keypad_action(reader, str(keypad_action), learning)
            return True
        await self.process_keypad_event(
            reader, str(transaction), str(code), str(keypad_action)
        )
        return True

    def validate_reader_door_action(self, reader, action):
        door = next(
            (item for item in self.registry.doors() if item["id"] == reader.get("door_id")),
            None,
        )
        if not door:
            raise ValueError("The reader has no door assigned")
        if action not in self.ha.door_actions(door["entity_id"]):
            raise ValueError(
                f"Action {action or '(empty)'} is not supported by {door['entity_id']}"
            )
        return door

    async def process_keypad_event(self, reader, transaction, code, keypad_action):
        config = reader.get("config", {})
        action_map = config.get("action_map", {})
        captures = {item["reader_id"]: item for item in self.active_captures()}
        capture = captures.get(reader["id"])
        if capture:
            try:
                if capture.get("owner_type") == "shared":
                    owner_label = capture["shared_label"]
                    credential_id = self.registry.add_shared_keypad_credential(
                        owner_label, reader["id"], code
                    )
                    event_type = "shared_keypad_credential_added"
                    log_owner = f"shared credential {owner_label}"
                else:
                    owner_label = capture["person_name"]
                    credential_id = self.registry.add_keypad_credential(
                        capture["person_id"], reader["id"], code
                    )
                    event_type = "keypad_credential_added"
                    log_owner = f"person {capture['person_id']}"
                self.registry.add_event(
                    event_type, detail=(
                        f"{owner_label} · {reader['name']} · captured"
                    ),
                )
                self.ha.management_message = (
                    f"Credential saved for {owner_label} on {reader['name']}"
                )
                LOGGER.info(
                    "Keypad credential %d captured for %s",
                    credential_id, log_owner,
                )
                await self.ha.emit_display_event(
                    reader.get("door_id"), "credential_captured",
                    f"capture:{reader['id']}:{transaction}", owner_label,
                )
            except ValueError as error:
                self.ha.management_message = str(error)
                self.registry.add_event("keypad_capture_failed", detail=str(error))
            finally:
                self.capture_sessions.pop(reader["id"], None)
            return

        if keypad_action not in action_map:
            self.registry.add_event(
                "keypad_action_ignored", detail=f"{reader['name']} · {keypad_action}"
            )
            return
        action_name = str(action_map[keypad_action]).strip().lower()

        credential = self.registry.find_keypad_credential(
            reader["id"], code, keypad_action
        )
        if not credential:
            self.registry.add_reader_event(
                reader, "keypad_denied", "keypad", detail=f"{reader['name']} · {action_name}"
            )
            await self.ha.emit_credential_event(
                reader["id"], None, "keypad", "unknown", action_name,
                transaction, authorized=False,
            )
            return
        shared = credential.get("owner_type") == "shared"
        person = None if shared else self.registry.person(credential["person_id"])
        if not shared and not person:
            return
        if person and person.get("status") != "active":
            self.registry.add_reader_event(
                reader, "keypad_denied", "keypad",
                detail=f"{reader['name']} · {action_name}",
            )
            await self.ha.emit_credential_event(
                reader["id"], person, "keypad", credential["id"],
                action_name, transaction, authorized=False,
            )
            return
        # The keypad is intentionally dumb: identity comes from the stored
        # code/tag, while the current reader mapping decides what that physical
        # action button does now.
        credential_action = action_name
        owner_label = credential["label"] if shared else person["name"]
        credential_type = "shared_keypad" if shared else "keypad"
        self.registry.add_reader_event(
            reader, "access_granted", credential_type,
            detail=f"{owner_label} · {reader['name']} · {credential_action}",
        )
        await self.ha.emit_credential_event(
            reader["id"], person, credential_type,
            credential["id"], credential_action, transaction, authorized=True,
            credential_label=owner_label if shared else None,
        )

    @staticmethod
    def retry_due(item):
        if item["state"] == "queued":
            return True
        try:
            updated = datetime.fromisoformat(item["updated_at"])
            age = (datetime.now(timezone.utc) - updated).total_seconds()
            return age >= DELETE_RETRY_SECONDS
        except (TypeError, ValueError):
            return True

    async def process_pending_deletions(self):
        if self.deletion_lock.locked():
            return
        async with self.deletion_lock:
            for item in self.registry.deletions():
                reader_id = item["reader_id"]
                if not self.retry_due(item):
                    continue
                if not self.ha.device_online(reader_id):
                    if item.get("last_error") != "Reader offline":
                        self.registry.add_event(
                            "person_deletion_blocked",
                            item["slot"],
                            detail=f"{reader_id} · reader offline",
                            source="access_manager",
                        )
                    self.registry.mark_delete_retry(
                        item["slot"], "Reader offline", reader_id
                    )
                    continue
                count = self.ha.fingerprint_count(reader_id)
                if count is None:
                    if item.get("last_error") != "Reader count is unavailable":
                        self.registry.add_event(
                            "person_deletion_blocked",
                            item["slot"],
                            detail=f"{reader_id} · count unavailable",
                            source="access_manager",
                        )
                    self.registry.mark_delete_retry(
                        item["slot"], "Reader count is unavailable", reader_id
                    )
                    continue
                expected = item.get("expected_count")
                if expected is not None and count <= expected:
                    user = self.registry.complete_delete(item["slot"], reader_id)
                    if user:
                        self.registry.add_event(
                            "user_deleted", item["slot"], detail=user["name"]
                        )
                        if user.get("person_archived"):
                            self.registry.add_event(
                                "person_archived",
                                detail=user["name"],
                                source="access_manager",
                            )
                        LOGGER.info(
                            "Deletion of ID %d recovered from reader count",
                            item["slot"],
                        )
                    continue
                self.registry.mark_delete_attempt(item["slot"], count, reader_id)
                if item["attempts"] > 0:
                    self.registry.add_event(
                        "delete_retry", item["slot"],
                        detail=f"Attempt {item['attempts'] + 1}",
                    )
                try:
                    await self.ha.set_slot(item["slot"], reader_id)
                    await self.ha.press("delete", reader_id)
                except Exception as error:
                    self.registry.mark_delete_retry(item["slot"], error, reader_id)
                    LOGGER.warning("Deletion of ID %d pending: %s", item["slot"], error)

    async def deletion_loop(self):
        while True:
            try:
                await self.process_pending_deletions()
            except asyncio.CancelledError:
                raise
            except Exception as error:
                LOGGER.exception("Error processing deletion queue: %s", error)
            await asyncio.sleep(5)

    @staticmethod
    def require_admin_request(request):
        # Same-origin request marker only. Authentication is enforced centrally
        # by ingress_authentication, including on read-only and static routes.
        if request.headers.get("X-Fingerprint-Admin") != "1":
            raise web.HTTPForbidden(text="Unauthorized request")

    @web.middleware
    async def ingress_authentication(self, request, handler):
        if not request_from_ingress(request):
            raise web.HTTPForbidden(text="Open Access Manager through Home Assistant Ingress")
        identities = request.headers.getall("X-Remote-User-Id", [])
        if len(identities) != 1 or not identities[0].strip():
            raise web.HTTPForbidden(text="Home Assistant user identity is required")
        try:
            is_admin = await self.ha.ingress_user_is_admin(identities[0].strip())
        except Exception:
            # Fail closed without disclosing credentials or upstream error text.
            raise web.HTTPServiceUnavailable(
                text="Home Assistant authorization is unavailable; try again later"
            ) from None
        if not is_admin:
            raise web.HTTPForbidden(
                text="Home Assistant administrator access is required",
                headers={"X-Access-Manager-Session": "denied", "Cache-Control": "no-store"},
            )
        for field in ("person_id", "slot", "credential_id"):
            if field in request.match_info:
                value = request.match_info[field]
                if not re.fullmatch(r"[0-9]{1,19}", value) or not 0 < int(value) <= 2**63 - 1:
                    raise web.HTTPBadRequest(text=f"Invalid {field.replace('_', ' ')}")
        if request.method not in {"GET", "HEAD", "OPTIONS"}:
            self.require_admin_request(request)
            if request.can_read_body:
                try:
                    payload = await request.json()
                except (json.JSONDecodeError, UnicodeDecodeError):
                    raise web.HTTPBadRequest(text="Send a valid JSON object") from None
                if not isinstance(payload, dict):
                    raise web.HTTPBadRequest(text="Send a JSON object, not a list or scalar")
                for field in ("enabled", "install", "confirm_overwrite", "acknowledge"):
                    if field in payload and not isinstance(payload[field], bool):
                        raise web.HTTPBadRequest(text=f"{field} must be a JSON boolean")
                if isinstance(payload.get("person_id"), bool):
                    raise web.HTTPBadRequest(text="Invalid person ID")
        response = await handler(request)
        response.headers["Cache-Control"] = "no-store"
        return response

    @web.middleware
    async def device_builder_ingress_context(self, request, handler):
        # ingress_authentication has already checked the TCP peer and the
        # current human admin. These headers are capabilities, not identity.
        fields = [request.headers.getall(name, []) for name in (
            "X-Device-Builder-Addon", "X-Device-Builder-Session", "X-Device-Builder-User",
            "X-Device-Builder-Info",
        )]
        context = None
        metadata = None
        if any(fields):
            if any(len(values) != 1 for values in fields):
                raise web.HTTPBadRequest(text="Invalid ESPHome session headers")
            slug, session, user, encoded_info = (values[0] for values in fields)
            if (not re.fullmatch(r"[a-z0-9_-]{1,128}", slug)
                    or not re.fullmatch(r"[A-Za-z0-9_-]{8,512}", session)
                    or user != request.headers.get("X-Remote-User-Id")):
                raise web.HTTPForbidden(text="ESPHome session does not match the Home Assistant user")
            if not (request.path.startswith("/api/esphome/") or re.fullmatch(
                    r"/api/readers/[^/]+/firmware/(prepare|apply|update)", request.path)):
                raise web.HTTPBadRequest(text="ESPHome session headers are not accepted on this route")
            context = (user, slug, session)
            try:
                if len(encoded_info) > 4096:
                    raise ValueError
                metadata = json.loads(encoded_info)
                if not isinstance(metadata, dict) or set(metadata) != {
                    "slug", "name", "repository", "state", "ingress", "ingress_token", "version", "stage",
                }:
                    raise ValueError
                if metadata["slug"] != slug or metadata["ingress"] is not True:
                    raise ValueError
                if any(not isinstance(value, str) or len(value)>512 for key,value in metadata.items() if key!="ingress"):
                    raise ValueError
                if not re.fullmatch(r"[A-Za-z0-9_-]{8,512}", metadata["ingress_token"]):
                    raise ValueError
            except (ValueError, TypeError):
                raise web.HTTPBadRequest(text="Invalid ESPHome app metadata") from None
        receipt = DEVICE_BUILDER_INGRESS.set(context)
        info_receipt = DEVICE_BUILDER_METADATA.set(metadata)
        try:
            return await handler(request)
        finally:
            DEVICE_BUILDER_INGRESS.reset(receipt)
            DEVICE_BUILDER_METADATA.reset(info_receipt)

    async def index(self, _request):
        # Build a fresh response instead of FileResponse so ingress/WebViews
        # cannot reuse conditional-file metadata (ETag/Last-Modified) for the
        # single-file administration panel after an app update.
        response = web.Response(
            text=INDEX_PATH.read_text(encoding="utf-8"),
            content_type="text/html",
            charset="utf-8",
        )
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
        response.headers["Expires"] = "0"
        response.headers["X-Access-Manager-Version"] = APP_VERSION
        return response

    async def health(self, _request):
        response = web.json_response(
            {
                "status": "ok",
                "version": APP_VERSION,
                "home_assistant": self.ha.connected,
                "ha_people_api": self.ha.people_api_ready,
                "ha_tags_api": self.ha.tags_api_ready,
            }
        )
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response

    async def state(self, request):
        await self.ha.ensure_people_storage_fresh()
        self.ha.schedule_tags_refresh()
        reader = {}
        for key in (
            "fingerprint_count",
            "reader_status",
            "reader_capacity",
            "last_finger_id",
            "last_confidence",
            "device_status",
            "management_event",
        ):
            entity_id = self.ha.reader_entity("display1", key, required=False)
            state = self.ha.states.get(entity_id, {}) if entity_id else {}
            reader[key] = {
                "entity_id": entity_id,
                "state": state.get("state"),
                "attributes": state.get("attributes", {}),
            }
        deletions = {
            (item["reader_id"], item["slot"]): item
            for item in self.registry.deletions()
        }
        users = self.registry.users()
        for user in users:
            user["deletion"] = deletions.get((user["reader_id"], user["slot"]))
        readers = self.registry.readers()
        for access_reader in readers:
            if access_reader["reader_type"] == "fingerprint":
                access_reader["available"] = self.ha.device_online(access_reader["id"])
                access_reader["ready"] = self.ha.reader_ready(access_reader["id"])
                access_reader["fingerprint_count"] = self.ha.fingerprint_count(
                    access_reader["id"]
                )
                capacity_id = self.ha.reader_entity(
                    access_reader["id"], "reader_capacity", required=False
                )
                capacity_state = self.ha.states.get(capacity_id, {}) if capacity_id else {}
                try:
                    access_reader["physical_capacity"] = int(
                        round(float(capacity_state.get("state")))
                    )
                except (TypeError, ValueError):
                    access_reader["physical_capacity"] = 50
                access_reader["capacity"] = min(
                    50, access_reader["physical_capacity"]
                )
                access_reader["availability"] = (
                    "available" if access_reader["available"] else "unavailable"
                )
                config = access_reader.get("config", {})
                display_entity = self.ha.reader_entity(
                    access_reader["id"], "display_event", required=False
                )
                access_reader["hardware_profile"] = config.get(
                    "hardware_profile",
                    "display" if display_entity else "reader_only",
                )
                language_id = self.ha.reader_entity(
                    access_reader["id"], "display_language", required=False
                )
                if language_id and not config.get("display_language_entity"):
                    config["display_language_entity"] = language_id
                language_state = self.ha.states.get(language_id, {}) if language_id else {}
                access_reader["display_language"] = (
                    language_state.get("state")
                    if language_state.get("state") not in {None, "unknown", "unavailable"}
                    else None
                )
                version_id = self.ha.reader_entity(
                    access_reader["id"], "firmware_version", required=False
                )
                if version_id and not config.get("firmware_version_entity"):
                    config["firmware_version_entity"] = version_id
                access_reader["firmware_version"] = (
                    self.ha.states.get(version_id, {}).get("state")
                    if version_id else None
                )
                if access_reader["firmware_version"] in {
                    "", "unknown", "unavailable"
                }:
                    access_reader["firmware_version"] = None
                access_reader["latest_firmware_version"] = READER_FIRMWARE_VERSION
                access_reader["firmware_update_state"] = firmware_version_state(
                    access_reader["firmware_version"], READER_FIRMWARE_VERSION
                )
            else:
                config = access_reader.get("config", {})
                entity_id = config.get("transaction_entity") or config.get("access_event_entity")
                entity_state = self.ha.states.get(entity_id, {}) if entity_id else {}
                if entity_id not in self.ha.states:
                    access_reader["availability"] = "missing"
                elif entity_state.get("state") == "unavailable":
                    access_reader["availability"] = "unavailable"
                else:
                    # Zigbee keypads sleep; "unknown" is still a valid configured state.
                    access_reader["availability"] = "configured"
        doors = self.registry.doors()
        for door in doors:
            entity_state = self.ha.states.get(door.get("entity_id"), {})
            door["state"] = entity_state.get("state")
        managed_automations = self.registry.managed_automations()
        doors_by_id = {door["id"]: door for door in doors}
        for automation in managed_automations:
            door = doors_by_id.get(automation["door_id"])
            entity_id = self.ha.automation_entity_id(automation["ha_config_id"])
            entity_state = self.ha.states.get(entity_id, {}) if entity_id else {}
            automation["door_name"] = door["name"] if door else automation["door_id"]
            automation["door_entity_id"] = door.get("entity_id") if door else None
            automation["ha_entity_id"] = entity_id
            automation["state"] = entity_state.get("state", "missing")
        ha_people = (
            self.ha.storage_people()
            if self.ha.people_api_ready
            else self.ha.ha_people()
        )
        people = self.registry.people()
        reader_availability = {
            item["id"]: item.get("availability")
            for item in readers
        }
        for person in people:
            deletion = person.get("deletion")
            if not deletion:
                continue
            deletion["blocked_readers"] = sorted({
                credential["reader_id"]
                for credential in person.get("credentials", [])
                if (
                    credential.get("type") == "fingerprint"
                    and reader_availability.get(
                        credential["reader_id"]
                    ) != "available"
                )
            })
        response = web.json_response(
            {
                "version": APP_VERSION,
                "reader_firmware_version": READER_FIRMWARE_VERSION,
                "esphome_configured": self.public_device_builder_connection().get(
                    "configured", False
                ),
                "esphome_connection": self.public_device_builder_connection(),
                "esphome_devices": self.esphome_devices_cache,
                "esphome_secret_keys": self.registry.esphome_secret_keys(),
                "privacy_mode": self.registry.privacy_mode(),
                "connected": self.ha.connected,
                "reader_online": self.ha.device_online("display1"),
                "ready": self.ha.reader_ready("display1"),
                "missing": [
                    key for key in (
                        "slot", "enroll", "cancel", "delete", "name_registry",
                        "access_event", "management_event"
                    )
                    if not self.ha.reader_entity("display1", key, required=False)
                ],
                "reader": reader,
                "users": users,
                "people": people,
                "shared_keypad_credentials": self.registry.shared_keypad_credentials(),
                "ha_people": ha_people,
                "ha_people_api_ready": self.ha.people_api_ready,
                "ha_people_refreshed_at": (
                    self.ha.people_storage_refreshed_iso
                ),
                "ha_tags_api_ready": self.ha.tags_api_ready,
                "doors": doors,
                "ha_tags": self.ha.ha_tags(),
                "mobile_nfc_tags": self.registry.mobile_nfc_tags(),
                "mobile_nfc_permissions": self.registry.mobile_nfc_permissions(),
                "mobile_nfc_permission_records": (
                    self.registry.mobile_nfc_permissions(
                        include_inactive=True
                    )
                ),
                "door_entities": self.ha.door_entities(),
                "door_sensors": self.ha.door_sensor_entities(),
                "notification_entities": self.ha.notification_entities(),
                "access_readers": readers,
                "managed_automations": managed_automations,
                "auto_lock_delays": list(AUTO_LOCK_DELAYS),
                "door_open_delays": list(DOOR_OPEN_DELAYS),
                "denied_attempt_thresholds": list(DENIED_ATTEMPT_THRESHOLDS),
                "denied_attempt_windows": list(DENIED_ATTEMPT_WINDOWS),
                "captures": self.active_captures(),
                "keypad_action_learning": self.active_keypad_learning(),
                "last_keypad_actions": self.last_keypad_actions,
                "access_event_type": "access_manager_credential",
                "finger_labels": FINGER_LABELS,
                **({"activity": self.registry.activity_summary()}
                   if request is not None and request.query.get("events") == "summary"
                   else {"events": self.registry.events()}),
                "log_retention_days": self.registry.log_retention_days(),
                "log_retention_options": LOG_RETENTION_DAYS,
                "management_message": self.ha.management_message,
            }
        )
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response

    async def enroll(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        reader_id = str(payload.get("reader_id", "display1"))
        access_reader = self.registry.reader(reader_id)
        if not access_reader or access_reader["reader_type"] != "fingerprint":
            raise web.HTTPBadRequest(text="Fingerprint reader not found")
        if not access_reader["enabled"] or not self.ha.reader_ready(reader_id):
            raise web.HTTPConflict(text="Fingerprint reader is not ready")
        try:
            slot = int(payload.get("slot"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Invalid ID")
        name = self.ha.clean_name(payload.get("name", ""))
        finger = str(payload.get("finger", ""))
        if not 1 <= slot <= 50 or not name or len(name) > 24:
            raise web.HTTPBadRequest(text="Enter an ID from 1 to 50 and a name up to 24 characters")
        if finger not in FINGER_LABELS:
            raise web.HTTPBadRequest(text="Select one of the ten fingers")
        person = self.registry.person_by_name(name)
        if (
            not person
            or person.get("status") != "active"
            or not person.get("ha_person_entity_id")
            or person.get("ha_link_status") != "linked"
        ):
            raise web.HTTPConflict(
                text="Create or link the user to a Home Assistant Person first"
            )
        if self.registry.user(slot, reader_id):
            raise web.HTTPConflict(text="That ID already exists on this reader")
        used = self.registry.finger_in_use(name, finger, reader_id)
        if used:
            raise web.HTTPConflict(
                text=f"That finger is already registered for {name} at ID {used['slot']}"
            )
        self.registry.put_user(slot, name, finger, "pending", reader_id)
        try:
            await self.ha.set_slot(slot, reader_id)
            await self.ha.press("enroll", reader_id)
            self.registry.add_event(
                "enrollment_requested", slot,
                detail=f"{name} · {access_reader['name']} · {FINGER_LABELS[finger]}",
            )
        except Exception:
            self.registry.remove_user(slot, reader_id)
            raise
        return web.json_response(
            {"ok": True, "reader_id": reader_id, "slot": slot, "name": name, "finger": finger}
        )

    async def import_existing(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        reader_id = str(payload.get("reader_id", "display1"))
        access_reader = self.registry.reader(reader_id)
        if not access_reader or access_reader["reader_type"] != "fingerprint":
            raise web.HTTPBadRequest(text="Fingerprint reader not found")
        try:
            slot = int(payload.get("slot"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Invalid ID")
        name = self.ha.clean_name(payload.get("name", ""))
        finger = str(payload.get("finger", ""))
        if not 1 <= slot <= 50 or not name or len(name) > 24:
            raise web.HTTPBadRequest(text="Invalid data")
        if finger not in FINGER_LABELS:
            raise web.HTTPBadRequest(text="Select one of the ten fingers")
        person = self.registry.person_by_name(name)
        if (
            not person
            or person.get("status") != "active"
            or not person.get("ha_person_entity_id")
            or person.get("ha_link_status") != "linked"
        ):
            raise web.HTTPConflict(
                text="Create or link the user to a Home Assistant Person first"
            )
        if self.registry.user(slot, reader_id):
            raise web.HTTPConflict(text="That ID already exists on this reader")
        used = self.registry.finger_in_use(name, finger, reader_id)
        if used:
            raise web.HTTPConflict(
                text=f"That finger is already registered for {name} at ID {used['slot']}"
            )
        await self.ha.sync_name(slot, name, finger, reader_id)
        self.registry.put_user(slot, name, finger, "active", reader_id)
        self.registry.add_event(
            "existing_id_linked", slot,
            detail=f"{name} · {access_reader['name']} · {FINGER_LABELS[finger]}",
        )
        return web.json_response({"ok": True})

    async def rename(self, request):
        self.require_admin_request(request)
        slot = int(request.match_info["slot"])
        payload = await request.json()
        reader_id = str(payload.get("reader_id", "display1"))
        user = self.registry.user(slot, reader_id)
        name = self.ha.clean_name(payload.get("name", ""))
        finger = str(payload.get("finger", user["finger"] if user else ""))
        if not name or len(name) > 24 or not user:
            raise web.HTTPBadRequest(text="Invalid name or ID")
        if user["status"] == "deleting":
            raise web.HTTPConflict(text="Fingerprint deletion is pending")
        if finger and finger not in FINGER_LABELS:
            raise web.HTTPBadRequest(text="Invalid finger")
        if finger:
            used = self.registry.finger_in_use(
                name, finger, reader_id, exclude_slot=slot
            )
            if used:
                raise web.HTTPConflict(
                    text=f"That finger is already registered for {name}"
                )
        await self.ha.sync_name(slot, name, finger, reader_id)
        self.registry.rename_user(slot, name, finger, reader_id)
        detail = f"{name} · {FINGER_LABELS.get(finger, 'Dedo sin asignar')}"
        self.registry.add_event("user_renamed", slot, detail=detail)
        return web.json_response({"ok": True})

    async def delete(self, request):
        self.require_admin_request(request)
        slot = int(request.match_info["slot"])
        reader_id = str(request.query.get("reader_id", "display1"))
        if not 1 <= slot <= 50:
            raise web.HTTPBadRequest(text="Invalid ID")
        user = self.registry.user(slot, reader_id)
        if not user:
            raise web.HTTPNotFound(text="No fingerprint exists with that ID on this reader")
        already_queued = self.registry.deletion(slot, reader_id) is not None
        if not already_queued:
            self.registry.queue_delete(slot, reader_id)
            self.registry.add_event("delete_queued", slot, detail=user["name"])
        asyncio.create_task(self.process_pending_deletions())
        return web.json_response(
            {
                "ok": True,
                "queued": True,
                "reader_online": self.ha.device_online(reader_id),
            },
            status=202,
        )

    async def cancel(self, request):
        self.require_admin_request(request)
        payload = await request.json() if request.can_read_body else {}
        reader_id = str(payload.get("reader_id", "display1"))
        await self.ha.press("cancel", reader_id)
        return web.json_response({"ok": True})

    async def create_person(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        name = self.ha.clean_name(payload.get("name", ""))
        if not name:
            raise web.HTTPBadRequest(text="Enter a name")
        if self.registry.person_by_name(name):
            raise web.HTTPConflict(text="A person with that name already exists")
        requested_entity = str(payload.get("ha_person_entity_id", "")).strip()
        if requested_entity:
            if not await self.ha.ensure_people_storage_fresh():
                raise web.HTTPBadGateway(
                    text="Home Assistant People API is unavailable"
                )
            available = {
                item["entity_id"] for item in self.ha.storage_people()
            }
            if requested_entity not in available:
                raise web.HTTPBadRequest(text="Home Assistant Person does not exist")
            ha_entity_id = requested_entity
        else:
            try:
                ha_entity_id = await self.ha.create_ha_person(name)
            except RuntimeError as error:
                raise web.HTTPBadGateway(text=str(error))
        try:
            stable_id = self.ha.person_storage_id(ha_entity_id)
            person_id = self.registry.create_linked_person(name, ha_entity_id, stable_id)
        except (ValueError, RuntimeError) as error:
            raise web.HTTPConflict(text=str(error))
        self.registry.add_event("person_created", detail=name)
        return web.json_response({"ok": True, "person_id": person_id, "name": name})

    async def create_ha_person_for_local(self, request):
        self.require_admin_request(request)
        person_id = int(request.match_info["person_id"])
        person = self.registry.person(person_id)
        if not person:
            raise web.HTTPNotFound(text="Person not found")
        if person.get("status") != "active":
            raise web.HTTPConflict(text="Identity is not active")
        if person.get("ha_person_entity_id"):
            raise web.HTTPConflict(text="This identity is already linked to Home Assistant")
        try:
            entity_id = await self.ha.create_ha_person(person["name"])
            self.registry.link_ha_person(
                person_id, entity_id, self.ha.person_storage_id(entity_id)
            )
        except (ValueError, RuntimeError) as error:
            raise web.HTTPBadGateway(text=str(error))
        self.registry.add_event(
            "person_linked", detail=f"{person['name']} · {entity_id}"
        )
        return web.json_response({"ok": True, "ha_person_entity_id": entity_id})

    async def rename_person(self, request):
        self.require_admin_request(request)
        person_id = int(request.match_info["person_id"])
        payload = await request.json()
        name = self.ha.clean_name(payload.get("name", ""))
        person = self.registry.person(person_id)
        if not person:
            raise web.HTTPNotFound(text="Person not found")
        try:
            if person.get("ha_person_entity_id"):
                await self.ha.ensure_people_storage_fresh()
                refreshed_person = self.registry.person(person_id)
                if refreshed_person.get("ha_link_status") == "linked":
                    await self.ha.update_ha_person(
                        refreshed_person["ha_person_entity_id"], name
                    )
            self.registry.rename_person(person_id, name)
        except (ValueError, RuntimeError, sqlite3.IntegrityError) as error:
            raise web.HTTPConflict(text=str(error))
        self.registry.add_event("person_renamed", detail=name)
        return web.json_response({"ok": True})

    async def link_ha_person(self, request):
        self.require_admin_request(request)
        person_id = int(request.match_info["person_id"])
        payload = await request.json()
        entity_id = str(
            payload.get("ha_person_entity_id", "")
        ).strip()
        if not await self.ha.ensure_people_storage_fresh():
            raise web.HTTPBadGateway(
                text="Home Assistant People API is unavailable"
            )
        available = {
            item["entity_id"] for item in self.ha.storage_people()
        }
        if entity_id not in available:
            raise web.HTTPBadRequest(text="Home Assistant Person does not exist")
        try:
            result = self.registry.link_ha_person(
                person_id, entity_id, self.ha.person_storage_id(entity_id)
            )
        except (ValueError, RuntimeError) as error:
            raise web.HTTPConflict(text=str(error))
        person = self.registry.person(person_id)
        event_type = (
            "person_relinked"
            if (
                result["previous_entity_id"]
                and result["previous_entity_id"] != entity_id
            )
            else "person_linked"
        )
        self.registry.add_event(
            event_type,
            detail=f"{person['name']} · {entity_id}",
            source="access_manager",
        )
        return web.json_response({"ok": True, **result})

    async def unlink_ha_person(self, request):
        self.require_admin_request(request)
        try:
            person_id = int(request.match_info["person_id"])
            person = self.registry.person(person_id)
            result = self.registry.unlink_ha_person(person_id)
        except (TypeError, ValueError) as error:
            raise web.HTTPConflict(text=str(error))
        self.registry.add_event(
            "person_unlinked",
            detail=(
                f"{person['name']} · "
                f"{result['previous_entity_id'] or 'none'}"
            ),
            source="access_manager",
        )
        return web.json_response({"ok": True, **result})

    def deletion_preview_with_availability(self, person_id):
        preview = self.registry.person_deletion_preview(person_id)
        blocked = set(preview.get("blocked_readers", []))
        for item in preview["fingerprints"]:
            item["reader_online"] = self.ha.device_online(
                item["reader_id"]
            )
            if not item["reader_online"]:
                blocked.add(item["reader_id"])
        preview["blocked_readers"] = sorted(blocked)
        preview["can_archive_immediately"] = not preview["fingerprints"]
        return preview

    async def person_deletion_preview(self, request):
        self.require_admin_request(request)
        try:
            person_id = int(request.match_info["person_id"])
            preview = self.deletion_preview_with_availability(person_id)
        except TypeError as error:
            raise web.HTTPBadRequest(text=str(error))
        except ValueError as error:
            raise web.HTTPNotFound(text=str(error))
        return web.json_response(preview)

    async def delete_person(self, request):
        self.require_admin_request(request)
        try:
            person_id = int(request.match_info["person_id"])
            before = self.deletion_preview_with_availability(person_id)
            result = self.registry.begin_person_deletion(person_id)
        except TypeError as error:
            raise web.HTTPBadRequest(text=str(error))
        except ValueError as error:
            raise web.HTTPConflict(text=str(error))
        if result.get("archived"):
            self.registry.add_event(
                "person_archived",
                detail=before["person"]["name"],
                source="access_manager",
            )
        else:
            asyncio.create_task(self.process_pending_deletions())
        body = {
            "ok": True,
            "status": (
                "archived"
                if result.get("archived")
                else "deletion_pending"
            ),
            "preview": before,
            "blocked_readers": before["blocked_readers"],
        }
        return web.json_response(
            body, status=200 if result.get("archived") else 202
        )

    async def start_keypad_capture(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        try:
            raw_person_id = payload.get("person_id")
            if isinstance(raw_person_id, bool):
                raise ValueError("Invalid person")
            person_id = int(raw_person_id)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Invalid person")
        reader_id = str(payload.get("reader_id", ""))
        person = self.registry.person(person_id)
        reader = self.registry.reader(reader_id)
        if not person:
            raise web.HTTPNotFound(text="Person not found")
        if person.get("status") != "active":
            raise web.HTTPConflict(text="Identity is not active")
        if not person.get("ha_person_entity_id") or person.get("ha_link_status") != "linked":
            raise web.HTTPConflict(text="Link the user to a confirmed Home Assistant Person first")
        if not reader or reader["reader_type"] != "keypad" or not reader["enabled"]:
            raise web.HTTPBadRequest(text="Select an enabled keypad")
        self.capture_sessions[reader_id] = {
            "owner_type": "person",
            "person_id": person_id,
            "person_name": person["name"],
            "expires_at": asyncio.get_running_loop().time() + 90,
        }
        self.ha.management_message = (
            f"Waiting for a code or tag from {reader['name']}"
        )
        return web.json_response({"ok": True, "expires_in": 90})

    async def start_shared_keypad_capture(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        label = str(payload.get("label", "")).strip()
        reader_id = str(payload.get("reader_id", ""))
        reader = self.registry.reader(reader_id)
        if not label or len(label) > 80 or any(char in label for char in "\r\n"):
            raise web.HTTPBadRequest(text="Enter a shared credential label")
        if not reader or reader["reader_type"] != "keypad" or not reader["enabled"]:
            raise web.HTTPBadRequest(text="Select an enabled keypad")
        self.capture_sessions[reader_id] = {
            "owner_type": "shared",
            "shared_label": label,
            "expires_at": asyncio.get_running_loop().time() + 90,
        }
        self.ha.management_message = (
            f"Waiting for shared credential {label} from {reader['name']}"
        )
        return web.json_response({"ok": True, "expires_in": 90})

    async def create_keypad_credential(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        try:
            person_id = int(payload.get("person_id"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Invalid person")
        reader_id = str(payload.get("reader_id", ""))
        person = self.registry.person(person_id)
        reader = self.registry.reader(reader_id)
        if not person:
            raise web.HTTPNotFound(text="Person not found")
        if not person.get("ha_person_entity_id") or person.get("ha_link_status") != "linked":
            raise web.HTTPConflict(text="Link the user to a confirmed Home Assistant Person first")
        if not reader or reader["reader_type"] != "keypad" or not reader["enabled"]:
            raise web.HTTPBadRequest(text="Select an enabled keypad")
        try:
            code = self.registry.clean_keypad_secret(payload.get("code"))
            credential_id = self.registry.add_keypad_credential(
                person_id, reader_id, code
            )
        except ValueError as error:
            if "already linked" in str(error):
                raise web.HTTPConflict(text=str(error))
            raise web.HTTPBadRequest(text=str(error))
        self.registry.add_event(
            "keypad_credential_added",
            detail=f"{person['name']} · {reader['name']} · manual",
        )
        self.ha.management_message = (
            f"Credential saved for {person['name']} on {reader['name']}"
        )
        await self.ha.emit_display_event(
            reader.get("door_id"), "credential_captured",
            f"manual:{reader['id']}:{credential_id}", person["name"],
        )
        return web.json_response({"ok": True, "credential_id": credential_id})

    async def create_shared_keypad_credential(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        label = str(payload.get("label", "")).strip()
        reader_id = str(payload.get("reader_id", ""))
        reader = self.registry.reader(reader_id)
        if not reader or reader["reader_type"] != "keypad" or not reader["enabled"]:
            raise web.HTTPBadRequest(text="Select an enabled keypad")
        try:
            code = self.registry.clean_keypad_secret(payload.get("code"))
            credential_id = self.registry.add_shared_keypad_credential(
                label, reader_id, code
            )
        except ValueError as error:
            if "already linked" in str(error):
                raise web.HTTPConflict(text=str(error))
            raise web.HTTPBadRequest(text=str(error))
        self.registry.add_event(
            "shared_keypad_credential_added",
            detail=f"{label} · {reader['name']} · manual",
        )
        self.ha.management_message = (
            f"Shared credential {label} saved on {reader['name']}"
        )
        await self.ha.emit_display_event(
            reader.get("door_id"), "credential_captured",
            f"shared-manual:{reader['id']}:{credential_id}", label,
        )
        return web.json_response({"ok": True, "credential_id": credential_id})

    async def cancel_keypad_capture(self, request):
        self.require_admin_request(request)
        reader_id = str(request.match_info["reader_id"])
        self.capture_sessions.pop(reader_id, None)
        return web.json_response({"ok": True})

    async def start_keypad_action_learning(self, request):
        self.require_admin_request(request)
        reader_id = str(request.match_info["reader_id"])
        reader = self.registry.reader(reader_id)
        if not reader or reader["reader_type"] != "keypad" or not reader["enabled"]:
            raise web.HTTPBadRequest(text="Select an enabled keypad")
        self.keypad_learning_sessions[reader_id] = {
            "raw_action": None,
            "expires_at": asyncio.get_running_loop().time() + 60,
        }
        return web.json_response({"ok": True, "expires_in": 60})

    async def cancel_keypad_action_learning(self, request):
        self.require_admin_request(request)
        reader_id = str(request.match_info["reader_id"])
        self.keypad_learning_sessions.pop(reader_id, None)
        return web.json_response({"ok": True})

    async def delete_keypad_credential(self, request):
        self.require_admin_request(request)
        credential_id = int(request.match_info["credential_id"])
        if not self.registry.delete_keypad_credential(credential_id):
            raise web.HTTPNotFound(text="Credential not found")
        self.registry.add_event(
            "keypad_credential_deleted", detail=f"Keypad credential {credential_id}"
        )
        return web.json_response({"ok": True})

    async def delete_shared_keypad_credential(self, request):
        self.require_admin_request(request)
        credential_id = int(request.match_info["credential_id"])
        if not self.registry.delete_shared_keypad_credential(credential_id):
            raise web.HTTPNotFound(text="Shared credential not found")
        self.registry.add_event(
            "shared_keypad_credential_deleted",
            detail=f"Shared keypad credential {credential_id}",
        )
        return web.json_response({"ok": True})

    async def reveal_keypad_credential(self, request):
        self.require_admin_request(request)
        try:
            credential_id = int(request.match_info["credential_id"])
            value = self.registry.reveal_keypad_credential(credential_id)
        except (TypeError, ValueError) as error:
            raise web.HTTPConflict(text=str(error))
        except LookupError as error:
            raise web.HTTPNotFound(text=str(error))
        response = web.json_response({"value": value})
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response

    async def reveal_shared_keypad_credential(self, request):
        self.require_admin_request(request)
        try:
            credential_id = int(request.match_info["credential_id"])
            value = self.registry.reveal_shared_keypad_credential(credential_id)
        except (TypeError, ValueError) as error:
            raise web.HTTPConflict(text=str(error))
        except LookupError as error:
            raise web.HTTPNotFound(text=str(error))
        response = web.json_response({"value": value})
        response.headers["Cache-Control"] = "no-store, max-age=0"
        response.headers["Pragma"] = "no-cache"
        return response

    async def set_privacy_mode(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        enabled = payload.get("enabled")
        if not isinstance(enabled, bool):
            raise web.HTTPBadRequest(text="Privacy mode must be true or false")
        if not enabled and payload.get("acknowledge") is not True:
            raise web.HTTPBadRequest(
                text="Disabling privacy requires explicit acknowledgement"
            )
        self.registry.set_privacy_mode(enabled)
        self.registry.add_event(
            "privacy_mode_changed",
            detail="enabled" if enabled else "disabled",
        )
        return web.json_response({"ok": True, "privacy_mode": enabled})

    async def create_door(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        name = str(payload.get("name", "")).strip()[:40]
        requested_id = str(payload.get("id", "") or name)
        door_id = re.sub(r"[^a-z0-9_]+", "_", normalized(requested_id).replace(" ", "_"))
        entity_id = str(payload.get("entity_id", "")).strip()
        default_action = str(
            payload.get("default_action", payload.get("open_action", ""))
        ).strip()
        door_sensor_entity = str(payload.get("door_sensor_entity", "")).strip()
        self.validate_door(entity_id, default_action)
        self.validate_door_sensor(door_sensor_entity)
        if not door_id or not name:
            raise web.HTTPBadRequest(text="Door ID and name are required")
        try:
            self.registry.create_door(
                door_id, name, entity_id, default_action, door_sensor_entity
            )
        except sqlite3.IntegrityError:
            raise web.HTTPConflict(text="A door with that ID already exists")
        return web.json_response({"ok": True, "door_id": door_id})

    def validate_door(self, entity_id, default_action):
        state = self.ha.states.get(entity_id)
        if not state:
            raise web.HTTPBadRequest(text="Select an existing Home Assistant entity")
        allowed = self.ha.door_actions(entity_id)
        if default_action not in allowed:
            raise web.HTTPBadRequest(
                text=(
                    f"Action {default_action or '(empty)'} is not supported by "
                    f"{entity_id}"
                )
            )

    def validate_door_sensor(self, door_sensor_entity):
        if door_sensor_entity and not self.ha.is_door_sensor(door_sensor_entity):
            raise web.HTTPBadRequest(
                text="Select an available binary sensor with the door device class"
            )

    async def update_door(self, request):
        self.require_admin_request(request)
        door_id = str(request.match_info["door_id"])
        payload = await request.json()
        name = str(payload.get("name", "")).strip()[:40]
        entity_id = str(payload.get("entity_id", "")).strip()
        default_action = str(
            payload.get("default_action", payload.get("open_action", ""))
        ).strip()
        door_sensor_entity = (
            str(payload.get("door_sensor_entity", "")).strip()
            if "door_sensor_entity" in payload
            else None
        )
        if not name:
            raise web.HTTPBadRequest(text="Door name is required")
        self.validate_door(entity_id, default_action)
        self.validate_door_sensor(door_sensor_entity)
        try:
            self.registry.update_door(
                door_id, name, entity_id, default_action, door_sensor_entity
            )
        except ValueError as error:
            raise web.HTTPNotFound(text=str(error))
        return web.json_response({"ok": True})

    async def test_door_action(self, request):
        self.require_admin_request(request)
        door_id = str(request.match_info["door_id"])
        payload = await request.json()
        action = str(payload.get("action", "")).strip().lower()
        door = next(
            (item for item in self.registry.doors() if item["id"] == door_id), None
        )
        if not door:
            raise web.HTTPNotFound(text="Door not found")
        if action not in self.ha.door_actions(door["entity_id"]):
            raise web.HTTPBadRequest(text="The selected action is not supported")
        result = await self.ha.emit_door_action_event(
            door, action, "admin_test", f"admin:{door_id}:{now_iso()}"
        )
        status = 200 if result["action_executed"] else 502
        return web.json_response(result, status=status)

    async def save_mobile_nfc_tag(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        tag_id = str(payload.get("tag_id", "")).strip()
        known_tag = next(
            (item for item in self.ha.ha_tags() if item["tag_id"] == tag_id), None
        )
        if not known_tag:
            raise web.HTTPBadRequest(text="Select a tag registered in Home Assistant")
        door_id = str(payload.get("door_id", "")).strip()
        enabled = payload.get("enabled", True)
        if not isinstance(enabled, bool):
            raise web.HTTPBadRequest(text="Invalid enabled value")
        try:
            self.registry.save_mobile_nfc_tag(
                tag_id, known_tag["name"], door_id, enabled
            )
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error))
        self.registry.add_event(
            "mobile_nfc_tag_saved",
            detail=f"{known_tag['name']} · {door_id}",
            door_id=door_id,
            source="access_manager",
        )
        return web.json_response({"ok": True, "tag_id": tag_id})

    async def delete_mobile_nfc_tag(self, request):
        self.require_admin_request(request)
        tag_id = str(request.match_info["tag_id"])
        if not self.registry.delete_mobile_nfc_tag(tag_id):
            raise web.HTTPNotFound(text="Mobile NFC tag not found")
        self.registry.add_event(
            "mobile_nfc_tag_deleted", detail=tag_id, source="access_manager"
        )
        return web.json_response({"ok": True})

    async def set_mobile_nfc_permission(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        try:
            person_id = int(payload.get("person_id"))
            tag_id = str(payload.get("tag_id", "")).strip()
            mapping = self.registry.mobile_nfc_tag(tag_id) if tag_id else None
            if tag_id and (not mapping or not mapping["enabled"]):
                raise ValueError("Select an enabled fixed-door NFC tag")
            door_id = (
                mapping["door_id"] if mapping
                else str(payload.get("door_id", "")).strip()
            )
            enabled = payload.get("enabled")
            if not isinstance(enabled, bool):
                raise ValueError("Invalid enabled value")
            person = self.registry.person(person_id)
            if not person:
                raise ValueError("User not found")
            if (
                enabled
                and not await self.ha.ensure_people_storage_fresh()
            ):
                raise ValueError(
                    "Home Assistant People API is unavailable"
                )
            if enabled and not self.registry.mobile_nfc_eligible(person_id):
                raise ValueError(
                    "Link the user to a confirmed "
                    "Home Assistant Person first"
                )
            self.registry.set_mobile_nfc_permission(person_id, door_id, enabled)
        except (TypeError, ValueError) as error:
            raise web.HTTPBadRequest(text=str(error))
        self.registry.add_event(
            "mobile_nfc_permission_changed",
            detail=(
                f"{person['name']} · {mapping['name'] if mapping else door_id} · "
                f"{'enabled' if enabled else 'disabled'}"
            ),
            door_id=door_id,
            source="access_manager",
        )
        return web.json_response(
            {"ok": True, "person_id": person_id, "door_id": door_id, "tag_id": tag_id}
        )

    @staticmethod
    def public_esphome_devices(result):
        if isinstance(result, list):
            devices = result
        elif isinstance(result, dict):
            devices = next(
                (
                    value for key in (
                        "configured", "devices", "configured_devices"
                    )
                    if isinstance((value := result.get(key)), list)
                ),
                [],
            )
        else:
            devices = []
        public = []
        for item in devices:
            if not isinstance(item, dict):
                continue
            configuration = str(
                item.get("configuration") or item.get("filename") or ""
            ).strip()
            name = str(item.get("name") or "").strip()
            if not configuration and name:
                configuration = f"{name}.yaml"
            if not configuration:
                continue
            runtime = item.get("runtime_state")
            runtime = runtime if isinstance(runtime, Mapping) else {}
            state = runtime.get("state") or item.get("state") or item.get("status") or ""
            if not isinstance(state, (str, int, bool)):
                state = ""
            public.append(
                {
                    "configuration": configuration,
                    "name": name,
                    "friendly_name": str(
                        item.get("friendly_name") or item.get("comment") or ""
                    ).strip()[:80],
                    "address": str(item.get("address") or "").strip()[:120],
                    "state": str(state).strip()[:40],
                }
            )
        return sorted(public, key=lambda item: item["configuration"].lower())

    def device_builder_client(self):
        connection = self.registry.esphome_connection(include_token=True)
        mode = connection.get("mode", "local_ingress")
        if mode == "manual":
            raise DeviceBuilderError("Device Builder is set to manual mode", "not_configured")
        if mode == "external":
            if not connection.get("base_url"):
                raise DeviceBuilderError("Configure external Device Builder first", "not_configured")
            return DeviceBuilderClient(
                connection["base_url"], connection.get("token", ""),
            )
        transport = HomeAssistantIngressTransport(self.ha)
        return DeviceBuilderProtocol(transport)

    def public_device_builder_connection(self):
        connection = self.registry.esphome_connection()
        status = getattr(self.ha, "local_device_builder_status", {})
        if connection.get("mode") == "local_ingress" and status:
            connection.update(status)
            connection["configured"] = True
            connection["token_configured"] = False
        return connection

    async def device_builder_devices(self, client=None):
        client = client or self.device_builder_client()
        devices = self.public_esphome_devices(
            await client.command("devices/list")
        )
        self.esphome_devices_cache = devices
        return devices

    async def refresh_device_builder_cache(self):
        try:
            await self.device_builder_devices()
        except DeviceBuilderError as error:
            if self.registry.esphome_connection().get("mode") == "external":
                self.registry.mark_esphome_connection_error(error)
            log = LOGGER.debug if error.code == "session_required" else LOGGER.warning
            log("Device Builder refresh failed: %s", error.code)

    @staticmethod
    def device_builder_response(error):
        return web.json_response(
            {"ok": False, "error": str(error), "code": error.code},
            status=502 if error.code != "not_configured" else 409,
        )

    async def esphome_connection(self, request):
        self.require_admin_request(request)
        return web.json_response(self.public_device_builder_connection())

    async def test_esphome_connection(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        saved = self.registry.esphome_connection(include_token=True)
        try:
            mode = str(payload.get("mode") or saved.get("mode") or "local_ingress")
            if mode == "external":
                base_url = validate_esphome_base_url(payload.get("base_url") or saved.get("base_url"))
                token = saved.get("token", "") if payload.get("preserve_token") or "token" not in payload else str(payload.get("token") or "").strip()
                client = DeviceBuilderClient(
                    base_url, token, payload.get("username") or "",
                    payload.get("password") or "",
                )
            elif mode == "local_ingress":
                client = DeviceBuilderProtocol(HomeAssistantIngressTransport(self.ha))
            else:
                raise ValueError("Device Builder is set to manual mode")
            server_info, result, preferences = await client.test_connection()
            devices = self.public_esphome_devices(result)
        except (TypeError, ValueError) as error:
            raise web.HTTPBadRequest(text=str(error))
        except DeviceBuilderError as error:
            return self.device_builder_response(error)
        return web.json_response(
            {
                "ok": True,
                "server_info": {
                    key: server_info.get(key)
                    for key in (
                        "server_version", "esphome_version", "ha_addon",
                        "ha_ingress", "requires_auth",
                    )
                },
                "devices": devices,
                "device_count": len(devices),
                "api_compatible": True,
                "version_history_enabled": bool(
                    preferences.get("version_history_enabled", True)
                ),
                "mode": mode,
            }
        )

    async def save_esphome_connection(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        saved = self.registry.esphome_connection(include_token=True)
        try:
            mode = str(payload.get("mode") or ("external" if payload.get("base_url") else "local_ingress"))
            if mode == "local_ingress":
                client = DeviceBuilderProtocol(HomeAssistantIngressTransport(self.ha))
                server_info, result, preferences = await client.test_connection()
                devices = self.public_esphome_devices(result)
                connection = self.registry.set_esphome_connection_mode("local_ingress")
            elif mode == "external":
                base_url = validate_esphome_base_url(payload.get("base_url"))
                token = saved.get("token", "") if payload.get("preserve_token") else str(payload.get("token") or "").strip()
                client = DeviceBuilderClient(
                    base_url, token, payload.get("username") or "", payload.get("password") or ""
                )
                server_info, result, preferences = await client.test_connection()
                devices = self.public_esphome_devices(result)
                connection = self.registry.save_esphome_connection(
                    base_url, client.transport.token, server_info, len(devices), preferences,
                )
            elif mode == "manual":
                connection = self.registry.set_esphome_connection_mode("manual")
                devices = []
            else:
                raise ValueError("Invalid Device Builder connection mode")
            self.esphome_devices_cache = devices
        except (TypeError, ValueError) as error:
            raise web.HTTPBadRequest(text=str(error))
        except DeviceBuilderError as error:
            return self.device_builder_response(error)
        return web.json_response(
            {"ok": True, "connection": connection, "devices": devices}
        )

    async def delete_esphome_connection(self, request):
        self.require_admin_request(request)
        self.registry.clear_esphome_connection()
        self.esphome_devices_cache = []
        return web.json_response({"ok": True})

    async def start_local_device_builder(self, request):
        self.require_admin_request(request)
        return self.device_builder_response(DeviceBuilderError(
            "Start ESPHome using the Home Assistant browser administrator session", "session_required",
        ))

    async def list_esphome_devices(self, request):
        self.require_admin_request(request)
        try:
            devices = await self.device_builder_devices()
        except DeviceBuilderError as error:
            self.registry.mark_esphome_connection_error(error)
            return self.device_builder_response(error)
        return web.json_response({"ok": True, "devices": devices,
                                  "connection": self.public_device_builder_connection()})

    async def esphome_preview_data(self, payload):
        yaml = esphome_reader_config(payload)
        device_name = str(payload.get("device_name", "")).strip().lower()
        install_mode = str(payload.get("install_mode", "new")).strip().lower()
        configuration = esphome_configuration_for_device(
            device_name, payload.get("configuration")
        )
        client = self.device_builder_client()
        devices = await self.device_builder_devices(client)
        target = next(
            (item for item in devices if item["configuration"] == configuration),
            None,
        )
        same_name = next(
            (
                item for item in devices
                if item.get("name") == device_name
                and item["configuration"] != configuration
            ),
            None,
        )
        collision = None
        if install_mode == "new" and target:
            collision = "That Device Builder configuration already exists"
        elif install_mode == "existing" and not target:
            collision = "Select an existing Device Builder configuration"
        elif same_name:
            collision = (
                f"Device name {device_name} is already used by "
                f"{same_name['configuration']}"
            )
        elif target and target.get("name") and target["name"] != device_name:
            collision = (
                f"{configuration} belongs to Device Builder device "
                f"{target['name']}"
            )
        version_history_enabled = None
        config_sha256 = None
        if target and not collision:
            preferences = await client.command("config/get_preferences")
            if isinstance(preferences, dict):
                history = preferences.get("version_history")
                version_history_enabled = bool(
                    preferences.get("version_history_enabled")
                    or preferences.get("git_enabled")
                    or (isinstance(history, dict) and history.get("enabled"))
                )
            else:
                version_history_enabled = False
            if not version_history_enabled:
                collision = (
                    "Enable Device Builder version history before overwriting "
                    "an existing configuration"
                )
            else:
                # Bind confirmation to the file as it was at preview time.
                content = await self.read_builder_yaml(client, configuration)
                config_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        return {
            "yaml": yaml,
            "configuration": configuration,
            "config_sha256": config_sha256,
            "exists": bool(target),
            "existing_device": target,
            "collision": collision,
            "version_history_enabled": version_history_enabled,
            "firmware_version": READER_FIRMWARE_VERSION,
            "profile": str(payload.get("profile", "reader_only")),
        }

    def save_esphome_firmware_profile(self, payload, configuration=None):
        reader_id = str(payload.get("reader_id") or "").strip()
        if not reader_id:
            return None
        reader = self.registry.reader(reader_id)
        if not reader or reader["reader_type"] != "fingerprint":
            raise ValueError("Select a valid fingerprint reader")
        profile = str(payload.get("profile", "reader_only")).strip().lower()
        device_name = str(payload.get("device_name", "")).strip().lower()
        configuration = esphome_configuration_for_device(
            device_name, configuration or payload.get("configuration")
        )
        firmware_profile = {
            "reader_id": reader_id,
            "device_name": device_name,
            "friendly_name": str(payload.get("friendly_name", "")).strip(),
            "configuration": configuration,
            "hardware_profile": profile,
            "secret_keys": esphome_secret_keys(payload),
        }
        if profile == "display":
            firmware_profile["display_language"] = str(
                payload.get("display_language", "English")
            )
        else:
            firmware_profile["hardware"] = {
                key: str(payload.get(key, "")).strip()
                for key in ("board", "fingerprint_tx_pin", "fingerprint_rx_pin")
            }
        config = dict(reader.get("config") or {})
        config.update(
            esphome_configuration=configuration,
            device_name=firmware_profile["device_name"],
            hardware_profile=profile,
            firmware_secret_keys=firmware_profile["secret_keys"],
            firmware_profile=firmware_profile,
        )
        if profile == "display":
            config["display_language"] = firmware_profile["display_language"]
        else:
            config["firmware_config"] = firmware_profile["hardware"]
        self.registry.update_reader(
            reader_id, reader["name"], reader.get("door_id") or "",
            reader["enabled"], config,
        )
        return firmware_profile

    async def preview_esphome_config(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        try:
            preview = await self.esphome_preview_data(payload)
        except (AttributeError, TypeError, ValueError) as error:
            raise web.HTTPBadRequest(text=str(error))
        except DeviceBuilderError as error:
            return self.device_builder_response(error)
        return web.json_response(preview)

    async def save_esphome_environment_defaults(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        try:
            secret_keys = self.registry.set_esphome_secret_keys(payload)
        except (AttributeError, TypeError, ValueError) as error:
            raise web.HTTPBadRequest(text=str(error))
        return web.json_response({"ok": True, "secret_keys": secret_keys})

    async def generate_esphome_config(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        try:
            yaml = esphome_reader_config(payload)
            save_profile = payload.get("save_profile", False)
            if not isinstance(save_profile, bool):
                raise ValueError("save_profile must be a boolean")
            if save_profile and not str(payload.get("reader_id") or "").strip():
                raise ValueError("Select a valid fingerprint reader")
            secret_keys = esphome_secret_keys(payload)
            firmware_profile = (
                self.save_esphome_firmware_profile(payload) if save_profile else None
            )
        except (AttributeError, TypeError, ValueError) as error:
            raise web.HTTPBadRequest(text=str(error))
        return web.json_response(
            {
                "yaml": yaml,
                "firmware_version": READER_FIRMWARE_VERSION,
                "profile": str(payload.get("profile", "reader_only")),
                "secret_keys": secret_keys,
                "firmware_profile": firmware_profile,
            }
        )

    @staticmethod
    def remote_job_id(result):
        if isinstance(result, dict):
            result = result.get("job_id") if result.get("job_id") is not None else result.get("id")
        if type(result) in (str, int) and re.fullmatch(r"\S{1,1024}", str(result)):
            return str(result)
        raise DeviceBuilderError("Device Builder did not return a firmware job ID", "invalid_job")

    @staticmethod
    def builder_success(result):
        if not isinstance(result, Mapping):
            return False
        code = result.get("exit_code", 0)
        return (
            result.get("success") is True
            and type(code) is int and code == 0
            and str(result.get("status", "")).lower() not in {"failed", "error", "cancelled"}
        )

    @classmethod
    def check_firmware_result(cls, result):
        if isinstance(result, Mapping) and result.get("queued_update_armed") is True:
            return "deferred"
        if cls.builder_success(result):
            return "completed"
        if isinstance(result, Mapping) and (
            result.get("success") is False
            or str(result.get("status", "")).lower() in {"failed", "error", "cancelled"}
        ):
            raise DeviceBuilderError("Device Builder firmware job failed", "job_failed")
        raise DeviceBuilderError(
            "Could not confirm the job result. Check Device Builder before retrying.", "invalid_job"
        )

    async def follow_device_builder_operation(self, operation_id):
        operation = self.registry.firmware_operation(operation_id)
        if operation and operation["status"] in FIRMWARE_TERMINAL_STATUSES:
            return
        if not operation or not operation.get("remote_job_id"):
            if operation:
                self.registry.update_firmware_operation(
                    operation_id, status="failed", step="failed",
                    error="The remote Device Builder job ID is missing",
                    finished_at=now_iso(),
                )
            return
        logs = list(operation.get("logs") or [])
        rollback = getattr(self, "firmware_original_configs", {}).get(operation_id)
        upload_started = bool(operation.get("remote_tail_job_id")) or operation["status"] in {
            "uploading", "installing", "completed_waiting_for_device",
        }
        if operation.get("install") and str(operation.get("remote_job_id", "")).startswith("dashboard:run:"):
            # A lost legacy socket cannot prove whether the upload took place.
            upload_started = True

        async def record_event(event_name, data):
            nonlocal logs, upload_started
            name = str(event_name or "").lower()
            if isinstance(data, dict):
                line = data.get("line") or data.get("message") or data.get("text")
                progress = data.get("progress")
                remote_status = str(data.get("status") or "").lower()
            else:
                line = data if name in {
                    "line", "log", "output", "stdout", "stderr"
                } else None
                progress = None
                remote_status = ""
            changes = {}
            if line:
                new_lines = [
                    item.rstrip() for item in str(line).splitlines() if item.strip()
                ]
                logs = (logs + new_lines)[-80:]
                changes["logs"] = logs
            if type(progress) in (int, float) and 0 <= progress <= 100:
                changes["progress"] = int(progress)
            if remote_status in {"compiling", "installing", "uploading", "running"}:
                if remote_status in {"uploading", "installing"}:
                    upload_started = True
                if upload_started and remote_status in {"compiling", "running"}:
                    remote_status = "installing"
                changes.update(status=remote_status, step=remote_status)
            if changes:
                self.registry.update_firmware_operation(operation_id, **changes)

        try:
            client = self.device_builder_client()
            following_tail = bool(operation.get("remote_tail_job_id"))
            current_job_id = (
                operation.get("remote_tail_job_id")
                or operation["remote_job_id"]
            )
            current_step = "installing" if upload_started else "compiling"
            self.registry.update_firmware_operation(
                operation_id, status=current_step, step=current_step, error=None
            )
            result = await client.command(
                "firmware/follow_job",
                {"job_id": current_job_id},
                on_event=record_event,
                streaming=True,
            )
            outcome = self.check_firmware_result(result)
            if (operation["install"] and not following_tail and outcome != "deferred"
                    and result.get("install_completed") is not True):
                jobs = await client.command(
                    "firmware/get_jobs",
                    {"configuration": operation["configuration"]},
                )
                tails = [
                    item for item in (jobs if isinstance(jobs, list) else [])
                    if isinstance(item, dict)
                    and str(item.get("depends_on")) == operation["remote_job_id"]
                    and item.get("configuration", operation["configuration"]) == operation["configuration"]
                    and str(item.get("job_type", "upload")).lower() == "upload"
                ]
                tail_job_id = self.remote_job_id(tails[0]) if len(tails) == 1 else None
                if not tail_job_id or tail_job_id == current_job_id:
                    raise DeviceBuilderError(
                        "Could not identify a unique OTA job. Check Device Builder before retrying.",
                        "invalid_job",
                    )
                upload_started = True
                self.registry.update_firmware_operation(
                    operation_id, remote_tail_job_id=tail_job_id,
                    status="installing", step="installing",
                )
                tail_result = await client.command(
                    "firmware/follow_job",
                    {"job_id": tail_job_id},
                    on_event=record_event,
                    streaming=True,
                )
                outcome = self.check_firmware_result(tail_result)
            target_version = operation.get("target_version")
            if outcome == "deferred":
                # The reader may still be running its old image. Do not equate
                # an armed upload with a verified installation or replay it.
                self.registry.update_firmware_operation(
                    operation_id, status="queued_update_armed", step="queued_update_armed",
                    finished_at=now_iso(),
                )
                if operation.get("reader_id"):
                    self.audit_firmware_event(
                        "firmware_queued_update_armed", operation["reader_id"], operation["configuration"]
                    )
            elif target_version and operation.get("reader_id"):
                self.registry.update_firmware_operation(
                    operation_id, status="completed_waiting_for_device",
                    step="completed_waiting_for_device", progress=100,
                )
                verification = await self.verify_reader_firmware_version(
                    operation["reader_id"], target_version
                )
                self.registry.update_firmware_operation(
                    operation_id, status=verification, step=verification,
                    progress=100, finished_at=now_iso(),
                )
                if verification == "completed_verified":
                    self.audit_firmware_event(
                        "firmware_update_completed", operation["reader_id"], operation["configuration"]
                    )
                    self.audit_firmware_event(
                        "firmware_version_confirmed", operation["reader_id"], operation["configuration"]
                    )
            else:
                self.registry.update_firmware_operation(
                    operation_id, status="completed", step="completed",
                    progress=100, finished_at=now_iso(),
                )
            getattr(self, "firmware_original_configs", {}).pop(operation_id, None)
        except asyncio.CancelledError:
            raise
        except DeviceBuilderError as error:
            LOGGER.warning("Device Builder job %s failed: %s", operation_id, error.code)
            if error.code == "unavailable":
                self.registry.update_firmware_operation(
                    operation_id, status="installing" if upload_started else "queued", step="queued",
                    error=f"Waiting for Device Builder: {str(error)[:420]}",
                )
                await asyncio.sleep(15)
                if self.registry.firmware_operation(operation_id):
                    self.start_firmware_follow(operation_id)
                return
            recovery_note = ""
            if rollback and not upload_started and error.code == "job_failed":
                try:
                    client = self.device_builder_client()
                    restored = await self.restore_firmware_yaml(client, **rollback)
                except DeviceBuilderError as rollback_error:
                    restored = False
                    LOGGER.warning(
                        "Could not restore canonical YAML after failed job %s: %s",
                        operation_id, rollback_error.code,
                    )
                if not restored:
                    recovery_note = "Check the YAML in Device Builder before retrying. "
            status = "upload_failed" if upload_started else "compile_failed"
            if error.code != "job_failed":
                status = "failed"
            if operation.get("reader_id"):
                self.audit_firmware_event(
                    "firmware_" + status,
                    operation["reader_id"], operation["configuration"],
                )
            self.registry.update_firmware_operation(
                operation_id, status=status, step=status,
                error=(recovery_note + str(error))[:500], finished_at=now_iso(),
            )
            getattr(self, "firmware_original_configs", {}).pop(operation_id, None)

    async def verify_reader_firmware_version(self, reader_id, target_version, timeout_seconds=90):
        """Wait for Home Assistant to see the reader again and report the target version."""
        try:
            _, _, _, _, _ = self.reader_firmware_update_details(reader_id)
        except web.HTTPException:
            return "version_not_confirmed"
        reader = self.registry.reader(reader_id) or {}
        config = reader.get("config", {})
        device_entity = config.get("device_status_entity")
        deadline = asyncio.get_running_loop().time() + timeout_seconds
        saw_reconnect = False
        while asyncio.get_running_loop().time() < deadline:
            try:
                await self.ha.refresh_states()
            except Exception:
                await asyncio.sleep(2)
                continue
            version_entity = self.ha.reader_entity(
                reader_id, "firmware_version", required=False
            )
            if device_entity:
                device_state = self.ha.states.get(device_entity, {}).get("state")
                saw_reconnect = saw_reconnect or device_state in {"on", "available"}
            if version_entity:
                version = self.ha.states.get(version_entity, {}).get("state")
                if compare_semantic_versions(version, target_version) == 0:
                    return "completed_verified"
                if version not in {None, "", "unknown", "unavailable"}:
                    saw_reconnect = True
            await asyncio.sleep(2)
        return "version_not_confirmed" if saw_reconnect else "device_did_not_reconnect"

    def start_firmware_follow(self, operation_id):
        followers = getattr(self, "firmware_followers", None)
        if followers is None:
            self.firmware_followers = followers = {}
        current = followers.get(operation_id)
        if current and not current.done() and current is not asyncio.current_task():
            return current
        task = asyncio.create_task(
            self.follow_device_builder_operation(operation_id)
        )
        followers[operation_id] = task
        self.firmware_tasks.add(task)
        def finished(completed):
            self.firmware_tasks.discard(completed)
            if followers.get(operation_id) is completed:
                followers.pop(operation_id, None)
        task.add_done_callback(finished)
        return task

    async def build_esphome_firmware(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        try:
            preview = await self.esphome_preview_data(payload)
        except (AttributeError, TypeError, ValueError) as error:
            raise web.HTTPBadRequest(text=str(error))
        except DeviceBuilderError as error:
            return self.device_builder_response(error)
        if preview["collision"]:
            raise web.HTTPConflict(text=preview["collision"])
        if preview["exists"]:
            if payload.get("confirm_overwrite") is not True:
                raise web.HTTPConflict(text="Confirm the exact configuration overwrite first")
            if not preview.get("config_sha256") or preview["config_sha256"] != payload.get("expected_config_sha256"):
                raise web.HTTPConflict(text="The YAML changed. Preview the existing configuration again.")
        lock = self.firmware_update_lock(preview["configuration"])
        if lock.locked():
            raise web.HTTPConflict(text="A firmware operation is already being submitted for this configuration")
        async with lock:
            self.require_firmware_idle(preview["configuration"])
            reader_id = str(payload.get("reader_id") or "").strip()
            if reader_id:
                reader = self.registry.reader(reader_id)
                if not reader or reader["reader_type"] != "fingerprint":
                    raise web.HTTPBadRequest(text="Select a valid fingerprint reader")
            return await self.submit_esphome_build(payload, preview)

    async def submit_esphome_build(self, payload, preview):
        device_name = str(payload.get("device_name", "")).strip().lower()
        configuration = preview["configuration"]
        client = self.device_builder_client()
        try:
            if preview["exists"]:
                current = await self.require_builder_yaml(client, configuration, preview["config_sha256"])
                await self.replace_builder_yaml(client, configuration, current, preview["yaml"])
            else:
                if configuration != f"{device_name}.yaml":
                    raise web.HTTPConflict(
                        text="New devices must use the configuration name generated from the device name"
                    )
                await client.command(
                    "devices/create",
                    {
                        "name": device_name,
                        "file_content": preview["yaml"],
                        "overwrite": False,
                    },
                )
            install = bool(payload.get("install"))
            remote_result = await client.command(
                "firmware/install" if install else "firmware/compile",
                {
                    "configuration": configuration,
                    **({"port": "OTA"} if install else {}),
                },
            )
            remote_job_id = self.remote_job_id(remote_result)
        except DeviceBuilderError as error:
            self.registry.mark_esphome_connection_error(error)
            return self.device_builder_response(error)
        operation_id = secrets.token_urlsafe(9)
        operation = self.registry.create_firmware_operation(
            operation_id, configuration, install,
            str(payload.get("reader_id") or "").strip() or None,
            remote_job_id,
        )
        reader_id = operation.get("reader_id")
        if reader_id:
            self.save_esphome_firmware_profile(payload, configuration)
        self.start_firmware_follow(operation_id)
        return web.json_response(operation)

    @staticmethod
    def device_builder_config_content(result):
        if isinstance(result, str):
            return result
        if isinstance(result, Mapping):
            for key in ("content", "config", "yaml"):
                if isinstance(result.get(key), str):
                    return result[key]
        raise DeviceBuilderError("Device Builder did not return a canonical YAML", "incompatible_api")

    @staticmethod
    def device_builder_secret_names(result):
        if isinstance(result, Mapping):
            values = result.get("secrets", result.get("names", result))
            if isinstance(values, Mapping):
                return {str(key) for key in values}
            if isinstance(values, list):
                names = set()
                for value in values:
                    if isinstance(value, str):
                        names.add(value)
                    elif isinstance(value, Mapping) and value.get("name"):
                        names.add(str(value["name"]))
                return names
        if isinstance(result, list):
            return {str(value) for value in result if isinstance(value, str)}
        raise DeviceBuilderError("Device Builder returned invalid secret metadata", "incompatible_api")

    def reader_firmware_update_details(self, reader_id):
        reader = self.registry.reader(reader_id)
        if not reader or reader["reader_type"] != "fingerprint":
            raise web.HTTPNotFound(text="Fingerprint reader not found")
        config = reader.get("config", {})
        saved_profile = config.get("firmware_profile") or {}
        profile = saved_profile.get("hardware_profile") or config.get("hardware_profile") or "reader_only"
        if profile not in READER_FIRMWARE_FILES:
            raise web.HTTPConflict(text="Unsupported reader firmware profile")
        configuration = saved_profile.get("configuration") or config.get("esphome_configuration")
        if not configuration:
            raise web.HTTPConflict(text="Link this reader to its Device Builder configuration first")
        configuration = validate_esphome_configuration(configuration)
        version_entity = self.ha.reader_entity(reader_id, "firmware_version", required=False)
        installed = self.ha.states.get(version_entity, {}).get("state") if version_entity else None
        if installed in {None, "", "unknown", "unavailable"}:
            installed = None
        secret_keys = saved_profile.get("secret_keys") or config.get("firmware_secret_keys") or self.registry.esphome_secret_keys()
        return reader, str(profile), configuration, installed, esphome_secret_keys(secret_keys)

    async def read_builder_yaml(self, client, configuration):
        raw = await client.command("devices/get_config", {"configuration": configuration})
        return self.device_builder_config_content(raw)

    async def require_builder_yaml(self, client, configuration, expected_hash):
        content = await self.read_builder_yaml(client, configuration)
        if hashlib.sha256(content.encode("utf-8")).hexdigest() != expected_hash:
            raise web.HTTPConflict(text="The Device Builder YAML changed. Check it before retrying.")
        return content

    async def replace_builder_yaml(self, client, configuration, expected, replacement):
        # Native Device Builder compares under its file lock. Legacy Dashboard
        # has no conditional edit API, so retain the checks on both sides.
        try:
            await client.command("devices/update_config", {
                "configuration": configuration, "content": replacement,
                "expected": expected, "allow_wipe": False,
            })
        except DeviceBuilderError as error:
            # A precondition error can include an excerpt of the private YAML.
            if error.code == "precondition_failed":
                raise web.HTTPConflict(text="The Device Builder YAML changed. Check it before retrying.") from None
            raise
        await self.require_builder_yaml(
            client, configuration, hashlib.sha256(replacement.encode("utf-8")).hexdigest()
        )

    async def canonical_reader_firmware_preflight(self, reader_id):
        reader, profile, configuration, installed, secret_keys = self.reader_firmware_update_details(reader_id)
        client = self.device_builder_client()
        content = await self.read_builder_yaml(client, configuration)
        config_sha256 = hashlib.sha256(content.encode("utf-8")).hexdigest()
        package = patch_managed_firmware_ref(content, READER_FIRMWARE_REF, profile)
        ref_state = managed_ref_state(package["current_ref"])
        installed_state = firmware_version_state(installed)
        if ref_state == "custom_ref":
            update_state = "custom_ref"
        elif ref_state == "newer_than_supported" or installed_state == "newer_than_supported":
            update_state = "newer_than_supported"
        elif installed_state == "unknown":
            update_state = "unknown"
        elif ref_state == "managed_current" and installed_state == "up_to_date":
            update_state = "up_to_date"
        else:
            update_state = "update_available"
        warnings = []
        if ref_state == "managed_current" and installed_state == "update_available":
            warnings.append("The managed ref is current; Device Builder will recompile the canonical YAML")
        if installed_state == "unknown":
            warnings.append("The installed firmware version cannot be confirmed")
        return {
            "reader": reader,
            "profile": profile,
            "configuration": configuration,
            "installed_version": installed,
            "secret_keys": secret_keys,
            "content": content,
            "config_sha256": config_sha256,
            "current_ref": package["current_ref"],
            "target_ref": READER_FIRMWARE_REF,
            "target_version": READER_FIRMWARE_VERSION,
            "update_state": update_state,
            "changed_lines": package["changed_lines"] if package["current_ref"] != READER_FIRMWARE_REF else [],
            "patched_content": package["patched_content"],
            "ref_state": ref_state,
            "warnings": warnings,
        }

    @staticmethod
    def public_firmware_prepare(preflight):
        return {
            "reader_id": preflight["reader"]["id"],
            "configuration": preflight["configuration"],
            "installed_version": preflight["installed_version"],
            "current_ref": preflight["current_ref"],
            "target_version": preflight["target_version"],
            "target_ref": preflight["target_ref"],
            "config_sha256": preflight["config_sha256"],
            "update_state": preflight["update_state"],
            "changed_lines": preflight["changed_lines"],
            "warnings": preflight["warnings"],
        }

    async def ensure_reader_firmware_secrets(self, client, configuration, secret_keys):
        result = await client.command("config/get_secrets", {"configuration": configuration})
        available = self.device_builder_secret_names(result)
        missing = sorted(set(secret_keys.values()) - available)
        if missing:
            raise DeviceBuilderError(
                "Missing required secrets: " + ", ".join(missing), "missing_secrets"
            )

    def firmware_update_lock(self, configuration):
        lock = self.firmware_update_locks.get(configuration)
        if lock is None:
            lock = asyncio.Lock()
            self.firmware_update_locks[configuration] = lock
        return lock

    def require_firmware_idle(self, configuration):
        if self.registry.has_active_firmware_operation(configuration):
            raise web.HTTPConflict(text="A firmware operation is already running for this configuration")

    def audit_firmware_event(self, event_type, reader_id, configuration):
        self.registry.add_event(
            event_type, detail=f"reader={reader_id}; configuration={configuration}",
            source="firmware_update",
        )

    async def prepare_reader_firmware_update(self, request):
        self.require_admin_request(request)
        reader_id = str(request.match_info["reader_id"])
        try:
            preflight = await self.canonical_reader_firmware_preflight(reader_id)
        except (TypeError, ValueError) as error:
            raise web.HTTPConflict(text=str(error))
        except DeviceBuilderError as error:
            return self.device_builder_response(error)
        self.audit_firmware_event("firmware_update_prepared", reader_id, preflight["configuration"])
        return web.json_response(self.public_firmware_prepare(preflight))

    async def restore_firmware_yaml(self, client, configuration, original, reader_id, patched_hash):
        # A compilation can take minutes. Never replace an intervening manual edit.
        try:
            current = await self.read_builder_yaml(client, configuration)
            if current == original:
                self.audit_firmware_event("firmware_rollback_completed", reader_id, configuration)
                return True
            if hashlib.sha256(current.encode("utf-8")).hexdigest() != patched_hash:
                self.audit_firmware_event("firmware_rollback_skipped", reader_id, configuration)
                return False
            await self.replace_builder_yaml(client, configuration, current, original)
            self.audit_firmware_event("firmware_rollback_completed", reader_id, configuration)
            return True
        except (DeviceBuilderError, web.HTTPConflict):
            self.audit_firmware_event("firmware_rollback_failed", reader_id, configuration)
            return False

    async def apply_reader_firmware_update(self, request):
        self.require_admin_request(request)
        reader_id = str(request.match_info["reader_id"])
        payload = await request.json()
        expected_hash = str(payload.get("expected_config_sha256") or "")
        if not re.fullmatch(r"[a-f0-9]{64}", expected_hash):
            raise web.HTTPBadRequest(text="expected_config_sha256 is required")
        try:
            initial = await self.canonical_reader_firmware_preflight(reader_id)
        except (TypeError, ValueError) as error:
            raise web.HTTPConflict(text=str(error))
        except DeviceBuilderError as error:
            return self.device_builder_response(error)
        if initial["config_sha256"] != expected_hash:
            raise web.HTTPConflict(text="The canonical Device Builder YAML changed; prepare the update again")
        if payload.get("expected_configuration") != initial["configuration"]:
            raise web.HTTPConflict(text="Check the linked configuration and prepare the update again")
        if initial["update_state"] in {"custom_ref", "newer_than_supported"}:
            raise web.HTTPConflict(text="This reader uses a protected custom or newer firmware ref")
        lock = self.firmware_update_lock(initial["configuration"])
        if lock.locked():
            raise web.HTTPConflict(text="A firmware update is already running for this configuration")
        async with lock:
            self.require_firmware_idle(initial["configuration"])
            try:
                preflight = await self.canonical_reader_firmware_preflight(reader_id)
            except (TypeError, ValueError) as error:
                raise web.HTTPConflict(text=str(error))
            except DeviceBuilderError as error:
                return self.device_builder_response(error)
            if (preflight["config_sha256"] != expected_hash
                    or preflight["configuration"] != initial["configuration"]
                    or preflight["update_state"] in {"custom_ref", "newer_than_supported"}):
                raise web.HTTPConflict(text="The canonical Device Builder YAML changed; prepare the update again")
            client = self.device_builder_client()
            try:
                await self.ensure_reader_firmware_secrets(
                    client, preflight["configuration"], preflight["secret_keys"]
                )
                current = await self.require_builder_yaml(client, preflight["configuration"], expected_hash)
            except DeviceBuilderError as error:
                return self.device_builder_response(error)
            changed = preflight["current_ref"] != READER_FIRMWARE_REF
            target_hash = hashlib.sha256(preflight["patched_content"].encode("utf-8")).hexdigest() if changed else expected_hash
            rollback = {
                "configuration": preflight["configuration"], "original": preflight["content"],
                "reader_id": reader_id, "patched_hash": target_hash,
            }
            if changed:
                try:
                    await self.replace_builder_yaml(
                        client, preflight["configuration"], current, preflight["patched_content"]
                    )
                except DeviceBuilderError as error:
                    return self.device_builder_response(error)
            self.audit_firmware_event("firmware_update_started", reader_id, preflight["configuration"])
            try:
                validation = await client.command(
                    "devices/validate", {"configuration": preflight["configuration"]}
                )
                if not self.builder_success(validation):
                    raise DeviceBuilderError("Device Builder rejected the updated YAML", "validation_failed")
            except DeviceBuilderError as error:
                if changed and not await self.restore_firmware_yaml(client, **rollback):
                    error = DeviceBuilderError("Validation failed. Check the YAML in Device Builder before retrying.")
                self.audit_firmware_event("firmware_validation_failed", reader_id, preflight["configuration"])
                return web.json_response(
                    {"ok": False, "error": str(error), "code": "validation_failed"}, status=422
                )
            try:
                await self.require_builder_yaml(client, preflight["configuration"], target_hash)
            except DeviceBuilderError as error:
                return self.device_builder_response(error)
            try:
                remote_result = await client.command(
                    "firmware/install", {"configuration": preflight["configuration"], "port": "OTA"}
                )
                remote_job_id = self.remote_job_id(remote_result)
            except DeviceBuilderError:
                # The command may have reached Device Builder even if its reply
                # never arrived. Do not retry it or change the file underneath it.
                self.audit_firmware_event("firmware_install_unconfirmed", reader_id, preflight["configuration"])
                return self.device_builder_response(DeviceBuilderError(
                    "Installation could not be confirmed. Check Device Builder before retrying.",
                    "install_unconfirmed",
                ))
            operation_id = secrets.token_urlsafe(9)
            operation = self.registry.create_firmware_operation(
                operation_id, preflight["configuration"], True, reader_id, remote_job_id,
                READER_FIRMWARE_VERSION, "managed_update",
            )
            if changed:
                self.firmware_original_configs[operation_id] = rollback
            self.start_firmware_follow(operation_id)
            return web.json_response(operation)

    async def update_reader_firmware(self, request):
        self.require_admin_request(request)
        raise web.HTTPGone(
            text="Prepare the firmware update first; this endpoint no longer replaces canonical YAML files"
        )

    async def firmware_job(self, request):
        self.require_admin_request(request)
        job = self.registry.firmware_operation(str(request.match_info["job_id"]))
        if not job:
            raise web.HTTPNotFound(text="Firmware job not found")
        return web.json_response(job)

    async def create_reader(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        reader_id = re.sub(
            r"[^a-z0-9_]+", "_", normalized(payload.get("id", "")).replace(" ", "_")
        )
        name = str(payload.get("name", "")).strip()[:50]
        reader_type = str(payload.get("reader_type", ""))
        door_id = str(payload.get("door_id", ""))
        config = payload.get("config", {})
        if not reader_id or not name or not isinstance(config, dict):
            raise web.HTTPBadRequest(text="Invalid reader data")
        self.validate_reader_config(reader_type, config)
        try:
            self.registry.create_reader(
                reader_id, name, reader_type, door_id, config,
                bool(payload.get("enabled", True)),
            )
        except (ValueError, sqlite3.IntegrityError) as error:
            raise web.HTTPConflict(text=str(error))
        await self.ha.sync_reader_door(reader_id)
        return web.json_response({"ok": True, "reader_id": reader_id})

    def validate_reader_config(self, reader_type, config):
        if not isinstance(config, dict):
            raise web.HTTPBadRequest(text="Reader configuration must be an object")
        for key, value in config.items():
            if key.endswith("_entity") and not isinstance(value, str):
                raise web.HTTPBadRequest(text=f"{key} must be an entity ID string")
        required = (
            ("transaction_entity", "code_entity", "action_entity")
            if reader_type == "keypad"
            else (
                "slot_entity", "enroll_entity", "cancel_entity", "delete_entity",
                "name_registry_entity", "access_event_entity", "management_event_entity",
            )
        )
        missing = [key for key in required if not str(config.get(key, "")).strip()]
        if missing:
            raise web.HTTPBadRequest(
                text=f"Missing reader entities: {', '.join(missing)}"
            )
        optional = (
            ("assigned_door_entity", "display_event_entity", "firmware_version_entity", "display_language_entity")
            if reader_type == "fingerprint"
            else ()
        )
        configured = tuple(required) + tuple(
            key for key in optional if str(config.get(key, "")).strip()
        )
        unknown = [
            config[key] for key in configured
            if config.get(key) not in self.ha.states
        ]
        if unknown:
            raise web.HTTPBadRequest(
                text=f"Home Assistant entities not found: {', '.join(unknown)}"
            )
        if reader_type == "keypad":
            action_map = config.get("action_map", {})
            if not isinstance(action_map, dict):
                raise web.HTTPBadRequest(text="Keypad action mapping must be an object")
            keypad_actions = {"open", "unlock", "lock"}
            invalid_actions = sorted({
                str(action).strip().lower() for action in action_map.values()
                if str(action).strip().lower() not in keypad_actions
            })
            if invalid_actions:
                raise web.HTTPBadRequest(
                    text=f"Invalid keypad door actions: {', '.join(invalid_actions)}"
                )
        elif any(
            config.get(key) and not str(config[key]).startswith("text.")
            for key in ("assigned_door_entity", "display_event_entity")
        ):
            raise web.HTTPBadRequest(
                text="Display event and assigned door entities must use the text domain"
            )
        if config.get("display_language_entity") and not str(
            config["display_language_entity"]
        ).startswith("select."):
            raise web.HTTPBadRequest(text="Display language entity must use the select domain")


    async def update_reader(self, request):
        self.require_admin_request(request)
        reader_id = str(request.match_info["reader_id"])
        payload = await request.json()
        reader = self.registry.reader(reader_id)
        if not reader:
            raise web.HTTPNotFound(text="Reader not found")
        try:
            new_config = payload.get("config") if "config" in payload else None
            if "config" in payload and not isinstance(new_config, dict):
                raise web.HTTPBadRequest(text="Reader configuration must be an object")
            if new_config is not None:
                self.validate_reader_config(reader["reader_type"], new_config)
            self.registry.update_reader(
                reader_id,
                str(payload.get("name", reader["name"])).strip()[:50],
                str(payload.get("door_id", reader.get("door_id") or "")),
                bool(payload.get("enabled", reader["enabled"])),
                new_config,
            )
        except ValueError as error:
            raise web.HTTPBadRequest(text=str(error))
        await self.ha.sync_reader_door(reader_id)
        return web.json_response({"ok": True})
    async def set_reader_display_language(self, request):
        self.require_admin_request(request)
        reader_id = str(request.match_info["reader_id"])
        reader = self.registry.reader(reader_id)
        if not reader or reader["reader_type"] != "fingerprint":
            raise web.HTTPNotFound(text="Fingerprint reader not found")
        entity_id = self.ha.reader_entity(reader_id, "display_language", required=False)
        if not entity_id:
            raise web.HTTPConflict(
                text="This reader has no display language entity configured"
            )
        language = str((await request.json()).get("language", "")).strip().lower()
        option = {"en": "English", "es": "Español"}.get(language)
        if not option:
            raise web.HTTPBadRequest(text="Unsupported display language")
        await self.ha.call_service(
            "select", "select_option",
            {"entity_id": entity_id, "option": option},
        )
        self.registry.add_event(
            "reader_display_language_changed",
            detail=f"{reader_id} · {option}",
            source="access_manager",
        )
        return web.json_response({"ok": True, "language": language})


    @staticmethod
    def auto_lock_automation_id(door_id):
        return f"{AUTOMATION_ID_PREFIX}auto_lock_{door_id}"

    @staticmethod
    def door_open_automation_id(door_id):
        return f"{AUTOMATION_ID_PREFIX}door_open_{door_id}"

    @staticmethod
    def denied_access_automation_id(door_id):
        return f"{AUTOMATION_ID_PREFIX}denied_access_{door_id}"

    @staticmethod
    def owned_automation_config(config, expected_id):
        if not isinstance(config, dict):
            return False
        config_id = str(config.get("id") or expected_id)
        return (
            config_id == expected_id
            and str(config.get("alias", "")).startswith(AUTOMATION_ALIAS_PREFIX)
            and str(config.get("description", "")).startswith(
                AUTOMATION_DESCRIPTION_MARKER
            )
        )

    @staticmethod
    def build_auto_lock_config(
        door, config_id, delay_minutes, door_sensor_entity=""
    ):
        if door_sensor_entity:
            return {
                "id": config_id,
                "alias": (
                    f"{AUTOMATION_ALIAS_PREFIX} Auto-lock {door['name']} "
                    f"after it closes for {delay_minutes} minutes"
                ),
                "description": (
                    f"{AUTOMATION_DESCRIPTION_MARKER} "
                    f"Auto-lock for Access Manager door {door['id']}."
                ),
                "triggers": [
                    {
                        "trigger": "door.closed",
                        "target": {"entity_id": door_sensor_entity},
                        "options": {},
                    }
                ],
                "conditions": [],
                "actions": [
                    {
                        "delay": {
                            "hours": delay_minutes // 60,
                            "minutes": delay_minutes % 60,
                            "seconds": 0,
                            "milliseconds": 0,
                        }
                    },
                    {
                        "if": [
                            {
                                "condition": "lock.is_unlocked",
                                "target": {"entity_id": [door["entity_id"]]},
                                "options": {},
                            },
                            {
                                "condition": "door.is_closed",
                                "target": {"entity_id": door_sensor_entity},
                                "options": {},
                            },
                        ],
                        "then": [
                            {
                                "action": "lock.lock",
                                "target": {"entity_id": door["entity_id"]},
                            }
                        ],
                    },
                ],
                "mode": "restart",
            }
        return {
            "id": config_id,
            "alias": (
                f"{AUTOMATION_ALIAS_PREFIX} Auto-lock {door['name']} "
                f"after {delay_minutes} minutes"
            ),
            "description": (
                f"{AUTOMATION_DESCRIPTION_MARKER} "
                f"Auto-lock for Access Manager door {door['id']}."
            ),
            "triggers": [
                {
                    "trigger": "state",
                    "entity_id": door["entity_id"],
                    "to": "unlocked",
                    "for": {
                        "hours": delay_minutes // 60,
                        "minutes": delay_minutes % 60,
                        "seconds": 0,
                    },
                }
            ],
            "conditions": [
                {
                    "condition": "state",
                    "entity_id": door["entity_id"],
                    "state": "unlocked",
                }
            ],
            "actions": [
                {
                    "action": "lock.lock",
                    "target": {"entity_id": door["entity_id"]},
                }
            ],
            "mode": "restart",
        }

    @staticmethod
    def notification_action(title, message, notification_entity=""):
        if notification_entity:
            return {
                "action": "notify.send_message",
                "target": {"entity_id": notification_entity},
                "data": {"message": message},
            }
        return {
            "action": "notify.persistent_notification",
            "data": {"title": title, "message": message},
        }

    @classmethod
    def build_door_open_config(
        cls, door, config_id, delay_minutes, door_sensor_entity,
        notification_entity="",
    ):
        return {
            "id": config_id,
            "alias": (
                f"{AUTOMATION_ALIAS_PREFIX} Door open alert for {door['name']} "
                f"after {delay_minutes} minutes"
            ),
            "description": (
                f"{AUTOMATION_DESCRIPTION_MARKER} "
                f"Door-open alert for Access Manager door {door['id']}."
            ),
            "triggers": [
                {
                    "trigger": "state",
                    "entity_id": door_sensor_entity,
                    "to": "on",
                    "for": {
                        "hours": delay_minutes // 60,
                        "minutes": delay_minutes % 60,
                        "seconds": 0,
                    },
                }
            ],
            "conditions": [
                {
                    "condition": "state",
                    "entity_id": door_sensor_entity,
                    "state": "on",
                }
            ],
            "actions": [
                cls.notification_action(
                    "Door left open",
                    (
                        f"{door['name']} has remained open for "
                        f"{delay_minutes} minutes."
                    ),
                    notification_entity,
                )
            ],
            "mode": "single",
        }

    @staticmethod
    def denied_event_trigger(door_id):
        return {
            "trigger": "event",
            "event_type": "access_manager_credential",
            "event_data": {"door_id": door_id, "authorized": False},
        }

    @classmethod
    def build_denied_access_config(
        cls, door, config_id, attempt_threshold, window_minutes,
        notification_entity="",
    ):
        trigger = cls.denied_event_trigger(door["id"])
        actions = []
        if attempt_threshold > 1:
            actions.append(
                {
                    "wait_for_trigger": [dict(trigger)],
                    "timeout": {
                        "hours": window_minutes // 60,
                        "minutes": window_minutes % 60,
                        "seconds": 0,
                    },
                    "continue_on_timeout": False,
                }
            )
        if attempt_threshold > 2:
            actions.append(
                {
                    "repeat": {
                        "count": attempt_threshold - 2,
                        "sequence": [
                            {
                                "wait_for_trigger": [dict(trigger)],
                                "timeout": "{{ wait.remaining }}",
                                "continue_on_timeout": False,
                            }
                        ],
                    }
                }
            )
        noun = "attempt" if attempt_threshold == 1 else "attempts"
        actions.append(
            cls.notification_action(
                "Denied access alert",
                (
                    f"Access Manager detected {attempt_threshold} denied access {noun} "
                    f"at {door['name']} within {window_minutes} minutes."
                ),
                notification_entity,
            )
        )
        return {
            "id": config_id,
            "alias": (
                f"{AUTOMATION_ALIAS_PREFIX} Denied access alert for {door['name']}"
            ),
            "description": (
                f"{AUTOMATION_DESCRIPTION_MARKER} "
                f"Denied-access alert for Access Manager door {door['id']}."
            ),
            "triggers": [trigger],
            "conditions": [],
            "actions": actions,
            # While the first run waits for the configured threshold, subsequent
            # denied events are consumed by wait_for_trigger instead of starting
            # overlapping counters.
            "mode": "single",
            "max_exceeded": "silent",
        }

    async def resolve_automation_entity(self, config_id):
        for _attempt in range(4):
            await self.ha.refresh_states()
            entity_id = self.ha.automation_entity_id(config_id)
            if entity_id:
                return entity_id
            await asyncio.sleep(0.25)
        return None

    def automation_door(self, door_id):
        door = next(
            (item for item in self.registry.doors() if item["id"] == door_id), None
        )
        if not door:
            raise web.HTTPNotFound(text="Door not found")
        return door

    def automation_notification_entity(self, payload):
        entity_id = str(payload.get("notification_entity", "")).strip()
        if not self.ha.is_notification_entity(entity_id):
            raise web.HTTPBadRequest(
                text="Select an available Home Assistant notification entity"
            )
        return entity_id

    async def persist_managed_automation(
        self, automation_type, door, config_id, enabled, config, stored_config,
        event_detail,
    ):
        local = self.registry.managed_automation(config_id)
        current = await self.ha.automation_config(config_id)
        if not local and current:
            raise web.HTTPConflict(
                text="That Home Assistant automation ID already exists outside Access Manager"
            )
        if local and (
            local["ha_config_id"] != config_id
            or local["automation_type"] != automation_type
            or local["door_id"] != door["id"]
        ):
            raise web.HTTPConflict(text="The managed automation identity does not match")
        if current and not self.owned_automation_config(current, config_id):
            raise web.HTTPConflict(
                text="The Home Assistant automation is no longer owned by Access Manager"
            )
        await self.ha.save_automation_config(config_id, config)
        self.registry.upsert_managed_automation(
            config_id, automation_type, door["id"], config_id, enabled,
            stored_config,
        )
        entity_id = await self.resolve_automation_entity(config_id)
        if not entity_id:
            raise web.HTTPBadGateway(
                text="Home Assistant saved the automation but did not expose its entity"
            )
        await self.ha.call_service(
            "automation", "turn_on" if enabled else "turn_off",
            {"entity_id": entity_id},
        )
        self.registry.add_event("automation_saved", detail=event_detail)
        return web.json_response(
            {"ok": True, "automation_id": config_id, "entity_id": entity_id}
        )

    async def save_auto_lock_automation(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        door_id = str(payload.get("door_id", "")).strip()
        try:
            delay_minutes = int(payload.get("delay_minutes"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Select a valid auto-lock delay")
        if delay_minutes not in AUTO_LOCK_DELAYS:
            raise web.HTTPBadRequest(text="Select a supported auto-lock delay")
        door_sensor_entity = str(payload.get("door_sensor_entity", "")).strip()
        if door_sensor_entity and not self.ha.is_door_sensor(door_sensor_entity):
            raise web.HTTPBadRequest(
                text="Select an available binary sensor with the door device class"
            )
        enabled = bool(payload.get("enabled", True))
        door = self.automation_door(door_id)
        if not str(door.get("entity_id", "")).startswith("lock."):
            raise web.HTTPBadRequest(
                text="Native auto-lock is available only for Home Assistant lock entities"
            )
        if "lock" not in self.ha.door_actions(door["entity_id"]):
            raise web.HTTPBadRequest(text="This entity does not support locking")
        config_id = self.auto_lock_automation_id(door_id)
        config = self.build_auto_lock_config(
            door, config_id, delay_minutes, door_sensor_entity
        )
        response = await self.persist_managed_automation(
            "auto_lock", door, config_id, enabled, config,
            {
                "delay_minutes": delay_minutes,
                "door_sensor_entity": door_sensor_entity,
            },
            f"{door['name']} · auto-lock · {delay_minutes} min",
        )
        if door_sensor_entity:
            self.registry.set_door_sensor(door["id"], door_sensor_entity)
        return response

    async def save_door_open_automation(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        door_id = str(payload.get("door_id", "")).strip()
        try:
            delay_minutes = int(payload.get("delay_minutes"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Select a valid door-open delay")
        if delay_minutes not in DOOR_OPEN_DELAYS:
            raise web.HTTPBadRequest(text="Select a supported door-open delay")
        door_sensor_entity = str(payload.get("door_sensor_entity", "")).strip()
        if not self.ha.is_door_sensor(door_sensor_entity):
            raise web.HTTPBadRequest(
                text="Select an available binary sensor with the door device class"
            )
        notification_entity = self.automation_notification_entity(payload)
        enabled = bool(payload.get("enabled", True))
        door = self.automation_door(door_id)
        config_id = self.door_open_automation_id(door_id)
        config = self.build_door_open_config(
            door, config_id, delay_minutes, door_sensor_entity,
            notification_entity,
        )
        response = await self.persist_managed_automation(
            "door_open", door, config_id, enabled, config,
            {
                "delay_minutes": delay_minutes,
                "door_sensor_entity": door_sensor_entity,
                "notification_entity": notification_entity,
            },
            f"{door['name']} · door-open alert · {delay_minutes} min",
        )
        self.registry.set_door_sensor(door["id"], door_sensor_entity)
        return response

    async def save_denied_access_automation(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        door_id = str(payload.get("door_id", "")).strip()
        try:
            attempt_threshold = int(payload.get("attempt_threshold"))
            window_minutes = int(payload.get("window_minutes"))
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(text="Select a valid denied-attempt threshold")
        if attempt_threshold not in DENIED_ATTEMPT_THRESHOLDS:
            raise web.HTTPBadRequest(text="Select a supported attempt threshold")
        if window_minutes not in DENIED_ATTEMPT_WINDOWS:
            raise web.HTTPBadRequest(text="Select a supported attempt window")
        notification_entity = self.automation_notification_entity(payload)
        enabled = bool(payload.get("enabled", True))
        door = self.automation_door(door_id)
        config_id = self.denied_access_automation_id(door_id)
        config = self.build_denied_access_config(
            door, config_id, attempt_threshold, window_minutes,
            notification_entity,
        )
        return await self.persist_managed_automation(
            "denied_access", door, config_id, enabled, config,
            {
                "attempt_threshold": attempt_threshold,
                "window_minutes": window_minutes,
                "notification_entity": notification_entity,
            },
            (
                f"{door['name']} · denied-access alert · "
                f"{attempt_threshold}/{window_minutes} min"
            ),
        )

    async def delete_managed_automation(self, request):
        self.require_admin_request(request)
        automation_id = str(request.match_info["automation_id"])
        local = self.registry.managed_automation(automation_id)
        if not local:
            raise web.HTTPNotFound(text="Managed automation not found")
        current = await self.ha.automation_config(local["ha_config_id"])
        if current and not self.owned_automation_config(
            current, local["ha_config_id"]
        ):
            raise web.HTTPConflict(
                text="Refusing to delete an automation not owned by Access Manager"
            )
        if current:
            await self.ha.delete_automation_config(local["ha_config_id"])
        self.registry.delete_managed_automation(automation_id)
        self.registry.add_event(
            "automation_deleted",
            detail=f"{local['door_id']} · {local['automation_type']}",
        )
        return web.json_response({"ok": True})

    async def activity(self, request):
        self.require_admin_request(request)
        try:
            query = ActivityQuery(await request.json(), self.registry.activity_cutoff())
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid activity filters") from None
        export = request.match_info["format"] == "export"
        result = await asyncio.to_thread(query.run, self.registry.path, export)
        if export:
            return web.Response(
                body=result, content_type="text/csv", charset="utf-8",
                headers={"Content-Disposition": 'attachment; filename="access-manager-activity.csv"'},
            )
        return web.json_response(result)

    async def set_log_retention(self, request):
        self.require_admin_request(request)
        payload = await request.json()
        if "expected_days" in payload:
            expected = payload["expected_days"]
            if type(expected) is not int or expected not in LOG_RETENTION_DAYS:
                raise web.HTTPBadRequest(text="Invalid previous log retention period")
            if expected != self.registry.log_retention_days():
                raise web.HTTPConflict(text="Log retention changed. Refresh and try again.")
        days = payload.get("days")
        if type(days) is not int or days not in LOG_RETENTION_DAYS:
            raise web.HTTPBadRequest(text="Unsupported log retention period")
        if (days < self.registry.log_retention_days() and payload.get("acknowledge") is not True
                and self.registry.connection.execute(
                    "SELECT 1 FROM events WHERE occurred_at < ? LIMIT 1",
                    (self.registry.activity_cutoff(days),),
                ).fetchone()):
            raise web.HTTPConflict(text="Confirm deletion of older activity records")
        self.registry.set_log_retention_days(days)
        return web.json_response(
            {"ok": True, "days": self.registry.log_retention_days()}
        )

    def application(self):
        app = web.Application(
            client_max_size=32 * 1024,
            middlewares=[self.ingress_authentication, self.device_builder_ingress_context],
        )
        app.router.add_get("/", self.index)
        app.router.add_static("/assets/", ASSETS_PATH, show_index=False)
        app.router.add_get("/health", self.health)
        app.router.add_get("/api/state", self.state)
        app.router.add_post("/api/activity/{format:search|export}", self.activity)
        app.router.add_post("/api/users/enroll", self.enroll)
        app.router.add_post("/api/users/import", self.import_existing)
        app.router.add_put("/api/users/{slot}", self.rename)
        app.router.add_delete("/api/users/{slot}", self.delete)
        app.router.add_post("/api/enrollment/cancel", self.cancel)
        app.router.add_post("/api/people", self.create_person)
        app.router.add_put("/api/people/{person_id}", self.rename_person)
        app.router.add_put("/api/people/{person_id}/ha-person", self.link_ha_person)
        app.router.add_delete(
            "/api/people/{person_id}/ha-person",
            self.unlink_ha_person,
        )
        app.router.add_get(
            "/api/people/{person_id}/deletion-preview",
            self.person_deletion_preview,
        )
        app.router.add_delete(
            "/api/people/{person_id}", self.delete_person
        )
        app.router.add_post(
            "/api/people/{person_id}/create-ha-person",
            self.create_ha_person_for_local,
        )
        app.router.add_post("/api/keypad/capture", self.start_keypad_capture)
        app.router.add_post(
            "/api/keypad/shared-capture", self.start_shared_keypad_capture
        )
        app.router.add_post(
            "/api/keypad/credentials", self.create_keypad_credential
        )
        app.router.add_post(
            "/api/keypad/shared-credentials", self.create_shared_keypad_credential
        )
        app.router.add_delete("/api/keypad/capture/{reader_id}", self.cancel_keypad_capture)
        app.router.add_post(
            "/api/keypads/{reader_id}/action-learning",
            self.start_keypad_action_learning,
        )
        app.router.add_delete(
            "/api/keypads/{reader_id}/action-learning",
            self.cancel_keypad_action_learning,
        )
        app.router.add_delete(
            "/api/keypad/credentials/{credential_id}", self.delete_keypad_credential
        )
        app.router.add_post(
            "/api/keypad/credentials/{credential_id}/reveal",
            self.reveal_keypad_credential,
        )
        app.router.add_delete(
            "/api/keypad/shared-credentials/{credential_id}",
            self.delete_shared_keypad_credential,
        )
        app.router.add_post(
            "/api/keypad/shared-credentials/{credential_id}/reveal",
            self.reveal_shared_keypad_credential,
        )
        app.router.add_post("/api/doors", self.create_door)
        app.router.add_put("/api/doors/{door_id}", self.update_door)
        app.router.add_post("/api/doors/{door_id}/test", self.test_door_action)
        app.router.add_put("/api/mobile-nfc/tags", self.save_mobile_nfc_tag)
        app.router.add_delete(
            "/api/mobile-nfc/tags/{tag_id}", self.delete_mobile_nfc_tag
        )
        app.router.add_put(
            "/api/mobile-nfc/permissions", self.set_mobile_nfc_permission
        )
        app.router.add_post(
            "/api/esphome/config", self.generate_esphome_config
        )
        app.router.add_put(
            "/api/settings/esphome-defaults",
            self.save_esphome_environment_defaults,
        )
        app.router.add_get(
            "/api/esphome/connection", self.esphome_connection
        )
        app.router.add_put(
            "/api/esphome/connection", self.save_esphome_connection
        )
        app.router.add_delete(
            "/api/esphome/connection", self.delete_esphome_connection
        )
        app.router.add_post(
            "/api/esphome/connection/test", self.test_esphome_connection
        )
        app.router.add_post(
            "/api/esphome/local/start", self.start_local_device_builder
        )
        app.router.add_get(
            "/api/esphome/devices", self.list_esphome_devices
        )
        app.router.add_post(
            "/api/esphome/preview", self.preview_esphome_config
        )
        app.router.add_post("/api/esphome/build", self.build_esphome_firmware)
        app.router.add_get("/api/esphome/jobs/{job_id}", self.firmware_job)
        app.router.add_post(
            "/api/readers/{reader_id}/firmware/prepare", self.prepare_reader_firmware_update
        )
        app.router.add_post(
            "/api/readers/{reader_id}/firmware/apply", self.apply_reader_firmware_update
        )
        app.router.add_post(
            "/api/readers/{reader_id}/firmware/update", self.update_reader_firmware)
        app.router.add_post("/api/readers", self.create_reader)
        app.router.add_put("/api/readers/{reader_id}", self.update_reader)
        app.router.add_put(
            "/api/readers/{reader_id}/display-language", self.set_reader_display_language
        )
        app.router.add_put("/api/automations/auto-lock", self.save_auto_lock_automation)
        app.router.add_put(
            "/api/automations/door-open", self.save_door_open_automation
        )
        app.router.add_put(
            "/api/automations/denied-access", self.save_denied_access_automation
        )
        app.router.add_delete(
            "/api/automations/{automation_id}", self.delete_managed_automation
        )
        app.router.add_put("/api/settings/log-retention", self.set_log_retention)
        app.router.add_put("/api/settings/privacy", self.set_privacy_mode)
        app.on_startup.append(self.startup)
        app.on_cleanup.append(self.cleanup)
        return app


if __name__ == "__main__":
    admin = FingerprintAdmin()
    LOGGER.info(
        "Starting Access Manager %s with %s logging and privacy mode %s",
        APP_VERSION, LOG_LEVEL,
        "enabled" if admin.registry.privacy_mode() else "disabled",
    )
    # Home Assistant Ingress reaches this process over the private app network;
    # config.yaml deliberately exposes no host port.
    web.run_app(
        admin.application(),
        host="0.0.0.0",  # nosec B104
        port=PORT,
        access_log=None,
    )
