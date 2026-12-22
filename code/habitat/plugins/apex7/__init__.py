"""
SteelSeries Apex 7 USB-HID ambient & orientation lighting plugin for habitat.

Speaks raw 643-byte Win32 USB-HID Feature Reports (command 0x3A direct per-key
RGB, or 65-byte Output Report 0x3B to release back to onboard firmware) to the
SteelSeries Apex 7 control interface (VID 0x1038, PID 0x1612, MI_01).

Zero SteelSeries GG bloatware, zero account login, zero cloud telemetry.

Truth semantics:
    - Transport: synchronous Win32 HidD_SetFeature over USB control pipe (EP0).
    - `hardware_ack: True` means the USB device controller acknowledged the
      643-byte SET_REPORT transfer on the local USB bus.
    - `observed_effect: None` because per-key LED emission is not optically
      measured back from the keyboard.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import math
import sys
import time
from typing import Any

from ..base import Device, DeviceCapability, DeviceInfo

APEX7_ADDRESS = "USB-1038-1612-MI01"
VID_TARGET = "vid_1038"
PID_TARGET = "pid_1612"
MI_TARGET = "mi_01"

APEX_PACKET_LENGTH = 643
APEX_GEN1_PACKET_ID_DIRECT = 0x3A
APEX_GEN1_PACKET_ID_ONBOARD = 0x3B

# Complete 112-key HID Usage table (SteelSeries Apex Gen-1 per-key matrix)
ALL_KEYS = [
    0x04, 0x05, 0x06, 0x07, 0x08, 0x09, 0x0A, 0x0B, 0x0C, 0x0D,
    0x0E, 0x0F, 0x10, 0x11, 0x12, 0x13, 0x14, 0x15, 0x16, 0x17,
    0x18, 0x19, 0x1A, 0x1B, 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x21,
    0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x29, 0x2A, 0x2B,
    0x2C, 0x2D, 0x2E, 0x2F, 0x30, 0x32, 0x33, 0x34, 0x35, 0x36,
    0x37, 0x38, 0x39, 0x3A, 0x3B, 0x3C, 0x3D, 0x3E, 0x3F, 0x40,
    0x41, 0x42, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49, 0x4A,
    0x4B, 0x4C, 0x4D, 0x4E, 0x4F, 0x50, 0x51, 0x52, 0x64, 0xE0,
    0xE1, 0xE2, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xF0, 0x31, 0x87,
    0x88, 0x89, 0x8A, 0x8B, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58,
    0x59, 0x5A, 0x5B, 0x5C, 0x5D, 0x5E, 0x5F, 0x60, 0x61, 0x62,
    0x63, 0xFB,
]

# Functional orientation zones across the 112-key board
LETTERS = set(range(0x04, 0x1E))               # A-Z
HOME_ANCHORS = {0x09, 0x0D, 0x5D}              # F, J, and Numpad 5
NUMBERS = set(range(0x1E, 0x28))               # 1-0
PUNCTUATION = {                                # - = [ ] \ ; ' ` , . / and KP ops
    0x2D, 0x2E, 0x2F, 0x30, 0x31, 0x32, 0x33, 0x34, 0x35, 0x36, 0x37, 0x38,
    0x54, 0x55, 0x56, 0x57, 0x59, 0x5A, 0x5B, 0x5C, 0x5E, 0x5F, 0x60, 0x61, 0x62, 0x63,
}
ARROWS_NAV = {0x4F, 0x50, 0x51, 0x52, 0x49, 0x4A, 0x4B, 0x4C, 0x4D, 0x4E}
ENTER_ESC_BS = {0x28, 0x58, 0x29, 0x2A}        # Enter, KP_Enter, Esc, Backspace

# Ambient & Darkroom Orientation Palettes (full-scale 1.0 RGB tuples per zone)
PALETTES: dict[str, dict[str, Any]] = {
    "emerald": {
        "label": "Emerald Canopy",
        "swatch": "#00A88F",
        "meaning": "Math, music, and workshop delight",
        "zones": {
            "letters":      (0, 255, 185),
            "home_anchors": (255, 200, 55),
            "numbers":      (75, 250, 225),
            "punctuation":  (35, 220, 170),
            "enter_esc_bs": (255, 55, 95),
            "arrows_nav":   (30, 210, 225),
            "frame":        (20, 170, 135),
        },
    },
    "violet": {
        "label": "Abyssal Violet",
        "swatch": "#7B4FE0",
        "meaning": "Deep focus and late-night work",
        "zones": {
            "letters":      (175, 105, 255),
            "home_anchors": (0, 255, 195),
            "numbers":      (215, 145, 255),
            "punctuation":  (145, 95, 235),
            "enter_esc_bs": (255, 165, 50),
            "arrows_nav":   (95, 170, 255),
            "frame":        (115, 65, 195),
        },
    },
    "amber": {
        "label": "Molten Honey-Gold",
        "swatch": "#F5A623",
        "meaning": "Sunlit honey-gold warmth with violet home anchors",
        "zones": {
            "letters":      (255, 190, 35),
            "home_anchors": (175, 85, 255),
            "numbers":      (255, 145, 50),
            "punctuation":  (230, 160, 35),
            "enter_esc_bs": (255, 55, 95),
            "arrows_nav":   (255, 215, 70),
            "frame":        (195, 130, 20),
        },
    },
    "garnet": {
        "label": "Garnet Ember",
        "swatch": "#C82344",
        "meaning": "Slow-burn ember and nighttime gravity",
        "zones": {
            "letters":      (255, 42, 78),
            "home_anchors": (255, 185, 55),
            "numbers":      (220, 60, 135),
            "punctuation":  (215, 45, 85),
            "enter_esc_bs": (255, 120, 95),
            "arrows_nav":   (195, 50, 110),
            "frame":        (165, 28, 55),
        },
    },
    "darkroom": {
        "label": "Terracotta Copper Darkroom",
        "swatch": "#B85D3B",
        "meaning": "Warm terracotta-copper orientation map with cyan stars (-75% baseline at 0.25 scale)",
        "zones": {
            "letters":      (235, 112, 72),
            "home_anchors": (0, 240, 195),
            "numbers":      (195, 140, 230),
            "punctuation":  (185, 92, 62),
            "enter_esc_bs": (230, 58, 88),
            "arrows_nav":   (90, 185, 215),
            "frame":        (135, 62, 42),
        },
    },
}


def _clamp_byte(v: float) -> int:
    return max(0, min(255, int(round(v))))


def _clamp_scale(s: float) -> float:
    return max(0.02, min(1.0, float(s)))


def _parse_hex_rgb(hex_str: str) -> tuple[int, int, int]:
    clean = str(hex_str or "").strip().lstrip("#")
    if len(clean) != 6:
        raise ValueError(f"Expected 6-digit hex color, got {hex_str!r}")
    return (int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16))


def build_palette_map(palette_name: str, scale: float = 0.25) -> dict[int, tuple[int, int, int]]:
    spec = PALETTES.get(palette_name)
    if not spec:
        raise ValueError(f"Unknown palette {palette_name!r}; valid: {', '.join(PALETTES)}")
    z = spec["zones"]
    s = _clamp_scale(scale)
    cmap: dict[int, tuple[int, int, int]] = {}
    for k in ALL_KEYS:
        if k in HOME_ANCHORS:
            rgb = z["home_anchors"]
        elif k in LETTERS:
            rgb = z["letters"]
        elif k in NUMBERS:
            rgb = z["numbers"]
        elif k in PUNCTUATION:
            rgb = z.get("punctuation", z["frame"])
        elif k in ENTER_ESC_BS:
            rgb = z["enter_esc_bs"]
        elif k in ARROWS_NAV:
            rgb = z["arrows_nav"]
        else:
            rgb = z["frame"]
        cmap[k] = (_clamp_byte(rgb[0] * s), _clamp_byte(rgb[1] * s), _clamp_byte(rgb[2] * s))
    return cmap


# --------------------------------------------------------------------------
# Win32 SetupAPI + HID bindings (Windows only; graceful no-op elsewhere)
# --------------------------------------------------------------------------

_IS_WINDOWS = sys.platform == "win32"

if _IS_WINDOWS:
    _hid = ctypes.WinDLL("hid.dll")
    _setupapi = ctypes.WinDLL("setupapi.dll")
    _kernel32 = ctypes.WinDLL("kernel32.dll")

    class _GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("InterfaceClassGuid", _GUID),
            ("Flags", wintypes.DWORD),
            ("Reserved", ctypes.POINTER(wintypes.ULONG)),
        ]

    _SetupDiGetClassDevsW = _setupapi.SetupDiGetClassDevsW
    _SetupDiGetClassDevsW.restype = wintypes.HANDLE
    _SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]

    _SetupDiEnumDeviceInterfaces = _setupapi.SetupDiEnumDeviceInterfaces
    _SetupDiEnumDeviceInterfaces.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(_GUID), wintypes.DWORD,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
    ]

    _SetupDiGetDeviceInterfaceDetailW = _setupapi.SetupDiGetDeviceInterfaceDetailW
    _SetupDiGetDeviceInterfaceDetailW.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA), ctypes.c_void_p,
        wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p,
    ]

    _SetupDiDestroyDeviceInfoList = _setupapi.SetupDiDestroyDeviceInfoList
    _SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
    _SetupDiDestroyDeviceInfoList.restype = wintypes.BOOL

    _CreateFileW = _kernel32.CreateFileW
    _CreateFileW.restype = wintypes.HANDLE
    _CreateFileW.argtypes = [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ]

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL

    _HidD_SetFeature = _hid.HidD_SetFeature
    _HidD_SetFeature.restype = wintypes.BOOLEAN
    _HidD_SetFeature.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.ULONG]


def find_apex7_control_path() -> str | None:
    """Locate the Win32 HID device path for SteelSeries Apex 7 MI_01."""
    if not _IS_WINDOWS:
        return None
    guid = _GUID()
    _hid.HidD_GetHidGuid(ctypes.byref(guid))
    hdev = _SetupDiGetClassDevsW(ctypes.byref(guid), None, None, 0x12)
    idx = 0
    try:
        while True:
            did = _SP_DEVICE_INTERFACE_DATA()
            did.cbSize = ctypes.sizeof(_SP_DEVICE_INTERFACE_DATA)
            if not _SetupDiEnumDeviceInterfaces(hdev, None, ctypes.byref(guid), idx, ctypes.byref(did)):
                break
            idx += 1
            req = wintypes.DWORD(0)
            _SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), None, 0, ctypes.byref(req), None)
            buf = ctypes.create_string_buffer(req.value)
            ctypes.cast(buf, ctypes.POINTER(wintypes.DWORD))[0] = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6
            _SetupDiGetDeviceInterfaceDetailW(hdev, ctypes.byref(did), buf, req.value, None, None)
            path = ctypes.wstring_at(ctypes.addressof(buf) + 4)
            low = path.lower()
            if VID_TARGET in low and PID_TARGET in low and MI_TARGET in low:
                return path
    finally:
        _SetupDiDestroyDeviceInfoList(hdev)
    return None


def _win32_probe_open(path: str) -> bool:
    h = _CreateFileW(path, 0xC0000000, 3, None, 3, 0, None)
    if h == wintypes.HANDLE(-1).value:
        return False
    _CloseHandle(h)
    return True


def _win32_send_direct_colors(path: str, key_rgb_map: dict[int, tuple[int, int, int]]) -> None:
    h = _CreateFileW(path, 0xC0000000, 3, None, 3, 0, None)
    if h == wintypes.HANDLE(-1).value:
        raise RuntimeError(f"CreateFileW failed with Win32 error {_kernel32.GetLastError()}")
    try:
        buf = (ctypes.c_ubyte * APEX_PACKET_LENGTH)()
        buf[0] = 0x00
        buf[1] = APEX_GEN1_PACKET_ID_DIRECT
        buf[2] = len(ALL_KEYS)
        for i, k in enumerate(ALL_KEYS):
            r, g, b = key_rgb_map.get(k, (0, 0, 0))
            base = (i * 4) + 3
            buf[base] = k
            buf[base + 1] = _clamp_byte(r)
            buf[base + 2] = _clamp_byte(g)
            buf[base + 3] = _clamp_byte(b)
        ok = _HidD_SetFeature(wintypes.HANDLE(h), ctypes.byref(buf), APEX_PACKET_LENGTH)
        if not ok:
            raise RuntimeError(f"HidD_SetFeature failed with Win32 error {_kernel32.GetLastError()}")
    finally:
        _CloseHandle(h)


def _win32_restore_onboard(path: str) -> None:
    h = _CreateFileW(path, 0xC0000000, 3, None, 3, 0, None)
    if h == wintypes.HANDLE(-1).value:
        raise RuntimeError(f"CreateFileW failed with Win32 error {_kernel32.GetLastError()}")
    try:
        obuf = (ctypes.c_ubyte * 65)()
        obuf[0] = 0x00
        obuf[1] = APEX_GEN1_PACKET_ID_ONBOARD
        written = wintypes.DWORD(0)
        ok = _kernel32.WriteFile(wintypes.HANDLE(h), obuf, 65, ctypes.byref(written), None)
        if not ok:
            raise RuntimeError(f"WriteFile onboard restore failed with Win32 error {_kernel32.GetLastError()}")
    finally:
        _CloseHandle(h)


# --------------------------------------------------------------------------
# Habitat Device Plugin
# --------------------------------------------------------------------------

class Apex7Device(Device):
    """Local Win32 USB-HID lighting bridge for SteelSeries Apex 7."""

    _default_palette: str = "emerald"
    _default_scale: float = 0.25

    def __init__(self, info: DeviceInfo):
        super().__init__(info)
        if not self.name:
            self.name = "SteelSeries Apex 7"
        self._hid_path: str | None = None
        self._connected_at: float = 0.0
        self._mode: str = "unknown"  # "palette", "solid", "onboard", "unknown"
        self._current_palette: str = self._default_palette
        self._current_scale: float = self._default_scale
        self._solid_base_rgb: tuple[int, int, int] = (240, 150, 65)
        self._breathe_task: asyncio.Task | None = None
        self._last_write_at: float | None = None

    @classmethod
    def device_type_name(cls) -> str:
        return "apex7"

    @classmethod
    def tab_label(cls) -> str:
        return "Apex 7"

    @classmethod
    def tab_description(cls) -> str:
        return "SteelSeries Apex 7 USB-HID per-key ambient & darkroom lighting (zero cloud, zero GG bloatware)"

    @classmethod
    def configure(cls, config: dict) -> None:
        pal = config.get("default_palette")
        if pal in PALETTES:
            cls._default_palette = pal
        if "default_scale" in config:
            try:
                cls._default_scale = _clamp_scale(float(config["default_scale"]))
            except (TypeError, ValueError):
                pass

    @classmethod
    def config_status(cls) -> list[dict]:
        path = find_apex7_control_path()
        return [
            {
                "label": "USB-HID interface",
                "value": "VID_1038 & PID_1612 & MI_01 detected" if path else "not detected on USB bus",
                "ok": bool(path),
                "detail": "Win32 hid.dll direct feature report 0x3A",
            }
        ]

    @classmethod
    def scan_filter(cls, name: str, address: str) -> bool:
        addr = (address or "").upper()
        nm = (name or "").lower()
        return addr == APEX7_ADDRESS or "1038-1612" in addr or "apex 7" in nm

    @classmethod
    async def discover_local(cls) -> list[DeviceInfo]:
        path = await asyncio.to_thread(find_apex7_control_path)
        if not path:
            return []
        return [
            DeviceInfo(
                address=APEX7_ADDRESS,
                name="SteelSeries Apex 7",
                device_type=cls.device_type_name(),
                signal_strength=0,
                extra={"transport": "usb_hid", "hid_path": path},
            )
        ]

    async def connect(self) -> bool:
        path = await asyncio.to_thread(find_apex7_control_path)
        if not path:
            self.emit_event("CONNECT_FAIL", "Apex 7 USB-HID MI_01 interface not found")
            return False
        ok = await asyncio.to_thread(_win32_probe_open, path)
        if not ok:
            self.emit_event("CONNECT_FAIL", "Apex 7 found on USB bus, but CreateFileW open failed")
            return False
        self._hid_path = path
        self.connected = True
        self._connected_at = time.monotonic()
        self.emit_event("CONNECTED", "USB-HID ready (SteelSeries Apex 7)")
        return True

    async def disconnect(self):
        await self._cancel_breathe()
        self.connected = False
        self._hid_path = None
        self.emit_event("DISCONNECTED", "Released local session handle (last key palette left intact)")

    def get_capabilities(self) -> list[DeviceCapability]:
        return [DeviceCapability.LED]

    def get_status(self) -> dict:
        uptime = round(time.monotonic() - self._connected_at, 1) if self.connected and self._connected_at else 0.0
        pal_spec = PALETTES.get(self._current_palette, {})
        return {
            "model": "SteelSeries Apex 7 (112-key USB-HID)",
            "transport": "win32_usb_hid_ep0",
            "battery": -1,
            "uptime_seconds": uptime,
            "state_truth": "last_usb_hid_report_acknowledged_not_optically_sensed",
            "mode": self._mode,
            "last_requested_palette": self._current_palette,
            "last_requested_palette_label": pal_spec.get("label", self._current_palette),
            "last_requested_swatch": pal_spec.get("swatch", ""),
            "last_requested_scale": round(self._current_scale, 3),
            "last_requested_brightness_pct": int(round(self._current_scale * 100)),
            "breathe_running": bool(self._breathe_task and not self._breathe_task.done()),
            "last_write_age_seconds": round(time.monotonic() - self._last_write_at, 1) if self._last_write_at else None,
        }

    async def keepalive(self):
        """Verify USB-HID presence without spamming EP0 writes."""
        if not self.connected:
            return
        path = await asyncio.to_thread(find_apex7_control_path)
        if not path:
            self.connected = False
            self._hid_path = None
            if self._on_disconnect:
                self._on_disconnect(self)
        else:
            self._hid_path = path

    async def _cancel_breathe(self):
        if self._breathe_task and not self._breathe_task.done():
            self._breathe_task.cancel()
            try:
                await self._breathe_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        self._breathe_task = None

    async def _write_cmap(self, cmap: dict[int, tuple[int, int, int]], request: str) -> dict:
        path = self._hid_path or await asyncio.to_thread(find_apex7_control_path)
        if not path:
            self.connected = False
            return {
                "ok": False,
                "stage": "hardware_unavailable",
                "request": request,
                "error": "Apex 7 USB-HID interface not present",
                "transport": "win32_usb_hid_feature_0x3a",
                "hardware_ack": False,
                "observed_effect": None,
                "truth_note": "USB-HID interface VID_1038 & PID_1612 & MI_01 was not found on the local USB bus.",
            }
        try:
            await asyncio.to_thread(_win32_send_direct_colors, path, cmap)
            self._hid_path = path
            self._last_write_at = time.monotonic()
            return {
                "ok": True,
                "stage": "usb_hid_feature_report_accepted",
                "request": request,
                "transport": "win32_usb_hid_feature_0x3a",
                "hardware_ack": True,
                "observed_effect": None,
                "truth_note": "Synchronous 643-byte USB-HID SET_REPORT (0x3A) acknowledged by Apex 7 controller; LED output is not optically sensed.",
            }
        except Exception as e:
            return {
                "ok": False,
                "stage": "transport_write_failed",
                "request": request,
                "error": str(e),
                "transport": "win32_usb_hid_feature_0x3a",
                "hardware_ack": False,
                "observed_effect": None,
                "truth_note": f"USB-HID SET_REPORT failed: {e}",
            }

    async def send_request(self, request: str, **kwargs) -> dict:
        if not self.connected:
            return {
                "ok": False,
                "stage": "device_not_connected",
                "request": request,
                "error": "not connected",
                "hardware_ack": None,
                "observed_effect": None,
            }

        req = str(request or "").strip().lower()

        if req in {"palette", "light"}:
            await self._cancel_breathe()
            name = str(kwargs.get("name") or kwargs.get("palette") or self._current_palette).strip().lower()
            if name not in PALETTES:
                return {
                    "ok": False,
                    "stage": "api_rejected",
                    "request": req,
                    "error": f"Unknown palette {name!r}; choose from {', '.join(PALETTES)}",
                    "hardware_ack": False,
                    "observed_effect": None,
                }
            scale = _clamp_scale(kwargs.get("scale", self._current_scale))
            cmap = build_palette_map(name, scale)
            res = await self._write_cmap(cmap, request="palette")
            if res.get("ok"):
                self._mode = "palette"
                self._current_palette = name
                self._current_scale = scale
                self.emit_event("TX", f"palette={name} scale={int(round(scale * 100))}%")
            res.update({
                "palette": name,
                "palette_label": PALETTES[name]["label"],
                "scale": round(scale, 3),
                "brightness_pct": int(round(scale * 100)),
            })
            return res

        elif req == "scale":
            await self._cancel_breathe()
            scale = _clamp_scale(kwargs.get("scale", self._current_scale))
            if self._mode == "solid":
                r, g, b = self._solid_base_rgb
                cmap = {k: (_clamp_byte(r * scale), _clamp_byte(g * scale), _clamp_byte(b * scale)) for k in ALL_KEYS}
            else:
                cmap = build_palette_map(self._current_palette, scale)
                self._mode = "palette"
            res = await self._write_cmap(cmap, request="scale")
            if res.get("ok"):
                self._current_scale = scale
                self.emit_event("TX", f"scale={int(round(scale * 100))}% ({self._mode})")
            res.update({
                "mode": self._mode,
                "palette": self._current_palette if self._mode == "palette" else None,
                "scale": round(scale, 3),
                "brightness_pct": int(round(scale * 100)),
            })
            return res

        elif req == "solid":
            await self._cancel_breathe()
            if "hex" in kwargs and kwargs["hex"]:
                try:
                    r, g, b = _parse_hex_rgb(str(kwargs["hex"]))
                except ValueError as e:
                    return {"ok": False, "stage": "api_rejected", "request": req, "error": str(e)}
            else:
                r = _clamp_byte(kwargs.get("r", 240))
                g = _clamp_byte(kwargs.get("g", 150))
                b = _clamp_byte(kwargs.get("b", 65))
            scale = _clamp_scale(kwargs.get("scale", 1.0))
            cmap = {k: (_clamp_byte(r * scale), _clamp_byte(g * scale), _clamp_byte(b * scale)) for k in ALL_KEYS}
            res = await self._write_cmap(cmap, request="solid")
            if res.get("ok"):
                self._mode = "solid"
                self._solid_base_rgb = (r, g, b)
                self._current_scale = scale
                self.emit_event("TX", f"solid=({r},{g},{b}) scale={int(round(scale * 100))}%")
            res.update({"rgb": [r, g, b], "scale": round(scale, 3)})
            return res

        elif req == "breathe":
            await self._cancel_breathe()
            pal = str(kwargs.get("palette") or kwargs.get("name") or self._current_palette).strip().lower()
            if pal not in PALETTES:
                return {
                    "ok": False,
                    "stage": "api_rejected",
                    "request": req,
                    "error": f"Unknown palette {pal!r}; choose from {', '.join(PALETTES)}",
                }
            min_s = _clamp_scale(kwargs.get("min_scale", 0.18))
            max_s = _clamp_scale(kwargs.get("max_scale", max(0.65, self._current_scale)))
            if max_s < min_s:
                min_s, max_s = max_s, min_s
            period = max(2.0, min(30.0, float(kwargs.get("period", 6.0))))
            cycles = max(1, min(20, int(kwargs.get("cycles", 2))))
            end_s = _clamp_scale(kwargs.get("end_scale", self._current_scale))

            # Send initial frame synchronously so the request result confirms real USB ACK
            start_res = await self._write_cmap(build_palette_map(pal, end_s), request="breathe")
            if not start_res.get("ok"):
                return start_res

            self._mode = "palette"
            self._current_palette = pal

            async def _run_breathe():
                total_dur = period * cycles
                t0 = time.monotonic()
                try:
                    while True:
                        elapsed = time.monotonic() - t0
                        if elapsed >= total_dur:
                            break
                        # Smooth cosine swell starting from min_s -> max_s -> min_s
                        phase = (elapsed / period) * (2.0 * math.pi)
                        wave = 0.5 * (1.0 - math.cos(phase))
                        s_now = min_s + (max_s - min_s) * wave
                        await self._write_cmap(build_palette_map(pal, s_now), request="breathe_step")
                        await asyncio.sleep(0.06)
                    await self._write_cmap(build_palette_map(pal, end_s), request="breathe_end")
                    self._current_scale = end_s
                except asyncio.CancelledError:
                    await self._write_cmap(build_palette_map(pal, end_s), request="breathe_cancel")
                    self._current_scale = end_s

            self._breathe_task = asyncio.create_task(_run_breathe())
            self.emit_event("TX", f"breathe palette={pal} cycles={cycles} period={period}s -> {int(round(end_s * 100))}%")
            start_res.update({
                "stage": "usb_hid_breathe_started",
                "palette": pal,
                "cycles": cycles,
                "period_seconds": period,
                "end_scale": round(end_s, 3),
                "truth_note": f"Initial USB-HID frame acknowledged; running {cycles} slow breath cycle(s) ({period}s each) before settling at {int(round(end_s * 100))}%.",
            })
            return start_res

        elif req == "roll":
            await self._cancel_breathe()
            raw_seq = kwargs.get("palettes") or ["emerald", "violet", "amber", "garnet", "emerald"]
            seq = [str(p).strip().lower() for p in raw_seq if str(p).strip().lower() in PALETTES]
            if len(seq) < 2:
                seq = ["emerald", "violet", "amber", "garnet"]
            roll_scale = _clamp_scale(kwargs.get("scale", 1.0))
            step_sec = max(0.8, min(20.0, float(kwargs.get("step_seconds", 4.0))))
            hold_sec = max(0.0, min(10.0, float(kwargs.get("hold_seconds", 1.5))))
            delay_sec = max(0.0, min(15.0, float(kwargs.get("delay_seconds", 0.0))))
            end_pal = str(kwargs.get("end_palette") or self._current_palette).strip().lower()
            if end_pal not in PALETTES:
                end_pal = self._current_palette
            end_s = _clamp_scale(kwargs.get("end_scale", self._current_scale))

            init_pal = self._current_palette if delay_sec > 0 else seq[0]
            init_s = self._current_scale if delay_sec > 0 else roll_scale
            start_res = await self._write_cmap(build_palette_map(init_pal, init_s), request="roll")
            if not start_res.get("ok"):
                return start_res

            def _lerp_maps(m1: dict[int, tuple[int, int, int]], m2: dict[int, tuple[int, int, int]], alpha: float) -> dict[int, tuple[int, int, int]]:
                w = 0.5 * (1.0 - math.cos(max(0.0, min(1.0, alpha)) * math.pi))
                return {
                    k: (
                        _clamp_byte(m1[k][0] + (m2[k][0] - m1[k][0]) * w),
                        _clamp_byte(m1[k][1] + (m2[k][1] - m1[k][1]) * w),
                        _clamp_byte(m1[k][2] + (m2[k][2] - m1[k][2]) * w),
                    )
                    for k in ALL_KEYS
                }

            async def _smooth_fade(map_a: dict[int, tuple[int, int, int]], map_b: dict[int, tuple[int, int, int]], dur: float):
                t0 = time.monotonic()
                while True:
                    el = time.monotonic() - t0
                    if el >= dur:
                        break
                    await self._write_cmap(_lerp_maps(map_a, map_b, el / dur), request="roll_step")
                    await asyncio.sleep(0.055)
                await self._write_cmap(map_b, request="roll_hold")

            async def _run_roll():
                cur_map = build_palette_map(self._current_palette, self._current_scale)
                end_map = build_palette_map(end_pal, end_s)
                try:
                    if delay_sec > 0:
                        await asyncio.sleep(delay_sec)
                    first_map = build_palette_map(seq[0], roll_scale)
                    await _smooth_fade(cur_map, first_map, min(2.0, step_sec))
                    self._current_palette = seq[0]
                    self._current_scale = roll_scale
                    if hold_sec > 0:
                        await asyncio.sleep(hold_sec)
                    prev_map = first_map
                    for nxt_pal in seq[1:]:
                        nxt_map = build_palette_map(nxt_pal, roll_scale)
                        await _smooth_fade(prev_map, nxt_map, step_sec)
                        self._current_palette = nxt_pal
                        if hold_sec > 0:
                            await asyncio.sleep(hold_sec)
                        prev_map = nxt_map
                    await _smooth_fade(prev_map, end_map, min(3.0, step_sec))
                    self._mode = "palette"
                    self._current_palette = end_pal
                    self._current_scale = end_s
                except asyncio.CancelledError:
                    await self._write_cmap(end_map, request="roll_cancel")
                    self._current_palette = end_pal
                    self._current_scale = end_s

            self._breathe_task = asyncio.create_task(_run_roll())
            self.emit_event(
                "TX",
                f"roll {'->'.join(seq)} @ {int(round(roll_scale * 100))}% -> {end_pal} @ {int(round(end_s * 100))}%",
            )
            start_res.update({
                "stage": "usb_hid_roll_started",
                "palettes": seq,
                "roll_scale": round(roll_scale, 3),
                "step_seconds": step_sec,
                "hold_seconds": hold_sec,
                "delay_seconds": delay_sec,
                "end_palette": end_pal,
                "end_scale": round(end_s, 3),
                "truth_note": (
                    f"USB-HID verified; smoothly rolling {' -> '.join(seq)} at {int(round(roll_scale * 100))}% "
                    f"({step_sec}s cross-fades + {hold_sec}s holds) before settling on {end_pal} @ {int(round(end_s * 100))}%."
                ),
            })
            return start_res

        elif req == "stop":
            await self._cancel_breathe()
            safe_scale = _clamp_scale(kwargs.get("scale", min(self._current_scale, 0.25)))
            cmap = build_palette_map(self._current_palette, safe_scale)
            res = await self._write_cmap(cmap, request="stop")
            if res.get("ok"):
                self._current_scale = safe_scale
                self.emit_event("TX", f"stop -> steady {self._current_palette} @ {int(round(safe_scale * 100))}%")
            res.update({
                "palette": self._current_palette,
                "scale": round(safe_scale, 3),
                "truth_note": "Cancelled any active breath wave and parked keys at calm darkroom floor.",
            })
            return res

        elif req == "onboard":
            await self._cancel_breathe()
            path = self._hid_path or await asyncio.to_thread(find_apex7_control_path)
            if not path:
                return {"ok": False, "stage": "hardware_unavailable", "request": req, "error": "USB-HID path not found"}
            try:
                await asyncio.to_thread(_win32_restore_onboard, path)
                self._mode = "onboard"
                self.emit_event("TX", "restored onboard firmware profile (0x3B)")
                return {
                    "ok": True,
                    "stage": "usb_hid_output_report_accepted",
                    "request": "onboard",
                    "transport": "win32_usb_hid_output_0x3b",
                    "hardware_ack": True,
                    "observed_effect": None,
                    "truth_note": "65-byte Output Report 0x3B accepted; keyboard returned to onboard flash profile.",
                }
            except Exception as e:
                return {"ok": False, "stage": "transport_write_failed", "request": req, "error": str(e)}

        elif req == "status":
            return {
                "ok": True,
                "stage": "local_state_read",
                "request": "status",
                "status": self.get_status(),
                "truth_note": "Reports local USB-HID session state and last-acknowledged lighting parameters.",
            }

        return {
            "ok": False,
            "stage": "api_rejected",
            "request": req,
            "error": f"Unknown Apex 7 request {req!r}; valid: palette, scale, breathe, roll, solid, stop, onboard, status",
        }

    # ------------------------------------------------------------------
    # Browser UI Tab
    # ------------------------------------------------------------------

    @classmethod
    def control_html(cls) -> str:
        cards_html = ""
        for key, spec in PALETTES.items():
            sw = spec["swatch"]
            cards_html += f"""
                <button class="btn" onclick="apex7SendPalette('{key}')"
                    style="display:flex; align-items:center; gap:10px; justify-content:flex-start; padding:10px 12px; text-align:left;">
                    <span style="width:16px; height:16px; border-radius:50%; background:{sw}; display:inline-block; flex-shrink:0; box-shadow:0 0 8px {sw};"></span>
                    <span>
                        <strong style="display:block; font-size:0.86rem;">{spec['label']}</strong>
                        <span style="font-size:0.74rem; color:var(--text-dim);">{spec['meaning']}</span>
                    </span>
                </button>
            """

        return f"""
        <div class="card" style="margin-bottom: 14px;">
            <div class="card-title">Target Keyboard</div>
            <select id="apex7-device-selector" onchange="apex7UpdateStatus()" style="width: 100%; margin-top: 8px; padding: 8px; border-radius: 6px; background: var(--bg-input, #18181f); color: var(--text); border: 1px solid var(--border);">
                <option value="SteelSeries Apex 7">SteelSeries Apex 7</option>
            </select>
        </div>

        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 14px;">
            <div class="card">
                <div class="card-title">Ambient &amp; Darkroom Palettes</div>
                <p style="font-size: 0.78rem; color: var(--text-dim); margin: 6px 0 10px;">
                    Zone-mapped across all 112 keys so F / J / Numpad-5 home anchors, letters, numbers, and Esc/Enter stay legible at any brightness.
                </p>
                <div style="display: grid; gap: 8px;">
                    {cards_html}
                </div>
            </div>

            <div class="card">
                <div class="card-title">Day / Night Brightness Scale</div>
                <div class="slider-group" style="margin-top: 10px;">
                    <div class="slider-label">
                        <span>Output scale</span>
                        <span class="slider-value" id="apex7-scale-value">65%</span>
                    </div>
                    <input type="range" id="apex7-scale-slider" min="5" max="100" value="65"
                        oninput="document.getElementById('apex7-scale-value').textContent = this.value + '%'">
                </div>
                <div style="display: flex; flex-wrap: wrap; gap: 6px; margin: 10px 0;">
                    <button class="btn btn-small" onclick="apex7QuickScale(15)">Deep Night 15%</button>
                    <button class="btn btn-small" onclick="apex7QuickScale(25)">Darkroom 25%</button>
                    <button class="btn btn-small" onclick="apex7QuickScale(50)">Dusk 50%</button>
                    <button class="btn btn-small" onclick="apex7QuickScale(75)">Daylight 75%</button>
                    <button class="btn btn-small" onclick="apex7QuickScale(100)">Full 100%</button>
                </div>
                <div style="display: flex; gap: 8px; margin-top: 10px;">
                    <button class="btn btn-primary" onclick="apex7SendScale()" style="flex: 1;">Apply Brightness</button>
                    <button class="btn" onclick="apex7SendBreathe()">Slow Breath (2x)</button>
                    <button class="btn" onclick="apex7SendRoll()">Slow Color Roll</button>
                </div>

                <div style="margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--border);">
                    <div class="card-title" style="font-size: 0.85rem;">Solid Color / Firmware</div>
                    <div style="display: flex; gap: 8px; align-items: center; margin-top: 8px;">
                        <input type="color" id="apex7-solid-color" value="#00a88f" style="width: 44px; height: 34px; border: none; background: transparent; cursor: pointer;">
                        <button class="btn btn-small" onclick="apex7SendSolid()" style="flex: 1;">Set Uniform Color</button>
                        <button class="btn btn-small" onclick="apex7RestoreOnboard()" title="Caution: returns control to SteelSeries onboard flash profile">Onboard Profile</button>
                    </div>
                </div>
            </div>

            <div class="card">
                <div class="card-title">Device Status / Truth</div>
                <div id="apex7-device-status" style="margin-top: 8px; font-family: var(--font-mono); font-size: 0.8rem; color: var(--text-dim);">
                    Not connected
                </div>
                <div id="apex7-request-result" style="margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); font-family: var(--font-mono); font-size: 0.78rem; color: var(--text-dim);">
                    Last request: none this session
                </div>
            </div>
        </div>
        """

    @classmethod
    def control_js(cls) -> str:
        return """
