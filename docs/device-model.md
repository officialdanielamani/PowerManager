# Device model: classes, systems and sensors

PowerManager manages **meters** today. Data loggers, plugs and other devices are planned, so the names below are fixed now
and used the same way in the server, the pages, the protocol and the firmware.

## Vocabulary

| Level | Values | Meaning | Where it comes from |
|---|---|---|---|
| **Device class** | `meter` (later `logger`, `plug`, ...) | What the device *is*; decides which pages, settings and commands exist | `hello.caps.class`, default `meter` |
| **System** (meters) | `AC-1P`, `AC-3P`, `DC` | The electrical system that is measured. Made of **supply** (`ac` / `dc`, `caps.kind`) and **phases** (`1` / `3`, `caps.phases`, default 1, none for DC) | `caps.kind`, `caps.phases` |
| **Sensor** (meters) | `PZEM`, `RB-AMP`, `INA`, `JSY` | The measuring part (family); decides the hardware pages, the Tune / calibration options and the firmware | `caps.sensor` (the server maps `pzem004t`, `pzem017`, `rbamp`, `ina...`, `jsy...` to the family) |
| **Channels** | 1 to 16 | Measured channels of the device (`caps.channels`) | `caps.channels` |
| **Firmware** | `fw_type`, version | The sketch that runs (PowerMeterPZEM, PowerMeterRBAmp, ...) | `hello.fw_type`, `fw` |

Why these words: *class* is the thing you are managing, *system* is the electrical case (AC single phase, AC three phase, DC) people
already say, *sensor* is the part inside. "Type" and "kind" are avoided as names because they mean different things in the
code (`kind` is already the AC / DC flag, `type` is a message field). The one-line label is
`Meter · AC-1P · RB-AMP · 4 ch` (`services/devicetype.py`, `Device.type_info`).

Meters that exist now:

| Meter | Class | System | Sensor | Firmware | Channels |
|---|---|---|---|---|---|
| PZEM AC | meter | AC-1P | PZEM (004T) | PowerMeterPZEM | 1 |
| PZEM DC | meter | DC | PZEM (017) | PowerMeterPZEM (`METER_DC 1`) | 1 |
| rbAmp | meter | AC-1P | RB-AMP | PowerMeterRBAmp | 1 to 16 |

Planned: `AC-3P` (three phases per channel: voltage per phase, line-to-line, total power, phase balance), sensors INA (DC, shunt)
and JSY (AC, 1P or 3P), other classes.

## What is derived and what is stored

Nothing new is stored. `services/devicetype.describe(caps)` derives class, supply, phases, system, sensor and label from the caps
a meter already sends, with defaults for older firmware (class `meter`, phases 1, sensor from `caps.sensor` or from `caps.mc`).
So there is no database change; a newer firmware may send `class`, `phases` and its own `sensor`, and the server uses them. The pages
show the system code in the badge (`AC-1P`, `AC-3P`, `DC`) and the full label as its tooltip.

## Where code depends on the class / system / sensor today

| Place | Depends on | Notes for a new class or system |
|---|---|---|
| `Device.kind` (`ac` / `dc`), badge, Telegram texts, "No voltage" wording | supply | stays; add phases where wording needs it |
| `Device.is_mc` (`caps.mc`) | multi-channel rbAmp: per-channel relays, shared / independent sessions | will become "has channels > 1"; keep until a second multi-channel sensor exists |
| `services/devconfig.py` | channel count, AUX count, MIN_FW | one config document per class; the meter document stays as it is |
| `services/cfggen.py`, `firmware_cfg/*_config.h` | sensor + firmware | a new sensor family = a new generator profile |
| Hardware pages (Update Device I/O, rbAmp modules) | sensor RB-AMP | other sensors get their own hardware page (PZEM has none yet) |
| Tune (Zero / Tare / Calibration) | sensor | per-sensor checks (`services/calib.py` `CHECK_KINDS`) |
| Notifications (`NOTIFY_GROUPS`) | class | a plug or logger needs its own groups; meter groups stay |

## Adding a new class or system (checklist)

1. Firmware: report `caps.class` (not for meters), `caps.kind`, `caps.phases`, `caps.sensor`, `caps.channels`; keep the messages of §3 to §14 of `protocol.md` for the parts it has.
2. Server: add the class to `devicetype.CLASSES`, the sensor to `devicetype.SENSORS`; add `MIN_FW` handling for the new firmware type if its version numbers differ.
3. Pages: the Info page of a class is built from the **panels** of what the device has (channels, AUX relays, data, events); a class without sessions simply has no session panel.
4. Per-class pieces: notification groups, configuration tabs (`configure.html` shows tabs by caps, not by name), the config.h generator profile.
5. Tests: `devicetype.describe` for the caps, the ingest of its hello, one page render.

## Open questions

- Name of the group of classes in the menu (Dashboard filter): *Devices* with a class filter is the suggestion.
- Three-phase data layout in `Reading` (one row per phase, or a JSON field): decide with the first JSY / 3P hardware.
- Whether `is_mc` is replaced by "channels > 1" before the first non-rbAmp multi-channel sensor arrives.
