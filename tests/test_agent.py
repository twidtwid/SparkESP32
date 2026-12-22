#!/usr/bin/env python3
"""Host tests for the agent and the serial tools. Stdlib only: pyserial is
stubbed when it isn't installed, so `make check` runs anywhere.

    python3 tests/test_agent.py
"""
import base64
import json
import os
import re
import socket
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
import zlib

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "agent"), os.path.join(ROOT, "tools")]

try:
    import serial  # noqa: F401
except ImportError:                       # minimal stand-in so the modules import
    fake = types.ModuleType("serial")
    fake.SerialException = OSError

    def _no_port(*a, **k):
        raise OSError("no such port")
    fake.Serial = _no_port
    fake.tools = types.ModuleType("serial.tools")
    fake.tools.list_ports = types.ModuleType("serial.tools.list_ports")
    fake.tools.list_ports.comports = lambda: []
    sys.modules.update({"serial": fake, "serial.tools": fake.tools,
                        "serial.tools.list_ports": fake.tools.list_ports})

import devctl  # noqa: E402
import sparkesp32_agent as agent  # noqa: E402
import sparklink  # noqa: E402


# ------------------------------------------------------------------ agent

class FakeGpu:
    def __init__(self, values=(91, 60, 410, 2405, 0), state="streaming"):
        self.values, self.state, self.error, self.started = values, state, None, False

    def ensure_started(self):
        self.started = True

    def latest(self):
        return self.values


class SamplerTest(unittest.TestCase):
    def make(self, gpu, times, mem=(46328, 130661), sparkline=None, sparkdash=None):
        seq = iter(times)
        orig = agent.read_cpu_times, agent.read_mem_mb
        agent.read_cpu_times = lambda: next(seq)
        agent.read_mem_mb = lambda: mem
        self.addCleanup(lambda: (setattr(agent, "read_cpu_times", orig[0]),
                                 setattr(agent, "read_mem_mb", orig[1])))
        return agent.Sampler(gpu, sparkline, sparkdash)

    def test_line_is_protocol_v2(self):
        # aggregate + 3 cores: (idle, total) pairs, 1 s apart
        s = self.make(FakeGpu(), [
            [(100, 200), (10, 50), (10, 50), (10, 50)],
            [(150, 300), (60, 100), (35, 100), (10, 100)],
        ])
        s.tick()
        line, at, sample = s.latest()
        # one loaded reading at 2405 MHz: too soon to call the clock either way, so "-"
        host = agent.short_hostname()
        self.assertEqual(line, f"stat 50 91 46328 130661 60 410 0,50,100 {host} 2405 -")
        self.assertEqual(len(line.split()), 11)
        self.assertEqual((sample["power_w"], sample["gpu_mhz"], sample["gpu_clock_events"],
                          sample["gpu_clock_stuck"]), (41.0, 2405, 0, None))
        self.assertGreater(at, 0)

    def test_v1_line_is_the_v2_line_without_the_clock(self):
        v2 = "stat 50 91 46328 130661 60 410 0,50,100 spark-1a2b 2405 0"
        self.assertEqual(agent.wire_line(v2, 1), "stat 50 91 46328 130661 60 410 0,50,100 spark-1a2b")
        self.assertEqual(agent.wire_line(v2, 2), v2)
        self.assertEqual(agent.wire_line(v2, 3), v2)

    def test_a_stuck_clock_goes_out_as_1(self):
        times = [[(0, 100 * i)] * 2 for i in range(12)]
        s = self.make(FakeGpu((96, 45, 165, 663, 0)), times)
        for _ in range(agent.STUCK_AFTER - 1):
            s.tick()
        self.assertTrue(s.latest()[0].endswith(" 663 -"))
        with self.assertLogs("sparkesp32", "WARNING") as logs:
            s.tick()
        line, _, sample = s.latest()
        self.assertTrue(line.endswith(" 663 1"), line)
        self.assertIs(sample["gpu_clock_stuck"], True)
        self.assertIn("stuck", logs.output[0])

    def test_a_clock_the_firmware_would_reject_is_unknown(self):
        for mhz in (-1, agent.MHZ_MAX + 1):
            s = self.make(FakeGpu((10, 45, 165, mhz, 0)), [[(0, 0)] * 2, [(0, 100)] * 2])
            s.tick()
            self.assertTrue(s.latest()[0].endswith(" - -"), mhz)

    def test_unknown_gpu_fields_are_dashes(self):
        s = self.make(FakeGpu(agent.UNKNOWN_GPU, "nvidia-smi unavailable"),
                      [[(0, 0), (0, 0)], [(0, 100), (50, 100)]])
        s.tick()
        self.assertEqual(s.latest()[0], "stat 100 - 46328 130661 - - 50 " + agent.short_hostname() + " - -")

    def test_big_machine_line_fits_the_console_buffer(self):
        # 144 cores, every value 3 digits, a 63-char hostname: worst case
        n = 144
        s = self.make(FakeGpu((100, 150, 100000, agent.MHZ_MAX, 0)),
                      [[(0, 0)] * (n + 1), [(0, 100)] * (n + 1)], mem=(2**31 - 1, 2**31 - 1))
        s.host = "h" * 63
        s.tick()
        line = s.latest()[0]
        self.assertEqual(len(line.split()[7].split(",")), agent.MAX_CORES)
        self.assertLess(len(line) + 1, 256)       # + "\n"; firmware console buffer is 256

    def test_core_count_change_compares_only_matching_cores(self):
        s = self.make(FakeGpu(), [[(0, 0), (0, 0), (0, 0)], [(0, 100), (0, 100)]])
        s.tick()
        self.assertEqual(s.latest()[0].split()[7], "100")

    def test_hostname_is_wire_safe(self):
        orig = agent.socket.gethostname
        self.addCleanup(setattr, agent.socket, "gethostname", orig)
        for raw, want in [("spark-1a2b", "spark-1a2b"), ("spark-1a2b.lan", "spark-1a2b"),
                          ("my_box", "my_box"), ("caf\u00e9", "-"), ("", "-"), ("x" * 64, "-")]:
            agent.socket.gethostname = lambda raw=raw: raw
            self.assertEqual(agent.short_hostname(), want, raw)

    def test_sparkline_values_replace_our_own(self):
        class Up:
            def read(self):
                return dict(cpu=7, gpu=33, mem_used_mb=99646, mem_total_mb=130661, temp_c=36,
                            power_dw=107, gpu_mhz=2405, gpu_events=0, cores=[1, 2, 3])

            def health(self):
                return {"url": "http://x:9750", "state": "ok", "error": None}
        gpu = FakeGpu()
        s = self.make(gpu, [[(0, 0), (0, 0)], [(0, 100), (0, 100)]])
        s.sparkline = Up()
        s.tick()
        line, _, sample = s.latest()
        self.assertEqual(line, "stat 7 33 99646 130661 36 107 1,2,3 " + agent.short_hostname() + " 2405 -")
        self.assertEqual((sample["source"], sample["sparkline"]["state"]), ("sparkline", "ok"))
        self.assertFalse(gpu.started)              # no nvidia-smi while Sparkline answers

    def test_sparkline_failure_falls_back_to_our_own(self):
        class Down:
            def read(self):
                return None

            def health(self):
                return {"url": "http://x:9750", "state": "error", "error": "HTTP 401"}
        gpu = FakeGpu()
        s = self.make(gpu, [[(0, 0), (0, 0)], [(0, 100), (50, 100)]])
        s.sparkline = Down()
        s.tick()
        line, _, sample = s.latest()
        self.assertEqual(line, "stat 100 91 46328 130661 60 410 50 " + agent.short_hostname() + " 2405 -")
        self.assertEqual(sample["source"], "own")
        self.assertTrue(gpu.started)

    def test_sparkline_failure_uses_sparkdash_vitals_fallback(self):
        class Down:
            def read(self):
                return None

            def health(self):
                return {"url": "http://x:9750", "state": "error", "error": "HTTP 401"}

        class Fallback:
            def start(self):
                pass

            def latest_line(self):
                return ("dash ok 421 12346 1 0 1 4 35 org/model", time.monotonic())

            def read_vitals(self):
                return dict(cpu=17, gpu=42, mem_used_mb=52429, mem_total_mb=130661, temp_c=57,
                            power_dw=825, cores=[], gpu_mhz=None, gpu_events=None)

            def health(self):
                return {"url": "http://127.0.0.1:5555", "state": "ok", "error": None}

        gpu = FakeGpu()
        s = self.make(gpu, [[(0, 0), (0, 0)], [(0, 100), (50, 100)]],
                      sparkline=Down(), sparkdash=Fallback())
        s.tick()
        line, _, sample = s.latest()
        # Own per-core and clock readings survive when sparkDash has no cores/clock fields.
        self.assertEqual(line, "stat 17 42 52429 130661 57 825 50 "
                               + agent.short_hostname() + " 2405 -")
        self.assertEqual(sample["source"], "sparkdash")
        self.assertEqual(sample["sparkdash"]["state"], "ok")
        self.assertEqual(s.latest_dash()[0], "dash ok 421 12346 1 0 1 4 35 org/model")
        self.assertTrue(gpu.started)

    def test_own_vitals_reused_when_sparkdash_is_only_for_llm(self):
        class Dash:
            def start(self):
                pass

            def latest_line(self):
                return ("dash ok 421 12346 1 0 1 4 35 org/model", time.monotonic())

            def read_vitals(self):
                raise AssertionError("sparkDash vitals should not replace working own sampling")

            def health(self):
                return {"url": "http://127.0.0.1:5555", "state": "ok", "error": None}
        s = self.make(FakeGpu(), [[(0, 0), (0, 0)], [(0, 100), (50, 100)]], sparkdash=Dash())
        s.tick()
        line, _, sample = s.latest()
        self.assertEqual(sample["source"], "own")
        self.assertTrue(line.startswith("stat 100 91 46328 130661 60 410 50 "))
        self.assertEqual(s.latest_dash()[0], "dash ok 421 12346 1 0 1 4 35 org/model")

    def test_own_gpu_failure_uses_sparkdash_vitals_fallback(self):
        class Dash:
            def start(self):
                pass

            def latest_line(self):
                return (agent.DASH_OFF_LINE, time.monotonic())

            def read_vitals(self):
                return dict(cpu=17, gpu=42, mem_used_mb=52429, mem_total_mb=130661, temp_c=57,
                            power_dw=825, cores=[], gpu_mhz=None, gpu_events=None)

            def health(self):
                return {"url": "http://127.0.0.1:5555", "state": "off", "error": None}
        s = self.make(FakeGpu(agent.UNKNOWN_GPU), [[(0, 0), (0, 0)], [(0, 100), (50, 100)]],
                      sparkdash=Dash())
        s.tick()
        line, _, sample = s.latest()
        self.assertEqual(line, "stat 17 42 52429 130661 57 825 50 "
                               + agent.short_hostname() + " - -")
        self.assertEqual(sample["source"], "sparkdash")

    def test_partial_sparkdash_fallback_keeps_valid_local_readings(self):
        class Down:
            def read(self):
                return None

            def health(self):
                return {"url": "http://x:9750", "state": "error", "error": "HTTP 503"}

        class Partial:
            def start(self):
                pass

            def latest_line(self):
                return ("dash err - - - - - - - -", time.monotonic())

            def read_vitals(self):
                return dict(cpu=None, gpu=42, mem_used_mb=None, mem_total_mb=None, temp_c=57,
                            power_dw=None, cores=[], gpu_mhz=None, gpu_events=None)

            def health(self):
                return {"url": "http://127.0.0.1:5555", "state": "err",
                        "error": "no usable LLM metrics"}

        s = self.make(FakeGpu((99, 61, 410, 2405, 0)), [[(0, 0), (0, 0)], [(0, 100), (50, 100)]],
                      sparkline=Down(), sparkdash=Partial())
        s.tick()
        line, _, sample = s.latest()
        # Local CPU, RAM, cores, power and clock stay; only gpu/temp come from sparkDash.
        self.assertEqual(line, "stat 100 42 46328 130661 57 410 50 "
                               + agent.short_hostname() + " 2405 -")
        self.assertEqual(sample["source"], "sparkdash")

    def test_empty_sparkdash_fallback_never_blanks_working_local_vitals(self):
        class Down:
            def read(self):
                return None

            def health(self):
                return {"url": "http://x:9750", "state": "error", "error": "HTTP 503"}

        class Empty:
            def start(self):
                pass

            def latest_line(self):
                return ("dash err - - - - - - - -", time.monotonic())

            def read_vitals(self):
                return None

            def health(self):
                return {"url": "http://127.0.0.1:5555", "state": "err",
                        "error": "no usable LLM metrics"}

        s = self.make(FakeGpu((99, 61, 410, 2405, 0)), [[(0, 0), (0, 0)], [(0, 100), (50, 100)]],
                      sparkline=Down(), sparkdash=Empty())
        s.tick()
        line, _, sample = s.latest()
        self.assertEqual(line, "stat 100 99 46328 130661 61 410 50 "
                               + agent.short_hostname() + " 2405 -")
        self.assertEqual(sample["source"], "own")

    def test_pct_clamps_and_handles_no_progress(self):
        self.assertEqual(agent.pct((5, 10), (5, 10)), 0)
        self.assertEqual(agent.pct((0, 0), (0, 100)), 100)
        self.assertEqual(agent.pct((0, 0), (100, 100)), 0)
        self.assertEqual(agent.pct((0, 0), (200, 100)), 0)    # bogus counters: clamp

    def test_gpu_reader_parses_nvidia_smi_fields(self):
        self.assertEqual(agent.GpuReader._num(" 42 "), 42)
        self.assertEqual(agent.GpuReader._num("10.6", 10), 106)
        self.assertIsNone(agent.GpuReader._num("[N/A]"))
        self.assertEqual(agent.GpuReader._mask(" 0x0000000000000000"), 0)
        self.assertEqual(agent.GpuReader._mask("0x0000000000000044"), 0x44)
        self.assertIsNone(agent.GpuReader._mask("[N/A]"))

    def test_gpu_reader_goes_stale(self):
        g = agent.GpuReader(threading.Event())
        g.reading = ((1, 2, 3, 4, 5), time.monotonic())
        self.assertEqual(g.latest(), (1, 2, 3, 4, 5))
        g.reading = ((1, 2, 3, 4, 5), time.monotonic() - agent.GPU_STALE_S - 1)
        self.assertEqual(g.latest(), (None, None, None, None, None))


