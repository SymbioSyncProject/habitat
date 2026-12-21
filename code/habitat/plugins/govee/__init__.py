"""
Local BLE control for a small, explicitly verified set of Govee lights.

This plugin deliberately keeps three different facts separate:

1. Habitat requested a color/power/brightness change.
2. the operating system accepted a BLE write-without-response;
3. the lamp changed, and the room was perceived as intended.

Only (1) and, on a successful Bleak call, (2) are available here. Govee's
control characteristic does not acknowledge these writes, so this code never
reports observed light state.

Protocol provenance (both MIT licensed, inspected 2026-07-29):

* RishaanJ/govee-mcp, commit 48964e706091161a154be93eb3167bc0b4dee42c
  - independently tested H617A RGBIC packet shape and control UUID
* homebridge-plugins/homebridge-govee,
  commit 088fb629eac7d64f1736e67ba6dcbbf850c9bac8
  - 20-byte/XOR framing, default RGB command, UUIDs, and brightness scaling

No cloud service, Govee account, or API key is used.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import re
import time
from typing import Any

from bleak import BleakClient

from ..base import Device, DeviceCapability, DeviceInfo


CONTROL_SERVICE_UUID = "00010203-0405-0607-0809-0a0b0c0d1910"
CONTROL_WRITE_UUID = "00010203-0405-0607-0809-0a0b0c0d2b11"
CONTROL_WRITE_UUID_ALT = "00010203-0405-0607-0809-0a0b0c0d2b10"


class UnsupportedModel(ValueError):
    """Raised before a write when a model's packet dialect is not verified."""


@dataclass(frozen=True)
class ProtocolProfile:
    model: str
    color_mode: str
    brightness_wire_max: int
    write_uuid: str = CONTROL_WRITE_UUID


PROTOCOLS = {
    # Default Govee RGB packet. H6008 is RGBWW hardware, but this first pass
    # intentionally exposes only the verified RGB path, not color temperature.
    "H6008": ProtocolProfile(
        model="H6008",
        color_mode="legacy_rgb_02",
        brightness_wire_max=0xFF,
    ),
    # RGBIC all-segment packet verified by the H617A implementation above.
    "H617A": ProtocolProfile(
        model="H617A",
        color_mode="rgbic_all_segments_15",
        brightness_wire_max=100,
    ),
}

_MODEL_RE = re.compile(
    r"(?<![0-9A-Z])(H[0-9A-Z]{4})(?![0-9A-Z])",
    re.IGNORECASE,
)


def build_frame(*data: int) -> bytes:
    """Build 19 payload bytes followed by their XOR checksum."""
    if len(data) > 19:
        raise ValueError("Govee payload cannot exceed 19 bytes")
    if any(not isinstance(value, int) or not 0 <= value <= 0xFF for value in data):
        raise ValueError("Govee packet values must be integer bytes")

    packet = bytearray(19)
    packet[:len(data)] = bytes(data)
    checksum = 0
    for value in packet:
        checksum ^= value
    packet.append(checksum)
    return bytes(packet)


def power_frame(on: bool) -> bytes:
    return build_frame(0x33, 0x01, 0x01 if on else 0x00)


def brightness_frame(percent: int, profile: ProtocolProfile) -> bytes:
    pct = max(0, min(100, int(percent)))
    wire_value = int((pct / 100) * profile.brightness_wire_max)
    return build_frame(0x33, 0x04, wire_value)


def color_frame(rgb: tuple[int, int, int], profile: ProtocolProfile) -> bytes:
    r, g, b = rgb
    if any(not isinstance(value, int) or not 0 <= value <= 255 for value in rgb):
        raise ValueError("RGB channels must be integers from 0 through 255")

    if profile.color_mode == "legacy_rgb_02":
        return build_frame(0x33, 0x05, 0x02, r, g, b)
    if profile.color_mode == "rgbic_all_segments_15":
        return build_frame(
            0x33, 0x05, 0x15, 0x01, r, g, b,
            0x00, 0x00, 0x00, 0x00, 0x00, 0xFF, 0x7F,
        )
    raise UnsupportedModel(f"unsupported color mode: {profile.color_mode}")


