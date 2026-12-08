"""
Lines up the bridge log (bridge.py --log, on the pi zero w) with the HUD log (hud_perf.py,
on the pi zero 2 w) and prints the latency of each step for every alert change:

  detecting frame arrives  -->  esp answer  --ble-->  HUD gets packet  -->  on screen
  (FRAME row)                   (THREAT_DETECTED       (radar.csv)            (alerts.csv)
                                 / CLEAR row)

  esp       frame -> esp answer for the same frame (uart both ways + esp parsing)
  ble       esp answer -> HUD pi gets the packet
  hud       HUD pi gets the packet -> alert drawn
  latency   detecting frame -> alert drawn (esp + ble + hud)

Also printed, not part of latency:
  detect    first approaching frame -> THREAT_DETECTED. the esp's approach filter waits ~0.5 s on purpose

The two pis have different clocks. bridge.py --pi measures the offset between them
every 10 s, and this script draws a straight line between measurements for each event.
Bluetooth is also timed for every threat packet, matched by its distance value.

Usage:
  python pi_integration/tests/join_latency.py --bridge bridge_log.csv --pi perf_20261206_120000
  python pi_integration/tests/join_latency.py --bridge bridge_log.csv     (zero w steps only)

Writes legs.csv next to the bridge log (or into the perf folder).
"""

import argparse
import bisect
import csv
import os
import statistics

MATCH_MS = 1000     # a step longer than this is treated as no match
EARLY_MS = 20       # allow the HUD packet to look slightly "before" the esp line (clock error)
FRAME_MS = 300      # an esp answer more than this after the last frame isn't for that frame
GAP_FRAMES = 5      # same as radar.cpp: frames without a target before a track is dropped
PERCENTILES = (50, 90, 95, 99)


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


