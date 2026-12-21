# Govee local BLE plugin

Status: implemented and packet-tested, but not yet physically verified on
Audre's two lights.

This plugin gives Habitat a local environmental color channel without a Govee
cloud login or API key. It does not activate itself, scan automatically, or
send a packet merely because Habitat connects.

## Supported first-pass profiles

| Model | Intended hardware | Color packet | Brightness wire range |
|---|---|---|---:|
| H6008 | RGBWW A19 bulb | legacy RGB subcommand `0x02` | 0-255 |
| H617A | 16.4 ft RGBIC strip | extended `0x15 0x01`, all 15 segments | 0-100 |

H6008's white-temperature channel is not exposed yet. The physical bulb is
RGBWW, but the first pass implements only the RGB behavior supported by the
inspected BLE protocol. It is better to have an honest smaller control surface
than a fictitious complete one.

Other Govee advertisements may appear in discovery results. Habitat refuses
actuation if it cannot infer one of the two supported models. If an
advertisement omits its model, an explicit mapping can be placed in the Govee
plugin config:

```json
{
  "model_overrides": {
    "DEVICE ADDRESS OR ADVERTISED NAME": "H6008"
  }
}
```

## State semantics

Govee control uses BLE write-without-response. A successful call proves that
the local BLE stack accepted the packet. It does not prove:

- hardware acknowledgement;
- a visible change;
- the perceived color of the room;
- the meaning another participant assigned to that color.

Responses therefore use `stage: transport_write_accepted`,
`hardware_ack: null`, `observed_effect: null`, and
`state_truth: last_requested_not_observed`.

The UI preserves an optional human name or meaning alongside the requested
hex color. `predator-at-the-threshold` is an initial invitation, not a
universal mood dictionary.

## Activation and physical verification

The plugin is discovered only after Habitat is restarted from a version that
contains it. It remains dormant unless `govee` is added to `active_plugins` or
activated in the Plugins tab.

On this Windows machine, do not start a BLE discovery scan while the Colmi ring
has an active session: the current adapter/driver has shown unstable behavior
under concurrent discovery. Pause/disconnect the ring first, power the target
light, run a bounded scan, and record:

1. exact advertised name and inferred model;
2. discovered service and write characteristic;
3. transport result for one low-brightness test color;
4. Audre's observation of the actual light and room;
5. whether the request's name/meaning fit the perceived result.

Do not merge the branch merely because packet tests pass. Capture the hardware
round (including failed or partly wrong colors) before claiming support.

## Protocol provenance

The implementation was independently written from the following MIT-licensed
protocol evidence inspected on 2026-07-29:

- [RishaanJ/govee-mcp](https://github.com/RishaanJ/govee-mcp), commit
  `48964e706091161a154be93eb3167bc0b4dee42c`: H617A control characteristic,
  all-segment RGBIC packet, power, brightness, and 20-byte XOR framing.
- [homebridge-plugins/homebridge-govee](https://github.com/homebridge-plugins/homebridge-govee),
  commit `088fb629eac7d64f1736e67ba6dcbbf850c9bac8`: service/write UUIDs,
  default RGB subcommand, model capability overrides, brightness scaling, and
  the same 20-byte XOR frame structure.

The likely retail-model mapping came from the purchase descriptions and must
still be confirmed from the physical labels or BLE advertisements.
