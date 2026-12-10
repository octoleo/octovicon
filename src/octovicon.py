#!/usr/bin/python3
"""OctoViCon: read Victron GX telemetry and write Conky and JSON dashboards."""

from __future__ import annotations

import argparse
import getpass
import hashlib
import ipaddress
import math
import json
import os
import re
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
import octovicon_tls

from http.cookiejar import CookieJar
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

try:
    import paho.mqtt.client as mqtt
except ImportError:
    mqtt = None  # type: ignore[assignment]

APP_NAME = "octovicon"
SOURCE_DIR = Path(__file__).resolve().parent
VERSION = next(p for p in (SOURCE_DIR / "VERSION", SOURCE_DIR.parent / "VERSION") if p.is_file()).read_text().strip()
SESSION_COOKIE = "VENUS_SESSION_ID"
MQTT_PORT = 443
MQTT_PATH = "/websocket-mqtt"
KEEPALIVE_SECONDS = 30
DEFAULT_WRITE_INTERVAL = 1.0
SCHEMA_VERSION = 3


SYSTEM_STATE = {
    0: "Off",
    1: "Low power",
    2: "VE.Bus fault condition",
    3: "Bulk charging",
    4: "Absorption charging",
    5: "Float charging",
    6: "Storage mode",
    7: "Equalisation charging",
    8: "Passthru",
    9: "Inverting",
    10: "Assisting",
    252: "External control",
    256: "Discharging",
    257: "Sustain",
}

AC_SOURCE = {
    0: "not available",
    1: "grid",
    2: "generator",
    3: "shore",
    240: "inverting",
}

CHARGER_STATE = {
    0: "Off",
    1: "Low power",
    2: "Fault",
    3: "Bulk",
    4: "Absorption",
    5: "Float",
    6: "Storage",
    7: "Equalize",
    11: "Other Hub-1",
    245: "Wake-up",
    252: "External control",
}

PV_INVERTER_STATUS = {
    0: "Startup",
    1: "Startup",
    2: "Startup",
    3: "Startup",
    4: "Startup",
    5: "Startup",
    6: "Startup",
    7: "Running",
    8: "Standby",
    9: "Boot loading",
    10: "Error",
    11: "Running MPPT",
    12: "Running throttled",
}

ALARM_STATE = {
    0: "OK",
    1: "Warning",
    2: "Alarm",
}

BATTERY_LIFE_STATE = {
    0: "Disabled",
    1: "Restarting",
    2: "Self-consumption",
    3: "Self-consumption",
    4: "Self-consumption",
    5: "Discharge disabled",
    6: "Force charge",
    7: "Sustain",
    8: "Low SOC recharge",
    9: "Keep batteries charged",
    10: "Optimized with BatteryLife",
}


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def log(message: str) -> None:
    print(f"[{utc_now()}] {message}", file=sys.stderr, flush=True)


def fatal(message: str, code: int = 1) -> None:
    print(f"Fatal error: {message}", file=sys.stderr)
    sys.exit(code)


def expand(path: str) -> Path:
    return Path(os.path.expanduser(path)).resolve()


