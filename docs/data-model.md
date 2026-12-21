# Server Data Model

SQLite (WAL mode) through SQLAlchemy. All `*_at` / `ts` columns are **UTC epoch seconds** (integers). Converting to the display timezone happens only in the UI and CSV export.

## Tables

### `user`
| Column | Type | Notes |
|--------|------|-------|
| id | int PK | |
| username | str(32) unique | stored **lower-case** (case-insensitive login) |
| password_hash | str | Werkzeug scrypt/pbkdf2 |
| role | enum `admin` / `manager` / `viewer` | exactly one `admin` |
| manager_fk | int FK user, null | viewer only: the manager that owns this account (null = the admin's) |
| email | str(254) | |
| phone | str(16) | E.164, e.g. `+60123456789` |
| created_at, last_login_at | int | |
| is_enabled | bool | admin can disable viewers (also logs them out) |
| view_all | bool | viewer sees every meter (of its manager, for a manager's viewer) |
| failed_logins, locked_until | int | viewer login lockout; `locked_until = -1` = until admin unlocks |
| telegram_chat_id | str | this user's Telegram chat (bot token is global) |
| can_csv, show_price | bool | viewer permissions (default off; admin and managers always have both) |
| notif_autodel, notif_autodel_days | bool, int | old single clean-up option, only used as the starting value for a user who has not saved the two options below |

### `meter_viewer`
`device_fk, user_fk` (PK together), `channels` (JSON list of channel indexes, null = the whole meter). Which view-only users may see which meter. Server-only; never sent to meters.

### `setting` (key/value)
`server_address`, `server_port`, `server_tls`, `timezone` (IANA name, e.g. `Asia/Kuala_Lumpur`), `raw_retention_days` (default 90), `telegram_enabled`, `telegram_bot_token`, `login_max_attempts` (5), `login_lock_minutes` (15). (The electricity price moved to the meter in v0.8: the old `currency` / `price_per_kwh` / `dc_*` settings are copied to every meter of that type on upgrade.)

### `pairing_code`
| Column | Notes |
|--------|-------|
| code (PK) | 8 chars |
| created_at, expires_at | 10 min lifetime |
| used_at, device_fk | set when paired |
| created_by | user id |

### `device`
| Column | Notes |
|--------|-------|
| id PK | |
| device_id | unique, from hardware (e.g. `MTR23H4R`), cannot be changed |
| name (≤40), info (≤200) | Nick Name, Info |
| secret_hash | |
| fw, hw, proto | from `hello` |
| caps (JSON) | sensor type, channels, relays, inputs, rtc |
| paired_at, last_seen_at | |
| online | bool (in-memory truth, persisted for display) |
| cfg (JSON), cfg_ver_wanted, cfg_ver_applied | see protocol §3 |
| last_state (JSON) | latest `state` message |
| last_seq | highest stored seq (current pairing generation) |
| pair_gen | pairing generation, +1 on every re-pair. `measurement`, `event` and `session` rows carry `gen`, so a factory-reset meter whose `seq` restarts at 1 does not collide with kept history. |
| removed_at | unsynced or removed (meter factory-reset) |
| purged | removed with all data (tombstone, hidden everywhere) |
| disabled_at | disabled: paired, read-only, relay forced off |
| resync_pending | an unsynced meter paired again: admin chooses continue / new |
| data_autodel(_days), events_autodel(_days) | per-meter clean-up (default off, 120 days) |
| last_info, last_info_at | last answer to Get meter info |
| tare_a, tare_w | own-consumption offsets (A, W) for tared views; raw data is never changed |
| owner_fk | manager that owns the meter (null = the admin); set from the pairing code's creator, changed by the admin |
| currency, price_per_kwh | electricity price of this meter (default `""`, 0.25; null price = no cost shown) |
| positive_only | default true: mirrors the Direction "Positive watt only" (the Direction mode itself is in the settings table, key `direction.<id>`; the Wrong-way clamp option is `clampwarn.<id>`) |

### `channel`
| Column | Notes |
|--------|-------|
| device_fk, idx | PK together |
| label | default `CH1` |
| kwh_max, amp_max | mirrored from cfg for querying |

### `measurement` (raw)
| Column | Notes |
|--------|-------|
| device_fk, ch, seq | **unique** together → resent data is ignored |
| ts | indexed with device_fk |
| v, a, w, pf, hz, e | REAL, nullable |
| time_estimated | bool |

### `rollup_dirty`
`device_fk, ch, period, bucket_start` — buckets that got new raw data (including late, buffered data) and need their roll-up rebuilt. Processed every 5 min.

### `rollup` (hourly and daily)
| Column | Notes |
|--------|-------|
| device_fk, ch, period (`h`/`d`), bucket_start | PK together. Buckets are UTC hours / UTC days. |
| n | sample count |
| v_min/v_max/v_avg, a_min/…, w_min/…, pf_avg, hz_avg | |
| kwh | energy used in the bucket (from the `e` difference, handling PZEM resets/rollovers) |

### `session`
| Column | Notes |
|--------|-------|
| device_fk, sid | sid comes from the device |
| ch | multi-channel meters in Independent mode: the channel of the session; null = the whole meter (Shared mode, single-channel meters) |
| started_at, ended_at | |
| kwh_used, kwh_max | |
| end_reason | `quota` / `expired` / `manual` / `voltage` / `tamper` / `sensor` / `disabled` / `stopped` (End) / `mode` (mode changed) / null (active) |
| auto | started by auto-renew |
| price_per_kwh, currency | electricity price **locked in when the session starts** (meter Configuration → Electricity price). Cost = kwh_used × price. Changing the price affects new sessions only. |

### `event`
`id, device_fk, seq, ts, type, ch, data (JSON), notified_at`. Includes server-made events: `disconnected`, `reconnected`, `config_applied`, `config_rejected`, `server_started`.

### `incident` (Historical Events)
Pairs a **start** event with its **end** event so the UI can show "from → to, how long".

| Column | Notes |
|--------|-------|
| id PK | |
| device_fk, ch | ch null for device-wide incidents; multi-channel meters: trips are per channel |
| type | see table below |
| started_at | UTC |
| ended_at | UTC, **null = ongoing** |
| duration_s | filled when closed |
| start_event_fk, end_event_fk | links to `event` |
| detail (JSON) | e.g. trip current, who reset the trip, close source |
| time_estimated | bool, if a timestamp came from a device without valid time |

| `type` | Starts on | Ends on | Shown as |
|--------|-----------|---------|----------|
| `power` | `ac_lost` | `ac_restored` | Power disconnected → connected again |
| `offline` | server: WS closed / ping timeout | server: device reconnects (`hello`) | Offline → connected again |
| `trip` | `overcurrent` (detail: A measured, A limit) | `trip_reset` (detail: by user, server/local) | Power trip → reset |
| `tamper` | `tamper_open` | `tamper_close` | Tamper triggered → resolved |
| `voltage` | `voltage_out` | `voltage_ok` | Voltage out of the operating range → back in range |
| `sensor` | `sensor_error` | `sensor_ok` | No valid reading for the sensor timeout → readings back |

Rules:
- At most **one open incident per (device, ch, type)**. A repeated start event while one is open is ignored; an end event with no open incident is stored as an event only.
- **Session merges** (`session_merge`): which running session (`from_sid`, the meter's number) was merged into which earlier one (`into_sid`, deleted); the shown number = number of the target minus the merges before it. **Offline delay**: Setting `offline_grace_s.<device id>` (seconds; a drop shorter than this makes no Offline incident).
- **Offline times** use the server's clock. If the device sent `server_lost` / `server_back`, those times are stored in `detail` too (useful when the server itself was down).
- **Server restart:** on startup the server writes `server_started`. For each device that was online when the server stopped, it opens an `offline` incident starting at `last_seen_at` with `detail.cause = "server_down"`, closed when the device reconnects.
- **Missed end event:** if `hello.state` says the condition is gone (e.g. `tamper:false`) but the incident is still open, it is closed at the `hello` time with `detail.closed_by = "state_sync"`.
- Incidents are **kept forever** (they are small) and are deleted only with "Remove Device → also delete history".

### `notification_rule`
| Column | Notes |
|--------|-------|
| device_fk, user_fk, type | PK together: **per meter and per user** |
| enabled | bool |
| param | e.g. minutes for `disconnected` |

Types: `kwh_exceeded`, `voltage_range`, `sensor_error`, `session_renew`, `max_amp`, `panel_open`, `no_voltage`, `disconnected` (param = minutes), `reconnected`. Rules of a user who loses access to a meter are deleted.

### `notification`
`id, device_fk, user_fk, type, ts, message, read`. One row per receiving user, so each user has their own list and unread count. A **cooldown** per (device, user, type) — 10 min, only for `max_amp`, `panel_open`, `no_voltage` — stops repeated spam.

### Schema upgrades
The tables are created at start-up (`db.create_all()`); there is no migration step: a new column in a model needs a fresh `instance/` folder (the system is experimental).

### `command`
`id, device_fk, c, params (JSON), created_by, created_at, sent_at, acked_at, ok, err`. Queued while the device is offline (see protocol §2.3).

## History queries and export

| Range picked | Source |
|--------------|--------|
| ≤ 48 h, or custom ≤ 48 h | raw `measurement` |
| ≤ 60 days | hourly `rollup` |
| longer / all time | daily `rollup` |

The stats panel shows min / max / average of V, A, W and total kWh for the picked range (hour, day, week, month, all time, custom).

**Large ranges stay cheap.** The chart never gets more than 1,500 points. When a raw range has more readings than
that (e.g. DRDY: ~860,000 per channel per day), SQLite averages them per time bucket (avg / min / max per bucket,
energy from the positive steps of the kWh register) and only the buckets reach Python and the browser: a full DRDY
day loads in ~0.6 s instead of ~13 s. Hourly roll-ups are aggregated in SQL the same way; daily roll-ups are built
from the 24 hourly ones. CSV exports are streamed while they are read from the database, so a large export does not
have to fit in the server's memory.

CSV export covers **exactly the range selected** in the history view (1 week shown → 1 week exported), for admin and viewers. It uses raw data where it still exists (within the retention period), otherwise roll-ups (with min/max/avg columns). Timestamps are in **both** UTC and the display timezone. File name: `<device_id>_<from>_<to>.csv`.

## Removing a device

`device.removed_at` is set and `secret_hash` is cleared. If "also delete history" is ticked, its `measurement`, `rollup`, `session`, `event`, `command` and `notification_rule` rows are deleted too. The `device_id` row stays (with `removed_at`) so the device gets close code `4403` if it reconnects. If the same hardware is paired again later, the row is reused (`removed_at` cleared) and, if history was kept, the old history shows again.

## Retention and size

- Raw data is kept `raw_retention_days` (default 90); hourly roll-ups 2 years; daily roll-ups forever.
- Roll-ups are built by a job every 5 min (hourly) and hourly (daily), so they are already there before raw data is deleted.
- Rough size: 1 device at 10 s ≈ 8,640 rows/day ≈ 0.8 M rows per 90 days ≈ 80 MB. Fine for SQLite.

## WifiSample (Wi-Fi signal history, 1.2.12)

`device_fk, ts, rssi` (dBm). One sample per minute at most, from the `wf` of `hello` / `tel`; unique per `(device_fk, ts)`.
Shown as "Wi-Fi signal (dBm)" in Historical data (average, strongest, weakest per bucket). Kept like the raw readings
(retention, the meter's "Historical Data" clean-up, Delete Historical Data); not moved to an archive on a hardware change.

## InfoLog (saved Get Meter Info, 1.2.15)

`id`, `device_fk`, `ts`, `source` (manual | periodic | reconnect), `ok`, `tries`, `info` (JSON: what the meter sent, as `Device.last_info`), `error` (why it failed). Index
(`device_fk`, `ts`). Up to 5000 rows per meter (the oldest go). Moves to the archive with a hardware change and is deleted with the meter. The Debug Mode settings are in the
settings table, key `debug.<meter id>` (JSON, also `del_on` / `del_days` of the Storage tab clean-up).

## RelayLog (relay log, 1.2.14)

`device_fk, gen, seq, ts, relay, state, why, detail, time_estimated`. One row per `rl` event of the meter (docs/protocol.md): `relay` = relay
number across all boards (0 = all off after a restart), `state` ON / OFF, `why` = reason number, `detail` = the meter's short text with the numbers
("T1 32.3C >= 30.0C", "ON 14:15-16:00", "3.2kWh"); unique per `(device_fk, gen, seq)`. The labels ("Board A relay 2 · CH2 Kitchen") and the reason texts
(`services/relaylog.py`) are made from the hardware profile when shown. Kept like the raw readings (retention, the meter's "Historical Data" clean-up,
Delete Historical Data) and moved to the archive on a hardware change. A new table: no migration needed.

## UserPref (per-user settings)

`user_fk`, `key`, `value` (JSON). Keys: `notif_cleanup` (clean-up options), `notif_view` (notifications page filter and sort). A new table: no migration needed.

## Clean-up job (daily, 03:41 UTC)

- Per user (if enabled, `UserPref` key `notif_cleanup`): unread notifications older than `del_unread_days` (default 120) and read ones older than `del_read_days` (default 7), each switched on separately.
- Per meter (if enabled): `data_autodel_days` → finished sessions, raw measurements and roll-ups older than that; `events_autodel_days` → finished incidents and events older than that.
- Admins can also select and delete historical events (incidents) by hand; every user can select/delete their own notifications.

## No power + Offline

When an *Offline* and a *No power* incident are both ongoing and started within 60 s of each other, the meter itself lost power (its UPS ran out): the *No power* incident is closed (`closed_by: offline`) and the *Offline* incident gets `power_lost: true`.

## Tare

The offsets are part of the meter config (`tare_a`, `tare_w`, `tare_limits`), so the meter can use them for its limits (firmware 0.3+). Raw readings are stored unchanged. The meter reports its own tared session kWh (`kwh_t`), which the server shows; elsewhere tared values are computed for display/export:
`A' = max(0, A − tare_a)`, `W' = max(0, W − tare_w)`, `kWh' = max(0, kWh − tare_w × hours)` (hours = the session's duration, or the time covered by the history range/bucket). CSV exports of raw data get extra `A_tared` / `W_tared` columns when a tare is set.