def parse_rgb(params: dict[str, Any]) -> tuple[int, int, int]:
    """Accept #RRGGBB or separate r/g/b values, without named-color guessing."""
    if params.get("hex") is not None:
        value = str(params["hex"]).strip()
        if value.startswith("#"):
            value = value[1:]
        if not re.fullmatch(r"[0-9a-fA-F]{6}", value):
            raise ValueError("hex color must contain exactly six hexadecimal digits")
        return tuple(int(value[index:index + 2], 16) for index in (0, 2, 4))

    missing = [channel for channel in ("r", "g", "b") if channel not in params]
    if missing:
        raise ValueError("provide either hex=#RRGGBB or r, g, and b")
    try:
        rgb = tuple(int(params[channel]) for channel in ("r", "g", "b"))
    except (TypeError, ValueError) as exc:
        raise ValueError("RGB channels must be integers from 0 through 255") from exc
    if any(not 0 <= value <= 255 for value in rgb):
        raise ValueError("RGB channels must be integers from 0 through 255")
    return rgb


def _parse_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in {"on", "true", "yes", "1"}:
            return True
        if normalized in {"off", "false", "no", "0"}:
            return False
    raise ValueError("power requires on=true or on=false")


def _normalize_uuid(value: str) -> str:
    return str(value).replace("-", "").lower()


