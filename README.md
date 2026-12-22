# Orbit B-Hyve BLE — Home Assistant integration

<p align="center">
<img src="https://img.shields.io/github/stars/ljmerza/orbit-bhyve-ble?style=for-the-badge&label=Stars&color=orange" alt="Stars">
<a href="https://github.com/ljmerza/orbit-bhyve-ble/releases"><img src="https://img.shields.io/github/downloads/ljmerza/orbit-bhyve-ble/total?style=for-the-badge&label=Downloads&color=blue" alt="Downloads"></a>
<a href="https://github.com/ljmerza/orbit-bhyve-ble/releases/latest"><img src="https://img.shields.io/github/v/release/ljmerza/orbit-bhyve-ble?style=for-the-badge&color=purple" alt="Version"></a>
<a href="https://github.com/ljmerza/orbit-bhyve-ble/actions/workflows/release.yml"><img src="https://img.shields.io/github/actions/workflow/status/ljmerza/orbit-bhyve-ble/release.yml?style=for-the-badge&label=Build" alt="Build"></a>
<a href="https://github.com/ljmerza/orbit-bhyve-ble/blob/main/LICENSE"><img src="https://img.shields.io/github/license/ljmerza/orbit-bhyve-ble?style=for-the-badge&label=License&color=green" alt="License"></a>
</p>

<p align="center">
<a href="https://www.buymeacoffee.com/JMISm06AD"><img src="https://img.shields.io/badge/Buy%20Me%20A%20Coffee-FFDD00?style=for-the-badge&logo=buy-me-a-coffee&logoColor=black" alt="Buy Me A Coffee"></a>
</p>

**Local BLE control for Orbit B-Hyve hose-tap and XD timers.** Cloud is
contacted at setup to discover devices and fetch network keys. It's also
contacted when Home Assistant hears a B-Hyve timer that isn't set up yet, to
see if it's on your account. Those lookups share one call per account for 5
minutes. Every command and state poll is BLE-only — your timers keep working
when the WAN goes down.

## Supported hardware

| Family            | Hardware       | Firmware tested | Status                                  |
|-------------------|----------------|------------------|------------------------------------------|
| Hose-tap timer    | `HT25-0000`    | `0085`           | ✅ Actuated end-to-end                   |
| Hose-tap timer    | `HT25-0000`    | `0041`           | ✅ Actuated end-to-end (per-device mesh-ID addressing) |
| Hose-tap timer (Gen2) | `HT25G2-0001` | `0111`          | ✅ Actuated end-to-end (protobuf protocol) |
| Hose-tap timer (Gen2, 90205Z) | `HT25A-0001` | `0098`  | ✅ Actuated end-to-end on hardware, plus programs (A–D) and rain delay / next run; flow-sensor readings not yet confirmed on this variant. Firmware quirks (HW-verified 2026-09-14): the device ignores the requested run time (every run is its default 30 min) and the Gen2 STOP frame *starts* a run instead of stopping it — this integration stops it via `offMode` and enforces the requested duration with a host-side timer (`duration_enforced_by_host` attribute on the valve) |
| 4-port XD         | `HT34A-0001`   | `0107`           | ✅ Battery/status decode verified on hardware; XD actuation proven via HT32A sibling |
| 4-port XD         | `HT34-0001`    | `0058`           | ⚠️ Shares the XD protobuf protocol; not tested here |
| 2-port XD         | `HT32A-0001`   | `0107`           | ✅ Actuated end-to-end (shares the HT34A XD protobuf protocol) |
| Hose-tap timer    | `HT31-0001`    | `0058`           | ✅ Actuated end-to-end (shares the HT34A XD protobuf protocol) |
| Sprinkler controller (mains, multi-station) | `WT25G2-0001` | `0096` | ✅ Actuated end-to-end on 12 stations. A separate product line from the `HT` hose timers; shares the XD protobuf protocol, station count comes from the cloud record |

> ⚠️ **Do NOT update your B-Hyve device firmware.** This integration was
> reverse-engineered against the firmware versions above. A firmware update
> may change the encryption protocol or trailer algorithm. If the official
> B-Hyve app prompts you to update, decline.

