#!/usr/bin/env python3
"""logic-mcp — an MCP control surface for Logic Pro.

Logic exposes no usable AppleScript API and its app bundle is code-signed and
sealed, so it cannot be patched. This server instead drives the four interfaces
Logic genuinely does expose:

  menus + UI      Accessibility (AXUIElement), via the logicctl helper
  key commands    synthetic key events against Logic's ~1300 bindable functions
  Mackie Control  MIDI over its own virtual ports, for control *and* state readback
  files           .logicx projects, channel strips, plugin settings, AU registry

Everything privileged runs through bin/logicctl, a small Swift helper kept alive
for the session so MIDI ports and AX references stay warm.
"""
from __future__ import annotations
import json, subprocess, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from mcp.server.mcpserver import MCPServer
from logic.ctl import CTL, HelperError
from logic import keys as K
from logic import mcu as M
from logic import project as P
from logic import midifile as MF
from logic import plugin as PL

server = MCPServer(
    name="logic-pro",
    instructions=(
        "Controls Logic Pro on this Mac. Call logic_status first — it reports whether "
        "Logic is running and whether Accessibility is granted. Menu and key tools need "
        "Accessibility; MIDI and file tools do not. Prefer logic_menu_click for anything "
        "reachable from a menu (it is name-addressed and stable), logic_key for functions "
        "with no menu item, and logic_mcu_state to read back what Logic is actually doing."
    ),
)

SURFACE = M.SurfaceState()
_mcu_open = {"value": False}

# Earlier this server shared one IAC bus for both directions, which loops back:
# our outgoing button press returned byte-identical to Logic's LED confirmation,
# making the two impossible to separate. Filtering "echoes" then silently ate
# Logic's real feedback. The fix is structural — the helper publishes its own
# virtual source and destination, so anything arriving is unambiguously Logic.


def _send(msg: list[int]) -> dict:
    """Send raw MCU bytes to Logic via our virtual source."""
    return CTL.ok("midi.send", bytes=msg)


def _pump_mcu() -> None:
    """Drain queued MIDI into the surface model. Cheap; safe to call often."""
    if not _mcu_open["value"]:
        return
    try:
        r = CTL.call("midi.read", clear=True)
        for ev in r.get("events", []):
            b = ev.get("bytes", [])
            if b:
                SURFACE.feed(b)
    except HelperError:
        pass


def _err(e: Exception) -> dict:
    return {"ok": False, "error": str(e)}


# ---------------------------------------------------------------- status/setup

@server.tool(description="Report Logic Pro's state: running, Accessibility permission, "
                         "open windows, MIDI ports. Call this first — it tells you which "
                         "other tools will work.")
def logic_status() -> dict:
    try:
        ping = CTL.call("ping")
        app = CTL.call("app.info")
        midi = CTL.call("midi.list")
        out = {
            "ok": True,
            "logic_running": app.get("running", False),
            "logic_active": app.get("active", False),
            "accessibility_granted": ping.get("trusted", False),
            "midi_destinations": midi.get("destinations", []),
            "midi_sources": midi.get("sources", []),
            "mcu_connected": _mcu_open["value"],
        }
        if not out["accessibility_granted"]:
            out["blocked"] = (
                "Accessibility is not granted, so menu/key/UI tools will fail. "
                "Grant it in System Settings > Privacy & Security > Accessibility "
                "for the app running this server, then call logic_request_accessibility."
            )
        if out["logic_running"] and out["accessibility_granted"]:
            try:
                out["windows"] = CTL.call("ax.windows").get("windows", [])
            except HelperError:
                pass
        return out
    except Exception as e:
        return _err(e)


@server.tool(description="Trigger the macOS Accessibility permission prompt for this "
                         "server's helper. Run once, approve the dialog, then re-check "
                         "logic_status.")
def logic_request_accessibility() -> dict:
    try:
        return CTL.call("ax.trust", prompt=True)
    except Exception as e:
        return _err(e)


@server.tool(description="Launch Logic Pro (or bring it to the front if already running). "
                         "Optionally open a specific .logicx project.")