def first_after(rows, t0, state, early=0.0):
    i = bisect.bisect_left(rows, (t0 - early,))
    for ms, s in rows[i:]:
        if ms - t0 > MATCH_MS:
            return None
        if s == state:
            return ms
    return None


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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--bridge", required=True, help="csv from bridge.py --log")
    ap.add_argument("--pi", help="perf_<time> folder from hud_perf.py")
    ap.add_argument("--out", help="folder for the joined csvs (default: the --pi folder)")
    args = ap.parse_args()

    frames, esp, offsets = [], [], []
    with open(args.bridge) as f:
        for r in csv.DictReader(f):
            t = float(r["bridge_ms"])
            if r["event"] == "OFFSET":
                offsets.append((t, float(r["pi_offset_ms"]), float(r["rtt_ms"])))
            elif r["event"] == "FRAME":
                frames.append((t, int(r["approaching"])))
            else:
                threat = r["event"] == "THREAT_DETECTED"
                esp.append((t, threat, float(r["dist_m"]) if threat and r["dist_m"] else None))
    frames.sort()
    esp.sort()
    frame_times = [f[0] for f in frames]
    if not frames:
        raise SystemExit("no FRAME rows in the bridge log, is the radar sending?")

    # esp: each answer vs the frame just before it
    esp_ms = []
    for t, _, _ in esp:
        i = bisect.bisect_right(frame_times, t) - 1
        if i >= 0 and t - frame_times[i] <= FRAME_MS:
            esp_ms.append(t - frame_times[i])

    def to_pi(ms):
        # straight line between the two offset measurements around this time (clocks drift slowly)
        i = bisect.bisect_left(off_times, ms)
        if i == 0:
            return ms + offsets[0][1]
        if i == len(offsets):
            return ms + offsets[-1][1]
        (ta, oa, _), (tb, ob, _) = offsets[i - 1], offsets[i]
        return ms + oa + (ob - oa) * (ms - ta) / (tb - ta)

    rx_all, rx_changes, screen, ble_every = [], [], [], []
    if args.pi:
        if not offsets:
            raise SystemExit("no clock offsets in the bridge log, run bridge.py with --pi <HUD pi address>")
        off_times = [o[0] for o in offsets]
        with open(os.path.join(args.pi, "radar.csv")) as f:
            rx_rows = list(csv.DictReader(f))
        rx_all = sorted((float(r["pi_ms"]), r["threat"] == "1") for r in rx_rows)
        rx_changes = changes(rx_all)
        # ble for every threat packet: the distance changes every frame, so it ties each packet
        # the HUD got to the esp line that sent it. clear packets all look the same, so they're skipped
        if rx_rows and "dist_m" in rx_rows[0]:
            rx_threat = sorted((float(r["pi_ms"]), float(r["dist_m"])) for r in rx_rows if r["threat"] == "1")
            j = 0
            for t, state, dist in esp:
                if not state or dist is None:
                    continue
                t_pi = to_pi(t)
                while j < len(rx_threat) and rx_threat[j][0] < t_pi - EARLY_MS:
                    j += 1
                k = j
                while k < len(rx_threat) and rx_threat[k][0] - t_pi <= MATCH_MS:
                    if abs(rx_threat[k][1] - dist) < 0.011:
                        ble_every.append(round(rx_threat[k][0] - t_pi, 1))
                        j = k + 1
                        break
                    k += 1
        with open(os.path.join(args.pi, "alerts.csv")) as f:
            screen = sorted((float(r["pi_ms"]), r["kind"] == "on") for r in csv.DictReader(f)
                            if r["kind"] in ("on", "off"))

    rows, lost = [], 0
    rx_window = (rx_all[0][0], rx_all[-1][0]) if rx_all else None
    for t, state in changes([(e[0], e[1]) for e in esp])[1:]:   # the first row is the starting state
        start = approach_start(frames, frame_times, t) if state else None
        detect = round(t - start, 1) if start is not None else ""
        i = bisect.bisect_right(frame_times, t) - 1
        frame_t = frame_times[i] if i >= 0 and t - frame_times[i] <= FRAME_MS else None
        esp_step = round(t - frame_t, 1) if frame_t is not None else ""
        ble = hud = total = ""
        if args.pi:
            esp_pi = to_pi(t)
            if not rx_window or not rx_window[0] <= esp_pi <= rx_window[1]:
                continue   # the HUD test wasn't running yet / anymore
            rx = first_after(rx_changes, esp_pi, state, EARLY_MS)
            if rx is None:
                lost += 1
            else:
                ble = round(rx - esp_pi, 1)
                scr = first_after(screen, rx, state)
                if scr:
                    hud = round(scr - rx, 1)
                    if frame_t is not None:
                        total = round(scr - to_pi(frame_t), 1)
        rows.append((round(t, 1), "on" if state else "off", detect, esp_step, ble, hud, total))

    out_dir = args.out or args.pi or os.path.dirname(os.path.abspath(args.bridge))
    os.makedirs(out_dir, exist_ok=True)
    with open(os.path.join(out_dir, "legs.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["bridge_ms", "change", "detect_ms", "esp_ms", "ble_ms", "hud_ms", "latency_ms"])
        w.writerows(rows)
    if ble_every:
        with open(os.path.join(out_dir, "ble.csv"), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ble_ms"])
            w.writerows([v] for v in ble_every)

    gaps = [b - a for a, b in zip(frame_times, frame_times[1:])]
    print(f"radar frames: {len(frames)}, gap p50 {statistics.median(gaps) if gaps else 0:.1f} ms, "
          f"max {max(gaps) if gaps else 0:.1f} ms")
    print(f"esp answers: {len(esp)} for {len(frames)} frames")
    print(f"  esp        frame -> esp answer       {fmt(esp_ms)}")
    if offsets:
        rtts = [o[2] for o in offsets]
        offs = [o[1] for o in offsets]
        print(f"clock offset: {len(offsets)} measurements, drift {max(offs) - min(offs):.1f} ms, "
              f"best rtt {min(rtts):.1f} ms (error about +/- {min(rtts) / 2:.1f} ms)")
    def col(sel, k):
        return [r[k] for r in sel if r[k] != ""]

    on = [r for r in rows if r[1] == "on"]
    off = [r for r in rows if r[1] == "off"]
    print(f"\nalert on ({len(on)} alerts)")
    print(f"  esp        frame -> esp alert      {fmt(col(on, 3))}")
    if args.pi:
        print(f"  ble        esp -> HUD pi           {fmt(col(on, 4))}")
        print(f"  hud        HUD pi -> drawn         {fmt(col(on, 5))}")
        print(f"  LATENCY    detection -> drawn      {fmt(col(on, 6))}")
    print(f"  (detect    approach -> esp alert   {fmt(col(on, 2))}, filter wait, not in latency)")
    if args.pi:
        print(f"\nalert off ({len(off)} clears)")
        print(f"  ble        esp -> HUD pi           {fmt(col(off, 4))}")
        print(f"  hud        HUD pi -> gone          {fmt(col(off, 5))}  (includes the HUD's 1 s hold)")
    if args.pi:
        n_threat = sum(1 for e in esp if e[1])
        print(f"\nevery threat packet: {len(ble_every)} of {n_threat} matched on the HUD pi"
              + ("" if ble_every else " (needs dist_m in radar.csv, from the new hud_perf.py)"))
        print(f"  ble        esp -> HUD pi           {fmt(ble_every)}")

    # percentiles of each step, for charts
    metrics = [("esp: frame -> esp answer (every frame)", esp_ms),
               ("ble: esp -> HUD pi (every threat packet)", ble_every),
               ("esp: frame -> esp alert", col(on, 3)),
               ("ble: esp alert -> HUD pi", col(on, 4)),
               ("hud: HUD pi -> alert drawn", col(on, 5)),
               ("LATENCY: detection -> alert drawn", col(on, 6)),
               ("detect: approach -> esp alert (filter)", col(on, 2))]
    prows = [[label, len(v)] + [round(pct(v, p), 1) for p in PERCENTILES] + [round(max(v), 1)]
             for label, v in metrics if v]
    with open(os.path.join(out_dir, "radar_percentiles.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["metric", "n"] + [f"p{p}" for p in PERCENTILES] + ["max"])
        w.writerows(prows)
    print(f"\n{'percentiles (ms)':<40} {'n':>5} " + " ".join(f"{'p' + str(p):>7}" for p in PERCENTILES)
          + f" {'max':>7}")
    for r in prows:
        print(f"{r[0]:<40} {r[1]:>5} " + " ".join(f"{v:>7.1f}" for v in r[2:]))

    neg = sum(1 for r in rows if r[4] != "" and r[4] < 0) + sum(1 for v in ble_every if v < 0)
    if neg:
        print(f"\n{neg} ble times are negative, the clock offset is off. check rtt and drift above")
    if lost:
        print(f"\n{lost} esp changes never showed up on the HUD pi")
    if len(on) < 30:
        print(f"\nonly {len(on)} alerts. for a solid p95 get 30+ (walk toward the radar more times)")
    print("\nnot included: the radar's own time to see the target (up to one 100 ms frame + processing).")
    print(f"saved legs.csv, {'ble.csv, ' if ble_every else ''}radar_percentiles.csv in {out_dir}")


if __name__ == "__main__":
    main()
