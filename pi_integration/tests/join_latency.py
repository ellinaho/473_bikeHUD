"""
Lines up the ESP log from bridge.py with the pi log from hud_perf.py and prints the
latency of each leg for every alert change:

  esp sends packet  --ble-->  pi gets packet  --pi-->  alert on screen
  (bridge.py --log)           (radar.csv)              (alerts.csv)

The two machines have different clocks. bridge.py --pi measures the offset between them
every 10 s, and this script uses the closest measurement for each event.

Usage:
  python pi_integration/tests/join_latency.py --esp esp_log.csv --pi perf_20261206_120000

Copy esp_log.csv from the laptop to the pi (or the perf folder to the laptop) first.
Writes legs.csv into the perf folder.
"""

import argparse
import bisect
import csv
import os
import statistics

MATCH_MS = 1000     # a leg longer than this is treated as no match
EARLY_MS = 20       # allow the pi packet to look slightly "before" the esp line (clock error)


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


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--esp", required=True, help="csv from bridge.py --log")
    ap.add_argument("--pi", required=True, help="perf_<time> folder from hud_perf.py")
    args = ap.parse_args()

    esp, offsets = [], []
    with open(args.esp) as f:
        for r in csv.DictReader(f):
            if r["event"] == "OFFSET":
                offsets.append((float(r["laptop_ms"]), float(r["pi_offset_ms"]), float(r["rtt_ms"])))
            else:
                esp.append((float(r["laptop_ms"]), r["event"] == "THREAT_DETECTED"))
    if not offsets:
        raise SystemExit("no clock offsets in the esp log, run bridge.py with --pi <pi address>")
    off_times = [o[0] for o in offsets]

    def to_pi(laptop_ms):
        i = bisect.bisect_left(off_times, laptop_ms)
        near = min((j for j in (i - 1, i) if 0 <= j < len(offsets)), key=lambda j: abs(off_times[j] - laptop_ms))
        return laptop_ms + offsets[near][1]

    with open(os.path.join(args.pi, "radar.csv")) as f:
        rx = [(float(r["pi_ms"]), r["threat"] == "1") for r in csv.DictReader(f)]
    with open(os.path.join(args.pi, "alerts.csv")) as f:
        screen = sorted((float(r["pi_ms"]), r["kind"] == "on") for r in csv.DictReader(f)
                        if r["kind"] in ("on", "off"))

    esp_changes = [(to_pi(ms), state) for ms, state in changes(esp)]
    rx_changes = changes(rx)

    rows, lost = [], 0
    for esp_ms, state in esp_changes:
        rx_ms = first_after(rx_changes, esp_ms, state, EARLY_MS)
        if rx_ms is None:
            lost += 1
            continue
        scr_ms = first_after(screen, rx_ms, state)
        rows.append((round(esp_ms, 1), "on" if state else "off", round(rx_ms - esp_ms, 2),
                     round(scr_ms - rx_ms, 2) if scr_ms else "", round(scr_ms - esp_ms, 2) if scr_ms else ""))

    with open(os.path.join(args.pi, "legs.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["esp_pi_ms", "change", "ble_ms", "pi_ms", "esp_to_screen_ms"])
        w.writerows(rows)

    rtts = [o[2] for o in offsets]
    offs = [o[1] for o in offsets]
    print(f"clock offset: {len(offsets)} measurements, drift {max(offs) - min(offs):.1f} ms, "
          f"best rtt {min(rtts):.1f} ms (error about +/- {min(rtts) / 2:.1f} ms)")
    for kind in ("on", "off"):
        sel = [r for r in rows if r[1] == kind]
        print(f"\nalert {kind} ({len(sel)} changes)")
        print(f"  ble        esp -> pi       {fmt([r[2] for r in sel])}")
        print(f"  pi         pi -> screen    {fmt([r[3] for r in sel if r[3] != ''])}")
        print(f"  total      esp -> screen   {fmt([r[4] for r in sel if r[4] != ''])}")
    neg = sum(1 for r in rows if r[2] < 0)
    if neg:
        print(f"\n{neg} ble times are negative, the clock offset is off. check rtt and drift above")
    if lost:
        print(f"\n{lost} esp changes never showed up on the pi")
    print(f"\nesp line timing comes from usb serial, which adds a few ms, so ble reads a little low.")
    print(f"saved {os.path.join(args.pi, 'legs.csv')}")


if __name__ == "__main__":
    main()
