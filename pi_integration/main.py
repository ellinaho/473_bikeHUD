import os
import signal
import sys
import threading
import queue
import subprocess
import time
import traceback
from copy import copy

# --- Import custom peripherals ---
from gps import PA1616D_GPS, CLOCK_SET_THRESHOLD_S, set_system_clock
from encoder import HUDEncoder, HUDMode, HUDAction
from ble_watchdog import ble_worker, ESP32_MAC
from display import SixVisionDisplay, update_display_data, is_threat_showing
from events import post
from demo_ride import DemoRide
import web_view

WORKER_RESTART_S = 2.0     # pause before restarting a worker thread that crashed or gave up
# Exit code when the HUD quits because the button was held 3 s: hud_launcher.py then restarts it
# in the other mode (--demo on HDMI <-> --web). Any other exit sends the launcher back
# to waiting for a long press.
QUIT_EXIT_CODE = 3
CLOCK_RETRY_S = 60.0       # if setting the system clock fails, wait this long before trying again

# --- Global State Struct ---
class HUDState:
    def __init__(self):
        self.radar = {"tier": 0, "dist": 0.0, "speed": 0.0, "angle": 0.0}
        self.gps = None
        self.nav = None
        self.mode = HUDMode.MODE0  # knob: which info is shown (0 time, 1 distance, 2 speed)
        self.big = True            # short click: main content big in the centre vs small at the bottom
        self.ble = None          # link status from ble_watchdog
        self.gps_time = 0.0      # monotonic time of last GPS / radar / nav update
        self.radar_time = 0.0    # (display treats data older than its *_STALE_S as gone)
        self.nav_time = 0.0
        self.debug = False       # start on the real HUD; long press (0.5-3 s) toggles the debug screen
        self.demo = None         # --demo: DemoRide, speed/trip from the phone's nav simulation

# --- Worker Threads ---

def supervised(name, target, *args):
    """Run a worker forever. If it crashes (or returns), log it and start it again.

    Without this, an unexpected error kills the thread for good while main.py keeps running,
    so systemd never restarts anything and the HUD silently freezes on the last values.
    """
    while True:
        try:
            target(*args)
            print(f"[{name}] worker stopped, restarting in {WORKER_RESTART_S}s", flush=True)
        except Exception:
            print(f"[{name}] worker crashed, restarting in {WORKER_RESTART_S}s:\n"
                  + traceback.format_exc(), flush=True)
        time.sleep(WORKER_RESTART_S)


def gps_worker(q):
    """Runs the UART GPS reads. Also sets the system clock from GPS time (the Pi has no RTC)."""
    gps = PA1616D_GPS()
    try:
        if not gps.gps_init():
            # no ack only means config wasn't confirmed; GPS still outputs RMC/GGA by default
            print("[GPS] Init not acknowledged, continuing to read anyway", flush=True)

        last_valid = None
        last_clock_try = None
        while True:
            new_reading = gps.get_nmea_data()
            # update_gps_obj also detects stale fixes when no new sentence arrives
            d = gps.update_gps_obj()
            if new_reading or d.valid != last_valid:
                post(q, 3, "gps", copy(d))
                last_valid = d.valid

            # keep the system clock right using GPS time (no wifi / NTP on the road)
            if new_reading and d.valid and d.utc_epoch is not None:
                gps_now = d.utc_epoch + (time.monotonic() - d.utc_mono)
                retry_ok = last_clock_try is None or time.monotonic() - last_clock_try > CLOCK_RETRY_S
                if abs(gps_now - time.time()) > CLOCK_SET_THRESHOLD_S and retry_ok:
                    last_clock_try = time.monotonic()
                    if set_system_clock(gps_now):
                        print(f"[GPS] system clock set from GPS: {time.strftime('%Y-%m-%d %H:%M:%S %Z')}", flush=True)
                    else:
                        print(f"[GPS] could not set system clock (needs sudo); HUD clock still uses GPS time", flush=True)
            time.sleep(0.05)
    finally:
        # release the UART so a restart can open it again
        uart = getattr(gps, "uart", None)
        if uart is not None:
            uart.close()


def encoder_worker(q):
    """Listens to kernel input events. Only reports what the knob did; the main loop owns the
    mode (so it can ignore turns, e.g. while the debug screen is open)."""
    enc = HUDEncoder()
    try:
        enc.encoder_init()
        enc.clear_buff()
    except FileNotFoundError:
        print("[ENCODER] Not found in /dev/input, retrying", flush=True)
        time.sleep(5.0)
        return   # supervised() starts it again

    while True:
        action = enc.get_encoder_action()
        if action != HUDAction.NONE:
            # Priority 4: UI Updates
            post(q, 4, "encoder", {"action": action, "cmd": enc.handle_clicks(action)})
        time.sleep(0.01)


