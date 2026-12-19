#pragma once
#include <ArduinoJson.h>
namespace control { void emitEvent(const char *e, void (*fill)(JsonObject, void *) = nullptr, void *ctx = nullptr); void bumpState(); void relayLog(uint8_t, bool, const char *, const char * = nullptr); }
