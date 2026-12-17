#pragma once
#include <map>
#include <string>
#include <Arduino.h>
// a small working Preferences (strings and bytes), one namespace is enough for the test
struct Preferences {
  static std::map<std::string, std::string> &db() { static std::map<std::string, std::string> m; return m; }
  static bool &full() { static bool f = false; return f; }   // true: every write is lost (settings memory full)
  bool begin(const char *, bool = false) { return true; }
  void end() {}
  bool remove(const char *k) { return db().erase(k) > 0; }
  String getString(const char *k, const String &d = String()) { auto i = db().find(k); return i == db().end() ? d : String(i->second); }
  size_t putString(const char *k, const String &v) { if (full()) return 0; db()[k] = v.c_str(); return v.length(); }
  uint8_t getUChar(const char *k, uint8_t d = 0) { auto i = db().find(k); return i == db().end() ? d : (uint8_t)i->second[0]; }
  size_t putUChar(const char *k, uint8_t v) { if (full()) return 0; db()[k] = std::string(1, (char)v); return 1; }
};
