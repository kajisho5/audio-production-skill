"""MIX_AT `starts` (ADR-32): an input placed at a time of the programme, so a sound-design `sfx-cues@1` cue sheet
(effects at the cuts and emphasis times) can be mixed in. Real audio through the real ffmpeg-skill; the placement is read
back from the output's samples (stdlib `wave`), not from the skill's report."""
import hashlib
import subprocess
import wave
from array import array

import pytest

from audio_production.errors import AudioError
from audio_production.model import parse_request
from conftest import request_doc
from test_integration import op, results, run

RATE = 48000
# the shape of sound-design-skill's sfx-cues@1 (ADR-013) that matters here: cue.start (seconds on the programme's timeline,
# already clamped at 0 with file_offset for the part of the file that would come before 0), cue.gain_db, cue.file
CUE_SHEET = {"schema": "sound-design/sfx-cues@1", "cues": [
    {"index": 0, "time": 1.0, "start": 0.97, "file_offset": 0.0, "gain_db": -6.0, "file": "fx.wav", "kind": "cut", "effect": "pop"},
    {"index": 1, "time": 2.5, "start": 2.4, "file_offset": 0.0, "gain_db": -12.0, "file": "fx.wav", "kind": "emphasis", "effect": "pop"},
    {"index": 2, "time": 4.75, "start": 4.7, "file_offset": 0.0, "gain_db": 0.0, "file": "fx.wav", "kind": "cut", "effect": "pop"}]}


