// Multi-channel control: sensor (rbAmp), per-channel relays and limits, shared / independent sessions.
// Runs in its own task on core 1 and never waits on the network.
#pragma once
#include <Arduino.h>
#include <ArduinoJson.h>
#include "app_state.h"

namespace control {

void begin();
void task(void *);

// Commands (local page or server). ch: 0..channels-1; -1 = all channels / the shared session.
bool setRelay(uint8_t ch, bool on, const char *src, const char *&err);
void renew(int8_t ch, const char *reason);  // shared: the session; independent: that channel / all
void endSessions(int8_t ch);                // End / End all (relay off until renewed)
bool resetTrip(int8_t ch, const char *src, const char *by);
bool addEnergy(uint8_t ch, double addE, double usedKwh, uint32_t rid, const char *&err);  // server restores a lost kWh counter / session usage
void bumpState();
void relayTest(bool on);    // serial "relay test": the rules stop writing the relays while it runs           // the state changed (also used by auxrelay)
void applyConfig(const MeterConfig &c);
void setDisabled(bool disabled);  // server "disable" / "enable"
bool startSensorCheck(uint8_t ch, uint8_t readings, const char *&err);  // Zero & Tare wizard (err: bad_channel / no_sensor / busy)
bool anySessionRunning();         // a session is running (rbAmp address change is refused meanwhile)
void scheduleReboot(uint16_t delayS);   // restart after a countdown (command "reboot")
bool cancelReboot();
bool rebootPending();
void prepareRestart(bool ota = false);  // planned restart (hardware profile / OTA): sessions end, kWh + state saved, relays off
void reportNow();           // record a reading now and send everything now ("Get Data Now")
bool takeSendRequest();     // net: true once when it is time to send the buffered items

// Event into the outbox. `fill` adds extra fields.
void emitEvent(const char *e, void (*fill)(JsonObject, void *) = nullptr, void *ctx = nullptr);
// Relay log: one short event per real change of a relay output (relaylog.h). relay = number across all relay boards (1-based),
// 0 = every relay is off because the meter restarted. why = the word of the cause (relaylog::code).
void relayLog(uint8_t relay, bool on, const char *why, const char *detail = nullptr);   // detail: a short text (<= 27 chars) of the numbers behind the reason

uint32_t nextReset(uint8_t slot);  // epoch of the next session reset of a slot, 0 = none / unknown
double slotKwh(uint8_t slot);      // kWh used in the session of a slot
void stateJson(JsonObject o);      // protocol "state" body
uint32_t stateVersion();           // changes whenever the state changes
uint32_t relaySwitches();          // relay output changes since boot (diagnostics)

}  // namespace control
