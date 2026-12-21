// AXP2101 glue: XPowersLib drives the PMIC through these two I2C callbacks.
// The panel has no reset GPIO; its supply (ALDO3) is power-cycled instead.

#include "pmic.h"

#include <string.h>

#include "esp_check.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"
#include "XPowersLib.h"

static const char *TAG = "pmic";

#define PMIC_ADDR      0x34
#define I2C_TIMEOUT_MS 100
#define I2C_TRIES      3

static XPowersPMU s_pmu;
static i2c_master_dev_handle_t s_dev;
// Some XPowers getters mask a failed read into a voltage or "disabled", and
// some setters return void. Latch the first exhausted transfer during bring-up
// and block any subsequent write derived from that failed read.
static esp_err_t s_io_err;

static esp_err_t checked(bool ok)
{
    if (s_io_err != ESP_OK) return s_io_err;
    return ok ? ESP_OK : ESP_FAIL;
}

static int reg_read(uint8_t, uint8_t reg, uint8_t *data, uint8_t len)
{
    if (s_io_err != ESP_OK) return -1;
    for (int i = 0; i < I2C_TRIES; i++) {
        s_io_err = i2c_master_transmit_receive(s_dev, &reg, 1, data, len, I2C_TIMEOUT_MS);
        if (s_io_err == ESP_OK) return 0;
        if (i + 1 < I2C_TRIES) vTaskDelay(pdMS_TO_TICKS(20));
    }
    return -1;
}

static int reg_write(uint8_t, uint8_t reg, uint8_t *data, uint8_t len)
{
    uint8_t buf[16];
    if (len >= sizeof(buf)) s_io_err = ESP_FAIL;
    if (s_io_err != ESP_OK) return -1;
    buf[0] = reg;
    memcpy(buf + 1, data, len);
    for (int i = 0; i < I2C_TRIES; i++) {
        s_io_err = i2c_master_transmit(s_dev, buf, len + 1, I2C_TIMEOUT_MS);
        if (s_io_err == ESP_OK) return 0;
        if (i + 1 < I2C_TRIES) vTaskDelay(pdMS_TO_TICKS(20));
    }
    return -1;
}

extern "C" esp_err_t pmic_init(i2c_master_bus_handle_t bus)
{
    i2c_device_config_t dev = {};
    dev.dev_addr_length = I2C_ADDR_BIT_LEN_7;
    dev.device_address = PMIC_ADDR;
    dev.scl_speed_hz = 100000;
    ESP_RETURN_ON_ERROR(i2c_master_bus_add_device(bus, &dev, &s_dev), TAG, "add device");

    s_io_err = ESP_OK;
    ESP_RETURN_ON_ERROR(checked(s_pmu.begin(PMIC_ADDR, reg_read, reg_write)), TAG, "AXP2101 init");
    ESP_RETURN_ON_ERROR(checked(s_pmu.setVbusCurrentLimit(XPOWERS_AXP2101_VBUS_CUR_LIM_2000MA)),
                        TAG, "VBUS current");

    // The MCU, panel and peripherals all run at 3.3 V. Factory OTP normally
    // sets this already; only correct a rail that came up elsewhere.
    XPowersLibInterface &pmu = s_pmu;
    const uint8_t rails[] = {XPOWERS_DCDC1, XPOWERS_ALDO1, XPOWERS_ALDO2, XPOWERS_ALDO3, XPOWERS_ALDO4};
    for (uint8_t rail : rails) {
        uint16_t mv = pmu.getPowerChannelVoltage(rail);
        ESP_RETURN_ON_ERROR(s_io_err, TAG, "read rail %u", rail);
        if (mv == 3300) continue;
        ESP_RETURN_ON_ERROR(checked(pmu.setPowerChannelVoltage(rail, 3300)), TAG, "set rail %u", rail);
        ESP_RETURN_ON_ERROR(checked(pmu.getPowerChannelVoltage(rail) == 3300), TAG, "verify rail %u", rail);
    }

    // Only matters if a LiPo is fitted to the battery connector.
    s_pmu.setPrechargeCurr(XPOWERS_AXP2101_PRECHARGE_50MA);
    ESP_RETURN_ON_ERROR(s_io_err, TAG, "precharge current");
    ESP_RETURN_ON_ERROR(checked(s_pmu.setChargerConstantCurr(XPOWERS_AXP2101_CHG_CUR_500MA)),
                        TAG, "charge current");
    s_pmu.setChargerTerminationCurr(XPOWERS_AXP2101_CHG_ITERM_50MA);
    ESP_RETURN_ON_ERROR(s_io_err, TAG, "termination current");
    ESP_LOGI(TAG, "AXP2101 up");
    return ESP_OK;
}

extern "C" esp_err_t pmic_lcd_power_cycle(void)
{
    s_io_err = ESP_OK;
    ESP_RETURN_ON_ERROR(checked(s_pmu.disableALDO3()), TAG, "disable ALDO3");
    vTaskDelay(pdMS_TO_TICKS(100));
    ESP_RETURN_ON_ERROR(checked(!s_pmu.isEnableALDO3()), TAG, "verify ALDO3 off");
    ESP_RETURN_ON_ERROR(checked(s_pmu.enableALDO3()), TAG, "enable ALDO3");
    vTaskDelay(pdMS_TO_TICKS(120));      // panel needs ~100 ms after power-up
    return checked(s_pmu.isEnableALDO3());
}
