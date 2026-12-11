import os
import serial
import threading
import time
import sys

# Serial ports. Defaults depend on where the bridge runs; any of them can be
# overridden with an environment variable of the same name, e.g.
#   RADAR_CLI_PORT=/dev/ttyUSB1 python3 bridge.py
if sys.platform == "darwin":
    # Laptop: radar over USB, ESP32 over its USB cable
    # (comment out BRIDGE_OVER_PI_UART in radar.cpp for this setup)
    _defaults = {
        "RADAR_CLI_PORT": "/dev/cu.usbserial-0136FE950",
        "RADAR_DATA_PORT": "/dev/cu.usbserial-0136FE951",
        "ESP32_PORT": "/dev/cu.wchusbserial130",
    }
else:
    # Pi Zero W: radar on the Pi's USB port (it shows up as two serial ports;
    # check with `ls -l /dev/serial/by-id`), ESP32 on the Pi's UART
    # (GPIO14 TX -> ESP IO26, GPIO15 RX <- ESP IO25). /dev/serial0 is that UART.
    _defaults = {
        "RADAR_CLI_PORT": "/dev/ttyUSB0",
        "RADAR_DATA_PORT": "/dev/ttyUSB1",
        "ESP32_PORT": "/dev/serial0",
    }

RADAR_CLI_PORT = os.environ.get("RADAR_CLI_PORT", _defaults["RADAR_CLI_PORT"])     # Radar CLI, 115200 baud
RADAR_DATA_PORT = os.environ.get("RADAR_DATA_PORT", _defaults["RADAR_DATA_PORT"])  # Radar binary output, 921600 baud
ESP32_PORT = os.environ.get("ESP32_PORT", _defaults["ESP32_PORT"])                 # ESP32 link

CLI_BAUD = 115200
DATA_BAUD = 921600
ESP_BAUD = 921600   # must match BRIDGE_BAUD in radar.cpp

running = True

# Every reader thread blocks in read() until bytes arrive (no polling), so the bridge
# idles near 0% CPU on a Pi Zero. read() returns as soon as data shows up; this timeout
# only limits how long a thread waits before re-checking `running` on shutdown.
READ_TIMEOUT_S = 0.5

# The ESP prints CLEAR / THREAT_DETECTED once per radar frame (~10 Hz), the same rate it
# sends packets to the HUD over BLE. Every line is printed, so the terminal shows that rate.
# BRIDGE_VERBOSE=0 prints only when it changes between CLEAR and THREAT (less log spam).
VERBOSE = os.environ.get("BRIDGE_VERBOSE", "1") == "1"

# Commands that should be forwarded to the radar CLI.
CLI_COMMANDS = (
    "sensorStop",
    "flushCfg",
    "dfeDataOutputMode",
    "channelCfg",
    "adcCfg",
    "adcbufCfg",
    "profileCfg",
    "chirpCfg",
    "frameCfg",
    "lowPower",
    "guiMonitor",
    "cfarCfg",
    "multiObjBeamForming",
    "clutterRemoval",
    "calibDcRangeSig",
    "extendedMaxVelocity",
    "aoaFovCfg",
    "cfarFovCfg",
    "lvdsStreamCfg",
    "compRangeBiasAndRxChanPhase",
    "measureRangeBiasAndRxChanPhase",
    "CQRxSatMonitor",
    "CQSigImgMonitor",
    "analogMonitor",
    "calibData",
    "sensorStart",
)

try:
    ser_cli = serial.Serial(
        RADAR_CLI_PORT, CLI_BAUD, timeout=READ_TIMEOUT_S
    )
    ser_data = serial.Serial(
        RADAR_DATA_PORT, DATA_BAUD, timeout=READ_TIMEOUT_S
    )
    ser_esp = serial.Serial(
        ESP32_PORT, ESP_BAUD, timeout=READ_TIMEOUT_S,
        write_timeout=1
    )

    # Increase buffers where supported.
    for port in (ser_data, ser_esp):
        try:
            port.set_buffer_size(rx_size=65536, tx_size=65536)
        except (AttributeError, OSError, serial.SerialException):
            pass

    print("=== Radar / ESP32 bridge connected ===")
    print(f"CLI:  {RADAR_CLI_PORT} @ {CLI_BAUD}")
    print(f"DATA: {RADAR_DATA_PORT} @ {DATA_BAUD}")
    print(f"ESP:  {ESP32_PORT} @ {ESP_BAUD}")
    print("Press Ctrl+C to stop.\n")