## Prerequisites

Have these ready before you install, both install routes need them.

- A B-Hyve account with your timers already added in the B-Hyve app. Setup
  reads the timers and their Bluetooth keys from that account, so a timer
  that isn't on it can't be set up
- A connectable Bluetooth adapter on the Home Assistant host, or an ESPHome
  Bluetooth proxy, in range of every timer. Every command is sent over a
  Bluetooth connection to the timer, so hearing its adverts isn't enough
- The Bluetooth integration set up in Home Assistant (Settings → Devices &
  Services → Bluetooth). It usually sets itself up once an adapter is found

## Install via HACS (recommended)

1. **HACS → Integrations → ⋮ menu → Custom repositories**
2. URL: `https://github.com/ljmerza/orbit-bhyve-ble` — Category: **Integration**
3. Click **Install** on **Orbit B-Hyve BLE**
4. Restart Home Assistant
5. **Settings → Devices & Services → Add Integration → "Orbit B-Hyve BLE"**
6. Enter your Orbit cloud email + password — the integration discovers all
   devices on the account and fetches each one's BLE network key

## Manual install

1. Copy `custom_components/orbit_bhyve/` into `<config>/custom_components/`
2. Restart HA
3. **Settings → Devices & Services → Add Integration → "Orbit B-Hyve BLE"**

## Setup parameters

Setup asks for two things and then a device picker.

- `Email` and `Password` are your B-Hyve app login. They're sent to the Orbit
  cloud at setup and again only when you reconfigure, call
  `orbit_bhyve.refresh_devices`, recover a timer's firmware, or when Home
  Assistant hears a B-Hyve timer that isn't set up yet. The password is
  stored in the config entry so those can run without asking again
- `Devices to add` lists every timer on the account. Each checked one gets a
  device in Home Assistant. Hubs aren't listed because they don't water
  anything. You can change the selection later with **Reconfigure**

Everything else lives in the options flow below and has a default, so you can
skip it on day one.

## Bluetooth discovery

Home Assistant's Bluetooth integration watches for anything advertising the
B-Hyve service. If you haven't added your account yet, it shows a
**Discovered** card, and confirming it takes you into the normal sign in.

If you have, the timer is looked up on your saved account first. One that's on
it is added straight away, with no card to confirm, no reload and no other
device touched. So a timer you add in the B-Hyve app shows up in Home Assistant
on its own once it's in range. A timer you removed from Home Assistant (from
its device page or by unchecking it in **Reconfigure**) isn't added back this
way. Use **Reconfigure** for that. An account set up with an older version
of this integration never recorded which timers you left out, so it shows the
card instead until you run **Reconfigure** once.

Anything else still gets a **Discovered** card: B-Hyve hubs and your
neighbor's timers advertise the same service, and so does a timer that wasn't
on your account yet when Home Assistant first heard it. Confirming the card
looks it up again, so confirm it after adding the timer in the B-Hyve app. One
that isn't on your account stops with "isn't on any B-Hyve account", and
**Ignore** hides it for good. If the Orbit cloud can't be reached, the card
says so and you can confirm again later. All the lookups Home Assistant makes
when it starts share one cloud call per account.

## Removal

To remove the whole integration go to Settings → Devices & Services → Orbit
B-Hyve BLE → ⋮ → **Delete**. That removes every device and entity it created
and any repair issues it raised. Nothing on the timers changes, so their stored
programs keep running on their own. Then uninstall it from HACS (or delete
`custom_components/orbit_bhyve/` for a manual install) and restart Home
Assistant.

To drop one timer and keep the rest, open the device page → ⋮ → **Delete**, or
uncheck it in **Reconfigure**. It stays unchecked the next time you reconfigure.
The last timer on an account can't be deleted this way because an account with
no devices can't set up, so delete the integration entry instead.

## What you get

Per discovered sprinkler device:

- **Valve** per physical station (HT25 = 1, HT34A/HT34 = up to 4) — uses
  `valve.open_valve` / `valve.close_valve`. Gen2 and XD valves read their
  real open/closed state on every poll. HT25 mesh valves follow command acks
  and a wall clock timer unless **Mesh live status poll** is on.