// === SteelSeries Apex 7 USB-HID controls ===
var apex7LastResult = null;

function apex7Target() {
    var el = document.getElementById('apex7-device-selector');
    if (el && el.value) return el.value;
    var entries = Object.entries(deviceState.devices || {});
    for (var i = 0; i < entries.length; i++) {
        if (entries[i][1] && entries[i][1].device_type === 'apex7') return entries[i][0];
    }
    return 'SteelSeries Apex 7';
}

function apex7UpdateSelector(devices) {
    var el = document.getElementById('apex7-device-selector');
    if (!el) return;
    var prev = el.value;
    var entries = Object.entries(devices || {}).filter(function(pair) {
        return pair[1] && pair[1].device_type === 'apex7';
    });
    if (!entries.length) {
        el.innerHTML = '<option value="SteelSeries Apex 7">SteelSeries Apex 7 (not connected)</option>';
        return;
    }
    el.innerHTML = entries.map(function(pair) {
        var handle = pair[0];
        var d = pair[1];
        return '<option value="' + esc(handle) + '">' + esc(d.name || 'SteelSeries Apex 7') + '</option>';
    }).join('');
    if (prev && entries.some(function(pair) { return pair[0] === prev; })) {
        el.value = prev;
    }
}

function apex7CurrentScaleFloat() {
    var el = document.getElementById('apex7-scale-slider');
    var pct = el ? parseInt(el.value, 10) : 65;
    return Math.max(0.05, Math.min(1.0, pct / 100.0));
}

