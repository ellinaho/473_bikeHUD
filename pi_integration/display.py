"""
SixOS - the operating system powering the SixVision helmet
User Interface Design by Ishan Kumar

Run standalone to test:
    SDL_VIDEODRIVER=kmsdrm python3 display.py   # fullscreen on the Pi (OS Lite, no desktop)
    python3 display.py --window                 # 640x360 window for dev on a laptop
"""

import io
import math
import os
import re
import sys
import pygame
import random
import time
from datetime import datetime
from zoneinfo import ZoneInfo

from phone_packet import TURN_NAMES, TURN_NONE, FEET_PER_METER, format_imperial

# color definitions
BLACK = (0, 0, 0)
WHITE = (255, 255, 255)
GREY = (90, 90, 90)
RED = (232, 44, 30)
GREEN = (60, 200, 90)
LIGHT_GREY = (170, 170, 170)

# HUD colors: kept muted on purpose so nothing (esp. the threat page) is a jumpscare
HUD_WHITE = (236, 236, 236)
CHEVRON = (150, 150, 150)        # the < > hints around the mode icon
RING_GREEN = (50, 102, 64)       # normal ring
RING_THREAT = (88, 44, 42)       # ring while a threat is showing (dull brick)
THREAT_RED = (206, 86, 74)       # threat text + direction marker (soft coral, not alarm red)
PLACEHOLDER = (120, 120, 120)    # unknown turn type

# assets path
ASSETS = os.path.join(os.path.dirname(os.path.abspath(__file__)), "assets")

# turn name (TURN_NAMES) -> icon in assets
TURN_ICONS = {
    "straight": "straight.svg",
    "left": "turnLeft.svg",
    "right": "turnRight.svg",
    "slight left": "turn_slight_left.svg",
    "slight right": "turn_slight_right.svg",
    "sharp left": "turn_sharp_left.svg",
    "sharp right": "turn_sharp_right.svg",
    "u-turn": "u_turn_left.svg",
    "roundabout": "roundabout_right.svg",
    "arrive": "sports_score.svg",
    "fork left": "fork_left.svg",
    "fork right": "fork_right.svg",
    "merge": "merge.svg",
    "ramp left": "ramp_left.svg",
    "ramp right": "ramp_right.svg",
}

# Hard-coded mock values until real data is wired in
# Used as default in mock mode as well
DISPLAY_DATA = {
    "speed": 15,
    "units": "mph",
    "trip_mi": 0.0,          # GPS distance travelled since boot (mi)
    "mode": 0,               # knob mode -> which info is shown (INFO_BY_MODE)
    "big": True,             # short click toggles small/big (see pick_layout)
    "center": "info",        # what's big in the middle: "threat" | "nav" | "info" | None
    "bottom": None,          # what's small at the bottom: "nav" | "info" | None
    "nav_valid": False,
    "turn_distance": "0 ft",
    "turn": TURN_NONE,       # turn type code from the phone
    "time": "4:00 pm",
    "radar_alert": False,
    "radar_alert_angle": 0,
    "radar_dist_ft": None,   # distance to closest approaching vehicle (ft), None when no alert
    "debug": False,          # long press toggles between debug and display
    "debug_cols": [[], []],  # [(text, color, is_header), ...] for left / right column
}

# The ESP sends a radar packet every frame (~10 Hz), threat or not. If none has arrived
# for this long, the link is down, so clear the alert instead of freezing the last one.
RADAR_STALE_S = 0.5
# GPS posts every RMC (1 Hz) and nav is posted every 1 s by the watchdog. If nothing has come for
# this long, that worker is stuck or restarting: stop showing its old values as if they were live.
GPS_STALE_S = 3.0
NAV_STALE_S = 3.0
PHONE_SPEED_STALE_S = 3.0

# CPU saving: only redraw when something on screen changed. The data changes far slower than the
# 30 fps loop (speed/nav ~1 Hz, radar ~10 Hz, clock 1/min), and the last frame simply stays on
# screen until the next flip. FORCE_REDRAW_S redraws anyway as a safety net; the debug screen's
# "x.xs ago" text changes every frame, so it is capped at 1 / DEBUG_REDRAW_S fps.
FORCE_REDRAW_S = 1.0
DEBUG_REDRAW_S = 0.2

# On screen imperial, sensors metric, convert here
KPH_TO_MPH = 0.621371
KM_TO_MI = 0.621371
MPS_TO_MPH = 2.23694

