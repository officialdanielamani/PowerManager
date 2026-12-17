#pragma once
#include "esp_partition.h"
inline int g_running = 0;                 // index of the slot the "firmware" runs from
inline const esp_partition_t *g_boot = nullptr;   // what esp_ota_set_boot_partition chose last
inline const esp_partition_t *esp_ota_get_next_update_partition(const esp_partition_t *) { return &g_parts[1 - g_running]; }
inline const esp_partition_t *esp_ota_get_running_partition() { return &g_parts[g_running]; }
inline int esp_ota_set_boot_partition(const esp_partition_t *p) { g_boot = p; return 0; }
