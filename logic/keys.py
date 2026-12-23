"""Keyboard mapping plus access to Logic's own key-command table.

Two jobs:
  * translate human key names ("cmd+shift+b", "F9", "space") into CGKeyCodes
  * read/write Logic's key-command assignments so we can bind Logic functions
    that have no menu item into a reserved keyspace we can drive
"""
from __future__ import annotations
import plistlib, shutil, time
from pathlib import Path

LOGIC_PREFS = Path.home() / "Library/Preferences/com.apple.logic10.plist"
KEYSETS_DIR = Path.home() / "Music/Audio Music Apps/Key Commands"

# ANSI virtual keycodes (kVK_* from Carbon HIToolbox).
KEYCODES = {
    "a":0,"s":1,"d":2,"f":3,"h":4,"g":5,"z":6,"x":7,"c":8,"v":9,"b":11,"q":12,
    "w":13,"e":14,"r":15,"y":16,"t":17,"1":18,"2":19,"3":20,"4":21,"6":22,"5":23,
    "=":24,"9":25,"7":26,"-":27,"8":28,"0":29,"]":30,"o":31,"u":32,"[":33,"i":34,
    "p":35,"return":36,"enter":36,"l":37,"j":38,"'":39,"k":40,";":41,"\\":42,
    ",":43,"/":44,"n":45,"m":46,".":47,"tab":48,"space":49,"`":50,"delete":51,
    "backspace":51,"escape":53,"esc":53,
    "f17":64,"f18":79,"f19":80,"f20":90,
    "f1":122,"f2":120,"f3":99,"f4":118,"f5":96,"f6":97,"f7":98,"f8":100,
    "f9":101,"f10":109,"f11":103,"f12":111,"f13":105,"f14":107,"f15":113,"f16":106,
    "home":115,"pageup":116,"forwarddelete":117,"end":119,"pagedown":121,
    "left":123,"right":124,"down":125,"up":126,
    "keypad0":82,"keypad1":83,"keypad2":84,"keypad3":85,"keypad4":86,
    "keypad5":87,"keypad6":88,"keypad7":89,"keypad8":91,"keypad9":92,
    "keypadenter":76,"keypaddecimal":65,"keypadplus":69,"keypadminus":78,
    "keypadmultiply":67,"keypaddivide":75,"keypadequals":81,"keypadclear":71,
}
MODNAMES = {"cmd":"cmd","command":"cmd","⌘":"cmd","shift":"shift","⇧":"shift",
            "opt":"opt","option":"opt","alt":"opt","⌥":"opt",
            "ctrl":"ctrl","control":"ctrl","⌃":"ctrl","fn":"fn"}


def parse_combo(combo: str) -> tuple[int, list[str]]:
    """'cmd+shift+b' -> (11, ['cmd','shift']). Raises on an unknown key."""
    parts = [p.strip().lower() for p in combo.replace("-", "+").split("+") if p.strip()]
    if not parts:
        raise ValueError("empty key combo")
    mods, key = [], None
    for p in parts:
        if p in MODNAMES:
            m = MODNAMES[p]
            if m not in mods:
                mods.append(m)
        else:
            key = p
    if key is None:
        raise ValueError(f"no non-modifier key in {combo!r}")
    if key not in KEYCODES:
        raise ValueError(f"unknown key {key!r}; known: {', '.join(sorted(KEYCODES))}")
    return KEYCODES[key], mods


def read_assignments() -> dict:
    """Logic's live key-command table: {commandID: {Modifier, Flags, Key, CharCode}}."""
    if not LOGIC_PREFS.exists():
        return {}
    with open(LOGIC_PREFS, "rb") as fh:
        d = plistlib.load(fh)
    return d.get("KeyCommands", {})


def backup_prefs() -> Path:
    """Snapshot Logic's prefs before we touch anything key-command related."""
    dst = LOGIC_PREFS.with_suffix(f".plist.bak-{int(time.time())}")
    shutil.copy2(LOGIC_PREFS, dst)
    return dst


def diff_assignments(before: dict, after: dict) -> dict:
    """Which command IDs changed. This is how we learn ID<->name empirically:
    assign a key in Logic's UI, then see which ID moved."""
    out = {"added": {}, "changed": {}, "removed": {}}
    for k, v in after.items():
        if k not in before:
            out["added"][k] = v
        elif before[k] != v:
            out["changed"][k] = {"from": before[k], "to": v}
    for k in before:
        if k not in after:
            out["removed"][k] = before[k]
    return out


def list_keysets() -> list[str]:
    sets = []
    for d in (KEYSETS_DIR, Path("/Applications/Logic Pro X.app/Contents/Resources/Key Commands")):
        if d.exists():
            sets += [str(p) for p in sorted(d.glob("*.logikcs"))]
    return sets