def logic_launch(project_path: str | None = None, wait_seconds: int = 25) -> dict:
    try:
        if project_path:
            p = Path(project_path).expanduser()
            if not p.exists():
                return {"ok": False, "error": f"no such project: {p}"}
            subprocess.run(["open", "-a", "/Applications/Logic Pro X.app", str(p)], check=False)
        else:
            info = CTL.call("app.info")
            if info.get("running"):
                CTL.call("app.activate")
                return {"ok": True, "already_running": True}
            CTL.call("app.launch")
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if CTL.call("app.info").get("running"):
                return {"ok": True, "launched": True}
            time.sleep(1.0)
        return {"ok": False, "error": "Logic did not appear within the timeout"}
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------ menu layer

@server.tool(description="List every menu command Logic currently exposes, as full paths "
                         "like 'File > Bounce > Project or Section...'. Pass `filter` to "
                         "narrow (case-insensitive substring). This is the most reliable "
                         "way to discover what you can do right now — the menu reflects "
                         "Logic's live context.")
def logic_menu_list(filter: str = "", limit: int = 400) -> dict:
    try:
        r = CTL.ok("menu.list")
        menus = r.get("menus", [])
        if filter:
            f = filter.lower()
            menus = [m for m in menus if f in m.lower()]
        return {"ok": True, "count": len(menus), "menus": menus[:limit],
                "truncated": max(0, len(menus) - limit)}
    except Exception as e:
        return _err(e)


@server.tool(description="Click a Logic menu item by path. Pass the path as a list of "
                         "titles, e.g. ['File','Bounce','Project or Section...'] — copy "
                         "them exactly as logic_menu_list reports them, including any "
                         "trailing ellipsis.")
def logic_menu_click(path: list[str], activate: bool = True) -> dict:
    try:
        return CTL.ok("menu.click", path=path, activate=activate)
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------- key layer

@server.tool(description="Send a keystroke to Logic, e.g. 'space', 'cmd+s', "
                         "'cmd+shift+b', 'ctrl+opt+cmd+f9'. Use for Logic functions that "
                         "have a key command but no menu item. Repeat sends it N times.")
def logic_key(combo: str, repeat: int = 1, activate: bool = True) -> dict:
    try:
        keycode, mods = K.parse_combo(combo)
        for _ in range(max(1, min(repeat, 200))):
            CTL.ok("key.press", keycode=keycode, mods=mods, activate=activate, toApp=True)
            if repeat > 1:
                time.sleep(0.03)
        return {"ok": True, "sent": combo, "repeat": repeat}
    except Exception as e:
        return _err(e)


@server.tool(description="Type literal text into Logic — for naming tracks/regions, "
                         "entering values in dialogs, or filling numeric fields.")
def logic_type(text: str, activate: bool = True) -> dict:
    try:
        return CTL.ok("key.type", text=text, activate=activate, toApp=True)
    except Exception as e:
        return _err(e)


@server.tool(description="Read Logic's key-command assignment table (command ID -> "
                         "keystroke). Use `changed_since` with a previous snapshot to "
                         "learn which command ID a newly assigned key belongs to.")
def logic_key_commands(limit: int = 60) -> dict:
    try:
        a = K.read_assignments()
        sample = {k: a[k] for k in list(a)[:limit]}
        return {"ok": True, "total_assigned": len(a), "sample": sample,
                "prefs_path": str(K.LOGIC_PREFS), "keysets": K.list_keysets()}
    except Exception as e:
        return _err(e)


# -------------------------------------------------------------- UI / plugin layer

@server.tool(description="List Logic's open windows, including plugin windows. Returns "
                         "indices to pass to the other UI tools.")
def logic_windows() -> dict:
    try:
        return CTL.ok("ax.windows")
    except Exception as e:
        return _err(e)


@server.tool(description="Search Logic's UI for elements by visible text and/or role. "
                         "Returns index paths to use with logic_ui_click / logic_ui_set. "
                         "This is how you reach controls that have no menu item — including "
                         "plugin parameters. For a plugin like Serum, open its window, "
                         "switch it to View > Controls, then search here for the parameter "
                         "name: Controls view exposes typeable fields that custom plugin "
                         "UIs do not.")
def logic_ui_find(text: str = "", role: str = "", window: int | None = None,
                  depth: int = 14, limit: int = 60) -> dict:
    try:
        return CTL.ok("ax.find", text=text, role=role or None, window=window,
                      depth=depth, limit=limit)
    except Exception as e:
        return _err(e)


@server.tool(description="Dump Logic's UI element tree for a window. Use a small depth "
                         "first (Logic's mixer nests very deeply) and pass `path` to drill "
                         "into a subtree.")
