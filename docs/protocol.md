# Wire protocol (v3)

A sample is one `stat` line of ASCII text, optionally followed by a `dash` line (v3).
The same lines travel both ways to the display: written to its USB serial console, or
returned as the body of `GET /stat`.

```
stat <cpu> <gpu> <mem_used_mb> <mem_total_mb> <temp_c> <power_dw> <cores> <host> <gpu_mhz> <gpu_stuck>
dash <state> <decode_x10> <prefill_x10> <running> <waiting> <slots_active> <slots_total> <kv_pct> <model>
```

A **v1** `stat` line is the first 9 tokens, without `gpu_mhz` and `gpu_stuck`. Agents and
firmware from before 1.2 speak only v1; see [Versions](#versions) for how each side
picks the form the other understands. The `dash` line is optional and only exists in
protocol v3; older boards and `GET /stat?v=2` never need it.

| Field | Unit | Range | Source on the Spark |
|---|---|---|---|
| `cpu` | % | 0–100 | `/proc/stat` aggregate, (busy) / (total) between samples; idle includes iowait |
| `gpu` | % | 0–100 | `nvidia-smi --query-gpu=utilization.gpu` |
| `mem_used_mb` | decimal MB | 0–2³¹−1 | `/proc/meminfo`: MemTotal − MemAvailable |
| `mem_total_mb` | decimal MB | 0–2³¹−1 | `/proc/meminfo`: MemTotal |
| `temp_c` | °C | −50–150 | `nvidia-smi --query-gpu=temperature.gpu` (the dashboard's "Device Temp") |
| `power_dw` | deciwatts | 0–100000 | `nvidia-smi --query-gpu=power.draw` × 10 (the dashboard's "Device Power") |
| `cores` | % each | 0–100 | `/proc/stat` per-core, comma-separated, no spaces: `3,0,12,…` |
| `host` | text | 1–63 chars of `A–Z a–z 0–9 - _ .` | the short hostname (`hostname -s`); the display's title unless a name is saved on the board |
| `gpu_mhz` | MHz | 0–10000 | `nvidia-smi --query-gpu=clocks.sm` (v2) |
| `gpu_stuck` | flag | 0 or 1 | the agent's verdict on the GB10 stuck-clock state (v2): `1` stuck, `0` seen healthy under load, `-` not enough load yet to tell. See below. |

- **Unknown is `-`.** Any field may be `-` when the host can't measure it (no
  `nvidia-smi`, a GB10 field that reports `[N/A]`, a stale reading). The display shows
  `--`. For `cores`, `-` means "no per-core data".
- **Memory is decimal** (1 MB = 10⁶ bytes) so the panel agrees with NVIDIA's dashboard
  (e.g. 99 GB of 131 GB) rather than showing GiB.
- **Power is in deciwatts** so every field is an integer: `410` = 41.0 W.
- **Cores** beyond 32 are accepted and ignored (the heatmap is one row). The GB10 has 20.

Example from a DGX Spark under GPU load:

```
stat 6 91 46328 130661 60 410 1,1,1,2,0,0,1,0,1,1,0,0,1,1,1,1,99,1,0,0 spark-1a2b 2405 0
```

### The stuck-clock verdict

Some GB10 machines (DGX Spark and its OEM versions) get into a state where the GPU runs at
500–850 MHz under full load instead of ~2,000–2,400 MHz, draws ~15–20 W instead of ~90 W,
and reports no clock event reason. It survives a reboot; a full power drain clears it
(NVIDIA forum threads [386060](https://forums.developer.nvidia.com/t/386060),
[387029](https://forums.developer.nvidia.com/t/387029) and
[376039](https://forums.developer.nvidia.com/t/376039)).

The agent decides `gpu_stuck` from one reading a second of GPU utilization, SM clock and
`clocks_event_reasons.active`, with the thresholds of the community's detector
([blackbox](https://github.com/lcasarin-maker/blackbox)). Only readings at 80 %
utilization or more count, because GB10 idle clocks float and say nothing:

- a reading looks **stuck** below 1000 MHz when no event reason other than idle is active
  (a thermal or power slowdown, a power cap or an application clock limit explains a low
  clock); 10 in a row make `gpu_stuck` `1`;
- a reading looks **healthy** at 1400 MHz or more; 5 in a row make it `0`;
- anything in between restarts both counts; readings without load change nothing, so the
  verdict holds through idle stretches, and a bursty workload adds up.

The verdict starts as `-` when the agent starts, which a power drain implies.

### The sparkDash line (`dash`, v3)

When the agent has an optional local [sparkDash](https://github.com/MiaAI-Lab/sparkDash)
reader enabled (it auto-detects `http://127.0.0.1:5555`), a v3 response carries a second
line after `stat`:

```
dash <state> <decode_x10> <prefill_x10> <running> <waiting> <slots_active> <slots_total> <kv_pct> <model>
```

| Field | Unit | Range | Source in sparkDash (`/api/sparks/:id/metrics`) |
|---|---|---|---|
| `state` | word | `ok`, `err`, `off` | `ok`: an `available` LLM entry with `measurementValid != false`; `err`: sparkDash answered but no LLM entry is usable; `off`: no sparkDash data (not running, token required/rejected, HTTP/parse error, disabled) |
| `decode_x10` | tok/s × 10 | 0–1000000 or `-` | `metrics.llm[].generationTps` × 10 |
| `prefill_x10` | tok/s × 10 | 0–1000000 or `-` | `metrics.llm[].prefillTps` × 10 |
| `running` | count | 0–10000 or `-` | `requestsRunning` (or `slots.running`) |
| `waiting` | count | 0–10000 or `-` | `requestsWaiting` (or `slots.waiting`) |
| `slots_active` | count | 0–10000 or `-` | `slotsActive` (or `slots.running`) |
| `slots_total` | count | 0–10000 or `-` | `slotsTotal` (or `slots.total`) |
| `kv_pct` | % | 0–100 or `-` | `kvCacheUsage` × 100 |
| `model` | text | 1–48 chars or `-` | `modelId` (or first `models[]`), characters `A–Z a–z 0–9 . _ : / -`; other characters become `_`, longer names are truncated to 48 |

Examples (10 tokens each):

```
dash ok 421 12346 1 0 1 4 35 org/model
dash err - - - - - - - -
dash off - - - - - - - -
```

- **Unknown is `-`** for every numeric field and for `model` (empty model in the struct).
- **Freshness:** a `dash` line is fresh for **10 s** (`SPARK_DASH_STALE_MS`). Every
  supported board layout — C6 480×480, round LilyGo 466×466, 320×240 TFT, 400×300
  RLCD/e-paper, and the 5.79" e-paper in both wide 792×272 and tall 272×792 — reserves
  a bottom sparkDash strip and hides it unless the `stat` feed is ONLINE, `g_dash.valid`
  is true, `state` is `ok`, and the line is younger than 10 s. The round 1.75" AMOLED and
  the tall 5.79" e-paper use a two-line strip inside their narrower chord; the other
  boards use a single line. A missing, `err`, `off`, malformed or stale `dash` line hides
  the strip; it never changes the `stat` sample, rings, heatmap, tiles or the
  ONLINE/OFFLINE state.
- **E-paper hygiene:** the dash strip is only touched when its visibility or text
  actually changes (hidden/unchanged updates cause no redraw), and the e-paper
  `display.c` skips frames identical to the glass and uses partial refreshes for
  appeared/hidden/changed strip content — no full flash for a dash update.
- **Strict parsing:** the firmware parser (`firmware/main/spark_dash.c`, tested by
  `tests/test_dash.c`) accepts exactly 10 space-separated tokens with `argv[0] == "dash"`;
  every number is a complete base-10 integer in range; `model` characters are restricted
  and longer model tokens are truncated to 48 chars. On any failure the previous `g_dash`
  is left untouched. Over HTTP, an absent or malformed second line clears the dash state
  (`spark_dash_clear()`) rather than failing the stat sample.
- **Vitals fallback:** if the primary vitals source fails (Sparkline stopped, or own
  sampling lacks a GPU reading), the agent may use the sparkDash snapshot as a fallback
  source (`source: "sparkdash"` in `/healthz`); sparkDash's MiB-like memory values are
  converted to decimal MB (`round(MiB × 1048576 / 1000000)`) and per-core data is `-`
  because sparkDash does not publish per-core CPU percentages.

## Validation

The firmware parser (`firmware/main/spark_data.c`, tested by `tests/test_parser.c`) is
strict and all-or-nothing:

- exactly 9 (v1) or 11 (v2) space-separated tokens, the first being `stat`;
- every number is a complete base-10 integer within its range (`5x`, `0x10`, `1e3` are rejected);
- `cores` has no empty entries (`5,,5`, `,5`, `5,` are rejected);
- if any field fails, the previous sample is kept untouched.

- `host` contains only hostname characters.

A v1 line leaves the board's `gpu_mhz` and `gpu_stuck` unknown: the GPU ring then shows no
clock, as before v2. The separate `dash` line has its own strict parser and freshness
clock; a bad `dash` line never affects `g_dash`'s neighbours in `g_spark` or the screen's
ONLINE/OFFLINE state.

## Versions

Boards and agents are updated separately (a board on Wi-Fi somewhere else keeps its
firmware when the Spark's agent is updated), so each side sends the newer form only to a
reader that asks for it:

- **USB.** The board's handshake line ends in `proto=3`. The agent sends the v2 `stat`
  line plus, when available, the `dash` line to a board that says `proto=3` or higher; it
  sends only v2 to a board that says `proto=2`, and only v1 to one that doesn't mention
  protocol (firmware before 1.2). A v3 board tolerates an old agent that sends only `stat`.
- **HTTP.** `GET /stat` answers v1; `GET /stat?v=2` answers v2; `GET /stat?v=3` answers
  the v2 `stat` line, followed by the `dash` line if the agent has one (two lines in the
  body, both counted in `Content-Length`). Firmware from 1.2 on appends `?v=2` (or
  `&v=2`); firmware from 1.6 asks for `?v=3`. Every agent release caps `?v=` at its newest
  protocol, so an old agent answers `?v=3` with a stat-only v2 line; every firmware from
  1.2 still accepts that line even without the optional second line.

Per-core values share one token because ESP-IDF's console splits a line into at most 31
arguments, and a token per core would run out on bigger machines. The `dash` line stays
well under the 256-byte console limit (max model 48 chars, numeric fields bounded).

## USB transport

Most boards enumerate as an Espressif USB-Serial/JTAG device, **VID:PID `303a:1001`**
(`/dev/ttyACM*` on Linux, `/dev/cu.usbmodem*` on macOS). A board whose USB port is a
USB-UART bridge enumerates as the bridge: CH340 `1a86:7523`, CH343 `1a86:55d3`, CH9102
`1a86:55d4` or CP210x `10c4:ea60` (`/dev/ttyUSB*`, `/dev/cu.usbserial-*`), with its
console on UART0. Hosts open every port at **115200** baud: a bridge needs it, and USB
CDC ignores it. On a bridge that doesn't answer at 115200 they ask again at 921600, the
rate 1.3.0 used, so an older board is still found and can be upgraded.

Hosts look at native ports first: the tools and the installer consider bridges only when
no native port is attached, and the agent tries native ports before bridges.

Nothing in a device's USB descriptors tells a display from another Espressif board or
another serial adapter: a host has to open the port and ask (the handshake below). So that
the agent doesn't do that to whatever is plugged into the Spark, `install.sh
--only-this-display` saves what identifies the display it has seen answer, in
`/etc/sparkesp32/display.env`: its USB IDs
and serial number (`303a:1001:<the chip's MAC>`), or for a bridge without a serial number
(the CH340) the USB socket it's in (`1a86:7523@1-2.3:1.0`). With a display saved, the agent
opens that device and no other; `/healthz` lists the ones it leaves alone under
`"ignoring"`. A display moved to the Spark from elsewhere, a replacement, or a CH340 board
moved to another socket needs `sudo ./install.sh --only-this-display` once. `--any-display` forgets the saved
one.

With no display saved, the agent asks each Espressif or bridge device once when it's
plugged in (and when the agent starts). One that doesn't answer is left alone until it's
replugged (a new device node, even at the same path), since it may be some other gadget.
The saved display, or the one `--port` names, is asked again every 5 minutes.

Hosts open a port with an advisory lock (`flock`). That keeps them out of a port another
program has locked the same way, and out of each other's way; it doesn't show that a
program has the port open without locking it.

The agent writes one `stat` line per second, terminated by `\n`. A protocol v3 board also
gets the optional `dash` line immediately after it (`stat ...\ndash ...\n`, each line under
256 bytes); an old (`proto<=2`) board never gets the second line. The board replies
`OK stat` or `ERR stat <field>`, and `OK dash` or `ERR dash <field>` for the dash line.
The console echoes input, and the agent discards everything it reads back.

Before writing anything, a host must confirm it's talking to SparkESP32 firmware. Send
`status` and look for a line starting `fw=sparkesp32` before `STATUS-END`:

```
STATUS-BEGIN
fw=sparkesp32 version=1.6.0 idf=v5.5.6 board=waveshare-esp32c6-amoled-2.16 proto=3
name='Lab Spark' rot=cw
heap_free=81160 min=72272
stack_free repl=6344 net=7428 tick=4852
valid=1 age_ms=412 src=usb host=spark-1a2b cpu=6 gpu=91 mem=46328/130661MB temp=60 power_dw=410 cores=20 gpu_mhz=2405 gpu_stuck=0
dash valid=1 age_ms=412 state=ok model=org/model decode_x10=421 prefill_x10=12346 slots=1/4 running=1 waiting=0 kv=35
screen=online reason='via USB'
wifi configured=1 connected=1 url=1
STATUS-END
```

`board=` is the board's directory under `firmware/boards/`. The installer uses it to
pick the firmware to flash. Firmware from before boards (and factory firmware) has no
`board=`: the installer then asks the chip with esptool, and when more than one board
uses that chip it asks for `--board`.

**Ask more than once.** The serial port appears the moment the board is plugged in or
reset, about 2 s before its console is running, and the console's terminal probe (IDF's
`linenoiseProbe`) then discards everything typed in its first 0.5 s. A single `status`
sent to a board that's still booting just vanishes. Resend it every second or two until it
answers; the agent and `tools/sparklink.py` keep trying for 10 s.

A sample over USB counts as fresh for 3 s. While it's fresh, the board skips its Wi-Fi poll.

**Keep every console line under 256 bytes.** ESP-IDF's console line editor (linenoise,
in the "dumb terminal" mode a program talking to it gets) reads into a 256-byte buffer.
A line that fills it isn't terminated, and the rest of it is read as a second
command. That's an upstream limitation. The agent stays under it by sending at most 32
per-core values (all the heatmap shows), which bounds a v2 `stat` line at 245 bytes
(`tests/test_agent.py` checks the worst case).

## HTTP transport

The agent serves, on port 8787 by default:

| Request | Response |
|---|---|
| `GET /stat` | `200`, `text/plain`, the v1 line + `\n`, with `Content-Length`. `503 stale` if the sampler hasn't produced a line in 5 s. |
| `GET /stat?v=2` | the same, with the v2 line (unchanged) |
| `GET /stat?v=3` | the v2 line + `\n`, followed by the optional `dash` line + `\n`; `Content-Length` covers the whole body. An agent without a sparkDash line answers stat-only. |
| `GET /healthz` | `200`, JSON: version, sample age, display connection, each value broken out, and where the readings come from (`source`: `own`, `sparkline` or `sparkdash`). When sparkDash is configured it includes `sparkdash`: `{url, state, error}`. Asked from another machine, `display`, `sparkline` and `sparkdash` hold only their `state`, and `gpu_error` is left out: the serial port's path, Sparkline's/sparkDash's URLs and error texts are for the Spark itself (`curl localhost:8787/healthz`). Tokens are never included. |
| anything else | `404` |

The board polls `GET /stat` once a second with a 2.5 s timeout. It needs status 200, a
`Content-Length`, and the full body. Plain `http://` only, LAN only: the payload is
read-only machine vitals, and the installed service answers only this host and the local
subnet (`install.sh --lan` for another), as does the installer's ufw rule. The agent serves
at most 16 requests at once and hangs up on one more.

`GET /healthz`'s `sparkdash.state` is `ok` (usable LLM metrics), `err` (sparkDash answered
but no usable LLM endpoint), `off` (not running / unreachable / disabled), `auth-required`
(token missing or rejected) or `error` (HTTP/parse error). The local `error` string and
`url` are stripped for remote clients; the token never appears anywhere.

## Console commands

The rest of the console, used by `tools/provision.py` and `tools/devctl.py`. Every
command's reply ends with a line starting `OK` or `ERR`, or with an `*-END` marker for
multi-line output. A multi-line command that can't run says `ERR ...` instead and stops
there (`shot` answers `ERR lock` when the UI is busy, and ends in
`ERR shot usb write timed out` instead of `SHOT-END` if the host stops reading mid-dump).

| Command | Reply ends with | |
|---|---|---|
| `stat …` | `OK stat` / `ERR stat <field>` | one sample |
| `dash …` | `OK dash` / `ERR dash <field>` | optional sparkDash model/inference line (v3); `dash off - - - - - - - -` clears it |
| `name "<text>"` | `OK name` | fixed header title, ≤24 printable ASCII, saved; `name ""` = use the feed's `host` |
| `rot [none\|ccw\|cw]` | `OK rot [<current>]` | rotation; saved. `ERR rot <r> not supported on this board` for a rotation the board's layout can't show |
| `wifi [show]` | `NET-END` | config + link + poll counters (never the password) |
| `wifi ssids "<a,b>"` | `OK wifi ssids` | ≤4 SSIDs, each 1–32 bytes, tried in order |
| `wifi pass "<pw>"` | `OK wifi pass` | 8–63 chars, or `""` for an open network; dropped from console history |
| `wifi url "<url>"` | `OK wifi url` | `http://host[:port]/stat`, ≤127 chars |
| `wifi scan` | `SCAN-END` | visible 2.4 GHz networks |
| `wifi clear` | `OK wifi clear` | forget SSIDs, password, URL |
| `status` | `STATUS-END` | see above; line 1 is the handshake |
| `demo [load]` | `OK demo <n>` | synthetic stat + dash sample, for bench QA |
| `shot` | `SHOT-END` | CRC'd base64 RGB565 framebuffer dump (`devctl.py shot` reassembles it) |

Arguments with spaces or quotes use the console's quoting: wrap the argument in `"…"`,
and escape `\"` and `\\` inside it.
