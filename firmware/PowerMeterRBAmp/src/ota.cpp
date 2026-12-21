#include "ota.h"
#include "elapsed.h"

#include <HTTPClient.h>
#include <Preferences.h>
#include <Update.h>
#include <WiFi.h>
#include <WiFiClient.h>
#include <WiFiClientSecure.h>
#include <esp_ota_ops.h>
#include <esp_partition.h>
#include <mbedtls/sha256.h>

#include "../config.h"
#include "certs.h"
#include "otatag.h"

#ifndef OTA_CONFIRM_MS
#define OTA_CONFIRM_MS 600000UL  // the new firmware must reach the server within this time, else rollback (10 min: a weak link needs time)
#endif
#ifndef OTA_CHUNK_BYTES
#define OTA_CHUNK_BYTES 16384UL  // size of one download piece (Range request): a break loses at most this much
#endif
#ifndef OTA_STALL_MS
#define OTA_STALL_MS 600000UL    // the update fails after this long without a single new byte (the Wi-Fi has to come back in time)
#endif
#ifndef OTA_TLS_FREE
#define OTA_TLS_FREE 52000UL     // a TLS connection needs about this much free heap (2 x 16 KB buffers + handshake) ...
#endif
#ifndef OTA_TLS_BLOCK
#define OTA_TLS_BLOCK 18000UL    // ... and a free block of this size (one 16 KB buffer)
#endif
#define OTA_MAX_BOOTS 3          // unconfirmed boots of a new firmware (crash loops count) before the rollback