def ff(*args):
    subprocess.run(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-nostdin", *args], check=True)


@pytest.fixture
def cue_media(workspace):
    ff("-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono", "-t", "6", "-c:a", "pcm_s16le", "prog.wav")           # a silent programme: anything heard is the effect
    ff("-f", "lavfi", "-i", "aevalsrc='0.5*cos(2*PI*2000*t)':s=48000:c=mono", "-t", "0.2", "-c:a", "pcm_s16le", "fx.wav")   # starts at 0.5 (not at a zero crossing)
    return workspace


def samples(path, channel=0):
    with wave.open(str(path), "rb") as w:
        n, ch, width = w.getnframes(), w.getnchannels(), w.getsampwidth()
        assert width == 2
        a = array("h")
        a.frombytes(w.readframes(n))
    return a[channel::ch]


def onset(a, after, threshold=1000):
    """first sample index >= `after` whose magnitude reaches the threshold (-30 dBFS)"""
    return next(i for i in range(after, len(a)) if abs(a[i]) >= threshold)


def peak_db(a, start_s, end_s):
    import math
    seg = a[int(start_s * RATE):int(end_s * RATE)]
    m = max((abs(x) for x in seg), default=0)
    return 20 * math.log10(m / 32768) if m else -120.0


def cue_request(cues, typ="MIX_AT", **extra):
    srcs = [{"source_id": "prog", "path": "prog.wav"}, {"source_id": "fx", "path": "fx.wav"}]
    # one track per cue over the same effect file: an input is referenced once, so each cue is its own track
    trks = [{"track_id": "prog", "source_id": "prog"}] + [{"track_id": f"fx{k}", "source_id": "fx"} for k in range(len(cues))]
    inputs = ["track:prog"] + [f"track:fx{k}" for k in range(len(cues))]
    params = {"levels": [{}] + [{"gain_db": c["gain_db"]} for c in cues], "starts": [0.0] + [c["start"] for c in cues], **extra}
    return request_doc([op("m", typ, inputs, **params)], sources=srcs, tracks=trks,
                       outputs=[{"output_id": "o", "operation": "op:m", "path": "out/cues.wav", "format": "wav", "expect": {"duration": 6.0}}])


def test_cue_sheet_effects_land_on_their_start_times(cue_media):
    """Silent 6 s programme, a 0.2 s 2 kHz effect mixed in at the three cue starts of a sfx-cues sheet: the output is
    silent before each start, the effect's first sample is at round(start x 48000) (measured), its level is the cue's
    gain_db, and nothing else is heard."""
    cues = CUE_SHEET["cues"]
    code, d = run(cue_request(cues))
    assert code == 0 and d["ok"], d.get("error")
    a = samples(cue_media / "out" / "cues.wav")
    assert len(a) == 6 * RATE
    found = []
    for c in cues:
        want = round(c["start"] * RATE)
        got = onset(a, want - 2400)
        found.append((c["index"], want, got))
        assert abs(got - want) <= 2, found                       # sample placement of the effect (a few samples of the amix resampler at most)
        assert peak_db(a, c["start"] - 0.2, c["start"] - 0.001) < -80 or c["index"] > 0   # before the first cue the output is silent
        level = peak_db(a, c["start"], c["start"] + 0.2)
        assert abs(level - (-6.0 + c["gain_db"])) < 0.6, (c["index"], level)   # fx peaks at -6.02 dBFS, then the cue's gain
    assert peak_db(a, 0.0, 0.95) < -90                           # silent up to the first cue
    assert peak_db(a, 1.25, 2.38) < -90 and peak_db(a, 2.65, 4.68) < -90 and peak_db(a, 4.95, 6.0) < -90   # silent between and after
    r = results(d)["op:m"]
    assert r["measurements"]["starts"] == [{"input": k, "start": c["start"]} for k, c in enumerate(cues, start=1)]
    assert sum(1 for cmd in r["tool_commands_observed"] if cmd.startswith("[in-process] audio_production.pcm.delay")) == 3


def test_zero_starts_are_a_plain_mix(cue_media):
    """MIX_AT with every start 0 writes the same audio bytes as MIX of the same inputs and levels (no in-process shift);
    MIX and MIX_TRACKS themselves take no `starts`"""
    srcs = [{"source_id": "a", "path": "tone.wav"}, {"source_id": "b", "path": "bed.wav"}]
    trks = [{"track_id": "a", "source_id": "a"}, {"track_id": "b", "source_id": "b"}]
    digests = []
    for typ, params in (("MIX", {"levels": [{}, {"gain_db": -9}]}), ("MIX_AT", {"levels": [{}, {"gain_db": -9}], "starts": [0, 0]})):
        code, d = run(request_doc([op("m", typ, ["track:a", "track:b"], **params)], sources=srcs, tracks=trks))
        assert d["ok"], d.get("error")
        digests.append(hashlib.sha256((cue_media / "out" / "main.wav").read_bytes()).hexdigest())
        assert not any("pcm.delay" in c for c in results(d)["op:m"]["tool_commands_observed"])
    assert digests[0] == digests[1]
    for typ in ("MIX", "MIX_TRACKS"):
        code, d = run(request_doc([op("m", typ, ["track:a", "track:b"], starts=[0, 1])], sources=srcs, tracks=trks))
        assert not d["ok"] and d["error"]["code"] == "INVALID_REQUEST", typ
    code, d = run(request_doc([op("m", "MIX_AT", ["track:a", "track:b"])], sources=srcs, tracks=trks))       # starts is required
    assert not d["ok"] and d["error"]["code"] == "INVALID_REQUEST"


def test_started_input_is_panned_after_it_is_shifted(cue_media):
    cues = CUE_SHEET["cues"][:1]
    doc = cue_request(cues)
    doc["project"]["operations"][0]["parameters"]["levels"] = [{}, {"pan": 1.0}]
    code, d = run(doc)
    assert d["ok"], d.get("error")
    out = cue_media / "out" / "cues.wav"
    left, right = samples(out, 0), samples(out, 1)
    assert abs(onset(right, 40000) - round(0.97 * RATE)) <= 2 and max(abs(x) for x in left) < 10


def test_starts_are_checked(cue_media):
    cues = CUE_SHEET["cues"][:1]
    doc = cue_request(cues)
    for bad, want_code in (([0.0], "INVALID_REQUEST"), ([0.5, 1.0], "INVALID_TIME_RANGE"), ([0.0, -1.0], "INVALID_REQUEST"),
                       ([0.0, "1"], "INVALID_REQUEST"), ([0.0, 6.0], "INVALID_TIME_RANGE"), ([0.0, 9.5], "INVALID_TIME_RANGE")):
        doc["project"]["operations"][0]["parameters"]["starts"] = bad
        code, d = run(doc)
        assert not d["ok"] and d["error"]["code"] == want_code, (bad, d.get("error"))
    # a muted input beyond the end is not heard and not refused; starts belongs to MIX_AT only
    doc["project"]["operations"][0]["parameters"].update({"starts": [0.0, 9.5], "levels": [{}, {"mute": True}]})
    code, d = run(doc)
    assert d["ok"], d.get("error")
    with pytest.raises(AudioError):
        parse_request(request_doc([op("g", "GAIN", ["track:t1"], gain_db=-3, starts=[0.0])]))
