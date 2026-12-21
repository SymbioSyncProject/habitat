"""Pure protocol tests: no discovery, connection, or light actuation."""

import unittest

from habitat.plugins.govee import (
    PROTOCOLS,
    GoveeLightDevice,
    brightness_frame,
    build_frame,
    color_frame,
    parse_rgb,
    power_frame,
)
from habitat.plugins.base import DeviceInfo


def xor_payload(packet: bytes) -> int:
    checksum = 0
    for value in packet[:19]:
        checksum ^= value
    return checksum


class GoveeProtocolTests(unittest.TestCase):
    def test_frame_is_twenty_bytes_with_xor_checksum(self):
        packet = build_frame(0x33, 0x05, 0x02, 0x4B, 0x1F, 0x6F)
        self.assertEqual(len(packet), 20)
        self.assertEqual(packet[-1], xor_payload(packet))

    def test_frame_rejects_bad_bytes_and_oversize_payload(self):
        with self.assertRaises(ValueError):
            build_frame(-1)
        with self.assertRaises(ValueError):
            build_frame(*range(20))

    def test_power_frames(self):
        self.assertEqual(power_frame(True)[:3], bytes([0x33, 0x01, 0x01]))
        self.assertEqual(power_frame(False)[:3], bytes([0x33, 0x01, 0x00]))

    def test_h6008_legacy_rgb_and_scaled_brightness(self):
        profile = PROTOCOLS["H6008"]
        color = color_frame((0x4B, 0x1F, 0x6F), profile)
        self.assertEqual(color[:6], bytes([0x33, 0x05, 0x02, 0x4B, 0x1F, 0x6F]))
        self.assertEqual(brightness_frame(50, profile)[:3], bytes([0x33, 0x04, 127]))

    def test_h617a_rgbic_all_segments_and_percent_brightness(self):
        profile = PROTOCOLS["H617A"]
        color = color_frame((0x4B, 0x1F, 0x6F), profile)
        self.assertEqual(
            color[:14],
            bytes([
                0x33, 0x05, 0x15, 0x01, 0x4B, 0x1F, 0x6F,
                0x00, 0x00, 0x00, 0x00, 0x00, 0xFF, 0x7F,
            ]),
        )
        self.assertEqual(brightness_frame(50, profile)[:3], bytes([0x33, 0x04, 50]))

    def test_hex_and_channel_color_inputs(self):
        self.assertEqual(parse_rgb({"hex": "#4b1f6f"}), (75, 31, 111))
        self.assertEqual(parse_rgb({"r": "75", "g": 31, "b": 111}), (75, 31, 111))
        with self.assertRaises(ValueError):
            parse_rgb({"hex": "#not-a-color"})

    def test_scan_filter_is_specific_to_govee_and_known_models(self):
        self.assertTrue(GoveeLightDevice.scan_filter("Govee_H617A_ABCD", "x"))
        self.assertTrue(GoveeLightDevice.scan_filter("ihoment_H6008", "x"))
        self.assertFalse(GoveeLightDevice.scan_filter("LVS-Ferri02", "x"))

    def test_model_is_inferred_through_underscore_delimiters(self):
        device = GoveeLightDevice(DeviceInfo(
            address="test-address",
            name="Govee_H617A_ABCD",
            device_type="govee",
        ))
        self.assertEqual(device.get_status()["model"], "H617A")
        self.assertTrue(device.get_status()["protocol_supported"])


class FakeBleakClient:
    is_connected = True

    def __init__(self):
        self.writes = []
        self.disconnect_count = 0

    async def write_gatt_char(self, uuid, packet, response):
        self.writes.append((uuid, packet, response))

    async def disconnect(self):
        self.disconnect_count += 1
        self.is_connected = False


class GoveeRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_color_result_reports_transport_not_observation(self):
        device = GoveeLightDevice(DeviceInfo(
            address="test-address",
            name="Govee_H6008_ABCD",
            device_type="govee",
        ))
        client = FakeBleakClient()
        device._client = client
        device._write_uuid = "test-write-uuid"
        device.connected = True

        result = await device.send_request(
            "color",
            hex="#4b1f6f",
            meaning="predator-at-the-threshold",
        )

        self.assertTrue(result["ok"])
        self.assertEqual(result["stage"], "transport_write_accepted")
        self.assertIsNone(result["hardware_ack"])
        self.assertIsNone(result["observed_effect"])
        self.assertEqual(result["requested_hex"], "#4b1f6f")
        self.assertEqual(result["meaning"], "predator-at-the-threshold")
        self.assertEqual(len(client.writes), 1)
        self.assertFalse(client.writes[0][2])

    async def test_unknown_model_is_gated_before_any_write(self):
        device = GoveeLightDevice(DeviceInfo(
            address="test-address",
            name="Govee_Unknown",
            device_type="govee",
        ))
        client = FakeBleakClient()
        device._client = client
        device._write_uuid = "test-write-uuid"
        device.connected = True

        result = await device.send_request("power", on=True)

        self.assertFalse(result["ok"])
        self.assertEqual(result["stage"], "api_rejected")
        self.assertEqual(client.writes, [])

    async def test_disconnect_is_state_neutral(self):
        device = GoveeLightDevice(DeviceInfo(
            address="test-address",
            name="Govee_H6008_ABCD",
            device_type="govee",
        ))
        client = FakeBleakClient()
        device._client = client
        device._write_uuid = "test-write-uuid"
        device.connected = True

        await device.disconnect()

        self.assertEqual(client.writes, [])
        self.assertEqual(client.disconnect_count, 1)
        self.assertFalse(device.connected)

    async def test_emergency_stop_requests_power_off(self):
        device = GoveeLightDevice(DeviceInfo(
            address="test-address",
            name="Govee_H617A_ABCD",
            device_type="govee",
        ))
        client = FakeBleakClient()
        device._client = client
        device._write_uuid = "test-write-uuid"
        device.connected = True

        result = await device.send_request("stop")

        self.assertTrue(result["ok"])
        self.assertEqual(result["stop_semantics"], "power_off")
        self.assertEqual(client.writes[0][1][:3], bytes([0x33, 0x01, 0x00]))


if __name__ == "__main__":
    unittest.main()
