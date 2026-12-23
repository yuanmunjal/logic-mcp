"""Mackie Control Universal protocol: encode presses, decode Logic's feedback.

Why this exists: menus and keystrokes are write-only — they let us act but never
tell us what happened. Logic drives a control surface with continuous feedback
(track names on the LCD, fader positions, LED states, the timecode display), so
speaking MCU is how we *read* Logic's state without screenshotting it.
"""
from __future__ import annotations

SYSEX_HDR = [0xF0, 0x00, 0x00, 0x66]
DEV_LOGIC_CONTROL = 0x10
DEV_MACKIE_CONTROL = 0x14

# Note numbers are identical in both directions: we send them to press a button,
# Logic sends them back with velocity 0x7F/0x00 to drive that button's LED.
BUTTONS: dict[str, int] = {}
for i in range(8):
    BUTTONS[f"rec{i+1}"] = 0x00 + i
    BUTTONS[f"solo{i+1}"] = 0x08 + i
    BUTTONS[f"mute{i+1}"] = 0x10 + i
    BUTTONS[f"select{i+1}"] = 0x18 + i
    BUTTONS[f"vselect{i+1}"] = 0x20 + i
BUTTONS.update({
    "assign_track": 0x28, "assign_send": 0x29, "assign_pan": 0x2A,
    "assign_plugin": 0x2B, "assign_eq": 0x2C, "assign_instrument": 0x2D,
    "bank_left": 0x2E, "bank_right": 0x2F,
    "channel_left": 0x30, "channel_right": 0x31,
    "flip": 0x32, "global_view": 0x33,
    "name_value": 0x34, "smpte_beats": 0x35,
    "f1": 0x36, "f2": 0x37, "f3": 0x38, "f4": 0x39,
    "f5": 0x3A, "f6": 0x3B, "f7": 0x3C, "f8": 0x3D,
    "view_midi": 0x3E, "view_inputs": 0x3F, "view_audio": 0x40,
    "view_instrument": 0x41, "view_aux": 0x42, "view_busses": 0x43,
    "view_outputs": 0x44, "view_user": 0x45,
    "shift": 0x46, "option": 0x47, "control": 0x48, "cmd_alt": 0x49,
    "read_off": 0x4A, "write": 0x4B, "trim": 0x4C,
    "touch": 0x4D, "latch": 0x4E, "group": 0x4F,
    "save": 0x50, "undo": 0x51, "cancel": 0x52, "enter": 0x53,
    "marker": 0x54, "nudge": 0x55, "cycle": 0x56, "drop": 0x57,
    "replace": 0x58, "click": 0x59, "solo_mode": 0x5A,
    "rewind": 0x5B, "forward": 0x5C, "stop": 0x5D, "play": 0x5E, "record": 0x5F,
    "up": 0x60, "down": 0x61, "left": 0x62, "right": 0x63,
    "zoom": 0x64, "scrub": 0x65,
})

CC_VPOT_BASE = 0x10        # controller -> host, relative encoder ticks
CC_VPOT_LED_BASE = 0x30    # host -> controller, LED ring position
CC_JOG = 0x3C
CC_TIMECODE_BASE = 0x40    # 10 digits, 0x40 is the rightmost
CC_ASSIGNMENT_BASE = 0x4A

# 7-segment decode for the timecode/assignment displays.
SEVENSEG = {
    0x00: " ", 0x01: "1", 0x02: "2", 0x03: "3", 0x04: "4", 0x05: "5", 0x06: "6",
    0x07: "7", 0x08: "8", 0x09: "9", 0x0A: "A", 0x0B: "B", 0x0C: "C", 0x0D: "D",
    0x0E: "E", 0x0F: "F", 0x10: "0", 0x11: "1", 0x12: "2", 0x13: "3", 0x14: "4",
    0x15: "5", 0x16: "6", 0x17: "7", 0x18: "8", 0x19: "9", 0x30: "0", 0x31: "1",
    0x32: "2", 0x33: "3", 0x34: "4", 0x35: "5", 0x36: "6", 0x37: "7", 0x38: "8",
    0x39: "9", 0x20: " ",
}


def press(button: str, channel: int = 0) -> list[list[int]]:
    """Note-on then note-off — Logic latches on the press, so both are required."""
    key = button.strip().lower()
    if key not in BUTTONS:
        raise ValueError(f"unknown MCU button {button!r}")
    n = BUTTONS[key]
    return [[0x90 | (channel & 0x0F), n, 0x7F], [0x90 | (channel & 0x0F), n, 0x00]]


