"""
Logitech G502 HERO USB-HID darkroom & LED control plugin for habitat.

Speaks native 20-byte Logitech HID++ 2.0 / 4.2 Long Reports (0x11) over the
vendor HID++ collection (VID 0x046D, PID 0xC08B, UsagePage 0xFF00 / Usage 0x0002)
to Feature 0x8070 (colorLedEffects).

Zero Logitech G HUB bloatware, zero background telemetry services, zero EEPROM
flash wear (operates strictly in volatile software-control RAM so unplugging or
calling `firmware` restores hardware defaults cleanly).

Default behavior on connect (`auto_off_on_connect = True`):
    Immediately enables volatile software control and sets both Zone 1 ("G" Logo)
    and Zone 0 (Primary / DPI beacon) to EffectId::Disabled ([0, 0, 0]), snuffing
    the eye-searing factory rainbow loop automatically whenever habitat runs.

Truth semantics:
    - Transport: synchronous Win32 WriteFile / ReadFile on HID++ 2.0 collection.
    - `hardware_ack: True` means the G502 controller returned a matching HID++
      response frame (not an 0xFF error frame).
    - `observed_effect`: verified via HID++ `get_current_color` (fn 12) readback
      from the mouse LED controller (`controller_rgb_readback`), noting optical
      emission itself is not externally photodiode-sensed.
"""

from __future__ import annotations

import asyncio
import ctypes
from ctypes import wintypes
import sys
import time
from typing import Any

from ..base import Device, DeviceCapability, DeviceInfo

G502_ADDRESS = "USB-046D-C08B-COL05"
VID_TARGET = "vid_046d"
PID_TARGET = "pid_c08b"

HIDPP_LONG_REPORT_ID = 0x11
HIDPP_LONG_REPORT_LEN = 20
HIDPP_WIRED_DEV_IDX = 0xFF
HIDPP_ERR_FEAT_IDX = 0xFF
HIDPP_SW_ID = 0x0D

FEAT_IROOT = 0x0000
FEAT_COLOR_LED_EFFECTS = 0x8070

# 0x8070 colorLedEffects function IDs
FN_GET_INFO = 0x00
FN_GET_ZONE_INFO = 0x01
FN_GET_ZONE_EFFECT_INFO = 0x02
FN_SET_ZONE_EFFECT = 0x03
FN_GET_SW_CONTROL = 0x07
FN_SET_SW_CONTROL = 0x08
FN_GET_CURRENT_COLOR = 0x0C

ZONE_DPI = 0
ZONE_LOGO = 1

EFFECT_IDX_DISABLED = 0
EFFECT_IDX_FIXED_COLOR = 1
PERSISTENCE_VOLATILE = 0

PALETTES: dict[str, dict[str, Any]] = {
    "garnet": {
        "label": "Cinnabar-Garnet",
        "swatch": "#C82344",
        "meaning": "Dim nocturnal watchlight ember",
        "rgb": (255, 38, 72),
    },
    "emerald": {
        "label": "Emerald-Teal",
        "swatch": "#00A88F",
        "meaning": "Cool canopy workshop accent",
        "rgb": (0, 240, 180),
    },
    "violet": {
        "label": "Abyssal Violet",
        "swatch": "#7B4FE0",
        "meaning": "Deep focus midnight accent",
        "rgb": (170, 95, 255),
    },
    "amber": {
        "label": "Molten Honey-Gold",
        "swatch": "#F5A623",
        "meaning": "Warm honey-gold sanctuary glow",
        "rgb": (255, 175, 35),
    },
    "darkroom": {
        "label": "Terracotta Copper Darkroom",
        "swatch": "#B85D3B",
        "meaning": "Low-glare copper darkroom whisper",
        "rgb": (225, 98, 58),
    },
}


def _clamp_byte(v: float) -> int:
    return max(0, min(255, int(round(v))))


def _clamp_scale(s: float) -> float:
    return max(0.0, min(1.0, float(s)))


def _parse_hex_rgb(hex_str: str) -> tuple[int, int, int]:
    clean = str(hex_str or "").strip().lstrip("#")
    if len(clean) != 6:
        raise ValueError(f"Expected 6-digit hex color, got {hex_str!r}")
    return (int(clean[0:2], 16), int(clean[2:4], 16), int(clean[4:6], 16))


def scale_rgb(rgb: tuple[int, int, int], scale: float) -> tuple[int, int, int]:
    s = _clamp_scale(scale)
    return (_clamp_byte(rgb[0] * s), _clamp_byte(rgb[1] * s), _clamp_byte(rgb[2] * s))


