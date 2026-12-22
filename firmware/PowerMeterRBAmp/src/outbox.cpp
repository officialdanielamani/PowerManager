#include "outbox.h"
#include "elapsed.h"

#include <LittleFS.h>
#include <Preferences.h>
#include <deque>
#include "../config.h"

// RAM first, flash only when needed: readings wait in RAM until the server acknowledges them, so a
// meter that is online (fast read intervals included) does not wear out its flash. They go to the
// LittleFS buffer only when RAM is full, when they are still unsent after OUTBOX_RAM_MAX_AGE_MS, or
// before an event (events always go to flash, behind everything older, so the order is kept).
#ifndef OUTBOX_RAM_ITEMS
#define OUTBOX_RAM_ITEMS 120
#endif
#ifndef OUTBOX_RAM_BYTES
#define OUTBOX_RAM_BYTES 48000  // and at most this much JSON in RAM (DRDY records are bigger)
#endif
#ifndef OUTBOX_RAM_MAX_AGE_MS
#define OUTBOX_RAM_MAX_AGE_MS 30000
#endif

// Flash nearly full (a meter offline for days): the data is not just cut off at the oldest end. First the oldest readings are
// THINNED: of the oldest segments one reading per OUTBOX_THIN_S is kept (events always stay), the rest is removed, which frees
// most of their space. Only when nothing is left to thin the oldest segments are deleted. The newest readings (the newest
// OUTBOX_THIN_KEEP_RECENT segments) are never touched. The cumulative kWh counters in every reading mean that thinning loses
// resolution, not energy.
#ifndef OUTBOX_THIN_S
#define OUTBOX_THIN_S 900
#endif
#ifndef OUTBOX_THIN_SEGMENTS
#define OUTBOX_THIN_SEGMENTS 10   // oldest segments handled in one step (~500 readings: the buffer lock is held for about a second)
#endif
#ifndef OUTBOX_THIN_KEEP_RECENT
#define OUTBOX_THIN_KEEP_RECENT 10
#endif
#ifndef OUTBOX_DROP_SEGMENTS
#define OUTBOX_DROP_SEGMENTS 10   // oldest segments deleted in one step when thinning has nothing left to do
#endif
#ifndef OUTBOX_MIN_FREE
#define OUTBOX_MIN_FREE 200000    // bytes: below this (or twice the size of a segment) the oldest data is thinned / deleted
#endif

