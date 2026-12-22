#pragma once
// LittleFS on a directory of the PC (OUTBOX_TEST_DIR)
#include <Arduino.h>
#include <cstdio>
#include <cstdarg>
#include <string>
#include <sys/stat.h>
#include <unistd.h>
#include <dirent.h>
inline size_t g_fsTotal = (size_t)1 << 30;   // size of the pretend flash (the test makes it small)
inline unsigned long g_readBytes = 0;   // bytes read through File (the test checks that a backlog is not read again and again)
struct File {
  FILE *fp = nullptr;
  DIR *dp = nullptr;
  std::string nm;
  operator bool() const { return fp != nullptr || dp != nullptr || isEntry; }
  File openNextFile() {
    File f;
    while (dp) {
      struct dirent *e = readdir(dp);
      if (!e) break;
      if (e->d_name[0] == '.') continue;
      f.nm = e->d_name;
      f.fp = nullptr;
      f.dp = nullptr;
      f.isEntry = true;
      return f;
    }
    return f;
  }
  bool isEntry = false;
  const char *name() { return nm.c_str(); }
  bool available() {
    if (!fp) return false;
    int c = fgetc(fp);
    if (c == EOF) return false;
    ungetc(c, fp);
    return true;
  }
  String readStringUntil(char t) {
    std::string out;
    int c;
    while ((c = fgetc(fp)) != EOF && c != t) { out += (char)c; g_readBytes++; }
    return String(out);
  }
  size_t size() { if (!fp) return 0; long cur = ftell(fp); fseek(fp, 0, SEEK_END); long n = ftell(fp); fseek(fp, cur, SEEK_SET); return n; }
  size_t print(const String &s) { return fwrite(s.c_str(), 1, s.length(), fp); }
  size_t print(const char *s) { return fwrite(s, 1, strlen(s), fp); }
  size_t print(char c) { return fwrite(&c, 1, 1, fp); }
  size_t printf(const char *f, ...) { va_list a; va_start(a, f); int n = vfprintf(fp, f, a); va_end(a); return n; }
  void close() { if (fp) fclose(fp); fp = nullptr; if (dp) closedir(dp); dp = nullptr; isEntry = false; }
};
struct LittleFSClass {
  std::string root = "/tmp/outbox_test_fs";
  std::string p(const char *x) { return root + x; }
  bool begin(bool = false, const char * = "", int = 0, const char * = "") { ::mkdir(root.c_str(), 0755); return true; }
  bool exists(const char *x) { struct stat s; return stat(p(x).c_str(), &s) == 0; }
  bool exists(const String &x) { return exists(x.c_str()); }
  bool rename(const char *a, const char *b) { return ::rename(p(a).c_str(), p(b).c_str()) == 0; }
  size_t totalBytes() { return g_fsTotal; }
  size_t usedBytes() {   // every file takes whole 4 KB blocks, like the real thing
    size_t u = 0;
    DIR *d = opendir(p("/ob").c_str());
    if (!d) return 0;
    while (struct dirent *e = readdir(d)) {
      if (e->d_name[0] == '.') continue;
      struct stat st;
      if (stat((p("/ob/") + e->d_name).c_str(), &st) == 0) u += (st.st_size + 4095) / 4096 * 4096 + 4096;
    }
    closedir(d);
    return u;
  }
  bool mkdir(const char *x) { return ::mkdir(p(x).c_str(), 0755) == 0; }
  bool remove(const char *x) { return ::remove(p(x).c_str()) == 0; }
  bool remove(const String &x) { return remove(x.c_str()); }
  File open(const char *x, const char *mode = "r") {
    File f;
    const char *m = !strcmp(mode, "r") ? "r" : !strcmp(mode, "a") ? "a" : !strcmp(mode, "w") ? "w" : mode;
    struct stat st;
    if (stat(p(x).c_str(), &st) == 0 && S_ISDIR(st.st_mode)) {
      f.dp = opendir(p(x).c_str());
      return f;
    }
    f.fp = fopen(p(x).c_str(), m);
    return f;
  }
  File open(const String &x, const char *mode = "r") { return open(x.c_str(), mode); }
};
static LittleFSClass LittleFS;
#define FILE_APPEND "a"
#define FILE_WRITE "w"
#define FILE_READ "r"
