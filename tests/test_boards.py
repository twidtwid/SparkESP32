#!/usr/bin/env python3
"""Host tests for multi-board support: tools/check_boards.py, tools/new_board.py,
and the installer's board detection (install.sh's own functions, run in bash
with a fake esptool). Stdlib only.

    python3 tests/test_boards.py
"""
import os
import math
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tools"))

import check_boards  # noqa: E402
import new_board  # noqa: E402

C6 = "waveshare-esp32c6-amoled-2.16"
TFT = "lcdwiki-esp32s3-tft-2.8"
RLCD = "waveshare-esp32s3-rlcd-4.2"
EPD = "elecrow-esp32s3-epaper-5.79"


def scratch_tree():
    """The parts of the repo the board tools read, copied into a temp dir."""
    tmp = pathlib.Path(tempfile.mkdtemp())
    shutil.copytree(ROOT / "firmware" / "boards", tmp / "firmware" / "boards")
    (tmp / "firmware" / "main").mkdir(parents=True)
    shutil.copy(ROOT / "firmware" / "main" / "ui.c", tmp / "firmware" / "main" / "ui.c")
    shutil.copytree(ROOT / "assets" / "boards", tmp / "assets" / "boards")
    return tmp


# LVGL v9.6 Montserrat ASCII glyph advance widths (0x20..0x7E, 1/16 px units), used
# to prove the dash strip's formatted text fits its reserved boxes without truncation.
_MONT_ADV = {
    12: (
        "52,51,75,135,119,162,132,40,65,65,77,112,44,74,44,68,128,71,110,110,128,110,118,115,"
        "124,118,44,44,112,112,112,110,199,141,145,139,159,129,122,148,156,60,98,138,114,183,"
        "156,161,139,161,140,119,113,152,137,216,129,124,126,64,68,64,112,96,115,115,131,110,"
        "131,118,68,132,131,54,55,118,54,203,131,122,131,131,79,96,79,130,107,173,106,107,100,"
        "67,57,67,112"
    ),
    14: (
        "60,60,88,157,139,189,154,47,75,76,90,130,51,86,51,79,149,83,129,128,150,129,138,134,"
        "144,138,51,51,130,130,130,128,232,164,170,162,185,150,142,173,182,69,115,161,133,214,"
        "182,188,162,188,163,139,131,177,159,252,151,145,147,75,79,75,131,112,134,134,153,128,"
        "153,137,79,155,153,62,64,138,62,237,153,142,153,153,92,112,93,152,125,201,124,125,117,"
        "79,67,79,130"
    ),
    16: (
        "69,69,100,180,159,216,176,54,86,87,102,149,58,98,58,90,171,95,147,146,171,147,158,153,"
        "165,158,58,58,149,149,149,147,265,187,194,185,211,172,163,198,208,79,131,184,152,244,"
        "208,215,185,215,186,159,150,202,182,288,172,166,168,85,90,85,149,128,154,153,175,146,"
        "175,157,90,177,174,71,73,158,71,271,174,163,175,175,105,128,106,173,143,230,141,143,"
        "133,90,77,90,149"
    ),
}
_MONT_ADV = {size: [int(x) for x in widths.split(",")] for size, widths in _MONT_ADV.items()}
FONT_LINE_H = {12: 15, 14: 16, 16: 18, 24: 27, 28: 30, 36: 40, 48: 56}


def _font_size(font):
    m = re.search(r"montserrat_(\d+)", font or "")
    return int(m.group(1)) if m else 14


def _text_px(font, text):
    adv = _MONT_ADV[_font_size(font)]
    return sum(adv[ord(c) - 32] for c in text) / 16.0


def _ui_layouts():
    """Parse every layout_t entry from firmware/main/ui.c, keyed by its #if WxH block."""
    src = (ROOT / "firmware" / "main" / "ui.c").read_text()
    blocks = re.findall(
        r"#(?:if|elif) BOARD_UI_W == (\d+) && BOARD_UI_H == (\d+).*?\n(.*?)(?=\n#(?:elif|else|endif))",
        src, re.S)
    out = {}
    for w, h, body in blocks:
        m = re.search(r"static const layout_t LAYOUTS\[\] = \{\{(.*?)\}\};", body, re.S)
        assert m, (w, h)
        entries = []
        for raw in re.split(r"\n\}, \{\n", m.group(1)):
            values = {}
            for key, val in re.findall(
                    r"\.(\w+)\s*=\s*(\{[^}]*\}|\"[^\"]*\"|&?[\w-]+)", raw):
                val = val.strip()
                if val.startswith("{"):
                    values[key] = [int(x) for x in val.strip("{}").split(",")]
                elif val.startswith('"'):
                    values[key] = val.strip('"')
                elif re.fullmatch(r"-?\d+", val):
                    values[key] = int(val)
                elif val in ("true", "false"):
                    values[key] = val == "true"
                else:
                    values[key] = val
            entries.append(values)
        out[(int(w), int(h))] = entries
    return out


