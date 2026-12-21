#!/bin/bash
# Host test of the offline buffer (outbox.cpp) on a directory of the PC.
set -e
cd "$(dirname "$0")"
W=$(mktemp -d)
cp stubs/* "$W/" 2>/dev/null || true
cp -r stubs/freertos "$W/"
cp test_outbox.cpp ../../PowerMeterRBAmp/src/outbox.cpp ../../PowerMeterRBAmp/src/outbox.h ../../PowerMeterRBAmp/src/elapsed.h "$W/"
mkdir -p "$W/.." 
# outbox.cpp includes ../config.h: give it a minimal one one level up
mkdir -p "$W/src" && cp "$W/outbox.cpp" "$W/outbox.h" "$W/elapsed.h" "$W/src/" && printf '#pragma once\n#define OUTBOX_RAM_ITEMS 100\n#define OUTBOX_RAM_BYTES 32000\n#define OUTBOX_RAM_MAX_AGE_MS 120000\n#define OUTBOX_SEGMENT_ITEMS 50\n#define OUTBOX_SEGMENTS 100\n' > "$W/config.h"
g++ -std=gnu++17 -Wall -I "$W" -I "$W/src" "$W/test_outbox.cpp" "$W/src/outbox.cpp" -o "$W/t"
"$W/t"
rm -rf "$W" /tmp/outbox_test_fs
