# Server UI

## Validation rules

| Field | Rule |
|-------|------|
| Username | 3–32 chars, `a-z 0-9 _ . -`, case-insensitive (stored lower-case), unique |
| Password | 10–128 chars, at least 1 upper, 1 lower, 1 digit, 1 symbol; must match Confirm |
| Email | valid format, ≤ 254 chars |
| Phone | E.164: `+` then 8–15 digits (e.g. `+60123456789`) |
| Meter Nick Name | 1–40 chars |
| Meter Info | 0–200 chars |

Login: rate limited to 5 tries per minute per IP; view-only accounts also lock after N failed logins (Settings → Users). Changing the password ends other sessions.

## Pages

### `/setup` (first run only)
Username, Password, Confirm Password, Phone, Email (all required) + Setup token if `SETUP_TOKEN` is set → creates the admin → goes to the dashboard.

### Dashboard `/`
- A grid of **meter cards**: name, info, online dot, relay state, live W, then two labeled bars:
  - **Energy**: session kWh used / limit (yellow once the limit is reached)
  - **Time** (only when the session has a time limit): time left, e.g. "1 h 29 min left (auto renew)", counting down every second; grey "Session ended" / "Ended, renews in …" after the end
  - **Session cost** (if a price is set), status, ongoing incidents, *Pending sync*, last seen.
