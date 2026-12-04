import os
import sys
import threading
import queue
import time
import traceback
from copy import copy

# --- Import custom peripherals ---
from gps import PA1616D_GPS, CLOCK_SET_THRESHOLD_S, set_system_clock
from encoder import HUDEncoder, HUDMode, HUDAction
from ble_watchdog import ble_worker
from display import SixVisionDisplay, update_display_data
from events import post
import web_view

WORKER_RESTART_S = 2.0     # pause before restarting a worker thread that crashed or gave up
NO_NAV_MODE = HUDMode.MODE2   # knob mode where the phone/nav link is switched off
CLOCK_RETRY_S = 60.0       # if setting the system clock fails, wait this long before trying again

# --- Global State Struct ---
class HUDState:
    def __init__(self):
        self.radar = {"tier": 0, "dist": 0.0, "speed": 0.0, "angle": 0.0}
        self.gps = None
        self.nav = None
        self.mode = HUDMode.MODE0
        self.ble = None          # link status from ble_watchdog
        self.gps_time = 0.0      # monotonic time of last GPS / radar / nav update
        self.radar_time = 0.0    # (display treats data older than its *_STALE_S as gone)
        self.nav_time = 0.0
        self.debug = True        # start on the debug screen; short click toggles it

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


def encoder_worker(q, state):
    """Listens to kernel input events."""
    enc = HUDEncoder()
    try:
        enc.encoder_init()
        enc.clear_buff()
    except FileNotFoundError:
        print("[ENCODER] Not found in /dev/input, retrying", flush=True)
        time.sleep(5.0)
        return   # supervised() starts it again

    # pick up from the current mode, so a restarted worker doesn't jump back to mode 0
    curr_mode = state.mode

    while True:
        action = enc.get_encoder_action()
        if action != HUDAction.NONE:
            new_mode = enc.update_HUD_mode(curr_mode, action)
            curr_mode = new_mode
            # Priority 4: UI Updates
            post(q, 4, "encoder", {"mode": new_mode, "action": action, "cmd": enc.handle_clicks(action)})
        time.sleep(0.01)


def start_worker(name, target, *args):
    threading.Thread(target=supervised, args=(name, target, *args), daemon=True, name=name).start()

# --- Main Engine ---
def main():
    event_queue = queue.PriorityQueue()
    state = HUDState()

    # set = phone/nav link wanted; cleared in NO_NAV_MODE so the watchdog drops the phone side
    nav_enabled = threading.Event()
    nav_enabled.set()

    # Initialize graphics engine using the new display implementation
    # --window: 640x360 window instead of fullscreen (e.g. X11-forwarded over ssh -Y)
    # --web: no window at all; view the HUD in a browser at http://<pi-address>:8000
    web = "--web" in sys.argv
    if web:
        os.environ["SDL_VIDEODRIVER"] = "dummy"
        web_view.start()
    if web or "--window" in sys.argv:
        display = SixVisionDisplay(width=640, height=360, fullscreen=False)
    else:
        display = SixVisionDisplay()
    if not display.display_init():
        raise RuntimeError("Failed to initialize SixVision display")

    # Start all hardware peripherals as background daemon threads (restarted if they crash)
    start_worker("GPS", gps_worker, event_queue)
    start_worker("ENCODER", encoder_worker, event_queue, state)
    # Both BLE links (ESP radar + phone nav) with auto-reconnect
    start_worker("BLE", ble_worker, event_queue, nav_enabled)

    print("BikeHUD Engine running. Waiting for sensor data...")

    try:
        while True:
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
                    elif source == "ble":
                        state.ble = data
                    elif source == "encoder":
                        state.mode = data["mode"]
                        cmd = data["cmd"]

                        # mode 2 = no-nav mode: tell the BLE watchdog to drop / re-enable the phone link
                        if state.mode == NO_NAV_MODE:
                            if nav_enabled.is_set():
                                print("[UI] No-nav mode: phone link off", flush=True)
                            nav_enabled.clear()
                        else:
                            if not nav_enabled.is_set():
                                print("[UI] Nav mode: phone link on", flush=True)
                            nav_enabled.set()

                        # --- Process the physical clicks ---
                        if cmd == "toggle_display":
                            display.handle_command(cmd)
                        elif cmd == "click_only":
                            state.debug = not state.debug
                            print(f"[UI] Debug screen {'ON' if state.debug else 'OFF'}")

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

if __name__ == "__main__":
    main()
