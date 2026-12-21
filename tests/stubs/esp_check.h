#pragma once
#include "esp_err.h"
#define ESP_RETURN_ON_ERROR(expr, ...) do { esp_err_t e = (expr); if (e != ESP_OK) return e; } while (0)