def fader(strip: int, value: float) -> list[int]:
    """strip 0-7 (8 = master); value 0.0-1.0 mapped to 14-bit pitch bend."""
    if not 0 <= strip <= 8:
        raise ValueError("strip must be 0-8 (8 = master)")
    v = max(0.0, min(1.0, float(value)))
    raw = int(round(v * 16383))
    return [0xE0 | strip, raw & 0x7F, (raw >> 7) & 0x7F]


def vpot(strip: int, ticks: int) -> list[int]:
    """Relative encoder. Negative ticks turn left; sign lives in bit 6."""
    if not 0 <= strip <= 7:
        raise ValueError("strip must be 0-7")
    mag = min(abs(int(ticks)), 63)
    return [0xB0, CC_VPOT_BASE + strip, (0x40 | mag) if ticks < 0 else mag]


def jog(ticks: int) -> list[int]:
    mag = min(abs(int(ticks)), 63)
    return [0xB0, CC_JOG, (0x40 | mag) if ticks < 0 else mag]


def lcd_read_request(device: int = DEV_MACKIE_CONTROL) -> list[int]:
    return SYSEX_HDR + [device, 0x13, 0x00, 0xF7]


class SurfaceState:
    """Accumulates Logic's MCU feedback into a readable snapshot."""

    def __init__(self) -> None:
        self.lcd = [" "] * 112          # 2 rows x 56 chars
        self.faders: dict[int, float] = {}
        self.leds: dict[int, bool] = {}
        self.timecode_digits: dict[int, str] = {}
        self.assignment: dict[int, str] = {}
        self.meters: dict[int, int] = {}

    def feed(self, data: list[int]) -> None:
        if not data:
            return
        st = data[0]
        # SysEx: the LCD carries the track names / parameter values
        if st == 0xF0 and len(data) > 6 and data[1:4] == [0x00, 0x00, 0x66]:
            if data[5] == 0x12:                      # LCD write
                off = data[6]
                for i, b in enumerate(data[7:]):
                    if b == 0xF7:
                        break
                    if 0 <= off + i < len(self.lcd):
                        self.lcd[off + i] = chr(b) if 32 <= b < 127 else " "
            return
        kind, ch = st & 0xF0, st & 0x0F
        if kind == 0xE0 and len(data) >= 3:          # fader position
            self.faders[ch] = ((data[2] << 7) | data[1]) / 16383.0
        elif kind in (0x90, 0x80) and len(data) >= 3:  # button LED
            # Logic turns an LED off with a real Note Off (0x80) whose velocity is
            # 0x40, so velocity alone cannot be trusted — the status byte decides.
            self.leds[data[1]] = (kind == 0x90 and data[2] >= 0x40)
        elif kind == 0xB0 and len(data) >= 3:
            cc, val = data[1], data[2]
            if CC_TIMECODE_BASE <= cc < CC_TIMECODE_BASE + 10:
                self.timecode_digits[cc - CC_TIMECODE_BASE] = SEVENSEG.get(val & 0x3F, "?")
            elif cc in (CC_ASSIGNMENT_BASE, CC_ASSIGNMENT_BASE + 1):
                self.assignment[cc - CC_ASSIGNMENT_BASE] = SEVENSEG.get(val & 0x3F, "?")
        elif kind == 0xD0 and len(data) >= 2:        # meter
            self.meters[(data[1] >> 4) & 0x0F] = data[1] & 0x0F

    @property
    def strip_names(self) -> list[str]:
        """Upper LCD row, split into the 8 seven-character strip labels."""
        row = "".join(self.lcd[0:56])
        return [row[i * 7:(i + 1) * 7].strip() for i in range(8)]

    @property
    def strip_values(self) -> list[str]:
        row = "".join(self.lcd[56:112])
        return [row[i * 7:(i + 1) * 7].strip() for i in range(8)]

    @property
    def timecode(self) -> str:
        # Digit 0 is the rightmost, so read the display right-to-left.
        return "".join(self.timecode_digits.get(i, " ") for i in range(9, -1, -1)).strip()

    def snapshot(self) -> dict:
        return {
            "strip_names": self.strip_names,
            "strip_values": self.strip_values,
            "faders": {str(k): round(v, 4) for k, v in sorted(self.faders.items())},
            "timecode": self.timecode,
            "lcd_row1": "".join(self.lcd[0:56]).rstrip(),
            "lcd_row2": "".join(self.lcd[56:112]).rstrip(),
            "leds_on": sorted(n for n, on in self.leds.items() if on),
            "meters": {str(k): v for k, v in sorted(self.meters.items())},
        }
