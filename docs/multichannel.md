# Multi-channel AC meter (rbAmp)

A separate firmware (`firmware/PowerMeterRBAmp/`) for an ESP32-S3 N16R8 with one or more **rbAmp BASIC**
modules (SCT-013 clamps), a DS3231, a tamper limit switch and **I²C relay board(s)** (PCF8574 + SSRs, or
XL9535 relay boards), optionally DS18B20 temperature sensors. One voltage input per rbAmp module (boards on one supply, 1–16 current channels in total; since 1.2.5 each channel reports the voltage and frequency of its own board, and Historical data shows one voltage / frequency line per board); the
`CHANNELS` table in `config.h` maps each channel to a module input, a clamp model and a relay: a relay board
(A, B … = the entries of `RELAY_BOARDS`, in order) and an output on it. A profile sent from the server keeps the
letter of each board (Board A removed: Board B stays B); `config.h` counts by position. The same table can be changed from the server
(Firmware → Update Device I/O, [protocol.md §12](protocol.md)).

The server treats it as an AC meter with `caps.mc = true` and `caps.channels = N`.

## Hardware summary

| Part | Bus / pin | Notes |
|---|---|---|
| rbAmp BASIC (SCT-UI1/2/3/5/7, SCT-I1/2/3), 1–8 modules | I²C `0x50` (+ own address per extra module) | variant read from `HW_VARIANT` (`0x55`); 5 V supply, isolated from mains; answers during a power cut (U ≈ 0). Address change: serial `rbamp addr 0x50 0x51` (two-phase commit `0x30`/`0x31` + `CMD_COMMIT_ADDR` + reset) |
| rbAmp DRDY | GPIO (`PIN_DRDY`) | open-drain, ~10 µs low pulse every 100 ms window; pull-up 10 k (or the internal one) |
| DS3231 | I²C `0x68` | (its EEPROM at `0x57`) |
| PCF8574 / PCF8574A | I²C `0x20–0x27` / `0x38–0x3F` | one bit per relay |
| XL9535 relay board | I²C `0x20–0x27` | TCA9535-compatible: port 0 = relays 1–8, port 1 = 9–16 |
| DS18B20 (optional) | GPIO (`PIN_TEMP`, default 6) | 1-Wire, 4.7 k pull-up; up to 4 sensors (T1 … sorted by serial number) |
| Tamper switch | GPIO 4 | one for the enclosure |
| Battery sense | GPIO 1 | as in the PZEM firmware |

All I²C devices share one bus at **50 kHz** (rbAmp recommendation for ESP32 hosts), guarded by one mutex.

**Power, voltage and energy: what is measured where (rbAmp meters)**

| Value | Where it comes from |
|---|---|
| Current `a`, power `w`, power factor `pf` of a channel | The rbAmp module (board) that the channel's clamp is wired to measures them itself: RMS current of that input, **real power** from the voltage of **that board** and that current, PF. The meter only reads them (one sample per `read_s`; inputs 1-3 from one burst read, inputs 4-6 through the channel window). So **power is per board and per channel**, never a calculation across boards. |
| Voltage `v`, frequency `hz` of a channel (telemetry, 1.2.5) | The **own board's** voltage and frequency. A board without a valid result (no voltage on its wire, or module error) gives `a`, `w`, `pf` = 0 for its channels, and a `board_fault` event when it has no voltage, or measures below 80 % (`BOARD_VOLT_MIN_RATIO`) of the first valid board's voltage, for 5 s (`BOARD_FAULT_MS`). |
| Voltage / frequency of the **meter** (`state`, "No AC", `volt` limits, session min / max / avg V, `ac_lost`) | The **voltage board** (the first module that reports a voltage input in its capability register); if it has no result, the first board that has one. The boards are on one supply, so this is the supply voltage. |
| Total power of the meter / of a shared session | The **sum of the channels' `w`** (server: *Total*, dashboard, session summary `sum.w`; negative channels reduce the sum unless *Positive watt only* is on). |
| Zero / tare | Subtracted per channel after the read (`ChConfig.zeroA` / `zeroW`); with a zero, raw values are also sent (`ra`, `rw`, admin only on the server). |