- Cards update live (polling every 5 s; the time bar ticks every second using the server's clock).
- **Admin:** a checkbox on each card. When meters are selected, a bar appears: *N selected · Select all · Clear · **[Renew Now]** · **[Bulk Configuration]***.
  - **Renew Now** starts a new session on every selected meter (offline meters renew when they reconnect).
  - **Bulk Configuration** opens the page below.
- Left nav: Dashboard, **[Add New Meter]** (admin), Notifications, **Firmware** (admin; placeholder for OTA updates), Settings, Logout.
- View-only users see only the meters linked to them (or all, if *View all meters* is set), without checkboxes.

### Bulk Configuration (admin) `/meters/bulk/configure?ids=…`
- **Device ID**: the selected meters (name, ID, online dot).
- Sections, each with a **Change** switch. Only switched-on sections are written, so other settings (and each meter's name/info) stay as they are on every meter. A *values differ* badge shows when the selected meters currently disagree (the form shows the first meter's values):
  Send data every · kWh limit (+ what happens at the limit) · Max current (max = lowest rating among the selected meters) · Session time limit & auto renew · Relay off when offline · Linked users (*add* / *remove* / *replace with exactly these*).
- Applying pushes a new config version to each changed meter and lists each meter's result live: *Confirmed by meter* / *Pending sync (offline)* / *Rejected*.

### Add New Meter (admin)
QR + Server address + Port + Secure + Pairing code + 10-min countdown + [Regenerate]. Redirects to Configure when paired. Shows a warning if *Settings → Server* is not set yet.

### Configure Meter Device (admin)
Shows a **Synced / Pending sync** badge.

| Section | Fields |
|---------|--------|
| General | Device ID (read-only), Nick Name, Info, Send data every [10 s – 1 h] |
| Actions | [Renew Now] · [Set to Default] (resets config only, keeps name/info/history) · **[Disable / Unsync / Remove]** (dialog explaining each option, "I understand" tick, Device ID typed for Remove) |
| Tune | between *Channels* and *AUX relays*: Zero, Tare (and Calibration, greyed out for now) per channel, see *Configuration → Tune* below. Also has **Use tared values for limits** (max current and kWh limit on the meter) |
| Data clean-up | [ ] Automatically delete data if session more than [120] days ago · [ ] Automatically delete Historical Events more than [120] days ago |
| Set Limit | In this order: **Max kWh per session** + *When the kWh limit is reached*: ( ) Session run as usual · (•) Off relay, but session continue (default) · ( ) End session — **Session time limit** (none / duration D-H-M / daily HH:MM), Auto renew, Relay off when offline — **Max Amp** (0 = off; latched until Reset Trip) — **Operating Voltage Range** Min–Max V + *If out of range* (same 3 choices) — **Tamper Protection** [ ] enable + *If tamper detected* (same 3 choices) — **Sensor Timeout**: if the sensor does not respond or errors for [10] s (0 = off) + the same 3 choices (default: Off relay, but session continue) |
| Link this meter to users | Checkbox per view-only user (server-only, never sent to the meter) |

Notification options are **not** here any more: see *Notification Options* below.

[Save] → stores config v+1 → sends to device → waits up to 15 s for `cfg_ack`:
- ack ok → "Saved and confirmed by device", close page → Meter Info.
- rejected → show the device's error, keep the form open.
- device offline / timeout → "Saved — will apply when the device reconnects" (Pending sync).

Each meter has three tabs: **Info** (everyone with access), **Notification Options** (everyone with access, per account), **Configuration** (admin).

### Re-paired unsynced meter
The Configuration page shows: *This hardware was used before as "Dryer A" and was unsynced* → **[Continue as "Dryer A"]** / **[Make it a new meter]**.

### Disabled meter
Info page banner: *Disabled since … relay off, no session, read-only* with **[Enable]** and **[Unsync / Remove]** (admin). **Enable** does not start a session: press **Renew Now** when ready. Configuration is blocked; dashboard card is greyed with a *Disabled* badge.

### Notifications page
Own notifications only: select (checkbox, select all) → **Delete selected**, or **Delete all**; *Mark all read*. Filter (read / unread, meter, type) and sort (newest, oldest, unread first, by meter) sit above the list and are saved per account: the next visit opens with the same view, *Reset* returns to the default. Settings → **Notifications** → *Web Notification* (the *change* link on the page; every user has this tab): [ ] Automatically delete unread messages more than [120] days, [ ] Automatically delete read messages more than [7] days (both off by default, checked daily, own days each).

### Online symbol
A meter on Wi-Fi shows the Wi-Fi symbol with the signal bars and the dBm value (green from -70 dBm up, yellow to -80, red below) instead of the green dot (dashboard card and meter page; needs firmware 1.2.11: older ones keep the dot). Not on Wi-Fi (mesh leaf) and offline: the dot as before.

### Renumber sessions (admin)
Deleting sessions leaves gaps (1, 2, 5, 6, 7, 10). The Sessions tab has an admin button **Renumber sessions**: finished sessions become 1, 2, 3 ... and the next session continues after the last (here 1-6, next 7). A running session keeps its number; finished ones take the lowest free numbers. Only the numbers shown on the server change (list, CSV file names, summary): the meter keeps its own counter, and notifications / event texts written earlier keep the old numbers. It can be repeated; there is no undo. Stored in `SessionRenumber`.

### Sessions list sorting
Click a column title in the meter's Sessions tab: ascending, descending, back to the default. Default order: running sessions first, then by session number, newest on top. Filters and sorting work in the browser on the loaded list.

### Notification Options (admin and linked viewers, per account)
Switches: kWh exceeded · Voltage out of range · Session renewed · Max amp · Panel open · No voltage · Disconnected for [X] min · Reconnected. They apply only to the logged-in account.

### Meter Info (view-only; admin and viewers)
- Device ID, Nick Name, Info, kWh per session, next session reset (display TZ), **session cost** (if a price is set), **session started, time elapsed, time left** (live, ticks every second; "Session ended" once a limit ended it), auto renew yes/no, last online, firmware.
- **[Raw | Tared]** switch in *Latest data* (only when the meter has a tare on any channel; multi-channel meters: each channel is tared with its own tare, the whole-meter numbers use their sum; remembered per browser): latest data, session kWh/balance/cost, history chart + stats and the Sessions table switch between raw and tared values. Dashboard cards show tared values when a tare is set.
- **[Get meter info]** (admin) in the *Meter* card: asks the meter for IP, Wi-Fi, MAC, battery voltage + % (if enabled), free heap, PSRAM, firmware, hardware name, `HW_INFO`, chip, uptime; shown in a dialog.
- Historical Events (admin): checkboxes + **Delete selected**.
- **[Get Data Now]** (the reading it fetches is **recorded** like every other reading: the meter takes an extra reading and the server stores it in Historical data) in *Latest data* and in the *Channels* card of a multi-channel meter (admin and viewers): asks the meter for a reading now and waits up to 15 s for it (rate limited to once per 5 s per meter).
- Latest data: V, A, W, PF, Hz, session kWh used / remaining.
- Admin-only buttons: Relay ON/OFF, [Renew Now], [Reset Trip], [Send Data Now], [Configure].
- History chart (V / A / W / kWh) with range: 1 h, 1 day, 1 week, 1 month, all time, custom; stats: min / max / avg.
- [Export CSV] exports exactly the range currently shown (admin and viewers).
- **Historical Events** (from the `incident` table, newest first):

  | Type | Started | Ended | Duration | Details |
  |------|---------|-------|----------|---------|
  | Power disconnected | 2026-11-03 14:02:11 | 2026-11-03 14:20:45 | 18m 34s | – |
  | Offline | 2026-11-02 23:10:05 | 2026-11-02 23:12:40 | 2m 35s | – |
  | Power trip | 2026-11-01 19:44:02 | 2026-11-01 20:01:10 | 17m 08s | 10.6 A > 10.2 A · reset by admin (server) |
  | Tamper | 2026-10-30 09:15:00 | **Ongoing** | 3d 4h | – |

  - Times are in the display timezone; ongoing incidents are highlighted and their duration keeps counting.
  - Filter by type (Power / Offline / Trip / Tamper, multi-select) and date range; paged, 25 per page.
  - [Export CSV] exports the filtered list (UTC + local time, duration in seconds).
  - `~` before a time marks an estimated timestamp.
- Dashboard meter cards show a small badge for each **ongoing** incident (⚡ no power, ⛔ trip, 🔓 tamper, offline dot).
- **Historical data card buttons:** `[Full View]` (opens the Full View page) and `[Download Graph]` before `[Export CSV]`; `[Reset Option]` and `[Save Option]` after the channel picker.
  *Save Option* keeps the range (not a custom one), channels, "Total", graph type and, from Full View, the line colours and the hidden cards / columns in the **browser** (`localStorage` `pm-hist-<meter id>`, so it survives a reload and a logout / login; per browser, not per account). It is applied when the card opens. *Reset Option* forgets it and returns to the default (1 Day, first channel, Power).
  *Download Graph* saves the card as a PNG (html2canvas) without its buttons; the title line names the meter and the graph type, and a picked A / B region stays in the picture.
- **Menu:** on a wide screen the left menu can be hidden with the button next to the name (`localStorage` `pm-side`); a top bar with the menu button shows while it is hidden. The Full View page starts without the menu and leaves the saved choice alone.
- **Full View** (`/meters/<id>/history/view`): only the Historical data card, big. Extra: **Colours** (a colour per line, kept with Save Option), **Show / hide** (each card below the graph, or each column / row of the table, or the table / cards altogether), **Pick two points** (click A and B on the graph: the area is highlighted and the min, max, average, change B − A and the duration are shown for every visible line; click again to start over).
- **Relay log** (1.2.14): the card lists every relay change of the range ("2026-12-19 06:37:16 · Board A relay 1 · CH1 · OFF · Over-current trip 12.3A>10.0A"; reasons carry the numbers
  behind them: "kWh limit 3.2kWh reached", "AUX rule: T1 32.3C >= 30.0C", "Schedule: set ON 14:15-16:00"). A viewer limited to some channels sees only the relays of those channels.
  **Export CSV** gets one state column per relay (1 ON, 0 OFF) and a "Relay changes" column (what switched since the previous row, with time and reason); a meter without a relay log keeps the CSV as before.
- **Toolbar** (Full View, 3 rows): row 1 Back, meter name, channels, range, [Reset Option] [Save Option], then Include raw, [Export CSV], [Delete data…], [Repair data…] (managers; the two are only here, not on the Meter page); row 2 [Pick two points] [Clear points] [Overlay] [Relays] [Colours] [Show / hide] [Download Graph]; row 3 the graph buttons (Power, Current, Voltage, Frequency, Power factor, Energy, Temperature, Humidity, Wi-Fi signal, **Relay (Channel)**, **Relay (AUX)**) and the range with its data source. **Relay (Channel / AUX)** is a graph of its own: one step lane per relay plus a card per relay (ON time, share of the range, number of changes). **[Relays]** chooses which relays the graph, the overlay and the relay log show (shown once the meter has a relay log). The **[Relays]** picker is also on the Meter page (left of the graph buttons, next to the gear); there the choice is kept in the browser at once. On the Meter page a small **gear** (Shortcut option) next to the graph buttons chooses which graph buttons show there (default Power, Current, Voltage); it is kept in the browser at once. The Meter page toolbar is only range, channels, Reset / Save, Full View, Download Graph, Export CSV and those buttons. Relays are kept with Save Option.
- A relay line starts at its **first log entry**: before that its state is not known (e.g. the meter ran a firmware without relay log), so nothing is drawn, not an OFF line; the same for the ON-time figures.
- **Overlay** (Full View): draw other series over the graph, each on its own axis (right side): current, power, voltage, frequency, power factor, temperature, humidity, Wi-Fi signal and **Relay state** (one lane per relay, a step line: ON is the raised part). Any combination, e.g. Power + Temperature + Relay. Kept with Save Option; the picture of Download Graph shows them.
- Historical data chart: besides power, current, voltage ... and temperature / humidity, **Wi-Fi signal (dBm)** (average with strongest / weakest, min / max / avg figure) for a meter that reports `wf`.
- Session history (start, end, duration, kWh used, **cost**, end reason, **[Historical]** = show exactly this session's time range in the Historical data chart (custom range; the chart's Export CSV follows it), **[CSV]** = power data of that session); the history stats show the cost of the selected range as a second tab next to Historical Events.

