import asyncio
from contextlib import closing
import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from cryptography.exceptions import InvalidTag

from habitat.device_vault import (
    DeviceVault,
    is_raw_hardware_address,
    is_vault_handle,
    load_or_create_vault_key,
)
from habitat.logger import Logger
from habitat.manager import DeviceManager
from habitat.plugins.base import Device, DeviceCapability, DeviceInfo
from habitat.reach_journal import ReachJournal


class _DummyDevice(Device):
    @classmethod
    def device_type_name(cls) -> str:
        return "dummy"

    @classmethod
    def scan_filter(cls, name: str, address: str) -> bool:
        return "dummy" in (name or "").lower()

    async def connect(self) -> bool:
        self.connected = True
        return True

    async def disconnect(self):
        self.connected = False

    async def send_request(self, request: str, **kwargs) -> dict:
        # Intentionally echo raw self.address inside payload to prove manager sanitizes it!
        return {
            "ok": True,
            "stage": "transport_accepted",
            "address": self.address,
            "detail": f"Delivered {request} to {self.name} ({self.address})",
        }

    def get_capabilities(self) -> list[DeviceCapability]:
        return [DeviceCapability.BATTERY]

    def get_status(self) -> dict:
        return {"battery": 95, "raw_leak_probe": self.address}

    async def keepalive(self):
        pass

    @classmethod
    def skill_section(cls, devices: list[dict], base_url: str) -> str:
        return "\n".join(f"- {d['name']} (`{d['address']}`)" for d in devices)


