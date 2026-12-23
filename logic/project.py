"""Read Logic projects and user presets straight off disk.

A .logicx is a package. The arrangement itself lives in a proprietary binary
(`ProjectData`) we do not attempt to fully decode, but the metadata plists next
to it are plain and carry most of what you actually want to know about a
session — tempo, key, sample rate, track count, media. Reading these needs no
Accessibility grant and works whether or not Logic is running.
"""
from __future__ import annotations
import plistlib, re, subprocess
from pathlib import Path

MUSIC = Path.home() / "Music"
PROJECT_DIRS = [MUSIC / "Logic", Path.home() / "Documents" / "Logic"]
AMA = MUSIC / "Audio Music Apps"
CST_DIR = AMA / "Channel Strip Settings"
PST_DIR = AMA / "Plug-In Settings"
PATCH_DIR = AMA / "Patches"


def _load(p: Path) -> dict:
    try:
        with open(p, "rb") as fh:
            return plistlib.load(fh)
    except Exception:
        return {}


def find_projects(extra_dirs: list[str] | None = None) -> list[dict]:
    seen, out = set(), []
    dirs = [Path(d) for d in (extra_dirs or [])] + PROJECT_DIRS
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.glob("**/*.logicx")):
            rp = str(p.resolve())
            if rp in seen:
                continue
            seen.add(rp)
            st = p.stat()
            out.append({"name": p.stem, "path": str(p), "modified": int(st.st_mtime)})
    return out


def project_info(path: str) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"no such project: {p}")
    info: dict = {"name": p.stem, "path": str(p)}
    info["project_information"] = _load(p / "Resources" / "ProjectInformation.plist")

    alts_dir = p / "Alternatives"
    alts = sorted([d for d in alts_dir.glob("*") if d.is_dir()]) if alts_dir.exists() else []
    info["alternatives"] = [d.name for d in alts]
    if alts:
        a = alts[0]
        meta = _load(a / "MetaData.plist")
        info["metadata"] = meta
        info["summary"] = {
            "tempo": meta.get("BeatsPerMinute"),
            "sample_rate": meta.get("SampleRate"),
            "tracks": meta.get("NumberOfTracks"),
            "key": f"{meta.get('SongKey','?')} {meta.get('SongGenderKey','')}".strip(),
            "signature": f"{meta.get('SongSignatureNumerator','?')}/"
                         f"{meta.get('SongSignatureDenominator','?')}",
            "audio_files": len(meta.get("AudioFiles", []) or []),
        }
        pd = a / "ProjectData"
        if pd.exists():
            info["project_data_bytes"] = pd.stat().st_size
            info["plugins_detected"] = detect_plugins(pd)
    return info


# Plugin names appear as plain strings inside ProjectData. Matching against a
# known vocabulary keeps out the surrounding binary noise.
_PLUGIN_HINTS = [
    "Auto-Tune", "Serum", "ChromaGlow", "ChromaVerb", "Compressor", "Channel EQ",
    "DeEsser", "Stereo Delay", "Tape Delay", "Vocal Transformer", "Pitch Correction",
    "Space Designer", "Limiter", "Adaptive Limiter", "Multipressor", "Linear Phase EQ",
    "Vintage EQ", "Phat FX", "Remix FX", "Step FX", "Alchemy", "Sampler", "Quick Sampler",
    "Drum Machine Designer", "Drum Synth", "ES2", "Retro Synth", "Sculpture", "Vintage B3",
    "Vintage Clav", "Vintage Electric Piano", "Studio Horns", "Studio Strings", "Ultrabeat",
    "Amp Designer", "Bass Amp Designer", "Pedalboard", "Enveloper", "Exciter", "Distortion",
    "Bitcrusher", "Overdrive", "Clip Distortion", "Gain", "Direction Mixer", "Stereo Spread",
    "Noise Gate", "Expander", "Ducker", "Tremolo", "Modulation Delay", "Chorus", "Flanger",
    "Phaser", "Rotor Cabinet", "Ringshifter", "Spectral Gate", "Match EQ", "Test Oscillator",
]


def detect_plugins(project_data: Path) -> list[str]:
    try:
        blob = project_data.read_bytes()
    except Exception:
        return []
    found = []
    for name in _PLUGIN_HINTS:
        if name.encode("utf-8") in blob or name.encode("utf-16-le") in blob:
            found.append(name)
    return sorted(found)


def _scan(dirs: list[Path], pattern: str) -> list[dict]:
    out = []
    for d in dirs:
        if not d.exists():
            continue
        for p in sorted(d.glob(pattern)):
            if p.is_file():
                out.append({"name": p.stem, "path": str(p),
                            "category": p.parent.name, "bytes": p.stat().st_size})
    return out


def channel_strips() -> list[dict]:
    """User channel strip settings (.cst) plus Logic's factory ones."""
    return _scan([CST_DIR,
                  Path("/Library/Application Support/Logic/Channel Strip Settings")],
                 "**/*.cst")


def plugin_settings() -> list[dict]:
    return _scan([PST_DIR,
                  Path("/Library/Application Support/Logic/Plug-In Settings")],
                 "**/*.pst")


def patches() -> list[dict]:
    return _scan([PATCH_DIR], "**/*.patch")


def audio_units() -> list[dict]:
    """Every AU Logic can load, via the system's own validation tool.

    This is how we discover third-party instruments like Serum without guessing.
    """
    try:
        r = subprocess.run(["auval", "-s", "aumu"], capture_output=True, text=True, timeout=90)
        r2 = subprocess.run(["auval", "-s", "aufx"], capture_output=True, text=True, timeout=90)
        text = r.stdout + "\n" + r2.stdout
    except Exception as e:
        return [{"error": str(e)}]
    out = []
    for line in text.splitlines():
        m = re.match(r"\s*(aumu|aufx)\s+(\S+)\s+(\S+)\s+-\s+(.+?)\s*:\s*(.+?)\s*$", line)
        if m:
            kind, subtype, manuf, vendor, name = m.groups()
            out.append({"type": "instrument" if kind == "aumu" else "effect",
                        "subtype": subtype, "manufacturer": manuf,
                        "vendor": vendor.strip(), "name": name.strip()})
    return out