function apex7Send(request, params) {
    sendWS({
        action: 'request',
        address: apex7Target(),
        request: request,
        params: params || {},
        actor: 'Local UI'
    });
}

function apex7SendPalette(name) {
    apex7Send('palette', { name: name, scale: apex7CurrentScaleFloat() });
}

function apex7QuickScale(pct) {
    var s = document.getElementById('apex7-scale-slider');
    var v = document.getElementById('apex7-scale-value');
    if (s) s.value = pct;
    if (v) v.textContent = pct + '%';
    apex7Send('scale', { scale: pct / 100.0 });
}

function apex7SendScale() {
    apex7Send('scale', { scale: apex7CurrentScaleFloat() });
}

function apex7SendBreathe() {
    var endS = apex7CurrentScaleFloat();
    apex7Send('breathe', {
        min_scale: Math.max(0.12, endS * 0.35),
        max_scale: Math.min(1.0, Math.max(0.65, endS * 1.25)),
        period: 6.0,
        cycles: 2,
        end_scale: endS
    });
}

function apex7SendRoll() {
    var endS = apex7CurrentScaleFloat();
    apex7Send('roll', {
        palettes: ['emerald', 'violet', 'amber', 'garnet', 'emerald'],
        scale: 1.0,
        step_seconds: 4.0,
        hold_seconds: 1.5,
        end_scale: endS
    });
}