- **Battery (%)** sensor — live, BLE-sourced. Decoded from the device's
  info-ack frame each time Home Assistant connects to the timer (every poll on
  Gen2 and XD), no cloud round-trip after setup. The percent
  is a linear voltage gauge whose discharge curve is chosen by the **Battery
  chemistry** selector below.
- **Battery voltage (mV)** sensor — same source as the percent sensor;
  disabled by default, enable it from the entity's settings if you want
  the raw reading.
- **Battery chemistry** (`select`, config category) — the AA cell chemistry
  you installed (**Alkaline** / **Ni-MH rechargeable** / **Lithium primary**
  / **Lithium regulated 1.5 V**), which selects the voltage→percent curve.
  Chemistry can't be auto-detected from a single voltage reading (2550 mV
  could be alkaline at 25% or Ni-MH at 80%), so it defaults to Alkaline
  (Orbit's stock assumption) and you set it per device; changing it re-gauges
  the percent immediately, no device round-trip. **Note:** regulated 1.5 V
  Li-Ion cells output a constant voltage until they abruptly cut off, so no
  percentage gauge can track them — the percent reads full right up until the
  valve dies. Watch the voltage sensor instead.
- **Signal strength (RSSI)** sensor — the BLE advertisement RSSI from
  Home Assistant's bluetooth manager (works even while disconnected);
  disabled by default.
- **Connected** and **Watering** binary sensors — device connectivity
  (diagnostic) and whether a station is currently running, for automations
  and dashboards.
- **Problem** binary sensor (protobuf family) — the device's own fault
  report: pump, battery, voltage-boost, flow anomalies and per-station
  faults, with each flag as an attribute. On flow-capable Gen2 valves two
  dedicated sensors ride along: **Leak detected** (water moving while the
  valve is commanded closed) and **No flow** (valve open but nothing
  flowing; disabled by default until field-confirmed — you can test it by
  starting a run with the faucet closed).
- **Watering duration** (`number` entity, minutes) — per device.
  The valve uses this when it's opened without a duration, including
  `start_watering` without a `duration`. A new timer starts at the
  **Default watering duration** option. Restored across HA restarts.
- **Sync** button per device — forces a fresh BLE connect + init
  handshake. Useful after a long idle, or to refresh the battery
  reading on demand without waiting for the next poll.
- **Mesh live status** (HT25, opt-in option) — by default mesh timers are
  polled passively (state comes from command acks + a wall-clock timer, to
  spare the AA batteries), apart from one connect after Home Assistant starts
  and retries after a failed connect. Turning on **Mesh live status poll** makes each
  idle poll connect and read the device's real watering state, countdown
  and battery — so runs started from the B-Hyve app or a hub schedule show
  up in HA within one poll. Costs roughly 96 BLE connects/day at the
  default 15-minute cadence.
- **Identify** button (protobuf family) — flashes the device LED (#47)
  so you can physically locate it. No-op on the XD, which ignores it.
- **Automatic watering** switch — the device-global controller mode
  (auto vs. off). When off, stored programs don't run.
- **Program A–D** enable switches + summary sensors — each stored
  program slot's on/off enable bit, plus a sensor showing its schedule
  (days, start times, per-zone durations). A slot with no stored program
  reads `unavailable`.
- **Next run** sensor — the device-computed next scheduled program start
  (timestamp), with the program letter(s) as an attribute.
- **Status** sensor (protobuf family, diagnostic) — the device's own status:
  Idle / Low battery / Rain delay / Watering / Mesh offline, with the raw
  value as an attribute. A **Low battery** timer keeps answering polls but
  refuses to start watering, so check this first when a start "isn't
  confirmed".
- **Flow rate** and **Water used** sensors (flow-capable Gen2 valves) —
  instantaneous GPM sampled from the inline flow sensor on each watering
  poll, plus a cumulative gallons total integrated from it that plugs
  straight into HA's Water dashboard (no Integration helper needed; the
  total is restored across restarts). Calibrate with the **Flow
  calibration** option below. A diagnostic **Flow rate (device)** sensor
  (disabled by default) records the device's own reported GPM field to
  confirm whether it ever populates.
- **Flow rate** and **Water used** sensors (HT25 fw0085, opt-in) — litres per
  minute and a per-run litre total, decoded from the timer's own inline flow
  meter over an undocumented BLE subscription. The total is a per-run counter,
  so `TOTAL_INCREASING` treats each run as a meter reset and HA's long-term
  statistics book clean deltas; it plugs into the Water dashboard without an
  Integration helper. Both sensors read `unavailable` until **Flow
  measurement** is switched on for that device.
- **Flow measurement** (`switch`, config category, HT25) — per-device opt-in,
  **off by default**, and worth understanding before you turn it on.
  Measuring holds the timer's single BLE session open for the whole program
  and re-subscribes every 240 s, because the device stops sampling about 300
  seconds after each subscription no matter how many samples were requested.
  That is more radio-on time than the **Mesh live status poll** below, and
  while the session is held the B-hyve app and any status poll are locked out
  of that timer. Flipping the switch sends nothing over BLE — it only decides
  whether the *next* run subscribes; turning it off mid-run stops measuring
  immediately and hands the connection back.
- **Flow calibration** (`number`, counts per litre, config category, HT25) —
  per-device, restored across restarts. The meter reports raw tick counts and
  this converts them to litres, so it is specific to your plumbing. Four HT25
  fw0085 units calibrated against the vendor app measured **113–118**; the
  default of 112 therefore over-reports slightly until you set yours. To
  calibrate, run the same duration twice on one tap — once from the B-hyve app
  and once from Home Assistant — then
  `new = current × (HA litres ÷ app litres)`. Run them back to back so mains
  pressure doesn't drift, and use a long enough run (10 minutes is ample) that
  single-tick resolution is negligible. The number stays settable while Flow
  measurement is off, so a known value can be entered before the first
  measured run.

  > **Only runs started through Home Assistant are measured**, including the
  > `orbit_bhyve.start_watering` service. The subscription is issued as part
  > of the start sequence, so a run triggered from the timer's physical button
  > or from the B-hyve app produces no flow data.
- Manufacturer / model / firmware / MAC are exposed via the device's
  "Device info" panel.
- **Download diagnostics** — the integration and each device support HA's
  standard diagnostics download (Settings → Devices & Services → ⋮ →
  Download diagnostics): device records, live state and poll health, with
  credentials and BLE network keys redacted. Attach it to bug reports.

Hubs (`BH1-0001`) are filtered out at discovery — they don't actuate
anything, so they don't appear in the device picker or the device
registry.

## Services

### `orbit_bhyve.start_watering`

Opens one or more zone valves for a set time. The timer closes the valve itself
when the time is up.

- `entity_id` (required): the B-Hyve valve entities to open, as a target. A
  target that isn't a B-Hyve valve is an error
- `duration` (optional): how long to water, in seconds, 1 to 65535. Leave it
  out and each valve uses its timer's **Watering duration** number

### `orbit_bhyve.stop_all`

Stops watering on every timer of every B-Hyve account set up in Home
Assistant. It takes no fields and no target.

### `orbit_bhyve.refresh_devices`

Re-queries the cloud (for new devices, key rotation, or fw changes) and
**merges** the result: adds new devices, keeps devices you excluded excluded,
and never overwrites a working network key or mesh ID with a blank one.
Manual, no background polling. For a UI equivalent with a device picker, use
**Reconfigure** (below).

- `config_entry_id` (optional): the B-Hyve account entry, or a list of them,
  to refresh. Omit it to refresh every account

The action fails with an error, and changes nothing, if Orbit rejects the saved
password (it also opens a re-authenticate card), the cloud can't be reached or
times out, or the cloud doesn't hand back the network keys for the account.

### `orbit_bhyve.get_program`

Reads back the stored programs of a protobuf-family valve (HT34A / HT34 /
HT32A / HT31 / HT25G2 / HT25A) as structured data. It only returns a response
(`SupportsResponse.ONLY`), so call it with `response_variable`.

- `device_id` (required): the B-Hyve valve device, or a list of them
- `slot` (optional): `A` to `D`, the four slots the B-Hyve app shows. Omit it
  to get every slot. `E` and `F` work too for the device's two hidden slots

The response is `devices`, keyed by MAC, each with a `name` and a `programs`
list. A program has `slot`, `empty`, and when it isn't empty `enabled`,
`name`, `day_mode`, `weekday_mask` (bit 0 is Sunday), `interval_days`,
`interval_anchor`, `start_times` (`HH:MM`), `zones` (`zone` and `minutes`) and
`budget`.

### `orbit_bhyve.set_program`

Stores or replaces a program in a slot, and can enable it in the same call.
Same valves as `get_program`.

- `device_id` (required): the B-Hyve valve device, or a list of them
- `slot` (required): `A` to `D` (`E` and `F` are accepted too)
- `day_mode` (required): one of `weekdays`, `interval`, `odd`, `even` or `once`
- `weekdays` (for `weekdays`): a list of `sun`, `mon`, `tue`, `wed`, `thu`,
  `fri`, `sat`
- `interval_days` (for `interval`): run every N days, 1 to 31
- `interval_anchor` (optional, for `interval`): the ISO date the interval
  counts from. Defaults to today
- `start_times` (required): one or more device-local start times as `HH:MM`
- `zones` (required): a list of `{zone, minutes}`. `zone` is 1 to 16 and
  `minutes` is 1 to 1440
- `name` (optional): a label stored on the device, up to 32 bytes
- `budget` (optional): the seasonal adjust percentage, 0 to 300. Defaults
  to 100
- `enabled` (optional): `true` also enables and arms the program so it runs
  on schedule. Defaults to `false`, which only stores it

### `orbit_bhyve.delete_program`

Clears a program slot. Same valves as `get_program`.

- `device_id` (required): the B-Hyve valve device, or a list of them
- `slot` (required): `A` to `D` (`E` and `F` are accepted too)

### `orbit_bhyve.recover_firmware`

Re-sends the official firmware to an `HT25-0000` stuck in its bootloader. See
"Recovering a timer stuck after a firmware update" below.

- `address` (required): the stuck timer's MAC address
- `config_entry_id` (optional): which saved B-Hyve login downloads the
  firmware. Omit it to use the first one

### Debug actions

`orbit_bhyve.probe_status`, `orbit_bhyve.probe_send` and
`orbit_bhyve.probe_magic` are debug actions for reverse engineering a new
model or firmware. The decoded replies go to the Home Assistant log. You don't
need them for normal use.

- `probe_status` forces a fresh connect and init. Field: `mac` (required), the
  timer's MAC address
- `probe_send` sends a raw inner frame. Fields: `mac` (required), `plaintext`
  (required, the inner frame as hex), `magic` (optional, 0 to 255, overrides
  the frame magic byte and reconnects) and `drain_ms` (optional, 100 to
  10000, how long to collect replies, default 2000)
- `probe_magic` changes a device's frame magic byte until the next restart.
  Fields: `mac` (required) and `magic` (required, 0 to 255)

Every action raises an error you can see in the UI or an automation trace when
it fails, for example when a timer doesn't confirm a write or a target isn't a
B-Hyve device. `stop_all` still tries every timer before it reports the ones
that didn't confirm.

This changed after 2.9.2. Older versions logged these failures and carried on,
so an automation step that relied on that now stops the automation. Add
`continue_on_error: true` to the step if you want the old behavior.

> **Watering programs are for non-Smart slots.** The device stores up to six
> program slots; this integration reads and writes their schedules over BLE.
> Slots are read back from the device's `#10` sync dump (a multi-frame reply
> reassembled over the connection), so `get_program` and the Program sensors
> reflect what's actually stored — including programs created in the B-Hyve
> app. For richer scheduling logic, drive `start_watering` from
> `irrigation_unlimited` or HA's Smart Irrigation instead.

