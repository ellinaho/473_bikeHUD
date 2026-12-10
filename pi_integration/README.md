# BikeHUD Pi Execution

## 8. Test by hand

```bash
cd ~/473_bikeHUD/pi_integration
chmod +x run_hud.sh               # first time only
./run_hud.sh                      # the full HUD on the HDMI display. Ctrl+C to stop.
./run_hud.sh --web                # no HDMI: view it at http://<pi-address>:8000 (speed/trip simulated, like --demo)
./run_hud.sh --demo               # expo demo: speed/trip follow the phone app's simulated ride
```
Check the output for `Started SixOS with dimensions ...`, `Connected to rotary@...`, and GPS / BLE messages.

## Run on boot (systemd): long press to start, hold 3 s to switch modes

At boot the Pi waits with a dark screen. `systemd/hud_launcher.service` runs `hud_launcher.py`, which watches the encoder button:

* **Hold the button 1.5 s** (HUD not running): starts the HUD in expo demo mode on HDMI (`./run_hud.sh --demo`).
* **Inside the HUD:** short press = big/small view, hold 0.5 to 3 s and release = debug screen on/off, **hold 3 s = switch modes**: the HUD quits at the 3 s mark (while you're still holding) and the launcher restarts it right away in the other mode, `--demo` on HDMI <-> `--web` (browser at `http://<pi-address>:8000`, HDMI dark). The screen is blank for a few seconds while it restarts.
* If the HUD crashes or quits on ESC, the launcher waits for the next 1.5 s hold and starts the same mode again.
* **To turn it all off:** `systemctl --user stop hud_launcher` (stops the HUD and drops the ESP's BLE link).
* **Radar power follows the HUD:** the ESP keeps the radar stopped (`sensorStop`) until the HUD connects over BLE, then sends the full config (radar data starts ~6 s after the HUD starts). About 15 s after the HUD disconnects (quit, crash or power loss) it stops the radar again so it doesn't overheat. The launcher disconnects the ESP whenever the HUD exits (except to switch modes, which the 15 s covers) and when the launcher is stopped. This needs `RADAR_ALWAYS_ON` commented out in the radar code; with it defined the radar never stops. The radar board stays powered; it just stops transmitting and processing.

No desktop or auto-login is needed. The service file assumes the repo is at `~/473_bikeHUD`. Edit `ExecStart` if it's somewhere else.

**Add it to systemd (one time):**
```bash
sudo loginctl enable-linger $USER
mkdir -p ~/.config/systemd/user
cp ~/473_bikeHUD/pi_integration/systemd/hud_launcher.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user disable --now bikehud 2>/dev/null   # the old start-right-away service, if it was set up
systemctl --user enable --now hud_launcher
```
Copy and `daemon-reload` again if you change the service file. Reboot to check that it comes up on its own.

**Day-to-day commands:**
```bash
systemctl --user stop hud_launcher      # stop the launcher and the HUD (radar stops ~15 s later)
systemctl --user restart hud_launcher   # restart after pulling new code
systemctl --user status hud_launcher    # is it running?
journalctl --user -u hud_launcher -f    # live logs: launcher and HUD (BLE / GPS / UI prints)
systemctl --user disable --now hud_launcher   # stop and don't start on boot anymore
```

Stop the service before running `main.py` or `run_hud.sh` by hand. Two copies would fight over the display and the BLE connections.

The HUD isn't restarted automatically if it crashes: hold the button again to restart it.

**Start the HUD right at boot instead (no button):** `systemd/bikehud.service` runs `run_hud.sh` at boot and restarts it whenever it exits, including after a 3 s hold. Install it the same way with `bikehud` in place of `hud_launcher`, and only enable one of the two.

---

## Crash recovery and clock

- **Worker threads:** GPS, encoder and BLE each run in a thread that `main.py` restarts (after 2s) if it crashes, so one failing sensor never freezes the HUD. GPS keeps reading even if the module doesn't acknowledge the init commands. If a worker stops sending data, the display stops showing its old values (radar after 0.5s, GPS and nav after 3s).

# BikeHUD Pi Setup

Target: **Raspberry Pi Zero 2 W** running **Raspberry Pi OS Lite (64-bit)**, no desktop. The HUD draws straight to the HDMI output (SDL `kmsdrm`), so no desktop or window manager is needed.

Commands run on the Pi over SSH unless noted.

## Turn on the serial port for the GPS

```bash
sudo raspi-config
```
Interface Options → Serial Port. Select **No** for the serial login shell and **Yes** for serial port hardware. Finish, but don't reboot yet.

## Edit config.txt

```bash
sudo nano /boot/firmware/config.txt
```
* comment out `dtoverlay=disable-bt` if present
* make sure `dtoverlay=vc4-kms-v3d` is present and not commented out (it is by default; the display needs it)
* at the bottom, under the `[all]` section, add:
```bash
enable_uart=1
dtoverlay=miniuart-bt
core_freq=250
dtoverlay=rotary-encoder,pin_a=17,pin_b=27,relative_axis=1
dtoverlay=gpio-key,gpio=22,keycode=28,label="ENTER"
```
`miniuart-bt` gives the GPS the good UART on GPIO14/15 and moves Bluetooth to the mini UART. On the Zero 2 W the mini UART's speed follows the GPU core clock, so `core_freq=250` pins it; without it Bluetooth can be flaky.

## Force HDMI on (only if needed)

**Skip this unless the HUD fails with `Could not open display`** (the Pi didn't detect the screen at boot). By default the Pi picks a mode the screen says it supports, which is the safe choice.

If you do need it, add this to the end of the **existing single line** in `/boot/firmware/cmdline.txt`, with a space before it (not on a new line):
```
video=HDMI-A-1:<width>x<height>@60D
```
Use a resolution **your screen supports**. The `D` forces the output on even if nothing is detected.

**Warning:** if the screen can't show that mode, the boot text appears and then the screen goes dark for good, and every program (the HUD, any pygame test) draws to a screen you can't see. This happened with `1280x720` on our display. To undo it, delete the `video=...` part from `cmdline.txt` and reboot.

## Permissions, then reboot

Add your user to the groups the HUD needs (display, encoder input, GPS serial, Bluetooth):
```bash
sudo usermod -a -G video,render,input,dialout,bluetooth $USER
sudo reboot
```

## Install packages

`pygame` and `evdev` come from apt, not pip. apt's pygame is built against Debian's SDL2, which can draw with no desktop (`kmsdrm`); the pip wheel may not be able to. apt's evdev is prebuilt, so nothing compiles on the Zero 2.

```bash
sudo apt install -y python3-pygame python3-evdev python3-venv bluez
sudo apt install -y libgl1 libopengl0 libegl1 libgles2   # GL libraries SDL needs to draw on HDMI (else the screen stays black)
```

Make the venv with `--system-site-packages` so it can see the apt packages, then pip install the rest:
```bash
cd ~/473_bikeHUD/pi_integration
python3 -m venv --system-site-packages ../.venv     # creates ~/473_bikeHUD/.venv (run_hud.sh uses this one)
../.venv/bin/pip install -r requirements.txt
```
Don't `pip install pygame` or `evdev` into the venv; that would hide the apt versions.

The Zero 2 W only has 512 MB of RAM. If pip gets killed while installing, add swap: in `/etc/dphys-swapfile` (or `sudo apt install dphys-swapfile` if missing) set `CONF_SWAPSIZE=1024`, then `sudo systemctl restart dphys-swapfile`.
