#pragma once
// In-memory LittleFS for the host test: whole files, replaced when written.
#include <cstdint>
#include <cstddef>
#include <cstring>
#include <map>
#include <string>
#include <vector>
struct File {
  std::string path;
  std::vector<uint8_t> *data = nullptr;  // null = not open
  std::vector<uint8_t> wbuf;
  bool wr = false;
  size_t pos = 0;
  operator bool() const { return data != nullptr || wr; }
  size_t size() const { return data ? data->size() : wbuf.size(); }
  size_t write(const uint8_t *p, size_t n);
  size_t read(uint8_t *p, size_t n) {
    if (!data) return 0;
    size_t k = n < data->size() - pos ? n : data->size() - pos;
    memcpy(p, data->data() + pos, k);
    pos += k;
    return k;
  }
  void close();
};
struct LittleFSClass {
  std::map<std::string, std::vector<uint8_t>> files;
  bool failWrites = false;
  File open(const char *p, const char *mode = "r") {
    File f;
    f.path = p;
    if (mode[0] == 'w') {
      if (failWrites) return f;
      f.wr = true;
      return f;
    }
    auto it = files.find(p);
    if (it != files.end()) f.data = &it->second;
    return f;
  }
  bool remove(const char *p) { return files.erase(p) > 0; }
};
extern LittleFSClass LittleFS;
inline size_t File::write(const uint8_t *p, size_t n) { wbuf.insert(wbuf.end(), p, p + n); return n; }
inline void File::close() {
  if (wr) LittleFS.files[path] = wbuf;
  wr = false;
  data = nullptr;
}
