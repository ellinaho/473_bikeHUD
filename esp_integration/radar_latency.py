"""
Radar latency from the bridge log (bridge.py --log on the pi zero w).

  detecting frame arrives  -->  esp answer (THREAT_DETECTED / CLEAR)
  (FRAME row)                   (comes back over the uart)

  esp       frame -> esp answer for the same frame (uart both ways + esp parsing)
  detect    first approaching frame -> THREAT_DETECTED. the esp's approach filter waits
            ~0.5 s on purpose, so this is reported but isn't latency

Detection -> alert drawn = esp (here) + ble (estimate) + hud (measured with hud_perf.py).

Usage (on the zero w):
  python3 esp_integration/bridge.py --log bridge_log.csv     # walk toward the radar, Ctrl+C
  python3 esp_integration/radar_latency.py bridge_log.csv

Writes radar_latency.csv next to the log.
"""

import bisect
import csv
import os
import statistics
import sys

FRAME_MS = 300      # an esp answer more than this after the last frame isn't for that frame
GAP_FRAMES = 5      # same as radar.cpp: frames without a target before a track is dropped
BLE_MS = (15, 50)   # esp -> hud pi over ble, estimate (connection interval)
HUD_MS = (73, 89)   # hud pi gets packet -> alert drawn, p50 / p95 from hud_perf.py at 1080p


def pct(vals, p):
    s = sorted(vals)
    return s[min(len(s) - 1, int(round(p / 100 * (len(s) - 1))))]


def fmt(vals):
    if not vals:
        return "-"
    return f"n={len(vals):<4} p50 {statistics.median(vals):6.1f}  p95 {pct(vals, 95):6.1f}  max {max(vals):6.1f} ms"


def changes(rows):
    """Keep only the rows where the state flips. rows: (ms, state)."""
    out, prev = [], None
    for ms, state in rows:
        if state != prev:
            out.append((ms, state))
        prev = state
    return out


def approach_start(frames, frame_times, t):
    """First frame of the run of approaching frames that led to the alert at time t."""
    i = bisect.bisect_right(frame_times, t) - 1
    start, misses = None, 0
    while i >= 0 and misses <= GAP_FRAMES:
        if frames[i][1] > 0:
            start, misses = frames[i][0], 0
        else:
            misses += 1
        i -= 1
    return start


def main(path):
    frames, esp = [], []
    with open(path) as f:
        for r in csv.DictReader(f):
            t = float(r["bridge_ms"])
            if r["event"] == "FRAME":
                frames.append((t, int(r["approaching"])))
            else:
                esp.append((t, r["event"] == "THREAT_DETECTED"))
    frames.sort()
    esp.sort()
    frame_times = [f[0] for f in frames]
    if not frames:
        raise SystemExit("no FRAME rows in the log, is the radar sending?")

    def frame_before(t):
        i = bisect.bisect_right(frame_times, t) - 1
        return frame_times[i] if i >= 0 and t - frame_times[i] <= FRAME_MS else None

    # every frame: frame -> esp answer
    every = [t - fb for t, _ in esp if (fb := frame_before(t)) is not None]

    # every alert: the frame it fired on, and how long the approach filter waited
    rows = []
    for t, state in changes(esp)[1:]:   # the first row is the starting state, not a change
        if not state:
            continue
        fb = frame_before(t)
        start = approach_start(frames, frame_times, t)
        rows.append((round(t, 1), round(t - fb, 1) if fb is not None else "",
                     round(t - start, 1) if start is not None else ""))

    out = os.path.join(os.path.dirname(os.path.abspath(path)), "radar_latency.csv")
    with open(out, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["bridge_ms", "esp_ms", "detect_ms"])
        w.writerows(rows)

    gaps = [b - a for a, b in zip(frame_times, frame_times[1:])]
    alert_esp = [r[1] for r in rows if r[1] != ""]
    print(f"radar frames: {len(frames)}, gap p50 {statistics.median(gaps) if gaps else 0:.1f} ms, "
          f"max {max(gaps) if gaps else 0:.1f} ms")
    print(f"esp answers: {len(esp)} for {len(frames)} frames\n")
    print(f"  esp     frame -> esp answer, every frame   {fmt(every)}")
    print(f"  esp     frame -> esp alert, alerts only    {fmt(alert_esp)}")
    print(f"  detect  approach -> esp alert (filter)     {fmt([r[2] for r in rows if r[2] != ''])}  not latency")

    if alert_esp:
        lo = statistics.median(alert_esp) + BLE_MS[0] + HUD_MS[0]
        hi = pct(alert_esp, 95) + BLE_MS[1] + HUD_MS[1]
        print(f"\ndetection -> alert drawn: about {lo:.0f}-{hi:.0f} ms")
        print(f"  esp {statistics.median(alert_esp):.0f}-{pct(alert_esp, 95):.0f} (measured) "
              f"+ ble {BLE_MS[0]}-{BLE_MS[1]} (estimate) + hud {HUD_MS[0]}-{HUD_MS[1]} (hud_perf.py)")
    print("\nnot included: the radar's own time to see the target (up to one 100 ms frame + processing).")
    print(f"saved {out}")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python3 radar_latency.py bridge_log.csv")
    main(sys.argv[1])