def atomic_write_text(path: Path, text: str, mode: int = 0o644) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fchmod(handle.fileno(), mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def atomic_write_json(path: Path, data: Any, compact: bool = False, mode: int = 0o644) -> None:
    if compact:
        text = json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n"
    else:
        text = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    atomic_write_text(path, text, mode)


def load_json(path: Path) -> Dict[str, Any]:
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as exc:
        log(f"Could not read JSON file {path}: {exc}")
        return {}


def save_private_json(path: Path, data: Dict[str, Any]) -> None:
    atomic_write_json(path, data, mode=0o600)


def normalize_json_value(value: Any) -> Any:
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    if isinstance(value, list):
        return [normalize_json_value(item) for item in value]
    if isinstance(value, tuple):
        return [normalize_json_value(item) for item in value]
    if isinstance(value, dict):
        return {str(key): normalize_json_value(item) for key, item in value.items()}
    return str(value)


def as_number(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool):
        return float(value)
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def int_or_none(value: Any) -> Optional[int]:
    number = as_number(value)
    if number is None:
        return None
    return int(number)


def clean_number(value: Any, digits: int = 3) -> Any:
    number = as_number(value)
    if number is None:
        return value
    if number.is_integer():
        return int(number)
    return round(number, digits)


def first_value(values: Dict[str, Any], paths: Iterable[str]) -> Any:
    for path in paths:
        if path in values and values[path] is not None:
            return values[path]
    return None


def first_number(values: Dict[str, Any], paths: Iterable[str]) -> Optional[float]:
    value = first_value(values, paths)
    return as_number(value)


def sum_numbers(values: Iterable[Any]) -> Optional[float]:
    total = 0.0
    found = False
    for value in values:
        number = as_number(value)
        if number is not None:
            total += number
            found = True
    return total if found else None


def max_zero(value: Any) -> float:
    number = as_number(value)
    if number is None:
        return 0.0
    return max(0.0, number)


def negative_as_positive(value: Any) -> float:
    number = as_number(value)
    if number is None:
        return 0.0
    return max(0.0, -number)


def signed_direction(value: Any, positive_name: str, negative_name: str, deadband: float = 5.0) -> str:
    number = as_number(value) or 0.0
    if number > deadband:
        return positive_name
    if number < -deadband:
        return negative_name
    return "idle"


def json_compact(value: Any) -> str:
    return json.dumps(normalize_json_value(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def parse_embedded_json(value: Any) -> Optional[Any]:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or text[0] not in "[{":
        return None
    try:
        return json.loads(text)
    except Exception:
        return None


def tail_from_topic(topic: str) -> str:
    parts = topic.split("/", 2)
    return parts[2] if len(parts) == 3 else topic


def portal_from_topic(topic: str) -> Optional[str]:
    parts = topic.split("/", 2)
    if len(parts) >= 2 and parts[0] == "N" and parts[1]:
        return parts[1]
    return None


def set_nested(tree: Dict[str, Any], path: str, value: Any) -> None:
    parts = [part for part in path.split("/") if part != ""]
    if not parts:
        tree["_value"] = normalize_json_value(value)
        return

    current: Dict[str, Any] = tree
    for part in parts[:-1]:
        existing = current.get(part)
        if isinstance(existing, dict):
            current = existing
            continue
        if existing is None and part not in current:
            current[part] = {}
            current = current[part]
            continue
        current[part] = {"_value": existing}
        current = current[part]

    leaf = parts[-1]
    existing = current.get(leaf)
    if isinstance(existing, dict):
        existing["_value"] = normalize_json_value(value)
    else:
        current[leaf] = normalize_json_value(value)


def flat_to_tree(flat: Dict[str, Any]) -> Dict[str, Any]:
    tree: Dict[str, Any] = {}
    for path in sorted(flat):
        set_nested(tree, path, flat[path])
    return tree


def sanitize_key(text: str) -> str:
    safe = re.sub(r"[^A-Za-z0-9]+", "_", str(text).strip()).strip("_").lower()
    return safe or "value"


def unique_key(base: str, used: Dict[str, str], original: str) -> str:
    if base not in used:
        used[base] = original
        return base
    if used[base] == original:
        return base
    suffix = hashlib.sha1(original.encode("utf-8")).hexdigest()[:8]
    key = f"{base}_{suffix}"
    used[key] = original
    return key


def conky_scalar(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(clean_number(value, digits=6))
    if isinstance(value, (dict, list, tuple)):
        return json_compact(value)
    return str(value).replace("\r", " ").replace("\n", " ").strip()


def nested_get(data: Dict[str, Any], *keys: str) -> Any:
    current: Any = data
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def phase_values(values: Dict[str, Any], prefix: str, phases: int = 3) -> Dict[str, Dict[str, Any]]:
    result: Dict[str, Dict[str, Any]] = {}
    for phase in range(1, phases + 1):
        base = f"{prefix}/L{phase}"
        voltage = first_value(values, [f"{base}/V", f"{base}/Voltage"])
        current = first_value(values, [f"{base}/I", f"{base}/Current"])
        power = first_value(values, [f"{base}/P", f"{base}/Power"])
        apparent = first_value(values, [f"{base}/S", f"{base}/ApparentPower"])
        frequency = first_value(values, [f"{base}/F", f"{base}/Frequency"])
        power_factor = first_value(values, [f"{base}/PowerFactor"])
        energy_forward = first_value(values, [f"{base}/Energy/Forward"])
        energy_reverse = first_value(values, [f"{base}/Energy/Reverse"])
        voltage_line_to_line = first_value(values, [f"{base}/VoltageLineToLine"])

        if any(
            item is not None
            for item in [
                voltage,
                current,
                power,
                apparent,
                frequency,
                power_factor,
                energy_forward,
                energy_reverse,
                voltage_line_to_line,
            ]
        ):
            result[f"L{phase}"] = {
                "voltage_v": clean_number(voltage),
                "voltage_line_to_line_v": clean_number(voltage_line_to_line),
                "current_a": clean_number(current),
                "power_w": clean_number(power),
                "apparent_va": clean_number(apparent),
                "frequency_hz": clean_number(frequency),
                "power_factor": clean_number(power_factor),
                "energy_forward_kwh": clean_number(energy_forward),
                "energy_reverse_kwh": clean_number(energy_reverse),
            }
    return result


def sum_phase_power(phases: Any) -> Optional[float]:
    if not isinstance(phases, dict):
        return None
    powers = []
    for phase in phases.values():
        if isinstance(phase, dict):
            powers.append(phase.get("power_w"))
    return sum_numbers(powers)


def active_alarm_names(item: Dict[str, Any], prefix: str = "Alarms/") -> List[str]:
    alarms: List[str] = []
    for key, value in sorted(item.items()):
        if not key.startswith(prefix):
            continue
        number = int_or_none(value)
        if number and number > 0:
            alarms.append(key[len(prefix):])
    return alarms


# ---------------------------------------------------------------------------
# HTTPS session handling
# ---------------------------------------------------------------------------


def url_host(host: str) -> str:
    return f"[{host}]" if ":" in host else host


class NoRedirect(urllib.request.HTTPRedirectHandler):
    # GX login sets its cookie on the redirect response. Never forward credentials.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def https_request(
    host: str,
    path: str,
    context: ssl.SSLContext,
    data: Optional[bytes] = None,
    cookie: Optional[str] = None,
    timeout: int = 15,
) -> Tuple[int, str, CookieJar]:
    jar = CookieJar()
    # A pinned local peer must connect directly, without a proxy resolving
    # the target. Keep normal HTTPS proxy behavior for CA-verified connections.
    direct = [urllib.request.ProxyHandler({})] if hasattr(context, "octovicon_pin") else []
    opener = urllib.request.build_opener(
        NoRedirect(), *direct,
        urllib.request.HTTPSHandler(context=context),
        urllib.request.HTTPCookieProcessor(jar),
    )

    headers = {
        "User-Agent": f"{APP_NAME}/{VERSION}",
        "Accept": "*/*",
    }
    if data is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    if cookie:
        headers["Cookie"] = cookie

    request = urllib.request.Request(
        url=f"https://{url_host(host)}{path}",
        data=data,
        headers=headers,
        method="POST" if data is not None else "GET",
    )

    try:
        response = opener.open(request, timeout=timeout)
        try:
            body = response.read().decode("utf-8", errors="replace")
            return int(response.status), body, jar
        finally:
            response.close()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), body, jar
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Could not reach https://{host}{path}: {exc.reason}") from exc


def cookie_header_from_value(value: str) -> str:
    return f"{SESSION_COOKIE}={value}"


def get_cookie_value(jar: CookieJar, name: str) -> Optional[str]:
    for cookie in jar:
        if cookie.name == name and cookie.value:
            return str(cookie.value)
    return None


def validate_session(host: str, session_cookie: str, context: ssl.SSLContext) -> bool:
    status, _, _ = https_request(
        host, "/auth/test.php", context, cookie=cookie_header_from_value(session_cookie), timeout=10,
    )
    if status >= 500:
        raise RuntimeError(f"GX session validation failed (HTTP {status})")
    return status == 200


def login_session(host: str, gx_password: str, context: ssl.SSLContext) -> str:
    form = urllib.parse.urlencode(
        {
            "username": "remoteconsole",
            "password": gx_password,
        }
    ).encode("utf-8")

    status, _, jar = https_request(host, "/auth/login.php?page=/", context, data=form, timeout=15)
    session = get_cookie_value(jar, SESSION_COOKIE)

    if not session:
        raise RuntimeError(f"login did not return {SESSION_COOKIE} (HTTP {status})")

    if not validate_session(host, session, context):
        raise RuntimeError("login returned a session cookie, but /auth/test.php did not accept it")

    return session


def ensure_session(host: str, auth_file: Path, reset_auth: bool, context: ssl.SSLContext) -> Dict[str, str]:
    if reset_auth and auth_file.exists():
        auth_file.unlink()

    auth = load_json(auth_file)
    session = auth.get("session_cookie")
    peer = getattr(context, "octovicon_pin", None)
    if (auth.get("type") == "venus_session" and auth.get("host") == host
            and auth.get("tls_fingerprint") == peer and isinstance(session, str) and session):
        if validate_session(host, session, context):
            log("Using saved Venus web session")
            return {
                "type": "venus_session",
                "host": host,
                "session_cookie": session,
                "created_utc": str(auth.get("created_utc") or ""),
            }
        log("Saved Venus web session is no longer valid; asking for GX password")

    if not sys.stdin.isatty():
        fatal("GX login required. Run octovicon run in a terminal to authenticate, then start the service.", 2)
    gx_password = getpass.getpass(f"GX password for {host}: ")
    if not gx_password:
        fatal("No GX password entered.")

    log("Authenticating to Venus over HTTPS")
    try:
        session = login_session(host, gx_password, context)
    except Exception as exc:
        fatal(f"Could not authenticate to Venus: {exc}")

    auth = {
        "type": "venus_session",
        "host": host,
        "session_cookie": session,
        "created_utc": utc_now(),
    }
    if peer:
        auth["tls_fingerprint"] = peer
    save_private_json(auth_file, auth)
    log(f"Saved Venus web session -> {auth_file}")
    return auth


# ---------------------------------------------------------------------------
# Monitor
# ---------------------------------------------------------------------------


class VictronMonitor:
    """
    Main monitor and data-shaping class.

    Add simple dashboard scalar mappings here when you discover a new useful
    Victron path. The values are written to status.json under dashboard.extra
    and to conky.txt as extra_<key>.

    For combined/calculated dashboard values, add code to build_dashboard().
    """

    DASHBOARD_EXTRA_PATHS: Dict[str, Tuple[str, ...]] = {
        "ess_ac_power_setpoint_w": ("settings/0/Settings/CGwacs/AcPowerSetPoint",),
        "ess_ac_input_limit_a": ("settings/0/Settings/CGwacs/AcInputLimit",),
        "ess_ac_export_limit_w": ("settings/0/Settings/CGwacs/AcExportLimit",),
        "ess_battery_life_state_code": ("settings/0/Settings/CGwacs/BatteryLife/State",),
        "ess_battery_life_soc_limit_percent": ("settings/0/Settings/CGwacs/BatteryLife/SocLimit",),
        "ess_battery_life_minimum_soc_percent": ("settings/0/Settings/CGwacs/BatteryLife/MinimumSocLimit",),
        "ess_max_feed_in_power_w": ("settings/0/Settings/CGwacs/MaxFeedInPower",),
        "hub4_max_discharge_power_w": ("hub4/0/MaxDischargePower",),
        "hub4_pv_power_limiter_active": ("hub4/0/PvPowerLimiterActive",),
        "platform_firmware_version": ("platform/0/Firmware/Installed/Version",),
        "platform_model": ("platform/0/Device/Model",),
        "vrm_connection_error": ("logger/0/Vrm/ConnectionError",),
        "vrm_connection_error_message": ("logger/0/Vrm/ConnectionErrorMessage",),
    }

    def __init__(
        self,
        host: str,
        session_cookie: str,
        output_json: Path,
        output_text: Path,
        raw_output_json: Optional[Path],
        state_file: Path,
        write_interval: float,
        compact_json: bool,
        include_raw_payloads: bool,
        debug: bool,
    ) -> None:
        self.reported_live_write = False
        self.tls_context: Optional[ssl.SSLContext] = None
        self.host = host
        self.session_cookie = session_cookie
        self.output_json = output_json
        self.output_text = output_text
        self.raw_output_json = raw_output_json
        self.state_file = state_file
        self.write_interval = write_interval
        self.compact_json = compact_json
        self.include_raw_payloads = include_raw_payloads
        self.debug = debug

        self.values: Dict[str, Any] = {}
        self.payloads: Dict[str, Any] = {}
        self.last_seen: Dict[str, str] = {}
        self.deleted_paths: Dict[str, str] = {}
        self.message_count = 0
        self.portal_id: Optional[str] = None
        self.connected = False
        self.running = True
        self.last_write = 0.0
        self.last_keepalive = 0.0
        self.full_keepalive_sent = False
        self.client: Optional[Any] = None

        state = load_json(self.state_file)
        cached_portal = state.get("portal_id")
        if isinstance(cached_portal, str) and cached_portal:
            self.portal_id = cached_portal

    def debug_log(self, message: str) -> None:
        if self.debug:
            log(message)

    def create_client(self) -> Any:
        if mqtt is None:
            fatal(
                "Missing dependency: paho-mqtt\n\n"
                "Install it with:\n"
                "  sudo apt update\n"
                "  sudo apt install -y python3-paho-mqtt"
            )

        options = {}
        if hasattr(mqtt, "CallbackAPIVersion"):
            options["callback_api_version"] = mqtt.CallbackAPIVersion.VERSION2
        client_type = mqtt.Client
        if hasattr(self.tls_context, "octovicon_pin"):
            # Paho's public proxy_set has no "off" mode. Its connection factory
            # consults this hook on each connection, including reconnects.
            class DirectGXClient(mqtt.Client):
                def _get_proxy(self):
                    return None

            client_type = DirectGXClient
        client = client_type(client_id=f"octovicon-{os.getpid()}-{int(time.time())}",
                             protocol=mqtt.MQTTv311, transport="websockets", **options)

        client.ws_set_options(
            path=MQTT_PATH,
            headers={
                "Cookie": cookie_header_from_value(self.session_cookie),
                "Origin": f"https://{url_host(self.host)}",
                "User-Agent": f"{APP_NAME}/{VERSION}",
            },
        )
        if self.tls_context is None:
            raise RuntimeError("TLS context was not configured")
        client.tls_set_context(self.tls_context)
        if not self.tls_context.check_hostname:
            # The TLS context enforces local-peer and certificate pin checks.
            client.tls_insecure_set(True)

        client.on_connect = self.on_connect
        client.on_disconnect = self.on_disconnect_v2 if options else self.on_disconnect
        client.on_message = self.on_message
        client.on_subscribe = self.on_subscribe
        client.on_log = self.on_log if self.debug else None
        return client

    def on_log(self, client: Any, userdata: Any, level: int, buf: str) -> None:
        lowered = buf.lower()
        if "cookie" not in lowered and "password" not in lowered and "authorization" not in lowered:
            self.debug_log(f"MQTT: {buf}")

    def on_connect(self, client: Any, userdata: Any, flags: Any, rc: Any, properties: Any = None) -> None:
        try:
            code = int(rc)
        except Exception:
            code = 0 if str(rc).lower() in ("success", "0") else 1

        if code != 0:
            fatal(f"MQTT CONNECT failed with code {rc}")

        self.connected = True
        log(f"Connected to wss://{self.host}:{MQTT_PORT}{MQTT_PATH}")

        # Keep the broad subscription so dashboard values remain future-proof.
        # The normal output is curated later; raw output is only written if enabled.
        client.subscribe("N/+/#", qos=0)
        log("Subscribed to N/+/#")

        if self.portal_id:
            self.publish_keepalive(full=True)
        else:
            log("Waiting for first Venus notification to discover the VRM Portal ID")

    def on_disconnect(self, client: Any, userdata: Any, rc: Any, properties: Any = None) -> None:
        self.connected = False
        if self.running:
            log(f"Disconnected from GX MQTT WebSocket: {rc}")

    def on_disconnect_v2(self, client: Any, userdata: Any, disconnect_flags: Any, reason_code: Any, properties: Any) -> None:
        self.on_disconnect(client, userdata, reason_code, properties)

    def on_subscribe(self, client: Any, userdata: Any, mid: int, granted_qos: Any, properties: Any = None) -> None:
        self.debug_log(f"Subscribed: mid={mid}")

    def on_message(self, client: Any, userdata: Any, message: Any) -> None:
        topic = str(message.topic)
        portal_id = portal_from_topic(topic)
        if portal_id and portal_id != self.portal_id:
            self.portal_id = portal_id
            self.save_state()
            log(f"Discovered VRM Portal ID: {portal_id}")
            self.publish_keepalive(full=True)

        payload = bytes(message.payload or b"")
        path = tail_from_topic(topic)
        seen = utc_now()
        self.message_count += 1

        if payload == b"":
            self.values.pop(path, None)
            self.payloads.pop(path, None)
            self.last_seen.pop(path, None)
            self.deleted_paths[path] = seen
            return

        decoded_text = payload.decode("utf-8", errors="replace")
        try:
            decoded_json = json.loads(decoded_text)
            decoded_payload: Any = decoded_json
        except Exception:
            decoded_json = None
            decoded_payload = decoded_text

        if isinstance(decoded_json, dict) and "value" in decoded_json:
            value = decoded_json.get("value")
        elif decoded_json is not None:
            value = decoded_json
        else:
            value = decoded_text

        self.values[path] = normalize_json_value(value)
        self.payloads[path] = normalize_json_value(decoded_payload)
        self.last_seen[path] = seen
        self.deleted_paths.pop(path, None)

        if path == "full_publish_completed":
            self.debug_log("Full publish completed")

    def save_state(self) -> None:
        if not self.portal_id:
            return
        save_private_json(
            self.state_file,
            {"host": self.host, "portal_id": self.portal_id, "updated_utc": utc_now()},
        )

    def publish_keepalive(self, full: bool = False) -> None:
        if not self.client or not self.portal_id or not self.connected:
            return

        topic = f"R/{self.portal_id}/keepalive"
        payload = "" if full else json.dumps({"keepalive-options": ["suppress-republish"]})
        self.client.publish(topic, payload=payload, qos=0, retain=False)
        self.last_keepalive = time.time()
        if full:
            self.full_keepalive_sent = True
            self.debug_log(f"Sent full keepalive: {topic}")
        else:
            self.debug_log(f"Sent suppress keepalive: {topic}")

    # ------------------------------------------------------------------
    # Raw/grouped data helpers
    # ------------------------------------------------------------------

    def service_map(self, service_type: str) -> Dict[str, Dict[str, Any]]:
        result: Dict[str, Dict[str, Any]] = {}
        prefix = f"{service_type}/"
        for path, value in self.values.items():
            if not path.startswith(prefix):
                continue
            parts = path.split("/", 2)
            if len(parts) != 3:
                continue
            result.setdefault(parts[1], {})[parts[2]] = value
        return result

    def all_service_types(self) -> List[str]:
        return sorted({path.split("/", 1)[0] for path in self.values.keys() if "/" in path})

    def service_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        for path in self.values:
            service_type = path.split("/", 1)[0] if "/" in path else path
            counts[service_type] = counts.get(service_type, 0) + 1
        return dict(sorted(counts.items()))

    def build_decoded_json_strings(self) -> Dict[str, Any]:
        decoded: Dict[str, Any] = {}
        for path, value in self.values.items():
            parsed = parse_embedded_json(value)
            if parsed is not None:
                decoded[path] = normalize_json_value(parsed)
        return decoded

    def build_raw_services(self) -> Dict[str, Dict[str, Any]]:
        services: Dict[str, Dict[str, Any]] = {}

        for path, value in sorted(self.values.items()):
            parts = path.split("/", 2)
            if len(parts) >= 3:
                service_type, instance, relative = parts
            elif len(parts) == 2:
                service_type, instance = parts
                relative = "_value"
            else:
                service_type = "root"
                instance = path
                relative = "_value"

            service = services.setdefault(service_type, {})
            item = service.setdefault(
                instance,
                {
                    "instance": instance,
                    "paths": {},
                    "last_seen": {},
                    "tree": {},
                },
            )
            item["paths"][relative] = normalize_json_value(value)
            item["last_seen"][relative] = self.last_seen.get(path)
            set_nested(item["tree"], relative, value)

        return services

    # ------------------------------------------------------------------
    # Dashboard formatting
    # ------------------------------------------------------------------

    def active_battery(self) -> Dict[str, Any]:
        batteries = self.values.get("system/0/Batteries")
        if isinstance(batteries, list):
            for item in batteries:
                if isinstance(item, dict) and item.get("active_battery_service") is True:
                    return item
            for item in batteries:
                if isinstance(item, dict):
                    return item
        return {}

    def discover_instance(self, service_type: str) -> Optional[str]:
        prefix = f"{service_type}/"
        for path in sorted(self.values):
            if path.startswith(prefix) and path.endswith("/DeviceInstance"):
                parts = path.split("/")
                if len(parts) >= 2:
                    return parts[1]
        for path in sorted(self.values):
            if path.startswith(prefix):
                parts = path.split("/")
                if len(parts) >= 2:
                    return parts[1]
        return None

    def build_extra_dashboard_values(self) -> Dict[str, Any]:
        extra: Dict[str, Any] = {}
        for key, paths in sorted(self.DASHBOARD_EXTRA_PATHS.items()):
            extra[key] = clean_number(first_value(self.values, paths))
        ess_state = int_or_none(extra.get("ess_battery_life_state_code"))
        extra["ess_battery_life_state_name"] = BATTERY_LIFE_STATE.get(ess_state, "unknown") if ess_state is not None else None
        return extra

    def total_for_ac_group(self, prefix: str) -> Optional[float]:
        direct = first_number(self.values, [f"{prefix}/Total/Power", f"{prefix}/Power"])
        if direct is not None:
            return direct
        return sum_phase_power(phase_values(self.values, prefix))

    def format_pv_inverters(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("pvinverter").items()):
            status_int = int_or_none(item.get("StatusCode"))
            phases = phase_values(item, "Ac")
            power = first_number(item, ["Ac/Power"])
            if power is None:
                power = sum_phase_power(phases)
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "connected": item.get("Connected"),
                "status_code": status_int,
                "status_name": PV_INVERTER_STATUS.get(status_int, "unknown") if status_int is not None else None,
                "power_w": clean_number(power),
                "voltage_v": clean_number(first_value(item, ["Ac/L1/Voltage", "Ac/L1/V"])),
                "current_a": clean_number(first_value(item, ["Ac/L1/Current", "Ac/L1/I"])),
                "frequency_hz": clean_number(first_value(item, ["Ac/Frequency", "Ac/L1/Frequency", "Ac/L1/F"])),
                "energy_forward_kwh": clean_number(first_value(item, ["Ac/Energy/Forward", "Ac/L1/Energy/Forward"])),
                "max_power_w": clean_number(item.get("Ac/MaxPower")),
                "power_limit_w": clean_number(item.get("Ac/PowerLimit")),
                "number_of_phases": clean_number(item.get("Ac/NumberOfPhases")),
                "position": clean_number(item.get("Position")),
                "fronius_device_type": clean_number(item.get("FroniusDeviceType")),
                "measurement_model": clean_number(item.get("Info/MeasurementModel")),
                "limiter_model": clean_number(item.get("Info/LimiterModel")),
                "phases": phases,
            }
        return output

    def format_solar_chargers(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("solarcharger").items()):
            state_int = int_or_none(item.get("State"))
            yield_power = first_number(item, ["Yield/Power"])
            link_yield_power = first_number(item, ["Link/Yield/Power"])
            charge_current = first_number(item, ["Dc/0/Current", "Dc/Battery/Current"])
            battery_voltage = first_number(item, ["Dc/0/Voltage", "Dc/Battery/Voltage"])
            calculated_charge_power = None
            if charge_current is not None and battery_voltage is not None:
                calculated_charge_power = charge_current * battery_voltage

            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "connected": item.get("Connected"),
                "state_code": state_int,
                "state_name": CHARGER_STATE.get(state_int, "unknown") if state_int is not None else None,
                "mode": clean_number(item.get("Mode")),
                "pv_voltage_v": clean_number(first_value(item, ["Pv/V", "Pv/0/V"])),
                "battery_voltage_v": clean_number(battery_voltage),
                "battery_temperature_c": clean_number(item.get("Dc/0/Temperature")),
                "charge_current_a": clean_number(charge_current),
                "yield_power_w": clean_number(yield_power),
                "link_yield_power_w": clean_number(link_yield_power),
                "calculated_charge_power_w": clean_number(calculated_charge_power),
                "yield_today_kwh": clean_number(first_value(item, ["History/Daily/0/Yield", "History/Daily/0/Pv/0/Yield"])),
                "yield_yesterday_kwh": clean_number(first_value(item, ["History/Daily/1/Yield", "History/Daily/1/Pv/0/Yield"])),
                "max_power_today_w": clean_number(item.get("History/Daily/0/MaxPower")),
                "max_power_yesterday_w": clean_number(item.get("History/Daily/1/MaxPower")),
                "max_pv_voltage_today_v": clean_number(item.get("History/Daily/0/MaxPvVoltage")),
                "max_battery_current_today_a": clean_number(item.get("History/Daily/0/MaxBatteryCurrent")),
                "charge_current_limit_a": clean_number(item.get("Settings/ChargeCurrentLimit")),
                "battery_voltage_setting_v": clean_number(item.get("Settings/BatteryVoltageSetting")),
            }
        return output

    def format_grid_meters(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("grid").items()):
            power = first_number(item, ["Ac/Power"])
            phases = phase_values(item, "Ac")
            if power is None:
                power = sum_phase_power(phases)
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "connected": item.get("Connected"),
                "power_w": clean_number(power),
                "import_power_w": clean_number(max_zero(power)),
                "export_power_w": clean_number(negative_as_positive(power)),
                "direction": signed_direction(power, "import", "export"),
                "voltage_v": clean_number(first_value(item, ["Ac/L1/Voltage", "Ac/L1/V"])),
                "current_a": clean_number(first_value(item, ["Ac/L1/Current", "Ac/L1/I"])),
                "neutral_current_a": clean_number(item.get("Ac/N/Current")),
                "frequency_hz": clean_number(item.get("Ac/Frequency")),
                "power_factor": clean_number(item.get("Ac/PowerFactor")),
                "energy_forward_kwh": clean_number(item.get("Ac/Energy/Forward")),
                "energy_reverse_kwh": clean_number(item.get("Ac/Energy/Reverse")),
                "number_of_phases": clean_number(item.get("NrOfPhases")),
                "phases": phases,
                "alarms_active": active_alarm_names(item),
            }
        return output

    def format_vebus(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("vebus").items()):
            state_int = int_or_none(item.get("State"))
            active_input = phase_values(item, "Ac/ActiveIn")
            ac_out = phase_values(item, "Ac/Out")
            active_input_power = first_number(item, ["Ac/ActiveIn/P"])
            if active_input_power is None:
                active_input_power = sum_phase_power(active_input)
            output_power = first_number(item, ["Ac/Out/P"])
            if output_power is None:
                output_power = sum_phase_power(ac_out)

            dc_power = first_number(item, ["Dc/0/Power"])
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "state_code": state_int,
                "state_name": SYSTEM_STATE.get(state_int, "unknown") if state_int is not None else None,
                "soc_percent": clean_number(item.get("Soc")),
                "dc_voltage_v": clean_number(item.get("Dc/0/Voltage")),
                "dc_current_a": clean_number(item.get("Dc/0/Current")),
                "dc_power_w": clean_number(dc_power),
                "dc_charge_power_w": clean_number(max_zero(dc_power)),
                "dc_discharge_power_w": clean_number(negative_as_positive(dc_power)),
                "dc_direction": signed_direction(dc_power, "charging", "discharging"),
                "dc_temperature_c": clean_number(item.get("Dc/0/Temperature")),
                "active_input_power_w": clean_number(active_input_power),
                "output_power_w": clean_number(output_power),
                "current_limit_a": clean_number(item.get("Ac/ActiveIn/CurrentLimit")),
                "number_of_phases": clean_number(item.get("Ac/NumberOfPhases")),
                "nominal_inverter_power_w": clean_number(first_value(item, ["Ac/Out/NominalInverterPower", "Ac/Out/L1/NominalInverterPower"])),
                "ac_in_1_available": item.get("Ac/State/AcIn1Available"),
                "ignore_ac_in_1": item.get("Ac/State/IgnoreAcIn1"),
                "hub4_ac_power_setpoint_w": clean_number(item.get("Hub4/L1/AcPowerSetpoint")),
                "hub4_max_feed_in_power_w": clean_number(item.get("Hub4/L1/MaxFeedInPower")),
                "battery_low_voltage_v": clean_number(item.get("BatteryOperationalLimits/BatteryLowVoltage")),
                "battery_max_charge_current_a": clean_number(item.get("BatteryOperationalLimits/MaxChargeCurrent")),
                "battery_max_charge_voltage_v": clean_number(item.get("BatteryOperationalLimits/MaxChargeVoltage")),
                "battery_max_discharge_current_a": clean_number(item.get("BatteryOperationalLimits/MaxDischargeCurrent")),
                "active_input": active_input,
                "output": ac_out,
                "energy": {
                    "ac_in_1_to_ac_out_kwh": clean_number(item.get("Energy/AcIn1ToAcOut")),
                    "ac_in_1_to_inverter_kwh": clean_number(item.get("Energy/AcIn1ToInverter")),
                    "ac_out_to_ac_in_1_kwh": clean_number(item.get("Energy/AcOutToAcIn1")),
                    "inverter_to_ac_in_1_kwh": clean_number(item.get("Energy/InverterToAcIn1")),
                    "inverter_to_ac_out_kwh": clean_number(item.get("Energy/InverterToAcOut")),
                    "out_to_inverter_kwh": clean_number(item.get("Energy/OutToInverter")),
                },
                "alarms_active": active_alarm_names(item),
            }
        return output

    def format_batteries(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("battery").items()):
            power = first_number(item, ["Dc/0/Power"])
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "connected": item.get("Connected"),
                "soc_percent": clean_number(item.get("Soc")),
                "soh_percent": clean_number(item.get("Soh")),
                "voltage_v": clean_number(first_value(item, ["Dc/0/Voltage", "Sense/Voltage"])),
                "current_a": clean_number(first_value(item, ["Dc/0/Current", "Sense/Current"])),
                "power_w": clean_number(power),
                "charge_power_w": clean_number(max_zero(power)),
                "discharge_power_w": clean_number(negative_as_positive(power)),
                "direction": signed_direction(power, "charging", "discharging"),
                "temperature_c": clean_number(first_value(item, ["Dc/0/Temperature", "Sense/Temperature"])),
                "installed_capacity_ah": clean_number(item.get("InstalledCapacity")),
                "capacity_ah": clean_number(item.get("Capacity")),
                "low_voltage_limit_v": clean_number(item.get("Info/BatteryLowVoltage")),
                "max_charge_current_a": clean_number(item.get("Info/MaxChargeCurrent")),
                "max_charge_voltage_v": clean_number(item.get("Info/MaxChargeVoltage")),
                "max_discharge_current_a": clean_number(item.get("Info/MaxDischargeCurrent")),
                "alarms_active": active_alarm_names(item),
            }
        return output

    def format_chargers(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("charger").items()):
            state_int = int_or_none(item.get("State"))
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "mode": clean_number(item.get("Mode")),
                "state_code": state_int,
                "state_name": CHARGER_STATE.get(state_int, "unknown") if state_int is not None else None,
                "current_limit_a": clean_number(item.get("Ac/In/CurrentLimit")),
                "dc0_current_a": clean_number(item.get("Dc/0/Current")),
                "dc1_current_a": clean_number(item.get("Dc/1/Current")),
                "dc2_current_a": clean_number(item.get("Dc/2/Current")),
            }
        return output

    def format_inverters(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("inverter").items()):
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "mode": clean_number(item.get("Mode")),
                "state": clean_number(item.get("State")),
                "voltage_v": clean_number(first_value(item, ["Ac/Out/L1/V", "Ac/Out/L1/Voltage"])),
                "current_a": clean_number(first_value(item, ["Ac/Out/L1/I", "Ac/Out/L1/Current"])),
                "power_w": clean_number(first_value(item, ["Ac/Out/L1/P", "Ac/Out/L1/Power"])),
            }
        return output

    def format_temperatures(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("temperature").items()):
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "temperature_c": clean_number(first_value(item, ["Temperature", "Value"])),
                "raw_value": clean_number(item.get("RawValue")),
                "raw_unit": item.get("RawUnit"),
                "status": clean_number(item.get("Status")),
                "temperature_type": clean_number(item.get("TemperatureType")),
            }
        return output

    def format_tanks(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("tank").items()):
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "level_percent": clean_number(first_value(item, ["Level", "LevelPercent"])),
                "remaining": clean_number(item.get("Remaining")),
                "capacity": clean_number(item.get("Capacity")),
                "fluid_type": clean_number(item.get("FluidType")),
                "status": clean_number(item.get("Status")),
            }
        return output

    def format_gensets(self) -> Dict[str, Dict[str, Any]]:
        output: Dict[str, Dict[str, Any]] = {}
        for instance, item in sorted(self.service_map("genset").items()):
            output[instance] = {
                "name": item.get("CustomName") or item.get("ProductName"),
                "product_name": item.get("ProductName"),
                "running_by_state": clean_number(item.get("RunningByConditionCode")),
                "state": clean_number(item.get("State")),
                "status": clean_number(item.get("StatusCode")),
                "power_w": clean_number(first_value(item, ["Ac/Power", "Ac/L1/Power", "Ac/L1/P"])),
                "voltage_v": clean_number(first_value(item, ["Ac/L1/Voltage", "Ac/L1/V"])),
                "current_a": clean_number(first_value(item, ["Ac/L1/Current", "Ac/L1/I"])),
            }
        return output

    def format_hub4(self) -> Dict[str, Any]:
        item = self.service_map("hub4").get("0", {})
        if not item:
            return {}
        return {
            "product_name": item.get("ProductName"),
            "max_charge_power_w": clean_number(item.get("MaxChargePower")),
            "max_discharge_power_w": clean_number(item.get("MaxDischargePower")),
            "pv_disable": item.get("Pv/Disable"),
            "pv_power_limiter_active": item.get("PvPowerLimiterActive"),
            "overrides": {
                "feed_in_excess": item.get("Overrides/FeedInExcess"),
                "force_charge": item.get("Overrides/ForceCharge"),
                "max_charge_power_w": clean_number(item.get("Overrides/MaxChargePower")),
                "max_discharge_power_w": clean_number(item.get("Overrides/MaxDischargePower")),
                "setpoint_w": clean_number(item.get("Overrides/Setpoint")),
            },
            "alarms_active": active_alarm_names(item),
        }

    def format_ess(self) -> Dict[str, Any]:
        values = self.values
        state = int_or_none(values.get("settings/0/Settings/CGwacs/BatteryLife/State"))
        return {
            "mode": clean_number(values.get("settings/0/Settings/CGwacs/Hub4Mode")),
            "battery_use": clean_number(values.get("settings/0/Settings/CGwacs/BatteryUse")),
            "run_without_grid_meter": values.get("settings/0/Settings/CGwacs/RunWithoutGridMeter"),
            "grid_meter_required": values.get("settings/0/Settings/CGwacs/GridMeterRequired"),
            "ac_power_setpoint_w": clean_number(values.get("settings/0/Settings/CGwacs/AcPowerSetPoint")),
            "ac_input_limit_a": clean_number(values.get("settings/0/Settings/CGwacs/AcInputLimit")),
            "ac_export_limit_w": clean_number(values.get("settings/0/Settings/CGwacs/AcExportLimit")),
            "max_charge_power_w": clean_number(values.get("settings/0/Settings/CGwacs/MaxChargePower")),
            "max_discharge_power_w": clean_number(values.get("settings/0/Settings/CGwacs/MaxDischargePower")),
            "max_feed_in_power_w": clean_number(values.get("settings/0/Settings/CGwacs/MaxFeedInPower")),
            "max_charge_percentage": clean_number(values.get("settings/0/Settings/CGwacs/MaxChargePercentage")),
            "max_discharge_percentage": clean_number(values.get("settings/0/Settings/CGwacs/MaxDischargePercentage")),
            "prevent_feedback": values.get("settings/0/Settings/CGwacs/PreventFeedback"),
            "overvoltage_feed_in": values.get("settings/0/Settings/CGwacs/OvervoltageFeedIn"),
            "pv_power_setpoint_offset_w": clean_number(values.get("settings/0/Settings/CGwacs/PvPowerSetpointOffset")),
            "battery_life": {
                "state_code": state,
                "state_name": BATTERY_LIFE_STATE.get(state, "unknown") if state is not None else None,
                "soc_limit_percent": clean_number(values.get("settings/0/Settings/CGwacs/BatteryLife/SocLimit")),
                "minimum_soc_limit_percent": clean_number(values.get("settings/0/Settings/CGwacs/BatteryLife/MinimumSocLimit")),
                "flags": clean_number(values.get("settings/0/Settings/CGwacs/BatteryLife/Flags")),
                "discharged_time": clean_number(values.get("settings/0/Settings/CGwacs/BatteryLife/DischargedTime")),
            },
        }

    def format_logger(self) -> Dict[str, Any]:
        item = self.service_map("logger").get("0", {})
        if not item:
            return {}
        return {
            "buffer_count": clean_number(item.get("Buffer/Count")),
            "buffer_error_state": clean_number(item.get("Buffer/ErrorState")),
            "buffer_free_disk_space_bytes": clean_number(item.get("Buffer/FreeDiskSpace")),
            "vrm_connection_error": item.get("Vrm/ConnectionError"),
            "vrm_connection_error_message": item.get("Vrm/ConnectionErrorMessage"),
            "vrm_time_last_contact": item.get("Vrm/TimeLastContact"),
            "storage_mount_state": item.get("Storage/MountState"),
        }

    def format_platform(self) -> Dict[str, Any]:
        values = self.values
        return {
            "product_name": values.get("platform/0/ProductName"),
            "model": values.get("platform/0/Device/Model"),
            "serial_number": values.get("platform/0/Device/HQSerialNumber"),
            "unique_id": values.get("platform/0/Device/UniqueId"),
            "firmware_version": values.get("platform/0/Firmware/Installed/Version"),
            "firmware_build": values.get("platform/0/Firmware/Installed/Build"),
            "available_firmware_version": first_value(
                values,
                [
                    "platform/0/Firmware/Online/AvailableVersion",
                    "platform/0/Firmware/Release/AvailableVersion",
                    "platform/0/Firmware/Offline/AvailableVersion",
                ],
            ),
            "gui_version": values.get("platform/0/Gui/RunningVersion"),
            "data_partition_error": values.get("platform/0/Device/DataPartitionError"),
            "data_partition_full_error": values.get("platform/0/Device/DataPartitionFullError"),
            "mqtt_gxdbus_connected": values.get("platform/0/Mqtt/Bridges/GXdbus/Connected"),
            "mqtt_gxrpc_connected": values.get("platform/0/Mqtt/Bridges/GXrpc/Connected"),
            "wifi_state": values.get("platform/0/Network/Wifi/State"),
            "wifi_signal_strength": clean_number(values.get("platform/0/Network/Wifi/SignalStrength")),
            "ethernet_gateway_enabled": values.get("platform/0/Network/Ethernet/GatewayEnabled"),
        }

    def format_notifications(self) -> Dict[str, Any]:
        values = self.values
        summary: Dict[str, Any] = {
            "number_of_notifications": clean_number(values.get("platform/0/Notifications/NumberOfNotifications")),
            "number_of_active_notifications": clean_number(values.get("platform/0/Notifications/NumberOfActiveNotifications")),
            "number_of_active_alarms": clean_number(values.get("platform/0/Notifications/NumberOfActiveAlarms")),
            "number_of_active_warnings": clean_number(values.get("platform/0/Notifications/NumberOfActiveWarnings")),
            "number_of_active_informations": clean_number(values.get("platform/0/Notifications/NumberOfActiveInformations")),
            "number_of_unacknowledged_alarms": clean_number(values.get("platform/0/Notifications/NumberOfUnAcknowledgedAlarms")),
            "items": {},
            "active_items": [],
        }

        platform = self.service_map("platform").get("0", {})
        items: Dict[str, Dict[str, Any]] = {}
        for key, value in platform.items():
            parts = key.split("/")
            if len(parts) >= 3 and parts[0] == "Notifications" and parts[1].isdigit():
                idx = parts[1]
                rel = "/".join(parts[2:])
                items.setdefault(idx, {})[rel] = value

        clean_items: Dict[str, Dict[str, Any]] = {}
        active_items: List[Dict[str, Any]] = []
        for idx, item in sorted(items.items(), key=lambda pair: int(pair[0])):
            type_code = int_or_none(item.get("Type"))
            clean = {
                "active": item.get("Active"),
                "acknowledged": item.get("Acknowledged"),
                "silenced": item.get("Silenced"),
                "type_code": type_code,
                "type_name": ALARM_STATE.get(type_code, "unknown") if type_code is not None else None,
                "alarm_value": clean_number(item.get("AlarmValue")),
                "datetime": item.get("DateTime"),
                "description": item.get("Description"),
                "device_name": item.get("DeviceName"),
                "service": item.get("Service"),
                "trigger": item.get("Trigger"),
                "value": item.get("Value"),
            }
            clean_items[idx] = clean
            if clean.get("active"):
                active_items.append(clean)

        summary["items"] = clean_items
        summary["active_items"] = active_items
        return summary

    def format_digital_inputs(self) -> Dict[str, Any]:
        digital = self.service_map("digitalinputs").get("0", {})
        output: Dict[str, Dict[str, Any]] = {}
        for key, value in digital.items():
            parts = key.split("/")
            if len(parts) >= 3 and parts[0] == "Devices":
                idx = parts[1]
                rel = "/".join(parts[2:])
                output.setdefault(idx, {})[sanitize_key(rel)] = value
        return output

    def format_adc_inputs(self) -> Dict[str, Any]:
        adc = self.service_map("adc").get("0", {})
        output: Dict[str, Dict[str, Any]] = {}
        for key, value in adc.items():
            parts = key.split("/")
            if len(parts) >= 3 and parts[0] == "Devices":
                idx = parts[1]
                rel = "/".join(parts[2:])
                output.setdefault(idx, {})[sanitize_key(rel)] = value
        return output

    def build_device_summaries(self) -> List[Dict[str, Any]]:
        device_services = {
            "battery": self.format_batteries(),
            "grid": self.format_grid_meters(),
            "pvinverter": self.format_pv_inverters(),
            "solarcharger": self.format_solar_chargers(),
            "vebus": self.format_vebus(),
            "temperature": self.format_temperatures(),
            "tank": self.format_tanks(),
            "genset": self.format_gensets(),
            "charger": self.format_chargers(),
            "inverter": self.format_inverters(),
        }

        devices: List[Dict[str, Any]] = []
        for service_type, instances in device_services.items():
            for instance, item in sorted(instances.items()):
                if not isinstance(item, dict):
                    continue
                devices.append(
                    {
                        "service_type": service_type,
                        "instance": instance,
                        "name": item.get("name"),
                        "product_name": item.get("product_name"),
                        "connected": item.get("connected"),
                        "power_w": item.get("power_w"),
                        "state_name": item.get("state_name") or item.get("status_name"),
                    }
                )
        return devices

    def build_dashboard(self) -> Dict[str, Any]:
        values = self.values
        active_battery = self.active_battery()

        pvinverters = self.format_pv_inverters()
        solarchargers = self.format_solar_chargers()
        grid_meters = self.format_grid_meters()
        batteries = self.format_batteries()
        vebus = self.format_vebus()
        temperatures = self.format_temperatures()

        system_state_code = int_or_none(first_value(values, ["system/0/SystemState/State", "system/0/Dc/Battery/State"]))
        ac_source_code = int_or_none(values.get("system/0/Ac/ActiveIn/Source"))

        ac_active_in_phases = phase_values(values, "system/0/Ac/ActiveIn")
        ac_grid_phases = phase_values(values, "system/0/Ac/Grid")
        ac_consumption_phases = phase_values(values, "system/0/Ac/Consumption")
        ac_consumption_on_input_phases = phase_values(values, "system/0/Ac/ConsumptionOnInput")
        ac_consumption_on_output_phases = phase_values(values, "system/0/Ac/ConsumptionOnOutput")
        ac_pv_on_grid_phases = phase_values(values, "system/0/Ac/PvOnGrid")
        ac_pv_on_output_phases = phase_values(values, "system/0/Ac/PvOnOutput")
        ac_pv_on_genset_phases = phase_values(values, "system/0/Ac/PvOnGenset")
        ac_genset_phases = phase_values(values, "system/0/Ac/Genset")

        # Grid: use the system AC grid aggregate first; fall back to grid meter.
        grid_power = first_number(values, ["system/0/Ac/Grid/L1/Power", "grid/0/Ac/Power"])
        if grid_power is None:
            grid_power = sum_phase_power(ac_grid_phases)
        if grid_power is None:
            grid_power = sum_numbers(meter.get("power_w") for meter in grid_meters.values())
        grid_power = grid_power if grid_power is not None else 0.0

        # Home/load consumption: use system consumption aggregate or phase sum.
        home_load = self.total_for_ac_group("system/0/Ac/Consumption")
        if home_load is None:
            home_load = sum_phase_power(ac_consumption_on_output_phases)
        if home_load is None:
            home_load = 0.0

        consumption_on_output = sum_phase_power(ac_consumption_on_output_phases)
        consumption_on_input = sum_phase_power(ac_consumption_on_input_phases)

        # Solar: combine DC PV/MPPT and AC PV/Fronius while avoiding double-counting.
        dc_pv_power = first_number(values, ["system/0/Dc/Pv/Power"])
        if dc_pv_power is None:
            dc_pv_power = sum_numbers(
                first_number(charger, ["Link/Yield/Power", "Yield/Power", "calculated_charge_power_w"])
                for charger in solarchargers.values()
            )

        ac_pv_on_grid_power = sum_phase_power(ac_pv_on_grid_phases)
        ac_pv_on_output_power = sum_phase_power(ac_pv_on_output_phases)
        ac_pv_on_genset_power = sum_phase_power(ac_pv_on_genset_phases)
        ac_pv_system_power = sum_numbers([ac_pv_on_grid_power, ac_pv_on_output_power, ac_pv_on_genset_power])
        pv_inverter_power = sum_numbers(inverter.get("power_w") for inverter in pvinverters.values())
        ac_pv_power = ac_pv_system_power if ac_pv_system_power is not None else pv_inverter_power
        solar_total_power = sum_numbers([dc_pv_power, ac_pv_power])

        # Battery/inverter-charger signs: keep signed value and split into dashboard-ready charge/discharge buckets.
        battery_voltage = first_value(values, ["system/0/Dc/Battery/Voltage", "battery/512/Dc/0/Voltage"])
        battery_current = first_value(values, ["system/0/Dc/Battery/Current", "battery/512/Dc/0/Current"])
        battery_power = first_number(values, ["system/0/Dc/Battery/Power", "battery/512/Dc/0/Power"])
        if battery_power is None:
            volts = as_number(battery_voltage)
            amps = as_number(battery_current)
            if volts is not None and amps is not None:
                battery_power = volts * amps
        battery_power = battery_power if battery_power is not None else 0.0

        inverter_charger_power = first_number(values, ["system/0/Dc/InverterCharger/Power", "system/0/Dc/Vebus/Power"])
        inverter_charger_current = first_number(values, ["system/0/Dc/InverterCharger/Current", "system/0/Dc/Vebus/Current"])

        active_battery_service = active_battery.get("id") or values.get("system/0/ActiveBatteryService")
        active_battery_name = active_battery.get("name") or first_value(
            values,
            ["system/0/AutoSelectedBatteryService", "battery/512/CustomName", "battery/512/ProductName"],
        )

        dashboard = {
            "system": {
                "state_code": system_state_code,
                "state_name": SYSTEM_STATE.get(system_state_code, "unknown") if system_state_code is not None else None,
                "active_source_code": ac_source_code,
                "active_source_name": AC_SOURCE.get(ac_source_code, "unknown") if ac_source_code is not None else None,
                "connected": values.get("system/0/Connected"),
                "buzzer_state": values.get("system/0/Buzzer/State"),
            },
            "power_flow": {
                "solar_total_power_w": clean_number(solar_total_power),
                "solar_dc_mppt_power_w": clean_number(dc_pv_power),
                "solar_ac_pv_inverter_power_w": clean_number(ac_pv_power),
                "solar_ac_pv_on_grid_power_w": clean_number(ac_pv_on_grid_power),
                "solar_ac_pv_on_output_power_w": clean_number(ac_pv_on_output_power),
                "solar_ac_pv_on_genset_power_w": clean_number(ac_pv_on_genset_power),
                "home_load_w": clean_number(home_load),
                "home_load_on_output_w": clean_number(consumption_on_output),
                "home_load_on_input_w": clean_number(consumption_on_input),
                "grid_power_w": clean_number(grid_power),
                "grid_import_power_w": clean_number(max_zero(grid_power)),
                "grid_export_power_w": clean_number(negative_as_positive(grid_power)),
                "grid_direction": signed_direction(grid_power, "import", "export"),
                "battery_power_w": clean_number(battery_power),
                "battery_charge_power_w": clean_number(max_zero(battery_power)),
                "battery_discharge_power_w": clean_number(negative_as_positive(battery_power)),
                "battery_direction": signed_direction(battery_power, "charging", "discharging"),
                "inverter_charger_power_w": clean_number(inverter_charger_power),
                "inverter_charger_charge_power_w": clean_number(max_zero(inverter_charger_power)),
                "inverter_charger_discharge_power_w": clean_number(negative_as_positive(inverter_charger_power)),
                "inverter_charger_direction": signed_direction(inverter_charger_power, "charging", "discharging"),
            },
            "battery": {
                "name": active_battery_name,
                "service_id": active_battery_service,
                "active_bms_instance": values.get("system/0/ActiveBmsInstance"),
                "soc_percent": clean_number(first_value(values, ["system/0/Dc/Battery/Soc", "battery/512/Soc"])),
                "soh_percent": clean_number(first_value(values, ["battery/512/Soh"])),
                "voltage_v": clean_number(active_battery.get("voltage", battery_voltage)),
                "current_a": clean_number(active_battery.get("current", battery_current)),
                "power_w": clean_number(active_battery.get("power", battery_power)),
                "charge_power_w": clean_number(max_zero(active_battery.get("power", battery_power))),
                "discharge_power_w": clean_number(negative_as_positive(active_battery.get("power", battery_power))),
                "direction": signed_direction(active_battery.get("power", battery_power), "charging", "discharging"),
                "temperature_c": clean_number(active_battery.get("temperature", first_value(values, ["system/0/Dc/Battery/Temperature", "battery/512/Dc/0/Temperature"]))),
                "state_code": clean_number(active_battery.get("state", values.get("system/0/Dc/Battery/State"))),
                "charge_voltage_v": clean_number(values.get("system/0/Dc/Battery/ChargeVoltage")),
                "time_to_go_seconds": clean_number(values.get("system/0/Dc/Battery/TimeToGo")),
                "installed_capacity_ah": clean_number(first_value(values, ["battery/512/InstalledCapacity", "battery/512/Capacity", "vebus/276/Dc/0/Capacity"])),
                "limits": {
                    "low_voltage_v": clean_number(first_value(values, ["battery/512/Info/BatteryLowVoltage", "vebus/276/BatteryOperationalLimits/BatteryLowVoltage"])),
                    "max_charge_current_a": clean_number(first_value(values, ["battery/512/Info/MaxChargeCurrent", "vebus/276/BatteryOperationalLimits/MaxChargeCurrent"])),
                    "max_charge_voltage_v": clean_number(first_value(values, ["battery/512/Info/MaxChargeVoltage", "vebus/276/BatteryOperationalLimits/MaxChargeVoltage"])),
                    "max_discharge_current_a": clean_number(first_value(values, ["battery/512/Info/MaxDischargeCurrent", "vebus/276/BatteryOperationalLimits/MaxDischargeCurrent"])),
                },
                "batteries": batteries,
            },
            "solar": {
                "total_power_w": clean_number(solar_total_power),
                "dc_mppt_power_w": clean_number(dc_pv_power),
                "dc_mppt_current_a": clean_number(values.get("system/0/Dc/Pv/Current")),
                "ac_pv_inverter_power_w": clean_number(ac_pv_power),
                "pv_inverter_power_w": clean_number(pv_inverter_power),
                "solar_charger_power_w": clean_number(sum_numbers(charger.get("link_yield_power_w") for charger in solarchargers.values())),
                "ac_pv_on_grid_power_w": clean_number(ac_pv_on_grid_power),
                "ac_pv_on_output_power_w": clean_number(ac_pv_on_output_power),
                "ac_pv_on_genset_power_w": clean_number(ac_pv_on_genset_power),
                "pv_inverters": pvinverters,
                "solar_chargers": solarchargers,
            },
            "grid": {
                "power_w": clean_number(grid_power),
                "import_power_w": clean_number(max_zero(grid_power)),
                "export_power_w": clean_number(negative_as_positive(grid_power)),
                "direction": signed_direction(grid_power, "import", "export"),
                "voltage_v": clean_number(first_value(values, ["grid/0/Ac/L1/Voltage", "system/0/Ac/Grid/L1/Voltage"])),
                "current_a": clean_number(first_value(values, ["grid/0/Ac/L1/Current", "system/0/Ac/Grid/L1/Current"])),
                "frequency_hz": clean_number(values.get("grid/0/Ac/Frequency")),
                "power_factor": clean_number(values.get("grid/0/Ac/PowerFactor")),
                "energy_forward_kwh": clean_number(values.get("grid/0/Ac/Energy/Forward")),
                "energy_reverse_kwh": clean_number(values.get("grid/0/Ac/Energy/Reverse")),
                "phases": ac_grid_phases,
                "meters": grid_meters,
            },
            "loads": {
                "home_load_w": clean_number(home_load),
                "consumption_on_output_w": clean_number(consumption_on_output),
                "consumption_on_input_w": clean_number(consumption_on_input),
                "consumption_phases": ac_consumption_phases,
                "consumption_on_output_phases": ac_consumption_on_output_phases,
                "consumption_on_input_phases": ac_consumption_on_input_phases,
            },
            "ac": {
                "active_input_phases": ac_active_in_phases,
                "grid_phases": ac_grid_phases,
                "consumption_phases": ac_consumption_phases,
                "consumption_on_input_phases": ac_consumption_on_input_phases,
                "consumption_on_output_phases": ac_consumption_on_output_phases,
                "pv_on_grid_phases": ac_pv_on_grid_phases,
                "pv_on_output_phases": ac_pv_on_output_phases,
                "pv_on_genset_phases": ac_pv_on_genset_phases,
                "genset_phases": ac_genset_phases,
            },
            "dc": {
                "system_power_w": clean_number(values.get("system/0/Dc/System/Power")),
                "battery_voltage_v": clean_number(battery_voltage),
                "battery_current_a": clean_number(battery_current),
                "battery_power_w": clean_number(battery_power),
                "vebus_power_w": clean_number(values.get("system/0/Dc/Vebus/Power")),
                "vebus_current_a": clean_number(values.get("system/0/Dc/Vebus/Current")),
                "inverter_charger_power_w": clean_number(inverter_charger_power),
                "inverter_charger_current_a": clean_number(inverter_charger_current),
                "charger_power_w": clean_number(values.get("system/0/Dc/Charger/Power")),
                "alternator_power_w": clean_number(values.get("system/0/Dc/Alternator/Power")),
                "fuel_cell_power_w": clean_number(values.get("system/0/Dc/FuelCell/Power")),
            },
            "ess": self.format_ess(),
            "vebus": vebus,
            "chargers": self.format_chargers(),
            "inverters": self.format_inverters(),
            "temperatures": temperatures,
            "tanks": self.format_tanks(),
            "gensets": self.format_gensets(),
            "hub4": self.format_hub4(),
            "logger": self.format_logger(),
            "platform": self.format_platform(),
            "notifications": self.format_notifications(),
            "io": {
                "digital_inputs": self.format_digital_inputs(),
                "adc_inputs": self.format_adc_inputs(),
            },
            "devices": self.build_device_summaries(),
            "extra": self.build_extra_dashboard_values(),
        }

        return dashboard

    # ------------------------------------------------------------------
    # Output builders
    # ------------------------------------------------------------------

    def build_status(self) -> Dict[str, Any]:
        dashboard = self.build_dashboard()
        return {
            "schema_version": SCHEMA_VERSION,
            "timestamp_utc": utc_now(),
            "connection": {
                "host": self.host,
                "url": f"wss://{self.host}:{MQTT_PORT}{MQTT_PATH}" if self.host else None,
                "connected": self.connected,
                "portal_id": self.portal_id,
                "message_count": self.message_count,
                "topic_count": len(self.values),
                "service_counts": self.service_counts(),
                "raw_output_enabled": self.raw_output_json is not None,
                "raw_output_file": str(self.raw_output_json) if self.raw_output_json else None,
            },
            "dashboard": dashboard,
        }

    def build_raw_output(self) -> Dict[str, Any]:
        raw_values = {path: normalize_json_value(value) for path, value in sorted(self.values.items())}
        raw_last_seen = {path: self.last_seen.get(path) for path in sorted(self.values)}
        raw_payloads = {path: normalize_json_value(value) for path, value in sorted(self.payloads.items())}
        decoded_json_strings = self.build_decoded_json_strings()

        raw: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "timestamp_utc": utc_now(),
            "connection": {
                "host": self.host,
                "url": f"wss://{self.host}:{MQTT_PORT}{MQTT_PATH}" if self.host else None,
                "connected": self.connected,
                "portal_id": self.portal_id,
                "message_count": self.message_count,
                "topic_count": len(raw_values),
                "service_counts": self.service_counts(),
            },
            "values_flat": raw_values,
            "values_tree": flat_to_tree(raw_values),
            "last_seen_flat": raw_last_seen,
            "last_seen_tree": flat_to_tree(raw_last_seen),
            "decoded_json_strings_flat": decoded_json_strings,
            "decoded_json_strings_tree": flat_to_tree(decoded_json_strings),
            "deleted_paths": dict(sorted(self.deleted_paths.items())),
            "services": self.build_raw_services(),
        }

        if self.include_raw_payloads:
            raw["payloads_flat"] = raw_payloads
            raw["payloads_tree"] = flat_to_tree(raw_payloads)

        return raw

    def conky_text(self, status: Dict[str, Any]) -> str:
        dashboard = status.get("dashboard", {}) if isinstance(status.get("dashboard"), dict) else {}
        connection = status.get("connection", {}) if isinstance(status.get("connection"), dict) else {}

        lines: List[Tuple[str, Any]] = []
        used: Dict[str, str] = {}
        emitted: set[str] = set()

        def add(key: str, value: Any) -> None:
            safe = unique_key(sanitize_key(key), used, key)
            if safe in emitted:
                return
            emitted.add(safe)
            lines.append((safe, value))

        def add_dict(prefix: str, data: Any, max_depth: int = 8) -> None:
            if max_depth <= 0:
                add(prefix, data)
                return
            if isinstance(data, dict):
                for key, value in sorted(data.items()):
                    if key in {"items", "active_items", "batteries", "devices"}:
                        # These are still present in status.json; Conky gets counts or explicit flattened summaries below.
                        continue
                    add_dict(f"{prefix}_{key}", value, max_depth - 1)
            elif isinstance(data, list):
                add(f"{prefix}_count", len(data))
            else:
                add(prefix, data)

        add("updated_utc", status.get("timestamp_utc"))
        add("connected", 1 if connection.get("connected") else 0)
        add("portal_id", connection.get("portal_id"))
        add("topic_count", connection.get("topic_count"))
        add("message_count", connection.get("message_count"))
        add("raw_output_enabled", 1 if connection.get("raw_output_enabled") else 0)

        # High-value top-level dashboard values first, stable names for Lua/Conky dashboards.
        add("system_state_code", nested_get(dashboard, "system", "state_code"))
        add("system_state", nested_get(dashboard, "system", "state_name"))
        add("active_source_code", nested_get(dashboard, "system", "active_source_code"))
        add("active_source", nested_get(dashboard, "system", "active_source_name"))

        for key in [
            "solar_total_power_w",
            "solar_dc_mppt_power_w",
            "solar_ac_pv_inverter_power_w",
            "home_load_w",
            "grid_power_w",
            "grid_import_power_w",
            "grid_export_power_w",
            "grid_direction",
            "battery_power_w",
            "battery_charge_power_w",
            "battery_discharge_power_w",
            "battery_direction",
            "inverter_charger_power_w",
            "inverter_charger_charge_power_w",
            "inverter_charger_discharge_power_w",
            "inverter_charger_direction",
        ]:
            add(key, nested_get(dashboard, "power_flow", key))

        for key in [
            "name",
            "service_id",
            "soc_percent",
            "soh_percent",
            "voltage_v",
            "current_a",
            "power_w",
            "charge_power_w",
            "discharge_power_w",
            "direction",
            "temperature_c",
            "state_code",
            "charge_voltage_v",
            "time_to_go_seconds",
            "installed_capacity_ah",
        ]:
            add(f"battery_{key}", nested_get(dashboard, "battery", key))

        for key in ["low_voltage_v", "max_charge_current_a", "max_charge_voltage_v", "max_discharge_current_a"]:
            add(f"battery_limit_{key}", nested_get(dashboard, "battery", "limits", key))

        for group in [
            "solar",
            "grid",
            "loads",
            "dc",
            "ess",
            "hub4",
            "logger",
            "platform",
            "notifications",
            "extra",
        ]:
            value = dashboard.get(group)
            if isinstance(value, dict):
                add_dict(group, value)

        # Per-device sections that are useful for dashboards.
        for group_name, prefix in [
            ("pv_inverters", "pvinverter"),
            ("solar_chargers", "solarcharger"),
        ]:
            group = nested_get(dashboard, "solar", group_name)
            if isinstance(group, dict):
                for instance, item in sorted(group.items()):
                    add_dict(f"{prefix}_{instance}", item)

        meters = nested_get(dashboard, "grid", "meters")
        if isinstance(meters, dict):
            for instance, item in sorted(meters.items()):
                add_dict(f"grid_meter_{instance}", item)

        vebus = dashboard.get("vebus")
        if isinstance(vebus, dict):
            for instance, item in sorted(vebus.items()):
                add_dict(f"vebus_{instance}", item)

        for group_name in ["chargers", "inverters", "temperatures", "tanks", "gensets"]:
            group = dashboard.get(group_name)
            if isinstance(group, dict):
                for instance, item in sorted(group.items()):
                    add_dict(f"{group_name}_{instance}", item)

        notifications = dashboard.get("notifications")
        if isinstance(notifications, dict):
            active_items = notifications.get("active_items")
            if isinstance(active_items, list):
                add("notifications_active_items_count", len(active_items))
                for idx, item in enumerate(active_items[:10]):
                    add_dict(f"notification_active_{idx}", item)

        devices = dashboard.get("devices")
        if isinstance(devices, list):
            add("devices_count", len(devices))
            for idx, item in enumerate(devices[:30]):
                add_dict(f"device_{idx}", item)

        return "".join(f"{key}={conky_scalar(value)}\n" for key, value in lines)

    def write_outputs(self) -> None:
        status = self.build_status()
        atomic_write_json(self.output_json, status, compact=self.compact_json)
        atomic_write_text(self.output_text, self.conky_text(status))

        if self.raw_output_json is not None:
            atomic_write_json(self.raw_output_json, self.build_raw_output(), compact=self.compact_json, mode=0o600)

        connection = status["connection"]
        if not self.reported_live_write and connection["connected"] and connection["topic_count"]:
            log(f"Wrote live GX data to {self.output_json} and {self.output_text} "
                f"({connection['message_count']} messages, {connection['topic_count']} topics).")
            self.reported_live_write = True

    def stop(self) -> None:
        self.running = False

    def run(self) -> None:
        self.client = self.create_client()
        log(f"Connecting to wss://{self.host}:{MQTT_PORT}{MQTT_PATH}")

        try:
            self.client.connect(self.host, MQTT_PORT, keepalive=60)
        except Exception as exc:
            fatal(
                "Could not open WSS MQTT connection: "
                f"{exc}\n"
                "The HTTPS login succeeded, so this usually means MQTT Access is disabled "
                "on the GX device or this Venus build does not expose MQTT through the authenticated web socket."
            )

        self.client.loop_start()
        try:
            while self.running:
                now = time.time()

                if self.connected and self.portal_id and now - self.last_keepalive >= KEEPALIVE_SECONDS:
                    self.publish_keepalive(full=not self.full_keepalive_sent)

                if now - self.last_write >= self.write_interval:
                    self.write_outputs()
                    self.last_write = now

                time.sleep(0.2)
        finally:
            self.write_outputs()
            if self.client is not None:
                self.client.loop_stop()
                self.client.disconnect()

    def load_snapshot_data(self, data: Dict[str, Any]) -> None:
        self.host = str(data.get("host") or self.host or "snapshot")
        self.portal_id = str(data.get("portal_id") or "") or None
        self.connected = False
        self.message_count = int(as_number(data.get("message_count")) or 0)

        latest_values = data.get("latest_values")
        latest_payloads = data.get("latest_payloads")
        last_seen = data.get("last_seen")

        if isinstance(latest_values, dict):
            self.values = {str(key): normalize_json_value(value) for key, value in latest_values.items()}
        if isinstance(latest_payloads, dict):
            self.payloads = {str(key): normalize_json_value(value) for key, value in latest_payloads.items()}
        else:
            self.payloads = {path: {"value": value} for path, value in self.values.items()}
        if isinstance(last_seen, dict):
            self.last_seen = {str(key): str(value) for key, value in last_seen.items() if value is not None}
        else:
            now = utc_now()
            self.last_seen = {path: now for path in self.values}


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def xdg_directory(variable: str, fallback: str) -> Path:
    base = Path(os.environ.get(variable, ""))
    return (base if base.is_absolute() else Path.home() / fallback) / APP_NAME


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog=APP_NAME, description=__doc__, allow_abbrev=False)
    parser.add_argument("--version", action="version", version=f"OctoViCon {VERSION}")
    config_help = "Settings file for configure or run (default: $XDG_CONFIG_HOME/octovicon/config.json)"
    parser.add_argument("--config", metavar="FILE", help=config_help, default=argparse.SUPPRESS)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, summary in (("configure", "Save monitor settings for this user"),
                          ("run", "Read GX telemetry or render an offline snapshot")):
        p = commands.add_parser(name, help=summary, description=summary, allow_abbrev=False,
                                argument_default=argparse.SUPPRESS)
        p.add_argument("--config", metavar="FILE", help=config_help)
        p.add_argument("--host", help="GX hostname or IP address")
        if name == "run":
            p.add_argument("host_arg", nargs="?", metavar="HOST", help="GX hostname or IP address")
            p.add_argument("--include-raw", action="store_true", help="Write the default raw diagnostic output")
        p.add_argument("--cache-dir", metavar="DIR", help="Directory for dashboard, state and session files")
        p.add_argument("--output", metavar="FILE", help="Dashboard JSON path (default: CACHE/status.json)")
        p.add_argument("--text-output", metavar="FILE", help="Conky text path (default: CACHE/conky.txt)")
        raw = p.add_mutually_exclusive_group()
        raw_names = ("--raw-output", "--output-raw") if name == "run" else ("--raw-output",)
        raw.add_argument(*raw_names, nargs="?", const=True, metavar="FILE",
                         help="Write raw diagnostics (default path: CACHE/raw.json)")
        raw.add_argument("--no-raw-output", dest="raw_output", action="store_false", help="Disable raw diagnostics")
        p.add_argument("--write-interval", type=float, metavar="SECONDS", help="Output interval (default 1; minimum 0.2)")
        p.add_argument("--compact-json", action=argparse.BooleanOptionalAction, help="Minify JSON output")
        p.add_argument("--raw-payloads", action=argparse.BooleanOptionalAction, help="Include MQTT payloads in raw exports")
        p.add_argument("--debug", action=argparse.BooleanOptionalAction, help="Log MQTT activity")
        tls = p.add_mutually_exclusive_group()
        tls.add_argument("--ca-file", metavar="PEM", help="Verify GX TLS against this certificate bundle")
        tls.add_argument("--insecure", action=argparse.BooleanOptionalAction,
                         help="Skip GX TLS certificate verification when no certificate is pinned (unsafe)")
        if name == "run":
            tls.add_argument("--trust-new-certificate", action="store_true",
                             help="Review and approve a changed local GX certificate in a terminal")
            p.add_argument("--reset-auth", action="store_true", help="Discard the saved login and authenticate in a terminal")
            p.add_argument("--load-snapshot", metavar="FILE", help="Render a raw snapshot without connecting to the GX")
    for command, summary in (
        ("start", "Start the service"), ("stop", "Stop the service"), ("restart", "Restart the service"),
        ("status", "Show user service status"), ("enable", "Enable on future user sessions"),
        ("disable", "Disable on future user sessions"), ("logs", "Read the service journal"),
    ):
        p = commands.add_parser(command, help=summary, description=summary, allow_abbrev=False)
        if command in {"enable", "disable"}:
            p.add_argument("--now", action="store_true", help="Also start or stop the service immediately")
        if command == "logs":
            p.add_argument("-f", "--follow", action="store_true", help="Follow new journal entries")
    args = parser.parse_args(argv)
    if getattr(args, "host_arg", None) and not getattr(args, "host", None):
        args.host = args.host_arg
    if getattr(args, "include_raw", False) and not hasattr(args, "raw_output"):
        args.raw_output = True
    if hasattr(args, "config") and args.command not in {"configure", "run"}:
        parser.error("--config applies to configure and run; the user service reads the default configuration")
    return args


