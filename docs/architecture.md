# Architecture

## Position in the ecosystem

```text
video-production-agent          Observation → Inference → Decision → ProductionPlan            (brain)
        │  builds a typed request (sources, tracks, operations, outputs)
        ▼
audio-production-skill          request → validation → graph → plan → execute → validate       (this package)
        │  ffmpeg-skill/{probe,audio,cut,loudness} with typed argv
        ▼
ffmpeg-skill                    runs ffmpeg / ffprobe                                          (hands)

media-analysis-skill            measures inputs (silence, loudness, streams) for the agent     (meters)
```

Responsibilities that are deliberately **absent** here: measurement for decisions, silence detection, loudness
targets, any semantic judgement ("this is speech"), production planning, approvals, video, transcription, QC.

## Typed Audio Project Model (`model.py`)

| concept | fields | notes |
|---|---|---|
| `AudioProject` | `project_id`, `sources[]`, `tracks[]`, `operations[]`, `outputs[]` | one request = one project |
| `AudioSource` | `source_id`, `path` | fingerprinted (sha256) at execution |
| `AudioTrack` | `track_id`, `source_id`, `label?`, `channel_layout?`, `range?`, `gain_db?` | generic; the expected `channel_layout` is verified against the probe; `range` / `gain_db` become implicit TRIM / GAIN nodes `op:<track>.range` / `op:<track>.gain` |
| `AudioOperation` | `op_id`, `type`, `inputs[]` (refs), `parameters` | parameters validated per type (`OPERATION_TYPES`) |
| `AudioOutput` | `output_id`, `operation` (ref), `path`, `format`, `overwrite?`, `expect?` | terminal artifact |
| `AudioSegment` (`timeline.py`) | `timeline {start,end}`, `source_id`, `source {start,end}`, `input_index` | half-open ranges in seconds |
| `OperationDependency` (`graph.py`) | node `inputs[]`, `consumers[]` | topological order = Kahn with smallest ready id first |
| `OperationResult` (`executor.NodeState`) | `operation_id`, `type`, `tool`, `status`, `segments`, `artifact`, `input_hashes`, `measurements`, `tool_commands_observed`, `error?` | one per node in the response |

## Timeline

Source time and timeline time are separate. A track over a 6 s source starts as one segment
`timeline [0,6) ← source [0,6)`. TRIM 1..4 yields `[0,3) ← [1,4)`; CUT of `[1,2)` then yields `[0,1) ← [1,2)` and
`[1,2) ← [3,4)`. Gain / fades / normalisation / channel operations keep the mapping. MIX keeps every input's segments
tagged with `input_index`, clipped to the first input's duration. A STEM has the same length but reports only its
members' segments, so its `provenance.sources` names no source that is not in the file. Every artifact and every output therefore carries
`output → operation → source → source range`. `SILENCE_REMOVE` applies `margin` and `min_duration` arithmetic to the
caller's ranges first (`measurements.effective_ranges` records the result); `FILLER_REMOVE` derives its ranges from
the caller's word timings and lexicon (`fillers.py`, ADR-18) and records them the same way. CONCAT places inputs one after another,
each shifted back by the crossfade, so overlapping parts carry both mappings (`input_index`).

## Operation graph and identity

Nodes: `track:<id>` (SOURCE_TRACK), implicit `op:<track>.range` / `op:<track>.gain`, and `op:<id>`. The graph rejects
duplicate ids, self references, cycles, and operations or tracks not connected to any output.

Identity (`graph.identities`): `sha256(canonical_json({kind: "source_track", source_sha256, channel_layout}))` for a
track, `sha256(canonical_json({kind: "operation", type, parameters, inputs: [identities], tool_versions}))` for an
operation. `op_id` is a label, not part of the identity. `plan_id` hashes all identities plus the outputs.

## Execution (`executor.py`)

1. Probe every source through `ffmpeg-skill/probe` (also under dry run: read-only), refuse sources without audio,
   fingerprint (sha256). A video container's SOURCE_TRACK node is executed as an extraction (`ffmpeg-skill/audio`
   to PCM WAV); an audio file's SOURCE_TRACK is the file itself.
2. Resolve outputs (workspace, collisions, existence), the work directory `<workspace>/.audio-production/<project_id>/`.
3. Plan every node: tool selection (`TOOL_FOR`), capability check against the doctor's statuses, expected segments.
   `plan` / `--dry-run` stops here and returns the plan and planned results.