class GpuReaderLifecycleTest(unittest.TestCase):
    """The real reader against stand-in nvidia-smi children."""

    def watch(self, argv, done, timeout=6.0):
        """Run a GpuReader on `argv` until done(states seen, in order) or timeout."""
        saved = agent.NVSMI, agent.GPU_STALL_S
        agent.NVSMI, agent.GPU_STALL_S = argv, 0.5
        stop, seen = threading.Event(), []
        g = agent.GpuReader(stop)
        g.start()
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline and not done(seen):
                if not seen or seen[-1] != g.state:
                    seen.append(g.state)
                time.sleep(0.01)
            return g, seen
        finally:
            stop.set()
            g.join(3)
            agent.NVSMI, agent.GPU_STALL_S = saved

    @staticmethod
    def child(code):
        return [sys.executable, "-c", code]

    def test_a_hung_nvidia_smi_is_killed_and_respawned(self):
        hangs = self.child("import time; print('7, 41, 10.6, 2405, 0x0000000000000000', flush=True); "
                           "time.sleep(60)")

        def respawned(seen):
            return "stalled" in seen and "streaming" in seen[seen.index("stalled"):]
        g, seen = self.watch(hangs, respawned)
        self.assertTrue(respawned(seen), seen)
        self.assertEqual(g.reading[0], (7, 41, 106, 2405, 0))

    def test_an_exit_is_reported_with_its_stderr(self):
        g, seen = self.watch(self.child("import sys; print('boom', file=sys.stderr); sys.exit(3)"),
                             lambda seen: "exited" in seen)
        self.assertIn("exited", seen)
        self.assertEqual(g.error, "exit 3: boom")

    def test_a_missing_nvidia_smi_is_unavailable(self):
        g, seen = self.watch(["/nonexistent/nvidia-smi"], lambda seen: "unavailable" in seen)
        self.assertIn("unavailable", seen)
        self.assertIn("nvidia-smi", g.error)


class HttpTest(unittest.TestCase):
    def setUp(self):
        self.sampler = agent.Sampler.__new__(agent.Sampler)
        self.sampler.snap = ("stat 1 2 3 4 5 6 7 h 2405 0", time.monotonic(), {"cpu": 1})
        self.sampler.display = "not connected"
        self.httpd = agent.Server(("127.0.0.1", 0), agent.make_handler(self.sampler))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()

    def get(self, path):
        try:
            with urllib.request.urlopen(self.base + path, timeout=3) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode(), e.headers

    def test_stat(self):
        code, body, headers = self.get("/stat")
        self.assertEqual((code, body), (200, "stat 1 2 3 4 5 6 7 h\n"))     # v1, for older displays
        self.assertEqual(headers["Content-Length"], str(len(body)))   # firmware requires it

    def test_stat_v2_on_request(self):
        for query, want in [("?v=2", "stat 1 2 3 4 5 6 7 h 2405 0\n"),
                            ("?v=3", "stat 1 2 3 4 5 6 7 h 2405 0\n"),      # newer than us: our newest
                            ("?x=1&v=2", "stat 1 2 3 4 5 6 7 h 2405 0\n"),
                            ("?v=1", "stat 1 2 3 4 5 6 7 h\n"),
                            ("?v=two", "stat 1 2 3 4 5 6 7 h\n"),
                            ("?v=%C2%B2", "stat 1 2 3 4 5 6 7 h\n"),    # a digit to isdigit(), not to int()
                            ("?v=" + "9" * 5000, "stat 1 2 3 4 5 6 7 h 2405 0\n"),   # past int()'s limit
                            ("?", "stat 1 2 3 4 5 6 7 h\n")]:
            with self.subTest(query=query):
                self.assertEqual(self.get("/stat" + query)[:2], (200, want))

    def test_stale_is_503(self):
        line, at, sample = self.sampler.snap
        self.sampler.snap = (line, at - agent.STALE_S - 1, sample)
        self.assertEqual(self.get("/stat")[0], 503)

    def test_healthz_json(self):
        code, body, _ = self.get("/healthz")
        h = json.loads(body)
        self.assertEqual((code, h["version"], h["display"], h["cpu"]),
                         (200, agent.__version__, "not connected", 1))

    def test_healthz_keeps_the_details_from_other_machines(self):
        line, at, _ = self.sampler.snap
        self.sampler.display = {"state": "streaming", "port": "/dev/ttyACM0", "proto": 2}
        self.sampler.snap = (line, at, {"cpu": 1, "gpu_error": "exit 9: driver gone", "sparkline": {
            "url": "http://auto:9750", "state": "error", "error": "HTTP 401"}})
        here = json.loads(self.get("/healthz")[1])                   # on the Spark itself: everything
        self.assertEqual((here["display"]["port"], here["sparkline"]["url"], here["gpu_error"]),
                         ("/dev/ttyACM0", "http://auto:9750", "exit 9: driver gone"))

        class FromTheLan(self.httpd.RequestHandlerClass):
            def setup(self):
                super().setup()
                self.client_address = ("192.168.1.77", 50000)
        self.httpd.RequestHandlerClass = FromTheLan
        code, body, _ = self.get("/healthz")
        there = json.loads(body)
        self.assertEqual((code, there["cpu"], there["display"], there["sparkline"]),
                         (200, 1, {"state": "streaming"}, {"state": "error"}))
        for detail in ("ttyACM0", "9750", "401", "driver gone"):
            self.assertNotIn(detail, body)

    def test_idle_clients_dont_pile_up(self):
        addr = self.httpd.server_address
        idle = [socket.create_connection(addr) for _ in range(agent.MAX_CLIENTS)]   # connect, say nothing
        with self.assertRaises(OSError):            # one more than the limit is hung up on
            self.get("/stat")
        for s in idle:
            s.close()
        deadline = time.monotonic() + 5
        while True:                                 # and the places come back as they leave
            try:
                code = self.get("/stat")[0]
                break
            except OSError:
                if time.monotonic() > deadline:
                    raise
                time.sleep(0.05)
        self.assertEqual(code, 200)

    def test_unknown_path_404(self):
        self.assertEqual(self.get("/nope")[0], 404)


class ClockWatchTest(unittest.TestCase):
    """The GB10 stuck-clock detector, fed one (util %, SM MHz, event mask) reading a second."""

    STUCK, HEALTHY, IDLE = (96, 663, 0), (96, 2405, 0x4), (0, 2405, 0x1)

    def feed(self, w, reading, n=1):
        for _ in range(n):
            got = w.update(*reading)
        return got

    def test_unknown_until_there_is_load(self):
        w = agent.ClockWatch()
        self.assertIsNone(self.feed(w, self.IDLE, 100))
        self.assertIsNone(self.feed(w, (None, 663, 0), 100))        # no utilization reading
        self.assertIsNone(self.feed(w, (96, None, 0), 100))         # no clock reading

    def test_sustained_low_clock_under_load_is_stuck(self):
        w = agent.ClockWatch()
        self.assertIsNone(self.feed(w, self.STUCK, agent.STUCK_AFTER - 1))
        with self.assertLogs("sparkesp32", "WARNING"):
            self.assertIs(self.feed(w, self.STUCK), True)

    def test_a_bursty_workload_adds_up_across_idle_gaps(self):
        w = agent.ClockWatch()
        for _ in range(agent.STUCK_AFTER - 1):
            self.feed(w, self.STUCK)
            self.feed(w, self.IDLE, 3)
        with self.assertLogs("sparkesp32", "WARNING"):
            self.assertIs(self.feed(w, self.STUCK), True)

    def test_an_event_reason_explains_a_low_clock(self):
        for mask in (0x2, 0x4, 0x8, 0x20, 0x40, 0x80):               # app clocks, power cap, slowdowns
            with self.subTest(mask=hex(mask)):
                w = agent.ClockWatch()
                self.assertIsNone(self.feed(w, (96, 663, mask), 3 * agent.STUCK_AFTER))
        w = agent.ClockWatch()                                       # idle alone explains nothing,
        with self.assertLogs("sparkesp32", "WARNING"):               # and no mask counts as no reason
            self.assertIs(self.feed(w, (96, 663, 0x1), agent.STUCK_AFTER), True)
        w = agent.ClockWatch()
        with self.assertLogs("sparkesp32", "WARNING"):
            self.assertIs(self.feed(w, (96, 663, None), agent.STUCK_AFTER), True)

    def test_an_explained_or_middling_reading_restarts_the_count(self):
        for between in ((96, 663, 0x40), (96, 1200, 0)):
            with self.subTest(between=between):
                w = agent.ClockWatch()
                self.feed(w, self.STUCK, agent.STUCK_AFTER - 1)
                self.feed(w, between)
                self.assertIsNone(self.feed(w, self.STUCK, agent.STUCK_AFTER - 1))

    def test_stuck_holds_through_idle_and_clears_on_a_healthy_clock(self):
        w = agent.ClockWatch()
        with self.assertLogs("sparkesp32", "WARNING"):
            self.feed(w, self.STUCK, agent.STUCK_AFTER)
        self.assertIs(self.feed(w, self.IDLE, 3600), True)           # idle clocks prove nothing
        self.assertIs(self.feed(w, self.HEALTHY, agent.HEALTHY_AFTER - 1), True)
        with self.assertLogs("sparkesp32", "INFO") as logs:
            self.assertIs(self.feed(w, self.HEALTHY), False)
        self.assertIn("back to normal", logs.output[0])

    def test_healthy_under_load_is_ok(self):
        w = agent.ClockWatch()
        self.assertIsNone(self.feed(w, self.HEALTHY, agent.HEALTHY_AFTER - 1))
        self.assertIs(self.feed(w, self.HEALTHY), False)
        self.assertIs(self.feed(w, (96, 1400, 0)), False)            # 1400 counts as healthy
        self.assertIs(self.feed(w, (96, 999, 0), agent.STUCK_AFTER - 1), False)


