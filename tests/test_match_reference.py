"""MATCH_REFERENCE (ADR-33, roadmap step 7): a target mastered to a reference track. Real audio through the real ffmpeg-skill;
the result is read back by measuring the delivered file again with ffmpeg-skill/loudness (the same measurement the skill uses,
run here independently of the skill's own report). On an ffmpeg-skill without the EQ / band flags the operation is refused
at planning with the missing flags: that is what those CI cells check."""
import json
import subprocess
import sys

import pytest

from audio_production.adapter import FfmpegSkill
from audio_production.errors import AudioError
from audio_production.matching import band_levels, curve_document, level_stage, loudness_numbers, match_curve
from audio_production.model import parse_request
from conftest import request_doc
from test_integration import op, results, run

SECONDS = 8
NEEDED = {"audio": ("eq_file", "limit_mode"), "loudness": ("measure_only", "bands", "stereo_width")}


def ff(*args):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin", *args], check=True)


def engine_has_flags(skill_dir):
    info = FfmpegSkill(skill_dir).info()
    return all(info.takes_flag(tool, f) for tool, flags in NEEDED.items() for f in flags)


def measure(skill_dir, path, grid="third_octave"):
    """ffmpeg-skill/loudness --measure-only --bands GRID on a file the skill wrote: the test's own measurement."""
    out = subprocess.run([sys.executable, str(skill_dir / "scripts" / "loudness.py"), str(path), "--measure-only", "--bands", grid, "--json"],
                         capture_output=True, text=True, check=True).stdout
    doc = json.loads(out)
    return loudness_numbers(doc), band_levels(doc)


@pytest.fixture
def master_media(workspace):
    """reference.wav: 8 s stereo pink noise, partly correlated (two seeded generators crossed 0.8 / 0.2), 48 kHz 16-bit.
    target.wav: the reference with a tilt EQ (low shelf -4 dB at 250 Hz, high shelf +4 dB at 4 kHz) and -6 dB.
    clipped.wav: the reference at +9 dB with 0.5 s (4.0-4.5 s) driven 32 dB up into 16-bit full scale (hard clipped)."""
    noise = "anoisesrc=d={d}:c=pink:r=48000:a=0.2:s={s}"
    ff("-f", "lavfi", "-i", noise.format(d=SECONDS, s=1), "-f", "lavfi", "-i", noise.format(d=SECONDS, s=2), "-filter_complex",
       "[0][1]amerge=inputs=2,pan=stereo|c0=0.8*c0+0.2*c1|c1=0.2*c0+0.8*c1", "-c:a", "pcm_s16le", "reference.wav")
    ff("-i", "reference.wav", "-af", "lowshelf=f=250:g=-4,highshelf=f=4000:g=4,volume=-6dB", "-c:a", "pcm_s16le", "target.wav")
    ff("-i", "reference.wav", "-af", "volume=volume='if(between(t,4,4.5),40,2.8)':eval=frame:precision=double", "-c:a", "pcm_s16le", "clipped.wav")
    return workspace


def match_request(reference="reference.wav", outputs=None, **params):
    p = {"grid": "third_octave", "max_band_gain_db": 12, "loudness_target": "reference", "true_peak_db": -1.0, "tolerance_lufs": 0.5, **params}
    srcs = [{"source_id": "target", "path": "target.wav"}, {"source_id": "reference", "path": reference}]
    trks = [{"track_id": "target", "source_id": "target"}, {"track_id": "reference", "source_id": "reference"}]
    return request_doc([op("m", "MATCH_REFERENCE", ["track:target", "track:reference"], **p)], sources=srcs, tracks=trks,
                       outputs=outputs or [{"output_id": "o", "operation": "op:m", "path": "out/matched.wav", "format": "wav", "expect": {"duration": SECONDS}}])


def refused_without_flags(d):
    assert not d["ok"] and d["error"]["code"] == "TOOL_ERROR", d.get("error")
    details = d["error"]["details"]
    assert details["reason"] == "ffmpeg_skill_flag_missing" and details["feature"] == "MATCH_REFERENCE" and details["missing_flags"], details


