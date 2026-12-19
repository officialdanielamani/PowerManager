// Shared device state of the multi-channel meter, protected by one recursive mutex (use StateLock).
#pragma once
#include <Arduino.h>
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "../config.h"
#include "hwmap.h"

enum KwhAction : uint8_t { KWH_END = 0, KWH_HOLD = 1, KWH_WARN = 2 };
enum SessMode : uint8_t { SESS_NONE = 0, SESS_DURATION = 1, SESS_DAILY = 2, SESS_WEEKLY = 3 };
// ENDED = ended early (protection, End command, mode change, disabled): relay off until renewed.
enum SessStatus : uint8_t { SESS_ACTIVE = 0, SESS_QUOTA = 1, SESS_EXPIRED = 2, SESS_ENDED = 3 };
// Voltage / tamper / sensor protection: run as usual, relay off while the problem lasts, or end the session.
enum ProtectAction : uint8_t { ACT_RUN = 0, ACT_HOLD = 1, ACT_END = 2 };
enum StopReason : uint8_t {
  STOP_NONE = 0, STOP_VOLTAGE = 1, STOP_TAMPER = 2, STOP_DISABLED = 3, STOP_SENSOR = 4,
  STOP_MANUAL = 5,  // End / End all
  STOP_MODE = 6,    // the configuration mode changed (Shared <-> Independent)
  STOP_TEMP = 7,    // over-temperature protection
  STOP_HW = 8,      // restart for a new hardware profile (hwprofile.h)
  STOP_OTA = 9,     // firmware update over the air (ota.h)
  STOP_CHDIS = 10   // the channel was disabled in the configuration
};
// Sensor problem: no reply on I2C, or a reply that is not valid (module error / no valid result).
enum SensorErr : uint8_t { SENS_OK = 0, SENS_NO_REPLY = 1, SENS_BAD = 2 };
enum MeterMode : uint8_t { MODE_SHARED = 0, MODE_INDEPENDENT = 1 };
enum NetStatus : uint8_t {
  NET_SETUP_AP = 0,      // no Wi-Fi configured
  NET_WIFI_CONNECTING,   // Wi-Fi configured, not connected
  NET_NOT_PAIRED,        // Wi-Fi OK, no server credentials (or rejected)
  NET_CONNECTING,        // connecting to server
  NET_ONLINE             // WebSocket up and hello done
};

struct SessConfig {
  SessMode mode = SESS_NONE;
  uint16_t daily_utc_min = 0;
  uint8_t nwk = 0;         // weekly: reset times as UTC minutes of the week (Monday 00:00 UTC = 0), see weekly.h
  uint16_t wk[7] = {0};
  uint32_t dur_min = 1440;
  bool auto_renew = false;
  bool keep = false;       // a firmware update restart does not end the running session (it continues with its kWh and time)
};

// Schedule Next Session (docs/protocol.md §3 `next`): new limits and session details that replace the current ones at `at` (epoch).
// The meter carries it out on its own clock, also while it is offline; at == 0: none.
struct NextCfg {
  uint32_t at = 0;       // epoch it happens at; with onEnd: only an id (the time it was set), compared with the one already carried out
  bool onEnd = false;    // "when the previous session ended" instead of a time
  float amp_max = 0;
  float kwh_max = 0;
  uint8_t kwh_action = KWH_HOLD;
  SessConfig sess;
};

struct ChConfig {
  char name[21] = "";
  float amp_max = 0;      // 0 = disabled (always per channel)
  float kwh_max = 0;      // independent mode; 0 = unlimited
  uint8_t kwh_action = KWH_HOLD;
  SessConfig sess;        // independent mode
  float zeroA = 0, zeroW = 0;  // sensor offset with no load, subtracted after every read (docs/protocol.md §13.4)
  float tareA = 0, tareW = 0;  // a connected load that counts as 0: tared values for the limits (§13.5)
  NextCfg next;                // Schedule Next Session (independent mode)
  bool disabled = false;       // channel disabled by an admin / manager (docs/protocol.md §15): no session, relay off
};

struct MeterConfig {
  uint32_t ver = 0;
  uint16_t report_s = 60;  // send to the server every ... s
  uint16_t read_s = 60;    // record a reading every ... s (<= report_s)
  uint32_t read_ms = 60000; // the same in ms: 1000+ without DRDY, down to 200 with DRDY
  bool drdy = false;        // read the module on every DRDY pulse (100 ms windows)
  uint16_t offline_off_min = 0;  // 0 = disabled
  uint8_t mode = MODE_SHARED;
  SessConfig sess;         // shared mode
  float kwh_max = 0;       // shared mode: total of all channels; 0 = unlimited
  uint8_t kwh_action = KWH_HOLD;
  float volt_min = 0;      // operating voltage range; 0 = no limit on that side
  float volt_max = 0;
  uint8_t volt_action = ACT_HOLD;
  bool tamper_protect = false;
  uint8_t tamper_action = ACT_HOLD;
  uint16_t sensor_to_s = 10;  // no valid reading for this long = sensor error; 0 = off
  uint8_t sensor_action = ACT_HOLD;
  bool summary = false;       // "Core data only": no interval readings, only the session summary
  float temp_max = 0;         // over-temperature: any sensor above this (degC); 0 = off
  uint8_t temp_action = ACT_HOLD;
  bool tare_limits = true;    // the limits (max current, kWh) use the tared values
  NextCfg next;               // Schedule Next Session (shared mode: kwh_max, kwh_action, sess)
  ChConfig ch[MC_MAX_CH];
};

