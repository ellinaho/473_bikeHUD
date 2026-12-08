"""
Measures the clock offset between this machine and the HUD pi (pi clock - this clock).
Every 10 s it sends 30 udp pings to hud_perf.py on the pi (port 5005), keeps the fastest
round trip and prints one line: local_ms offset_ms rtt_ms

bridge.py --pi starts this in its own process so the timing isn't thrown off by the
bridge's other threads. It can also be run alone:  python clock_ping.py <pi address>
"""

import socket
import struct
import sys
import time

PORT = 5005


def main(host):
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.settimeout(0.2)
    seq = 0
    while True:
        best = None
        for _ in range(30):
            seq += 1
            ask = struct.pack("<I", seq)
            try:
                t0 = time.time()
                sock.sendto(ask, (host, PORT))
                # the pi echoes the number back. skip late replies to older pings
                while True:
                    data, _ = sock.recvfrom(16)
                    if data[8:12] == ask:
                        break
                t1 = time.time()
            except OSError:
                continue
            pi_t = struct.unpack("<d", data[:8])[0]
            if best is None or t1 - t0 < best[1]:
                best = (pi_t - (t0 + t1) / 2, t1 - t0)
            time.sleep(0.02)
        if best:
            print(f"{time.time() * 1000:.1f} {best[0] * 1000:.2f} {best[1] * 1000:.2f}", flush=True)
        else:
            print(f"none no reply from {host}:{PORT}, is hud_perf.py running?", flush=True)
        time.sleep(10)


if __name__ == "__main__":
    main(sys.argv[1])