**Energy:** the rbAmp BASIC does not keep energy. The meter closes a measurement period every `ENERGY_PERIOD_MS` (1 s,
`CMD_LATCH_PERIOD` to every board), reads 60 ms later each channel's **average real power over that period** (the module's own
period-average register, not the sampled `w`) and adds `max(avg_W − zeroW, 0) × dt` (master clock, ms) to the channel's kWh counter
(`e`), which is saved in NVS (every 5 min and on every session change). Consequences:
- **Negative power never counts:** a clamp on the wrong way round (W < 0, PF −1.00) shows a negative `w` in the readings but adds **0 kWh**; the server warns after 60 s at ≤ −30 W (`reversed clamp`). *Positive watt only* (server setting) also records the displayed `w` as 0.
- Energy follows the 1-second averages, the shown `w` is one sample, so a fluctuating load shows small differences between the two; the kWh is the accurate one.
- The first period after start-up or after a module restart is discarded (rbAmp primer rule), as is a period of a board whose period is not valid (`periodFinish` per board: one board does not stop the others), and a period longer than 10 s (the meter was stalled: that energy is not counted, never made up).
- A glitching read (non-finite or ≥ 10 million) is treated as 0 and never reaches the counter; a counter that jumps to garbage is restored from the last good value; the server's *energy guard* restores a counter that was reset.
- **Shared mode:** the session kWh is the total of all channel counters since the session start; limits act on the total. **Independent mode:** per channel.

**PZEM meters (single channel):** the PZEM module measures V, A, W, PF, Hz itself; the energy is the PZEM's own energy register (`e`, total kWh); the session kWh = register now − register at the session start.

## Modes (server configuration)

| | **Shared** (default) | **Independent** |
|---|---|---|
| Session | one for the whole meter (`sess`) | one per channel (`sessions[]`) |
| kWh limit | total of all channels (`kwh_max`) | per channel (`ch[i].kwh_max`) |
| Time limit / auto renew | one (`sess`) | per channel (`ch[i].sess`) |
| Limit reached | every channel's relay follows `kwh_action` | that channel's relay only |
| Renew / End | whole meter | per channel, plus **Renew all** / **End all** |
| Relay ON/OFF | per channel | per channel |
| Max current (trip) | per channel | per channel |
| Voltage range, tamper, sensor timeout | meter-wide: the action applies to all channels / sessions | same |

Changing the mode ends the running session(s); press Renew to start.

Session numbers (`sid`) come from one counter on the meter, so they are unique across channels.

## Protocol additions (proto 1)

### caps (pair + hello)

```json
{"kind":"ac","mc":true,"sensor":"rbamp","variant":"UI2","channels":2,"relays":2,
 "voltage":true,"drdy":true,"amp_rating":30,"ratings":[30,30],"tamper":true,"temp":2}
```

With several modules `variant` is joined (`"UI5+I7"`) and `boards` gives their number. `channels` is the number of
lines in `CHANNELS` (known before the modules answer), `relays` the channels that have a relay, `tamper` false
when the firmware has no tamper switch (`TAMPER_ENABLE 0`), `temp` the number of DS18B20 sensors found (only with
`TEMP_ENABLE`).

`voltage: false` (SCT-I* variants): no voltage → no power / energy (only current); no "No AC" detection.

### cfg (server → meter)

```json
{"ver":7,"cfg":{
  "report_s":60,"read_s":10,"drdy":false,"offline_off_min":0,
  "mode":"shared",
  "sess":{"mode":"none","auto":false},           // shared mode session
  "kwh_max":10.0,"kwh_action":"hold",             // shared mode: total of all channels
  "volt":{"min":0,"max":0,"action":"hold"},
  "tamper":{"protect":false,"action":"hold"},
  "sensor":{"timeout_s":10,"action":"hold"},
  "ch":[{"i":0,"name":"Kitchen","amp_max":16,
         "kwh_max":8.0,"kwh_action":"hold",       // independent mode
         "sess":{"mode":"daily","daily_utc_min":0,"auto":true}}, …]}}
```

`drdy: true` = read the module on every DRDY pulse (100 ms): limits are checked on every window. Without it
the module is read once a second. Readings are recorded raw (no averaging) every `read_s`
(1–3600 s with `drdy`, 5–3600 s without) and sent every `report_s`.

