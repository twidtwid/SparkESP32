idf_component_register(
    SRCS "board.c" "display.c"
    INCLUDE_DIRS "include"
    REQUIRES board_api
    PRIV_REQUIRES
        esp_lcd
        esp_driver_gpio
        esp_driver_spi
        espressif__esp_lcd_co5300
        espressif__esp_lvgl_adapter
        lvgl__lvgl)