def test_tilt_and_minus_6_db_come_back_to_the_reference(master_media, skill_dir):
    """Roadmap step 7 Done when: the target (the reference with a tilt EQ and -6 dB) ends within 1 dB of the reference in
    every band and within 0.5 LU of its integrated loudness; the true peak stays under the limit."""
    code, d = run(match_request())
    if not engine_has_flags(skill_dir):
        refused_without_flags(d)
        return
    assert code == 0 and d["ok"], d.get("error")
    ref_numbers, ref_bands = measure(skill_dir, master_media / "reference.wav")
    tgt_numbers, tgt_bands = measure(skill_dir, master_media / "target.wav")
    out_numbers, out_bands = measure(skill_dir, master_media / "out" / "matched.wav")
    before = max(abs(tgt_bands[c] - ref_bands[c]) for c in ref_bands)
    after = {c: round(out_bands[c] - ref_bands[c], 2) for c in ref_bands}
    assert before > 9                                                  # the fixture really is off: up to 10 dB in a band
    assert len(after) == 30 and max(abs(v) for v in after.values()) <= 1.0, after
    assert abs(out_numbers["integrated_lufs"] - ref_numbers["integrated_lufs"]) <= 0.5, (out_numbers, ref_numbers)
    assert abs(tgt_numbers["integrated_lufs"] - ref_numbers["integrated_lufs"]) > 4
    assert out_numbers["true_peak_dbtp"] <= -1.0
    m = results(d)["op:m"]["measurements"]["match_reference"]
    assert m["reference"]["clipped"] is False and m["reference"]["integrated_lufs"] == ref_numbers["integrated_lufs"]
    assert m["target_before"]["integrated_lufs"] == tgt_numbers["integrated_lufs"] and m["target_after"]["integrated_lufs"] == out_numbers["integrated_lufs"]
    assert {"correlation", "side_to_mid_db"} <= set(m["reference"]["stereo_width"]) and m["target_after"]["stereo_width"]["correlation"] is not None
    assert len(m["bands"]) == 30 and all(b["matched"] and not b["limited"] for b in m["bands"])
    gains = {b["centre_hz"]: b["gain_db"] for b in m["bands"]}
    assert gains[100.0] > 2.5 and gains[10000.0] < -3                 # the tilt undone: lows up, highs down (the level is the gain stage's)
    assert m["level"]["limiter"] is False and m["eq"]["applied"] is True
    assert sum(1 for c in results(d)["op:m"]["tool_commands_observed"] if "equalizer=f=" in c) == 1     # one EQ pass, observed in ffmpeg-skill's command


def test_clipped_reference_is_reported_not_copied(master_media, skill_dir):
    """A reference whose true peak reaches full scale: the response says so (reference.clipped, a warning) and the output
    keeps under the limit instead of copying the reference's peak."""
    code, d = run(match_request(reference="clipped.wav"))
    if not engine_has_flags(skill_dir):
        refused_without_flags(d)
        return
    assert code == 0 and d["ok"], d.get("error")
    m = results(d)["op:m"]["measurements"]["match_reference"]
    assert m["reference"]["clipped"] is True and m["reference"]["true_peak_dbtp"] >= 0.0
    assert any("reference is clipped" in w for w in d["warnings"])
    out_numbers, _ = measure(skill_dir, master_media / "out" / "matched.wav")
    assert out_numbers["true_peak_dbtp"] <= -1.0 and abs(out_numbers["integrated_lufs"] - m["reference"]["integrated_lufs"]) <= 0.5


def test_true_peak_never_exceeds_the_limit(master_media, skill_dir):
    """A stated target loud enough that the gain would pass the limit: the true-peak limiter runs and the output, and the
    delivered file, stay at or under it. A target the limit cannot allow is refused and nothing is written; a lossy
    delivery over the limit is refused too."""
    code, d = run(match_request(loudness_target="stated", target_lufs=-10.0))
    if not engine_has_flags(skill_dir):
        refused_without_flags(d)
        return
    assert code == 0 and d["ok"], d.get("error")
    m = results(d)["op:m"]["measurements"]["match_reference"]
    assert m["level"]["limiter"] is True and m["level"]["limiter_ceiling_dbtp"] <= -1.1
    out_numbers, _ = measure(skill_dir, master_media / "out" / "matched.wav")
    assert out_numbers["true_peak_dbtp"] <= -1.0 and abs(out_numbers["integrated_lufs"] + 10.0) <= 0.5
    assert d["outputs"][0]["loudness"]["true_peak_dbtp"] <= -1.0
    # -6 LUFS from pink noise (crest about 10 dB) under -1 dBTP: out of reach, refused, no output left behind
    code, d = run(match_request(loudness_target="stated", target_lufs=-6.0))
    assert not d["ok"] and d["error"]["code"] == "VALIDATION_ERROR" and d["error"]["details"]["reason"] == "loudness_off_target", d.get("error")
    assert d["error"]["details"]["measured_true_peak_dbtp"] <= -1.0
    assert not (master_media / "out" / "matched.wav").exists()