function apex7SendSolid() {
    var c = document.getElementById('apex7-solid-color');
    var hex = c ? c.value : '#00a88f';
    apex7Send('solid', { hex: hex, scale: apex7CurrentScaleFloat() });
}

function apex7RestoreOnboard() {
    apex7Send('onboard', {});
}

function apex7UpdateStatus() {
    var panel = document.getElementById('apex7-device-status');
    if (!panel) return;
    var addr = apex7Target();
    var dev = (deviceState.devices || {})[addr];
    if (!dev || !dev.connected) {
        panel.innerHTML = 'Apex 7 not connected. Activate the Apex 7 plugin on the Plugins tab, then Scan / Connect.';
        return;
    }
    var s = dev.status || {};
    var lines = [
        'Model: ' + (s.model || 'SteelSeries Apex 7'),
        'Transport: ' + (s.transport || 'win32_usb_hid_ep0'),
        'Mode: ' + (s.mode || 'unknown'),
        'Active palette: ' + (s.last_requested_palette_label || s.last_requested_palette || 'unknown'),
        'Brightness scale: ' + (s.last_requested_brightness_pct ?? '?') + '%',
        'Slow breath wave: ' + (s.breathe_running ? 'running' : 'idle'),
        'Uptime: ' + formatUptime(s.uptime_seconds),
        'Truth: ' + (s.state_truth || 'last_usb_hid_report_acknowledged')
    ];
    panel.innerHTML = lines.map(function(l) { return '<div>' + esc(l) + '</div>'; }).join('');
}

