"""Machine-readable Skill / Capability / Tool contract (`audio-production skill --json`, alias `contract --json`).
Derived from the same tables the code runs on (model.OPERATION_TYPES, executor.TOOL_FOR, errors.ERROR_TABLE);
nothing is hand-maintained beside the implementation."""
from __future__ import annotations

from typing import Any, Dict, List

from . import CONTRACT_SCHEMA_VERSION, DOCTOR_SCHEMA_VERSION, PACKAGE_NAME, REQUEST_SCHEMA_VERSION, RESPONSE_SCHEMA_VERSION, SKILL_ID, VERSION
from .adapter import FLAGS_USED, KNOWN_CONTRACT_VERSIONS, OPTIONAL_FLAGS_USED, SUPPORTED_CONTRACT_VERSION, TOOLS_USED
from .errors import ERROR_CODES, ERROR_TABLE, EXIT_CODES
from .executor import CLEANUP_POLICIES, DURATION_TOLERANCE, MATCH_FLAGS, TOOL_FOR, TRACK_FLAGS, WORK_DIR_NAME
from . import matching
from .pcm import HOP_SECONDS
from .fillers import LEXICON_PRESETS, MAX_RUN_TOKENS, OPT_IN_LISTS, RUN_MAX_GAP
from .model import (AUTOMIX_CHANNEL_FIELDS, LANGUAGE_FIELDS, MAX_LANGUAGES, TRACK_SET_FORMATS, CHANNEL_LAYOUTS, DUCK_FIELDS, LOUDNESS_PROFILES, LOUDNESS_VERSION_FIELDS, MAX_LOUDNESS_VERSIONS, MAX_STEMS, STEM_ROLES, DYNAMICS_STAGES, FORBIDDEN_KEYS, MAX_LEXICON_WORDS, MAX_WORDS, TRANSCRIPT_SCHEMA, ID_RE, INTERMEDIATE_FORMAT, MAX_CONCAT_INPUTS, MAX_MIX_INPUTS, OPERATION_TYPES,
                    OUTPUT_FORMATS, REF_RE, REQUEST_SCHEMA_ID, SAMPLE_RATES, UNSUPPORTED_OPERATIONS)

CONTRACT_SCHEMA_ID = f"{SKILL_ID}/contract@{CONTRACT_SCHEMA_VERSION}"

# Cross-repository Capability ids (kajisho5/AI-video-production-OS docs/SPEC.md
# `CapabilityContract.provides`), matching the ids already assigned to this Skill's
# operations in that project's own docs/CAPABILITY_MATRIX.md. Every operation type maps
# 1:1 to its own id (FADE_IN / FADE_OUT are `audio.fade_in` / `audio.fade_out`: a
# registry keys capabilities by id, so one id per entry). All eighteen always write a
# validated audio artifact through the single `{SKILL_ID}/run` tool, so none is excluded
# the way `thumbnail/validate` is elsewhere.
CAPABILITY_IDS: Dict[str, str] = {
    "GAIN": "audio.gain", "TRIM": "audio.trim", "CUT": "audio.cut", "SILENCE_REMOVE": "audio.silence_remove",
    "FADE_IN": "audio.fade_in", "FADE_OUT": "audio.fade_out", "NORMALIZE": "audio.normalize", "MIX": "audio.mix",
    "MONO": "audio.mono", "STEREO": "audio.stereo", "DOWNMIX": "audio.downmix", "NOISE_REDUCTION": "audio.noise_reduction",
    "DYNAMICS": "audio.dynamics", "CONCAT": "audio.concat", "VOICE_CLEANUP": "audio.voice_cleanup",
    "FILLER_REMOVE": "audio.filler_remove", "LOUDNESS_SET": "audio.loudness_set", "STEMS": "audio.stems",
    "AUTOMIX": "audio.automix", "MIX_TRACKS": "audio.mix_tracks", "MIX_AT": "audio.mix_at",
    "MATCH_REFERENCE": "audio.match_reference",
}


def capability_provides() -> List[Dict[str, str]]:
    return [{"id": CAPABILITY_IDS[typ], "lifecycle": "EXPERIMENTAL", "tool_id": f"{SKILL_ID}/run", "operation": typ}
            for typ in sorted(OPERATION_TYPES)]


