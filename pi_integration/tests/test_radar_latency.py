"""
Radar latency tests for the Pi code.

Runs the real main loop and the real BLE radar decoder (on_radar) with no hardware.
A thread plays the ESP and sends radar packets at 10 Hz. Latency is measured from
handing a packet to on_radar to the first frame (pygame.display.flip) that shows it.

Run from the repo root:
    python -m pytest pi_integration/tests -v
    BIKEHUD_REAL_DISPLAY=1 python -m pytest pi_integration/tests -v   # on the pi's real screen

Settings (env):
    BIKEHUD_LATENCY_SAMPLES    on/off cycles per test (default 20)
    BIKEHUD_LATENCY_BUDGET_MS  p95 limit in ms (default 67, two frames at 30 fps)
    BIKEHUD_STRESS_BUDGET_MS   p95 limit for the cpu stress test (default 150)
    BIKEHUD_LATENCY_CSV        file to append every sample to
"""

import os
import queue
import random
import statistics
import struct
import sys
import threading
import time

import pygame
import pytest

import display
import main
from ble_watchdog import BLEWatchdog
from encoder import HUDAction, HUDMode
from events import post
from gps import GPSData
from phone_packet import NavData

SAMPLES = int(os.environ.get("BIKEHUD_LATENCY_SAMPLES", "20"))
BUDGET_MS = float(os.environ.get("BIKEHUD_LATENCY_BUDGET_MS", "67"))
STRESS_BUDGET_MS = float(os.environ.get("BIKEHUD_STRESS_BUDGET_MS", "150"))
CSV_PATH = os.environ.get("BIKEHUD_LATENCY_CSV")
REAL_DISPLAY = os.environ.get("BIKEHUD_REAL_DISPLAY") == "1"

RADAR_PERIOD_S = 0.1       # esp sends one packet per radar frame
RADAR_JITTER_S = 0.02      # so packets don't line up with the 30 fps frames
HOLD_PACKETS = (5, 9)      # packets in each state before switching
START_TIMEOUT_S = 15.0


def radar_packet(threat, dist=12.0, angle=15.0, speed=6.0):
    """Same layout as the ESP's VehicleThreat: 3 floats, a bool, 3 padding bytes."""
    return struct.pack("<fff?3x", dist, angle, speed, threat)


class Hud:
    """Runs main.main() with no hardware workers and records every frame."""

    def __init__(self, monkeypatch):
        self.q = None
        self.flips = []        # (time, radar alert visible)
        self.stop = threading.Event()
        self.first_flip = threading.Event()
        self.error = None
        self.wd = None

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

    def run(self, scenario, timeout_s):
        """main.main() runs on this thread (SDL wants the main thread), scenario runs beside it."""
        def drive():
            try:
                assert self.first_flip.wait(START_TIMEOUT_S), "HUD never drew a frame"
                self.wd = BLEWatchdog(self.q)
                # HUD starts on the debug screen, which has no radar alert. one click to leave it
                post(self.q, 4, "encoder", {"mode": HUDMode.MODE0, "action": HUDAction.SHORT_PRESS,
                                            "cmd": "click_only"})
                self.wait_until(lambda: not display.DISPLAY_DATA["debug"], 2.0, "debug screen never closed")
                scenario(self)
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
            t.join(5.0)
        if self.error:
            raise self.error

    @staticmethod
    def wait_until(cond, timeout_s, msg):
        end = time.monotonic() + timeout_s
        while not cond():
            if time.monotonic() > end:
                raise AssertionError(msg)
            time.sleep(0.001)

    def send_radar(self, threat, **kw):
        t = time.monotonic()
        self.wd.on_radar(None, radar_packet(threat, **kw))
        return t

    def set_mode(self, mode):
        post(self.q, 4, "encoder", {"mode": mode, "action": HUDAction.SCROLL_CW, "cmd": None})
        self.wait_until(lambda: display.DISPLAY_DATA["mode"] == int(mode), 2.0, f"mode {mode} never applied")

    def first_flip_after(self, t0, visible, before=None):
        for t, v in list(self.flips):
            if before is not None and t > before:
                return None
            if t > t0 and v == visible:
                return t
        return None


def stream_and_toggle(hud, samples, side_load=None, burst=False):
    """Send radar at 10 Hz and switch clear <-> threat `samples` times.

    Returns {"on": [ms], "off": [ms]}, packet with the new state -> first frame showing it.
    burst=True sends each switch as 2-4 packets back to back, like several notifications
    arriving in one BLE connection event.
    """
    lat = {"on": [], "off": []}
    threat = False
    i = 0
    next_send = time.monotonic()

    def send(state, first_of_switch=False):
        nonlocal next_send, i
        delay = next_send - time.monotonic()
        if delay > 0:
            time.sleep(delay)
        t = hud.send_radar(state)
        if burst and first_of_switch:
            for _ in range(random.randint(1, 3)):
                hud.send_radar(state)
        next_send = t + RADAR_PERIOD_S + random.uniform(0, RADAR_JITTER_S)
        if side_load:
            side_load(i)
        i += 1
        return t

    for _ in range(random.randint(*HOLD_PACKETS)):
        send(False)

    for _ in range(samples * 2):
        threat = not threat
        t0 = send(threat, first_of_switch=True)
        for _ in range(random.randint(*HOLD_PACKETS) - 1):
            send(threat)
        shown = hud.first_flip_after(t0, threat)
        kind = "on" if threat else "off"
        assert shown is not None, f"alert {kind} never reached the screen"
        lat[kind].append((shown - t0) * 1000.0)
    return lat


