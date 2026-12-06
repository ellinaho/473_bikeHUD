"""
Test setup.

- adds pi_integration/ to the import path
- uses the SDL dummy video driver unless BIKEHUD_REAL_DISPLAY=1 (then it draws on the real screen,
  stop the bikehud service first)
- fakes evdev, pyserial, bleak and bless if they aren't installed, so the tests also run on a laptop
"""

import os
import sys
import types
from unittest import mock

PI_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PI_DIR not in sys.path:
    sys.path.insert(0, PI_DIR)

if os.environ.get("BIKEHUD_REAL_DISPLAY") != "1":
    os.environ["SDL_VIDEODRIVER"] = "dummy"
os.environ.setdefault("SDL_AUDIODRIVER", "dummy")


def fake_if_missing(name):
    try:
        __import__(name)
    except ImportError:
        m = types.ModuleType(name)
        m.__getattr__ = lambda attr: mock.MagicMock(name=f"{name}.{attr}")
        sys.modules[name] = m


for lib in ("evdev", "serial", "bleak", "bless"):
    fake_if_missing(lib)

# ble_watchdog calls os.geteuid() on import, which windows doesn't have
if not hasattr(os, "geteuid"):
    os.geteuid = lambda: 1000
