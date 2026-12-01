"""Typed Audio Project Model and request validation.

Concepts (docs/architecture.md):
  AudioProject   sources + tracks + operations + outputs
  AudioSource    one media file (path), identified by source_id; fingerprinted (sha256) at execution
  AudioTrack     a generic track over one source (label, expected channel layout, optional source range and gain)
  AudioOperation typed node of the operation graph: op_id, type, inputs (refs), parameters
  AudioOutput    a terminal artifact: output_id, operation ref, path, format, expectations
  AudioSegment   timeline range <-> source range mapping (timeline.py)
  OperationDependency / OperationResult  graph.py / executor.py

Validation is structural and semantic but never touches the file system: the PathPolicy (security.py) and the
executor do that. Unknown fields are rejected everywhere; fields that could carry a command are rejected by name."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from . import REQUEST_SCHEMA_VERSION, SKILL_ID
from .errors import AudioError
from .fillers import LEXICON_PRESETS, effective_lexicon

REQUEST_SCHEMA_ID = f"{SKILL_ID}/request@{REQUEST_SCHEMA_VERSION}"
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
REF_RE = re.compile(r"^(track|op):([A-Za-z0-9][A-Za-z0-9._-]{0,63})$")

FORBIDDEN_KEYS = frozenset({"command", "commands", "argv", "args", "cmd", "shell", "exec", "executable", "script",
                            "filter", "filters", "filter_complex", "af", "ffmpeg", "env", "cwd"})

OUTPUT_FORMATS: Dict[str, Dict[str, Any]] = {
    # format -> extension, codec that ffmpeg-skill picks for that extension, capability it needs
    "wav": {"extension": ".wav", "codec": "pcm_s16le", "capability": "encoder:pcm_s16le", "lossless": True},
    "flac": {"extension": ".flac", "codec": "flac", "capability": "encoder:flac", "lossless": True},
    "mp3": {"extension": ".mp3", "codec": "mp3", "capability": "encoder:libmp3lame", "lossless": False},
    "m4a": {"extension": ".m4a", "codec": "aac", "capability": "encoder:aac", "lossless": False},
    "aac": {"extension": ".aac", "codec": "aac", "capability": "encoder:aac", "lossless": False},
    "ogg": {"extension": ".ogg", "codec": "vorbis", "capability": "encoder:libvorbis", "lossless": False},
    "opus": {"extension": ".opus", "codec": "opus", "capability": "encoder:libopus", "lossless": False},
    # one audio track per language of a MIX_TRACKS with languages (ffmpeg-skill/audio --track): only for those, and they only to these
    "mkv": {"extension": ".mkv", "codec": "pcm_s24le", "capability": "encoder:pcm_s24le", "lossless": True},
    "mp4": {"extension": ".mp4", "codec": "aac", "capability": "encoder:aac", "lossless": False},
}
INTERMEDIATE_FORMAT = "wav"   # every intermediate artifact is PCM WAV: no generation loss between operations

CHANNEL_LAYOUTS: Dict[str, int] = {"mono": 1, "stereo": 2, "5.1": 6, "7.1": 8}
SAMPLE_RATES = (8000, 11025, 16000, 22050, 24000, 32000, 44100, 48000, 88200, 96000)

MAX_DURATION = 24 * 3600.0
MAX_MIX_INPUTS = 8
MAX_CONCAT_INPUTS = 32
MAX_RANGES = 10000
MAX_OPERATIONS = 1000
MAX_WORDS = 100000           # FILLER_REMOVE word timings per operation (about 10 h of speech)
MAX_LEXICON_WORDS = 256
TRANSCRIPT_SCHEMA = "transcription-skill/transcript/0.1"   # the transcript document FILLER_REMOVE reads words from

# ---- parameter schemas: name -> {type, required, min, max, enum, description}
_NUM, _INT, _BOOL, _STR, _RANGES, _LEVELS, _STAGE = "number", "integer", "boolean", "string", "ranges", "levels", "stage"
_STARTS = "starts"
_DUCK, _WORDS, _TRANSCRIPT, _LEXICON, _VERSIONS, _STEMS = "duck", "words", "transcript", "lexicon", "loudness_versions", "stems"
_AUTOMIX_CHANNELS, _LANGUAGES = "automix_channels", "languages"

# AUTOMIX: per-input settings of a gain-sharing mix (pcm.py, ADR-29); every field has the neutral default
AUTOMIX_CHANNEL_FIELDS: Dict[str, Dict[str, Any]] = {
    "gain_db": {"type": _NUM, "min": -60.0, "max": 60.0, "default": 0.0, "description": "fixed gain added to the input's share (a pinned input: its whole gain)"},
    "weight_db": {"type": _NUM, "min": -30.0, "max": 30.0, "default": 0.0,
                  "description": "scales the input's measured level only: a negative weight gives a noisy input a smaller share (ignored when pinned)"},
    "pinned": {"type": _BOOL, "default": False, "description": "true: the input is not shared; it is mixed at gain_db throughout (e.g. a moderator's microphone that stays open)"},
}

# MIX_TRACKS.languages: one mix per language, written as one track each (ffmpeg-skill/audio --track, ADR-30)
MAX_LANGUAGES = 8
LANGUAGE_CODE_RE = re.compile(r"^[a-z]{3}$")          # ISO 639-2, as ffmpeg-skill --track-lang takes it
LANGUAGE_FIELDS: Dict[str, Dict[str, Any]] = {
    "language_id": {"type": _STR, "required": True, "description": "id of the language mix; it is referenced as op:<op_id>.<language_id>"},
    "language": {"type": _STR, "required": True, "pattern": LANGUAGE_CODE_RE.pattern, "description": "ISO 639-2 code written as the track's language tag (eng, jpn, ...)"},
    "title": {"type": _STR, "required": False, "max_length": 64, "description": "track name (omit: none)"},
    "inputs": {"type": "array", "required": True, "description": "indexes (>= 1) of the inputs only this language's mix has (an interpreter, a dub); "
                                                                 "inputs named by no language are the floor sound, in every language's mix"},
}
TRACK_SET_FORMATS = ("mkv", "mp4")    # the output formats that hold one audio track per language

# STEMS: the inputs of a mix grouped into stems written as separate files, each of the programme's length (input 0's
# duration, as MIX) and aligned to its first sample, so the stems summed are the mix (same levels, no ducking)
STEM_ROLES = ("dialogue", "music", "effects", "other")
MAX_STEMS = 8

# LOUDNESS_SET: delivery loudness profiles a version may name instead of stating its own target. International
# standards first; a regional profile is listed beside them and is only ever used when a version names it (there is
# no default profile and no default target). LKFS and LUFS are the same unit (ITU-R BS.1770).
LOUDNESS_PROFILES: Dict[str, Dict[str, Any]] = {
    "ebu_r128": {"target_lufs": -23.0, "true_peak_db": -1.0, "scope": "international", "description": "EBU R128 broadcast: -23 LUFS, -1 dBTP"},
    "atsc_a85": {"target_lufs": -24.0, "true_peak_db": -2.0, "scope": "international", "description": "ATSC A/85 broadcast: -24 LKFS, -2 dBTP"},
    "arib_tr_b32": {"target_lufs": -24.0, "true_peak_db": -1.0, "scope": "regional:JP", "description": "ARIB TR-B32 broadcast (Japan): -24 LKFS, -1 dBTP"},
}
MAX_LOUDNESS_VERSIONS = 8
# fields of one LOUDNESS_SET version (target_lufs / true_peak_db: exactly as NORMALIZE takes them)
LOUDNESS_VERSION_FIELDS: Dict[str, Dict[str, Any]] = {
    "version_id": {"type": _STR, "required": True, "description": "id of the version; the version is referenced as op:<op_id>.<version_id>"},
    "profile": {"type": _STR, "required": False, "enum": sorted(LOUDNESS_PROFILES), "description": "a delivery profile (sets target_lufs and true_peak_db); exactly one of profile / target_lufs + true_peak_db"},
    "target_lufs": {"type": _NUM, "required": False, "min": -70.0, "max": -5.0, "description": "stated integrated loudness target in LUFS (with true_peak_db; e.g. a streaming platform's own value)"},
    "true_peak_db": {"type": _NUM, "required": False, "min": -20.0, "max": 0.0, "description": "stated true-peak ceiling in dBTP (with target_lufs)"},
    "loudness_range_lu": {"type": _NUM, "required": False, "min": 1.0, "max": 50.0, "description": "loudness range target in LU (omit: ffmpeg-skill default 11)"},
    "sample_rate": {"type": _INT, "required": False, "enum": list(SAMPLE_RATES), "description": "output sample rate of this version (omit: keep the input's)"},
}

# MIX.duck: the bed input that ffmpeg-skill/audio --duck lowers under input 0 (a sidechain duck keyed by input 0).
# Ranges are the ones ffmpeg-skill audio.py checks before ffmpeg runs. Only
# amount_db is required; threshold / attack / release left out keep ffmpeg-skill's defaults (recorded in provenance
# through the observed command) and need an ffmpeg-skill whose contract declares them (ADR-19).
DUCK_FIELDS: Dict[str, Dict[str, Any]] = {
    "input": {"type": _INT, "required": True, "min": 1, "max": MAX_MIX_INPUTS - 1, "description": "index of the input that is ducked (a bed); input 0 is the key it ducks under"},
    "amount_db": {"type": _NUM, "required": True, "min": 0.0, "max": 60.0, "description": "how far the bed is lowered while input 0 is above the threshold, dB (ffmpeg-skill --duck-amount)"},
    "threshold_db": {"type": _NUM, "required": False, "min": -60.0, "max": 0.0, "description": "input 0 level in dBFS above which the bed ducks (--duck-threshold; omit: ffmpeg-skill's default)"},
    "attack_ms": {"type": _NUM, "required": False, "min": 0.01, "max": 2000.0, "description": "ms the bed takes to duck (--duck-attack; omit: ffmpeg-skill's default)"},
    "release_ms": {"type": _NUM, "required": False, "min": 0.01, "max": 9000.0, "description": "ms the bed takes to come back (--duck-release; omit: ffmpeg-skill's default)"},
}

# typed dynamics stages (ffmpeg-skill/audio --compress / --limit / --gate; each field is one documented option of
# acompressor / alimiter / agate, range-checked by ffmpeg-skill again before ffmpeg runs)
DYNAMICS_STAGES: Dict[str, Dict[str, Dict[str, Any]]] = {
    "compressor": {
        "threshold_db": {"type": _NUM, "min": -60.0, "max": 0.0, "description": "dBFS above which gain is reduced"},
        "ratio": {"type": _NUM, "min": 1.0, "max": 20.0, "description": "compression ratio"},
        "attack_ms": {"type": _NUM, "min": 0.01, "max": 2000.0, "description": "attack in ms"},
        "release_ms": {"type": _NUM, "min": 0.01, "max": 9000.0, "description": "release in ms"},
        "makeup_db": {"type": _NUM, "min": 0.0, "max": 36.0, "description": "make-up gain in dB"},
        "knee_db": {"type": _NUM, "min": 1.0, "max": 8.0, "description": "knee width in dB"},
    },
    "limiter": {
        "ceiling_db": {"type": _NUM, "min": -24.0, "max": 0.0, "description": "look-ahead limiter ceiling in dBFS"},
        "attack_ms": {"type": _NUM, "min": 0.1, "max": 80.0, "description": "attack in ms"},
        "release_ms": {"type": _NUM, "min": 1.0, "max": 8000.0, "description": "release in ms"},
    },
    "gate": {
        "threshold_db": {"type": _NUM, "min": -60.0, "max": 0.0, "description": "dBFS below which the gate closes"},
        "ratio": {"type": _NUM, "min": 1.0, "max": 9000.0, "description": "gate ratio"},
        "attack_ms": {"type": _NUM, "min": 0.01, "max": 9000.0, "description": "attack in ms"},
        "release_ms": {"type": _NUM, "min": 0.01, "max": 9000.0, "description": "release in ms"},
        "range_db": {"type": _NUM, "min": -90.0, "max": 0.0, "description": "attenuation when closed in dB"},
        "knee_db": {"type": _NUM, "min": 1.0, "max": 8.0, "description": "knee width in dB"},
    },
}

# operations whose single input is read directly by ffmpeg-skill/audio.py (TOOL_FOR in executor.py): these take
# audio_stream to pick which of a multi-track source's audio streams to process (ffmpeg-skill audio.py --audio-stream,
# since 0.9.1). TRIM / CUT / SILENCE_REMOVE (cut.py), NORMALIZE (loudness.py) and CONCAT (join.py) do not get it:
# those ffmpeg-skill tools deliberately have no --audio-stream flag (0.12.0 CHANGELOG: combining separate files is
# "a different problem shape"); MIX does not either, for the same reason (it folds multiple already-resolved inputs
# through --music, which only ever reads stream 0 of each bed file, not the flag's own --audio-stream semantics).
# VOICE_CLEANUP levels: the fixed speech chains of ffmpeg-skill/audio --voice (light | medium | strong; the bare flag
# of releases before 1.13 is the medium chain). Nothing in them is tunable through ffmpeg-skill, so nothing is here:
#   light   highpass 80 Hz -> acompressor (threshold -18 dB, ratio 2)
#   medium  highpass 80 Hz -> deesser -> afftdn (fixed noise floor -25 dB) -> acompressor (threshold -18 dB, ratio 3)
#   strong  medium -> harder deesser -> second acompressor (threshold -24 dB, ratio 4) -> alimiter at -1 dBFS
# The afftdn noise floor is fixed at -25 dB inside ffmpeg-skill (within afftdn's valid nf range -80..-20), so this
# operation can never produce the out-of-range nf that a --denoise-strength below 20 would (ADR-16).
VOICE_LEVELS = ("light", "medium", "strong")

# NOISE_REDUCTION.strength_db: ffmpeg-skill audio.py passes --denoise-strength S to afftdn as nf=-S, and afftdn only
# accepts a noise floor of -80..-20 dB (FFmpeg 6.1 refuses nf=-15, docs/ffmpeg-skill.md). ffmpeg-skill itself accepts
# 10..60, so 10 <= S < 20 used to pass validation and fail at run time with TOOL_ERROR; the floor is 20 here (ADR-17).
NOISE_REDUCTION_STRENGTH_DB = (20.0, 60.0)

AUDIO_STREAM_PARAM: Dict[str, Any] = {"type": _INT, "required": False, "min": 0, "default": 0,
                                       "description": "0-based index of the input's audio stream to process (ffmpeg-skill audio.py --audio-stream; "
                                                       "probe lists a source's streams under audio_streams); ffmpeg-skill refuses an index the input does not have"}

# MATCH_REFERENCE (ADR-33): the band grids ffmpeg-skill/loudness --bands measures in, and where the output's loudness comes from
MATCH_GRIDS = ("octave", "third_octave")
MATCH_LOUDNESS_TARGETS = ("reference", "stated")

# MIX_AT `starts`: the second each input's sound begins on the mix's timeline (a cue sheet's cue times: an effect placed at a
# moment of the programme), ADR-32. A new operation beside MIX / MIX_TRACKS, whose contract entries stay as they are.
MAX_START_SECONDS = 86400.0
STARTS_PARAM: Dict[str, Any] = {"type": _STARTS, "required": False, "min": 0.0, "max": MAX_START_SECONDS,
    "description": "per-input start time in seconds on the mix's timeline, aligned with inputs (0: the input is not shifted). An input "
                   "with a start above 0 is written as 16-bit PCM and shifted by round(start x its sample rate) samples of silence in this process (pcm.delay); "
                   "input 0 (the programme, which sets the duration) must start at 0, and a started input must begin before the programme ends. "
                   "To skip the first seconds of an effect (a cue sheet's file_offset), TRIM it first"}

OPERATION_TYPES: Dict[str, Dict[str, Any]] = {
    "GAIN": {"description": "Apply a fixed gain in dB", "inputs": (1, 1), "parameters": {
        "gain_db": {"type": _NUM, "required": True, "min": -60.0, "max": 60.0, "description": "gain in dB (negative attenuates)"},
        "audio_stream": AUDIO_STREAM_PARAM}},
    "TRIM": {"description": "Keep one source time range [start, end)", "inputs": (1, 1), "parameters": {
        "start": {"type": _NUM, "required": True, "min": 0.0, "max": MAX_DURATION, "description": "source time in seconds"},
        "end": {"type": _NUM, "required": True, "min": 0.0, "max": MAX_DURATION, "description": "source time in seconds, > start"}}},
    "CUT": {"description": "Remove explicit source time ranges; the remainder is joined in order", "inputs": (1, 1), "parameters": {
        "remove": {"type": _RANGES, "required": True, "description": "ranges to remove, sorted, non-overlapping"}}},
    "SILENCE_REMOVE": {"description": "Remove explicit silence ranges (decided by the caller) with margin and minimum duration rules", "inputs": (1, 1), "parameters": {
        "ranges": {"type": _RANGES, "required": True, "description": "silence ranges to remove, sorted, non-overlapping (as observed by the caller, e.g. media-analysis-skill)"},
        "margin": {"type": _NUM, "required": False, "min": 0.0, "max": 10.0, "default": 0.0, "description": "seconds of the range kept on each side (the removed part shrinks by margin at both ends)"},
        "min_duration": {"type": _NUM, "required": False, "min": 0.0, "max": MAX_DURATION, "default": 0.0, "description": "ranges shorter than this (after margin) are not removed"},
        "threshold_db": {"type": _NUM, "required": False, "min": -120.0, "max": 0.0, "description": "threshold the caller used to find the ranges; recorded in provenance, not applied"}}},
    "FADE_IN": {"description": "Linear fade in from the start", "inputs": (1, 1), "parameters": {
        "duration": {"type": _NUM, "required": True, "min": 0.001, "max": 3600.0, "description": "seconds"},
        "audio_stream": AUDIO_STREAM_PARAM}},
    "FADE_OUT": {"description": "Linear fade out to the end", "inputs": (1, 1), "parameters": {
        "duration": {"type": _NUM, "required": True, "min": 0.001, "max": 3600.0, "description": "seconds"},
        "audio_stream": AUDIO_STREAM_PARAM}},
    "NORMALIZE": {"description": "Two-pass EBU R128 loudness normalisation (ffmpeg loudnorm, linear mode)", "inputs": (1, 1), "parameters": {
        "target_lufs": {"type": _NUM, "required": True, "min": -70.0, "max": -5.0, "description": "integrated loudness target in LUFS; no default, the caller / profile decides"},
        "true_peak_db": {"type": _NUM, "required": True, "min": -20.0, "max": 0.0, "description": "true-peak ceiling in dBTP; no default"},
        "loudness_range_lu": {"type": _NUM, "required": False, "min": 1.0, "max": 50.0, "description": "loudness range target in LU (omit: ffmpeg-skill default 11)"},
        "tolerance_lufs": {"type": _NUM, "required": False, "min": 0.0, "max": 10.0, "description": "verification: measured integrated loudness must be within this of target_lufs, else VALIDATION_ERROR (omit: measure and report only)"},
        "sample_rate": {"type": _INT, "required": False, "enum": list(SAMPLE_RATES), "description": "output sample rate (omit: keep the input's)"},
        "profile": {"type": _STR, "required": False, "max_length": 64, "description": "label of the loudness profile the caller applied; recorded in provenance only"}}},
    "MIX": {"description": "Sum 2..8 inputs; output duration follows the first input (ffmpeg-skill amix duration=first); optionally one bed ducked under input 0", "inputs": (2, MAX_MIX_INPUTS), "parameters": {
        "levels": {"type": _LEVELS, "required": False, "description": "per-input {gain_db, mute}, aligned with inputs (omit: 0 dB, unmuted)"},
        "duck": {"type": _DUCK, "required": False,
                 "description": "sidechain ducking (ffmpeg-skill/audio --duck): the input named by duck.input is lowered by amount_db while input 0 is above the threshold; "
                                "every other input is mixed un-ducked. Input 0 and the ducked input must be unmuted. Needs an ffmpeg-skill whose contract declares --duck "
                                "(and --duck-threshold / --duck-attack / --duck-release when those are given); otherwise refused with TOOL_ERROR before a tool runs"}}},
    "MIX_TRACKS": {"description": "MIX (the same fold, levels and duration: input 0's) with a pan per input and an optional set of language mixes written as one "
                                  "language-tagged track each (e.g. the floor sound under each interpreter); no duck", "inputs": (2, MAX_MIX_INPUTS), "parameters": {
        "levels": {"type": _LEVELS, "required": False, "description": "per-input {gain_db, mute, pan?}, aligned with inputs (omit: 0 dB, unmuted, no pan). "
                                                                   "pan -1 (left) .. 1 (right), constant power (0: -3.01 dB per side), on a 1-channel input only; "
                                                                   "with any pan the mix is stereo and every other 1-channel input is centred"},
        "languages": {"type": _LANGUAGES, "required": False,
                      "description": f"1..{MAX_LANGUAGES} language mixes [{{language_id, language, title?, inputs}}]: each is the floor (input 0 and every input no "
                                     "language names) plus that language's inputs, at the same levels and pans; referenced as op:<op_id>.<language_id>. The "
                                     "operation itself is then a track set: an output referencing it is written as one audio track per language, named and tagged "
                                     "with its language (format mkv: PCM, mp4: AAC; ffmpeg-skill/audio --track). Without languages the operation is one mix"}}},
    "MIX_AT": {"description": "MIX (the same fold, levels and duration: input 0's) with each input placed at a start time on the programme's timeline, e.g. the effects "
                              "of a sound-design sfx-cues cue sheet at their cue times; optional pan per input as MIX_TRACKS; no duck, no languages", "inputs": (2, MAX_MIX_INPUTS), "parameters": {
        "levels": {"type": _LEVELS, "required": False, "description": "per-input {gain_db, mute, pan?}, aligned with inputs (omit: 0 dB, unmuted, no pan), as MIX_TRACKS (a cue's gain_db is its input's gain_db)"},
        "starts": dict(STARTS_PARAM, required=True)}},
    "AUTOMIX": {"description": "Gain-sharing automatic mix of 2..8 microphone inputs (one person each): every shared input's gain follows its share of the total level, "
                               "so the shared gains always sum to 0 dB (power) and the noise of the mix stays that of one open input; the inputs not carrying the "
                               "sound are as far down as their level is below the one that is. Mono output, input 0's duration; every input must share one sample rate. "
                               "Computed in this process on 16-bit PCM (ffmpeg-skill has no gain envelope)", "inputs": (2, MAX_MIX_INPUTS), "parameters": {
        "window_ms": {"type": _NUM, "required": True, "min": 1.0, "max": 1000.0, "description": "time constant of the level measurement in ms (no default)"},
        "max_gain_rate_db_per_s": {"type": _NUM, "required": True, "min": 10.0, "max": 10000.0,
                                   "description": "no input's gain changes faster than this, dB per second (no default); reported as measured"},
        "channels": {"type": _AUTOMIX_CHANNELS, "required": False, "description": "per-input {gain_db?, weight_db?, pinned?}, aligned with inputs (omit: 0 dB, weight 0, shared); "
                                                                                 "at least one input must be shared"},
        "hold_below_dbfs": {"type": _NUM, "required": False, "min": -100.0, "max": 0.0,
                            "description": "while every shared input's level is below this, the gains hold: the last open input stays open through a pause "
                                           "(omit: the shares follow the inputs' own noise)"}}},
    "MONO": {"description": "Down-mix to one channel (stereo input: 0.5*L + 0.5*R)", "inputs": (1, 1), "parameters": {"audio_stream": AUDIO_STREAM_PARAM}},
    "STEREO": {"description": "Force two channels (mono is duplicated to both sides)", "inputs": (1, 1), "parameters": {"audio_stream": AUDIO_STREAM_PARAM}},
    "DOWNMIX": {"description": "Down-mix 5.1 / 7.1 to stereo with standard centre / LFE / surround weights", "inputs": (1, 1), "parameters": {"audio_stream": AUDIO_STREAM_PARAM}},
    "NOISE_REDUCTION": {"description": "FFT noise reduction (ffmpeg afftdn, adaptive noise tracking)", "inputs": (1, 1), "parameters": {
        "mode": {"type": _STR, "required": True, "enum": ["fft"], "description": "only 'fft' (afftdn) is implemented"},
        "strength_db": {"type": _NUM, "required": True, "min": NOISE_REDUCTION_STRENGTH_DB[0], "max": NOISE_REDUCTION_STRENGTH_DB[1],
                        "description": "noise floor to remove in dB (afftdn nf=-strength_db; afftdn accepts only -80..-20, hence 20..60)"},
        "audio_stream": AUDIO_STREAM_PARAM}},
    "DYNAMICS": {"description": "Typed dynamics: gate -> compressor -> limiter (fixed order); at least one stage", "inputs": (1, 1), "parameters": {
        "compressor": {"type": _STAGE, "required": False, "stage": "compressor", "description": "acompressor parameters (omitted fields keep ffmpeg's defaults, recorded by ffmpeg-skill)"},
        "limiter": {"type": _STAGE, "required": False, "stage": "limiter", "description": "alimiter parameters"},
        "gate": {"type": _STAGE, "required": False, "stage": "gate", "description": "agate parameters"},
        "audio_stream": AUDIO_STREAM_PARAM}},
    "VOICE_CLEANUP": {"description": "Speech clean-up preset (ffmpeg-skill/audio --voice): a fixed filter chain per level, nothing tuned here", "inputs": (1, 1), "parameters": {
        "level": {"type": _STR, "required": True, "enum": list(VOICE_LEVELS),
                  "description": "light = highpass 80 Hz + gentle compression; medium = highpass, de-esser, FFT denoise (fixed -25 dB floor), compression; "
                                 "strong = medium + harder de-esser, second compressor, limiter at -1 dBFS. No default: the caller decides. "
                                 "light / strong need an ffmpeg-skill whose contract declares the --voice levels (older releases: medium only, "
                                 "anything else is refused with TOOL_ERROR before a tool runs)"},
        "audio_stream": AUDIO_STREAM_PARAM}},
    "FILLER_REMOVE": {"description": "Remove filler words at caller-supplied word timings (e.g. a transcript's word timestamps) matched against a caller-chosen lexicon; "
                                     "the remainder is joined in order, sample-accurate. No speech recognition happens here", "inputs": (1, 1), "parameters": {
        "words": {"type": _WORDS, "required": False, "description": "word timings on the input's timeline: [{start, end, text, confidence?}] (seconds); exactly one of words / transcript"},
        "transcript": {"type": _TRANSCRIPT, "required": False,
                       "description": f"a {TRANSCRIPT_SCHEMA} document; the words of its segments are used. A segment whose words are null (no word timestamps) is "
                                      "refused (INVALID_REQUEST, reason word_timestamps_missing): pass words instead to accept partial coverage"},
        "lexicon": {"type": _LEXICON, "required": True,
                    "description": f"which tokens are fillers: {{presets?: {sorted(LEXICON_PRESETS)}, words?: [str], keep?: [str]}}; presets + words - keep, non-empty. "
                                   "No default: the caller chooses. Matching is exact on normalised text (NFKC, case-folded, punctuation dropped, long-vowel marks unified); "
                                   "a run of up to 3 touching tokens counts as one word"},
        "pad": {"type": _NUM, "required": False, "min": 0.0, "max": 0.5, "default": 0.0, "description": "seconds added to each side of a removed filler, never into a neighbouring word"},
        "merge_gap": {"type": _NUM, "required": False, "min": 0.0, "max": 2.0, "default": 0.0,
                      "description": "consecutive fillers with no other word between them and at most this many seconds apart are removed as one range (the gap goes too)"},
        "declick_ms": {"type": _NUM, "required": False, "min": 0.0, "max": 200.0,
                       "description": "fade in ms on each side of every join (ffmpeg-skill/cut --declick-ms; 0 = butt joins). Omit: ffmpeg-skill's own behaviour. "
                                      "A value above 0 needs an ffmpeg-skill whose contract declares --declick-ms (otherwise TOOL_ERROR before a tool runs)"}}},
    "LOUDNESS_SET": {"description": "One master into several delivery loudness versions in one run: each version is a two-pass loudnorm (true-peak ceiling) of the same input, "
                                    "re-measured and refused unless within tolerance_lufs of its target and at or under its true-peak ceiling; each delivered output is measured again. "
                                    "A version is referenced as op:<op_id>.<version_id> (the set itself is not an artifact)", "inputs": (1, 1), "parameters": {
        "versions": {"type": _VERSIONS, "required": True, "description": f"1..{MAX_LOUDNESS_VERSIONS} versions: {{version_id, profile | target_lufs + true_peak_db, loudness_range_lu?, sample_rate?}}; "
                                                                      f"profiles {sorted(LOUDNESS_PROFILES)} (none is a default)"},
        "tolerance_lufs": {"type": _NUM, "required": True, "min": 0.0, "max": 10.0, "description": "every version's measured integrated loudness must be within this of its target (LU), else VALIDATION_ERROR"}}},
    "STEMS": {"description": "Write the inputs of a mix as separate stem files (e.g. dialogue, music, effects), each the programme's length (input 0's duration, as MIX) "
                             "and aligned to its first sample; every input belongs to exactly one stem, so the stems summed equal a MIX of the same inputs and levels. "
                             "A stem is referenced as op:<op_id>.<stem_id> (the set itself is not an artifact)", "inputs": (2, MAX_MIX_INPUTS), "parameters": {
        "stems": {"type": _STEMS, "required": True, "description": f"1..{MAX_STEMS} stems: {{stem_id, inputs: [input index], role?: {list(STEM_ROLES)}}}; every input index in exactly one stem"},
        "levels": {"type": _LEVELS, "required": False, "description": "per-input {gain_db}, aligned with inputs, as the MIX they sum to (omit: 0 dB); mute is not accepted (a muted input belongs to no stem: leave it out of the inputs)"}}},
    "CONCAT": {"description": "Concatenate 2..32 inputs in order (ffmpeg concat), optional equal-power crossfade", "inputs": (2, MAX_CONCAT_INPUTS), "parameters": {
        "crossfade": {"type": _NUM, "required": False, "min": 0.0, "max": 30.0, "default": 0.0, "description": "seconds of acrossfade between clips (0 = butt join)"},
        "sample_rate": {"type": _INT, "required": False, "enum": list(SAMPLE_RATES), "description": "output sample rate (omit: the first input's)"},
        "channels": {"type": _INT, "required": False, "enum": [1, 2, 6, 8], "description": "output channel count (omit: the widest input)"}}},
    "MATCH_REFERENCE": {"description": "Master input 0 (the target) to input 1 (a reference track the caller supplies): both are measured the same way (integrated loudness, "
                                       "loudness range, true peak, the average level per fixed band, stereo width; ffmpeg-skill/loudness --measure-only --bands "
                                       "--stereo-width), then a smooth EQ curve limited to max_band_gain_db per band (ffmpeg-skill/audio --eq-file), a gain to the "
                                       "reference's loudness or to a stated target and, only when that gain would pass the limit, a true-peak limiter "
                                       "(ffmpeg-skill/audio --gain --limit --limit-mode true-peak); the output is measured again. The output is input 0's timeline; "
                                       "the reference only lends its numbers. A clipped reference (true peak at or above 0 dBTP) is reported and its peak is never "
                                       "copied: the output stays at or under true_peak_db", "inputs": (2, 2), "parameters": {
        "grid": {"type": _STR, "required": True, "enum": list(MATCH_GRIDS), "description": "the fixed bands both files are measured in and the curve is built on (no default)"},
        "max_band_gain_db": {"type": _NUM, "required": True, "min": 0.0, "max": 24.0,
                             "description": "no band of the EQ curve is boosted or cut by more than this, dB (clamped, reported per band; no default)"},
        "loudness_target": {"type": _STR, "required": True, "enum": list(MATCH_LOUDNESS_TARGETS),
                            "description": "reference: the output's integrated loudness is the reference's; stated: it is target_lufs (a delivery target). No default"},
        "target_lufs": {"type": _NUM, "required": False, "min": -70.0, "max": -5.0, "description": "integrated loudness of the output in LUFS; with loudness_target stated only"},
        "true_peak_db": {"type": _NUM, "required": True, "min": -20.0, "max": 0.0,
                         "description": "the output's true peak never exceeds this, dBTP (measured, no slack); a limiter runs only when the gain would pass it. No default"},
        "tolerance_lufs": {"type": _NUM, "required": True, "min": 0.0, "max": 10.0,
                           "description": "the output's measured integrated loudness must be within this of the level target (LU), else VALIDATION_ERROR"}}},
}

# declared, not implemented: ffmpeg-skill's public contract has no tool for them (docs/ffmpeg-skill.md)
UNSUPPORTED_OPERATIONS: Dict[str, str] = {
    "CHANNEL_MAP": "ffmpeg-skill exposes no typed channel mapping (only --mono / --stereo / --downmix, provided as MONO / STEREO / DOWNMIX)",
    "RESAMPLE": "ffmpeg-skill/audio has no sample-rate flag; only loudness --sample-rate and join --sample-rate exist (provided as NORMALIZE.sample_rate and CONCAT.sample_rate)",
    "FORMAT_CONVERT": "format conversion is an AudioOutput property (outputs[].format), not an operation",
}


@dataclass
class TimeRange:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    def to_dict(self) -> Dict[str, float]:
        return {"start": self.start, "end": self.end}


@dataclass
class AudioSource:
    source_id: str
    path: str


@dataclass
class AudioTrack:
    track_id: str
    source_id: str
    label: Optional[str] = None
    channel_layout: Optional[str] = None      # expected layout; verified against the probed input at execution
    range: Optional[TimeRange] = None         # source range kept (implicit TRIM)
    gain_db: float = 0.0                      # implicit GAIN


@dataclass
class AudioOperation:
    op_id: str
    type: str
    inputs: List[str]
    parameters: Dict[str, Any] = field(default_factory=dict)
    implicit: bool = False                    # derived from a track's range / gain_db


@dataclass
class AudioOutput:
    output_id: str
    operation: str                            # ref "op:<id>" or "track:<id>"
    path: str
    format: str
    overwrite: bool = False
    expect: Dict[str, Any] = field(default_factory=dict)


@dataclass
class AudioProject:
    project_id: str
    sources: List[AudioSource]
    tracks: List[AudioTrack]
    operations: List[AudioOperation]
    outputs: List[AudioOutput]

    def source(self, source_id: str) -> AudioSource:
        return next(s for s in self.sources if s.source_id == source_id)

    def track(self, track_id: str) -> AudioTrack:
        return next(t for t in self.tracks if t.track_id == track_id)


@dataclass
class AudioRequest:
    project: AudioProject
    options: Dict[str, Any]


# ---- validation helpers
def _reject_forbidden(obj: Any, where: str) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if not isinstance(k, str):
                raise AudioError("INVALID_REQUEST", f"{where}: object keys must be strings")
            if k.lower() in FORBIDDEN_KEYS:
                raise AudioError("INVALID_REQUEST", f"{where}: field {k!r} is not accepted (this skill never takes commands, argv, filters or executables)",
                                 {"field": k, "reason": "forbidden_field"})
            _reject_forbidden(v, f"{where}.{k}")
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _reject_forbidden(v, f"{where}[{i}]")


def _obj(value: Any, where: str, allowed: Tuple[str, ...], required: Tuple[str, ...]) -> Dict[str, Any]:
    if not isinstance(value, dict):
        raise AudioError("INVALID_REQUEST", f"{where} must be an object", {"field": where})
    unknown = sorted(k for k in value if k not in allowed)
    if unknown:
        raise AudioError("INVALID_REQUEST", f"{where}: unknown field(s) {unknown}", {"field": where, "unknown": unknown, "allowed": list(allowed)})
    missing = [k for k in required if k not in value]
    if missing:
        raise AudioError("INVALID_REQUEST", f"{where}: missing required field(s) {missing}", {"field": where, "missing": missing})
    return value


def _id(value: Any, where: str) -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise AudioError("INVALID_REQUEST", f"{where} must match {ID_RE.pattern}", {"field": where})
    return value


def _number(value: Any, where: str, lo: Optional[float] = None, hi: Optional[float] = None, integer: bool = False) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise AudioError("INVALID_REQUEST", f"{where} must be a number", {"field": where})
    if isinstance(value, float) and not math.isfinite(value):
        raise AudioError("INVALID_REQUEST", f"{where} must be finite", {"field": where})
    if integer and (isinstance(value, float) and not value.is_integer()):
        raise AudioError("INVALID_REQUEST", f"{where} must be an integer", {"field": where})
    if lo is not None and value < lo or hi is not None and value > hi:
        raise AudioError("INVALID_REQUEST", f"{where} must be within [{lo}, {hi}], got {value}", {"field": where, "min": lo, "max": hi})
    return float(value)


def _time_range(value: Any, where: str) -> TimeRange:
    d = _obj(value, where, ("start", "end"), ("start", "end"))
    start = _number(d["start"], f"{where}.start", 0.0, MAX_DURATION)
    end = _number(d["end"], f"{where}.end", 0.0, MAX_DURATION)
    if end <= start:
        raise AudioError("INVALID_TIME_RANGE", f"{where}: end ({end}) must be greater than start ({start})", {"field": where, "start": start, "end": end})
    return TimeRange(start, end)


def _ranges(value: Any, where: str) -> List[TimeRange]:
    if not isinstance(value, list) or not value:
        raise AudioError("INVALID_REQUEST", f"{where} must be a non-empty array of {{start, end}}", {"field": where})
    if len(value) > MAX_RANGES:
        raise AudioError("INVALID_REQUEST", f"{where}: too many ranges (max {MAX_RANGES})", {"field": where})
    out = [_time_range(r, f"{where}[{i}]") for i, r in enumerate(value)]
    for a, b in zip(out, out[1:]):
        if b.start < a.end:
            raise AudioError("INVALID_TIME_RANGE", f"{where}: ranges must be sorted and non-overlapping ({a.to_dict()} then {b.to_dict()})", {"field": where})
    return out


def _levels(value: Any, where: str, n_inputs: int, allow_pan: bool = False) -> List[Dict[str, Any]]:
    if not isinstance(value, list) or len(value) != n_inputs:
        raise AudioError("INVALID_REQUEST", f"{where} must be an array with one entry per input ({n_inputs})", {"field": where})
    out = []
    for i, lv in enumerate(value):
        d = _obj(lv, f"{where}[{i}]", ("gain_db", "mute", "pan") if allow_pan else ("gain_db", "mute"), ())
        gain = _number(d.get("gain_db", 0.0), f"{where}[{i}].gain_db", -60.0, 60.0)
        mute = d.get("mute", False)
        if not isinstance(mute, bool):
            raise AudioError("INVALID_REQUEST", f"{where}[{i}].mute must be a boolean", {"field": where})
        e: Dict[str, Any] = {"gain_db": gain, "mute": mute}
        if "pan" in d:
            e["pan"] = _number(d["pan"], f"{where}[{i}].pan", -1.0, 1.0)
        out.append(e)
    return out


def _starts(value: Any, where: str, n_inputs: int) -> List[float]:
    if not isinstance(value, list) or len(value) != n_inputs:
        raise AudioError("INVALID_REQUEST", f"{where} must be an array with one start time (seconds) per input ({n_inputs})", {"field": where})
    out = [_number(v, f"{where}[{i}]", 0.0, MAX_START_SECONDS) for i, v in enumerate(value)]
    if out[0] != 0.0:
        raise AudioError("INVALID_TIME_RANGE", f"{where}[0] must be 0: input 0 is the programme (it sets the mix's duration)", {"field": f"{where}[0]", "start": out[0]})
    return out


def _automix_channels(value: Any, where: str, n_inputs: int) -> List[Dict[str, Any]]:
    if not isinstance(value, list) or len(value) != n_inputs:
        raise AudioError("INVALID_REQUEST", f"{where} must be an array with one entry per input ({n_inputs})", {"field": where})
    out = []
    for i, c in enumerate(value):
        d = _obj(c, f"{where}[{i}]", tuple(AUTOMIX_CHANNEL_FIELDS), ())
        e: Dict[str, Any] = {}
        for k, spec in AUTOMIX_CHANNEL_FIELDS.items():
            v = d.get(k, spec["default"])
            if spec["type"] == _BOOL:
                if not isinstance(v, bool):
                    raise AudioError("INVALID_REQUEST", f"{where}[{i}].{k} must be a boolean", {"field": f"{where}[{i}].{k}"})
                e[k] = v
            else:
                e[k] = _number(v, f"{where}[{i}].{k}", spec["min"], spec["max"])
        out.append(e)
    if all(c["pinned"] for c in out):
        raise AudioError("INVALID_REQUEST", f"{where}: every input is pinned; at least one must be shared", {"field": where})
    return out


def _languages(value: Any, where: str, n_inputs: int) -> List[Dict[str, Any]]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_LANGUAGES:
        raise AudioError("INVALID_REQUEST", f"{where} must be an array of 1..{MAX_LANGUAGES} languages", {"field": where})
    out: List[Dict[str, Any]] = []
    seen: Dict[int, str] = {}
    for i, lang in enumerate(value):
        w = f"{where}[{i}]"
        d = _obj(lang, w, tuple(LANGUAGE_FIELDS), tuple(k for k, v in LANGUAGE_FIELDS.items() if v["required"]))
        lid = _id(d["language_id"], f"{w}.language_id")
        if any(x["language_id"] == lid for x in out):
            raise AudioError("INVALID_REQUEST", f"{w}.language_id {lid!r} is used twice", {"field": w})
        code = d["language"]
        if not isinstance(code, str) or not LANGUAGE_CODE_RE.match(code):
            raise AudioError("INVALID_REQUEST", f"{w}.language must be an ISO 639-2 code (three lowercase letters, e.g. eng, jpn)", {"field": f"{w}.language"})
        e: Dict[str, Any] = {"language_id": lid, "language": code}
        if "title" in d:
            title = _printable(d["title"], f"{w}.title", 64)
            if not title.strip():
                raise AudioError("INVALID_REQUEST", f"{w}.title must not be blank", {"field": f"{w}.title"})
            e["title"] = title
        idx = d["inputs"]
        if not isinstance(idx, list) or not idx:
            raise AudioError("INVALID_REQUEST", f"{w}.inputs must be a non-empty array of input indexes", {"field": f"{w}.inputs"})
        members = []
        for j, k in enumerate(idx):
            k = int(_number(k, f"{w}.inputs[{j}]", 1, n_inputs - 1, integer=True))
            if k in seen:
                raise AudioError("INVALID_REQUEST", f"{w}.inputs: input {k} already belongs to language {seen[k]!r} (an input is in at most one language)",
                                 {"field": f"{w}.inputs", "input": k})
            seen[k] = lid
            members.append(k)
        e["inputs"] = members
        out.append(e)
    return out


def language_members(params: Dict[str, Any], n_inputs: int, language: Dict[str, Any]) -> List[int]:
    """Input indexes of one language's mix: the floor (input 0 and every input no language names), then its own."""
    named = {k for lang in params["languages"] for k in lang["inputs"]}
    return [k for k in range(n_inputs) if k not in named] + list(language["inputs"])


