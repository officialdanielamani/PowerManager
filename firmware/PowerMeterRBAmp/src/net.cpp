#include "net.h"
#include "elapsed.h"

#include <ArduinoJson.h>
#include <ESPmDNS.h>
#include <HTTPClient.h>
#include <WebSocketsClient.h>
#include <WiFi.h>
#include <WiFiClientSecure.h>
#include <esp_wifi.h>

#include "../config.h"
#include "app_state.h"
#include "battery.h"
#include "ups.h"
#include "certs.h"
#include <nvs_flash.h>
#include "ota.h"
#include "control.h"
#include "led.h"
#include "mesh.h"
#include "mqttlink.h"
#include "outbox.h"
#include "rbamp.h"
#include "hwprofile.h"
#include "i2cbus.h"
#include "relays.h"
#include "storage.h"
#include "system.h"
#include "auxrelay.h"
#include "temp.h"
#include "timekeep.h"

namespace net {

static WebSocketsClient ws;
static store::Server srv;
static bool wsStarted = false;
static bool mqttMode = false;       // this connection goes through the MQTT broker (else the server's WebSocket)
static uint32_t linkTrySinceMs = 0; // connecting since (MQTT fallback to the WebSocket)
static uint32_t forceWsUntilMs = 0; // MQTT did not work: use the WebSocket until then
static bool wifiFromServer = false; // Wi-Fi test started by the server's set_wifi command
static bool wsConnected = false;  // TCP/WS up
static bool helloDone = false;    // got "welcome"
static uint32_t lastPingMs = 0, pingSentMs = 0;
static bool awaitingPong = false;
static uint32_t sentMaxSeq = 0, sentAtMs = 0;
static bool awaitingAck = false;
static uint32_t lastStateVer = 0, lastStateSentMs = 0;
static uint32_t reconnectMs = 2000;
static uint32_t lostEpoch = 0;
static bool everOnline = false;

static SemaphoreHandle_t pairLock;
static PairRequest pairReq;
static bool pairPending = false;
static String pairStatus_ = "idle";

static uint32_t wifiDownSinceMs = 0, wifiUpSinceMs = 0, lastWifiRetryMs = 0;
// mesh: leaf mode = no Wi-Fi, talk to the server through a gateway meter
static bool leafMode = false;
static uint32_t leafSinceMs = 0, helloSentMs = 0;
static uint32_t noLinkSinceMs = 0;  // leaf: no gateway since (0 = linked)
static bool wifiRetryFromLeaf = false; // short Wi-Fi attempt, then back to the mesh
static bool linkWasUp = false;
static PairRequest meshPairReq;
static bool meshPairPending = false;
static uint32_t meshPairDeadline = 0;
static String testSsid, testPass;
static volatile bool testPending = false, testing = false;
static volatile uint8_t testState = 0;  // 0 idle, 1 connecting, 2 ok, 3 failed
static uint32_t testStartMs = 0;
static bool mdnsStarted = false;

String apSsid() { return "Power_" + store::deviceId(); }
String serverHost() { return srv.host; }
static volatile bool helloAgain = false;
void requestHello() { helloAgain = true; }
bool serverParams(String &host, uint16_t &port, bool &tls, bool &insecure) {
  if (leafMode || !srv.host.length()) return false;
  host = srv.host;
  port = srv.port;
  tls = srv.tls;
  insecure = srv.insecure;
  return true;
}
String linkMode() {
  if (leafMode) return mesh::leafLinked() ? "mesh" : "searching";
  return WiFi.status() == WL_CONNECTED ? "wifi" : "none";
}
String meshGateway() { return leafMode ? mesh::gatewayId() : String(""); }
uint8_t meshLeaves() { return leafMode ? 0 : mesh::leafCount(); }
uint16_t outboxCount() { return outbox::count(); }
String ipAddress() { return (!leafMode && WiFi.status() == WL_CONNECTED) ? WiFi.localIP().toString() : String(""); }
int rssi() { return WiFi.status() == WL_CONNECTED ? WiFi.RSSI() : 0; }

static void setNet(NetStatus s) {
  StateLock l;
  g.net = s;
}

// ------------------------------------------------------------------ Wi-Fi

static void startAp() {
  if (g.apActive) return;
  WiFi.mode(WIFI_AP_STA);  // STA side is needed for Wi-Fi scanning and testing
  WiFi.softAP(apSsid().c_str(), store::apPassword().c_str());
  StateLock l;
  g.apActive = true;
  Serial.printf("[net] setup AP '%s' started at %s\n", apSsid().c_str(), WiFi.softAPIP().toString().c_str());
}

static void stopAp() {
  if (!g.apActive) return;
  WiFi.softAPdisconnect(true);
  WiFi.mode(WIFI_STA);
  StateLock l;
  g.apActive = false;
  Serial.println("[net] setup AP closed");
}

void tryWifi(const String &ssid, const String &pass) {
  xSemaphoreTake(pairLock, portMAX_DELAY);
  testSsid = ssid;
  testPass = pass;
  testPending = true;
  testState = 1;
  xSemaphoreGive(pairLock);
}

String wifiTestStatus() {
  static const char *names[] = {"idle", "connecting", "ok", "failed"};
  return names[testState];
}

static bool wifiTestLoop() {
  if (testPending) {
    xSemaphoreTake(pairLock, portMAX_DELAY);
    String ssid = testSsid, pass = testPass;
    testPending = false;
    xSemaphoreGive(pairLock);
    WiFi.mode(g.apActive ? WIFI_AP_STA : WIFI_STA);  // keep the setup AP (if open) so the phone stays connected
    WiFi.disconnect();
    WiFi.begin(ssid.c_str(), pass.c_str());
    testStartMs = millis();
    testing = true;
    Serial.printf("[net] trying Wi-Fi '%s'\n", ssid.c_str());
  }
  if (!testing) return false;
  if (WiFi.status() == WL_CONNECTED) {
    xSemaphoreTake(pairLock, portMAX_DELAY);
    store::setWifi(testSsid, testPass);
    xSemaphoreGive(pairLock);
    testing = false;
    testState = 2;
    lastWifiRetryMs = millis();
    if (wifiFromServer) {  // set_wifi from the server worked: the new network is saved
      wifiFromServer = false;
      control::emitEvent("wifi_change", [](JsonObject o, void *) {
        o["ok"] = true;
        o["ssid"] = store::wifiSsid();
      });
    }
    Serial.printf("[net] Wi-Fi OK, IP %s (setup AP closes in 5 min)\n", WiFi.localIP().toString().c_str());
    return false;
  }
  if (msSince(testStartMs) > 20000) {
    WiFi.disconnect();
    testing = false;
    testState = 3;
    Serial.println("[net] Wi-Fi test failed");
    if (wifiFromServer) {  // set_wifi from the server failed: back to the saved network
      wifiFromServer = false;
      lastWifiRetryMs = 0;
      control::emitEvent("wifi_change", [](JsonObject o, void *) {
        o["ok"] = false;
        o["ssid"] = store::wifiSsid();
      });
    }
    return false;
  }
  setNet(NET_WIFI_CONNECTING);
  return true;
}

static void stopWs();

// Main / backup Wi-Fi. Without a link the two are tried in turn (30 s each, main first). On the backup the
// meter looks for the main network now and then (a scan, the link stays up) and moves back when it is there.
static uint8_t wifiTry = 0;          // attempts since the link dropped
static bool onBackup = false;        // connected to the backup network
static uint32_t mainCheckMs = WIFI_MAIN_CHECK_MS, lastMainCheckMs = 0;
static bool mainScan = false;

static void beginSavedWifi(bool backup) {
  if (backup) WiFi.begin(store::wifi2Ssid().c_str(), store::wifi2Pass().c_str());
  else WiFi.begin(store::wifiSsid().c_str(), store::wifiPass().c_str());
}

static void backToMainLoop(uint32_t now) {
  if (!onBackup || leafMode) {
    mainScan = false;
    return;
  }
  if (!mainScan) {
    if (msSince(now, lastMainCheckMs) < mainCheckMs) return;
    lastMainCheckMs = now;
    if (WiFi.scanComplete() == WIFI_SCAN_RUNNING) return;  // the meter's own page is scanning
    WiFi.scanDelete();
    WiFi.scanNetworks(true);
    mainScan = true;
    return;
  }
  int n = WiFi.scanComplete();
  if (n == WIFI_SCAN_RUNNING) return;
  mainScan = false;
  bool seen = false;
  String want = store::wifiSsid();
  for (int i = 0; i < n; i++)
    if (WiFi.SSID(i) == want && WiFi.RSSI(i) > -82) seen = true;
  WiFi.scanDelete();
  if (!seen) return;
  Serial.printf("[net] main Wi-Fi '%s' is back: leaving the backup\n", want.c_str());
  // If the main network refuses us (wrong password) we come back to the backup: look less often then.
  mainCheckMs = mainCheckMs * 2 > 3600000UL ? 3600000UL : mainCheckMs * 2;
  stopWs();
  WiFi.disconnect();
  wifiTry = 0;
  lastWifiRetryMs = now;
  beginSavedWifi(false);
}

static void wifiLoop() {
  if (wifiTestLoop()) return;
  if (!store::hasWifi()) {
    startAp();
    if (!store::meshOnly()) setNet(NET_SETUP_AP);
    return;
  }
  uint32_t now = millis();
  if (WiFi.status() != WL_CONNECTED) {
    wifiUpSinceMs = 0;
    if (!wifiDownSinceMs) wifiDownSinceMs = now;
    if (msSince(now, lastWifiRetryMs) > 30000) {  // keep trying, the driver may give up on its own
      lastWifiRetryMs = now;
      bool backup = store::hasWifi2() && (wifiTry & 1);  // main, backup, main, ...
      wifiTry++;
      if (store::hasWifi2()) Serial.printf("[net] Wi-Fi: trying the %s network\n", backup ? "backup" : "main");
      beginSavedWifi(backup);
    }
    if (msSince(now, wifiDownSinceMs) > WIFI_FALLBACK_AP_MS) startAp();  // let the user fix Wi-Fi
    setNet(NET_WIFI_CONNECTING);
    return;
  }
  wifiDownSinceMs = 0;
  if (!wifiUpSinceMs) {
    wifiUpSinceMs = now;
    wifiTry = 0;
    bool backup = store::hasWifi2() && WiFi.SSID() == store::wifi2Ssid() && WiFi.SSID() != store::wifiSsid();
    if (backup != onBackup) {
      onBackup = backup;
      control::emitEvent("wifi_backup", [](JsonObject o, void *) {
        o["on"] = onBackup;
        o["ssid"] = WiFi.SSID();
      });
    }
    if (!backup) mainCheckMs = WIFI_MAIN_CHECK_MS;
    lastMainCheckMs = now;
    Serial.printf("[net] Wi-Fi connected%s, IP %s\n", backup ? " (backup network)" : "", WiFi.localIP().toString().c_str());
  }
  if (g.apActive && store::hasAdmin() && msSince(now, wifiUpSinceMs) > AP_CLOSE_AFTER_STA_MS) stopAp();
  backToMainLoop(now);
  if (!mdnsStarted) {
    String host = "power-" + store::deviceId();
    host.toLowerCase();
    sys::crumb(sys::CR_NET, "wifi: mDNS");
    mdnsStarted = MDNS.begin(host.c_str());
    if (mdnsStarted) MDNS.addService("http", "tcp", 80);
  }
  sys::crumb(sys::CR_NET, "wifi: time");
  timekeep::loop();
}

// ------------------------------------------------------------------ helpers

// Every message to the server goes through here: the WebSocket, or the mesh when a leaf.
static void txt(String s) {
  if (leafMode) {
    mesh::leafSend(s);
    return;
  }
#if NET_MQTT
  if (mqttMode) {
    mqttlink::publish(ws, s);
    return;
  }
#endif
#if NET_WEBSOCKET
  ws.sendTXT(s);
#endif
}

static void sendJson(JsonDocument &doc) {
  String s;
  serializeJson(doc, s);
  txt(s);
}

static uint8_t action3(const char *a) { return !strcmp(a, "run") ? ACT_RUN : !strcmp(a, "end") ? ACT_END : ACT_HOLD; }
static uint8_t kwhAction(const char *a) {
  return !strcmp(a, "end") ? KWH_END : !strcmp(a, "warn") ? KWH_WARN : KWH_HOLD;
}
static bool parseSess(JsonObject s, SessConfig &out, String &err, const char *field) {
  const char *mode = s["mode"] | "none";
  if (!strcmp(mode, "none")) out.mode = SESS_NONE;
  else if (!strcmp(mode, "duration")) out.mode = SESS_DURATION;
  else if (!strcmp(mode, "daily")) out.mode = SESS_DAILY;
  else if (!strcmp(mode, "weekly")) out.mode = SESS_WEEKLY;
  else { err = field; return false; }
  int daily = s["daily_utc_min"] | 0;
  long dur = s["dur_min"] | 1440;
  if (daily < 0 || daily > 1439 || dur < 1 || dur > 525600) { err = field; return false; }
  out.daily_utc_min = daily;
  out.nwk = 0;
  for (JsonVariant v : s["wk"].as<JsonArray>()) {  // weekly: UTC minutes of the week
    int w = v | -1;
    if (w < 0 || w > 10079 || out.nwk >= 7) { err = field; return false; }
    out.wk[out.nwk++] = w;
  }
  if (out.mode == SESS_WEEKLY && !out.nwk) { err = field; return false; }
  out.dur_min = dur;
  out.auto_renew = s["auto"] | false;
  out.keep = s["keep"] | false;
  return true;
}

// Schedule Next Session of the meter or of a channel (absent = none).
static bool parseNext(JsonObject n, NextCfg &out, String &err, const char *field) {
  out = NextCfg();
  if (n.isNull() || !(n["at"] | 0u)) return true;
  float amp = n["amp_max"] | 0.0f, k = n["kwh_max"] | 0.0f;
  if (amp < 0 || amp > 400 || k < 0 || k > 100000) { err = field; return false; }
  out.at = n["at"].as<uint32_t>();
  out.onEnd = n["on_end"] | false;
  out.amp_max = amp;
  out.kwh_max = k;
  out.kwh_action = kwhAction(n["kwh_action"] | "hold");
  return parseSess(n["sess"], out.sess, err, field);
}

// Multi-channel config (docs/multichannel.md). Rejected as a whole if anything is out of range.
static bool parseConfig(JsonObject c, MeterConfig &out, String &err) {
  MeterConfig m;
  m.drdy = PIN_DRDY >= 0 && (c["drdy"] | false);  // no DRDY wire (PIN_DRDY -1): always Normal mode
  int report = c["report_s"] | 60;
  // Normal mode: send every 10 s - 1 h. DRDY mode (every window recorded): 1 - 90 s.
  if (m.drdy ? (report < 1 || report > 90) : (report < 10 || report > 3600)) { err = "report_s"; return false; }
  m.report_s = report;
  int readS = c["read_s"] | report;
  long readMs = c["read_ms"] | (long)readS * 1000L;  // Normal mode; ignored in DRDY mode
  if (!m.drdy && (readMs < 1000 || readMs > (long)report * 1000L)) { err = "read_ms"; return false; }
  if (m.drdy) readMs = 1000;
  m.read_ms = readMs;
  m.read_s = (readMs + 999) / 1000;
  int off = c["offline_off_min"] | 0;
  if (off < 0 || off > 1440) { err = "offline_off_min"; return false; }
  m.offline_off_min = off;
  m.mode = !strcmp(c["mode"] | "shared", "independent") ? MODE_INDEPENDENT : MODE_SHARED;
  if (!parseSess(c["sess"], m.sess, err, "sess")) return false;
  float kwh = c["kwh_max"] | 0.0f;
  if (kwh < 0 || kwh > 100000) { err = "kwh_max"; return false; }
  m.kwh_max = kwh;
  m.kwh_action = kwhAction(c["kwh_action"] | "hold");
  JsonObject v = c["volt"];
  float vmin = v["min"] | 0.0f, vmax = v["max"] | 0.0f;
  if (vmin < 0 || vmin > 400 || vmax < 0 || vmax > 400 || (vmin > 0 && vmax > 0 && vmin >= vmax)) {
    err = "volt";
    return false;
  }
  m.volt_min = vmin;
  m.volt_max = vmax;
  m.volt_action = action3(v["action"] | "hold");
  JsonObject t = c["tamper"];
  m.tamper_protect = t["protect"] | false;
  m.tamper_action = action3(t["action"] | "hold");
  JsonObject se = c["sensor"];
  int sto = se["timeout_s"] | 10;
  if (sto < 0 || sto > 3600) { err = "sensor.timeout_s"; return false; }
  m.sensor_to_s = sto;
  m.sensor_action = action3(se["action"] | "hold");
  m.summary = c["summary"] | false;
  m.tare_limits = c["tare_limits"] | true;
  JsonObject tp = c["temp"];
  float tmax = tp["max"] | 0.0f;
  if (tmax < 0 || tmax > 125) { err = "temp.max"; return false; }
  m.temp_max = tmax;
  m.temp_action = action3(tp["action"] | "hold");
  if (!parseNext(c["next"], m.next, err, "next")) return false;
  for (JsonObject ch : c["ch"].as<JsonArray>()) {
    int i = ch["i"] | -1;
    if (i < 0 || i >= MC_MAX_CH) continue;
    ChConfig &cc = m.ch[i];
    strlcpy(cc.name, ch["name"] | "", sizeof(cc.name));
    float amp = ch["amp_max"] | 0.0f, k = ch["kwh_max"] | 0.0f;
    if (amp < 0 || amp > 400) { err = "ch.amp_max"; return false; }
    if (k < 0 || k > 100000) { err = "ch.kwh_max"; return false; }
    cc.amp_max = amp;
    cc.kwh_max = k;
    cc.kwh_action = kwhAction(ch["kwh_action"] | "hold");
    if (!parseSess(ch["sess"], cc.sess, err, "ch.sess")) return false;
    if (!parseNext(ch["next"], cc.next, err, "ch.next")) return false;
    // Zero and tare of this channel (docs/protocol.md §13): amps 0-400, watts 0-100000
    float za = ch["zero"]["a"] | 0.0f, zw = ch["zero"]["w"] | 0.0f, ta = ch["tare"]["a"] | 0.0f, tw = ch["tare"]["w"] | 0.0f;
    if (za < 0 || za > 400 || zw < 0 || zw > 100000 || ta < 0 || ta > 400 || tw < 0 || tw > 100000) { err = "ch.zero_tare"; return false; }
    cc.disabled = ch["dis"] | false;  // channel disabled (docs/protocol.md §15)
    cc.zeroA = za;
    cc.zeroW = zw;
    cc.tareA = ta;
    cc.tareW = tw;
  }
  const char *aerr = nullptr;  // AUX relays: names + automation (applied with the rest in applyConfig)
  if (!auxrelay::parse(c["aux"].as<JsonArrayConst>(), c["ch"].as<JsonArrayConst>(), c["tz_min"] | 0, aerr)) {
    err = aerr;
    return false;
  }
  out = m;
  return true;
}

// ------------------------------------------------------------------ pairing

void requestPair(const PairRequest &r) {
  xSemaphoreTake(pairLock, portMAX_DELAY);
  pairReq = r;
  pairPending = true;
  pairStatus_ = "working";
  xSemaphoreGive(pairLock);
}

String pairStatus() {
  xSemaphoreTake(pairLock, portMAX_DELAY);
  String s = pairStatus_;
  xSemaphoreGive(pairLock);
  return s;
}

static void setPairStatus(const String &s) {
  xSemaphoreTake(pairLock, portMAX_DELAY);
  pairStatus_ = s;
  xSemaphoreGive(pairLock);
}

static void stopWs() {
  if (wsStarted) ws.disconnect();
  wsStarted = wsConnected = helloDone = false;
  linkTrySinceMs = 0;
#if NET_MQTT
  mqttlink::reset();
#endif
}

// Multi-channel capabilities (docs/multichannel.md): the server sets up the meter from these.
static void fillCaps(JsonObject caps) {
  StateLock l;
  uint8_t n = g.nch ? g.nch : 1;
  caps["kind"] = METER_KIND;
  caps["mc"] = true;
  caps["sensor"] = "rbamp";
  caps["variant"] = g.variant;
  if (g.nch) caps["channels"] = n;  // unknown until the module answers (the server then waits)
  int withRelay = 0;  // channels that have a relay (CHANNELS in config.h)
  for (uint8_t i = 0; i < n && i < hw::NCH; i++) withRelay += hw::CHANNEL[i].relay ? 1 : 0;
  caps["relays"] = withRelay;
  if (hw::BOARDS > 1) caps["boards"] = hw::BOARDS;
  caps["voltage"] = g.hasVoltage;
  caps["drdy"] = PIN_DRDY >= 0;
  caps["aux"] = auxrelay::count();  // AUX relays (relays no channel uses)
  caps["relay_n"] = hw::RELAYS;     // all relay outputs (an AUX relay can mirror any of them)
  ota::capsJson(caps["ota"].to<JsonObject>());  // firmware update over the air (docs/protocol.md §14)
  caps["hw_cfg"] = 1;               // hardware profile can be sent by the server (docs/protocol.md §12)
  caps["hw_limits"].to<JsonObject>()["gpio"] = hw::RELAY_GPIO_COUNT;
  if (temp::hasHumidity()) caps["hum"] = true;
  caps["rtc"] = (bool)HAS_DS3231;
  caps["tamper"] = (bool)TAMPER_ENABLE;
  caps["mqtt"] = (bool)NET_MQTT;   // can use an MQTT broker (and the set_mqtt / set_wifi commands)
  caps["ws"] = (bool)NET_WEBSOCKET;
  caps["ups"] = ups::enabled();   // UPS signal input (events ups_on / ups_off)
  caps["battery"] = battery::enabled();
  if (TEMP_ENABLE) caps["temp"] = temp::count();  // temperature sensors found
  float maxA = 0;
  JsonArray r = caps["ratings"].to<JsonArray>();
  for (uint8_t i = 0; i < n; i++) {
    float a = rbamp::rating(i);
    r.add(a);
    maxA = max(maxA, a);
  }
  caps["amp_rating"] = maxA > 0 ? maxA * 1.16f : 120.0f;  // clamp clips at ~116 % of its rating
}

static String pairBody(const PairRequest &r) {
  JsonDocument body;
  body["code"] = r.code;
  body["device_id"] = store::deviceId();
  body["fw"] = FW_VERSION;
  body["hw"] = HW_NAME;
  body["proto"] = PROTO_VERSION;
  JsonObject caps = body["caps"].to<JsonObject>();
  fillCaps(caps);
  caps["inputs"].to<JsonArray>().add("tamper");
  String payload;
  serializeJson(body, payload);
  return payload;
}

// Same handling for a direct (HTTPS) and a mesh pairing answer.
static void applyPairResult(int code, JsonObject doc, const PairRequest &r, const String &netError) {
  if (code == 200) {
    if (!doc["secret"].is<const char *>()) {
      setPairStatus("Unexpected reply from server");
      return;
    }
    stopWs();
    srv.host = r.host;
    srv.port = r.port;
    srv.tls = r.tls;
    srv.insecure = r.insecure;
    srv.secret = doc["secret"].as<String>();
    store::saveServer(srv);
    if (doc["link_key"].is<const char *>()) store::setLinkKey(doc["link_key"].as<String>());
    {  // MQTT broker of the server (auto link): used instead of the WebSocket when the server has one
      mqttlink::Cfg mc = mqttlink::cfg();
      const char *merr = nullptr;
      if (doc["mqtt"].is<JsonObjectConst>() && mqttlink::fromJson(doc["mqtt"].as<JsonObjectConst>(), mc, merr)) {
        mqttlink::save(mc);
      } else if (mc.enabled) {
        mc.enabled = false;
        mqttlink::save(mc);
      }
      forceWsUntilMs = 0;
    }
    timekeep::set(doc["time"] | 0, TS_SERVER);
    MeterConfig c;
    String err;
    if (parseConfig(doc["config"]["cfg"], c, err)) {
      c.ver = doc["config"]["ver"] | 0;
      control::applyConfig(c);
    }
    outbox::clear();  // old items belong to a previous pairing
    {
      StateLock l;
      g.paired = true;
      g.unauthorized = false;
      g.offlineSinceMs = 0;
    }
    everOnline = false;
    linkWasUp = false;
    helloDone = false;
    led::flash(led::FLASH_PAIRED);
    setPairStatus("ok");
    Serial.println("[net] paired");
    return;
  }
  String msg;
  if (code == 404) msg = "Pairing code is wrong or expired. Make a new one on the server.";
  else if (code == 409) msg = "This meter is still paired on the server. Remove it there first.";
  else if (code == 429) msg = "Too many attempts. Wait a minute.";
  else if (code < 0) msg = "Cannot reach server: " + netError;
  else msg = "Server replied HTTP " + String(code);
  setPairStatus(msg);
}

void meshPairResult(int code, JsonObject resp) {
  if (!meshPairPending) return;
  meshPairPending = false;
  applyPairResult(code, resp, meshPairReq, "");
}

static void doPair(PairRequest r) {
  String payload = pairBody(r);
  if (leafMode) {  // no Wi-Fi: ask a gateway meter to pair us
    if (!mesh::leafLinked()) {
      setPairStatus("No Wi-Fi and no gateway meter found yet. Wait a moment and try again.");
      return;
    }
    meshPairReq = r;
    meshPairPending = true;
    meshPairDeadline = millis() + 20000;
    mesh::leafSendPair(payload);
    Serial.printf("[net] pairing through gateway %s\n", mesh::gatewayId().c_str());
    return;
  }
  if (WiFi.status() != WL_CONNECTED) {
    setPairStatus("Wi-Fi is not connected");
    return;
  }
  String url = String(r.tls ? "https://" : "http://") + r.host + ":" + r.port + "/api/v1/pair";
  HTTPClient http;
  WiFiClientSecure secure;
  WiFiClient plain;
  http.setTimeout(15000);
  http.setConnectTimeout(10000);
  bool begun;
  if (r.tls) {
    if (r.insecure) secure.setInsecure();
    else secure.setCACert(ROOT_CA_PEM);
    begun = http.begin(secure, url);
  } else {
    begun = http.begin(plain, url);
  }
  if (!begun) {
    setPairStatus("Bad server address");
    return;
  }
  http.addHeader("Content-Type", "application/json");
  Serial.printf("[net] pairing with %s\n", url.c_str());
  int code = http.POST(payload);
  String resp = http.getString();
  String netErr = code < 0 ? http.errorToString(code) : String("");
  http.end();
  JsonDocument doc;
  if (code == 200 && deserializeJson(doc, resp)) {
    setPairStatus("Unexpected reply from server");
    return;
  }
  applyPairResult(code, doc.as<JsonObject>(), r, netErr);
}

// ------------------------------------------------------------------ outbox flush

// Readings are buffered and sent in a batch every report_s (control asks with takeSendRequest).
// Once a round starts it continues, batch after batch, until the buffer is empty.
static bool sendRound = true;  // true at start-up / reconnect: send any backlog right away
// What the meter sent and got acknowledged (Get meter info -> "tx"): shows a stuck queue from the meter's side.
static struct {
  uint32_t batches = 0, acks = 0, lastLen = 0, first = 0, last = 0, ackSeq = 0, sentMs = 0, ackMs = 0;
} txd;

#ifndef OUTBOX_FAST_ITEMS
#define OUTBOX_FAST_ITEMS 30
#endif
#ifndef OUTBOX_FAST_EVERY_MS
#define OUTBOX_FAST_EVERY_MS 5000
#endif
static uint32_t fastKickMs = 0;

static void flushOutbox() {
  if (control::takeSendRequest()) sendRound = true;
  if (!outbox::count()) {
    sendRound = false;
    return;
  }
  // A backlog does not wait for the next report_s: from OUTBOX_FAST_ITEMS items waiting a round starts at once (at most every
  // OUTBOX_FAST_EVERY_MS), so memory is freed and the server gets the data sooner.
  if (!sendRound && outbox::count() >= OUTBOX_FAST_ITEMS && msSince(fastKickMs) >= OUTBOX_FAST_EVERY_MS) {
    fastKickMs = millis();
    sendRound = true;
  }
  if (!sendRound) return;
  if (awaitingAck && msSince(sentAtMs) < ACK_TIMEOUT_MS) return;
  std::vector<outbox::Item> items;
  outbox::nextBatch(items, leafMode ? MESH_BATCH_MAX : mqttMode ? min<int>(OUTBOX_BATCH_MAX, 25) : OUTBOX_BATCH_MAX, 8192);  // one message is about 8 KB: do not copy more
  if (items.empty()) {
    if (outbox::dropAcked()) Serial.println("[net] queue held items below the acknowledged number: dropped");
    return;
  }
  if (items[0].kind == outbox::EVT) {
    txt(items[0].json);
  } else {
    // A batch of readings of many channels can be tens of KB: one message is kept to about 8 KB (heap, TLS buffers, proxies)
    int wf = rssi();  // Wi-Fi signal for the server's Online symbol (0 = not on Wi-Fi: a mesh leaf has none)
    String msg = "{\"t\":\"tel\",";
    if (wf < 0) msg += "\"wf\":" + String(wf) + ",";
    msg += "\"items\":[";
    msg.reserve(8700);
    size_t used = 0;
    for (size_t i = 0; i < items.size(); i++) {
      if (i && msg.length() + items[i].json.length() > 8192) {
        items.resize(i);
        break;
      }
      if (i) msg += ',';
      msg += items[i].json;
      used++;
    }
    msg += "]}";
    txt(msg);
  }
  sentMaxSeq = items.back().seq;
  txd.batches++;
  txd.first = items.front().seq;
  txd.last = items.back().seq;
  txd.lastLen = items.size();
  txd.sentMs = millis();
  awaitingAck = true;
  sentAtMs = millis();
}

// ------------------------------------------------------------------ messages

static void sendHello() {
  JsonDocument doc;
  doc["t"] = "hello";
  if (rssi() < 0) doc["wf"] = rssi();  // Wi-Fi signal (dBm), absent for a mesh leaf
  doc["fw"] = FW_VERSION;
  doc["fw_type"] = FW_TYPE;
  doc["hw"] = HW_NAME;
  ota::stateJson(doc["ota"].to<JsonObject>());
  doc["proto"] = PROTO_VERSION;
  doc["boot"] = store::bootCount();
  doc["up"] = sys::uptimeS();
  doc["tv"] = timekeep::valid() ? 1 : 0;
  doc["ts"] = timekeep::now();
  {
    StateLock l;
    doc["cfg_ver"] = g.cfg.ver;
  }
  JsonObject caps = doc["caps"].to<JsonObject>();
  fillCaps(caps);
  control::stateJson(doc["state"].to<JsonObject>());
  hwp::stateJson(doc["hwp"].to<JsonObject>());  // hardware profile in use (docs/protocol.md §12)
  sendJson(doc);
  lastStateVer = control::stateVersion();
}

static void sendState() {
  JsonDocument doc;
  doc["t"] = "state";
  control::stateJson(doc.as<JsonObject>());
  sendJson(doc);
  lastStateVer = control::stateVersion();
  lastStateSentMs = millis();
}

static void markOffline() {
  StateLock l;
  if (g.paired && !g.offlineSinceMs) {
    g.offlineSinceMs = millis();
    if (everOnline && !lostEpoch) {
      lostEpoch = timekeep::valid() ? timekeep::now() : 1;
      control::emitEvent("server_lost");
    }
  }
}

// Answer to the server's "Get meter info".

// What config.h of this meter says (the generator's "Start from this meter" and [Download device config.h]): the parts, pins and
// defaults that are not part of the hardware profile. Names are the fields of the server's config.h generator form.
static void fillCfgH(JsonObject h) {
  h["pin_sda"] = PIN_I2C_SDA;
  h["pin_scl"] = PIN_I2C_SCL;
  h["i2c_hz"] = I2C_FREQ_HZ;
  h["pin_led"] = PIN_LED;
  h["led"] = LED_BRIGHTNESS;
  h["rtc"] = (bool)HAS_DS3231;
  h["tamper"] = (bool)TAMPER_ENABLE;
  h["pin_tamper"] = PIN_TAMPER;
  h["ups"] = (bool)UPS_ENABLE;
  h["pin_ups"] = PIN_UPS;
  h["ups_level"] = UPS_ACTIVE_LEVEL == HIGH ? "HIGH" : "LOW";
  h["ds18b20"] = (bool)TEMP_DS18B20;
  h["pin_temp"] = PIN_TEMP;
  h["ds_max"] = TEMP_MAX_SENSORS;
  temp::shtJson(h["sht"].to<JsonArray>());
  h["battery"] = (bool)BATTERY_ENABLE;
  h["pin_battery"] = PIN_BATTERY_ADC;
  h["bat_div"] = BATTERY_DIVIDER;
  h["bat_empty"] = BATTERY_V_EMPTY;
  h["bat_full"] = BATTERY_V_FULL;
  h["net_ws"] = (bool)NET_WEBSOCKET;
  h["net_mqtt"] = (bool)NET_MQTT;
  h["mesh"] = (bool)MESH_ENABLE;
  h["ap_pass_id"] = (bool)AP_PASSWORD_IS_DEVICE_ID;
  h["read_s"] = DEFAULT_READ_S;
  h["report_s"] = DEFAULT_REPORT_S;
  h["hw_info"] = HW_INFO;
  static const char *DRV[] = {"", "RELAY_PCF8574", "RELAY_XL9535", "RELAY_GPIO", "RELAY_MCP23017"};
  JsonArray rl = h["relays"].to<JsonArray>();
  String gp;
  for (uint8_t k = 0; k < hw::RELAY_BOARD_COUNT; k++) {
    const auto &b = hw::RELAY_BOARD[k];
    JsonObject o = rl.add<JsonObject>();
    o["driver"] = b.driver < 5 ? DRV[b.driver] : "";
    o["addr"] = b.address;
    o["n"] = b.relays;
    o["high"] = (bool)b.activeHigh;
  }
  for (uint8_t i = 0; i < hw::RELAY_GPIO_COUNT; i++) gp += (i ? ", " : "") + String((int)hw::GPIO_PIN[i]);
  h["gpio_pins"] = gp;
  h["pin_drdy"] = PIN_DRDY;
  h["drdy"] = PIN_DRDY >= 0;
}

static void sendInfo() {
  JsonDocument doc;
  doc["t"] = "info";
  doc["ip"] = ipAddress();
  doc["link"] = linkMode();
  doc["transport"] = mqttMode ? "mqtt" : "websocket";
  if (mqttlink::cfg().host.length())
    doc["mqtt"] = String(mqttlink::cfg().enabled ? "" : "(off) ") + mqttlink::cfg().host + ":" + mqttlink::cfg().port;
  if (leafMode) {
    doc["gateway"] = mesh::gatewayId();
    doc["mesh_ch"] = mesh::channel();
  } else {
    doc["leaves"] = mesh::leafCount();
  }
  doc["ssid"] = WiFi.SSID();
  doc["wifi_net"] = onBackup ? "backup" : "main";
  if (store::hasWifi2()) doc["wifi2"] = store::wifi2Ssid();
  doc["rssi"] = WiFi.RSSI();
  doc["mac"] = WiFi.macAddress();
  doc["heap"] = ESP.getFreeHeap();
  doc["heap_min"] = ESP.getMinFreeHeap();
  doc["psram"] = ESP.getPsramSize();
  doc["psram_free"] = ESP.getFreePsram();
  doc["fw"] = FW_VERSION;
  doc["hw"] = HW_NAME;
  doc["hw_info"] = HW_INFO;
  doc["sensor"] = SENSOR_NAME;
  {
    StateLock l;
    doc["sensor_detail"] = String("rbAmp ") + g.variant + ", " + g.nch + " channel(s)";
  }
  doc["relay_board"] = relays::summary();
  doc["sensor_boards"] = rbamp::boardSummary();
  if (TEMP_ENABLE) doc["temp_sensors"] = temp::summary();
  doc["clamps"] = rbamp::clampSummary();
  doc["kind"] = METER_KIND;
  doc["chip"] = ESP.getChipModel();
  doc["flash"] = ESP.getFlashChipSize();
  doc["core"] = ESP.getSdkVersion();
  fillCfgH(doc["cfgh"].to<JsonObject>());
  doc["fw_sha"] = ota::runningSha();
  {
    nvs_stats_t st;  // a full settings store (NVS) makes writes fail silently: counters and settings are then not saved
    if (nvs_get_stats(nullptr, &st) == ESP_OK) {
      JsonObject n = doc["nvs"].to<JsonObject>();
      n["used"] = (uint32_t)st.used_entries;
      n["free"] = (uint32_t)st.free_entries;
      n["total"] = (uint32_t)st.total_entries;
    }
  }
  {
    JsonObject tx = doc["tx"].to<JsonObject>();  // the meter's side of the queue
    tx["batches"] = txd.batches;
    tx["acks"] = txd.acks;
    tx["first"] = txd.first;
    tx["last"] = txd.last;
    tx["items"] = txd.lastLen;
    tx["ack_seq"] = txd.ackSeq;
    tx["await"] = awaitingAck;
    tx["acked"] = outbox::ackedSeq();
    tx["seq"] = store::currentSeq();
    tx["sent_ago"] = txd.batches ? (msSince(txd.sentMs)) / 1000 : -1;
    tx["ack_ago"] = txd.acks ? (msSince(txd.ackMs)) / 1000 : -1;
    std::vector<outbox::Item> head;
    outbox::nextBatch(head, 1);
    if (!head.empty()) {
      tx["head_seq"] = head[0].seq;
      tx["head_kind"] = head[0].kind == outbox::EVT ? "evt" : "tel";
      tx["head_len"] = head[0].json.length();
    }
  }
  ota::webJson(doc["ota"].to<JsonObject>());  // phase / failure reason of a firmware update, readable while the event queue is stuck
  doc["uptime"] = sys::uptimeS();
  {
    uint32_t pu;
    if (sys::prevUp(pu)) doc["prev_up"] = pu;  // how long the run before this boot lasted
  }
  doc["boot"] = store::bootCount();
  doc["outbox"] = outbox::count();
  doc["time_src"] = timekeep::sourceName();
  doc["clock"] = timekeep::valid() ? timekeep::now() : 0;  // the meter's clock
  int64_t rtc = timekeep::rtcNow();
  if (rtc >= 0) doc["rtc"] = (uint32_t)rtc;  // DS3231 fitted: its own time (0 = not readable)
  doc["stack"] = sys::stackReport();
  doc["relay_sw"] = control::relaySwitches();
  doc["i2c_recov"] = i2cbus::recoveries();  // times a stuck I2C bus had to be freed since start
  doc["reset"] = sys::lastReset() + (sys::safeMode ? " - SAFE MODE (mesh + DS3231 off)" : "");  // an error stays until replaced / cleared
  doc["boot_reset"] = String(sys::resetReason()) + (sys::crashText()[0] ? String(" [") + sys::crashText() + "]" : String());  // this boot only
  if (sys::errorKept()) doc["reset_kept"] = true;
  if (battery::enabled()) {
    float v = battery::volts();
    doc["bat_v"] = serialized(String(v, 2));
    doc["bat_pct"] = battery::percent(v);
  }
  sendJson(doc);
}

static void cmdAck(uint32_t ref, bool ok, const char *err) {
  JsonDocument doc;
  doc["t"] = "cmd_ack";
  doc["ref"] = ref;
  doc["ok"] = ok;
  if (err) doc["err"] = err;
  sendJson(doc);
}

// Answer to a hardware profile command: `fill` adds the "res" object.
static void cmdAckRes(uint32_t ref, bool ok, const char *err, const char *detail, void (*fill)(JsonObject, void *), void *ctx) {
  JsonDocument doc;
  doc["t"] = "cmd_ack";
  doc["ref"] = ref;
  doc["ok"] = ok;
  if (err) doc["err"] = err;
  if (detail && detail[0]) doc["detail"] = detail;
  if (fill) fill(doc["res"].to<JsonObject>(), ctx);
  sendJson(doc);
}

struct HwRes {
  const char *state;
  int inS;
  uint8_t *found;
  uint8_t n;
};
static void fillHwProfileRes(JsonObject o, void *p) {
  HwRes *r = (HwRes *)p;
  o["state"] = r->state;
  if (r->inS) o["in_s"] = r->inS;
}
static void fillScanRes(JsonObject o, void *p) {
  HwRes *r = (HwRes *)p;
  JsonArray all = o["found"].to<JsonArray>(), rb = o["rbamp"].to<JsonArray>();
  if (rbamp::scanFlooded()) o["flood"] = true;  // every address ACKed: "found" holds only the ones that also returned data
  for (uint8_t i = 0; i < r->n; i++) {
    all.add(r->found[i]);
    if (r->found[i] >= 0x50 && r->found[i] <= 0x57 && rbamp::isRbamp(r->found[i])) rb.add(r->found[i]);
  }
  JsonArray mods = o["modules"].to<JsonArray>();  // identity + live data of every rbAmp found (Update Device I/O page)
  for (uint8_t i = 0; i < r->n; i++) {
    if (r->found[i] < 0x50 || r->found[i] > 0x57) continue;
    JsonObject m = mods.add<JsonObject>();
    m["addr"] = r->found[i];
    if (!rbamp::describe(r->found[i], m)) mods.remove(mods.size() - 1);
  }
}

static void goOnline() {
  sendRound = true;  // backlog from the offline time goes out now
  {
    StateLock l;
    g.net = NET_ONLINE;
    g.offlineSinceMs = 0;
    g.lastAckMs = millis();
  }
  if (lostEpoch) {
    uint32_t since = lostEpoch > 1 ? lostEpoch : 0;  // 1 = lost while the clock was unknown
    control::emitEvent("server_back", [](JsonObject o, void *p) {
      if (*(uint32_t *)p) o["since"] = *(uint32_t *)p;
    }, &since);
    lostEpoch = 0;
  }
  everOnline = true;
  reconnectMs = 2000;
}

static void handleCommand(JsonObject m) {
  const char *c = m["c"] | "";
  uint32_t ref = m["ref"] | 0;
  const char *err = nullptr;
  bool ok = true;
  int8_t ch = m["ch"].is<int>() ? (int8_t)m["ch"].as<int>() : (int8_t)-1;  // absent = all / shared
  if (!strcmp(c, "relay")) {
    ok = control::setRelay(ch < 0 ? 0 : ch, m["on"] | false, "server", err);
    if (!ok) led::flash(led::FLASH_REJECT);
  } else if (!strcmp(c, "renew")) {
    control::renew(ch, "manual");
  } else if (!strcmp(c, "aux")) {
    ok = (m["auto"] | false) ? auxrelay::resume(m["i"] | 0, "server", err)
                             : auxrelay::set(m["i"] | 0, m["on"] | false, "server", err);
  } else if (!strcmp(c, "end")) {
    control::endSessions(ch);
  } else if (!strcmp(c, "send_now")) {
    control::reportNow();
  } else if (!strcmp(c, "add_energy")) {
    ok = control::addEnergy(m["ch"] | 0, m["e"] | -1.0, m["used"] | -1.0, m["rid"] | 0u, err);
  } else if (!strcmp(c, "reset_trip")) {
    control::resetTrip(ch, "server", m["by"] | "");
  } else if (!strcmp(c, "reboot")) {
    int s = m["delay_s"] | 60;
    if (s < 0 || s > 3600) {
      ok = false;
      err = "bad_delay";
    } else {
      control::scheduleReboot(s);
      sys::setPending(2, m["note"] | "");
    }
  } else if (!strcmp(c, "clear_reset")) {
    sys::clearLastReset(m["note"] | "");
  } else if (!strcmp(c, "reboot_cancel")) {
    sys::setPending(0, "");
    ok = control::cancelReboot();
    if (!ok) err = "no_reboot";
  } else if (!strcmp(c, "get_state")) {
    sendState();
  } else if (!strcmp(c, "disable") || !strcmp(c, "enable")) {
    control::setDisabled(!strcmp(c, "disable"));
  } else if (!strcmp(c, "get_info")) {
    sendInfo();
  } else if (!strcmp(c, "set_mqtt")) {
    // New broker settings from the server. Acknowledge on the current link, then reconnect with them. If
    // the broker cannot be reached for MQTT_FALLBACK_MS the meter falls back to the WebSocket for a while.
    mqttlink::Cfg mc;
    if (!NET_MQTT) {
      ok = false;
      err = "no_mqtt";
    } else if (mqttlink::fromJson(m, mc, err)) {
      cmdAck(ref, true, nullptr);
      if (!leafMode) ws.loop();
      delay(300);
      mqttlink::save(mc);
      forceWsUntilMs = 0;
      Serial.printf("[net] MQTT settings changed by the server (%s)\n", mc.enabled ? mc.host.c_str() : "off");
      if (!leafMode) stopWs();
      return;
    } else {
      ok = false;
    }
  } else if (!strcmp(c, "set_wifi")) {
    // New Wi-Fi from the server: tried for 20 s and saved only if it connects; else back to the old one.
    // "slot": "backup" = the backup network: saved as it is (it cannot be tried without leaving the main
    // one); an empty ssid removes it.
    String ssid = m["ssid"] | "", pass = m["pass"] | "";
    bool backup = !strcmp(m["slot"] | "main", "backup");
    if (ssid.length() > 32 || (!backup && ssid.length() < 1) || (pass.length() && (pass.length() < 8 || pass.length() > 63))) {
      ok = false;
      err = "bad_wifi";
    } else if (backup) {
      store::setWifi2(ssid, pass);
      Serial.printf("[net] backup Wi-Fi %s by the server\n", ssid.length() ? "set" : "removed");
    } else if (leafMode) {
      ok = false;
      err = "mesh_leaf";
    } else {
      cmdAck(ref, true, nullptr);
      ws.loop();
      delay(300);
      wifiFromServer = true;
      tryWifi(ssid, pass);
      return;
    }
  } else if (!strcmp(c, "hw_profile") && ota::busy()) {
    ok = false;
    err = "busy";
  } else if (!strcmp(c, "hw_profile")) {
    char detail[64];
    HwRes r = {"", 0, nullptr, 0};
    ok = hwp::onProfile(m, err, detail, sizeof(detail), r.state, r.inS);
    cmdAckRes(ref, ok, err, ok ? nullptr : detail, ok ? fillHwProfileRes : nullptr, &r);
    return;
  } else if (!strcmp(c, "sensor_check")) {
    // Zero & Tare wizard: measure the raw values of a channel for >= 10 readings (>= 10 s); the result comes as an
    // event "sensor_check" (docs/protocol.md §13.1).
    int n = m["n"] | 10;
    ok = control::startSensorCheck(ch < 0 ? 0 : (uint8_t)ch, (uint8_t)(n < 0 ? 10 : n > 255 ? 255 : n), err);
  } else if (!strcmp(c, "ota")) {
    ok = ota::onCommand(m, err);  // docs/protocol.md §14.3
    if (ok) sys::setPending(1, m["note"] | "");
  } else if (!strcmp(c, "hw_cancel")) {
    ok = hwp::onCancel();
    if (!ok) err = "nothing_pending";
  } else if (!strcmp(c, "i2c_scan")) {
    uint8_t found[64];
    HwRes r = {"", 0, found, 0};
    r.n = rbamp::scan(found, sizeof(found));
    cmdAckRes(ref, true, nullptr, nullptr, fillScanRes, &r);
    return;
  } else if (!strcmp(c, "rbamp_addr")) {
    int from = m["from"] | -1, to = m["to"] | -1;
    if (from < 0x50 || from > 0x57 || to < 0x50 || to > 0x57 || from == to) {
      ok = false;
      err = "bad_address";
    } else if (control::anySessionRunning()) {
      ok = false;
      err = "busy";  // the module restarts: not while a session runs
    } else if (!rbamp::isRbamp(from)) {
      ok = false;
      err = "no_reply";
    } else if (i2cbus::present(to)) {
      ok = false;
      err = "addr_in_use";
    } else {
      Serial.printf("[net] rbAmp address 0x%02X -> 0x%02X (server)\n", from, to);
      String msg;
      ok = rbamp::changeAddress(from, to, msg) && rbamp::isRbamp(to);
      if (!ok) err = "no_reply";
    }
  } else if (!strcmp(c, "remove")) {
    cmdAck(ref, true, nullptr);
    if (!leafMode) ws.loop();
    delay(200);
    sys::factoryReset("removed by server");
    return;
  } else {
    ok = false;
    err = "unknown_cmd";
  }
  cmdAck(ref, ok, err);
}

static void handleMessage(const char *payload, size_t len) {
  JsonDocument doc;
  if (deserializeJson(doc, payload, len)) return;
  JsonObject m = doc.as<JsonObject>();
  const char *t = m["t"] | "";
  if (m["time"].is<uint32_t>()) timekeep::set(m["time"].as<uint32_t>(), TS_SERVER);

  if (!strcmp(t, "welcome")) {
    helloDone = true;
    ota::confirm();  // a freshly installed firmware is good once the server answers
    linkTrySinceMs = 0;  // connected: the MQTT fallback timer starts again at the next loss
    goOnline();
    Serial.println("[net] online");
  } else if (!strcmp(t, "ack")) {
    uint32_t last = m["last_seq"] | 0;
    bool progress = awaitingAck && last >= sentMaxSeq;
    outbox::ackUpTo(last);
    txd.acks++;
    txd.ackSeq = last;
    txd.ackMs = millis();
    if (last >= sentMaxSeq) awaitingAck = false;
    if (progress) led::flash(led::FLASH_ACK);
    StateLock l;
    g.lastAckMs = millis();
    g.lastSyncEpoch = timekeep::valid() ? timekeep::now() : 0;
  } else if (!strcmp(t, "cfg")) {
    MeterConfig c;
    String err;
    JsonDocument ack;
    ack["t"] = "cfg_ack";
    ack["ver"] = m["ver"] | 0;
    if (parseConfig(m["cfg"], c, err)) {
      c.ver = m["ver"] | 0;
      control::applyConfig(c);
      ack["ok"] = true;
      led::flash(led::FLASH_CONFIG);
      Serial.printf("[net] config v%u applied\n", (unsigned)c.ver);
    } else {
      ack["ok"] = false;
      ack["err"] = err;
      led::flash(led::FLASH_REJECT);
    }
    sendJson(ack);
  } else if (!strcmp(t, "cmd")) {
    handleCommand(m);
  } else if (!strcmp(t, "rehello")) {
    // MQTT: the server restarted while we stayed connected to the broker. Introduce ourselves again.
    helloDone = false;
    awaitingAck = awaitingPong = false;
    sendHello();
  } else if (!strcmp(t, "pong")) {
    awaitingPong = false;
  } else if (!strcmp(t, "link_key")) {
    store::setLinkKey(m["key"] | "");  // needed to talk through the mesh later
  } else if (!strcmp(t, "bye")) {
    int code = m["code"] | 0;
    if (code == 4403) {
      sys::factoryReset("removed by server (4403)");
    } else if (code == 4401) {
      Serial.println("[net] server rejected our credentials; re-pair needed");
      StateLock l;
      g.unauthorized = true;
    }
  }
}

void meshToServer(const char *json, size_t len) {
  if (leafMode || !wsConnected) return;
  String s;
  s.concat(json, len);
  txt(s);  // WebSocket, or wrapped + signed through the MQTT broker
}

void meshDeliver(const char *json, size_t len) { handleMessage(json, len); }

void meshChannel(uint8_t ch) {
  // Our hotspot must use the same radio channel as the gateway (single radio).
  if (g.apActive) {
    uint8_t cur;
    wifi_second_chan_t second;
    esp_wifi_get_channel(&cur, &second);
    if (cur != ch) WiFi.softAP(apSsid().c_str(), store::apPassword().c_str(), ch);
  } else {
    esp_wifi_set_channel(ch, WIFI_SECOND_CHAN_NONE);
  }
}

// One protocol message from the server (WebSocket text frame, or a verified MQTT message).
static void serverText(const char *payload, size_t len) {
  // Messages for our mesh leaves are forwarded as they are (they are signed by the server).
  JsonDocument filter, head;
  filter["t"] = true;
  filter["d"] = true;
  if (!deserializeJson(head, payload, len, DeserializationOption::Filter(filter))) {
    const char *t = head["t"] | "";
    if (!strcmp(t, "via") || !strcmp(t, "via_pair_res")) {
      mesh::toLeaf(payload, len, head["d"] | "", t[3] == '_');
      return;
    }
  }
  handleMessage(payload, len);
}

static void onWsEvent(WStype_t type, uint8_t *payload, size_t len) {
  switch (type) {
    case WStype_CONNECTED:
      wsConnected = true;
      helloDone = false;
      awaitingAck = awaitingPong = false;
      lastPingMs = millis();
#if NET_MQTT
      if (mqttMode) {  // WebSocket to the broker is up: log in; hello follows when the broker is ready
        mqttlink::onWsConnected(ws);
        break;
      }
#endif
      Serial.println("[net] WebSocket connected");
      sendHello();
      break;
    case WStype_DISCONNECTED:
      if (wsConnected) Serial.println("[net] WebSocket disconnected");
      wsConnected = helloDone = false;
#if NET_MQTT
      mqttlink::reset();
#endif
      reconnectMs = min<uint32_t>(reconnectMs * 2, 60000);
      ws.setReconnectInterval(reconnectMs + (esp_random() % 1000));
      break;
    case WStype_TEXT:
      sys::crumb(sys::CR_NET, "ws: message");
      if (!mqttMode) serverText((const char *)payload, len);
      break;
#if NET_MQTT
    case WStype_BIN: {  // MQTT packets from the broker
      if (!mqttMode) break;
      sys::crumb(sys::CR_NET, "mqtt: packet");
      String inner;
      for (size_t n = len;; n = 0) {
        mqttlink::Result r = mqttlink::onBinary(ws, payload, n, inner);
        if (r == mqttlink::NOTHING) break;
        if (r == mqttlink::READY) sendHello();
        else if (r == mqttlink::MESSAGE) serverText(inner.c_str(), inner.length());
        else if (r == mqttlink::REFUSED) {
          ws.disconnect();
          break;
        }
      }
      break;
    }
#endif
    default:
      break;
  }
}

static void startWs() {
  ws.onEvent(onWsEvent);
  ws.setReconnectInterval(reconnectMs);
  linkTrySinceMs = millis();
  mqttMode = false;
#if NET_MQTT
  // MQTT when the server gave us a broker; the WebSocket while MQTT is not set up (or did not work).
  mqttMode = mqttlink::active() && (!NET_WEBSOCKET || !forceWsUntilMs || (int32_t)(millis() - forceWsUntilMs) >= 0);
  if (mqttMode) {
    forceWsUntilMs = 0;
    mqttlink::start(ws);
    wsStarted = true;
    return;
  }
#endif
#if NET_WEBSOCKET
  static String headers;
  headers = "Authorization: Bearer " + store::deviceId() + "." + srv.secret + "\r\nX-PM-Proto: 1";
  ws.setExtraHeaders(headers.c_str());
  ws.onEvent(onWsEvent);
  ws.setReconnectInterval(reconnectMs);
  if (srv.tls) {
    if (srv.insecure) ws.beginSSL(srv.host.c_str(), srv.port, "/ws/device", "", "");
    else ws.beginSslWithCA(srv.host.c_str(), srv.port, "/ws/device", ROOT_CA_PEM, "");
  } else {
    ws.begin(srv.host.c_str(), srv.port, "/ws/device", "");
  }
  wsStarted = true;
  Serial.printf("[net] connecting to %s://%s:%u/ws/device\n", srv.tls ? "wss" : "ws", srv.host.c_str(), srv.port);
#endif
}

static void onlineWork() {
  uint32_t now = millis();
  if (msSince(now, lastPingMs) > WS_PING_INTERVAL_MS) {
    txt("{\"t\":\"ping\"}");
    lastPingMs = pingSentMs = now;
    awaitingPong = true;
  }
  if (awaitingPong && msSince(now, pingSentMs) > WS_PONG_TIMEOUT_MS) {
    Serial.println("[net] no pong, reconnecting");
    awaitingPong = false;
    if (leafMode) {
      mesh::leafReset();  // find a (maybe other) gateway
      helloDone = linkWasUp = false;
    } else {
      ws.disconnect();
    }
    return;
  }
  sys::crumb(sys::CR_NET, "online: outbox");
  flushOutbox();
  sys::crumb(sys::CR_NET, "online");
  if (control::stateVersion() != lastStateVer && msSince(now, lastStateSentMs) > 500) sendState();
}

static void serverLoop() {
  bool paired, unauthorized;
  {
    StateLock l;
    paired = g.paired;
    unauthorized = g.unauthorized;
  }
  if (!paired || unauthorized) {
    stopWs();
    setNet(NET_NOT_PAIRED);
    return;
  }
  if (!NET_WEBSOCKET && !mqttlink::active()) {  // MQTT-only build without broker settings yet
    setNet(NET_CONNECTING);
    return;
  }
  outbox::setLowMem(ota::busy());  // readings and events keep coming meanwhile (sessions and guards run on): they go to flash
  if (ota::busy()) {  // a firmware update has the memory and the network to itself: no second TLS connection meanwhile
    if (wsStarted) stopWs();
    return;
  }
  if (!wsStarted) {
    sys::crumb(sys::CR_NET, "server: ws start");
    store::loadServer(srv);
    startWs();
  }
  sys::crumb(sys::CR_NET, "server: ws.loop");
  ws.loop();
#if NET_MQTT
  if (mqttMode) mqttlink::loop(ws);
#endif
  sys::crumb(sys::CR_NET, "server");

  if (!helloDone) {
    setNet(NET_CONNECTING);
    markOffline();
    if (!linkTrySinceMs) linkTrySinceMs = millis() | 1;
#if NET_MQTT && NET_WEBSOCKET
    // The broker cannot be reached (wrong settings, broker down): use the server's WebSocket for a while,
    // so the meter stays reachable and the settings can be corrected from the server.
    if (mqttMode && WiFi.status() == WL_CONNECTED && linkTrySinceMs && msSince(linkTrySinceMs) > MQTT_FALLBACK_MS) {
      Serial.println("[mqtt] no connection through the broker: using the WebSocket for now");
      forceWsUntilMs = millis() + MQTT_RETRY_MS;
      if (!forceWsUntilMs) forceWsUntilMs = 1;
      stopWs();
    }
#endif
    return;
  }
#if NET_MQTT && NET_WEBSOCKET
  // On the WebSocket only because MQTT failed: go back to the broker when the retry time is up.
  if (!mqttMode && forceWsUntilMs && (int32_t)(millis() - forceWsUntilMs) >= 0 && mqttlink::active()) {
    Serial.println("[mqtt] trying the broker again");
    stopWs();
    return;
  }
#endif

  onlineWork();
}

// Leaf: same protocol, through a gateway meter.
static void leafLoop() {
  bool paired, unauthorized;
  {
    StateLock l;
    paired = g.paired;
    unauthorized = g.unauthorized;
  }
  if (!paired || unauthorized) {
    setNet(NET_NOT_PAIRED);
    return;
  }
  uint32_t now = millis();
  if (!mesh::leafLinked()) {
    linkWasUp = helloDone = false;
    setNet(NET_CONNECTING);
    markOffline();
    return;
  }
  if (!linkWasUp) {
    linkWasUp = true;
    awaitingAck = awaitingPong = false;
    lastPingMs = helloSentMs = now;
    sendHello();
  }
  if (!helloDone) {
    setNet(NET_CONNECTING);
    markOffline();
    if (msSince(now, helloSentMs) > 10000) {  // no welcome yet: say hello again
      helloSentMs = now;
      sendHello();
    }
    return;
  }
  if (helloAgain) {  // capabilities changed (live clamp change): the server learns the new ones
    helloAgain = false;
    sendHello();
  }
  onlineWork();
}

// ------------------------------------------------------------------ task

// ------------------------------------------------------------------ mesh mode (Auto role)

static void enterLeaf() {
  Serial.println("[net] no Wi-Fi: switching to mesh (leaf)");
  leafMode = true;
  leafSinceMs = noLinkSinceMs = millis();
  stopWs();
  helloDone = linkWasUp = false;
  WiFi.setAutoReconnect(false);
  WiFi.disconnect();
  startAp();  // the meter's own page stays reachable on its hotspot
  mesh::setGateway(false);
  mesh::startLeaf();
}

static void exitLeaf() {
  Serial.println("[net] leaving mesh: trying Wi-Fi again");
  mesh::stopLeaf();
  leafMode = false;
  helloDone = linkWasUp = false;
  WiFi.setAutoReconnect(true);
  if (store::hasWifi()) WiFi.begin(store::wifiSsid().c_str(), store::wifiPass().c_str());
  wifiDownSinceMs = lastWifiRetryMs = millis();
  wifiRetryFromLeaf = true;
}

static void modeLoop() {
#if !MESH_ENABLE
  return;
#endif
  static uint32_t lastCheck = 0;
  uint32_t now = millis();
  if (msSince(now, lastCheck) < 2000) return;  // settings live in NVS: no need to read them every loop
  lastCheck = now;
  bool meshAllowed = store::meshRole() == 0;  // Auto
  if (!leafMode) {
    if (WiFi.status() == WL_CONNECTED) wifiRetryFromLeaf = false;
    // First loss: give Wi-Fi 90 s. A retry coming from the mesh: only a short try, then back.
    uint32_t wait = wifiRetryFromLeaf ? MESH_WIFI_TRY_MS : MESH_LEAF_AFTER_MS;
    bool wifiGone = store::hasWifi() && WiFi.status() != WL_CONNECTED && wifiDownSinceMs &&
                    msSince(now, wifiDownSinceMs) > wait;
    bool configured = store::hasAdmin() && (store::meshOnly() || store::hasWifi());
    if (meshAllowed && configured && !testing && (store::meshOnly() || wifiGone)) enterLeaf();
  } else {
    // Leaf: with a working gateway link, try Wi-Fi only every 10 min (the mesh is fine meanwhile);
    // without one for 2 min, try Wi-Fi sooner (the mesh is not helping).
    if (mesh::leafLinked()) noLinkSinceMs = 0;
    else if (!noLinkSinceMs) noLinkSinceMs = now;
    bool canWifi = store::hasWifi() && !store::meshOnly();
    bool retry = mesh::leafLinked() ? msSince(now, leafSinceMs) > MESH_WIFI_RETRY_MS
                                    : msSince(now, noLinkSinceMs) > MESH_NOLINK_RETRY_MS;
    if (!meshAllowed || (canWifi && retry)) exitLeaf();
  }
}

void begin() {
  pairLock = xSemaphoreCreateMutex();
  mqttlink::begin();
  WiFi.persistent(false);
  WiFi.setAutoReconnect(true);
  WiFi.setHostname(("power-" + store::deviceId()).c_str());
  {
    StateLock l;
    g.paired = store::loadServer(srv);
  }
  if (store::hasWifi()) {
    WiFi.mode(WIFI_STA);
    WiFi.begin(store::wifiSsid().c_str(), store::wifiPass().c_str());
    lastWifiRetryMs = millis();
    setNet(NET_WIFI_CONNECTING);
  } else {
    startAp();
    setNet(NET_SETUP_AP);
  }
  mesh::begin();
}

void task(void *) {
  for (;;) {
    sys::heartbeat(sys::HB_NET);
    outbox::maintain();  // flash nearly full: thin / delete the oldest buffered data in small steps
    sys::crumb(sys::CR_NET, "mode");
    modeLoop();
    sys::crumb(sys::CR_NET, "wifi");
    if (!leafMode) wifiLoop();
    bool pending;
    PairRequest r;
    xSemaphoreTake(pairLock, portMAX_DELAY);
    pending = pairPending;
    if (pending) {
      r = pairReq;
      pairPending = false;
    }
    xSemaphoreGive(pairLock);
    if (pending) {
      sys::crumb(sys::CR_NET, "pair");
      doPair(r);
    }
    if (meshPairPending && (int32_t)(millis() - meshPairDeadline) > 0) {
      meshPairPending = false;
      setPairStatus("The gateway meter did not answer. Try again.");
    }

    sys::crumb(sys::CR_NET, "mesh");
    mesh::loop();
    sys::heartbeat(sys::HB_NET);  // a gateway search can take a few seconds
    if (leafMode) {
      sys::crumb(sys::CR_NET, "leaf");
      leafLoop();
    } else if (WiFi.status() == WL_CONNECTED) {
      sys::crumb(sys::CR_NET, "server");
      serverLoop();
    } else {
      if (wsStarted) stopWs();
      helloDone = false;
      markOffline();
    }
    // Auto role: an online meter also relays for nearby leaf meters.
    static uint8_t role = store::meshRole();  // changing the role restarts the meter
    sys::crumb(sys::CR_NET, "gateway role");
    mesh::setGateway(!leafMode && helloDone && WiFi.status() == WL_CONNECTED && role == 0);
    vTaskDelay(pdMS_TO_TICKS(10));
  }
}

}  // namespace net
