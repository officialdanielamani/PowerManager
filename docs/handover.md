# Handover guide

For whoever takes the project over. Read this first, then `architecture.md` and `protocol.md`.

## 1. What the project is

- **Server** (`server/`): Flask + SQLite in one Docker container. Web UI for admin / manager / viewer accounts,
  pairing, configuration pushed to the meters, history, notifications (in-app + Telegram), a `config.h` generator.
  Meters connect by WebSocket (`/ws/device`) or through an MQTT broker (`app/services/mqtt_bridge.py`).
- **Firmware** (`firmware/`): two Arduino sketches for the ESP32-S3.
  `PowerMeterPZEM` = one channel (PZEM-004T AC or PZEM-017 DC), `PowerMeterRBAmp` = 1–16 channels (rbAmp modules).
  The meter enforces every limit itself and keeps working offline; the server owns the configuration.
- **Versions**: server 1.2.5 (`server/app/__init__.py`), firmware 1.2.5 (`FW_VERSION` in each `config.h`).
  The server only supports firmware ≥ `MIN_FW` (`server/app/services/devconfig.py`, now 1.2.3). The system is experimental: older
  firmware, older databases and old message forms are not supported (see `CHANGELOG.md`).

## 2. What is verified, and what is not

| Area | State |
|---|---|
| Server logic | Automated tests (`server/tests`, about 200 tests) + simulated meters (`server/tools/sim_meter*.py`) |
| Server UI | Headless-browser test (`make e2e`, `server/tools/e2e`): Update Device I/O, config.h generator, firmware list / OTA / USB tab / Schedule Firmware Update, days-of-the-week and Schedule Next Session panels; the rest by hand |
| Firmware build | Both sketches and the variants in `firmware/tools/build.sh` compile on Arduino-ESP32 3.3.5. Without a board the PC checks are `firmware/tools/host_tests.sh` (stubs: syntax only for `net.cpp` snippets, `control.cpp`, `storage.cpp` ...) |
| PC-tested firmware logic | AUX automation (`auxrelay_test`), hardware profile (`hwprofile_test`), sensor check + zero / tare maths (`sensorcheck_test`), I2C relay board recovery (`i2c_test`), OTA tag scanner + layout hash (`ota_test`), weekly reset times (`weekly_test.cpp`), MQTT link against a real broker (`mqttlink_test`) |
| Used on real hardware | Basic metering, relays, sessions, the hardware profile from the server (scan, clamp change, relay boards, channels), the config.h generator following the meter, rbAmp ACK flood handling, Zero / Tare (project owner, bench meter with 2 x rbAmp UI7) |
| **Implemented, not yet tried on real hardware** | OTA update (download over HTTP / HTTPS, rollback after an unconfirmed boot, boot-slot switch) and **Schedule Firmware Update**, USB flash from the browser (esptool-js, Web Serial behind the reverse proxy), Schedule Next Session carried out by the meter (also offline) and the days-of-the-week session reset, Reboot from the server, 16 MB partition table (boot after a full flash erase), MQTT link (also through Cloudflare / TLS), backup Wi-Fi switching, UPS input, battery % event, AUX schedules by date, changing Wi-Fi from the server, the rbAmp clamp model of inputs 4-7 (written through the channel window, see the rbAmp docs) on every module variant |
| Mesh | Has its own manual test plan in `mesh.md` |

Treat the "implemented, not yet tried" row as the first test list on a bench meter before a field roll-out.

## 3. Working on it

```bash
make venv            # server/.venv with server + test requirements (server/requirements-dev.txt)
make test            # pytest + firmware PC tests incl. syntax_check (needs g++, libssl-dev, git)
make e2e             # browser test: server + simulated meter + Playwright (needs Node + Playwright)
make run             # dev server on http://localhost:5000, setup token printed in the terminal
make firmware-setup  # once: arduino-cli core esp32 3.3.5 + ArduinoJson 7.1.0 + WebSockets 2.7.2
make firmware        # compile both sketches + variants (dc, example, all-parts, ws-only, mqtt-only)
make docker          # build the server image
```

- **Simulated meters**: `server/tools/sim_meter.py` (one channel) and `sim_meter_mc.py` (multi-channel); usage in
  `server/README.md`. They speak the WebSocket protocol only. `sim_meter_mc.py` also simulates the hardware profile
  (I2C scan, rbAmp address, restart / confirm / rollback; `--bus` sets which addresses answer).