def report(capsys, name, lat):
    """Print p50/p95/max for each kind and return the worst p95."""
    lines, worst = [], 0.0
    for kind, ms in lat.items():
        if not ms:
            continue
        q = statistics.quantiles(ms, n=20, method="inclusive") if len(ms) >= 2 else ms * 19
        worst = max(worst, q[18])
        lines.append(f"{name:<30} {kind:<5} n={len(ms):<3} min {min(ms):5.1f}  "
                     f"p50 {statistics.median(ms):5.1f}  p95 {q[18]:5.1f}  max {max(ms):5.1f} ms")
        if CSV_PATH:
            with open(CSV_PATH, "a") as f:
                f.writelines(f"{name},{kind},{v:.2f}\n" for v in ms)
    with capsys.disabled():
        print("\n" + "\n".join(lines))
    return worst


def check_budget(p95, budget=BUDGET_MS):
    assert p95 <= budget, f"p95 {p95:.1f} ms is over the {budget:.0f} ms budget"


def background_threads(specs):
    """Start threads that each do `work_ms` of python work every `period_ms`. Returns a stop event."""
    stop = threading.Event()

    def worker(period_ms, work_ms):
        while not stop.is_set():
            end = time.perf_counter() + work_ms / 1000
            while time.perf_counter() < end:
                sum(range(200))
            if period_ms:
                time.sleep(period_ms / 1000)

    for period_ms, work_ms in specs:
        threading.Thread(target=worker, args=(period_ms, work_ms), daemon=True).start()
    return stop


def timeout():
    return 60 + SAMPLES * 3


# decoder

@pytest.mark.parametrize("size", [13, 16, 20])
def test_decoder_reads_packet(size):
    q = queue.PriorityQueue()
    wd = BLEWatchdog(q)
    pkt = struct.pack("<fff?", 7.5, -12.0, 4.25, True).ljust(size, b"\0")
    wd.on_radar(None, pkt)
    prio, _t, _seq, (src, data) = q.get_nowait()
    assert (prio, src) == (1, "radar")
    assert data["tier"] == 1
    assert data["dist"] == pytest.approx(7.5)
    assert data["angle"] == pytest.approx(-12.0)
    assert data["speed"] == pytest.approx(4.25)


def test_decoder_clear_packet():
    q = queue.PriorityQueue()
    BLEWatchdog(q).on_radar(None, radar_packet(False, dist=999.0))
    assert q.get_nowait()[3][1]["tier"] == 0


def test_decoder_ignores_short_packet():
    q = queue.PriorityQueue()
    BLEWatchdog(q).on_radar(None, b"\x01\x02\x03")
    assert q.empty()


def test_radar_has_top_priority():
    """Radar must come out of the queue before gps, nav and knob events posted earlier."""
    q = queue.PriorityQueue()
    post(q, 4, "encoder", {})
    post(q, 3, "gps", None)
    post(q, 2, "nav", None)
    BLEWatchdog(q).on_radar(None, radar_packet(True))
    assert q.get_nowait()[3][0] == "radar"


# latency

def test_latency_radar_only(monkeypatch, capsys):
    hud = Hud(monkeypatch)
    out = {}
    hud.run(lambda h: out.update(stream_and_toggle(h, SAMPLES)), timeout())
    check_budget(report(capsys, "radar only", out))