namespace ota {

// The tag is a constant of the image the server and the meter can read (otatag.h). tag() is used by the hello, so the
// linker keeps it.
static const char TAG[] = "PMFW" "TAG|" FW_TYPE "|" FW_VERSION "|" HW_NAME "|";
const char *tag() { return TAG; }

static Hooks H = {nullptr, nullptr, nullptr, nullptr, nullptr, nullptr};
enum Phase : uint8_t { IDLE = 0, DOWNLOADING, VERIFYING, REBOOTING, FAILED };
static volatile Phase phase_ = IDLE;
static volatile uint8_t pct_ = 0;
static char why_[24] = "";
static char ver_[24] = "";          // version being installed
static volatile bool newState_ = false;
static uint8_t lastPct_ = 255;
static Phase lastPhase_ = IDLE;

static bool trial_ = false;         // running a freshly installed firmware that the server has not confirmed yet
static uint32_t trialSince_ = 0;
static char tried_[24] = "";        // after a rollback: the version that did not work
static char rbWhy_[24] = "";

// ---- request of the current update (copied from the command)
static String path_;
static char sha_[65];
static uint32_t size_ = 0;

static volatile bool startPending_ = false;   // the command is accepted, the download task is not started yet (tick())
static uint32_t startAt_ = 0;

static const esp_partition_t *nextSlot() { return esp_ota_get_next_update_partition(nullptr); }

static void setFailed(const char *why) {
  strlcpy(why_, why, sizeof(why_));
  phase_ = FAILED;
  newState_ = true;
}

static void rollback(const char *why) {
  Preferences p;
  p.begin("ota", false);
  String prev = p.getString("prev", "");
  String tv = p.getString("try", "");
  p.remove("try");
  p.remove("tagv");
  p.remove("boots");
  p.putString("rb", why);
  p.putString("rbver", tv);
  p.end();
  const esp_partition_t *part = prev.length() ? esp_partition_find_first(ESP_PARTITION_TYPE_APP, ESP_PARTITION_SUBTYPE_ANY, prev.c_str()) : nullptr;
  Serial.printf("[ota] ROLLBACK (%s) to %s\n", why, part ? part->label : "?");
  if (part) esp_ota_set_boot_partition(part);
  delay(300);
  ESP.restart();
}

void begin(const Hooks &hooks) {
  H = hooks;
  Preferences p;
  p.begin("ota", false);
  String tv = p.getString("try", "");
  if (tv.length()) {
    String tg = p.getString("tagv", "");
    if (tg.length() && tg != FW_VERSION) {  // the note of an update whose image never became the boot slot (power cut): not a trial
      p.remove("try");
      p.remove("tagv");
      p.remove("boots");
      tv = "";
    }
  }
  if (tv.length()) {
    uint8_t boots = p.getUChar("boots", 0) + 1;
    p.putUChar("boots", boots);
    p.end();
    if (boots > OTA_MAX_BOOTS) rollback("boots");  // does not return
    trial_ = true;
    trialSince_ = millis();
    strlcpy(ver_, tv.c_str(), sizeof(ver_));
    Serial.printf("[ota] new firmware %s on trial (boot %u)\n", ver_, boots);
    return;
  }
  String rb = p.getString("rb", "");
  if (rb.length()) {
    strlcpy(rbWhy_, rb.c_str(), sizeof(rbWhy_));
    strlcpy(tried_, p.getString("rbver", "").c_str(), sizeof(tried_));
  }
  p.end();
}

void capsJson(JsonObject o) {
  const esp_partition_t *s = nextSlot();
  o["slot"] = s ? s->size : 0;
  otatag::Layout l;
  for (esp_partition_iterator_t it = esp_partition_find(ESP_PARTITION_TYPE_ANY, ESP_PARTITION_SUBTYPE_ANY, nullptr); it; it = esp_partition_next(it)) {
    const esp_partition_t *x = esp_partition_get(it);
    l.add((uint8_t)x->type, (uint8_t)x->subtype, x->address, x->size);
  }
  char b[9];
  snprintf(b, sizeof(b), "%08x", (unsigned)l.crc);
  o["layout"] = b;
  o["tag"] = tag();
}

// SHA-256 of the firmware image this meter is running now (the same value as the SHA-256 of the .bin file that was installed,
// so the Firmware page can tell whether the meter runs the file in front of you). Worked out once (about 0.2 s), then kept.
const char *runningSha() {
  static char sha[65] = "";
  if (!sha[0]) {
    uint8_t h[32];
    const esp_partition_t *p = esp_ota_get_running_partition();
    if (p && esp_partition_get_sha256(p, h) == ESP_OK) {
      for (int i = 0; i < 32; i++) snprintf(sha + 2 * i, 3, "%02x", h[i]);
    } else {
      strcpy(sha, "?");
    }
  }
  return sha;
}

void stateJson(JsonObject o) {
  o["state"] = trial_ ? "trial" : rbWhy_[0] ? "rolled_back" : "ok";
  o["ver"] = FW_VERSION;
  o["sha"] = runningSha();
  if (rbWhy_[0]) {
    o["why"] = rbWhy_;
    o["tried"] = tried_;
  }
}

bool busy() { return phase_ == DOWNLOADING || phase_ == VERIFYING || phase_ == REBOOTING; }

static bool hexEq(const uint8_t *d, const char *hex) {
  for (int i = 0; i < 32; i++) {
    char b[3];
    snprintf(b, sizeof(b), "%02x", d[i]);
    if (strncasecmp(b, hex + 2 * i, 2)) return false;
  }
  return true;
}

// A TLS connection is not tried while the heap is too small for it (it would fail after a long handshake and fragment the heap
// more): the meter waits up to `ms` for the memory of the closed server connection to come back.
static bool memLow(bool tls) {
  return tls && (ESP.getFreeHeap() < OTA_TLS_FREE || ESP.getMaxAllocHeap() < OTA_TLS_BLOCK);
}
static void waitMem(bool tls, uint32_t ms) {
  uint32_t t0 = millis();
  while (memLow(tls) && msSince(t0) < ms) {
    Serial.printf("[ota] waiting for memory: free %u B, largest block %u B\n", (unsigned)ESP.getFreeHeap(), (unsigned)ESP.getMaxAllocHeap());
    vTaskDelay(pdMS_TO_TICKS(2000));
  }
}

static void task(void *) {
  String host;
  uint16_t port = 0;
  bool tls = false, insecure = false;
  if (!H.server || !H.server(host, port, tls, insecure)) {
    setFailed("no_server");
    vTaskDelete(nullptr);
    return;
  }
  String url = String(tls ? "https://" : "http://") + host + ":" + port + path_;
  if (H.freeMem) H.freeMem();
  if (!Update.begin(size_, U_FLASH)) {
    setFailed("flash_begin");
    vTaskDelete(nullptr);
    return;
  }
  mbedtls_sha256_context sha;
  mbedtls_sha256_init(&sha);
  mbedtls_sha256_starts(&sha, 0);
  otatag::Scan scan;
  uint8_t buf[1024];
  uint32_t got = 0, lastProgress = millis();
  uint8_t tries = 0;
  const char *fail = nullptr;
  char netWhy[24] = "timeout";  // the last network problem: what is reported when the connection never comes back
  Serial.printf("[ota] downloading %s (%u bytes, pieces of %u)\n", path_.c_str(), (unsigned)size_, (unsigned)OTA_CHUNK_BYTES);
  {  // the connection objects live in this block: whatever the result, the connection is closed and its TLS memory is free
    // again before the check, the restart or a failure is handled (a reused connection would otherwise stay open and keep ~40 KB)
    WiFiClientSecure secure;
    WiFiClient plain;
    if (tls) {
      if (insecure) secure.setInsecure();
      else secure.setCACert(ROOT_CA_PEM);
    }
    WiFiClient *cl = tls ? (WiFiClient *)&secure : &plain;
    HTTPClient http;
    http.setReuse(true);  // one connection for the pieces (no new TLS handshake for each)
    http.setTimeout(15000);
    http.setConnectTimeout(10000);
    waitMem(tls, 60000);  // the server connection is closed by now; its buffers come back
    lastProgress = millis();
    // The image comes in small pieces (HTTP Range). A break in the connection costs one piece at most: the next request resumes at the
    // byte where the last one stopped (the SHA-256 and the flash write go on from there). Only a long time without any progress
    // (OTA_STALL_MS) fails the update.
    while (got < size_ && !fail) {
      if (msSince(lastProgress) > OTA_STALL_MS) {
        fail = netWhy;
        break;
      }
      if (WiFi.status() != WL_CONNECTED) {  // the Wi-Fi comes back by itself
        strlcpy(netWhy, "no_wifi", sizeof(netWhy));
        vTaskDelay(pdMS_TO_TICKS(1000));
        continue;
      }
      waitMem(tls, 10000);
      uint32_t from = got;
      uint32_t to = min((uint32_t)size_ - 1, from + (uint32_t)OTA_CHUNK_BYTES - 1);
      bool ok = false;
      if (http.begin(*cl, url)) {
        char rg[40];
        snprintf(rg, sizeof(rg), "bytes=%u-%u", (unsigned)from, (unsigned)to);
        http.addHeader("Range", rg);
        int code = http.GET();
        if (code == 206 || (code == 200 && from == 0)) {
          uint32_t want = (code == 206) ? (to - from + 1) : size_;  // an old server sends the whole file with 200
          if ((uint32_t)http.getSize() != want) {
            strlcpy(netWhy, "size", sizeof(netWhy));
          } else {
            WiFiClient *s = http.getStreamPtr();
            uint32_t end = from + want, lastData = millis();
            while (got < end) {
              size_t avail = s->available();
              if (!avail) {
                if (!s->connected() || msSince(lastData) > 20000) {
                  strlcpy(netWhy, "timeout", sizeof(netWhy));
                  break;
                }
                vTaskDelay(pdMS_TO_TICKS(5));
                continue;
              }
              size_t n = s->readBytes(buf, min(avail, min(sizeof(buf), (size_t)(end - got))));
              if (!n) continue;
              lastData = millis();
              mbedtls_sha256_update(&sha, buf, n);
              scan.feed(buf, n);
              if (Update.write(buf, n) != n) {
                fail = "flash_write";
                break;
              }
              got += n;
              lastProgress = millis();
              pct_ = (uint8_t)((uint64_t)got * 100 / size_);
              newState_ = true;  // tick() reports every 10 %
              vTaskDelay(1);
            }
            ok = got >= end;
          }
        } else if (code == 200) {  // the server ignored the range in the middle of the file: cannot resume
          fail = "range";
        } else if (code >= 400 && code < 500 && code != 408 && code != 429) {  // token expired / refused: nothing to wait for
          snprintf(netWhy, sizeof(netWhy), "http_%d", code);
          fail = netWhy;
        } else {
          if (code < 0 && memLow(tls)) strlcpy(netWhy, "low_mem", sizeof(netWhy));  // the connection failed for want of heap
          else snprintf(netWhy, sizeof(netWhy), code < 0 ? "net_%d" : "http_%d", code < 0 ? -code : code);
        }
        http.end();
      } else {
        strlcpy(netWhy, "bad_url", sizeof(netWhy));
      }
      if (fail) break;
      if (ok) {
        tries = 0;
        continue;
      }
      cl->stop();  // start the next try on a fresh connection
      if (got > from) tries = 0;  // it moved: the break is not counted
      if (tries < 8) tries++;
      uint32_t wait = 1000UL << min<uint8_t>(tries, 4);  // 2, 4, 8, 16, 16 ... s
      Serial.printf("[ota] break at %u/%u (%s), free heap %u B, next try in %u s\n", (unsigned)got, (unsigned)size_, netWhy,
                    (unsigned)ESP.getFreeHeap(), (unsigned)(wait / 1000));
      vTaskDelay(pdMS_TO_TICKS(wait));
    }
    http.end();
    cl->stop();
  }
  uint8_t digest[32];
  mbedtls_sha256_finish(&sha, digest);
  mbedtls_sha256_free(&sha);
  if (!fail) {
    phase_ = VERIFYING;
    newState_ = true;
    if (!hexEq(digest, sha_)) fail = "sha256";
    else if (!scan.found() || strcmp(scan.type, FW_TYPE)) fail = "wrong_type";
    else {
      // The rollback note (slot we came from, version on trial) is written and read back BEFORE the image becomes the boot slot: a power
      // cut in between would otherwise start the new firmware without its rollback guard, and a full settings memory (NVS) would
      // lose the note without anyone noticing.
      const esp_partition_t *run = esp_ota_get_running_partition();
      String prev = run ? run->label : "";
      Preferences p;
      bool noted = p.begin("ota", false);
      if (noted) {
        p.putString("prev", prev);
        p.putString("try", ver_);
        p.putString("tagv", scan.ver);  // the version inside the image: a note whose image never became the boot slot is told by it
        p.putUChar("boots", 0);
        p.remove("rb");
        p.remove("rbver");
        noted = p.getString("prev", "x") == prev && p.getString("try", "") == String(ver_);
        if (!noted) {
          p.remove("try");
          p.remove("tagv");
        }
        p.end();
      }
      if (!noted) {
        fail = "nvs";
      } else if (!Update.end(true)) {
        fail = "flash_end";
        Preferences q;
        q.begin("ota", false);
        q.remove("try");  // nothing was installed: no trial
        q.remove("tagv");
        q.end();
      }
    }
  }
  if (fail) {
    Update.abort();
    setFailed(fail);
    Serial.printf("[ota] failed: %s\n", fail);
    vTaskDelete(nullptr);
    return;
  }
  Serial.printf("[ota] installed %s, restarting\n", ver_);
  phase_ = REBOOTING;
  pct_ = 100;
  newState_ = true;
  // Only now, with the new firmware installed, sessions end (or continue, per channel) and relays go off. A failed download
  // leaves everything running as before.
  if (H.prepare) H.prepare();
  vTaskDelay(pdMS_TO_TICKS(4000));  // the event goes out first
  if (H.restart) H.restart();
  ESP.restart();
}

bool onCommand(JsonObjectConst m, const char *&err) {
  err = nullptr;
  if (busy()) {
    err = "busy";
    return false;
  }
  const char *path = m["path"] | "";
  const char *sha = m["sha256"] | "";
  const char *ver = m["ver"] | "";
  const char *type = m["type"] | "";
  uint32_t size = m["size"] | 0;
  if (path[0] != '/' || strlen(sha) != 64 || !ver[0] || !size) {
    err = "bad_request";
    return false;
  }
  if (strcmp(type, FW_TYPE)) {
    err = "wrong_type";
    return false;
  }
  const esp_partition_t *slot = nextSlot();
  if (!slot || size > slot->size) {
    err = "too_big";
    return false;
  }
  String h;
  uint16_t pt;
  bool tls, ins;
  if (!H.server || !H.server(h, pt, tls, ins)) {
    err = "no_server";
    return false;
  }
  if (H.wifiUp && !H.wifiUp()) {
    err = "no_wifi";
    return false;
  }
  path_ = path;
  strlcpy(sha_, sha, sizeof(sha_));
  strlcpy(ver_, ver, sizeof(ver_));
  size_ = size;
  pct_ = 0;
  why_[0] = 0;
  lastPct_ = 255;
  lastPhase_ = IDLE;
  phase_ = DOWNLOADING;
  newState_ = true;
  // The download task (12 KB of stack) is started by tick() about 1.5 s from now, when the command is acknowledged and the net task has
  // closed the server connection: its TLS buffers (~35 KB) are free by then, and a meter that is short of heap can still create the task.
  startAt_ = millis() + 1500;
  startPending_ = true;
  return true;
}

void webJson(JsonObject o) {
  stateJson(o);
  const esp_partition_t *s = nextSlot();
  o["slot"] = s ? s->size : 0;
  Phase ph = phase_;
  if (ph != IDLE) {
    o["busy"] = ph == DOWNLOADING ? "downloading" : ph == VERIFYING ? "verifying" : ph == REBOOTING ? "restarting" : "failed";
    o["pct"] = (uint8_t)pct_;
    if (ph == FAILED) o["why"] = why_;
  }
}

void confirm() {
  if (!trial_) {
    if (rbWhy_[0]) {  // the report of a rollback went out with the hello
      Preferences p;
      p.begin("ota", false);
      p.remove("rb");
      p.remove("rbver");
      p.end();
    }
    return;
  }
  Preferences p;
  p.begin("ota", false);
  p.remove("try");
  p.remove("tagv");
  p.remove("boots");
  p.end();
  trial_ = false;
  Serial.printf("[ota] %s confirmed by the server\n", ver_);
  if (H.event) H.event("ota_ok", "ok", 100, nullptr, ver_);
}

void tick() {
  if (startPending_ && (int32_t)(millis() - startAt_) >= 0) {
    if (xTaskCreate(task, "ota", 12288, nullptr, 1, nullptr) == pdPASS) {
      startPending_ = false;
    } else if ((int32_t)(millis() - startAt_) > 30000) {  // no memory for the task even now: the update fails, the meter runs on
      startPending_ = false;
      setFailed("task");
    }
  }
  if (trial_ && msSince(trialSince_) > OTA_CONFIRM_MS) rollback("no_server");  // does not return
  if (!newState_) return;
  Phase ph = phase_;
  uint8_t pc = pct_;
  if (ph == DOWNLOADING && ph == lastPhase_ && lastPct_ != 255 && pc / 10 == lastPct_ / 10) return;  // every 10 %
  newState_ = false;
  lastPhase_ = ph;
  lastPct_ = pc;
  if (!H.event) return;
  if (ph == FAILED) H.event("ota_failed", "failed", pc, why_, ver_);
  else H.event("ota_progress", ph == DOWNLOADING ? "downloading" : ph == VERIFYING ? "verifying" : "rebooting", pc, nullptr, ver_);
}

}  // namespace ota
