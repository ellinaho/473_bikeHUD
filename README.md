# 473_bikeHUD

## Running Integration

Full Pi setup (flashing, config, packages, run on boot) is a step-by-step guide in [pi_integration/README.md](pi_integration/README.md). If the boot service is running, stop it first (`systemctl --user stop bikehud`) before running `main.py` by hand.

The phone app (Android, Google Navigation SDK) and the phone-to-Pi nav packet format are in [android/README.md](android/README.md).

To run the HUD by hand over SSH (draws on the Pi's HDMI output; Pi OS Lite, no desktop):
```bash
cd 473_bikeHUD/pi_integration
./run_hud.sh            # same as: SDL_VIDEODRIVER=kmsdrm ../.venv/bin/python main.py
```

To see the HUD on your laptop (no HDMI display needed):
```bash
cd 473_bikeHUD/pi_integration                  # on the Pi, over normal ssh
systemctl --user stop bikehud                  # if the boot service is running
./run_hud.sh --web
```
Then open `http://<pi-address>:8000` in a browser on the laptop. Logs stay in the SSH terminal; Ctrl+C to quit. Nothing is drawn on the HDMI display in this mode.

Expo demo (nobody actually riding): add `--demo`, then start a route in the phone app with simulate on. The HUD's speed and trip distance then follow the phone's simulated ride instead of the Pi's GPS (turns, radar and clock work as usual). Works on its own or together with `--web`:
```bash
./run_hud.sh --demo           # HDMI display
./run_hud.sh --web --demo     # browser view
```

## Common Issues & Solutions

If ESP doesn't want to connect, run in the Pi terminal:
```bash
bluetoothctl remove 8C:94:DF:B8:5A:0A # Whatever the MAC is
```