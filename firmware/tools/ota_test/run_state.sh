#!/bin/bash
# ota.cpp (trial boot, confirm, rollback) on the PC.   firmware/tools/ota_test/run_state.sh <path to ArduinoJson/src>
set -e
cd "$(dirname "$0")/../../.."
W=$(mktemp -d); trap 'rm -rf "$W"' EXIT
S=firmware/tools/syntax_check/stubs
mkdir -p "$W/stubs/freertos" "$W/src"
cp $S/*.h "$W/stubs/"; cp -r $S/freertos "$W/stubs/"; cp -r $S/mbedtls "$W/stubs/" 2>/dev/null || true
cp firmware/tools/ota_test/state_stubs/*.h "$W/stubs/"
# time and restarts under the test's control
sed -i 's|inline uint32_t millis() { return 0; }|extern uint32_t g_ms; inline uint32_t millis() { return g_ms; }|; s|void restart() {}|void restart() { extern int g_restarts; g_restarts++; }|' "$W/stubs/Arduino.h"
cp firmware/PowerMeterRBAmp/src/{ota.cpp,ota.h,otatag.h,certs.h,elapsed.h} "$W/src/"
printf '#pragma once\n#define FW_TYPE "rbamp-mc"\n#define FW_VERSION "1.2.9"\n#define HW_NAME "test"\n' > "$W/config.h"
g++ -std=gnu++17 -Wall -Wno-unused-function -DOTA_CONFIRM_MS=600000UL -I "$W" -I "$W/stubs" -I "$W/src" -I "${1:?path to ArduinoJson/src}" firmware/tools/ota_test/test_state.cpp "$W/src/ota.cpp" -o "$W/t"
rc=0
for c in 1 2 3 4 5 6 7; do "$W/t" $c | grep -v '^\[ota\]' | grep -v "^PASSED" || true; "$W/t" $c >/dev/null || rc=1; done
[ $rc = 0 ] && echo "OTA STATE TEST PASSED" || { echo "OTA STATE TEST FAILED"; exit 1; }
