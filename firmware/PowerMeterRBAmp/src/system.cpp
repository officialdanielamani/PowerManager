#include "system.h"
#include "elapsed.h"

#include "auxrelay.h"
#include "mqttlink.h"

#include <esp_attr.h>
#include <esp_idf_version.h>
#include <esp_system.h>
#include <esp_timer.h>
#include <Preferences.h>

#include "app_state.h"
#include "outbox.h"
#include "storage.h"

namespace sys {

// Seconds since boot from the 64-bit timer: millis() / 1000 starts again at 0 after 49.7 days.
uint32_t uptimeS() { return (uint32_t)(esp_timer_get_time() / 1000000LL); }

// "45 s", "12 min 5 s", "6 h 12 min (22320 s)", "3 d 3 h 52 min (273120 s)" for the Last reset text
static void fmtUp(uint32_t s, char *b, size_t n) {
  unsigned long d = s / 86400, h = s % 86400 / 3600, m = s % 3600 / 60, sec = s % 60;
  if (d) snprintf(b, n, "%lu d %lu h %lu min (%lu s)", d, h, m, (unsigned long)s);
  else if (h) snprintf(b, n, "%lu h %lu min (%lu s)", h, m, (unsigned long)s);
  else if (m) snprintf(b, n, "%lu min %lu s", m, sec);
  else snprintf(b, n, "%lu s", sec);
}

static volatile uint32_t beats[HB_COUNT];
static const uint32_t HB_LIMIT_MS[HB_COUNT] = {180000, 60000};  // net may block on TLS/HTTP

void factoryReset(const char *why) {
  Serial.printf("[system] FACTORY RESET (%s)\n", why);
  {
    StateLock l;
    g.factoryResetPending = true;
  }
  outbox::clear();
  store::factoryReset();
  auxrelay::wipe();
  mqttlink::wipe();
  delay(1500);  // let the LED show white flashing
  ESP.restart();
}

static uint8_t pendKind = 0;      // a restart the server asked for (RAM until the restart)
static char pendNote[48] = "";
static uint32_t pendMs = 0;
void setPending(uint8_t kind, const char *note) {
  pendKind = kind;
  strncpy(pendNote, note ? note : "", sizeof(pendNote) - 1);
  pendNote[sizeof(pendNote) - 1] = 0;
  pendMs = millis();
}
static void commitPending() {  // written to flash only now, just before the restart (a cancelled / failed request leaves nothing)
  if (!pendKind || msSince(pendMs) > (pendKind == 1 ? 21600000UL : 7200000UL)) return;  // a note older than this (6 h update, 2 h reboot) is no longer about this restart
  Preferences p;
  if (!p.begin("rst", false)) return;
  p.putUChar("rk", pendKind);
  p.putString("rn", pendNote);
  p.end();
}

void reboot(uint32_t delayMs) {
  commitPending();
  delay(delayMs);
  ESP.restart();
}

void heartbeat(uint8_t task) { beats[task] = millis(); }

TaskHandle_t taskHandles[4] = {nullptr, nullptr, nullptr, nullptr};
static const char *TASK_NAMES[4] = {"control", "led", "net", "web"};

String stackReport() {
  String s = "Stack free:";
  for (int i = 0; i < 4; i++) {
    if (!taskHandles[i]) continue;
    // ESP-IDF reports the high-water mark in bytes
    s += String(" ") + TASK_NAMES[i] + " " + String((unsigned)uxTaskGetStackHighWaterMark(taskHandles[i])) + " B";
  }
  return s;
}

void checkStacks() {
  static uint32_t lastMs = 0;
  if (millis() - lastMs < 60000) return;
  lastMs = millis();
  for (int i = 0; i < 4; i++) {
    if (taskHandles[i] && uxTaskGetStackHighWaterMark(taskHandles[i]) < 1024)
      Serial.printf("[system] WARNING: task %s has only %u B of stack left\n", TASK_NAMES[i],
                    (unsigned)uxTaskGetStackHighWaterMark(taskHandles[i]));
  }
}

void checkHeartbeats() {
  for (int i = 0; i < HB_COUNT; i++) {
    uint32_t b = beats[i];
    if (!b) continue;
    // Signed difference: the task may beat after millis() is read here (a few microseconds later), then b is slightly AHEAD of
    // "now"; an unsigned subtraction would give ~4.29 billion ms and restart a healthy meter (seen as "stuck for 4294967 s").
    int32_t stuckMs = (int32_t)(millis() - b);
    if (stuckMs <= (int32_t)HB_LIMIT_MS[i]) continue;
    b = beats[i];  // read again: only a task that still has not beaten counts
    stuckMs = (int32_t)(millis() - b);
    if (stuckMs <= (int32_t)HB_LIMIT_MS[i]) continue;
    Serial.printf("[system] task %d stuck for %ld ms, restarting\n", i, (long)stuckMs);
    char upTxt[48];
    fmtUp(uptimeS(), upTxt, sizeof(upTxt));
    {  // a restart the meter chose itself because of a problem: it stays in "Last reset" like a crash (the reset reason alone is just "restart")
      Preferences p;
      if (p.begin("rst", false)) {
        p.putString("err", String("LR:") + (unsigned long)store::bootCount() + " Soft watchdog: task " + (i == HB_NET ? "net" : "web") + " stuck for " + String((long)(stuckMs / 1000)) + " s, the meter restarted itself [up " + upTxt + "]");
        p.end();
      }
    }
    delay(100);
    ESP.restart();
  }
}

// ------------------------------------------------------------------ crash breadcrumbs

static const uint32_t CRASH_MAGIC = 0x504D4352;  // "PMCR"
struct CrashInfo {
  uint32_t magic;
  uint32_t upS;      // uptime of the run, updated every second
  uint32_t minHeap;  // lowest free heap of the run
  uint8_t streak;    // crashes in a row soon after boot
  char where[CR_COUNT][28];
};
RTC_NOINIT_ATTR static CrashInfo crash;
bool safeMode = false;
static esp_reset_reason_t reason = ESP_RST_UNKNOWN;
static String stickyErr;   // an error of an earlier (or this) boot, kept until a new error or the server clears it
static String bootNote;    // this boot was asked by the server: "Firmware update (admin 2026-12-21 14:02)"
static String clearedTxt;  // after clear_reset, until the next boot
static bool crashedNow = false;
static bool prevUpKnown = false;  // the uptime of the run before this boot (RTC memory; lost after a power-on)
static uint32_t prevUpS = 0;
bool prevUp(uint32_t &s) {
  s = prevUpS;
  return prevUpKnown;
}
static char crashTxt[200] = "";  // where the previous run crashed (shown on the meter info page)
const char *crashText() { return crashTxt; }
static const char *SLOT_NAMES[CR_COUNT] = {"boot step", "loop", "net", "web", "control", "led"};

void crumb(uint8_t slot, const char *where) {
  if (slot >= CR_COUNT) return;
  strncpy(crash.where[slot], where, sizeof(crash.where[slot]) - 1);
  crash.where[slot][sizeof(crash.where[slot]) - 1] = 0;
}

const char *resetReason() {
  if (reason == ESP_RST_SW && bootNote.length()) return bootNote.c_str();
  switch (reason) {
    case ESP_RST_POWERON: return "power on";
    case ESP_RST_EXT: return "reset pin";
    case ESP_RST_SW: return "restart";
    case ESP_RST_PANIC: return "CRASH (panic)";
    case ESP_RST_INT_WDT: return "CRASH (interrupt watchdog)";
    case ESP_RST_TASK_WDT: return "CRASH (task watchdog)";
    case ESP_RST_WDT: return "CRASH (watchdog)";
    case ESP_RST_BROWNOUT: return "brownout (supply voltage dropped)";
    case ESP_RST_DEEPSLEEP: return "deep sleep";
#if ESP_IDF_VERSION_MAJOR >= 5
    case ESP_RST_USB: return "USB reset";
#endif
    default: return "unknown";
  }
}

String lastReset() {
  if (stickyErr.length()) return stickyErr;
  if (clearedTxt.length()) return clearedTxt;
  return String(resetReason());
}
bool errorKept() { return stickyErr.length() && !crashedNow; }
void clearLastReset(const char *note) {
  Preferences p;
  if (p.begin("rst", false)) {
    p.remove("err");
    p.end();
  }
  stickyErr = "";
  clearedTxt = String("Clear by server") + (note && note[0] ? String(" (") + note + ")" : String());
}

void bootCheck() {
  reason = esp_reset_reason();
  bool crashed = reason == ESP_RST_PANIC || reason == ESP_RST_INT_WDT || reason == ESP_RST_TASK_WDT ||
                 reason == ESP_RST_WDT || reason == ESP_RST_BROWNOUT;
  bool valid = crash.magic == CRASH_MAGIC && reason != ESP_RST_POWERON;
  prevUpKnown = valid;
  prevUpS = valid ? crash.upS : 0;
  Serial.printf("[boot] reset reason: %s\n", resetReason());
  if (valid) Serial.printf("[boot] the previous run lasted %lu s\n", (unsigned long)prevUpS);
  if (valid && crashed) {
    Serial.println("[crash] ===== the previous run crashed =====");
    Serial.printf("[crash] after %lu s of uptime, lowest free heap %lu B\n", (unsigned long)crash.upS,
                  (unsigned long)crash.minHeap);
    for (int i = 0; i < CR_COUNT; i++) {
      crash.where[i][sizeof(crash.where[i]) - 1] = 0;
      Serial.printf("[crash]   %-9s : %s\n", SLOT_NAMES[i], crash.where[i][0] ? crash.where[i] : "-");
    }
    Serial.println("[crash] (send these lines with the crash log)");
    crash.streak = crash.upS < 120 ? crash.streak + 1 : 1;
    char upTxt[48];
    fmtUp(crash.upS, upTxt, sizeof(upTxt));
    int n = snprintf(crashTxt, sizeof(crashTxt), "up %s, heap min %lu B", upTxt, (unsigned long)crash.minHeap);
    for (int i = 0; i < CR_COUNT && n > 0 && n < (int)sizeof(crashTxt); i++)
      if (crash.where[i][0]) n += snprintf(crashTxt + n, sizeof(crashTxt) - n, "; %s: %s", SLOT_NAMES[i], crash.where[i]);
  } else {
    crash.streak = valid ? crash.streak : 0;
    if (reason == ESP_RST_POWERON || reason == ESP_RST_EXT) crash.streak = 0;
  }
  crashedNow = crashed;
  {  // restart asked by the server (noted before it) and the error that stays in "Last reset"
    Preferences p;
    if (p.begin("rst", false)) {
      uint8_t rk = p.getUChar("rk", 0);
      String rn = rk ? p.getString("rn", "") : String();
      if (rk) {
        p.remove("rk");
        p.remove("rn");
      }
      if (crashed) {
        uint32_t prevBoot = 0;  // boot number of the run that crashed (store::begin() has not counted this boot yet)
        Preferences q;
        if (q.begin("pm", true)) {
          prevBoot = q.getUInt("boot", 0);
          q.end();
        }
        String e = (prevBoot ? String("LR:") + prevBoot + " " : String()) + resetReason() + (crashTxt[0] ? String(" [") + crashTxt + "]" : String());
        if (e.length() > 230) e = e.substring(0, 230);
        String keep = p.getString("err", "");
        if (crash.streak > 3 && keep.length()) {
          stickyErr = keep;  // a crash loop: keep the first error, no flash write at every boot
        } else {
          p.putString("err", e);
          stickyErr = e;
        }
      } else {
        stickyErr = p.getString("err", "");
      }
      p.end();
      if (reason == ESP_RST_SW && rk) bootNote = String(rk == 1 ? "Firmware update" : "Get reboot server") + (rn.length() ? " (" + rn + ")" : "");
    }
  }
  safeMode = crash.streak >= 3;
  if (safeMode)
    Serial.printf("[boot] SAFE MODE: %u crashes in a row, starting without mesh and DS3231\n",
                  (unsigned)crash.streak);
  crash.magic = CRASH_MAGIC;
  crash.upS = 0;
  crash.minHeap = ESP.getFreeHeap();
  memset(crash.where, 0, sizeof(crash.where));
}

void bootDone() { crumb(CR_BOOT, "done"); }

void tick() {
  static uint32_t last = 0;
  uint32_t now = millis();
  if (msSince(now, last) < 1000) return;
  last = now;
  crash.upS = uptimeS();
  crash.minHeap = ESP.getMinFreeHeap();
  if (crash.upS >= 120 && crash.streak) crash.streak = 0;  // stable run: next boot is normal
}

}  // namespace sys
