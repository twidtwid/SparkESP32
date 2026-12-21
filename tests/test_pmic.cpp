// Exercise the C6 glue and the unmodified AXP2101 driver over a fake I2C bus.
#include "pmic.h"
#include "AXP2101Constants.h"

#include <cassert>
#include <cstdio>
#include <cstring>

static int failures, total;
#define CHECK(cond, ...) do { total++; if (!(cond)) { failures++; \
    printf("FAIL %s:%d: ", __FILE__, __LINE__); printf(__VA_ARGS__); printf("\n"); } } while (0)

static uint8_t regs[256];
static int transfers, fault_at, faults_left, writes, elapsed_ms, drop_write;

static void reset_bus(int fail_at = 0, int count = 3)
{
    memset(regs, 0, sizeof(regs));
    regs[XPOWERS_AXP2101_IC_TYPE] = XPOWERS_AXP2101_CHIP_ID;
    regs[XPOWERS_AXP2101_LDO_ONOFF_CTRL0] = 0x0f;
    transfers = writes = elapsed_ms = drop_write = 0;
    fault_at = fail_at;
    faults_left = count;
}

static bool fault()
{
    transfers++;
    assert(transfers < 100);  // bound even a persistent fault
    if (!fault_at || transfers < fault_at || !faults_left) return false;
    faults_left--;
    return true;
}

void vTaskDelay(unsigned ticks) { elapsed_ms += ticks; }

esp_err_t i2c_master_bus_add_device(i2c_master_bus_handle_t, const i2c_device_config_t *cfg,
                                    i2c_master_dev_handle_t *dev)
{
    assert(cfg->device_address == 0x34 && cfg->scl_speed_hz == 100000);
    *dev = regs;
    return ESP_OK;
}

esp_err_t i2c_master_transmit_receive(i2c_master_dev_handle_t, const uint8_t *reg, size_t n,
                                     uint8_t *data, size_t len, int timeout)
{
    assert(n == 1 && len == 1 && timeout == 100);
    if (fault()) return ESP_ERR_TIMEOUT;
    *data = regs[*reg];
    return ESP_OK;
}

esp_err_t i2c_master_transmit(i2c_master_dev_handle_t, const uint8_t *buf, size_t n, int timeout)
{
    assert(n == 2 && timeout == 100);
    if (fault()) return ESP_ERR_TIMEOUT;
    writes++;
    if (writes != drop_write) regs[buf[0]] = buf[1];
    return ESP_OK;
}

static void test_setup()
{
    reset_bus();
    CHECK(pmic_init(nullptr) == ESP_OK, "setup on a healthy bus");
    const int setup_ops = transfers;
    CHECK(regs[XPOWERS_AXP2101_DC_VOL0_CTRL] == 18 && regs[XPOWERS_AXP2101_LDO_VOL2_CTRL] == 28,
          "3.3 V supply settings");
    CHECK(regs[XPOWERS_AXP2101_INPUT_CUR_LIMIT_CTRL] == 5 && regs[XPOWERS_AXP2101_IPRECHG_SET] == 2 &&
          regs[XPOWERS_AXP2101_ICC_CHG_SET] == 11 && regs[XPOWERS_AXP2101_ITERM_CHG_SET_CTRL] == 2,
          "preserve VBUS, precharge, charge and termination currents");
    // Fail each transfer, including the reads inside library read-modify-writes
    // and the charger setters whose public API returns void.
    for (int i = 1; i <= setup_ops; ++i) {
        reset_bus(i);
        CHECK(pmic_init(nullptr) == ESP_ERR_TIMEOUT && transfers == i + 2,
              "setup must stop after three failed transfers at operation %d", i);
    }
    reset_bus(1, 100);
    CHECK(pmic_init(nullptr) != ESP_OK && transfers == 3 && writes == 0, "persistent bus failure");
    reset_bus(1, 2);
    CHECK(pmic_init(nullptr) == ESP_OK, "third attempt succeeds");
}

static void test_panel()
{
    reset_bus();
    CHECK(pmic_lcd_power_cycle() == ESP_OK, "healthy panel power-up");
    CHECK(regs[XPOWERS_AXP2101_LDO_ONOFF_CTRL0] == 0x0f && writes == 2 && elapsed_ms == 220,
          "cycle preserves the other rails and the 100/120 ms settling delays");
    CHECK(transfers >= 6, "both transitions need readback in addition to read-modify-write");
    const int cycle_ops = transfers;
    for (int i = 1; i <= cycle_ops; ++i) {
        reset_bus(i, 100);
        CHECK(pmic_lcd_power_cycle() == ESP_ERR_TIMEOUT && transfers == i + 2,
              "failed read or write at cycle operation %d must prevent panel startup", i);
        if (i == 1) CHECK(writes == 0, "failed read cannot be treated as a disabled rail");
    }
    for (int i = 1; i <= 2; ++i) {
        reset_bus();
        drop_write = i;
        CHECK(pmic_lcd_power_cycle() != ESP_OK && writes == i,
              "stop when transition %d was acknowledged but had no effect", i);
    }
}

int main()
{
    test_setup();
    test_panel();
    printf("%d/%d PMIC checks passed\n", total - failures, total);
    return failures != 0;
}