def build_hidpp_long(
    feat_idx: int,
    func_id: int,
    params: list[int] | tuple[int, ...] = (),
    dev_idx: int = HIDPP_WIRED_DEV_IDX,
    sw_id: int = HIDPP_SW_ID,
) -> bytes:
    """Build a 20-byte Logitech HID++ 2.0 Long Report (0x11)."""
    buf = bytearray(HIDPP_LONG_REPORT_LEN)
    buf[0] = HIDPP_LONG_REPORT_ID
    buf[1] = dev_idx & 0xFF
    buf[2] = feat_idx & 0xFF
    buf[3] = ((func_id & 0x0F) << 4) | (sw_id & 0x0F)
    for i, b in enumerate(params[:16]):
        buf[4 + i] = _clamp_byte(b)
    return bytes(buf)


def build_sw_control_packet(feat_idx: int, enable_software: bool = True) -> bytes:
    """Build `0x8070` fn 8 (`set_sw_control`) volatile ownership packet."""
    ctrl = 1 if enable_software else 0
    return build_hidpp_long(feat_idx, FN_SET_SW_CONTROL, (ctrl, 0, 0))


def build_zone_disabled_packet(feat_idx: int, zone_index: int) -> bytes:
    """Build `0x8070` fn 3 (`set_zone_effect`) packet setting zone to Disabled in volatile RAM."""
    params = [zone_index & 0xFF, EFFECT_IDX_DISABLED] + [0] * 10 + [PERSISTENCE_VOLATILE, 0, 0, 0]
    return build_hidpp_long(feat_idx, FN_SET_ZONE_EFFECT, params)


def build_zone_fixed_rgb_packet(
    feat_idx: int,
    zone_index: int,
    rgb: tuple[int, int, int],
    effect_ordinal: int = EFFECT_IDX_FIXED_COLOR,
) -> bytes:
    """Build `0x8070` fn 3 (`set_zone_effect`) packet setting zone to FixedColor RGB in volatile RAM."""
    r, g, b = (_clamp_byte(rgb[0]), _clamp_byte(rgb[1]), _clamp_byte(rgb[2]))
    params = [zone_index & 0xFF, effect_ordinal & 0xFF, r, g, b] + [0] * 7 + [PERSISTENCE_VOLATILE, 0, 0, 0]
    return build_hidpp_long(feat_idx, FN_SET_ZONE_EFFECT, params)


# --------------------------------------------------------------------------
# Win32 SetupAPI + HID++ 2.0 Transport (Windows only; graceful no-op elsewhere)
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

    class _HIDP_CAPS(ctypes.Structure):
        _fields_ = [
            ("Usage", wintypes.USHORT),
            ("UsagePage", wintypes.USHORT),
            ("InputReportByteLength", wintypes.USHORT),
            ("OutputReportByteLength", wintypes.USHORT),
            ("FeatureReportByteLength", wintypes.USHORT),
            ("Reserved", wintypes.USHORT * 17),
            ("NumberLinkCollectionNodes", wintypes.USHORT),
            ("NumberInputButtonCaps", wintypes.USHORT),
            ("NumberInputValueCaps", wintypes.USHORT),
            ("NumberInputDataIndices", wintypes.USHORT),
            ("NumberOutputButtonCaps", wintypes.USHORT),
            ("NumberOutputValueCaps", wintypes.USHORT),
            ("NumberOutputDataIndices", wintypes.USHORT),
            ("NumberFeatureButtonCaps", wintypes.USHORT),
            ("NumberFeatureValueCaps", wintypes.USHORT),
            ("NumberFeatureDataIndices", wintypes.USHORT),
        ]

    _SetupDiGetClassDevsW = _setupapi.SetupDiGetClassDevsW
    _SetupDiGetClassDevsW.restype = wintypes.HANDLE
    _SetupDiGetClassDevsW.argtypes = [ctypes.POINTER(_GUID), wintypes.LPCWSTR, wintypes.HWND, wintypes.DWORD]

    _SetupDiEnumDeviceInterfaces = _setupapi.SetupDiEnumDeviceInterfaces
    _SetupDiEnumDeviceInterfaces.restype = wintypes.BOOL
    _SetupDiEnumDeviceInterfaces.argtypes = [
        wintypes.HANDLE, ctypes.c_void_p, ctypes.POINTER(_GUID), wintypes.DWORD,
        ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
    ]

    _SetupDiGetDeviceInterfaceDetailW = _setupapi.SetupDiGetDeviceInterfaceDetailW
    _SetupDiGetDeviceInterfaceDetailW.restype = wintypes.BOOL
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

    _WriteFile = _kernel32.WriteFile
    _WriteFile.restype = wintypes.BOOL
    _WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]

    _ReadFile = _kernel32.ReadFile
    _ReadFile.restype = wintypes.BOOL
    _ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]

    _CloseHandle = _kernel32.CloseHandle
    _CloseHandle.argtypes = [wintypes.HANDLE]
    _CloseHandle.restype = wintypes.BOOL

    _HidD_GetPreparsedData = _hid.HidD_GetPreparsedData
    _HidD_GetPreparsedData.restype = wintypes.BOOLEAN
    _HidD_GetPreparsedData.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_void_p)]

    _HidD_FreePreparsedData = _hid.HidD_FreePreparsedData
    _HidD_FreePreparsedData.argtypes = [ctypes.c_void_p]

    _HidP_GetCaps = _hid.HidP_GetCaps
    _HidP_GetCaps.restype = wintypes.LONG
    _HidP_GetCaps.argtypes = [ctypes.c_void_p, ctypes.POINTER(_HIDP_CAPS)]