def validate_host(host: str) -> str:
    if host.startswith("[") and host.endswith("]"):
        return str(ipaddress.IPv6Address(host[1:-1]))
    try:
        return str(ipaddress.ip_address(host))
    except ValueError:
        pass
    if (len(host) > 253 or not all(re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", label)
                                   for label in host.removesuffix(".").split("."))):
        raise ValueError("host must be a hostname or IP address without a scheme, port or path")
    return host.lower()


def read_config(path: Path) -> Dict[str, Any]:
    try:
        with path.open(encoding="utf-8") as handle:
            config = json.load(handle)
    except FileNotFoundError:
        return {}
    except (ValueError, OSError) as exc:
        raise ValueError(f"Could not read settings from {path}: {exc}") from exc
    if not isinstance(config, dict):
        raise ValueError(f"Expected a JSON object in {path}")
    return config


def monitor_settings(args: argparse.Namespace, config_path: Path) -> Dict[str, Any]:
    defaults = {
        "host": None, "cache_dir": str(xdg_directory("XDG_CACHE_HOME", ".cache")),
        "output": None, "text_output": None, "raw_output": False,
        "write_interval": DEFAULT_WRITE_INTERVAL, "compact_json": False, "raw_payloads": True,
        "debug": False, "ca_file": None, "insecure": False,
    }
    configured = read_config(config_path)
    unknown = set(configured) - defaults.keys()
    if unknown:
        raise ValueError(f"Unknown configuration settings: {', '.join(sorted(unknown))}")
    result = {**defaults, **configured, **{k: v for k, v in vars(args).items() if k in defaults}}
    if hasattr(args, "ca_file"):
        result["insecure"] = False
    for key in ("compact_json", "raw_payloads", "debug", "insecure"):
        if not isinstance(result[key], bool):
            raise ValueError(f"{key} must be true or false")
    for key in ("host", "cache_dir", "output", "text_output", "ca_file", "raw_output"):
        value = result[key]
        if key == "raw_output" and isinstance(value, bool):
            continue
        if value is None and key not in ("cache_dir", "raw_output"):
            continue
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key} must be a nonempty string")
        result[key] = validate_host(value) if key == "host" else str(expand(value))
    interval = result["write_interval"]
    if (isinstance(interval, bool) or not isinstance(interval, (float, int)) or
            not math.isfinite(interval) or interval < 0.2):
        raise ValueError("write_interval must be a finite number of at least 0.2 seconds")
    return result


