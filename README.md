# BORA One for Home Assistant

[![GitHub release](https://img.shields.io/github/v/release/anzezupi/ha-bora-one)](https://github.com/anzezupi/ha-bora-one/releases)
[![HACS](https://img.shields.io/badge/HACS-Default-41BDF5.svg)](https://hacs.xyz/)
[![Validate](https://github.com/anzezupi/ha-bora-one/actions/workflows/validate.yml/badge.svg)](https://github.com/anzezupi/ha-bora-one/actions/workflows/validate.yml)
[![Buy me a coffee](https://img.shields.io/badge/☕_Buy_me_a_coffee-PayPal-0070BA?logo=paypal&logoColor=white)](https://paypal.me/anzezupi)

Custom integration (HACS) that shows what your BORA cooktop is doing in Home
Assistant: cooking zones, power levels, timers, BORA Assist, the cooktop
extractor and the odour filter. It talks to the cooktop **locally over
Bluetooth**, the same way the BORA One app does. No cloud account needed.

> **Tested on a real BORA X Pure.** Other models (Pure, S Pure, M Pure) use the
> same Bluetooth protocol and should work, but have not been tried yet.
> **If it works, or does not work, on your cooktop, please
> [open an issue](https://github.com/anzezupi/ha-bora-one/issues/new/choose)**
> with your model and, if something fails, the diagnostics and log lines.

The integration is **read-only** for cooktops: it never switches anything on
the cooktop. For the X BO oven it offers one command, **Stop programme**; it
never starts anything.

## How it works and why Bluetooth

BORA cooktops (X Pure, Pure, S Pure, M Pure) connect to Wi-Fi only to send
data to BORA's cloud (Microsoft Azure IoT Hub). They expose nothing on the
local network, and the BORA One app reads the live status only over
Bluetooth. This integration does the same.

The cooktop turns Bluetooth off about a minute after it is switched off.
That is normal: the integration then shows **Off** and reconnects as soon as
the cooktop is switched on again.

## Requirements

- A Bluetooth adapter on the Home Assistant host **within range of the
  cooktop** (a few metres), or an
  [ESPHome Bluetooth proxy](https://esphome.github.io/bluetooth-proxies/) in
  the kitchen. See the
  [Home Assistant Bluetooth docs](https://www.home-assistant.io/integrations/bluetooth/)
  for supported adapters.
- Connectivity enabled on the cooktop (user menu item **Con**).
- Bluetooth scanning mode set to **Active**: *Settings → Devices & services →
  Bluetooth → your adapter → Configure → Scanning mode → Active*. In *Auto* or
  *Passive* mode Home Assistant sees the cooktop but cannot connect to it.

## Installation

1. In HACS search for **BORA One** and download it.
2. Restart Home Assistant.
3. Switch the cooktop on. Home Assistant should discover it; otherwise go to
   *Settings → Devices & services → Add integration → BORA One*.
4. Pairing: turn off Bluetooth on the phone with the BORA One app, press
   **Submit** once, then tap the pulsing **Connect** button on the cooktop and
   wait up to a minute.

### Home Assistant and the BORA One app at the same time

**Not possible.** The cooktop talks to one Bluetooth client at a time. While
Home Assistant is connected, the BORA One app cannot connect, and while the app
is connected (even just open in the background), Home Assistant cannot read
the cooktop: it connects but every request is refused.

To use the app:

1. Turn off the **Allow Bluetooth connection** switch of the BORA device in
   Home Assistant.
2. Use the app, then close it completely (or turn off the phone's Bluetooth).
3. Turn the switch on again. Home Assistant reconnects within about a minute.

There is also a **demo cooktop** (simulated cooking session) to try the
entities, dashboards and automations without an appliance.

## Troubleshooting

| Problem | What to do |
|---|---|
| The Connect button never pulses, log shows `BleakOutOfConnectionSlotsError` | Set the Bluetooth scanning mode to **Active** (see Requirements). |
| `AuthenticationCanceled` or *Pair Home Assistant with the cooktop again* | Use **Reconfigure** on the integration page and pair again; keep the phone's Bluetooth off. |
| Entities stay *Off* while cooking | Check the *Bluetooth connection* sensor and the *Allow Bluetooth connection* switch; check the adapter is in range. |
| Status stays *Off* for a long time after switching on; the log shows `GATT Protocol Error: Unlikely Error` | The BORA One app is probably open on a phone. Close it (or turn off the phone's Bluetooth). |
| One zone is *unavailable* | Some firmware refuses single zone reads now and then; the other zones keep working. |

For a detailed log add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.bora_one: debug
```

## Entities

### Cooktop

| Entity | Type | Notes |
|---|---|---|
| Status | sensor (enum) | off, standby, cooking, paused, after_run, error |
| Active zones | sensor | number of heating zones |
| Extractor mode | sensor (enum) | off, manual, automatic, power_boost, after_run |
| Extractor fan level | sensor | 0–9 |
| After-run end | sensor (timestamp) | automatic extractor after-run |
| After-run duration | sensor (min) | configured after-run time |
| Error code | sensor | BORA error code(s), or `none` |
| Odour filter lifetime (raw) | sensor | disabled by default, unit unknown |
| Bluetooth connection | binary sensor | on while connected (cooktop on) |
| Cooking, Residual heat, Paused | binary sensor | |
| Child lock, Cleaning lock | binary sensor | |
| Extractor running | binary sensor | |
| Odour filter change | binary sensor (problem) | recirculation models |
| Error | binary sensor (problem) | |
| Allow Bluetooth connection | switch | release the cooktop for the phone app |

### For each cooking zone

| Entity | Type | Notes |
|---|---|---|
| State | sensor (enum) | off, on, power_boost, keep_warm, heat_up, assist, residual_heat |
| Power level | sensor | 0–9; P is shown as 9 with state power_boost |
| Timer end | sensor (timestamp) | zone cut-off timer |
| Keep warm | sensor (enum) | melting, keep_warm, simmering |
| Assist programme | sensor (enum) | frying, pasta (boil), … |
| Assist phase | sensor (enum) | preheat, confirmation_required, active, expired |
| Assist target temperature | sensor (°C) | Fry |
| Active, Residual heat | binary sensor | |
| Assist confirmation required | binary sensor | the cooktop waits for you |

### Oven (X BO, experimental)

Contributed by Mario Fritzer (GitHub: mariofritzer), who owns an X BO. The
maintainer has no oven, so oven reports are tested by the community.

The BORA X BO steam oven speaks the same Bluetooth transport but a newer
service family (`generic.*` / `bs_sys.*`). It advertises as `BORA X BO`
without the BORA service UUID and is recognised by name and manufacturer
data. Message layouts come from the BORA One Android app; units are assumed
(°C, %, seconds). Status updates arrive every second while connected.

Tested with X BO firmware 01.08.009 through an ESPHome Bluetooth proxy
(ESP32-C3). An ESPHome proxy needs the extra settings in
[docs/esphome-proxy.md](docs/esphome-proxy.md) to reconnect without the
oven's pairing mode.

| Entity | Type | Notes |
|---|---|---|
| Status | sensor (enum) | off, standby, cooking, paused, error |
| Programme | sensor (enum) | no programme, manual cooking, automatic cooking, special program, cleaning |
| Programme name, Cooking step | sensor | as reported by the oven (e.g. `CombiSteam` for convection), `—` without a programme |
| Cooking chamber temperature / Target temperature | sensor (°C) | |
| Cooking chamber humidity / Target humidity | sensor (%) | -100 to 100 as on the oven, negative when it dries the chamber; unknown without humidity (0 %) |
| Core temperature / Target core temperature | sensor (°C) | core temperature probe |
| Cooking step end, Programme end | sensor (timestamp) | only with a timer |
| Egg timer end | sensor (timestamp) | egg timer set on the oven, if the firmware streams it |
| Cooking step remaining, Programme remaining, Egg timer remaining | sensor | disabled by default (a new state every second): countdown as mm:ss (h:mm:ss from one hour), `--:--` without a timer |
| Programme progress | sensor (%) | read every 30 s while running |
| Operating hours | sensor (h) | diagnostic |
| Door | binary sensor (door) | firmware 01.08.009 never sends it: stays unknown |
| Cooking, Paused, Child lock | binary sensor | |
| Filter change, Odour filter lifetime | binary sensor / sensor | disabled by default: 01.08.009 reports a warning while the oven itself shows "good" |
| Error code | sensor | BORA error code(s), or `none` |
| Error | binary sensor (problem) | |
| Bluetooth connection | binary sensor | on while connected |
| Allow Bluetooth connection | switch | release the oven for the phone app |
| Stop programme | button | stops the running programme, like StopCurrentDeviceFunction in the app |
| Stop before end signal | switch (config, off by default) | stops a programme 2 s before its end: the oven then finishes without the end signal that rings until its screen is touched. Uses the programme time; only manual cooking falls back to the step time, so an automatic programme is never stopped at the end of a step |
| Programme result | sensor (enum) | `running`, then `finished` (ran to its end, also when stopped just before by the switch above) or `stopped` (cancelled) until the next programme starts or the oven switches off, `idle` before; unknown after a cleaning or drying, because the oven sends no time then; use it in automations instead of the oven's end signal |

While the oven is connected, the programme name, cooking step and countdowns
show `—` or `--:--` when they do not apply (no programme, no timer).
Temperatures, humidity, progress and end times stay unknown then, so no zeros
reach the long-term statistics or trigger automations. While the oven is
disconnected all of them are unknown.

After being switched off, the oven runs a shutdown phase (programme name
`Shutdown program`) for up to about 20 minutes before it disconnects. It does
not count as cooking: the status is *standby* and the programme result stays.

The oven only accepts the stop command. Starting programmes, presets,
favourites or `StartDevice` (`bs_sys.generic.control.v1.BsControlService`)
are answered with NOT_FOUND on firmware 01.08.009, and there is no command
for the light, for switching off or for acknowledging the end-of-programme
signal.

## Events

`bora_one_event` with a `type` field:

| type | extra data |
|---|---|
| `switched_on` / `switched_off` | |
| `cooking_started` / `cooking_finished` | |
| `programme_finished` (oven) | `reason`: `finished`, `stopped` or `unknown` (after a cleaning or drying) |
| `zone_timer_finished` | `zone` |
| `assist_target_reached` | `zone`, `temperature` |
| `assist_finished` | `zone`, `program` |
| `after_run_finished` | |
| `filter_service_required` | |

Example: notify when the frying pan is hot.

```yaml
automation:
  - alias: Pan is hot
    triggers:
      - trigger: event
        event_type: bora_one_event
        event_data:
          type: assist_target_reached
    actions:
      - action: notify.mobile_app_phone
        data:
          message: "Pan reached {{ trigger.event.data.temperature }} °C"
```

## Credits

The Bluetooth protocol implementation comes from
[ha-bora](https://github.com/kalsdjf23/ha-bora) by kalsdjf23 (MIT), see
[THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).

## Support

If this integration is useful to you, you can buy me a coffee. Thank you!

[![Buy me a coffee with PayPal](https://img.shields.io/badge/☕_Buy_me_a_coffee-PayPal-0070BA?style=for-the-badge&logo=paypal&logoColor=white)](https://paypal.me/anzezupi)

## Disclaimer

Not affiliated with or endorsed by BORA Vertriebs GmbH & Co KG.
