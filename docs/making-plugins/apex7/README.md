# SteelSeries Apex 7 Plugin (`apex7`)

Local Win32 USB-HID per-key ambient and finger-orientation lighting plugin for the **SteelSeries Apex 7** (`VID_1038`, `PID_1612`, `MI_01`, HID Usage Page `0xFFC0`).

Runs with **zero** SteelSeries GG software, **zero** account login, and **zero** cloud telemetry.

## Transport & Truth Semantics

- **Address:** `USB-1038-1612-MI01` (discovered locally via `Apex7Device.discover_local()` without triggering Bluetooth scans).
- **Direct Per-Key RGB (`0x3A`):** Sends a synchronous `643`-byte HID Feature Report (`HidD_SetFeature`) across the `112`-key matrix (`ReportID=0x00, Cmd=0x3A, Count=0x70`, followed by `112 × [hid_usage, R, G, B]`).
- **Onboard Restore (`0x3B`):** Sends a `65`-byte Output Report (`0x00, 0x3B, ...`) only when explicitly requested via `{"request": "onboard"}`. Normal `disconnect()` leaves the last calm palette intact in keyboard SRAM so restarting `habitat` never flash-bangs a dark room with factory rainbow animations.
- **Truth Stage:** `stage: "usb_hid_feature_report_accepted"`, `hardware_ack: true`, `observed_effect: null` (the USB control-pipe `SET_REPORT` is synchronously ACKed by the keyboard MCU, though optical LED output is not measured back).

## Built-In Zone-Mapped Palettes

Every palette preserves home-row orientation contrast on `F`, `J`, and `Numpad 5`, distinct `Enter / Esc / Backspace` accents, and smooth `scale` dimming from `0.05` (`5%` deep darkroom) to `1.00` (`100%` bright daylight):

| Palette ID | Swatch | Label | Intended State |
| :--- | :--- | :--- | :--- |
| `emerald` | `#00A88F` | **Emerald Canopy** | Math, music, and workshop delight |
| `violet` | `#7B4FE0` | **Abyssal Violet** | Deep focus and late-night work |
| `amber` | `#D9822B` | **Molten Amber** | Warm sanctuary and zero-demand rest |
| `garnet` | `#C82344` | **Garnet Ember** | Slow-burn ember and nighttime gravity |
| `darkroom` | `#825F46` | **Woodsmoke Darkroom** | Lights-out orientation baseline (`0.25` = `-75%`) |

## Supported Requests (`POST /api/device/USB-1038-1612-MI01/request`)

- `palette`: `{"name": "emerald", "scale": 0.70}`
- `scale`: `{"scale": 0.25}` (rescales active palette or solid color)
- `breathe`: `{"palette": "garnet", "min_scale": 0.18, "max_scale": 0.75, "period": 6.0, "cycles": 2, "end_scale": 0.60}`
- `solid`: `{"hex": "#00A88F", "scale": 0.50}` (or `{"r": 0, "g": 168, "b": 143}`)
- `stop`: Cancels any running `breathe` task and parks at calm `<= 0.25` scale
- `onboard`: Releases direct USB-HID control back to SteelSeries onboard flash profile
