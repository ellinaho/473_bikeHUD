"""
Starts the HUD (run_hud.sh) when the encoder button is held down.

Runs at boot in place of the HUD (systemd/hud_launcher.service): the Pi boots to a dark screen,
and holding the knob's button for HOLD_S seconds runs ./run_hud.sh in the first of MODES (expo
demo on HDMI). Inside the HUD, holding the button for 3 s quits it (see encoder.py) and the
launcher right away starts it again in the next mode, so each 3 s hold switches
--demo (HDMI)  <->  --web (browser at http://<pi-address>:8000, HDMI stays dark).
If the HUD exits any other way (ESC, crash) the launcher goes back to waiting for a long press,
which starts the same mode again.
To turn everything off: systemctl --user stop hud_launcher (the radar stops too, see below).

Radar power: the ESP only runs the radar while the HUD is connected to it over BLE, and stops it
~15 s after the link drops. BlueZ can keep that link open after the HUD process is gone (e.g. after
a crash), so the launcher disconnects the ESP explicitly whenever it stops running the HUD:
when the HUD exits (except to switch modes: the ESP's 15 s grace covers the restart, so the
radar keeps running) and when systemd stops the launcher (SIGTERM, handled like Ctrl+C).

The launcher only watches the button while the HUD is NOT running. It closes the button device
before starting the HUD and reopens it afterwards, so presses meant for the HUD (long press =
debug screen) never reach the launcher and can't start a second copy.

Usage (by hand, with the boot service stopped):
    ~/473_bikeHUD/.venv/bin/python hud_launcher.py
"""
import os
import select
import signal
import subprocess
import time

import evdev

from ble_watchdog import ESP32_MAC

HOLD_S = 1.5           # how long the button must be held to start the HUD
BUTTON_NAME = "button@"   # same device name encoder.py looks for
RETRY_S = 5.0          # wait between attempts to find the button (e.g. right after boot)

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_HUD = os.path.join(HERE, "run_hud.sh")

# The modes a 3 s hold cycles through (arguments for run_hud.sh)
MODES = [["--demo"], ["--web"]]   # (--web always uses the simulated ride, like --demo)
QUIT_EXIT_CODE = 3   # main.py exits with this when the button was held 3 s (switch modes)


def open_button():
    """Return the encoder's button input device, waiting until it shows up."""
    while True:
        for path in evdev.list_devices():
            dev = evdev.InputDevice(path)
            if BUTTON_NAME.lower() in dev.name.lower():
                print(f"[LAUNCHER] watching {dev.name} -> {dev.path}", flush=True)
                return dev
            dev.close()
        print(f"[LAUNCHER] button not found, retrying in {RETRY_S}s", flush=True)
        time.sleep(RETRY_S)


def wait_for_long_press(dev):
    """Block until the button has been held for HOLD_S. Fires while it's still held,
    so the HUD starts without having to let go first."""
    pressed_at = None
    while True:
        # wake up on input, or every 50 ms to check how long the button has been held
        ready, _, _ = select.select([dev.fd], [], [], 0.05)
        if ready:
            for event in dev.read():
                if event.type != evdev.ecodes.EV_KEY:
                    continue
                if event.value == 1:        # pressed
                    pressed_at = time.monotonic()
                elif event.value == 0:      # released before HOLD_S
                    pressed_at = None
        if pressed_at is not None and time.monotonic() - pressed_at >= HOLD_S:
            return


def disconnect_esp():
    """Drop the BLE link to the ESP so it stops the radar (see the docstring above)."""
    try:
        subprocess.run(["bluetoothctl", "disconnect", ESP32_MAC], timeout=8,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print("[LAUNCHER] disconnected the ESP: radar stops in ~15 s", flush=True)
    except (OSError, subprocess.TimeoutExpired) as e:
        print(f"[LAUNCHER] could not disconnect the ESP: {e}", flush=True)


def _on_sigterm(_signum, _frame):
    # systemctl stop: unwind like Ctrl+C, so main() can stop the HUD and drop the ESP link
    raise KeyboardInterrupt


def main():
    mode = 0   # index into MODES of the mode to run
    switching = False   # the HUD just quit with a 3 s hold: start the next mode right away
    while True:
        if not switching:
            dev = open_button()
            print(f"[LAUNCHER] hold the button for {HOLD_S}s to start the HUD", flush=True)
            try:
                wait_for_long_press(dev)
            finally:
                dev.close()   # the HUD's encoder thread owns the button from here on

        args = MODES[mode]
        print(f"[LAUNCHER] starting {RUN_HUD} {' '.join(args)}", flush=True)
        try:
            # (on Ctrl+C / SIGTERM, subprocess.call kills the HUD before re-raising)
            code = subprocess.call([RUN_HUD, *args])
            print(f"[LAUNCHER] HUD exited with code {code}", flush=True)
        except OSError as e:
            print(f"[LAUNCHER] could not start the HUD: {e}", flush=True)
            code = None
        switching = code == QUIT_EXIT_CODE
        if switching:
            mode = (mode + 1) % len(MODES)
        else:
            disconnect_esp()
        time.sleep(1.0)   # let the HUD release the display/BLE before starting/listening again


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _on_sigterm)
    try:
        main()
    except KeyboardInterrupt:
        print("\n[LAUNCHER] stopped", flush=True)
        disconnect_esp()   # radar off ~15 s later
