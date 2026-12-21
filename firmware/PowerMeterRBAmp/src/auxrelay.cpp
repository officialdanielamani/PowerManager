#include "auxrelay.h"
#include "elapsed.h"

#include <new>

#include <LittleFS.h>
#include <Preferences.h>

#include "app_state.h"
#include "control.h"
#include "hwmap.h"
#include "temp.h"
#include "timekeep.h"

namespace auxrelay {

enum Mode : uint8_t { M_MANUAL = 0, M_SCHEDULE = 1, M_EVENT = 2 };
enum Src : uint8_t {
  S_TEMP = 0, S_HUM = 1, S_AMP = 2, S_WATT = 3, S_KWH = 4, S_SESSION = 5,
  S_TAMPER = 6, S_TRIP = 7, S_VOLT = 8, S_WIFI = 9, S_SERVER = 10, S_UPS = 11, S_BAT = 12, S_REBOOT = 13, S_RELAY = 14, S_COUNT = 15
};
static const char *MODE_NAME[] = {"manual", "schedule", "event"};
static const char *SRC_NAME[] = {"temp", "hum", "amp", "watt", "kwh", "session", "tamper", "trip", "volt", "wifi", "server", "ups", "bat", "reboot", "relay"};
static const float HYST[] = {1.0f, 2.0f, 0.1f, 10.0f, 0.01f, 0, 0, 0, 0, 0, 0, 0, 2.0f, 0, 0};  // a condition clears this far back
static const uint32_t MIN_SWITCH_MS = 5000;                      // event mode: at most one change per 5 s
static const uint8_t TOTAL = 255;                                 // amp / watt: all channels together
static const uint8_t ANY = 254;                                   // any channel (amp, watt, kWh, session, trip)

struct Sched {
  uint8_t used = 0, on = 1, days = 0x7F;  // days: bit 0 = Monday ... bit 6 = Sunday; 0 = by date (below)
  uint8_t mon = 0, day = 0;               // by date: month 1..12, day 1..31
  uint16_t year = 0;                      // by date: year, 0 = every year
  uint16_t start = 0, end = 0;            // minutes of the local day; end 1439 (23:59) = end of the day
};
struct Rule {
  uint8_t src = S_TEMP, idx = 0, over = 1, on = 1, running = 1;
  float value = 0;
};
static const uint8_t EV_MAX = 3;         // event mode: up to 3 conditions, OR-ed (docs/protocol.md §8)
struct Cfg {
  char name[21] = "";
  uint8_t mode = M_MANUAL, override = 0, elseOn = 0;
  Sched s[SCHED_MAX];
  uint8_t nev = 0;        // conditions used
  uint8_t evOn = 1;       // while ANY condition is true the relay is ON (1) or OFF (0); otherwise the opposite
  Rule ev[EV_MAX];
};
// A schedule for the relay of a MEASURED channel (docs/protocol.md §8): ON / OFF windows like an AUX relay's, but the channel stays
// tied to its session and limits. control.cpp applies a change of the scheduled state to the channel's wish (wantOn); the relay is
// ON only if the session and the limits allow it, so a window that wants ON while the session has ended leaves the channel OFF.
struct ChSched {
  uint8_t used = 0, elseOn = 0;
  Sched s[SCHED_MAX];
};
struct Blob {
  uint8_t version = 5;
  int16_t tz = 0;  // local time = UTC + tz minutes (sent by the server, which knows the time zone)
  Cfg c[MAX];
  ChSched ch[MAX_CH];
};

struct Run {
  bool want = false;      // manual state (persisted)
  bool autoState = false, autoKnown = false;
  bool ovr = false, ovrState = false;  // manual override of the automation
  bool out = false;       // what the relay does now
  bool latched[EV_MAX] = {false, false, false};   // event condition currently true (hysteresis), per condition
  uint32_t lastAutoMs = 0;
  const char *src = nullptr;  // who caused the next change (manual commands)
  char det[28] = "";         // the numbers behind the last automatic change (relay log)
};

static Blob active, staged;
static Run run[MAX];
static bool disabledNow = false;
static uint32_t chGen = 1;
static Preferences prefs;

uint8_t count() { return hw::AUX < MAX ? hw::AUX : MAX; }
const char *name(uint8_t i) { return i < MAX ? active.c[i].name : ""; }

// The relay configuration (6.4 KB) and the relay states live in LittleFS, not in NVS: as an NVS blob the configuration took about 200
// of the 504 usable entries (a 5-page partition, one page always kept free) and, with the config of a 12-channel meter, left no room
// for the OTA rollback note or for the sessions. LittleFS is mounted by outbox::begin() before auxrelay::begin(). A file is replaced
// atomically when it is closed; the size is checked on reading. NVS is only read, once, to carry the values of an older firmware over.
static const char *F_CFG = "/aux.cfg";
static const char *F_WANT = "/aux.want";

static bool fileSave(const char *path, const void *p, size_t n) {
  File f = LittleFS.open(path, "w");
  if (!f) return false;
  size_t w = f.write(static_cast<const uint8_t *>(p), n);
  f.close();
  File g = LittleFS.open(path, "r");  // the size on flash, not the one in RAM
  bool ok = g && w == n && g.size() == n;
  if (g) g.close();
  return ok;
}

static bool fileLoad(const char *path, void *p, size_t n) {
  File f = LittleFS.open(path, "r");
  if (!f) return false;
  bool ok = f.size() == n && f.read(static_cast<uint8_t *>(p), n) == n;
  f.close();
  return ok;
}

static void save() {
  if (!fileSave(F_CFG, &active, sizeof(active))) Serial.printf("[aux] config NOT saved (LittleFS)\n");
}

static void saveWant() {
  uint16_t m = 0;
  for (uint8_t i = 0; i < count(); i++)
    if (run[i].want) m |= 1u << i;
  uint16_t old = 0;
  if (fileLoad(F_WANT, &old, sizeof(old)) && old == m) return;
  if (!fileSave(F_WANT, &m, sizeof(m))) Serial.printf("[aux] relay state NOT saved (LittleFS)\n");
}

// Back to defaults in place: `x = Blob()` builds a 6.4 KB temporary on the stack (it overflowed the 8 KB start-up stack).
static void resetBlob(Blob &b) {
  b.~Blob();
  new (&b) Blob();
}

void begin() {
  bool haveCfg = fileLoad(F_CFG, &active, sizeof(active));
  uint16_t want = 0;
  bool haveWant = fileLoad(F_WANT, &want, sizeof(want));
  // Firmware before 1.2.12 kept both in NVS: take them over once, then free the entries (about 200).
  bool oldNvs = false;  // true: there is something left in NVS to carry over (the empty namespace stays after the clean-up)
  if (prefs.begin("aux", true)) {
    oldNvs = prefs.isKey("cfg") || prefs.isKey("want");
    if (!haveCfg && prefs.getBytesLength("cfg") == sizeof(Blob)) haveCfg = prefs.getBytes("cfg", &active, sizeof(active)) == sizeof(Blob);
    if (!haveWant) want = prefs.getUShort("want", 0);
    prefs.end();
  }
  if (haveCfg && active.version != 5) {  // other layout: defaults, the server re-sends the config
    resetBlob(active);
    haveCfg = false;
  }
  if (oldNvs) {
    bool cfgOk = fileSave(F_CFG, &active, sizeof(active));
    bool wantOk = fileSave(F_WANT, &want, sizeof(want));
    if (cfgOk && wantOk) {
      prefs.begin("aux", false);
      prefs.clear();
      prefs.end();
      Serial.printf("[aux] relay config moved from NVS to LittleFS\n");
    }
  }
  for (uint8_t i = 0; i < count(); i++) run[i].want = want & (1u << i);
  staged = active;
}

void wipe() {
  LittleFS.remove(F_CFG);
  LittleFS.remove(F_WANT);
  prefs.begin("aux", false);
  prefs.clear();
  prefs.end();
}

// ------------------------------------------------------------------ config from the server

static int srcOf(const char *s) {
  for (uint8_t k = 0; k < S_COUNT; k++)
    if (!strcmp(s, SRC_NAME[k])) return k;
  return -1;
}

// "sched": up to 14 windows {on, start, end, days | date} into `out`.
static bool parseSched(JsonArrayConst list, Sched *out, const char *&err) {
  uint8_t k = 0;
  for (JsonObjectConst s : list) {
    if (k >= SCHED_MAX) break;
    int st = s["start"] | -1, en = s["end"] | -1, days = s["days"] | 0x7F;
    JsonArrayConst date = s["date"];  // [year (0 = every year), month, day]: this date instead of week days
    int y = date[0] | 0, mo = date[1] | 0, da = date[2] | 0;
    if (!date.isNull()) days = 0;
    if (st < 0 || st > 1439 || en < 0 || en > 1439 || days < 0 || days > 0x7F ||
        (date.isNull() ? days < 1 : (mo < 1 || mo > 12 || da < 1 || da > 31 || y < 0 || (y && (y < 2020 || y > 2199))))) {
      err = "aux.sched";
      return false;
    }
    out[k].year = y;
    out[k].mon = mo;
    out[k].day = da;
    out[k].used = 1;
    out[k].start = st;
    out[k].end = en;
    out[k].days = days;
    out[k].on = s["on"] | true;
    k++;
  }
  return true;
}

// Does any chain of "mirror" conditions between AUX relays come back to where it started? (AUX1 follows AUX2 follows AUX1 ...)
static bool mirrorLoop(const Blob &b) {
  uint16_t reach[MAX] = {0};
  for (uint8_t i = 0; i < MAX && i < hw::AUX; i++) {
    if (b.c[i].mode != M_EVENT) continue;
    for (uint8_t k = 0; k < b.c[i].nev && k < EV_MAX; k++) {
      const Rule &r = b.c[i].ev[k];
      if (r.src != S_RELAY) continue;
      for (uint8_t j = 0; j < MAX && j < hw::AUX; j++)
        if (hw::auxRelay(j) == r.idx) reach[i] |= 1u << j;
    }
  }
  for (uint8_t m = 0; m < MAX; m++)          // transitive closure
    for (uint8_t i = 0; i < MAX; i++)
      if (reach[i] & (1u << m)) reach[i] |= reach[m];
  for (uint8_t i = 0; i < MAX; i++)
    if (reach[i] & (1u << i)) return true;
  return false;
}

bool parse(JsonArrayConst list, JsonArrayConst chans, int tzMin, const char *&err) {
  static Blob b;  // too big for the stack
  resetBlob(b);
  if (tzMin < -840 || tzMin > 840) {
    err = "tz_min";
    return false;
  }
  b.tz = tzMin;
  for (JsonObjectConst a : list) {
    int i = a["i"] | -1;
    if (i < 0 || i >= MAX) continue;
    Cfg &c = b.c[i];
    strlcpy(c.name, a["name"] | "", sizeof(c.name));
    const char *mode = a["mode"] | "manual";
    c.mode = !strcmp(mode, "schedule") ? M_SCHEDULE : !strcmp(mode, "event") ? M_EVENT : M_MANUAL;
    c.override = a["override"] | false;
    c.elseOn = !strcmp(a["else"] | "off", "on");
    if (!parseSched(a["sched"], c.s, err)) return false;
    // Event conditions: "events": [ ... ] (1..3, OR-ed) with "ev_on" (relay ON while any is true).
    JsonArrayConst evs = a["events"];
    uint8_t n = 0;
    bool evOn = a["ev_on"] | true;
    for (uint8_t k = 0; k < (uint8_t)evs.size(); k++) {
      JsonObjectConst e = evs[k].as<JsonObjectConst>();
      if (k >= EV_MAX) {
        err = "aux.event";
        return false;
      }
      int src = srcOf(e["src"] | "");
      int idx = e["idx"] | 0;
      if (src < 0 || idx < 0 ||
          (src == S_RELAY ? (idx < 1 || idx > hw::RELAYS)   // mirror: relay number across all boards (1-based)
                          : (idx >= MAX_CH && idx != TOTAL && idx != ANY))) {
        err = "aux.event";
        return false;
      }
      if (src == S_RELAY && idx == hw::auxRelay(i)) {   // a relay cannot follow itself
        err = "aux.self";
        return false;
      }
      Rule &r = c.ev[k];
      r.src = src;
      r.idx = idx;
      r.over = strcmp(e["cmp"] | "over", "under") != 0;
      r.value = e["value"] | 0.0f;
      r.running = e["active"] | (e["running"] | true);  // session: running; tamper, trip, ...: active
      n = k + 1;
    }
    c.nev = n;
    c.evOn = evOn;
    if (c.mode == M_EVENT && !n) {
      err = "aux.event";
      return false;
    }
  }
  if (mirrorLoop(b)) {   // AUX relays that follow each other round in a circle would never settle
    err = "aux.loop";
    return false;
  }
  for (JsonObjectConst ch : chans) {  // relay schedules of the measured channels: ch[].rsched = {"else", "sched"}
    int i = ch["i"] | -1;
    JsonObjectConst r = ch["rsched"];
    if (i < 0 || i >= MAX_CH || r.isNull()) continue;
    ChSched &cs = b.ch[i];
    cs.elseOn = !strcmp(r["else"] | "off", "on");
    if (!parseSched(r["sched"], cs.s, err)) return false;
    cs.used = 1;
  }
  staged = b;
  return true;
}

void commit() {
  StateLock l;
  for (uint8_t i = 0; i < MAX; i++)
    if (memcmp(&staged.c[i].mode, &active.c[i].mode, sizeof(Cfg) - sizeof(Cfg::name))) {
      run[i].autoKnown = run[i].ovr = false;  // automation changed: start fresh
      for (uint8_t k = 0; k < EV_MAX; k++) run[i].latched[k] = false;
      run[i].lastAutoMs = 0;
    }
  if (memcmp(staged.ch, active.ch, sizeof(staged.ch)) != 0 || staged.tz != active.tz) chGen++;  // control applies the scheduled state again
  bool changed = memcmp(&staged, &active, sizeof(Blob)) != 0;
  active = staged;
  if (changed) save();
}

// ------------------------------------------------------------------ automation

// Year / month / day of a day number (days since 1970-01-01).
static void civil(int32_t z, int &y, int &m, int &d) {
  z += 719468;
  int32_t era = (z >= 0 ? z : z - 146096) / 146097;
  uint32_t doe = (uint32_t)(z - era * 146097);
  uint32_t yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
  uint32_t doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
  uint32_t mp = (5 * doy + 2) / 153;
  d = (int)(doy - (153 * mp + 2) / 5 + 1);
  m = (int)(mp < 10 ? mp + 3 : mp - 9);
  y = (int)(yoe + era * 400 + (m <= 2));
}

// Does the window start on this local day (day number since 1970)? By week day, or by date.
static bool dayOn(const Sched &s, int32_t dayNo) {
  if (s.days) return s.days & (1u << ((dayNo + 3) % 7));  // 1970-01-01 was a Thursday; bit 0 = Monday
  int y, m, d;
  civil(dayNo, y, m, d);
  return m == s.mon && d == s.day && (!s.year || y == s.year);
}

static bool evalSchedule(const Sched *sc, uint8_t elseOn, bool &st, char *det = nullptr) {
  if (!timekeep::valid()) return false;  // no clock yet: keep the last state
  int64_t local = (int64_t)timekeep::now() + (int64_t)active.tz * 60;
  int m = (int)((local % 86400 + 86400) % 86400) / 60;
  int32_t d = (int32_t)(local / 86400);  // local day number
  for (uint8_t k = 0; k < SCHED_MAX; k++) {
    const Sched &s = sc[k];
    if (!s.used) continue;
    int end = s.end == 1439 ? 1440 : s.end;  // "until 23:59" = to the end of the day
    bool hit;
    if (s.start == end) hit = dayOn(s, d);                                     // whole day
    else if (s.start < end) hit = dayOn(s, d) && m >= s.start && m < end;
    else hit = (m >= s.start && dayOn(s, d)) || (m < end && dayOn(s, d - 1));  // over midnight
    if (hit) {
      st = s.on;
      if (det) {  // "ON 14:15-16:00" (the row that decided), "ON all day"
        if (s.start == end) snprintf(det, 28, "%s all day", s.on ? "ON" : "OFF");
        else snprintf(det, 28, "%s %02u:%02u-%02u:%02u", s.on ? "ON" : "OFF", s.start / 60, s.start % 60, (end % 1440) / 60, (end % 1440) % 60);
      }
      return true;
    }
  }
  st = elseOn;
  if (det) snprintf(det, 28, "else %s", elseOn ? "ON" : "OFF");
  return true;
}

// One channel's value for a numeric rule (NAN = no value now).
static float channelValue(uint8_t src, uint8_t i, const Inputs &in) {
  if (i >= in.nch) return NAN;
  if (src == S_KWH) return in.balance[i];
  if (!in.readOk) return NAN;
  return src == S_AMP ? in.a[i] : in.w[i];
}

static bool compare(const Rule &r, bool latched, float v) {
  float h = HYST[r.src % S_COUNT];
  return r.over ? (latched ? v > r.value - h : v >= r.value) : (latched ? v < r.value + h : v <= r.value);
}

// "T1 32.3C > 30.0C": the value and the limit that decided (an OFF shows the limit with its hysteresis, the value that cleared it).
static void ruleText(const Rule &r, bool haveVal, float v, bool cond, char *buf, size_t n) {
  float h = HYST[r.src % S_COUNT];
  float thr = cond ? r.value : (r.over ? r.value - h : r.value + h);
  const char *op = (cond == (bool)r.over) ? ">=" : "<=";
  char who[10] = "";
  const char *unit = "";
  int dec = 1;
  switch (r.src) {
    case S_TEMP: snprintf(who, sizeof who, "T%u", r.idx + 1); unit = "C"; break;
    case S_HUM: snprintf(who, sizeof who, "H%u", r.idx + 1); unit = "%"; break;
    case S_AMP:
    case S_WATT:
    case S_KWH:
      if (r.idx == TOTAL) snprintf(who, sizeof who, "Total");
      else if (r.idx == ANY) snprintf(who, sizeof who, "Any");
      else snprintf(who, sizeof who, "CH%u", r.idx + 1);
      unit = r.src == S_AMP ? "A" : r.src == S_WATT ? "W" : "kWh";
      dec = r.src == S_WATT ? 0 : 2;
      if (r.src == S_KWH) strlcat(who, " left", sizeof who);
      break;
    case S_BAT: snprintf(who, sizeof who, "Bat"); unit = "%"; dec = 0; break;
    default: break;
  }
  if (haveVal) snprintf(buf, n, "%s %.*f%s %s %.*f%s", who, dec, (double)v, unit, op, dec, (double)thr, unit);
  else if (r.src == S_RELAY) snprintf(buf, n, "relay %u %s", r.idx, r.running ? "on" : "off");
  else snprintf(buf, n, "%s %s", SRC_NAME[r.src % S_COUNT], r.running ? "on" : "off");
}

static uint32_t relMask_ = 0;   // relays ON now (channels + AUX), set by tick() for the "relay" condition
static uint8_t selfRelay_ = 0;  // relay number of the AUX relay being evaluated

// One condition. false = no value now (sensor missing, no reading ...): its state is unknown.
static bool evalRule(const Rule &r, bool latched, const Inputs &in, bool &cond, float *val = nullptr) {
  cond = false;
  switch (r.src) {
    case S_TEMP:
    case S_HUM: {
      float v = r.src == S_TEMP ? temp::value(r.idx) : temp::humidity(r.idx);
      if (isnan(v)) return false;  // sensor missing: keep the last state
      cond = compare(r, latched, v);
      if (val) *val = v;
      break;
    }
    case S_AMP:
    case S_WATT:
    case S_KWH: {
      if (r.idx == ANY || r.idx == TOTAL) {  // any channel meets it / all channels together (amp, watt)
        bool some = false, any = false;
        float total = 0;
        for (uint8_t i = 0; i < in.nch; i++) {
          float v = channelValue(r.src, i, in);
          if (isnan(v)) continue;
          some = true;
          total += v;
          if (compare(r, latched, v)) any = true;
        }
        if (!some) return false;
        cond = r.idx == ANY ? any : compare(r, latched, total);
        if (val) {
          float best = total;
          if (r.idx == ANY) {   // the most extreme channel
            bool first = true;
            for (uint8_t i = 0; i < in.nch; i++) {
              float v = channelValue(r.src, i, in);
              if (isnan(v)) continue;
              if (first || (r.over ? v > best : v < best)) best = v;
              first = false;
            }
          }
          *val = best;
        }
      } else {
        float v = channelValue(r.src, r.idx, in);
        if (isnan(v)) return false;  // no reading / no kWh limit: keep the last state
        cond = compare(r, latched, v);
        if (val) *val = v;
      }
      break;
    }
    case S_SESSION:
    case S_TRIP: {
      const bool *v = r.src == S_SESSION ? in.running : in.tripped;
      bool state = false;
      if (r.idx == ANY) {
        for (uint8_t i = 0; i < in.nch; i++) state = state || v[i];
      } else if (r.idx < in.nch) {
        state = v[r.idx];
      } else {
        return false;
      }
      cond = state == (bool)r.running;
      break;
    }
    case S_TAMPER: cond = in.tamper == (bool)r.running; break;
    case S_VOLT: cond = in.voltOut == (bool)r.running; break;
    case S_WIFI: cond = in.noWifi == (bool)r.running; break;
    case S_SERVER: cond = in.noServer == (bool)r.running; break;
    case S_UPS: cond = in.ups == (bool)r.running; break;
    case S_REBOOT: cond = in.reboot == (bool)r.running; break;
    case S_RELAY: {   // another relay of this meter is ON / OFF (r.running = ON wanted)
      if (r.idx == selfRelay_ || r.idx < 1 || r.idx > 32) return false;   // itself (the server refuses it) or no such relay
      cond = (bool)((relMask_ >> (r.idx - 1)) & 1) == (bool)r.running;
      break;
    }
    case S_BAT:
      if (isnan(in.batPct)) return false;  // no battery measurement: keep the last state
      cond = compare(r, latched, in.batPct);
      if (val) *val = in.batPct;
      break;
    default: return false;
  }
  return true;
}

// All conditions, OR-ed: the relay follows evOn while any condition is true. Unknown conditions count as false, but when
// nothing is true and one is unknown the last state is kept.
static bool evalEvent(const Cfg &c, Run &rn, const Inputs &in, bool &st, char *det = nullptr) {
  bool any = false, unknown = false;
  int8_t decide = -1, firstKnown = -1;   // the first true condition (or, when none is true, the first one with a value)
  float val[EV_MAX] = {0};
  bool has[EV_MAX] = {false}, cnd[EV_MAX] = {false};
  for (uint8_t k = 0; k < c.nev && k < EV_MAX; k++) {
    bool cond;
    float v = NAN;
    if (!evalRule(c.ev[k], rn.latched[k], in, cond, &v)) {
      unknown = true;
      continue;
    }
    rn.latched[k] = cond;
    cnd[k] = cond;
    has[k] = !isnan(v);
    val[k] = v;
    if (firstKnown < 0) firstKnown = k;
    if (cond && decide < 0) decide = k;
    any = any || cond;
  }
  if (!any && unknown) return false;
  st = any ? c.evOn : !c.evOn;
  if (det) {
    int8_t k = decide >= 0 ? decide : firstKnown;
    det[0] = 0;
    if (k >= 0) ruleText(c.ev[k], has[k], val[k], cnd[k], det, 28);
  }
  return true;
}

void tick(const Inputs &in) {
  StateLock l;
  disabledNow = in.disabled;
  uint32_t now = millis();
  for (uint8_t i = 0; i < count(); i++) {
    const Cfg &c = active.c[i];
    Run &rn = run[i];
    const char *why = rn.src;
    if (c.mode == M_EVENT) {   // what the other relays do right now (AUX relays already evaluated in this pass included)
      relMask_ = in.chRelays;
      for (uint8_t j = 0; j < count(); j++)
        if (run[j].out && hw::auxRelay(j)) relMask_ |= 1UL << (hw::auxRelay(j) - 1);
      selfRelay_ = hw::auxRelay(i);
    }
    if (c.mode != M_MANUAL) {
      bool st = rn.autoState;
      char det[28] = "";
      bool ok = c.mode == M_SCHEDULE ? evalSchedule(c.s, c.elseOn, st, det) : evalEvent(c, rn, in, st, det);
      if (ok && (!rn.autoKnown || st != rn.autoState)) {
        if (c.mode == M_EVENT && rn.autoKnown && rn.lastAutoMs && msSince(now, rn.lastAutoMs) < MIN_SWITCH_MS) {
          // anti-chatter: wait
        } else {
          if (rn.autoKnown) rn.ovr = false;  // the automation changed state: a manual override ends here
          rn.autoState = st;
          rn.autoKnown = true;
          rn.lastAutoMs = now;
          memcpy(rn.det, det, sizeof rn.det);
          if (!why) why = MODE_NAME[c.mode];
        }
      }
    }
    bool out = in.disabled ? false : c.mode == M_MANUAL ? rn.want : rn.ovr ? rn.ovrState : (rn.autoKnown && rn.autoState);
    if (in.disabled && rn.out && !why) why = "disabled";
    if (out != rn.out) {
      rn.out = out;
      struct Ctx {
        uint8_t i, relay;
        bool on;
        const char *src;
      } ctx = {i, hw::auxRelay(i), out, why ? why : MODE_NAME[c.mode]};
      control::relayLog(ctx.relay, out, ctx.src, (!rn.src && c.mode != M_MANUAL && !rn.ovr && !in.disabled) ? rn.det : nullptr);  // the relay log (replaces the event "aux_relay")
      Serial.printf("[relay] AUX%u (relay %u) %s - %s\n", i + 1, ctx.relay, out ? "ON" : "OFF", ctx.src);
      control::bumpState();
    }
    rn.src = nullptr;
  }
}

// The window that decided a channel's scheduled state ("ON 14:15-16:00"), for the relay log.
void chSchedDetail(uint8_t ch, char *buf, size_t n) {
  StateLock l;
  char det[28] = "";
  bool st;
  if (ch < MAX_CH && active.ch[ch].used) evalSchedule(active.ch[ch].s, active.ch[ch].elseOn, st, det);
  snprintf(buf, n, "%s", det);
}

int8_t chSchedState(uint8_t ch) {
  StateLock l;
  if (ch >= MAX_CH || !active.ch[ch].used) return -1;
  bool st;
  return evalSchedule(active.ch[ch].s, active.ch[ch].elseOn, st) ? (st ? 1 : 0) : -2;
}
uint32_t chSchedGen() { return chGen; }

uint32_t outputMask() {
  StateLock l;
  uint32_t m = 0;
  for (uint8_t i = 0; i < count(); i++)
    if (run[i].out) m |= 1UL << (hw::auxRelay(i) - 1);
  return m;
}

// Ends a manual override at once: the relay follows the schedule / event again at the next tick.
bool resume(uint8_t i, const char *src, const char *&err) {
  StateLock l;
  err = nullptr;
  if (i >= count()) err = "bad_aux";
  else if (active.c[i].mode == M_MANUAL || !active.c[i].override) err = "automation";  // nothing to resume
  if (err) return false;
  Run &rn = run[i];
  rn.ovr = false;
  rn.src = src;
  control::bumpState();
  return true;
}

bool set(uint8_t i, bool on, const char *src, const char *&err) {
  StateLock l;
  err = nullptr;
  if (i >= count()) err = "bad_aux";
  else if (on && disabledNow) err = "disabled";
  else if (active.c[i].mode != M_MANUAL && !active.c[i].override) err = "automation";  // override not allowed
  if (err) return false;
  Run &rn = run[i];
  if (active.c[i].mode == M_MANUAL) {
    if (rn.want != on) {
      rn.want = on;
      saveWant();
    }
  } else {
    rn.ovr = true;  // until the automation changes state
    rn.ovrState = on;
  }
  rn.src = src;
  control::bumpState();
  return true;
}

void stateJson(JsonArray a) {
  StateLock l;
  for (uint8_t i = 0; i < count(); i++) {
    JsonObject o = a.add<JsonObject>();
    o["i"] = i;
    o["relay"] = hw::auxRelay(i);
    o["on"] = run[i].out;
    o["mode"] = MODE_NAME[active.c[i].mode % 3];
    if (active.c[i].mode != M_MANUAL) {
      o["auto"] = run[i].autoKnown && run[i].autoState;
      if (run[i].ovr) o["override"] = true;
      o["can_override"] = (bool)active.c[i].override;
    }
  }
}

void configJson(JsonArray a) {
  StateLock l;
  for (uint8_t i = 0; i < count(); i++) {
    const Cfg &c = active.c[i];
    JsonObject o = a.add<JsonObject>();
    o["name"] = c.name;
    o["mode"] = MODE_NAME[c.mode % 3];
  }
}

}  // namespace auxrelay
