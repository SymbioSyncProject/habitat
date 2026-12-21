"""Encrypted local vault for hardware device addresses (BLE MACs / USB-HID paths).

Stores raw hardware identifiers encrypted at rest (AES-256-GCM) in an ignored
local SQLite database (`data/device_vault.sqlite`) keyed by a local 256-bit
secret (`data/device_vault.key`).

Every layer above the raw OS transport (`config.json`, REST/WebSocket APIs,
browser UI, Companion `SKILL.md`, Reach Journal, and rotating log files)
interacts strictly with:
  1. Opaque machine-local HMAC handles (`dev_<12hex>`), and
  2. Human-facing labels (`nickname` when given, falling back to default
     manufacturer / advertised device name).

Raw hardware addresses are decrypted strictly in process memory when opening a
`BleakClient` or local USB-HID handle, and are actively scrubbed from all log
and exception text before reaching console, memory buffers, disk logs, or UI.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import Any

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF


_VAULT_SALT = b"habitat-device-vault-v1"
_ENC_INFO = b"aes-256-gcm-address-encryption"
_MAC_INFO = b"hmac-sha256-handle-derivation"

_HANDLE_RE = re.compile(r"^dev_[0-9a-f]{12}$", re.IGNORECASE)
_BLE_MAC_EXACT_RE = re.compile(r"^[0-9A-Fa-f]{2}(?:[:-][0-9A-Fa-f]{2}){5}$")
_USB_ID_EXACT_RE = re.compile(r"^USB-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[A-Za-z0-9_-]+$", re.IGNORECASE)

# Substring patterns for log / traceback scrubbing (catches colon/dash MACs even
# inside WinRT strings like "BluetoothLE#BluetoothLEaa:bb:cc:dd:ee:ff" while
# never false-matching UUIDs, IPv6 addresses, or ISO timestamps).
_BLE_MAC_FIND_RE = re.compile(
    r"(?<![0-9A-Fa-f][:-])(?<![0-9A-Fa-f]{2})"
    r"[0-9A-Fa-f]{2}(?:(:)[0-9A-Fa-f]{2}(?:\1[0-9A-Fa-f]{2}){4}|(-)[0-9A-Fa-f]{2}(?:\2[0-9A-Fa-f]{2}){4})"
    r"(?![0-9A-Fa-f])(?![:-][0-9A-Fa-f])"
)
_USB_ID_FIND_RE = re.compile(
    r"\bUSB-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[A-Za-z0-9_-]+\b",
    re.IGNORECASE,
)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def is_vault_handle(value: str) -> bool:
    """Return True if value is an opaque `dev_<12hex>` vault handle."""
    return bool(_HANDLE_RE.match((value or "").strip()))


def is_raw_hardware_address(value: str) -> bool:
    """Return True if value looks like a raw BLE MAC or USB hardware identifier."""
    s = (value or "").strip()
    return bool(_BLE_MAC_EXACT_RE.match(s) or _USB_ID_EXACT_RE.match(s))


def normalize_raw_address(address: str) -> str:
    """Canonicalize raw BLE MACs (uppercase colon-separated) and USB identifiers."""
    s = (address or "").strip().upper()
    if _BLE_MAC_EXACT_RE.match(s):
        return s.replace("-", ":")
    return s


def _read_valid_vault_key(path: Path) -> bytes:
    encoded = path.read_text(encoding="utf-8").strip()
    if not encoded or any(ch.isspace() for ch in encoded):
        raise RuntimeError(
            f"invalid Habitat device vault key at {path}; "
            "restore from backup or remove with vault DB to re-initialize"
        )
    padded = encoded + ("=" * (-len(encoded) % 4))
    raw = base64.urlsafe_b64decode(padded.encode("ascii"))
    if len(raw) < 32:
        raise RuntimeError(f"Habitat device vault key at {path} is shorter than 256 bits")
    return raw


def load_or_create_vault_key(path: Path) -> bytes:
    """Load the 256-bit local master key, creating it atomically with 0600 perms."""
    path = Path(path)
    if path.exists():
        return _read_valid_vault_key(path)

    path.parent.mkdir(parents=True, exist_ok=True)
    raw_key = secrets.token_bytes(32)
    encoded = base64.urlsafe_b64encode(raw_key).decode("ascii").rstrip("=")
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        fd = os.open(path, flags, 0o600)
    except FileExistsError:
        return _read_valid_vault_key(path)

    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(encoded + "\n")
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise

    try:
        path.chmod(0o600)
    except OSError:
        pass
    return raw_key


def _derive_subkey(master_key: bytes, info: bytes) -> bytes:
    return HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=_VAULT_SALT,
        info=info,
    ).derive(master_key)


@dataclass
class VaultEntry:
    device_id: str
    raw_address: str
    default_name: str
    nickname: str
    device_type: str
    created_at: str
    updated_at: str

    @property
    def label(self) -> str:
        """Human-facing name: given nickname first, then default manufacturer name."""
        if self.nickname:
            return self.nickname
        if self.default_name:
            return self.default_name
        prefix = self.device_type or "device"
        return f"{prefix}-{self.device_id[4:10]}"


class DeviceVault:
    """AES-256-GCM encrypted SQLite store + deterministic HMAC handle mapper."""

    def __init__(self, db_path: Path, key_path: Path | None = None):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.key_path = Path(key_path) if key_path else self.db_path.with_suffix(".key")

        master_key = load_or_create_vault_key(self.key_path)
        self._aesgcm = AESGCM(_derive_subkey(master_key, _ENC_INFO))
        self._hmac_key = _derive_subkey(master_key, _MAC_INFO)

        self._lock = RLock()
        self._by_id: dict[str, VaultEntry] = {}
        self._id_by_raw: dict[str, str] = {}

        self._init_db()
        self._load_all()

    # ------------------------------------------------------------------
    # SQLite & crypto primitives
    # ------------------------------------------------------------------

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path))
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS vault_devices (
                device_id TEXT PRIMARY KEY,
                nonce BLOB NOT NULL,
                ciphertext BLOB NOT NULL,
                default_name TEXT NOT NULL DEFAULT '',
                nickname TEXT NOT NULL DEFAULT '',
                device_type TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        return conn

    def _init_db(self) -> None:
        with closing(self._connect()) as conn:
            conn.commit()

    def _encrypt(self, device_id: str, raw_address: str) -> tuple[bytes, bytes]:
        nonce = os.urandom(12)
        ct = self._aesgcm.encrypt(
            nonce,
            raw_address.encode("utf-8"),
            device_id.encode("utf-8"),
        )
        return nonce, ct

    def _decrypt(self, device_id: str, nonce: bytes, ciphertext: bytes) -> str:
        pt = self._aesgcm.decrypt(
            bytes(nonce),
            bytes(ciphertext),
            device_id.encode("utf-8"),
        )
        return pt.decode("utf-8")

    def _load_all(self) -> None:
        with self._lock, closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT device_id, nonce, ciphertext, default_name, nickname,
                       device_type, created_at, updated_at
                FROM vault_devices
                """
            ).fetchall()
            for row in rows:
                dev_id, nonce, ct, def_name, nick, dtype, created, updated = row
                raw_addr = normalize_raw_address(self._decrypt(dev_id, nonce, ct))
                entry = VaultEntry(
                    device_id=dev_id.lower(),
                    raw_address=raw_addr,
                    default_name=def_name or "",
                    nickname=nick or "",
                    device_type=dtype or "",
                    created_at=created,
                    updated_at=updated,
                )
                self._by_id[entry.device_id] = entry
                self._id_by_raw[raw_addr] = entry.device_id

    def handle_for(self, raw_address: str) -> str:
        """Compute deterministic machine-local `dev_<12hex>` handle for a raw address."""
        norm = normalize_raw_address(raw_address)
        digest = hmac.new(self._hmac_key, norm.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"dev_{digest[:12]}"

    @staticmethod
    def _clean_name(candidate: str) -> str:
        s = (candidate or "").strip()
        if not s or is_raw_hardware_address(s) or is_vault_handle(s):
            return ""
        return s

    # ------------------------------------------------------------------
    # Registration & lookup
    # ------------------------------------------------------------------

    def register(
        self,
        raw_or_handle: str,
        *,
        default_name: str = "",
        nickname: str = "",
        device_type: str = "",
        overwrite_nickname: bool = False,
    ) -> str:
        """Register or update a device in the encrypted vault; returns `dev_<12hex>`."""
        ref = (raw_or_handle or "").strip()
        if not ref:
            raise ValueError("DeviceVault.register requires a non-empty address or handle")

        clean_default = self._clean_name(default_name)
        clean_nick = self._clean_name(nickname)
        clean_type = (device_type or "").strip()

        with self._lock:
            if is_vault_handle(ref):
                dev_id = ref.lower()
                existing = self._by_id.get(dev_id)
                if existing is None:
                    raise KeyError(f"Unknown vault handle: {dev_id}")
                norm_raw = existing.raw_address
            else:
                norm_raw = normalize_raw_address(ref)
                dev_id = self._id_by_raw.get(norm_raw) or self.handle_for(norm_raw)
                existing = self._by_id.get(dev_id)

            now = _utc_now()
            if existing is not None:
                kept_default = clean_default or existing.default_name
                if overwrite_nickname and clean_nick:
                    kept_nick = clean_nick
                else:
                    kept_nick = existing.nickname or clean_nick
                kept_type = clean_type or existing.device_type
                if (
                    kept_default == existing.default_name
                    and kept_nick == existing.nickname
                    and kept_type == existing.device_type
                ):
                    return dev_id
                created_at = existing.created_at
            else:
                kept_default = clean_default
                kept_nick = clean_nick
                kept_type = clean_type
                created_at = now

            nonce, ct = self._encrypt(dev_id, norm_raw)
            with closing(self._connect()) as conn:
                conn.execute(
                    """
                    INSERT INTO vault_devices (
                        device_id, nonce, ciphertext, default_name, nickname,
                        device_type, created_at, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(device_id) DO UPDATE SET
                        nonce = excluded.nonce,
                        ciphertext = excluded.ciphertext,
                        default_name = excluded.default_name,
                        nickname = excluded.nickname,
                        device_type = excluded.device_type,
                        updated_at = excluded.updated_at
                    """,
                    (dev_id, nonce, ct, kept_default, kept_nick, kept_type, created_at, now),
                )
                conn.commit()

            entry = VaultEntry(
                device_id=dev_id,
                raw_address=norm_raw,
                default_name=kept_default,
                nickname=kept_nick,
                device_type=kept_type,
                created_at=created_at,
                updated_at=now,
            )
            self._by_id[dev_id] = entry
            self._id_by_raw[norm_raw] = dev_id
            return dev_id

    def set_nickname(self, ref: str, nickname: str) -> str | None:
        """Explicitly set/overwrite the human nickname for a registered device."""
        clean_nick = self._clean_name(nickname)
        if not clean_nick:
            return None
        with self._lock:
            entry = self._resolve_entry(ref)
            if entry is None:
                if is_raw_hardware_address(ref):
                    return self.register(ref, nickname=clean_nick, overwrite_nickname=True)
                return None
            return self.register(
                entry.raw_address,
                nickname=clean_nick,
                overwrite_nickname=True,
            )

    def _resolve_entry(self, ref: str) -> VaultEntry | None:
        s = (ref or "").strip()
        if not s:
            return None
        with self._lock:
            if is_vault_handle(s):
                return self._by_id.get(s.lower())
            norm = normalize_raw_address(s)
            if norm in self._id_by_raw:
                return self._by_id.get(self._id_by_raw[norm])
            lower = s.lower()
            for entry in self._by_id.values():
                if entry.nickname and entry.nickname.lower() == lower:
                    return entry
            for entry in self._by_id.values():
                if entry.default_name and entry.default_name.lower() == lower:
                    return entry
            return None

    def resolve_raw_address(self, ref: str) -> str | None:
        """Resolve a handle, nickname, manufacturer name, or raw address to raw hardware address."""
        entry = self._resolve_entry(ref)
        if entry is not None:
            return entry.raw_address
        if is_raw_hardware_address(ref):
            return normalize_raw_address(ref)
        return None

    def resolve_handle(self, ref: str) -> str | None:
        """Resolve a handle, nickname, manufacturer name, or raw address to `dev_<12hex>`."""
        entry = self._resolve_entry(ref)
        if entry is not None:
            return entry.device_id
        if is_vault_handle(ref):
            return ref.strip().lower()
        if is_raw_hardware_address(ref):
            return self.handle_for(ref)
        return None

    def display_label(self, ref: str, fallback: str = "") -> str:
        """Return nickname || default manufacturer name; never returns a raw hardware address."""
        entry = self._resolve_entry(ref)
        clean_fallback = self._clean_name(fallback)
        if entry is not None:
            if entry.nickname:
                return entry.nickname
            if entry.default_name:
                return entry.default_name
            if clean_fallback:
                return clean_fallback
            return entry.label
        if clean_fallback:
            return clean_fallback
        if is_raw_hardware_address(ref):
            short = self.handle_for(ref)[4:10]
            return f"device-{short}"
        if is_vault_handle(ref):
            return f"device-{ref.strip().lower()[4:10]}"
        return (ref or "unknown-device").strip()

    def manufacturer_name(self, ref: str) -> str:
        """Return stored default manufacturer / advertised name if available."""
        entry = self._resolve_entry(ref)
        return entry.default_name if entry is not None else ""

    # ------------------------------------------------------------------
    # Log & payload scrubbing (zero raw addresses above the socket)
    # ------------------------------------------------------------------

    @staticmethod
    def _collapse_duplicate_label(text: str, label: str) -> str:
        if not label:
            return text
        escaped = re.escape(label)
        # Collapse patterns like "colmi8 (colmi8)" or "Apex 7 [Apex 7]" -> "colmi8" / "Apex 7"
        pattern = re.compile(
            rf"(?<!\w){escaped}\s*[\(\[]\s*{escaped}\s*[\)\]](?!\w)",
            re.IGNORECASE,
        )
        return pattern.sub(label, text)

    def scrub_text(self, text: str) -> str:
        """Replace all raw BLE MACs and USB hardware IDs in text with nicknames/manufacturer names."""
        if not text:
            return text
        out = str(text)

        with self._lock:
            entries = list(self._by_id.values())

        replaced_labels: list[str] = []
        for entry in entries:
            label = entry.label
            raw = entry.raw_address
            variants = {raw}
            if ":" in raw:
                variants.add(raw.replace(":", "-"))
            for variant in variants:
                pat = re.compile(re.escape(variant), re.IGNORECASE)
                if pat.search(out):
                    out = pat.sub(label, out)
                    replaced_labels.append(label)

        for label in set(replaced_labels):
            out = self._collapse_duplicate_label(out, label)

        # Fallback regex catch for any unregistered BLE MAC or USB hardware ID
        # (e.g. third-party bleak/WinRT tracebacks or unconfigured neighbor advertisements).
        def _replace_mac(match: re.Match) -> str:
            token = match.group(0)
            entry = self._resolve_entry(token)
            if entry is not None:
                return entry.label
            short = self.handle_for(token)[4:10]
            return f"<device:{short}>"

        out = _BLE_MAC_FIND_RE.sub(_replace_mac, out)
        out = _USB_ID_FIND_RE.sub(_replace_mac, out)
        return out

    def sanitize_payload(self, obj: Any, *, _key_hint: str = "") -> Any:
        """Recursively scrub raw hardware addresses from outgoing API/WebSocket structures."""
        if isinstance(obj, dict):
            cleaned: dict[Any, Any] = {}
            for k, v in obj.items():
                if isinstance(k, str) and is_raw_hardware_address(k):
                    new_k = self.resolve_handle(k) or self.handle_for(k)
                elif isinstance(k, str):
                    new_k = self.scrub_text(k)
                else:
                    new_k = k
                cleaned[new_k] = self.sanitize_payload(v, _key_hint=str(k).lower())
            return cleaned
        if isinstance(obj, list):
            return [self.sanitize_payload(item, _key_hint=_key_hint) for item in obj]
        if isinstance(obj, str):
            if _key_hint in {"address", "target_address"} and is_raw_hardware_address(obj):
                return self.resolve_handle(obj) or self.handle_for(obj)
            return self.scrub_text(obj)
        return obj
