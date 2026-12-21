#pragma once
// Minimal stand-in for the ESP32 Arduino core: just a clock the test can set.
#include <stdint.h>
inline uint32_t g_fakeMs = 0;
inline uint32_t millis() { return g_fakeMs; }
