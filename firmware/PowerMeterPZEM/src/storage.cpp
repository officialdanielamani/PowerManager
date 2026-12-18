#include "storage.h"

#include "../config.h"

#include <Preferences.h>
#include <esp_random.h>
#include <mbedtls/sha256.h>

namespace store {

static Preferences ident;  // identity, never wiped
static Preferences pm;     // everything else
static String sDeviceId, sApPass;
static uint32_t sBoot = 0;
static uint32_t sSeq = 0, sSeqReserved = 0;
static SemaphoreHandle_t sSeqLock;
static const uint32_t SEQ_BLOCK = 200;

static const char *ID_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ";
static const char *PW_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789";

static void sha256(const uint8_t *data, size_t len, uint8_t out[32]) {
  mbedtls_sha256(data, len, out, 0);
}

static String hashPassword(const String &salt, const String &pass) {
  uint8_t h[32];
  String s = salt + ":" + pass;
  sha256((const uint8_t *)s.c_str(), s.length(), h);
  for (int i = 0; i < 2000; i++) sha256(h, sizeof(h), h);  // slow down brute force a little
  char hex[65];
  for (int i = 0; i < 32; i++) sprintf(hex + i * 2, "%02x", h[i]);
  return String(hex);
}

static String randomString(const char *alphabet, int len) {
  String s;
  int n = strlen(alphabet);
  for (int i = 0; i < len; i++) s += alphabet[esp_random() % n];
  return s;
}

// Flashing a different firmware type on this ESP32 (PZEM AC / PZEM DC / rbAmp multi-channel): the
// sessions, kWh counters, relay / trip state and config of the old firmware mean nothing to the new
// one. Clear them (Wi-Fi, admin login, pairing, "disabled" and the sequence numbers stay). The server
// sees the new type and keeps the old history as an archived meter.
static void checkFirmwareType() {
  String prev = pm.getString("fwtype", "");
  if (prev == FW_TYPE) return;
  if (prev.length()) {
    static const char *KEYS[] = {"cfg", "s_sid", "s_start", "s_e0", "s_stat", "s_over", "s_end", "s_stop", "s_tare",
                                 "want", "tripped", "wantm", "tripm", "energy", "nch", "sidc", "started",
                                 "ss0", "ss1", "ss2", "ss3", "ss4", "ss5", "ss6", "nxd"};
    for (const char *k : KEYS) pm.remove(k);
    Serial.printf("[store] firmware type changed (%s -> %s): old sessions / kWh / relay state cleared\n",
                  prev.c_str(), FW_TYPE);
  }
  pm.putString("fwtype", FW_TYPE);
}
void begin() {
  sSeqLock = xSemaphoreCreateMutex();
  ident.begin("ident", false);
  pm.begin("pm", false);

  sDeviceId = ident.getString("devid", "");
  if (sDeviceId.length() != 9) {
    uint64_t mac = ESP.getEfuseMac();
    uint8_t h[32];
    sha256((const uint8_t *)&mac, sizeof(mac), h);
    sDeviceId = "";
    for (int i = 0; i < 8; i++) sDeviceId += ID_ALPHABET[h[i] % strlen(ID_ALPHABET)];
    ident.putString("devid", sDeviceId);
  }
  sApPass = ident.getString("appass", "");
  if (sApPass.length() < 8) {
    sApPass = randomString(PW_ALPHABET, 8);
    ident.putString("appass", sApPass);
  }
  checkFirmwareType();
  sBoot = pm.getUInt("boot", 0) + 1;
  pm.putUInt("boot", sBoot);

  // Sequence numbers are reserved in blocks so NVS is not written for every item.
  sSeqReserved = pm.getUInt("seqres", 0);
  sSeq = sSeqReserved;
}

String deviceId() { return sDeviceId; }
String apPassword() {
#if AP_PASSWORD_IS_DEVICE_ID
  return sDeviceId;  // 8 characters, meets the WPA2 minimum
#else
  return sApPass;
#endif
}
uint32_t bootCount() { return sBoot; }

bool hasWifi() { return pm.getString("wssid", "").length() > 0; }
String wifiSsid() { return pm.getString("wssid", ""); }
String wifiPass() { return pm.getString("wpass", ""); }
void setWifi(const String &ssid, const String &pass) {
  pm.putString("wssid", ssid);
  pm.putString("wpass", pass);
}

bool hasWifi2() { return pm.getString("wssid2", "").length() > 0; }
String wifi2Ssid() { return pm.getString("wssid2", ""); }
String wifi2Pass() { return pm.getString("wpass2", ""); }
void setWifi2(const String &ssid, const String &pass) {
  if (!ssid.length()) {
    pm.remove("wssid2");
    pm.remove("wpass2");
    return;
  }
  pm.putString("wssid2", ssid);
  pm.putString("wpass2", pass);
}

bool hasAdmin() { return pm.getString("auser", "").length() > 0; }
String adminUser() { return pm.getString("auser", ""); }
void setAdmin(const String &user, const String &pass) {
  String salt = randomString(PW_ALPHABET, 16);
  String u = user;
  u.toLowerCase();
  pm.putString("auser", u);
  pm.putString("asalt", salt);
  pm.putString("ahash", hashPassword(salt, pass));
}
bool checkAdmin(const String &user, const String &pass) {
  String u = user;
  u.toLowerCase();
  if (!hasAdmin() || u != adminUser()) return false;
  return hashPassword(pm.getString("asalt", ""), pass) == pm.getString("ahash", "x");
}

bool loadServer(Server &s) {
  s.host = pm.getString("shost", "");
  s.port = pm.getUShort("sport", 443);
  s.tls = pm.getBool("stls", true);
  s.insecure = pm.getBool("sinsec", false);
  s.secret = pm.getString("ssecret", "");
  return s.host.length() > 0 && s.secret.length() > 0;
}
void saveServer(const Server &s) {
  pm.putString("shost", s.host);
  pm.putUShort("sport", s.port);
  pm.putBool("stls", s.tls);
  pm.putBool("sinsec", s.insecure);
  pm.putString("ssecret", s.secret);
}
void clearSecret() { pm.remove("ssecret"); }

struct CfgBlob {
  uint8_t version;
  MeterConfig c;
};

bool loadConfig(MeterConfig &c) {
  CfgBlob b;
  if (pm.getBytesLength("cfg") != sizeof(b)) return false;
  pm.getBytes("cfg", &b, sizeof(b));
  if (b.version != 10) return false;  // other layout: use defaults, the server re-sends the config
  c = b.c;
  return true;
}
void saveConfig(const MeterConfig &c) {
  CfgBlob b;
  b.version = 10;
  b.c = c;
  pm.putBytes("cfg", &b, sizeof(b));
}

// `at` of the last Schedule Next Session carried out: a configuration from the server that still holds that schedule
// (it has not heard of it yet) must not run it again.
uint32_t loadNextDone() { return pm.getUInt("nxd", 0); }
void saveNextDone(uint32_t at) { pm.putUInt("nxd", at); }
void loadSession(SessionState &s) {
  s.sid = pm.getUInt("s_sid", 0);
  s.start = pm.getUInt("s_start", 0);
  s.e0 = pm.getDouble("s_e0", 0);
  s.status = (SessStatus)pm.getUChar("s_stat", SESS_ACTIVE);
  s.over = pm.getBool("s_over", false);
  s.ended = pm.getBool("s_end", s.status != SESS_ACTIVE);
  s.stopReason = pm.getUChar("s_stop", STOP_NONE);
  s.tareKwh = pm.getDouble("s_tare", 0);
  s.startMs = millis();
}
// A changed reset schedule must not end the running session at once: its next reset is counted from this time on (see control.cpp nextReset).
uint32_t loadSchedAnchor(uint8_t) { return pm.getUInt("sa0", 0); }
void saveSchedAnchor(uint8_t, uint32_t t) { pm.putUInt("sa0", t); }
void saveSession(const SessionState &s) {
  pm.putUInt("s_sid", s.sid);
  pm.putUInt("s_start", s.start);
  pm.putDouble("s_e0", s.e0);
  pm.putUChar("s_stat", (uint8_t)s.status);
  pm.putBool("s_over", s.over);
  pm.putBool("s_end", s.ended);
  pm.putUChar("s_stop", s.stopReason);
  pm.putDouble("s_tare", s.tareKwh);
}

void loadFlags(bool &wantOn, bool &tripped) {
  wantOn = pm.getBool("want", true);
  tripped = pm.getBool("tripped", false);
}
void saveFlags(bool wantOn, bool tripped) {
  if (pm.getBool("want", true) != wantOn) pm.putBool("want", wantOn);
  if (pm.getBool("tripped", false) != tripped) pm.putBool("tripped", tripped);
}

bool loadDisabled() { return pm.getBool("disabled", false); }
void saveDisabled(bool d) {
  if (pm.getBool("disabled", false) != d) pm.putBool("disabled", d);
}

uint32_t currentSeq() { return sSeq; }

void raiseSeq(uint32_t atLeast) {
  xSemaphoreTake(sSeqLock, portMAX_DELAY);
  if (sSeq < atLeast) {
    sSeq = atLeast;
    sSeqReserved = sSeq + SEQ_BLOCK;
    pm.putUInt("seqres", sSeqReserved);
  }
  xSemaphoreGive(sSeqLock);
}

uint32_t nextSeq() {
  xSemaphoreTake(sSeqLock, portMAX_DELAY);
  sSeq++;
  if (sSeq >= sSeqReserved) {
    sSeqReserved = sSeq + SEQ_BLOCK;
    pm.putUInt("seqres", sSeqReserved);
  }
  uint32_t v = sSeq;
  xSemaphoreGive(sSeqLock);
  return v;
}

String linkKey() { return pm.getString("lkey", ""); }
void setLinkKey(const String &k) {
  if (pm.getString("lkey", "") != k) pm.putString("lkey", k);
}

static uint32_t sNonce = 0, sNonceReserved = 0;
uint32_t nextLinkNonce() {
  xSemaphoreTake(sSeqLock, portMAX_DELAY);
  if (!sNonceReserved) sNonce = sNonceReserved = pm.getUInt("lnres", 0);
  sNonce++;
  if (sNonce >= sNonceReserved) {
    sNonceReserved = sNonce + 100;
    pm.putUInt("lnres", sNonceReserved);
  }
  uint32_t v = sNonce;
  xSemaphoreGive(sSeqLock);
  return v;
}

uint64_t linkDownLast() { return pm.getULong64("ldn", 0); }
void setLinkDownLast(uint64_t n) { pm.putULong64("ldn", n); }
uint8_t meshRole() { return pm.getUChar("mrole", 0); }
void setMeshRole(uint8_t r) { pm.putUChar("mrole", r); }
bool meshOnly() { return pm.getBool("monly", false); }
void setMeshOnly(bool on) { pm.putBool("monly", on); }

void factoryReset() {
  pm.clear();  // identity + AP password stay in "ident"
}

}  // namespace store