def start_worker(name, target, *args):
    threading.Thread(target=supervised, args=(name, target, *args), daemon=True, name=name).start()

# --- Main Engine ---
def _on_sigterm(_signum, _frame):
    # systemctl stop (of hud_launcher / bikehud) sends SIGTERM: shut down like Ctrl+C, so the
    # finally block below still closes the display and drops the ESP's BLE link (radar off).
    raise KeyboardInterrupt


def main():
    signal.signal(signal.SIGTERM, _on_sigterm)
    event_queue = queue.PriorityQueue()
    state = HUDState()

    # Initialize graphics engine using the new display implementation
    # --window: 640x360 window instead of fullscreen (e.g. X11-forwarded over ssh -Y)
    # --web: no window at all; view the HUD in a browser at http://<pi-address>:8000
    web = "--web" in sys.argv
    # --demo: speed and trip distance follow the phone's simulated ride instead of the GPS
    # (for the expo, where nobody actually rides). --web always does this too: the browser view
    # is only used for the expo demo.
    if "--demo" in sys.argv or web:
        state.demo = DemoRide()
        print("[DEMO] speed/trip come from the phone's nav simulation, not GPS")
    if web:
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        web_view.start()
    # The real HUD (no flag, or --demo) is flipped vertically (upside down) for the HUD optics.
    # The --web view is for people looking at a browser: not flipped.
    mirror = not web
    if web or "--window" in sys.argv:
        display = SixVisionDisplay(width=640, height=360, fullscreen=False, mirror=mirror)
    else:
        display = SixVisionDisplay(mirror=mirror)
    if not display.display_init():
        raise RuntimeError("Failed to initialize SixVision display")

    # Start all hardware peripherals as background daemon threads (restarted if they crash)
    start_worker("GPS", gps_worker, event_queue)
    start_worker("ENCODER", encoder_worker, event_queue)
    # Both BLE links (ESP radar + phone nav) with auto-reconnect
    # (no nav_enabled event: the phone link stays on in every mode)
    start_worker("BLE", ble_worker, event_queue)

    print("BikeHUD Engine running. Waiting for sensor data...")

    quit_requested = False   # set by holding the knob's button for 3 s (see encoder.py)
    try:
        while not quit_requested:
            if display.should_quit():
                break

            # 1. Drain the priority queue
            while not event_queue.empty():
                try:
                    priority_rank, timestamp, _seq, payload = event_queue.get_nowait()
                    source, data = payload

                    if source == "radar":
                        state.radar = data
                        state.radar_time = timestamp
                    elif source == "gps":
                        state.gps = data
                        state.gps_time = timestamp
                    elif source == "nav":
                        state.nav = data
                        state.nav_time = timestamp
                        if state.demo:
                            state.demo.update(data)
                    elif source == "ble":
                        state.ble = data
                    elif source == "encoder":
                        # knob turns change the mode, even on the threat page (it changes which
                        # info sits at the bottom there), but not while the debug screen is open
                        if not state.debug:
                            state.mode = HUDEncoder.update_HUD_mode(state.mode, data["action"])
                        cmd = data["cmd"]

                        # --- Process the physical clicks ---
                        if cmd == "quit_hud":
                            # exits main.py, which ends run_hud.sh; hud_launcher.py then waits
                            # for the next long press to start the HUD again
                            print("[UI] Button held 3s: quitting the HUD")
                            quit_requested = True
                            break
                        elif cmd == "toggle_debug":
                            state.debug = not state.debug
                            print(f"[UI] Debug screen {'ON' if state.debug else 'OFF'}")
                        elif cmd == "toggle_size":
                            # ignored on the debug screen (nothing to resize) and on the threat page
                            if not state.debug and not is_threat_showing():
                                state.big = not state.big
                                print(f"[UI] {'Big' if state.big else 'Small'} view")

                except queue.Empty:
                    break

            # update the shared display data before rendering
            update_display_data(state)

            # render will now respect the display object's own on/off state
            display.render()
            if web:
                web_view.publish(display.screen)

    except KeyboardInterrupt:
        print("\nShutting down HUD Engine.")
    finally:
        display.display_close()
        # drop the BLE link to the ESP so it stops the radar (it runs only while the HUD is
        # connected). Exiting alone may leave BlueZ holding the link open.
        try:
            subprocess.run(["bluetoothctl", "disconnect", ESP32_MAC], timeout=5,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except (OSError, subprocess.TimeoutExpired):
            pass

    if quit_requested:
        sys.exit(QUIT_EXIT_CODE)

if __name__ == "__main__":
    main()
