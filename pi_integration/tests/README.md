# Radar latency tests

These cover the Pi side of the radar path: radar packet received over BLE → alert on screen.

```
vehicle -> radar + ESP filter -> BLE -> Pi packet -> flip() -> screen
           ~200-300 ms (est.)    ~15-50 ms (est.)  measured here
```

The ESP and BLE parts are estimates and aren't measured here:
- **ESP:** each radar frame takes 100 ms, and the confirm filter needs 3 frames in a row.
- **BLE:** the BlueZ connection interval is 30-50 ms.

## pytest (no hardware, runs anywhere)

```bash
pip install pytest
python -m pytest pi_integration/tests -v
BIKEHUD_REAL_DISPLAY=1 python -m pytest pi_integration/tests -v   # on the Pi's real screen, stop the service first
```

The tests run the real main loop and the real radar decoder, with a fake ESP sending packets at 10 Hz.

| Test | What it checks |
|---|---|
| decoder tests | packet sizes, clear packets, short packets ignored, radar first in the queue |
| `radar_only` | alert on/off latency |
| `with_gps_and_nav` | same, while GPS and nav updates also redraw the screen |
| `with_worker_load` | same, with threads waking up like the real workers |
| `with_cpu_stress` | worst case: two threads running Python nonstop (own limit, default 150 ms) |
| `burst_packets` | several packets arriving at once, like one BLE event |
| `each_mode` | alert shows in modes 0, 1 and 2 |
| `single_packet_threat` | a one-frame threat still reaches the screen |
| `no_alert_from_clear_packets` | no false alert |
| `alert_clears_when_radar_link_drops` | alert clears 0.5 s after the radar goes quiet, not before |
| `alert_comes_back_after_link_returns` | normal latency after a dropout |

The p95 limit defaults to 67 ms (two frames at 30 fps). These env variables change the settings:
- `BIKEHUD_LATENCY_SAMPLES`: on/off cycles per test (default 20)
- `BIKEHUD_LATENCY_BUDGET_MS`: the p95 limit in ms
- `BIKEHUD_STRESS_BUDGET_MS`: the limit for the CPU stress test
- `BIKEHUD_LATENCY_CSV`: a file to append every sample to

## hud_perf.py (on the Pi, full product running)

This runs the whole HUD (GPS, BLE, knob, display) and measures radar latency while you go through the scenarios.

```bash
systemctl --user stop bikehud
python pi_integration/tests/hud_perf.py                # real radar, guided scenarios
python pi_integration/tests/hud_perf.py --synthetic    # scripted radar, ESP link off
python pi_integration/tests/hud_perf.py --soak 90      # 90 min ride on the battery
systemctl --user start bikehud
```

The scenarios are `idle`, `approach`, `static`, `multi`, `full_load` and `linkdrop`. Each one reports:
- alert on/off latency
- time to clear after the link drops
- dropped and false alerts, and flicker
- radar packet rate and gaps
- render time
- CPU, temperature, clock speed, throttling and RAM

The summary ends with an estimate of the total time from a vehicle appearing to the alert on screen, and a PASS/FAIL list. The limits are in `REQUIREMENTS` at the top of `hud_perf.py` (placeholders for now). Results are saved to `perf_<time>/`.

Run `--synthetic` before and after a change to compare it with the same input every time.