def logic_ui_tree(window: int | None = None, path: str = "", depth: int = 6) -> dict:
    try:
        return CTL.ok("ax.tree", window=window, path=path or None, depth=depth)
    except Exception as e:
        return _err(e)


@server.tool(description="Press/click a UI element by the index path returned from "
                         "logic_ui_find.")
def logic_ui_click(path: str, window: int | None = None, action: str = "AXPress") -> dict:
    try:
        return CTL.ok("ax.click", path=path, window=window, action=action)
    except Exception as e:
        return _err(e)


@server.tool(description="Set a UI element's value by index path — the reliable way to "
                         "dial in an exact plugin parameter, since typing a number beats "
                         "dragging a knob. Works on text fields, sliders and value fields.")
def logic_ui_set(path: str, value: str, window: int | None = None) -> dict:
    try:
        return CTL.ok("ax.setvalue", path=path, value=value, window=window)
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------ MCU layer

@server.tool(description="Connect to Logic's Mackie Control surface. Publishes this server's "
                         "own virtual MIDI endpoints, so set Logic's Mackie Control device "
                         "(Logic Pro > Control Surfaces > Setup) to Output Port "
                         "'logicctl In' and Input Port 'logicctl Out'. Once connected, "
                         "logic_mcu_state reports live "
                         "track names, fader positions and the playhead.")
def logic_mcu_connect() -> dict:
    try:
        r = CTL.ok("midi.virtual", inName="logicctl In", outName="logicctl Out")
        _mcu_open["value"] = True
        time.sleep(0.8)
        CTL.call("midi.read", clear=True)          # drop anything stale
        # Logic only starts streaming surface feedback once the device announces
        # itself, so send the Logic Control host-connection query and then nudge
        # the display so it repaints the strip names.
        serial = [0x01, 0x02, 0x03, 0x04, 0x05, 0x06, 0x07]
        for dev in (M.DEV_LOGIC_CONTROL, M.DEV_MACKIE_CONTROL):
            _send([0xF0, 0x00, 0x00, 0x66, dev, 0x01] + serial + [0, 0, 0, 0, 0xF7])
            time.sleep(0.25)
        # MCU is a push protocol: Logic only sends the LCD when something
        # changes, so force a repaint by moving the bank out and back.
        for button in ("select1", "name_value", "name_value", "bank_left"):
            for msg in M.press(button):
                _send(msg)
                time.sleep(0.02)
            time.sleep(0.7)
        _pump_mcu()
        snap = SURFACE.snapshot()
        tracks = [n for n in snap["strip_names"] if n]
        out = {"ok": True, **r, "tracks_visible": tracks, "faders": snap["faders"]}
        if not tracks:
            out["note"] = ("Connected, but Logic has not sent any strip names yet. "
                           "It repaints the surface only on change — open a project "
                           "with tracks, or call logic_mcu_refresh.")
        return out
    except Exception as e:
        return _err(e)


@server.tool(description="Force Logic to repaint the control surface, so "
                         "logic_mcu_state has fresh track names and fader positions. "
                         "Use when state looks empty or stale.")
def logic_mcu_refresh() -> dict:
    try:
        if not _mcu_open["value"]:
            return {"ok": False, "error": "not connected — call logic_mcu_connect first"}
        for button in ("select1", "name_value", "name_value", "bank_left"):
            for msg in M.press(button):
                _send(msg)
                time.sleep(0.02)
            time.sleep(0.5)
        _pump_mcu()
        snap = SURFACE.snapshot()
        return {"ok": True, "tracks_visible": [n for n in snap["strip_names"] if n],
                "faders": snap["faders"], "timecode": snap["timecode"]}
    except Exception as e:
        return _err(e)


@server.tool(description="Read back Logic's live state from the control surface: the 8 "
                         "visible track names, their values, fader positions, playhead "
                         "timecode and lit buttons. This is state Logic reports about "
                         "itself — no screenshotting.")
def logic_mcu_state() -> dict:
    try:
        if not _mcu_open["value"]:
            return {"ok": False, "error": "not connected — call logic_mcu_connect first"}
        _pump_mcu()
        return {"ok": True, **SURFACE.snapshot()}
    except Exception as e:
        return _err(e)