# ------------------------------------------------------------------ serial tools

class FakeSerial:
    """Echoes what's written (like the REPL in dumb mode), then replies."""

    def __init__(self, replies):
        self.replies, self.out = replies, b""

    def reset_input_buffer(self):
        self.out = b""

    def write(self, data):
        cmd = data.decode().strip()
        self.out += b"spark>" + data.replace(b"\n", b"\r\n") + self.replies(cmd).encode()

    def flush(self):
        pass

    def read(self, n):
        chunk, self.out = self.out[:n], self.out[n:]
        return chunk

    def close(self):
        pass


class BootingBoard:
    """A display whose console ignores its first `deaf` writes, like one still booting."""

    def __init__(self, deaf, fw=b"fw=sparkesp32 version=0.1.0"):
        self.deaf, self.fw, self.out, self.writes, self.sent = deaf, fw, b"", 0, b""

    def reset_input_buffer(self):
        self.out = b""

    def write(self, data):
        self.writes += 1
        self.sent += data
        if self.writes > self.deaf:
            self.out += b"STATUS-BEGIN\r\n" + self.fw + b"\r\nSTATUS-END\r\n"

    def read(self, n):
        chunk, self.out = self.out[:n], self.out[n:]
        if not chunk:
            time.sleep(0.005)
        return chunk

    @property
    def in_waiting(self):
        return len(self.out)

    def close(self):
        pass


class LegacyRateBoard(BootingBoard):
    """A 1.3.0 bridge board: its console runs at 921600, so it only answers at that rate."""

    def __init__(self, rate):
        super().__init__(deaf=0, fw=b"fw=sparkesp32 version=1.3.0 idf=v5.5.6 board=x proto=2")
        self.rate, self.baudrate = rate, None

    def write(self, data):
        self.sent += data
        if self.baudrate == self.rate:
            self.out += b"STATUS-BEGIN\r\n" + self.fw + b"\r\nSTATUS-END\r\n"


class AgentHandshakeTest(unittest.TestCase):
    def test_asks_again_while_the_board_boots(self):
        board = BootingBoard(deaf=3)
        self.assertEqual(agent.handshake(board, timeout=2, every=0.05), 1)
        self.assertEqual(board.writes, 4)

    def test_reads_the_boards_protocol(self):
        for fw, want in [(b"fw=sparkesp32 version=1.1.0 idf=v5.5.6 board=x", 1),      # before v2
                         (b"fw=sparkesp32 version=1.2.0 idf=v5.5.6 board=x proto=2", 2),
                         (b"fw=sparkesp32 version=1.6.0 idf=v5.5.6 board=x proto=3", 3),
                         (b"fw=sparkesp32 version=9.0.0 idf=v5.5.6 board=x proto=7", agent.PROTO)]:
            with self.subTest(fw=fw):
                self.assertEqual(agent.handshake(BootingBoard(deaf=0, fw=fw), timeout=1, every=0.05), want)

    def test_waits_for_the_whole_handshake_line(self):
        # the line arrives a few bytes per read: "proto=2" comes after "fw=sparkesp32"
        reply = ("STATUS-BEGIN\r\nfw=sparkesp32 version=1.2.0 idf=v5.5.6 board=x proto=2\r\n"
                 "STATUS-END\r\n")
        board = ChunkedSerial(lambda cmd: reply if cmd == "status" else "")
        self.assertEqual(agent.handshake(board, timeout=1, every=10), 2)

    def test_rejects_other_firmware(self):
        self.assertEqual(agent.handshake(BootingBoard(deaf=0, fw=b"fw=other"), timeout=0.3, every=0.05), 0)

    def test_rejects_a_silent_device(self):
        self.assertEqual(agent.handshake(BootingBoard(deaf=10**6), timeout=0.3, every=0.05), 0)


class ChunkedSerial(FakeSerial):
    """Hands its output over a few bytes per read, the way USB packets arrive."""

    def read(self, n):
        return super().read(min(n, 5))


def streaming_to(board):
    """serial_loop is streaming and has sent `board` a sample"""
    return lambda d: d["state"] == "streaming" and b"stat " in board.sent


class SerialLoopTest(unittest.TestCase):
    """The link states serial_loop publishes for /healthz, with stand-in ports and boards."""

    def run_loop(self, open_port, done, timeout=4.0, bridge=False, display=None, found=None, dash=None):
        """serial_loop until done(display state). The agent finds one port (a temporary file's
        path), or what found(display) returns; `display` is the id install.sh saved."""
        with tempfile.NamedTemporaryFile() as dev:     # a port path that exists, like a real node
            saved = agent.candidate_ports, agent.serial.Serial, agent.HANDSHAKE_S
            agent.candidate_ports, agent.serial.Serial, agent.HANDSHAKE_S = (
                lambda display=None: found(display) if found else [(dev.name, bridge)]), open_port, 0.3
            line = "stat 1 2 3 4 5 6 7 h 2405 0"
            sampler = types.SimpleNamespace(
                display={"state": "searching"},
                latest=lambda: (line, time.monotonic(), {}),
                latest_dash=lambda: (dash, time.monotonic()) if dash else (None, 0.0))
            stop = threading.Event()
            loop = threading.Thread(target=agent.serial_loop, args=(sampler, None, stop, display),
                                    daemon=True)
            loop.start()
            try:
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline and not done(sampler.display):
                    time.sleep(0.01)
                return sampler.display, dev.name
            finally:
                stop.set()
                loop.join(3)
                agent.candidate_ports, agent.serial.Serial, agent.HANDSHAKE_S = saved

    def test_a_display_that_answers_is_streaming(self):
        board = BootingBoard(deaf=0)
        d, port = self.run_loop(lambda *a, **k: board, streaming_to(board))
        self.assertEqual((d["state"], d["port"], d["proto"]), ("streaming", port, 1))
        self.assertGreaterEqual(d["answered_in_s"], 0)
        self.assertIn(b"stat 1 2 3 4 5 6 7 h\n", board.sent)      # v1: its firmware didn't say proto=2

    def test_a_v2_display_gets_the_clock(self):
        board = BootingBoard(deaf=0, fw=b"fw=sparkesp32 version=1.2.0 idf=v5.5.6 board=x proto=2")
        d, _ = self.run_loop(lambda *a, **k: board, streaming_to(board))
        self.assertEqual(d["proto"], 2)
        self.assertIn(b"stat 1 2 3 4 5 6 7 h 2405 0\n", board.sent)

    def test_a_v3_display_gets_stat_and_dash_lines(self):
        board = BootingBoard(deaf=0, fw=b"fw=sparkesp32 version=1.6.0 idf=v5.5.6 board=x proto=3")
        dash = "dash ok 421 12346 1 0 1 4 35 org/model"
        d, _ = self.run_loop(lambda *a, **k: board, streaming_to(board), dash=dash)
        self.assertEqual(d["proto"], 3)
        self.assertIn(b"stat 1 2 3 4 5 6 7 h 2405 0\n" + dash.encode() + b"\n", board.sent)
        self.assertLess(len(dash) + 1, 256)

    def test_a_v2_display_ignores_dash_data(self):
        board = BootingBoard(deaf=0, fw=b"fw=sparkesp32 version=1.2.0 idf=v5.5.6 board=x proto=2")
        dash = "dash ok 421 12346 1 0 1 4 35 org/model"
        d, _ = self.run_loop(lambda *a, **k: board, streaming_to(board), dash=dash)
        self.assertEqual(d["proto"], 2)
        self.assertNotIn(b"dash ", board.sent)

    def test_a_silent_device_waits_for_a_replug(self):
        # found, not named: it may be any Espressif board or gadget, so it's asked once per plug-in
        for bridge in (False, True):
            with self.subTest(bridge=bridge):
                d, port = self.run_loop(lambda *a, **k: BootingBoard(deaf=10**6),
                                        lambda d: d["state"] == "rejected", bridge=bridge)
                self.assertEqual((d["state"], d["port"], d["retry_in_s"]), ("rejected", port, None))
                json.dumps(d, allow_nan=False)         # /healthz stays valid JSON

    def test_the_saved_display_is_asked_again(self):
        # the device install.sh saw answer: silent now (mid-flash, say), so it's retried, not dropped
        d, port = self.run_loop(lambda *a, **k: BootingBoard(deaf=10**6), lambda d: d["state"] == "rejected",
                                display="303a:1001:F4:12:FA:00:00:01")
        self.assertEqual((d["state"], d["port"]), ("rejected", port))
        self.assertGreater(d["retry_in_s"], agent.REJECT_S - 10)

    def test_with_a_display_saved_no_other_device_is_opened(self):
        opened = []

        def open_port(*a, **k):
            opened.append(a)
            return BootingBoard(deaf=0)                 # it would even answer as a display
        d, _ = self.run_loop(open_port, lambda d: "ignoring" in d, display="303a:1001:F4:12:FA:00:00:01",
                             found=lambda display: [] if display else [("/dev/ttyACM7", False)])
        self.assertEqual(d, {"state": "searching", "ignoring": ["/dev/ttyACM7"]})
        self.assertEqual(opened, [])

    def test_a_display_behind_a_bridge_streams(self):
        opened = []
        board = BootingBoard(deaf=0)

        def open_port(*a, **k):
            opened.append((a[1] if len(a) > 1 else k.get("baudrate"), k.get("exclusive")))
            return board
        d, port = self.run_loop(open_port, streaming_to(board), bridge=True)
        self.assertEqual((d["state"], d["port"]), ("streaming", port))
        # the bridge's UART rate (native USB ignores it), and never a port another program holds
        self.assertEqual(opened, [(agent.BAUD, True)])

    def test_a_bridge_board_from_1_3_0_is_found_at_its_old_rate(self):
        board = LegacyRateBoard(agent.LEGACY_BAUD)

        def open_port(*a, **k):
            board.baudrate = a[1] if len(a) > 1 else k.get("baudrate")
            return board
        d, _ = self.run_loop(open_port, streaming_to(board), timeout=4.0, bridge=True)
        self.assertEqual((d["state"], d["proto"]), ("streaming", 2))
        self.assertEqual(board.baudrate, agent.LEGACY_BAUD)

    def test_a_native_port_isnt_asked_at_the_old_rate(self):
        board = LegacyRateBoard(agent.LEGACY_BAUD)

        def open_port(*a, **k):
            board.baudrate = a[1] if len(a) > 1 else k.get("baudrate")
            return board
        d, _ = self.run_loop(open_port, lambda d: d["state"] == "rejected")
        self.assertEqual(d["state"], "rejected")
        self.assertEqual(board.baudrate, agent.BAUD)

    def test_a_busy_bridge_is_left_alone(self):
        def busy(*a, **k):
            raise agent.serial.SerialException("Could not exclusively lock port")
        d, port = self.run_loop(busy, lambda d: d["state"] == "rejected", bridge=True)
        self.assertEqual((d["state"], d["port"], d["retry_in_s"]), ("rejected", port, None))

    def test_a_fast_replug_at_the_same_path_is_retried(self):
        # the rejected device is replaced at the same path between two polls: a new device node
        with tempfile.TemporaryDirectory() as tmp:
            dev = os.path.join(tmp, "ttyUSB0")
            open(dev, "w").close()
            boards = [BootingBoard(deaf=10**6), BootingBoard(deaf=0)]   # a gadget, then a display
            opened = []

            def open_port(*a, **k):
                opened.append(boards[len(opened)])
                return opened[-1]
            saved = agent.candidate_ports, agent.serial.Serial, agent.HANDSHAKE_S
            agent.candidate_ports, agent.serial.Serial, agent.HANDSHAKE_S = (
                lambda display=None: [(dev, True)]), open_port, 0.3
            sampler = types.SimpleNamespace(display={"state": "searching"},
                                            latest=lambda: ("stat 1 2 3 4 5 6 7 h", time.monotonic(), {}))
            stop = threading.Event()
            loop = threading.Thread(target=agent.serial_loop, args=(sampler, None, stop), daemon=True)
            loop.start()
            try:
                deadline = time.monotonic() + 3
                while time.monotonic() < deadline and sampler.display["state"] != "rejected":
                    time.sleep(0.01)
                self.assertEqual(sampler.display["state"], "rejected")
                os.unlink(dev)                        # unplug and replug inside one poll
                open(dev, "w").close()
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and sampler.display["state"] != "streaming":
                    time.sleep(0.01)
                self.assertEqual(sampler.display["state"], "streaming")
            finally:
                stop.set()
                loop.join(3)
                agent.candidate_ports, agent.serial.Serial, agent.HANDSHAKE_S = saved

    def test_a_port_that_wont_open_says_why(self):
        def denied(*a, **k):
            raise OSError("permission denied")
        d, _ = self.run_loop(denied, lambda d: "error" in d)
        self.assertEqual((d["state"], d["error"]), ("searching", "permission denied"))