## Options flow

- **Default watering duration** (sec, default 600) — where each new timer's
  **Watering duration** number starts. That number is what a valve uses when
  it's opened without a duration, `start_watering` included. Timers already
  set up keep their own number, so changing this option doesn't change them.
  Set those on each timer's device page instead
- **Disconnect after idle** (sec) — pooled BLE connection closes after this
  many seconds idle to free the proxy slot
- **Polling interval — idle** (sec) — how often to refresh state when no
  station is watering
- **Polling interval — watering** (sec) — faster polling while a station is
  active
- **Flow calibration** (counts per gallon) — converts the **Gen2** flow
  counter to gallons; default 433 was bucket-measured. Re-calibrate by
  comparing `Water used` against a bucket/meter over one run. This option
  does nothing on Gen1 HT25 timers: those calibrate per device via the **Flow
  calibration** *number entity*, in counts per **litre** — see "What you get"
  above
- **Mesh live status poll** (bool, default off) — HT25 mesh timers connect
  over BLE on each idle poll to read live watering state and battery.
  Battery trade-off: ~96 connects/day at the default idle cadence
- **Hub mesh ID overrides** (text, default blank) — only for an HT25 whose
  watering commands get dropped because the cloud didn't report its hub's mesh
  ID. Comma separated `MAC=id` pairs, decimal or `0x` hex, e.g.
  `AA:BB:CC:DD:EE:FF=0xEB42`. Leave it blank otherwise. A pair that isn't a
  MAC address and an id from 0 to 65535 is rejected when you save