namespace outbox {

struct RamItem {
  Item it;
  uint32_t atMs;
};
static std::deque<RamItem> ram;  // newer than everything on flash, oldest first
static size_t ramBytes = 0;
static void popRam() {
  ramBytes -= min(ramBytes, (size_t)ram.front().it.json.length());
  ram.pop_front();
}

static const char *DIR = "/ob";
static SemaphoreHandle_t lock;
static Preferences prefs;
static bool ok = false;
static uint32_t acked = 0;       // highest acknowledged seq
static uint32_t firstSeg = 1;    // oldest segment number present
static uint32_t lastSeg = 0;     // segment currently appended to (0 = none)
static uint16_t lastSegItems = 0;
static uint16_t pending = 0;     // unacknowledged items

static String segPath(uint32_t n) { return String(DIR) + "/" + String(n) + ".log"; }

// Each line: <seq> <kind> <json>\n
static bool parseLine(const String &line, Item &it) {
  int a = line.indexOf(' ');
  if (a < 1 || (int)line.length() < a + 3) return false;
  it.seq = strtoul(line.substring(0, a).c_str(), nullptr, 10);
  it.kind = (Kind)line[a + 1];
  it.json = line.substring(a + 3);
  return it.seq > 0;
}

// What is known about each segment file, kept in RAM so a big backlog is never read again just to count it: the smallest and
// largest number in it and how many items it holds. Segment n lives in slot n % OUTBOX_SEGMENTS (the range of numbers in use is
// always shorter than that). Without this every acknowledgement and every send round read ALL files again (up to ~3.5 MB of flash
// after hours offline), which kept the network task busy for longer than the 5 s task watchdog allows.
struct SegMeta {
  uint32_t minSeq, maxSeq;
  uint16_t items;
  bool thin;  // already thinned to one reading per OUTBOX_THIN_S (RAM only: after a restart a thinned file is simply thinned again, which changes nothing)
};
static SegMeta meta[OUTBOX_SEGMENTS];
static SegMeta &metaOf(uint32_t n) { return meta[n % OUTBOX_SEGMENTS]; }

// Reads one segment file completely (the only place that does). The loop lets other tasks run now and then.
static void scanSeg(uint32_t n, SegMeta &m, uint16_t *unacked) {
  File f = LittleFS.open(segPath(n), "r");
  m = SegMeta{0, 0, 0};
  uint16_t un = 0, lines = 0;
  while (f && f.available()) {
    String line = f.readStringUntil('\n');
    if (!(++lines & 15)) vTaskDelay(1);  // do not hold the CPU for the whole file
    Item it;
    if (!parseLine(line, it)) continue;
    if (!m.items || it.seq < m.minSeq) m.minSeq = it.seq;
    if (it.seq > m.maxSeq) m.maxSeq = it.seq;
    m.items++;
    if (it.seq > acked) un++;
  }
  if (f) f.close();
  if (unacked) *unacked = un;
}

// Unacknowledged items of a segment: from the numbers alone when the whole file is on one side of the acknowledged number,
// otherwise (one file at the border) by reading it.
static uint16_t unackedOf(uint32_t n) {
  SegMeta &m = metaOf(n);
  if (!m.items || m.maxSeq <= acked) return 0;
  if (m.minSeq > acked) return m.items;
  uint16_t un = 0;
  SegMeta tmp;
  scanSeg(n, tmp, &un);
  return un;
}

static void recountPending() {
  pending = 0;
  for (uint32_t n = firstSeg; n && n <= lastSeg; n++) pending += unackedOf(n);
}

static void rescan() {
  firstSeg = 0;
  lastSeg = 0;
  pending = 0;
  memset(meta, 0, sizeof(meta));
  File dir = LittleFS.open(DIR);
  while (dir) {
    File e = dir.openNextFile();
    if (!e) break;
    String nm = e.name();
    uint32_t n = strtoul(nm.c_str(), nullptr, 10);
    e.close();
    if (!n) {
      if (nm.endsWith(".tmp")) LittleFS.remove(String(DIR) + "/" + nm);  // left by a thinning that was interrupted
      continue;
    }
    if (!firstSeg || n < firstSeg) firstSeg = n;
    if (n > lastSeg) lastSeg = n;
  }
  if (!firstSeg) firstSeg = lastSeg = 0;
  while (firstSeg && lastSeg - firstSeg >= OUTBOX_SEGMENTS) {  // more files than a full buffer holds: the oldest go
    LittleFS.remove(segPath(firstSeg));
    firstSeg++;
  }
  for (uint32_t n = firstSeg; n && n <= lastSeg; n++) {
    if (!LittleFS.exists(segPath(n))) continue;
    uint16_t un = 0;
    scanSeg(n, metaOf(n), &un);
    pending += un;
    if (n == lastSeg) lastSegItems = metaOf(n).items;
  }
}

bool begin() {
  lock = xSemaphoreCreateMutex();
  prefs.begin("ob", false);
  acked = prefs.getUInt("ack", 0);
  if (!LittleFS.begin(true)) {  // formats on first use
    Serial.println("[outbox] LittleFS mount failed, offline buffer disabled");
    return false;
  }
  if (!LittleFS.exists(DIR)) LittleFS.mkdir(DIR);
  rescan();
  ok = true;
  Serial.printf("[outbox] %u item(s) waiting from before reboot\n", pending);
  return true;
}

static void dropOldestSegment() {
  for (; firstSeg && firstSeg <= lastSeg; firstSeg++) {
    if (LittleFS.exists(segPath(firstSeg))) {
      uint16_t un = unackedOf(firstSeg);
      LittleFS.remove(segPath(firstSeg));
      metaOf(firstSeg).items = 0;
      pending -= min(pending, un);
      Serial.printf("[outbox] full: dropped %u oldest item(s)\n", un);
      firstSeg++;
      return;
    }
  }
}

static uint32_t lastSegBytes = 0;  // size of the last full segment
static bool needRoom = false;      // the flash is getting full: maintain() (network task) makes room

static size_t freeBytes() {
  size_t t = LittleFS.totalBytes(), u = LittleFS.usedBytes();
  return t > u ? t - u : 0;
}
static size_t reserveBytes() { return max((size_t)OUTBOX_MIN_FREE, (size_t)lastSegBytes * 2); }

static String tmpPath(uint32_t k) { return String(DIR) + "/t" + String(k) + ".tmp"; }

// "ts":<seconds> of a stored line (0 = none)
static uint32_t tsOf(const String &line) {
  int i = line.indexOf("\"ts\":");
  return i < 0 ? 0 : (uint32_t)strtoul(line.c_str() + i + 5, nullptr, 10);
}

// Thins the oldest run of segments that were not thinned yet (at most OUTBOX_THIN_SEGMENTS in a row). Caller holds the lock.
// Returns false when there is nothing left to thin, true when it handled a run (even if that freed little).
static bool thinOldest() {
  const uint32_t limit = lastSeg > OUTBOX_THIN_KEEP_RECENT ? lastSeg - OUTBOX_THIN_KEEP_RECENT : 0;  // only numbers below this
  auto thinnable = [&](uint32_t n) { return n < limit && metaOf(n).items && !metaOf(n).thin && LittleFS.exists(segPath(n)); };
  uint32_t a = 0;
  for (uint32_t n = firstSeg; n && n < limit; n++)
    if (thinnable(n)) {
      a = n;
      break;
    }
  if (!a) return false;
  uint32_t len = 0;
  while (len < OUTBOX_THIN_SEGMENTS && thinnable(a + len)) len++;

  SegMeta outMeta[OUTBOX_THIN_SEGMENTS];
  memset(outMeta, 0, sizeof(outMeta));
  uint32_t m = 0, outItems = 0, lastBucket = 0xFFFFFFFFu, noTs = 0, seen = 0, kept = 0, lines = 0;
  bool failed = false;
  File out;
  for (uint32_t k = 0; k < len && !failed; k++) {
    File f = LittleFS.open(segPath(a + k), "r");
    while (f && f.available() && !failed) {
      String line = f.readStringUntil('\n');
      if (!(++lines & 15)) vTaskDelay(1);  // let the other tasks run
      Item it;
      if (!parseLine(line, it) || it.seq <= acked) continue;
      seen++;
      bool keep = it.kind == EVT;  // events always stay
      if (!keep) {
        uint32_t ts = tsOf(line);
        if (ts) {
          uint32_t b = ts / OUTBOX_THIN_S;  // the first reading of each period stays
          if (b != lastBucket) {
            keep = true;
            lastBucket = b;
          }
        } else {
          keep = (noTs++ % 30) == 0;  // no time in it: every 30th
        }
      }
      if (!keep) continue;
      if (!out || outItems >= OUTBOX_SEGMENT_ITEMS) {
        if (out) out.close();
        if (m >= OUTBOX_THIN_SEGMENTS) {
          failed = true;
          break;
        }
        out = LittleFS.open(tmpPath(m), "w");
        if (!out) {
          failed = true;
          break;
        }
        m++;
        outItems = 0;
      }
      if (out.print(line) != line.length() || out.print('\n') != 1) failed = true;  // no room for the new file: nothing is changed
      SegMeta &o = outMeta[m - 1];
      if (!o.items || it.seq < o.minSeq) o.minSeq = it.seq;
      if (it.seq > o.maxSeq) o.maxSeq = it.seq;
      o.items++;
      outItems++;
      kept++;
    }
    if (f) f.close();
  }
  if (out) out.close();
  const bool worthIt = !failed && kept * 10 < seen * 9;  // it must remove at least a tenth, else leave the files alone
  if (!worthIt) {
    for (uint32_t j = 0; j < m; j++) LittleFS.remove(tmpPath(j));
    for (uint32_t k = 0; k < len; k++) metaOf(a + k).thin = true;  // do not try this run again
    return true;
  }
  for (uint32_t k = 0; k < len; k++) {
    LittleFS.remove(segPath(a + k));
    metaOf(a + k) = SegMeta{0, 0, 0, false};
  }
  for (uint32_t j = 0; j < m; j++) {
    LittleFS.rename(tmpPath(j).c_str(), segPath(a + j).c_str());
    metaOf(a + j) = outMeta[j];
    metaOf(a + j).thin = true;
  }
  recountPending();
  Serial.printf("[outbox] flash nearly full: %u readings of %u segments thinned to one per %u min (%u kept)\n", (unsigned)seen, (unsigned)len,
                (unsigned)(OUTBOX_THIN_S / 60), (unsigned)kept);
  return true;
}

// One step towards free space: thin the oldest data, and when none is left to thin delete the oldest segments (never the one
// being written). Caller holds the lock. Returns false when it could do nothing.
static bool roomStep(size_t want) {
  if (thinOldest()) return true;
  bool any = false;
  for (uint8_t i = 0; i < OUTBOX_DROP_SEGMENTS && freeBytes() < want; i++) {
    uint32_t n = firstSeg;
    while (n && n < lastSeg && !LittleFS.exists(segPath(n))) n++;
    if (!n || n >= lastSeg) break;
    firstSeg = n;
    dropOldestSegment();
    any = true;
  }
  return any;
}

// All the steps at once (a segment is about to be written and the flash is nearly full). Caller holds the lock.
static void makeRoom() {
  const size_t want = reserveBytes() * 3;
  for (int i = 0; i < 40 && freeBytes() < want; i++)
    if (!roomStep(want)) break;
  needRoom = false;
}

// Called by the network task: makes room in steps, so the control task is never held up for long.
void maintain() {
  if (!ok || !needRoom) return;
  xSemaphoreTake(lock, portMAX_DELAY);
  const size_t want = reserveBytes() * 3;
  if (freeBytes() >= want || !roomStep(want)) needRoom = false;
  xSemaphoreGive(lock);
}

// Appends one item to the flash segments. Caller holds the lock.
static void flashAppend(Kind kind, uint32_t seq, const String &json) {
  if (!lastSeg || lastSegItems >= OUTBOX_SEGMENT_ITEMS) {
    if (lastSeg) {  // a new file starts: is there room for more?
      File sf = LittleFS.open(segPath(lastSeg), "r");
      if (sf) {
        lastSegBytes = sf.size();
        sf.close();
      }
      size_t fr = freeBytes();
      if (fr < reserveBytes()) needRoom = true;  // the network task makes room
      if (fr < (size_t)lastSegBytes + 16384) makeRoom();  // no time to wait for it
    }
    lastSeg++;
    if (!firstSeg) firstSeg = lastSeg;
    lastSegItems = 0;
    while (lastSeg - firstSeg >= OUTBOX_SEGMENTS) dropOldestSegment();
    metaOf(lastSeg) = SegMeta{0, 0, 0, false};  // (after the drop: with 100 segments the oldest shares this slot)
  }
  File f = LittleFS.open(segPath(lastSeg), "a");
  if (f) {
    f.printf("%lu %c ", (unsigned long)seq, (char)kind);
    f.print(json);
    f.print('\n');
    f.close();
    SegMeta &m = metaOf(lastSeg);
    if (!m.items || seq < m.minSeq) m.minSeq = seq;
    if (seq > m.maxSeq) m.maxSeq = seq;
    m.items++;
    lastSegItems++;
    pending++;
  }
}

// Moves the oldest RAM items to flash (keeps the order). Caller holds the lock.
static void spill(size_t n) {
  while (n-- && !ram.empty()) {
    RamItem &r = ram.front();
    if (r.it.seq > acked) flashAppend(r.it.kind, r.it.seq, r.it.json);
    popRam();
  }
}

// All readings kept in RAM go to flash (a firmware update needs the memory: TLS buffers are about 40 KB).
static bool lowMem = false;
void setLowMem(bool on) { lowMem = on; }

void freeRam() {
  if (!ok) return;
  xSemaphoreTake(lock, portMAX_DELAY);
  spill(ram.size());
  xSemaphoreGive(lock);
}

void push(Kind kind, uint32_t seq, const String &json) {
  if (!ok) return;
  xSemaphoreTake(lock, portMAX_DELAY);
  uint32_t now = millis();
  if (kind == EVT) {  // events are kept on flash right away, behind all older items
    spill(ram.size());
    flashAppend(kind, seq, json);
  } else {
    ram.push_back({{seq, kind, json}, now});
    ramBytes += json.length();
    if (ram.size() > OUTBOX_RAM_ITEMS) spill(OUTBOX_SEGMENT_ITEMS);  // offline for a while: to flash
    while (ramBytes > OUTBOX_RAM_BYTES && ram.size() > 1) spill(1);
    size_t old = 0;
    for (auto &r : ram) {
      if (msSince(now, r.atMs) < OUTBOX_RAM_MAX_AGE_MS) break;
      old++;
    }
    spill(old);  // not acknowledged in time: keep them safe on flash
  }
  if (lowMem) spill(ram.size());  // firmware update running: nothing stays in RAM
  xSemaphoreGive(lock);
}

void nextBatch(std::vector<Item> &out, uint16_t max, size_t maxBytes) {
  out.clear();
  if (!ok) return;
  size_t bytes = 0;  // JSON collected so far: a batch is copied into RAM, so it stops at the byte budget (at least one item)
  bool stop = false;  // the byte budget is used up: nothing after this point may be added (the order must stay)
  auto full = [&](size_t add) { return out.size() >= max || (maxBytes && !out.empty() && bytes + add > maxBytes); };
  xSemaphoreTake(lock, portMAX_DELAY);
  for (uint32_t n = firstSeg; n && n <= lastSeg && !full(0) && !stop; n++) {
    if (metaOf(n).maxSeq <= acked) continue;  // nothing in it is left to send (also an empty or missing file)
    File f = LittleFS.open(segPath(n), "r");
    while (f && f.available() && !full(0)) {
      Item it;
      if (!parseLine(f.readStringUntil('\n'), it) || it.seq <= acked) continue;
      if (it.kind != EVT && full(it.json.length())) {  // the next one goes into the next batch
        stop = true;
        break;
      }
      if (it.kind == EVT) {  // events are sent on their own
        if (out.empty()) out.push_back(it);
        f.close();
        xSemaphoreGive(lock);
        return;
      }
      bytes += it.json.length();
      out.push_back(it);
    }
    if (f) f.close();
  }
  for (auto &r : ram) {  // then the newer items still in RAM (not after a stop: the order stays)
    if (stop || full(r.it.json.length())) break;
    if (r.it.seq <= acked) continue;
    bytes += r.it.json.length();
    out.push_back(r.it);
  }
  xSemaphoreGive(lock);
}

uint16_t count() { return pending + ram.size(); }
uint32_t ackedSeq() { return acked; }

// Items at or below the acknowledged number are done (a stored "ack" can be ahead of the items after a reset of the counter):
// they stay in RAM and in "Waiting to send" but are never sent, which stops the whole queue.
// Segments that are completely acknowledged are deleted (never the one being appended to).
static void pruneAcked() {
  while (firstSeg && firstSeg < lastSeg) {
    SegMeta &m = metaOf(firstSeg);
    if (m.items && m.maxSeq > acked && LittleFS.exists(segPath(firstSeg))) break;
    LittleFS.remove(segPath(firstSeg));
    m.items = 0;
    firstSeg++;
  }
}

bool dropAcked() {
  if (!ok) return false;
  bool any = false;
  xSemaphoreTake(lock, portMAX_DELAY);
  while (!ram.empty() && ram.front().it.seq <= acked) {
    popRam();
    any = true;
  }
  pruneAcked();
  recountPending();
  xSemaphoreGive(lock);
  return any;
}

void ackUpTo(uint32_t seq) {
  if (!ok || seq <= acked) return;
  xSemaphoreTake(lock, portMAX_DELAY);
  acked = seq;
  prefs.putUInt("ack", acked);
  while (!ram.empty() && ram.front().it.seq <= acked) popRam();
  pruneAcked();
  recountPending();
  xSemaphoreGive(lock);
}

void clear() {
  if (!ok) return;
  xSemaphoreTake(lock, portMAX_DELAY);
  for (uint32_t n = firstSeg; n && n <= lastSeg; n++) LittleFS.remove(segPath(n));
  ram.clear();
  ramBytes = 0;
  firstSeg = lastSeg = 0;
  lastSegItems = pending = 0;
  memset(meta, 0, sizeof(meta));
  acked = 0;
  prefs.putUInt("ack", 0);
  xSemaphoreGive(lock);
}

}  // namespace outbox