@server.tool(description="Press a Mackie Control button. Names include: play, stop, record, "
                         "rewind, forward, cycle, click, marker, undo, save, "
                         "solo1..solo8, mute1..mute8, rec1..rec8, select1..select8, "
                         "bank_left, bank_right, channel_left, channel_right, flip, "
                         "read_off, write, touch, latch, zoom, scrub. Call "
                         "logic_mcu_buttons for the full list.")
def logic_mcu_press(button: str) -> dict:
    try:
        if not _mcu_open["value"]:
            return {"ok": False, "error": "not connected — call logic_mcu_connect first"}
        for msg in M.press(button):
            _send(msg)
            time.sleep(0.01)
        time.sleep(0.08)
        _pump_mcu()
        return {"ok": True, "pressed": button}
    except Exception as e:
        return _err(e)


@server.tool(description="List every Mackie Control button name this server understands.")
def logic_mcu_buttons() -> dict:
    return {"ok": True, "count": len(M.BUTTONS), "buttons": sorted(M.BUTTONS)}


@server.tool(description="Move a channel fader on the control surface. strip 0-7 for the "
                         "8 visible strips, 8 for master; value 0.0-1.0. Use "
                         "bank_left/bank_right to reach tracks beyond the first 8.")
def logic_mcu_fader(strip: int, value: float) -> dict:
    try:
        if not _mcu_open["value"]:
            return {"ok": False, "error": "not connected — call logic_mcu_connect first"}
        _send(M.fader(strip, value))
        time.sleep(0.06)
        _pump_mcu()
        return {"ok": True, "strip": strip, "value": value}
    except Exception as e:
        return _err(e)


@server.tool(description="Turn a V-Pot encoder (pan, sends, or plugin parameters depending "
                         "on the current assignment). strip 0-7; ticks negative for left.")
def logic_mcu_vpot(strip: int, ticks: int) -> dict:
    try:
        if not _mcu_open["value"]:
            return {"ok": False, "error": "not connected — call logic_mcu_connect first"}
        _send(M.vpot(strip, ticks))
        time.sleep(0.06)
        _pump_mcu()
        return {"ok": True, "strip": strip, "ticks": ticks}
    except Exception as e:
        return _err(e)


@server.tool(description="Send raw MIDI bytes to Logic over the IAC bus — an escape hatch "
                         "for MCU messages this server does not wrap.")
def logic_midi_send(bytes_: list[int]) -> dict:
    try:
        return _send(bytes_)
    except Exception as e:
        return _err(e)


# ------------------------------------------------------------------ transport

@server.tool(description="Transport control: play, stop, record, rewind, forward, cycle, "
                         "click (metronome), goto_start. Uses the control surface when "
                         "connected (more precise), otherwise falls back to key commands.")
def logic_transport(action: str) -> dict:
    action = action.strip().lower()
    KEYMAP = {"play": "space", "stop": "space", "record": "r", "goto_start": "return",
              "rewind": ",", "forward": ".", "cycle": "c", "click": "k"}
    try:
        if _mcu_open["value"] and action in M.BUTTONS:
            return logic_mcu_press(action)
        if action == "goto_start" and _mcu_open["value"]:
            return logic_mcu_press("rewind")
        if action not in KEYMAP:
            return {"ok": False, "error": f"unknown action {action!r}; "
                                          f"try one of {sorted(KEYMAP)}"}
        return logic_key(KEYMAP[action])
    except Exception as e:
        return _err(e)


# ---------------------------------------------------------------- files layer

@server.tool(description="List Logic projects found on this Mac (~/Music/Logic and "
                         "~/Documents/Logic by default).")
def logic_projects(extra_dirs: list[str] | None = None) -> dict:
    try:
        return {"ok": True, "projects": P.find_projects(extra_dirs)}
    except Exception as e:
        return _err(e)


@server.tool(description="Read a .logicx project's metadata without opening Logic: tempo, "
                         "key, time signature, sample rate, track count, media files and "
                         "which plugins it uses.")
def logic_project_info(path: str) -> dict:
    try:
        return {"ok": True, **P.project_info(path)}
    except Exception as e:
        return _err(e)


@server.tool(description="List saved presets: channel strip settings (.cst), plugin "
                         "settings (.pst) and patches. kind = 'channel_strips' | "
                         "'plugin_settings' | 'patches' | 'all'.")