Options apply in place, so saving them doesn't reconnect any timer.
**Default watering duration** only applies to timers added after you change
it.

## Reconfigure (adding a device you bought later)

The device list is captured in the config entry at setup and is **not**
refreshed by a reload or an HA restart. A newly-purchased timer is added on its
own once Home Assistant hears it advertise (see "Bluetooth discovery" above),
but not one that's out of range of every adapter and proxy, or one you removed
before. Adding the account a second time doesn't work either — the entry is
keyed on your email, so the flow aborts with "already configured".

Settings → Devices & Services → Orbit B-Hyve BLE → ⋮ → **Reconfigure**:

1. Re-runs cloud discovery with the saved credentials. You're only prompted for
   a password if Orbit rejects them. If the cloud can't be reached, fails in
   some other way or lists no devices, the form says so and **Submit** tries
   again. Nothing changes until it works
2. Re-shows the device picker. **New devices are pre-checked**; devices you
   excluded before stay unchecked
3. Devices the cloud no longer returns are labelled *"no longer on the Orbit
   account"* and stay pre-checked — they keep working over BLE. Uncheck one to
   remove it and its entities. This is deliberate: cloud discovery skips
   anything missing a `mesh_id`, so a partial response must not silently delete
   a working device
4. Submitting applies the change to the running entry. Only a changed record
   (a new network key or mesh ID) reloads it