def find_g502_hidpp_path() -> str | None:
    """Locate the Win32 HID++ 2.0 20-byte collection (UsagePage 0xFF00, Usage 0x0002) for G502 HERO."""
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
            if VID_TARGET in low and PID_TARGET in low:
                h = _CreateFileW(path, 0, 3, None, 3, 0, None)
                if h != wintypes.HANDLE(-1).value:
                    try:
                        pp = ctypes.c_void_p()
                        if _HidD_GetPreparsedData(wintypes.HANDLE(h), ctypes.byref(pp)):
                            try:
                                caps = _HIDP_CAPS()
                                _HidP_GetCaps(pp, ctypes.byref(caps))
                                if (
                                    caps.UsagePage == 0xFF00
                                    and caps.Usage == 0x0002
                                    and caps.OutputReportByteLength == HIDPP_LONG_REPORT_LEN
                                ):
                                    return path
                            finally:
                                _HidD_FreePreparsedData(pp)
                    finally:
                        _CloseHandle(wintypes.HANDLE(h))
    finally:
        _SetupDiDestroyDeviceInfoList(hdev)
    return None


def _hidpp_exchange(handle: int, packet: bytes, sw_id: int = HIDPP_SW_ID) -> list[int]:
    tx = (ctypes.c_ubyte * HIDPP_LONG_REPORT_LEN).from_buffer_copy(packet)
    written = wintypes.DWORD(0)
    if not _WriteFile(wintypes.HANDLE(handle), ctypes.byref(tx), HIDPP_LONG_REPORT_LEN, ctypes.byref(written), None):
        raise RuntimeError(f"HID++ WriteFile failed with Win32 error {_kernel32.GetLastError()}")
    for _ in range(12):
        rx = (ctypes.c_ubyte * HIDPP_LONG_REPORT_LEN)()
        read_n = wintypes.DWORD(0)
        if not _ReadFile(wintypes.HANDLE(handle), ctypes.byref(rx), HIDPP_LONG_REPORT_LEN, ctypes.byref(read_n), None):
            raise RuntimeError(f"HID++ ReadFile failed with Win32 error {_kernel32.GetLastError()}")
        arr = list(rx)
        if arr[0] != HIDPP_LONG_REPORT_ID or arr[1] != HIDPP_WIRED_DEV_IDX:
            continue
        if arr[2] == HIDPP_ERR_FEAT_IDX:
            err_code = arr[6] if len(arr) > 6 else -1
            raise RuntimeError(f"HID++ device returned error frame 0xFF (code=0x{err_code:02x})")
        if (arr[3] & 0x0F) == (sw_id & 0x0F):
            return arr
    raise RuntimeError("HID++ response timed out after 12 frames")


