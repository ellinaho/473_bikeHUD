"""
nav packet stuff shared by the phone app and the pi

phone does all the routing and just sends the next turn over ble. the app has to build packets
in this exact layout (see README). no ble code in here so you can test it on a laptop
"""

import struct
import time

#ble uuids, these have to match the app
NAV_SERVICE_UUID = "e92011aa-4b4e-452d-ba3a-33271a383755"
NAV_CHAR_UUID = "6b16fa29-fdf4-4eed-a96a-3fc13b8d85db"   #phone writes to this one

PACKET_VERSION = 1
HEADER_FMT = "<BBHHB"   #version, turn, dist_m, remaining_m, name_len (little endian)
HEADER_SIZE = struct.calcsize(HEADER_FMT)   #7 bytes
MAX_NAME_BYTES = 40     #app cuts street names down to this

STALE_TIMEOUT = 5.0     #nothing for 5 sec = assume phone is gone

#packet is in meters, hud shows ft/mi
METERS_PER_MILE = 1609.344
FEET_PER_METER = 3.28084
FEET_UNTIL_MILES = 0.1  #under 0.1 mi show ft, otherwise mi

#turn types. only add new ones at the end, otherwise the numbers shift and app/pi disagree
TURN_NONE = 0           #no active route
TURN_STRAIGHT = 1
TURN_LEFT = 2
TURN_RIGHT = 3
TURN_SLIGHT_LEFT = 4
TURN_SLIGHT_RIGHT = 5
TURN_SHARP_LEFT = 6
TURN_SHARP_RIGHT = 7
TURN_UTURN = 8
TURN_ROUNDABOUT = 9
TURN_ARRIVE = 10
TURN_FORK_LEFT = 11
TURN_FORK_RIGHT = 12
TURN_MERGE = 13
TURN_RAMP_LEFT = 14
TURN_RAMP_RIGHT = 15

TURN_NAMES = {
    TURN_NONE: "none",
    TURN_STRAIGHT: "straight",
    TURN_LEFT: "left",
    TURN_RIGHT: "right",
    TURN_SLIGHT_LEFT: "slight left",
    TURN_SLIGHT_RIGHT: "slight right",
    TURN_SHARP_LEFT: "sharp left",
    TURN_SHARP_RIGHT: "sharp right",
    TURN_UTURN: "u-turn",
    TURN_ROUNDABOUT: "roundabout",
    TURN_ARRIVE: "arrive",
    TURN_FORK_LEFT: "fork left",
    TURN_FORK_RIGHT: "fork right",
    TURN_MERGE: "merge",
    TURN_RAMP_LEFT: "ramp left",
    TURN_RAMP_RIGHT: "ramp right",
}


class NavData:
    def __init__(self, turn=TURN_NONE, dist=0, remaining=0, street="", valid=False):
        self.turn = turn            #one of the TURN_ values
        self.dist = dist            #distance to the turn (m)
        self.remaining = remaining  #meters left in the whole route
        self.street = street        #road name, can be 'toward X' if the road has no name
        self.valid = valid          #goes false if the phone stops sending
        self.last_update = 0.0      #when the last good packet showed up


def pack_nav(turn: int, dist: int, street: str, remaining: int = 0) -> bytes:
    """
    - builds a packet, mostly for testing / as a reference for the app
    - distances get clamped to 0-65535 since they're uint16
    - street name gets cut to 40 bytes without breaking a utf-8 char in half
    """
    name = street.encode("utf-8")[:MAX_NAME_BYTES].decode("utf-8", errors="ignore").encode("utf-8")
    dist = max(0, min(int(dist), 0xFFFF))
    remaining = max(0, min(int(remaining), 0xFFFF))
    return struct.pack(HEADER_FMT, PACKET_VERSION, turn, dist, remaining, len(name)) + name


def unpack_nav(data: bytes) -> NavData | None:
    """
    - turns raw bytes from the phone back into NavData
    - returns None if it's junk (too short, wrong version, name length doesn't add up)
    """
    if len(data) < HEADER_SIZE:
        return None
    version, turn, dist, remaining, name_len = struct.unpack_from(HEADER_FMT, data)
    if version != PACKET_VERSION or len(data) < HEADER_SIZE + name_len:
        return None
    street = bytes(data[HEADER_SIZE:HEADER_SIZE + name_len]).decode("utf-8", errors="replace")
    return NavData(turn, dist, remaining, street, valid=True)


def format_imperial(meters: int) -> str:
    """
    - meters -> text for the hud, same rule the app uses
    - under 0.1 mi shows feet, ex: 150 m -> "492 ft"
    - otherwise miles w/ 1 decimal, ex: 1200 m -> "0.7 mi"
    """
    miles = meters / METERS_PER_MILE
    if miles < FEET_UNTIL_MILES:
        return f"{round(meters * FEET_PER_METER)} ft"
    return f"{miles:.1f} mi"


def check_stale(nav: NavData) -> NavData:
    """
    - sets valid = false if the phone hasn't sent anything in a while (disconnected / app closed)
    - keeps the old values so the display can decide what to do with them
    """
    if nav.valid and time.monotonic() - nav.last_update > STALE_TIMEOUT:
        nav.valid = False
    return nav
