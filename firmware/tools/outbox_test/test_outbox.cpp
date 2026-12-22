// Host test of the offline buffer (src/outbox.cpp): order, byte budget of a batch, acknowledged number, low-memory mode.
#include <cstdlib>
#include <cstdio>
#include <vector>
#include "outbox.h"
#include <LittleFS.h>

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

  // A big backlog (hours offline): acknowledging and sending must not read all the files again. That kept the network task
  // busy for seconds and tripped the task watchdog (crash loop, safe mode).
  {
    outbox::clear();
    for (int i = 1; i <= 3000; i++) { outbox::push(outbox::TEL, 1000 + i, item(1000 + i, 1000)); }
    outbox::setLowMem(true); outbox::push(outbox::TEL, 4001, item(4001, 1000)); outbox::setLowMem(false);   // everything to flash
    unsigned long b0 = g_readBytes;
    uint32_t n0 = outbox::count();
    uint32_t expect2 = 1001; int rounds = 0; bool ok2 = true;
    while (outbox::count() && rounds++ < 2000) {
      outbox::nextBatch(b, 50, 8192);
      if (b.empty()) break;
      for (auto &x : b) { if (x.seq != expect2) ok2 = false; expect2 = x.seq + 1; }
      outbox::ackUpTo(b.back().seq);
    }
    unsigned long per = (g_readBytes - b0) / (rounds ? rounds : 1);
    printf("      %u items, %d rounds, %lu bytes read in total, %lu per round\n", (unsigned)n0, rounds, g_readBytes - b0, per);
    CHECK(ok2 && expect2 == 4002 && outbox::count() == 0, "a 3000-item backlog drains completely, in order");
    CHECK(per < 100000, "a round reads about one batch and the border file, not the whole backlog");
  }
  // the acknowledged number far ahead of a big backlog: no endless reading either
  {
    outbox::clear();
    outbox::push(outbox::TEL, 5000, item(5000, 10));
    outbox::ackUpTo(5000);
    outbox::setLowMem(true);
    for (int i = 1; i <= 2000; i++) outbox::push(outbox::TEL, i, item(i, 1000));   // numbers below the acknowledged one
    outbox::setLowMem(false);
    unsigned long b1 = g_readBytes;
    outbox::nextBatch(b, 50, 8192);
    bool dropped = outbox::dropAcked();
    printf("      %lu bytes read\n", g_readBytes - b1);
    CHECK(b.empty() && (dropped || outbox::count() == 0) && outbox::count() == 0, "items below the acknowledged number are forgotten");
    CHECK(g_readBytes - b1 < 300000, "... without reading the backlog three times over");
  }
  // restart: the files are the truth
  {
    outbox::clear();
    outbox::setLowMem(true);
    for (int i = 1; i <= 120; i++) outbox::push(outbox::TEL, i, item(i, 200));
    outbox::setLowMem(false);
    outbox::ackUpTo(70);
    CHECK(outbox::begin() && outbox::count() == 50, "after a restart the count is right (50 of 120 not acknowledged)");
    outbox::nextBatch(b, 50, 0);
    CHECK(!b.empty() && b.front().seq == 71 && b.size() == 50, "and the queue continues at 71");
  }

  // Flash nearly full (a meter offline for days): the oldest readings are thinned to one per 15 minutes, events stay, the newest
  // readings are untouched, and only when nothing is left to thin the oldest are deleted.
  {
    outbox::clear();
    g_fsTotal = 3145728;                       // a 3 MB pretend flash (about 55 segments of 50 readings of 1 KB)
    auto itemTs = [](int seq, uint32_t ts) { return String("{\"ts\":") + (int)ts + ",\"tv\":1,\"pad\":\"" + std::string(1000, 'x').c_str() + "\"}"; };
    const uint32_t T0 = 1700000000;
    auto drain = [&](std::vector<uint32_t> &seqs) {   // everything that is waiting, oldest first (acknowledges it)
      std::vector<outbox::Item> bb;
      int guard = 0;
      while (outbox::count() && guard++ < 5000) {
        outbox::nextBatch(bb, 50, 0);
        if (bb.empty()) break;
        for (auto &x : bb) seqs.push_back(x.seq);
        outbox::ackUpTo(bb.back().seq);
      }
    };
    outbox::setLowMem(true);                   // everything straight to flash
    for (int i = 1; i <= 4000; i++) {          // 33 hours of readings every 30 s, ~4 MB into a 3 MB flash
      outbox::push(i == 40 ? outbox::EVT : outbox::TEL, i, itemTs(i, T0 + i * 30));
      outbox::maintain();                      // (the network task does this every loop)
    }
    outbox::setLowMem(false);
    size_t freeNow = g_fsTotal - LittleFS.usedBytes();
    std::vector<uint32_t> seqs;
    drain(seqs);
    bool inorder = true;
    for (size_t i = 1; i < seqs.size(); i++) inorder &= seqs[i] > seqs[i - 1];
    size_t recentRun = 0;                      // how many of the newest seqs are there without a gap
    for (size_t i = seqs.size(); i-- > 1 && seqs[i] == seqs[i - 1] + 1;) recentRun++;
    size_t oldKept = 0;
    for (uint32_t q : seqs) if (q <= 1000) oldKept++;
    bool hasEvent = false;
    for (uint32_t q : seqs) hasEvent |= q == 40;
    printf("      %zu readings left of 4000, newest run without a gap %zu, %zu of the first 1000 kept, first kept seq %u, free %zu B\n",
           seqs.size(), recentRun + 1, oldKept, seqs.empty() ? 0 : seqs.front(), freeNow);
    CHECK(inorder && seqs.back() == 4000, "thinned buffer: still in order, the newest reading is there");
    CHECK(recentRun + 1 >= 300, "the newest readings are all kept (no gaps)");
    CHECK(oldKept >= 15 && oldKept <= 60 && seqs.front() <= 40, "the oldest hours are thinned to about one reading per 15 minutes, not deleted");
    CHECK(hasEvent, "an event in the thinned part stays");
    CHECK(freeNow > 100000, "the flash is not full");

    // much longer: thinning is not enough, the oldest are deleted, the newest stay
    outbox::clear();
    outbox::setLowMem(true);
    for (int i = 1; i <= 30000; i++) {         // 10 days
      outbox::push(outbox::TEL, i, itemTs(i, T0 + i * 30));
      outbox::maintain();
    }
    outbox::setLowMem(false);
    seqs.clear();
    drain(seqs);
    inorder = true;
    for (size_t i = 1; i < seqs.size(); i++) inorder &= seqs[i] > seqs[i - 1];
    recentRun = 0;
    for (size_t i = seqs.size(); i-- > 1 && seqs[i] == seqs[i - 1] + 1;) recentRun++;
    printf("      %zu readings left of 30000, newest run %zu, first kept seq %u\n", seqs.size(), recentRun + 1, seqs.empty() ? 0 : seqs.front());
    CHECK(inorder && !seqs.empty() && seqs.back() == 30000 && recentRun + 1 >= 300, "10 days: the newest data is complete, in order");
    CHECK(seqs.front() > 10000 && seqs.size() < 3000, "10 days: the very oldest is gone, the rest still fits the flash");
    g_fsTotal = (size_t)1 << 30;
    outbox::clear();

    // a thinning that was cut short leaves .tmp files: the next start removes them
    LittleFS.begin();
    { File t = LittleFS.open("/ob/t0.tmp", "w"); t.print("junk"); t.close(); }
    CHECK(outbox::begin() && !LittleFS.exists("/ob/t0.tmp"), "after a restart a leftover .tmp file of a cut-short thinning is removed");
  }
  printf(fails ? "OUTBOX TEST FAILED\n" : "OUTBOX TEST PASSED\n");
  return fails ? 1 : 0;
}
