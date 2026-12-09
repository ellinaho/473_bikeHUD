"""
Shared event format for the main priority queue.

Every worker thread posts with post(). Items are (priority, timestamp, seq, (source, data)):
  - priority:  lower = handled first (1 radar, 2 nav/ble, 3 gps, 4 encoder)
  - timestamp: time.monotonic() when the event was made
  - seq:       ever-increasing counter, so two items never tie and Python never has to
               compare the payloads (dicts / objects can't be compared -> TypeError crash)
"""

import itertools
import time

_seq = itertools.count()   # next() on itertools.count is atomic under the GIL, safe across threads


def post(q, priority, source, data):
    q.put((priority, time.monotonic(), next(_seq), (source, data)))
