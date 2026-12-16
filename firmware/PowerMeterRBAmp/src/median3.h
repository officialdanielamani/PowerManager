// Median of three for the rbAmp reads. The module's I2C registers carry no CRC, so a glitch on the bus can turn a read into a
// finite but absurd number. Every value that matters is read three times and the middle one is used: one bad read is outvoted
// (two good reads agree, the bad one is the highest or lowest), and the energy counter never sees it.
#pragma once
#include <math.h>
#include <stddef.h>
#include <stdint.h>
#include <string.h>

namespace med3 {

static const float SANE_MAX = 1.0e7f;   // nothing the module measures (V, A, W, Hz, PF) comes near this

// Sort key of a float read: garbage (NaN, infinite, absurd) sorts to the top so that it can never be the middle value
// unless two reads are garbage.
inline float key(float f) { return (isfinite(f) && fabsf(f) < SANE_MAX) ? f : 3.0e38f; }

// The middle of three reads; garbage counts as the largest.
inline float of(float a, float b, float c) {
  float ka = key(a), kb = key(b), kc = key(c);
  float mid = ka > kb ? (kb > kc ? kb : (ka > kc ? kc : ka)) : (ka > kc ? ka : (kb > kc ? kc : kb));
  return mid >= 3.0e38f ? 0.0f : mid;   // two or three garbage reads: no value
}

// A block of registers read three times (a, b, c, same length, a multiple of 4): every aligned 4-byte word is taken from the read
// that holds the middle value of the three (as a float), the result is written to `a`. Words that are not floats are copied
// from a read as they were (one of the three), which is harmless: only the float words are used.
inline void blockWords(uint8_t *a, const uint8_t *b, const uint8_t *c, size_t len) {
  for (size_t off = 0; off + 4 <= len; off += 4) {
    float fa, fb, fc;
    memcpy(&fa, a + off, 4);
    memcpy(&fb, b + off, 4);
    memcpy(&fc, c + off, 4);
    float ka = key(fa), kb = key(fb), kc = key(fc);
    const uint8_t *pick;
    if ((ka <= kb && kb <= kc) || (kc <= kb && kb <= ka)) pick = b;        // b is the middle
    else if ((kb <= ka && ka <= kc) || (kc <= ka && ka <= kb)) pick = a;   // a is the middle
    else pick = c;
    float fp;
    memcpy(&fp, pick + off, 4);
    if (key(fp) >= 3.0e38f) memset(a + off, 0, 4);   // the middle one is garbage too (two or three bad reads): no value
    else if (pick != a) memcpy(a + off, pick + off, 4);
  }
}

}  // namespace med3