Two things worth knowing:

- The **first** reconfigure of an entry created before this feature existed may
  show previously-excluded devices as checked, because the old entry never
  recorded which ones you excluded. Uncheck them once and the choice sticks.
- Re-discovery never overwrites a working `network_key` or `hub_mesh_device_id`
  with a blank cloud value. This matters if you rely on **Hub mesh ID
  overrides** — a partial `/networks` response would otherwise drop the device
  back to the `0x0000` placeholder and your watering commands would start
  getting dropped with only a log warning to show for it.

## Recovering a timer stuck after a firmware update

If an `HT25-0000` blinks **white every ~2 seconds** after a firmware update and
stops responding, it is stuck in its bootloader. It is usually not bricked:
re-sending the official firmware over BLE brings it back. There are three ways
to do that:

- **Recover firmware button** on a configured HT25-0000. When a connect finds
  the timer in its bootloader, its **Problem** sensor turns on and says so.
- **`orbit_bhyve.recover_firmware` action** with the timer's MAC address. This
  also works for a timer that is no longer on your B-hyve account.
- **[`scripts/recover_firmware.py`](scripts/recover_firmware.py)** from any
  machine with Bluetooth near the timer. No Home Assistant needed.

In Home Assistant, the firmware downloads from the Orbit cloud using your saved
login, and progress appears as a notification. Over an ESPHome Bluetooth proxy
the transfer runs in an experimental mode that hasn't been tested on hardware
yet. The CLI is the tested path:

```bash
python3 scripts/recover_firmware.py scan
python3 scripts/recover_firmware.py probe AA:BB:CC:DD:EE:FF
python3 scripts/recover_firmware.py fetch --email you@example.com --out ht25-fw0085.bin
python3 scripts/recover_firmware.py flash AA:BB:CC:DD:EE:FF --image ht25-fw0085.bin --version 85
```

So far this has only been verified on `HT25-0000` with `fw0085`. Read
[`docs/firmware-recovery.md`](docs/firmware-recovery.md) before you use it.
Thanks to @CoderBananna for working this out in
[#61](https://github.com/ljmerza/orbit-bhyve-ble/issues/61).

## How it works

1. **Setup**: log into Orbit cloud at setup — and again only when you
   reconfigure, call `refresh_devices` or Home Assistant hears a timer that
   isn't set up yet → fetch device list → fetch one AES
   network key per mesh → cache everything in the config entry
2. **Per command**: the integration's pooled BLE connection (one per device)
   does an AES handshake, runs the model-specific init sequence on first
   connect, then sends one encrypted frame per command and reads back
   notifications
3. **Reuse**: the connection stays open across commands until idle timeout.
   Watering commands re-run the model init/bind first — the device silently
   ignores a watering frame sent on a stale bind — while reads reuse the
   pooled session directly. Marginal proxy links get a bounded handshake with
   a few clean retries instead of a wedged connection.

The cipher (AES-128-ECB used as a CTR-style keystream, frame trailer =
`sum(plaintext) + magic + len`) was reverse-engineered against captured
phone-app traffic. Different hardware families (HT25 vs HT34A) use different
inner plaintext formats and different magic bytes; the per-model device
classes encode that. Adding a new model = drop a `devices/htXX.py` and
register it.

## How data is updated

This is a local polling integration. Each timer has its own poll, every 15
minutes while idle and every 30 seconds while a zone is running (both are in
the options flow). Gen2 and XD timers connect over BLE and read their status on
every poll. HT25 mesh timers are passive by default and take their state from
command acks and a wall clock timer, unless you turn on **Mesh live status
poll**. They still connect once after Home Assistant starts to read their
current state and battery, and on each idle poll after a connect to them
failed, until one gets through. While a connection is open the timer also
pushes acks and status frames, which update the entities right away instead of
waiting for the next poll.

Setup doesn't wait for the timers, because they deep-sleep. Until a timer has
answered once since Home Assistant started, its entities that show the timer's
state are unavailable rather than showing an old or made-up value. If that
first try fails, the next advertisement Home Assistant hears from the timer
tries again, waiting a minute at first and longer after each failure.

After that they go unavailable again when 3 tries in a row to reach the timer
fail, or when Home Assistant's Bluetooth stops hearing it advertise (it gives up
after a few minutes of silence, the same as for any other Bluetooth device). A
timer that's asleep still advertises, so a quiet hour doesn't make it flap. The
log says so once, with the reason, and once more when the timer is back. That's
the valve, watering, flow, status, programs, **Battery**, **Battery voltage**,
**Firmware version**, **Last run water used** and so on. The settings entities,
**Connected**, **Sync** and the signal and timeout diagnostics stay available,
because they're how you find out what's wrong. The HT25 **Problem** sensor
stays available too once something has been heard from the timer, because a
timer stuck in its bootloader fails every connect and that's when it has to
say so.

The cloud isn't polled. A timer you add to your B-Hyve account is picked up
when Home Assistant hears it advertise, and added to the running entry without
asking (see "Bluetooth discovery" above). You can also reconfigure or call
`refresh_devices`. A reconfigure that adds or removes timers applies to the
running entry without a reload. Only a change to a timer that's already set
up, like a new network key, reloads the entry.

## Use cases

- Water the garden from a Home Assistant schedule that knows about the
  weather, and keep the B-Hyve app's own programs as a fallback
- Stop every timer when a rain sensor or forecast says it's raining
- Get a phone notification when a Gen2 valve reports **Leak detected**, or when
  a timer's battery gets low
- Track water use per tap on the Energy dashboard's water section using the
  **Water used** sensors

## Examples