def test_band_gain_is_limited(master_media, skill_dir):
    """max_band_gain_db clamps the curve: no band moves more than it, and the clamped bands say so."""
    code, d = run(match_request(max_band_gain_db=1.0))
    if not engine_has_flags(skill_dir):
        refused_without_flags(d)
        return
    assert code == 0 and d["ok"], d.get("error")
    bands = results(d)["op:m"]["measurements"]["match_reference"]["bands"]
    assert all(abs(b["gain_db"]) <= 1.0 for b in bands)
    limited = [b for b in bands if b["limited"]]
    assert limited and all(abs(b["asked_db"]) > 1.0 and abs(b["gain_db"]) == 1.0 for b in limited)
    assert max(abs(b["after_minus_reference_db"]) for b in bands) > 1.5        # clamped: the tilt is only partly undone


def test_requests_are_checked(master_media, skill_dir):
    for params, reason in (({"loudness_target": "stated"}, "ambiguous_target"), ({"target_lufs": -14.0}, "ambiguous_target")):
        with pytest.raises(AudioError) as e:
            parse_request(match_request(**params))
        assert e.value.code == "INVALID_REQUEST" and e.value.details["reason"] == reason
    for params in ({"max_band_gain_db": 30}, {"true_peak_db": 1.0}, {"tolerance_lufs": -1}):
        with pytest.raises(AudioError):
            parse_request(match_request(**params))
    with pytest.raises(AudioError):
        parse_request(match_request(grid="sixth_octave"))
    doc = match_request()
    del doc["project"]["operations"][0]["parameters"]["max_band_gain_db"]          # no default
    with pytest.raises(AudioError):
        parse_request(doc)
    doc = match_request()
    doc["project"]["operations"][0]["inputs"] = ["track:target"]                     # the reference is required
    with pytest.raises(AudioError):
        parse_request(doc)
    code, d = run(match_request(), "--dry-run")
    if engine_has_flags(skill_dir):
        assert code == 0 and d["ok"] and d["dry_run"], d.get("error")
        assert not (master_media / "out").exists()
    else:
        refused_without_flags(d)


def test_curve_arithmetic():
    """matching.match_curve on stated numbers: the mean difference is removed, the third-octave curve is smoothed 1-2-1 and
    clamped, a band missing / far below / above 0.45 x the rate is not matched."""
    ref = {100.0: -40.0, 125.0: -40.0, 160.0: -40.0, 200.0: -40.0, 20000.0: -40.0, 25.0: None}
    tgt = {100.0: -46.0, 125.0: -46.0, 160.0: -40.0, 200.0: -110.0, 20000.0: -40.0, 25.0: -50.0}
    rows = {r["centre_hz"]: r for r in match_curve(ref, tgt, "third_octave", 2.0, 44100.0)}
    assert not rows[25.0]["matched"] and "no level in the reference" in rows[25.0]["reason"]
    assert not rows[200.0]["matched"] and "below the loudest band of the target" in rows[200.0]["reason"]
    assert not rows[20000.0]["matched"] and "sample rate" in rows[20000.0]["reason"]
    # matched 100 / 125 / 160: differences 6, 6, 0 -> mean 4 -> 2, 2, -4 -> smoothed 1-2-1 (edges repeated) 2, 0.5, -2.5 -> clamped to +-2
    assert [rows[c]["difference_db"] for c in (100.0, 125.0, 160.0)] == [6.0, 6.0, 0.0]
    assert [rows[c]["asked_db"] for c in (100.0, 125.0, 160.0)] == [2.0, 0.5, -2.5]
    assert [rows[c]["gain_db"] for c in (100.0, 125.0, 160.0)] == [2.0, 0.5, -2.0] and rows[160.0]["limited"] and not rows[125.0]["limited"]
    assert curve_document(list(rows.values()), "third_octave") == {"grid": "third_octave", "gains_db": {"100": 2.0, "125": 0.5, "160": -2.0}}
    octave = {r["centre_hz"]: r for r in match_curve({1000.0: -30.0, 2000.0: -30.0}, {1000.0: -33.0, 2000.0: -30.0}, "octave", 6.0, 48000.0)}
    assert [octave[1000.0]["gain_db"], octave[2000.0]["gain_db"]] == [1.5, -1.5]           # not smoothed
    assert level_stage(-30.0, -12.0, -20.0, -1.0) == (10.0, False, -1.1)
    assert level_stage(-30.0, -10.0, -20.0, -1.0)[1] is True and level_stage(-30.0, None, -40.0, -1.0)[1] is True
