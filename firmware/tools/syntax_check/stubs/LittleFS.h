#pragma once
// Declarations only (syntax check): what auxrelay.cpp uses.
#include <cstddef>
#include <cstdint>
struct File {
  operator bool() const;
  size_t size() const;
  size_t write(const uint8_t *, size_t);
  size_t read(uint8_t *, size_t);
  void close();
};
struct LittleFSClass {
  File open(const char *, const char *mode = "r");
  bool remove(const char *);
};
extern LittleFSClass LittleFS;
