#include <cassert>
#include <LittleFS.h>
#include <Preferences.h>
#include "auxrelay.h"
#include "hwmap.h"
LittleFSClass LittleFS;
uint32_t g_ms = 100000, g_now = 0; float g_temp[4] = {NAN, NAN, NAN, NAN}; SerialT Serial;
static int events = 0;
static uint8_t lastRelay = 99; static bool lastOn = false; static char lastWhy[24] = "", lastDet[32] = "";
namespace control { void emitEvent(const char *, void (*)(JsonObject, void *), void *) { events++; } void bumpState() {}
  void relayLog(uint8_t r, bool on, const char *why, const char *det) { events++; lastRelay = r; lastOn = on; snprintf(lastWhy, sizeof lastWhy, "%s", why ? why : ""); snprintf(lastDet, sizeof lastDet, "%s", det ? det : ""); } }
// 2026-11-07 is a Saturday. Local = UTC+8 (Malaysia).
static bool on(int i) { return auxrelay::outputMask() & (1u << (hw::auxRelay(i - 1) - 1)); }
int main() {
  // 2026-11-07 00:00 UTC = 1762473600. Local midnight (UTC+8) of Sat 2026-11-07 = 1762473600 - 8*3600.
  const uint32_t SAT0 = 1794009600u - 8 * 3600;
  auto T = [&](int dayOffset, int h, int m) { return SAT0 + dayOffset * 86400 + h * 3600 + m * 60; };
  JsonDocument d;
  deserializeJson(d, R"([
    {"i":0,"name":"Desk Lamp","mode":"schedule","override":true,"else":"off",
     "sched":[{"on":true,"start":1080,"end":1439,"days":127},{"on":true,"start":60,"end":120,"days":32}]},
    {"i":1,"name":"Exhaust Fan","mode":"event","override":false,
     "ev_on":true,"events":[{"src":"temp","idx":1,"cmp":"over","value":50}]},
    {"i":2,"name":"Night","mode":"schedule","else":"off","sched":[{"on":true,"start":1320,"end":360,"days":1}]}])");
  const char *err = nullptr;
  assert(auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err));
  auxrelay::commit();
  auxrelay::Inputs in; in.nch = 1; in.readOk = true;
  auto step = [&](uint32_t now) { g_now = now; g_ms += 6000; auxrelay::tick(in); };
  // Desk lamp: Saturday 01:30 local -> ON (Saturday window); 03:00 -> OFF; 18:30 -> ON; 23:59 -> still ON till midnight
  step(T(0, 1, 30)); assert(on(1));
  assert(lastRelay == 6 && lastOn && !strcmp(lastWhy, "schedule"));    // the relay log: AUX1 is relay 6 here: ON by its schedule
  assert(!strcmp(lastDet, "ON 01:00-02:00"));                          // ... and which window decided
  step(T(0, 3, 0)); assert(!on(1));
  assert(lastRelay == 6 && !lastOn && !strcmp(lastWhy, "schedule") && !strcmp(lastDet, "else OFF"));
  step(T(0, 18, 30)); assert(on(1));
  step(T(0, 23, 59)); assert(on(1));
  step(T(1, 0, 0)); assert(!on(1));       // Sunday 00:00: off
  step(T(1, 1, 30)); assert(!on(1));      // Sunday 01:30: the 01:00-02:00 window is Saturday only
  // Override: Saturday next week 01:05 user turns it OFF -> stays OFF until the automation changes (02:00 end)
  step(T(7, 1, 0)); assert(on(1));
  assert(auxrelay::set(0, false, "server", err)); step(T(7, 1, 5)); assert(!on(1));
  assert(lastRelay == 6 && !lastOn && !strcmp(lastWhy, "server"));     // switched by hand from the server
  step(T(7, 1, 50)); assert(!on(1));      // still overridden
  step(T(7, 2, 0)); assert(!on(1));       // automation -> OFF, override ends
  // "Auto": ends an override at once (01:00-02:00 window of the next Saturday, automation says ON)
  step(T(14, 1, 0)); assert(on(1));
  assert(auxrelay::set(0, false, "server", err)); step(T(14, 1, 5)); assert(!on(1));
  assert(auxrelay::resume(0, "server", err)); step(T(14, 1, 6)); assert(on(1));   // back on the schedule
  assert(!auxrelay::resume(1, "server", err) && !strcmp(err, "automation"));       // override not enabled: refused
  step(T(14, 2, 0));
  step(T(7, 18, 0)); assert(on(1));       // next window ON again
  // Fan: override not allowed
  assert(!auxrelay::set(1, true, "server", err) && !strcmp(err, "automation"));
  g_temp[1] = 49.5; step(T(8, 12, 0)); assert(!on(2));
  g_temp[1] = 50.0; step(T(8, 12, 1)); assert(on(2));    // >= 50 -> ON
  assert(lastRelay == 7 && lastOn && !strcmp(lastWhy, "event") && !strcmp(lastDet, "T2 50.0C >= 50.0C"));   // the relay log says why
  g_temp[1] = 49.5; step(T(8, 12, 2)); assert(on(2));    // hysteresis 1 C: stays ON
  g_temp[1] = 48.9; step(T(8, 12, 3)); assert(!on(2));   // below 49 -> OFF
  assert(!lastOn && !strcmp(lastDet, "T2 48.9C <= 49.0C"));
  g_temp[1] = NAN;  step(T(8, 12, 4)); assert(!on(2));   // sensor lost: keep last state
  // Overnight window Monday 22:00 -> Tuesday 06:00 (days = Monday only)
  step(T(2, 23, 0)); assert(on(3));       // Monday 23:00
  step(T(3, 5, 59)); assert(on(3));       // Tuesday 05:59 (started Monday)
  step(T(3, 6, 0)); assert(!on(3));
  step(T(3, 23, 0)); assert(!on(3));      // Tuesday 23:00: not a Monday start
  // By date: 2026-12-25 20:00 -> 02:00 next day, and every year on 1 Jan (whole day)
  deserializeJson(d, R"([
    {"i":0,"mode":"schedule","else":"off","sched":[{"on":true,"start":1200,"end":120,"date":[2026,12,25]},
                                                   {"on":true,"start":0,"end":0,"date":[0,1,1]}]},
    {"i":1,"mode":"event","ev_on":true,"events":[{"src":"watt","idx":254,"cmp":"over","value":100}]},
    {"i":2,"mode":"event","ev_on":true,"events":[{"src":"tamper","active":true}]}])");
  assert(auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err));
  auxrelay::commit();
  const int XMAS = 48;  // days from Sat 2026-11-07 to Fri 2026-12-25
  step(T(XMAS, 19, 59)); assert(!on(1));
  step(T(XMAS, 20, 0)); assert(on(1));
  step(T(XMAS + 1, 1, 59)); assert(on(1));   // 26 Dec 01:59: started on the 25th
  step(T(XMAS + 1, 2, 0)); assert(!on(1));
  step(T(XMAS + 1, 21, 0)); assert(!on(1));  // 26 Dec evening: not the date
  step(T(XMAS + 7, 12, 0)); assert(on(1));   // 1 Jan 2027 (every year)
  step(T(XMAS + 8, 0, 0)); assert(!on(1));
  step(T(XMAS + 7 + 365, 12, 0)); assert(on(1));  // 1 Jan 2028
  // Any channel over 100 W
  in.nch = 3; in.w[0] = 20; in.w[1] = 30; in.w[2] = 40;
  step(T(60, 12, 0)); assert(!on(2));        // 90 W together, but no single channel over 100 W
  in.w[2] = 150; step(T(60, 12, 1)); assert(on(2));
  in.w[2] = 95; step(T(60, 12, 2)); assert(on(2));   // hysteresis 10 W
  in.w[2] = 80; step(T(60, 12, 3)); assert(!on(2));
  // Tamper
  assert(!on(3)); in.tamper = true; step(T(60, 12, 4)); assert(on(3));
  in.tamper = false; step(T(60, 12, 10)); assert(!on(3));
  // Several conditions, OR-ed (max 3): relay ON while no Wi-Fi OR tamper OR a hot sensor
  in = auxrelay::Inputs(); in.nch = 1; in.readOk = true;
  deserializeJson(d, R"([
    {"i":0,"mode":"event","ev_on":true,"events":[{"src":"wifi","active":true},{"src":"tamper","active":true},{"src":"temp","idx":1,"cmp":"over","value":50}]},
    {"i":1,"mode":"event","ev_on":false,"events":[{"src":"wifi","active":true},{"src":"session","running":false}]},
    {"i":2,"mode":"event","ev_on":true,"events":[{"src":"tamper","active":true}]}])");
  assert(auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err));
  auxrelay::commit();
  g_temp[1] = 20; in.running[0] = true;
  step(T(70, 12, 0)); assert(!on(1) && on(2) && !on(3));   // nothing true: AUX1 off; AUX2 (OFF while any) is ON; AUX3 off
  in.noWifi = true; step(T(70, 12, 1)); assert(on(1) && !on(2));
  in.noWifi = false; step(T(70, 12, 10)); assert(!on(1) && on(2));
  in.tamper = true; step(T(70, 12, 20)); assert(on(1) && on(3));
  in.tamper = false; g_temp[1] = 55; step(T(70, 12, 30)); assert(on(1) && !on(3));   // the third condition alone
  g_temp[1] = 49.5; step(T(70, 12, 40)); assert(on(1));   // hysteresis of that condition only
  g_temp[1] = 48.5; step(T(70, 12, 50)); assert(!on(1));
  in.running[0] = false; step(T(70, 13, 0)); assert(!on(2));   // session ended = the second condition of AUX2
  g_temp[1] = NAN; step(T(70, 13, 10)); assert(!on(1));       // unknown and nothing true: keeps its state (off)
  g_temp[1] = 60; step(T(70, 13, 20)); assert(on(1));
  g_temp[1] = NAN; step(T(70, 13, 30)); assert(on(1));        // unknown, nothing known true: keeps ON
  in.tamper = true; step(T(70, 13, 40)); assert(on(1));       // a known true condition wins over an unknown one
  in.tamper = false; g_temp[1] = 20;
  // a 4th condition is refused
  deserializeJson(d, R"([{"i":0,"mode":"event","events":[{"src":"wifi"},{"src":"tamper"},{"src":"server"},{"src":"ups"}]}])");
  assert(!auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err) && !strcmp(err, "aux.event"));
  deserializeJson(d, R"([{"i":0,"mode":"event","events":[]}])");
  assert(!auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err));   // event mode needs a condition
  // Relay schedule of a MEASURED channel (ch[].rsched): the scheduled state now; control applies it to the channel's wish
  {
    JsonDocument cd;
    deserializeJson(d, R"([{"i":0,"mode":"manual"}])");
    deserializeJson(cd, R"([{"i":0,"rsched":{"else":"off","sched":[{"on":true,"start":480,"end":1200,"days":127}]}},{"i":1,"rsched":{"else":"on","sched":[]}},{"i":2}])");
    uint32_t gen = auxrelay::chSchedGen();
    assert(auxrelay::parse(d.as<JsonArrayConst>(), cd.as<JsonArrayConst>(), 480, err)); auxrelay::commit();
    assert(auxrelay::chSchedGen() != gen);                                           // new schedules: control applies the state again
    step(T(81, 12, 0)); assert(auxrelay::chSchedState(0) == 1);                      // 08:00-20:00 ON
    step(T(81, 21, 0)); assert(auxrelay::chSchedState(0) == 0);                      // outside: else OFF
    assert(auxrelay::chSchedState(1) == 1);                                          // no window: else ON
    assert(auxrelay::chSchedState(2) == -1 && auxrelay::chSchedState(5) == -1);      // no schedule: manual
    gen = auxrelay::chSchedGen();
    assert(auxrelay::parse(d.as<JsonArrayConst>(), cd.as<JsonArrayConst>(), 480, err)); auxrelay::commit();
    assert(auxrelay::chSchedGen() == gen);                                           // same config sent again: nothing changes
    deserializeJson(cd, R"([{"i":0,"rsched":{"sched":[{"on":true,"start":2000,"end":10}]}}])");
    assert(!auxrelay::parse(d.as<JsonArrayConst>(), cd.as<JsonArrayConst>(), 480, err) && !strcmp(err, "aux.sched"));
    // an AUX relay stays independent of the sessions: it follows its own automation with no session at all
    in.nch = 2; in.running[0] = in.running[1] = false;
    deserializeJson(d, R"([{"i":0,"mode":"schedule","else":"on","sched":[]}])");
    assert(auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err)); auxrelay::commit();
    step(T(81, 22, 0)); assert(on(1));
  }
  // Mirror another relay (event "relay", idx = relay number, "active" = that relay is ON): AUX2 = relay 7 follows channel relay 2,
  // AUX3 = relay 8 does the opposite of AUX1 = relay 6. Channels use relays 1..5 here, AUX relays are 6, 7, 8.
  {
    in = auxrelay::Inputs(); in.nch = 1; in.readOk = true;
    deserializeJson(d, R"([{"i":0,"mode":"manual"},
      {"i":1,"mode":"event","ev_on":true,"events":[{"src":"relay","idx":2,"active":true}]},
      {"i":2,"mode":"event","ev_on":false,"events":[{"src":"relay","idx":6,"active":true}]}])");
    assert(auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err)); auxrelay::commit();
    step(T(90, 12, 0)); assert(!on(2) && on(3));                   // relay 2 OFF, AUX1 OFF -> AUX2 OFF, AUX3 ON (opposite)
    in.chRelays = 1u << 1; step(T(90, 12, 1)); assert(on(2));       // channel relay 2 ON -> AUX2 ON
    assert(auxrelay::set(0, true, "server", err)); step(T(90, 12, 2)); step(T(90, 12, 3)); assert(on(1) && !on(3));   // AUX1 ON -> AUX3 OFF
    in.chRelays = 0; assert(auxrelay::set(0, false, "server", err)); step(T(90, 12, 4)); step(T(90, 12, 5)); assert(!on(2) && on(3));
    // refused: a relay following itself, a loop between AUX relays, a relay that does not exist
    deserializeJson(d, R"([{"i":1,"mode":"event","events":[{"src":"relay","idx":7,"active":true}]}])");
    assert(!auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err) && !strcmp(err, "aux.self"));
    deserializeJson(d, R"([{"i":0,"mode":"event","events":[{"src":"relay","idx":7,"active":true}]},
      {"i":1,"mode":"event","events":[{"src":"relay","idx":8,"active":false}]},
      {"i":2,"mode":"event","events":[{"src":"wifi"},{"src":"relay","idx":6,"active":true}]}])");
    assert(!auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err) && !strcmp(err, "aux.loop"));   // 1 -> 2 -> 3 -> 1
    deserializeJson(d, R"([{"i":0,"mode":"event","events":[{"src":"relay","idx":7,"active":true}]},
      {"i":1,"mode":"event","events":[{"src":"relay","idx":8,"active":false}]},
      {"i":2,"mode":"manual"}])");
    assert(auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err));                                  // a chain without a loop is fine
    deserializeJson(d, R"([{"i":0,"mode":"event","events":[{"src":"relay","idx":9,"active":true}]}])");
    assert(!auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err) && !strcmp(err, "aux.event"));
    deserializeJson(d, R"([{"i":0,"mode":"event","events":[{"src":"relay","idx":0,"active":true}]}])");
    assert(!auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err) && !strcmp(err, "aux.event"));
  }
  // Disabled meter: everything off
  deserializeJson(d, R"([{"i":0,"mode":"schedule","else":"on","sched":[]}])");
  assert(auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err)); auxrelay::commit();
  step(T(60, 12, 20)); assert(on(1));
  in.disabled = true; step(T(60, 12, 30)); assert(!on(1));
  // Persistence (1.2.12): the configuration and the relay states live in LittleFS, NVS holds nothing.
  {
    deserializeJson(d, R"([{"i":0,"mode":"schedule","else":"on","sched":[]}])");
    assert(auxrelay::parse(d.as<JsonArrayConst>(), JsonArrayConst(), 480, err)); auxrelay::commit();
    assert(LittleFS.files.count("/aux.cfg") && LittleFS.files["/aux.cfg"].size() > 6000);
    assert(Preferences::store().empty());                                      // not a single NVS entry
    auxrelay::begin();                                                         // reload from the file
    in.disabled = false; step(T(60, 12, 40)); assert(on(1));                   // still "else on"
    // A meter that comes from firmware 1.2.11: the blob is in NVS, no file. It is carried over and NVS is emptied.
    Preferences::store()["cfg"] = LittleFS.files["/aux.cfg"];
    uint16_t w = 0x0005;
    Preferences().putUShort("want", w);
    LittleFS.files.clear();
    auxrelay::begin();
    assert(Preferences::store().empty());
    assert(LittleFS.files.count("/aux.cfg") && LittleFS.files.count("/aux.want"));
    assert(LittleFS.files["/aux.want"].size() == 2 && LittleFS.files["/aux.want"][0] == 5);
    step(T(60, 12, 50)); assert(on(1));
    // File write fails (full / unmounted): NVS stays untouched, nothing crashes.
    LittleFS.failWrites = true;
    Preferences::store()["cfg"] = LittleFS.files["/aux.cfg"];
    LittleFS.files.clear();
    auxrelay::begin();
    assert(Preferences::store().count("cfg"));                                 // not lost: the next boot tries again
    LittleFS.failWrites = false;
    auxrelay::wipe();
    assert(LittleFS.files.empty());
  }
  printf("all AUX automation checks passed (%d events)\n", events);
}
