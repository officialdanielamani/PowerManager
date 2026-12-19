// Relay log: every real change of a relay output is sent as one short event {"e":"rl","r":<relay number>,"s":0|1,"w":<reason>}
// (docs/protocol.md, relay log). The relay number is the one across all relay boards (1-based; the server turns it into
// "Board A relay 2" from the hardware profile), r = 0 means "all relays are off because the meter restarted". The reason is a
// number so the event stays about 70 bytes with the timestamp; the server has the texts.
#pragma once
#include <stdint.h>
#include <string.h>

namespace relaylog {

enum Why : uint8_t {
  W_UNKNOWN = 0,
  W_SERVER = 1,     // a user on the server / app
  W_LOCAL = 2,      // the meter's own web page
  W_SCHEDULE = 3,   // channel or AUX schedule
  W_RESTART = 4,    // state after the meter (re)started
  W_RELEASED = 5,   // a block ended (new session, trip reset, limit raised ...)
  W_AUX_RULE = 6,   // AUX relay event rule
  W_MANUAL = 7,     // AUX relay manual / saved state
  W_DISABLED = 10,  // meter disabled by the server
  W_TAMPER = 11,
  W_VOLTAGE = 12,
  W_SENSOR = 13,
  W_TEMP = 14,
  W_OFFLINE = 15,   // server unreachable longer than the limit
  W_CH_DISABLED = 16,
  W_TRIP = 17,      // over-current
  W_NO_SESSION = 18,
  W_KWH_LIMIT = 19,
  W_EXPIRED = 20,   // session time ran out
  W_ENDED = 21      // session ended
};

// The words the control code uses (block names, command sources, AUX modes) -> the number.
inline uint8_t code(const char *s) {
  if (!s) return W_UNKNOWN;
  struct M {
    const char *name;
    uint8_t w;
  };
  static const M TAB[] = {{"server", W_SERVER},       {"local", W_LOCAL},       {"user", W_SERVER},          {"schedule", W_SCHEDULE},
                          {"rule", W_SCHEDULE},       {"restart", W_RESTART},   {"released", W_RELEASED},    {"event", W_AUX_RULE},
                          {"manual", W_MANUAL},       {"disabled", W_DISABLED}, {"tamper", W_TAMPER},        {"voltage", W_VOLTAGE},
                          {"sensor", W_SENSOR},       {"temp", W_TEMP},         {"offline", W_OFFLINE},      {"ch_disabled", W_CH_DISABLED},
                          {"tripped", W_TRIP},        {"no_session", W_NO_SESSION}, {"quota", W_KWH_LIMIT},  {"expired", W_EXPIRED},
                          {"ended", W_ENDED}};
  for (const M &m : TAB)
    if (!strcmp(s, m.name)) return m.w;
  return W_UNKNOWN;
}

}  // namespace relaylog
