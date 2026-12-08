"""
Radar latency test on the Pi, running the full HUD (GPS, BLE, knob, display all live).

Measures, per scenario:
  - alert on / off latency: radar packet received -> first frame showing it
  - alert clear time when the radar link drops
  - dropped alerts (threat received but never shown), false alerts, flicker
  - radar packet rate, gaps, batched packets
  - render time, CPU, temperature, clock speed, throttling, RAM

Run on the Pi from the repo root, with the service stopped:
  systemctl --user stop bikehud
  python pi_integration/tests/hud_perf.py                # real radar, guided scenarios
  python pi_integration/tests/hud_perf.py --synthetic    # scripted radar, ESP link off
  python pi_integration/tests/hud_perf.py --soak 90      # 90 min ride
  python pi_integration/tests/hud_perf.py --only approach,linkdrop --no-prompt

Results go to perf_<time>/ (summary.txt, alerts.csv, radar.csv, system.csv).
radar.csv and alerts.csv have pi_ms (epoch ms) so join_latency.py can line them up with the
bridge log from bridge.py --log. This script answers the bridge's clock pings on udp 5005.
Exit code is 1 if a requirement fails.
"""

import argparse
import csv
import os
import multiprocessing
import queue
import socket
import random
import struct
import subprocess
import sys
import threading
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pygame  # noqa: E402

import ble_watchdog  # noqa: E402
import display  # noqa: E402
import main  # noqa: E402
from encoder import HUDAction  # noqa: E402
from events import post  # noqa: E402

# pass/fail limits, placeholders until we agree on real numbers. None = report only
REQUIREMENTS = {
    "on_p95_ms": 67,            # threat packet -> alert on screen (two frames at 30 fps)
    "off_p95_ms": 67,           # end of the threat hold (THREAT_HOLD_S) -> alert gone
    # radar link lost -> alert gone. the last threat stays fresh RADAR_STALE_S, then the hold runs
    "clear_max_ms": (display.RADAR_STALE_S + display.THREAT_HOLD_S) * 1000 + 100,
    "dropped": 0,               # threats received but never shown
    "idle_false_alerts": 0,     # alerts during "idle"
    "flicker": 0,               # alerts shorter than FLICKER_MS
    "gaps_per_min": 1.0,        # gaps > 200 ms between radar packets (linkdrop not counted)
    "temp_max_c": 80.0,         # pi throttles at 80 C
    "throttled": 0,             # vcgencmd get_throttled should stay 0x0
}

# rough numbers for the part we can't measure on the pi
ESP_DETECT_MS = (500, 700)      # approach filter: 5+ frames (0.5 s) closing in + 1 frame. join_latency.py measures it
BLE_MS = (15, 50)               # BlueZ connection interval 30-50 ms

# name, seconds, real radar instructions, synthetic description
SCENARIOS = [
    ("idle", 30, "Nothing in front of the radar.", "clear packets only"),
    ("approach", 90, "Walk toward the radar from ~15 m, then leave its view. Repeat every ~10 s. "
     "Have a route running on the phone.",
     "threat 2 s, clear 3 s, repeating"),
    ("linkdrop", 40, "At ~5 s turn the ESP off, ~10 s later turn it back on.", "threat 5 s, nothing 10 s, then clear"),
]

FLICKER_MS = 300
GAP_MS = 200
BATCH_MS = 5                    # packets closer than this arrived in the same BLE event
SYS_SAMPLE_S = 1.0
THROTTLE_SAMPLE_S = 5.0
SOAK_PRINT_S = 300


def pct(vals, p):
    if not vals:
        return None
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def fmt(vals, unit="ms"):
    if not vals:
        return "-"
    return f"n={len(vals):<4} p50 {pct(vals, 50):7.1f}  p95 {pct(vals, 95):7.1f}  max {max(vals):7.1f} {unit}"