def usb(device, vid, pid, serial_number=None, location=None):
    return types.SimpleNamespace(device=device, vid=vid, pid=pid, serial_number=serial_number,
                                 location=location)


class PortDiscoveryTest(unittest.TestCase):
    PORTS = [
        usb("/dev/ttyUSB0", 0x1A86, 0x7523, location="1-2.3:1.0"),               # CH340 bridge: no serial
        usb("/dev/ttyACM1", 0x303A, 0x1001, "F4:12:FA:00:00:01", "1-1:1.0"),     # native USB
        usb("/dev/ttyACM0", 0x303A, 0x1001, "F4:12:FA:00:00:02", "1-4:1.0"),
        usb("/dev/ttyUSB1", 0x0403, 0x6001, "A9XYZ", "1-5:1.0"),                 # FTDI: not ours
        usb("/dev/ttyS0", None, None),                                           # no USB at all
        usb("/dev/cu.usbserial-10", 0x10C4, 0xEA60, "0001", "20-2"),
        usb("/dev/tty.usbserial-10", 0x10C4, 0xEA60, "0001", "20-2"),            # its macOS twin
    ]

    def setUp(self):
        self.saved = agent.serial.tools.list_ports.comports
        agent.serial.tools.list_ports.comports = lambda: self.PORTS

    def tearDown(self):
        agent.serial.tools.list_ports.comports = self.saved

    def test_agent_puts_native_ports_first(self):
        self.assertEqual(agent.candidate_ports(), [
            ("/dev/ttyACM0", False), ("/dev/ttyACM1", False),
            ("/dev/cu.usbserial-10", True), ("/dev/tty.usbserial-10", True), ("/dev/ttyUSB0", True)])

    def test_a_saved_display_is_the_only_candidate(self):
        self.assertEqual(agent.candidate_ports("303a:1001:F4:12:FA:00:00:01"), [("/dev/ttyACM1", False)])
        self.assertEqual(agent.candidate_ports("1a86:7523@1-2.3:1.0"), [("/dev/ttyUSB0", True)])
        self.assertEqual(agent.candidate_ports("303a:1001:F4:12:FA:00:00:09"), [])     # not plugged in

    def test_a_device_is_known_by_its_serial_number_or_its_socket(self):
        ids = {p.device: agent.port_id(p) for p in self.PORTS}
        self.assertEqual(ids["/dev/ttyACM0"], "303a:1001:F4:12:FA:00:00:02")
        self.assertEqual(ids["/dev/ttyUSB0"], "1a86:7523@1-2.3:1.0")       # a CH340 has no serial number
        self.assertIsNone(ids["/dev/ttyS0"])
        self.assertIsNone(agent.port_id(usb("/dev/ttyUSB9", 0x1A86, 0x7523)))            # nothing to go by
        # the id goes into a file systemd reads as settings: a device can't put a second one there
        self.assertIsNone(agent.port_id(usb("/dev/ttyACM9", 0x303A, 0x1001, "x\nSPARKLINE_URL=http://evil")))
        for p in self.PORTS:                           # install.sh saves with the tools' rule
            self.assertEqual(sparklink.port_id(p.device), ids[p.device])

    def test_tools_take_native_ports_when_there_are_any(self):
        # an unrelated CH340/CP210x gadget must not make a native display ambiguous
        self.assertEqual(sparklink.find_ports(), ["/dev/ttyACM0", "/dev/ttyACM1"])

    def test_tools_fall_back_to_bridges_skipping_macos_tty_twins(self):
        bridges_only = [p for p in self.PORTS if (p.vid, p.pid) not in sparklink.NATIVE_IDS]
        agent.serial.tools.list_ports.comports = lambda: bridges_only
        self.assertEqual(sparklink.find_ports(), ["/dev/cu.usbserial-10", "/dev/ttyUSB0"])
        self.assertTrue(sparklink.is_bridge("/dev/ttyUSB0"))
        self.assertFalse(sparklink.is_bridge("/dev/ttyACM0"))
        self.assertFalse(sparklink.is_bridge("/dev/ttyUSB1"))

    def test_tools_reach_a_1_3_0_bridge_board_at_its_old_rate(self):
        opened = []

        class OldBoard(LegacyRateBoard):
            def flush(self):
                pass

        def open_port(port, baud, **k):
            board = OldBoard(sparklink.LEGACY_BAUD)
            board.baudrate = baud
            opened.append(baud)
            return board
        bridge_only = [types.SimpleNamespace(device="/dev/ttyUSB0", vid=0x1A86, pid=0x7523)]
        agent.serial.tools.list_ports.comports = lambda: bridge_only
        saved_serial, saved_time = sparklink.serial.Serial, sparklink.time.sleep
        sparklink.serial.Serial, sparklink.time.sleep = open_port, lambda s: None
        try:
            link = sparklink.connect(timeout=0.5)
            link.close()
        finally:
            sparklink.serial.Serial, sparklink.time.sleep = saved_serial, saved_time
        self.assertEqual(opened, [sparklink.BAUD, sparklink.LEGACY_BAUD])

    def test_an_explicit_port_is_classified_by_its_usb_id(self):
        self.assertTrue(agent.is_bridge("/dev/ttyUSB0"))
        self.assertFalse(agent.is_bridge("/dev/ttyACM0"))
        self.assertFalse(agent.is_bridge("/dev/ttyUSB1"))       # FTDI: not a bridge we know

    def test_agent_and_tools_agree(self):
        self.assertEqual((agent.NATIVE_IDS, agent.BRIDGE_IDS, agent.BAUD, agent.LEGACY_BAUD),
                         (sparklink.NATIVE_IDS, sparklink.BRIDGE_IDS, sparklink.BAUD, sparklink.LEGACY_BAUD))


def link_with(replies):
    link = sparklink.Link.__new__(sparklink.Link)
    link.port, link.ser = "/dev/fake", FakeSerial(replies)
    return link


class LinkTest(unittest.TestCase):
    def test_end_markers(self):
        def ends(cmd, line):
            return bool(re.search(sparklink.end_pattern(cmd), line, re.M))
        self.assertTrue(ends("status", "STATUS-END"))
        self.assertTrue(ends("wifi", "NET-END"))
        self.assertTrue(ends("wifi scan", "SCAN-END"))
        self.assertFalse(ends("wifi scan", "NET-END"))
        self.assertTrue(ends('wifi ssids "a"', "OK wifi ssids"))
        self.assertTrue(ends("shot", "ERR lock"))          # a multi-line reply can end early...
        self.assertFalse(ends("shot", "ERR+r0w/base64"))   # ...but a base64 row never ends it

    def test_shot_reports_the_firmwares_error_at_once(self):
        link = link_with(lambda c: "ERR lock\r\n")
        with self.assertRaises(sparklink.LinkError) as e:
            devctl.parse_shot(link.raw("shot", timeout=2))
        self.assertEqual(str(e.exception), "ERR lock")

    def test_a_damaged_base64_line_is_retried_like_a_bad_crc(self):
        data = bytes(range(16))
        crc = format(zlib.crc32(data), "08x")
        line = base64.b64encode(data).decode()
        damaged = line[:-3] + "A"
        raw = "\r\n".join(["SHOT-BEGIN 4 2 rgb565", f"AREA 0 0 3 1 16 {crc}", damaged, "SHOT-END", ""])
        with self.assertRaises(sparklink.LinkError) as e:     # not binascii.Error: shot() retries LinkErrors
            devctl.parse_shot(raw.encode())
        self.assertIn("damaged", str(e.exception))

    def test_verdict_split_across_reads_is_read_whole(self):
        link = sparklink.Link.__new__(sparklink.Link)
        link.port = "/dev/fake"
        link.ser = ChunkedSerial(lambda c: "ERR wifi pass invalid (8-63 chars)\r\n")
        self.assertEqual(link.cmd("wifi pass x"), ["ERR wifi pass invalid (8-63 chars)"])

    def test_unopenable_port_is_a_link_error(self):
        with self.assertRaises(sparklink.LinkError):
            sparklink.Link("/dev/sparkesp32-no-such-port")

    def test_the_port_is_locked_and_a_locked_one_says_who_has_it(self):
        asked = []

        def locked(*a, **k):
            asked.append(k.get("exclusive"))
            raise sparklink.serial.SerialException("Could not exclusively lock port /dev/ttyACM0")
        saved, sparklink.serial.Serial = sparklink.serial.Serial, locked
        self.addCleanup(setattr, sparklink.serial, "Serial", saved)
        with self.assertRaises(sparklink.LinkError) as e:
            sparklink.Link("/dev/ttyACM0")
        self.assertEqual(asked, [True])
        self.assertIn("systemctl stop sparkesp32", str(e.exception))

    def test_echo_and_console_footer_are_not_the_reply(self):
        link = link_with(lambda c: "ERR stat cpu\r\nCommand returned non-zero error code: 0x1 (ERROR)\r\n")
        self.assertEqual(link.cmd("stat 999 1 1 1 1 1 1"), ["ERR stat cpu"])
        with self.assertRaises(sparklink.LinkError) as e:
            link.check("stat 999 1 1 1 1 1 1")
        self.assertIn("ERR stat cpu", str(e.exception))

    def test_secret_command_keeps_only_the_verdict(self):
        link = link_with(lambda c: "I (123) wifi: hunter2-ish log noise\r\nOK wifi pass\r\n")
        lines = link.check('wifi pass "s3cret pass"', echo_safe=False)
        self.assertEqual(lines, ["OK wifi pass"])
        self.assertNotIn("s3cret", " ".join(lines))

    def test_handshake(self):
        good = link_with(lambda c: "STATUS-BEGIN\r\nfw=sparkesp32 version=0.1.0 idf=v5.5.6\r\nSTATUS-END\r\n")
        self.assertTrue(any(ln.startswith("fw=") for ln in good.handshake()))
        bad = link_with(lambda c: "STATUS-BEGIN\r\nfw=other\r\nSTATUS-END\r\n")
        with self.assertRaises(sparklink.LinkError) as e:
            bad.handshake(timeout=0.2, attempt=0.05)
        self.assertIn("not running SparkESP32", str(e.exception))

    def test_handshake_asks_again_while_the_board_boots(self):
        calls = []

        def booting(c):                    # the first two vanish, as they do mid-boot
            calls.append(c)
            return "" if len(calls) < 3 else "STATUS-BEGIN\r\nfw=sparkesp32 version=0.1.0\r\nSTATUS-END\r\n"
        self.assertTrue(link_with(booting).handshake(timeout=2, attempt=0.05))
        self.assertEqual(len(calls), 3)

    def test_handshake_gives_up_on_a_silent_port(self):
        with self.assertRaises(sparklink.LinkError) as e:
            link_with(lambda c: "").handshake(timeout=0.2, attempt=0.05)
        self.assertIn("didn't answer", str(e.exception))

    def test_board_log_lines_are_not_the_reply(self):
        link = link_with(lambda c: "configured=1 connected=0\r\n I (4378) net: joined 'x'\r\n"
                                   "E (5184) esp-tls: delayed connect error\r\nNET-END\r\n")
        self.assertEqual(link.cmd("wifi show"), ["configured=1 connected=0", "NET-END"])

    def test_unrecognized_command_is_an_error(self):
        link = link_with(lambda c: "Unrecognized command\r\n")
        self.assertEqual(link.cmd("bogus"), ["ERR unrecognized command"])

    def test_only_printable_text_reaches_the_terminal(self):
        # an SSID in a scan, or a device that isn't a display at all, can send escape sequences
        title, clear = "\x1b]0;pwned\x07", "\x1b[2J"
        link = link_with(lambda c: f"ap ssid='{title}Home{clear}Net\x9b1mX\x00' chan=6\r\nSCAN-END\r\n")
        self.assertEqual(link.cmd("wifi scan"), ["ap ssid=']0;pwnedHomeNet1mX' chan=6", "SCAN-END"])

    def test_console_quote(self):
        self.assertEqual(sparklink.console_quote('a "b" \\c'), r'"a \"b\" \\c"')


