// Host test of the offline buffer (src/outbox.cpp): order, byte budget of a batch, acknowledged number, low-memory mode.
#include <cstdlib>
#include <cstdio>
#include <vector>
#include "outbox.h"

SerialT Serial;
static int fails = 0;
#define CHECK(c, msg) do { if (!(c)) { printf("FAIL  %s (line %d)\n", msg, __LINE__); fails++; } else printf("ok    %s\n", msg); } while (0)

static String item(int seq, int pad) { return String("{\"seq\":") + seq + ",\"pad\":\"" + std::string(pad, 'x').c_str() + "\"}"; }

int main() {
  system("rm -rf /tmp/outbox_test_fs");
  CHECK(outbox::begin(), "starts on an empty file system");

  // 40 readings of about 1 KB each: a batch of at most 8 KB comes out, in order, from the oldest
  for (int i = 1; i <= 40; i++) outbox::push(outbox::TEL, i, item(i, 1000));
  CHECK(outbox::count() == 40, "40 items waiting");
  std::vector<outbox::Item> b;
  outbox::nextBatch(b, 50, 8192);
  size_t bytes = 0;
  for (auto &x : b) bytes += x.json.length();
  CHECK(!b.empty() && b.size() <= 8 && bytes <= 8192, "a batch stops at the byte budget (8 KB), not at 50 items");
  CHECK(b.front().seq == 1, "the batch starts with the oldest item");
  bool inorder = true;
  for (size_t i = 1; i < b.size(); i++) inorder &= b[i].seq == b[i - 1].seq + 1;
  CHECK(inorder, "the batch is in order");
  outbox::nextBatch(b, 50, 0);
  CHECK(b.size() == 40, "without a budget all 40 come (50 max)");

  // acknowledge the first batch: the next one continues without a gap or a repeat
  outbox::nextBatch(b, 50, 8192);
  uint32_t last = b.back().seq, n1 = b.size();
  outbox::ackUpTo(last);
  outbox::nextBatch(b, 50, 8192);
  CHECK(b.front().seq == last + 1, "after the ack the next batch starts right behind it");
  CHECK(outbox::count() == 40 - n1, "the count follows the ack");

  // everything to flash (low-memory mode while a firmware update runs), the order stays
  outbox::setLowMem(true);
  for (int i = 41; i <= 60; i++) outbox::push(outbox::TEL, i, item(i, 1000));
  outbox::setLowMem(false);
  uint32_t expect = last + 1;
  bool gap = false;
  int guard = 0;
  while (outbox::count() && guard++ < 100) {
    outbox::nextBatch(b, 50, 8192);
    if (b.empty()) break;
    for (auto &x : b) { if (x.seq != expect) gap = true; expect = x.seq + 1; }
    outbox::ackUpTo(b.back().seq);
  }
  CHECK(!gap && expect == 61 && outbox::count() == 0, "items from RAM and flash come out in order, none lost, none twice");

  // an event waits behind older readings and is sent alone
  outbox::push(outbox::TEL, 61, item(61, 100));
  outbox::push(outbox::EVT, 62, "{\"seq\":62,\"e\":\"x\"}");
  outbox::push(outbox::TEL, 63, item(63, 100));
  outbox::nextBatch(b, 50, 8192);
  CHECK(b.size() == 1 && b[0].seq == 61, "readings before an event go first");
  outbox::ackUpTo(61);
  outbox::nextBatch(b, 50, 8192);
  CHECK(b.size() == 1 && b[0].kind == outbox::EVT && b[0].seq == 62, "the event goes alone");
  outbox::ackUpTo(62);
  outbox::nextBatch(b, 50, 8192);
  CHECK(b.size() == 1 && b[0].seq == 63, "then the reading behind it");
  outbox::ackUpTo(63);

  // a single item above the budget is still sent (a batch has at least one item)
  outbox::push(outbox::TEL, 64, item(64, 9000));
  outbox::nextBatch(b, 50, 8192);
  CHECK(b.size() == 1 && b[0].seq == 64, "one big item goes alone");
  outbox::ackUpTo(64);

  // the stuck-queue case of 1.2.7: the acknowledged number ahead of the new items
  outbox::push(outbox::TEL, 5, item(5, 10));
  outbox::push(outbox::TEL, 6, item(6, 10));
  CHECK(outbox::count() == 2, "two old numbers are waiting");
  outbox::nextBatch(b, 50, 8192);
  CHECK(b.empty(), "items at or below the acknowledged number are not sent ...");
  CHECK(outbox::dropAcked() && outbox::count() == 0, "... and dropAcked() forgets them, the queue is free again");
  printf(fails ? "OUTBOX TEST FAILED\n" : "OUTBOX TEST PASSED\n");
  return fails ? 1 : 0;
}
