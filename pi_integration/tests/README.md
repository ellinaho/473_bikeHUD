# Latency tests

Radar is the priority, GPS and nav are measured too.

```
radar:  detecting frame -> ESP alert -> BLE -> HUD Pi -> alert drawn
gps:    GPS fix -> reading on the HUD Pi -> on screen
nav:    phone packet arrives on the HUD Pi -> on screen
```

- **pytest:** HUD Pi only, no hardware.
- **Full system test:** everything hooked up and running. Measures all of the above.

## pytest (no hardware, runs anywhere)

```bash
pip install pytest
python -m pytest pi_integration/tests -v -s
BIKEHUD_REAL_DISPLAY=1 python -m pytest pi_integration/tests -v -s   # on the Pi's real screen, stop the service first
```

There are two tests, and the run takes about 1.5 min.

**`test_decoder`** checks the packet decoding:
- 13, 16 and 20 byte packets
- clear packets
- short packets are ignored
- radar comes out of the queue before other events

**`test_radar_latency`** runs the real main loop and the real radar decoder under load like the real HUD: GPS and nav updates, knob changes, and threads waking up like the real workers. A fake ESP sends a scripted radar timeline at 10 Hz in these phases:

| Phase | What happens |
|---|---|
| `quiet` | clear packets only |
| `normal` | threat and clear switching |
| `dropout` | threats with a short clear gap, the alert should stay up through it |
| `bursts` | 2-4 packets at once, like one BLE event |
| `one_frame` | threats that last a single radar frame |
| `small_speed` | normal switching with speed info in the small view |
| `link_drop` | the radar goes quiet mid-alert, then comes back |

The display keeps the alert up for `THREAT_HOLD_S` (1 s) after the threat stops, so it doesn't flicker. "Off" is timed from the end of that hold.

Every packet and frame is logged, and the test fails if:
- the p95 from packet to frame is over the limit (default 67 ms, two frames at 30 fps)
- a threat never reaches the screen
- the alert comes on after a clear packet
- the alert clears before the hold is over
- the alert doesn't clear `RADAR_STALE_S + THREAT_HOLD_S` (1.5 s) after the radar goes quiet, or clears before that

These env variables change the settings:
- `BIKEHUD_LATENCY_SAMPLES`: on/off cycles in the normal phase (default 20)
- `BIKEHUD_LATENCY_BUDGET_MS`: the p95 limit in ms
- `BIKEHUD_CPU_STRESS=1`: replaces the worker load with two threads running Python nonstop (worst case)
- `BIKEHUD_LATENCY_CSV`: a file to write every sample to

## Full system test (everything hooked up)

Everything runs for real:
- radar -> Zero W bridge -> ESP -> BLE -> HUD Pi
- GPS on the HUD Pi
- phone navigating a route
- knob and display

`hud_perf.py` is the HUD for the test: it runs the normal HUD code with timing added, so stop the `bikehud` service first.

| Script | Runs on | What it logs |
|---|---|---|
| `esp_integration/bridge.py --log --pi` | Zero W | each radar frame and each ESP answer, plus the clock offset to the Zero 2 W every 10 s (via `clock_ping.py`) |
| `pi_integration/tests/hud_perf.py` | Zero 2 W | radar packets, alerts drawn, GPS and nav to screen, render time, CPU, temp. Answers the clock pings |
| `pi_integration/tests/join_latency.py` | either | lines the two logs up into the radar chain, with percentiles |

Both Pis need to be on the same network (Tailscale works, check `tailscale ping` says direct). The Zero 2 W clock should be on NTP (`timedatectl`) for the GPS fix time to mean anything.

```bash
# 1. zero 2 w (HUD), start first
systemctl --user stop bikehud
python pi_integration/tests/hud_perf.py --only ride

# 2. zero w (bridge)
systemctl --user stop radar_bridge
python3 esp_integration/bridge.py --log bridge_log.csv --pi <zero 2 w address>

# 3. press Enter in hud_perf. for 5 min: phone navigating, walk toward the radar
#    from ~5 m and back out of view, every ~10 s (30+ times). Ctrl+C the bridge when hud_perf ends

# 4. copy bridge_log.csv to the zero 2 w, then there:
python pi_integration/tests/join_latency.py --bridge bridge_log.csv --pi perf_<time>

# 5. put things back
systemctl --user start bikehud        # zero 2 w
systemctl --user start radar_bridge   # zero w
```

Other scenarios: `idle` (nothing in front of the radar, checks false alerts) and `linkdrop` (turn the ESP off mid-alert). Run all three with no `--only`. `--synthetic` fakes the radar on the HUD Pi only.

### What you get

Radar latency is from detection (the radar frame the ESP alerts on) to the alert drawn:
- **esp:** that frame arrives at the Zero W -> ESP's `THREAT_DETECTED` comes back (UART both ways + ESP parsing)
- **ble:** ESP answer -> HUD Pi gets the packet. Also measured for every packet, not just alerts
- **hud:** packet -> alert drawn
- **LATENCY:** esp + ble + hud

Also printed, but not part of latency: **detect**, first frame with an approaching target -> ESP alert. That's the ESP's approach filter waiting ~0.5 s on purpose.

GPS and nav (in `hud_perf.py`'s summary):
- **gps reading -> on screen**, and **gps fix -> reading** (GPS module + UART, needs NTP)
- **nav packet -> on screen**, including the BLE watchdog's wait for its 1 s poll

Files for charts, all in `perf_<time>/`:
- `percentiles.csv` (HUD Pi) and `radar_percentiles.csv` (radar chain): p50 / p90 / p95 / p99 / max per step
- every sample: `legs.csv` (per alert), `ble.csv` (per packet), `alerts.csv`, `radar.csv`, `gps.csv`, `nav.csv`, `system.csv`

Aim for 30+ alerts. With fewer, p95 is basically the slowest one.

How accurate it is:
- **Clock offset:** about ±(best round trip / 2), printed at the top.
- **ESP answer:** the Zero W reads it after UART, so ble reads slightly low and esp slightly high.
- **Not included:** the radar's own time to see the target (up to one 100 ms frame + processing), and the projector.