def logic_presets(kind: str = "all") -> dict:
    try:
        out: dict = {"ok": True}
        if kind in ("channel_strips", "all"):
            out["channel_strips"] = P.channel_strips()
        if kind in ("plugin_settings", "all"):
            out["plugin_settings"] = P.plugin_settings()
        if kind in ("patches", "all"):
            out["patches"] = P.patches()
        return out
    except Exception as e:
        return _err(e)


@server.tool(description="List every Audio Unit plugin installed on this Mac that Logic "
                         "can load, including third-party instruments and effects. Slow "
                         "on first run (it validates the AU registry).")
def logic_audio_units() -> dict:
    try:
        return {"ok": True, "audio_units": P.audio_units()}
    except Exception as e:
        return _err(e)


@server.tool(description="Screenshot Logic's own window to a PNG. Captures only "
                         "Logic's window, never the whole desktop. Prefer logic_mcu_state "
                         "or logic_ui_find when you need values — they are exact and much "
                         "cheaper than reading pixels.")
def logic_screenshot(out_path: str = "/tmp/logic-shot.png", window_title: str = "",
                     activate: bool = False) -> dict:
    try:
        if activate:
            CTL.call("app.activate")
            time.sleep(0.5)
        wins = CTL.ok("window.ids").get("windows", [])
        if not wins:
            return {"ok": False, "error":
                    "Logic has no on-screen window to capture — it may be hidden, "
                    "minimised, or on another Space. Pass activate=true to bring it "
                    "forward first (this will take focus from whatever you are using)."}
        target = wins[0]
        if window_title:
            match = [w for w in wins if window_title.lower() in (w.get("title") or "").lower()]
            if not match:
                return {"ok": False, "error": f"no Logic window matching {window_title!r}",
                        "available": [w.get("title") for w in wins]}
            target = match[0]
        r = subprocess.run(["screencapture", "-x", "-o", "-l", str(target["id"]), out_path],
                           capture_output=True, text=True, timeout=25)
        if r.returncode != 0 or not Path(out_path).exists():
            return {"ok": False, "error": r.stderr.strip() or "screencapture failed "
                    "(Screen Recording permission may be required)"}
        return {"ok": True, "path": out_path, "window": target.get("title", ""),
                "window_id": target["id"]}
    except Exception as e:
        return _err(e)


@server.tool(description="List Logic's on-screen windows with their capture IDs and sizes.")
def logic_window_ids() -> dict:
    try:
        return CTL.ok("window.ids")
    except Exception as e:
        return _err(e)



# ------------------------------------------------------------- composing

@server.tool(description=(
    "Write a Standard MIDI File from a musical spec, ready to import into Logic. "
    "Each track takes any mix of `chords`, `notes` and `drums`.\n"
    "  chords: [{symbol:'Am7', start:0, length:4, octave:3, velocity:80, inversion:0}]\n"
    "  notes:  [{pitch:'A1'|45, start:0, length:3.5, velocity:100}]\n"
    "  drums:  {pattern:{kick:'x...x...x...x...', snare:'....x.......x...', "
    "hh:'x.x.x.x.x.x.x.x.'}, bars:4, steps_per_bar:16}\n"
    "`start`/`length` are in beats (0 = bar 1 beat 1). Pitches are note names where "
    "C3 is middle C, matching how Logic displays them. Put drums on channel 9. "
    "Step strings use x/X/1 to hit and any other character to rest, '#' to accent; "
    "a short string loops to fill the bar."))