### Settings
| Tab | Content |
|-----|---------|
| Account | Change username, password, phone, email (current password required) · My Telegram chat ID + [Send test] |
| Server (admin) | Public address, port, TLS · Display timezone (IANA list, shows its UTC offset) · Raw data retention. (The electricity price is set per meter.) |
| Users (admin, manager) | Admin: every manager and view-only account; Add account with **Role** (Viewer / Manager) and, for a viewer, **Belongs to** (Admin / a manager). Manager: only its own view-only accounts, linked only to its meters. View-only accounts (per user: **Enable download .csv**, **Show price**, both off by default; enforced on the server): select + Enable/Disable/Unlock selected, Enable all / Disable all · per user: meters they can see (or *View all meters*), reset password (also unlocks), enable/disable, delete · Add account (with meters) · Login protection (max failed logins, lock minutes) |
| Notifications | *Web Notification* (every user): a switch for browser notifications of this browser (asks the browser for permission; a notification pops up for each new notification while a PowerManager tab is open, checked every 30 s; needs https or localhost) and the automatic clean-up. Admin only: Telegram on/off + bot token (each user adds their own chat ID). The token is write-only like a password: after saving the field is empty with a `••••` placeholder; leave it empty to keep the saved token, or tick *Remove the saved token* |

### Firmware (admin, manager)
**List of firmware** (uploaded zips of the Arduino IDE export) with **Add New Firmware**, **Generate config.h**, **Update Device I/O**, and [Flash] / [Info] / [Edit] per firmware (over the air, scheduled, or by USB from the browser: see *Firmware list, Flash (OTA) and USB flash* below). A warning shows when some of your meters run firmware older than 1.2.3.

**Generate config.h** (own page, `/firmware/config`): choose the meter type, power sensor boards / channels, relay
boards, temperature / humidity sensors, other parts (RTC, tamper, UPS input, battery) and defaults (WebSocket /
MQTT, mesh, setup Wi-Fi password, pins, intervals), click *Generate*, then *Copy all* or *Download* and replace
the sketch's `config.h`. The page checks the choices (I2C address or GPIO used twice, relay used by two channels,
too many outputs for a board) and lists the relay numbering, the AUX relays and the I2C addresses. The result is
the config.h of the firmware version shipped with the server (`server/app/firmware_cfg/`, kept equal to
`firmware/*/config.h` by `tests/test_cfggen.py`). The meter's own page has a greyed-out **Check OTA Update** button.

## Password fields