class GoveeLightDevice(Device):
    """Direct local BLE control for verified H6008 and H617A packet dialects."""

    _model_overrides: dict[str, str] = {}

    def __init__(self, info: DeviceInfo):
        super().__init__(info)
        self._client: BleakClient | None = None
        self._write_uuid: str = ""
        self._connected_at: float = 0.0
        self._last_request_at: float = 0.0
        self._last_requested_power: bool | None = None
        self._last_requested_brightness: int | None = None
        self._last_requested_color: tuple[int, int, int] | None = None
        self._last_meaning: str = ""
        self._last_packet_hex: str = ""
        self._write_lock = asyncio.Lock()
        self._model = self._infer_model()

    @classmethod
    def device_type_name(cls) -> str:
        return "govee"

    @classmethod
    def tab_label(cls) -> str:
        return "govee"

    @classmethod
    def tab_description(cls) -> str:
        return (
            "Local BLE color, brightness, and power requests for verified "
            "Govee H6008 bulbs and H617A RGBIC strips."
        )

    @classmethod
    def scan_filter(cls, name: str, address: str) -> bool:
        advertised = (name or "").upper()
        return (
            any(marker in advertised for marker in ("GOVEE", "IHOMENT", "MINGER"))
            or "H6008" in advertised
            or "H617A" in advertised
        )

    @classmethod
    def configure(cls, config: dict) -> None:
        """Allow an explicit address/name -> model mapping when ads omit a model."""
        raw = (config or {}).get("model_overrides", {})
        overrides: dict[str, str] = {}
        if isinstance(raw, dict):
            for key, value in raw.items():
                model = str(value).strip().upper()
                if model in PROTOCOLS:
                    overrides[str(key).strip().upper()] = model
        cls._model_overrides = overrides

    @classmethod
    def config_status(cls) -> list[dict]:
        return [
            {
                "label": "transport",
                "value": "local BLE only",
                "ok": True,
                "detail": "No Govee cloud account or API key is used.",
            },
            {
                "label": "verified packet profiles",
                "value": "H6008, H617A",
                "ok": True,
                "detail": (
                    "Other advertised Govee devices may be discovered, but "
                    "actuation is refused until their packet dialect is named."
                ),
            },
            {
                "label": "model overrides",
                "value": str(len(cls._model_overrides)),
                "ok": True,
                "detail": "Optional explicit mappings from address or advertised name.",
            },
        ]

    def _infer_model(self) -> str:
        candidates = [
            self.address,
            self.name,
            str(self.info.extra.get("advertised_name", "")),
            str(self.info.extra.get("model", "")),
        ]
        for candidate in candidates:
            override = self._model_overrides.get(candidate.strip().upper())
            if override:
                return override
        for candidate in candidates:
            match = _MODEL_RE.search(candidate)
            if match:
                return match.group(1).upper()
        return ""

    @property
    def _profile(self) -> ProtocolProfile | None:
        return PROTOCOLS.get(self._model)

    async def _discover_write_characteristic(self, client: BleakClient) -> str:
        desired = self._profile.write_uuid if self._profile else CONTROL_WRITE_UUID
        alternatives = [desired, CONTROL_WRITE_UUID, CONTROL_WRITE_UUID_ALT]
        normalized = {_normalize_uuid(value): value for value in alternatives}

        for service in client.services:
            for characteristic in service.characteristics:
                match = normalized.get(_normalize_uuid(characteristic.uuid))
                if match:
                    return characteristic.uuid
        return ""

    async def connect(self) -> bool:
        self.emit_event("CONNECTING", self.address)
        try:
            ble_device = self.info.extra.get("ble_device", self.address)
            client = BleakClient(
                ble_device,
                disconnected_callback=self._handle_disconnect,
            )
            await client.connect(timeout=15.0)
            self._client = client
            self._write_uuid = await self._discover_write_characteristic(client)
            if not self._write_uuid:
                self.emit_event(
                    "CONNECT_FAIL",
                    "Govee control characteristic not found; no write attempted",
                )
                await client.disconnect()
                self._client = None
                return False

            self.connected = True
            self._connected_at = time.time()
            model_note = self._model or "unknown model (writes gated)"
            self.emit_event("CONNECTED", f"{self.address} ({model_note})")
            return True
        except Exception as exc:
            self.emit_event("CONNECT_FAIL", str(exc))
            self.connected = False
            self._client = None
            return False

    async def disconnect(self):
        # Disconnect is deliberately state-neutral: do not turn a room light off.
        client = self._client
        self.connected = False
        self._client = None
        if client and client.is_connected:
            try:
                await client.disconnect()
            except Exception as exc:
                self.emit_event("WARN", f"disconnect failed: {exc}")
        self.emit_event("DISCONNECTED", self.address)

    def _handle_disconnect(self, client: BleakClient):
        self.connected = False
        self._client = None
        self.emit_event("DISCONNECT", self.address)
        if self._on_disconnect:
            self._on_disconnect(self)

    def _result(
        self,
        *,
        request: str,
        ok: bool,
        stage: str,
        packet: bytes | None = None,
        error: str | None = None,
        **extra,
    ) -> dict:
        attempted = stage not in {"device_not_connected", "api_rejected"}
        result = {
            "ok": ok,
            "stage": stage,
            "request": request,
            "model": self._model or None,
            "transport": "ble_write_without_response" if attempted else None,
            "hardware_ack": None,
            "observed_effect": None,
            "state_truth": "last_requested_not_observed",
        }
        if packet is not None:
            result["protocol_request_hex"] = packet.hex(" ")
        if attempted:
            result["truth_note"] = (
                "The local BLE stack accepted a write-without-response. "
                "The light did not acknowledge it, and no physical room effect "
                "was observed by Habitat."
                if ok
                else "The BLE write failed; no hardware or room effect is known."
            )
        else:
            result["intended_transport"] = "ble_write_without_response"
            result["truth_note"] = (
                "No BLE write was attempted; no hardware or room effect is known."
            )
        if error:
            result["error"] = error
        result.update(extra)
        return result

    def _reject(self, request: str, error: str) -> dict:
        return self._result(
            request=request,
            ok=False,
            stage="api_rejected",
            error=error,
        )

    async def _write(self, packet: bytes, request: str, **extra) -> dict:
        client = self._client
        if not self.connected or client is None:
            return self._result(
                request=request,
                ok=False,
                stage="device_not_connected",
                error="not connected",
                **extra,
            )
        try:
            async with self._write_lock:
                await client.write_gatt_char(
                    self._write_uuid,
                    packet,
                    response=False,
                )
            self._last_request_at = time.time()
            self._last_packet_hex = packet.hex(" ")
            self.emit_event("TX", f"{request}: {self._last_packet_hex}")
            return self._result(
                request=request,
                ok=True,
                stage="transport_write_accepted",
                packet=packet,
                **extra,
            )
        except Exception as exc:
            self.emit_event("WRITE_FAIL", f"{request}: {exc}")
            if not client.is_connected:
                self.connected = False
                self._client = None
                if self._on_disconnect:
                    self._on_disconnect(self)
            return self._result(
                request=request,
                ok=False,
                stage="transport_write_failed",
                packet=packet,
                error=str(exc),
                **extra,
            )

    def _require_profile(self, request: str) -> ProtocolProfile | dict:
        profile = self._profile
        if profile is None:
            return self._reject(
                request,
                (
                    f"advertised model {self._model or 'unknown'} has no verified "
                    "packet profile; add an explicit verified profile or model override"
                ),
            )
        return profile

    async def send_request(self, request: str, **kwargs) -> dict:
        request = (request or "").strip().lower()

        if request == "state":
            return {
                "ok": True,
                "stage": "local_state_only",
                "request": request,
                "hardware_ack": None,
                "observed_effect": None,
                "truth_note": (
                    "Returned Habitat's last-requested values; no device read "
                    "or room observation was performed."
                ),
                "status": self.get_status(),
            }

        profile_or_error = self._require_profile(request)
        if isinstance(profile_or_error, dict):
            return profile_or_error
        profile = profile_or_error

        try:
            if request in {"on", "off", "power"}:
                on = request == "on" if request != "power" else _parse_bool(kwargs.get("on"))
                result = await self._write(power_frame(on), request, requested_power=on)
                if result.get("ok"):
                    self._last_requested_power = on
                return result

            if request == "brightness":
                percent = int(kwargs.get("percent", kwargs.get("brightness")))
                if not 0 <= percent <= 100:
                    raise ValueError("brightness percent must be from 0 through 100")
                result = await self._write(
                    brightness_frame(percent, profile),
                    request,
                    requested_brightness_percent=percent,
                    brightness_wire_max=profile.brightness_wire_max,
                )
                if result.get("ok"):
                    self._last_requested_brightness = percent
                return result

            if request == "color":
                rgb = parse_rgb(kwargs)
                meaning = str(kwargs.get("meaning", kwargs.get("name", ""))).strip()[:160]
                result = await self._write(
                    color_frame(rgb, profile),
                    request,
                    requested_rgb=list(rgb),
                    requested_hex="#%02x%02x%02x" % rgb,
                    meaning=meaning,
                    color_mode=profile.color_mode,
                )
                if result.get("ok"):
                    self._last_requested_color = rgb
                    self._last_meaning = meaning
                return result

            if request == "stop":
                # Habitat's global Stop is an emergency action. For a light,
                # the least surprising safe state is power off.
                result = await self._write(
                    power_frame(False),
                    request,
                    requested_power=False,
                    stop_semantics="power_off",
                )
                if result.get("ok"):
                    self._last_requested_power = False
                return result
        except (TypeError, ValueError) as exc:
            return self._reject(request, str(exc))

        return self._reject(
            request,
            "supported requests: on, off, power, brightness, color, state, stop",
        )

    def get_capabilities(self) -> list[DeviceCapability]:
        # The current shared enum has one LED capability rather than separate
        # ambient-color/brightness entries; status carries the precise surface.
        return [DeviceCapability.LED]

    def get_status(self) -> dict:
        now = time.time()
        color = self._last_requested_color
        return {
            "model": self._model or None,
            "protocol_supported": self._profile is not None,
            "color_mode": self._profile.color_mode if self._profile else None,
            "advertised_name": self.info.extra.get("advertised_name", self.name),
            "control_service_uuid": CONTROL_SERVICE_UUID,
            "write_characteristic_uuid": self._write_uuid or None,
            "last_requested_power": self._last_requested_power,
            "last_requested_brightness_percent": self._last_requested_brightness,
            "last_requested_rgb": list(color) if color is not None else None,
            "last_requested_hex": (
                "#%02x%02x%02x" % color if color is not None else None
            ),
            "last_meaning": self._last_meaning,
            "state_truth": "last_requested_not_observed",
            "connected_at": self._connected_at or None,
            "uptime_seconds": (
                round(now - self._connected_at, 1) if self._connected_at else 0
            ),
            "last_request_seconds_ago": (
                round(now - self._last_request_at, 1)
                if self._last_request_at else None
            ),
        }

    async def keepalive(self):
        # No proven, non-actuating, model-independent status query is used.
        return None

    @classmethod
    def control_html(cls) -> str:
        return """
    <div class="card">
        <div class="card-header">
            <span class="card-title">Target light</span>
            <select id="govee-device-selector" onchange="goveeUpdateStatus()">
                <option value="all">All connected Govee lights</option>
            </select>
        </div>
        <p style="font-size: 0.8rem; color: var(--text-dim); margin: 10px 0 0;">
            H6008 and H617A only until another packet dialect is verified.
            A successful result means transport acceptance, not observed room state.
        </p>
    </div>

    <div class="control-grid">
        <div class="card">
            <div class="card-title">Color</div>
            <div style="display: flex; gap: 12px; align-items: center; margin-top: 14px;">
                <input type="color" id="govee-color-picker" value="#4b1f6f"
                    oninput="goveeColorChanged()" style="width: 68px; height: 48px;">
                <code id="govee-color-hex">#4b1f6f</code>
            </div>
            <label for="govee-color-meaning"
                style="display: block; font-size: 0.8rem; color: var(--text-dim); margin-top: 12px;">
                Name / meaning (preserved with the request)
            </label>
            <input id="govee-color-meaning" type="text"
                value="predator-at-the-threshold" maxlength="160"
                style="width: 100%; margin: 6px 0 12px;">
            <button class="btn btn-primary" onclick="goveeSendColor()"
                style="width: 100%;">Apply color</button>
        </div>

        <div class="card">
            <div class="card-title">Brightness</div>
            <div class="slider-group" style="margin-top: 14px;">
                <div class="slider-label">
                    <span>Requested brightness</span>
                    <span class="slider-value" id="govee-brightness-value">35%</span>
                </div>
                <input type="range" id="govee-brightness-slider"
                    min="0" max="100" value="35"
                    oninput="document.getElementById('govee-brightness-value').textContent = this.value + '%'">
            </div>
            <button class="btn btn-primary" onclick="goveeSendBrightness()"
                style="width: 100%;">Set brightness</button>
        </div>

        <div class="card">
            <div class="card-title">Power</div>
            <div style="display: flex; gap: 8px; margin-top: 14px;">
                <button class="btn btn-success" onclick="goveeSendPower(true)"
                    style="flex: 1;">On</button>
                <button class="btn btn-danger" onclick="goveeSendPower(false)"
                    style="flex: 1;">Off</button>
            </div>
            <p style="font-size: 0.8rem; color: var(--text-dim); margin-top: 12px;">
                Habitat's global emergency Stop also requests power off.
                Disconnecting Habitat leaves the light as it is.
            </p>
        </div>
    </div>

    <div class="card">
        <div class="card-title">Light status</div>
        <div id="govee-device-status" class="device-status-detail"
            style="margin-top: 10px;">No Govee light connected.</div>
    </div>

    <div class="card">
        <div class="card-title">Last request result</div>
        <div id="govee-request-result" class="device-status-detail"
            style="margin-top: 10px;">None this browser session.</div>
    </div>
"""

    @classmethod
    def control_js(cls) -> str:
        return """
// === Govee local BLE controls ===
var goveeLastRequestResult = null;

function goveeGetTarget() {
    var select = document.getElementById('govee-device-selector');
    return select ? select.value : 'all';
}

function goveeColorChanged() {
    var picker = document.getElementById('govee-color-picker');
    var label = document.getElementById('govee-color-hex');
    if (picker && label) label.textContent = picker.value.toLowerCase();
}

function goveeSendRequest(request, params) {
    var address = goveeGetTarget();
    goveeLastRequestResult = {
        target: deviceDisplayName(address || 'all'),
        ok: true,
        stage: 'request_sent_waiting_for_result',
        truth: 'Request reached the local bridge; waiting for its transport result.'
    };
    goveeRenderRequestResult();
    sendWS({
        action: 'request',
        address: address,
        request: request,
        params: params || {},
        actor: 'Local UI'
    });
}

function goveeSendColor() {
    var picker = document.getElementById('govee-color-picker');
    var meaning = document.getElementById('govee-color-meaning');
    goveeSendRequest('color', {
        hex: picker.value,
        meaning: meaning ? meaning.value : ''
    });
}

function goveeSendBrightness() {
    var slider = document.getElementById('govee-brightness-slider');
    goveeSendRequest('brightness', { percent: parseInt(slider.value) });
}

function goveeSendPower(on) {
    goveeSendRequest('power', { on: !!on });
}

function goveeUpdateSelector(devices) {
    var select = document.getElementById('govee-device-selector');
    if (!select) return;
    var current = select.value;
    select.replaceChildren(new Option('All connected Govee lights', 'all'));
    Object.entries(devices || {}).forEach(function(entry) {
        var address = entry[0], device = entry[1];
        if (device.connected && device.device_type === 'govee') {
            select.add(new Option((device.name || address) + ' (' + address + ')', address));
        }
    });
    if (current && Array.from(select.options).some(function(option) {
        return option.value === current;
    })) {
        select.value = current;
    }
}

function goveeSummarizeResult(msg) {
    var result = msg && msg.result;
    if (!result) return null;
    var target = deviceDisplayName(msg.address || 'all');
    if (!result.stage) {
        var entries = Object.entries(result || {});
        var failed = entries.filter(function(entry) {
            return entry[1] && entry[1].ok === false;
        }).length;
        return {
            target: target,
            ok: entries.length > 0 && failed === 0,
            stage: failed ? 'one_or_more_failed' : 'multi_device_result',
            truth: entries.length + ' per-device result(s); ' + failed +
                ' failed. Each is a transport result, not observed room state.'
        };
    }
    return {
        target: target,
        ok: result.ok === true,
        stage: result.stage || 'unknown',
        truth: result.truth_note || 'Inspect stage; ok alone is not enough.',
        requested: result.requested_hex ||
            (result.requested_brightness_percent !== undefined
                ? result.requested_brightness_percent + '%'
                : (result.requested_power !== undefined
                    ? (result.requested_power ? 'on' : 'off')
                    : ''))
    };
}

function goveeRenderRequestResult() {
    var panel = document.getElementById('govee-request-result');
    if (!panel) return;
    if (!goveeLastRequestResult) {
        panel.textContent = 'None this browser session.';
        return;
    }
    var result = goveeLastRequestResult;
    var color = result.ok ? 'var(--success)' : 'var(--danger)';
    var lines = [
        '<div>Target: ' + esc(result.target || 'unknown') + '</div>',
        '<div>Stage: <span style="color: ' + color + '">' +
            esc(result.stage || 'unknown') + '</span></div>'
    ];
    if (result.requested) lines.push('<div>Requested: ' + esc(result.requested) + '</div>');
    lines.push('<div style="white-space: normal; margin-top: 4px;">' +
        esc(result.truth || '') + '</div>');
    panel.innerHTML = lines.join('');
}

function goveeUpdateStatus() {
    var select = document.getElementById('govee-device-selector');
    var panel = document.getElementById('govee-device-status');
    if (!select || !panel) return;
    var address = select.value;
    if (address === 'all') {
        var count = Object.values(deviceState.devices || {}).filter(function(device) {
            return device.connected && device.device_type === 'govee';
        }).length;
        panel.innerHTML = esc(count + ' Govee light(s) connected. Select one for its last-requested state.');
        goveeRenderRequestResult();
        return;
    }
    var device = (deviceState.devices || {})[address];
    if (!device) {
        panel.textContent = 'Light not found.';
        goveeRenderRequestResult();
        return;
    }
    var status = device.status || {};
    var lines = [
        'Model: ' + (status.model || 'unknown'),
        'Protocol profile: ' + (status.protocol_supported ? (status.color_mode || 'supported') : 'not verified; writes gated'),
        'Last requested power: ' + (status.last_requested_power === null ? 'none' : (status.last_requested_power ? 'on' : 'off')),
        'Last requested brightness: ' + (status.last_requested_brightness_percent === null ? 'none' : status.last_requested_brightness_percent + '%'),
        'Last requested color: ' + (status.last_requested_hex || 'none'),
        'Meaning: ' + (status.last_meaning || 'none'),
        'State truth: ' + (status.state_truth || 'last_requested_not_observed')
    ];
    panel.innerHTML = lines.map(function(line) {
        return '<div>' + esc(line) + '</div>';
    }).join('');
    goveeRenderRequestResult();
}

if (!window._pluginRequestResultHooks) window._pluginRequestResultHooks = [];
window._pluginRequestResultHooks.push(function(msg) {
    goveeLastRequestResult = goveeSummarizeResult(msg);
    goveeRenderRequestResult();
});

if (!window._pluginStatusHooks) window._pluginStatusHooks = [];
window._pluginStatusHooks.push(function(data) {
    goveeUpdateSelector(data.devices);
    goveeUpdateStatus();
});
"""

    @classmethod
    def skill_section(cls, devices: list[dict], base_url: str) -> str:
        if devices:
            device_lines = "\n".join(
                "- `{address}` - {name} ({model}; state is last-requested, not observed)".format(
                    address=device.get("address", ""),
                    name=device.get("name", "Govee light"),
                    model=(device.get("status") or {}).get("model") or "unknown model",
                )
                for device in devices
            )
        else:
            device_lines = "- No Govee light is currently connected."

        return (
            "## Govee ambient lights\n\n"
            "These are room lights reached locally over BLE. They are an "
            "environmental expression channel: color can carry mood, attention, "
            "humor, pacing, or a participant-chosen meaning. Do not treat a "
            "preset color dictionary as universal.\n\n"
            f"{device_lines}\n\n"
            "### Truth boundary\n\n"
            "A successful control result has stage "
            "`transport_write_accepted`: Windows accepted a BLE "
            "write-without-response. It does **not** prove the lamp changed, "
            "that the room looked as intended, or that a person perceived the "
            "meaning you attached. Inspect `stage`, `truth_note`, and the human "
            "response.\n\n"
            "Only H6008 and H617A packet profiles are enabled. Unknown models "
            "must be verified or explicitly mapped before Habitat will write.\n\n"
            "### Requests\n\n"
            f"- Power: `POST {base_url}/api/device/ADDRESS/request` with "
            '`{"request":"power","params":{"on":true},"actor":"NAME"}`\n'
            f"- Brightness: `POST {base_url}/api/device/ADDRESS/request` with "
            '`{"request":"brightness","params":{"percent":35},"actor":"NAME"}`\n'
            f"- Color: `POST {base_url}/api/device/ADDRESS/request` with "
            '`{"request":"color","params":{"hex":"#4b1f6f",'
            '"meaning":"predator-at-the-threshold"},"actor":"NAME"}`\n'
            f"- Last-requested state: `POST {base_url}/api/device/ADDRESS/request` "
            'with `{"request":"state","params":{},"actor":"NAME"}`\n\n'
            "Disconnecting leaves the room light unchanged. Habitat's global "
            "emergency Stop requests power off. There is no cloud login and no "
            "silent background color change."
        )