- **Test tools kept in the repository** (take them from here if a machine lacks them):
  `firmware/tools/host_tests.sh` (runs the checks below), `firmware/tools/check_shared.py`, `auxrelay_test/`,
  `sensorcheck_test/` (sensor check collector + zero / tare maths), `i2c_test/` (relay board unplug / power loss / late plug-in, stuck I2C bus; real `relays.cpp` + `i2cbus.cpp`),
  `hwprofile_test/` (profile rules + restart / confirm / rollback, PC build of the real `hwprofile.cpp`),
  `mqttlink_test/`, `syntax_check/` (rbAmp / PZEM sources + every `examples/*.h` against Arduino stubs, the
  `static_assert`s must reject a broken table, net.cpp / .ino snippets; `make syntax-check`),
  `server/tools/e2e/` (`run.sh`: real server + simulated meter + Playwright browser test of Update Device I/O and the
  generator; needs Node + `npx playwright install chromium`; `make e2e`).
- **Test environment with an MQTT broker**: `cd server && docker compose -f docker-compose.dev.yml up --build`
  (server on port 5001 with its own data folder `instance-dev/`, Mosquitto on 1883 and 9001 / WebSocket).
- **Firmware by hand**: Arduino IDE, settings in `firmware/README.md`. `firmware/tools/build.sh <sketch> [variant]`
  does the same build with arduino-cli and leaves the `.bin` in `firmware/build/`.

## 4. CI / CD

| Workflow | When | What |
|---|---|---|
| `.github/workflows/ci.yml` | every pull request, pushes to `main` / `master`, manual | server tests (Python 3.11 and 3.13), firmware PC tests (incl. the ESP32 syntax check), browser test of the hardware pages (`server/tools/e2e`), firmware compile matrix (7 builds), Docker image builds and answers `/healthz` |
| `.github/workflows/release.yml` | tag `v*`, manual | tests, then the server image to `ghcr.io/<owner>/powermanager` (`<version>`, `<major>.<minor>`, `latest`) |

The workflows were written with the project but have **not run on GitHub yet** (the scripts they call were run
locally). Expect to fix small things on the first run, e.g. the Arduino cache or package permissions for GHCR
(repository *Settings → Actions → General → Workflow permissions*: read and write, for the release workflow).
`docker-compose.yml` builds the image locally; to use the published image instead, replace `build: .` with
`image: ghcr.io/<owner>/powermanager:<version>`.

Firmware is not released as binaries: each meter is compiled with its own `config.h` (the Firmware page can generate it from a meter, `docs/server-ui.md`). The admin uploads the zip of the Arduino IDE export to the Firmware page; a meter is updated from there over the air (also scheduled) or by USB from the browser (`docs/protocol.md` §14).

## 5. Rules that keep the project consistent

1. **Shared firmware files.** Most files in `PowerMeterPZEM/src` and `PowerMeterRBAmp/src` must be identical
   (`firmware/tools/check_shared.py` lists them). Edit one, copy to the other, run the check. Files that differ on
   purpose: `app_state`, `control`, `storage`, `net.cpp`, `web.cpp`, `webui.h`, `led.cpp`, `hwmap.h`, `relaymap.h`,
   `relays.cpp` (the rbAmp ones use the run-time hardware profile). `hwprofile.h/.cpp` and `partitions.csv`: see below.
2. **config.h and the generator.** `server/app/firmware_cfg/{pzem,rbamp}_config.h` are copies of the two
   `config.h` files; the generator (`app/services/cfggen.py`) replaces `#define` values in them. After changing a
   `config.h`: copy it there (the check script and `tests/test_cfggen.py` fail otherwise), and if you added an
   option that users should set, add it to `cfggen.py` + `templates/firmware_config.html`. Keep the four parts
   ([1] board info, [2] enable flags, [3] pin out, [4] options). Regenerate `firmware/examples/*.h` with the
   generator when the layout changes.
3. **Protocol changes** go into `docs/protocol.md` first. What a meter can do is announced in `hello.caps`
   (`net.cpp`); the server shows options by capability, never by version number.
4. **Versions.** Bump `FW_VERSION` in both `config.h` files (and the copies) for any firmware change, and
   `__version__` in `server/app/__init__.py` for a server release. Raise `MIN_FW` only when the server really
   stops working with older firmware, and say so in `CHANGELOG.md`.
5. **Database.** No migration framework (the system is experimental): `db.create_all()` creates missing tables at
   start-up but never alters one. A new column in a model needs a fresh `server/instance/` folder (or an `ALTER TABLE` by
   hand on an installation you want to keep). The data lives in `server/instance/` (back it up).
6. **One gunicorn worker.** Live meter connections are held in memory (`services/hub.py`), so the server must run
   with a single worker and many threads (`gunicorn.conf.py`).
