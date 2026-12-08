# Radar latency tests

These cover the Pi side of the radar path: radar packet received over BLE → alert on screen.

```
detecting frame -> ESP alert -> BLE -> Pi packet -> flip() -> screen
    ~15-30 ms (est.)     ~15-50 ms (est.)  measured here
```

The ESP and BLE parts are estimates here. The Zero W bridge test below measures them.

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

## hud_perf.py (on the Pi, full product running)

This runs the whole HUD (GPS, BLE, knob, display) and measures radar latency while you go through the scenarios.

```bash
systemctl --user stop bikehud
python pi_integration/tests/hud_perf.py                # real radar, guided scenarios
python pi_integration/tests/hud_perf.py --synthetic    # scripted radar, ESP link off
python pi_integration/tests/hud_perf.py --soak 90      # 90 min ride on the battery
systemctl --user start bikehud
```

The scenarios are `idle`, `approach` and `linkdrop`. Each one reports:
- alert on/off latency
- time to clear after the link drops
- dropped and false alerts, and flicker
- radar packet rate and gaps
- render time
- CPU, temperature, clock speed, throttling and RAM

The summary ends with an estimate of detection -> alert drawn, and a PASS/FAIL list. The limits are in `REQUIREMENTS` at the top of `hud_perf.py` (placeholders for now). Results are saved to `perf_<time>/`.

Run `--synthetic` before and after a change to compare it with the same input every time.

## Radar latency on the Pi Zero W bridge (esp_integration/radar_latency.py)

The Pi Zero W runs `bridge.py`: radar over USB, ESP over UART (Pi GPIO14 TX -> ESP IO26, GPIO15 RX <- ESP IO25, `/dev/serial0` at 921600). The HUD isn't needed for this.

`bridge.py --log` saves, in ms:
- when each radar frame arrives, with how many points are approaching
- when the ESP's `THREAT_DETECTED` / `CLEAR` answer comes back

```bash
# on the zero w. stop the service so the ports are free
systemctl --user stop radar_bridge
python3 esp_integration/bridge.py --log bridge_log.csv
# walk toward the radar ~10 times, out of view in between, then Ctrl+C
python3 esp_integration/radar_latency.py bridge_log.csv
systemctl --user start radar_bridge
```

It prints:
- **esp:** detecting frame arrives -> ESP's `THREAT_DETECTED` comes back (UART both ways + ESP parsing). Measured.
- **detect:** first approaching frame -> ESP alert. The approach filter waits ~0.5 s on purpose, so it's reported but isn't latency.
- **detection -> alert drawn:** esp (measured) + BLE (15-50 ms estimate) + HUD (73-89 ms, from `hud_perf.py`, set in `HUD_MS`).

How accurate it is:
- **ESP answer:** the Zero W reads it after it crosses the UART, so esp reads a little high.
- **Not included:** the radar's own time to see the target (up to one 100 ms frame + processing).
