"""
Demo ride (main.py --demo): speed and trip distance from the phone's nav simulation.

At the expo nobody actually rides, so the Pi's GPS doesn't move and the HUD would show 0 mph.
The phone app can simulate riding the route (Google's nav simulator), and every nav packet
carries `remaining` = metres left to the destination. As the simulated rider moves, that number
drops, so:
    trip distance = sum of all the drops in `remaining`
    speed         = how fast it dropped over the last few seconds
In --demo these replace the GPS speed/trip on the HUD. Everything else (clock, turns, radar)
is unchanged.

Edge cases:
  - remaining goes UP (Google rerouted, or a new route started): not counted, it just becomes
    the new starting point. Trip distance never goes down; like the GPS trip, it counts since boot.
  - a drop too big to be riding (e.g. nav stopped and `remaining` fell to 0): not counted.
  - no new nav packet for STALE_S (phone stopped / disconnected): speed shows 0.
"""

import time
from collections import deque

SPEED_WINDOW_S = 4.0    # speed = distance over (about) the last this many seconds
STALE_S = 3.0           # no new nav packet this long -> speed 0
MAX_SPEED_MPS = 20.0    # drops faster than this aren't riding (route ended / jumped)
JUMP_SLACK_M = 30.0     # ...plus this much slack for Google's rounding / late packets

MPS_TO_MPH = 2.23694
M_TO_MI = 1 / 1609.344


class DemoRide:
    def __init__(self):
        self.trip_m = 0.0
        self._last_remaining = None   # remaining (m) in the previous packet, None = no route
        self._last_packet = 0.0       # time.monotonic() of the previous packet
        self._history = deque()       # (time, trip_m) for the speed window

    def update(self, nav):
        """Feed the newest NavData (same object can arrive many times; repeats are ignored)."""
        if nav is None:
            return
        t = getattr(nav, "last_update", 0.0)
        if not t or t == self._last_packet:
            return
        dt = t - self._last_packet if self._last_packet else 0.0
        self._last_packet = t

        remaining = int(getattr(nav, "remaining", 0))
        if not getattr(nav, "valid", False) or remaining <= 0:
            self._last_remaining = None    # nav stopped / arrived: next route starts fresh
        else:
            if self._last_remaining is not None:
                drop = self._last_remaining - remaining
                if 0 < drop <= MAX_SPEED_MPS * dt + JUMP_SLACK_M:
                    self.trip_m += drop
            self._last_remaining = remaining

        self._history.append((t, self.trip_m))
        while len(self._history) > 2 and t - self._history[0][0] > SPEED_WINDOW_S:
            self._history.popleft()

    def speed_mph(self) -> int:
        if not self._last_packet or time.monotonic() - self._last_packet > STALE_S:
            return 0
        if len(self._history) < 2:
            return 0
        (t0, d0), (t1, d1) = self._history[0], self._history[-1]
        if t1 - t0 < 1.0:
            return 0
        return max(0, round((d1 - d0) / (t1 - t0) * MPS_TO_MPH))

    def trip_mi(self) -> float:
        return self.trip_m * M_TO_MI