Every password field (server and the meter's own page) has an **eye** button to show / hide what was typed.

## AC and DC meters

The meter type comes from the firmware when it pairs (no setting). Dashboard cards and the meter pages show an **AC** or **DC** badge; Get meter info shows *AC Power Sensor* / *DC Power Sensor* (sensor models are not shown). DC meters have no power factor / frequency: the Latest data box and CSV export leave them out, and V / A are shown with 2 decimals. Configuration is the same for both.

## Read / send interval

Configuration → General: **Reboot in [60] s** (restarts the meter after the countdown, **Cancel reboot**; the meter must be online; sessions and kWh continue). Configuration → General: **Read data every [X] s and send every [Y] s** (read 5 s – 1 h, send 10 s – 1 h, read ≤ send). The meter records a reading every X s and sends the buffered readings every Y s (Get Data Now and events go at once). Also in Bulk Configuration (*Read / send data*).

## Sessions tab: select and delete

Admin: tick ended sessions (or the header box for all) → **Delete selected**. Only the session record is deleted (power readings stay); the running session has no checkbox. Session numbers are not renumbered.

**Merge (admin only, independent multi-channel meters, meter firmware 1.2.5):** a running session can be merged into the previous session of its channel (row button *Merge*, or tick several running sessions → **Merge selected**). The merged session starts when the earlier one started, adds its kWh (the meter counts it into its limit: the relay goes off when the sum reaches the limit, its energy counter does not change), and keeps its own limit and end time. The meter keeps its own session numbers; the server shows the merged session under the earlier number and every later session one lower, so no number stays unused. Cannot be undone. The Sessions tab also has filters (channel, state, reason, start/end, duration, kWh).

**Relay controls:** channel and AUX relays have one toggle: it keeps the new position only when the meter confirms (else it returns after 12 s); the ON/OFF text is the last confirmed state. Tick channels on the Info page to make the header buttons *Renew selected / End selected*.

**Offline delay:** Configuration → Connection → *Offline event*: only set the Offline event when the meter was unreachable this many seconds (0 = every drop). Short drops make no event or notification, in both directions (server lost the meter / meter lost the server). Server-side only; stored per meter.

## Meter Status notification

Meter → Notification Options → **Meter status** (disabled / enabled / unsynced / synced / removed). **On by default** for every account that can see the meter, until the account switches it off. *Synced* = hardware that was unsynced pairs again. A *removed* notice is kept after the meter's data is deleted.

## Meter clock / RTC

**Get meter info** shows the meter's clock (and where its time came from) and, with a DS3231 fitted, the RTC's own time, both in the display time zone. The meter's own page shows the same next to its date/time.

## Telegram bot (interactive)

With Telegram enabled (Settings → Notifications) the server also answers messages to the bot (long polling: no webhook or public URL needed). Only chats whose ID is saved in an account (Settings → Account → My Telegram) get answers; an unknown chat is told its chat ID. Each account sees only its meters.

| Message | Answer |
|---------|--------|
| `/start` | Keyboard with **📋 List** and **⚡ Now Reading** |
| 📋 List (`/list`) | Every meter: online dot, Device ID, nick name, AC/DC, power now |
| ⚡ Now Reading | Buttons to pick a meter → *Get Data Now* on that meter, waits up to 12 s, then V / A / W (PF / Hz for AC), energy, session kWh (+ cost if the account may see prices) |
| `/now <Device ID or nick name>` | Same, without the buttons |

## Multi-channel AC meters

Detected from the meter firmware at pairing (`caps.mc`); see [multichannel.md](multichannel.md).

- **Configuration → Set Limit → Configuration mode:** **Shared** (default: one session and one kWh limit for all channels) or **Independent** (each channel its own session, kWh limit, time limit, auto renew). Changing the mode ends the running session(s).
- **Configuration → Channels:** per channel a name, Max A (both modes) and, in Independent mode, kWh limit + action and session time limit.
- **Configuration → General → Data → DRDY** is greyed out (reason on hover) when the meter has no DRDY pin or reports no DRDY signal (`drdy_live` false, firmware 1.2.16); a meter already in DRDY mode keeps the button.
- **Configuration → General → Read data when DRDY:** limits checked on every 100 ms window; raw readings stored at the read interval (1 s minimum instead of 5 s).
- **Info page:** a *Channels* panel (power, current, PF, kWh counter, relay ON/OFF and Reset Trip per channel; Renew / End per channel in Independent mode); header **Renew Now / End session** (Shared) or **Renew all / End all** (Independent). Latest data shows one voltage and a row per channel; the history chart and CSV have a channel picker; the Sessions tab has a Channel column.
- **Dashboard card:** total W plus one line per channel (W, relay, and in Independent mode its kWh bar).
- Bulk Configuration skips multi-channel meters (configure them one by one); Bulk Renew renews all their sessions.
- Telegram *Now Reading* lists every channel.

## Configuration page

- Header: **Renew Now** and **End session** (multi-channel Independent: **Renew all / End all**; both ask for confirmation and name the number of channels), like the Info page, plus an **Unsaved changes** badge after any edit (the browser also warns before leaving the page unsaved).
- Every section has its own **Save** (it saves the whole page).
- **Data clean-up** (server only, runs daily), three separate options: delete finished **Sessions**, **Historical Events**, **Historical Data** (power readings + hourly / daily summaries) older than N days.

## Debug Mode and the Meter Info tab (server only, 1.2.15)

**Meter Configuration → General → Debug Mode** (nothing is sent to the meter; the settings are saved with the form). Besides *every N* and *after a reconnect* there is
**Save Get Meter Info on [hh:mm] every [Mon … Sun]**: once on each ticked day at that time (server time zone; a save that would be more than 10 minutes late, e.g. the server was down, is skipped), source "Scheduled".

| Setting | Range | Default |
|---|---|---|
| Save Get Meter Info every *N* sec / min / hours | 30 s - 1 day, only while the meter is online | off, 1 minute |
| Save Get Meter Info when the device reconnects, after *N* s | 1 - 1800 s | off, 30 s |
| Retry *N* times with interval *N* s | 0 - 10 times, 10 - 900 s | 3 times, 30 s |
| **[Save the Get Meter Info Now]** | button: asks the meter and saves the answer | |

The server asks the meter ("get_info", the same as the Info page button) and saves what it answers. A try that gets no answer within 20 s (or finds the meter offline) is repeated
with the retry interval; when every try failed an entry **"Get Meter Info failed"** is saved (with the number of tries). The Info page button **Get meter info** only shows the
details; it does not save them. The saved entries are in the new tab **Meter Info** of the Info page (after Historical Events and Sessions; admin and managers):
time, source (Manual / Every N / Reconnect), result (Saved / Failed), firmware, signal, free and lowest heap, uptime, **last reset** (a CRASH or brownout is in red), waiting to send;
**Details** shows the whole info of that entry. Like the Sessions tab: **filter** (source, result, last reset, time range, lowest heap, signal, text), **sort** (click a column head:
ascending, descending, default), **multiple select** with *Download selected* (JSON = everything the meter sent, or CSV = the main fields plus the whole info as JSON),
*Download shown* (CSV) and *Delete selected*. The newest 1000 entries are listed; the log keeps up to 5000 per meter (the oldest go). **Configuration → Storage → "Automatically delete Get Meter Info Data more than [X] days ago"** (default off, 120 days; 1 - 3650) deletes older entries once a day, like the other three clean-up options. Table `InfoLog` (docs/data-model.md).

**Restart cause:** the meter only reports its last reset (*restart*, *power on*, *CRASH …*). When the server asks for a restart itself (the **Reboot** button of Configuration → General, or a firmware update), it notes the request (settings table, key `restart.<meter id>`, the last 10). A saved Get Meter Info whose last reset is *restart* then gets a **Restart cause** line (shown under *Last reset* in the Meter Info tab, in the details and in the CSV): *Restart command from the server by <user>, time, countdown*, *Firmware update from the server (from to)*, or *Not asked by the server* (the meter restarted itself, e.g. its scheduled reboot, or unknown). It is matched by the boot time (time of the info minus uptime). Other resets (power on, crash, brownout) are not touched. The button *Get meter info* shows the same line. Server side only.

**Previous run lasted (firmware 1.2.16+):** Get Meter Info and the Meter Info log show how long the meter had run before this boot (any restart; not after a power-on). An error in *Last reset* also names the uptime of the failed run.

**Last reset stays (firmware 1.2.16+, both sketches):** an error in the meter's *Last reset* (CRASH, watchdog, brownout) is kept in the meter's flash and is **not** replaced by a normal restart, a power cycle or a firmware update; only a newer error replaces it, or the Debug Mode button **Clear Last reset**: it saves the Get Meter Info first (Meter Info tab, source *Before clear*, with who and when), then sends `clear_reset`; the meter then reads *Clear by server (admin 2026-12-21 14:02)* until its next boot. *This boot* (Info → Get meter info) shows the reason of the latest boot. A restart the server asked for reads *Get reboot server (user time)* or *Firmware update (user time)* in the meter itself; older firmware only reports "restart" (the Restart cause line above covers it).

## Historical data: time buttons and Historical Events

- The **gear** at the left of the time buttons opens five rows "Duration past of [on] [number] [days / hours / minutes / seconds]". Each ticked row is a button
  (default: 1 Hour, 1 Day, 1 Week = 7 days, 30 Days, and a fifth that is off); *All time* and *Custom* stay. A change is kept in this browser at once;
  **Reset Option** brings back the default. The server gets `range=last&secs=N` (10 s - 3650 days).
- **Historical Events** have a **Historical** button like the Sessions: it opens the Historical data chart on the time of that event (an ongoing event until now; an event shorter
  than 10 minutes with 5 minutes before and after).

## Delete Historical Data (Info page, admin)

**Delete data…** next to Export CSV in the Full View (not on the Meter page): a date range, the past N minutes / hours / days, or (Danger zone, with a confirmation tick) all Historical Data of the meter. Sessions and Historical Events are not touched; summaries are rebuilt from the readings that remain.


## Managers, per-meter price, per-channel viewers

- **Manager** accounts (see architecture.md § Roles): own meters + own view-only accounts; no server settings.
- **Configuration → General** has **Manager** (admin only: None = admin only, or one manager who manages it too), **Pricing & Currency** [currency][price] / kWh
  (default 0.25 for AC and DC; empty = no cost shown; locked into each session when it starts). Bulk Configuration can set the price too.
- **Configuration → General** is in three sections: **Meter Information** (Device ID, Nick Name, Info, Manager, Reboot), **Data Option** (Direction,
  Pricing & Currency, read / send interval, Normal / DRDY, Core data) and **Debug Mode**.
- **Direction** (server side; the meter always sends the readings as it measured them, with the sign of power and PF, and the server applies the mode when it
  stores them): **Positive watt only** (default: a negative power is stored as 0), **Positive & negative as positive** (-2.3 is stored as 2.3, also PF),
  **No change value** (stored as measured), **Bi-directional** (greyed out, a later version). **Wrong-way clamp** (checkbox, default off; thresholds *power ≤ −30 W, at least 0.3 A, for 60 s* are editable, **Reset** puts the defaults back): the "clamp reversed?" badge and Meter status notification for a channel that stays at negative power with real current for about a minute; works in every Direction mode.
- **Link this meter to users** on a multi-channel meter: tick channels per user to show only those channels (none = the
  whole meter). Such a viewer sees only those channels on the dashboard, Info, history, CSV and Telegram; whole-meter session
  totals of a shared session are hidden.

## Reversed clamp warning

A clamp fitted the wrong way round reads negative power (e.g. −660 W), and the rbAmp counts no kWh for it, so that
channel's kWh limit cannot trigger. The server checks every reading **before** *Positive watt only* turns negatives into 0:
power ≤ −30 W with current ≥ 0.3 A for about 60 s flags the channel. It then shows a red **clamp reversed?** badge on
the dashboard card and the Info page (with a hint to turn the clamp over), and sends one **Meter status** notification.
Clear positive power (> 30 W) clears the flag. No-load noise (a few negative watts at ~0 A) is ignored.

## AUX relay automation

Configuration → **AUX relays** (any meter with AUX relays): per relay a name and the mode **Manual**, **Schedule**
or **Event**, **Enable override**, and **Hide** (not shown on the Info page). An AUX relay is independent of channels, sessions and limits. To switch the relay of a **channel** on a schedule use **Relay: Schedule** in Configuration → Channels (the session and limits stay in charge: a window that wants ON while the session has ended leaves the channel OFF); the Info page shows the schedule on the channel card.

- **Schedule**: up to 14 lines (*Add schedule*; untick a line to remove it). Each line: ON / OFF, start → end, and
  **By day** (default: *All* / Mon … Sun) or **By date** (one date, optionally *Every year*), plus the state outside
  all lines. The first matching line wins, so put a date line (a holiday) above the week-day lines it overrides.
- **Event**: When [source] [sensor / channel] is [≥ / ≤ value | running / ended | active / not active] the relay is
  [ON / OFF], otherwise the opposite. Sources: Temperature, Humidity, Current, Power, kWh balance, Session, Tamper,
  Over-current trip, Voltage protection, No Wi-Fi, No server / internet. Current, Power, trip (and kWh balance /
  Session with independent channels) can watch one channel or **Any channel**; Current / Power also *All channels
  together*.
- Only what the meter has is offered: no Temperature without a temperature sensor, no Humidity without an SHT
  sensor, no Tamper without the tamper input.
- **UPS power** (active / not active) and **Battery %** (≥ / ≤ a value) appear when the meter's firmware has the
  UPS input (`UPS_ENABLE 1`) / the battery measurement (`BATTERY_ENABLE 1`).
- "No server / internet" is true while the meter is paired but has no link to the server (whatever the reason).

The Info page shows each AUX relay with its mode, a one-line description of the automation, *overridden* while a
manual switch wins, and ON / OFF buttons (hidden for automated relays without override). Details:
docs/multichannel.md § AUX relays.

## Session summary, Core data only, selected summary CSV

- Every `session_end` from current firmware carries a summary (min / max / average V, A, W). The Sessions tab shows
  *avg … W · max … W* under kWh used (hover: V and A).
- **Configuration → General → Data → Core data only (send when session ends)**: no readings every X s; the meter keeps
  only the session summary and sends it at the session end (cost from the meter's price). Limits run as usual; *Get Data
  Now* still gives a live reading. For meters that are mostly offline.
- **Historical Events / Sessions → tick rows → Download selected summary**: one CSV line per selected row (session: #,
  channel, start, end, duration, kWh used, cost, kWh limit, end reason, auto renew, V / A / W min / max / avg; event:
  type, start, end, duration, details). *Export CSV* / the row's *CSV* button still give the raw readings.
- A session whose `session_end` never reached the server is closed when the next session of the same meter / channel
  starts (end reason *Next session started*), so a meter never shows more than one running session per slot.
- Raising the kWh limit while a session is held at the old limit ("Off relay, but session continue") lets that session
  continue at once.

## MQTT

- **Settings → MQTT** (admin): enable, broker host / port / TLS / transport (WebSocket or TCP) / path / login / topic
  prefix for the *server*, and "How the meters connect" (public host / port / TLS / path) when the meters must use a
  different address than the server (e.g. server → broker inside Docker over TCP, meters → `wss://` through
  Cloudflare). *Test connection* tries the values in the form without saving them. The badge shows the live state.
- Saving sends the broker to every paired meter that supports MQTT; new meters get it while pairing (auto link).
- **Configure Meter → Connection** (admin / manager; meters with MQTT firmware): *Change Wi-Fi* (SSID typed by hand +
  password; the meter keeps the old Wi-Fi if the new one does not connect, and a Meter status notification tells the
  result) and *MQTT*: server broker / WebSocket only / own broker for this meter.
- **Configure Meter → Connection → Backup Wi-Fi**: a second network (another
  router, a phone hotspot). The meter tries main and backup in turn while it has no Wi-Fi, and on the backup it
  looks for the main network every 5 minutes and moves back when it is there. Saved without a test; *Remove*
  deletes it. A Meter status notification tells when the meter moves to the backup and back. It can also be set
  on the meter's own page (Settings → Wi-Fi).
- **Meter Info** shows *Link to server* (MQTT or WebSocket) and, on the backup network, "(backup)" behind the Wi-Fi name.
- The broker login alone is not enough to read as or control a meter: messages are signed with the meter's key
  (docs/protocol.md §7).

## Get Data Now: auto refresh

While the Info page is open and the meter is online, a fresh reading is requested when the last one is older than
about a minute, and the page updates as soon as it arrives. These readings are stored in Historical data like any
other, also with *Core data only*.

## UPS input

Firmware option (off by default; `UPS_ENABLE`, `PIN_UPS`, `UPS_ACTIVE_LEVEL` in config.h, also in the config.h
Generator): a signal from a UPS that tells "mains failed, running on the UPS". While it is active the meter shows
an **On UPS** badge, Historical Events gets an "On UPS power" entry (start, end, duration) and accounts with the
**UPS power** notification (Notification Options, on by default) are told when it starts and ends. It does not
switch the measured relays; use an AUX relay event for that.

## Configuration page layout

The Configuration page is split into tabs: **General**, **Limits & protection**, **Channels** (single-channel
meters: **Tare**), **AUX relays** (when the meter has them), **Data**, **Users** and **Connection**. One **Save**
bar at the bottom saves every tab at once; Connection has its own *Send to meter* buttons. The page remembers the
last tab, and a field the browser refuses opens its tab. A meter on firmware older than 1.2.3 shows a warning
that it must be updated.


## Firmware → Update Device I/O (hardware profile of an rbAmp meter)

Admin, and a manager for their own meters (a viewer gets 403). Reached from the Firmware page, next to **Generate
config.h**. Needs a multi-channel meter (`caps.hw_cfg`).
Protocol, rollback and rules: [protocol.md §12](protocol.md).

1. **Select meter**: the multi-channel meters the user manages.
2. **Status line**: Online / Offline and the profile state: *Compiled default* (nothing sent yet), *Waiting* (queued, e.g. offline),
   *Restart pending* with a countdown and **Cancel restart**, *Checking* (restarted, confirming), *Active* (v N), *Rolled back*
   (with the reason, e.g. `no_reply 0x51`), *Rejected* (the meter refused it). The page polls every 2.5 s.
3. **rbAmp boards**: one address (0x50–0x57) per module, board 1 first. **Relay boards**: type (MCP23017, XL9535 / TCA9535,
   PCF8574 / PCF8574A, ESP32 pins), address, outputs used, active high; the relay numbers of each row are shown.
   Relay boards are shown as **Board A [2C]**, **Board B [8C]** … (the number is the outputs used). The letter belongs
   to the board: **removing Board A leaves Board B as Board B** (its channels keep their relay); a new board takes the
   first free letter.
   **Channels**: rbAmp board, input 1–7, clamp (5 … 100 A or *Keep*), and the relay as **[Board A] [relay 2]** (or none);
   outputs no channel uses become AUX relays (listed under the table as "Board B relay 3").
4. **Scan Address**: the meter lists every I2C address that answers; rbAmp modules are confirmed, other addresses are labelled by
   range. The rows above then show *found / not found* badges. Needs the meter online.
5. **Update Clamp Model**: enabled when only clamp models differ from what the meter uses; applied at once, no restart.
   **Save & Apply**: enabled when anything else changed; restarts the meter after the delay (default 60 s, 10–600). Running
   sessions end (reason `hw_change`), relays go OFF. If a part does not answer, the meter rolls back by itself.
   A change in progress blocks both buttons. Errors (the rules of the protocol) are listed above the buttons; an AUX relay
   that the new profile removes must be cleared first.
6. **Give an rbAmp module a new address** (after a scan): connect only that module, pick its current and a free address, **Set
   address**. Refused while a session runs or if the new address is used.

**Generate config.h** has *Start from a meter* (any meter you manage, rbAmp or PZEM): the server asks the meter for its information in the background (the same as *Get meter info*; up to 5 s) and fills the **whole** form: the parts that are on (RTC, tamper, UPS, battery, DS18B20, SHT sensors, MQTT / WebSocket / mesh), the pins (I2C SDA / SCL, LED, ...), the defaults (read / send interval, LED brightness, hardware note) and, for an rbAmp meter, the boards, relay boards and channels it uses now (including changes sent from *Update Device I/O*). If the meter is offline or does not answer, the last information the server got is used (the message says when it was); with none, only the hardware profile / the form defaults are used. Meters on firmware older than 1.2.3 have no config.h data in their information. **Update Device I/O** has **[Download device config.h]**: the same data, made into the `config.h` file of the meter as it is now (a meter that never reported its information gives an error).
`config.h` counts relay boards by position (A, B, C … in order), so a gap left by a removed board is closed in the generated file (the page says so).


## Configuration → Tune (all meters, per channel)

Admin, and a manager for their own meters; the *Tune* tab of the configuration page . One block per channel: header `CHx – name · clamp rating · now A`, then the rows **Zero**, **Tare** and **Calibration** (not available yet). One block per channel on a multi-channel meter (each channel
has its own zero and tare); the specification is [protocol.md §13](protocol.md).

- **Zero** (sensor offset with *no load*): disconnect the load, **[Check sensor]**, read the result, **[Set zero]**. The meter then subtracts
  the offset from every reading, so the history, energy and limits are already corrected.
- **Tare** (a *connected* load that should count as 0): connect it, **[Check sensor]**, **[Set tare]**. The tare is the measured load minus
  the zero. Tared values are shown with the *Raw | Tared* switch, in the history, CSV (extra `…_tared` columns) and cost, and the meter
  uses them for its limits when *Use tared values for limits* is on.
- **Admin only:** the zero can be **typed in by hand** (A and W inputs, **Set zero by hand**; limits 0-400 A, 0-100000 W; marked `manual`). The server also keeps the
  **raw (before zero) values** of a channel that has a zero (30 days); the Info page's *Historical data* has an admin check box **Include raw (before zero)** for the
  CSV export (and the session CSV links): extra raw A / raw W columns, blank where no zero was set (protocol §13.4).
- **[Check sensor]** needs the meter online. It takes **at least 10 s (10 readings)**; the page shows "7 / 10 readings", then mean / min /
  max of current, power and voltage and either *Good: would set …* or why not: not stable, too few readings, a load seems to be connected
  (zero needs ≤ 1 A and ≤ 100 W), no load measured (tare), or the check is older than 10 minutes. **Set** is only enabled for a good check of
  the same kind. **[Clear]** removes the value. Every change raises the config version and is sent to the meter at once.
- Events *zero_set*, *tare_set* and *calibration_cleared* are recorded in the meter's event list. Calibration (known loads) is designed in
  protocol.md §13.7 and not implemented yet.

**[Check all sensors]** (top of the Tune tab): checks the sensors one by one (a modal lists each channel: waiting / checking / checked / failed), so no need to go to every channel. One check serves both: afterwards the modal offers **[Set Zero]** (loads disconnected) and **[Set Tare]** (the load connected); it shows *X/N sensors success for Set Zero / Set Tare* with the reason for each channel that was not set, and the new values are sent to the meter once. A check no longer expires: the block shows the date and time it was made (no "older than 10 minutes" message).

## Firmware list, Flash (OTA) and USB flash

*Firmware* page: **List of firmware** (checkbox, title, info, type, version, size, by, [Flash] [Info] [Edit]). Admin: **Add New Firmware**
(title, info, description, version, zip), Edit (text; optionally a new zip of the same firmware type), *Delete selected* (bulk). Manager: Info and
Flash only. The zip is the Arduino IDE export (`*.ino.bin`, bootloader, partitions, `boot_app0`, `flash_args`); the server reads type, version
and hardware from the tag inside the image and refuses a file without it. Needs `client_max_body_size` of about 80 MB on a reverse proxy.

**Flash** has two ways:
- **Over the air**: *Search & select meter*, then *Firmware Info* and *Meter Info* side by side (type, version, hardware, free update space,
  partition layout). Red verdicts block (offline, other type, other layout, too big, a firmware without OTA support = flash once by USB);
  warnings (older version, running session, relays off) need the check box. *Upload the Firmware to Meter* starts it; the page shows
  downloading / checking / restarting / done, or failed / rolled back (the meter went back to its old version).
  The meter shows **offline** while it downloads (it closes its server link); the progress bar comes from the server's own view of the download
  (the piece the meter asks for), so it moves even when the meter's events cannot get through. A weak link is fine: the meter downloads in 16 KB pieces
  and resumes after a break (protocol §14.3); a failure leaves the running firmware and its sessions untouched. Failure reasons: protocol §14.3 / §14.9
  (`low_mem` = restart the meter and try once more; `http_404` = start it again; `no_wifi` / `timeout` = the link was gone for 10 minutes).
  *Continue the session after a firmware update restart* (Configure → session, per channel in Independent mode, and in the bulk editor) keeps a running session
  across the update restart; without it the session ends (`restart`) when the new image is installed. A meter that is online only for a few minutes:
  use **Schedule Firmware Update** below.
- **[Schedule Firmware Update]** (under *Upload the Firmware to Meter*, same confirmation box): choose a date and time (display time zone, at least 5 minutes ahead, **OK**). The meter may be offline until then; at that time the server starts the same update as *Upload the Firmware to Meter* (a meter that is offline is tried again for an hour, then the schedule is *missed*). One pending update per meter.
- **Pending Update** (tab next to *By USB (browser)*): the meters that will update by themselves, with firmware and date / time, **Edit** (change date and time) and **Cancel**, and the last 20 finished ones (started / failed / missed / cancelled). Deleting a firmware cancels its schedules.
- **By USB (browser)**: Connect (port picker) → chip, MAC and flash size are read and checked → *Update* (keeps the settings) or *Erase all
  flash first* (type the device ID of the meter, or the chip MAC of a new board) → Flash with a progress bar and log. Works in Chrome / Edge /
  Opera on a computer over **https://** or `localhost`; otherwise the tab says why it is off. If the board does not enter download mode:
  hold BOOT, press RESET.

Notification **Meter restart** (on by default): hardware profile restart pending, firmware update restarting / updated / failed / rolled back.

## AUX relay events: up to 3 conditions (OR)

In *Configuration → AUX relays*, mode **Event** has one line "While **any** of these is true the relay is ON / OFF (otherwise the opposite)" and up to
**3 conditions** joined by **— OR —** (e.g. *No Wi-Fi* OR *Tamper* OR *Session ended*). *Add condition (OR)* shows the next line; untick a line to remove it.
Each condition has its own source, channel / sensor, comparison and value (hysteresis per condition). The meter evaluates them itself (also offline).
**Hysteresis:** a condition switches at its limit and releases a little further back, so the relay does not flap around the limit (Temperature 1 °C, Humidity 2 %RH, Current 0.1 A, Power 10 W, Energy 0.01 kWh, Battery 2 %). That is why an event relay can stay ON with a value just under its limit ("ON while Temperature T1 27.6 °C ≥ 28.0 °C" is on until the value reaches 27.0 °C). On the Info page an event rule with such a gap has a small **(i)** after its text: click it for "Built-in hysteresis 1 °C gap for Temperature" (one line per kind of value in the rule).
The Info page shows them as `Event: ON while No Wi-Fi OR Tamper OR the session is ended`.
**Another relay (mirror):** a condition source *Another relay (mirror)* with the line "When [Board A relay 2 · CH2 Kitchen] is [ON / OFF]": the relay follows (ON, or OFF with *the relay is OFF while any of these is true*) another relay of the meter, a channel's or another AUX relay. Example: *if Board A relay 2 is ON, this relay (AUX2) is OFF*. The relay itself is not in the list, and AUX relays cannot follow each other in a circle (the page says so). Shown on the Info page as `Event: OFF while Board A relay 2 (CH2 Kitchen) is ON`.

After **Save** (any tab) the page returns to the Configuration page (the same tab is reopened), not to the meter Info page.

**rbAmp modules found** (Update Device I/O): when the page opens (and with *Read now* / *Scan Address*) the meter scans the bus and sends, for every rbAmp it finds, its identity (variant UI1 … UI7 / I1 … I3, number of current inputs, voltage input, version, uptime, result valid / error) and one live reading: voltage and Hz, and A / W / PF of every input. The rbAmp board chips show the variant next to *found*. A found module that is not in the profile is marked *not in the profile*. (`res.modules` of the `i2c_scan` ack, protocol §12.)

## Disable a channel (multi-channel meters)

*Configuration → Channels*: the **Disable** box of a channel (admin / manager). Saved and sent like the other settings. The channel's session ends (independent mode; in shared mode the shared session continues and the channel is frozen), its relay is off, and it cannot be started or renewed. On the **Info** page every user who sees the meter gets a grey card with the badge **Disabled** and no ON / Renew buttons. Untick the box to enable it again (then press Renew to start a new session). This is separate from *Disable meter*.

## Notification options (per meter and per user)

Meter → *Notification Options*. Every account picks its own. Groups:
- **Limits**: Session renewed, Session ended, Exceeded kWh limit, *Remaining [X] % of the session kWh*, *Remaining [hh:mm] of the session*, Max amp (trip), Voltage out of range. On an **independent** multi-channel meter the first six can be limited to chosen channels (all channels picked = no limit).
- **Device Info**: Panel open, UPS power, *Battery percentage below [X] %*, *Temperature above [X] °C*, Sensor error, No voltage. Rows for hardware the meter does not report (tamper, UPS, battery, temperature sensor) are hidden.
- **Device Status**: Change of device status, Change of a channel in the device status (multi-channel; a channel disabled / enabled), Device restart (hardware change / firmware update), **Schedule Firmware Update** (scheduled / changed / cancelled / started / could not start / missed), *Device disconnected for [X] min*, Device reconnected.

The thresholds (remaining kWh / time, battery, temperature) are worked out on the server every 30 s from the meter's live state; each is sent **once** and armed again when the value recovers or the session changes. *Session ended* is not sent for the end that a Renew causes (that is *Session renewed*).

**No voltage** = the sensor module is detected and answers but there is no AC / DC to measure (rbAmp: voltage ~ 0 or "no result" after it had results; the module has its own 5 V supply). **Sensor error** = the meter cannot talk to the sensor or does not detect it (also a module error flag, garbled replies). The rbAmp is found and read by real data (product ID, readings), so neither depends on an ACK on the I2C bus; relay boards are checked by reading their direction registers back.

## Historical data: several channels and their total (multi-channel meters)

On the Info page the **Channels** button of *Historical data* opens a list with a box per channel, *All* / *Clear* and three exclusive options: **Just selected channels** (default), **Total with selected channels** and **Total of selected channels only** (the total without the individual lines). Pick any number of channels: the chart draws one line (or bar group) per channel for the chosen series (power, current, voltage, energy) and, with a total option, a thick black **Total** line (current, power and energy added up per time; voltage is the meter's one voltage). The statistics under the chart become a table with a row per channel and one for the total (power / current min · avg · max, energy). Tared view applies per channel before the total is added. A viewer only sees the channels they are allowed to see. *Export CSV* is unchanged (every channel side by side). Request: `GET /meters/<id>/history?ch=0,1,3&total=1` (the "only" option is applied in the browser).

**Gaps:** where there are no readings (the meter was offline) the graph shows a gap: the time axis gets the width of the missing time and the line is not drawn across it (a reading interval more than 2.5 times the usual one counts as a gap; the width is capped at 300 points per gap).

## Schedule Next Session and the voltage default

*Configuration*: a **Schedule Next Session** switch under the session settings of **every** kind of meter: a single-channel meter and Shared mode (under *Auto renew*, for the whole meter) and every channel in Independent mode (*Channels*). ON shows a second set of fields (Max A, kWh limit + action, session time limit, Auto renew) that **replace the current ones at a set time**, and a countdown ("Starts in 2d 03:12:05"). Shared mode has no Max A in the schedule (that is per channel). *This will be set on*: **Next DD:HH:MM** (from the moment you press Save), **On** a calendar date and time (display time zone), or **When the previous session ended** (no time: the values replace the current ones as soon as the running session ends by its time limit, kWh limit or End; Renew also takes them over; needs meter firmware 1.2.11; the page shows "Waits for the session to end"). The time must be **at least 5 minutes ahead** when you press **Save** (the panel has its own Save; it does not wait for the page's Save). What happens at that time: the running session ends, the new values replace the old ones and, with **Auto renew** ticked, a new session starts on them; without it the session stays ended until it is renewed. Then the schedule is cleared ("Future: not set"). Switch OFF = the current settings go on as usual (the schedule is removed). The Info page shows "New session settings on …". A normal Save of the Configuration keeps the schedule.

**Works offline.** The schedule is sent to the meter inside its configuration and **the meter carries it out on its own clock** (docs/protocol.md §3 `next`), so it happens on time even when the meter has no connection (it needs a valid clock: NTP before it went offline, or an RTC). The sessions and events it creates are buffered and reach the server when the meter is back; the server then takes the new values over (event `next_session`) and clears the schedule. If you switch the schedule OFF while the meter is offline, the meter learns it at the next connection (if the time came earlier, it ran it and the server then puts the meter back to the server's settings).

## Session time limit: days of the week

Besides *None*, *Duration* and *Every day at HH:MM* the session time limit has **Days of the week**: tick the days and give each its **own time** (*All days* ticks every day; times stay independent). The session ends at the next ticked day and time after it started (Auto renew starts the next one). Available in Configuration (single channel / Shared / per channel), Bulk Configuration and Schedule Next Session. Times are in the display time zone; the server sends them to the meter as UTC minutes of the week (`sess.wk`).

*Configuration → Limits → Operating Voltage Range*: **Set to Default** fills the range for Malaysia (230 V, +10 % / −6 %); AC meters only.

### Selection and offline cards
- Selected rows of **Historical Events**, **Sessions** and **Meter Info** (and the Notifications list) are highlighted; a **channel card** selected for *Renew / End selected* gets a blue outline.
- **Dashboard:** the card of an offline meter is grey (the numbers are the last data, not live; *Last seen* stays readable). The **retry** button before the power value is *Get Data Now*: it asks the meter for a reading and refreshes the card; an offline meter answers "offline" and the card is just refreshed.

