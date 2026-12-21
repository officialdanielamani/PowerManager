#pragma once
#include <Arduino.h>

// Elapsed time since a millis() stamp, safe against a stamp that another task wrote a moment AFTER this one read the clock.
// A plain "millis() - stamp" is then slightly negative, which an unsigned subtraction turns into ~4.29 billion ms ("stuck for
// 4294967 s"): a false timeout. A stamp up to 65 s in the "future" counts as 0 ms elapsed. (Wrap after 49.7 days is fine.)
inline uint32_t msSince(uint32_t now, uint32_t stamp) {
  uint32_t d = now - stamp;
  return d > 0xFFFF0000u ? 0 : d;
}
// The same against the clock right now.
inline uint32_t msSince(uint32_t stamp) { return msSince((uint32_t)millis(), stamp); }
// True once millis() has reached a deadline set as millis() + x (wrap-safe, unlike millis() >= deadline). Only for a deadline
// that is cleared / re-armed with a flag: a deadline older than 24.8 days looks like it is in the future again.
inline bool msReached(uint32_t deadline) { return (int32_t)(millis() - deadline) >= 0; }
