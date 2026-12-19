// Host test of relaylog.h: every word the control code passes has its number, unknown words are 0.
#include <cstdio>
#include "relaylog.h"
static int fails = 0;
#define CHECK(c, msg) do { if (!(c)) { printf("FAIL  %s\n", msg); fails++; } else printf("ok    %s\n", msg); } while (0)
int main() {
  using namespace relaylog;
  CHECK(code("server") == W_SERVER && code("local") == W_LOCAL && code("schedule") == W_SCHEDULE, "command sources");
  CHECK(code("restart") == W_RESTART && code("released") == W_RELEASED, "restart and released");
  CHECK(code("event") == W_AUX_RULE && code("manual") == W_MANUAL, "AUX modes");
  const char *blocks[] = {"disabled", "tamper", "voltage", "sensor", "temp", "offline", "ch_disabled", "tripped", "no_session", "quota", "expired", "ended"};
  bool all = true;
  for (const char *b : blocks) all &= code(b) >= 10 && code(b) <= 21;
  CHECK(all, "all 12 blocks of the relay decision map to 10..21");
  uint8_t seen = 0;
  bool distinct = true;
  uint32_t mask = 0;
  for (const char *b : blocks) { uint8_t c = code(b); if (mask & (1u << (c - 10))) distinct = false; mask |= 1u << (c - 10); seen++; }
  CHECK(distinct && seen == 12, "no two blocks share a number");
  CHECK(code(nullptr) == W_UNKNOWN && code("nonsense") == W_UNKNOWN, "unknown / null give 0");
  printf(fails ? "RELAYLOG TEST FAILED\n" : "RELAYLOG TEST PASSED\n");
  return fails ? 1 : 0;
}