except (serial.SerialException, OSError) as e:
    print("Could not open a serial port:", e)
    sys.exit(1)


# Token the ESP firmware (radar.cpp, USB_BRIDGE mode) watches for; on receipt
# it re-sends the radar config. Must match CFG_REQUEST_TOKEN in radar.cpp.
CFG_REQUEST = b"\nSEND_RADAR_CFG\n"
CFG_RETRY_S = 3.0

esp_write_lock = threading.Lock()   # radar data and config requests share ser_esp
esp_config_started = threading.Event()


def esp_write(data):
    with esp_write_lock:
        ser_esp.write(data)


def forward_esp_commands():
    """Read ESP32 text output and forward recognized CLI commands."""
    line_buffer = bytearray()
    last_status = None   # "CLEAR" or "THREAT_DETECTED": print those only when they change

    while running:
        try:
            chunk = ser_esp.read(ser_esp.in_waiting or 1)
            if not chunk:
                continue

            line_buffer.extend(chunk)

            while b"\n" in line_buffer:
                raw_line, _, remainder = line_buffer.partition(b"\n")
                line_buffer = bytearray(remainder)

                line = raw_line.decode(
                    "utf-8", errors="replace"
                ).strip().rstrip("\r")

                if not line:
                    continue

                command = line.split()[0]

                if command == "ESP32_READY":
                    esp_config_started.set()

                if command in CLI_COMMANDS:
                    print(f"\n[ESP32 -> RADAR CLI] {line}")
                    ser_cli.write((line + "\r\n").encode("utf-8"))
                    ser_cli.flush()
                elif command in ("CLEAR", "THREAT_DETECTED"):
                    if VERBOSE or command != last_status:
                        print(f"[ESP32] {line}")
                        last_status = command
                else:
                    print(f"[ESP32] {line}")

        except (serial.SerialException, OSError) as e:
            if running:
                print("[ESP32 serial error]", e)
                time.sleep(0.1)


def read_radar_cli():
    """Print text responses from the radar CLI."""
    while running:
        try:
            data = ser_cli.read(ser_cli.in_waiting or 1)

            if data:
                text = data.decode("utf-8", errors="replace")
                print("[RADAR CLI]", repr(text))

        except (serial.SerialException, OSError) as e:
            if running:
                print("[CLI serial error]", e)
                time.sleep(0.1)


def forward_radar_data():
    """Forward raw binary radar packets to the ESP32."""
    total_bytes = 0
    last_report = time.monotonic()

    while running:
        try:
            # Blocks until at least 1 byte arrives, then takes everything already
            # buffered. (The old loop polled in_waiting with no sleep: a busy loop
            # that kept one CPU core at 100%.)
            raw = ser_data.read(ser_data.in_waiting or 1)
            if raw:
                esp_write(raw)
                total_bytes += len(raw)

            now = time.monotonic()
            if now - last_report >= 2.0:
                print(f"[DATA] Forwarded {total_bytes} bytes total")
                last_report = now

        except (serial.SerialException, OSError) as e:
            if running:
                print("[DATA serial error]", e)
                time.sleep(0.1)


threads = [
    threading.Thread(target=forward_esp_commands, daemon=True),
    threading.Thread(target=read_radar_cli, daemon=True),
    threading.Thread(target=forward_radar_data, daemon=True),
]

for thread in threads:
    thread.start()

try:
    # Ask the ESP for its config until it starts sending it. If the ESP boots
    # while the bridge is already running, it sends ESP32_READY on its own.
    last_request = 0.0
    while not esp_config_started.is_set():
        now = time.monotonic()
        if now - last_request >= CFG_RETRY_S:
            print("[BRIDGE] Requesting radar config from ESP32...")
            try:
                esp_write(CFG_REQUEST)
            except (serial.SerialException, OSError) as e:
                print("[ESP32 serial error]", e)
            last_request = now
        time.sleep(0.1)
    print("[BRIDGE] ESP32 is sending radar config.")

    while True:
        time.sleep(0.5)

except KeyboardInterrupt:
    print("\nStopping bridge...")

finally:
    running = False

    for port in (ser_cli, ser_data, ser_esp):
        try:
            port.close()
        except Exception:
            pass

    print("Bridge stopped.")
