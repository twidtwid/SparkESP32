// Board bring-up: panel power enable -> reset -> QSPI AMOLED panel (CO5300).

#include "board.h"
#include "board_lcd.h"

#include "driver/gpio.h"
#include "driver/spi_master.h"
#include "esp_check.h"
#include "esp_lcd_co5300.h"
#include "esp_lcd_panel_io.h"
#include "esp_lcd_panel_ops.h"
#include "esp_log.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

static const char *TAG = "board";

// Pin map: LilyGo's pin_config.h for the H0175Y003AM panel, and the same pins read
// from the factory firmware's GPIO registers while it ran (see the board's README).
#define PIN_LCD_EN    16      // the panel's power enable: high = on
#define PIN_LCD_RST   17
#define PIN_LCD_CS    10
#define PIN_LCD_SCLK  12
#define PIN_LCD_D0    11
#define PIN_LCD_D1    13
#define PIN_LCD_D2    14
#define PIN_LCD_D3    15

#define LCD_HOST      SPI2_HOST
#define LCD_PCLK_HZ   (40 * 1000 * 1000)
#define LCD_MAX_XFER  (BOARD_LCD_W * 50 * 2)   // >= one LVGL strip (40 lines) + slack
#define LCD_X_GAP     6       // the glass starts at the controller's column 6

static esp_lcd_panel_io_handle_t s_io;
static esp_lcd_panel_handle_t    s_panel;

static esp_err_t lcd_power_on(void)
{
    gpio_config_t en = {
        .pin_bit_mask = 1ULL << PIN_LCD_EN,
        .mode = GPIO_MODE_OUTPUT,
    };
    ESP_RETURN_ON_ERROR(gpio_config(&en), TAG, "enable pin");
    ESP_RETURN_ON_ERROR(gpio_set_level(PIN_LCD_EN, 1), TAG, "enable");
    vTaskDelay(pdMS_TO_TICKS(20));       // let the panel's rails come up before the reset
    return ESP_OK;
}

static esp_err_t lcd_init(void)
{
    spi_bus_config_t bus = {
        .sclk_io_num = PIN_LCD_SCLK,
        .data0_io_num = PIN_LCD_D0,
        .data1_io_num = PIN_LCD_D1,
        .data2_io_num = PIN_LCD_D2,
        .data3_io_num = PIN_LCD_D3,
        .max_transfer_sz = LCD_MAX_XFER,
    };
    ESP_RETURN_ON_ERROR(spi_bus_initialize(LCD_HOST, &bus, SPI_DMA_CH_AUTO), TAG, "spi bus");

    esp_lcd_panel_io_spi_config_t io = {
        .cs_gpio_num = PIN_LCD_CS,
        .dc_gpio_num = -1,
        .spi_mode = 0,
        .pclk_hz = LCD_PCLK_HZ,
        .trans_queue_depth = 1,
        .lcd_cmd_bits = 32,
        .lcd_param_bits = 8,
        .flags.quad_mode = true,
    };
    ESP_RETURN_ON_ERROR(esp_lcd_new_panel_io_spi((esp_lcd_spi_bus_handle_t)LCD_HOST, &io, &s_io),
                        TAG, "panel io");

    // The driver's own init sequence is this panel's: QSPI mode, RGB565, full
    // brightness, sleep out, display on.
    co5300_vendor_config_t vendor = {
        .flags.use_qspi_interface = 1,
    };
    esp_lcd_panel_dev_config_t dev = {
        .reset_gpio_num = PIN_LCD_RST,
        .rgb_ele_order = LCD_RGB_ELEMENT_ORDER_RGB,
        .bits_per_pixel = 16,
        .vendor_config = &vendor,
    };
    ESP_RETURN_ON_ERROR(esp_lcd_new_panel_co5300(s_io, &dev, &s_panel), TAG, "panel");
    ESP_RETURN_ON_ERROR(esp_lcd_panel_reset(s_panel), TAG, "reset");
    ESP_RETURN_ON_ERROR(esp_lcd_panel_init(s_panel), TAG, "init");
    ESP_RETURN_ON_ERROR(esp_lcd_panel_set_gap(s_panel, LCD_X_GAP, 0), TAG, "gap");
    return esp_lcd_panel_disp_on_off(s_panel, true);
}

esp_err_t board_init(void)
{
    ESP_RETURN_ON_ERROR(lcd_power_on(), TAG, "lcd power");
    ESP_RETURN_ON_ERROR(lcd_init(), TAG, "lcd");
    ESP_LOGI(TAG, "board up: %dx%d round AMOLED", BOARD_LCD_W, BOARD_LCD_H);
    return ESP_OK;
}

esp_lcd_panel_handle_t board_lcd_panel(void) { return s_panel; }
esp_lcd_panel_io_handle_t board_lcd_io(void) { return s_io; }
