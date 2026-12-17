#pragma once
#include <map>
#include <string>
#include <Arduino.h>
// a small working Preferences (numbers only): the outbox keeps its acknowledged number in it
struct Preferences {
  static std::map<std::string, uint32_t> &db() { static std::map<std::string, uint32_t> m; return m; }
  bool begin(const char *, bool = false) { return true; }
  void end() {}
  uint32_t getUInt(const char *k, uint32_t d = 0) { auto i = db().find(k); return i == db().end() ? d : i->second; }
  size_t putUInt(const char *k, uint32_t v) { db()[k] = v; return 4; }
};
