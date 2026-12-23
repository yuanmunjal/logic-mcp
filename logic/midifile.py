"""A dependency-free Standard MIDI File writer, plus small music-theory helpers.

Importing a generated .mid beats playing notes in over a virtual port: timing is
exact, velocities are exact, it is repeatable, and it does not fight Logic's
control-surface input. Logic reads these via File > Import > MIDI File.
"""
from __future__ import annotations
import struct
from pathlib import Path

TPQN = 480  # ticks per quarter note

NOTE_BASE = {"C": 0, "D": 2, "E": 4, "F": 5, "G": 7, "A": 9, "B": 11}

# General MIDI drum map — the names we accept in drum patterns.
DRUMS = {
    "kick": 36, "bd": 36, "kick2": 35,
    "snare": 38, "sd": 38, "rim": 37, "clap": 39, "snare2": 40,
    "closed_hat": 42, "hh": 42, "pedal_hat": 44, "open_hat": 46, "oh": 46,
    "low_tom": 45, "mid_tom": 47, "high_tom": 50,
    "crash": 49, "ride": 51, "tambourine": 54, "cowbell": 56,
    "shaker": 70, "hi_conga": 62, "low_conga": 64,
}

SCALES = {
    "major":          [0, 2, 4, 5, 7, 9, 11],
    "minor":          [0, 2, 3, 5, 7, 8, 10],
    "natural_minor":  [0, 2, 3, 5, 7, 8, 10],
    "harmonic_minor": [0, 2, 3, 5, 7, 8, 11],
    "dorian":         [0, 2, 3, 5, 7, 9, 10],
    "phrygian":       [0, 1, 3, 5, 7, 8, 10],
    "lydian":         [0, 2, 4, 6, 7, 9, 11],
    "mixolydian":     [0, 2, 4, 5, 7, 9, 10],
    "locrian":        [0, 1, 3, 5, 6, 8, 10],
    "minor_pentatonic": [0, 3, 5, 7, 10],
    "major_pentatonic": [0, 2, 4, 7, 9],
    "blues":          [0, 3, 5, 6, 7, 10],
}

CHORD_INTERVALS = {
    "":       [0, 4, 7],       "maj":  [0, 4, 7],
    "m":      [0, 3, 7],       "min":  [0, 3, 7],
    "dim":    [0, 3, 6],       "aug":  [0, 4, 8],
    "sus2":   [0, 2, 7],       "sus4": [0, 5, 7],
    "5":      [0, 7],
    "7":      [0, 4, 7, 10],   "maj7": [0, 4, 7, 11],
    "m7":     [0, 3, 7, 10],   "min7": [0, 3, 7, 10],
    "mmaj7":  [0, 3, 7, 11],   "dim7": [0, 3, 6, 9],
    "m7b5":   [0, 3, 6, 10],   "6":    [0, 4, 7, 9],
    "m6":     [0, 3, 7, 9],    "9":    [0, 4, 7, 10, 14],
    "maj9":   [0, 4, 7, 11, 14], "m9": [0, 3, 7, 10, 14],
    "add9":   [0, 4, 7, 14],   "11":   [0, 4, 7, 10, 14, 17],
    "13":     [0, 4, 7, 10, 14, 21],
}


def note_to_pitch(name: str | int) -> int:
    """'C3' -> 60, 'F#2' -> 54, 'Bb4' -> 82. Middle C (60) is C3, as Logic shows it.

    Drum names ('kick', 'clap', 'crash', ...) resolve too, so a one-off drum hit
    can be written with note() without hand-looking-up its GM number.
    """
    if isinstance(name, int):
        return max(0, min(127, name))
    s = name.strip()
    if not s:
        raise ValueError("empty note name")
    if s.lower() in DRUMS:
        return DRUMS[s.lower()]
    letter = s[0].upper()
    if letter not in NOTE_BASE:
        raise ValueError(f"bad note name: {name!r}")
    val = NOTE_BASE[letter]
    i = 1
    while i < len(s) and s[i] in "#b♯♭":
        val += 1 if s[i] in "#♯" else -1
        i += 1
    octave_part = s[i:]
    if not octave_part.lstrip("-").isdigit():
        raise ValueError(f"bad octave in note name: {name!r}")
    octave = int(octave_part)
    pitch = val + (octave + 2) * 12          # C3 = 60
    if not 0 <= pitch <= 127:
        raise ValueError(f"note {name!r} out of MIDI range")
    return pitch


def chord_pitches(symbol: str, octave: int = 3, inversion: int = 0) -> list[int]:
    """'Am7' -> [57, 60, 64, 67]. Accepts an optional /bass slash chord."""
    sym = symbol.strip()
    bass = None
    if "/" in sym:
        sym, bass_name = sym.split("/", 1)
        bass = note_to_pitch(f"{bass_name.strip()}{octave - 1}")
    sym = sym.strip()
    root_len = 1
    if len(sym) > 1 and sym[1] in "#b♯♭":
        root_len = 2
    root_name, quality = sym[:root_len], sym[root_len:]
    if quality not in CHORD_INTERVALS:
        raise ValueError(f"unknown chord quality {quality!r} in {symbol!r}; "
                         f"known: {', '.join(sorted(k for k in CHORD_INTERVALS if k))}")
    root = note_to_pitch(f"{root_name}{octave}")
    pitches = [root + iv for iv in CHORD_INTERVALS[quality]]
    for _ in range(inversion % max(1, len(pitches))):
        pitches = pitches[1:] + [pitches[0] + 12]
    if bass is not None:
        pitches = [bass] + pitches
    return [p for p in pitches if 0 <= p <= 127]


