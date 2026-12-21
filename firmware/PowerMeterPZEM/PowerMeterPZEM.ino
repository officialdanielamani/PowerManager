// PowerManager meter firmware for ESP32-S3 N16R8 + PZEM-004T + SSR + WS2812.
// Arduino IDE 2.x, board package "esp32" by Espressif 3.x. See firmware/README.md.
//
// FreeRTOS tasks (docs/firmware.md §5):
//   control (core 1): sensor, limits, relay - never waits on the network
//   net     (core 0): Wi-Fi, pairing, WebSocket, offline buffer flush
//   web     (core 0): local web page + captive portal
//   led     (core 1): status LED
//   loop()          : BOOT button (factory reset) + soft watchdog

#include <WiFi.h>
#include <esp_task_wdt.h>

// Files of the rbAmp sketch in this folder (copied / merged over it): the build then fails with errors in rbamp.cpp.
// Use a clean copy of firmware/PowerMeterPZEM (delete the old folder first).
#if __has_include("src/rbamp.h")
#error "PowerMeterPZEM/src contains rbamp.h from the PowerMeterRBAmp sketch. Delete the folder and copy firmware/PowerMeterPZEM again (do not merge the two sketches)."
#endif

#include "config.h"
#include "src/app_state.h"
#include "src/elapsed.h"
#include "src/auxrelay.h"
#include "src/control.h"
#include "src/hwmap.h"
#include "src/relays.h"
#include "src/i2cbus.h"
#include "src/led.h"
#include "src/net.h"
#include "src/ota.h"
#include "src/outbox.h"
#include "src/sensor_pzem.h"
#include "src/storage.h"
#include "src/system.h"
#include "src/timekeep.h"
#include "src/web.h"

#if METER_DC
static Pzem017Sensor pzem(Serial1, PIN_PZEM_RX, PIN_PZEM_TX, PZEM_ADDRESS, PIN_RS485_DE, PZEM017_SHUNT_A);
#else
static PzemSensor pzem(Serial1, PIN_PZEM_RX, PIN_PZEM_TX, PZEM_ADDRESS);
#endif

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
  }
  store::loadSession(g.sess);
  store::loadFlags(g.wantOn, g.tripped);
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
  Serial.printf(" Relays: %s%s\n", relays::summary().c_str(),
                auxrelay::count() ? (String("   AUX relays: ") + auxrelay::count()).c_str() : "");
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

// Serial Monitor maintenance commands.
static void serialCommand(const String &cmd) {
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
  Serial.println("Commands: info | relay test");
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
  step("sensor + relay");
  control::begin(&pzem);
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
    } else if (line.length() < 32) {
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
