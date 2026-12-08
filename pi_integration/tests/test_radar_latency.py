"""
Radar latency test for the Pi code.

One test runs the real main loop and radar decoder with no hardware, under load like the real
HUD (gps + nav updates, knob changes, busy worker threads). A thread plays the ESP and sends a
scripted radar timeline at 10 Hz:
  quiet       clear packets only
  normal      threat / clear switching
  bursts      2-4 packets at once, like one BLE event
  one_frame   threats that last a single radar frame
  small_speed normal switching with speed info in the small view
  link_drop   radar goes quiet mid-alert, then comes back

Every packet and every frame is logged, then checked at the end:
  - latency: packet that changes the state -> first frame showing it (p95 under the budget).
    the alert stays up THREAT_HOLD_S after the last threat packet on purpose, so "off" is
    timed from the end of that hold (first clear packet + THREAT_HOLD_S)
  - no dropped alerts (a threat that never reached the screen)
  - no false alerts (alert on while the latest packet says clear)
  - no early clears (alert gone before the hold is over)
  - after the radar goes quiet the alert clears RADAR_STALE_S + THREAT_HOLD_S later

Run from the repo root:
    python -m pytest pi_integration/tests -v -s
    BIKEHUD_REAL_DISPLAY=1 python -m pytest pi_integration/tests -v -s   # on the pi's real screen

Settings (env):
    BIKEHUD_LATENCY_SAMPLES    on/off cycles in the normal phase (default 20)
    BIKEHUD_LATENCY_BUDGET_MS  p95 limit in ms (default 67, two frames at 30 fps)
    BIKEHUD_CPU_STRESS=1       replace the worker load with two threads running python nonstop
    BIKEHUD_LATENCY_CSV        file to write every packet -> frame sample to
"""

import bisect
import os
import queue
import random
import statistics
import struct
import sys
import threading
import time

import pygame

import display
import main
from ble_watchdog import BLEWatchdog
from encoder import HUDAction
from events import post
from gps import GPSData
from phone_packet import NavData

SAMPLES = int(os.environ.get("BIKEHUD_LATENCY_SAMPLES", "20"))
BUDGET_MS = float(os.environ.get("BIKEHUD_LATENCY_BUDGET_MS", "67"))
CPU_STRESS = os.environ.get("BIKEHUD_CPU_STRESS") == "1"
CSV_PATH = os.environ.get("BIKEHUD_LATENCY_CSV")
REAL_DISPLAY = os.environ.get("BIKEHUD_REAL_DISPLAY") == "1"

PERIOD_S = 0.1             # esp sends one packet per radar frame
JITTER_S = 0.02            # so packets don't line up with the 30 fps frames
HOLD = (5, 9)              # threat packets per alert
CLEAR = (12, 16)           # clear packets between alerts, longer than the threat hold
STALE_S = display.RADAR_STALE_S
HOLD_S = display.THREAT_HOLD_S
# the hold starts once the pi stops seeing a threat: at the first clear packet, or when the
# last threat packet goes stale. so radar silent -> alert gone after STALE_S + HOLD_S
QUIET_CLEAR_S = STALE_S + HOLD_S
MATCH_S = 1.0              # a state change must show up within this
LOOP_S = 0.04              # one pass of the main loop (30 fps) plus a little


def radar_packet(threat, dist=12.0, angle=15.0, speed=6.0):
    """Same layout as the ESP's VehicleThreat: 3 floats, a bool, 3 padding bytes."""
    return struct.pack("<fff?3x", dist, angle, speed, threat)


def test_decoder():
    q = queue.PriorityQueue()
    wd = BLEWatchdog(q)
    for size in (13, 16, 20):
        wd.on_radar(None, struct.pack("<fff?", 7.5, -12.0, 4.25, True).ljust(size, b"\0"))
        prio, _t, _seq, (src, d) = q.get_nowait()
        assert (prio, src, d["tier"]) == (1, "radar", 1)
        assert (round(d["dist"], 2), round(d["angle"], 2), round(d["speed"], 2)) == (7.5, -12.0, 4.25)
    wd.on_radar(None, radar_packet(False))
    assert q.get_nowait()[3][1]["tier"] == 0
    wd.on_radar(None, b"\x01\x02\x03")          # too short, ignored
    assert q.empty()
    post(q, 3, "gps", None)
    wd.on_radar(None, radar_packet(True))
    assert q.get_nowait()[3][0] == "radar"      # radar comes out before older gps events


