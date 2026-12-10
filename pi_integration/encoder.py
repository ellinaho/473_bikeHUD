"""
1. Initialize encoder with encoder_init()
2. Read raw encoder events with read_raw_encoder()
3. Translate raw events to encoder actions (click, scroll) with get_encoder_action()
4. Update HUD mode based on encoder scroll with update_HUD_mode() (mode 1 -> mode 2, etc)
5. Handle click actions with handle_clicks() (short press = small/big, long press = debug screen,
   hold for quit_hold_s (3 s) = quit the HUD; hud_launcher.py restarts it in the other mode)
6. Clear unread events in buffer with clear_buff()

"""
import time
from enum import IntEnum
try:
    import evdev
except ImportError:
    raise ImportError("Install with: pip install evdev")

# Turning the knob cycles the "info" shown on the HUD (see INFO_BY_MODE in display.py)
class HUDMode(IntEnum):
    MODE0 = 0   # time
    MODE1 = 1   # distance travelled
    MODE2 = 2   # speed
    MAX_MODES = 3

class HUDAction(IntEnum):
    NONE = 0
    SCROLL_CW = 1
    SCROLL_CCW = 2
    SHORT_PRESS = 3
    LONG_PRESS = 4
    QUIT_PRESS = 5   # held for quit_hold_s (3 s): quit the HUD

class HUDEncoder:
    def __init__(self): 
        self.devices = []       # button is one device, spinning is one device
        self.time_pressed = None    # time.monotonic() when the button went down (None = not held)
        self.long_press_thresh = 0.5  # held at least this long (but < quit_hold_s) = long press
        self.quit_hold_s = 3.0        # held this long = quit the HUD (fires while still held)
        self.quit_fired = False       # quit already sent for this press: ignore its release

    def encoder_init(self, target_names: list = ["rotary@", "button@"]):
        "Find and attach device paths for the encoder and button"
        device_paths = evdev.list_devices()
        
        for path in device_paths:
            dev = evdev.InputDevice(path)
            # if device names contains rotary or button
            if any(target.lower() in dev.name.lower() for target in target_names):
                self.devices.append(dev)
                print(f"Connected to {dev.name} -> {dev.path}")
                
        if not self.devices:
            raise FileNotFoundError("cannot find encoder! check hardware or dtoverlay")

    def read_raw_encoder(self) -> list:
        "Read raw values of button and spinning without blocking "
        all_events = []
        
        for dev in self.devices:
            try:
                # read button press or spinning, read as ev_rel ev_key
                all_events.extend(list(dev.read()))
            except BlockingIOError:
                continue
                
        return all_events

    def get_encoder_action(self) -> HUDAction:
        "Translate encoder event to encoder action"
        events = self.read_raw_encoder()
        action = HUDAction.NONE
        
        for event in events:
            # for spinning
            if event.type == evdev.ecodes.EV_REL:
                if event.value > 0:
                    action = HUDAction.SCROLL_CW
                elif event.value < 0:
                    action = HUDAction.SCROLL_CCW
            
            # for clicking. Durations use time.monotonic(), not the event timestamps (wall
            # clock), because gps.py can step the system clock while the button is held.
            elif event.type == evdev.ecodes.EV_KEY:
                if event.value == 1:  # key was pressed down (falling edge)
                    self.time_pressed = time.monotonic()
                    self.quit_fired = False
                elif event.value == 0 and self.time_pressed is not None:  # released (rising)
                    press_duration = time.monotonic() - self.time_pressed
                    self.time_pressed = None
                    if self.quit_fired:
                        continue   # this press already quit the HUD
                    if press_duration >= self.long_press_thresh:
                        action = HUDAction.LONG_PRESS
                    else:
                        action = HUDAction.SHORT_PRESS

        # still held past the quit threshold: quit now, without waiting for the release
        if (self.time_pressed is not None and not self.quit_fired
                and time.monotonic() - self.time_pressed >= self.quit_hold_s):
            self.quit_fired = True
            action = HUDAction.QUIT_PRESS

        return action

    @staticmethod
    def update_HUD_mode(curr_mode: HUDMode, action: HUDAction) -> HUDMode:
        "Translate encoder events to mode switching on HUD"
        if action == HUDAction.SCROLL_CW:
            new_mode = (int(curr_mode) + 1) % HUDMode.MAX_MODES
            return HUDMode(new_mode)
            
        elif action == HUDAction.SCROLL_CCW:
            new_mode = (int(curr_mode) - 1) % HUDMode.MAX_MODES
            return HUDMode(new_mode)
            
        return curr_mode

    def handle_clicks(self, action: HUDAction) -> str:
        "translate click actions into commands"
        if action == HUDAction.QUIT_PRESS:
            return "quit_hud"
        if action == HUDAction.LONG_PRESS:
            return "toggle_debug"
        elif action == HUDAction.SHORT_PRESS:
            return "toggle_size"   # small <-> big

        return "NONE"

    def clear_buff(self):
        "throw away unread events in buffer"
        self.read_raw_encoder()

# For testing
if __name__ == "__main__":
    encoder = HUDEncoder()
    encoder.encoder_init() 
    
    curr_mode = HUDMode.MODE0
    
    print("listening to encoder events:")
    encoder.clear_buff() # flush events during boot
    
    try:
        while True:
            action = encoder.get_encoder_action()

            # in system integration, will have global variable MODE and like ON/OFF
            if action != HUDAction.NONE:
                new_mode = encoder.update_HUD_mode(curr_mode, action)
                if new_mode != curr_mode:
                    print(f"Mode changed: {curr_mode.name} -> {new_mode.name}")
                    curr_mode = new_mode
                
                click_cmd = encoder.handle_clicks(action)
                if click_cmd != "NONE":
                    print(f"Command: {click_cmd} (in {curr_mode.name})")
            
            time.sleep(0.01)
            
    except KeyboardInterrupt:
        print("\nExiting.")