class DeviceVaultCryptoTests(unittest.TestCase):
    def test_sqlite_stores_zero_plaintext_addresses_and_roundtrips(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "data" / "device_vault.sqlite"
            key_path = Path(tmp) / "data" / "device_vault.key"
            vault = DeviceVault(db_path=db_path, key_path=key_path)

            ble_raw = "AA:BB:CC:11:22:33"
            usb_raw = "USB-1038-1612-MI01"
            h_ble = vault.register(ble_raw, default_name="LVS-Domi", nickname="domi", device_type="lovense")
            h_usb = vault.register(usb_raw, default_name="SteelSeries Apex 7", device_type="apex7")

            self.assertTrue(is_vault_handle(h_ble))
            self.assertTrue(is_vault_handle(h_usb))
            self.assertNotEqual(h_ble, h_usb)

            # Inspect raw SQLite file bytes on disk: zero plaintext hardware substrings allowed
            raw_bytes = db_path.read_bytes()
            for secret_fragment in (
                b"AA:BB:CC",
                b"11:22:33",
                b"aa:bb:cc",
                b"1038-1612",
                b"MI01",
            ):
                self.assertNotIn(secret_fragment, raw_bytes)

            # Reloading from disk with the same key recovers full state
            reloaded = DeviceVault(db_path=db_path, key_path=key_path)
            self.assertEqual(reloaded.resolve_raw_address(h_ble), ble_raw)
            self.assertEqual(reloaded.resolve_raw_address("domi"), ble_raw)
            self.assertEqual(reloaded.resolve_raw_address("LVS-Domi"), ble_raw)
            self.assertEqual(reloaded.resolve_raw_address(h_usb), usb_raw)
            self.assertEqual(reloaded.resolve_raw_address("SteelSeries Apex 7"), usb_raw)
            self.assertEqual(reloaded.display_label(h_ble), "domi")
            self.assertEqual(reloaded.display_label(h_usb), "SteelSeries Apex 7")

    def test_aad_binding_detects_handle_swap_tampering(self):
        with TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "device_vault.sqlite"
            vault = DeviceVault(db_path=db_path)
            h1 = vault.register("AA:BB:CC:00:00:01", default_name="One")
            h2 = vault.register("AA:BB:CC:00:00:02", default_name="Two")

            # Swap ciphertext/nonce between h1 and h2 in SQLite -> AES-GCM AAD check must fail
            with closing(sqlite3.connect(str(db_path))) as conn:
                n1, c1 = conn.execute(
                    "SELECT nonce, ciphertext FROM vault_devices WHERE device_id = ?", (h1,)
                ).fetchone()
                conn.execute(
                    "UPDATE vault_devices SET nonce = ?, ciphertext = ? WHERE device_id = ?",
                    (n1, c1, h2),
                )
                conn.commit()

            with self.assertRaises(InvalidTag):
                DeviceVault(db_path=db_path)

    def test_nickname_outlives_subsequent_scan_registration(self):
        with TemporaryDirectory() as tmp:
            vault = DeviceVault(db_path=Path(tmp) / "vault.sqlite")
            raw = "44-55-66-77-88-99"
            h = vault.register(raw, default_name="R02_9900", device_type="colmi")
            self.assertEqual(vault.display_label(h), "R02_9900")

            # Human sets nickname
            vault.set_nickname(h, "thumb-ring")
            self.assertEqual(vault.display_label(h), "thumb-ring")
            self.assertEqual(vault.manufacturer_name(h), "R02_9900")

            # Later BLE scan re-registers raw address with advertised name -> nickname must survive!
            vault.register("44:55:66:77:88:99", default_name="R02_9900", device_type="colmi")
            self.assertEqual(vault.display_label(h), "thumb-ring")


class LoggerAndJournalScrubbingTests(unittest.TestCase):
    def test_logger_scrubs_registered_and_unregistered_addresses_on_disk_and_memory(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            vault = DeviceVault(db_path=tmp_path / "vault.sqlite")
            vault.register("AA:BB:CC:DD:EE:FF", default_name="R02_EEFF", nickname="my-ring", device_type="colmi")
            vault.register("11:22:33:44:55:66", default_name="Polar H10", device_type="polar")

            logger = Logger(log_dir=tmp_path / "logs", scrubber=vault.scrub_text)
            try:
                logger.log("DROP", "my-ring (AA:BB:CC:DD:EE:FF) dropped — RSSI -84 dBm", device="AA:BB:CC:DD:EE:FF")
                logger.log("POLAR_CONNECTED", "Polar H10 (11-22-33-44-55-66)", device="Polar H10")
                logger.log(
                    "SCAN_FAIL",
                    "WinRT BluetoothLE#BluetoothLEde:ad:be:ef:ca:fe and USB-1038-1612-MI01 timed out",
                    level="error",
                )
            finally:
                logger.close()

            recent = logger.recent(10)
            self.assertEqual(recent[0]["device"], "my-ring")
            self.assertEqual(recent[0]["detail"], "my-ring dropped — RSSI -84 dBm")
            self.assertEqual(recent[1]["detail"], "Polar H10")
            self.assertIn("<device:", recent[2]["detail"])

            # Verify rotating log file on disk contains zero raw addresses
            log_files = list((tmp_path / "logs").glob("symbiosync_*.log"))
            self.assertEqual(len(log_files), 1)
            disk_log = log_files[0].read_text(encoding="utf-8")
            for forbidden in (
                "AA:BB:CC:DD:EE:FF",
                "11-22-33-44-55-66",
                "11:22:33:44:55:66",
                "de:ad:be:ef:ca:fe",
                "USB-1038-1612-MI01",
            ):
                self.assertNotIn(forbidden.lower(), disk_log.lower())

    def test_manager_migrates_legacy_config_and_sanitizes_status_and_journal(self):
        with TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cfg_path = tmp_path / "config.json"
            raw_ble = "AA:BB:CC:DD:EE:01"
            raw_usb = "USB-1038-1612-MI01"
            cfg_path.write_text(
                json.dumps(
                    {
                        "devices": {
                            raw_ble: {"name": "ferri", "type": "lovense", "enabled": True},
                            raw_usb: {"name": "Apex 7", "type": "apex7", "enabled": True},
                        },
                        "active_plugins": ["apex7"],
                    }
                ),
                encoding="utf-8",
            )

            logger = Logger(log_dir=tmp_path / "logs")
            try:
                mgr = DeviceManager(config_path=cfg_path, logger=logger)

                # config.json on disk must now be keyed by dev_<12hex> handles with zero raw addresses
                rewritten_text = cfg_path.read_text(encoding="utf-8")
                self.assertNotIn(raw_ble, rewritten_text)
                self.assertNotIn(raw_usb, rewritten_text)
                rewritten = json.loads(rewritten_text)
                self.assertEqual(len(rewritten["devices"]), 2)
                for k in rewritten["devices"]:
                    self.assertTrue(is_vault_handle(k))
                    self.assertFalse(is_raw_hardware_address(k))

                # Pre-vault backup saved inside ignored data/
                self.assertTrue((tmp_path / "data" / "config.pre-vault.json").exists())

                # Attach live dummy device and verify status + request sanitization + nickname dispatch
                dummy_raw = "AA:BB:CC:DD:EE:99"
                dummy_handle = mgr.vault.register(dummy_raw, default_name="DummySensor", nickname="pulse-pad", device_type="dummy")
                dev = _DummyDevice(DeviceInfo(address=dummy_raw, name="pulse-pad", device_type="dummy"))
                dev.connected = True
                mgr.devices[dummy_raw] = dev

                status = mgr.get_status()
                status_json = json.dumps(status)
                self.assertNotIn(dummy_raw, status_json)
                self.assertIn(dummy_handle, status["devices"])
                self.assertEqual(status["devices"][dummy_handle]["name"], "pulse-pad")

                # Dispatch by human nickname ("pulse-pad") -> internal raw lookup succeeds, response sanitized!
                res = asyncio.run(mgr.send_request("pulse-pad", "ping"))
                self.assertTrue(res["ok"])
                self.assertEqual(res["address"], dummy_handle)
                self.assertEqual(res["detail"], "Delivered ping to pulse-pad")
                self.assertNotIn(dummy_raw, json.dumps(res))

                # ReachJournal sanitizes both new and historical pre-vault entries
                journal_path = tmp_path / "data" / "reach_events.jsonl"
                journal_path.write_text(
                    json.dumps(
                        {
                            "request_id": "legacy-1",
                            "target_address": raw_ble,
                            "target_alias": raw_ble,
                            "request": "vibrate",
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
                journal = ReachJournal(journal_path, sanitizer=mgr.vault.sanitize_payload)
                events = journal.recent(10)
                self.assertNotIn(raw_ble, json.dumps(events))
                self.assertEqual(events[0]["target_address"], mgr.public_id(raw_ble))
                self.assertEqual(events[0]["target_alias"], "ferri")
            finally:
                logger.close()


if __name__ == "__main__":
    unittest.main()