class Hud:
    """Runs main.main() with no hardware workers and logs every frame."""

    def __init__(self, monkeypatch):
        self.q = None
        self.wd = None
        self.flips = []        # (time, alert visible)
        self.stop = threading.Event()
        self.first_flip = threading.Event()
        self.error = None

        monkeypatch.setattr(sys, "argv", ["main.py"] if REAL_DISPLAY else ["main.py", "--window"])
        monkeypatch.setattr(main, "start_worker", lambda *a, **k: None)

        real_pq = queue.PriorityQueue

        def capture_queue(*a, **k):
            self.q = real_pq(*a, **k)
            return self.q
        monkeypatch.setattr(main.queue, "PriorityQueue", capture_queue)

        real_flip = pygame.display.flip

        def timed_flip():
            real_flip()
            d = display.DISPLAY_DATA
            self.flips.append((time.monotonic(), bool(d["radar_alert"]) and not d["debug"]))
            self.first_flip.set()
        monkeypatch.setattr(pygame.display, "flip", timed_flip)

        real_quit = display.SixVisionDisplay.should_quit
        monkeypatch.setattr(display.SixVisionDisplay, "should_quit",
                            lambda s: self.stop.is_set() or real_quit(s))

    def run(self, script, timeout_s):
        """main.main() runs on this thread (SDL wants the main thread), the script beside it."""
        def drive():
            try:
                assert self.first_flip.wait(15), "HUD never drew a frame"
                self.wd = BLEWatchdog(self.q)
                # HUD starts on the debug screen, which has no radar alert. long press to leave it
                self.knob(HUDAction.LONG_PRESS, "toggle_debug")
                end = time.monotonic() + 2
                while display.DISPLAY_DATA["debug"]:
                    assert time.monotonic() < end, "debug screen never closed"
                    time.sleep(0.01)
                script(self)
            except BaseException as e:
                self.error = e
            finally:
                self.stop.set()

        t = threading.Thread(target=drive, daemon=True)
        killer = threading.Timer(timeout_s, self.stop.set)
        t.start()
        killer.start()
        try:
            main.main()
        finally:
            killer.cancel()
            self.stop.set()
            t.join(5)
        if self.error:
            raise self.error

    def knob(self, action, cmd="NONE"):
        post(self.q, 4, "encoder", {"action": action, "cmd": cmd})


def start_load(hud):
    """Background work like the real HUD: gps + nav once a second, threads waking like the workers."""
    stop = threading.Event()

    def updates():
        i = 0
        while not stop.wait(0.5):
            if i % 2 == 0:
                g = GPSData(speed=20.0 + i % 15, valid=True)
                g.utc_epoch, g.utc_mono = time.time(), time.monotonic()
                post(hud.q, 3, "gps", g)
            else:
                post(hud.q, 2, "nav", NavData(turn=2, dist=400 - i % 300, valid=True))
                post(hud.q, 2, "ble", {"esp": True, "phone": True})
            i += 1

    def worker(period_ms, work_ms):
        while not stop.is_set():
            end = time.perf_counter() + work_ms / 1000
            while time.perf_counter() < end:
                sum(range(200))
            if period_ms:
                time.sleep(period_ms / 1000)

    # (period ms, work ms): knob every 10 ms, gps every 50 ms, ble every 100 ms
    load = [(0, 5.0), (0, 5.0)] if CPU_STRESS else [(10, 0.2), (50, 2.0), (100, 1.0)]
    threading.Thread(target=updates, daemon=True).start()
    for spec in load:
        threading.Thread(target=worker, args=spec, daemon=True).start()
    return stop


