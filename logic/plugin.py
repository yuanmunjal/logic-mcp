"""Read and write AU plugin parameters through Logic's generic Controls view.

Custom plugin UIs (Serum, most third-party synths) expose nothing useful to
accessibility — their knobs are drawn, not real controls. But Logic can render
any AU as a plain parameter list (the plugin window's View menu > Controls), and
*that* list is fully accessible: every parameter appears as a row with its name,
a formatted display value, and a settable slider.

Two details make it work:
  * the View control only reveals its menu under the AXShowMenu action; AXPress
    fails with -25206 and the menu items do not exist until it is shown
  * the whole parameter table comes back in one tree fetch, which matters when a
    synth exposes thousands of parameters (Serum 2 exposes 2624)
"""
from __future__ import annotations
import re

CONTROLS_ROOT = "/9/0"       # the parameter table inside the plugin window
SLIDER_MAX = 10000           # Logic's raw slider range for AU parameters


class PluginError(RuntimeError):
    pass


def find_plugin_window(ctl) -> int:
    wins = ctl.ok("ax.windows").get("windows", [])
    for w in wins:
        if w.get("subrole") == "AXDialog":
            return w["index"]
    raise PluginError("no open plugin window — open one from a channel strip slot first")


def ensure_controls_view(ctl, window: int) -> bool:
    """Switch the plugin window to Logic's Controls view. Returns True if switched."""
    tree = ctl.ok("ax.tree", window=window, depth=1).get("tree", {})
    kids = {c.get("label"): c["path"] for c in tree.get("children", [])}
    view = kids.get("Editor") or kids.get("Controls")
    if view is None:
        raise PluginError("plugin window has no View control")
    if "Controls" in kids:
        return False
    ctl.ok("ax.click", window=window, path=view, action="AXShowMenu")
    matches = ctl.ok("ax.find", window=window, text="Controls", depth=8,
                     limit=6).get("matches", [])
    item = next((m["path"] for m in matches if m.get("label") == "Controls"), None)
    if not item:
        raise PluginError("Controls not offered in the View menu")
    ctl.ok("ax.click", window=window, path=item)
    return True


def read_params(ctl, window: int, filter: str = "", limit: int = 200) -> list[dict]:
    """One deep fetch of the parameter table, so thousands of rows cost one call."""
    tree = ctl.ok("ax.tree", window=window, path=CONTROLS_ROOT, depth=3,
                  ).get("tree", {})
    pat = re.compile(re.escape(filter), re.I) if filter else None
    out = []
    for i, row in enumerate(tree.get("children", [])):
        cells = row.get("children") or []
        if not cells:
            continue
        parts = cells[0].get("children") or []
        if not parts:
            continue
        name = (parts[0].get("label") or "").rstrip(":")
        if not name or (pat and not pat.search(name)):
            continue
        display = parts[1].get("label") if len(parts) > 1 else None
        raw = None
        for p in parts[1:]:
            if p.get("role") == "AXSlider":
                raw = p.get("value")
                break
        out.append({"index": i, "name": name, "display": display, "raw": raw,
                    "path": f"{CONTROLS_ROOT}/{i}/0/2"})
        if len(out) >= limit:
            break
    return out


def set_param(ctl, window: int, name: str, value: float,
              normalized: bool = True) -> dict:
    """Set a parameter by exact (case-insensitive) name.

    normalized=True treats value as 0.0-1.0; otherwise it is Logic's raw
    0-10000 slider units.
    """
    params = read_params(ctl, window, filter="", limit=100000)
    target = next((p for p in params if p["name"].lower() == name.strip().lower()), None)
    if target is None:
        near = [p["name"] for p in params if name.strip().lower() in p["name"].lower()][:8]
        raise PluginError(f"no parameter named {name!r}"
                          + (f"; did you mean: {', '.join(near)}" if near else ""))
    raw = int(round(max(0.0, min(1.0, value)) * SLIDER_MAX)) if normalized else int(value)
    raw = max(0, min(SLIDER_MAX, raw))
    before = target["display"]
    ctl.ok("ax.setvalue", window=window, path=target["path"], value=raw)
    after = next((p for p in read_params(ctl, window, filter=target["name"], limit=5)
                  if p["name"] == target["name"]), None)
    return {"name": target["name"], "before": before,
            "after": after["display"] if after else None, "raw": raw}