def monitor_paths(settings: Dict[str, Any], config: Path, snapshot: Optional[str]) -> Tuple[Path, Path, Optional[Path]]:
    cache = Path(settings["cache_dir"])
    status = Path(settings["output"] or cache / "status.json")
    text = Path(settings["text_output"] or cache / "conky.txt")
    raw_arg = settings["raw_output"]
    raw = cache / "raw.json" if raw_arg is True else (Path(raw_arg) if raw_arg else None)
    paths = [config, cache / "auth.json", cache / "state.json", status, text]
    if raw:
        paths.append(raw)
    if snapshot:
        paths.append(expand(snapshot))
    if settings["ca_file"]:
        paths.append(Path(settings["ca_file"]))
    resolved = [p.resolve() for p in paths]
    trust = (xdg_directory("XDG_CONFIG_HOME", ".config") / "trusted-certificates").resolve()
    if any(p.is_relative_to(trust) for p in [*resolved, cache.resolve()]):
        raise ValueError("Keep the certificate trust directory separate from configuration, cache and output files")
    if len(set(resolved)) != len(resolved) or cache.resolve() in resolved:
        raise ValueError("Configuration, output, session, state, certificate and snapshot paths must be distinct")
    return status, text, raw


def operate_service(args: argparse.Namespace) -> int:
    service = f"{APP_NAME}.service"
    if args.command == "logs":
        command = ["journalctl", "--user", "--unit", service]
        if args.follow:
            command.append("--follow")
    else:
        command = ["systemctl", "--user", args.command]
        if getattr(args, "now", False):
            command.append("--now")
        command.append(service)
    return subprocess.run(command, check=False).returncode