class Radar:
    """Plays the ESP: sends packets at 10 Hz and logs each one as (time, threat, phase)."""

    def __init__(self, hud):
        self.hud = hud
        self.log = []
        self.phase = ""
        self.next_send = time.monotonic()

    def send(self, threat, extra=0):
        wait = self.next_send - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        for _ in range(1 + extra):
            t = time.monotonic()
            self.hud.wd.on_radar(None, radar_packet(threat))
            self.log.append((t, threat, self.phase))
        self.next_send = t + PERIOD_S + random.uniform(0, JITTER_S)

    def hold(self, threat, n):
        for _ in range(n):
            self.send(threat)

    def quiet(self, seconds):
        time.sleep(seconds)
        self.next_send = time.monotonic()


def script(radar, hud):
    r = radar
    r.phase = "quiet"
    r.hold(False, 20)

    r.phase = "normal"
    for _ in range(SAMPLES):
        r.hold(True, random.randint(*HOLD))
        r.hold(False, random.randint(*CLEAR))

    # short dropouts: the alert should stay up through them
    r.phase = "dropout"
    for _ in range(max(5, SAMPLES // 2)):
        r.hold(True, random.randint(*HOLD))
        r.hold(False, random.randint(1, 5))
        r.hold(True, random.randint(*HOLD))
        r.hold(False, random.randint(*CLEAR))

    r.phase = "bursts"
    for _ in range(max(5, SAMPLES // 2)):
        r.send(True, extra=random.randint(1, 3))
        r.hold(True, random.randint(*HOLD) - 1)
        r.send(False, extra=random.randint(1, 3))
        r.hold(False, random.randint(*CLEAR) - 1)

    r.phase = "one_frame"
    for _ in range(max(5, SAMPLES // 2)):
        r.send(True)
        r.hold(False, random.randint(*CLEAR))

    # other layout: speed info, small view
    r.phase = "small_speed"
    hud.knob(HUDAction.SCROLL_CW)
    hud.knob(HUDAction.SCROLL_CW)
    hud.knob(HUDAction.SHORT_PRESS, "toggle_size")
    for _ in range(max(5, SAMPLES // 2)):
        r.hold(True, random.randint(*HOLD))
        r.hold(False, random.randint(*CLEAR))
    hud.knob(HUDAction.SCROLL_CCW)
    hud.knob(HUDAction.SCROLL_CCW)
    hud.knob(HUDAction.SHORT_PRESS, "toggle_size")

    r.phase = "link_drop"
    for _ in range(5):
        r.hold(True, 5)
        r.quiet(QUIET_CLEAR_S + 0.5)    # radar silent mid-alert
        r.hold(True, 4)                 # comes back still seeing the car
        r.hold(False, random.randint(*CLEAR))
    time.sleep(0.3)


def visible_at(flips, t):
    state = False
    for ft, v in flips:
        if ft > t:
            break
        state = v
    return state


def first_flip(flips, t0, visible, until=None, start=None):
    """First frame after t0 with the alert in that state. Searches MATCH_S from start (default t0)."""
    end = (start or t0) + MATCH_S
    if until is not None:
        end = min(end, until)
    for ft, v in flips:
        if ft > end:
            return None
        if ft > t0 and v == visible:
            return ft
    return None


def analyze(packets, flips):
    """Turn the packet and frame logs into latencies and problems."""
    lat = {}               # (phase, "on"/"off") -> [ms]
    problems = []
    clears = []            # ms from last packet to alert gone, when the radar went quiet
    prev = None
    for i, (t, threat, phase) in enumerate(packets):
        gap = t - prev[0] if prev else 0
        if prev and prev[1] and gap > STALE_S:
            # radar went quiet while showing an alert
            f = first_flip(flips, prev[0], False, start=prev[0] + QUIET_CLEAR_S - 0.5)
            if f is None:
                problems.append(f"{phase}: alert stayed on after the radar went quiet at {prev[0]:.2f}")
            else:
                clears.append((f - prev[0]) * 1000)
        elif prev and prev[1] and not threat:
            # threat -> clear: the alert should stay up until the hold runs out, then go
            # (the hold timer starts on the last loop that saw the threat, up to one loop before t)
            due = t + HOLD_S
            nxt = next((p[0] for p in packets[i + 1:] if p[1]), None)
            f = first_flip(flips, t, False, until=nxt, start=due)
            if f is not None and f < due - LOOP_S:
                problems.append(f"{phase}: alert cleared {(due - f) * 1000:.0f} ms before the hold ended")
            elif nxt is None or nxt > due + 0.05:
                if f is None:
                    problems.append(f"{phase}: alert never cleared (last threat at {prev[0]:.2f})")
                else:
                    lat.setdefault((phase, "off"), []).append(max(0.0, f - due) * 1000)
            prev = (t, threat, phase)
            continue
        changed = prev is None or threat != prev[1] or gap > STALE_S
        if threat and changed and visible_at(flips, t) != threat:
            # has to show before the next packet that changes the state again
            nxt = next((p[0] for p in packets[i + 1:] if p[1] != threat), None)
            f = first_flip(flips, t, threat, until=nxt + 0.05 if nxt else None)
            if f is None:
                problems.append(f"{phase}: threat never shown (packet at {t:.2f})")
            else:
                lat.setdefault((phase, "on"), []).append((f - t) * 1000)
        prev = (t, threat, phase)

    # false alert: the alert turns on while the latest packet (older than one frame) says clear
    times = [p[0] for p in packets]
    was = False
    for ft, v in flips:
        if v and not was:
            i = bisect.bisect_left(times, ft) - 1
            if i >= 0 and not packets[i][1] and ft - packets[i][0] > 0.05:
                problems.append(f"{packets[i][2]}: alert came on at {ft:.2f} after a clear packet")
        was = v
    return lat, clears, problems


def p95(ms):
    return statistics.quantiles(ms, n=20, method="inclusive")[18] if len(ms) > 1 else ms[0]


def test_radar_latency(monkeypatch, capsys):
    hud = Hud(monkeypatch)
    radar = {}

    def run_script(h):
        stop = start_load(h)
        try:
            radar["r"] = Radar(h)
            script(radar["r"], h)
        finally:
            stop.set()

    hud.run(run_script, timeout_s=120 + SAMPLES * 4)
    packets, flips = radar["r"].log, list(hud.flips)
    lat, clears, problems = analyze(packets, flips)

    lines = [f"\nradar latency, packet -> frame ({'cpu stress' if CPU_STRESS else 'worker load'}, "
             f"{len(packets)} packets, {len(flips)} frames)"]
    for (phase, kind), ms in lat.items():
        lines.append(f"  {phase:<10} {kind:<4} n={len(ms):<3} p50 {statistics.median(ms):5.1f}  "
                     f"p95 {p95(ms):5.1f}  max {max(ms):5.1f} ms")
    every = [v for ms in lat.values() for v in ms]
    if every:
        lines.append(f"  {'all':<10} {'':<4} n={len(every):<3} p50 {statistics.median(every):5.1f}  "
                     f"p95 {p95(every):5.1f}  max {max(every):5.1f} ms")
    if clears:
        lines.append(f"  radar quiet -> alert gone: {min(clears):.0f}-{max(clears):.0f} ms "
                     f"(should be {QUIET_CLEAR_S * 1000:.0f} + up to one frame)")
    for p in problems:
        lines.append(f"  PROBLEM {p}")
    with capsys.disabled():
        print("\n".join(lines))
    if CSV_PATH:
        with open(CSV_PATH, "w") as f:
            f.write("phase,kind,ms\n")
            for (phase, kind), ms in lat.items():
                f.writelines(f"{phase},{kind},{v:.2f}\n" for v in ms)

    assert not problems, "\n".join(problems)
    assert every, "no latency samples"
    assert p95(every) <= BUDGET_MS, f"p95 {p95(every):.1f} ms is over the {BUDGET_MS:.0f} ms budget"
    for ms in clears:
        assert QUIET_CLEAR_S * 1000 - 5 <= ms <= QUIET_CLEAR_S * 1000 + BUDGET_MS, f"alert took {ms:.0f} ms to clear"