if (!window._pluginRequestResultHooks) window._pluginRequestResultHooks = [];
window._pluginRequestResultHooks.push(function(msg) {
    if (!msg || String(msg.address || '').toLowerCase() !== String(apex7Target()).toLowerCase()) return;
    var res = msg.result || {};
    var panel = document.getElementById('apex7-request-result');
    if (!panel) return;
    var cls = res.ok ? 'color: var(--success);' : 'color: var(--danger);';
    panel.innerHTML = [
        '<div><strong>Last request:</strong> ' + esc(res.request || '') + ' (' + esc(msg.actor || 'API') + ')</div>',
        '<div>Stage: <span style="' + cls + '">' + esc(res.stage || 'unknown') + '</span></div>',
        res.note ? '<div>Note: "' + esc(res.note) + '"</div>' : '',
        '<div style="white-space:normal; margin-top:4px;">' + esc(res.truth_note || '') + '</div>'
    ].join('');
});

if (!window._pluginStatusHooks) window._pluginStatusHooks = [];
window._pluginStatusHooks.push(function(data) {
    apex7UpdateSelector(data.devices);
    apex7UpdateStatus();
});
"""

    @classmethod
    def skill_section(cls, devices: list[dict], base_url: str) -> str:
        dev_lines = ""
        example_target = "{{address}}"
        for d in devices:
            s = d.get("status", {})
            handle = d.get("address", "{{address}}")
            if example_target == "{{address}}" and handle:
                example_target = handle
            dev_lines += (
                f"- **{d.get('name', 'SteelSeries Apex 7')}** (`{handle}`) — "
                f"palette `{s.get('last_requested_palette', '?')}` @ `{s.get('last_requested_brightness_pct', '?')}%`\n"
            )
        palette_bullets = "\n".join(
            f"- `{k}` (`{v['swatch']}` — **{v['label']}**): {v['meaning']}"
            for k, v in PALETTES.items()
        )
        return f"""## SteelSeries Apex 7 Keyboard Lighting (`apex7`)