Water the front beds for 20 minutes at sunrise unless it rained.

```yaml
automation:
  - alias: Front beds at sunrise
    triggers:
      - trigger: sun
        event: sunrise
    conditions:
      - condition: state
        entity_id: binary_sensor.rain_today
        state: "off"
    actions:
      - action: orbit_bhyve.start_watering
        data:
          entity_id: valve.front_beds_zone
          duration: 1200
```

Stop everything as soon as it starts raining.

```yaml
automation:
  - alias: Stop watering when it rains
    triggers:
      - trigger: state
        entity_id: binary_sensor.rain_sensor
        to: "on"
    actions:
      # One timer out of range fails the step after the others have stopped.
      # Keep going so the rest of the automation still runs.
      - action: orbit_bhyve.stop_all
        continue_on_error: true
```

Tell me when a timer's battery drops below 20%.

```yaml
automation:
  - alias: B-Hyve battery low
    triggers:
      - trigger: numeric_state
        entity_id: sensor.front_beds_battery
        below: 20
    actions:
      - action: notify.notify
        data:
          message: Front beds timer battery is low
```

## Known limitations

- Each timer allows one BLE session at a time. While Home Assistant is
  connected the B-Hyve app can't reach that timer, and the other way around.
  Turning on **Flow measurement** holds the session for the whole run
- You need a connectable Bluetooth adapter or ESPHome Bluetooth proxy in range
  of every timer. Until Home Assistant has one, setup waits and retries
- HT25 mesh timers don't see runs started from the app or a hub schedule
  unless **Mesh live status poll** is on, which costs battery
- HT25 flow data only covers runs started from Home Assistant
- Programs are read and written on the Gen2 and XD family only. B-Hyve Smart
  watering and weather adjustments live in the cloud and aren't available
- Hubs (`BH1-0001`) aren't supported
- The rain delay preset and battery chemistry options show the same English
  labels in every language. They're stored as those labels, so translating
  them would break existing automations
- New firmware can change the protocol. See the warning under "Supported
  hardware"

## Troubleshooting

- **Setup keeps retrying.** Home Assistant has no connectable Bluetooth
  adapter or proxy yet. Check Settings → Devices & Services → Bluetooth
- **A start or stop "isn't confirmed".** Check the timer's **Status** sensor
  first, because a **Low battery** timer keeps answering polls but won't
  water. Then look at **Signal strength** and **Consecutive timeouts**, and
  move a proxy closer if the link is weak
- **A timer is unavailable.** The log line says why. Either it hasn't
  answered since Home Assistant started, 3 tries in a row to reach it failed,
  or Home Assistant's Bluetooth no longer hears it. Usually that's range or a
  flat battery. Press **Sync** to try a connect now
- **A repair says a timer has no network key.** The cloud didn't return one at
  setup. Run **Reconfigure** or `orbit_bhyve.refresh_devices` to fetch it again
- **A repair says a timer is stuck in its bootloader.** See "Recovering a
  timer stuck after a firmware update" above
- **A repair says a model is unsupported.** Open an issue with the
  integration's diagnostics attached, or uncheck the timer in Reconfigure to
  clear it

For anything else turn on debug logging, reproduce the problem, then attach
the log and the diagnostics download to an issue.

```yaml
logger:
  logs:
    custom_components.orbit_bhyve: debug
```

## Credits

The marginal-link connection hardening (bounded handshake + retry, capped
write-ack), the per-command re-bind for HT25 actuation, the RSSI and
connectivity/watering sensors, and the HT34/HT34A battery + watering-status
decode were ported from
[@stuartdenne](https://github.com/stuartdenne/ha-orbit-bhyve-ble-old)'s fork.

## Legal & ethical notice

This project documents the protocol of a device the project authors
lawfully purchased and own. Reverse engineering for the purpose of
interoperability with hardware you own is protected in the United States
under 17 U.S.C. §1201(f). The protocol descriptions in this repository
were reconstructed from observation of the device's wire-level BLE traffic
and from analysis techniques applied to the publicly distributed companion
mobile application. The authors are not affiliated with Orbit Irrigation
Products Inc.

[MIT](LICENSE).
