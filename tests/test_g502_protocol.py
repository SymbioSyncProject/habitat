"""No-hardware unit tests for Logitech G502 HERO HID++ 2.0 packet builder & requests."""
import asyncio
import sys
from pathlib import Path
import unittest
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from habitat.device_vault import is_raw_hardware_address  # noqa: E402
from habitat.plugins.base import DeviceInfo  # noqa: E402
from habitat.plugins.g502 import (  # noqa: E402
    EFFECT_IDX_DISABLED,
    EFFECT_IDX_FIXED_COLOR,
    G502_ADDRESS,
    HIDPP_LONG_REPORT_ID,
    HIDPP_LONG_REPORT_LEN,
    HIDPP_WIRED_DEV_IDX,
    PALETTES,
    PERSISTENCE_VOLATILE,
    ZONE_DPI,
    ZONE_LOGO,
    G502Device,
    build_hidpp_long,
    build_sw_control_packet,
    build_zone_disabled_packet,
    build_zone_fixed_rgb_packet,
)


class G502ProtocolTests(unittest.TestCase):
    def test_usb_address_is_recognized_and_anonymized_by_device_vault(self):
        self.assertTrue(is_raw_hardware_address(G502_ADDRESS))
        self.assertTrue(G502Device.scan_filter("Logitech G502 HERO", G502_ADDRESS))
        self.assertFalse(G502Device.scan_filter("SteelSeries Apex 7", "USB-1038-1612-MI01"))

    def test_hidpp_long_packets_match_0x8070_wire_format(self):
        sw_on = build_sw_control_packet(feat_idx=0x02, enable_software=True)
        self.assertEqual(len(sw_on), HIDPP_LONG_REPORT_LEN)
        self.assertEqual(sw_on[0], HIDPP_LONG_REPORT_ID)
        self.assertEqual(sw_on[1], HIDPP_WIRED_DEV_IDX)
        self.assertEqual(sw_on[2], 0x02)
        self.assertEqual(sw_on[3] >> 4, 0x08)  # fn 8 set_sw_control
        self.assertEqual(sw_on[4], 0x01)       # Software mode

        logo_off = build_zone_disabled_packet(feat_idx=0x02, zone_index=ZONE_LOGO)
        self.assertEqual(len(logo_off), HIDPP_LONG_REPORT_LEN)
        self.assertEqual(logo_off[3] >> 4, 0x03)  # fn 3 set_zone_effect
        self.assertEqual(logo_off[4], ZONE_LOGO)
        self.assertEqual(logo_off[5], EFFECT_IDX_DISABLED)
        self.assertEqual(logo_off[16], PERSISTENCE_VOLATILE)  # byte 12 of payload = offset 16

        logo_rgb = build_zone_fixed_rgb_packet(feat_idx=0x02, zone_index=ZONE_LOGO, rgb=(38, 6, 11))
        self.assertEqual(logo_rgb[4], ZONE_LOGO)
        self.assertEqual(logo_rgb[5], EFFECT_IDX_FIXED_COLOR)
        self.assertEqual(list(logo_rgb[6:9]), [38, 6, 11])
        self.assertEqual(logo_rgb[16], PERSISTENCE_VOLATILE)

    def test_off_and_palette_requests_with_stubbed_transport(self):
        dev = G502Device(DeviceInfo(address=G502_ADDRESS, name="Logitech G502 HERO", device_type="g502"))
        dev.connected = True
        calls = []

        async def fake_apply(action, logo_rgb, dpi_rgb, request_name):
            calls.append((action, logo_rgb, dpi_rgb, request_name))
            if logo_rgb is not None:
                dev._logo_rgb = list(logo_rgb)
            if dpi_rgb is not None:
                dev._dpi_rgb = list(dpi_rgb)
            dev._sw_control = action != "firmware"
            return {
                "ok": True,
                "stage": "hidpp20_ack_and_color_readback_verified",
                "request": request_name,
                "hardware_ack": True,
                "observed_effect": {"logo_rgb": list(dev._logo_rgb), "dpi_rgb": list(dev._dpi_rgb)},
            }

        dev._apply_zones = AsyncMock(side_effect=fake_apply)

        res_off = asyncio.run(dev.send_request("off", target="both"))
        self.assertTrue(res_off["ok"])
        self.assertEqual(dev._logo_rgb, [0, 0, 0])
        self.assertEqual(dev._dpi_rgb, [0, 0, 0])

        first_pal = next(iter(PALETTES))
        res_pal = asyncio.run(dev.send_request("palette", name=first_pal, target="logo", scale=0.20))
        self.assertTrue(res_pal["ok"])
        self.assertEqual(dev._dpi_rgb, [0, 0, 0])
        self.assertGreater(sum(dev._logo_rgb), 0)
        self.assertEqual(len(calls), 2)

    def test_disconnected_request_reports_honest_stage(self):
        dev = G502Device(DeviceInfo(address=G502_ADDRESS, name="Logitech G502 HERO", device_type="g502"))
        res = asyncio.run(dev.send_request("off"))
        self.assertFalse(res["ok"])
        self.assertEqual(res["stage"], "device_not_connected")


if __name__ == "__main__":
    unittest.main()
