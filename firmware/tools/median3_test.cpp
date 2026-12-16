// Host test: g++ -std=c++17 -I../PowerMeterRBAmp/src median3_test.cpp && ./a.out
#include "median3.h"
#include <cstdio>
static int bad = 0;
#define CHECK(c) do { if (!(c)) { printf("FAIL line %d: %s\n", __LINE__, #c); bad++; } } while (0)
int main() {
  CHECK(med3::of(10, 11, 12) == 11 && med3::of(12, 10, 11) == 11 && med3::of(11, 12, 10) == 11);
  CHECK(med3::of(100, 5.6e30f, 101) == 101);          // one glitch (finite but absurd) is outvoted, wherever it is
  CHECK(med3::of(5.6e30f, 100, 101) == 101 && med3::of(100, 101, 5.6e30f) == 101);
  CHECK(med3::of(NAN, 230, 231) == 231 && med3::of(230, INFINITY, 230) == 230);
  CHECK(med3::of(5e30f, 6e30f, 100) == 0);            // two garbage reads: no value (never garbage)
  CHECK(med3::of(0, 0, 1500) == 0 && med3::of(1500, 1500, 0) == 1500 && med3::of(-3, -2, -1) == -2);
  // blocks: three reads of 12 bytes (3 floats), the middle of each word, bad words outvoted, bytes copied as they were
  float a[3] = {230.1f, 1.5f, 345.0f}, b[3] = {230.1f, 9.9e30f, 345.0f}, c[3] = {230.1f, 1.5f, -8.8e29f};
  uint8_t ba[12], bb[12], bc[12];
  memcpy(ba, a, 12); memcpy(bb, b, 12); memcpy(bc, c, 12);
  med3::blockWords(ba, bb, bc, 12);
  float r[3]; memcpy(r, ba, 12);
  CHECK(r[0] == 230.1f && r[1] == 1.5f && r[2] == 345.0f);
  // a glitch in the first read, the other two agree
  float d[3] = {7e30f, 1.5f, 345.0f}; memcpy(ba, d, 12); memcpy(bb, a, 12); memcpy(bc, a, 12);
  med3::blockWords(ba, bb, bc, 12); memcpy(r, ba, 12);
  CHECK(r[0] == 230.1f && r[1] == 1.5f && r[2] == 345.0f);
  // two garbage words: zero
  float g[3] = {7e30f, 1.5f, 345.0f}, h[3] = {8e30f, 1.5f, 345.0f}; memcpy(ba, g, 12); memcpy(bb, h, 12); memcpy(bc, a, 12);
  med3::blockWords(ba, bb, bc, 12); memcpy(r, ba, 12);
  CHECK(r[0] == 0 && r[1] == 1.5f);
  printf(bad ? "FAILED\n" : "median3: all checks passed\n");
  return bad;
}
