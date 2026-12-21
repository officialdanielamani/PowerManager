// PowerManager multi-channel AC meter: ESP32-S3 N16R8 + rbAmp BASIC (SCT-013, I2C) + DS3231
// + tamper switch + I2C relay board (PCF8574 / XL9535) + WS2812. See docs/multichannel.md.
// Arduino IDE 2.x, board package "esp32" by Espressif 3.x. See firmware/README.md.
//
// FreeRTOS tasks (docs/firmware.md §5):
//   control (core 1): sensor (every 100 ms window with DRDY), limits, relays - never waits on the network
//   net     (core 0): Wi-Fi, pairing, WebSocket, offline buffer flush
//   web     (core 0): local web page + captive portal
//   led     (core 1): status LED
//   loop()          : BOOT button (factory reset) + soft watchdog

#include <WiFi.h>
#include <esp_task_wdt.h>

// Files of the PZEM sketch in this folder (copied / merged over it): Arduino compiles every .cpp in src/, so the build fails
// with errors in sensor_pzem.cpp. Use a clean copy of firmware/PowerMeterRBAmp (delete the old folder first).
#if __has_include("src/sensor_pzem.h")
#error "PowerMeterRBAmp/src contains sensor_pzem.h from the PowerMeterPZEM sketch. Delete the folder and copy firmware/PowerMeterRBAmp again (do not merge the two sketches)."
#endif

#include "config.h"
#include "src/app_state.h"
#include "src/elapsed.h"
#include "src/auxrelay.h"
#include "src/control.h"
#include "src/hwprofile.h"
#include "src/i2cbus.h"
#include "src/led.h"
#include "src/net.h"
#include "src/ota.h"
#include "src/outbox.h"
#include "src/rbamp.h"
#include "src/relays.h"
#include "src/storage.h"
#include "src/system.h"
#include "src/timekeep.h"
#include "src/web.h"

// ---- hardware profile (src/hwprofile.h): glue to the rest of the firmware
static bool hwProbe(uint8_t addr, bool rbampOnly) { return rbampOnly ? rbamp::isRbamp(addr) : i2cbus::present(addr); }

struct HwEvent {
  uint32_t ver;
  int inS;
  const char *reason;
  int addr;
};
static void hwEventFill(JsonObject o, void *p) {
  HwEvent *e = (HwEvent *)p;
  o["ver"] = e->ver;
  if (e->inS) o["in_s"] = e->inS;
  if (e->reason) o["reason"] = e->reason;
  if (e->addr >= 0) o["addr"] = e->addr;
}
static void hwEvent(const char *name, uint32_t ver, int inS, const char *reason, int addr) {
  HwEvent e = {ver, inS, reason, addr};
  control::emitEvent(name, hwEventFill, &e);
}
static void hwRestart() {
  Serial.println("[hwp] restarting now");
  control::prepareRestart();  // sessions end (events are written to flash at once), kWh and state saved, relays off
  sys::reboot(500);
}
static void hwApplyClamps() {  // live clamp change: tables reloaded, models written to the modules
  hw::reload();
  rbamp::applyClamps();
  control::bumpState();
  net::requestHello();  // caps.ratings changed: tell the server
}
static void hwInit() {  // before anything uses the hardware tables
  hwp::Hooks h = {hwProbe, hwEvent, hwRestart, hwApplyClamps, nullptr};
  hwp::begin(hw::defaultProfile(), hw::RELAY_GPIO_COUNT, h);
  hw::reload();
}

// ---- firmware update over the air (ota.h, docs/protocol.md §14)
struct OtaEvt {
  const char *state, *why, *ver;
  int pct;
};
static void otaFill(JsonObject o, void *p) {
  OtaEvt *e = (OtaEvt *)p;
  o["state"] = e->state;
  o["pct"] = e->pct;
  if (e->why) o["why"] = e->why;
  if (e->ver) o["ver"] = e->ver;
}
static void otaEvent(const char *name, const char *state, int pct, const char *why, const char *ver) {
  OtaEvt e = {state, why, ver, pct};
  control::emitEvent(name, otaFill, &e);
}
static void otaPrepare() { control::prepareRestart(true); }  // sessions end ("restart"), kWh + state saved, relays off
static void otaRestart() { sys::reboot(200); }
static bool otaWifi() { return WiFi.status() == WL_CONNECTED; }
static void otaFreeMem() { outbox::freeRam(); }  // readings kept in RAM go to flash: the TLS download needs the memory
static void otaInit() {
  ota::Hooks h = {otaPrepare, otaRestart, otaEvent, net::serverParams, otaWifi, otaFreeMem};
  ota::begin(h);
}