7. **Secrets.** Meter secrets, link keys, the Telegram token and the MQTT password are stored in the database;
   Wi-Fi passwords sent to a meter are wiped from the command table once acknowledged. Nothing secret belongs in
   the repository; `.env` is ignored.
8. **Tests with every change.** Server behaviour: `server/tests`. Firmware logic that can run on a PC: add to the
   host tests rather than relying on a compile only.
9. **Time in the firmware.** Never write `millis() - stamp` or `now - stamp` for a stamp that another task / core / callback
   writes (heartbeats, `offlineSinceMs`, mesh `lastMs`, session `startMs`...): the stamp can land a few microseconds after the
   clock was read, the unsigned difference is then ~4.29 billion ms and a timeout fires at once (1.2.15: false "Soft watchdog:
   task net stuck for 4294967 s" restarts; the same would have switched relays off after "offline for N minutes"). Use
   `msSince(stamp)` / `msSince(now, stamp)` from `src/elapsed.h` (a stamp slightly in the future counts as 0). A deadline
   (`millis() + x`) is checked with `msReached()` and cleared with a flag; `millis() < deadline` is wrong after 49.7 days.
   `firmware/tools/elapsed_test` covers the helpers.

## 6. Where things are

| Need to change… | Look in |
|---|---|
| What a message from a meter does | `server/app/services/ingest.py` (handlers per message type / event) |
| What is sent to a meter | `services/devconfig.py` (config), `services/commands.py` (commands), `services/auxcfg.py` (AUX) |
| Who may see / do what | `services/access.py`, `routes/decorators.py` |
| A page | `server/app/templates/…`, `static/js/app.js` (live updates), routes in `routes/` |
| History / charts / CSV | `services/history.py`, `services/rollup.py` |
| Notifications | `services/notify.py`, `services/telegram_bot.py`, types in `devconfig.NOTIFY_TYPES` |
| Limits, sessions, relays on the meter | `firmware/*/src/control.cpp` |
| Wi-Fi, server link, commands on the meter | `firmware/*/src/net.cpp`, `mqttlink.cpp`, `mesh.cpp` |
| The meter's own web page | `firmware/*/src/web.cpp`, `webui.h` |
| Hardware wiring tables | `config.h`, `src/hwmap.h`, `src/relaymap.h` |

## 7. Release checklist

1. `make test` and `make firmware` pass; CI is green.
2. Versions bumped (rule 4), `CHANGELOG.md` updated.
3. Flash one real meter of each type with the new firmware; pair, read, switch a relay, run one session.
4. Back up `server/instance/` on the production host, then `docker compose up -d --build`.
5. Tag `vX.Y.Z` to publish the image.

## 8. Open items

- **Device model (standby):** classes `meter` (later data logger, plug ...), systems AC-1P / AC-3P / DC, sensors PZEM / RB-AMP / INA / JSY are named in `docs/device-model.md` and derived by `services/devicetype.py`; nothing for 3P, INA, JSY or other classes is built yet (open questions are listed there).

Not built (everything else in `CHANGELOG.md` is implemented):

- **Flash wear level in Get Meter Info:** the ESP32 has no readable wear counter. Idea: the firmware counts the bytes / erase cycles it writes to flash
  (NVS, outbox, sessions), keeps the total in NVS, and Get Meter Info shows an estimate (% of ~100k erase cycles, writes per day, a warning near the limit);
  the server shows it in Get Meter Info and the Meter Info tab. Needs a firmware change (new version, OTA).
- **Third-party integration (e.g. Home Assistant):** on hold. Candidate design: the server publishes meter readings and state to an MQTT broker with Home Assistant
  discovery topics (read-only first; relay / AUX control later, with the same permission checks as the web pages); alternatives: a read-only REST API with a token,
  or webhooks for events. Today only the meter-to-server MQTT link (`services/mqtt_bridge.py`) exists.

- **Calibration** with known loads (Tune tab, greyed out; design in `protocol.md` §13.7).
- **Bulk firmware update** of several meters one after another (`protocol.md` §14.6). One meter at a time, now or
  scheduled, works.
- **PZEM hardware profile:** only the rbAmp sketch takes wiring changes from the server; the PZEM sketch keeps its
  compile-time layout (its `config.h` can still be downloaded from the server).
- **Bulk Configuration** for multi-channel meters (they are configured one by one).
- Hardware verification of the "implemented, not yet tried" row in section 2: use it as the first test list on a bench meter.
- The repository has no `LICENSE` file; the owner should choose one before publishing more widely.
- `docs/firmware.md` and `docs/architecture.md` describe the original single-channel design in the most detail;
  later features are documented in `protocol.md`, `multichannel.md` and `server-ui.md`.
