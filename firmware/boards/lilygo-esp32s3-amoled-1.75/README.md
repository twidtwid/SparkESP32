# LilyGo T-Display-S3-AMOLED-1.75 (convex lens)

[LilyGo's repository](https://github.com/Xinyuan-LilyGO/T-Display-S3-AMOLED-1.43-1.75).
A round AMOLED in a ball-shaped housing with a convex lens over the glass. The lens
magnifies the middle of the screen and you can only read it head-on. Not a practical
status display, but a fun one. The C6 AMOLED stays the recommended board.

![lilygo-esp32s3-amoled-1.75 demo screen](../../../assets/boards/lilygo-esp32s3-amoled-1.75.png)

The demo screen (`tools/devctl.py demoshot`, load 70): the square render. The glass
shows the circle inside it.

| | |
|---|---|
| Chip | ESP32-S3 (R8): 16 MB flash, 8 MB PSRAM (left off: not needed) |
| Display | 1.75" round 466×466 color AMOLED (H0175Y003AM), CO5300 controller on QSPI (40 MHz) |
| USB | native USB-Serial/JTAG (303a:1001): the console and the agent's USB feed |
| Unused | CST9217 touch, SY6970 charger and battery, PCF8563 clock, microSD |

LilyGo sells a 1.43" board under the same repository, with another panel and
controller (SH8601). This port is for the 1.75" only.

## Pins

| Signal | GPIO |
|---|---|
| LCD power enable | 16 (high = on) |
| LCD reset | 17 |
| LCD CS / SCLK | 10 / 12 |
| LCD D0–D3 | 11, 13, 14, 15 |
| I2C SDA / SCL, touch interrupt (unused) | 7 / 6, 9 |
| microSD CS / MOSI / MISO / SCLK (unused) | 38 / 39 / 40 / 41 |

## How the display works here

- `board.c` switches the panel's power on, pulses its reset, and uses Espressif's
  `esp_lcd_co5300` driver with the driver's own init sequence. The glass starts at
  the controller's column 6 (`esp_lcd_panel_set_gap`).
- The pins and the column offset are LilyGo's (`pin_config.h` and the factory
  example for the H0175Y003AM panel, MIT). The pins were also read from the factory
  firmware's GPIO registers while it ran, and they match. The code is our own.
- `display.c` is the C6 AMOLED's: LVGL through `esp_lvgl_adapter` in 40-row strips,
  each strip rotated in software (the driver can't swap rows and columns), and
  window starts on even, ends on odd coordinates.
- The layout (`firmware/main/ui.c`, 466×466) is made for the lens. Head-on, about
  180 px around the center is readable, and the rim is lost. The CPU cores are a ring
  of segments at that edge, clockwise from 12 o'clock. Everything else sits on the
  center line inside the ring: the name and state, the three gauges, then temperature
  and power.
- All three rotations work. `rot cw` (the default) is upright with the USB-C port at
  the top.

## How this board was identified

The factory app is byte-identical to LilyGo's published `gfx_christmas_tree_image`
image for the T-Display-S3-AMOLED-1.75 V1.0.

## Verified

On the real board, 2026-12-18 (ESP-IDF 5.5.6), driven from a Mac:

- flashes over USB, boots, answers the handshake (`board=lilygo-esp32s3-amoled-1.75`)
- demo screenshots at loads 0, 70 and 100: every element inside the readable circle,
  nothing overlapping or cut off
- `rot none`, `rot ccw` and `rot cw` each answer `OK`, and a screenshot after each
  passes its CRC
- the physical screen, looked at by a person through the lens: lit, upright, not
  mirrored, the colors right, and the ring layout readable. A first, wider layout had
  its sides cut off by the lens, which is why this one keeps to a smaller circle

Not yet: `rot none` and `rot ccw` on the glass, Wi-Fi, the installer on a Spark, cold
plug-ins, and settings surviving a reflash.