static void loadState() {
  StateLock l;
  if (!store::loadConfig(g.cfg)) {
    g.cfg = MeterConfig();
    g.cfg.report_s = DEFAULT_REPORT_S;
    g.cfg.read_s = DEFAULT_READ_S;
    uint8_t m;
    if (store::loadSavedMode(m)) g.cfg.mode = m;  // keep Independent / Shared: the running sessions stay valid until the server's config arrives
  }
  for (uint8_t i = 0; i < MC_MAX_CH; i++) store::loadSession(i, g.sess[i]);
  g.sidCounter = store::loadSidCounter();
  uint16_t want, trip;
  store::loadFlags(want, trip);
  double e[MC_MAX_CH];
  store::loadEnergy(e);
  // A counter that holds garbage (NaN, negative, above 10 GWh: a glitching read once added 1e30 kWh) starts again at 0, and a
  // session that started before then continues from the counter it now sees.
  double sum = 0;
  for (uint8_t i = 0; i < MC_MAX_CH; i++) {
    if (!(e[i] >= 0 && e[i] < 1.0e7)) e[i] = 0;
    sum += e[i];
  }
  for (uint8_t i = 0; i < MC_MAX_CH; i++) {
    double base = g.cfg.mode == MODE_INDEPENDENT ? e[i] : sum;
    SessionState &s = g.sess[i];
    if (!(s.e0 >= 0 && s.e0 <= base + 1e-6)) s.e0 = base;
    if (!(s.tareKwh >= 0 && s.tareKwh < 1.0e7)) s.tareKwh = 0;
  }
  for (uint8_t i = 0; i < MC_MAX_CH; i++) {
    g.ch[i].wantOn = want & (1u << i);
    g.ch[i].tripped = trip & (1u << i);
    g.ch[i].e = e[i];
  }
  g.disabled = store::loadDisabled();
}