def scale_pitches(root: str, scale: str = "minor", octaves: int = 2,
                  start_octave: int = 3) -> list[int]:
    key = scale.strip().lower().replace(" ", "_")
    if key not in SCALES:
        raise ValueError(f"unknown scale {scale!r}; known: {', '.join(sorted(SCALES))}")
    base = note_to_pitch(f"{root}{start_octave}")
    out = []
    for o in range(octaves):
        out += [base + o * 12 + iv for iv in SCALES[key]]
    return [p for p in out if 0 <= p <= 127]


def _vlq(n: int) -> bytes:
    """Variable-length quantity, as MIDI delta times are encoded."""
    if n < 0:
        raise ValueError("negative delta time")
    out = bytearray([n & 0x7F])
    n >>= 7
    while n:
        out.insert(0, (n & 0x7F) | 0x80)
        n >>= 7
    return bytes(out)


class Track:
    def __init__(self, name: str = "", channel: int = 0, program: int | None = None):
        self.name = name
        self.channel = max(0, min(15, channel))
        self.program = program
        self.events: list[tuple[int, bytes]] = []   # (absolute tick, raw event)

    def note(self, pitch: str | int, start_beats: float, length_beats: float,
             velocity: int = 96) -> "Track":
        p = note_to_pitch(pitch)
        v = max(1, min(127, int(velocity)))
        on = int(round(start_beats * TPQN))
        off = on + max(1, int(round(length_beats * TPQN)))
        self.events.append((on, bytes([0x90 | self.channel, p, v])))
        self.events.append((off, bytes([0x80 | self.channel, p, 64])))
        return self

    def chord(self, symbol: str, start_beats: float, length_beats: float,
              velocity: int = 84, octave: int = 3, inversion: int = 0) -> "Track":
        for p in chord_pitches(symbol, octave=octave, inversion=inversion):
            self.note(p, start_beats, length_beats, velocity)
        return self

    def _serialize(self) -> bytes:
        evs = list(self.events)
        body = bytearray()
        if self.name:
            nm = self.name.encode("utf-8")[:127]
            body += _vlq(0) + b"\xFF\x03" + bytes([len(nm)]) + nm
        if self.program is not None:
            body += _vlq(0) + bytes([0xC0 | self.channel, max(0, min(127, self.program))])
        # Sort by tick, and put note-offs before note-ons at the same tick so a
        # repeated pitch retriggers instead of being cut short by its predecessor.
        evs.sort(key=lambda e: (e[0], 0 if (e[1][0] & 0xF0) == 0x80 else 1))
        prev = 0
        for tick, raw in evs:
            body += _vlq(tick - prev) + raw
            prev = tick
        body += _vlq(0) + b"\xFF\x2F\x00"
        return b"MTrk" + struct.pack(">I", len(body)) + bytes(body)


class MidiFile:
    def __init__(self, tempo: float = 120.0, numerator: int = 4, denominator: int = 4):
        self.tempo = float(tempo)
        self.numerator = numerator
        self.denominator = denominator
        self.tracks: list[Track] = []

    def add_track(self, name: str = "", channel: int = 0, program: int | None = None) -> Track:
        t = Track(name=name, channel=channel, program=program)
        self.tracks.append(t)
        return t

    def _tempo_track(self) -> bytes:
        body = bytearray()
        us = int(round(60_000_000 / max(1e-6, self.tempo)))
        body += _vlq(0) + b"\xFF\x51\x03" + us.to_bytes(3, "big")
        den_pow = max(0, (self.denominator.bit_length() - 1))
        body += _vlq(0) + b"\xFF\x58\x04" + bytes([self.numerator, den_pow, 24, 8])
        body += _vlq(0) + b"\xFF\x2F\x00"
        return b"MTrk" + struct.pack(">I", len(body)) + bytes(body)

    def write(self, path: str | Path) -> str:
        p = Path(path).expanduser()
        p.parent.mkdir(parents=True, exist_ok=True)
        chunks = [self._tempo_track()] + [t._serialize() for t in self.tracks]
        header = b"MThd" + struct.pack(">IHHH", 6, 1, len(chunks), TPQN)
        p.write_bytes(header + b"".join(chunks))
        return str(p)


def drum_pattern(track: Track, pattern: dict[str, str], bars: int = 1,
                 steps_per_bar: int = 16, velocity: int = 100,
                 start_beats: float = 0.0, beats_per_bar: int = 4) -> Track:
    """Step-sequencer style input.

    pattern maps a drum name to a step string, where any of "x X 1 #" triggers
    and everything else rests:  {"kick": "x...x...x...x...", "hh": "x.x.x.x."}
    Shorter strings loop to fill the bar, so "x." is a valid 8th-note hat.
    """
    beats_per_step = beats_per_bar / steps_per_bar
    for name, steps in pattern.items():
        key = name.strip().lower()
        if key not in DRUMS:
            raise ValueError(f"unknown drum {name!r}; known: {', '.join(sorted(DRUMS))}")
        pitch = DRUMS[key]
        cleaned = [c for c in steps if not c.isspace()]
        if not cleaned:
            continue
        for bar in range(bars):
            for step in range(steps_per_bar):
                c = cleaned[step % len(cleaned)]
                if c in "xX1#":
                    accent = velocity if c in "Xx" else velocity
                    if c == "#":
                        accent = min(127, velocity + 20)
                    t = start_beats + bar * beats_per_bar + step * beats_per_step
                    track.note(pitch, t, beats_per_step * 0.9, accent)
    return track
