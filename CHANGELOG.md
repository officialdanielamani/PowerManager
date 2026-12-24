# Changelog

Server and firmware share the version number (1.2.16); the server needs firmware 1.2.12 or newer.

## 1.2.16

- **Server UI:** selected rows of Historical Events, Sessions, Meter Info (and the Notifications list) are highlighted; a selected channel card has a blue outline. Dashboard: the card of an offline meter is grey and has a retry button (*Get Data Now*) before the power value. Settings: *My notifications* moved from Account to **Notifications** (visible to every user) and renamed **Web Notification**, with a switch for browser notifications in this browser (permission asked once; new notifications pop up while a PowerManager tab is open). Server only.
- **Server UI (Firmware):** on the flash page click a short SHA-256 (Firmware Info and Meter Info) to show all of it, click again to shorten. The Firmware Info page shows both numbers: *SHA-256 (image)* (the one a meter reports as running, the one to compare with Meter Info) and *SHA-256 (file)* (of the whole .bin, used to check the download); they are different by design.
- **Server UI:** the Wi-Fi symbol with the signal strength now also shows next to the meter name on the Notification Options and Configuration pages; the Custom date range of Historical data sits right after the time buttons; *Reset Option* has a red and *Save Option* a green outline; the name given to an AUX relay (Configuration -> AUX relays) is shown in the Relays pick list and the relay graph (e.g. *Board B relay 3 · AUX5 Fan*).

- **Firmware (both): fixed a false soft-watchdog restart.** The check "a task has not reported for 3 min / 1 min" used an unsigned subtraction; when the net or web task reported a few microseconds after the check read the clock, the result was about 4.29 billion ms and a healthy meter restarted itself (seen as *Soft watchdog: task net stuck for 4294967 s*, roughly every few hours). Not caused by Wi-Fi. Fixed with a signed difference and a second look before the restart. Every firmware before this one can do it: the unexplained single restarts shown as plain "restart" (boot number + 1 between two Get Meter Info) were most likely this.

- **Firmware (both): the offline buffer keeps the newest data.** When the flash is nearly full (a meter offline for days) the oldest readings are first *thinned* to one per 15 minutes (events stay; the kWh counters make this lose resolution, not energy) and only when nothing is left to thin the oldest files are deleted; before, the newest readings were lost once the flash was full. The network task does it in small steps (`outbox::maintain()`), the newest 10 files are never touched. Host test extended.
- **DRDY option greyed out when there is no DRDY signal.** Firmware (rbAmp): counts the falling edges on the DRDY pin and reports `drdy_live` in the state (3+ edges a second = a wired rbAmp). Server: *Configuration → General → Data*: the DRDY button is greyed out (with the reason) when the meter has no DRDY pin or reports no signal; a meter already in DRDY mode keeps it selectable so it can be switched back, with a warning. A form that forces DRDY on such a meter is saved as Normal mode. Older firmware (no `drdy_live`): unchanged.
- **Server (cleanup):** duplicate helpers merged: one `settings.parse_hhmm()` (was `_hhmm` in `devconfig.py` and `auxcfg.py`), one `PM.dur()` for durations in the browser (was three copies; the history statistics now read *1 h 2 min 5 sec* like the other pages) and the history repair panel uses `PM.esc`.
- **Firmware (both): LED yellow / red.** A meter with an exceeded quota or ended session (yellow blink) that is also not online (Wi-Fi connecting, not paired, offline) now alternates yellow and red once a second; before, the yellow hid the offline state.
- **Last reset shows how long the meter had run.** A crash, watchdog, brownout or soft-watchdog restart in *Last reset* now ends with the uptime of the run that failed in words (*[up 6 h 12 min (22320 s), heap min …]*, *Soft watchdog: task net stuck for 181 s, the meter restarted itself [up 3 h 4 min (11040 s)]*), so "crashes after about 6 hours" is visible at a glance. New info field `prev_up` (firmware, both sketches): how long the run before this boot lasted, for *every* restart (a plain restart, a firmware update, a reboot command too); unknown after a power-on (the RTC memory is lost). Get Meter Info shows *Previous run lasted* and the Meter Info log lists it under Last reset (and in the CSV). The uptime is now read from the 64-bit timer (`sys::uptimeS()`): `uptime`, `hello.up` and the reading time stamps of a meter without a clock no longer start again at 0 after 49.7 days.
- **Server fix: `boot_reset` and `reset_kept` were dropped.** The server kept only a fixed list of the fields of Get Meter Info and it did not contain the two fields of firmware 1.2.16, so *This boot* and *(kept from an earlier boot)* never showed and the restart cause was decided from the kept error instead of this boot's reason. Both (and `prev_up`) are kept now.
- **Firmware (both): the same mistake searched for everywhere.** All ~110 places (both sketches) that subtracted a `millis()` stamp (`millis() - x`, `now - x`) now use `msSince()` (`src/elapsed.h`), which counts a stamp written a moment after the clock was read as 0 ms instead of ~49 days. The real risks were the same kind as the soft-watchdog bug: *Offline for N min -> relays off* (stamp written by the network task, read by the control task), a mesh link counted as lost, session start time / duration, the "sent / ack N s ago" values of Get Meter Info. The web login lock-out (1 minute after 5 wrong passwords) is now a flag, because `millis() < lockedUntil` is wrong after 49.7 days of uptime. Host test `elapsed_test` added.