def _duck(value: Any, where: str, n_inputs: int) -> Dict[str, Any]:
    d = _obj(value, where, tuple(DUCK_FIELDS), tuple(k for k, v in DUCK_FIELDS.items() if v["required"]))
    out: Dict[str, Any] = {}
    for k, spec in DUCK_FIELDS.items():
        if k in d:
            out[k] = _number(d[k], f"{where}.{k}", spec["min"], spec["max"], integer=spec["type"] == _INT)
    out["input"] = int(out["input"])
    if out["input"] >= n_inputs:
        raise AudioError("INVALID_REQUEST", f"{where}.input must name one of inputs 1..{n_inputs - 1} (input 0 is the key the bed ducks under)",
                         {"field": f"{where}.input", "min": 1, "max": n_inputs - 1})
    return out


def _printable(value: Any, where: str, max_length: int = 128) -> str:
    if not isinstance(value, str) or len(value) > max_length or any(ord(c) < 32 for c in value):
        raise AudioError("INVALID_REQUEST", f"{where} must be a printable string of at most {max_length} characters", {"field": where})
    return value


def _word(value: Any, where: str) -> Dict[str, Any]:
    if isinstance(value, dict) and ("start" not in value or "end" not in value or value.get("start") is None or value.get("end") is None):
        raise AudioError("INVALID_REQUEST", f"{where} has no start / end time: FILLER_REMOVE cuts only at word timestamps the caller supplies",
                         {"field": where, "reason": "word_timestamps_missing"})
    d = _obj(value, where, ("start", "end", "text", "confidence"), ("start", "end", "text"))
    r = _time_range({"start": d["start"], "end": d["end"]}, where)
    out: Dict[str, Any] = {"start": r.start, "end": r.end, "text": _printable(d["text"], f"{where}.text")}
    if d.get("confidence") is not None:
        out["confidence"] = _number(d["confidence"], f"{where}.confidence", 0.0, 1.0)
    return out


