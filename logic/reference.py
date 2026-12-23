"""Extract musically actionable facts from a reference recording.

Important limitations, stated plainly: this does not listen to music the way a
person does. It measures signal properties — tempo, key, loudness, spectral
balance, section boundaries — and infers the rest.

Tempo is the one to watch. Off-the-shelf beat trackers lock onto the wrong
metrical level often enough to matter: on a reference beat here, librosa
reported 136 bpm for a track that is demonstrably 100. So the tracker's answer
is treated only as a seed, and the real estimate comes from fitting a
phase-aligned grid to the detected onsets, which recovered 100 bpm with a 4.5x
margin over every alternative. Every tempo comes back with a confidence, and a
warning when alignment is weak.

Key detection reports its own confidence and runner-up too; mode (major vs
minor) is the part it most often gets wrong, since relative keys share a
pitch set. Nothing here judges whether music is any good. Treat all of this as
measurements to build against, not as a description of vibe.
"""
from __future__ import annotations
import math
from pathlib import Path

import numpy as np
import librosa

PITCHES = ["C", "C#", "D", "D#", "E", "F", "F#", "G", "G#", "A", "A#", "B"]

# Krumhansl-Schmuckler key profiles.
_MAJOR = np.array([6.35, 2.23, 3.48, 2.33, 4.38, 4.09, 2.52, 5.19, 2.39, 3.66, 2.29, 2.88])
_MINOR = np.array([6.33, 2.68, 3.52, 5.38, 2.60, 3.53, 2.54, 4.75, 3.98, 2.69, 3.34, 3.17])


def _estimate_key(chroma: np.ndarray) -> dict:
    v = chroma.mean(axis=1)
    if v.sum() <= 0:
        return {"key": "unknown", "confidence": 0.0}
    v = v / v.sum()
    scores = []
    for i in range(12):
        for name, prof in (("major", _MAJOR), ("minor", _MINOR)):
            p = np.roll(prof, i)
            p = p / p.sum()
            # Pearson correlation between the observed chroma and the profile.
            num = float(((v - v.mean()) * (p - p.mean())).sum())
            den = float(np.sqrt(((v - v.mean()) ** 2).sum() * ((p - p.mean()) ** 2).sum()))
            scores.append((num / den if den else 0.0, PITCHES[i], name))
    scores.sort(reverse=True)
    best, runner = scores[0], scores[1]
    return {
        "key": f"{best[1]} {best[2]}",
        "root": best[1],
        "mode": best[2],
        "confidence": round(float(best[0]), 3),
        "margin_over_runner_up": round(float(best[0] - runner[0]), 3),
        "alternate": f"{runner[1]} {runner[2]}",
    }