def test_latency_with_gps_and_nav(monkeypatch, capsys):
    """GPS and nav updates change the screen too, so the HUD redraws for other reasons."""
    hud = Hud(monkeypatch)

    def side_load(i):
        if i % 10 == 0:
            g = GPSData(speed=20.0 + (i // 10) % 15, valid=True)
            g.utc_epoch, g.utc_mono = time.time(), time.monotonic()
            post(hud.q, 3, "gps", g)
        if i % 10 == 5:
            post(hud.q, 2, "nav", NavData(turn=2, dist=400 - (i % 300), valid=True))
            post(hud.q, 2, "ble", {"esp": True, "phone": True})

    out = {}
    hud.run(lambda h: out.update(stream_and_toggle(h, SAMPLES, side_load)), timeout())
    check_budget(report(capsys, "radar + gps + nav", out))


def test_latency_with_worker_load(monkeypatch, capsys):
    """Threads that wake up like the real workers do: knob every 10 ms, gps every 50 ms,
    ble every 100 ms, each doing a bit of python work."""
    hud = Hud(monkeypatch)
    stop = background_threads([(10, 0.2), (50, 2.0), (100, 1.0)])
    out = {}
    try:
        hud.run(lambda h: out.update(stream_and_toggle(h, SAMPLES)), timeout())
    finally:
        stop.set()
    check_budget(report(capsys, "radar + worker load", out))


def test_latency_with_cpu_stress(monkeypatch, capsys):
    """Worst case: two threads running python nonstop, fighting the main loop for the GIL."""
    hud = Hud(monkeypatch)
    stop = background_threads([(0, 5.0), (0, 5.0)])
    out = {}
    try:
        hud.run(lambda h: out.update(stream_and_toggle(h, SAMPLES)), timeout())
    finally:
        stop.set()
    check_budget(report(capsys, "radar + cpu stress", out), STRESS_BUDGET_MS)


def test_latency_burst_packets(monkeypatch, capsys):
    """Several packets arriving at once (one BLE connection event)."""
    hud = Hud(monkeypatch)
    out = {}
    hud.run(lambda h: out.update(stream_and_toggle(h, SAMPLES, burst=True)), timeout())
    check_budget(report(capsys, "radar bursts", out))


@pytest.mark.parametrize("mode", [HUDMode.MODE0, HUDMode.MODE1, HUDMode.MODE2])
def test_latency_each_mode(monkeypatch, capsys, mode):
    """Radar has to show in every knob mode, including no-nav mode 2."""
    hud = Hud(monkeypatch)
    out = {}

    def scenario(h):
        h.set_mode(mode)
        out.update(stream_and_toggle(h, SAMPLES))

    hud.run(scenario, timeout())
    check_budget(report(capsys, f"mode {int(mode)}", out))


# alert behavior

def test_single_packet_threat_is_shown(monkeypatch, capsys):
    """A threat that lasts only one radar frame still has to reach the screen."""
    hud = Hud(monkeypatch)
    out = {"on": []}

    def scenario(h):
        for _ in range(SAMPLES):
            for _ in range(random.randint(4, 7)):
                h.send_radar(False)
                time.sleep(RADAR_PERIOD_S + random.uniform(0, RADAR_JITTER_S))
            t0 = h.send_radar(True)
            time.sleep(RADAR_PERIOD_S)
            h.send_radar(False)
            time.sleep(RADAR_PERIOD_S)
            shown = h.first_flip_after(t0, True, before=t0 + 0.5)
            assert shown is not None, "one-frame threat never reached the screen"
            out["on"].append((shown - t0) * 1000.0)

    hud.run(scenario, timeout())
    check_budget(report(capsys, "single packet threat", out))


def test_no_alert_from_clear_packets(monkeypatch):
    hud = Hud(monkeypatch)

    def scenario(h):
        start = time.monotonic()
        while time.monotonic() - start < 5.0:
            h.send_radar(False, dist=999.0)
            time.sleep(RADAR_PERIOD_S)
        assert not any(v for t, v in h.flips if t > start), "alert shown with only clear packets"

    hud.run(scenario, timeout_s=30)


def test_alert_clears_when_radar_link_drops(monkeypatch, capsys):
    """If the ESP stops sending mid-alert, the alert should clear RADAR_STALE_S after the
    last packet (plus one frame), and not before."""
    hud = Hud(monkeypatch)
    stale_ms = display.RADAR_STALE_S * 1000.0
    out = {"off": []}

    def scenario(h):
        for _ in range(5):
            for _ in range(5):
                last = h.send_radar(True)
                time.sleep(RADAR_PERIOD_S)
            h.wait_until(lambda: h.first_flip_after(last, False) is not None,
                         display.RADAR_STALE_S + 2.0, "alert stayed on after the radar went quiet")
            out["off"].append((h.first_flip_after(last, False) - last) * 1000.0)

    hud.run(scenario, timeout_s=40)
    report(capsys, "radar link lost", out)
    for ms in out["off"]:
        assert ms >= stale_ms - 5, f"alert cleared after {ms:.0f} ms, before the {stale_ms:.0f} ms timeout"
        assert ms <= stale_ms + BUDGET_MS, f"alert took {ms:.0f} ms to clear"


def test_alert_comes_back_after_link_returns(monkeypatch, capsys):
    """After a link drop, the first threat packet should show as fast as normal."""
    hud = Hud(monkeypatch)
    out = {"on": []}

    def scenario(h):
        for _ in range(5):
            h.send_radar(False)
            time.sleep(display.RADAR_STALE_S + 0.5)   # radar silent
            t0 = h.send_radar(True)
            h.wait_until(lambda: h.first_flip_after(t0, True) is not None, 2.0,
                         "alert never showed after the link came back")
            out["on"].append((h.first_flip_after(t0, True) - t0) * 1000.0)
            for _ in range(3):
                time.sleep(RADAR_PERIOD_S)
                h.send_radar(True)
            h.send_radar(False)

    hud.run(scenario, timeout_s=40)
    check_budget(report(capsys, "after link returns", out))
