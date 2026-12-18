#pragma once
// One namespace in memory (the test only uses "aux").
#include <cstdint>
#include <cstddef>
#include <cstring>
#include <map>
#include <string>
#include <vector>
struct Preferences {
  static std::map<std::string, std::vector<uint8_t>> &store() { static std::map<std::string, std::vector<uint8_t>> m; return m; }
  bool begin(const char *, bool) { return true; }
  void end() {}
  size_t getBytesLength(const char *k) { auto it = store().find(k); return it == store().end() ? 0 : it->second.size(); }
  size_t getBytes(const char *k, void *p, size_t n) {
    auto it = store().find(k);
    if (it == store().end() || it->second.size() != n) return 0;
    memcpy(p, it->second.data(), n);
    return n;
  }
  size_t putBytes(const char *k, const void *p, size_t n) { store()[k].assign((const uint8_t *)p, (const uint8_t *)p + n); return n; }
  uint16_t getUShort(const char *k, uint16_t d) { uint16_t v = d; getBytes(k, &v, sizeof(v)); return v; }
  void putUShort(const char *k, uint16_t v) { putBytes(k, &v, sizeof(v)); }
  bool isKey(const char *k) { return store().count(k) > 0; }
  void clear() { store().clear(); }
};
