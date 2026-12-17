#pragma once
#include <stddef.h>
#include "esp_partition.h"
typedef struct {
  size_t used_entries, free_entries, available_entries, total_entries, namespace_count;
} nvs_stats_t;
inline esp_err_t nvs_get_stats(const char *, nvs_stats_t *) { return ESP_OK; }