# The AI Video Production OS registry's `dependencies`: ffmpeg-skill, as a range of its contract_version (the one
# versions this adapter reads: 1.0 up to ffmpeg-skill 2.x, 2.0 for 3.x, ADR-21; ADR-15: what is actually needed is
# checked flag by flag, not by package version).
FFMPEG_SKILL_CONTRACT_RANGE = f">={SUPPORTED_CONTRACT_VERSION} <{int(KNOWN_CONTRACT_VERSIONS[-1].split('.')[0]) + 1}.0"


def dependencies() -> List[Dict[str, Any]]:
    return [{"skill_id": "ffmpeg-skill", "version_range": FFMPEG_SKILL_CONTRACT_RANGE, "range_of": "contract_version", "required": True,
             "tools": [f"ffmpeg-skill/{t}" for t in TOOLS_USED]}]


def _param_schema(ps: Dict[str, Any], op_type: str = "") -> Dict[str, Any]:
    out = {k: v for k, v in ps.items() if k in ("type", "required", "min", "max", "enum", "default", "description", "max_length")}
    if ps["type"] == "ranges":
        out["type"] = "array"
        out["items"] = {"type": "object", "properties": {"start": {"type": "number"}, "end": {"type": "number"}}, "required": ["start", "end"], "additionalProperties": False}
    if ps["type"] == "stage":
        out["type"] = "object"
        out["properties"] = {k: {kk: vv for kk, vv in v.items()} for k, v in DYNAMICS_STAGES[ps["stage"]].items()}
        out["additionalProperties"] = False
    if ps["type"] == "levels":
        out["type"] = "array"
        out["items"] = {"type": "object", "properties": {"gain_db": {"type": "number", "min": -60, "max": 60}, "mute": {"type": "boolean"}}, "additionalProperties": False}
        if op_type in ("MIX_TRACKS", "MIX_AT"):
            out["items"]["properties"]["pan"] = {"type": "number", "min": -1, "max": 1}
    if ps["type"] == "starts":
        out["type"] = "array"
        out["items"] = {"type": "number", "min": ps["min"], "max": ps["max"]}
        out.pop("min", None)
        out.pop("max", None)
        out["rule"] = "one entry per input; entry 0 is 0 (input 0 is the programme)"
    if ps["type"] == "automix_channels":
        out["type"] = "array"
        out["items"] = {"type": "object", "properties": {k: dict(v) for k, v in AUTOMIX_CHANNEL_FIELDS.items()}, "additionalProperties": False}
        out["rule"] = "one entry per input; at least one not pinned"
    if ps["type"] == "languages":
        out["type"] = "array"
        out["min_items"], out["max_items"] = 1, MAX_LANGUAGES
        out["items"] = {"type": "object", "properties": {k: dict(v) for k, v in LANGUAGE_FIELDS.items()},
                        "required": [k for k, v in LANGUAGE_FIELDS.items() if v["required"]], "additionalProperties": False}
        out["rule"] = "an input index (>= 1) in at most one language; input 0 and every unnamed input are the floor of every language"
    if ps["type"] == "duck":
        out["type"] = "object"
        out["properties"] = {k: dict(v) for k, v in DUCK_FIELDS.items()}
        out["required_properties"] = [k for k, v in DUCK_FIELDS.items() if v["required"]]
        out["additionalProperties"] = False
    if ps["type"] == "words":
        out["type"] = "array"
        out["max_items"] = MAX_WORDS
        out["items"] = {"type": "object", "properties": {"start": {"type": "number", "min": 0}, "end": {"type": "number"}, "text": {"type": "string", "max_length": 128},
                                                         "confidence": {"type": "number", "min": 0, "max": 1}},
                        "required": ["start", "end", "text"], "additionalProperties": False}
    if ps["type"] == "transcript":
        out["type"] = "object"
        out["schema"] = TRANSCRIPT_SCHEMA
        out["reads"] = ["schema", "segments[].words[].{start, end, text, confidence}", "id", "asset_id", "language"]
    if ps["type"] == "loudness_versions":
        out["type"] = "array"
        out["min_items"], out["max_items"] = 1, MAX_LOUDNESS_VERSIONS
        out["items"] = {"type": "object", "properties": {k: {kk: vv for kk, vv in v.items()} for k, v in LOUDNESS_VERSION_FIELDS.items()},
                        "required": ["version_id"], "one_of": [["profile"], ["target_lufs", "true_peak_db"]], "additionalProperties": False}
    if ps["type"] == "stems":
        out["type"] = "array"
        out["min_items"], out["max_items"] = 1, MAX_STEMS
        out["items"] = {"type": "object", "properties": {"stem_id": {"type": "string"}, "inputs": {"type": "array", "items": {"type": "integer", "min": 0}},
                                                         "role": {"type": "string", "enum": list(STEM_ROLES)}},
                        "required": ["stem_id", "inputs"], "additionalProperties": False, "rule": "every input index in exactly one stem"}
    if ps["type"] == "lexicon":
        out["type"] = "object"
        out["properties"] = {"presets": {"type": "array", "items": {"type": "string", "enum": sorted(LEXICON_PRESETS)}},
                             "words": {"type": "array", "items": {"type": "string", "max_length": 64}, "max_items": MAX_LEXICON_WORDS},
                             "keep": {"type": "array", "items": {"type": "string", "max_length": 64}, "max_items": MAX_LEXICON_WORDS}}
        out["additionalProperties"] = False
    return out