4. Execute in topological order. Each node writes one PCM WAV intermediate named `<identity[:16]>.wav` next to a
   manifest `<identity[:16]>.json`; if both exist, the manifest matches the identity and input hashes and the file's
   sha256 matches, the node is `reused`. TRIM / CUT / SILENCE_REMOVE / FILLER_REMOVE run `ffmpeg-skill/cut --accurate`
   (sample precision, recorded in `measurements.cut`). MIX folds pairwise through `ffmpeg-skill/audio --music` with
   `.mixN.wav` sidecars (with `duck`, the ducked bed first, keyed by input 0, ADR-19); CONCAT is one `ffmpeg-skill/join` call; DYNAMICS one `ffmpeg-skill/audio` call with typed flags; VOICE_CLEANUP one `ffmpeg-skill/audio --voice` call (level form
   detected from the contract at planning, ADR-16).
   Sidecars are always removed; on failure the intermediate is removed too.
5. Validate every intermediate: exists, size > 0, readable, probed audio stream, codec `pcm_s16le`, duration within
   0.1 s of the expected timeline, channel count as derived from the graph, requested sample rate. NORMALIZE's
   post-normalization loudness comes from the `result` field of that same `ffmpeg-skill/loudness` call's `--json`
   response (ffmpeg-skill >= 0.12.0), not a second process — only a release whose response has no `result` gets a
   second `--measure-only` call on the output (ADR-15); with `tolerance_lufs` set, an off-target result is a
   `VALIDATION_ERROR`. A LOUDNESS_SET expands into one `LOUDNESS_VERSION` node per version
   (`op:<op_id>.<version_id>`), each verified the same way but always against `tolerance_lufs` and with no slack on
   the true-peak ceiling (ADR-23).
6. Export every output with `ffmpeg-skill/audio` to a staging file next to its target (`.<name>.staged<ext>`) in the
   requested format and validate it against `expect`; the targets are replaced only once every output passed. An output
   of a LOUDNESS_SET version is measured again (`loudness --measure-only`) and summarised in `loudness_sets`, with the `loudnorm_mode` ffmpeg-skill reported (ADR-26).
   A STEMS operation expands into one `STEM` node per stem (`op:<op_id>.<stem_id>`) that reads every input (input 0
   sets the programme's length); its sample count is checked against input 0's and summarised in `stems` (ADR-24).
   An AUTOMIX node writes every input as 16-bit mono PCM (`ffmpeg-skill/audio`, `.amN.wav` sidecars) and computes the
   gain-sharing mix in this process (`pcm.py`, ADR-29). A MIX_TRACKS with languages expands into one `LANGUAGE_MIX`
   node per language (`op:<op_id>.<language_id>`, a MIX of the floor and that language's inputs) and, when an output
   references the set, one `LANGUAGE_TRACKS` node (`op:<op_id>`, a Matroska PCM intermediate written by
   `ffmpeg-skill/audio --track`); its outputs are written again from the language mixes, straight into `mkv` or `mp4`,
   and every track's language and name are checked against ffmpeg-skill's `tracks` report (ADR-30). A pan writes each
   1-channel input as PCM (`.pancN.wav`) and places it in stereo here (`.panN.wav`) before the fold.
7. Return one response document: `ok`, `status`, `plan`, `results`, `outputs` (with provenance), `tool_runs`,
   `error?`. On the first failure the remaining nodes are `skipped`; on SIGINT / SIGTERM the running tool's process
   group is killed and the status is `cancelled`.

## ffmpeg-skill adapter (`adapter.py`)

The only module that starts a process. `locate()` finds the checkout; `info()` reads its contract
(`_contract.py --json --static`) and checks that every tool this skill uses is declared `audio_only` and that every
flag it emits exists in the tool's `input_schema` — no version window, and a `contract_version` other than `1.x` is a
doctor warning, not a refusal (ADR-15); `takes_flag()` answers whether an optional flag (`audio --overwrite`,
`loudness --measure-only`) is declared, and the executor emits it only then; `run_tool()` runs `[sys.executable, scripts/<tool>.py, *argv, --json]`
in its own process group with a minimal environment and a timeout, and parses the `{"status": "completed"|"failed"}`
document; `probe()` wraps the one read-only tool (loudness verification is read from the NORMALIZE call's own
response, not a separate call).

## Response envelope

`{"schema": "audio-production/response@1", "skill": {"id", "version"}, "ok": bool, "status": "ok|error|cancelled", ...}`.
`ok` is the field named by the ecosystem's typed error contract (`error: {code, message, retryable, details}`);
`status` mirrors media-analysis-skill's convention so an adapter written for it can read this document too. The
process exit code is `0` iff `ok`, else `errors.EXIT_CODES[code]`.

## Versioning

- Package / Skill version: `audio_production.VERSION` (`0.4.0`), carried in every document and in every intermediate manifest.
- Document schemas: `audio-production/{contract,request,response,doctor}@1`, versioned independently; within `@1`
  changes are additive only. Renaming an operation type, a parameter, or changing how an operation is realised bumps
  the minor package version (and therefore every operation identity, by design).
- ffmpeg-skill compatibility: capability detection (required tools and flags from the checkout's contract), no
  version window; checked at every run and by `doctor`, which reports the detected optional flags (ADR-15).