class Perf:
    def __init__(self, synthetic):
        self.synthetic = synthetic
        self.scenario = "startup"
        self.batch = []
        self.flip_t = None
        self.disp = None
        self.alert_on = False
        self.alert_since = None
        self.last_radar_t = None
        self.ble = {}
        self.q = None
        self.first_flip = threading.Event()
        self.stop = threading.Event()
        self.radar = []            # (t, threat, scenario)
        self.radar_rx = []         # (pi_ms, threat, scenario), stamped when the ble packet arrives
        self.flip_ms = None
        self.flips = []            # (t, alert visible, scenario), only when it changes
        self.alerts = []           # (scenario, kind, latency_ms, pi_ms of the frame)
        self.alert_lengths = {}
        self.render_ms = {}
        self.system = []

    def install(self, mp):
        perf = self

        class PerfQueue(queue.PriorityQueue):
            def get_nowait(self):
                item = super().get_nowait()
                _prio, t_post, _seq, (src, data) = item
                perf.batch.append((src, t_post, data))
                return item

        def make_q(*a, **k):
            perf.q = PerfQueue(*a, **k)
            return perf.q
        mp(main.queue, "PriorityQueue", make_q)

        real_flip = pygame.display.flip

        def flip():
            real_flip()
            perf.flip_t = time.monotonic()
            perf.flip_ms = time.time() * 1000
            perf.first_flip.set()
        mp(pygame.display, "flip", flip)

        real_render = display.SixVisionDisplay.render

        def render(disp):
            perf.disp, perf.flip_t = disp, None
            t0 = time.monotonic()
            real_render(disp)
            perf.after_render(t0)
        mp(display.SixVisionDisplay, "render", render)

        real_on_radar = ble_watchdog.BLEWatchdog.on_radar

        def on_radar(wd, sender, data):
            if len(data) >= 13:
                perf.radar_rx.append((round(time.time() * 1000, 1), int(data[12] != 0), perf.scenario))
            real_on_radar(wd, sender, data)
        mp(ble_watchdog.BLEWatchdog, "on_radar", on_radar)

        real_quit = display.SixVisionDisplay.should_quit
        mp(display.SixVisionDisplay, "should_quit", lambda d: self.stop.is_set() or real_quit(d))

        if self.synthetic:
            # keep the phone side of the BLE worker, replace the ESP side with fake packets
            async def no_esp(_self):
                while True:
                    await ble_watchdog.asyncio.sleep(3600)
            mp(ble_watchdog.BLEWatchdog, "esp_loop", no_esp)

    def alert_visible(self):
        d = display.DISPLAY_DATA
        return bool(d["radar_alert"]) and not d["debug"] and (self.disp is None or self.disp.display_on)

    def after_render(self, t0):
        flip_t, sc = self.flip_t, self.scenario
        if flip_t is not None:
            self.render_ms.setdefault(sc, []).append((flip_t - t0) * 1000)

        first_on = None
        for src, t_post, data in self.batch:
            if src == "radar":
                threat = data.get("tier", 0) > 0
                self.radar.append((t_post, threat, sc))
                self.last_radar_t = t_post
                if threat:
                    first_on = first_on or t_post
            elif src == "ble":
                self.ble = data
        self.batch = []

        if flip_t is None:
            return
        visible = self.alert_visible()
        if visible == self.alert_on:
            return
        self.flips.append((flip_t, visible, sc))
        wall = round(self.flip_ms, 1)
        if visible:
            if first_on is not None:
                self.alerts.append((sc, "on", round((flip_t - first_on) * 1000, 2), wall))
            self.alert_since = flip_t
        else:
            if self.last_radar_t and flip_t - self.last_radar_t > display.RADAR_STALE_S:
                # no packets for a while, the display timed the alert out
                self.alerts.append((sc, "stale_off", round((flip_t - self.last_radar_t) * 1000, 2), wall))
            elif display._last_threat:
                # the alert stays up THREAT_HOLD_S after the display last saw the threat, on purpose.
                # time from the end of that hold
                due = display._last_threat + display.THREAT_HOLD_S
                self.alerts.append((sc, "off", round((flip_t - due) * 1000, 2), wall))
            if self.alert_since:
                self.alert_lengths.setdefault(sc, []).append((flip_t - self.alert_since) * 1000)
        self.alert_on = visible

    def dropped(self, name):
        """Threat runs (threat packets in a row) that never turned the alert on."""
        rx = [r for r in self.radar if r[2] == name]
        ons = [f[0] for f in self.flips if f[1] and f[2] == name]
        count, start, prev = 0, None, False
        for t, threat, _ in rx + [(float("inf"), False, name)]:
            if threat and not prev:
                start = t
            if prev and not threat:
                if not any(start <= o <= t + 0.1 for o in ons) and not self.was_on_at(start):
                    count += 1
            prev = threat
        return count

    def was_on_at(self, t):
        state = False
        for ft, v, _ in self.flips:
            if ft > t:
                break
            state = v
        return state

    def sample_system(self):
        def read(path):
            try:
                with open(path) as f:
                    return f.read()
            except OSError:
                return None

        def cpu_times():
            s = read("/proc/stat")
            if not s:
                return None
            v = [int(x) for x in s.split("\n", 1)[0].split()[1:]]
            return sum(v), v[3] + v[4]

        prev_cpu, prev_proc, prev_t = cpu_times(), os.times(), time.monotonic()
        throttled, last_thr, last_print = None, 0.0, time.monotonic()
        while not self.stop.wait(SYS_SAMPLE_S):
            now = time.monotonic()
            cur_cpu, cur_proc = cpu_times(), os.times()
            row = {"t": round(now, 3), "scenario": self.scenario, "cpu_pct": None}
            if prev_cpu and cur_cpu and cur_cpu[0] > prev_cpu[0]:
                row["cpu_pct"] = round(100.0 * (1 - (cur_cpu[1] - prev_cpu[1]) / (cur_cpu[0] - prev_cpu[0])), 1)
            used = (cur_proc.user + cur_proc.system) - (prev_proc.user + prev_proc.system)
            row["hud_cpu_pct"] = round(100.0 * used / max(now - prev_t, 1e-6), 1)   # 100 = one core
            prev_cpu, prev_proc, prev_t = cur_cpu, cur_proc, now
            temp = read("/sys/class/thermal/thermal_zone0/temp")
            row["temp_c"] = int(temp) / 1000 if temp else None
            freq = read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_cur_freq")
            row["arm_mhz"] = int(freq) // 1000 if freq else None
            row["mem_avail_mb"] = None
            for line in (read("/proc/meminfo") or "").splitlines():
                if line.startswith("MemAvailable:"):
                    row["mem_avail_mb"] = int(line.split()[1]) // 1024
            if now - last_thr >= THROTTLE_SAMPLE_S:
                last_thr = now
                try:
                    out = subprocess.run(["vcgencmd", "get_throttled"], capture_output=True,
                                         text=True, timeout=2).stdout
                    throttled = int(out.strip().split("=")[1], 16)
                except Exception:
                    throttled = None
            row["throttled"] = throttled
            row["esp"] = self.ble.get("esp")
            self.system.append(row)
            if self.scenario == "soak" and now - last_print >= SOAK_PRINT_S:
                last_print = now
                print(f"[PERF] soak: cpu {row['cpu_pct']}%  temp {row['temp_c']} C  {row['arm_mhz']} MHz  "
                      f"throttled {throttled}  alerts {len(self.alert_lengths.get('soak', []))}", flush=True)

    def synthetic_radar(self):
        wd = ble_watchdog.BLEWatchdog(self.q)
        start, cur = time.monotonic(), None
        while not self.stop.is_set():
            if self.scenario != cur:
                cur, start = self.scenario, time.monotonic()
            pkt = self.pattern(cur, time.monotonic() - start)
            if pkt is not None:
                threat, dist = pkt
                wd.on_radar(None, struct.pack("<fff?3x", dist, random.uniform(-20, 20), 6.0, threat))
            time.sleep(0.1 + random.uniform(0, 0.02))

    @staticmethod
    def pattern(name, t):
        if name in ("approach", "full_load", "soak"):
            c = t % 5.0
            return (True, 15.0 - 6.0 * c) if c < 2.0 else (False, 0.0)
        if name == "multi":
            c = t % 1.6
            return (c < 0.8, random.choice([4.0, 9.0, 14.0]))
        if name == "linkdrop":
            return (True, 6.0) if t < 5 else (None if t < 15 else (False, 0.0))
        return (False, 0.0)

    def report(self, out_dir, scenarios):
        os.makedirs(out_dir, exist_ok=True)

        def write(name, header, rows):
            with open(os.path.join(out_dir, name), "w", newline="") as f:
                w = csv.writer(f)
                w.writerow(header)
                w.writerows(rows)
        write("alerts.csv", ["scenario", "kind", "latency_ms", "pi_ms"], self.alerts)
        write("radar.csv", ["pi_ms", "threat", "scenario"], self.radar_rx)
        if self.system:
            write("system.csv", list(self.system[0]), [list(r.values()) for r in self.system])

        lines = [f"BikeHUD radar latency  {time.strftime('%Y-%m-%d %H:%M')}  "
                 f"{'synthetic radar' if self.synthetic else 'real radar'}", ""]
        tot = {"on": [], "off": [], "clear": [], "dropped": 0, "idle_false": None, "flicker": 0,
               "gaps": 0, "minutes": 0.0, "temp": [], "throttled": set()}

        for name in [s[0] for s in scenarios]:
            al = [a for a in self.alerts if a[0] == name]
            rt = [r[0] for r in self.radar if r[2] == name]
            sysr = [r for r in self.system if r["scenario"] == name]
            if not rt and not sysr:
                continue
            gaps = [(b - a) * 1000 for a, b in zip(rt, rt[1:])]
            dur = (rt[-1] - rt[0]) if len(rt) > 1 else 0
            lens = self.alert_lengths.get(name, [])
            on = [a[2] for a in al if a[1] == "on"]
            off = [a[2] for a in al if a[1] == "off"]
            clear = [a[2] for a in al if a[1] == "stale_off"]
            dropped = self.dropped(name)
            flicker = sum(x < FLICKER_MS for x in lens)

            def col(k):
                return [r[k] for r in sysr if r.get(k) is not None]
            thr = {r["throttled"] for r in sysr if r.get("throttled")}

            lines += [f"== {name}",
                      f"  alert on   packet -> screen  {fmt(on)}",
                      f"  alert off  hold end -> screen {fmt(off)}",
                      f"  alert off  link lost         {fmt(clear)}",
                      f"  alerts {len(lens)}  dropped {dropped}  flicker {flicker}  length {fmt(lens)}",
                      f"  radar packets {len(rt)} ({len(rt) / dur if dur else 0:.1f}/s)  gaps >{GAP_MS} ms "
                      f"{sum(g > GAP_MS for g in gaps)}  max gap {max(gaps, default=0):.0f} ms  "
                      f"batched {sum(g < BATCH_MS for g in gaps)}",
                      f"  render     {fmt(self.render_ms.get(name, []))}"]
            if col("hud_cpu_pct"):
                avg = lambda v: sum(v) / len(v) if v else 0  # noqa: E731
                lines.append(
                    f"  cpu avg {avg(col('cpu_pct')):.0f}% max {max(col('cpu_pct'), default=0):.0f}%  "
                    f"hud {avg(col('hud_cpu_pct')):.0f}% of a core  temp max {max(col('temp_c'), default=0):.1f} C  "
                    f"arm min {min(col('arm_mhz'), default='-')} MHz  ram min {min(col('mem_avail_mb'), default='-')} MB  "
                    f"throttled {', '.join(hex(t) for t in thr) or 'no'}")
            lines.append("")

            tot["on"] += on
            tot["off"] += off
            tot["clear"] += clear
            tot["dropped"] += dropped
            tot["flicker"] += flicker
            tot["temp"] += col("temp_c")
            tot["throttled"] |= thr
            if name == "idle":
                tot["idle_false"] = len(lens)
            if name != "linkdrop":
                tot["gaps"] += sum(g > GAP_MS for g in gaps)
                tot["minutes"] += dur / 60

        pi95 = pct(tot["on"], 95)
        if pi95 is not None:
            lo = ESP_DETECT_MS[0] + BLE_MS[0] + pct(tot["on"], 50)
            hi = ESP_DETECT_MS[1] + BLE_MS[1] + pi95
            lines += [f"== estimated vehicle -> alert on screen: {lo:.0f}-{hi:.0f} ms",
                      f"  esp detect {ESP_DETECT_MS[0]}-{ESP_DETECT_MS[1]} + ble {BLE_MS[0]}-{BLE_MS[1]} (estimates) "
                      f"+ pi {pct(tot['on'], 50):.0f}-{pi95:.0f} (measured), projector not included", ""]

        R = REQUIREMENTS
        checks = [
            ("alert on p95", pi95, R["on_p95_ms"], "ms"),
            ("alert off p95", pct(tot["off"], 95), R["off_p95_ms"], "ms"),
            ("alert off after link lost, max", max(tot["clear"], default=None), R["clear_max_ms"], "ms"),
            ("dropped alerts", tot["dropped"] if self.radar else None, R["dropped"], ""),
            ("idle false alerts", tot["idle_false"], R["idle_false_alerts"], ""),
            ("flicker", tot["flicker"] if self.radar else None, R["flicker"], ""),
            ("radar gaps per min", tot["gaps"] / tot["minutes"] if tot["minutes"] else None, R["gaps_per_min"], ""),
            ("temp max", max(tot["temp"], default=None), R["temp_max_c"], "C"),
            ("throttled", max(tot["throttled"], default=0) if tot["temp"] else None, R["throttled"], ""),
        ]
        failed = missing = 0
        lines.append("== requirements (REQUIREMENTS at the top of hud_perf.py)")
        for label, val, limit, unit in checks:
            if val is None or limit is None:
                verdict, shown = "NO DATA", "-"
                missing += limit is not None
            else:
                verdict = "PASS" if val <= limit else "FAIL"
                failed += verdict == "FAIL"
                shown = f"{val:.1f}" if isinstance(val, float) else str(val)
            lines.append(f"  {verdict:<8} {label:<32} {shown:>8} {unit:<3} (limit {limit} {unit})")
        result = f"{failed} FAILED" if failed else "ALL PASS"
        if missing:
            result += f" ({missing} not measured)"
        lines.append("\n" + result)

        text = "\n".join(lines)
        with open(os.path.join(out_dir, "summary.txt"), "w") as f:
            f.write(text + "\n")
        print("\n" + text)
        print(f"Saved to {out_dir}/")
        return failed