def logic_write_midi(path: str, tempo: float = 120.0, tracks: list[dict] | None = None,
                     time_signature: str = "4/4") -> dict:
    try:
        try:
            num, den = (int(x) for x in time_signature.split("/"))
        except Exception:
            return {"ok": False, "error": f"bad time_signature {time_signature!r}, expected e.g. '4/4'"}
        mf = MF.MidiFile(tempo=tempo, numerator=num, denominator=den)
        summary = []
        for spec in (tracks or []):
            t = mf.add_track(name=spec.get("name", ""),
                             channel=int(spec.get("channel", 0)),
                             program=spec.get("program"))
            n_before = len(t.events)
            for c in spec.get("chords", []) or []:
                t.chord(c["symbol"], float(c.get("start", 0)), float(c.get("length", 4)),
                        int(c.get("velocity", 84)), int(c.get("octave", 3)),
                        int(c.get("inversion", 0)))
            for n in spec.get("notes", []) or []:
                t.note(n["pitch"], float(n.get("start", 0)), float(n.get("length", 1)),
                       int(n.get("velocity", 96)))
            d = spec.get("drums")
            if d:
                MF.drum_pattern(t, d.get("pattern", {}), bars=int(d.get("bars", 1)),
                                steps_per_bar=int(d.get("steps_per_bar", 16)),
                                velocity=int(d.get("velocity", 100)),
                                start_beats=float(d.get("start", 0.0)),
                                beats_per_bar=num)
            summary.append({"name": t.name, "channel": t.channel,
                            "note_count": (len(t.events) - n_before) // 2})
        if not summary:
            return {"ok": False, "error": "no tracks given — nothing to write"}
        out = mf.write(path)
        total_beats = max((tick for t in mf.tracks for tick, _ in t.events), default=0) / MF.TPQN
        return {"ok": True, "path": out, "tempo": tempo, "time_signature": time_signature,
                "tracks": summary, "length_beats": round(total_beats, 2),
                "length_bars": round(total_beats / num, 2)}
    except Exception as e:
        return _err(e)


@server.tool(description=(
    "Import a MIDI file into the open Logic project, via File > Import > MIDI File. "
    "Creates one Logic track per MIDI track. Logic may ask whether to adopt the "
    "file's tempo — pass adopt_tempo to answer it."))
def logic_import_midi(path: str, adopt_tempo: bool = False) -> dict:
    try:
        f = Path(path).expanduser()
        if not f.exists():
            return {"ok": False, "error": f"no such file: {f}"}
        r = CTL.ok("menu.click", path=["File", "Import", "MIDI File…"], activate=True)
        time.sleep(2.2)
        # macOS runs open/save panels out of process, so events addressed to
        # Logic's pid never reach them — they must go to the global HID tap.
        # That tap lands on whatever is *frontmost*, so Logic has to be raised
        # first or the keystrokes are typed into some other app entirely.
        CTL.call("app.activate")
        time.sleep(0.8)
        # The global tap types into whatever is frontmost. If Logic did not
        # actually come forward — commonly because it sits on another Space
        # behind a fullscreen app — the keystrokes would be typed into someone
        # else's window, so refuse rather than do that.
        if not CTL.call("app.info").get("active"):
            try:
                CTL.ok("key.press", keycode=53, mods=[], toApp=False)  # dismiss the panel
            except HelperError:
                pass
            return {"ok": False, "error":
                    "Logic could not be brought to the front — it is probably on "
                    "another Space or behind a fullscreen window. Switch to Logic's "
                    "desktop and retry, or use logic_open_midi, which needs no UI.",
                    "hint": "logic_open_midi opens the file without the import dialog"}
        CTL.ok("key.press", keycode=5, mods=["cmd", "shift"], toApp=False)   # cmd+shift+G
        time.sleep(1.4)
        # Set the go-to-folder field's value directly rather than typing into it:
        # the field is prefilled with the last path used, so synthetic typing
        # appends to whatever is already there.
        typed = False
        try:
            fields = CTL.ok("ax.find", role="AXTextField", depth=14,
                            limit=8).get("matches", [])
            if fields:
                CTL.ok("ax.setvalue", path=fields[0]["path"], value=str(f))
                typed = True
        except HelperError:
            pass
        if not typed:
            CTL.ok("key.type", text=str(f), toApp=False)
        time.sleep(0.8)
        CTL.ok("key.press", keycode=36, mods=[], toApp=False)   # return -> resolve path
        time.sleep(2.0)
        # Confirm by clicking the panel's own button. Its title varies ("Import",
        # "Open"), and pressing Return can land on the wrong control, so find it.
        confirmed = False
        try:
            matches = CTL.ok("ax.find", role="AXButton", depth=10,
                             limit=40).get("matches", [])
            for want in ("Import", "Open"):
                hit = [m for m in matches if (m.get("label") or "").strip() == want]
                if hit:
                    CTL.ok("ax.click", path=hit[0]["path"])
                    confirmed = True
                    break
        except HelperError:
            pass
        if not confirmed:
            CTL.ok("key.press", keycode=36, mods=[], toApp=False)
        time.sleep(3.0)

        # Logic then asks whether to adopt the file's tempo. Until that prompt is
        # answered the import is not applied at all — leaving it unanswered looks
        # like a silent no-op, which is exactly how this failed before.
        answered = None
        for _ in range(3):
            try:
                btns = CTL.ok("ax.find", role="AXButton", depth=10,
                              limit=40).get("matches", [])
            except HelperError:
                break
            labels = {(b.get("label") or "").strip(): b["path"] for b in btns}
            if "Import Tempo" in labels or "No" in labels:
                want = "Import Tempo" if adopt_tempo else "No"
                target = labels.get(want) or labels.get("No") or labels.get("Import Tempo")
                CTL.ok("ax.click", path=target)
                answered = want
                time.sleep(2.0)
                break
            time.sleep(1.0)

        time.sleep(1.5)
        focused = CTL.call("ax.windows").get("focused", "")
        out = {"ok": True, "imported": str(f), "menu": r.get("clicked"),
               "tempo_prompt": answered or "not shown", "focused_window": focused}
        if focused:
            out["warning"] = (f"a window titled {focused!r} is still focused — "
                              "the import may not have completed")
        return out
    except Exception as e:
        return _err(e)


@server.tool(description=(
    "Open a MIDI file in Logic without touching the import dialog — hands it to "
    "Logic via the system opener. Logic builds a project from it, one track per "
    "MIDI track. More robust than logic_import_midi because it needs no UI "
    "automation and works even when Logic is not frontmost, but it opens the file "
    "as its own project rather than merging into the current one."))
def logic_open_midi(path: str) -> dict:
    try:
        f = Path(path).expanduser()
        if not f.exists():
            return {"ok": False, "error": f"no such file: {f}"}
        if f.suffix.lower() not in (".mid", ".midi"):
            return {"ok": False, "error": f"not a MIDI file: {f.name}"}
        r = subprocess.run(["open", "-a", "/Applications/Logic Pro X.app", str(f)],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return {"ok": False, "error": r.stderr.strip() or "open failed"}
        time.sleep(4.0)
        return {"ok": True, "opened": str(f),
                "focused_window": CTL.call("ax.windows").get("focused", "")}
    except Exception as e:
        return _err(e)


@server.tool(description=(
    "Music-theory helper: spell a chord, or list a scale's pitches. "
    "Use to check voicings before writing them into logic_write_midi."))
def logic_music_helper(chord: str = "", scale_root: str = "", scale: str = "minor",
                       octave: int = 3) -> dict:
    try:
        out: dict = {"ok": True}
        if chord:
            ps = MF.chord_pitches(chord, octave=octave)
            out["chord"] = {"symbol": chord, "pitches": ps,
                            "names": [_pitch_name(p) for p in ps]}
        if scale_root:
            ps = MF.scale_pitches(scale_root, scale, octaves=1, start_octave=octave)
            out["scale"] = {"root": scale_root, "type": scale, "pitches": ps,
                            "names": [_pitch_name(p) for p in ps]}
        if not chord and not scale_root:
            out["chord_qualities"] = sorted(k for k in MF.CHORD_INTERVALS if k)
            out["scales"] = sorted(MF.SCALES)
            out["drums"] = sorted(MF.DRUMS)
        return out
    except Exception as e:
        return _err(e)


_NAMES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]


def _pitch_name(p: int) -> str:
    return f"{_NAMES[p % 12]}{p // 12 - 2}"



@server.tool(description=(
    "Analyse a reference track (mp3/wav/m4a/aiff) and return the musical facts to "
    "build against: tempo with confidence, key, section boundaries, loudness and "
    "spectral balance for mixing. Feed the tempo and key straight into "
    "logic_write_midi. Note what this does NOT do: it measures the signal, it does "
    "not hear the music — it cannot judge feel or quality, mode (major/minor) is "
    "the least reliable field, and every estimate carries a confidence you should "
    "check before trusting it."))
def logic_analyze_reference(path: str, duration_sec: float = 180.0) -> dict:
    try:
        from logic import reference as R
    except ImportError as e:
        return {"ok": False, "error": f"audio analysis deps missing ({e}); "
                                      "pip install librosa soundfile numpy"}
    try:
        return {"ok": True, **R.analyze(path, duration=duration_sec)}
    except Exception as e:
        return _err(e)



@server.tool(description=(
    "Click a UI element with a real mouse event instead of an accessibility "
    "action. Needed because several Logic controls — alert buttons, channel-strip "
    "plugin slots, table rows — expose no AXPress action and silently fail "
    "logic_ui_click with error -25206. Pass a path from logic_ui_find, or raw "
    "screen x/y."))
def logic_mouse_click(path: str = "", window: int | None = None,
                      x: float | None = None, y: float | None = None,
                      clicks: int = 1) -> dict:
    try:
        if path:
            return CTL.ok("mouse.click", path=path, window=window, clicks=clicks)
        if x is None or y is None:
            return {"ok": False, "error": "need either path, or both x and y"}
        return CTL.ok("mouse.click", x=float(x), y=float(y), clicks=clicks)
    except Exception as e:
        return _err(e)


@server.tool(description=(
    "Find a Logic window by title substring and return its index for the other UI "
    "tools. Window indices shift as Logic opens and closes panels, so resolve by "
    "title rather than hardcoding an index. Plugin windows are titled after the "
    "track, and untitled windows are matched by their contents."))
def logic_find_window(title: str = "", contains_label: str = "") -> dict:
    try:
        wins = CTL.ok("ax.windows").get("windows", [])
        out = []
        for w in wins:
            t = w.get("title") or ""
            if title and title.lower() in t.lower():
                out.append({**w, "matched_on": "title"})
                continue
            if contains_label:
                try:
                    tree = CTL.ok("ax.tree", window=w["index"], depth=1).get("tree", {})
                    labels = [c.get("label") for c in tree.get("children", [])]
                    if contains_label in labels:
                        out.append({**w, "matched_on": "content"})
                except HelperError:
                    pass
        return {"ok": True, "matches": out, "all_windows": wins}
    except Exception as e:
        return _err(e)



@server.tool(description=(
    "List an open plugin's parameters by name, with their current values. Works "
    "on plugins whose own UI exposes nothing to accessibility (Serum and most "
    "third-party synths) by switching Logic's plugin window to its generic "
    "Controls view first. Open the plugin from a channel-strip slot, then call "
    "this. Use `filter` to narrow — a synth can expose thousands of parameters "
    "(Serum 2 exposes 2624)."))
def logic_plugin_params(filter: str = "", limit: int = 120,
                        window: int | None = None) -> dict:
    try:
        w = window if window is not None else PL.find_plugin_window(CTL)
        switched = PL.ensure_controls_view(CTL, w)
        if switched:
            time.sleep(2.0)
        params = PL.read_params(CTL, w, filter=filter, limit=limit)
        return {"ok": True, "window": w, "switched_to_controls": switched,
                "count": len(params), "parameters": params}
    except Exception as e:
        return _err(e)


@server.tool(description=(
    "Set a plugin parameter by name — the reliable way to program a synth, since "
    "typing an exact value beats dragging a drawn knob. `value` is 0.0-1.0 by "
    "default; set normalized=false to pass Logic's raw 0-10000 slider units. "
    "Returns the parameter's formatted value before and after so you can confirm "
    "it actually moved."))
def logic_plugin_set(name: str, value: float, normalized: bool = True,
                     window: int | None = None) -> dict:
    try:
        w = window if window is not None else PL.find_plugin_window(CTL)
        if PL.ensure_controls_view(CTL, w):
            time.sleep(2.0)
        return {"ok": True, **PL.set_param(CTL, w, name, value, normalized)}
    except Exception as e:
        return _err(e)


@server.tool(description=(
    "Set many plugin parameters at once — pass {\"A Level\": 0.8, \"Cutoff\": 0.45}. "
    "Much faster than one call each, because the parameter table is read once."))
def logic_plugin_set_many(params: dict, normalized: bool = True,
                          window: int | None = None) -> dict:
    try:
        w = window if window is not None else PL.find_plugin_window(CTL)
        if PL.ensure_controls_view(CTL, w):
            time.sleep(2.0)
        table = PL.read_params(CTL, w, filter="", limit=100000)
        by_name = {p["name"].lower(): p for p in table}
        applied, missing = [], []
        for k, v in params.items():
            t = by_name.get(k.strip().lower())
            if t is None:
                missing.append(k)
                continue
            raw = int(round(max(0.0, min(1.0, float(v))) * PL.SLIDER_MAX)) if normalized \
                  else int(v)
            CTL.ok("ax.setvalue", window=w, path=t["path"],
                   value=max(0, min(PL.SLIDER_MAX, raw)))
            applied.append({"name": t["name"], "raw": raw})
            time.sleep(0.05)
        return {"ok": True, "applied": applied, "missing": missing}
    except Exception as e:
        return _err(e)


if __name__ == "__main__":
    try:
        server.run(transport="stdio")
    finally:
        CTL.shutdown()