struct Reading {  // one channel
  float a = 0, w = 0, pf = 0;
};

struct SessionState {  // one session slot: [0] in shared mode, [ch] in independent mode
  uint32_t sid = 0;       // 0 = no session in this slot yet
  uint32_t start = 0;     // epoch; 0 = started while time was unknown
  uint32_t startMs = 0;   // millis() at start (used while start == 0)
  double e0 = 0;          // energy counter(s) at session start
  SessStatus status = SESS_ACTIVE;
  bool over = false;      // kWh limit passed with KWH_WARN (warned once, power stays on)
  bool ended = false;     // session_end already sent
  uint8_t stopReason = STOP_NONE;  // why status is SESS_ENDED
  double tareKwh = 0;     // energy of the channels' tares counted in this session (tared kWh = kWh - tareKwh)
};

struct ChState {
  Reading r;
  double e = 0;                // this channel's kWh counter (kept by the meter, saved in NVS)
  bool wantOn = true;          // user's wanted relay state
  const char *wantSrc = nullptr; // who changed the wish since the relay last switched (relay log); null = nobody
  bool relayOn = false;        // actual output
  bool tripped = false;        // over-current latch
  const char *block = nullptr; // why the relay is off
  uint8_t overReads = 0;
  float tripA = 0;             // the current that tripped the over-current latch (relay log)
};

struct AppState {
  MeterConfig cfg;
  // sensor (filled by control from the rbAmp module)
  uint8_t nch = 0;             // channels of the module (0 until it is found)
  bool hasVoltage = true;      // UI* variants; I* variants have no voltage input
  char variant[6] = "?";
  float v = 0;                 // voltage (shared by all channels)
  uint8_t hz = 0;
  float vb[8] = {0};           // voltage and frequency each rbAmp board measured (a channel shows its own board's values)
  uint8_t hzb[8] = {0};
  bool readOk = false;         // the latest read was valid
  uint32_t readAtMs = 0;
  ChState ch[MC_MAX_CH];
  SessionState sess[MC_MAX_CH];
  uint32_t sidCounter = 0;     // session numbers, unique across channels
  bool disabled = false;       // disabled by the server: relays off, no session (persisted)
  bool tamper = false;
  bool ups = false;            // UPS input: running on the UPS (UPS_ENABLE)
  bool ac = true;
  bool sensorEverOk = false;
  bool voltOut = false;        // voltage outside the operating range (debounced)
  uint8_t boardLost = 0;       // bit i = board i+1 sees no voltage / a different voltage than the others (wire loose or cut), debounced
  bool tempHigh = false;       // a temperature sensor is above cfg.temp_max (until TEMP_HYST below)
  uint8_t sensorErr = SENS_OK; // set after cfg.sensor_to_s without a valid reading
  uint8_t lastReadErr = SENS_OK;
  NetStatus net = NET_SETUP_AP;
  bool paired = false;
  bool unauthorized = false;   // server rejected our credentials
  uint32_t offlineSinceMs = 0; // 0 = online (or never paired)
  uint32_t lastAckMs = 0;
  uint32_t lastSyncEpoch = 0;
  bool apActive = false;
  bool factoryResetPending = false;
};

extern AppState g;
extern SemaphoreHandle_t gLock;

void state_init();

struct StateLock {
  StateLock() { xSemaphoreTakeRecursive(gLock, portMAX_DELAY); }
  ~StateLock() { xSemaphoreGiveRecursive(gLock); }
};

const char *sessStatusName(SessStatus s);

// Config values are 32-bit floats: 0.05 would be sent as 0.050000001. Round to 4 decimals for JSON.
inline double num4(float f) { return round((double)f * 10000.0) / 10000.0; }


// Session slots in use: 1 in shared mode, one per channel in independent mode.
inline uint8_t sessSlots() { return g.cfg.mode == MODE_INDEPENDENT ? (g.nch ? g.nch : 1) : 1; }
// The session slot that governs channel `ch`.
inline uint8_t slotOf(uint8_t ch) { return g.cfg.mode == MODE_INDEPENDENT ? ch : 0; }
inline const SessConfig &slotSessCfg(uint8_t s) { return g.cfg.mode == MODE_INDEPENDENT ? g.cfg.ch[s].sess : g.cfg.sess; }
inline float slotKwhMax(uint8_t s) { return g.cfg.mode == MODE_INDEPENDENT ? g.cfg.ch[s].kwh_max : g.cfg.kwh_max; }
inline uint8_t slotKwhAction(uint8_t s) { return g.cfg.mode == MODE_INDEPENDENT ? g.cfg.ch[s].kwh_action : g.cfg.kwh_action; }