static void printBanner() {
  bool ap;
  NetStatus st;
  {
    StateLock l;
    ap = g.apActive;
    st = g.net;
  }
  Serial.println();
  Serial.println("==============================================");
  Serial.printf(" PowerMeter %s (%s)   Device ID: %s\n", FW_VERSION, SENSOR_NAME, store::deviceId().c_str());
  {
    StateLock l;
    Serial.printf(" Sensor: rbAmp %s, %u channel(s)   Mode: %s\n", rbamp::boardSummary().c_str(), g.nch,
                  g.cfg.mode == MODE_INDEPENDENT ? "independent" : "shared");
    Serial.printf(" Relays: %s%s\n", relays::summary().c_str(), auxrelay::count() ? (String("   AUX relays: ") + auxrelay::count()).c_str() : "");
  }
  Serial.printf(" Setup Wi-Fi: %s   password: %s   (%s)\n", net::apSsid().c_str(),
                store::apPassword().c_str(), ap ? "ON now, open http://192.168.4.1" : "off");
  String ip = net::ipAddress();
  if (ip.length()) Serial.printf(" On your network: http://%s/\n", ip.c_str());
  static const char *NET[] = {"setup", "Wi-Fi connecting", "not paired", "server offline", "online"};
  Serial.printf(" Last reset: %s%s\n", sys::resetReason(), sys::safeMode ? "   ** SAFE MODE: mesh + DS3231 off **" : "");
  Serial.printf(" Status: %s   Boot #%u   %u item(s) waiting to send\n", NET[st],
                (unsigned)store::bootCount(), outbox::count());
  Serial.printf(" Free heap %u B, lowest %u B. %s\n", (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMinFreeHeap(), sys::stackReport().c_str());
  Serial.println(" Type 'info' + Enter to show this again ('help' for more commands).");
  Serial.println("==============================================");
}

// Serial Monitor maintenance commands (rbAmp boards).
static void serialCommand(const String &cmd) {
  if (cmd.equalsIgnoreCase("i2c scan")) {
    Serial.print("[i2c] answering:");
    int n = 0;
    for (uint8_t a = 0x08; a <= 0x77; a++)
      if (i2cbus::present(a)) {
        Serial.printf(" 0x%02X", a);
        n++;
      }
    Serial.println(n ? "" : " nothing (check SDA / SCL / power)");
    return;
  }
  // relay test: every relay output ON for 1.5 s in turn, whatever the rules say (wiring check)
  if (cmd.equalsIgnoreCase("relay test")) {
    control::relayTest(true);
    relays::write(0);
    Serial.printf("[relay test] %u relay output(s): %s\n", hw::RELAYS, relays::summary().c_str());
    for (uint8_t k = 0; k < hw::RELAYS; k++) {
      Serial.printf("[relay test] relay %u ON\n", k + 1);
      bool ok = relays::write(1UL << k);
      if (!ok) Serial.println("[relay test]   board not answering (I2C address / wiring)");
      delay(1500);
      relays::write(0);
      delay(300);
    }
    control::relayTest(false);
    Serial.println("[relay test] done: the relays follow the rules again");
    return;
  }
  // rbamp addr <old> <new>   e.g. "rbamp addr 0x50 0x51" (only that module connected)
  if (cmd.startsWith("rbamp addr ")) {
    String rest = cmd.substring(11);
    rest.trim();
    int sp = rest.indexOf(' ');
    long from = sp > 0 ? strtol(rest.substring(0, sp).c_str(), nullptr, 0) : -1;
    long to = sp > 0 ? strtol(rest.substring(sp + 1).c_str(), nullptr, 0) : -1;
    if (from < 0x08 || from > 0x77 || to < 0x08 || to > 0x77) {
      Serial.println("[rbamp] usage: rbamp addr 0x50 0x51   (old address, new address; only that module connected)");
      return;
    }
    Serial.printf("[rbamp] changing the address 0x%02lX -> 0x%02lX ...\n", from, to);
    String msg;
    bool ok = rbamp::changeAddress((uint8_t)from, (uint8_t)to, msg);
    Serial.printf("[rbamp] %s%s\n", ok ? "" : "FAILED: ", msg.c_str());
    if (ok) Serial.println("[rbamp] now set RBAMP_BOARDS in config.h to match (or connect the next module)");
    return;
  }
  if (cmd.equalsIgnoreCase("hw")) {
    JsonDocument doc;
    hwp::stateJson(doc.to<JsonObject>());
    String out;
    serializeJson(doc, out);
    Serial.printf("[hwp] %s\n", out.c_str());
    return;
  }
  Serial.println("Commands: info | hw | i2c scan | relay test | rbamp addr <old> <new>");
}

// The Arduino main task (setup + loop) has only 8 KB of stack: start-up (settings, queue, sensor scan) came too close to it.
#if defined(SET_LOOP_TASK_STACK_SIZE)
SET_LOOP_TASK_STACK_SIZE(12 * 1024);
#endif

void setup() {
  Serial.begin(115200);
  // With "USB CDC On Boot", the PC needs a moment to reopen the port after a reset.
  // Wait up to 3 s for the Serial Monitor so the banner is not lost (no wait without USB).
  uint32_t t0 = millis();
  while (!Serial && msSince(t0) < 3000) delay(10);
  delay(200);
  // Boot steps are printed so a crash during start-up shows how far it got.
  sys::bootCheck();
  otaInit();  // a new firmware that never reached the server goes back to the old one (before anything else)
  auto step = [](const char *what) {
    sys::crumb(sys::CR_BOOT, what);
    Serial.printf("[boot] %s\n", what);
    Serial.flush();
  };
  step("state");
  state_init();
  step("storage (NVS)");
  store::begin();
  hwInit();
  loadState();
  step("offline buffer (LittleFS)");
  outbox::begin();
  store::raiseSeq(outbox::ackedSeq());  // a number the server acknowledged is never used again (else new items would be taken as sent)
  step(HAS_DS3231 ? "clock (DS3231)" : "clock");
  timekeep::begin();
  step("LED");
  led::begin();
  step("AUX relays");
  auxrelay::begin();
  step("sensor (rbAmp) + relay board");
  control::begin();
  step(MESH_ENABLE ? "Wi-Fi + mesh" : "Wi-Fi");
  net::begin();
  step("web server");
  web::begin();
  step("start tasks");

  printBanner();
  sys::bootDone();

  xTaskCreatePinnedToCore(control::task, "control", STACK_CONTROL, nullptr, 3, &sys::taskHandles[0], 1);
  xTaskCreatePinnedToCore(led::task, "led", STACK_LED, nullptr, 1, &sys::taskHandles[1], 1);
  xTaskCreatePinnedToCore(net::task, "net", STACK_NET, nullptr, 2, &sys::taskHandles[2], 0);  // TLS needs stack
  xTaskCreatePinnedToCore(web::task, "web", STACK_WEB, nullptr, 1, &sys::taskHandles[3], 0);
}

void loop() {
  // BOOT button: hold 10 s for factory reset (LED flashes white while held).
  static uint32_t pressedMs = 0;
  pinMode(PIN_BOOT_BUTTON, INPUT_PULLUP);
  if (digitalRead(PIN_BOOT_BUTTON) == LOW) {
    if (!pressedMs) pressedMs = millis();
    uint32_t held = msSince(pressedMs);
    led::resetHold(held > 2000);
    if (held >= FACTORY_RESET_HOLD_MS) sys::factoryReset("BOOT button");
  } else {
    if (pressedMs) led::resetHold(false);
    pressedMs = 0;
  }
  sys::crumb(sys::CR_MAIN, "loop");
  i2cbus::tick();  // frees a stuck I2C bus (a device holding SDA low)
  hwp::tick();  // hardware profile: restart countdown, confirm check, rollback
  ota::tick();  // firmware update: progress events, confirm timeout
  sys::tick();
  sys::checkHeartbeats();
  sys::checkStacks();

  // Serial command "info" prints the banner again.
  static String line;
  while (Serial.available()) {
    char c = Serial.read();
    if (c == '\n' || c == '\r') {
      line.trim();
      if (line.equalsIgnoreCase("info")) printBanner();
      else if (line.length()) serialCommand(line);
      line = "";
    } else if (line.length() < 40) {
      line += c;
    }
  }
  // Repeat the banner every 30 s while the setup hotspot is on (easy to catch late).
  static uint32_t lastBanner = 0;
  if (msSince(lastBanner) > 30000) {
    lastBanner = millis();
    if (g.apActive) printBanner();
  }
  vTaskDelay(pdMS_TO_TICKS(50));
}