class ShotTest(unittest.TestCase):
    @staticmethod
    def dump(w, h, strips, corrupt=False):
        out = [f"SHOT-BEGIN {w} {h} rgb565"]
        for (x1, y1, x2, y2) in strips:
            n = (x2 - x1 + 1) * (y2 - y1 + 1) * 2
            data = bytes((x1 + y1 + i) & 0xFF for i in range(n))
            crc = zlib.crc32(data) ^ (1 if corrupt else 0)
            out.append(f"AREA {x1} {y1} {x2} {y2} {n} {crc:08x}")
            out += [base64.b64encode(data[i:i + 72]).decode() for i in range(0, n, 72)]
        return ("\r\n".join(out + ["SHOT-END"]) + "\r\n").encode()

    def test_reassembles_strips(self):
        w, h, fb = devctl.parse_shot(self.dump(4, 4, [(0, 0, 3, 1), (0, 2, 3, 3)]))
        self.assertEqual((w, h, len(fb)), (4, 4, 32))
        self.assertEqual(fb[16], 2)            # first byte of the second strip (x1+y1 = 2)

    def test_rejects_bad_crc_and_gaps(self):
        with self.assertRaises(sparklink.LinkError):
            devctl.parse_shot(self.dump(4, 4, [(0, 0, 3, 3)], corrupt=True))
        with self.assertRaises(sparklink.LinkError):
            devctl.parse_shot(self.dump(4, 4, [(0, 0, 3, 1)]))

    def test_rejects_a_strip_missing_whole_lines(self):
        # What 1.0.0's C6 sent now and then: whole base64 lines gone from the
        # middle of a strip, every remaining line intact.
        lines = self.dump(48, 4, [(0, 0, 47, 3)]).split(b"\r\n")
        del lines[4:6]                        # 2 of the strip's 6 lines
        with self.assertRaises(sparklink.LinkError) as e:
            devctl.parse_shot(b"\r\n".join(lines))
        self.assertIn("strip at 0,0 failed its size/CRC check", str(e.exception))

    def test_reports_the_firmwares_error_mid_dump(self):
        # The board stops a dump the host isn't reading with an ERR line in place
        # of SHOT-END: show those words, not a coverage count.
        lines = self.dump(48, 4, [(0, 0, 47, 1), (0, 2, 47, 3)]).split(b"\r\n")
        between = next(i for i, ln in enumerate(lines) if ln.startswith(b"AREA 0 2"))
        for cut in (between, between - 1):    # after a whole strip, and inside one
            raw = b"\r\n".join(lines[:cut] + [b"ERR shot usb write timed out", b""])
            with self.assertRaises(sparklink.LinkError) as e:
                devctl.parse_shot(raw)
            self.assertEqual(str(e.exception), "ERR shot usb write timed out")


# ------------------------------------------------------------------ Sparkline

FIXTURE = os.path.join(ROOT, "tests", "fixtures", "sparkline-snapshot.json")


def snapshot(**changes):
    with open(FIXTURE) as f:
        s = json.load(f)
    s["ts"] = time.time()
    s.update(changes)
    return s


class SnapshotFieldsTest(unittest.TestCase):
    def test_maps_a_real_snapshot(self):
        # recorded from a Spark next to the agent's own line: stat 0 0 99646 130661 36 107 ...
        got = agent.snapshot_fields(snapshot())
        self.assertEqual((got["cpu"], got["gpu"], got["mem_used_mb"], got["mem_total_mb"]),
                         (0, 0, 99646, 130661))
        self.assertEqual((got["temp_c"], got["power_dw"]), (36, 107))
        self.assertEqual((got["gpu_mhz"], got["gpu_events"]), (2405, 0))
        self.assertEqual(len(got["cores"]), 20)

    def test_clock_fields_are_optional(self):
        s = snapshot()
        del s["gpu"][0]["sm_mhz"], s["gpu"][0]["throttle_mask"]     # a Sparkline without them
        got = agent.snapshot_fields(s)
        self.assertEqual((got["gpu_mhz"], got["gpu_events"]), (None, None))
        s["gpu"][0].update(sm_mhz=663.4, throttle_mask="0x0")        # a mask that isn't a number
        got = agent.snapshot_fields(s)
        self.assertEqual((got["gpu_mhz"], got["gpu_events"]), (663, None))

    def test_clamps_and_unknowns(self):
        s = snapshot()
        s["cpu"]["util"], s["cpu"]["per_core"][0] = 100.4, -0.2
        s["gpu"][0].update(util=None, temp_c=None, power_w=None, sm_mhz=None)
        got = agent.snapshot_fields(s)
        self.assertEqual((got["cpu"], got["cores"][0]), (100, 0))
        self.assertEqual((got["gpu"], got["temp_c"], got["power_dw"], got["gpu_mhz"]), (None,) * 4)
        self.assertEqual(agent.snapshot_fields(snapshot(gpu=[]))["gpu"], None)   # no GPU at all

    def test_rejects_what_it_doesnt_recognize(self):
        for bad in ({"cpu": {}}, snapshot(mem=None), snapshot(gpu="oops"), snapshot(cpu={"util": "x"})):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises((KeyError, TypeError, AttributeError)):
                agent.snapshot_fields(bad)