Why not record every 100 ms window: that is ~2 KB/s into the meter's flash buffer (it would wear out the
flash within months) and ~1.7 million database rows per meter per day. A short live-capture mode streaming
from RAM could be added later if 100 ms data is needed.

### state

```json
{"mode":"shared",
 "relay":[{"i":0,"on":true,"want":true,"block":null,"tripped":false}, …],
 "tripped":false,"tamper":false,"ac":true,
 "sess":{"sid":12,"start":…,"kwh":1.234,"max":10,"status":"active","ended":false,"next_reset":…},
 "sessions":[{"ch":0,"sid":13,…},{"ch":1,"sid":14,…}]}      // independent mode only
```

In shared mode `sess` is the meter's session; in independent mode `sess` is omitted and `sessions` has one
entry per channel (same fields as `sess`, plus `ch`).

### Telemetry item

`ch[i].e` is the meter's own kWh counter of channel i. Session progress: `s` (shared) or
`ss:[{"ch":0,"sid":13,"kwh":0.5}, …]` (independent).

### Events (`ch` added where it applies)

`overcurrent {ch,val,limit}`, `trip_reset {ch}`, `relay {ch,on,src}`, `quota {ch?,kwh,action}`,
`session_start {sid,ch?,auto,max}`, `session_end {sid,ch?,reason,kwh}`. `ch` absent = shared session / whole meter.
New session end reason `stopped` (End / End all).

### Commands

| `c` | params | |
|---|---|---|
| `relay` | `{ch, on}` | one channel |
| `renew` | `{ch?}` | shared: the session; independent: that channel, or all channels without `ch` |
| `end` | `{ch?}` | end the session(s) now (relay off until renewed) |
| `reset_trip` | `{ch?}` | one channel, or all |

## Changing the hardware on a meter

The Device ID comes from the ESP32, so flashing another firmware type on the same board (PZEM AC, PZEM DC,
rbAmp with N channels) keeps the same meter on the server. Both sides handle this automatically:

- **Meter:** each firmware stores its type (`FW_TYPE`). A different type on first boot clears the old
  sessions, kWh counters, relay / trip state and config. Wi-Fi, the admin login, the pairing, "disabled"
  and the sequence numbers stay, so no re-setup or re-pairing is needed.
- **Server:** every `hello` carries the type (`caps.kind`, `caps.mc`, `caps.channels`). If it differs from
  the last one, the meter's history (readings, sessions, events, notifications) moves to an archived meter
  **`<ID>~n`** named "<name> [old type]" under *Unsynced / archived meters*, kept for reference (viewers of
  the meter can still open it). The live meter keeps its name, info, linked users and notification options,
  gets the default config of the new type and a new pairing generation, and a **Meter status** notification
  says what changed. A multi-channel meter whose module did not answer yet (channel count unknown) never
  counts as a change.

Example: PZEM AC → rbAmp 5 ch → PZEM DC → rbAmp 2 ch → PZEM AC leaves one live meter and four archives.

## Changing the wiring from the server

The rbAmp addresses, the relay boards and the channel table (input, clamp model, relay) can be edited on the
server (Firmware → Update Device I/O) and sent to the meter; a clamp model change applies at once, everything
else after a reboot with automatic rollback. Specification: [protocol.md §12](protocol.md). Pins and enable flags
stay in `config.h`. Hardwired expander addresses (MCP23017, XL9535, PCF8574) are only chosen on the page and
checked with **Scan Address**; an rbAmp module's own address is written to the module by the wizard, with only
that module connected.

## Relay schedule of a channel

Configuration → Channels (and the single-channel limits of a PZEM meter): per channel **Relay: Manual / Schedule**. A schedule has up to 14 windows
(by week day or by date, ON or OFF, local time) and an "otherwise" state, like an AUX relay. The difference: a channel stays tied to its
session and limits. When the schedule wants ON, the relay is ON only if the session is running and no limit stops it; ON in a window while
the session has ended leaves the channel OFF (and it comes ON when a session starts inside the window). A manual ON / OFF wins until
the scheduled state changes. An **AUX relay** is the opposite: independent of sessions and limits. The meter does both itself, also offline.

## AUX relays

Relay outputs that no channel uses (both firmwares; PZEM: every relay except `CHANNEL_RELAY`) are **AUX
relays**. They are not measured and not tied to limits, sessions or protections; a disabled meter switches
them off. Each one is set on the server (Configuration → AUX relays):

