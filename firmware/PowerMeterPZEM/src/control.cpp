#include "control.h"
#include "elapsed.h"

#include <atomic>
#include <driver/gpio.h>

#include "../config.h"
#include "outbox.h"
#include "relaylog.h"
#include "sensorcheck.h"
#include "storage.h"
#include "system.h"
#include "auxrelay.h"
#include "battery.h"
#include "ups.h"
#include "hwmap.h"
#include "relays.h"
#include "sessstats.h"
#include "temp.h"
#include "timekeep.h"
#include "weekly.h"

namespace control {

static Sensor *sensor_ = nullptr;
static std::atomic<uint32_t> stateVer_{1};
static std::atomic<bool> reportNow_{false};
static std::atomic<bool> sendReq_{false};  // time to send (report_s passed, event, Get Data Now)
static uint32_t lastSendReqMs_ = 0;
static uint8_t failReads_ = 0;
static uint8_t overReads_ = 0;
static uint32_t lastReportMs_ = 0;
static bool offlineEventSent_ = false;

static void bump() { stateVer_++; }
static const char *SENS_NAME[] = {"ok", "no_reply", "bad"};
static bool hasTare() { return g.cfg.tare_a > 0 || g.cfg.tare_w > 0; }
uint32_t stateVersion() { return stateVer_; }

// ------------------------------------------------------------------ outbox helpers

static void stampTime(JsonDocument &doc) {
  if (timekeep::valid()) {
    doc["ts"] = timekeep::now();
    doc["tv"] = 1;
  } else {
    doc["ts"] = millis() / 1000;  // uptime; server converts using hello.up
    doc["tv"] = 0;
    doc["boot"] = store::bootCount();
  }
}

// Sequence number + queueing in one step (outLock_): an item can never be queued after an item with a
// higher seq was queued (and maybe already acknowledged), which would make the outbox skip it.
static SemaphoreHandle_t outLock_ = nullptr;
static uint32_t queueItem(outbox::Kind kind, JsonDocument &doc, String &s) {
  if (outLock_) xSemaphoreTake(outLock_, portMAX_DELAY);
  uint32_t seq = store::nextSeq();
  doc["seq"] = seq;
  serializeJson(doc, s);
  outbox::push(kind, seq, s);
  if (outLock_) xSemaphoreGive(outLock_);
  return seq;
}

void emitEvent(const char *e, void (*fill)(JsonObject, void *), void *ctx) {
  JsonDocument doc;
  doc["t"] = "evt";
  stampTime(doc);
  doc["e"] = e;
  if (fill) fill(doc.as<JsonObject>(), ctx);
  String s;
  queueItem(outbox::EVT, doc, s);
  sendReq_ = true;  // events go out right away (with any readings queued before them)
  Serial.printf("[event] %s\n", s.c_str());
}

void relayLog(uint8_t relay, bool on, const char *why, const char *detail) {
  struct Ctx {
    uint8_t r;
    bool on;
    uint8_t w;
    const char *x;
  } ctx = {relay, on, relaylog::code(why), detail};
  emitEvent("rl", [](JsonObject o, void *p) {
    Ctx *c = (Ctx *)p;
    o["r"] = c->r;
    o["s"] = c->on ? 1 : 0;
    o["w"] = c->w;
    if (c->x && *c->x) o["x"] = c->x;   // e.g. "T1 32.3C > 30.0C", "ON 14:15-16:00", "3.2kWh"
  }, &ctx);
}

// Temperatures ("t": [T1, T2 ...] degC, null = not readable) with the first reading after each new round.
static bool tempsPending_ = false;
static void addTemps(JsonDocument &doc) {
  // caller holds StateLock
  if (!tempsPending_ || !temp::count()) return;
  tempsPending_ = false;
  JsonArray t = doc["t"].to<JsonArray>();
  for (uint8_t i = 0; i < temp::count(); i++) {
    float c = temp::value(i);
    if (isnan(c)) t.add(nullptr);
    else t.add(serialized(String(c, 1)));
  }
  if (!temp::hasHumidity()) return;
  JsonArray rh = doc["rh"].to<JsonArray>();  // humidity %RH of the same sensors (SHT only; null = none)
  for (uint8_t i = 0; i < temp::count(); i++) {
    float h = temp::humidity(i);
    if (isnan(h)) rh.add(nullptr);
    else rh.add(serialized(String(h, 0)));
  }
}

static void pushTelemetry() {
  JsonDocument doc;
  stampTime(doc);
  JsonArray ch = doc["ch"].to<JsonArray>();
  double skwh = sessionKwh();
  {
    StateLock l;
    // Session progress with every reading, so the server's "session used" stays current
    // (the "state" message is only sent when something changes).
    JsonObject se = doc["s"].to<JsonObject>();
    se["sid"] = g.sess.sid;
    se["kwh"] = serialized(String(skwh, 4));
    if (hasTare()) se["kwh_t"] = serialized(String(sessionKwhTared(), 4));
    if (!g.reading.ok) doc["se"] = SENS_NAME[(g.lastReadErr ? g.lastReadErr : (uint8_t)SENS_NO_REPLY) % 3];
    if (g.reading.ok && g.ac) {
      JsonObject c = ch.add<JsonObject>();
      c["i"] = 0;
#if METER_DC
      c["v"] = serialized(String(g.reading.v, 2));  // PZEM-017: 0.01 V / 0.01 A, no PF / Hz
      c["a"] = serialized(String(g.reading.a, 2));
      c["w"] = serialized(String(g.reading.w, 1));
#else
      c["v"] = serialized(String(g.reading.v, 1));
      c["a"] = serialized(String(g.reading.a, 3));
      c["w"] = serialized(String(g.reading.w, 1));
      c["pf"] = serialized(String(g.reading.pf, 2));
      c["hz"] = serialized(String(g.reading.hz, 1));
#endif
      c["e"] = serialized(String(g.reading.e, 3));
    }
    addTemps(doc);
  }
  String s;
  queueItem(outbox::TEL, doc, s);
}

// ------------------------------------------------------------------ session

double sessionKwh() {
  StateLock l;
  double kwh = g.lastE - g.sess.e0;  // raw, as measured (never call the tared/limit helpers here)
  return kwh > 0 ? kwh : 0;
}

double sessionKwhTared() {
  StateLock l;
  double kwh = sessionKwh() - g.sess.tareKwh;
  return kwh > 0 ? kwh : 0;
}

double sessionKwhLimit() {
  StateLock l;
  return g.cfg.tare_limits ? sessionKwhTared() : sessionKwh();
}

// The reset schedule was changed at this time (0 = never): the next reset is counted from then on, so a new time that
// already passed today does not end the running session at once.
static uint32_t schedAnchor_ = 0;
static bool schedAnchorLoaded_ = false;
static uint32_t schedAnchor() {
  if (!schedAnchorLoaded_) {
    schedAnchor_ = store::loadSchedAnchor(0);
    schedAnchorLoaded_ = true;
  }
  return schedAnchor_;
}

uint32_t nextReset() {
  StateLock l;
  const MeterConfig &c = g.cfg;
  if (c.sess_mode == SESS_DURATION) {
    if (g.sess.start) return g.sess.start + c.dur_min * 60;
    if (timekeep::valid())  // started while time was unknown: estimate from millis
      return timekeep::now() - (msSince(g.sess.startMs)) / 1000 + c.dur_min * 60;
    return 0;
  }
  if (c.sess_mode == SESS_WEEKLY && timekeep::valid()) {
    uint32_t start = g.sess.start ? g.sess.start : timekeep::now() - (msSince(g.sess.startMs)) / 1000;
    if (schedAnchor() > start) start = schedAnchor();
    return weeklyNext(start, c.wk, c.nwk);
  }
  if (c.sess_mode == SESS_DAILY && timekeep::valid()) {
    uint32_t start = g.sess.start ? g.sess.start : timekeep::now() - (msSince(g.sess.startMs)) / 1000;
    if (schedAnchor() > start) start = schedAnchor();
    uint32_t day = start - start % 86400;
    uint32_t t = day + c.daily_utc_min * 60;
    if (t <= start) t += 86400;
    return t;
  }
  return 0;
}

static bool durationElapsedNoClock() {
  return g.cfg.sess_mode == SESS_DURATION && !g.sess.start && !timekeep::valid() &&
         (msSince(g.sess.startMs)) / 60000UL >= g.cfg.dur_min;
}

struct EndCtx {
  uint32_t sid;
  const char *reason;
  double kwh;
  double kwhT;
  bool tared;
  const SessStats *st;
};
static SessStats stats_;  // min / max / average of the running session (RAM; sent with session_end)

static void startSession(bool autoRenew) {
  // caller holds StateLock
  g.sess.sid += 1;
  g.sess.start = timekeep::valid() ? timekeep::now() : 0;
  g.sess.startMs = millis();
  g.sess.tareKwh = 0;
  g.sess.e0 = g.lastE;
  g.sess.status = SESS_ACTIVE;
  g.sess.over = false;
  g.sess.ended = false;
  g.sess.stopReason = STOP_NONE;
  store::saveSession(g.sess);
  stats_.reset();
  struct Ctx {
    uint32_t sid;
    bool autoRenew;
    float max;
  } ctx = {g.sess.sid, autoRenew, g.cfg.kwh_max};
  emitEvent("session_start", [](JsonObject o, void *p) {
    Ctx *c = (Ctx *)p;
    o["sid"] = c->sid;
    o["auto"] = c->autoRenew;
    o["max"] = num4(c->max);
  }, &ctx);
  bump();
}

static float batPct_ = NAN;  // battery % (BATTERY_ENABLE), measured every 5 s: AUX rules and the state sent to the server ("bat")

static void applyNextOnEnd();
static void endSession(const char *reason) {
  // caller holds StateLock. Sends session_end once per session.
  if (g.sess.ended) return;
  g.sess.ended = true;
  EndCtx ctx = {g.sess.sid, reason, g.lastE - g.sess.e0, sessionKwhTared(), hasTare(), &stats_};
  emitEvent("session_end", [](JsonObject o, void *p) {
    EndCtx *c = (EndCtx *)p;
    o["sid"] = c->sid;
    o["reason"] = c->reason;
    o["kwh"] = serialized(String(c->kwh > 0 ? c->kwh : 0, 4));
    if (c->tared) o["kwh_t"] = serialized(String(c->kwhT, 4));
    c->st->toJson(o);
  }, &ctx);
  // "Schedule Next Session" set to "when the previous session ended": its settings take over now (a restart, a protection or a disabled
  // meter is not such an end). The callers read the configuration after this, so a new session (Auto renew, Renew) starts on them.
  if (!strcmp(reason, "expired") || !strcmp(reason, "quota") || !strcmp(reason, "stopped") || !strcmp(reason, "manual")) applyNextOnEnd();
}

void renew(const char *reason, bool autoRenew) {
  StateLock l;
  if (g.disabled) return;  // a disabled meter has no sessions
  if (g.sess.sid) endSession(reason);  // no-op if a limit already ended it
  if (!strcmp(reason, "manual")) applyNextOnEnd();  // Renew after the session had already ended: the waiting schedule takes over first
  startSession(autoRenew);
}

static const char *stopReasonName(uint8_t why) {
  return why == STOP_VOLTAGE ? "voltage" : why == STOP_TAMPER ? "tamper" : why == STOP_SENSOR ? "sensor"
       : why == STOP_MANUAL ? "stopped" : why == STOP_TEMP ? "temp" : why == STOP_OTA ? "restart" : "disabled";
}

// Voltage / tamper / sensor protection with action "end": end the session now (relay off until renewed).
static void stopSession(StopReason why) {
  // caller holds StateLock
  if (!g.sess.sid || g.sess.status == SESS_ENDED || g.sess.status == SESS_EXPIRED) return;
  endSession(stopReasonName(why));
  g.sess.status = SESS_ENDED;
  g.sess.stopReason = why;
  store::saveSession(g.sess);
  bump();
}

static const char *ACTION_NAME[] = {"run", "hold", "end"};

// End session (server): ends now, relay off until Renew.
void endSession() {
  StateLock l;
  stopSession(STOP_MANUAL);
}

// Planned restart (firmware update, docs/protocol.md §14): the session ends (event session_end, reason "restart"), relays off.
void prepareRestart(bool ota) {
  {
    StateLock l;
    // With "Continue the session after a firmware update restart" the running session goes on after the restart (kWh and time)
    if (ota && g.cfg.keep && g.sess.sid && g.sess.status != SESS_ENDED && g.sess.status != SESS_EXPIRED) store::saveSession(g.sess);
    else stopSession(STOP_OTA);
  }
  relays::write(0);
}


// ---- Reboot asked from the server (Configuration -> General): countdown, then a plain restart. Sessions and kWh continue
// after it (they are kept in flash); the relays switch off for the restart and come back from the saved wish.
static uint32_t rebootDueMs_ = 0;
static bool rebootSet_ = false;
void scheduleReboot(uint16_t delayS) {
  StateLock l;
  rebootDueMs_ = millis() + (uint32_t)delayS * 1000UL;
  rebootSet_ = true;
  uint32_t in = delayS;
  emitEvent("reboot_pending", [](JsonObject o, void *p) { o["in_s"] = *(uint32_t *)p; }, &in);
  bump();
}
bool cancelReboot() {
  StateLock l;
  if (!rebootSet_) return false;
  rebootSet_ = false;
  emitEvent("reboot_cancelled", nullptr, nullptr);
  bump();
  return true;
}
bool rebootPending() { return rebootSet_; }
static void checkReboot() {
  // caller holds StateLock
  if (!rebootSet_ || (int32_t)(millis() - rebootDueMs_) < 0) return;
  rebootSet_ = false;
  relays::write(0);
  sys::reboot(500);
}

void setDisabled(bool disabled) {
  StateLock l;
  if (g.disabled == disabled) return;
  g.disabled = disabled;
  store::saveDisabled(disabled);
  if (disabled) stopSession(STOP_DISABLED);  // session ends, relay off below ("disabled" block)
  // Enabled again: no new session. The ended session keeps the relay off until Renew.
  bump();
}

// ------------------------------------------------------------------ commands

bool setRelay(bool on, const char *src, const char *&err) {
  StateLock l;
  if (on) {
    if (g.disabled) err = "disabled";
    else if (g.tripped) err = "tripped";
    else if (!g.sess.sid) err = "no_session";
    else if (g.sess.status == SESS_QUOTA) err = "quota_exceeded";
    else if (g.sess.status == SESS_EXPIRED || g.sess.status == SESS_ENDED) err = "session_expired";
    else err = nullptr;
    if (err) return false;
  }
  err = nullptr;
  if (g.wantOn != on) {
    g.wantOn = on;
    g.wantSrc = src;
    store::saveFlags(g.wantOn, g.tripped);
    struct Ctx {
      bool on;
      const char *src;
    } ctx = {on, src};
    emitEvent("relay", [](JsonObject o, void *p) {
      Ctx *c = (Ctx *)p;
      o["on"] = c->on;
      o["src"] = c->src;
    }, &ctx);
    bump();
  }
  return true;
}

bool resetTrip(const char *src, const char *by) {
  StateLock l;
  if (!g.tripped) return false;
  g.tripped = false;
  overReads_ = 0;
  store::saveFlags(g.wantOn, g.tripped);
  struct Ctx {
    const char *src, *by;
  } ctx = {src, by};
  emitEvent("trip_reset", [](JsonObject o, void *p) {
    Ctx *c = (Ctx *)p;
    o["src"] = c->src;
    if (c->by && *c->by) o["by"] = c->by;
  }, &ctx);
  bump();
  return true;
}

static uint32_t nextDone_ = 0;  // `at` of the last Schedule Next Session carried out (storage.cpp loadNextDone)
static bool nextDoneLoaded_ = false;
static void loadDone() {
  if (nextDoneLoaded_) return;
  nextDone_ = store::loadNextDone();
  nextDoneLoaded_ = true;
}

void applyConfig(const MeterConfig &c) {
  auxrelay::commit();  // AUX names + automation (staged by net parseConfig)
  StateLock l;
  const MeterConfig old = g.cfg;
  g.cfg = c;
  if (timekeep::valid() && g.sess.sid &&
      (c.sess_mode != old.sess_mode || c.daily_utc_min != old.daily_utc_min || c.nwk != old.nwk || memcmp(c.wk, old.wk, sizeof(c.wk)) != 0)) {
    schedAnchor();
    schedAnchor_ = timekeep::now();
    store::saveSchedAnchor(0, schedAnchor_);
  }
  loadDone();
  if (g.cfg.next.at && g.cfg.next.at <= nextDone_) g.cfg.next = NextCfg();  // already carried out: a stale copy
  store::saveConfig(g.cfg);
  // kWh limit raised (or removed) while the session was held at the old limit ("relay off until the session
  // ends"): the session continues. A session that already ENDED stays ended: use Renew to start a new one.
  double used = sessionKwhLimit();
  bool room = g.cfg.kwh_max <= 0 || used < g.cfg.kwh_max;
  if (g.sess.sid && room && ((g.sess.status == SESS_QUOTA && !g.sess.ended) || g.sess.over)) {
    g.sess.status = SESS_ACTIVE;
    g.sess.over = false;
    store::saveSession(g.sess);
    struct Ctx {
      double kwh;
      float max;
    } ctx = {used, g.cfg.kwh_max};
    emitEvent("quota_cleared", [](JsonObject o, void *p) {
      o["ch"] = 0;
      o["kwh"] = serialized(String(((Ctx *)p)->kwh, 4));
      o["max"] = num4(((Ctx *)p)->max);
    }, &ctx);
  }
  bump();
}

void reportNow() { reportNow_ = true; }
bool takeSendRequest() { return sendReq_.exchange(false); }

// ------------------------------------------------------------------ state

void stateJson(JsonObject o) {
  uint32_t nr = nextReset();
  double kwh = sessionKwh();
  StateLock l;
  JsonArray relay = o["relay"].to<JsonArray>();
  JsonObject r = relay.add<JsonObject>();
  r["i"] = 0;
  r["on"] = g.relayOn;
  r["want"] = g.wantOn;
  if (g.block) r["block"] = g.block;
  else r["block"] = nullptr;
  o["tripped"] = g.tripped;
  if (auxrelay::count()) auxrelay::stateJson(o["aux"].to<JsonArray>());
  o["tamper"] = g.tamper;
  if (ups::enabled()) o["ups"] = g.ups;
  o["ac"] = g.ac;
  JsonObject s = o["sess"].to<JsonObject>();
  s["sid"] = g.sess.sid;
  if (g.sess.start) s["start"] = g.sess.start;
  s["kwh"] = serialized(String(kwh, 4));
  if (hasTare()) s["kwh_t"] = serialized(String(sessionKwhTared(), 4));
  s["max"] = num4(g.cfg.kwh_max);
  s["status"] = sessStatusName(g.sess.status);
  if (g.sess.over) s["over"] = true;
  s["ended"] = g.sess.ended;
  if (g.sess.status == SESS_ENDED)
    s["end_reason"] = stopReasonName(g.sess.stopReason);
  if (g.disabled) o["disabled"] = true;
  if (battery::enabled() && !isnan(batPct_)) o["bat"] = (int)batPct_;
  if (g.voltOut) o["volt_out"] = true;
  if (g.tempHigh) o["temp_high"] = true;
  if (g.sensorErr) o["sensor_err"] = SENS_NAME[g.sensorErr % 3];
  if (nr) s["next_reset"] = nr;
}

// ------------------------------------------------------------------ main loop

void begin(Sensor *sensor) {
  outLock_ = xSemaphoreCreateMutex();
  sensor_ = sensor;
  sensor_->begin();
  relays::begin();  // every relay OFF (GPIO pins at full drive strength for SSR inputs)
  temp::begin();
#if TAMPER_ENABLE
  pinMode(PIN_TAMPER, INPUT_PULLUP);
#endif
  ups::begin();
  StateLock l;
#if TAMPER_ENABLE
  g.tamper = digitalRead(PIN_TAMPER) == TAMPER_OPEN_LEVEL;
#endif
  g.ups = ups::active();
  g.lastE = g.sess.e0;  // until the first reading arrives
}

// Operating voltage range. Out = VOLT_OUT_READS bad readings in a row; back = VOLT_OK_READS good
// ones. "No AC" (below SUPPLY_LOST_VOLTAGE / no reply) is not a range problem: it keeps the state.
static void checkVoltage(bool ok, float v) {
  // caller holds StateLock
  static uint8_t bad = 0, good = 0;
  bool enabled = g.cfg.volt_min > 0 || g.cfg.volt_max > 0;
  if (!enabled) {
    bad = good = 0;
    if (g.voltOut) {
      g.voltOut = false;
      emitEvent("voltage_ok", [](JsonObject o, void *) { o["disabled"] = true; });
      bump();
    }
    return;
  }
  if (!ok || v < SUPPLY_LOST_VOLTAGE) return;
  bool out = (g.cfg.volt_min > 0 && v < g.cfg.volt_min) || (g.cfg.volt_max > 0 && v > g.cfg.volt_max);
  struct Ctx {
    float v, min, max;
    const char *dir, *action;
  } ctx = {v, g.cfg.volt_min, g.cfg.volt_max, (g.cfg.volt_min > 0 && v < g.cfg.volt_min) ? "low" : "high",
           ACTION_NAME[g.cfg.volt_action % 3]};
  if (out) {
    good = 0;
    if (!g.voltOut && ++bad >= VOLT_OUT_READS) {
      g.voltOut = true;
      emitEvent("voltage_out", [](JsonObject o, void *p) {
        Ctx *c = (Ctx *)p;
        o["v"] = serialized(String(c->v, 1));
        o["min"] = num4(c->min);
        o["max"] = num4(c->max);
        o["dir"] = c->dir;
        o["action"] = c->action;
      }, &ctx);
      if (g.cfg.volt_action == ACT_END) stopSession(STOP_VOLTAGE);
      bump();
    }
  } else {
    bad = 0;
    if (g.voltOut && ++good >= VOLT_OK_READS) {
      g.voltOut = false;
      emitEvent("voltage_ok", [](JsonObject o, void *p) { o["v"] = serialized(String(((Ctx *)p)->v, 1)); }, &ctx);
      bump();
    }
  }
}

// Sensor timeout: no valid reading for cfg.sensor_to_s seconds = sensor error (once), with the
// configured action; the first valid reading clears it.
static void checkSensor(bool ok, uint8_t err) {
  // caller holds StateLock
  static uint32_t lastGoodMs = 0;
  uint32_t now = millis();
  if (!lastGoodMs) lastGoodMs = now;  // boot: the timeout counts from start-up
  if (ok) {
    lastGoodMs = now;
    if (g.sensorErr) {
      g.sensorErr = SENS_OK;
      emitEvent("sensor_ok");
      bump();
    }
    return;
  }
  if (g.cfg.sensor_to_s == 0 || g.sensorErr || msSince(now, lastGoodMs) < g.cfg.sensor_to_s * 1000UL) return;
  g.sensorErr = err ? err : (uint8_t)SENS_NO_REPLY;
  struct Ctx {
    const char *kind, *action;
    uint16_t after;
  } ctx = {SENS_NAME[g.sensorErr % 3], ACTION_NAME[g.cfg.sensor_action % 3], g.cfg.sensor_to_s};
  emitEvent("sensor_error", [](JsonObject o, void *p) {
    Ctx *c = (Ctx *)p;
    o["kind"] = c->kind;
    o["after_s"] = c->after;
    o["action"] = c->action;
  }, &ctx);
  if (g.cfg.sensor_action == ACT_END) stopSession(STOP_SENSOR);
  bump();
}

// ---- sensor check for Zero & Tare (docs/protocol.md §13.1): raw values, once per second, at least 10 s
static sc::Check check_;

static void addStat(JsonObject o, const char *key, const sc::Stat &s, int dec) {
  JsonArray a = o[key].to<JsonArray>();
  a.add(serialized(String(s.mean, dec)));
  a.add(serialized(String(s.mn, dec)));
  a.add(serialized(String(s.mx, dec)));
}
static void reportCheck(sc::Result &r) {
  // caller holds StateLock
  emitEvent("sensor_check", [](JsonObject o, void *p) {
    sc::Result *x = (sc::Result *)p;
    o["ch"] = x->ch;
    o["n"] = x->n;
    o["secs"] = x->secs;
    o["ok"] = x->ok;
    if (x->why) o["why"] = x->why;
    addStat(o, "a", x->a, 4);
    addStat(o, "w", x->w, 2);
    addStat(o, "v", x->v, 1);
  }, &r);
}

bool startSensorCheck(uint8_t ch, uint8_t readings, const char *&err) {
  StateLock l;
  err = nullptr;
  if (ch != 0) {
    err = "bad_channel";
    return false;
  }
  if (!g.reading.ok) {
    err = "no_sensor";
    return false;
  }
  if (check_.active()) {
    err = "busy";
    return false;
  }
  check_.start(0, readings, millis());
  Serial.printf("[check] sensor check started (%u readings, at least %u s)\n", readings < 10 ? 10 : readings, readings < 10 ? 10 : readings);
  return true;
}

static void readSensor() {
  Reading r;
  bool ok = sensor_->read(0, r);
  uint8_t err = sensor_->lastError();
  StateLock l;
  if (ok) {  // the check sees the RAW values; the zero is subtracted right after (energy register: untouched, it is the truth)
    if (check_.active()) {
      sc::Result res;
      if (check_.feed(r.a, r.w, r.v, millis(), res)) reportCheck(res);
    }
    sc::Offsets zo;
    zo.zeroA = g.cfg.zero_a;
    zo.zeroW = g.cfg.zero_w;
    sc::applyZero(r.a, r.w, zo);
  }
  g.lastReadErr = ok ? (uint8_t)SENS_OK : (err ? err : (uint8_t)SENS_NO_REPLY);
  checkSensor(ok, g.lastReadErr);
  if (ok) {
    g.reading = r;
    g.lastE = r.e;
    if (g.sess.sid && !g.sess.ended && g.ac) stats_.add(r.v, r.a, r.w);  // session summary
    // Own consumption: tare W over the time with readings (no AC = PZEM measures nothing).
    static uint32_t lastOkMs = 0;
    static uint32_t lastTareSaveMs = 0;
    uint32_t nowMs = millis();
    if (lastOkMs && g.sess.sid && g.cfg.tare_w > 0) {
      uint32_t dt = nowMs - lastOkMs;
      if (dt > 5000) dt = 5000;  // gap in readings: do not count it
      g.sess.tareKwh += (double)g.cfg.tare_w * dt / 3.6e9;
      if (nowMs - lastTareSaveMs > 600000UL) {  // keep it across reboots (every 10 min)
        lastTareSaveMs = nowMs;
        store::saveSession(g.sess);
      }
    }
    lastOkMs = nowMs;
    g.sensorEverOk = true;
    failReads_ = 0;
    // PZEM energy counter was reset or replaced: re-base the session.
    if (g.sess.sid && r.e + 0.001 < g.sess.e0) {
      Serial.println("[control] energy register went backwards, re-basing session");
      g.sess.e0 = r.e;
      store::saveSession(g.sess);
    }
  } else {
    g.reading.ok = false;
    if (failReads_ < 255) failReads_++;
  }
  bool acNow = ok ? r.v >= SUPPLY_LOST_VOLTAGE : (failReads_ < 3 && g.ac);
  if (acNow != g.ac) {
    g.ac = acNow;
    emitEvent(acNow ? "ac_restored" : "ac_lost");
    bump();
  }
  checkVoltage(ok, r.v);
}

// Counts relay changes; warns once (serial + "relay_chatter" event) when it switches too often.
static uint32_t relaySwitches_ = 0;
uint32_t relaySwitches() { return relaySwitches_; }
static void noteRelaySwitch(const char *block) {
  // caller holds StateLock
  static uint32_t windowStart = 0, inWindow = 0, lastWarnMs = 0;
  relaySwitches_++;
  uint32_t now = millis();
  if (msSince(now, windowStart) > 60000) {
    windowStart = now;
    inWindow = 0;
  }
  if (++inWindow > RELAY_CHATTER_SWITCHES && (!lastWarnMs || msSince(now, lastWarnMs) > 600000)) {
    lastWarnMs = now;
    Serial.printf("[relay] WARNING: %lu changes within a minute (last reason: %s)\n", (unsigned long)inWindow,
                  block ? block : "user");
    struct Ctx {
      uint32_t n;
      const char *why;
    } ctx = {inWindow, block ? block : "user"};
    emitEvent("relay_chatter", [](JsonObject o, void *p) {
      o["n"] = ((Ctx *)p)->n;
      o["reason"] = ((Ctx *)p)->why;
    }, &ctx);
  }
}

static std::atomic<bool> relayTest_{false}, relayForce_{false};
void relayTest(bool on) {
  relayTest_ = on;
  if (!on) relayForce_ = true;  // put back what the rules want right away
}

static void writeRelays(bool force);

// Schedule Next Session (docs/protocol.md §3): at the set time the new limits and session details replace the current ones, the
// running session ends and, with Auto renew, a new one starts on them. This meter's clock decides, so it also happens while the
// meter is offline; the event is sent when it is back and the server then follows.
// Copies the scheduled settings over the current ones and forgets the schedule (caller holds StateLock). Returns the schedule.
static NextCfg takeNext() {
  NextCfg n = g.cfg.next;
  loadDone();
  nextDone_ = n.at;
  store::saveNextDone(nextDone_);
  g.cfg.amp_max = n.amp_max;
  g.cfg.kwh_max = n.kwh_max;
  g.cfg.kwh_action = n.kwh_action;
  g.cfg.sess_mode = n.sess_mode;
  g.cfg.daily_utc_min = n.daily_utc_min;
  g.cfg.nwk = n.nwk;
  for (uint8_t i = 0; i < 7; i++) g.cfg.wk[i] = n.wk[i];
  g.cfg.dur_min = n.dur_min;
  g.cfg.auto_renew = n.auto_renew;
  g.cfg.next = NextCfg();
  store::saveConfig(g.cfg);
  return n;
}
static void sendNextEvent(uint32_t at) {
  emitEvent("next_session", [](JsonObject o, void *p) { o["at"] = *(uint32_t *)p; }, &at);
  bump();
}
static void checkNext() {
  // caller holds StateLock. Needs a valid clock (NTP or RTC); without one it waits.
  const NextCfg &c = g.cfg.next;
  if (!c.at || c.onEnd || !timekeep::valid() || timekeep::now() < c.at) return;
  NextCfg n = takeNext();
  if (n.auto_renew) renew("next", false);  // the old session ends, the new one starts on the new settings
  else stopSession(STOP_MANUAL);            // ends; the relay stays off until Renew
  sendNextEvent(n.at);
}
// The session has just ended and a schedule "when the previous session ended" waits: the settings take over now; no session is
// started here (Auto renew / Renew do that, on the new settings).
static void applyNextOnEnd() {
  if (!g.cfg.next.at || !g.cfg.next.onEnd) return;
  NextCfg n = takeNext();
  sendNextEvent(n.at);
}

// Relay schedule of a measured channel (config ch[].rsched, auxrelay.h): a change of the scheduled state sets the channel's wish (wantOn).
// Session and limits stay in charge: the relay is only ON when they allow it, so a window that wants ON while the session has ended
// leaves the channel OFF (and it comes ON when a session starts inside the window). An AUX relay is a different thing: it does not look
// at sessions at all. A manual ON / OFF wins until the scheduled state changes again.
static int8_t chSched_ = -3;
static uint32_t chSchedGen_ = 0;
struct SchedCtx {
  int8_t ch;
  bool on;
};
static void applyChannelSchedules() {
  // caller holds StateLock
  uint32_t gen = auxrelay::chSchedGen();
  if (gen != chSchedGen_) {  // first pass, or new schedule / time zone: apply the state again
    chSchedGen_ = gen;
    chSched_ = -3;
  }
  int8_t st = auxrelay::chSchedState(0);
  if (st < 0) {  // no schedule (or no clock yet): nothing to apply, apply when there is
    if (st == -1) chSched_ = -3;
    return;
  }
  if (st == chSched_) return;
  chSched_ = st;
  if (g.disabled || g.wantOn == (st == 1)) return;
  g.wantOn = st == 1;
  g.wantSrc = "schedule";
  store::saveFlags(g.wantOn, g.tripped);
  SchedCtx ctx = {0, st == 1};
  emitEvent("ch_schedule", [](JsonObject o, void *p) {
    o["ch"] = ((SchedCtx *)p)->ch;
    o["on"] = ((SchedCtx *)p)->on;
  }, &ctx);
  Serial.printf("[relay] scheduled %s (the session and limits still decide)\n", st == 1 ? "ON" : "OFF");
  bump();
}

// The numbers behind a relay block, for the relay log (see the same function of the rbAmp firmware). Caller holds StateLock.
static void blockDetail(const char *block, char *buf, size_t n) {
  buf[0] = 0;
  if (!block) return;
  if (!strcmp(block, "quota")) {
    snprintf(buf, n, "%.3gkWh", (double)g.cfg.kwh_max);
  } else if (!strcmp(block, "tripped")) {
    snprintf(buf, n, "%.1fA>%.1fA", (double)g.tripA, (double)g.cfg.amp_max);
  } else if (!strcmp(block, "expired")) {
    if (g.cfg.sess_mode == SESS_DURATION) {
      if (g.cfg.dur_min % 60 == 0) snprintf(buf, n, "%uh", (unsigned)(g.cfg.dur_min / 60));
      else snprintf(buf, n, "%umin", (unsigned)g.cfg.dur_min);
    }
  } else if (!strcmp(block, "voltage")) {
    bool low = g.cfg.volt_min > 0 && g.reading.v < g.cfg.volt_min;
    snprintf(buf, n, low ? "%.0fV<%.0fV" : "%.0fV>%.0fV", (double)g.reading.v, (double)(low ? g.cfg.volt_min : g.cfg.volt_max));
  } else if (!strcmp(block, "temp")) {
    float hottest = NAN;
    uint8_t which = 0;
    for (uint8_t k = 0; k < temp::count(); k++) {
      float c = temp::value(k);
      if (!isnan(c) && (isnan(hottest) || c > hottest)) hottest = c, which = k;
    }
    if (!isnan(hottest)) snprintf(buf, n, "T%u %.1fC>%.1fC", which + 1, (double)hottest, (double)g.cfg.temp_max);
  } else if (!strcmp(block, "offline")) {
    snprintf(buf, n, "%umin", (unsigned)g.cfg.offline_off_min);
  }
}

static void checkRules(bool firstPass) {
  StateLock l;
  checkNext();
  checkReboot();
  applyChannelSchedules();
  // No session starts on its own after pairing: the admin starts the first one with Renew.

  // Over-current (latched until reset).
  float ampNow = g.reading.a - (g.cfg.tare_limits ? g.cfg.tare_a : 0.0f);
  if (!g.tripped && g.cfg.amp_max > 0 && g.reading.ok && ampNow > g.cfg.amp_max) {
    if (++overReads_ >= TRIP_CONFIRM_READS) {
      g.tripped = true;
      g.tripA = ampNow;
      store::saveFlags(g.wantOn, g.tripped);
      struct Ctx {
        float a, limit;
      } ctx = {ampNow, g.cfg.amp_max};  // tared current when tare_limits is on
      emitEvent("overcurrent", [](JsonObject o, void *p) {
        Ctx *c = (Ctx *)p;
        o["ch"] = 0;
        o["val"] = serialized(String(c->a, 2));
        o["limit"] = num4(c->limit);
      }, &ctx);
      bump();
    }
  } else if (!g.tripped) {
    overReads_ = 0;
  }

  // kWh quota.
  double kwh = sessionKwhLimit();  // tared when "tare_limits" is on
  if (g.sess.sid && g.sess.status == SESS_ACTIVE && g.cfg.kwh_max > 0 && kwh >= g.cfg.kwh_max) {
    static const char *ACT[] = {"end", "hold", "warn"};
    struct QCtx {
      double kwh;
      const char *action;
    } q = {kwh, ACT[g.cfg.kwh_action % 3]};
    auto fillQuota = [](JsonObject o, void *p) {
      QCtx *c = (QCtx *)p;
      o["ch"] = 0;
      o["kwh"] = serialized(String(c->kwh, 4));
      o["action"] = c->action;
    };
    if (g.cfg.kwh_action == KWH_WARN) {
      if (!g.sess.over) {  // warn once, keep the power on
        g.sess.over = true;
        store::saveSession(g.sess);
        emitEvent("quota", fillQuota, &q);
        bump();
      }
    } else {
      emitEvent("quota", fillQuota, &q);
      if (g.cfg.kwh_action == KWH_END) endSession("quota");  // end now, even with time left
      g.sess.status = SESS_QUOTA;                            // relay off either way
      store::saveSession(g.sess);
      bump();
    }
  }

  // Session time limit (a disabled meter never renews).
  if (g.disabled) {
    // nothing: no sessions while disabled
  } else if (g.sess.sid && g.sess.status != SESS_EXPIRED) {
    uint32_t nr = nextReset();
    bool due = (nr && timekeep::valid() && timekeep::now() >= nr) || durationElapsedNoClock();
    if (due) {
      endSession("expired");  // no-op if the kWh limit already ended it
      if (g.cfg.auto_renew) {
        startSession(true);
      } else {
        g.sess.status = SESS_EXPIRED;
        store::saveSession(g.sess);
        bump();
      }
    }
  } else if (g.sess.status == SESS_EXPIRED && g.cfg.auto_renew) {
    startSession(true);  // auto renew was switched on while the session had ended
  } else if (g.sess.sid && g.sess.status == SESS_ENDED && g.sess.stopReason == STOP_OTA && g.cfg.auto_renew && !g.disabled) {
    startSession(true);  // the firmware update restart ended it: with Auto renew a new one starts at once
  }

  // Remember the real start time once the clock becomes valid.
  if (g.sess.sid && !g.sess.start && timekeep::valid()) {
    g.sess.start = timekeep::now() - (msSince(g.sess.startMs)) / 1000;
    store::saveSession(g.sess);
  }

  // Relay decision.
  const char *block = nullptr;
  if (g.disabled) block = "disabled";
  else if (g.tripped) block = "tripped";
  else if (!g.sess.sid) block = "no_session";  // paired, first session not started yet (Renew)
  else if (g.sess.status == SESS_QUOTA) block = "quota";
  else if (g.sess.status == SESS_EXPIRED) block = "expired";
  else if (g.sess.status == SESS_ENDED) block = "ended";
  else if (g.cfg.tamper_protect && g.cfg.tamper_action == ACT_HOLD && g.tamper) block = "tamper";
  else if (g.cfg.volt_action == ACT_HOLD && g.voltOut) block = "voltage";
  else if (g.cfg.sensor_action == ACT_HOLD && g.sensorErr) block = "sensor";
  else if (g.cfg.temp_action == ACT_HOLD && g.tempHigh) block = "temp";
  else if (g.paired && g.cfg.offline_off_min && g.offlineSinceMs &&
           msSince(g.offlineSinceMs) >= g.cfg.offline_off_min * 60000UL)
    block = "offline";
  if (block && strcmp(block, "offline") == 0 && !offlineEventSent_ && g.wantOn) {
    emitEvent("offline_relay_off");
    offlineEventSent_ = true;
  }
  if (!block || strcmp(block, "offline") != 0) offlineEventSent_ = false;
  if (firstPass) relayLog(0, false, "restart");  // every relay was off during the restart

  bool on = g.wantOn && block == nullptr;
  // Anti-chatter: OFF is immediate, but ON again only after RELAY_MIN_OFF_MS off. A condition that
  // flips quickly (noisy tamper wire, value on the edge of a limit) then cannot pulse the SSR
  // (a lamp would flicker / glow brighter and dimmer).
  static uint32_t offSinceMs = 0;
  if (on && !g.relayOn && !firstPass && offSinceMs && msSince(offSinceMs) < RELAY_MIN_OFF_MS) {
    on = false;
    if (!block) block = g.block;  // keep showing why it was off meanwhile
  }
  if (on != g.relayOn || block != g.block || firstPass) {
    if (on != g.relayOn || firstPass) {
      Serial.printf("[relay] %s%s%s\n", on ? "ON" : "OFF", block ? " - " : "", block ? block : "");
      if (!on) offSinceMs = millis();
      noteRelaySwitch(block);
      if (on != g.relayOn && CHANNEL_RELAY) {  // relay log: what the output really did and why
        const char *why = firstPass ? "restart" : on ? (g.wantSrc ? g.wantSrc : "released") : block ? block : (g.wantSrc ? g.wantSrc : "server");
        char det[28];
        blockDetail(!on && !firstPass ? block : nullptr, det, sizeof det);
        if (!det[0] && !block && g.wantSrc && !strcmp(g.wantSrc, "schedule")) auxrelay::chSchedDetail(0, det, sizeof det);
        relayLog(CHANNEL_RELAY, on, why, det);
      }
      g.wantSrc = nullptr;
    }
    g.relayOn = on;
    g.block = block;
    writeRelays(true);
    bump();
  }
}

// Relay outputs: the measured line (CHANNEL_RELAY) + AUX relays. Written on a change, and every 2 s
// anyway when I2C relay boards are used (recovers from a glitch on the board).
static void writeRelays(bool force) {
  // caller holds StateLock
  static uint32_t lastMask = 0xFFFFFFFF, lastWriteMs = 0;
  static bool errSent = false;
  uint32_t mask = auxrelay::outputMask();
  if (CHANNEL_RELAY && g.relayOn) mask |= 1UL << (CHANNEL_RELAY - 1);
  bool i2c = false;
  for (uint8_t i = 0; i < hw::RELAY_BOARD_COUNT; i++) i2c |= hw::RELAY_BOARD[i].driver != RELAY_GPIO;
  if (relayTest_) return;  // serial "relay test" owns the outputs
  if (relayForce_.exchange(false)) force = true;
  if (!force && mask == lastMask && !(i2c && msSince(lastWriteMs) >= 2000)) return;
  lastMask = mask;
  lastWriteMs = millis();
  bool ok = relays::write(mask);
  if (!ok && !errSent) {
    errSent = true;
    Serial.println("[relay] ERROR: relay board not answering on I2C");
    emitEvent("relay_error");
  } else if (ok && errSent) {
    errSent = false;
    emitEvent("relay_ok");
  }
}

static void batteryTick() {
  if (!battery::enabled()) return;
  static uint32_t atMs = 0;
  static float sent = NAN;
  if (!isnan(batPct_) && msSince(atMs) < 5000) return;
  atMs = millis();
  batPct_ = battery::percent(battery::volts());
  if (isnan(sent) || fabsf(batPct_ - sent) >= 2) {  // the server notices a low battery: send the state when it moved
    sent = batPct_;
    StateLock l;
    bump();
  }
}

// AUX relay automation: live values of the measured line for the event rules.
static void auxTick() {
  batteryTick();
  if (!auxrelay::count()) return;
  auxrelay::Inputs in;
  in.batPct = batPct_;
  {
    StateLock l;
    in.nch = 1;
    in.readOk = g.reading.ok && g.ac;
    in.disabled = g.disabled;
    in.tamper = g.tamper;
    in.ups = g.ups;
    in.reboot = rebootSet_;
    in.voltOut = g.voltOut;
    in.noWifi = g.net <= NET_WIFI_CONNECTING;
    in.noServer = g.paired && g.offlineSinceMs != 0;
    in.tripped[0] = g.tripped;
    if (CHANNEL_RELAY && g.relayOn) in.chRelays |= 1UL << (CHANNEL_RELAY - 1);
    in.a[0] = g.reading.a;
    in.w[0] = g.reading.w;
    in.running[0] = g.sess.sid && g.sess.status == SESS_ACTIVE && !g.disabled;
    if (g.sess.sid && g.cfg.kwh_max > 0) {
      double left = g.cfg.kwh_max - sessionKwhLimit();
      in.balance[0] = left > 0 ? (float)left : 0.0f;
    }
  }
  auxrelay::tick(in);
  StateLock l;
  writeRelays(false);
}

void bumpState() { bump(); }

#if TEMP_ENABLE
// Over-temperature: any sensor above cfg.temp_max triggers (event + action); every sensor back below
// temp_max - TEMP_HYST clears. A sensor that cannot be read does not count either way.
static void checkTemp() {
  // caller holds StateLock
  float hottest = NAN;
  uint8_t which = 0;
  for (uint8_t i = 0; i < temp::count(); i++) {
    float c = temp::value(i);
    if (!isnan(c) && (isnan(hottest) || c > hottest)) {
      hottest = c;
      which = i;
    }
  }
  if (g.cfg.temp_max <= 0 || isnan(hottest)) {
    if (g.tempHigh && g.cfg.temp_max <= 0) {
      g.tempHigh = false;
      emitEvent("temp_ok", [](JsonObject o, void *) { o["disabled"] = true; });
      bump();
    }
    return;
  }
  struct Ctx {
    uint8_t i;
    float c, max;
    const char *action;
  } ctx = {which, hottest, g.cfg.temp_max, ACTION_NAME[g.cfg.temp_action % 3]};
  if (!g.tempHigh && hottest > g.cfg.temp_max) {
    g.tempHigh = true;
    emitEvent("temp_high", [](JsonObject o, void *p) {
      Ctx *c = (Ctx *)p;
      o["i"] = c->i;
      o["c"] = serialized(String(c->c, 1));
      o["max"] = num4(c->max);
      o["action"] = c->action;
    }, &ctx);
    if (g.cfg.temp_action == ACT_END) stopSession(STOP_TEMP);
    bump();
  } else if (g.tempHigh && hottest < g.cfg.temp_max - TEMP_HYST) {
    g.tempHigh = false;
    emitEvent("temp_ok", [](JsonObject o, void *p) {
      o["i"] = ((Ctx *)p)->i;
      o["c"] = serialized(String(((Ctx *)p)->c, 1));
    }, &ctx);
    bump();
  }
}
#endif  // TEMP_ENABLE

// UPS signal input (ups.cpp): report when the UPS starts / stops running on its battery.
static void checkUps() {
  if (!ups::poll()) return;
  StateLock l;
  g.ups = ups::active();
  emitEvent(g.ups ? "ups_on" : "ups_off");
  Serial.printf("[ups] %s\n", g.ups ? "running on the UPS" : "mains is back");
  bump();
}

static void checkTamper() {
#if TAMPER_ENABLE
  static uint8_t same = 0;
  bool open = digitalRead(PIN_TAMPER) == TAMPER_OPEN_LEVEL;
  StateLock l;
  if (open == g.tamper) {
    same = 0;
    return;
  }
  if (++same < TAMPER_DEBOUNCE_TICKS) return;  // debounce (~1 s): a long tamper wire picks up noise
  same = 0;
  g.tamper = open;
  if (open && g.cfg.tamper_protect) {
    const char *act = ACTION_NAME[g.cfg.tamper_action % 3];
    emitEvent("tamper_open", [](JsonObject o, void *p) { o["action"] = (const char *)p; }, (void *)act);
    if (g.cfg.tamper_action == ACT_END) stopSession(STOP_TAMPER);
  } else {
    emitEvent(open ? "tamper_open" : "tamper_close");
  }
  bump();
#endif  // TAMPER_ENABLE (no switch fitted: never open)
}

void task(void *) {
  uint32_t tick = 0;
  bool first = true;
  // Report conditions that are already present at boot (docs/protocol.md §2.5).
  {
    StateLock l;
    if (g.tamper) emitEvent("tamper_open", [](JsonObject o, void *) { o["boot"] = 1; });
    if (g.ups) emitEvent("ups_on", [](JsonObject o, void *) { o["boot"] = 1; });
    if (g.tripped) emitEvent("overcurrent", [](JsonObject o, void *) { o["boot"] = 1; });
  }
  TickType_t last = xTaskGetTickCount();
  for (;;) {
    sys::crumb(sys::CR_CONTROL, "sensor");
    if (tick % (1000 / CONTROL_TICK_MS) == 0) readSensor();
#if TEMP_ENABLE
    sys::crumb(sys::CR_CONTROL, "temperature");
    temp::poll();
    if (temp::takeFresh()) {
      StateLock l;
      tempsPending_ = true;
      checkTemp();
    }
#endif
    sys::crumb(sys::CR_CONTROL, "rules");
    checkTamper();
    checkUps();
    checkRules(first);
    {  // a sensor check that cannot collect enough valid readings ends as failed after 60 s
      StateLock l;
      sc::Result res;
      if (check_.tick(millis(), res)) reportCheck(res);
    }
    sys::crumb(sys::CR_CONTROL, "aux");
    auxTick();
    first = false;

    // Record a reading every read_s; send the buffered readings every report_s.
    uint32_t readMs, sendMs;
    {
      StateLock l;
      sendMs = (uint32_t)g.cfg.report_s * 1000UL;
      readMs = (uint32_t)(g.cfg.read_s ? g.cfg.read_s : g.cfg.report_s) * 1000UL;
    }
    bool now = reportNow_.exchange(false), summary;
    {
      StateLock l;
      summary = g.cfg.summary;  // "Core data only": a reading only on request (Get Data Now)
    }
    if (now || (!summary && msSince(lastReportMs_) >= readMs)) {
      lastReportMs_ = millis();
      sys::crumb(sys::CR_CONTROL, "telemetry");
      pushTelemetry();
    }
    if (now || msSince(lastSendReqMs_) >= sendMs) {
      lastSendReqMs_ = millis();
      sendReq_ = true;
    }
    tick++;
    vTaskDelayUntil(&last, pdMS_TO_TICKS(CONTROL_TICK_MS));
  }
}

}  // namespace control
