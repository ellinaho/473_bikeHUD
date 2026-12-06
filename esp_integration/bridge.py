import argparse
import csv
import os
import serial
import subprocess
import threading
import time
import sys

RADAR_CLI_PORT = "/dev/cu.usbserial-0136FE950"   # Radar CLI, 115200 baud
RADAR_DATA_PORT = "/dev/cu.usbserial-0136FE951"  # Radar binary output, 921600 baud
ESP32_PORT = "/dev/cu.wchusbserial140"      # ESP32 USB serial

CLI_BAUD = 115200
DATA_BAUD = 921600
ESP_BAUD = 921600

running = True

# latency logging (optional)
#   --log FILE  save every ESP decision (THREAT_DETECTED / CLEAR) with laptop time in ms
#   --pi HOST   also log the laptop -> pi clock offset every 10 s (runs clock_ping.py,
#               hud_perf.py on the pi answers on udp 5005)
ap = argparse.ArgumentParser()
ap.add_argument("--log", help="csv file for ESP decisions + clock offsets")
ap.add_argument("--pi", help="pi address, for the clock offset")
args = ap.parse_args()

log_lock = threading.Lock()
log_file = open(args.log, "w", newline="") if args.log else None
log_csv = csv.writer(log_file) if log_file else None
if log_csv:
    log_csv.writerow(["laptop_ms", "event", "dist_m", "pi_offset_ms", "rtt_ms"])


def log_row(*row):
    if log_csv:
        with log_lock:
            log_csv.writerow(row)
            log_file.flush()


def read_pi_offsets():
    """Runs clock_ping.py in its own process and logs each offset it prints."""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), "clock_ping.py")
    proc = subprocess.Popen([sys.executable, script, args.pi], stdout=subprocess.PIPE, text=True)
    for line in proc.stdout:
        parts = line.split()
        if parts[0] == "none":
            print("[CLOCK]", line.strip()[5:])
        else:
            log_row(parts[0], "OFFSET", "", parts[1], parts[2])
        if not running:
            break
    proc.terminate()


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
        RADAR_CLI_PORT, CLI_BAUD, timeout=0.02
    )
    ser_data = serial.Serial(
        RADAR_DATA_PORT, DATA_BAUD, timeout=0.02
    )
    ser_esp = serial.Serial(
        ESP32_PORT, ESP_BAUD, timeout=0.02,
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
    print("Start/reset the ESP32 now if it has not sent its configuration.")
    print("Press Ctrl+C to stop.\n")

except (serial.SerialException, OSError) as e:
    print("Could not open a serial port:", e)
    sys.exit(1)


def forward_esp_commands():
    """Read ESP32 text output and forward recognized CLI commands."""
    line_buffer = bytearray()

    while running:
        try:
            chunk = ser_esp.read(ser_esp.in_waiting or 1)
            if not chunk:
                continue
            t_line = time.time()   # when the end of the line got here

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

                # the esp prints this right when it sends the radar packet over ble
                if log_csv and command in ("THREAT_DETECTED", "CLEAR"):
                    dist = line.rsplit(" ", 1)[-1] if command == "THREAT_DETECTED" else ""
                    log_row(f"{t_line * 1000:.1f}", command, dist, "", "")
                    continue

                if command in CLI_COMMANDS:
                    print(f"\n[ESP32 -> RADAR CLI] {line}")
                    ser_cli.write((line + "\r\n").encode("utf-8"))
                    ser_cli.flush()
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
            waiting = ser_data.in_waiting

            if waiting:
                raw = ser_data.read(min(waiting, 4096))
                if raw:
                    ser_esp.write(raw)
                    total_bytes += len(raw)
            else:
                # don't spin, so the other threads (and their timestamps) aren't held up
                time.sleep(0.001)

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
if args.pi:
    threads.append(threading.Thread(target=read_pi_offsets, daemon=True))

for thread in threads:
    thread.start()

try:
    while True:
        time.sleep(0.5)

except KeyboardInterrupt:
    print("\nStopping bridge...")

finally:
    running = False

    for port in (ser_cli, ser_data, ser_esp, log_file):
        try:
            if port is not None:
                port.close()
        except Exception:
            pass

    print("Bridge stopped.")