def _words(value: Any, where: str) -> List[Dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise AudioError("INVALID_REQUEST", f"{where} must be a non-empty array of {{start, end, text}}", {"field": where, "reason": "word_timestamps_missing"})
    if len(value) > MAX_WORDS:
        raise AudioError("INVALID_REQUEST", f"{where}: too many words (max {MAX_WORDS})", {"field": where})
    words = [_word(w, f"{where}[{i}]") for i, w in enumerate(value)]
    return sorted(words, key=lambda w: (w["start"], w["end"]))


def _transcript_words(value: Any, where: str) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """Words of a transcription-skill transcript document, and a reference to it for provenance. Only `schema`,
    `segments[].words` (and the identifying `id` / `asset_id` / `language`) are read: the document is another
    skill's, validated by that skill; here it must only carry word timestamps."""
    if not isinstance(value, dict):
        raise AudioError("INVALID_REQUEST", f"{where} must be a {TRANSCRIPT_SCHEMA} object", {"field": where})
    if value.get("schema") != TRANSCRIPT_SCHEMA:
        raise AudioError("INVALID_REQUEST", f"{where}.schema must be {TRANSCRIPT_SCHEMA!r}, got {value.get('schema')!r}", {"field": f"{where}.schema"})
    segments = value.get("segments")
    if not isinstance(segments, list):
        raise AudioError("INVALID_REQUEST", f"{where}.segments must be an array", {"field": f"{where}.segments"})
    raw: List[Any] = []
    untimed: List[str] = []
    for i, seg in enumerate(segments):
        if not isinstance(seg, dict):
            raise AudioError("INVALID_REQUEST", f"{where}.segments[{i}] must be an object", {"field": f"{where}.segments[{i}]"})
        w = seg.get("words")
        if w is None:
            untimed.append(str(seg.get("id") or i))
            continue
        if not isinstance(w, list):
            raise AudioError("INVALID_REQUEST", f"{where}.segments[{i}].words must be an array or null", {"field": f"{where}.segments[{i}].words"})
        raw.extend(w)
    if untimed:
        raise AudioError("INVALID_REQUEST", f"{where}: {len(untimed)} segment(s) carry no word timestamps ({', '.join(untimed[:5])}{'...' if len(untimed) > 5 else ''}); "
                         "FILLER_REMOVE cuts only at supplied word times (transcribe with word timestamps, or pass words for the segments that have them)",
                         {"field": f"{where}.segments", "reason": "word_timestamps_missing", "segments": untimed[:50]})
    if not raw:
        raise AudioError("INVALID_REQUEST", f"{where} contains no words", {"field": where, "reason": "word_timestamps_missing"})
    words = _words([{k: v for k, v in w.items() if k in ("start", "end", "text", "confidence")} if isinstance(w, dict) else w for w in raw], f"{where}.segments[].words")
    ref = {k: value[k] for k in ("id", "asset_id", "language") if isinstance(value.get(k), str) and len(value[k]) <= 128}
    ref["schema"] = TRANSCRIPT_SCHEMA
    return words, ref


def _lexicon(value: Any, where: str) -> Dict[str, Any]:
    d = _obj(value, where, ("presets", "words", "keep"), ())
    out: Dict[str, Any] = {}
    for key in ("presets", "words", "keep"):
        v = d.get(key, [])
        if not isinstance(v, list) or len(v) > MAX_LEXICON_WORDS:
            raise AudioError("INVALID_REQUEST", f"{where}.{key} must be an array of at most {MAX_LEXICON_WORDS} strings", {"field": f"{where}.{key}"})
        items = [_printable(x, f"{where}.{key}[{i}]", 64) for i, x in enumerate(v)]
        if key == "presets":
            bad = [x for x in items if x not in LEXICON_PRESETS]
            if bad:
                raise AudioError("INVALID_REQUEST", f"{where}.presets: unknown preset(s) {bad}; available: {sorted(LEXICON_PRESETS)}", {"field": f"{where}.presets", "available": sorted(LEXICON_PRESETS)})
        out[key] = sorted(set(items))
    if not effective_lexicon(out["presets"], out["words"], out["keep"]):
        raise AudioError("INVALID_REQUEST", f"{where}: the lexicon is empty (choose presets and / or words; there is no default)", {"field": where})
    return out


def _loudness_versions(value: Any, where: str) -> List[Dict[str, Any]]:
    """LOUDNESS_SET.versions -> [{version_id, target_lufs, true_peak_db, profile?, loudness_range_lu?, sample_rate?}].
    A profile is resolved here to its numbers (recorded with the profile name); a stated target needs both numbers."""
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_LOUDNESS_VERSIONS:
        raise AudioError("INVALID_REQUEST", f"{where} must be an array of 1..{MAX_LOUDNESS_VERSIONS} versions", {"field": where})
    out: List[Dict[str, Any]] = []
    for i, v in enumerate(value):
        w = f"{where}[{i}]"
        d = _obj(v, w, tuple(LOUDNESS_VERSION_FIELDS), ("version_id",))
        vid = _id(d["version_id"], f"{w}.version_id")
        if any(x["version_id"] == vid for x in out):
            raise AudioError("DEPENDENCY_ERROR", f"{w}: duplicate version_id {vid!r}", {"field": w})
        ver: Dict[str, Any] = {"version_id": vid}
        if "profile" in d:
            if "target_lufs" in d or "true_peak_db" in d:
                raise AudioError("INVALID_REQUEST", f"{w}: give either profile or target_lufs + true_peak_db, not both", {"field": w, "reason": "ambiguous_target"})
            prof = d["profile"]
            if not isinstance(prof, str) or prof not in LOUDNESS_PROFILES:
                raise AudioError("INVALID_REQUEST", f"{w}.profile must be one of {sorted(LOUDNESS_PROFILES)}", {"field": f"{w}.profile", "available": sorted(LOUDNESS_PROFILES)})
            ver.update(profile=prof, target_lufs=LOUDNESS_PROFILES[prof]["target_lufs"], true_peak_db=LOUDNESS_PROFILES[prof]["true_peak_db"])
        else:
            missing = [k for k in ("target_lufs", "true_peak_db") if k not in d]
            if missing:
                raise AudioError("INVALID_REQUEST", f"{w}: a version names a profile or states both target_lufs and true_peak_db (missing {missing}; there is no default)",
                                 {"field": w, "missing": missing})
            for k in ("target_lufs", "true_peak_db"):
                spec = LOUDNESS_VERSION_FIELDS[k]
                ver[k] = _number(d[k], f"{w}.{k}", spec["min"], spec["max"])
        if "loudness_range_lu" in d:
            spec = LOUDNESS_VERSION_FIELDS["loudness_range_lu"]
            ver["loudness_range_lu"] = _number(d["loudness_range_lu"], f"{w}.loudness_range_lu", spec["min"], spec["max"])
        if "sample_rate" in d:
            sr = int(_number(d["sample_rate"], f"{w}.sample_rate", integer=True))
            if sr not in SAMPLE_RATES:
                raise AudioError("INVALID_SAMPLE_RATE", f"{w}.sample_rate must be one of {list(SAMPLE_RATES)}", {"field": f"{w}.sample_rate"})
            ver["sample_rate"] = sr
        out.append(ver)
    return out


def _stems(value: Any, where: str, n_inputs: int) -> List[Dict[str, Any]]:
    if not isinstance(value, list) or not 1 <= len(value) <= MAX_STEMS:
        raise AudioError("INVALID_REQUEST", f"{where} must be an array of 1..{MAX_STEMS} stems", {"field": where})
    out: List[Dict[str, Any]] = []
    seen: Dict[int, str] = {}
    for i, v in enumerate(value):
        w = f"{where}[{i}]"
        d = _obj(v, w, ("stem_id", "inputs", "role"), ("stem_id", "inputs"))
        sid = _id(d["stem_id"], f"{w}.stem_id")
        if any(x["stem_id"] == sid for x in out):
            raise AudioError("DEPENDENCY_ERROR", f"{w}: duplicate stem_id {sid!r}", {"field": w})
        idx = d["inputs"]
        if not isinstance(idx, list) or not idx:
            raise AudioError("INVALID_REQUEST", f"{w}.inputs must be a non-empty array of input indices", {"field": f"{w}.inputs"})
        members: List[int] = []
        for j, x in enumerate(idx):
            k = int(_number(x, f"{w}.inputs[{j}]", 0, n_inputs - 1, integer=True))
            if k in seen:
                raise AudioError("INVALID_REQUEST", f"{w}.inputs: input {k} is already in stem {seen[k]!r} (each input belongs to exactly one stem)",
                                 {"field": f"{w}.inputs", "reason": "input_in_two_stems", "input": k})
            seen[k] = sid
            members.append(k)
        stem: Dict[str, Any] = {"stem_id": sid, "inputs": sorted(members)}
        if "role" in d:
            if d["role"] not in STEM_ROLES:
                raise AudioError("INVALID_REQUEST", f"{w}.role must be one of {list(STEM_ROLES)}", {"field": f"{w}.role"})
            stem["role"] = d["role"]
        out.append(stem)
    missing = [k for k in range(n_inputs) if k not in seen]
    if missing:
        raise AudioError("INVALID_REQUEST", f"{where}: input(s) {missing} belong to no stem (the stems must sum to the whole mix)",
                         {"field": where, "reason": "input_in_no_stem", "inputs": missing})
    return out


# operations whose parts are referenced as op:<op_id>.<part_id>; the operation itself has no artifact
PART_OPERATIONS: Dict[str, Tuple[str, str]] = {"LOUDNESS_SET": ("versions", "version_id"), "STEMS": ("stems", "stem_id")}


def part_ids(op: "AudioOperation") -> List[str]:
    """op ids under which the parts of a LOUDNESS_SET (versions), a STEMS (stems) or a MIX_TRACKS with languages (language
    mixes) operation are referenced."""
    if op.type == "MIX_TRACKS" and "languages" in op.parameters:
        return [f"{op.op_id}.{v['language_id']}" for v in op.parameters["languages"]]
    if op.type not in PART_OPERATIONS:
        return []
    key, field_id = PART_OPERATIONS[op.type]
    return [f"{op.op_id}.{v[field_id]}" for v in op.parameters.get(key, [])]



def _check_noise_floor(value: Any, where: str) -> None:
    """Refuse a NOISE_REDUCTION strength_db below 20 with the reason (ADR-17); other bad values fall through to _number."""
    lo, hi = NOISE_REDUCTION_STRENGTH_DB
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value < lo:
        raise AudioError("INVALID_REQUEST",
                         f"{where} must be within [{lo}, {hi}], got {value}: ffmpeg-skill passes it to afftdn as nf=-{value:g}, "
                         f"and afftdn only accepts a noise floor of -80..-20 dB, so anything below {lo:g} would fail at run time",
                         {"field": where, "min": lo, "max": hi})


def validate_parameters(op_type: str, params: Any, n_inputs: int, where: str) -> Dict[str, Any]:
    """Validate and normalise parameters against the schema of op_type. Returns the effective parameters
    (defaults filled in), with every number as float and nothing unknown."""
    spec = OPERATION_TYPES[op_type]["parameters"]
    d = _obj(params if params is not None else {}, where, tuple(spec), tuple(k for k, v in spec.items() if v["required"]))
    out: Dict[str, Any] = {}
    for name, ps in spec.items():
        w = f"{where}.{name}"
        if name not in d:
            if "default" in ps:
                out[name] = ps["default"]
            continue
        v = d[name]
        t = ps["type"]
        if t == _NUM:
            if op_type == "NOISE_REDUCTION" and name == "strength_db":
                _check_noise_floor(v, w)
            out[name] = _number(v, w, ps.get("min"), ps.get("max"))
        elif t == _INT:
            iv = int(_number(v, w, ps.get("min"), ps.get("max"), integer=True))
            if "enum" in ps and iv not in ps["enum"]:
                raise AudioError("INVALID_SAMPLE_RATE" if name == "sample_rate" else "INVALID_REQUEST", f"{w} must be one of {ps['enum']}", {"field": w})
            out[name] = iv
        elif t == _STR:
            if not isinstance(v, str) or not v or len(v) > ps.get("max_length", 256) or any(ord(c) < 32 for c in v):
                raise AudioError("INVALID_REQUEST", f"{w} must be a short printable string", {"field": w})
            if "enum" in ps and v not in ps["enum"]:
                raise AudioError("UNSUPPORTED_OPERATION", f"{w}={v!r} is not implemented; supported: {ps['enum']}", {"field": w})
            out[name] = v
        elif t == _BOOL:
            if not isinstance(v, bool):
                raise AudioError("INVALID_REQUEST", f"{w} must be a boolean", {"field": w})
            out[name] = v
        elif t == _RANGES:
            out[name] = [r.to_dict() for r in _ranges(v, w)]
        elif t == _LEVELS:
            out[name] = _levels(v, w, n_inputs, allow_pan=op_type in ("MIX_TRACKS", "MIX_AT"))
        elif t == _STARTS:
            out[name] = _starts(v, w, n_inputs)
        elif t == _DUCK:
            out[name] = _duck(v, w, n_inputs)
        elif t == _WORDS:
            out[name] = _words(v, w)
        elif t == _TRANSCRIPT:
            out["words"], out["transcript"] = _transcript_words(v, w)
        elif t == _LEXICON:
            out[name] = _lexicon(v, w)
        elif t == _VERSIONS:
            out[name] = _loudness_versions(v, w)
        elif t == _STEMS:
            out[name] = _stems(v, w, n_inputs)
        elif t == _AUTOMIX_CHANNELS:
            out[name] = _automix_channels(v, w, n_inputs)
        elif t == _LANGUAGES:
            out[name] = _languages(v, w, n_inputs)
        elif t == _STAGE:
            spec_stage = DYNAMICS_STAGES[ps["stage"]]
            sd = _obj(v, w, tuple(spec_stage), ())
            out[name] = {k: _number(sd[k], f"{w}.{k}", spec_stage[k]["min"], spec_stage[k]["max"]) for k in spec_stage if k in sd}
    if op_type == "DYNAMICS" and not any(k in out for k in ("compressor", "limiter", "gate")):
        raise AudioError("INVALID_REQUEST", f"{where}: DYNAMICS needs at least one of compressor, limiter, gate", {"field": where})
    if op_type == "TRIM" and out["end"] <= out["start"]:
        raise AudioError("INVALID_TIME_RANGE", f"{where}: end must be greater than start", {"field": where})
    if op_type == "STEMS":
        out.setdefault("levels", [{"gain_db": 0.0, "mute": False} for _ in range(n_inputs)])
        if any(lv["mute"] for lv in out["levels"]):
            raise AudioError("INVALID_REQUEST", f"{where}.levels: mute is not accepted by STEMS (leave the input out instead)", {"field": f"{where}.levels"})
    if op_type == "AUTOMIX":
        out.setdefault("channels", [{k: s["default"] for k, s in AUTOMIX_CHANNEL_FIELDS.items()} for _ in range(n_inputs)])
    if op_type in ("MIX", "MIX_TRACKS", "MIX_AT") and "levels" not in out:
        out["levels"] = [{"gain_db": 0.0, "mute": False} for _ in range(n_inputs)]
    if op_type == "MIX_TRACKS" and "languages" in out:
        for lang in out["languages"]:
            if all(out["levels"][k]["mute"] for k in language_members(out, n_inputs, lang)):
                raise AudioError("INVALID_REQUEST", f"{where}.languages: every input of language {lang['language_id']!r} is muted", {"field": f"{where}.languages"})
    if op_type == "MIX" and "duck" in out:
        k = out["duck"]["input"]
        if out["levels"][0]["mute"] or out["levels"][k]["mute"]:
            raise AudioError("INVALID_REQUEST", f"{where}.duck: input 0 (the key) and input {k} (the ducked bed) must not be muted", {"field": f"{where}.duck"})
    if op_type == "MATCH_REFERENCE" and (out["loudness_target"] == "stated") != ("target_lufs" in out):
        raise AudioError("INVALID_REQUEST", f"{where}: " + ("loudness_target stated needs target_lufs (there is no default)" if out["loudness_target"] == "stated"
                                                            else "target_lufs is for loudness_target stated; with reference the output takes the reference's loudness"),
                         {"field": f"{where}.target_lufs", "reason": "ambiguous_target"})
    if op_type == "FILLER_REMOVE" and ("words" in d) == ("transcript" in d):
        raise AudioError("INVALID_REQUEST", f"{where}: FILLER_REMOVE takes exactly one of words / transcript (word timestamps are required)",
                         {"field": where, "reason": "word_timestamps_missing" if "words" not in d else "ambiguous_word_source"})
    return out


def parse_ref(ref: Any, where: str) -> Tuple[str, str]:
    if not isinstance(ref, str):
        raise AudioError("INVALID_REQUEST", f"{where} must be a reference string 'track:<id>' or 'op:<id>'", {"field": where})
    m = REF_RE.match(ref)
    if not m:
        raise AudioError("INVALID_REQUEST", f"{where}: bad reference {ref!r} (expected 'track:<id>' or 'op:<id>')", {"field": where})
    return m.group(1), m.group(2)


def parse_request(doc: Any) -> AudioRequest:
    """Validate a request document (schema audio-production/request@1) into typed objects."""
    if not isinstance(doc, dict):
        raise AudioError("INVALID_REQUEST", "request document must be a JSON object")
    _reject_forbidden(doc, "request")
    d = _obj(doc, "request", ("schema", "project", "options"), ("schema", "project"))
    if d["schema"] != REQUEST_SCHEMA_ID:
        raise AudioError("INVALID_REQUEST", f"unsupported request schema {d['schema']!r}; expected {REQUEST_SCHEMA_ID!r}", {"field": "schema"})
    options = _obj(d.get("options", {}), "options", ("reuse_intermediates", "timeout"), ())
    opts: Dict[str, Any] = {"reuse_intermediates": True, "timeout": None}
    if "reuse_intermediates" in options:
        if not isinstance(options["reuse_intermediates"], bool):
            raise AudioError("INVALID_REQUEST", "options.reuse_intermediates must be a boolean")
        opts["reuse_intermediates"] = options["reuse_intermediates"]
    if "timeout" in options and options["timeout"] is not None:
        opts["timeout"] = _number(options["timeout"], "options.timeout", 1.0, 86400.0)

    p = _obj(d["project"], "project", ("project_id", "sources", "tracks", "operations", "outputs"), ("project_id", "sources", "tracks", "outputs"))
    project_id = _id(p["project_id"], "project.project_id")

    # sources
    if not isinstance(p["sources"], list) or not p["sources"]:
        raise AudioError("INVALID_REQUEST", "project.sources must be a non-empty array")
    sources: List[AudioSource] = []
    for i, s in enumerate(p["sources"]):
        sd = _obj(s, f"project.sources[{i}]", ("source_id", "path"), ("source_id", "path"))
        sid = _id(sd["source_id"], f"project.sources[{i}].source_id")
        if any(x.source_id == sid for x in sources):
            raise AudioError("DEPENDENCY_ERROR", f"duplicate source_id {sid!r}", {"field": f"project.sources[{i}]"})
        if not isinstance(sd["path"], str) or not sd["path"]:
            raise AudioError("INVALID_REQUEST", f"project.sources[{i}].path must be a non-empty string")
        sources.append(AudioSource(sid, sd["path"]))
    source_ids = {s.source_id for s in sources}

    # tracks
    if not isinstance(p["tracks"], list) or not p["tracks"]:
        raise AudioError("INVALID_REQUEST", "project.tracks must be a non-empty array")
    tracks: List[AudioTrack] = []
    for i, t in enumerate(p["tracks"]):
        w = f"project.tracks[{i}]"
        td = _obj(t, w, ("track_id", "source_id", "label", "channel_layout", "range", "gain_db"), ("track_id", "source_id"))
        tid = _id(td["track_id"], f"{w}.track_id")
        if any(x.track_id == tid for x in tracks):
            raise AudioError("DEPENDENCY_ERROR", f"duplicate track_id {tid!r}", {"field": w})
        sid = _id(td["source_id"], f"{w}.source_id")
        if sid not in source_ids:
            raise AudioError("MISSING_INPUT", f"{w}: source {sid!r} is not declared", {"field": w, "source_id": sid})
        label = td.get("label")
        if label is not None and (not isinstance(label, str) or len(label) > 128 or any(ord(c) < 32 for c in label)):
            raise AudioError("INVALID_REQUEST", f"{w}.label must be a short printable string")
        layout = td.get("channel_layout")
        if layout is not None and layout not in CHANNEL_LAYOUTS:
            raise AudioError("INVALID_CHANNEL_LAYOUT", f"{w}.channel_layout {layout!r} is not supported; supported: {sorted(CHANNEL_LAYOUTS)}", {"field": w})
        rng = _time_range(td["range"], f"{w}.range") if td.get("range") is not None else None
        gain = _number(td.get("gain_db", 0.0), f"{w}.gain_db", -60.0, 60.0)
        tracks.append(AudioTrack(tid, sid, label, layout, rng, gain))
    track_ids = {t.track_id for t in tracks}

    # operations
    ops_raw = p.get("operations", [])
    if not isinstance(ops_raw, list):
        raise AudioError("INVALID_REQUEST", "project.operations must be an array")
    if len(ops_raw) > MAX_OPERATIONS:
        raise AudioError("INVALID_REQUEST", f"too many operations (max {MAX_OPERATIONS})")
    operations: List[AudioOperation] = []
    op_ids: set = set()
    for i, o in enumerate(ops_raw):
        w = f"project.operations[{i}]"
        od = _obj(o, w, ("op_id", "type", "inputs", "parameters"), ("op_id", "type", "inputs"))
        oid = _id(od["op_id"], f"{w}.op_id")
        if oid in op_ids:
            raise AudioError("DEPENDENCY_ERROR", f"duplicate op_id {oid!r}", {"field": w})
        op_ids.add(oid)
        typ = od["type"]
        if not isinstance(typ, str):
            raise AudioError("INVALID_REQUEST", f"{w}.type must be a string")
        if typ in UNSUPPORTED_OPERATIONS:
            raise AudioError("UNSUPPORTED_OPERATION", f"{w}: operation type {typ!r} is declared but not implemented: {UNSUPPORTED_OPERATIONS[typ]}",
                             {"field": w, "type": typ, "supported": sorted(OPERATION_TYPES)})
        if typ not in OPERATION_TYPES:
            raise AudioError("UNSUPPORTED_OPERATION", f"{w}: unknown operation type {typ!r}", {"field": w, "type": typ, "supported": sorted(OPERATION_TYPES)})
        inputs = od["inputs"]
        lo, hi = OPERATION_TYPES[typ]["inputs"]
        if not isinstance(inputs, list) or not (lo <= len(inputs) <= hi):
            raise AudioError("INVALID_REQUEST", f"{w}.inputs must be an array of {lo}..{hi} reference(s) for {typ}", {"field": w})
        for j, ref in enumerate(inputs):
            parse_ref(ref, f"{w}.inputs[{j}]")
        if len(set(inputs)) != len(inputs):
            raise AudioError("DEPENDENCY_ERROR", f"{w}.inputs contains a duplicate reference", {"field": w})
        params = validate_parameters(typ, od.get("parameters"), len(inputs), f"{w}.parameters")
        operations.append(AudioOperation(oid, typ, list(inputs), params))

    # LOUDNESS_SET versions / STEMS stems are referenced as op:<op_id>.<part_id>; the operation itself has no artifact
    sets = {op.op_id: op for op in operations if op.type in PART_OPERATIONS}
    for op in operations:
        for vid in part_ids(op):
            if not ID_RE.match(vid):
                raise AudioError("INVALID_REQUEST", f"operation {op.op_id!r}: part reference {vid!r} must match {ID_RE.pattern} (shorten op_id or the part id)", {"op_id": op.op_id})
            if vid in op_ids:
                raise AudioError("DEPENDENCY_ERROR", f"operation {op.op_id!r}: part {vid!r} collides with an op_id", {"op_id": op.op_id, "ref": vid})
            op_ids.add(vid)

    def _not_a_set(ref: str, where: str) -> None:
        kind, ident = parse_ref(ref, "")
        if kind == "op" and ident in sets:
            group = sets[ident]
            parts = sorted("op:" + x for x in part_ids(group))
            raise AudioError("INVALID_REQUEST", f"{where}: {ref!r} is a {group.type}; reference one of its {PART_OPERATIONS[group.type][0]}: {parts}",
                             {"ref": ref, "reason": f"{group.type.lower()}_reference", PART_OPERATIONS[group.type][0]: parts})

    # a LOUDNESS_SET version is a delivery: only outputs reference it (a later operation would change the loudness its
    # measurement vouches for, and the delivered file would no longer be the version that was verified)
    versions = {vid for op in operations if op.type == "LOUDNESS_SET" for vid in part_ids(op)}

    # a MIX_TRACKS with languages is a track set: an output may write it (one track per language), an operation may not read it
    track_sets = {op.op_id: op for op in operations if op.type == "MIX_TRACKS" and "languages" in op.parameters}

    # reference existence (cycles / ordering are checked by graph.py)
    for op in operations:
        for ref in op.inputs:
            _not_a_set(ref, f"operation {op.op_id!r}")
            kind, ident = parse_ref(ref, "")
            if kind == "op" and ident in track_sets:
                parts = sorted("op:" + x for x in part_ids(track_sets[ident]))
                raise AudioError("INVALID_REQUEST", f"operation {op.op_id!r}: {ref!r} is a MIX_TRACKS with languages (one track per language); reference one of its "
                                 f"language mixes: {parts}", {"ref": ref, "reason": "track_set_reference", "languages": parts})
            if parse_ref(ref, "")[1] in versions and ref.startswith("op:"):
                raise AudioError("INVALID_REQUEST", f"operation {op.op_id!r}: {ref!r} is a LOUDNESS_SET version, which only an output may reference "
                                 "(process before the set, not after it)", {"op_id": op.op_id, "ref": ref, "reason": "loudness_version_not_terminal"})
            kind, ident = parse_ref(ref, "")
            if kind == "track" and ident not in track_ids or kind == "op" and ident not in op_ids:
                raise AudioError("MISSING_INPUT", f"operation {op.op_id!r} references unknown {kind} {ident!r}", {"op_id": op.op_id, "ref": ref})
            if kind == "op" and ident == op.op_id:
                raise AudioError("DEPENDENCY_ERROR", f"operation {op.op_id!r} references itself", {"op_id": op.op_id})

    # outputs
    if not isinstance(p["outputs"], list) or not p["outputs"]:
        raise AudioError("INVALID_REQUEST", "project.outputs must be a non-empty array")
    outputs: List[AudioOutput] = []
    for i, o in enumerate(p["outputs"]):
        w = f"project.outputs[{i}]"
        od = _obj(o, w, ("output_id", "operation", "path", "format", "overwrite", "expect"), ("output_id", "operation", "path", "format"))
        oid = _id(od["output_id"], f"{w}.output_id")
        if any(x.output_id == oid for x in outputs):
            raise AudioError("DEPENDENCY_ERROR", f"duplicate output_id {oid!r}", {"field": w})
        kind, ident = parse_ref(od["operation"], f"{w}.operation")
        _not_a_set(od["operation"], w)
        if kind == "track" and ident not in track_ids or kind == "op" and ident not in op_ids:
            raise AudioError("MISSING_INPUT", f"{w}: references unknown {kind} {ident!r}", {"field": w, "ref": od["operation"]})
        if not isinstance(od["path"], str) or not od["path"]:
            raise AudioError("INVALID_REQUEST", f"{w}.path must be a non-empty string")
        fmt = od["format"]
        if fmt not in OUTPUT_FORMATS:
            raise AudioError("UNSUPPORTED_FORMAT", f"{w}.format {fmt!r} is not supported; supported: {sorted(OUTPUT_FORMATS)}", {"field": w, "format": fmt})
        if not od["path"].lower().endswith(OUTPUT_FORMATS[fmt]["extension"]):
            raise AudioError("UNSUPPORTED_FORMAT", f"{w}.path must end with {OUTPUT_FORMATS[fmt]['extension']!r} for format {fmt!r}", {"field": w})
        overwrite = od.get("overwrite", False)
        if not isinstance(overwrite, bool):
            raise AudioError("INVALID_REQUEST", f"{w}.overwrite must be a boolean")
        ex = _obj(od.get("expect", {}), f"{w}.expect", ("sample_rate", "channels", "channel_layout", "duration", "duration_tolerance"), ())
        expect: Dict[str, Any] = {}
        if "sample_rate" in ex:
            sr = int(_number(ex["sample_rate"], f"{w}.expect.sample_rate", integer=True))
            if sr not in SAMPLE_RATES:
                raise AudioError("INVALID_SAMPLE_RATE", f"{w}.expect.sample_rate must be one of {list(SAMPLE_RATES)}", {"field": w})
            expect["sample_rate"] = sr
        if "channels" in ex:
            expect["channels"] = int(_number(ex["channels"], f"{w}.expect.channels", 1, 8, integer=True))
        if "channel_layout" in ex:
            if ex["channel_layout"] not in CHANNEL_LAYOUTS:
                raise AudioError("INVALID_CHANNEL_LAYOUT", f"{w}.expect.channel_layout must be one of {sorted(CHANNEL_LAYOUTS)}", {"field": w})
            expect["channel_layout"] = ex["channel_layout"]
        if "duration" in ex:
            expect["duration"] = _number(ex["duration"], f"{w}.expect.duration", 0.0, MAX_DURATION)
            expect["duration_tolerance"] = _number(ex.get("duration_tolerance", 0.1), f"{w}.expect.duration_tolerance", 0.0, 3600.0)
        elif "duration_tolerance" in ex:
            raise AudioError("INVALID_REQUEST", f"{w}.expect.duration_tolerance requires expect.duration")
        is_set = kind == "op" and ident in track_sets
        if is_set != (fmt in TRACK_SET_FORMATS):
            raise AudioError("UNSUPPORTED_FORMAT", f"{w}: " + (f"a MIX_TRACKS with languages is written as one track per language, format {' or '.join(TRACK_SET_FORMATS)}"
                                                                 if is_set else f"format {fmt!r} holds one track per language and is only for a MIX_TRACKS with languages"),
                             {"field": w, "format": fmt, "reason": "track_set_format"})
        if is_set and ({"channels", "channel_layout"} & set(expect)):
            raise AudioError("INVALID_REQUEST", f"{w}.expect: channels / channel_layout are per track; leave them out for a track set", {"field": f"{w}.expect"})
        outputs.append(AudioOutput(oid, od["operation"], od["path"], fmt, overwrite, expect))
    stem_refs = {"op:" + x for op in operations if op.type == "STEMS" for x in part_ids(op)}
    for o in outputs:
        if o.operation in stem_refs and not OUTPUT_FORMATS[o.format]["lossless"]:
            raise AudioError("UNSUPPORTED_FORMAT", f"output {o.output_id!r}: a stem is delivered lossless only (wav / flac): a lossy encoder changes the sample count "
                             "and the sum", {"output_id": o.output_id, "format": o.format, "reason": "stem_needs_lossless"})
    if len({o.path for o in outputs}) != len(outputs):
        raise AudioError("OUTPUT_ERROR", "two outputs share the same path", {"reason": "duplicate_output_path"})

    return AudioRequest(AudioProject(project_id, sources, tracks, operations, outputs), opts)