{dev_lines if dev_lines else "No Apex 7 currently connected (use `/api/status` for its vault handle or nickname when active)."}

### Palettes (Ambient & Darkroom Orientation Maps)

{palette_bullets}

### Example Requests

```bash
# Flip keyboard to Emerald Canopy at 70% daytime brightness
curl -s -X POST "{base_url}/api/device/{example_target}/request" \\
  -H "Content-Type: application/json" \\
  -d '{{"request":"palette","params":{{"name":"emerald","scale":0.70}},"actor":"Companion","note":"emerald workshop delight"}}'

# Send 2 slow sinusoidal Garnet Ember breaths (6s each) settling at 25% darkroom
curl -s -X POST "{base_url}/api/device/{example_target}/request" \\
  -H "Content-Type: application/json" \\
  -d '{{"request":"breathe","params":{{"palette":"garnet","min_scale":0.18,"max_scale":0.70,"period":6.0,"cycles":2,"end_scale":0.25}},"actor":"Companion","note":"slow garnet pulse"}}'

# Smooth cosine RGB cross-fade across multiple palettes at 100% peripheral visibility, settling at 45% garnet
curl -s -X POST "{base_url}/api/device/{example_target}/request" \\
  -H "Content-Type: application/json" \\
  -d '{{"request":"roll","params":{{"palettes":["emerald","violet","amber","darkroom","garnet"],"scale":1.0,"step_seconds":4.0,"hold_seconds":1.5,"end_palette":"garnet","end_scale":0.45}},"actor":"Companion","note":"slow multi-palette roll"}}'
```
"""