def operation_specs() -> List[Dict[str, Any]]:
    out = []
    for typ, spec in OPERATION_TYPES.items():
        tool, extra = TOOL_FOR[typ]
        out.append({"type": typ, "description": spec["description"], "inputs": {"min": spec["inputs"][0], "max": spec["inputs"][1]},
                    "parameters": {k: _param_schema(v, typ) for k, v in spec["parameters"].items()},
                    "tool": f"ffmpeg-skill/{tool}", "required_capabilities": ["ffmpeg-skill", "ffmpeg", "ffprobe", "encoder:pcm_s16le", *extra],
                    "keeps_timeline": typ not in ("TRIM", "CUT", "SILENCE_REMOVE", "FILLER_REMOVE", "MIX", "STEMS", "CONCAT", "AUTOMIX", "MIX_TRACKS", "MIX_AT"), "deterministic": "content_equivalent"})
    return out


def skill_contract() -> Dict[str, Any]:
    tools = [{"tool_id": f"{SKILL_ID}/run", "skill_id": SKILL_ID, "version": VERSION, "role": "execution",
              "description": "Execute a typed AudioProject (operation graph) and write validated audio artifacts with provenance",
              "inputs": ["request document (stdin)"], "input_type": REQUEST_SCHEMA_ID, "produces_output": True, "writes_media": True, "deterministic": True,
              "idempotency_hint": "content_equivalent; intermediates reused by deterministic operation id",
              "operations": sorted(OPERATION_TYPES), "supports": {"dry_run": True, "timeout": True, "cancel": True, "validate": True},
              "verification": "every artifact is probed (audio stream, duration, channels, sample rate, codec, sha256); NORMALIZE is re-measured; every LOUDNESS_SET version and its delivered outputs are re-measured against tolerance and ceiling",
              "provenance": "OBSERVED", "mutates_input": False, "delegates_to": [f"ffmpeg-skill/{t}" for t in TOOLS_USED]}]
    return {
        "schema": CONTRACT_SCHEMA_ID, "skill_id": SKILL_ID, "id": SKILL_ID, "name": PACKAGE_NAME, "package": PACKAGE_NAME, "version": VERSION,
        "kind": "execution", "role": "audio production (processing); not measurement, not decision",
        "description": "Deterministic audio production execution: gain, sample-accurate trim / cut, silence removal (explicit ranges), filler removal (caller-supplied word timings), fades, EBU R128 loudness "
                       "normalisation, several delivery loudness versions in one run, stems (dialogue / music / effects files that sum to the mix), mix (with sidechain ducking), concat, mono/stereo/downmix, FFT noise reduction, typed dynamics (gate / compressor / limiter), speech clean-up presets, format conversion and "
                       "audio extraction from video containers; typed operation graph in, validated artifacts with provenance out. Not an AI agent.",
        "repository": "https://github.com/kajisho5/audio-production-skill",
        "not_provided": ["AI reasoning", "decisions", "production plans", "loudness or silence measurement for decisions (media-analysis-skill)", "speech recognition",
                         "video editing", "arbitrary ffmpeg filters", "shell execution", "network access"],
        "tools": tools,
        "provides": capability_provides(),
        "dependencies": dependencies(),
        "operations": operation_specs(),
        "filler_lexicons": {"presets": {k: list(v) for k, v in LEXICON_PRESETS.items()}, "default": "none: FILLER_REMOVE.lexicon is required",
                            "matching": f"exact on normalised text (NFKC, case-folded, punctuation and whitespace dropped, long-vowel marks unified); runs of up to "
                                        f"{MAX_RUN_TOKENS} tokens at most {RUN_MAX_GAP}s apart count as one word; the longest run wins",
                            "opt_in": {k: list(v) for k, v in OPT_IN_LISTS.items()},
                            "opt_in_use": "not presets and never a default: words that are also ordinary words. A caller who wants one list cut copies it into "
                                          "FILLER_REMOVE.lexicon.words. Every token (or run of touching tokens) equal to one of them is cut, whatever it means "
                                          "in the sentence; a longer token that contains one (\"あの人\") is kept. Each such removal is a warning and is listed in "
                                          "measurements.filler_remove.ambiguous"},
        "unsupported_operations": [{"type": t, "status": "not_implemented", "reason": r} for t, r in UNSUPPORTED_OPERATIONS.items()],
        "output_formats": {f: {"extension": s["extension"], "codec": s["codec"], "required_capability": s["capability"], "lossless": s["lossless"]} for f, s in OUTPUT_FORMATS.items()},
        "intermediate_format": {"format": INTERMEDIATE_FORMAT, "codec": OUTPUT_FORMATS[INTERMEDIATE_FORMAT]["codec"], "work_dir": f"<workspace>/{WORK_DIR_NAME}/<project_id>/"},
        "channel_layouts": sorted(CHANNEL_LAYOUTS), "sample_rates": list(SAMPLE_RATES), "max_mix_inputs": MAX_MIX_INPUTS, "max_concat_inputs": MAX_CONCAT_INPUTS,
        "timeline": {"unit": "seconds (float)", "ranges": "half-open [start, end)", "mapping": "every artifact carries segments: timeline range <- source_id + source range",
                     "precision": f"TRIM / CUT / SILENCE_REMOVE / FILLER_REMOVE are sample-accurate (ffmpeg-skill/cut --accurate, precision reported per operation); every artifact duration is validated within {DURATION_TOLERANCE}s"},
        "loudness": {"standard": "EBU R128 / ITU-R BS.1770 via ffmpeg loudnorm (two-pass, linear)", "parameters": ["target_lufs", "true_peak_db", "loudness_range_lu", "tolerance_lufs", "sample_rate", "profile"],
                     "defaults": "none for target / true peak: the caller or profile decides", "measurement_for_decisions": "media-analysis-skill (loudness kind); this skill only verifies its own output",
                     "profiles": {k: dict(v) for k, v in LOUDNESS_PROFILES.items()}, "default_profile": None,
                     "loudness_set": "LOUDNESS_SET writes several versions of one input in one run; each version must measure within tolerance_lufs of its target and at or under its "
                                     "true-peak ceiling (no slack), on the intermediate and on every delivered output; response key loudness_sets",
                     "loudnorm_mode": "per LOUDNESS_SET version (loudness_sets[].versions[].loudnorm_mode) and in every loudness measurement (measurements.loudness.loudnorm_mode): "
                                      "the mode loudnorm ran its second pass in, as ffmpeg-skill/loudness reports it (result.loudnorm_mode, same name and values): linear (one gain) "
                                      "or dynamic (loudnorm fell back to range compression: the input's range is above the LRA target, loudness_range_lu or ffmpeg-skill's default, "
                                      "or a linear gain would pass the true-peak ceiling); null when the located ffmpeg-skill does not report it, and in a plan"},
        "execution": {"mode": "local", "canonical_invocation": ["audio-production", "run", "-", "--json"], "stdin": REQUEST_SCHEMA_ID,
                      "stdout": f"exactly one {SKILL_ID}/response@{RESPONSE_SCHEMA_VERSION} document", "stderr": "diagnostics only",
                      "executables": ["python3 <ffmpeg-skill>/scripts/{probe,audio,cut,loudness,join}.py (argv lists)"], "executable_resolution": "ffmpeg-skill directory: --ffmpeg-skill, AUDIO_PRODUCTION_FFMPEG_SKILL_DIR, VIDEO_AGENT_FFMPEG_SKILL_DIR, ~/.claude/skills/ffmpeg-skill, ./vendor/ffmpeg-skill, ../ffmpeg-skill; ffmpeg/ffprobe: PATH lookup by ffmpeg-skill",
                      "shell": False, "arbitrary_executables": False, "arbitrary_filters": False, "network": False, "input_mutation": False, "ai": False},
        "ffmpeg_skill": {"contract_version": SUPPORTED_CONTRACT_VERSION,
                         "compatibility": "capability detection: every tools_used tool declared audio_only with every flags_used flag in its input_schema; no version window",
                         "tools_used": list(TOOLS_USED), "flags_used": {k: list(v) for k, v in FLAGS_USED.items()},
                         "optional_flags_used": {k: list(v) for k, v in OPTIONAL_FLAGS_USED.items()}},
        "request": {"schema": REQUEST_SCHEMA_ID, "id_pattern": ID_RE.pattern, "reference_pattern": REF_RE.pattern, "forbidden_fields": sorted(FORBIDDEN_KEYS),
                    "shape": {"schema": REQUEST_SCHEMA_ID, "project": {"project_id": "id", "sources": [{"source_id": "id", "path": "file"}],
                              "tracks": [{"track_id": "id", "source_id": "id", "label?": "str", "channel_layout?": "mono|stereo|5.1|7.1", "range?": {"start": 0, "end": 1}, "gain_db?": 0}],
                              "operations": [{"op_id": "id", "type": "GAIN|...", "inputs": ["track:<id>|op:<id>"], "parameters": {}}],
                              "outputs": [{"output_id": "id", "operation": "op:<id>|track:<id>", "path": "file", "format": "wav|flac|mp3|m4a|aac|ogg|opus", "overwrite?": False,
                                           "expect?": {"sample_rate?": 48000, "channels?": 2, "channel_layout?": "stereo", "duration?": 0, "duration_tolerance?": 0.1}}]},
                              "options?": {"reuse_intermediates?": True, "timeout?": 600}}},
        "response": {"schema": f"{SKILL_ID}/response@{RESPONSE_SCHEMA_VERSION}", "success": {"ok": True, "status": "ok", "dry_run": "bool", "plan": "...", "results": "[OperationResult]", "outputs": "[output artifact + provenance]"},
                     "failure": {"ok": False, "status": "error|cancelled", "error": {"code": "one of errors.codes", "message": "str", "retryable": "bool", "details": {}}}},
        "provenance": {"per_operation": ["operation_id", "type", "tool", "tool_versions", "parameters", "input_hashes", "output_hash", "segments", "status", "measurements", "tool_commands_observed"],
                       "per_output": ["skill", "skill_version", "tool", "tool_versions", "output_hash", "operations (chain)", "sources (sha256)"],
                       "identity": "sha256 over canonical JSON of {type, parameters, input identities, tool versions}; sources by file sha256; no timestamps, no UUIDs"},
        "in_process": {"operations": ["AUTOMIX", "MIX_TRACKS (levels[].pan)", "MIX_AT (starts)"],
                       "what": "sample arithmetic in this process (Python standard library) on 16-bit PCM WAV that ffmpeg-skill/audio wrote first: AUTOMIX's "
                               "gain sharing and MIX_TRACKS's constant-power pan. No process is started, no ffmpeg runs, nothing outside the work directory is written",
                       "why": "ffmpeg-skill has no gain envelope and no pan flag", "automix_hop_seconds": HOP_SECONDS,
                       "automix_rule": "gain_i = level_i - power sum of every shared input's level (dB): shared gains sum to 0 dB (power); levels slew at most "
                                       "max_gain_rate_db_per_s / 2, so no gain moves faster than max_gain_rate_db_per_s; measurements.automix reports the measured rate, "
                                       "the shared gain sum, each input's open_ratio (share above -6 dB) and mean share, the held ratio and clipped samples",
                       "start_rule": "an input with starts[i] > 0 is written as 16-bit PCM (ffmpeg-skill/audio) and preceded by round(starts[i] x its sample rate) samples of "
                                     "silence (pcm.delay), then folded as any input",
                       "pan_law": "constant power: left cos((pan + 1) pi / 4), right sin((pan + 1) pi / 4); 0 = -3.01 dB per side"},
        "language_tracks": {"parameter": "MIX_TRACKS.languages", "part_reference": "op:<op_id>.<language_id> (one language mix, any format)",
                            "set_reference": "op:<op_id> (one audio track per language, in order, each named and tagged)", "set_formats": list(TRACK_SET_FORMATS),
                            "ffmpeg_skill_flags": [f"audio.{f}" for f in TRACK_FLAGS], "response_key": "language_tracks",
                            "per_output": "outputs[].tracks: language_id, language, title, index, duration as ffmpeg-skill reported writing them"},
        "match_reference": {"operation": "MATCH_REFERENCE", "inputs": "input 0 the target (its timeline is the output's), input 1 the reference (measured only)",
                            "measurement": "both files and the output: ffmpeg-skill/loudness --measure-only --bands <grid> --stereo-width (integrated loudness, loudness "
                                           "range, true peak, unweighted band levels over gated blocks, L/R correlation and side-to-mid)",
                            "curve": "per band: reference - target, the mean over the matched bands removed (the level is set afterwards); third_octave smoothed with "
                                     "neighbour weights 1, 2, 1; each band clamped to +-max_band_gain_db; applied as an ffmpeg-skill/audio --eq-file curve",
                            "band_not_matched": f"gain 0 when either file has no level for the band, when it is more than {matching.BAND_FLOOR_DB:g} dB below that "
                                                f"file's loudest band, or when its centre is above {matching.EQ_NYQUIST_SHARE:g} x the target's sample rate",
                            "level": "gain = level target - the equalised target's integrated loudness (ffmpeg-skill/audio --gain); a true-peak limiter "
                                     f"(--limit --limit-mode true-peak, ceiling true_peak_db - {matching.TRUE_PEAK_MARGIN_DB:g}) only when that gain would bring "
                                     "the true peak within that margin of the limit; every result is measured: over the limit, the run is made again with the "
                                     "limiter's ceiling lowered by the overshoot and the margin; with the limiter, one corrected gain when the level is still "
                                     "off by more than tolerance_lufs; at most 4 runs",
                            "verification": "the output within tolerance_lufs of the level target and at or under true_peak_db (no slack), and every delivered "
                                            "output at or under true_peak_db, else VALIDATION_ERROR",
                            "clipped_reference": f"true peak at or above {matching.CLIPPED_TRUE_PEAK_DBTP:g} dBTP: reported (reference.clipped, a warning); its "
                                                 "peak is never copied",
                            "report": "measurements.match_reference: reference, target_before, target_after (loudness numbers, stereo width), bands[] "
                                      "(reference / before / after level, gain, asked, limited, matched), eq, level",
                            "ffmpeg_skill_flags": [f"{tool}.{f}" for tool, flags in MATCH_FLAGS for f in flags],
                            "without_flags": "refused at planning: TOOL_ERROR, reason ffmpeg_skill_flag_missing, details.missing_flags"},
        "cleanup": {"cli_flag": "--cleanup", "policies": list(CLEANUP_POLICIES), "default": "keep",
                    "scope": f"regular files directly inside <workspace>/{WORK_DIR_NAME}/<project_id>/ after a fully successful run; never on failure, never outputs",
                    "response_key": "cleanup", "note": "operator-level (CLI), deliberately not a request option: the request block is pinned by consumers"},
        "schema_versions": {"contract": str(CONTRACT_SCHEMA_VERSION), "request": str(REQUEST_SCHEMA_VERSION), "response": str(RESPONSE_SCHEMA_VERSION), "doctor": str(DOCTOR_SCHEMA_VERSION)},
        "errors": {"codes": list(ERROR_CODES), "exit_codes": dict(EXIT_CODES), "retryable": {c: ERROR_TABLE[c][1] for c in ERROR_CODES}, "success_exit_code": 0},
    }
