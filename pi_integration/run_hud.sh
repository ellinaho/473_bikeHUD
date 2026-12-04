#!/bin/bash
# Launches the full HUD (main.py) on the Pi's HDMI display.
# This is what systemd/bikehud.service runs at boot. To run it by hand (no venv activation needed):
#     cd ~/473_bikeHUD/pi_integration
#     chmod +x run_hud.sh      # first time only
#     ./run_hud.sh             # Ctrl+C to stop
# If the boot service is set up, stop it first (systemctl --user stop bikehud): two copies would
# fight over the display and the BLE connections.
#
# What it does:
#   1. cd's into pi_integration/ (this script's folder), so it works from anywhere
#   2. sets SDL_VIDEODRIVER=kmsdrm (draw on HDMI with no desktop) and SDL_AUDIODRIVER=dummy (no sound).
#      Either can be overridden, e.g. over ssh -Y:  SDL_VIDEODRIVER=x11 ./run_hud.sh --window
#   3. waits up to 30s after boot for the GPU's display device (/dev/dri/card*)
#   4. runs main.py with the first venv it finds (venv, .venv, ../venv, ../.venv, ~/venv, ~/.venv),
#      or system python3 if there is none (which won't have bleak/bless, so set up the venv).
#      Extra arguments (like --window or --web) are passed through to main.py.

cd "$(dirname "$(readlink -f "$0")")"

# kmsdrm = draw to the screen with no desktop. Override for dev, e.g. SDL_VIDEODRIVER=x11 over ssh -Y.
export SDL_VIDEODRIVER="${SDL_VIDEODRIVER:-kmsdrm}"
export SDL_AUDIODRIVER="${SDL_AUDIODRIVER:-dummy}"   # no sound used; skips audio probing at startup
export PYTHONUNBUFFERED=1   # print() shows up in journalctl immediately

# After boot, wait (up to 30s) for the GPU's DRM device before opening the display
for _ in $(seq 30); do
    ls /dev/dri/card* >/dev/null 2>&1 && break
    sleep 1
done

# Use the project venv if there is one, otherwise system python3
for v in venv .venv ../venv ../.venv "$HOME/venv" "$HOME/.venv"; do
    [ -x "$v/bin/python" ] && exec "$v/bin/python" main.py "$@"
done
exec python3 main.py "$@"
