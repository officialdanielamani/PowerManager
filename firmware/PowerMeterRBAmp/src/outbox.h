// Offline buffer: an ordered queue of telemetry items and events on LittleFS.
// Everything sent to the server goes through here (docs/protocol.md §2.4 ordering rule),
// and items are removed only after the server acknowledges them.
//
// Storage: append-only segment files (/ob/<n>.log, OUTBOX_SEGMENT_ITEMS lines each) plus the
// highest acknowledged seq in NVS. Appends are cheap on LittleFS; fully acknowledged segments
// are deleted; when the flash is nearly full the oldest readings are thinned (one per 15 min) and only then the oldest segments
// are deleted, so the newest data is always kept.
#pragma once
#include <Arduino.h>
#include <vector>

namespace outbox {

enum Kind : uint8_t { TEL = 'T', EVT = 'E' };

struct Item {
  uint32_t seq;
  Kind kind;
  String json;
};

bool begin();
void setLowMem(bool on);         // true while a firmware update runs: new readings go to flash at once, not RAM
void freeRam();                  // move everything kept in RAM to flash (memory for a firmware update)
void push(Kind kind, uint32_t seq, const String &json);
// Oldest unacknowledged items, in order: either one event, or up to `max` telemetry items.
void nextBatch(std::vector<Item> &out, uint16_t max, size_t maxBytes = 0);  // maxBytes: stop collecting at this much JSON (0 = no limit)
uint16_t count();
uint32_t ackedSeq();             // highest acknowledged seq
bool dropAcked();                // forget items that are already acknowledged; true if any was dropped
void ackUpTo(uint32_t seq);
void maintain();                 // network task, every loop: makes room in the flash (thin / delete the oldest data) when it is nearly full
void clear();

}  // namespace outbox
