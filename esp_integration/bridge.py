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


# ---------------------------------------------------------------------------
# Radar debug log
# With RADAR_DEBUG_LOG on in radar_car.cpp, the ESP prints one "DBG,..." line per radar frame:
# what the radar saw and what the tracker did. Each radar session (from the ESP's CONFIG_SENT,
# i.e. every time the HUD starts the radar) goes to its own CSV in RADAR_LOG_DIR (default
# ~/radar_logs), and the important moments are printed:
#   [SEEN]  first approaching point after a quiet spell, and its distance
#   [TRACK] track started / restarted (and why) / lost
#   [THREAT] confirmed: distance, and how long since the track started / the car was first seen
# CSV columns (distances m, speeds m/s, negative speed = coming closer, -1 = none):
#   time, t_s          wall clock, seconds since the session started
#   frame              radar frame number (10 per second)
#   pts, moving        points in the detection zone / of those, moving (not background)
#   far_any            farthest point in the zone
#   v_bg               estimated speed of the background (the bike's own speed; 0 standing still)
#   near_app_d/_v      nearest point that's coming closer
#   far_mov_d/_v       farthest moving point
#   cl_found, cl_d, cl_v, cl_angle   the target cluster this frame
#   tracking, track_frames, hits, miss   tracker: tracking?, frames on this track, frames it was
#                      approaching, frames in a row it was missing
#   smooth_d, closed   smoothed distance, distance closed since the track started
#   confirmed, threat_d   threat being reported, and its distance
#   event              start | new_target | reset_away | reset_backoff | reset_gap | alert_end |
#                      stall (dropped: not approaching) | stuck (dropped: unconfirmed for 2.5 s) |
#                      confirmed | proximity (something moving right behind the bike: threat)
# ---------------------------------------------------------------------------
LOG_DIR = os.path.expanduser(os.environ.get("RADAR_LOG_DIR", "~/radar_logs"))
DBG_COLUMNS = ["frame", "pts", "moving", "far_any", "v_bg", "near_app_d", "near_app_v",
               "far_mov_d", "far_mov_v", "cl_found", "cl_d", "cl_v", "cl_angle",
               "tracking", "track_frames", "hits", "miss", "smooth_d", "closed",
               "confirmed", "threat_d", "event"]
SEEN_QUIET_S = 2.0   # an approaching point after this long without one counts as "first seen"


class RadarLog:
    def __init__(self):
        self.f = None
        self.t0 = None
        self.last_seen = None      # time of the last approaching point
        self.first_seen = None     # (time, dist) when the current car was first seen
        self.track_start = None    # (time, dist) when the current track started
        self.last_d = None         # last tracked distance (to report where a track was lost)

    def new_session(self):
        """Radar (re)started: the next DBG line opens a new CSV."""
        if self.f:
            self.f.close()
        self.f = None

    def _open(self):
        os.makedirs(LOG_DIR, exist_ok=True)
        path = os.path.join(LOG_DIR, time.strftime("radar_%Y%m%d_%H%M%S.csv"))
        self.f = open(path, "w", buffering=1)   # line-buffered: rows survive a power cut
        self.f.write("time,t_s," + ",".join(DBG_COLUMNS) + "\n")
        self.t0 = time.monotonic()
        print(f"[LOG] radar debug log: {path}")

    def row(self, line):
        fields = line.split(",")[1:]
        if len(fields) != len(DBG_COLUMNS):
            return   # partial / garbled line
        try:
            if self.f is None:
                self._open()
            now = time.monotonic()
            t = now - self.t0
            self.f.write(time.strftime("%H:%M:%S") + f",{t:.2f}," + ",".join(fields) + "\n")
        except OSError as e:
            print("[LOG] could not write radar log:", e)
            return
        try:
            self._events(now, dict(zip(DBG_COLUMNS, fields)))
        except (ValueError, TypeError):
            pass   # garbled numbers: the row is still in the CSV, just skip the summary

    def _events(self, now, r):
        near_d = float(r["near_app_d"])
        if near_d >= 0:
            if self.last_seen is None or now - self.last_seen > SEEN_QUIET_S:
                self.first_seen = (now, near_d)
                print(f"[SEEN] approaching point at {near_d:.1f} m ({float(r['near_app_v']):.1f} m/s)")
            self.last_seen = now

        ev, cl_d = r["event"], float(r["cl_d"])
        if ev in ("start", "new_target", "reset_away", "reset_backoff"):
            if ev != "start" and self.track_start:
                print(f"[TRACK] {ev} at {cl_d:.1f} m, after {now - self.track_start[0]:.1f} s "
                      f"(track began at {self.track_start[1]:.1f} m): restarting")
            else:
                print(f"[TRACK] start at {cl_d:.1f} m ({float(r['cl_v']):.1f} m/s)")
            self.track_start = (now, cl_d)
        elif ev in ("reset_gap", "alert_end", "stall", "stuck"):
            where = f"{self.last_d:.1f} m" if self.last_d is not None else "?"
            print(f"[TRACK] {ev}: lost the target (last at {where})")
            self.track_start = None
        elif ev == "confirmed":
            msg = f"[THREAT] CONFIRMED at {float(r['threat_d']):.1f} m"
            if self.track_start:
                msg += (f", {now - self.track_start[0]:.1f} s / {r['track_frames']} frames after "
                        f"the track started at {self.track_start[1]:.1f} m")
            if self.first_seen:
                msg += (f"; first seen {now - self.first_seen[0]:.1f} s earlier "
                        f"at {self.first_seen[1]:.1f} m")
            print(msg)
        elif ev == "proximity":
            print(f"[THREAT] PROXIMITY: something moving {float(r['threat_d']):.1f} m behind the bike")
        if float(r["smooth_d"]) >= 0:
            self.last_d = float(r["smooth_d"])


radar_log = RadarLog()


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

                if line.startswith("DBG,"):
                    radar_log.row(line)   # per-frame debug line: CSV only, too many to print
                    continue

                command = line.split()[0]

                if command == "CONFIG_SENT":
                    radar_log.new_session()   # radar (re)started: new CSV file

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
