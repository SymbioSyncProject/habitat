"""No-hardware unit tests for SteelSeries Apex 7 USB-HID palette & packet builder."""
import sys
from pathlib import Path
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "code"))

from habitat.plugins.apex7 import (  # noqa: E402
    ALL_KEYS,
    APEX7_ADDRESS,
    HOME_ANCHORS,
    PALETTES,
    PUNCTUATION,
    Apex7Device,
    build_palette_map,
)
from habitat.plugins.base import DeviceInfo  # noqa: E402


class Apex7ProtocolTests(unittest.TestCase):
    def test_key_matrix_has_112_unique_usages(self):
        self.assertEqual(len(ALL_KEYS), 112)
        self.assertEqual(len(set(ALL_KEYS)), 112)

    def test_palettes_scale_and_preserve_home_anchors(self):
        for name in ("emerald", "violet", "amber", "garnet", "darkroom"):
            self.assertIn(name, PALETTES)
            full_map = build_palette_map(name, scale=1.0)
            dim_map = build_palette_map(name, scale=0.25)
            self.assertEqual(len(full_map), 112)
            for hk in HOME_ANCHORS:
                self.assertGreater(sum(full_map[hk]), sum(dim_map[hk]))
            for pk in PUNCTUATION:
                self.assertGreater(sum(full_map[pk]), 0)

    def test_amber_and_darkroom_palettes_are_chromatically_distinct(self):
        amber_map = build_palette_map("amber", scale=1.0)
        dark_map = build_palette_map("darkroom", scale=1.0)
        # Letter A (0x04) and home anchor F (0x09) should have clearly separated RGB tuples
        self.assertNotEqual(amber_map[0x04], dark_map[0x04])
        self.assertNotEqual(amber_map[0x09], dark_map[0x09])

    def test_roll_request_interpolates_with_stubbed_writer(self):
        import asyncio
        from unittest.mock import AsyncMock

        dev = Apex7Device(DeviceInfo(address=APEX7_ADDRESS, name="SteelSeries Apex 7", device_type="apex7"))
        dev.connected = True
        written_frames = []

        async def fake_write(cmap, request):
            written_frames.append((request, cmap[0x04]))
            return {
                "ok": True,
                "stage": "usb_hid_feature_report_accepted",
                "request": request,
                "hardware_ack": True,
                "observed_effect": None,
            }

        dev._write_cmap = AsyncMock(side_effect=fake_write)

        async def run_short_roll():
            res = await dev.send_request(
                "roll",
                palettes=["emerald", "garnet"],
                scale=1.0,
                step_seconds=0.8,
                hold_seconds=0.0,
                end_palette="amber",
                end_scale=0.45,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["stage"], "usb_hid_roll_started")
            await dev._breathe_task

        asyncio.run(run_short_roll())
        self.assertGreater(len(written_frames), 5)
        self.assertEqual(dev._current_palette, "amber")
        self.assertAlmostEqual(dev._current_scale, 0.45)

    def test_scan_filter_matches_usb_address(self):
        self.assertTrue(Apex7Device.scan_filter("SteelSeries Apex 7", APEX7_ADDRESS))
        self.assertFalse(Apex7Device.scan_filter("LVS-Ferri", "AA:BB:CC:DD:EE:FF"))

    def test_disconnected_request_reports_honest_stage(self):
        dev = Apex7Device(DeviceInfo(address=APEX7_ADDRESS, name="SteelSeries Apex 7", device_type="apex7"))
        import asyncio
        res = asyncio.run(dev.send_request("palette", name="emerald", scale=0.5))
        self.assertFalse(res["ok"])
        self.assertEqual(res["stage"], "device_not_connected")


if __name__ == "__main__":
    unittest.main()
