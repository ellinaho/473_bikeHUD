"""
Starts the HUD (run_hud.sh) when the encoder button is held down.

Runs at boot in place of the HUD (systemd/hud_launcher.service): the Pi boots to a dark screen,
and holding the knob's button for HOLD_S seconds runs ./run_hud.sh (no options). Inside the HUD,
holding the button for 3 s quits it (see encoder.py); the HUD also exits on ESC or a crash.
Either way the launcher then goes back to waiting for the next long press.

Radar power: the ESP only runs the radar while the HUD is connected to it over BLE, and stops it
~15 s after the link drops. BlueZ can keep that link open after the HUD process is gone (e.g. after
a crash), so the launcher disconnects the ESP explicitly every time the HUD exits.

The launcher only watches the button while the HUD is NOT running. It closes the button device
before starting the HUD and reopens it afterwards, so presses meant for the HUD (long press =
debug screen) never reach the launcher and can't start a second copy.

Usage (by hand, with the boot service stopped):
    ~/473_bikeHUD/.venv/bin/python hud_launcher.py
"""
import os
import select
import subprocess
import time

import evdev

from ble_watchdog import ESP32_MAC

HOLD_S = 1.5           # how long the button must be held to start the HUD
BUTTON_NAME = "button@"   # same device name encoder.py looks for
RETRY_S = 5.0          # wait between attempts to find the button (e.g. right after boot)

HERE = os.path.dirname(os.path.abspath(__file__))
RUN_HUD = os.path.join(HERE, "run_hud.sh")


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


def main():
    while True:
        dev = open_button()
        print(f"[LAUNCHER] hold the button for {HOLD_S}s to start the HUD", flush=True)
        try:
            wait_for_long_press(dev)
        finally:
            dev.close()   # the HUD's encoder thread owns the button from here on

        print(f"[LAUNCHER] long press: starting {RUN_HUD}", flush=True)
        try:
            code = subprocess.call([RUN_HUD])
            print(f"[LAUNCHER] HUD exited with code {code}", flush=True)
        except OSError as e:
            print(f"[LAUNCHER] could not start the HUD: {e}", flush=True)
        disconnect_esp()
        time.sleep(1.0)   # let the HUD release the display/BLE before listening again


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\n[LAUNCHER] stopped", flush=True)
