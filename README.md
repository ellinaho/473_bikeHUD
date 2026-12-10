# SixVision: Running the Full System 

Most updated code can be found on main.

## Bike Unit
Make sure the current ESP has the correct expo/car code flashed in its radar.cpp

### Connections:
USB First, then ESP/Radar Power, then Pi Zero Power
Never have Pi be the power source to radar or ESP. Also don’t plug in any USB while Pi is powered on, could brownout. 
1. Radar to Pi Zero (Micro to Micro). USB Port on Zero not PWR
2. ESP to Pi Zero: ESP 25/26 to Pi 15/14 respectively, GND to GND (3 jumpers)
3. Power Radar on its own powerbank (micro)
4. Power ESP on another powerbank (typeC, specific nice white cable)
5. Power Pi Zero on the same powerbank as ESP. Wait 3 min to boot. 

### Running Bridge
1. `ssh zero@100.122.50.14` (only if your device is on tailscale)
2. enter lsusb and check for 2 entries 
3. python3 bridge.py 

## Helmet Unit

### Connections
1. HDMI connection from display to pi
2. Power display
3. Power Pi

### Running Helmet
1. `ssh helmet@100.120.125.120` (only if your device is on tailscale)

First edit the MAC address in `pi_integration/ble_watchdog.py`
* If PCB ESP: `48:9d:31:a2:5b:5E`
* If Dev ESP: `8C:94:DF:B8:5A:0A`

Then in the same directory, run any of the following:
```bash
cd ~/473_bikeHUD/pi_integration
./run_hud.sh                      # the full HUD on the HDMI display. Ctrl+C to stop.
./run_hud.sh --web                # no HDMI: view it at http://100.120.125.120:8000 (speed/trip simulated, like --demo)
./run_hud.sh --demo               # expo demo: speed/trip follow the phone app's simulated ride
```

## Navigation
Navigation can be started any time. The helmet script is designed to connect automatically. 

## Encoder Actions
* Turn knob: switch modes (speed, dist, time)
* Click: big or small info display 
* Hold 2 s: switch between demo on HDMI and the web view 


