// ota.cpp on the PC: trial boot, confirmation, rollback (time out, crash loop), stale / lost notes, full settings memory.
#include <cstdio>
#include <string>
#include <Preferences.h>
#include <esp_ota_ops.h>
#include "config.h"
#include "ota.h"

uint32_t g_ms = 0;
int g_restarts = 0;
SerialT Serial;
EspT ESP;
static int fails = 0;
#define CHECK(c, what) do { if (!(c)) { printf("FAIL  %s\n", what); fails++; } else printf("ok    %s\n", what); } while (0)

static int events = 0;
static std::string lastEvent;
static void ev(const char *name, const char *, int, const char *, const char *) { events++; lastEvent = name; }
static bool srv(String &h, uint16_t &p, bool &t, bool &i) { h = "x"; p = 1; t = false; i = false; return true; }
static bool up() { return true; }
static void nop() {}
static ota::Hooks hooks() { return {nop, nop, ev, srv, up, nop}; }

static void note(const char *tryVer, const char *tagv, const char *prev, int boots) {
  Preferences::db().clear();
  Preferences p;
  if (tryVer) p.putString("try", tryVer);
  if (tagv) p.putString("tagv", tagv);
  if (prev) p.putString("prev", prev);
  p.putUChar("boots", boots);
}
static bool has(const char *k) { return Preferences::db().count(k) > 0; }

// each case runs in its own process: ota.cpp keeps its state in statics, like after one boot of the meter
static void case1() {
  // 1. normal boot: nothing pending
  Preferences::db().clear();
  g_restarts = 0; g_boot = nullptr; g_running = 0;
  ota::begin(hooks());
  ota::tick();
  CHECK(g_restarts == 0 && !has("try"), "a normal boot is not a trial");
}

static void case2() {
  // 2. a new firmware on trial, confirmed by the server: note cleared, ota_ok sent, no rollback later
  note(FW_VERSION, FW_VERSION, "app1", 0);
  g_running = 0; g_ms = 1000; events = 0;
  ota::begin(hooks());
  JsonDocument d; ota::stateJson(d.to<JsonObject>());
  CHECK(std::string(d["state"] | "") == "trial", "state is 'trial' after the update");
  ota::confirm();
  CHECK(!has("try") && !has("tagv") && !has("boots") && lastEvent == "ota_ok", "confirm() clears the note and reports ota_ok");
  g_ms = 100000000;
  ota::tick();
  CHECK(g_restarts == 0, "no rollback after the confirmation");
}

static void case3() {
  // 3. not confirmed within OTA_CONFIRM_MS -> back to the previous slot
  note(FW_VERSION, FW_VERSION, "app1", 0);
  g_ms = 5000; g_restarts = 0; g_boot = nullptr;
  ota::begin(hooks());
  g_ms = 5000 + OTA_CONFIRM_MS - 1000;
  ota::tick();
  CHECK(g_restarts == 0, "no rollback before the time is up");
  g_ms = 5000 + OTA_CONFIRM_MS + 1000;
  ota::tick();
  CHECK(g_restarts == 1 && g_boot && std::string(g_boot->label) == "app1", "after OTA_CONFIRM_MS: boot slot set back to 'prev', restart");
  CHECK(!has("try") && has("rb") && Preferences::db()["rb"] == "no_server", "the rollback is noted (rb = no_server)");
}

static void case4() {
  // 4. a crash loop: the 4th unconfirmed boot rolls back at once
  note(FW_VERSION, FW_VERSION, "app1", 3);
  g_restarts = 0; g_boot = nullptr; g_ms = 1000;
  ota::begin(hooks());
  CHECK(g_restarts == 1 && g_boot && std::string(g_boot->label) == "app1" && Preferences::db()["rb"] == "boots", "4th unconfirmed boot: rollback (boots)");
  note(FW_VERSION, FW_VERSION, "app1", 2);
  g_restarts = 0;
  ota::begin(hooks());
  CHECK(g_restarts == 0, "3rd unconfirmed boot still runs");
}

static void case5() {
  // 5. the note of an update whose image never became the boot slot (power cut): not a trial
  note("1.9.9", "1.9.9", "app1", 0);
  g_restarts = 0;
  ota::begin(hooks());
  JsonDocument d2; ota::stateJson(d2.to<JsonObject>());
  CHECK(std::string(d2["state"] | "") == "ok" && !has("try") && !has("tagv"), "a stale note (other version than the running image) is dropped");
  ota::tick();
  CHECK(g_restarts == 0, "... and does not cause a rollback");
}

static void case6() {
  // 6. an old note without 'tagv' (written by an older firmware) still counts as a trial
  note(FW_VERSION, nullptr, "app1", 0);
  ota::begin(hooks());
  JsonDocument d3; ota::stateJson(d3.to<JsonObject>());
  CHECK(std::string(d3["state"] | "") == "trial", "a note from an older firmware (no tagv) is a trial");
}

static void case7() {
  // 7. after a rollback the old firmware reports it once and forgets
  note(nullptr, nullptr, nullptr, 0);
  Preferences p; p.putString("rb", "no_server"); p.putString("rbver", "1.2.9");
  ota::begin(hooks());
  JsonDocument d4; ota::stateJson(d4.to<JsonObject>());
  CHECK(std::string(d4["state"] | "") == "rolled_back" && std::string(d4["tried"] | "") == "1.2.9", "hello reports rolled_back and the version that failed");
  ota::confirm();
  CHECK(!has("rb") && !has("rbver"), "the report of a rollback is cleared once sent");
}

int main(int argc, char **argv) {
  int c = argc > 1 ? atoi(argv[1]) : 0;
  switch (c) {
    case 1: case1(); break;
    case 2: case2(); break;
    case 3: case3(); break;
    case 4: case4(); break;
    case 5: case5(); break;
    case 6: case6(); break;
    case 7: case7(); break;
    default: printf("no such case\n"); return 2;
  }
  printf(fails ? "FAILED\n" : "PASSED\n");
  return fails ? 1 : 0;
}