- **Firmware (both): "Last reset" keeps an error.** A crash, watchdog or brownout stays in Get Meter Info → Last reset across normal restarts until a new error replaces it or the server clears it (new command `clear_reset`); *This boot* shows the reason of the latest boot (`boot_reset`). A kept error starts with the boot number of the run that failed (*LR:250 CRASH (task watchdog) [...]*; *Boot #* of Get Meter Info is the current boot). A restart the server asked for says so: *Firmware update (admin 2026-12-21 14:02)*, *Get reboot server (admin …)*; after the clear: *Clear by server (admin …)*. The server sends who and when (`note`) with the reboot, firmware update and clear commands.
- **Safety (server):** a scheduled firmware update whose time is more than an hour past (the server was down, e.g. during a docker update) is marked *missed* and never started late; a hardware profile that restarts the meter and waited more than a day for an offline meter is cancelled instead of restarting it when it returns; a hardware-profile restart is noted for the *Restart cause* line.
- A restart the meter chooses itself because a task is stuck (soft watchdog, e.g. the network task blocked on a bad Wi-Fi link) is kept in Last reset too (*Soft watchdog: task net stuck for 183 s ...*); the reset reason alone is only "restart".
- **Debug Mode:** button **Clear Last reset** saves the Get Meter Info first (source "Before clear", with who and when), then clears the error on the meter.

## 1.2.15

- **Meter Configuration → General** is in three sections: Meter Information, Data Option (Direction, Pricing & Currency, read / send, Core data) and Debug Mode.
- **Direction** replaces the "Positive watt only" checkbox: Positive watt only (default) / Positive & negative as positive / No change value / Bi-directional (greyed out, later). Server side: the meter sends the readings as measured.
- Configuration tab **Data** is now **Storage** (the Data Option section of General is unchanged). Direction help is a list. New option **Wrong-way clamp** (default off; minimum power / current / time are settable, with a Reset button): the "clamp reversed?" warning is only active when it is ticked.
- **Historical data:** a period without readings (meter offline) is a visible gap, no line across it. Channel selection: three exclusive options (Just selected channels / Total with selected channels / Total of selected channels only). Server only.
- **Restart cause** in the saved Get Meter Info (Meter Info tab, details, CSV): a "restart" is marked as asked by the server (Reboot command / firmware update, by whom and when) or "not asked by the server". Server only.
- **Debug Mode:** *Save Get Meter Info on [hh:mm] every [Mon … Sun]* (scheduled save, source "Scheduled").
- **Debug Mode** (Meter Configuration → General, server only): save "Get Meter Info" every N seconds / minutes / hours (30 s - 1 day) and / or N seconds after a reconnect (1 - 1800 s), with
  retries (0 - 10 times, 10 - 900 s apart) and a "Get Meter Info failed" entry when the meter never answers; **[Save the Get Meter Info Now]**. The saved entries are in the new
  Info page tab **Meter Info** (filter, sort, multiple select, details, download JSON / CSV, delete). New table `InfoLog`. Configuration → Storage: **Automatically delete Get Meter Info Data more than N days** (default off, 120 days).
- **Historical Events** have a **Historical** button like the Sessions.
- **Historical data time buttons:** a gear sets five buttons ("duration past of" days / hours / minutes / seconds; default 1 Hour, 1 Day, 1 Week, 30 Days, one off). Server only.

- **Historical data:** a relay line is not drawn where its state is not known (before its first relay log entry, e.g. while the meter ran an older firmware); it showed as OFF before. Server only.

- **Meter page:** the [Relays] picker (which relays the relay graph and the relay log show) is also there, kept in the browser at once. Server only.

- **Info page, AUX event rules:** an (i) after the rule text explains the built-in hysteresis ("Built-in hysteresis 1 °C gap for Temperature"), so an event relay that stays ON just under its limit is not mistaken for a fault. Server only.

- **Update no longer ends a running session with "Mode changed" (rbAmp).** When a firmware update changes the layout of the stored configuration, the meter
  booted with default settings, which are Shared mode, and the server's configuration (Independent) then arrived as a "mode change" that ended the running
  sessions. The meter now reads the Shared / Independent mode from the old stored configuration even when it cannot read the rest, so it comes up in the
  right mode and the sessions kept with "Continue the session after a firmware update restart" go on. It works for the update to 1.2.15 itself (the new
  firmware does the reading). Sessions of channels without that option still end at an update, as before.

## 1.2.14

- **Historical data toolbar** (server only). Full View is in three rows (Back / name / channels / range / Reset / Save / Export CSV / Delete / Repair; Pick points / Overlay / **Relays** / Colours / Show-hide / Download Graph; graph buttons). New graphs **Relay (Channel)** and **Relay (AUX)** (step lane per relay, ON time and changes per relay); **Relays** picks which relays the graph, overlay and relay log show. Delete / Repair data moved from the Meter page to the Full View. The Meter page shows only the graph buttons chosen with its small gear (Shortcut option, kept at once; default Power, Current, Voltage).

- **Relay log.** Every real change of a relay output is sent as a short event `rl` (relay number, ON / OFF, reason number, an optional text of at most 27
  characters with the numbers behind the reason, about 75 bytes) and kept by the server in the new table `RelayLog`: channel relays (user, schedule,
  kWh limit, trip, session time, voltage / temperature / sensor / tamper / offline blocks, restart) and AUX relays (manual, schedule window, event rule
  with the value and the limit: "T1 32.3C >= 30.0C"). Labels as in Update Device I/O ("Board A relay 2 · CH2 Kitchen"). After a restart one entry says
  "all relays off", then the relays that come back on. Meters send it while offline too (buffered with their own time). Shown as a table in Historical
  data, as a step line per relay in the new **Overlay** of the Full View (any combination with power, current, temperature, Wi-Fi ...), and merged into the
  readings CSV (one state column per relay + "Relay changes"). Same retention as the raw readings. Replaces the event `aux_relay`. Meters below 1.2.14 do not send it.

## 1.2.13

- **Firmware: no more crash loop after a long time offline.** A 12-channel meter that had been without Wi-Fi for hours came back with
  "CRASH (task watchdog) - SAFE MODE" and restarted every few seconds. The offline buffer (`outbox.cpp`) read ALL its files again for
  every acknowledgement and every send round (a backlog of 3000 readings = about 1.6 MB read per round, and 3 times that when the
  acknowledged number was ahead), which kept the network task from letting other tasks run for more than the 5 s watchdog allows.
  Now the buffer keeps the smallest / largest number and the item count of each file in RAM: an acknowledgement or a send round reads
  at most the one file at the border (about 20 times less in the host test: 83 KB instead of 1.6 MB per round); the one full read at
  start-up (and the border file) gives other tasks a turn every 16 lines. Nothing changes in the files or in what is sent.
  Host test: a 3000-item backlog drains in order, a count after a restart, numbers far ahead of the backlog.

## 1.2.12

- **Server: only firmware 1.2.12 and newer is supported.** The version gates of older releases are gone (Schedule Next Session "when the
  previous session ended" 1.2.11, merging sessions 1.2.5, "Auto" of an AUX relay 1.2.4, the hint texts). A meter below 1.2.12 is shown as
  "update needed". The OTA download now requires `Range` (206); a request without it gets 416.
- **Server: Wi-Fi signal in Historical data.** New table `WifiSample` (one sample a minute from `wf`), chart button "Wi-Fi signal (dBm)"
  (average, strongest, weakest) and a min / max / avg figure; kept and deleted like the raw readings.
- **Server: Get meter info** wraps long values (SHA-256, clamp list) inside the dialog and scrolls; no sideways overflow on a phone.
  `app.js` / `app.css` get a version from their file date, so a browser never shows an old copy.
- **Server: Historical data** has `[Full View]` and `[Download Graph]` before Export CSV and `[Reset Option]` `[Save Option]` after the channel option (saved in the browser).
  The Full View page shows only the card, bigger, with a colour per line, show / hide of each card and table column, and a two-point picker
  (min, max, average, change and duration between A and B). `app.js` lost its chart code to `static/js/history.js`; html2canvas 1.4.1 added to `static/vendor`.
- **Server: the menu (sidebar) can be hidden** on a wide screen (button next to the name; a bar with the menu button comes back; the choice is saved in the
  browser). The Historical data page starts without it and does not change the saved choice.
- **Server: delete an archive.** The archive of a hardware change (`<ID>~n`) has an admin button "Delete this archive": all its history
  goes, the live meter is another record and is not touched (the archive is not connected, nothing is sent to any meter).
- **Server: notifications of a meter the account cannot see** (access lost since: owner changed, link removed) are no longer listed or counted,
  and the meter name is not offered in the filter. New notifications were already only made for accounts that can view the meter.
- **Settings memory (NVS) relief, so an OTA update always finds room.** The relay configuration (6.4 KB, about 200 NVS entries) and the
  relay states now live in LittleFS (`/aux.cfg`, `/aux.want`). On the first boot the values of an older firmware are carried over and
  the NVS entries are freed; if the file cannot be written, NVS is left as it was and the next boot tries again. Also removed: keys that
  no firmware writes any more (`s_sid`, `s_start`, ... `auxm`). Cause of the failed update of a 12-channel meter ("nvs" at 100 %): the
  usable NVS (504 entries, one of five pages is always kept free) was full, so the rollback note could not be written.
  Wi-Fi (main and backup) and everything else stay in NVS. Host test: file round trip, carry-over from NVS, failing writes.

## 1.2.11

- **Schedule Next Session: "When the previous session ended"** (both firmwares + server): the scheduled limits and session details take over as soon as the running session ends by its time limit, a kWh limit with *End*, End or Renew; no time needed. `next.on_end`, `at` = id. Refused for meters below 1.2.11. The configuration blob layout changed (RBAmp 108, PZEM 10): the first start after the update uses defaults until the server sends the configuration again.
- **Online symbol**: Wi-Fi symbol with signal bars and dBm instead of the green dot (`wf` in `hello` and `tel`).
- Admin button **Renumber sessions** (Sessions tab): closes the gaps left by deleted sessions (1,2,5,6,7,10 -> 1-6, next 7); a running session keeps its number. Display layer only (`SessionRenumber`), the meter's counter is untouched.
- Notifications: two clean-up options per user (unread older than N days, default 120; read older than N days, default 7), filter (read/unread, meter, type) and sort saved per user (new `UserPref` table).
- Sessions list: click a column title to sort ascending / descending / default (running first, then session number, newest on top).
- Tune → Zero: the admin "set the zero by hand" fields are hidden behind a switch and are no longer part of the settings form, so a value that came from the automatic check can no longer block Save with a range/step error (any number is accepted, the server still checks the range).
- `app.js` is loaded with the version in its URL, so a browser never keeps an old copy (Renew all / End all confirmations did not show with a cached older script).

## 1.2.10 (server and firmware)

Audit of the firmware update path (the only way to reach a remote meter) and of the memory use:
- **A send batch no longer copies up to 50 readings (about 50 KB of the internal heap for 12 channels) before cutting the message to 8 KB**: the batch stops at the 8 KB budget. This transient was the likely cause of the low heap (lowest 14 KB) seen on the 12-channel meter. The RAM queue of readings is 32 KB (was 64 KB).
- **Update download: the connection is always closed again** (a reused TLS connection stayed open after a failed update and kept about 40 KB of heap); the download task starts only after the server link is closed (its buffers are free then); the time to confirm a new firmware is 10 minutes (was 2): a weak link needs time to reach the server, and a rollback to the old firmware cost another update.
- **Update: the rollback note is written and checked before the new image becomes the boot slot**, a note whose image never became the boot slot is dropped, and a full settings memory fails the update (`nvs`) instead of installing without a rollback guard.
- **Server: events of an earlier update attempt no longer end the next attempt** (a meter on a weak link delivers its events late, behind its backlog: the "failed" of attempt 1 turned attempt 2 into "failed" and its download got 404).
- Server: gunicorn keeps connections 15 s (a firmware download reuses one connection: no new TLS handshake per piece).
- Start-up stack of the main task 12 KB (was 16 KB, which costs internal heap); `stack_check.sh` also measures the deepest call chain of `setup()` / `loop()`.
- Tests: the offline buffer and the update state machine (trial boot, confirm, rollback, crash loop) run on the PC (`host_tests.sh`).
- Docs: how power, voltage and energy are measured per board (multichannel.md).

## 1.2.9 (server and firmware)

- Firmware update for a weak connection: the meter downloads in 16 KB pieces (HTTP Range, one reused connection) and resumes at the
  same byte after a break or a Wi-Fi drop (waits 2-16 s between tries, gives up only after 10 minutes without progress). The server
  supports Range and shows the progress itself.
- Firmware update on a meter with little memory: before the download every reading kept in RAM goes to flash, the server connection
  stays closed, and a TLS connection is only tried once about 52 KB of heap and an 18 KB block are free (it waits for them, up to
  60 s, and again before each retry). While the update runs, new readings and events go straight to flash (sessions, limits and
  voltage guards keep running as usual). A connection that fails for want of memory is reported as `low_mem`, not `net_1`.

## 1.2.8 (server and firmware)

- **Clearer confirmations for Renew / End on several channels**: *Renew all* / *End all* say how many channels they hit, and *Renew selected* / *End selected* with more than one channel list the channels and what happens (sessions end, relays stay off until renewed).

- **Raw (pre-zero) data and a zero typed in by hand, admin only**: for a channel that has a zero, the meter sends the reading as the sensor gave it (`ra`, `rw`) next to the corrected one; the server keeps it for 30 days (new table `RawMeasurement`, created automatically) and an admin ticks **Include raw (before zero)** next to *Export CSV* in Historical data (also used by the per-session CSV links) and gets extra columns with the raw A and W of every channel beside the normal ones (blank where no zero was set). The separate download `/calibration/raw.csv` stays for admins. Admins can also enter a zero (A and W) by hand there (*Set zero by hand*); it is sent to the meter like a measured zero. Managers cannot do either. rbAmp meters (the PZEM firmware has no zero).

- **A failed firmware update changes nothing**: sessions end (or continue, per channel) and the relays go off only after the new firmware is downloaded and checked, right before the restart. Before, they ended when the update *started*, so a failed download (e.g. `net_1`) left the sessions ended and the loads off. "Continue after update" now also works on the PZEM meter.

- **Continue the session after a firmware update restart** (Configure → each channel, and the shared session): with it on, the running session is not ended by the update restart; it continues after the meter is back with its kWh used so far and its time (the clock keeps counting while the meter restarts; energy used during the restart itself is not measured). Off (default): as before, the session ends and, with Auto renew, a new one starts. rbAmp meters only. The settings store layout changed (the server sends the config again after the update).
- `firmware/tools/stack_check.sh` (also in CI): fails when a function needs a stack frame above 4 KB, to catch a boot crash like the stack overflow fixed above before it reaches a meter.

- **Backlog is sent faster**: with 30 or more readings waiting, the meter does not wait for the next "send every" time; it starts sending at once (checked every 5 s) and goes on batch after batch until the queue is empty. Less memory used, data arrives sooner. (`OUTBOX_FAST_ITEMS`, `OUTBOX_FAST_EVERY_MS` in config.h, optional.)

- **Firmware crash loop at start-up fixed** ("Stack canary watchpoint triggered (loopTask)"): the AUX relay start-up built a 6.4 KB temporary on the 8 KB start-up stack; now reset in place, and the start-up stack is 12 KB. Both firmwares were built here (arduino-cli, esp32 core 3.3.5) and no function uses more than 1 KB of stack any more.

- **Fix: a meter that stopped sending data ("Waiting to send N", "sent 0 batches", Latest data frozen).** The meter keeps the highest number the server acknowledged. When that number is ahead of the numbers of the new items (the counter fell behind it), the new items were taken as already sent: they stayed in the queue, were never sent, and the queue showed N waiting forever while sensors, sessions and commands kept working. Now the meter never gives out a number at or below the acknowledged one (checked at every start), drops items that are already acknowledged instead of waiting on them, and Get meter info shows "acknowledged up to" and "next number after". Both firmwares. **A meter in this state needs one update to 1.2.8** (over the air works); the items stuck in its queue are dropped, new readings flow again.

- Get meter info shows "Settings memory (NVS)": entries used / free. A full settings store makes writes fail silently (counters and settings are not saved).

## 1.2.7 (server and firmware)

- Get meter info shows "Sending": how many batches the meter sent and got acknowledged, the sequence numbers of the last batch and the last acknowledgement, and the oldest item still waiting (event or readings, its size). It shows a stuck queue from the meter's side. Both firmwares; the server also keeps the firmware SHA-256 and update state of the info.

## 1.2.6 (server and firmware)

The firmware-update work below (stuck meters, SHA-256, update closes the server connection, retries) ships as 1.2.6, so a new build can be told from the 1.2.5 builds by its version.

## 1.2.5 (server and firmware)

- **Merge sessions (admin, server):** on a multi-channel meter in independent mode, a running session can be merged into the previous session of its channel (Sessions tab, "Merge"). It then starts when the earlier one started, adds its kWh and keeps its own limit and end time; the meter counts the earlier kWh into its limit (so the relay goes off when the sum reaches it, the energy counter does not change). The meter's own session numbers go on; the server shows later ones one lower, so the freed number is used again. Needs meter firmware 1.2.5 (`add_energy` accepts a session credit with no counter change).
- rbAmp: each channel reports the voltage and frequency of its own board (before, all channels got the first board's values). Historical data: with several channels selected, Voltage and Frequency show one line per board (channels of the same board share a line), with min/avg/max per line. Needs the 1.2.5 firmware for per-board values.
- Server: one telemetry item or event that fails to store (or a side effect of an event that raises an error) no longer blocks the meter's whole queue: it is logged and skipped, the rest is stored and acknowledged. Before, such an item made the meter send the same batch again and again (data stuck, "pending data").
- Firmware SHA-256: the meter reports the SHA-256 of the firmware it runs (Get meter info, hello); the Firmware page shows it next to the SHA-256 of the file and says whether they are the same. Both firmwares.
- **Firmware update no longer depends on the meter's events (server):** the update job follows the download itself (downloading, then verifying when the whole file was sent) and is marked done when the meter reconnects running the new version (and the same SHA-256 as the file). A job that has not moved for 90 s is replaced when you start the update again, so a stuck meter queue no longer blocks "Update".
- Get meter info shows the firmware-update phase and failure reason of the meter ("Firmware update"), which works even when its event queue is stuck. The Firmware page says when a job got no download from the meter for 45 s. Both firmwares.
- A firmware update whose meter says hello again without ever asking for the file (it restarted on the command) is sent the command again right away (the freshest memory), up to 3 more times, then marked failed. A job stuck in "verifying"/"restarting" with no sign of life for 3 minutes can be replaced by a new update too (it blocked "Update" before).
- Server: a message from a meter that is not valid JSON (cut off, or nan/inf written as text) was dropped without a trace, so the meter sent it again forever. It is now logged (warning, once a minute) and read as far as possible: non-finite numbers become null, a cut-off telemetry message keeps its complete items.
- Firmware (both): while a firmware update runs, the meter closes its server connection and sends nothing else, so the download has the memory and the network to itself (before, two secure connections ran at once on a meter with little free memory). The meter shows offline for that time; the server follows the update from the download itself. The connection comes back after a failed update or the restart.
- Server: right after a meter accepts an update command the server closes its connection, so a meter on an older firmware (which keeps the connection while it downloads) has the memory for the download too. The meter reconnects by itself.
- Server log: once a minute per meter, one line about the telemetry that arrives (items, seq range, time range, newest reading, last_seq), to see what a meter with stuck data really sends.
- Firmware page: the "SHA-256 (running)" of the meter is the digest of the app image (what the meter reads from its own flash), not the SHA-256 of the .bin file, so they were never equal and the page always said "differs". The server now reads the image digest from the uploaded file and compares that; the update job also uses it.
- A firmware update to the same version number as the meter already runs is only called "done" when the meter reports the SHA-256 of the new file; otherwise it is marked failed ("cannot confirm" / "still the old build").
- A message of readings is kept to about 8 KB (was up to ~30 KB with 12 channels): smaller frames for the heap, TLS buffers and proxies. Both firmwares.
- A firmware update (or a hardware profile change) restart ended the sessions and left them ended, so the channels stayed off until Renew. With Auto renew on, a new session now starts right after the restart (both firmwares).
- Changing a daily/weekly session reset time no longer ends the running session at once when the new time has already passed today (both firmwares); the new time counts from the change.
- Meter Configuration -> Connection: "Offline event" delay per meter (short drops make no Offline event).
- Server UI: relay toggles with meter confirmation, AUX Auto button styles, Renew/End selected channels, Sessions filters, mobile fixes.

## 1.2.4 (server and firmware)

Meters on 1.2.3 still work (`MIN_FW` stays 1.2.3). The release collects the fixes made after 1.2.3 (see the entries under 1.2.3 below for the details):
AUX relay event "mirror another relay", device model vocabulary, container hardening and security fixes, kWh overflow protection (server scrub and repair, rbAmp plausibility checks) and rbAmp median-of-three reads. Flash the rbAmp meter to get the read protection.

Both firmwares: changing a daily/weekly session reset time no longer ends the running session at once when the new time has already passed today; the session goes on and the new time counts from the change (tomorrow at the earliest). Raising a kWh limit already continued a held session.

Server UI (server only, no flashing needed):
- Relay ON/OFF buttons are now one toggle per channel/AUX. It stays at the new position only when the meter confirms; without a confirmation within 12 s it goes back and a notice shows. The ON/OFF text is the last confirmed state.
- AUX "Auto" button: outline while overridden, solid in auto mode.
- Channel checkboxes: "Renew all"/"End all" become "Renew selected"/"End selected".
- Sessions tab filters (channel, state, reason, start/end, duration, kWh); select-all ignores hidden rows.
- Mobile: the Info page no longer scrolls sideways.
- Meter Configuration -> Connection: "Only set the Offline event if the meter cannot be reached for N seconds" (per meter, 0 = every drop). Short drops make no Offline event or notification, in both directions (server lost the meter, meter lost the server).

- **Repair data (Historical data → Repair data…, admin only: other accounts do not see the button and the server refuses their requests):** pick a channel and a time range (default all time, or last hour / day / week / month / custom; a range with more than 3 million readings has to be done in parts), press **Scan** to see what is wrong, then **Repair**. (1) A reading above a limit loses **only those values of that one reading** (current / power: current, power and PF go; voltage: only the voltage), nothing else and no session. The limits are suggested from the clamp rating of the channel (current above 125 % of it, power above 260 V × rating × 125 %, voltage above 300 V / 400 V DC); the admin can change them (empty = that check is off) and **Reset** brings the suggested values back. It repairs the selected meter and channel only. (2) Where the kWh counter went to garbage and the meter started again at 0, the energy of that stretch is worked out from the power readings (power × time, an estimate) and the later counter values are shifted so the line is continuous; the hourly / daily summaries of the touched hours are rebuilt. The same check now also runs when a reading arrives: a current far above the clamp rating is stored as no value (for that reading only). Not undoable: make a backup first.
- **rbAmp: a corrupted kWh counter is given back by the server; the session keeps its kWh.** In RAM the counter is checked after every energy step (a value that is not plausible is replaced by the last good one), so it cannot jump to garbage while the meter runs; nothing extra is written to flash. The server remembers the last good counter and session usage of every channel. When a meter sends a garbage counter and then starts again at 0 (its boot repair), the server sends command `add_energy` `{"ch", "e", "used"}`: the meter adds `e` to the channel counter and gives the session its usage back (`used`, independent mode), so a session on 2.2 of 2.5 kWh continues from 2.2 instead of 0 and a kWh quota is not over-supplied. It adds, so what the meter counted since the reset stays. The server keeps the restore on its list until the meter confirms it and sends it again after a minute if the answer is missing (up to 10 times); the command carries an id (`rid`) and the meter remembers the last id it applied per channel (one small flash write per restore), so a repeat is never added twice. Needs firmware 1.2.4 (older meters ignore the unknown command: the session starts again at 0 there).
- **rbAmp: a board without voltage is detected** (loose or cut voltage wire on board 2, 3 ...; the boards share one supply). Before, one such board made the whole meter report 0 V / 0 W and discard the energy period of all boards. Now only that board's channels are affected: they send **no values** (a gap in the history, no made-up zeros) and add no kWh, the other boards keep measuring, voltage / frequency come from the first board that has them. After 5 s the meter sends event `board_fault` (`lost` mask); the server opens an incident "Board without voltage" (badge on the meter), sends a notification (type *Board without voltage*, on by default) and closes it when the voltage is back. A board that measures less than 80 % of the voltage of the others counts as faulty too. Config: `BOARD_FAULT_MS`, `BOARD_VOLT_MIN_RATIO`. Not tested on real hardware: it relies on the module reporting "no result" when it has no voltage.
- **Historical data: Frequency and Power factor** are now buttons of the chart and have min / avg / max in the stats (they were only in the CSV). Frequency is one value for the meter (the first channel's); power factor is per channel. Roll-ups (hourly / daily) keep the average only.
- **AUX "Auto" button:** an automated AUX relay with "Enable override" ticked gets an **Auto** button next to ON / OFF (server meter Info page and the meter's own AP / LAN page). It ends the manual override at once and the relay follows its schedule / event again (command `aux` with `"auto":true`). The button is not shown when override is not enabled for that relay; it is greyed out while the relay is not overridden.
- **Crash report on the meter info page:** after a crash, the "Last reset" line also shows where each task was (uptime, lowest free heap, loop / net / web / control / led step), so the cause can be found without a serial cable.

## 1.2.3 (server and firmware)

Firmware and server 1.2.3 (everything below was developed as 1.1.0 / 1.2.0 and is released as 1.2.3).

- **Clean-up:** `MIN_FW` is 1.2.3; the database upgrade module (`migrations.py`) and the old `/meters/<id>/calibration` address are gone (the system is experimental: a database of an older version needs a fresh `instance/` folder). Documentation brought up to date (`docs/handover.md`: what is built and what is not, OTA is implemented).
- **Breaking, old support removed on both sides:** the server works with firmware **1.2.3 or newer** (`MIN_FW`); the meters read no
  older stored settings (config blobs rbAmp 106 / PZEM 8: they take the configuration from the server again). Removed: the
  single AUX `event` form (only `events` + `ev_on`), the `rdy` / `notify_disconnected_min` spellings, the `end` flag of the `quota`
  event, the server-side execution of Schedule Next Session (the meter does it), the `caps.next` flag, database upgrades (`migrations.py`), the unused `tare_a` / `tare_w` columns and their migration. The system is experimental: a database from an older version may need a fresh `instance/` folder.
- **Zero / Tare sensor check:** readings below 0 (noise with no load) count as 0, and the allowed spread of the current depends on the clamp (0.1 A up to 30 A ...), so a no-load check of a 30 A clamp no longer fails as "not stable".
- **Hardware settings:** no more "Hardware profile vN" in the pages and notifications. A meter that reports it runs its `config.h` (first start, erased or newly flashed) is no longer overridden by a profile the server held earlier; a new profile applies only when saved on *Update Device I/O*.
- **Clamp stayed at the old value:** a stored profile without a config.h fingerprint is now dropped at boot (config.h wins) instead of being kept over a newly flashed `config.h`.
- **rbAmp modules card: inputs 4-7 showed a wrong clamp** (e.g. "clamp 5 A, profile says 20 A" on input 4): the module's applied model of inputs 4-7 was read from the wrong registers (PRODUCT_ID, HW_VARIANT ...). It is now read from the channel window like the meter itself does (also in the RBAmpScanner sketch); a CT model that the module does not take is logged.
- **I2C scan with an rbAmp (ACK on every address):** the scan now lists only parts that prove themselves with data an empty address cannot fake (DS3231 date / time in valid BCD, SHT answer with a valid CRC, MCP23017 / XL9535 storing test bytes); before, every candidate address was listed. PCF8574 boards cannot be proved and are not listed while the bus floods.
- **rbAmp clamp model of inputs 4-7 (per the rbAmp register docs):** the model is written to the channel window as the docs say: select `(15 << 4) | input`, then `0x3C` = model and `0x3D..0x3F` = 0 as four separate one-byte writes (the module applies it with the last one; before, only `0x3C` was written, so nothing was applied), REG_ERROR is read right after. The wrong "stage + command 0x28 + input" try is gone (only inputs 1-3 have bind commands). RBAmpScanner: `ct <input> <code> [win|cmd]`.
- **Tune: [Check all sensors]** (modal, sensors one by one, then Set Zero / Set Tare for all with *X/N sensors success*); the "check older than 10 minutes" rule is gone.
- **Schedule Firmware Update** (Firmware → Flash) with the **Pending Update** tab (Edit / Cancel), the notification option *Schedule Firmware Update* (Device Status), scheduler job every 30 s.
- **config.h generator follows the meter:** *Start from a meter* (rbAmp and PZEM) asks the meter for its information in the background (new `cfgh` block in the `info` message), falls back to the last information received, then to the defaults, and fills the whole form (parts, pins, defaults, boards, relays, channels). **Update Device I/O: [Download device config.h].** Fixed: picking a relay in the generator's channel table was reset before it was read (a `select` fires `input` before `change`), so it looked stuck at the first outputs.
- **AUX relays: Hide** (not shown on the Info page). **Relay schedule of a channel** (Configuration → Channels, also the single-channel meter): ON / OFF windows like an AUX schedule, but the session and limits stay in charge (a window that wants ON while the session has ended leaves the channel OFF); done by the meter, also offline (`ch[].rsched`, event `ch_schedule`; AUX blob version 5). AUX relays stay independent of sessions and limits.
- **AUX event: mirror another relay.** New event source *Another relay (mirror)*: "When [Board A relay 2] is [ON / OFF] make this relay ON / OFF" (`events[]` `{"src":"relay","idx":<relay number>,"active":true|false}`), for channel relays and other AUX relays. A relay cannot follow itself and AUX relays cannot follow each other in a circle (refused by the server with a message, and by the meter: `aux.self`, `aux.loop`). Hello caps: `relay_n` (all relays), PZEM also `ch_relay`.
- **Device model (preparation):** `docs/device-model.md` fixes the words *device class* (meter, later logger / plug), *system* (AC-1P / AC-3P / DC), *sensor* (PZEM / RB-AMP / INA / JSY) and *channels*; `services/devicetype.py` derives them from the caps a meter already sends (no database change, optional `caps.class` / `caps.phases`). The badge shows the system (AC-1P / DC) with the full label as its tooltip.
- **Docker image:** the build runs `apt-get upgrade` (fixes the openssl / libc / perl-base CVEs a scanner reports on an older image); rebuild with `--pull --no-cache`.
- **Docker hardening:** the program runs as an unprivileged user (uid 10001; `docker-entrypoint.sh` takes over `instance/` once, then drops root), code owned by root, `no-new-privileges`, all capabilities dropped except CHOWN / SETUID / SETGID, read-only root file system with a `/tmp` tmpfs, process limit (`docker-compose.yml`).
- **Security (code scanning / Dependabot):** the login `?next=` redirect accepts only paths of this server (a `/\\host` form was a way out); the MQTT test and the Telegram test show fixed messages instead of exception text (details in the log); Flask 3.1.3 and Werkzeug 3.1.9 (`safe_join` Windows device names, `Vary: Cookie`); values from a meter are no longer built into HTML in the config.h generator.
- **Docker image:** pip, setuptools and wheel are removed after the install (the program does not need them; this removes their CVEs, e.g. jaraco.context in setuptools, pip 24.0). The server tests also pass in an environment without them.
- **Impossible kWh values (5.7e30 kWh after a night):** a glitching I2C read of the rbAmp module could decode as a finite but absurd float and was added to a channel's kWh counter. The rbAmp firmware now treats reads above 10 million as 0, never adds more than 1 MW to the energy, and at boot resets a counter that holds garbage (and re-bases a session that started with it). The server (any firmware) shows kWh values that are not credible (above 10 million, negative, NaN) as 0 in sessions, the Info page and the dashboard, and repairs sessions / states that already hold them at start and every 10 minutes while it runs.
- **rbAmp reads: median of three** (`src/median3.h`): the module's I2C registers have no CRC, so every value that matters is read three times and the middle one is used (the realtime burst with voltage, current, power and PF, the windowed reads of inputs 4-7, and the period average power that feeds the kWh counter). One glitched read is outvoted; two garbage reads give no value (0). Costs about three times the I2C traffic of a reading.
- **Generator:** changing the driver of a relay board keeps the channels' outputs that still exist and gives the others a free output (no stale selector).
- **[Get Data Now]** also in the *Channels* card; **Reboot** (default 60 s, cancel) in Configuration → General (commands `reboot` / `reboot_cancel`, both firmwares).
- Everything below was developed as 1.1.0 and ships in 1.2.0.

- **Session time limit on days of the week**: besides *Every day at HH:MM* (and Duration) tick any days of the week, each with its own time (`sess.mode "weekly"`, `sess.wk` = UTC minutes of the week). Configuration (single / Shared / per channel), Bulk Configuration and Schedule Next Session. Meter: `weekly.h` (shared, host test `weekly_test.cpp`).
- **Schedule Next Session for every meter** (single channel, Shared mode and Independent channels) and **it works offline**: the schedule is part of the configuration (`next`) and the **meter** carries it out on its own clock (event `next_session` when it is back online; the server then follows). Older firmware (no `caps.next`) is still served by the server. Config blob versions: rbAmp 106, PZEM 8 (the server re-sends the configuration).
- **Schedule Next Session** per channel (independent mode): new limits + session details that replace the current ones at a set time (Next DD:HH:MM or a calendar date, at least 5 min ahead, own Save, countdown); at the time the session ends, the values are replaced and, with Auto renew, a new session starts. **Operating Voltage: Set to Default** button (Malaysia range).
- **Historical data on the Info page: select several channels and a total of them** (multi-channel meters): chart line per channel + *Total*, table of min / avg / max per channel; `history?ch=0,1&total=1`.
- **Notification options reorganised** (Limits / Device Info / Device Status): new *Session ended*, *Remaining X % of the session kWh*, *Remaining hh:mm of the session*, *Battery below X %*, *Temperature above X °C*, *Change of a channel*; channel selection for the limit options on independent meters; rows for missing hardware are hidden. Thresholds are checked on the server every 30 s (sent once, re-armed on recovery). New `state.bat`. **No voltage** vs **Sensor error**: module detected but no result = no voltage; cannot talk to it = sensor error (rbAmp, immune to the I2C ACK flood; relay boards verified by reading back). Per-channel buttons are now labelled *Renew Now* / *End session*.
- **Disable a channel** (multi-channel meters, `docs/protocol.md` §15): Configuration → Channels → *Disable*: session stops (independent; shared: the channel is frozen), relay off, no start / renew, grey card with a *Disabled* badge on the Info page for everyone who sees the meter. Not the same as a disabled meter.
- **AUX relay events: up to 3 conditions, OR-ed** (`docs/protocol.md` §8): `events` + `ev_on` instead of one `event`; meter (`auxrelay.cpp`, both sketches, config blob version 3) and server (older configs are converted); Info page text with OR. **Saving the configuration now returns to the Configuration page** instead of the Info page.
- **Firmware list, OTA update and USB flash from the browser** (design + rules: `docs/protocol.md` §14): Firmware page lists firmware
  (admin: Add New Firmware / Edit / bulk Delete; manager: Info and Flash). The admin uploads the zip of the Arduino IDE export; the server
  keeps the app image and the USB files and reads the firmware **tag** (type / version / hardware) from the image. *Flash* a meter:
  search a meter, firmware and meter side by side with a verdict (blocked: offline / other type / other partition layout / too big / no
  OTA support; warnings: downgrade, running session), then the meter downloads the image over HTTP(S) with a one-time token, checks SHA-256
  and tag, restarts and must reach the server again, otherwise it goes back to the old firmware (rollback by the app, NVS). Sessions end
  when the update starts. *By USB (browser)*: Web Serial + esptool-js (vendored), no online meter needed, Update or Erase all flash first
  (typed device ID / chip MAC), needs HTTPS (reverse proxy) or localhost. New notification **Meter restart** (hardware change + update).
  Firmware: new `ota.cpp/.h/otatag.h` (both sketches), `hello.fw_type / hw / ota / caps.ota`, command `ota`, events `ota_*`, session end reason
  `restart`. **Meters need one USB flash (or Erase All Flash) with this firmware before they can be updated over the air.**
  Tests: `firmware/tools/ota_test`, `server/tests/test_firmware.py`, browser test (upload, OTA with the simulator, delete).
- **Zero & Tare for all meters, per channel** (design: `docs/protocol.md` §13): Configuration → *Tune* tab (between Channels and AUX relays; Calibration greyed out; tare minimum depends on the clamp range) with a sensor check (>= 10
  readings / 10 s, stable), *Set zero* (sensor offset with no load, subtracted on the meter), *Set tare* (a connected load that counts as 0;
  tared values in the views, CSV and the meter's limits), Clear. Replaces the single-channel tare of the Configuration form (the
  old value is migrated to channel 0); multi-channel meters have an independent zero / tare per channel. New: command / event
  `sensor_check`, `cfg.ch[i].zero / tare`, `cfg.tare_limits`, `kwh_t` in session progress, rbAmp per-channel tare accounting.
  Calibration (known loads) is designed and held. Test: `firmware/tools/sensorcheck_test`, browser test in `server/tools/e2e`.
- Relay boards of a hardware profile have a stable `id` (Board A…H): removing Board A leaves Board B as Board B; the
  generator closes the gap for `config.h`, which counts by position.
- Boards are N16R8: `OUTBOX_SEGMENTS` 100 (about 5000 buffered items, ~800 KB of the 3.8 MB LittleFS), `HW_NAME`
  `esp32s3-n16r8`, a note about the PSRAM / flash pins in `config.h`.
- Test tools in the repository: `firmware/tools/hwprofile_test`, `firmware/tools/syntax_check` (ESP32 sources against
  stubs), `server/tools/e2e` (browser test against a real server + simulated meter), `make syntax-check`, `make e2e`; CI runs
  the browser test as its own job (`e2e` in `ci.yml`).
- **Fix:** an earlier `partitions.csv` of this branch moved the app to 0x20000 and did not boot with the Arduino upload
  (`No bootable app partitions`): the table is back to the standard head, `check_shared.py` guards it. `hwprofile.cpp`
  checks that NVS took the profile (`err: "storage"` / rollback).
- I2C fault handling: relay board pin directions are written with every state write (MCP23017 / XL9535 boards that lose power or are
  plugged in later work again by themselves), a stuck bus is freed (`i2cbus.cpp`: SCL clocking + STOP + restart, `info.i2c_recov`),
  an rbAmp module that is silent for 5 s is probed again. Test: `firmware/tools/i2c_test`.
- **Breaking:** server 1.1.0 needs meter firmware **1.1.0** (`MIN_FW`); older firmware is no longer supported. In the rbAmp
  `CHANNELS` table (`config.h`, hardware profile, generator) a channel's relay is now **relay board + output** (`{board,
  input, clamp, relayBoard, relayOutput}`, e.g. Board A relay 2) instead of one number across all boards. Existing
  `config.h` files must be regenerated (Firmware → Generate config.h) or edited: `{1, 2, SCT_30A, 2}` becomes
  `{1, 2, SCT_30A, 1, 2}` when relay 2 is output 2 of the first relay board. AUX relays keep their number across boards.

- Boards are now ESP32-S3 **N16R8** (16 MB flash, octal PSRAM): custom `partitions.csv` in both sketches (standard
  20 KB NVS / otadata 0xe000 / app 0x10000 as the Arduino upload requires, two 6 MB app slots for OTA, 3.9 MB LittleFS). Build scripts, CI and README use `FlashSize=16M,PSRAM=opi,PartitionScheme=custom`.
  **One USB flash is needed** to change the partition table of an existing meter (readings in the offline buffer are lost).
- Server: hardware profile of rbAmp meters (rbAmp addresses, relay boards, channel table with clamp models) with
  live clamp change, delayed reboot, rollback, I2C scan and rbAmp address commands (`docs/protocol.md` §12,
  `services/hwprofile.py`); AUX event source "Wait for reboot"; a channel count change caused by a profile no longer
  archives the meter. Up to 16 channels. `sim_meter_mc.py` simulates it (`--bus`).
- Firmware → **Update Device I/O** page (select meter, rbAmp boards, relay boards, channel table with clamp dropdown, Scan
  Address, Update Clamp Model, Save & Apply with countdown / Cancel / rollback status, rbAmp address wizard) and
  **Generate config.h → Start from the hardware of a meter**. See `docs/server-ui.md`.
- rbAmp firmware 1.1.0: run-time hardware profile (`src/hwprofile.*`, `hwmap.h`, `relaymap.h`): stored in NVS, delayed
  restart (AUX event "Wait for reboot"), confirm check, rollback and crash-loop protection, live clamp change, commands
  `i2c_scan`, `rbamp_addr`, `hw_profile`, `hw_cancel`; sessions end with reason `hw_change` before the restart.
  PC test: `firmware/tools/hwprofile_test`. The PZEM sketch only gets the new AUX event source (version 1.1.0).

## 1.0.0 (server and firmware)

Baseline for hand-over.

- **Breaking:** support for older firmware removed on both sides. Firmware 1.0.0 does not read settings saved by
  older versions (rbAmp kWh counters / relay states restart, AUX automation is re-sent by the server after the
  meter's configuration is saved once). The server warns about meters older than 1.0.0.
- `config.h` of both sketches reorganized: [1] board info, [2] enable flags, [3] pin out, [4] options.
- Meter Configuration page in tabs with one Save bar; Firmware page with a separate **Generate config.h** page.
- Developer tooling: `Makefile`, `firmware/tools/{build,setup_arduino,host_tests}.sh`,
  `server/requirements-dev.txt`, `server/docker-compose.dev.yml` (server + MQTT broker), GitHub Actions CI and
  release workflows, `docs/handover.md`.

## Before 1.0.0 (development history, newest first)

- UPS signal input (event, notification, historical event); AUX relay events for UPS and battery %.
- Backup Wi-Fi with automatic return to the main network.
- AUX relays: 14 schedules by week day or date, events for tamper / trip / voltage / Wi-Fi / server, "any channel".
- `config.h` generator on the server.
- MQTT link (MQTT over WebSocket, signed messages, auto link at pairing, WebSocket fallback); change Wi-Fi and
  broker from the server; Info page auto refresh.
- MCP23017 relay driver; shared relay driver for GPIO / PCF8574 / XL9535; SHT20 / 3x / 4x and DS18B20 sensors.
- Sketches renamed to `PowerMeterPZEM` and `PowerMeterRBAmp`; several rbAmp boards with a channel table.
- Session summary, "Core data only", selected-summary CSV; fixes for lost session ends and kWh limit changes.
- Manager role, per-meter electricity price, positive watt only, per-channel viewers, reversed clamp warning.
- Multi-channel AC meter (rbAmp) with Shared / Independent modes, AUX relays, DRDY data mode.
- DC meter (PZEM-017), Telegram bot, mesh over ESP-NOW, tare, hardware change detection, data clean-up.
- First version: single-channel AC meter (PZEM-004T), pairing, sessions, limits, history, notifications.

The full history is in the git log.
