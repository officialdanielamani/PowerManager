// Local rules: readings, over-current trip, kWh quota, session expiry, offline relay-off.
// Runs in its own task and never waits on the network (docs/firmware.md §6).
#pragma once
#include <Arduino.h>
#include <ArduinoJson.h>
#include "app_state.h"
#include "sensor_pzem.h"

namespace control {

void begin(Sensor *sensor);
void task(void *);

// Called from the net / web tasks. Return false + error code when refused.
bool setRelay(bool on, const char *src, const char *&err);
void renew(const char *reason, bool autoRenew);  // reason: "manual" / "expired"
bool resetTrip(const char *src, const char *by);
void applyConfig(const MeterConfig &c);
void endSession();               // End session (server): relay off until Renew
void setDisabled(bool disabled);  // server "disable" / "enable"
bool startSensorCheck(uint8_t ch, uint8_t readings, const char *&err);  // Zero & Tare wizard (err: bad_channel / no_sensor / busy)
void reportNow();           // record a reading now and send everything now ("Get Data Now")
bool takeSendRequest();     // net: true once when it is time to send the buffered items

// Event into the outbox. `fill` adds extra fields.
void emitEvent(const char *e, void (*fill)(JsonObject, void *) = nullptr, void *ctx = nullptr);
// Relay log: one short event per real change of a relay output (relaylog.h). relay = number across all relay boards (1-based),
// 0 = every relay is off because the meter restarted. why = the word of the cause (relaylog::code).
void relayLog(uint8_t relay, bool on, const char *why, const char *detail = nullptr);   // detail: a short text (<= 27 chars) of the numbers behind the reason

uint32_t nextReset();      // epoch of the next session reset, 0 = none / unknown
double sessionKwh();       // raw (as measured)
double sessionKwhTared();  // minus own consumption (= sessionKwh when no tare)
double sessionKwhLimit();  // the value the kWh limit uses (tared if "tare_limits")
void stateJson(JsonObject o);   // protocol "state" body
uint32_t stateVersion();        // changes whenever the state changes
uint32_t relaySwitches();       // relay output changes since boot (diagnostics)
void bumpState();
void scheduleReboot(uint16_t delayS);   // restart after a countdown (command "reboot")
bool cancelReboot();
bool rebootPending();
void prepareRestart(bool ota = true);  // planned restart (firmware update): the session ends, relays off
void relayTest(bool on);    // serial "relay test": the rules stop writing the relays while it runs               // the state changed (also used by auxrelay)

}  // namespace control