# Turning the knob picks which single piece of info the HUD shows
INFO_BY_MODE = {0: "time", 1: "distance", 2: "speed"}

# Keep the threat page up this long after the last threat packet, so a vehicle that drops out
# of the radar for a frame or two doesn't make the screen flicker between pages.
THREAT_HOLD_S = 1.0
_last_threat = 0.0   # time.monotonic() of the last threat packet


def pick_layout(big: bool, nav_active: bool, threat: bool):
    """The HUD's control flow. Returns (center, bottom): what's drawn big in the middle and
    what's drawn small at the bottom.

        threat              -> threat page,  nav small if nav is active, else info small
        nav,    big         -> nav big,      info small
        nav,    small       -> nothing big,  nav small (info hidden)
        no nav, big         -> info big,     nothing at the bottom
        no nav, small       -> nothing big,  info small
    """
    if threat:
        return "threat", ("nav" if nav_active else "info")
    if nav_active:
        return ("nav", "info") if big else (None, "nav")
    return ("info", None) if big else (None, "info")


def is_threat_showing() -> bool:
    """True while the threat page is up (main.py ignores clicks then)."""
    return DISPLAY_DATA["center"] == "threat"

# Last GPS time anchor (utc_epoch, utc_mono). Kept after the fix is lost: time.monotonic() keeps
# counting, so the clock stays right without wifi/NTP. None until the first GPS fix since boot.
_gps_clock = None
CLOCK_TZ = ZoneInfo("America/New_York")   # HUD clock timezone (handles EST/EDT), independent of the Pi's setting

ticks = 0
mock_turn_ft = 0   # mock mode only: fake countdown to the next turn (ft)
MOCK = {"nav": False, "threat": False}   # mock mode only: toggled from the keyboard (see __main__)

def load_svg(name: str, height: int) -> pygame.Surface:
    """Load an SVG from the assets folder, rasterized at the given height (aspect preserved).

    This function is important because earlier I was running into issues where SVGs would
    look very blurry when scaled up. This fucntion fixes that.
    """
    path = os.path.join(ASSETS, name)
    svg = open(path, encoding="utf-8").read()
    vb = re.search(r'viewBox="([\d.\s-]+)"', svg)
    _, _, vw, vh = map(float, vb.group(1).split())
    width = max(1, round(vw * height / vh))
    svg = re.sub(r'\s(width|height)="[^"]*"', "", svg, count=2)  # drop any declared size
    svg = svg.replace("<svg", f'<svg width="{width}" height="{height}"', 1)
    img = pygame.image.load(io.BytesIO(svg.encode("utf-8")), name).convert_alpha()
    # force white: pygame's SVG rasterizer ignores CSS <style> fills, leaving them black
    img.fill(WHITE + (0,), special_flags=pygame.BLEND_RGBA_ADD)
    return img


def draw_arc(surface, color, center, radius, start_deg, end_deg, width):
    """Helper function to draw arc bands. Angles in degrees, 0 = right, 90 = up, counterclockwise."""
    cx, cy = center
    steps = max(2, int(abs(end_deg - start_deg)))
    outer, inner = [], []
    for i in range(steps + 1):
        a = math.radians(start_deg + (end_deg - start_deg) * i / steps)
        outer.append((cx + radius * math.cos(a), cy - radius * math.sin(a)))
        inner.append((cx + (radius - width) * math.cos(a), cy - (radius - width) * math.sin(a)))
    pygame.draw.polygon(surface, color, outer + inner[::-1])


def make_icon(kind: str, size: int, color) -> pygame.Surface:
    """Small line icons for the mode row: "time" (clock), "distance" (route line), "speed"
    (gauge), and the "chev_l" / "chev_r" chevrons. Drawn at 4x and scaled down to smooth the edges."""
    k = 4
    S = size * k
    surf = pygame.Surface((S, S), pygame.SRCALPHA)
    lw = S * 0.11
    c = (S / 2, S / 2)

    def line(pts):   # thick polyline with round joints / ends
        for a, b in zip(pts, pts[1:]):
            pygame.draw.line(surf, color, a, b, int(lw))
        for p in pts:
            pygame.draw.circle(surf, color, p, lw / 2)

    if kind == "time":
        draw_arc(surf, color, c, S / 2, 0, 360, lw)
        line([(S * 0.5, S * 0.24), c, (S * 0.68, S * 0.68)])
    elif kind == "distance":
        pts = [(S * 0.1, S * 0.78), (S * 0.36, S * 0.42), (S * 0.6, S * 0.62), (S * 0.88, S * 0.24)]
        line(pts)
        for p in (pts[0], pts[-1]):
            pygame.draw.circle(surf, color, p, lw * 1.1)
    elif kind == "speed":
        draw_arc(surf, color, (S / 2, S * 0.58), S / 2, -25, 205, lw)
        line([(S / 2, S * 0.58), (S * 0.74, S * 0.32)])
    elif kind == "chev_l":
        line([(S * 0.66, S * 0.12), (S * 0.3, S * 0.5), (S * 0.66, S * 0.88)])
    elif kind == "chev_r":
        line([(S * 0.34, S * 0.12), (S * 0.7, S * 0.5), (S * 0.34, S * 0.88)])
    return pygame.transform.smoothscale(surf, (size, size))