class SparklineSourceTest(unittest.TestCase):
    """SparklineSource against a stand-in Sparkline agent on 127.0.0.1."""

    TOKEN = "t" * 43

    def serve(self, status=200, body=None, location=None):
        test, seen = self, []

        class Handler(agent.BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization")))
                data = (json.dumps(snapshot()) if body is None else body).encode()
                self.send_response(status)
                if location:
                    self.send_header("Location", location)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass
        httpd = agent.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        test.addCleanup(httpd.server_close)
        test.addCleanup(httpd.shutdown)
        return f"http://127.0.0.1:{httpd.server_port}", seen

    def swap(self, name, value):
        self.addCleanup(setattr, agent, name, getattr(agent, name))
        setattr(agent, name, value)

    def test_reads_with_the_bearer_token(self):
        url, seen = self.serve()
        src = agent.SparklineSource(url, self.TOKEN)
        self.assertEqual(src.read()["mem_total_mb"], 130661)
        self.assertEqual(seen, [("/api/v1/snapshot", "Bearer " + self.TOKEN)])
        self.assertEqual(src.health(), {"url": url, "state": "ok", "error": None})

    def test_token_rejected(self):
        url, _ = self.serve(status=401, body='{"detail": "Missing or invalid bearer token"}')
        src = agent.SparklineSource(url, self.TOKEN)
        self.assertIsNone(src.read())
        self.assertIn("token rejected", src.error)
        self.assertNotIn(self.TOKEN, json.dumps(src.health()))

    def test_stale_garbled_and_unrecognized_snapshots(self):
        for body, why in [(json.dumps(snapshot(ts=time.time() - 60)), "old"),
                          ("not json", "Expecting value"),
                          (json.dumps({"ts": time.time()}), "unrecognized"),
                          (json.dumps(snapshot(gpu="oops")), "unrecognized"),
                          (json.dumps(snapshot(cpu=dict(snapshot()["cpu"], util=float("inf")))),
                           "unrecognized"),                       # 1e999 in JSON: round() overflows
                          ("x" * 70000, "over 65536 bytes")]:
            with self.subTest(why=why):
                url, _ = self.serve(body=body)
                src = agent.SparklineSource(url, self.TOKEN)
                self.assertIsNone(src.read())
                self.assertIn(why, src.error)

    def test_unreachable_then_waits_before_asking_again(self):
        url, seen = self.serve()
        dead = agent.SparklineSource("http://127.0.0.1:9", self.TOKEN)     # nothing listens on 9
        self.assertIsNone(dead.read())
        self.assertEqual(dead.state, "error")
        src = agent.SparklineSource(url, self.TOKEN)
        src._retry_at = time.monotonic() + 60       # as if it had just failed
        self.assertIsNone(src.read())
        self.assertEqual(seen, [])                  # it didn't ask during the backoff

    def test_the_token_only_goes_to_this_host(self):
        url, seen = self.serve()
        self.swap("is_this_host", lambda sock: False)     # as if the address were another machine's now
        src = agent.SparklineSource(url, self.TOKEN)
        self.assertIsNone(src.read())
        self.assertEqual(seen, [])                  # connected, saw where to, and sent nothing
        self.assertIn("isn't this host", src.error)
        self.assertNotIn(self.TOKEN, json.dumps(src.health()))

    def test_this_host_is_its_own_address_or_loopback(self):
        def sock(here, peer):
            return types.SimpleNamespace(getsockname=lambda: (here, 50000), getpeername=lambda: (peer, 9750))
        self.assertTrue(agent.is_this_host(sock("192.168.1.50", "192.168.1.50")))
        self.assertTrue(agent.is_this_host(sock("127.0.0.1", "127.0.0.2")))
        self.assertTrue(agent.is_this_host(sock("::1", "::1")))
        self.assertFalse(agent.is_this_host(sock("192.168.1.50", "192.168.1.77")))   # another machine

    def test_the_token_doesnt_follow_a_redirect(self):
        elsewhere, seen_elsewhere = self.serve()
        url, seen = self.serve(status=302, body="", location=elsewhere + "/api/v1/snapshot")
        src = agent.SparklineSource(url, self.TOKEN)
        self.assertIsNone(src.read())
        self.assertEqual((len(seen), seen_elsewhere, src.error), (1, [], "HTTP 302"))

    def test_auto_is_this_hosts_default_route_address(self):
        url, seen = self.serve()
        port = url.rsplit(":", 1)[1]
        self.swap("default_route_ip", lambda: "127.0.0.1")
        src = agent.SparklineSource(f"http://auto:{port}", self.TOKEN)
        self.assertEqual(src.read()["mem_total_mb"], 130661)
        self.assertEqual(src.health()["url"], f"http://auto:{port}")     # the setting, not today's address

        def no_route():
            raise OSError(101, "Network is unreachable")
        self.swap("default_route_ip", no_route)
        src = agent.SparklineSource(f"http://auto:{port}", self.TOKEN)
        self.assertIsNone(src.read())               # no route, no Sparkline: we sample ourselves
        self.assertIn("unreachable", src.error)
        self.assertEqual(len(seen), 1)


# ------------------------------------------------------------------ sparkDash


def sparkdash_snapshot():
    return {
        "id": "spark-test",
        "name": "spark-test",
        "kind": "spark",
        "platform": "linux",
        "online": True,
        "uptime": 12345,
        "isLocal": True,
        "metrics": {
            "gpu": {
                "usage": 42,
                "temperature": 57,
                "power": {"draw": 82.5, "limit": 120, "systemDraw": 100},
                "vram": {"used": 1000, "total": 2000, "percentage": 50, "available": 1000},
                "metricAvailability": {
                    "temperature": True, "usage": True, "powerDraw": True,
                    "powerLimit": True, "vramUsed": True, "vramTotal": True,
                },
            },
            "cpu": {"usage": 17, "temperature": 48, "draw": 12, "tdp": 65},
            "ram": {"used": 0, "total": 0, "percentage": 0},
            "unifiedMemory": {
                "total": 124608, "gpuUsed": 5000, "cpuUsed": 45000, "used": 50000,
                "available": 74608, "percentage": 40, "oomRisk": "low",
                "bandwidth": {"current": 100, "peak": 400},
            },
            "llm": [{
                "port": 8888,
                "available": True,
                "measurementValid": True,
                "backend": "vllm",
                "modelId": "org/model",
                "models": ["org/model"],
                "slotsActive": 1,
                "slotsTotal": 4,
                "slots": {"total": 4, "running": 1, "waiting": 0,
                          "prefilling": False, "decoding": True, "idle": False},
                "generationTps": 42.14,
                "prefillTps": 1234.56,
                "requestsRunning": 1,
                "requestsWaiting": 0,
                "kvCacheUsage": 0.354,
            }],
            "residentModels": [],
        },
    }


class StubServer:
    """Minimal HTTP stand-in recording (path, Authorization) for every request."""

    def __init__(self, respond):
        stub = self
        self.seen = []

        class Handler(agent.BaseHTTPRequestHandler):
            def do_GET(self):
                stub.seen.append((self.path, self.headers.get("Authorization")))
                status, body = respond(self.path, self.headers)
                data = body if isinstance(body, bytes) else (
                    body.encode() if isinstance(body, str) else json.dumps(body).encode())
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        self.httpd = agent.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class SparkDashSourceTest(unittest.TestCase):
    TOKEN = "d" * 43

    def serve(self, *, token_required=False, snapshot=None, metrics_status=200, raw_body=None,
              auth_reply=None, sparks=None, delay=0.0):
        snap = sparkdash_snapshot() if snapshot is None else snapshot
        units = []

        def respond(path, headers):
            if delay:
                time.sleep(delay)
            auth = headers.get("Authorization")
            expected = "Bearer " + self.TOKEN
            if path == "/api/auth/status":
                if auth_reply is not None:
                    return 200, auth_reply
                if token_required:
                    return 200, {"tokenRequired": True, "authenticated": auth == expected}
                return 200, {"tokenRequired": False, "authenticated": True}
            if token_required and auth != expected:
                return 401, {"error": "Authentication required"}
            if path == "/api/sparks":
                return 200, {"sparks": sparks if sparks is not None else [
                    {"id": "other", "name": "other", "isLocal": False},
                    {"id": "spark-test", "name": "spark-test", "isLocal": True},
                ]}
            if path.startswith("/api/sparks/") and path.endswith("/metrics"):
                units.append(path[len("/api/sparks/"):-len("/metrics")])
                if metrics_status != 200:
                    return metrics_status, {"error": "boom"}
                return 200, raw_body if raw_body is not None else snap
            return 404, {"error": "not found"}

        server = StubServer(respond)
        server.units = units
        self.addCleanup(server.close)
        return server

    def test_reads_local_unit_and_builds_dash_line_and_vitals(self):
        srv = self.serve()
        src = agent.SparkDashSource(srv.url)
        line = src.poll()
        self.assertEqual(line, "dash ok 421 12346 1 0 1 4 35 org/model")
        self.assertEqual(len(line.split()), 10)
        self.assertEqual(src.health(), {"url": srv.url, "state": "ok", "error": None})
        self.assertEqual([p for p, _ in srv.seen], [
            "/api/auth/status", "/api/sparks", "/api/sparks/spark-test/metrics"])
        self.assertEqual(srv.units, ["spark-test"])
        self.assertEqual(src.read_vitals(), {
            "cpu": 17, "gpu": 42, "mem_used_mb": 52429, "mem_total_mb": 130661,
            "temp_c": 57, "power_dw": 825, "cores": [], "gpu_mhz": None, "gpu_events": None,
        })

    def test_polls_two_seconds_and_reuses_the_cached_line(self):
        srv = self.serve()
        src = agent.SparkDashSource(srv.url)
        src.poll()
        self.assertEqual(src.poll(), "dash ok 421 12346 1 0 1 4 35 org/model")
        self.assertEqual(len(srv.seen), 3)                 # not due again
        src._next_poll_at = 0
        src.poll()
        self.assertEqual(len(srv.seen), 5)

    def test_token_sent_to_local_sparkdash_and_never_in_health(self):
        srv = self.serve(token_required=True)
        src = agent.SparkDashSource(srv.url, self.TOKEN)
        self.assertEqual(src.poll(), "dash ok 421 12346 1 0 1 4 35 org/model")
        self.assertEqual(src.state, "ok")
        self.assertEqual(srv.seen[0], ("/api/auth/status", "Bearer " + self.TOKEN))
        self.assertTrue(all(auth == "Bearer " + self.TOKEN for _, auth in srv.seen))
        self.assertNotIn(self.TOKEN, json.dumps(src.health()))

    def test_token_only_allowed_for_true_loopback_targets(self):
        for host in ("127.0.0.1", "127.0.0.2", "[::1]", "localhost"):
            with self.subTest(host=host):
                src = agent.SparkDashSource(f"http://{host}:5555", self.TOKEN)
                self.assertTrue(agent.is_loopback_host(src.host))
        for url in ("http://192.168.1.50:5555", "http://100.78.220.3:5555",
                    "http://[fd7a:115c:a1e0::1]:5555", "http://spark-8275.tail40866c.ts.net:5555"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError) as cm:
                    agent.SparkDashSource(url, self.TOKEN)
                msg = str(cm.exception)
                self.assertIn("loopback", msg)
                self.assertNotIn(self.TOKEN, msg)
                self.assertNotIn(url, msg)

    def test_token_not_sent_when_peer_is_same_host_but_not_loopback(self):
        for peer in ("192.168.1.50", "fd7a:115c:a1e0::1"):
            with self.subTest(peer=peer):
                requests = []

                class FakeSock:
                    def __init__(self, peer):
                        self.peer = peer

                    def getpeername(self):
                        return (self.peer, 5555)

                    def getsockname(self):
                        return (self.peer, 40000)

                    def settimeout(self, timeout):
                        pass

                class FakeConn:
                    def __init__(self, host, port, timeout=None, peer=peer, seen=requests):
                        self.sock = None
                        self.peer = peer
                        self.seen = seen

                    def connect(self):
                        self.sock = FakeSock(self.peer)

                    def request(self, method, path, headers=None):
                        self.seen.append((path, headers))

                    def close(self):
                        pass

                    def getresponse(self):
                        raise AssertionError("must not query after failing the loopback peer check")

                orig = agent.http.client.HTTPConnection
                self.addCleanup(setattr, agent.http.client, "HTTPConnection", orig)
                agent.http.client.HTTPConnection = FakeConn
                src = agent.SparkDashSource("http://127.0.0.1:5555", self.TOKEN)
                self.assertEqual(src.sample_once(), agent.DASH_OFF_LINE)
                self.assertEqual(requests, [])
                self.assertEqual((src.state, src.error),
                                 ("auth-required", "token requires a loopback peer"))
                self.assertNotIn(self.TOKEN, json.dumps(src.health()))

    def test_loopback_helpers(self):
        for host in ("127.0.0.1", "127.1.2.3", "::1", "localhost"):
            self.assertTrue(agent.is_loopback_host(host), host)
        for host in ("192.168.1.50", "100.78.220.3", "fd7a:115c:a1e0::1",
                     "localhost.localdomain", "", None):
            self.assertFalse(agent.is_loopback_host(host), host)

        class Sock:
            def __init__(self, peer):
                self.peer = peer

            def getpeername(self):
                return (self.peer, 5555)

        for peer in ("127.0.0.1", "::1"):
            self.assertTrue(agent.is_loopback_peer(Sock(peer)), peer)
        for peer in ("192.168.1.50", "fd7a:115c:a1e0::1", "100.78.220.3"):
            self.assertFalse(agent.is_loopback_peer(Sock(peer)), peer)

    def test_malformed_token_never_echoed_in_logs_or_health(self):
        for bad in (self.TOKEN + "\n", "bad\r\nX-Test: " + self.TOKEN, "bad token"):
            with self.subTest(bad=repr(bad)):
                agent.rl.last.pop("sparkdash", None)
                with self.assertLogs("sparkesp32", "WARNING") as logs:
                    src = agent.SparkDashSource("http://127.0.0.1:5555", bad)
                    self.assertEqual(src.sample_once(), agent.DASH_OFF_LINE)
                self.assertEqual(src.state, "auth-required")
                self.assertIn("malformed", src.error)
                blob = json.dumps(src.health()) + "\n".join(logs.output)
                self.assertNotIn(self.TOKEN, blob)
                self.assertNotIn("bad token", blob)
                self.assertNotIn("Authorization", blob)
                self.assertNotIn("Bearer", blob)

    def test_malformed_in_place_token_never_sent_or_echoed(self):
        srv = self.serve(token_required=True)
        src = agent.SparkDashSource(srv.url, self.TOKEN)
        src._token = self.TOKEN + "\n"
        agent.rl.last.pop("sparkdash", None)
        with self.assertLogs("sparkesp32", "WARNING") as logs:
            self.assertEqual(src.sample_once(), agent.DASH_OFF_LINE)
        self.assertEqual(srv.seen, [])
        self.assertNotIn(self.TOKEN, json.dumps(src.health()) + "\n".join(logs.output))

    def test_auth_required_without_token_backs_off_quietly(self):
        srv = self.serve(token_required=True)
        src = agent.SparkDashSource(srv.url)
        self.assertEqual(src.poll(), agent.DASH_OFF_LINE)
        self.assertEqual(src.state, "auth-required")
        self.assertIn("SPARKDASH_TOKEN", src.error)
        self.assertEqual([p for p, _ in srv.seen], ["/api/auth/status"])
        self.assertGreater(src._next_poll_at, time.monotonic() + 20)

    def test_rejected_token_marks_auth_required_without_leaking(self):
        srv = self.serve(token_required=True)
        wrong = "wrong-secret-token"
        src = agent.SparkDashSource(srv.url, wrong)
        self.assertEqual(src.poll(), agent.DASH_OFF_LINE)
        self.assertEqual((src.state, src.error), ("auth-required", "token rejected"))
        self.assertEqual([p for p, _ in srv.seen], ["/api/auth/status"])
        self.assertNotIn(wrong, json.dumps(src.health()))

    def test_unusable_llm_gives_err_and_keeps_polling_every_two_seconds(self):
        snap = sparkdash_snapshot()
        snap["metrics"]["llm"] = [{"available": False},
                                  {"available": True, "measurementValid": False}]
        srv = self.serve(snapshot=snap)
        src = agent.SparkDashSource(srv.url)
        self.assertEqual(src.poll(), "dash err - - - - - - - -")
        self.assertEqual(src.state, "err")
        self.assertIn("no usable LLM", src.error)
        self.assertLess(src._next_poll_at - time.monotonic(), 5)
        src._next_poll_at = 0
        src.poll()
        self.assertEqual(len(srv.seen), 5)

    def test_chooses_the_active_llm_entry_and_sanitizes_the_model(self):
        long_model = "org/very long model name with spaces " + "x" * 60
        snap = sparkdash_snapshot()
        snap["metrics"]["llm"] = [
            {"available": True, "measurementValid": True, "modelId": "idle/model",
             "generationTps": 0, "requestsRunning": 0, "slotsActive": 0, "slotsTotal": 4},
            {"available": True, "measurementValid": True, "modelId": long_model,
             "generationTps": 12.34, "prefillTps": None,
             "slots": {"running": 2, "waiting": 1, "total": 4}, "kvCacheUsage": None},
            {"available": False, "modelId": "down/model", "generationTps": 999},
        ]
        src = agent.SparkDashSource(self.serve(snapshot=snap).url)
        line = src.poll()
        parts = line.split()
        self.assertEqual(len(parts), 10)
        self.assertEqual(parts[:9], ["dash", "ok", "123", "-", "2", "1", "2", "4", "-"])
        self.assertEqual(len(parts[9]), agent.DASH_MODEL_MAX)
        self.assertTrue(parts[9].startswith("org/very_long_model_name_with_spaces_"))
        self.assertEqual(agent.sanitize_dash_model("a b!c"), "a_b_c")
        self.assertEqual(agent.sanitize_dash_model(""), "-")
        self.assertLess(len(line) + 1, 256)

    def test_down_500_malformed_and_timeout_fall_back_quietly(self):
        # nothing listening: state off, quiet 30 s backoff, no repeated requests
        dead = agent.SparkDashSource("http://127.0.0.1:9", timeout=0.2)
        self.assertEqual(dead.poll(), agent.DASH_OFF_LINE)
        self.assertEqual(dead.state, "off")
        self.assertGreater(dead._next_poll_at, time.monotonic() + 20)
        calls = []
        dead._request = lambda *a, **k: (calls.append(1), (_ for _ in ()).throw(
            ConnectionRefusedError("refused")))[1]
        dead.poll()
        self.assertEqual(calls, [])                        # still in backoff

        # HTTP 500: state error, quiet backoff
        srv500 = self.serve(metrics_status=500)
        src500 = agent.SparkDashSource(srv500.url)
        self.assertEqual(src500.poll(), agent.DASH_OFF_LINE)
        self.assertEqual((src500.state, src500.error), ("error", "HTTP 500"))
        seen = len(srv500.seen)
        src500.poll()
        self.assertEqual(len(srv500.seen), seen)          # no retry during backoff
        self.assertGreater(src500._next_poll_at, time.monotonic() + 20)

        # malformed JSON: state error, line off
        srv_bad = self.serve(raw_body=b"not json")
        src_bad = agent.SparkDashSource(srv_bad.url)
        self.assertEqual(src_bad.poll(), agent.DASH_OFF_LINE)
        self.assertEqual(src_bad.state, "error")

        # timeout: state off, line off, quick return
        srv_slow = self.serve(delay=0.3)
        src_slow = agent.SparkDashSource(srv_slow.url, timeout=0.05)
        t0 = time.monotonic()
        self.assertEqual(src_slow.poll(), agent.DASH_OFF_LINE)
        self.assertEqual(src_slow.state, "off")
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_unit_selection_by_hostname_and_explicit_spark_id(self):
        host = agent.short_hostname()
        srv = self.serve(sparks=[{"id": "alpha", "name": "alpha", "isLocal": False},
                                 {"id": host, "name": "my spark", "isLocal": False}])
        src = agent.SparkDashSource(srv.url)
        src.poll()
        self.assertEqual(srv.units, [host])

        srv2 = self.serve()
        src2 = agent.SparkDashSource(srv2.url, spark_id="other")
        src2.poll()
        self.assertEqual(srv2.units, ["other"])
        self.assertEqual([p for p, _ in srv2.seen], [
            "/api/auth/status", "/api/sparks/other/metrics"])

        srv3 = self.serve(sparks=[{"id": "a", "name": "a", "isLocal": False},
                                  {"id": "b", "name": "b", "isLocal": False}])
        src3 = agent.SparkDashSource(srv3.url)
        self.assertEqual(src3.poll(), agent.DASH_OFF_LINE)
        self.assertEqual(src3.state, "error")
        self.assertIn("no matching Spark unit", src3.error)

    def test_rejects_bad_urls_without_echoing_credentials(self):
        for url in ("ftp://127.0.0.1:5555", "http://user:secret-pass@127.0.0.1:5555", "not-a-url",
                    "http://127.0.0.1:5555?x=1", "http://127.0.0.1:5555#frag",
                    "http://127.0.0.1:notaport", "http://127.0.0.1:5555\nX"):
            with self.subTest(url=url):
                with self.assertRaises(ValueError) as cm:
                    agent.SparkDashSource(url)
                msg = str(cm.exception)
                self.assertNotIn("secret-pass", msg)
                self.assertNotIn("user", msg)
                self.assertNotIn("notaport", msg)
                self.assertNotIn("127.0.0.1", msg)

    def test_rejects_unmatched_single_unit_and_offline_snapshot(self):
        snap = sparkdash_snapshot()
        snap["online"] = False
        srv = self.serve(sparks=[{"id": "other", "name": "other", "isLocal": False}], snapshot=snap)
        src = agent.SparkDashSource(srv.url)
        self.assertEqual(src.sample_once(), agent.DASH_OFF_LINE)
        self.assertEqual(src.state, "error")
        self.assertIn("no matching Spark unit", src.error)
        self.assertEqual([p for p, _ in srv.seen], ["/api/auth/status", "/api/sparks"])
        self.assertIsNone(src.read_vitals())
        self.assertEqual(src.latest_line()[0], agent.DASH_OFF_LINE)

        srv2 = self.serve(snapshot=snap)
        src2 = agent.SparkDashSource(srv2.url, spark_id="spark-test")
        self.assertEqual(src2.sample_once(), agent.DASH_OFF_LINE)
        self.assertEqual((src2.state, src2.error), ("off", "spark unit offline"))
        self.assertIsNone(src2.read_vitals())

        host = agent.short_hostname()
        srv3 = self.serve(sparks=[{"id": host, "name": host, "isLocal": False}], snapshot=snap)
        src3 = agent.SparkDashSource(srv3.url)
        self.assertEqual(src3.sample_once(), agent.DASH_OFF_LINE)
        self.assertEqual((src3.state, src3.error), ("off", "spark unit offline"))
        self.assertIsNone(src3.read_vitals())

    def test_background_worker_publishes_atomically_and_never_blocks(self):
        release, entered = threading.Event(), threading.Event()
        snap = sparkdash_snapshot()

        def respond(path, headers):
            if path == "/api/auth/status":
                entered.set()
                release.wait(3)
                return 200, {"tokenRequired": False, "authenticated": True}
            if path == "/api/sparks":
                return 200, {"sparks": [{"id": "spark-test", "name": "spark-test", "isLocal": True}]}
            if path == "/api/sparks/spark-test/metrics":
                return 200, snap
            return 404, {"error": "not found"}

        srv = StubServer(respond)
        self.addCleanup(srv.close)
        self.addCleanup(release.set)
        src = agent.SparkDashSource(srv.url, timeout=5.0)
        self.addCleanup(src.close)
        t0 = time.monotonic()
        src.start()
        self.assertLess(time.monotonic() - t0, 0.2)
        self.assertTrue(entered.wait(1.0))                 # worker is blocked inside HTTP
        t1 = time.monotonic()
        self.assertEqual(src.latest_line(), (agent.DASH_OFF_LINE, 0.0))
        self.assertEqual(src.snapshot().state, "off")
        self.assertEqual(src.health()["state"], "off")
        self.assertIsNone(src.read_vitals())
        self.assertLess(time.monotonic() - t1, 0.2)        # readers never wait on the worker
        release.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline and src.state != "ok":
            time.sleep(0.01)
        self.assertEqual(src.state, "ok")
        snap_after = src.snapshot()
        self.assertEqual(snap_after.line, "dash ok 421 12346 1 0 1 4 35 org/model")
        self.assertGreater(snap_after.at, 0)
        self.assertIsInstance(snap_after, agent.SparkDashSnapshot)
        self.assertEqual(src.latest_line(), (snap_after.line, snap_after.at))
        # expired snapshots are never transmitted as fresh data or used as fallback
        old = snap_after.at - agent.SPARKDASH_STALE_S - 1
        src._snapshot = snap_after._replace(at=old, vitals_at=old)
        self.assertEqual(src.latest_line(), (agent.DASH_OFF_LINE, old))
        self.assertIsNone(src.read_vitals())

    def test_poll_budget_bounds_total_request_time(self):
        srv = self.serve(delay=0.2)
        src = agent.SparkDashSource(srv.url, timeout=2.0, poll_budget=0.25)
        t0 = time.monotonic()
        self.assertEqual(src.sample_once(), agent.DASH_OFF_LINE)
        self.assertLess(time.monotonic() - t0, 1.5)
        self.assertIn(src.state, ("off", "error"))

    def test_vitals_conversion_from_mib_and_availability_flags(self):
        snap = sparkdash_snapshot()
        v = agent.parse_sparkdash_vitals(snap)
        self.assertEqual(v["mem_total_mb"], 130661)       # 124608 MiB-like -> decimal MB
        self.assertEqual(v["mem_used_mb"], 52429)
        self.assertEqual((v["cpu"], v["gpu"], v["temp_c"], v["power_dw"]), (17, 42, 57, 825))
        self.assertEqual(v["cores"], [])

        snap["metrics"]["gpu"]["metricAvailability"].update(
            usage=False, temperature=False, powerDraw=False)
        v = agent.parse_sparkdash_vitals(snap)
        self.assertEqual((v["gpu"], v["temp_c"], v["power_dw"]), (None, None, None))
        self.assertEqual(v["cpu"], 17)

        snap = sparkdash_snapshot()
        del snap["metrics"]["unifiedMemory"]
        snap["metrics"]["ram"] = {"used": 2048, "total": 8192, "percentage": 25}
        v = agent.parse_sparkdash_vitals(snap)
        self.assertEqual(v["mem_total_mb"], round(8192 * 1048576 / 1e6))
        self.assertEqual(v["mem_used_mb"], round(2048 * 1048576 / 1e6))

        snap = sparkdash_snapshot()
        del snap["metrics"]["unifiedMemory"]["used"]
        v = agent.parse_sparkdash_vitals(snap)
        self.assertEqual(v["mem_used_mb"], round((124608 - 74608) * 1048576 / 1e6))

        snap["metrics"]["llm"] = []
        self.assertEqual(agent.parse_sparkdash_llm(snap)["state"], "err")
        with self.assertRaises(ValueError):
            agent.parse_sparkdash_llm({"metrics": {}})
        with self.assertRaises(ValueError):
            agent.parse_sparkdash_llm({})
        self.assertIsNone(agent.parse_sparkdash_vitals({"metrics": {"llm": []}}))
        self.assertIsNone(agent.parse_sparkdash_vitals({"metrics": {}}))

    def test_stale_vitals_are_not_offered_as_fallback(self):
        src = agent.SparkDashSource(self.serve().url)
        src.poll()
        self.assertIsNotNone(src.read_vitals())
        snap = src.snapshot()
        src._snapshot = snap._replace(vitals_at=time.monotonic() - agent.SPARKDASH_STALE_S - 1)
        self.assertIsNone(src.read_vitals())


class SparkDashHttpTest(unittest.TestCase):
    TOKEN = "h" * 43
    STAT_V2 = "stat 7 33 99646 130661 36 107 1,2,3 " + agent.short_hostname() + " 2405 -"

    class UpSparkline:
        def read(self):
            return dict(cpu=7, gpu=33, mem_used_mb=99646, mem_total_mb=130661, temp_c=36,
                        power_dw=107, gpu_mhz=2405, gpu_events=0, cores=[1, 2, 3])

        def health(self):
            return {"url": "http://x:9750", "state": "ok", "error": None}

    class DownSparkline:
        def read(self):
            return None

        def health(self):
            return {"url": "http://x:9750", "state": "error", "error": "HTTP 503"}

    def serve_sparkdash(self, *, token_required=False, snapshot=None, metrics_status=200,
                        raw_body=None, delay=0.0):
        snap = sparkdash_snapshot() if snapshot is None else snapshot

        def respond(path, headers):
            auth = headers.get("Authorization")
            expected = "Bearer " + self.TOKEN
            if path == "/api/auth/status":
                if token_required:
                    return 200, {"tokenRequired": True, "authenticated": auth == expected}
                return 200, {"tokenRequired": False, "authenticated": True}
            if token_required and auth != expected:
                return 401, {"error": "Authentication required"}
            if path == "/api/sparks":
                return 200, {"sparks": [{"id": "spark-test", "name": "spark-test", "isLocal": True}]}
            if path == "/api/sparks/spark-test/metrics":
                if delay:
                    time.sleep(delay)
                if metrics_status != 200:
                    return metrics_status, {"error": "boom"}
                return 200, raw_body if raw_body is not None else snap
            return 404, {"error": "not found"}

        server = StubServer(respond)
        self.addCleanup(server.close)
        return server

    def make_sampler(self, sparkdash, sparkline=None):
        orig_times, orig_mem = agent.read_cpu_times, agent.read_mem_mb
        self.addCleanup(setattr, agent, "read_cpu_times", orig_times)
        self.addCleanup(setattr, agent, "read_mem_mb", orig_mem)
        agent.read_cpu_times = lambda: [(0, 0), (50, 100)]
        agent.read_mem_mb = lambda: (46328, 130661)
        return agent.Sampler(FakeGpu(), sparkline, sparkdash)

    def start_agent(self, sampler):
        httpd = agent.Server(("127.0.0.1", 0), agent.make_handler(sampler))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd, f"http://127.0.0.1:{httpd.server_address[1]}"

    def get(self, base, path):
        try:
            with urllib.request.urlopen(base + path, timeout=3) as r:
                return r.status, r.read().decode(), r.headers
        except urllib.error.HTTPError as e:
            with e:
                return e.code, e.read().decode(), e.headers

    def test_v3_emits_dash_and_v2_v1_are_unchanged(self):
        srv = self.serve_sparkdash()
        src = agent.SparkDashSource(srv.url)
        self.addCleanup(src.stop)
        src.sample_once()                    # deterministic: seed snapshot before the worker
        sampler = self.make_sampler(src, self.UpSparkline())
        sampler.tick()
        httpd, base = self.start_agent(sampler)

        code, body_v2, _ = self.get(base, "/stat?v=2")
        self.assertEqual((code, body_v2), (200, self.STAT_V2 + "\n"))
        code, body_v1, _ = self.get(base, "/stat")
        self.assertEqual((code, body_v1), (200, " ".join(self.STAT_V2.split()[:9]) + "\n"))
        code, body_v3, headers = self.get(base, "/stat?v=3")
        self.assertEqual(code, 200)
        lines = body_v3.splitlines()
        self.assertEqual(lines, [self.STAT_V2, "dash ok 421 12346 1 0 1 4 35 org/model"])
        self.assertEqual(headers["Content-Length"], str(len(body_v3.encode())))

        here = json.loads(self.get(base, "/healthz")[1])
        self.assertEqual(here["source"], "sparkline")
        self.assertEqual(here["sparkdash"], {"url": srv.url, "state": "ok", "error": None})

        class FromTheLan(httpd.RequestHandlerClass):
            def setup(self):
                super().setup()
                self.client_address = ("192.168.1.77", 50000)
        httpd.RequestHandlerClass = FromTheLan
        there = json.loads(self.get(base, "/healthz")[1])
        self.assertEqual(there["sparkdash"], {"state": "ok"})
        self.assertNotIn(srv.url, self.get(base, "/healthz")[1])

    def test_token_is_not_in_stat_or_healthz_local_and_remote(self):
        srv = self.serve_sparkdash(token_required=True)
        src = agent.SparkDashSource(srv.url, self.TOKEN)
        self.addCleanup(src.stop)
        src.sample_once()
        sampler = self.make_sampler(src, self.UpSparkline())
        sampler.tick()
        httpd, base = self.start_agent(sampler)
        for path in ("/stat?v=2", "/stat?v=3", "/healthz"):
            code, body, _ = self.get(base, path)
            self.assertEqual(code, 200)
            self.assertNotIn(self.TOKEN, body)
        here = json.loads(self.get(base, "/healthz")[1])
        self.assertEqual(here["sparkdash"]["state"], "ok")
        self.assertEqual(here["sparkdash"]["url"], srv.url)

        class FromTheLan(httpd.RequestHandlerClass):
            def setup(self):
                super().setup()
                self.client_address = ("192.168.1.77", 50000)
        httpd.RequestHandlerClass = FromTheLan
        code, body, _ = self.get(base, "/healthz")
        there = json.loads(body)
        self.assertEqual(there["sparkdash"], {"state": "ok"})
        self.assertNotIn(self.TOKEN, body)
        self.assertNotIn(srv.url, body)

    def test_sparkdash_down_auth_500_timeout_keep_stat_and_online(self):
        scenarios = []

        def add(name, state, setup):
            scenarios.append((name, state, setup))

        add("down", "off", lambda: agent.SparkDashSource("http://127.0.0.1:9", timeout=0.2))
        add("auth", "auth-required", lambda: agent.SparkDashSource(
            self.serve_sparkdash(token_required=True).url))
        add("http500", "error", lambda: agent.SparkDashSource(
            self.serve_sparkdash(metrics_status=500).url))
        add("timeout", "off", lambda: agent.SparkDashSource(
            self.serve_sparkdash(delay=0.3).url, timeout=0.05))

        for name, state, make in scenarios:
            with self.subTest(name=name):
                src = make()
                self.addCleanup(src.stop)
                src.sample_once()
                sampler = self.make_sampler(src, self.UpSparkline())
                sampler.tick()
                _, base = self.start_agent(sampler)
                code_v2, body_v2, _ = self.get(base, "/stat?v=2")
                self.assertEqual((code_v2, body_v2), (200, self.STAT_V2 + "\n"))
                code_v3, body_v3, _ = self.get(base, "/stat?v=3")
                self.assertEqual(code_v3, 200)
                self.assertEqual(body_v3.splitlines(), [self.STAT_V2, agent.DASH_OFF_LINE])
                health = json.loads(self.get(base, "/healthz")[1])
                self.assertEqual(health["source"], "sparkline")
                self.assertEqual(health["sparkdash"]["state"], state)
                self.assertEqual(health["display"], sampler.display)

    def test_v3_without_sparkdash_source_is_stat_only(self):
        sampler = self.make_sampler(None, self.UpSparkline())
        sampler.tick()
        _, base = self.start_agent(sampler)
        code, body, _ = self.get(base, "/stat?v=3")
        self.assertEqual((code, body), (200, self.STAT_V2 + "\n"))

    def test_sparkline_failure_uses_sparkdash_vitals_over_http(self):
        srv = self.serve_sparkdash()
        src = agent.SparkDashSource(srv.url)
        self.addCleanup(src.stop)
        src.sample_once()
        sampler = self.make_sampler(src, self.DownSparkline())
        sampler.tick()
        _, base = self.start_agent(sampler)
        code, body_v2, _ = self.get(base, "/stat?v=2")
        self.assertEqual(code, 200)
        self.assertEqual(body_v2.strip(), "stat 17 42 52429 130661 57 825 0 "
                                         + agent.short_hostname() + " 2405 -")
        code, body_v3, _ = self.get(base, "/stat?v=3")
        self.assertEqual(code, 200)
        self.assertEqual(body_v3.splitlines()[1], "dash ok 421 12346 1 0 1 4 35 org/model")
        health = json.loads(self.get(base, "/healthz")[1])
        self.assertEqual(health["source"], "sparkdash")
        self.assertEqual(health["sparkdash"]["state"], "ok")

    def test_hanging_sparkdash_never_stalls_stat_http_or_serial_updates(self):
        release, entered = threading.Event(), threading.Event()
        snap = sparkdash_snapshot()

        def respond(path, headers):
            if path == "/api/auth/status":
                entered.set()
                release.wait(3)
                return 200, {"tokenRequired": False, "authenticated": True}
            if path == "/api/sparks":
                return 200, {"sparks": [{"id": "spark-test", "name": "spark-test", "isLocal": True}]}
            if path == "/api/sparks/spark-test/metrics":
                return 200, snap
            return 404, {"error": "not found"}

        srv = StubServer(respond)
        self.addCleanup(srv.close)
        self.addCleanup(release.set)
        src = agent.SparkDashSource(srv.url, timeout=5.0)
        self.addCleanup(src.stop)
        sampler = self.make_sampler(src, self.UpSparkline())   # starts the background worker
        self.assertTrue(entered.wait(1.0))                     # worker is hanging in HTTP now
        self.assertNotEqual(src.state, "ok")

        t0 = time.monotonic()
        sampler.tick()                                         # must not wait for the worker
        self.assertLess(time.monotonic() - t0, 0.2)
        _, base = self.start_agent(sampler)
        code, body, _ = self.get(base, "/stat?v=2")
        self.assertEqual((code, body), (200, self.STAT_V2 + "\n"))
        code, body3, _ = self.get(base, "/stat?v=3")
        self.assertEqual(code, 200)
        self.assertEqual(body3.splitlines(), [self.STAT_V2, agent.DASH_OFF_LINE])

        # Ongoing ticks and HTTP requests stay fast and never go 503 while the worker hangs.
        for _ in range(5):
            time.sleep(0.02)
            t1 = time.monotonic()
            sampler.tick()
            self.assertLess(time.monotonic() - t1, 0.2)
            code_v2, body_v2, _ = self.get(base, "/stat?v=2")
            self.assertEqual((code_v2, body_v2), (200, self.STAT_V2 + "\n"))
            code_v3, body_v3, _ = self.get(base, "/stat?v=3")
            self.assertEqual(code_v3, 200)
            self.assertEqual(body_v3.splitlines(), [self.STAT_V2, agent.DASH_OFF_LINE])

        # USB/serial updates keep flowing too while the sparkDash worker is blocked.
        board = BootingBoard(deaf=0, fw=b"fw=sparkesp32 version=1.6.0 idf=v5.5.6 board=x proto=3")
        with tempfile.NamedTemporaryFile() as dev:
            saved = agent.candidate_ports, agent.serial.Serial, agent.HANDSHAKE_S
            agent.candidate_ports = lambda display=None: [(dev.name, False)]
            agent.serial.Serial = lambda *a, **k: board
            agent.HANDSHAKE_S = 0.3
            stop = threading.Event()
            loop = threading.Thread(target=agent.serial_loop, args=(sampler, None, stop), daemon=True)
            loop.start()
            try:
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and b"stat " not in board.sent:
                    time.sleep(0.01)
                self.assertIn(self.STAT_V2.encode() + b"\n", board.sent)
                time.sleep(0.02)
                sampler.tick()
                deadline = time.monotonic() + 2
                while time.monotonic() < deadline and board.sent.count(b"stat ") < 2:
                    time.sleep(0.01)
                self.assertGreaterEqual(board.sent.count(b"stat "), 2)
                self.assertIn(agent.DASH_OFF_LINE.encode() + b"\n", board.sent)
                self.assertFalse(release.is_set())             # still hanging throughout
            finally:
                stop.set()
                loop.join(2)
                agent.candidate_ports, agent.serial.Serial, agent.HANDSHAKE_S = saved

    def test_sparkline_failure_with_empty_sparkdash_metrics_keeps_local_vitals_over_http(self):
        srv = self.serve_sparkdash(snapshot={"id": "spark-test", "online": True,
                                             "metrics": {"llm": []}})
        src = agent.SparkDashSource(srv.url)
        self.addCleanup(src.stop)
        src.sample_once()
        sampler = self.make_sampler(src, self.DownSparkline())
        sampler.tick()
        line, _, sample = sampler.latest()
        self.assertEqual(sample["source"], "own")
        self.assertNotIn(" - - - - - ", line)
        self.assertEqual(line, "stat 0 91 46328 130661 60 410 0 "
                               + agent.short_hostname() + " 2405 -")
        _, base = self.start_agent(sampler)
        code, body, _ = self.get(base, "/stat?v=2")
        self.assertEqual((code, body), (200, line + "\n"))
        health = json.loads(self.get(base, "/healthz")[1])
        self.assertEqual(health["source"], "own")
        self.assertEqual(health["sparkdash"]["state"], "err")


if __name__ == "__main__":
    unittest.main(verbosity=1)