def _win32_query_and_apply(
    path: str,
    action: str,
    logo_rgb: tuple[int, int, int] | None = None,
    dpi_rgb: tuple[int, int, int] | None = None,
) -> dict[str, Any]:
    """Open HID++ handle, resolve 0x8070 feature index, execute action, and read back live zone RGB."""
    h = _CreateFileW(path, 0xC0000000, 3, None, 3, 0, None)
    if h == wintypes.HANDLE(-1).value:
        raise RuntimeError(f"CreateFileW failed with Win32 error {_kernel32.GetLastError()}")
    try:
        root_pkt = build_hidpp_long(0x00, 0x00, (0x80, 0x70, 0x00))
        root_rx = _hidpp_exchange(h, root_pkt)
        feat_idx = root_rx[4]
        if feat_idx == 0:
            raise RuntimeError("Logitech device did not report HID++ Feature 0x8070 (colorLedEffects)")

        if action == "firmware":
            _hidpp_exchange(h, build_sw_control_packet(feat_idx, enable_software=False))
        elif action in {"apply", "off"}:
            _hidpp_exchange(h, build_sw_control_packet(feat_idx, enable_software=True))
            if logo_rgb is not None:
                if logo_rgb == (0, 0, 0):
                    _hidpp_exchange(h, build_zone_disabled_packet(feat_idx, ZONE_LOGO))
                else:
                    _hidpp_exchange(h, build_zone_fixed_rgb_packet(feat_idx, ZONE_LOGO, logo_rgb))
            if dpi_rgb is not None:
                if dpi_rgb == (0, 0, 0):
                    _hidpp_exchange(h, build_zone_disabled_packet(feat_idx, ZONE_DPI))
                else:
                    _hidpp_exchange(h, build_zone_fixed_rgb_packet(feat_idx, ZONE_DPI, dpi_rgb))
        elif action != "read":
            raise ValueError(f"Unsupported internal G502 action {action!r}")

        sw_rx = _hidpp_exchange(h, build_hidpp_long(feat_idx, FN_GET_SW_CONTROL, (0, 0, 0)))
        c0_rx = _hidpp_exchange(h, build_hidpp_long(feat_idx, FN_GET_CURRENT_COLOR, (ZONE_DPI, 0, 0)))
        c1_rx = _hidpp_exchange(h, build_hidpp_long(feat_idx, FN_GET_CURRENT_COLOR, (ZONE_LOGO, 0, 0)))

        return {
            "feat_idx": feat_idx,
            "sw_control": bool(sw_rx[4]),
            "dpi_rgb": [c0_rx[5], c0_rx[6], c0_rx[7]],
            "logo_rgb": [c1_rx[5], c1_rx[6], c1_rx[7]],
        }
    finally:
        _CloseHandle(wintypes.HANDLE(h))


# --------------------------------------------------------------------------
# Habitat Device Plugin
# --------------------------------------------------------------------------