def _mono_canvases():
    """Canvas shapes whose boards draw the 2 px monochrome outline (both orientations)."""
    out = set()
    for board in check_boards.boards():
        cfg = (ROOT / "firmware" / "boards" / board / "board" / "include" / "board_config.h").read_text()
        if not re.search(r"#define\s+BOARD_DISPLAY_MONO\s+1\b", cfg):
            continue
        w = int(re.search(r"#define\s+BOARD_UI_W\s+(\d+)", cfg).group(1))
        h = int(re.search(r"#define\s+BOARD_UI_H\s+(\d+)", cfg).group(1))
        out.update({(w, h), (h, w)})
    return out


_MONO_CANVASES = _mono_canvases()


def _dash_metrics(lay):
    pad = lay.get("dash_pad", 0) or lay.get("tile_pad", 0)
    detail_w = lay.get("dash_detail_w", 0) or 196
    font = lay.get("dash_font") or lay.get("tile_label_font")
    detail_font = lay.get("dash_detail_font") or lay.get("ring_sub_font")
    stacked = bool(lay.get("dash_stacked", False))
    border = 2 if (lay["w"], lay["h"]) in _MONO_CANVASES else 0
    # Both the outline and the inner padding are inside the card, so labels and
    # stacked rows must fit within dash_w/h minus 2*border and 2*pad.
    inner_w = lay["dash_w"] - 2 * pad - 2 * border
    inner_h = lay["dash_h"] - 2 * border
    line_h = FONT_LINE_H[_font_size(font)]
    detail_line_h = FONT_LINE_H[_font_size(detail_font)]
    vpad = max(0, (inner_h - (line_h + detail_line_h)) // 2) if stacked else None
    return {
        "pad": pad, "border": border, "stacked": stacked, "font": font,
        "detail_font": detail_font, "inner_w": inner_w, "inner_h": inner_h,
        "line_h": line_h, "detail_line_h": detail_line_h, "vpad": vpad,
        "model_w": inner_w if stacked else inner_w - 12 - detail_w,
        "detail_w": inner_w if stacked else detail_w,
    }


def _stacked_label_gap(lay, m):
    """Vertical gap between stacked labels, with align() anchored inside the border."""
    model_top = m["border"] + m["vpad"]
    model_bottom = model_top + m["line_h"]
    detail_bottom = lay["dash_h"] - m["border"] - m["vpad"]
    detail_top = detail_bottom - m["detail_line_h"]
    return detail_top - model_bottom, model_top, detail_top, detail_bottom


def _rects_overlap(a, b):
    return a[0] < b[0] + b[2] and b[0] < a[0] + a[2] \
        and a[1] < b[1] + b[3] and b[1] < a[1] + a[3]


def _dash_corners(lay):
    x, y, w, h = lay["dash_x"], lay["dash_y"], lay["dash_w"], lay["dash_h"]
    return [(x, y), (x + w, y), (x, y + h), (x + w, y + h)]


class RealBoards(unittest.TestCase):
    def test_every_board_passes(self):
        names = check_boards.boards()
        self.assertIn(C6, names)
        for b in names:
            self.assertEqual(check_boards.check(b), [], b)


class CheckBoards(unittest.TestCase):
    def setUp(self):
        self.root = scratch_tree()
        self.addCleanup(shutil.rmtree, self.root)
        self.d = self.root / "firmware" / "boards" / TFT

    def problems(self):
        return "\n".join(check_boards.check(TFT, self.root))

    def test_wrong_board_id(self):
        cfg = self.d / "board" / "include" / "board_config.h"
        cfg.write_text(cfg.read_text().replace(f'"{TFT}"', '"something-else"'))
        self.assertIn("BOARD_ID must be", self.problems())

    def test_needs_a_verified_section(self):
        readme = self.d / "README.md"
        readme.write_text(readme.read_text().replace("## Verified", "## Notes"))
        self.assertIn("'## Verified' section", self.problems())

    def test_needs_a_screenshot(self):
        (self.root / "assets" / "boards" / f"{TFT}.png").unlink()
        self.assertIn(f"assets/boards/{TFT}.png", self.problems())

    def test_console_on_native_usb_or_the_default_uart(self):
        sdk = self.d / "sdkconfig.defaults"
        native = sdk.read_text()
        sdk.write_text(native.replace("CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y", "CONFIG_ESP_CONSOLE_NONE=y"))
        self.assertIn("the console on", self.problems())
        sdk.write_text(native.replace("CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y",       # UART1, custom pins
                                      "CONFIG_ESP_CONSOLE_UART_CUSTOM=y\nCONFIG_ESP_CONSOLE_UART_CUSTOM_NUM_1=y"))
        self.assertIn("the console on", self.problems())
        bridge = (self.root / "firmware" / "boards" / EPD / "sdkconfig.defaults").read_text()
        self.assertIn("CONFIG_ESP_CONSOLE_UART_DEFAULT=y", bridge)
        sdk.write_text(native.replace("CONFIG_ESP_CONSOLE_USB_SERIAL_JTAG=y",
                                      "CONFIG_ESP_CONSOLE_UART_DEFAULT=y"))
        self.assertNotIn("the console on", self.problems())

    def test_needs_a_layout_for_its_size(self):
        cfg = self.d / "board" / "include" / "board_config.h"
        cfg.write_text(re.sub(r"BOARD_UI_W\s+\d+", "BOARD_UI_W          123", cfg.read_text()))
        self.assertIn("no layout for 123x240", self.problems())


class ReferenceLayout(unittest.TestCase):
    """AGENTS.md: the C6's 480x480 layout is the reference and stays pinned so board PRs
    don't drift it. Updated in 1.6.0: shorter tiles make room for the sparkDash strip."""

    FROZEN = {
        "w": "480", "h": "480", "margin": "22", "title_y": "14", "title_w": "280",
        "title_font": "&lv_font_montserrat_28", "status_y": "22", "reason_y": "46", "dot": "14",
        "ring_r": "58", "ring_w": "10", "ring_cx": "{92,240,388}", "ring_cy": "{150,150,150}",
        "ring_val_dy": "-6", "ring_sub_dy": "16", "ring_title_dy": "23",
        "ring_val_font": "&lv_font_montserrat_28", "ring_sub_font": "&lv_font_montserrat_14",
        "gpu_mhz_fmt": '"%dMHz"', "cores_y": "250", "cells_y": "276", "cells_h": "30",
        "cells_gap": "3", "tile_x": "{16,248}", "tile_y": "{322,322}", "tile_w": "216",
        "tile_h": "108", "tile_radius": "14", "tile_pad": "16", "tile_label_y": "14",
        "tile_value_y": "-12", "tile_label_font": "&lv_font_montserrat_16",
        "tile_value_font": "&lv_font_montserrat_48",
        "dash_x": "16", "dash_y": "438", "dash_w": "448", "dash_h": "34",
    }

    def test_the_c6_layout_is_unchanged(self):
        src = (ROOT / "firmware" / "main" / "ui.c").read_text()
        block = re.search(r"#if BOARD_UI_W == 480 && BOARD_UI_H == 480.*?\n(.*?)\n#elif", src, re.S).group(1)
        found = {k: re.sub(r"\s+", "", v) for k, v in
                 re.findall(r"\.(\w+)\s*=\s*(\{[^}]*\}|\"[^\"]*\"|&?[\w-]+)", block)}
        self.assertEqual(found, self.FROZEN)


class RoundLayout(unittest.TestCase):
    """The 466x466 layout (the LilyGo under its lens): the heatmap is a ring around the
    middle, and the gauges and tiles stay inside that ring."""

    def test_the_gauges_and_tiles_are_inside_the_cores_ring(self):
        src = (ROOT / "firmware" / "main" / "ui.c").read_text()
        block = re.search(r"#elif BOARD_UI_W == 466 && BOARD_UI_H == 466.*?\n(.*?)\n#else", src,
                          re.S).group(1)
        v = dict(re.findall(r"\.(\w+)\s*=\s*(\{[^}]*\}|-?\d+)", block))

        def num(k):
            return int(v[k])

        def lst(k):
            return [int(x) for x in v[k].strip("{}").split(",")]

        c = num("w") / 2
        inside = num("cores_ring_r") - num("cores_ring_w")     # the ring's inner edge
        self.assertLessEqual(num("cores_ring_r"), c)
        for x, y in zip(lst("ring_cx"), lst("ring_cy"), strict=True):
            self.assertLess(math.hypot(x - c, y - c) + num("ring_r"), inside)
        t = num("tile_radius")                                  # a card's corners are rounded
        for x, y in zip(lst("tile_x"), lst("tile_y"), strict=True):
            for px in (x + t, x + num("tile_w") - t):
                for py in (y + t, y + num("tile_h") - t):
                    self.assertLess(math.hypot(px - c, py - c) + t, inside)


class DashStripLayouts(unittest.TestCase):
    """Every supported board reserves room for the sparkDash model strip, and the
    strip geometry stays inside the canvas without touching nearby widgets or the
    round 466x466 lens circle."""

    def setUp(self):
        self.layouts = _ui_layouts()

    def entries(self):
        for block, entries in sorted(self.layouts.items()):
            for idx, lay in enumerate(entries):
                yield block[0], block[1], idx, lay

    def test_all_six_boards_have_a_dash_strip(self):
        sizes = {}
        for board in check_boards.boards():
            cfg = (ROOT / "firmware" / "boards" / board / "board" / "include" / "board_config.h").read_text()
            w = int(re.search(r"#define\s+BOARD_UI_W\s+(\d+)", cfg).group(1))
            h = int(re.search(r"#define\s+BOARD_UI_H\s+(\d+)", cfg).group(1))
            sizes[board] = (w, h)
        self.assertEqual(set(sizes), {
            C6, TFT, RLCD, EPD, "elecrow-esp32s3-epaper-4.2", "lilygo-esp32s3-amoled-1.75"})
        for board, (w, h) in sizes.items():
            self.assertIn((w, h), self.layouts, board)
            for lay in self.layouts[(w, h)]:
                self.assertGreater(lay.get("dash_w", 0), 0, board)
                self.assertGreater(lay.get("dash_h", 0), 0, board)
        # The 5.79" e-paper has both the wide and tall canvases, each with its own strip.
        self.assertEqual([lay["w"] for lay in self.layouts[(792, 272)]], [792, 272])
        self.assertEqual([lay["h"] for lay in self.layouts[(792, 272)]], [272, 792])

    def test_dash_strip_bounds_and_no_widget_overlap(self):
        for _, _, idx, lay in self.entries():
            W, H = lay["w"], lay["h"]
            dash = (lay["dash_x"], lay["dash_y"], lay["dash_w"], lay["dash_h"])
            label = f"{W}x{H}[{idx}]"
            self.assertTrue(dash[0] >= 0 and dash[1] >= 0, label)
            self.assertLessEqual(dash[0] + dash[2], W, label)
            self.assertLessEqual(dash[1] + dash[3], H, label)

            # Header: title/status/reason text boxes stay above the strip.
            title_h = FONT_LINE_H[_font_size(lay["title_font"])]
            header_bottom = max(lay["title_y"] + title_h, lay["status_y"] + FONT_LINE_H[16],
                                lay["reason_y"] + FONT_LINE_H[14])
            self.assertFalse(_rects_overlap(dash, (0, 0, W, header_bottom)), label)

            # Ring gauges and their titles.
            ring_bottom = max(y + lay["ring_r"] for y in lay["ring_cy"])
            ring_title_bottom = max(
                y + lay["ring_r"] * 707 // 1000 + lay["ring_title_dy"]
                for y in lay["ring_cy"]) + FONT_LINE_H[16]
            self.assertGreaterEqual(lay["dash_y"], max(ring_bottom, ring_title_bottom), label)

            # Temperature and power tiles.
            for i in (0, 1):
                tile = (lay["tile_x"][i], lay["tile_y"][i], lay["tile_w"], lay["tile_h"])
                self.assertFalse(_rects_overlap(dash, tile), f"{label} tile {i}")
                self.assertGreaterEqual(lay["dash_y"], tile[1] + tile[3], f"{label} tile {i}")

            # CPU cores row/label, or the round core ring on the 466x466 display.
            if lay.get("cores_ring_r", 0):
                inside = lay["cores_ring_r"] - lay["cores_ring_w"]
                for cx, cy in _dash_corners(lay):
                    self.assertLess(math.hypot(cx - W / 2, cy - H / 2), inside, label)
            else:
                cores = (lay["margin"], lay["cores_y"], W - 2 * lay["margin"],
                         lay["cells_y"] + lay["cells_h"] - lay["cores_y"])
                self.assertFalse(_rects_overlap(dash, cores), label)
                self.assertGreaterEqual(lay["dash_y"], lay["cells_y"] + lay["cells_h"], label)

            if (W, H) == (466, 466):
                for cx, cy in _dash_corners(lay):
                    self.assertLessEqual(math.hypot(cx - 233, cy - 233), 228, label)

    def test_dash_strip_text_fits_narrow_and_round_widths(self):
        models = ["Qwen3-72B-FP8", "Llama-3.3-70B", "org/model"]
        detail = "42.6 tok/s | 2/4 | KV 64%"
        for _, _, idx, lay in self.entries():
            m = _dash_metrics(lay)
            label = f"{lay['w']}x{lay['h']}[{idx}]"
            self.assertGreater(m["model_w"], 0, label)
            self.assertGreater(m["detail_w"], 0, label)
            for model in models:
                self.assertLessEqual(_text_px(m["font"], model), m["model_w"], f"{label} {model}")
            self.assertLessEqual(_text_px(m["detail_font"], detail), m["detail_w"], label)
            if m["stacked"]:
                self.assertLessEqual(m["line_h"] + m["detail_line_h"], m["inner_h"], label)
            else:
                self.assertLessEqual(max(m["line_h"], m["detail_line_h"]), m["inner_h"], label)

        # Narrow 320px color TFT: the common formatted line and higher-but-realistic
        # values fit inside the reserved detail box; model label keeps ~100px.
        tft = self.layouts[(320, 240)][0]
        tm = _dash_metrics(tft)
        self.assertGreaterEqual(tm["model_w"], _text_px(tm["font"], "Qwen3-72B-FP8"))
        self.assertGreaterEqual(tm["detail_w"], _text_px(tm["detail_font"], detail))
        self.assertGreaterEqual(
            tm["detail_w"], _text_px(tm["detail_font"], "420.6 tok/s | 10/10 | KV 100%"))

        # Round 466x466: the strip rectangle sits inside the inner core ring and its
        # two stacked lines fit the chord width; long model tokens ellipsize (DOTS).
        rnd = self.layouts[(466, 466)][0]
        rm = _dash_metrics(rnd)
        self.assertTrue(rm["stacked"])
        self.assertGreaterEqual(rm["model_w"], _text_px(rm["font"], "Qwen3-72B-FP8"))
        self.assertGreaterEqual(rm["detail_w"], _text_px(rm["detail_font"], detail))
        self.assertGreaterEqual(rm["detail_w"], 148)
        self.assertLessEqual(max(math.hypot(x - 233, y - 233) for x, y in _dash_corners(rnd)), 164)

        src = (ROOT / "firmware" / "main" / "ui.c").read_text()
        self.assertIn("LV_LABEL_LONG_MODE_DOTS", src)

    def test_dash_strip_single_line_height_and_original_string_cache(self):
        src = (ROOT / "firmware" / "main" / "ui.c").read_text()
        # Explicit one-line height on both labels, in both stacked and single-line branches,
        # mirroring the title label so DOTS ellipsizes on line 1 instead of wrapping.
        self.assertIn("int model_line_h = lv_font_get_line_height(dfont);", src)
        self.assertIn("int detail_line_h = lv_font_get_line_height(detail_font);", src)
        self.assertGreaterEqual(src.count("lv_obj_set_height(s_dash_model, model_line_h);"), 2)
        self.assertGreaterEqual(src.count("lv_obj_set_height(s_dash_detail, detail_line_h);"), 2)
        self.assertGreaterEqual(
            src.count("lv_label_set_long_mode(s_dash_model, LV_LABEL_LONG_MODE_DOTS);"), 2)
        self.assertGreaterEqual(
            src.count("lv_label_set_long_mode(s_dash_detail, LV_LABEL_LONG_MODE_DOTS);"), 2)
        # Source strings are cached before LVGL DOTS mutates the label's own copy; never
        # compare against lv_label_get_text() for the dash strip.
        self.assertIn("static char s_dash_model_text[SPARK_DASH_MODEL_MAX + 1];", src)
        self.assertIn("static char s_dash_detail_text[72];", src)
        self.assertIn("strcmp(s_dash_model_text, model) != 0", src)
        self.assertIn("strcmp(s_dash_detail_text, detail) != 0", src)
        self.assertIn("lv_label_set_text(s_dash_model, s_dash_model_text);", src)
        self.assertIn("lv_label_set_text(s_dash_detail, s_dash_detail_text);", src)
        self.assertIn("s_dash_model_text[0] = '\\0';", src)
        self.assertIn("s_dash_detail_text[0] = '\\0';", src)
        self.assertNotIn("lv_label_get_text(s_dash_model)", src)
        self.assertNotIn("lv_label_get_text(s_dash_detail)", src)

        # Max-length model tokens (the realistic Qwen3-235B-A22B-Instruct-2507-FP8 and a
        # 48-char cap token) across all six boards / all seven layouts. Where they are
        # wider than the reserved model box, the single-line DOTS label (asserted above)
        # ellipsizes them on line 1 instead of wrapping or overlapping the detail row.
        model_h = (ROOT / "firmware" / "main" / "spark_dash.h").read_text()
        max_len = int(re.search(r"#define\s+SPARK_DASH_MODEL_MAX\s+(\d+)", model_h).group(1))
        self.assertEqual(max_len, 48)
        long_models = ["Qwen3-235B-A22B-Instruct-2507-FP8", "Q" * max_len]
        self.assertEqual(len(long_models[0]), 33)
        block_entries = {
            (480, 480): [((480, 480), 0, True)],
            (466, 466): [((466, 466), 0, True)],
            (320, 240): [((320, 240), 0, True)],
            (400, 300): [((400, 300), 0, True)],
            (792, 272): [((792, 272), 0, False), ((792, 272), 1, True)],
        }
        self.assertEqual({b for b, _, _ in sum(block_entries.values(), [])},
                         {block for block in self.layouts})
        for _, _, idx, lay in self.entries():
            m = _dash_metrics(lay)
            label = f"{lay['w']}x{lay['h']}[{idx}]"
            self.assertGreater(m["model_w"], 0, label)
            self.assertGreaterEqual(lay["dash_w"], m["model_w"], label)
            for model in long_models:
                self.assertLessEqual(len(model), max_len)
                width = _text_px(m["font"], model)
                self.assertGreater(width, 0, label)
                if width > m["model_w"]:
                    self.assertIn("LV_LABEL_LONG_MODE_DOTS", src, label)
                    self.assertIn("lv_obj_set_height(s_dash_model, model_line_h);", src, label)

        # The 33-char Qwen3-235B name is wider than the model box on every board except
        # the wide 5.79" e-paper (490 px inside its border): those layouts rely on the
        # single-line DOTS label.
        long_name = long_models[0]
        for block, idx, expect_overflow in [
                ((480, 480), 0, True), ((466, 466), 0, True), ((320, 240), 0, True),
                ((400, 300), 0, True), ((792, 272), 0, False), ((792, 272), 1, True)]:
            lay = self.layouts[block][idx]
            m = _dash_metrics(lay)
            width = _text_px(m["font"], long_name)
            self.assertEqual(width > m["model_w"], expect_overflow, f"{block}[{idx}] width={width:.1f}")
        # On a stacked strip the model box height is one line, so even a 48-char token
        # cannot consume the detail row's vertical space.
        for lay in (self.layouts[(466, 466)][0], self.layouts[(792, 272)][1]):
            m = _dash_metrics(lay)
            self.assertTrue(m["stacked"])
            self.assertLessEqual(m["line_h"] * 2, m["inner_h"])
            self.assertGreater(_text_px(m["font"], long_models[1]), m["model_w"])

    def test_dash_strip_border_aware_inner_bounds_and_stacked_gap(self):
        src = (ROOT / "firmware" / "main" / "ui.c").read_text()
        # Mono outlines are drawn inside the card: inner width/height must subtract
        # 2*border_w, and stacked vpad must be computed from inner_h (not dash_h).
        self.assertIn("const int border_w = 2;", src)
        self.assertIn("const int border_w = 0;", src)
        self.assertIn("int inner_w = L->dash_w - 2 * pad - 2 * border_w;", src)
        self.assertIn("int inner_h = L->dash_h - 2 * border_w;", src)
        self.assertIn("int vpad = (inner_h - line_h) / 2;", src)
        self.assertIn("lv_obj_set_style_border_width(s_dash, border_w, 0);", src)

        # Expected (border, inner_w, inner_h, model_w, detail_w) per layout, with the
        # 2 px border subtracted on the mono RLCD/e-paper cards.
        expected = {
            (480, 480): [(0, 416, 34, 208, 196)],
            (466, 466): [(0, 148, 30, 148, 148)],
            (320, 240): [(0, 288, 28, 104, 172)],
            (400, 300): [(2, 348, 30, 140, 196)],
            (792, 272): [(2, 732, 26, 490, 230), (2, 228, 36, 228, 228)],
        }
        self.assertEqual(set(expected), set(self.layouts))
        for block, entries in expected.items():
            for idx, (border, inner_w, inner_h, model_w, detail_w) in enumerate(entries):
                self.assertLess(idx, len(self.layouts[block]))
                lay = self.layouts[block][idx]
                m = _dash_metrics(lay)
                label = f"{lay['w']}x{lay['h']}[{idx}]"
                self.assertEqual(m["border"], border, label)
                self.assertEqual(m["inner_w"], inner_w, label)
                self.assertEqual(m["inner_h"], inner_h, label)
                self.assertEqual(m["model_w"], model_w, label)
                self.assertEqual(m["detail_w"], detail_w, label)
                self.assertEqual(m["inner_w"],
                                 lay["dash_w"] - 2 * m["pad"] - 2 * border, label)
                self.assertEqual(m["inner_h"], lay["dash_h"] - 2 * border, label)
                if m["stacked"]:
                    self.assertEqual(
                        m["vpad"],
                        max(0, (inner_h - m["line_h"] - m["detail_line_h"]) // 2), label)
                    gap, model_top, detail_top, detail_bottom = _stacked_label_gap(lay, m)
                    self.assertGreaterEqual(gap, 0, label)
                    self.assertGreaterEqual(model_top, border, label)
                    self.assertGreaterEqual(detail_top, border, label)
                    self.assertLessEqual(detail_bottom, lay["dash_h"] - border, label)
                else:
                    self.assertLessEqual(max(m["line_h"], m["detail_line_h"]), inner_h, label)

        # Tall 272x792 mono strip: outer h=40, 2 px outline each side -> inner_h=36;
        # two Montserrat-14 lines (16+16) leave vpad=2, meeting at y=20 with 0 px overlap.
        tall = self.layouts[(792, 272)][1]
        tm = _dash_metrics(tall)
        self.assertEqual((tm["border"], tm["vpad"]), (2, 2))
        gap, model_top, detail_top, detail_bottom = _stacked_label_gap(tall, tm)
        self.assertEqual((gap, model_top, detail_top, detail_bottom), (0, 4, 20, 36))

        # Round LilyGo 466x466 (no border): inner_h=30, two 12 px lines (15+15) -> vpad=0,
        # meeting at y=15 with 0 px overlap.
        rnd = self.layouts[(466, 466)][0]
        rm = _dash_metrics(rnd)
        self.assertEqual((rm["border"], rm["vpad"]), (0, 0))
        gap, model_top, detail_top, detail_bottom = _stacked_label_gap(rnd, rm)
        self.assertEqual((gap, model_top, detail_top, detail_bottom), (0, 0, 15, 30))

    def test_epaper_dash_refresh_hygiene(self):
        src = (ROOT / "firmware" / "main" / "ui.c").read_text()
        # Hidden/unchanged strip: no widget touches; visibility toggles only on change.
        self.assertIn("if (show_dash != s_dash_shown)", src)
        self.assertIn("spark_dash_age_ms() < SPARK_DASH_STALE_MS", src)
        self.assertIn("g_dash.state == DASH_OK", src)
        for board in (EPD, "elecrow-esp32s3-epaper-4.2"):
            cfg = (ROOT / "firmware" / "boards" / board / "board" / "include" / "board_config.h").read_text()
            self.assertIn("BOARD_UI_MIN_REFRESH_MS  10000", cfg)
            disp = (ROOT / "firmware" / "boards" / board / "board" / "display.c").read_text()
            self.assertIn("memcmp(s_next, s_glass, EPD_FRAME_BYTES) == 0", disp)
            self.assertIn("EPD_PARTIAL", disp)
            self.assertIn("EPD_FULL", disp)


class NewBoard(unittest.TestCase):
    NEW = "acme-esp32c3-oled-1.3"

    def setUp(self):
        self.root = scratch_tree()
        self.addCleanup(shutil.rmtree, self.root)

    def test_scaffold_needs_only_a_build_and_a_screenshot(self):
        d, target = new_board.create(self.root, self.NEW, TFT, chip="esp32c3")
        self.assertEqual(target, "esp32c3")
        cfg = (d / "board" / "include" / "board_config.h").read_text()
        self.assertIn(f'#define BOARD_ID            "{self.NEW}"', cfg)
        self.assertNotIn("LCDWiki", cfg)                       # the old board's description is gone
        sdk = (d / "sdkconfig.defaults").read_text()
        self.assertIn(f'"boards/{self.NEW}/partitions.csv"', sdk)
        self.assertIn('CONFIG_IDF_TARGET="esp32c3"', sdk)
        self.assertFalse((d / "dependencies.lock").exists())
        self.assertIn(f"`{self.NEW}`", (self.root / "firmware" / "boards" / "README.md").read_text())
        problems = check_boards.check(self.NEW, self.root)
        self.assertEqual(len(problems), 2, problems)
        self.assertTrue(problems[0].startswith("missing dependencies.lock"))
        self.assertIn(f"assets/boards/{self.NEW}.png", problems[1])

    def test_keeps_the_source_chip_without_chip(self):
        d, target = new_board.create(self.root, "acme-esp32s3-ips-3.5", TFT)
        self.assertEqual(target, "esp32s3")

    def test_refuses_bad_input(self):
        for args in [("Acme Board", TFT), ("acme-esp32s3-ips", TFT), (TFT, C6),
                     (self.NEW, "no-such-board-1.0"), (self.NEW, TFT, "esp32")]:
            with self.subTest(args=args), self.assertRaises(new_board.BoardError):
                new_board.create(self.root, *args)


def installer_functions(*names):
    """Pull the named shell functions out of install.sh, as written."""
    lines = (ROOT / "install.sh").read_text().splitlines()
    out = []
    for name in names:
        start = next(i for i, ln in enumerate(lines) if ln.startswith(f"{name}() {{"))
        for ln in lines[start:]:
            out.append(ln)
            code = ln.split(" #")[0].rstrip()
            if code == "}" or code.endswith("; }"):
                break
    return "\n".join(out)


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class InstallerBoardDetection(unittest.TestCase):
    FUNCS = installer_functions("boards", "board_target", "status_board", "pick_board")
    NEW_FW = "fw=sparkesp32 version=0.1.0 idf=v5.5.6 board={}"
    OLD_FW = "fw=sparkesp32 version=0.1.0 idf=v5.5.6"           # before boards: no board=

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp)
        self.fakepy = os.path.join(self.tmp, "fakepy")          # stands in for `python -m esptool chip_id`
        with open(self.fakepy, "w") as f:
            f.write('#!/bin/sh\n'
                    '[ -n "$FAKE_CHIP" ] && echo "Chip is $FAKE_CHIP (QFN56) (revision v0.2)"\n'
                    'exit 0\n')
        os.chmod(self.fakepy, 0o755)

    def pick(self, status, board="", chip=""):
        script = "\n".join([
            "set -u",
            f"HERE='{ROOT}'; PY='{self.fakepy}'; PORT=/dev/fake",
            'die() { echo "DIE: $*"; exit 1; }',
            self.FUNCS,
            f"DEV_STATUS='{status}'; BOARD='{board}'",
            'pick_board; echo "BOARD=$BOARD"',
        ])
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                           env={**os.environ, "FAKE_CHIP": chip}, timeout=20)
        return r.stdout.strip()

    def unclaimed(self, status, bridge, board="", port_given=""):
        script = "\n".join([
            "set -u",
            installer_functions("board_version", "unclaimed_bridge"),
            f"sparklink() {{ echo {int(bridge)}; }}",           # stands in for sparklink.is_bridge()
            f"DEV_STATUS='{status}'; BOARD='{board}'; PORT=/dev/ttyUSB0; PORT_GIVEN='{port_given}'",
            'if unclaimed_bridge; then echo skip; else echo use; fi',
        ])
        r = subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=20)
        return r.stdout.strip()

    def test_an_unknown_bridge_is_left_alone_unless_named(self):
        self.assertEqual(self.unclaimed("", bridge=True), "skip")            # some other CH340 gadget
        self.assertEqual(self.unclaimed("", bridge=True, board=EPD), "use")  # --board: flash a new display
        self.assertEqual(self.unclaimed("", bridge=True, port_given="/dev/ttyUSB0"), "use")   # --port
        self.assertEqual(self.unclaimed(self.NEW_FW.format(EPD), bridge=True), "use")   # runs SparkESP32
        self.assertEqual(self.unclaimed("", bridge=False), "use")           # native USB: as before

    def test_firmware_prints_the_field_the_installer_reads(self):
        src = (ROOT / "firmware" / "main" / "console_cmds.c").read_text()
        self.assertIn('"fw=sparkesp32 version=%s idf=%s board=%s', src)

    def test_board_from_the_handshake(self):
        self.assertEqual(self.pick(self.NEW_FW.format(RLCD), chip="ESP32-S3"), f"BOARD={RLCD}")

    def test_old_firmware_falls_back_to_the_chip(self):
        self.assertEqual(self.pick(self.OLD_FW, chip="ESP32-C6"), f"BOARD={C6}")

    def test_ambiguous_chip_lists_only_its_boards(self):
        out = self.pick(self.OLD_FW, chip="ESP32-S3")
        self.assertTrue(out.startswith("DIE:"), out)
        self.assertIn(TFT, out)
        self.assertIn(RLCD, out)
        self.assertNotIn(C6, out)

    def test_board_flag_wins(self):
        self.assertEqual(self.pick(self.NEW_FW.format(RLCD), board=TFT), f"BOARD={TFT}")

    def test_a_path_from_the_device_isnt_a_board(self):
        self.assertIn("DIE: unknown board", self.pick(self.NEW_FW.format("../boards/" + C6)))

    def test_unknown_board_flag(self):
        self.assertIn("DIE: unknown board", self.pick(self.OLD_FW, board="nope-esp32-x-1"))

    def test_unidentifiable(self):
        self.assertIn("DIE: couldn't identify", self.pick("", chip=""))


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class InstallerFlashArgs(unittest.TestCase):
    """flash_args_ok: esptool gets only flash settings and the bundle's three images."""
    GOOD = ("--flash_mode dio --flash_freq 80m --flash_size 16MB\n0x0 bootloader.bin\n"
            "0x10000 sparkesp32.bin\n0x8000 partition-table.bin\n")

    def ok(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            f = pathlib.Path(tmp, "flash_args")
            f.write_text(text)
            script = installer_functions("flash_args_ok") + f"\nflash_args_ok '{f}'"
            r = subprocess.run(["bash", "-c", script], timeout=20)
            return r.returncode == 0

    def test_a_real_bundles_flash_args(self):
        self.assertTrue(self.ok(self.GOOD))

    def test_anything_else_is_refused(self):
        for bad in ["0x200000 /etc/sparkesp32/sparkline.env\n", "0x0 ../bootloader.bin\n",
                    "--erase-all\n", "0x0 bootloader.bin --no-stub\n", ""]:
            with self.subTest(bad=bad):
                self.assertFalse(self.ok(self.GOOD + bad if bad else bad))


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class InstallerFlashConsent(unittest.TestCase):
    """may_flash: whether install.sh flashes a device that doesn't run SparkESP32."""
    THIS, ANOTHER = "303a:1001:F4:12:FA:00:00:01", "303a:1001:F4:12:FA:00:00:02"

    def ask(self, saved="", tty=False, answer="", port_given="", board="", installed=False):
        with tempfile.TemporaryDirectory() as tmp:
            env, unit = os.path.join(tmp, "display.env"), os.path.join(tmp, "sparkesp32.service")
            if installed:
                pathlib.Path(unit).write_text("")
            if saved:
                pathlib.Path(env).write_text(f"SPARKESP32_DISPLAY={saved}\n")
            script = "\n".join([
                "set -u",
                installer_functions("saved_display", "may_flash"),
                f"interactive() {{ [ {int(tty)} = 1 ]; }}",
                f"usb_id() {{ echo '{self.THIS}'; }}",              # the device on $PORT
                f"DISPLAY_ENV='{env}'; UNIT='{unit}'; PORT=/dev/ttyACM0; PORT_GIVEN='{port_given}'; "
                f"BOARD='{board}'",
                "if may_flash; then echo flash; else echo leave; fi",
            ])
            r = subprocess.run(["bash", "-c", script], input=answer, capture_output=True, text=True,
                               timeout=20)
            return r.stdout.strip()

    def test_a_named_device_is_flashed(self):
        self.assertEqual(self.ask(saved=self.ANOTHER, port_given="/dev/ttyACM0"), "flash")
        self.assertEqual(self.ask(saved=self.ANOTHER, board=C6), "flash")

    def test_with_nobody_to_ask_only_another_display_stops_it(self):
        self.assertEqual(self.ask(), "flash")                        # --yes on a first install
        self.assertEqual(self.ask(saved=self.THIS), "flash")         # the display itself, wiped since
        self.assertEqual(self.ask(saved=self.ANOTHER), "leave")      # an update, another board attached

    def test_an_update_with_nothing_saved_leaves_it_alone(self):
        self.assertEqual(self.ask(installed=True), "leave")          # display on Wi-Fi, a project on USB
        self.assertEqual(self.ask(installed=True, saved=self.THIS), "flash")
        self.assertEqual(self.ask(installed=True, board=C6), "flash")

    def test_at_a_terminal_it_asks(self):
        self.assertEqual(self.ask(tty=True, answer="\n"), "flash")   # a new display: Enter goes ahead
        self.assertEqual(self.ask(tty=True, answer="n\n"), "leave")
        # not the display set up here before: Enter doesn't flash it
        self.assertEqual(self.ask(tty=True, saved=self.ANOTHER, answer="\n"), "leave")
        self.assertEqual(self.ask(tty=True, saved=self.ANOTHER, answer="yes\n"), "flash")


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class InstallerUnitFile(unittest.TestCase):
    """The systemd unit install.sh writes: who may talk to the agent."""

    def unit(self, allow):
        script = "\n".join([f"HERE='{ROOT}'; ALLOW='{allow}'", installer_functions("unit_file"), "unit_file"])
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, timeout=20).stdout

    def test_limited_to_this_host_and_the_subnets(self):
        unit = self.unit("192.168.1.0/24 10.9.0.0/24")
        self.assertIn("\nIPAddressDeny=any\nIPAddressAllow=localhost 192.168.1.0/24 10.9.0.0/24\n", unit)
        self.assertNotIn("@LAN@", unit)

    def test_no_known_subnet_means_no_limit_rather_than_no_access(self):
        unit = self.unit("")
        self.assertIn("\nExecStart=", unit)
        self.assertNotRegex(unit, r"(?m)^IPAddress|@LAN@")     # a Deny without its Allow shuts everyone out


if __name__ == "__main__":
    unittest.main(verbosity=1)