- **Manual**: ON / OFF buttons (Info page, the meter's own page). The state survives a reboot.
- **Schedule**: up to 14 windows `start → end` (local time; by week day, or by date: one date or the same date
  every year), each ON or OFF; outside them the "otherwise" state. The first matching window wins; an end before the start runs over midnight; end 23:59 =
  to midnight.
- **Event**: ON (or OFF) while a condition holds, the opposite otherwise: Temperature / Humidity of a sensor
  (T1 …), Current / Power of a channel (any channel, or all channels together), kWh balance of a session
  (≥ / ≤ a value), a session running / ended, or Tamper / Over-current trip / Voltage protection / No Wi-Fi /
  No server active or not. Small built-in hysteresis (1 °C, 2 %RH, 0.1 A, 10 W, 0.01 kWh; the Info page explains it with an (i) next to the rule) and at most one change per
  5 s; a missing value (sensor unplugged) keeps the last state.
- **Hide**: the relay is not shown on the meter's Info page (server side; it still works).
- **Enable override**: with an automation, the ON / OFF buttons still work and win until the automation
  changes state again (e.g. switched OFF at 01:05 inside a 01:00–02:00 ON window: stays OFF, and the next
  window switches it ON again). Without it the buttons are refused (`automation`).

The meter runs the automation itself (also offline). The server sends `tz_min` (UTC offset of the display
time zone) with the config and re-sends it after a time zone or daylight-saving change.

Protocol: `caps.aux` = number of AUX relays; state `aux: [{"i":0,"relay":6,"on":true,"mode":"schedule",
"auto":true,"override":false,"can_override":true}, …]`; command `aux {i, on}`; every change of an AUX relay is
logged with the relay log event `rl` (docs/protocol.md; replaces `aux_relay` of 1.2.13 and older); config:

```json
"tz_min": 480,
"aux": [{"i":0,"name":"Desk Lamp","mode":"schedule","override":true,"else":"off",
         "sched":[{"on":true,"start":1080,"end":1439,"days":127},{"on":true,"start":60,"end":120,"days":32}]},
        {"i":1,"name":"Exhaust Fan","mode":"event","override":false,
         "event":{"src":"temp","idx":1,"cmp":"over","value":50,"on":true}}]
```

`start` / `end` = minutes of the local day, `days` = bit 0 Monday … bit 6 Sunday; event `src`: `temp`, `hum`
(`idx` = sensor), `amp`, `watt` (`idx` = channel, 255 = all), `kwh`, `session` (`idx` = channel; its session),
`cmp` `over` (≥) / `under` (≤), `running` (session), `on` = relay state while the condition holds.
Logic test on a PC: `firmware/tools/auxrelay_test/run.sh <ArduinoJson/src>`.

## No session after pairing

A newly paired meter does not start a session on its own: it shows
**No session** and the relays stay off (`block: no_session`) until the admin presses **Renew**.

## Data modes (Configuration → General → Data)

- **Normal mode:** read every X s (1 s – 1 h) and send every Y s (10 s – 1 h, read ≤ send).
- **DRDY:** no read interval. The rbAmp pulses DRDY once per measurement window (~100 ms on current module
  firmware, ~200 ms before v1.2) and **every window is recorded raw** (≈ 10 readings per second). Send every
  1–90 s. The meter packs each second's windows into one record (`"fr": [[ms after ts, V, A1, W1, PF1, A2, …], …]`,
  plus `"e"` = kWh counters and `"hz"`); the server stores one reading per window (`ms` = milliseconds).
  About 860,000 rows per channel per day: use it for detailed measurements.

Limits and protections are checked on every reading: every window in DRDY mode, every second in Normal mode,
whatever the send interval.

Readings wait in the meter's RAM until the server acknowledges them and only go to the flash buffer when they
cannot be sent (RAM full, unsent for too long, or before an event), so fast data does not wear out the flash.

## CSV

Multi-channel meters export **one row per reading with every channel side by side**: `ms, V, Hz`, then for each
channel `<name> A`, `<name> W`, `<name> PF`, `<name> kWh total` (names as in Configuration, e.g. "CH1 Kitchen").
Session CSVs work the same. Single-channel meters keep their format; the channel column starts at 1.
