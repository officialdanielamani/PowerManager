#pragma once
#include "WiFiClient.h"
enum wl_status_t { WL_IDLE_STATUS = 0, WL_CONNECTED = 3, WL_DISCONNECTED = 6 };
struct WiFiStub {
  wl_status_t status() { return WL_CONNECTED; }
};
static WiFiStub WiFi;