class G502Device(Device):
    """Zero-G-Hub Win32 HID++ 2.0 LED bridge for Logitech G502 HERO."""

    _auto_off_on_connect: bool = True
    _default_scale: float = 0.15

    def __init__(self, info: DeviceInfo):
        super().__init__(info)
        if not self.name:
            self.name = "Logitech G502 HERO"
        self._hid_path: str | None = None
        self._connected_at: float = 0.0
        self._mode: str = "unknown"
        self._current_palette: str = "garnet"
        self._current_scale: float = self._default_scale
        self._logo_rgb: list[int] = [0, 0, 0]
        self._dpi_rgb: list[int] = [0, 0, 0]
        self._sw_control: bool = False
        self._last_write_at: float | None = None

    @classmethod
    def device_type_name(cls) -> str:
        return "g502"

    @classmethod
    def tab_label(cls) -> str:
        return "G502 Mouse"

    @classmethod
    def tab_description(cls) -> str:
        return "Logitech G502 HERO HID++ 2.0 darkroom stealth & dim LED control (zero G HUB bloatware)"

    @classmethod
    def configure(cls, config: dict) -> None:
        if "auto_off_on_connect" in config:
            cls._auto_off_on_connect = bool(config["auto_off_on_connect"])
        if "default_scale" in config:
            try:
                cls._default_scale = _clamp_scale(float(config["default_scale"]))
            except (TypeError, ValueError):
                pass

    @classmethod
    def config_status(cls) -> list[dict]:
        path = find_g502_hidpp_path()
        return [
            {
                "label": "HID++ 2.0 interface",
                "value": "VID_046D & PID_C08B (0xFF00/0x0002) detected" if path else "not detected on USB bus",
                "ok": bool(path),
                "detail": f"Auto-snuff G-Logo on connect: {'enabled' if cls._auto_off_on_connect else 'disabled'}",
            }
        ]

    @classmethod
    def scan_filter(cls, name: str, address: str) -> bool:
        addr = (address or "").upper()
        nm = (name or "").lower()
        return addr == G502_ADDRESS or "046D-C08B" in addr or "g502" in nm

    @classmethod
    async def discover_local(cls) -> list[DeviceInfo]:
        path = await asyncio.to_thread(find_g502_hidpp_path)
        if not path:
            return []
        return [
            DeviceInfo(
                address=G502_ADDRESS,
                name="Logitech G502 HERO",
                device_type=cls.device_type_name(),
                signal_strength=0,
                extra={"transport": "usb_hidpp20", "hid_path": path},
            )
        ]

    async def connect(self) -> bool:
        path = await asyncio.to_thread(find_g502_hidpp_path)
        if not path:
            self.emit_event("CONNECT_FAIL", "G502 HERO HID++ 2.0 collection not found")
            return False
        try:
            if self._auto_off_on_connect:
                state = await asyncio.to_thread(
                    _win32_query_and_apply, path, "off", (0, 0, 0), (0, 0, 0)
                )
                self._mode = "stealth_off"
                self._last_write_at = time.monotonic()
            else:
                state = await asyncio.to_thread(_win32_query_and_apply, path, "read")
                self._mode = "stealth_off" if (state["logo_rgb"] == [0, 0, 0] and state["dpi_rgb"] == [0, 0, 0]) else "firmware"
        except Exception as e:
            self.emit_event("CONNECT_FAIL", f"G502 HID++ handshake failed: {e}")
            return False

        self._hid_path = path
        self._sw_control = state["sw_control"]
        self._logo_rgb = state["logo_rgb"]
        self._dpi_rgb = state["dpi_rgb"]
        self.connected = True
        self._connected_at = time.monotonic()
        note = "auto-snuffed G-Logo & DPI to [0, 0, 0]" if self._auto_off_on_connect else f"logo={self._logo_rgb}"
        self.emit_event("CONNECTED", f"HID++ 2.0 ready ({note})")
        return True

    async def disconnect(self):
        self.connected = False
        self._hid_path = None
        self.emit_event("DISCONNECTED", "Released G502 HID++ handle (last volatile LED state left intact)")

    def get_capabilities(self) -> list[DeviceCapability]:
        return [DeviceCapability.LED]

    def get_status(self) -> dict:
        uptime = round(time.monotonic() - self._connected_at, 1) if self.connected and self._connected_at else 0.0
        return {
            "model": "Logitech G502 HERO (HID++ 2.0 Feature 0x8070)",
            "transport": "win32_usb_hidpp20_long_0x11",
            "battery": -1,
            "uptime_seconds": uptime,
            "state_truth": "hidpp_0x8070_get_current_color_readback",
            "mode": self._mode,
            "software_control": self._sw_control,
            "logo_rgb": list(self._logo_rgb),
            "dpi_rgb": list(self._dpi_rgb),
            "auto_off_on_connect": self._auto_off_on_connect,
            "last_requested_palette": self._current_palette if self._mode == "palette" else None,
            "last_requested_brightness_pct": int(round(self._current_scale * 100)),
            "last_write_age_seconds": round(time.monotonic() - self._last_write_at, 1) if self._last_write_at else None,
        }

    async def keepalive(self):
        if not self.connected:
            return
        path = await asyncio.to_thread(find_g502_hidpp_path)
        if not path:
            self.connected = False
            self._hid_path = None
            if self._on_disconnect:
                self._on_disconnect(self)
        else:
            self._hid_path = path

    async def _apply_zones(
        self,
        action: str,
        logo_rgb: tuple[int, int, int] | None,
        dpi_rgb: tuple[int, int, int] | None,
        request_name: str,
    ) -> dict:
        path = self._hid_path or await asyncio.to_thread(find_g502_hidpp_path)
        if not path:
            self.connected = False
            return {
                "ok": False,
                "stage": "hardware_unavailable",
                "request": request_name,
                "error": "G502 HERO HID++ 2.0 interface not present",
                "transport": "win32_usb_hidpp20_long_0x11",
                "hardware_ack": False,
                "observed_effect": None,
            }
        try:
            state = await asyncio.to_thread(_win32_query_and_apply, path, action, logo_rgb, dpi_rgb)
            self._hid_path = path
            self._sw_control = state["sw_control"]
            self._logo_rgb = state["logo_rgb"]
            self._dpi_rgb = state["dpi_rgb"]
            self._last_write_at = time.monotonic()
            return {
                "ok": True,
                "stage": "hidpp20_ack_and_color_readback_verified",
                "request": request_name,
                "transport": "win32_usb_hidpp20_long_0x11",
                "hardware_ack": True,
                "observed_effect": {
                    "logo_rgb": list(self._logo_rgb),
                    "dpi_rgb": list(self._dpi_rgb),
                    "software_control": self._sw_control,
                },
                "truth_note": (
                    f"HID++ 0x8070 acknowledged in volatile RAM; controller readback confirmed "
                    f"G-Logo={self._logo_rgb}, DPI={self._dpi_rgb}."
                ),
            }
        except Exception as e:
            return {
                "ok": False,
                "stage": "transport_write_failed",
                "request": request_name,
                "error": str(e),
                "transport": "win32_usb_hidpp20_long_0x11",
                "hardware_ack": False,
                "observed_effect": None,
                "truth_note": f"HID++ 2.0 exchange failed: {e}",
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
        target = str(kwargs.get("target") or "both").strip().lower()
        if target not in {"both", "logo", "dpi"}:
            return {
                "ok": False,
                "stage": "api_rejected",
                "request": req,
                "error": f"Unknown target {target!r}; choose from both, logo, dpi",
            }

        if req in {"off", "stealth", "stop"}:
            logo = (0, 0, 0) if target in {"both", "logo"} else None
            dpi = (0, 0, 0) if target in {"both", "dpi"} else None
            res = await self._apply_zones("off", logo, dpi, request_name="off")
            if res.get("ok"):
                self._mode = "stealth_off"
                self.emit_event("TX", f"off ({target}) -> logo={self._logo_rgb} dpi={self._dpi_rgb}")
            return res

        elif req in {"palette", "light"}:
            name = str(kwargs.get("name") or kwargs.get("palette") or self._current_palette).strip().lower()
            if name not in PALETTES:
                return {
                    "ok": False,
                    "stage": "api_rejected",
                    "request": req,
                    "error": f"Unknown palette {name!r}; choose from {', '.join(PALETTES)}",
                }
            scale = _clamp_scale(kwargs.get("scale", self._current_scale))
            rgb = scale_rgb(PALETTES[name]["rgb"], scale)
            logo = rgb if target in {"both", "logo"} else (0, 0, 0)
            dpi = rgb if target == "both" else ((0, 0, 0) if target == "logo" else rgb)
            if kwargs.get("keep_other"):
                logo = rgb if target in {"both", "logo"} else None
                dpi = rgb if target in {"both", "dpi"} else None
            res = await self._apply_zones("apply", logo, dpi, request_name="palette")
            if res.get("ok"):
                self._mode = "palette"
                self._current_palette = name
                self._current_scale = scale
                self.emit_event("TX", f"palette={name} scale={int(round(scale * 100))}% ({target})")
            res.update({
                "palette": name,
                "palette_label": PALETTES[name]["label"],
                "scale": round(scale, 3),
                "brightness_pct": int(round(scale * 100)),
            })
            return res

        elif req in {"color", "solid"}:
            if "hex" in kwargs and kwargs["hex"]:
                try:
                    base_rgb = _parse_hex_rgb(str(kwargs["hex"]))
                except ValueError as e:
                    return {"ok": False, "stage": "api_rejected", "request": req, "error": str(e)}
            else:
                base_rgb = (
                    _clamp_byte(kwargs.get("r", 200)),
                    _clamp_byte(kwargs.get("g", 35)),
                    _clamp_byte(kwargs.get("b", 68)),
                )
            scale = _clamp_scale(kwargs.get("scale", 1.0))
            rgb = scale_rgb(base_rgb, scale)
            logo = rgb if target in {"both", "logo"} else None
            dpi = rgb if target in {"both", "dpi"} else None
            res = await self._apply_zones("apply", logo, dpi, request_name="color")
            if res.get("ok"):
                self._mode = "stealth_off" if (self._logo_rgb == [0, 0, 0] and self._dpi_rgb == [0, 0, 0]) else "color"
                self._current_scale = scale
                self.emit_event("TX", f"color={list(rgb)} ({target})")
            return res

        elif req in {"firmware", "onboard"}:
            res = await self._apply_zones("firmware", None, None, request_name="firmware")
            if res.get("ok"):
                self._mode = "firmware"
                self.emit_event("TX", "released software control back to G502 onboard firmware")
            return res

        elif req == "status":
            res = await self._apply_zones("read", None, None, request_name="status")
            res["status"] = self.get_status()
            return res

        return {
            "ok": False,
            "stage": "api_rejected",
            "request": req,
            "error": f"Unknown G502 request {req!r}; valid: off, stealth, palette, color, firmware, status",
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
                <button class="btn" onclick="g502SendPalette('{key}')"
                    style="display:flex; align-items:center; gap:10px; justify-content:flex-start; padding:9px 12px; text-align:left;">
                    <span style="width:14px; height:14px; border-radius:50%; background:{sw}; display:inline-block; flex-shrink:0; box-shadow:0 0 8px {sw};"></span>
                    <span>
                        <strong style="display:block; font-size:0.84rem;">{spec['label']}</strong>
                        <span style="font-size:0.73rem; color:var(--text-dim);">{spec['meaning']}</span>
                    </span>
                </button>
            """

        return f"""
        <div class="card" style="margin-bottom: 14px;">
            <div class="card-title">Target Mouse</div>
            <select id="g502-device-selector" onchange="g502UpdateStatus()" style="width: 100%; margin-top: 8px; padding: 8px; border-radius: 6px; background: var(--bg-input, #18181f); color: var(--text); border: 1px solid var(--border);">
                <option value="Logitech G502 HERO">Logitech G502 HERO</option>
            </select>
        </div>

        <div style="display: grid; grid-template-columns: repeat(auto-fit, minmax(280px, 1fr)); gap: 14px;">
            <div class="card">
                <div class="card-title">Darkroom Stealth (Kill Beacon)</div>
                <p style="font-size: 0.78rem; color: var(--text-dim); margin: 6px 0 12px;">
                    Operates in volatile HID++ 2.0 RAM (zero G HUB bloatware, zero EEPROM flash wear). Auto-snuffs both zones to <code>[0, 0, 0]</code> whenever habitat connects.
                </p>
                <div style="display: grid; gap: 8px;">
                    <button class="btn btn-primary" onclick="g502SendOff('both')" style="padding: 11px 14px; font-weight: 600;">
                        Kill All Mouse LEDs (G-Logo + DPI Off)
                    </button>
                    <div style="display: flex; gap: 8px;">
                        <button class="btn btn-small" onclick="g502SendOff('logo')" style="flex: 1;">Kill "G" Logo Only</button>
                        <button class="btn btn-small" onclick="g502SendOff('dpi')" style="flex: 1;">Kill DPI LEDs Only</button>
                    </div>
                </div>

                <div style="margin-top: 16px; padding-top: 12px; border-top: 1px solid var(--border);">
                    <div class="card-title" style="font-size: 0.85rem;">Optional Dim Ember Scale</div>
                    <div class="slider-group" style="margin-top: 8px;">
                        <div class="slider-label">
                            <span>Logo brightness</span>
                            <span class="slider-value" id="g502-scale-value">15%</span>
                        </div>
                        <input type="range" id="g502-scale-slider" min="3" max="100" value="15"
                            oninput="document.getElementById('g502-scale-value').textContent = this.value + '%'">
                    </div>
                    <div style="display: flex; gap: 8px; margin-top: 10px;">
                        <button class="btn btn-small" onclick="g502RestoreFirmware()" title="Releases software control back to mouse onboard profile">Restore Onboard Firmware</button>
                    </div>
                </div>
            </div>

            <div class="card">
                <div class="card-title">Optional Dim Darkroom Whisper (Logo Only, DPI Off)</div>
                <p style="font-size: 0.78rem; color: var(--text-dim); margin: 6px 0 10px;">
                    Tints only the palm logo at the dim slider scale above while keeping the side DPI beacon dark.
                </p>
                <div style="display: grid; gap: 8px;">
                    {cards_html}
                </div>
            </div>

            <div class="card">
                <div class="card-title">Controller Readback / Truth</div>
                <div id="g502-device-status" style="margin-top: 8px; font-family: var(--font-mono); font-size: 0.8rem; color: var(--text-dim);">
                    Not connected
                </div>
                <div id="g502-request-result" style="margin-top: 10px; padding-top: 8px; border-top: 1px solid var(--border); font-family: var(--font-mono); font-size: 0.78rem; color: var(--text-dim);">
                    Last request: auto-stealth on connect
                </div>
            </div>
        </div>
        """

    @classmethod
    def control_js(cls) -> str:
        return """
// === Logitech G502 HERO HID++ 2.0 controls ===
function g502Target() {
    var el = document.getElementById('g502-device-selector');
    if (el && el.value) return el.value;
    var entries = Object.entries(deviceState.devices || {});
    for (var i = 0; i < entries.length; i++) {
        if (entries[i][1] && entries[i][1].device_type === 'g502') return entries[i][0];
    }
    return 'Logitech G502 HERO';
}

function g502UpdateSelector(devices) {
    var el = document.getElementById('g502-device-selector');
    if (!el) return;
    var prev = el.value;
    var entries = Object.entries(devices || {}).filter(function(pair) {
        return pair[1] && pair[1].device_type === 'g502';
    });
    if (!entries.length) {
        el.innerHTML = '<option value="Logitech G502 HERO">Logitech G502 HERO (not connected)</option>';
        return;
    }
    el.innerHTML = entries.map(function(pair) {
        var handle = pair[0];
        var d = pair[1];
        return '<option value="' + esc(handle) + '">' + esc(d.name || 'Logitech G502 HERO') + '</option>';
    }).join('');
    if (prev && entries.some(function(pair) { return pair[0] === prev; })) {
        el.value = prev;
    }
}

function g502CurrentScaleFloat() {
    var el = document.getElementById('g502-scale-slider');
    var pct = el ? parseInt(el.value, 10) : 15;
    return Math.max(0.03, Math.min(1.0, pct / 100.0));
}

function g502Send(request, params) {
    sendWS({
        action: 'request',
        address: g502Target(),
        request: request,
        params: params || {},
        actor: 'Local UI'
    });
}

function g502SendOff(target) {
    g502Send('off', { target: target || 'both' });
}

function g502SendPalette(name) {
    g502Send('palette', { name: name, target: 'logo', scale: g502CurrentScaleFloat() });
}

function g502RestoreFirmware() {
    g502Send('firmware', {});
}

function g502UpdateStatus() {
    var panel = document.getElementById('g502-device-status');
    if (!panel) return;
    var addr = g502Target();
    var dev = (deviceState.devices || {})[addr];
    if (!dev || !dev.connected) {
        panel.innerHTML = 'G502 HERO not connected. Activate G502 Mouse on the Plugins tab, then Scan / Connect.';
        return;
    }
    var s = dev.status || {};
    var lines = [
        'Model: ' + (s.model || 'Logitech G502 HERO'),
        'Mode: ' + (s.mode || 'unknown'),
        'Software control: ' + (s.software_control ? 'active (volatile RAM)' : 'firmware loop'),
        'G-Logo RGB (readback): [' + ((s.logo_rgb || [0,0,0]).join(', ')) + ']',
        'DPI RGB (readback): [' + ((s.dpi_rgb || [0,0,0]).join(', ')) + ']',
        'Auto-off on connect: ' + (s.auto_off_on_connect ? 'yes' : 'no'),
        'Uptime: ' + formatUptime(s.uptime_seconds),
        'Truth: ' + (s.state_truth || 'hidpp_0x8070_get_current_color_readback')
    ];
    panel.innerHTML = lines.map(function(l) { return '<div>' + esc(l) + '</div>'; }).join('');
}

if (!window._pluginRequestResultHooks) window._pluginRequestResultHooks = [];
window._pluginRequestResultHooks.push(function(msg) {
    if (!msg || String(msg.address || '').toLowerCase() !== String(g502Target()).toLowerCase()) return;
    var res = msg.result || {};
    var panel = document.getElementById('g502-request-result');
    if (!panel) return;
    var cls = res.ok ? 'color: var(--success);' : 'color: var(--danger);';
    panel.innerHTML = [
        '<div><strong>Last request:</strong> ' + esc(res.request || '') + ' (' + esc(msg.actor || 'API') + ')</div>',
        '<div>Stage: <span style="' + cls + '">' + esc(res.stage || 'unknown') + '</span></div>',
        '<div style="white-space:normal; margin-top:4px;">' + esc(res.truth_note || '') + '</div>'
    ].join('');
});

if (!window._pluginStatusHooks) window._pluginStatusHooks = [];
window._pluginStatusHooks.push(function(data) {
    g502UpdateSelector(data.devices);
    g502UpdateStatus();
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
                f"- **{d.get('name', 'Logitech G502 HERO')}** (`{handle}`) — "
                f"mode `{s.get('mode', '?')}`, G-Logo `{s.get('logo_rgb', [0, 0, 0])}`\n"
            )
        return f"""## Logitech G502 HERO Darkroom LED Control (`g502`)

{dev_lines if dev_lines else "No G502 HERO currently connected."}

### Example Requests

```bash
# Snuff both the G-Logo and DPI indicator LEDs to [0, 0, 0] in volatile RAM
curl -s -X POST "{base_url}/api/device/{example_target}/request" \\
  -H "Content-Type: application/json" \\
  -d '{{"request":"off","params":{{"target":"both"}},"actor":"companion","note":"darkroom stealth"}}'

# Set a subtle 12% Cinnabar-Garnet ember on the G-Logo while keeping DPI dark
curl -s -X POST "{base_url}/api/device/{example_target}/request" \\
  -H "Content-Type: application/json" \\
  -d '{{"request":"palette","params":{{"name":"garnet","target":"logo","scale":0.12}},"actor":"companion","note":"dim garnet whisper"}}'
```
"""