def main(argv: List[str]) -> int:
    args = parse_args(argv)
    config_path = (expand(args.config) if hasattr(args, "config")
                   else xdg_directory("XDG_CONFIG_HOME", ".config") / "config.json")
    try:
        if args.command not in {"configure", "run"}:
            return operate_service(args)
        settings = monitor_settings(args, config_path)
        snapshot = getattr(args, "load_snapshot", None)
        status, text, raw = monitor_paths(settings, config_path, snapshot)
        if not settings["host"] and not snapshot:
            raise ValueError("Set a GX host with octovicon configure --host HOST")
        if args.command == "configure":
            save_private_json(config_path, settings)
            print(f"Saved settings to {config_path}")
            return 0
        if snapshot and (getattr(args, "reset_auth", False) or getattr(args, "trust_new_certificate", False)):
            raise ValueError("--reset-auth and --trust-new-certificate cannot be used with --load-snapshot")
        cache_dir = Path(settings["cache_dir"])
        cache_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        monitor = VictronMonitor(
            host=settings["host"] or "snapshot", session_cookie="", output_json=status, output_text=text,
            raw_output_json=raw, state_file=cache_dir / "state.json", write_interval=settings["write_interval"],
            compact_json=settings["compact_json"], include_raw_payloads=settings["raw_payloads"], debug=settings["debug"],
        )
        if snapshot:
            data = load_json(expand(snapshot))
            if not data:
                raise ValueError(f"Could not read snapshot JSON: {snapshot}")
            # Feed the existing raw export format into the monitor's snapshot reader.
            if isinstance(data.get("values_flat"), dict):
                connection = data.get("connection", {})
                if not isinstance(connection, dict):
                    raise ValueError("Snapshot connection must be an object")
                data = {**connection, "latest_values": data["values_flat"],
                        "latest_payloads": data.get("payloads_flat"), "last_seen": data.get("last_seen_flat")}
            if not isinstance(data.get("latest_values"), dict):
                raise ValueError("Snapshot must contain a latest_values or values_flat object")
            monitor.load_snapshot_data(data)
            monitor.write_outputs()
            log(f"Wrote {status} and {text}")
            return 0
        if mqtt is None:
            raise ValueError("Install python3-paho-mqtt to connect to a GX device")
        # Do not trust session or portal files in directories writable by other users.
        info = cache_dir.stat()
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            raise ValueError(f"Choose a cache directory you own that others cannot write: {cache_dir}")
        log(f"Starting OctoViCon for {monitor.host}")
        log(f"Dashboard JSON output -> {monitor.output_json}")
        log(f"Conky output -> {monitor.output_text}")
        if monitor.raw_output_json is not None:
            log(f"Raw diagnostic output -> {monitor.raw_output_json}")
        auth_file = cache_dir / "auth.json"
        context, changed = octovicon_tls.prepare_tls(
            monitor.host, xdg_directory("XDG_CONFIG_HOME", ".config") / "trusted-certificates",
            settings["ca_file"], settings["insecure"], getattr(args, "trust_new_certificate", False),
            has_session=auth_file.exists(),
        )
        monitor.tls_context = context
        monitor.session_cookie = ensure_session(
            monitor.host, auth_file, changed or getattr(args, "reset_auth", False), context,
        )["session_cookie"]
        def handle_signal(signum: int, frame: Any) -> None:
            log("Stopping OctoViCon")
            monitor.stop()

        signal.signal(signal.SIGINT, handle_signal)
        signal.signal(signal.SIGTERM, handle_signal)
        if sys.stdin.isatty():
            log("Monitoring continuously. Press Ctrl+C to stop.")
        monitor.run()
        return 0
    except (ValueError, FileNotFoundError, PermissionError) as exc:
        print(f"{APP_NAME}: {exc}", file=sys.stderr)
        return 2
    except (OSError, RuntimeError) as exc:
        print(f"{APP_NAME}: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
