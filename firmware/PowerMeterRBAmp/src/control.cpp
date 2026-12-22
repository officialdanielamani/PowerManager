#include "control.h"
#include "elapsed.h"

#include <atomic>
#include <sys/time.h>

#include "../config.h"
#include "outbox.h"
#include "relaylog.h"
#include "rbamp.h"
#include "sensorcheck.h"
#include "hwprofile.h"
#include "relays.h"
#include "storage.h"
#include "system.h"
#include "auxrelay.h"
#include "battery.h"
#include "ups.h"
#include "sessstats.h"
#include "temp.h"
#include "timekeep.h"
#include "weekly.h"

namespace control {

static std::atomic<uint32_t> stateVer_{1};
static std::atomic<bool> reportNow_{false};
static std::atomic<bool> sendReq_{false};  // time to send (report_s passed, event, Get Data Now)
static uint32_t lastSendReqMs_ = 0, lastReportMs_ = 0;
static bool offlineEventSent_ = false;
static SemaphoreHandle_t drdySem_ = nullptr;
static volatile uint32_t drdyEdges_ = 0;  // falling edges seen on PIN_DRDY since the start
static bool drdyLive_ = false;            // a DRDY signal is arriving (a wired rbAmp gives 5-10 edges a second): sent in the state, the server greys out the DRDY option without it
static uint32_t relaySwitches_ = 0;

static void bump() { stateVer_++; }
uint32_t stateVersion() { return stateVer_; }
uint32_t relaySwitches() { return relaySwitches_; }
static const char *SENS_NAME[] = {"ok", "no_reply", "bad"};
static const char *ACTION_NAME[] = {"run", "hold", "end"};
static bool indep() { return g.cfg.mode == MODE_INDEPENDENT; }

// ------------------------------------------------------------------ outbox helpers

static void stampTime(JsonDocument &doc) {
  if (timekeep::valid()) {
    struct timeval tv;
    gettimeofday(&tv, nullptr);
    doc["ts"] = (uint32_t)tv.tv_sec;
    if (g.cfg.read_ms % 1000) doc["ms"] = (uint16_t)(tv.tv_usec / 1000);  // sub-second readings (DRDY)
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

// ------------------------------------------------------------------ energy / sessions

static double slotEnergy(uint8_t s) {
  // caller holds StateLock
  if (indep()) return g.ch[s].e;
  double t = 0;
  for (uint8_t i = 0; i < g.nch; i++) t += g.ch[i].e;
  return t;
}

double slotKwh(uint8_t s) {
  StateLock l;
  double k = slotEnergy(s) - g.sess[s].e0;
  return k > 0 ? k : 0;
}

// ---- zero / tare (docs/protocol.md §13): zero is applied right after every sensor read, tare acts on the limits
static sc::Offsets offs(uint8_t i) {
  const ChConfig &c = g.cfg.ch[i];
  sc::Offsets o;
  o.zeroA = c.zeroA;
  o.zeroW = c.zeroW;
  o.tareA = c.tareA;
  o.tareW = c.tareW;
  return o;
}
static bool slotHasTare(uint8_t slot) {  // a channel governed by this session slot has a tare
  for (uint8_t i = 0; i < g.nch && i < MC_MAX_CH; i++)
    if (slotOf(i) == slot && (g.cfg.ch[i].tareW > 0 || g.cfg.ch[i].tareA > 0)) return true;
  return false;
}
static double slotKwhTared(uint8_t s) {
  double k = slotEnergy(s) - g.sess[s].e0 - g.sess[s].tareKwh;
  return k > 0 ? k : 0;
}
static double slotKwhLimit(uint8_t s) {  // the kWh the limit is compared with: tared when "tare_limits" is on
  if (g.cfg.tare_limits) return slotKwhTared(s);
  double k = slotEnergy(s) - g.sess[s].e0;
  return k > 0 ? k : 0;
}

static sc::Check check_;                       // running sensor check (one at a time)
static float rawA_[MC_MAX_CH], rawW_[MC_MAX_CH];  // the latest read of every channel before the zero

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
  if (!g.nch || ch >= g.nch) {
    err = "bad_channel";
    return false;
  }
  if (!rbamp::present() || !g.readOk) {
    err = "no_sensor";
    return false;
  }
  if (check_.active()) {
    err = "busy";
    return false;
  }
  check_.start(ch, readings, millis());
  Serial.printf("[check] CH%u: sensor check started (%u readings, at least %u s)\n", ch + 1, readings < 10 ? 10 : readings, readings < 10 ? 10 : readings);
  return true;
}

static uint16_t wantMask() {
  uint16_t m = 0;
  for (uint8_t i = 0; i < MC_MAX_CH && i < 16; i++)
    if (g.ch[i].wantOn) m |= 1u << i;
  return m;
}
static uint16_t tripMask() {
  uint16_t m = 0;
  for (uint8_t i = 0; i < MC_MAX_CH && i < 16; i++)
    if (g.ch[i].tripped) m |= 1u << i;
  return m;
}
static void saveFlags() { store::saveFlags(wantMask(), tripMask()); }
static double lastGoodE_[MC_MAX_CH];  // the last counter values that were plausible
static bool lastGoodInit_ = false;
static void saveEnergy() {
  double e[MC_MAX_CH];
  for (int i = 0; i < MC_MAX_CH; i++) e[i] = g.ch[i].e;
  store::saveEnergy(e);
}

// The reset schedule of a slot was changed at this time (0 = never): the next reset is counted from then on, so a new time that
// already passed today does not end the running session at once.
static uint32_t schedAnchor_[MC_MAX_CH + 1];
static bool schedAnchorLoaded_ = false;
static uint32_t schedAnchor(uint8_t slot) {
  if (!schedAnchorLoaded_) {
    for (uint8_t i = 0; i < MC_MAX_CH; i++) schedAnchor_[i] = store::loadSchedAnchor(i);
    schedAnchorLoaded_ = true;
  }
  return slot < MC_MAX_CH ? schedAnchor_[slot] : 0;
}

uint32_t nextReset(uint8_t slot) {
  StateLock l;
  const SessConfig &c = slotSessCfg(slot);
  const SessionState &s = g.sess[slot];
  if (!s.sid) return 0;
  if (c.mode == SESS_DURATION) {
    if (s.start) return s.start + c.dur_min * 60;
    if (timekeep::valid()) return timekeep::now() - (msSince(s.startMs)) / 1000 + c.dur_min * 60;
    return 0;
  }
  if (c.mode == SESS_WEEKLY && timekeep::valid()) {
    uint32_t start = s.start ? s.start : timekeep::now() - (msSince(s.startMs)) / 1000;
    if (schedAnchor(slot) > start) start = schedAnchor(slot);
    return weeklyNext(start, c.wk, c.nwk);
  }
  if (c.mode == SESS_DAILY && timekeep::valid()) {
    uint32_t start = s.start ? s.start : timekeep::now() - (msSince(s.startMs)) / 1000;
    if (schedAnchor(slot) > start) start = schedAnchor(slot);
    uint32_t day = start - start % 86400;
    uint32_t t = day + c.daily_utc_min * 60;
    if (t <= start) t += 86400;
    return t;
  }
  return 0;
}

// Schedule Next Session already carried out (see storage.cpp loadNextDone): a stale copy in a new configuration is dropped.
static uint32_t nextDone_[MC_MAX_CH + 1];
static bool nextDoneLoaded_ = false;
static void dropDoneNext(MeterConfig &c) {
  // caller holds StateLock
  if (!nextDoneLoaded_) {
    store::loadNextDone(nextDone_);
    nextDoneLoaded_ = true;
  }
  if (c.next.at && c.next.at <= nextDone_[MC_MAX_CH]) c.next = NextCfg();
  for (uint8_t i = 0; i < MC_MAX_CH; i++)
    if (c.ch[i].next.at && c.ch[i].next.at <= nextDone_[i]) c.ch[i].next = NextCfg();
}

static bool durationElapsedNoClock(uint8_t slot) {
  const SessConfig &c = slotSessCfg(slot);
  const SessionState &s = g.sess[slot];
  return c.mode == SESS_DURATION && !s.start && !timekeep::valid() && (msSince(s.startMs)) / 60000UL >= c.dur_min;
}

struct SessCtx {
  uint32_t sid;
  int8_t ch;  // -1 = shared session
  bool autoRenew;
  float max;
  const char *reason;
  double kwh;
  const SessStats *st;
};
// Session summary per slot (shared: voltage + total current / power of all channels; independent: the
// channel's own). RAM only, sent with session_end.
static SessStats stats_[MC_MAX_CH];

static float batPct_ = NAN;  // battery % (BATTERY_ENABLE), measured every 5 s: AUX rules and the state sent to the server ("bat")

static void startSession(uint8_t slot, bool autoRenew) {
  // caller holds StateLock
  SessionState &s = g.sess[slot];
  g.sidCounter++;
  store::saveSidCounter(g.sidCounter);
  s.sid = g.sidCounter;
  s.start = timekeep::valid() ? timekeep::now() : 0;
  s.startMs = millis();
  s.e0 = slotEnergy(slot);
  s.status = SESS_ACTIVE;
  s.over = false;
  s.ended = false;
  s.stopReason = STOP_NONE;
  s.tareKwh = 0;
  store::saveSession(slot, s);
  saveEnergy();
  stats_[slot].reset();
  SessCtx ctx = {s.sid, (int8_t)(indep() ? slot : -1), autoRenew, slotKwhMax(slot), nullptr, 0, nullptr};
  emitEvent("session_start", [](JsonObject o, void *p) {
    SessCtx *c = (SessCtx *)p;
    o["sid"] = c->sid;
    if (c->ch >= 0) o["ch"] = c->ch;
    o["auto"] = c->autoRenew;
    o["max"] = num4(c->max);
  }, &ctx);
  bump();
}

static void applyNextOnEnd(uint8_t slot);
static void endSession(uint8_t slot, const char *reason) {
  // caller holds StateLock. Sends session_end once per session.
  SessionState &s = g.sess[slot];
  if (s.ended || !s.sid) return;
  s.ended = true;
  double kwh = slotEnergy(slot) - s.e0;
  SessCtx ctx = {s.sid, (int8_t)(indep() ? slot : -1), false, 0, reason, kwh > 0 ? kwh : 0, &stats_[slot]};
  emitEvent("session_end", [](JsonObject o, void *p) {
    SessCtx *c = (SessCtx *)p;
    o["sid"] = c->sid;
    if (c->ch >= 0) o["ch"] = c->ch;
    o["reason"] = c->reason;
    o["kwh"] = serialized(String(c->kwh, 4));
    if (c->st) c->st->toJson(o);
  }, &ctx);
  saveEnergy();
  // "Schedule Next Session" set to "when the previous session ended": its settings replace the current ones now (a restart, a mode change,
  // a protection or a disabled channel is not such an end). The callers read the configuration after this, so a new session (Auto renew,
  // Renew) starts on them.
  if (!strcmp(reason, "expired") || !strcmp(reason, "quota") || !strcmp(reason, "stopped") || !strcmp(reason, "manual")) applyNextOnEnd(slot);
}

static const char *stopReasonName(uint8_t why) {
  switch (why) {
    case STOP_VOLTAGE: return "voltage";
    case STOP_TAMPER: return "tamper";
    case STOP_SENSOR: return "sensor";
    case STOP_MANUAL: return "stopped";
    case STOP_MODE: return "mode";
    case STOP_TEMP: return "temp";
    case STOP_HW: return "hw_change";
    case STOP_OTA: return "restart";
    case STOP_CHDIS: return "ch_disabled";
    default: return "disabled";
  }
}

// End a slot's session now (protection "end", End command, mode change, disable): relay off until renewed.
static void stopSlot(uint8_t slot, StopReason why) {
  // caller holds StateLock
  SessionState &s = g.sess[slot];
  if (!s.sid || s.status == SESS_ENDED || s.status == SESS_EXPIRED) return;
  endSession(slot, stopReasonName(why));
  s.status = SESS_ENDED;
  s.stopReason = why;
  store::saveSession(slot, s);
  bump();
}
static void stopAll(StopReason why) {
  for (uint8_t i = 0; i < sessSlots(); i++) stopSlot(i, why);
}

static void renewSlot(uint8_t slot, const char *reason, bool autoRenew) {
  // caller holds StateLock
  if (g.disabled) return;  // a disabled meter has no sessions
  if (indep() && slot < MC_MAX_CH && g.cfg.ch[slot].disabled) return;  // a disabled channel has none either
  if (g.sess[slot].sid) endSession(slot, reason);  // no-op if a limit already ended it
  if (!strcmp(reason, "manual")) applyNextOnEnd(slot);  // Renew after the session had already ended: the waiting schedule takes over first
  startSession(slot, autoRenew);
}

void renew(int8_t ch, const char *reason) {
  StateLock l;
  if (!indep()) renewSlot(0, reason, false);
  else if (ch >= 0 && ch < g.nch) renewSlot(ch, reason, false);
  else
    for (uint8_t i = 0; i < sessSlots(); i++) renewSlot(i, reason, false);
}

void endSessions(int8_t ch) {
  StateLock l;
  if (indep() && ch >= 0 && ch < g.nch) stopSlot(ch, STOP_MANUAL);
  else stopAll(STOP_MANUAL);
}

bool anySessionRunning() {
  StateLock l;
  for (uint8_t i = 0; i < sessSlots(); i++)
    if (g.sess[i].sid && g.sess[i].status != SESS_ENDED && g.sess[i].status != SESS_EXPIRED) return true;
  return false;
}

void prepareRestart(bool ota) {
  {
    StateLock l;
    // every running session ends (event session_end, reason hw_change / restart), except after a firmware update the sessions
    // whose channel has "Continue the session after a firmware update restart": they go on with their kWh and time.
    for (uint8_t i = 0; i < sessSlots(); i++) {
      const SessionState &s = g.sess[i];
      if (ota && slotSessCfg(i).keep && s.sid && s.status != SESS_ENDED && s.status != SESS_EXPIRED) {
        store::saveSession(i, g.sess[i]);
        continue;
      }
      stopSlot(i, ota ? STOP_OTA : STOP_HW);
    }
    saveEnergy();
    saveFlags();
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
  saveEnergy();
  saveFlags();
  relays::write(0);
  sys::reboot(500);
}

void setDisabled(bool disabled) {
  StateLock l;
  if (g.disabled == disabled) return;
  g.disabled = disabled;
  store::saveDisabled(disabled);
  if (disabled) stopAll(STOP_DISABLED);  // sessions end, relays off ("disabled" block)
  // Enabled again: no new session. The ended sessions keep the relays off until Renew.
  bump();
}

// ------------------------------------------------------------------ commands

bool setRelay(uint8_t ch, bool on, const char *src, const char *&err) {
  StateLock l;
  err = nullptr;
  if (ch >= MC_MAX_CH || (g.nch && ch >= g.nch)) {
    err = "bad_channel";
    return false;
  }
  if (on) {
    SessStatus st = g.sess[slotOf(ch)].status;
    if (g.disabled) err = "disabled";
    else if (g.cfg.ch[ch].disabled) err = "ch_disabled";
    else if (g.ch[ch].tripped) err = "tripped";
    else if (!g.sess[slotOf(ch)].sid) err = "no_session";
    else if (st == SESS_QUOTA) err = "quota_exceeded";
    else if (st == SESS_EXPIRED || st == SESS_ENDED) err = "session_expired";
    if (err) return false;
  }
  if (g.ch[ch].wantOn != on) {
    g.ch[ch].wantOn = on;
    g.ch[ch].wantSrc = src;
    saveFlags();
    struct Ctx {
      uint8_t ch;
      bool on;
      const char *src;
    } ctx = {ch, on, src};
    emitEvent("relay", [](JsonObject o, void *p) {
      Ctx *c = (Ctx *)p;
      o["ch"] = c->ch;
      o["on"] = c->on;
      o["src"] = c->src;
    }, &ctx);
    bump();
  }
  return true;
}

static std::atomic<bool> relayTest_{false}, relayForce_{false};
void relayTest(bool on) {
  relayTest_ = on;
  if (!on) relayForce_ = true;  // put back what the rules want right away
}

void bumpState() { bump(); }

// The server restores what a corrupted counter lost (command "add_energy"): the channel counter gets addE kWh more and the
// session of that channel its usage back (usedKwh < 0 = leave the session alone). Adding, not setting: the meter has counted
// on since the reset, that stays.
bool addEnergy(uint8_t ch, double addE, double usedKwh, uint32_t rid, const char *&err) {
  StateLock l;
  err = nullptr;
  if (rid && rid == store::energyRid(ch)) return true;  // the same command again (its answer was lost): already done
  if (ch >= g.nch) err = "bad_ch";
  else if (!(addE >= 0 && addE < 1.0e7) || !(usedKwh < 1.0e7)) err = "bad_value";
  if (err) return false;
  g.ch[ch].e += addE;
  if (!(g.ch[ch].e >= 0 && g.ch[ch].e < 1.0e7)) g.ch[ch].e = addE;
  lastGoodE_[ch] = g.ch[ch].e;
  if (usedKwh >= 0 && indep()) {  // used = counter - e0: e0 moves up by the part of the added counter that is not session usage (negative: a merged session's kWh counts here, counter 0 added)
    SessionState &ss = g.sess[slotOf(ch)];
    ss.e0 += addE - usedKwh;
    store::saveSession(slotOf(ch), ss);
  }
  saveEnergy();
  if (rid) store::saveEnergyRid(ch, rid);
  bump();
  return true;
}

bool resetTrip(int8_t ch, const char *src, const char *by) {
  StateLock l;
  bool any = false;
  for (uint8_t i = 0; i < g.nch; i++) {
    if ((ch >= 0 && i != ch) || !g.ch[i].tripped) continue;
    g.ch[i].tripped = false;
    g.ch[i].overReads = 0;
    any = true;
    struct Ctx {
      uint8_t ch;
      const char *src, *by;
    } ctx = {i, src, by};
    emitEvent("trip_reset", [](JsonObject o, void *p) {
      Ctx *c = (Ctx *)p;
      o["ch"] = c->ch;
      o["src"] = c->src;
      if (c->by && *c->by) o["by"] = c->by;
    }, &ctx);
  }
  if (any) {
    saveFlags();
    bump();
  }
  return any;
}

void applyConfig(const MeterConfig &c) {
  auxrelay::commit();  // AUX names + automation (staged by net parseConfig)
  StateLock l;
  bool wasDisabled[MC_MAX_CH];
  for (uint8_t i = 0; i < MC_MAX_CH; i++) wasDisabled[i] = g.cfg.ch[i].disabled;
  SessConfig oldSess[MC_MAX_CH];
  const bool sameMode = c.mode == g.cfg.mode;
  for (uint8_t i = 0; i < sessSlots() && i < MC_MAX_CH; i++) oldSess[i] = slotSessCfg(i);
  if (c.mode != g.cfg.mode) {
    // Shared <-> Independent: the running session(s) end; press Renew to start in the new mode.
    stopAll(STOP_MODE);
    g.cfg = c;
    for (uint8_t i = 0; i < sessSlots(); i++) {
      SessionState &s = g.sess[i];
      if (s.status == SESS_ACTIVE) {  // slot not used before (or never ended): no session yet
        s.status = SESS_ENDED;
        s.stopReason = STOP_MODE;
        s.ended = true;
        store::saveSession(i, s);
      }
    }
  } else {
    g.cfg = c;
  }
  dropDoneNext(g.cfg);
  store::saveConfig(g.cfg);
  // A changed daily / weekly reset time: the running session goes on, the new time counts from now (not from the session start).
  if (sameMode && timekeep::valid()) {
    for (uint8_t i = 0; i < sessSlots() && i < MC_MAX_CH; i++) {
      const SessConfig &n = slotSessCfg(i);
      const SessConfig &o = oldSess[i];
      bool changed = n.mode != o.mode || n.daily_utc_min != o.daily_utc_min || n.nwk != o.nwk || memcmp(n.wk, o.wk, sizeof(n.wk)) != 0;
      if (changed && g.sess[i].sid) {
        schedAnchor(i);  // load first
        schedAnchor_[i] = timekeep::now();
        store::saveSchedAnchor(i, schedAnchor_[i]);
      }
    }
  }
  // A channel that has just been disabled: its session ends (independent mode; in shared mode the one session goes on for the
  // other channels), its relay goes off and does not come back by itself when the channel is enabled again.
  for (uint8_t i = 0; i < g.nch && i < MC_MAX_CH; i++) {
    if (!g.cfg.ch[i].disabled || wasDisabled[i]) continue;
    if (indep()) stopSlot(i, STOP_CHDIS);
    if (g.ch[i].wantOn) {
      g.ch[i].wantOn = false;
      saveFlags();
    }
  }
  // kWh limit raised (or removed) while a session was held at the old limit ("relay off until the session
  // ends"): that session continues. A session that already ENDED stays ended: use Renew to start a new one.
  for (uint8_t i = 0; i < sessSlots(); i++) {
    SessionState &ss = g.sess[i];
    double used = slotKwhLimit(i);
    float max = slotKwhMax(i);
    bool room = max <= 0 || used < max;
    if (!ss.sid || !room || !((ss.status == SESS_QUOTA && !ss.ended) || ss.over)) continue;
    ss.status = SESS_ACTIVE;
    ss.over = false;
    store::saveSession(i, ss);
    struct Ctx {
      int8_t ch;
      double kwh;
      float max;
    } ctx = {(int8_t)(indep() ? i : -1), used > 0 ? used : 0, max};
    emitEvent("quota_cleared", [](JsonObject o, void *p) {
      Ctx *x = (Ctx *)p;
      if (x->ch >= 0) o["ch"] = x->ch;
      o["kwh"] = serialized(String(x->kwh, 4));
      o["max"] = num4(x->max);
    }, &ctx);
  }
  bump();
}

void reportNow() { reportNow_ = true; }
bool takeSendRequest() { return sendReq_.exchange(false); }

// ------------------------------------------------------------------ state

static void sessJson(JsonObject s, uint8_t slot) {
  // caller holds StateLock
  const SessionState &ss = g.sess[slot];
  s["sid"] = ss.sid;
  if (indep()) s["ch"] = slot;
  if (ss.start) s["start"] = ss.start;
  double k = slotEnergy(slot) - ss.e0;
  s["kwh"] = serialized(String(k > 0 ? k : 0, 4));
  if (slotHasTare(slot)) s["kwh_t"] = serialized(String(slotKwhTared(slot), 4));  // the value the limit uses (tare_limits)
  s["max"] = num4(slotKwhMax(slot));
  s["status"] = sessStatusName(ss.status);
  if (ss.over) s["over"] = true;
  s["ended"] = ss.ended;
  if (ss.status == SESS_ENDED) s["end_reason"] = stopReasonName(ss.stopReason);
  uint32_t nr = nextReset(slot);
  if (nr) s["next_reset"] = nr;
}

void stateJson(JsonObject o) {
  StateLock l;
  o["mode"] = indep() ? "independent" : "shared";
  JsonArray relay = o["relay"].to<JsonArray>();
  bool anyTrip = false;
  for (uint8_t i = 0; i < g.nch; i++) {
    JsonObject r = relay.add<JsonObject>();
    r["i"] = i;
    r["on"] = g.ch[i].relayOn;
    r["want"] = g.ch[i].wantOn;
    if (g.ch[i].block) r["block"] = g.ch[i].block;
    else r["block"] = nullptr;
    r["tripped"] = g.ch[i].tripped;
    anyTrip |= g.ch[i].tripped;
  }
  o["tripped"] = anyTrip;
  o["tamper"] = g.tamper;
  if (ups::enabled()) o["ups"] = g.ups;
  o["ac"] = g.ac;
  if (g.disabled) o["disabled"] = true;
#if PIN_DRDY >= 0
  o["drdy_live"] = drdyLive_;
#endif
  if (battery::enabled() && !isnan(batPct_)) o["bat"] = (int)batPct_;
  if (g.voltOut) o["volt_out"] = true;
  if (g.boardLost) o["board_lost"] = g.boardLost;
  if (g.tempHigh) o["temp_high"] = true;
  if (g.sensorErr) o["sensor_err"] = SENS_NAME[g.sensorErr % 3];
  if (!g.nch) o["no_sensor"] = true;
  if (auxrelay::count()) auxrelay::stateJson(o["aux"].to<JsonArray>());
  if (indep()) {
    JsonArray a = o["sessions"].to<JsonArray>();
    for (uint8_t i = 0; i < sessSlots(); i++) sessJson(a.add<JsonObject>(), i);
  } else {
    sessJson(o["sess"].to<JsonObject>(), 0);
  }
}

// ------------------------------------------------------------------ telemetry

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
    if (g.cfg.temp_action == ACT_END) stopAll(STOP_TEMP);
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

// Session progress with every reading (the "state" message is only sent on changes).
static void addSessionProgress(JsonDocument &doc) {
  // caller holds StateLock
  if (indep()) {
    JsonArray ss = doc["ss"].to<JsonArray>();
    for (uint8_t i = 0; i < sessSlots(); i++) {
      JsonObject o = ss.add<JsonObject>();
      o["ch"] = i;
      o["sid"] = g.sess[i].sid;
      double k = slotEnergy(i) - g.sess[i].e0;
      o["kwh"] = serialized(String(k > 0 ? k : 0, 4));
      if (slotHasTare(i)) o["kwh_t"] = serialized(String(slotKwhTared(i), 4));
    }
  } else {
    JsonObject se = doc["s"].to<JsonObject>();
    se["sid"] = g.sess[0].sid;
    double k = slotEnergy(0) - g.sess[0].e0;
    se["kwh"] = serialized(String(k > 0 ? k : 0, 4));
    if (slotHasTare(0)) se["kwh_t"] = serialized(String(slotKwhTared(0), 4));
  }
}

static void pushTelemetry() {
  JsonDocument doc;
  stampTime(doc);
  {
    StateLock l;
    JsonArray ch = doc["ch"].to<JsonArray>();
    if (!g.readOk) doc["se"] = SENS_NAME[(g.lastReadErr ? g.lastReadErr : (uint8_t)SENS_NO_REPLY) % 3];
    if (g.readOk && g.ac) {
      for (uint8_t i = 0; i < g.nch; i++) {
        if (g.boardLost && ((g.boardLost >> (hw::CHANNEL[i].board - 1)) & 1)) continue;  // its board has no voltage: a gap, not zeros
        JsonObject c = ch.add<JsonObject>();
        c["i"] = i;
        const uint8_t bd = hw::CHANNEL[i].board - 1;  // each channel reports the voltage / frequency of its own board
        const float cv = (bd < 8 && g.vb[bd] > 0) ? g.vb[bd] : g.v;
        const uint8_t chz = (bd < 8 && g.hzb[bd]) ? g.hzb[bd] : g.hz;
        if (g.hasVoltage) c["v"] = serialized(String(cv, 1));
        c["a"] = serialized(String(g.ch[i].r.a, 3));
        const bool hasZero = g.cfg.ch[i].zeroA != 0 || g.cfg.ch[i].zeroW != 0;
        if (hasZero) {  // the reading as the sensor gave it, before the zero was subtracted (the server keeps it for the admin)
          c["ra"] = serialized(String(rawA_[i], 3));
          if (g.hasVoltage) c["rw"] = serialized(String(rawW_[i], 1));
        }
        if (g.hasVoltage) {
          c["w"] = serialized(String(g.ch[i].r.w, 1));
          c["pf"] = serialized(String(g.ch[i].r.pf, 2));
          if (chz) c["hz"] = chz;
        }
        c["e"] = serialized(String(g.ch[i].e, 4));
      }
    }
    addTemps(doc);
    addSessionProgress(doc);
  }
  String s;
  queueItem(outbox::TEL, doc, s);
}

// ------------------------------------------------------------------ DRDY frames
// DRDY data mode: every measurement window (~100 ms) is recorded raw. Windows are packed into one
// outbox item per second ("fr": [[ms, V, A1, W1, PF1, A2, ...], ...]) to keep RAM and traffic small.

struct Frame {
  uint64_t atMs;  // epoch ms (uptime ms while the clock is not set)
  float v;
  float a[MC_MAX_CH], w[MC_MAX_CH], pf[MC_MAX_CH];
};
static const uint8_t FRAMES_MAX = 16;
static Frame frames_[FRAMES_MAX];
static uint8_t nFrames_ = 0;
static uint32_t firstFrameMs_ = 0;

static uint64_t nowMs64() {
  if (timekeep::valid()) {
    struct timeval tv;
    gettimeofday(&tv, nullptr);
    return (uint64_t)tv.tv_sec * 1000ULL + tv.tv_usec / 1000;
  }
  return millis();
}

static void addFrame(const rbamp::Sample &smp) {
  // caller holds StateLock
  if (nFrames_ >= FRAMES_MAX) return;  // pushFrames() runs every second, so this does not happen
  Frame &f = frames_[nFrames_++];
  if (nFrames_ == 1) firstFrameMs_ = millis();
  f.atMs = nowMs64();
  f.v = smp.v;
  for (uint8_t i = 0; i < g.nch; i++) {
    f.a[i] = smp.a[i];
    f.w[i] = smp.w[i];
    f.pf[i] = smp.pf[i];
  }
}

static void addSessionProgress(JsonDocument &doc);

static void pushFrames() {
  JsonDocument doc;
  {
    StateLock l;
    if (!nFrames_) return;
    uint32_t ts = (uint32_t)(frames_[0].atMs / 1000);
    doc["ts"] = ts;
    doc["tv"] = timekeep::valid() ? 1 : 0;
    if (!timekeep::valid()) doc["boot"] = store::bootCount();
    if (g.hz) doc["hz"] = g.hz;
    JsonArray e = doc["e"].to<JsonArray>();
    for (uint8_t i = 0; i < g.nch; i++) e.add(serialized(String(g.ch[i].e, 4)));
    JsonArray fr = doc["fr"].to<JsonArray>();
    for (uint8_t k = 0; k < nFrames_; k++) {
      const Frame &f = frames_[k];
      JsonArray x = fr.add<JsonArray>();
      x.add((uint32_t)(f.atMs - (uint64_t)ts * 1000ULL));  // ms after ts
      x.add(serialized(String(f.v, 1)));
      for (uint8_t i = 0; i < g.nch; i++) {
        x.add(serialized(String(f.a[i], 3)));
        x.add(serialized(String(f.w[i], 1)));
        x.add(serialized(String(f.pf[i], 2)));
      }
    }
    nFrames_ = 0;
    addTemps(doc);
    addSessionProgress(doc);
  }
  String s;
  queueItem(outbox::TEL, doc, s);
}

// ------------------------------------------------------------------ sensor

static void IRAM_ATTR onDrdy() {
  drdyEdges_ = drdyEdges_ + 1;
  BaseType_t woken = pdFALSE;
  if (drdySem_) xSemaphoreGiveFromISR(drdySem_, &woken);
  if (woken) portYIELD_FROM_ISR();
}

static void sensorFound() {
  StateLock l;
  g.nch = rbamp::channels();
  g.hasVoltage = rbamp::hasVoltage();
  strncpy(g.variant, rbamp::variantName(), sizeof(g.variant) - 1);
  store::saveChannels(g.nch);
  bump();
}

void begin() {
  outLock_ = xSemaphoreCreateMutex();
#if TAMPER_ENABLE
  pinMode(PIN_TAMPER, INPUT_PULLUP);
#endif
  ups::begin();
  relays::begin();  // all relays OFF first
  drdySem_ = xSemaphoreCreateBinary();
#if PIN_DRDY >= 0
  pinMode(PIN_DRDY, INPUT_PULLUP);
  attachInterrupt(digitalPinToInterrupt(PIN_DRDY), onDrdy, FALLING);
#endif
  {
    StateLock l;
#if TAMPER_ENABLE
    g.tamper = digitalRead(PIN_TAMPER) == TAMPER_OPEN_LEVEL;
#endif
    g.ups = ups::active();
    g.nch = hw::NCH;  // from the CHANNELS table (relays / sessions work before the modules answer)
    store::saveChannels(g.nch);
  }
  temp::begin();
  if (rbamp::begin()) sensorFound();
  else Serial.printf("[rbamp] not ready at start-up (%s); retrying every 5 s\n", rbamp::boardSummary().c_str());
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
  if (g.cfg.sensor_action == ACT_END) stopAll(STOP_SENSOR);
  bump();
}

// Operating voltage range: out for VOLT_OUT_MS triggers, back in range for VOLT_OK_MS clears.
// "No AC" (below SUPPLY_LOST_VOLTAGE) is not a range problem: it keeps the state.
static void checkVoltage(bool ok, float v) {
  // caller holds StateLock
  static uint32_t badSince = 0, goodSince = 0;
  bool enabled = g.hasVoltage && (g.cfg.volt_min > 0 || g.cfg.volt_max > 0);
  if (!enabled) {
    badSince = goodSince = 0;
    if (g.voltOut) {
      g.voltOut = false;
      emitEvent("voltage_ok", [](JsonObject o, void *) { o["disabled"] = true; });
      bump();
    }
    return;
  }
  if (!ok || v < SUPPLY_LOST_VOLTAGE) return;
  uint32_t now = millis();
  bool low = g.cfg.volt_min > 0 && v < g.cfg.volt_min;
  bool out = low || (g.cfg.volt_max > 0 && v > g.cfg.volt_max);
  struct Ctx {
    float v, min, max;
    const char *dir, *action;
  } ctx = {v, g.cfg.volt_min, g.cfg.volt_max, low ? "low" : "high", ACTION_NAME[g.cfg.volt_action % 3]};
  if (out) {
    goodSince = 0;
    if (!badSince) badSince = now;
    if (!g.voltOut && msSince(now, badSince) >= VOLT_OUT_MS) {
      g.voltOut = true;
      emitEvent("voltage_out", [](JsonObject o, void *p) {
        Ctx *c = (Ctx *)p;
        o["v"] = serialized(String(c->v, 1));
        o["min"] = num4(c->min);
        o["max"] = num4(c->max);
        o["dir"] = c->dir;
        o["action"] = c->action;
      }, &ctx);
      if (g.cfg.volt_action == ACT_END) stopAll(STOP_VOLTAGE);
      bump();
    }
  } else {
    badSince = 0;
    if (!goodSince) goodSince = now;
    if (g.voltOut && msSince(now, goodSince) >= VOLT_OK_MS) {
      g.voltOut = false;
      emitEvent("voltage_ok", [](JsonObject o, void *p) { o["v"] = serialized(String(((Ctx *)p)->v, 1)); }, &ctx);
      bump();
    }
  }
}

// Defaults for a config.h written before these settings existed (the generated / example files have them).
#ifndef BOARD_FAULT_MS
#define BOARD_FAULT_MS 5000
#endif
#ifndef BOARD_VOLT_MIN_RATIO
#define BOARD_VOLT_MIN_RATIO 0.8f
#endif

// Boards share one supply (the voltage input is wired from board to board). A board that has no result while the
// others measure, or that measures far less voltage than the others, has a loose / cut voltage wire: its channels
// get no values (no made-up zeros in the history), and the server is told (event "board_fault", state "board_lost").
static void boardWatch(const rbamp::Sample &s) {  // caller holds the StateLock
  static uint32_t since[8] = {0};
  uint32_t now = millis();
  uint8_t lost = g.boardLost;
  for (uint8_t i = 0; i < hw::BOARDS && i < 8; i++) {
    bool faulty = g.ac && s.v >= SUPPLY_LOST_VOLTAGE && (!((s.boards >> i) & 1) || s.vb[i] < s.v * BOARD_VOLT_MIN_RATIO);
    bool isLost = (lost >> i) & 1;
    if (faulty == isLost) {
      since[i] = 0;
      continue;
    }
    if (!since[i]) since[i] = now;
    if (msSince(now, since[i]) >= BOARD_FAULT_MS) {
      lost ^= (uint8_t)(1u << i);
      since[i] = 0;
    }
  }
  if (lost == g.boardLost) return;
  g.boardLost = lost;
  struct Ctx {
    uint8_t mask;
    const rbamp::Sample *s;
  } ctx = {lost, &s};
  emitEvent("board_fault", [](JsonObject o, void *p) {
    Ctx *x = (Ctx *)p;
    o["lost"] = x->mask;  // bit i = board i+1; 0 = all boards have voltage again
    JsonArray v = o["vb"].to<JsonArray>();
    for (uint8_t i = 0; i < hw::BOARDS && i < 8; i++) v.add(serialized(String(((x->s->boards >> i) & 1) ? x->s->vb[i] : 0.0f, 1)));
  }, &ctx);
  bump();
}

// One read of the module: every 100 ms window with DRDY, every second without. Over-current is
// checked on every read, so with DRDY a trip happens within ~200 ms.
static void readSensor() {
  rbamp::Sample smp;
  bool ok = rbamp::read(smp);
  uint8_t err = rbamp::lastError();
  StateLock l;
  g.lastReadErr = ok ? (uint8_t)SENS_OK : (err ? err : (uint8_t)SENS_NO_REPLY);
  checkSensor(ok, g.lastReadErr);
  g.readOk = ok;
  if (ok) {
    g.v = smp.v;
    g.hz = smp.hz;
    for (uint8_t b = 0; b < 8; b++) {
      g.vb[b] = ((smp.boards >> b) & 1) ? smp.vb[b] : 0;
      g.hzb[b] = ((smp.boards >> b) & 1) ? smp.hzb[b] : 0;
    }
    g.readAtMs = millis();
    g.sensorEverOk = true;
    for (uint8_t i = 0; i < g.nch; i++) {  // zero: the sensor offset is subtracted right after the read (§13.4)
      rawA_[i] = smp.a[i];
      rawW_[i] = smp.w[i];
      sc::applyZero(smp.a[i], smp.w[i], offs(i));
    }
    if (check_.active()) {  // sensor check: the RAW values, once per second
      sc::Result res;
      if (check_.channel() >= g.nch) check_.cancel();
      else if (check_.feed(rawA_[check_.channel()], rawW_[check_.channel()], smp.v, millis(), res)) reportCheck(res);
    }
    for (uint8_t i = 0; i < g.nch; i++) {
      g.ch[i].r.a = smp.a[i];
      g.ch[i].r.w = smp.w[i];
      g.ch[i].r.pf = smp.pf[i];
    }
  }
  // The module has its own 5 V supply and keeps answering in a power cut: U ~ 0 = no AC.
  bool acNow = g.hasVoltage ? (ok ? smp.v >= SUPPLY_LOST_VOLTAGE : g.ac) : true;
  if (acNow != g.ac) {
    g.ac = acNow;
    emitEvent(acNow ? "ac_restored" : "ac_lost");
    bump();
  }
  checkVoltage(ok, smp.v);
  if (!ok) return;
  boardWatch(smp);
  if (g.cfg.drdy && !g.cfg.summary) addFrame(smp);  // DRDY data mode: every window is recorded
  if (g.ac) {  // session summary (min / max / average)
    float aT = 0, wT = 0;
    for (uint8_t i = 0; i < g.nch; i++) aT += smp.a[i], wT += smp.w[i];
    for (uint8_t sl = 0; sl < sessSlots(); sl++) {
      if (!g.sess[sl].sid || g.sess[sl].ended) continue;
      if (indep()) stats_[sl].add(smp.v, smp.a[sl], smp.w[sl]);
      else stats_[sl].add(smp.v, aT, wT);
    }
  }
  for (uint8_t i = 0; i < g.nch; i++) {
    ChState &c = g.ch[i];
    float lim = g.cfg.ch[i].amp_max;
    float aNow = g.cfg.tare_limits ? sc::taredCurrent(c.r.a, offs(i)) : c.r.a;  // tared current when "tare_limits" is on
    if (!c.tripped && lim > 0 && aNow > lim) {
      if (++c.overReads >= TRIP_CONFIRM_READS) {
        c.tripped = true;
        c.tripA = aNow;
        saveFlags();
        struct Ctx {
          uint8_t ch;
          float a, limit;
        } ctx = {i, aNow, lim};
        emitEvent("overcurrent", [](JsonObject o, void *p) {
          Ctx *x = (Ctx *)p;
          o["ch"] = x->ch;
          o["val"] = serialized(String(x->a, 2));
          o["limit"] = num4(x->limit);
        }, &ctx);
        bump();
      }
    } else if (!c.tripped) {
      c.overReads = 0;
    }
  }
}

// Energy: close a module period every ENERGY_PERIOD_MS; ~60 ms later read each channel's average
// power over it and add avg W x dt (master clock) to the channel's kWh counter.
static const float MAX_PLAUSIBLE_W = 1.0e6f;  // 1 MW on one channel: no clamp of this meter reaches it
static void energyTick() {
  static uint32_t lastStartMs = 0, finishAt = 0, pendingDt = 0, lastSaveMs = 0;
  static bool pending = false;
  uint32_t now = millis();
  if (!rbamp::present()) return;
  if (!pending && msSince(now, lastStartMs) >= ENERGY_PERIOD_MS) {
    uint32_t prev = lastStartMs;
    if (rbamp::periodStart()) {
      pending = true;
      pendingDt = prev ? msSince(now, prev) : 0;
      lastStartMs = now;
      finishAt = now + 60;
    }
  }
  if (pending && (int32_t)(now - finishAt) >= 0) {
    pending = false;
    float avg[MC_MAX_CH] = {0};
    bool valid = false;
    if (rbamp::periodFinish(avg, valid) && valid && pendingDt > 0 && pendingDt < 10000) {
      StateLock l;
      for (uint8_t i = 0; i < g.nch; i++) {
        sc::Offsets o = offs(i);
        float w = avg[i] > o.zeroW ? avg[i] - o.zeroW : 0;  // the zero is subtracted from the energy too
        if (!(w < MAX_PLAUSIBLE_W)) w = 0;                    // garbage from a glitching read (also NaN) never becomes kWh
        g.ch[i].e += (double)w * pendingDt / 3.6e9;           // W x ms -> kWh
        if (!lastGoodInit_) lastGoodE_[i] = g.ch[i].e - (double)w * pendingDt / 3.6e9;
        if (!(g.ch[i].e >= 0 && g.ch[i].e < 1.0e7)) g.ch[i].e = lastGoodE_[i];  // a counter never jumps to garbage: the session kWh stays right
        else lastGoodE_[i] = g.ch[i].e;
        SessionState &ss = g.sess[slotOf(i)];
        if (ss.sid && !ss.ended && o.tareW > 0) ss.tareKwh += sc::tareEnergyKwh(w, o, pendingDt);  // the tare's share
      }
      lastGoodInit_ = true;
    }
  }
  if (msSince(now, lastSaveMs) >= ENERGY_SAVE_MS) {
    lastSaveMs = now;
    StateLock l;
    saveEnergy();
    for (uint8_t sl = 0; sl < sessSlots(); sl++)  // the tare's share must survive a restart (only sessions with a tare: flash wear)
      if (g.sess[sl].sid && slotHasTare(sl)) store::saveSession(sl, g.sess[sl]);
  }
}

// ------------------------------------------------------------------ rules + relays

static void noteRelaySwitch(uint8_t ch, const char *block) {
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
    Serial.printf("[relay] WARNING: %lu changes within a minute (last: CH%u %s)\n", (unsigned long)inWindow, ch + 1,
                  block ? block : "user");
    struct Ctx {
      uint32_t n;
      uint8_t ch;
      const char *why;
    } ctx = {inWindow, ch, block ? block : "user"};
    emitEvent("relay_chatter", [](JsonObject o, void *p) {
      o["n"] = ((Ctx *)p)->n;
      o["ch"] = ((Ctx *)p)->ch;
      o["reason"] = ((Ctx *)p)->why;
    }, &ctx);
  }
}

// Schedule Next Session (docs/protocol.md §3): at the set time the new limits and session details replace the current ones, the
// running session ends and, with Auto renew, a new one starts on them. This meter's clock decides, so it also happens while the
// meter is offline; the event is sent when it is back and the server then follows.
struct NextCtx {
  int8_t ch;
  uint32_t at;
};
// Copies the scheduled settings over the current ones and forgets the schedule (caller holds StateLock).
static NextCfg takeNext(int8_t ch) {
  NextCfg n = ch >= 0 ? g.cfg.ch[ch].next : g.cfg.next;
  if (!nextDoneLoaded_) {
    store::loadNextDone(nextDone_);
    nextDoneLoaded_ = true;
  }
  nextDone_[ch >= 0 ? ch : MC_MAX_CH] = n.at;
  store::saveNextDone(nextDone_);
  if (ch >= 0) {
    ChConfig &cc = g.cfg.ch[ch];
    cc.amp_max = n.amp_max;
    cc.kwh_max = n.kwh_max;
    cc.kwh_action = n.kwh_action;
    cc.sess = n.sess;
    cc.next = NextCfg();
  } else {
    g.cfg.kwh_max = n.kwh_max;
    g.cfg.kwh_action = n.kwh_action;
    g.cfg.sess = n.sess;
    g.cfg.next = NextCfg();
  }
  store::saveConfig(g.cfg);
  return n;
}
static void sendNextEvent(int8_t ch, uint32_t at) {
  NextCtx ctx = {ch, at};
  emitEvent("next_session", [](JsonObject o, void *p) {
    NextCtx *c = (NextCtx *)p;
    if (c->ch >= 0) o["ch"] = c->ch;
    o["at"] = c->at;
  }, &ctx);
  bump();
}
static void runNext(int8_t ch) {
  // caller holds StateLock
  uint8_t slot = ch >= 0 ? ch : 0;
  NextCfg n = takeNext(ch);
  if (n.sess.auto_renew) renewSlot(slot, "next", false);  // the old session ends, the new one starts on the new settings
  else stopSlot(slot, STOP_MANUAL);                          // ends; the relay stays off until Renew
  sendNextEvent(ch, n.at);
}
// The session of `slot` has just ended and a schedule "when the previous session ended" waits: the settings take over now, no new
// session is started here (Auto renew / Renew do that, on the new settings).
static void applyNextOnEnd(uint8_t slot) {
  int8_t ch = indep() ? (int8_t)slot : -1;
  if (ch >= MC_MAX_CH) return;
  const NextCfg &cur = ch >= 0 ? g.cfg.ch[ch].next : g.cfg.next;
  if (!cur.at || !cur.onEnd) return;
  NextCfg n = takeNext(ch);
  sendNextEvent(ch, n.at);
}
static void checkNext() {
  // caller holds StateLock. Needs a valid clock (NTP or RTC); without one it waits.
  if (!timekeep::valid()) return;
  uint32_t t = timekeep::now();
  if (indep()) {
    for (uint8_t i = 0; i < g.nch && i < MC_MAX_CH; i++)
      if (g.cfg.ch[i].next.at && !g.cfg.ch[i].next.onEnd && t >= g.cfg.ch[i].next.at) runNext(i);
  } else if (g.cfg.next.at && !g.cfg.next.onEnd && t >= g.cfg.next.at) {
    runNext(-1);
  }
}

// Relay schedule of a measured channel (config ch[].rsched, auxrelay.h): a change of the scheduled state sets the channel's wish (wantOn).
// Session and limits stay in charge: the relay is only ON when they allow it, so a window that wants ON while the session has ended
// leaves the channel OFF (and it comes ON when a session starts inside the window). An AUX relay is a different thing: it does not look
// at sessions at all. A manual ON / OFF wins until the scheduled state changes again.
static int8_t chSched_[MC_MAX_CH];
static uint32_t chSchedGen_ = 0;
struct SchedCtx {
  int8_t ch;
  bool on;
};
static void applyChannelSchedules() {
  // caller holds StateLock
  uint32_t gen = auxrelay::chSchedGen();
  if (gen != chSchedGen_) {  // first pass, or new schedules / time zone: apply the state again
    chSchedGen_ = gen;
    for (uint8_t i = 0; i < MC_MAX_CH; i++) chSched_[i] = -3;
  }
  for (uint8_t i = 0; i < g.nch && i < MC_MAX_CH; i++) {
    int8_t st = auxrelay::chSchedState(i);
    if (st < 0) {  // no schedule (or no clock yet): nothing to apply, apply when there is
      if (st == -1) chSched_[i] = -3;
      continue;
    }
    if (st == chSched_[i]) continue;
    chSched_[i] = st;
    if (g.disabled || g.cfg.ch[i].disabled || g.ch[i].wantOn == (st == 1)) continue;  // a disabled channel keeps its relay off
    g.ch[i].wantOn = st == 1;
    g.ch[i].wantSrc = "schedule";
    saveFlags();
    SchedCtx ctx = {(int8_t)i, st == 1};
    emitEvent("ch_schedule", [](JsonObject o, void *p) {
      o["ch"] = ((SchedCtx *)p)->ch;
      o["on"] = ((SchedCtx *)p)->on;
    }, &ctx);
    Serial.printf("[relay] CH%u scheduled %s (the session and limits still decide)\n", i + 1, st == 1 ? "ON" : "OFF");
    bump();
  }
}

// The numbers behind a relay block, for the relay log: "3.2kWh" (limit), "12.3A>10.0A" (trip), "2h" (session time), "251V>250V",
// "T1 51.2C>50.0C", "30min". Empty when there is nothing to say. Caller holds StateLock.
static void blockDetail(uint8_t i, const char *block, char *buf, size_t n) {
  buf[0] = 0;
  if (!block) return;
  if (!strcmp(block, "quota")) {
    snprintf(buf, n, "%.3gkWh", (double)slotKwhMax(slotOf(i)));
  } else if (!strcmp(block, "tripped")) {
    snprintf(buf, n, "%.1fA>%.1fA", (double)g.ch[i].tripA, (double)g.cfg.ch[i].amp_max);
  } else if (!strcmp(block, "expired")) {
    const SessConfig &c = slotSessCfg(slotOf(i));
    if (c.mode == SESS_DURATION) {
      if (c.dur_min % 60 == 0) snprintf(buf, n, "%uh", (unsigned)(c.dur_min / 60));
      else snprintf(buf, n, "%umin", (unsigned)c.dur_min);
    }
  } else if (!strcmp(block, "voltage")) {
    bool low = g.cfg.volt_min > 0 && g.v < g.cfg.volt_min;
    snprintf(buf, n, low ? "%.0fV<%.0fV" : "%.0fV>%.0fV", (double)g.v, (double)(low ? g.cfg.volt_min : g.cfg.volt_max));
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
  uint8_t slots = sessSlots();
  // No session starts on its own after pairing: the admin starts the first one(s) with Renew.

  for (uint8_t s = 0; s < slots; s++) {
    SessionState &ss = g.sess[s];
    // kWh quota
    double kwh = slotKwhLimit(s);
    float max = slotKwhMax(s);
    uint8_t act = slotKwhAction(s);
    if (ss.sid && ss.status == SESS_ACTIVE && max > 0 && kwh >= max) {
      static const char *ACT[] = {"end", "hold", "warn"};
      struct QCtx {
        double kwh;
        const char *action;
        int8_t ch;
      } q = {kwh, ACT[act % 3], (int8_t)(indep() ? s : -1)};
      auto fillQuota = [](JsonObject o, void *p) {
        QCtx *c = (QCtx *)p;
        if (c->ch >= 0) o["ch"] = c->ch;
        o["kwh"] = serialized(String(c->kwh, 4));
        o["action"] = c->action;
      };
      if (act == KWH_WARN) {
        if (!ss.over) {  // warn once, keep the power on
          ss.over = true;
          store::saveSession(s, ss);
          emitEvent("quota", fillQuota, &q);
          bump();
        }
      } else {
        emitEvent("quota", fillQuota, &q);
        if (act == KWH_END) endSession(s, "quota");  // end now, even with time left
        ss.status = SESS_QUOTA;                       // relay off either way
        store::saveSession(s, ss);
        bump();
      }
    }
    // Session time limit (a disabled meter never renews)
    const SessConfig &sc = slotSessCfg(s);
    if (g.disabled) {
      // nothing: no sessions while disabled
    } else if (ss.sid && ss.status != SESS_EXPIRED && ss.status != SESS_ENDED) {
      uint32_t nr = nextReset(s);
      bool due = (nr && timekeep::valid() && timekeep::now() >= nr) || durationElapsedNoClock(s);
      if (due) {
        endSession(s, "expired");
        if (sc.auto_renew) {
          startSession(s, true);
        } else {
          ss.status = SESS_EXPIRED;
          store::saveSession(s, ss);
          bump();
        }
      }
    } else if (ss.sid && ss.status == SESS_EXPIRED && sc.auto_renew) {
      startSession(s, true);  // auto renew was switched on while the session had ended
    } else if (ss.sid && ss.status == SESS_ENDED && (ss.stopReason == STOP_OTA || ss.stopReason == STOP_HW) && sc.auto_renew &&
               !(indep() && s < MC_MAX_CH && g.cfg.ch[s].disabled)) {
      startSession(s, true);  // the restart (firmware update / new hardware profile) ended it: with Auto renew a new one starts at once
    }
    // Remember the real start time once the clock becomes valid.
    if (ss.sid && !ss.start && timekeep::valid()) {
      ss.start = timekeep::now() - (msSince(ss.startMs)) / 1000;
      store::saveSession(s, ss);
    }
  }

  // Relay decision per channel. Meter-wide blocks first, then the channel's own.
  const char *meterBlock = nullptr;
  if (g.disabled) meterBlock = "disabled";
  else if (g.cfg.tamper_protect && g.cfg.tamper_action == ACT_HOLD && g.tamper) meterBlock = "tamper";
  else if (g.cfg.volt_action == ACT_HOLD && g.voltOut) meterBlock = "voltage";
  else if (g.cfg.sensor_action == ACT_HOLD && g.sensorErr) meterBlock = "sensor";
  else if (g.cfg.temp_action == ACT_HOLD && g.tempHigh) meterBlock = "temp";
  else if (g.paired && g.cfg.offline_off_min && g.offlineSinceMs &&
           msSince(g.offlineSinceMs) >= g.cfg.offline_off_min * 60000UL)
    meterBlock = "offline";
  bool anyWant = false;
  for (uint8_t i = 0; i < g.nch; i++) anyWant |= g.ch[i].wantOn;
  if (meterBlock && !strcmp(meterBlock, "offline") && !offlineEventSent_ && anyWant) {
    emitEvent("offline_relay_off");
    offlineEventSent_ = true;
  }
  if (!meterBlock || strcmp(meterBlock, "offline") != 0) offlineEventSent_ = false;

  static uint32_t offSince[MC_MAX_CH] = {0};
  static uint32_t lastWriteMs = 0;
  static bool relayErrSent = false;
  bool changed = firstPass;
  if (firstPass) relayLog(0, false, "restart");  // every relay was off during the restart
  for (uint8_t i = 0; i < g.nch; i++) {
    ChState &c = g.ch[i];
    SessStatus st = g.sess[slotOf(i)].status;
    const char *block = meterBlock;
    if (!block) {
      if (g.cfg.ch[i].disabled) block = "ch_disabled";  // disabled channel: relay off, whatever the session says
      else if (c.tripped) block = "tripped";
      else if (!g.sess[slotOf(i)].sid) block = "no_session";  // first session not started yet (Renew)
      else if (st == SESS_QUOTA) block = "quota";
      else if (st == SESS_EXPIRED) block = "expired";
      else if (st == SESS_ENDED) block = "ended";
    }
    bool on = c.wantOn && block == nullptr;
    // Anti-chatter: OFF is immediate; ON again only after RELAY_MIN_OFF_MS off.
    if (on && !c.relayOn && !firstPass && offSince[i] && msSince(offSince[i]) < RELAY_MIN_OFF_MS) {
      on = false;
      if (!block) block = c.block;
    }
    if (on != c.relayOn || block != c.block) {
      if (on != c.relayOn) {
        Serial.printf("[relay] CH%u %s%s%s\n", i + 1, on ? "ON" : "OFF", block ? " - " : "", block ? block : "");
        if (!on) offSince[i] = millis();
        noteRelaySwitch(i, block);
        // relay log: what the output really did and why (a block, else who asked, else a block that ended)
        const char *why = firstPass ? "restart" : on ? (c.wantSrc ? c.wantSrc : "released") : block ? block : (c.wantSrc ? c.wantSrc : "server");
        char det[28];
        blockDetail(i, !on && !firstPass ? block : nullptr, det, sizeof det);
        if (!det[0] && !block && c.wantSrc && !strcmp(c.wantSrc, "schedule")) auxrelay::chSchedDetail(i, det, sizeof det);
        if (i < hw::NCH && hw::CHANNEL[i].relay) relayLog(hw::CHANNEL[i].relay, on, why, det);
        c.wantSrc = nullptr;
      }
      c.relayOn = on;
      c.block = block;
      changed = true;
      bump();
    }
  }
  // Write the board on a change, and every 2 s anyway (recovers from a glitch on the relay board).
  // AUX relays: only their manual ON / OFF (and OFF while the meter is disabled).
  static uint32_t lastAux = 0xFFFFFFFF;
  uint32_t aux = auxrelay::outputMask();  // AUX relays: manual / schedule / event (auxrelay.cpp)
  if (aux != lastAux) {
    lastAux = aux;
    changed = true;
  }
  if (relayTest_) return;  // serial "relay test" owns the outputs
  if (changed || relayForce_.exchange(false) || msSince(lastWriteMs) >= 2000) {
    lastWriteMs = millis();
    uint32_t mask = 0;  // bit k = relay k+1 (CHANNELS in config.h says which relay a channel uses)
    for (uint8_t i = 0; i < g.nch && i < hw::NCH; i++)
      if (g.ch[i].relayOn && hw::CHANNEL[i].relay) mask |= 1UL << (hw::CHANNEL[i].relay - 1);
    mask |= aux;
    bool ok = relays::write(mask);
    if (!ok && !relayErrSent) {
      relayErrSent = true;
      Serial.println("[relay] ERROR: relay board not answering on I2C");
      emitEvent("relay_error");
    } else if (ok && relayErrSent) {
      relayErrSent = false;
      emitEvent("relay_ok");
    }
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

// AUX relay automation: live values for the event rules (per channel; kWh balance and session of the
// session that governs the channel: the shared one, or the channel's own in independent mode).
static void auxTick() {
  batteryTick();
  if (!auxrelay::count()) return;
  auxrelay::Inputs in;
  in.batPct = batPct_;
  {
    StateLock l;
    in.nch = g.nch < auxrelay::MAX_CH ? g.nch : auxrelay::MAX_CH;
    in.readOk = g.readOk && g.ac;
    in.disabled = g.disabled;
    in.tamper = g.tamper;
    in.ups = g.ups;
    in.reboot = hwp::rebootPending() || rebootSet_;
    in.voltOut = g.voltOut;
    in.noWifi = g.net <= NET_WIFI_CONNECTING;
    in.noServer = g.paired && g.offlineSinceMs != 0;
    for (uint8_t i = 0; i < in.nch; i++) {
      in.tripped[i] = g.ch[i].tripped;
      if (g.ch[i].relayOn && i < hw::NCH && hw::CHANNEL[i].relay) in.chRelays |= 1UL << (hw::CHANNEL[i].relay - 1);
      in.a[i] = g.ch[i].r.a;
      in.w[i] = g.ch[i].r.w;
      uint8_t s = slotOf(i);
      const SessionState &ss = g.sess[s];
      in.running[i] = ss.sid && ss.status == SESS_ACTIVE && !g.disabled;
      float max = slotKwhMax(s);
      if (ss.sid && max > 0) {
        double left = max - slotKwhLimit(s);
        in.balance[i] = left > 0 ? (float)left : 0.0f;
      }
    }
  }
  auxrelay::tick(in);
}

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
  static uint32_t changeSince = 0;
  bool open = digitalRead(PIN_TAMPER) == TAMPER_OPEN_LEVEL;
  StateLock l;
  if (open == g.tamper) {
    changeSince = 0;
    return;
  }
  if (!changeSince) changeSince = millis();
  if (msSince(changeSince) < TAMPER_DEBOUNCE_MS) return;  // a long tamper wire picks up noise
  changeSince = 0;
  g.tamper = open;
  if (open && g.cfg.tamper_protect) {
    const char *act = ACTION_NAME[g.cfg.tamper_action % 3];
    emitEvent("tamper_open", [](JsonObject o, void *p) { o["action"] = (const char *)p; }, (void *)act);
    if (g.cfg.tamper_action == ACT_END) stopAll(STOP_TAMPER);
  } else {
    emitEvent(open ? "tamper_open" : "tamper_close");
  }
  bump();
#endif  // TAMPER_ENABLE (no switch fitted: never open)
}

void task(void *) {
  bool first = true;
  {
    StateLock l;  // conditions already present at boot (docs/protocol.md §2.5)
    if (g.tamper) emitEvent("tamper_open", [](JsonObject o, void *) { o["boot"] = 1; });
    if (g.ups) emitEvent("ups_on", [](JsonObject o, void *) { o["boot"] = 1; });
    for (uint8_t i = 0; i < g.nch; i++)
      if (g.ch[i].tripped) {
        uint8_t ch = i;
        emitEvent("overcurrent", [](JsonObject o, void *p) {
          o["ch"] = *(uint8_t *)p;
          o["boot"] = 1;
        }, &ch);
      }
  }
  uint32_t lastReadMs = 0, lastProbeMs = 0;
  TickType_t last = xTaskGetTickCount();
  for (;;) {
    bool drdy;
    {
      StateLock l;
      drdy = g.cfg.drdy;
    }
    bool fresh = false;
    if (drdy) {
      fresh = xSemaphoreTake(drdySem_, pdMS_TO_TICKS(CONTROL_TICK_MS)) == pdTRUE;  // every 100 ms window
      last = xTaskGetTickCount();
    } else {
      vTaskDelayUntil(&last, pdMS_TO_TICKS(CONTROL_TICK_MS));
    }
    uint32_t now = millis();
#if PIN_DRDY >= 0
    {  // is anything driving DRDY? (an unconnected pin only has the pull-up, at most some noise)
      static uint32_t rateAt = 0, rateEdges = 0;
      if (msSince(now, rateAt) >= 2000) {
        uint32_t e = drdyEdges_;
        bool live = (uint32_t)(e - rateEdges) >= 6;  // 3 edges a second or more
        rateAt = now;
        rateEdges = e;
        if (live != drdyLive_) {
          StateLock l;
          drdyLive_ = live;
          bump();
        }
      }
    }
#endif
    if (!rbamp::present() && msSince(now, lastProbeMs) >= 5000) {
      lastProbeMs = now;
      sys::crumb(sys::CR_CONTROL, "sensor probe");
      if (rbamp::begin()) sensorFound();
    }
    if (fresh || msSince(now, lastReadMs) >= SENSOR_READ_MS) {  // without DRDY wired: once a second
      lastReadMs = now;
      sys::crumb(sys::CR_CONTROL, "sensor");
      readSensor();
    }
    sys::crumb(sys::CR_CONTROL, "energy");
    energyTick();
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

    // Normal mode: record a reading every read_s. DRDY mode: every window, packed once a second.
    // Either way the buffered readings are sent every report_s.
    uint32_t readMs, sendMs;
    bool drdyMode, summary;
    {
      StateLock l;
      summary = g.cfg.summary;  // "Core data only": readings only on request (Get Data Now)
      drdyMode = g.cfg.drdy && !summary;
      sendMs = (uint32_t)g.cfg.report_s * 1000UL;
      readMs = g.cfg.read_ms ? g.cfg.read_ms : (uint32_t)(g.cfg.read_s ? g.cfg.read_s : g.cfg.report_s) * 1000UL;
    }
    bool nowReq = reportNow_.exchange(false);
    if (drdyMode) {
      bool due;
      {
        StateLock l;
        due = nFrames_ && (msSince(firstFrameMs_) >= 1000 || nFrames_ >= FRAMES_MAX);
      }
      if (due || nowReq) {
        sys::crumb(sys::CR_CONTROL, "telemetry");
        pushFrames();
      }
    } else if (nowReq || (!summary && msSince(lastReportMs_) >= readMs)) {
      lastReportMs_ = millis();
      sys::crumb(sys::CR_CONTROL, "telemetry");
      pushTelemetry();
    }
    if (nowReq || msSince(lastSendReqMs_) >= sendMs) {
      lastSendReqMs_ = millis();
      sendReq_ = true;
    }
  }
}

}  // namespace control
