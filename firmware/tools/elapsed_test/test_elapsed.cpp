// src/elapsed.h: elapsed time against a millis() stamp that another task wrote just AFTER the clock was read
// (the "task net stuck for 4294967 s" false restart of 1.2.15), and the 49.7 day wrap.
#include <cstdio>
#include "elapsed.h"

static int fails = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); fails++; } } while (0)

int main() {
  g_fakeMs = 10000;
  CHECK(msSince(4000u) == 6000u);                 // normal
  CHECK(msSince(10000u) == 0u);
  CHECK(msSince(10001u) == 0u);                   // stamped 1 ms after the clock was read: 0, not 4294967295
  CHECK(msSince(10000u + 60000u) == 0u);          // up to ~65 s ahead still 0
  uint32_t now = 10000;
  CHECK(msSince(now, 10003u) == 0u);              // the two-argument form (clock read earlier in the function)
  CHECK(msSince(now, 9000u) == 1000u);
  // wrap of millis() at 49.7 days
  g_fakeMs = 500;
  CHECK(msSince(0xFFFFFF00u) == 756u);            // stamp before the wrap, clock after it
  g_fakeMs = 0xFFFFFFF0u;
  CHECK(msSince(5u) == 0u);                       // stamp 21 ms after the wrap while the clock is still before it
  // a stamp older than 24.8 days is still a long time, not "negative"
  g_fakeMs = 3000000000u;
  CHECK(msSince(1000u) == 2999999000u);
  // deadline helper
  g_fakeMs = 1000;
  CHECK(!msReached(2000u));
  g_fakeMs = 2000;
  CHECK(msReached(2000u));
  g_fakeMs = 0xFFFFFF00u;                         // deadline set just before the wrap
  uint32_t due = g_fakeMs + 60000u;
  CHECK(!msReached(due));
  g_fakeMs = 70000u;
  CHECK(msReached(due));
  puts(fails ? "elapsed test FAILED" : "elapsed test OK");
  return fails ? 1 : 0;
}
