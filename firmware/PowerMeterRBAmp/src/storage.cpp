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
                                 "ss0", "ss1", "ss2", "ss3", "ss4", "ss5", "ss6", "auxm",
                                 "hw_act", "hw_try", "hw_boots", "hw_note", "nxd"};  // hw_*: hardware profile (hwprofile.cpp)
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
  if (sDeviceId.length() != 8) {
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
  // Keys that no firmware of this project writes any more (the first per-channel session format and the relay state of the
  // single-channel firmware). They only take entries of the settings memory; remove() on a missing key writes nothing.
  static const char *DEAD[] = {"s_sid", "s_start", "s_e0", "s_stat", "s_over", "s_end", "s_stop", "s_tare",
                               "want", "tripped", "wantm", "tripm", "started", "auxm"};
  for (const char *k : DEAD)
    if (pm.isKey(k)) pm.remove(k);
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
  if (b.version != 108) return false;  // other layout: use defaults, the server re-sends the config
  c = b.c;
  return true;
}
// A firmware update that changes the layout of MeterConfig makes loadConfig() fail (defaults, the server re-sends the config).
// The mode (Shared / Independent) sits near the start of the blob, at the same place in every version: take it from there, so the
// meter does not boot in the wrong mode and end its sessions with "Mode changed" when the server's config arrives.
bool loadSavedMode(uint8_t &mode) {
  CfgBlob probe;
  const size_t off = (size_t)((const uint8_t *)&probe.c.mode - (const uint8_t *)&probe);
  if (pm.getBytesLength("cfg") <= off) return false;
  uint8_t raw[off + 1];
  if (pm.getBytes("cfg", raw, off + 1) != off + 1) return false;
  if (raw[off] != MODE_SHARED && raw[off] != MODE_INDEPENDENT) return false;
  mode = raw[off];
  return true;
}
void saveConfig(const MeterConfig &c) {
  CfgBlob b;
  b.version = 108;
  b.c = c;
  pm.putBytes("cfg", &b, sizeof(b));
}

struct SessBlob {
  uint8_t version;
  SessionState s;
};

void loadSession(uint8_t i, SessionState &s) {
  char key[6];
  snprintf(key, sizeof(key), "ss%u", i);
  SessBlob b;
  s = SessionState();
  if (pm.getBytesLength(key) == sizeof(b)) {
    pm.getBytes(key, &b, sizeof(b));
    if (b.version == 2) s = b.s;
  }
  s.startMs = millis();
}
void saveSession(uint8_t i, const SessionState &s) {
  char key[6];
  snprintf(key, sizeof(key), "ss%u", i);
  SessBlob b;
  b.version = 2;
  b.s = s;
  pm.putBytes(key, &b, sizeof(b));
}
// `at` of the last Schedule Next Session carried out per scope (a channel, the last entry = the whole meter): a configuration
// from the server that still holds that schedule (it has not heard of it yet) must not run it again.
void loadNextDone(uint32_t d[MC_MAX_CH + 1]) {
  if (pm.getBytesLength("nxd") != sizeof(uint32_t) * (MC_MAX_CH + 1) || !pm.getBytes("nxd", d, sizeof(uint32_t) * (MC_MAX_CH + 1)))
    for (int i = 0; i <= MC_MAX_CH; i++) d[i] = 0;
}
void saveNextDone(const uint32_t d[MC_MAX_CH + 1]) { pm.putBytes("nxd", d, sizeof(uint32_t) * (MC_MAX_CH + 1)); }
// A changed reset schedule must not end the running session at once: its next reset is counted from this time on (see control.cpp nextReset).
uint32_t loadSchedAnchor(uint8_t i) {
  char key[6];
  snprintf(key, sizeof(key), "sa%u", i);
  return pm.getUInt(key, 0);
}
void saveSchedAnchor(uint8_t i, uint32_t t) {
  char key[6];
  snprintf(key, sizeof(key), "sa%u", i);
  pm.putUInt(key, t);
}
uint32_t loadSidCounter() { return pm.getUInt("sidc", 0); }
void saveSidCounter(uint32_t n) { pm.putUInt("sidc", n); }
void loadFlags(uint16_t &wantMask, uint16_t &trippedMask) {
  wantMask = pm.getUShort("wantw", 0xFFFF);
  trippedMask = pm.getUShort("tripw", 0);
}
void saveFlags(uint16_t wantMask, uint16_t trippedMask) {
  if (pm.getUShort("wantw", 0xFFFF) != wantMask || !pm.isKey("wantw")) pm.putUShort("wantw", wantMask);
  if (pm.getUShort("tripw", 0) != trippedMask || !pm.isKey("tripw")) pm.putUShort("tripw", trippedMask);
}

void loadEnergy(double e[MC_MAX_CH]) {
  for (int i = 0; i < MC_MAX_CH; i++) e[i] = 0;
  if (pm.getBytesLength("energy") == sizeof(double) * MC_MAX_CH) pm.getBytes("energy", e, sizeof(double) * MC_MAX_CH);
}
void saveEnergy(const double e[MC_MAX_CH]) { pm.putBytes("energy", e, sizeof(double) * MC_MAX_CH); }
uint32_t energyRid(uint8_t ch) { return pm.getUInt((String("er") + ch).c_str(), 0); }
void saveEnergyRid(uint8_t ch, uint32_t rid) { pm.putUInt((String("er") + ch).c_str(), rid); }
uint8_t loadChannels() { return pm.getUChar("nch", 0); }
void saveChannels(uint8_t n) {
  if (pm.getUChar("nch", 0) != n) pm.putUChar("nch", n);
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
