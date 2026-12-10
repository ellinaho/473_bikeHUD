#!/bin/bash
# Launches the full HUD (main.py) on the Pi's HDMI display.
# This is what systemd/bikehud.service runs at boot. To run it by hand (no venv activation needed):
#     cd ~/473_bikeHUD/pi_integration
#     chmod +x run_hud.sh      # first time only
#     ./run_hud.sh             # HDMI display, real GPS speed/trip. Ctrl+C to stop
#     ./run_hud.sh --web       # no HDMI: view it in a browser at http://<pi-address>:8000
#                              # (speed/trip always follow the phone's simulated ride, like --demo)
#     ./run_hud.sh --demo      # speed/trip follow the phone app's simulated ride (expo demo)
# If the boot service is set up, stop it first (systemctl --user stop bikehud): two copies would
# fight over the display and the BLE connections.
#
# What it does:
#   1. cd's into pi_integration/ (this script's folder), so it works from anywhere
#   2. sets SDL_VIDEODRIVER=kmsdrm (draw on HDMI with no desktop), SDL_RENDER_DRIVER=opengles2
#      (draw through the GPU's OpenGL ES) and SDL_AUDIODRIVER=dummy (no sound).
#      Either can be overridden, e.g. over ssh -Y:  SDL_VIDEODRIVER=x11 ./run_hud.sh --window
#   3. waits up to 30s after boot for the GPU's display device (/dev/dri/card*)
#   4. runs main.py with the project venv, ~/473_bikeHUD/.venv (../.venv from here). If that doesn't
#      exist it tries ../venv, .venv, venv, ~/.venv, ~/venv in that order, then system python3
#      (which won't have bleak/bless/pyserial, so set up the venv).
#      Extra arguments (like --window, --web or --demo) are passed through to main.py.

cd "$(dirname "$(readlink -f "$0")")"

# kmsdrm = draw to the screen with no desktop. Override for dev, e.g. SDL_VIDEODRIVER=x11 over ssh -Y.
export SDL_VIDEODRIVER="${SDL_VIDEODRIVER:-kmsdrm}"
export SDL_AUDIODRIVER="${SDL_AUDIODRIVER:-dummy}"   # no sound used; skips audio probing at startup
# kmsdrm pushes every frame through the GPU: use OpenGL ES (the Pi GPU's native API, needs libgles2).
# Without a working GL library SDL fails with "Parameter 'texture' is invalid" and HDMI stays black.
export SDL_RENDER_DRIVER="${SDL_RENDER_DRIVER:-opengles2}"
export PYTHONUNBUFFERED=1   # print() shows up in journalctl immediately

# After boot, wait (up to 30s) for the GPU's DRM device before opening the display
for _ in $(seq 30); do
    ls /dev/dri/card* >/dev/null 2>&1 && break
    sleep 1
done

# Use the project venv (../.venv = ~/473_bikeHUD/.venv) first, then fallbacks, otherwise system python3
for v in ../.venv ../venv .venv venv "$HOME/.venv" "$HOME/venv"; do
    [ -x "$v/bin/python" ] && exec "$v/bin/python" main.py "$@"
done
exec python3 main.py "$@"
