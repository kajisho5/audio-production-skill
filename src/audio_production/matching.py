"""MATCH_REFERENCE arithmetic (ADR-33): the EQ curve and the level stage computed from the numbers ffmpeg-skill measured.

Pure functions on measured band levels and loudness numbers; no samples are read here (every measurement and every
change to the sound is an ffmpeg-skill call made by the executor). Same role as fillers.py for FILLER_REMOVE.

The curve, per band of the grid (ffmpeg-skill/loudness --measure-only --bands, nominal ISO 266 centres):
  difference  reference level - target level (dB), on the bands both files have and both carry sound in
  relative    the mean difference over those bands is removed: the curve changes the balance only, the level is set
              afterwards by the level stage
  smooth      on the third-octave grid each band is averaged with its neighbours (weights 1, 2, 1): a curve no narrower
              than about one third of an octave; the octave grid is not smoothed (its bands are an octave wide already)
  limited     every band within +-max_band_gain_db (clamped here, reported per band)
A band is not matched (gain 0, with the reason) when either file has no level for it (left out at Nyquist, or silent),
when its level is more than BAND_FLOOR_DB below that file's loudest band (noise, not programme), or when its centre is
above EQ_NYQUIST_SHARE x the target's sample rate (ffmpeg-skill's EQ places no band there)."""
from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

BAND_FLOOR_DB = 60.0          # a band this far below the file's loudest band is not matched
EQ_NYQUIST_SHARE = 0.45       # ffmpeg-skill/audio --eq-file: a centre above 0.45 x the rate takes no gain
SMOOTHING = {"octave": None, "third_octave": (1.0, 2.0, 1.0)}
CLIPPED_TRUE_PEAK_DBTP = 0.0  # a reference whose true peak reaches full scale is reported clipped
TRUE_PEAK_MARGIN_DB = 0.1     # the limiter's ceiling sits this far under the limit: ffmpeg-skill's true-peak stage lets its
                              # resampler through by up to 0.1 dB (audio.py TRUE_PEAK_TOLERANCE_DB), the limit has no slack


def _finite(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def band_levels(doc: Dict[str, Any]) -> Dict[float, Optional[float]]:
    """{nominal centre Hz: level dB or None} from ffmpeg-skill/loudness --bands' `bands.levels`."""
    levels = ((doc or {}).get("bands") or {}).get("levels") or []
    return {float(b["centre_hz"]): _finite(b.get("level_db")) for b in levels if isinstance(b, dict) and _finite(b.get("centre_hz")) is not None}


def loudness_numbers(doc: Dict[str, Any]) -> Dict[str, Optional[float]]:
    """Integrated loudness, loudness range and true peak of a --measure-only document (`measured`, or `result`)."""
    m: Dict[str, Any] = next((doc[k] for k in ("measured", "result") if isinstance(doc.get(k), dict)), {}) if isinstance(doc, dict) else {}
    return {"integrated_lufs": _finite(m.get("input_i")), "loudness_range_lu": _finite(m.get("input_lra")), "true_peak_dbtp": _finite(m.get("input_tp"))}


def stereo_width(doc: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    sw = (doc or {}).get("stereo_width")
    if not isinstance(sw, dict):
        return None
    out: Dict[str, Any] = {"correlation": _finite(sw.get("correlation")), "side_to_mid_db": _finite(sw.get("side_to_mid_db"))}
    if sw.get("note"):
        out["note"] = str(sw["note"])[:200]
    return out


def match_curve(reference: Dict[float, Optional[float]], target: Dict[float, Optional[float]], grid: str, max_gain_db: float,
                target_rate: float) -> List[Dict[str, Any]]:
    """One row per band of the grid that either file reports: centre, levels, the gain asked before and after the limit,
    whether it was limited, whether it was matched (and why not)."""
    centres = sorted(set(reference) | set(target))
    top = {c: max((v for v in levels.values() if v is not None), default=None) for c, levels in (("ref", reference), ("tgt", target))}
    rows: List[Dict[str, Any]] = []
    for c in centres:
        r, t = reference.get(c), target.get(c)
        reason = None
        if r is None or t is None:
            reason = "no level in the " + ("reference" if r is None else "target") + " (left out at Nyquist, or silent)"
        elif r < (top["ref"] or r) - BAND_FLOOR_DB or t < (top["tgt"] or t) - BAND_FLOOR_DB:
            reason = f"more than {BAND_FLOOR_DB:g} dB below the loudest band of the " + ("reference" if r < (top["ref"] or r) - BAND_FLOOR_DB else "target")
        elif c > EQ_NYQUIST_SHARE * target_rate:
            reason = f"centre above {EQ_NYQUIST_SHARE:g} x the target's sample rate ({target_rate:g} Hz)"
        rows.append({"centre_hz": c, "reference_db": r, "target_db": t, "matched": reason is None, **({"reason": reason} if reason else {})})
    matched = [row for row in rows if row["matched"]]
    if matched:
        diffs = [row["reference_db"] - row["target_db"] for row in matched]
        mean = sum(diffs) / len(diffs)
        rel = [d - mean for d in diffs]
        kernel = SMOOTHING[grid]
        if kernel and len(rel) > 1:
            a, b, k = kernel
            rel = [(a * rel[max(i - 1, 0)] + b * rel[i] + k * rel[min(i + 1, len(rel) - 1)]) / (a + b + k) for i in range(len(rel))]
        for row, d, g in zip(matched, diffs, rel):
            row["difference_db"] = round(d, 2)
            row["asked_db"] = round(g, 2)
            row["gain_db"] = round(max(-max_gain_db, min(max_gain_db, g)), 2)
            row["limited"] = abs(g) > max_gain_db
    for row in rows:
        if not row["matched"]:
            row.update(gain_db=0.0, limited=False)
    return rows


def curve_document(rows: List[Dict[str, Any]], grid: str) -> Dict[str, Any]:
    """The --eq-file document of ffmpeg-skill/audio: {"grid", "gains_db": {nominal centre: dB}} (a centre left out is 0 dB)."""
    return {"grid": grid, "gains_db": {f"{row['centre_hz']:g}": row["gain_db"] for row in rows if row["matched"] and row["gain_db"] != 0.0}}


def level_stage(eq_lufs: float, eq_true_peak: Optional[float], target_lufs: float, limit_dbtp: float) -> Tuple[float, bool, float]:
    """(gain dB to the level target, whether the true-peak limiter runs, its ceiling): the limiter runs only when the gain
    would bring the true peak to within TRUE_PEAK_MARGIN_DB of the limit (an unknown peak: always)."""
    gain = target_lufs - eq_lufs
    ceiling = limit_dbtp - TRUE_PEAK_MARGIN_DB
    limiter = eq_true_peak is None or eq_true_peak + gain > ceiling
    return gain, limiter, ceiling