def format_clock(dt) -> str:
    """'3:00 pm' (no leading zero, lowercase am/pm, as in the design)."""
    return f"{dt.hour % 12 or 12}:{dt.minute:02d} {'am' if dt.hour < 12 else 'pm'}"


class SixVisionDisplay:
    def __init__(self, width: int = 0, height: int = 0, fullscreen: bool = True, fps: int = 30,
                 mirror: bool = False):
        # width/height of 0 means "use the current screen resolution" when fullscreen
        # mirror: flip every frame vertically (upside down) for the HUD optics. main.py turns it
        # on for the real display, off for --web.
        self.mirror = mirror
        self.width = width
        self.height = height
        self.fullscreen = fullscreen
        self.fps = fps
        self.screen = None
        self.clock = None
        self.display_on = True
        self._last_sig = None      # what was on screen at the last flip (see _frame_signature)
        self._last_draw = 0.0      # time.monotonic() of the last flip

    def display_init(self) -> bool:
        """Open the window, hide the cursor, load fonts and assets once. Returns False if the panel can't be opened."""
        pygame.init()
        flags = pygame.FULLSCREEN if self.fullscreen else 0
        try:
            self.screen = pygame.display.set_mode((self.width, self.height), flags)
        except pygame.error as e:
            print(f"[DISPLAY] Could not open display: {e}")
            return False

        # read back the real size in case we asked for (0, 0)
        self.width, self.height = self.screen.get_size()
        pygame.display.set_caption("SixOS")
        pygame.mouse.set_visible(False)
        self.clock = pygame.time.Clock()

        H = self.height
        # using the SF Pro font (thank you apple ily)
        display_bold = os.path.join(ASSETS, "SF-Pro-Display-Bold.otf")
        text_bold = os.path.join(ASSETS, "SF-Pro-Text-Bold.otf")
        self._display_bold = display_bold
        self.font_big = pygame.font.Font(display_bold, int(H * 0.28))          # big value + units
        self.font_small_val = pygame.font.Font(display_bold, int(H * 0.15))    # small value ("20")
        self.font_small_unit = pygame.font.Font(display_bold, int(H * 0.105))  # small units ("mph")
        self.font_threat_label = pygame.font.Font(text_bold, int(H * 0.095))   # "THREAT"
        self.font_debug_head = pygame.font.Font(display_bold, int(H * 0.06))
        self.font_debug = pygame.font.Font(text_bold, int(H * 0.045))
        self.logo = load_svg("smallLogo.svg", int(H * 0.12))
        icon = int(H * 0.13)
        self.mode_icons = {k: make_icon(k, icon, HUD_WHITE) for k in ("time", "distance", "speed")}
        self.chevrons = (make_icon("chev_l", int(H * 0.075), CHEVRON),
                         make_icon("chev_r", int(H * 0.075), CHEVRON))
        self._turn_icons = {}   # (direction, size) -> Surface, see turn_icon()

        # driver should be "KMSDRM" on the Pi; "offscreen"/"dummy" means nothing reaches HDMI
        print(f"Started SixOS with dimensions {self.width}x{self.height} (SDL video driver: {pygame.display.get_driver()})")
        return True

    def _frame_signature(self):
        """Everything that affects what's drawn. Same signature = same picture, so skip the redraw."""
        if not self.display_on:
            return ("off",)
        if DISPLAY_DATA["debug"]:
            return ("debug", DISPLAY_DATA["time"], DISPLAY_DATA["debug_cols"])
        # floats rounded so tiny sensor jitter (e.g. 0.001 deg of radar angle) doesn't force a redraw
        return ("hud",) + tuple(round(v, 1) if isinstance(v, float) else v
                                for k, v in DISPLAY_DATA.items() if k != "debug_cols")

    def render(self):
        """Draw one frame and push it to the screen, but only if something changed."""
        now = time.monotonic()
        sig = self._frame_signature()
        min_gap = DEBUG_REDRAW_S if (self.display_on and DISPLAY_DATA["debug"]) else 0.0
        overdue = now - self._last_draw >= FORCE_REDRAW_S
        if not overdue and (sig == self._last_sig or now - self._last_draw < min_gap):
            self.clock.tick(self.fps)   # nothing new: keep the loop's pace, skip drawing
            return
        self._last_sig, self._last_draw = sig, now

        if not self.display_on:
            if self.screen is not None:
                self.screen.fill(BLACK)
                pygame.display.flip()
                self.clock.tick(self.fps)
            return

        if DISPLAY_DATA["debug"]:
            self.render_debug()
            return

        W, H = self.width, self.height
        s = self.screen

        # set background. becomes transparent when projected on vision
        s.fill(BLACK)
        center = DISPLAY_DATA["center"]
        threat = center == "threat"

        # main ring: circle centred just above the top edge so only the lower half shows.
        # Turns a dull red while a threat is showing.
        draw_arc(s, RING_THREAT if threat else RING_GREEN, self.ring_center(), self.ring_radius(),
                 180, 360, H * 0.03)

        # big content in the middle (pick_layout decides which)
        if threat:
            self.draw_threat(s)
        elif center == "nav":
            self.draw_nav_big(s)
        elif center == "info":
            self.draw_info_big(s)

        # small content just above the bottom of the ring
        bottom = DISPLAY_DATA["bottom"]
        if bottom == "nav":
            self.draw_nav_small(s)
        elif bottom == "info":
            self.draw_info_small(s)

        # logo, bottom-centre
        s.blit(self.logo, self.logo.get_rect(center=(W / 2, H * 0.92)))

        self._present()

    # ---------- layout helpers ----------

    def ring_center(self):
        return (self.width / 2, -self.height * 0.03)

    def ring_radius(self):
        return self.height * 0.85

    # vertical positions (fraction of H) of each row, from the design
    ROW_ICON = 0.165     # mode icon with < >
    ROW_BIG = 0.44       # big value (info)
    ROW_BIG_HIGH = 0.37  # big value when something sits above/below it (nav, threat)
    ROW_LABEL = 0.15     # "THREAT"
    ROW_SMALL = 0.655    # small info / nav at the bottom of the ring

    @staticmethod
    def cap_height(font):
        return font.get_ascent() * 0.74   # SF Pro: cap height ~0.74 of ascent

    def draw_row(self, s, parts, cy, gap):
        """Draw parts side by side, centred horizontally, text sitting on one baseline whose
        capital letters are centred on y = cy. parts: list of ("text", font, string, color)
        or ("img", surface)."""
        fonts = [p[1] for p in parts if p[0] == "text"]
        cap = max(self.cap_height(f) for f in fonts) if fonts else 0
        baseline = cy + cap / 2
        placed = []
        for p in parts:
            if p[0] == "text":
                _, font, text, color = p
                surf = font.render(text, True, color)
                placed.append((surf, baseline - font.get_ascent()))
            else:
                surf = p[1]
                placed.append((surf, cy - surf.get_height() / 2))
        total = sum(surf.get_width() for surf, _ in placed) + gap * (len(placed) - 1)
        x = self.width / 2 - total / 2
        for surf, top in placed:
            s.blit(surf, (x, top))
            x += surf.get_width() + gap

    def value_units(self, value, units, vfont, ufont, color=HUD_WHITE):
        """Row parts for "20 mph": value and units on one baseline (units may be '')."""
        parts = [("text", vfont, value, color)]
        if units:
            parts.append(("text", ufont, units, color))
        return parts

    # ---------- info (mode 0 time / 1 distance / 2 speed) ----------

    def info_text(self):
        """(value, units) for the current mode's info, e.g. ("3:00", "pm"), ("3.1", "mi"), ("20", "mph")."""
        kind = INFO_BY_MODE.get(DISPLAY_DATA["mode"], "time")
        if kind == "speed":
            return str(DISPLAY_DATA["speed"]), DISPLAY_DATA["units"]
        if kind == "distance":
            return f"{DISPLAY_DATA['trip_mi']:.1f}", "mi"
        value, _, units = DISPLAY_DATA["time"].partition(" ")
        return value, units

    def draw_info_big(self, s):
        """Big mode: '< icon >' on top (the knob scrolls between modes), value + units big below."""
        H = self.height
        kind = INFO_BY_MODE.get(DISPLAY_DATA["mode"], "time")
        gap = int(H * 0.06)
        self.draw_row(s, [("img", self.chevrons[0]), ("img", self.mode_icons[kind]),
                          ("img", self.chevrons[1])], H * self.ROW_ICON, gap)
        value, units = self.info_text()
        self.draw_row(s, self.value_units(value, units, self.font_big, self.font_big),
                      H * self.ROW_BIG, self.font_big.size(" ")[0])

    def draw_info_small(self, s):
        """Small mode: '20 mph' near the bottom of the ring, units smaller than the value."""
        value, units = self.info_text()
        self.draw_row(s, self.value_units(value, units, self.font_small_val, self.font_small_unit),
                      self.height * self.ROW_SMALL, self.font_small_val.size(" ")[0] * 0.6)

    # ---------- nav ----------

    def turn_icon(self, turn, size):
        """Arrow for a turn type code, size is the height in px. Unknown codes get a '?' box."""
        key = (turn, size)
        if key not in self._turn_icons:
            icon = TURN_ICONS.get(TURN_NAMES.get(turn))
            if icon:
                surf = load_svg(icon, size)
            else:
                surf = pygame.Surface((size, size), pygame.SRCALPHA)
                pygame.draw.rect(surf, PLACEHOLDER, surf.get_rect(), max(1, size // 14),
                                 border_radius=size // 6)
                font = pygame.font.Font(self._display_bold, int(size * 0.55))
                label = font.render("?", True, PLACEHOLDER)
                surf.blit(label, label.get_rect(center=(size / 2, size / 2)))
            self._turn_icons[key] = surf
        return self._turn_icons[key]

    def nav_parts(self, vfont, ufont, icon_size):
        """Row parts for '[arrow] 350 ft'."""
        value, _, units = DISPLAY_DATA["turn_distance"].partition(" ")
        return [("img", self.turn_icon(DISPLAY_DATA["turn"], icon_size))] + \
            self.value_units(value, units, vfont, ufont)

    def draw_nav_big(self, s):
        """Nav, big mode: '[arrow] 350 ft' big in the centre (mode info goes small below it)."""
        H = self.height
        gap = self.font_big.size(" ")[0]
        self.draw_row(s, self.nav_parts(self.font_big, self.font_big, int(H * 0.2)),
                      H * self.ROW_BIG_HIGH, gap)

    def draw_nav_small(self, s):
        """Nav small, at the bottom of the ring (nav small mode, or under a threat)."""
        H = self.height
        gap = self.font_small_val.size(" ")[0] * 0.6
        self.draw_row(s, self.nav_parts(self.font_small_val, self.font_small_unit, int(H * 0.1)),
                      H * self.ROW_SMALL, gap)

    # ---------- threat ----------

    def draw_threat(self, s):
        """Threat page: 'THREAT', the vehicle's distance big, and a thick marker on the ring
        pointing where it's coming from (ring bottom = straight behind)."""
        H = self.height
        a = 270 - DISPLAY_DATA["radar_alert_angle"]
        draw_arc(s, THREAT_RED, self.ring_center(), self.ring_radius() + H * 0.012,
                 max(180, a - 14), min(360, a + 14), H * 0.1)
        self.draw_row(s, [("text", self.font_threat_label, "THREAT", THREAT_RED)],
                      H * self.ROW_LABEL, 0)
        self.draw_radar_distance(s, DISPLAY_DATA["radar_dist_ft"])

    def draw_radar_distance(self, s, dist_ft):
        """Vehicle distance, big, in the threat colour. dist_ft is feet (float), or None if unknown."""
        if dist_ft is None:
            return
        self.draw_row(s, self.value_units(f"{dist_ft:.0f}", "ft", self.font_big, self.font_big, THREAT_RED),
                      self.height * self.ROW_BIG_HIGH, self.font_big.size(" ")[0])

    def render_debug(self):
        """Debug screen: two columns of sensor / link status built by build_debug_cols()."""
        W, H = self.width, self.height
        s = self.screen
        s.fill(BLACK)

        title = self.font_debug_head.render("DEBUG  (hold: close, hold 3s: quit HUD)", True, WHITE)
        s.blit(title, (W * 0.04, H * 0.03))
        clock = self.font_debug.render(DISPLAY_DATA["time"], True, LIGHT_GREY)
        s.blit(clock, clock.get_rect(topright=(W * 0.96, H * 0.04)))

        for col, x in zip(DISPLAY_DATA["debug_cols"], (W * 0.04, W * 0.52)):
            y = H * 0.15
            for text, color, header in col:
                if header:
                    y += H * 0.02
                font = self.font_debug_head if header else self.font_debug
                s.blit(font.render(text, True, color), (x, y))
                y += font.get_linesize()

        self._present()

    def _present(self):
        """Show the finished frame (flipped first if self.mirror) and keep the loop's pace."""
        if self.mirror:
            # flip(surface, horizontal, vertical): vertical only
            self.screen.blit(pygame.transform.flip(self.screen, False, True), (0, 0))
        pygame.display.flip()
        self.clock.tick(self.fps)

    def should_quit(self, on_key=None) -> bool:
        """Drain the event queue. True if the window was closed or ESC was pressed.
        on_key(key) is called for every other key press (standalone keyboard testing)."""
        for event in pygame.event.get():
            if event.type == pygame.QUIT:
                return True
            if event.type == pygame.KEYDOWN:
                if event.key == pygame.K_ESCAPE:
                    return True
                if on_key is not None:
                    on_key(event.key)
        return False

    def display_close(self):
        """Release the display on shutdown."""
        pygame.quit()

def _age(t):
    """'1.2s ago' for a time.monotonic() timestamp, 'never' if 0."""
    return f"{time.monotonic() - t:.1f}s ago" if t else "never"

def build_debug_cols(state):
    """Debug screen text. Left: GPS + BLE links. Right: radar packet + nav packet."""
    H, T = True, False   # header / normal line

    # --- GPS ---
    g = state.gps
    gps = [("GPS", WHITE, H)]
    if g is None:
        gps.append(("no data from GPS", RED, T))
    else:
        gps.append((f"fix: {'YES' if g.valid else 'NO'}   sats: {g.sats}   hdop: {g.hdop:.1f}",
                    GREEN if g.valid else RED, T))
        gps.append((f"lat {g.lat:.5f}   lon {g.lon:.5f}", WHITE, T))
        gps.append((f"speed {g.speed * KPH_TO_MPH:.1f} mph   hdg {g.heading:.0f}\u00b0", WHITE, T))
        gps.append((f"dist {g.dist * KM_TO_MI:.2f} mi", WHITE, T))
    gps.append((f"last update: {_age(state.gps_time)}", LIGHT_GREY, T))

    # --- BLE links ---
    b = state.ble or {}
    ble = [("BLE", WHITE, H)]
    if state.ble is None:
        ble.append(("no status from watchdog yet", RED, T))
    else:
        ble.append((f"ESP32: {'connected' if b.get('esp') else 'DISCONNECTED'}",
                    GREEN if b.get("esp") else RED, T))
        ble.append((f"phone: {b.get('phone') or 'DISCONNECTED'}",
                    GREEN if b.get("phone") else RED, T))

    # --- Radar packet ---
    r = state.radar or {}
    threat = r.get("tier", 0) > 0
    raw = r.get("raw", "").split()
    radar = [("RADAR", WHITE, H),
             (f"threat: {'YES' if threat else 'no'}", RED if threat else GREEN, T),
             (f"dist {r.get('dist', 0.0) * FEET_PER_METER:.1f} ft   speed {r.get('speed', 0.0) * MPS_TO_MPH:.1f} mph", WHITE, T),
             (f"angle {r.get('angle', 0.0):.1f}\u00b0", WHITE, T)]
    for i in range(0, len(raw), 8):
        radar.append((("raw: " if i == 0 else "     ") + " ".join(raw[i:i + 8]), LIGHT_GREY, T))
    radar.append((f"pkts {b.get('radar_count', 0)}   last: {_age(state.radar_time)}", LIGHT_GREY, T))

    # --- Nav packet ---
    n = state.nav
    nav = [("NAV", WHITE, H)]
    if n is None:
        nav.append(("no data from phone", RED, T))
    else:
        nav.append((f"valid: {'YES' if n.valid else 'NO'}", GREEN if n.valid else RED, T))
        nav.append((f"{TURN_NAMES.get(n.turn, n.turn)} in {format_imperial(n.dist)}", WHITE, T))
        nav.append((f"'{n.street}'", WHITE, T))
        ps = phone_speed(state)
        nav.append((f"phone speed: {'--' if ps is None else f'{ps * MPS_TO_MPH:.1f} mph'}", WHITE, T))
        nav.append((f"last update: {_age(n.last_update)}", LIGHT_GREY, T))
    if getattr(state, "demo", None):
        nav.append((f"DEMO: {state.demo.speed_mph()} mph   trip {state.demo.trip_mi():.2f} mi", GREEN, T))

    return [gps + ble, radar + nav]

def phone_speed(state):
    """Phone GPS speed in m/s, or None if the app isn't sending it or it's old."""
    n = getattr(state, "nav", None)
    s = getattr(n, "speed_mps", None)
    if s is None or time.monotonic() - getattr(n, "last_update", 0.0) > PHONE_SPEED_STALE_S:
        return None
    return s

def update_display_data(state=None):
    """Function that runs every 1/30 seconds and updates the display data.

    When a HUD state object is provided, it maps the live sensor data into the
    display's data dictionary. Without a state, it keeps the mock demo values.
    """

    global ticks, mock_turn_ft, _gps_clock, _last_threat

    if state is not None:
        now = time.monotonic()
        gps_fresh = bool(state.gps_time) and now - state.gps_time < GPS_STALE_S
        nav_fresh = bool(getattr(state, "nav_time", 0.0)) and now - state.nav_time < NAV_STALE_S

        DISPLAY_DATA["mode"] = int(state.mode)
        DISPLAY_DATA["big"] = getattr(state, "big", True)
        DISPLAY_DATA["debug"] = getattr(state, "debug", False)
        if DISPLAY_DATA["debug"]:
            DISPLAY_DATA["debug_cols"] = build_debug_cols(state)

        demo = getattr(state, "demo", None)
        if demo:
            # --demo: follow the phone's simulated ride (see demo_ride.py)
            DISPLAY_DATA["speed"] = demo.speed_mph()
            DISPLAY_DATA["units"] = "mph"
            DISPLAY_DATA["trip_mi"] = demo.trip_mi()
        elif gps_fresh and state.gps and getattr(state.gps, "valid", False):
            speed_kph = float(getattr(state.gps, "speed", 0.0))
            DISPLAY_DATA["speed"] = max(0, round(speed_kph * KPH_TO_MPH))
            DISPLAY_DATA["units"] = "mph"
        elif phone_speed(state) is not None:
            # no GPS fix on the Pi, use the phone's GPS speed
            DISPLAY_DATA["speed"] = max(0, round(phone_speed(state) * MPS_TO_MPH))
            DISPLAY_DATA["units"] = "mph"
        else:
            DISPLAY_DATA["speed"] = 0
            DISPLAY_DATA["units"] = "mph"
        # trip distance: gps.py only adds to it while moving with a fix, so the last value is
        # always right to show, even when the fix drops (it just stops counting)
        if state.gps and not demo:
            DISPLAY_DATA["trip_mi"] = float(getattr(state.gps, "dist", 0.0)) * KM_TO_MI

        if nav_fresh and state.nav and getattr(state.nav, "valid", False):
            turn_code = getattr(state.nav, "turn", TURN_NONE)
            DISPLAY_DATA["turn"] = turn_code
            DISPLAY_DATA["nav_valid"] = turn_code != TURN_NONE
            DISPLAY_DATA["turn_distance"] = format_imperial(int(getattr(state.nav, "dist", 0)))
        else:
            DISPLAY_DATA["nav_valid"] = False
            DISPLAY_DATA["turn_distance"] = "0 ft"
            DISPLAY_DATA["turn"] = TURN_NONE

        # only trust radar data that is fresh; a dropped link must not leave a stale alert on screen
        radar_fresh = bool(state.radar_time) and now - state.radar_time < RADAR_STALE_S
        if radar_fresh and state.radar and state.radar.get("tier", 0) > 0:
            _last_threat = now
            dist = float(state.radar.get("dist", 0.0))
            DISPLAY_DATA["radar_alert"] = True
            DISPLAY_DATA["radar_alert_angle"] = float(state.radar.get("angle", 0.0))
            DISPLAY_DATA["radar_dist_ft"] = dist * FEET_PER_METER
        elif _last_threat and now - _last_threat < THREAT_HOLD_S:
            pass   # threat just dropped out: hold the page with its last values (THREAT_HOLD_S)
        else:
            DISPLAY_DATA["radar_alert"] = False
            DISPLAY_DATA["radar_alert_angle"] = 0
            DISPLAY_DATA["radar_dist_ft"] = None

        # clock: GPS time when we've had a fix (the Pi has no RTC and no wifi on the road),
        # otherwise the system clock. Always shown in New York time (CLOCK_TZ).
        if state.gps and getattr(state.gps, "utc_epoch", None) is not None:
            _gps_clock = (state.gps.utc_epoch, state.gps.utc_mono)
        if _gps_clock is not None:
            utc_epoch, utc_mono = _gps_clock
            DISPLAY_DATA["time"] = format_clock(datetime.fromtimestamp(utc_epoch + now - utc_mono, CLOCK_TZ))
        else:
            DISPLAY_DATA["time"] = format_clock(datetime.now(CLOCK_TZ))

        DISPLAY_DATA["center"], DISPLAY_DATA["bottom"] = pick_layout(
            DISPLAY_DATA["big"], DISPLAY_DATA["nav_valid"], DISPLAY_DATA["radar_alert"])
        return

    # 30 ticks = ~1s
    if (ticks % 5) == 0:
        DISPLAY_DATA["speed"] += int((random.random() * 4) - 2)
        if DISPLAY_DATA["speed"] < 1:
            DISPLAY_DATA["speed"] = 1

    if (ticks % 25) == 0:
        if mock_turn_ft == 0:
            mock_turn_ft = 500
            DISPLAY_DATA["turn"] = DISPLAY_DATA["turn"] % 15 + 1   # cycle through all turn types

        mock_turn_ft -= 50
        DISPLAY_DATA["turn_distance"] = f"{mock_turn_ft} ft"
        DISPLAY_DATA["trip_mi"] += 0.01
    DISPLAY_DATA["nav_valid"] = MOCK["nav"]

    DISPLAY_DATA["radar_alert_angle"] = ((DISPLAY_DATA["radar_alert_angle"] - 2 + 90) % 180) - 90
    DISPLAY_DATA["radar_alert"] = MOCK["threat"]
    mock_dist_m = 2.0 + 6.0 * (ticks % 90) / 90                     # mock: 2-8 m
    DISPLAY_DATA["radar_dist_ft"] = mock_dist_m * FEET_PER_METER

    DISPLAY_DATA["time"] = format_clock(datetime.now(CLOCK_TZ))
    DISPLAY_DATA["center"], DISPLAY_DATA["bottom"] = pick_layout(
        DISPLAY_DATA["big"], DISPLAY_DATA["nav_valid"], DISPLAY_DATA["radar_alert"])

    if ticks == 100000:
        ticks = 0

    ticks += 1

# --- Main ---
if __name__ == "__main__":
    # window mode for easy laptop dev away from pi
    if "--window" in sys.argv:
        display = SixVisionDisplay(width=640, height=360, fullscreen=False)
    else:
        display = SixVisionDisplay()

    if not display.display_init():
        sys.exit(1)

    # keyboard stands in for the encoder + sensors:
    #   left/right = turn knob (mode)   space = click (small/big)   d = long press (debug)
    #   n = nav packets on/off          t = threat on/off
    def on_key(key):
        if key in (pygame.K_LEFT, pygame.K_RIGHT) and not DISPLAY_DATA["debug"]:
            step = 1 if key == pygame.K_RIGHT else -1
            DISPLAY_DATA["mode"] = (DISPLAY_DATA["mode"] + step) % len(INFO_BY_MODE)
        elif key == pygame.K_SPACE and not is_threat_showing():
            DISPLAY_DATA["big"] = not DISPLAY_DATA["big"]
        elif key == pygame.K_n:
            MOCK["nav"] = not MOCK["nav"]
        elif key == pygame.K_t:
            MOCK["threat"] = not MOCK["threat"]
        elif key == pygame.K_d:
            DISPLAY_DATA["debug"] = not DISPLAY_DATA["debug"]
        print(f"mode {DISPLAY_DATA['mode']} ({INFO_BY_MODE[DISPLAY_DATA['mode']]})  big={DISPLAY_DATA['big']}  "
              f"nav={MOCK['nav']}  threat={MOCK['threat']}  -> (center, bottom) = "
              f"{pick_layout(DISPLAY_DATA['big'], MOCK['nav'], MOCK['threat'])}")

    print("keys: left/right = mode, space = small/big, n = nav, t = threat, d = debug, esc = quit")
    try:
        # only keep the display on while window open
        # (lets the x button close it)
        while not display.should_quit(on_key):
            update_display_data()
            display.render()
    except KeyboardInterrupt:
        pass
    finally:
        display.display_close()