def clock_server():
    """Answers bridge.py's clock pings with this pi's time, so the two logs can be lined up."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(("0.0.0.0", 5005))
    except OSError as e:
        print(f"[PERF] clock server off: {e}", flush=True)
        return
    while True:
        _, addr = sock.recvfrom(16)
        sock.sendto(struct.pack("<d", time.time()), addr)


def drive(perf, scenarios, prompt):
    try:
        if not perf.first_flip.wait(30):
            print("[PERF] HUD never drew a frame")
            return
        if perf.synthetic:
            threading.Thread(target=perf.synthetic_radar, daemon=True).start()
        # HUD starts on the debug screen, which doesn't show the radar alert. long press to leave it
        post(perf.q, 4, "encoder", {"action": HUDAction.LONG_PRESS, "cmd": "toggle_debug"})
        time.sleep(3)
        for i, (name, secs, real_text, synth_text) in enumerate(scenarios, 1):
            perf.scenario = "between"
            print(f"\n[PERF] {i}/{len(scenarios)} {name} ({secs}s): "
                  f"{synth_text if perf.synthetic else real_text}", flush=True)
            if prompt:
                input("[PERF] press Enter to start ")
            perf.scenario = name
            end = time.monotonic() + secs
            while time.monotonic() < end and not perf.stop.is_set():
                time.sleep(0.5)
            print(f"[PERF] {name} done", flush=True)
    finally:
        perf.stop.set()


def run():
    ap = argparse.ArgumentParser(description="Radar latency test on the Pi")
    ap.add_argument("--synthetic", action="store_true", help="scripted radar, ESP link off")
    ap.add_argument("--only", help="scenarios to run: " + ",".join(s[0] for s in SCENARIOS))
    ap.add_argument("--soak", type=float, metavar="MIN", help="one ride of MIN minutes instead of the scenarios")
    ap.add_argument("--no-prompt", action="store_true", help="don't wait for Enter between scenarios")
    ap.add_argument("--window", action="store_true", help="640x360 window instead of fullscreen")
    ap.add_argument("--out", default=f"perf_{time.strftime('%Y%m%d_%H%M%S')}")
    args = ap.parse_args()

    if args.soak:
        scenarios = [("soak", int(args.soak * 60), "Ride normally on the helmet battery.",
                      "approach pattern the whole time")]
    elif args.only:
        scenarios = [s for s in SCENARIOS if s[0] in args.only.split(",")]
    else:
        scenarios = SCENARIOS

    perf = Perf(args.synthetic)
    patched = []

    def mp(obj, name, val):
        patched.append((obj, name, getattr(obj, name)))
        setattr(obj, name, val)
    perf.install(mp)
    sys.argv = ["main.py"] + (["--window"] if args.window else [])

    # own process so it answers right away instead of waiting on the hud for the GIL
    clock = multiprocessing.Process(target=clock_server, daemon=True)
    clock.start()
    threading.Thread(target=perf.sample_system, daemon=True).start()
    threading.Thread(target=drive, args=(perf, scenarios, not args.no_prompt), daemon=True).start()
    failed = 0
    try:
        main.main()
    finally:
        perf.stop.set()
        for obj, name, val in reversed(patched):
            setattr(obj, name, val)
        clock.terminate()
        failed = perf.report(args.out, scenarios)
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    run()
