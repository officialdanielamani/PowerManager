#pragma once
#include <Arduino.h>

namespace sys {
void factoryReset(const char *why);  // wipe settings + buffer, reboot into first-boot AP mode
void reboot(uint32_t delayMs = 500);
void heartbeat(uint8_t task);        // soft watchdog for tasks that may block on the network
void checkHeartbeats();              // called from loop()
extern TaskHandle_t taskHandles[4];  // control, led, net, web
String stackReport();                // "Stack free: control 1234 B, ..."
void checkStacks();                  // warns on serial when a task gets close to its stack limit
enum { HB_NET = 0, HB_WEB = 1, HB_COUNT = 2 };

// Crash breadcrumbs: each task notes what it is doing. They live in RTC memory, which survives a
// crash reboot, so the next boot can print where every task was when the meter crashed.
enum { CR_BOOT = 0, CR_MAIN, CR_NET, CR_WEB, CR_CONTROL, CR_LED, CR_COUNT };
void crumb(uint8_t slot, const char *where);
void bootCheck();          // first thing in setup(): reset reason + report of the previous crash
void bootDone();           // end of setup()
uint32_t uptimeS();        // seconds since boot (does not start again at 0 after 49.7 days like millis() / 1000)
bool prevUp(uint32_t &s);  // how long the run before this boot lasted (false = unknown, e.g. after a power-on)
void tick();               // from loop(): uptime / heap for the crash report, clears the crash streak
const char *resetReason(); // of this boot ("restart", "Firmware update (user time)", "Get reboot server (user time)", "CRASH ...")
// "Last reset" of Get Meter Info: an error (crash, watchdog, brownout) stays there across normal restarts until a new error
// replaces it or the server clears it (clear_reset); otherwise it is the reason of this boot.
String lastReset();
bool errorKept();          // lastReset() is an error of an earlier boot
void setPending(uint8_t kind, const char *note);  // a restart the server asked for: 1 = firmware update, 2 = reboot command, 0 = cancelled; note = "user date time"
void clearLastReset(const char *note);            // command clear_reset
const char *crashText();   // where each task was when the previous run crashed ("" = no crash)
// Safe mode: after 3 crashes in a row within 2 min of boot, the next boot skips the mesh and the
// DS3231 so the meter keeps working (and reporting) while the cause is found.
extern bool safeMode;
}