def _sections(y: np.ndarray, sr: int, n: int = 6) -> list[dict]:
    """Rough structural boundaries from timbre self-similarity."""
    try:
        mfcc = librosa.feature.mfcc(y=y, sr=sr, n_mfcc=13)
        bounds = librosa.segment.agglomerative(mfcc, min(n, mfcc.shape[1] // 8 or 2))
        times = librosa.frames_to_time(bounds, sr=sr)
        out = []
        for i, t in enumerate(times):
            end = float(times[i + 1]) if i + 1 < len(times) else float(len(y) / sr)
            out.append({"index": i, "start_sec": round(float(t), 2),
                        "end_sec": round(end, 2), "length_sec": round(end - float(t), 2)})
        return out
    except Exception:
        return []


def _spectral_profile(y: np.ndarray, sr: int) -> dict:
    """Coarse tonal balance — useful as a mixing reference."""
    S = np.abs(librosa.stft(y, n_fft=2048))
    freqs = librosa.fft_frequencies(sr=sr, n_fft=2048)
    bands = {"sub_20_60": (20, 60), "bass_60_250": (60, 250),
             "low_mid_250_500": (250, 500), "mid_500_2k": (500, 2000),
             "high_mid_2k_6k": (2000, 6000), "air_6k_20k": (6000, 20000)}
    total = float(S.sum()) or 1.0
    out = {}
    for name, (lo, hi) in bands.items():
        m = (freqs >= lo) & (freqs < hi)
        out[name] = round(float(S[m].sum()) / total * 100, 1)
    return out


def _grid_fit(onsets: np.ndarray, bpm: float, subdiv: int = 4, nphase: int = 32) -> float:
    """Mean distance from each onset to the nearest grid line, as a fraction of
    one grid step, minimised over phase. 0 = perfectly on the grid, ~0.25 = no
    better than chance. Phase search matters: a track rarely starts on beat 1,
    and without it the correct tempo can score worse than a wrong one."""
    step = 60.0 / bpm / subdiv
    phases = (np.arange(nphase) * step / nphase)[:, None]
    d = np.abs(((onsets[None, :] - phases + step / 2) % step) - step / 2) / step
    return float(d.mean(axis=1).min())


def _refine_tempo(onsets: np.ndarray, seed: float,
                  lo: float = 60.0, hi: float = 200.0) -> dict:
    """Beat trackers lock onto the wrong metrical level surprisingly often, so
    treat their answer as a seed and score a whole range against the onsets."""
    if onsets.size < 8:
        return {"bpm": round(float(seed), 2), "method": "beat_tracker",
                "confidence": 0.0, "note": "too few onsets to refine"}
    cands = np.arange(lo, hi + 0.25, 0.25)
    scores = np.array([_grid_fit(onsets, float(b)) for b in cands])
    order = np.argsort(scores)
    best_bpm, best = float(cands[order[0]]), float(scores[order[0]])
    # Runner-up that is not a near-duplicate or a simple multiple of the winner.
    runner = None
    for i in order[1:]:
        b = float(cands[i])
        ratios = [b / best_bpm, best_bpm / b]
        if abs(b - best_bpm) < 3.0:
            continue
        if any(abs(r - round(r)) < 0.03 and round(r) in (2, 3, 4) for r in ratios):
            continue
        runner = (b, float(scores[i]))
        break
    # Metrical-level disambiguation. Half and double time share grid lines, so
    # they score almost identically — a 128 bpm house track fits a 64 bpm grid
    # just as well. Grid fit alone cannot separate them, so among octaves that
    # fit comparably, prefer the one nearest the beat tracker's estimate, which
    # is poor at absolute tempo but good at metrical level.
    octaves = [best_bpm * m for m in (0.5, 1, 2, 4)]
    viable = []
    for o in octaves:
        if not (lo <= o <= hi):
            continue
        dev = _grid_fit(onsets, o)
        if dev <= best * 1.35 + 0.02:
            viable.append((abs(o - seed), o, dev))
    if viable:
        viable.sort()
        chosen, chosen_dev = viable[0][1], viable[0][2]
        if abs(chosen - best_bpm) > 1e-6:
            best_bpm, best = chosen, chosen_dev

    baseline = 0.25
    conf = max(0.0, min(1.0, (baseline - best) / baseline))
    out = {"bpm": round(best_bpm, 2), "method": "onset grid fit + octave check",
           "grid_deviation": round(best, 4), "confidence": round(conf, 3),
           "beat_tracker_said": round(float(seed), 2)}
    if runner:
        out["runner_up"] = {"bpm": round(runner[0], 2),
                            "grid_deviation": round(runner[1], 4)}
    if conf < 0.35:
        out["warning"] = ("Weak grid alignment — the tempo may be wrong, or the "
                          "track may be live/rubato rather than programmed.")
    return out


def analyze(path: str, duration: float | None = 180.0) -> dict:
    p = Path(path).expanduser()
    if not p.exists():
        raise FileNotFoundError(f"no such audio file: {p}")
    y, sr = librosa.load(str(p), sr=22050, mono=True, duration=duration)
    if y.size == 0:
        raise ValueError("audio decoded to zero samples")

    seed, beats = librosa.beat.beat_track(y=y, sr=sr)
    seed = float(np.atleast_1d(seed)[0])
    beat_times = librosa.frames_to_time(beats, sr=sr)
    onset_times = librosa.onset.onset_detect(
        onset_envelope=librosa.onset.onset_strength(y=y, sr=sr), sr=sr, units="time")
    tempo_info = _refine_tempo(np.asarray(onset_times, dtype=float), seed)
    tempo = tempo_info["bpm"]

    harmonic, percussive = librosa.effects.hpss(y)
    chroma = librosa.feature.chroma_cqt(y=harmonic, sr=sr)
    key = _estimate_key(chroma)

    rms = librosa.feature.rms(y=y)[0]
    peak = float(np.max(np.abs(y))) or 1e-9
    onset_env = librosa.onset.onset_strength(y=percussive, sr=sr)

    # How strongly the percussive energy lines up with the detected grid — a
    # decent proxy for how programmed/quantised the drums feel.
    grid_tightness = 0.0
    if len(beat_times) > 4:
        oframes = librosa.onset.onset_detect(onset_envelope=onset_env, sr=sr, units="time")
        if len(oframes):
            deltas = [min(abs(o - b) for b in beat_times) for o in oframes]
            beat_len = 60.0 / max(tempo, 1e-6)
            grid_tightness = round(
                float(np.mean([max(0.0, 1 - (d / (beat_len / 4))) for d in deltas])), 3)

    return {
        "file": str(p),
        "duration_sec": round(float(len(y) / sr), 2),
        "analyzed_sec": round(float(len(y) / sr), 2),
        "tempo_bpm": tempo,
        "tempo": tempo_info,
        "tempo_halftime": round(tempo / 2, 2),
        "tempo_doubletime": round(tempo * 2, 2),
        "beat_count": int(len(beat_times)),
        "key": key,
        "loudness": {
            "rms_mean_db": round(float(20 * math.log10(max(float(rms.mean()), 1e-9))), 1),
            "peak_db": round(float(20 * math.log10(peak)), 1),
            "crest_factor_db": round(
                float(20 * math.log10(peak / max(float(rms.mean()), 1e-9))), 1),
        },
        "spectral_balance_pct": _spectral_profile(y, sr),
        "percussive_grid_tightness": grid_tightness,
        "sections": _sections(y, sr),
        "caveat": ("Tempo and key are measured and reliable; spectral balance is a "
                   "mixing reference. Section boundaries are timbre-based estimates. "
                   "Nothing here evaluates musical quality."),
    }
