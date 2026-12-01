# Decisions

- **ADR-1 Execute through ffmpeg-skill only.** No direct ffmpeg. Missing capabilities are declared gaps
  (docs/ffmpeg-skill.md), never worked around with a private ffmpeg call.
- **ADR-2 Envelope carries both `ok` and `status`.** The ecosystem's error contract for this skill asks for
  `{ok, error{code, message, retryable}}`; media-analysis-skill uses `status: ok|partial|error`. Both are present and
  consistent; exit codes are per error code, starting at 2.
- **ADR-3 No production defaults.** `target_lufs`, `true_peak_db`, silence ranges, gains are always explicit. The
  only defaults are arithmetic (`margin 0`, `min_duration 0`) and are recorded as effective parameters.
- **ADR-4 PCM WAV intermediates, one per node, named by identity.** Enables reuse, hashing and validation with a
  single probe per artifact; costs disk space (no eviction).
- **ADR-5 Implicit track nodes are visible.** `range` / `gain_db` on a track become `op:<track>.range` / `.gain`
  nodes with `implicit: true`, so provenance never hides a transformation.
- **ADR-6 Refuse rather than approximate.** MONO on mono (would attenuate), DOWNMIX on stereo, video containers,
  compressed cut sources without decoding, silent normalisation — each is an explicit error, not a best effort.
- **ADR-7 Unknown is a capability status.** Core ffmpeg filters not probed by ffmpeg-skill's doctor are reported
  `unknown` and verified by output validation, instead of being claimed `supported`.
- **ADR-8 Generic core.** No conference / speaker / presentation vocabulary in code, contract or schemas; tracks are
  generic (`label` is free text for the caller's domain layer).
- **ADR-9 Track ffmpeg-skill's contract, not its version number.** 0.9.1 added exactly the capabilities 0.9.0
  lacked (sample-accurate audio cuts, audio join, typed dynamics, extraction, FFmpeg 8 detection); the skill adopted
  them the same day and raised its minimum to 0.9.1 instead of keeping work-arounds for 0.9.0's defects.
- **ADR-10 `provides`: publish this Skill's fourteen operations as cross-repository Capability ids.** Added for
  `kajisho5/AI-video-production-OS`'s `CapabilityContract.provides` (`docs/SPEC.md` there), so a registry can
  resolve "who provides `audio.gain`" without hardcoding this repository. `model.OPERATION_TYPES` has no native
  capability-shaped id of its own (unlike video-editing-skill's `operations.OPERATIONS`), so the id per operation
  type is a new naming decision, not a mechanical derivation — it matches the ids already assigned in that
  project's own `docs/CAPABILITY_MATRIX.md`, kept here in `contract.CAPABILITY_IDS` as the single source of truth
  going forward. Every operation type maps 1:1 (`FADE_IN` / `FADE_OUT` were one shared `audio.fade` until
  2026-10-30; split into `audio.fade_in` / `audio.fade_out` because the OS registry keys capabilities by id, and a
  duplicate id made the two operations indistinguishable there). Every operation type gets an id: this Skill has a single tool (`{SKILL_ID}/run`) and
  every operation always writes a validated audio artifact through it, unlike `thumbnail-skill`'s `validate` tool,
  which produces no output and is excluded there. Additive: it adds a new top-level `provides` key derived from
  `OPERATION_TYPES` and says nothing `operations[]` doesn't already say, only indexed by Capability id instead of
  by operation type.
- **ADR-11 `contract --check` with a pinned snapshot, classifying drift as breaking or additive.** The ecosystem
  pattern (video-editing-skill `contract --check`, video-production-agent `DRIFT_KEYS`): the pinned blocks are exactly
  what the agent compares plus `operations` and `provides`, so this repository fails its own CI before a change can
  silently make the agent mark the Skill MISSING. `version` is pinned too: a bump is coordinated with the agent's
  re-pin, and additive keys (like `provides`) stay within a version. The OS specification behind `provides` lives on
  `AI-video-production-OS`'s `main`; `provides` is labelled EXPERIMENTAL here (docs/STATE.md) until a consumer there
  actually resolves it.
- **ADR-12 Cleanup is an operator flag, not a request option.** video-production-agent pins the whole `request`
  and `response` contract blocks; adding `options.cleanup` would be breaking for its pin for a purely local
  housekeeping choice. `run --cleanup intermediates` removes the project's work directory only after every output
  is exported and validated (never on failure, never outputs), reports it under a new response key `cleanup`, and is
  described by the additive contract key `cleanup`. Age / size eviction across projects stays with the operator.
- **ADR-13 `_verify_loudness` reads the NORMALIZE call's own `result`, not a second `--measure-only` process.**
  ffmpeg-skill 0.12.0 added the post-normalization measurement (`result`) to `loudness.py`'s `--json` response for
  every NORMALIZE call, closing the gap that used to require a separate `--measure-only` process purely to learn
  the achieved loudness (doubling every `loudnorm` pass). This was never a deliberate "never trust the tool's
  self-report" security measure — the second call re-ran the same tool against the same artifact it had just
  written, so it verified nothing a compromised or buggy ffmpeg-skill could not also have faked the first time; it
  was a workaround for a limitation ffmpeg-skill has since fixed. `adapter.SUPPORTED_MIN` moves to `(0, 12, 0)`
  since `result` did not exist before (ADR-9's rule: raise the minimum only once the older version is actually
  unsafe/insufficient, not kept as a permanent workaround). `adapter.measure_loudness` and the `measure_only` flag
  in `FLAGS_USED` are removed as dead code. Breaking for the pinned `ffmpeg_skill` contract block; `VERSION` bumps
  to `0.2.0` and `tests/contract/contract.json` is regenerated (video-production-agent must re-pin).
  *Superseded in part by ADR-15:* the `SUPPORTED_MIN` floor is gone; a release without `result` is verified with
  `--measure-only` when its contract declares that flag, and refused with `TOOL_ERROR` only when it declares neither.
- **ADR-14 GitHub release automation is one workflow, triggered on push to `main`, not push+tag split.**
  A commit or tag pushed by a workflow using the default `GITHUB_TOKEN` does not itself trigger another
  `on: push`/`on: push: tags` workflow (GitHub's documented anti-recursion rule) — splitting version-decision and
  tag-triggered publish into two workflows would leave the second half permanently unrun. `release.yml` instead
  does everything in one job: read `pyproject.toml`'s current version, resolve the next version via
  `release-drafter --dry-run` (labels attached by the separate `autolabel.yml`, itself `pull_request_target` so
  forked PRs still get labeled), decide whether to actually apply that resolution (`.github/scripts/compute_version.sh`
  — auto-bump fires only when the current version already equals the latest tag; otherwise a version a human
  already bumped by hand, per this repo's existing manual-bump convention for a breaking contract change, is
  respected and released as-is, never overwritten), bump `pyproject.toml` / `__init__.py` / regenerate
  `tests/contract/contract.json` (the release workflow's own bump is a version-block change like any other,
  so it must keep the pinned snapshot in sync the same way a human contributor's manual bump already has to),
  render `CHANGELOG.md` from `git log` (never from `${{ github.event.* }}` or a marketplace action's text output
  spliced into a `run:` block — the known GitHub Actions script-injection pattern; `git log` output only ever
  becomes a shell variable or file content, never re-parsed as script source — verified against a fixture commit
  message containing `$(...)` and backticks), tag, create the GitHub Release, and publish to PyPI only when
  `PYPI_API_TOKEN` is set (absent: tag and Release still happen, publish is silently skipped, never a hard
  failure). The three scripts behind this were each exercised against an isolated git fixture before being wired
  into the workflow, which is how two real bugs were caught: a version-line regex missing `re.MULTILINE` (matched
  nothing, ever, against multi-line file content) and `re.subn(..., count=1)` always reporting exactly one
  replacement regardless of how many lines actually matched, making the "reject an ambiguous version string"
  check never triggerable. Needs two things only a human can grant before it can push to `main`: `contents: write`
  for the default token (Settings → Actions → General → Workflow permissions) and, if `main` has branch
  protection, an allowance for Actions to push to it directly (see docs/STATE.md PLANNED).
- **ADR-15 ffmpeg-skill compatibility is capability detection; there is no version window.** The adapter refused
  every ffmpeg-skill outside `[0.12.0, 1.0.0)`, so ffmpeg-skill 1.x / 2.x ("ffmpeg-skill 2.10.3 is outside the
  supported window") was rejected even though each tool and flag this skill emits is still declared there, and
  ffmpeg-skill keeps `contract_version` at `1.0` across 0.x, 1.x and 2.x, so the number says nothing about what
  changed. Measured differences between 0.12.2 and 2.10.3 that touch this skill: (1) from 1.10 an existing output
  is refused without `--overwrite`, a flag older releases reject — detected from `audio`'s `input_schema` and
  emitted on export only when the request set `overwrite: true` (intermediates are deleted before each tool call,
  so they never need it); (2) a `--measure-only` document moved its numbers under `measured` — read from the top
  level, `result` or `measured`. 2.0's other breaks (`--crf` → `--quality`, `scripts/_common/` package, probe's `hdr`
  meaning) do not touch this skill: it emits no `--crf`/`--quality`, imports nothing from ffmpeg-skill and reads no
  `hdr`. Rules: required capabilities go in `FLAGS_USED` and are checked flag by flag (that check is what refuses
  0.9.0, which lacks `--audio-stream` and the dynamics flags — no version comparison is needed for it); a capability
  whose absence has a working older behaviour goes in `OPTIONAL_FLAGS_USED` and is used through `takes_flag()`;
  `contract_version` other than `1.x` is a doctor warning, not a refusal; no upper bound, ever. `doctor` reports the
  detected optional flags. CI runs every cell against commit `336e0c4` (0.12.2) and ffmpeg-skill `main`, daily too,
  so a new ffmpeg-skill release is exercised without a commit here. Pinned by `tests/test_ffmpeg_skill_compat.py`.
  Breaking for the pinned `ffmpeg_skill` contract block (`version_window` removed, `compatibility` and
  `optional_flags_used` added): `VERSION` bumps to `0.4.0`, video-production-agent must re-pin.
- **ADR-16 VOICE_CLEANUP wraps `ffmpeg-skill/audio --voice` as a typed level, detected from the contract.** The
  speech chains ffmpeg-skill ships (light / medium / strong, see docs/ffmpeg-skill.md) are exposed as one operation
  with one required enum `level` and `audio_stream` — nothing else, because `--voice` takes nothing else: inventing
  a strength or cutoff here would be a parameter the engine never receives. `level` has no default (ADR-3: the
  caller decides; ffmpeg-skill's own bare-flag default `medium` is not taken over). The flag changed shape in
  ffmpeg-skill 1.13 (boolean switch → `light|medium|strong`, bare = medium, byte-identical chain), and CI runs both
  shapes (0.12.2 and `main`), so `voice` is a required flag in `FLAGS_USED` and the form is chosen per run from the
  located contract's `input_schema` (`enum` present → `--voice <level>`; boolean → bare `--voice`, `medium` only).
  A level the located ffmpeg-skill cannot run is refused at planning (dry run included) with `TOOL_ERROR`
  `voice_level_unsupported`, `retryable: false`, `details.available_levels` — never silently substituted by the
  medium chain, and never by a version comparison (ADR-15). `--denoise` / `--denoise-strength` are never emitted
  with `--voice` (audio.py ignores them under `--voice`). The medium / strong chains contain afftdn with a fixed
  `nf=-25`, inside afftdn's valid [−80, −20]; there is no caller-controlled value that could reach the out-of-range
  `nf` that NOISE_REDUCTION's `strength_db` < 20 produces (recorded as a separate PLANNED item, not changed here).
  Required capabilities list every filter any level may use (`highpass`, `deesser`, `afftdn`, `acompressor`,
  `alimiter`), as DYNAMICS lists all three stages. Provenance: the operation's `parameters` (`level`), the
  `measurements.voice_cleanup` record of the flag form actually passed, and ffmpeg-skill's observed ffmpeg command
  (the full filter chain) in `tool_commands_observed`. Capability id `audio.voice_cleanup`. Adding an operation
  is breaking for pinning agents (docs/contract.md): `tests/contract/contract.json` is regenerated, and the version
  is bumped by the release workflow from the PR label (ADR-14), not by hand.
- **ADR-17 NOISE_REDUCTION `strength_db` is 20..60, the range afftdn can run.** ffmpeg-skill's `--denoise-strength S`
  becomes afftdn `nf=-S`, and afftdn accepts a noise floor only in [−80, −20] dB (FFmpeg 6.1 refuses `nf=-15`,
  docs/ffmpeg-skill.md), while ffmpeg-skill's own flag accepts 10..60. The schema minimum of 10 therefore let
  10 ≤ strength_db < 20 pass validation and fail at run time with `TOOL_ERROR` after earlier steps had already run.
  The minimum is now 20 (`model.NOISE_REDUCTION_STRENGTH_DB`), so the contract only declares values that execute;
  10..19.99 is refused at validation (and so by `validate`, `plan` and `run --dry-run`, before any tool runs) with
  `INVALID_REQUEST`, `details {field, min, max}` like every other range error, and a message that names afftdn's range
  so a caller sees why. Rejected: clamping to 20 (silently runs something other than what was asked, ADR-3) and
  remapping strength to a different `nf` (the engine's mapping is ffmpeg-skill's; a fix there, if it ever narrows its
  own flag, needs nothing here). This narrows a pinned operation's `parameters`, which docs/contract.md classifies as
  breaking for a pinning agent: `tests/contract/contract.json` is regenerated and the agent must re-pin. It is still
  released as a fix (patch, label `fix`), not a minor: no request that could ever succeed is refused, the only
  requests newly refused are ones that always failed, and video-production-agent already refused 10..19.99 itself
  (its ADR-063), so its `0.4.x` range check keeps accepting the release. VOICE_CLEANUP is unaffected (fixed `nf=-25`,
  ADR-16).
- **ADR-18 FILLER_REMOVE cuts at caller-supplied word timings against a caller-chosen lexicon; it never transcribes.**
  Filler removal belongs to this skill (`ecosystem.json`: "filler and silence removal"), speech recognition to
  transcription-skill, so the operation takes the words with their times in the request: `words: [{start, end, text,
  confidence?}]`, or a `transcription-skill/transcript/0.1` document as `transcript` (exactly one of the two; times on
  the operation's input timeline). Missing timestamps are refused, never estimated: a word without `start` / `end`, no
  words at all, or a transcript segment whose `words` is null (transcribed without word timestamps) is `INVALID_REQUEST`
  with `details.reason: word_timestamps_missing` (the transcript case names the segments); a caller that accepts partial
  coverage passes `words` for the segments that have them. From the transcript only `schema`, `segments[].words` and
  the identifying `id` / `asset_id` / `language` are read (the rest is that skill's document, validated by it); the
  effective parameters keep the extracted `words` plus that reference, so the identity depends on the words, not on
  the transcript's unrelated fields. `lexicon {presets?, words?, keep?}` is required with no default (ADR-3): the
  presets `ja` / `en` hold only hesitation sounds (えー, えーと, えっと, あのー, うーん, ... / um, uh, erm, hmm, ...);
  words that are also ordinary words in running speech (あの, その, まあ, なんか, like) are left out because cutting them
  cuts real sentences, and a caller adds them through `words` deliberately. Matching is exact on a normal form (NFKC,
  case-folded, punctuation and whitespace dropped, ー / 〜 / ~ unified and collapsed); a run of up to 3 touching tokens
  (gap <= 0.05 s) counts as one word because speech engines split Japanese into sub-word tokens ("えーと" as "えー" +
  "と"), and the longest run wins. Each filler becomes `[start - pad, end + pad]` (`pad` 0..0.5, default 0), never
  reaching into the neighbouring word; consecutive fillers with no word between them merge when at most `merge_gap`
  apart (default 0: only touching ranges merge); a real word in the gap never merges. This is arithmetic on the
  caller's data (`fillers.py`, pure), recorded in `measurements.filler_remove` (matched words, ranges, removed
  seconds, effective lexicon) and `measurements.effective_ranges`. Lowering reuses the CUT path: `ffmpeg-skill/cut
  --segments <kept ranges> --accurate`, sample-accurate (the integration fixture checks the exact sample count).
  `declick_ms` maps to `cut --declick-ms` (fades at each join, no duration change: a fade-out / fade-in, not an
  overlapping crossfade, so the kept audio stays sample-aligned); omitted, nothing is passed and ffmpeg-skill's own
  behaviour applies (20 ms on releases with the flag, none on 0.12.2); `0` needs nothing; a value above 0 on an
  ffmpeg-skill whose contract lacks `declick_ms` is refused at planning (`TOOL_ERROR`, `reason:
  ffmpeg_skill_flag_missing`, `retryable: false`) instead of silently running butt joins. Rejected: running
  ffmpeg-skill's own `silence --filler` (it also removes silences, decides with its own heuristics, and reads a file
  rather than the request), and doing ASR here. Capability id `audio.filler_remove`; `keeps_timeline: false`.
- **ADR-19 MIX ducks one bed under input 0 through `ffmpeg-skill/audio --duck`, detected from the contract.** The
  roadmap's "MIX ducking / effects": `MIX.duck {input, amount_db, threshold_db?, attack_ms?, release_ms?}` names the
  one input that is lowered (sidechaincompress keyed by input 0) — exactly what `--music X --duck` does in one
  ffmpeg-skill call, where the key is that call's main track. The ducked bed is therefore folded first, with input 0
  as the main track; the other inputs are summed afterwards un-ducked. `amix normalize=0` makes the sum independent
  of the fold order, so that reordering changes nothing else. More than one ducked bed is not offered: a later fold's
  main track already contains the first bed, so it could not be keyed by input 0 alone. Effects are the inputs that
  are not ducked: ffmpeg-skill's `--effects` is the same graph (`volume`, then `amix normalize=0`, never ducked) as
  one more `--music` fold, so it adds no capability here and is not emitted (one code path instead of two).
  `amount_db` is required (ADR-3); threshold / attack / release left out keep ffmpeg-skill's defaults (-26.02 dBFS,
  20 ms, 400 ms; fixed in 0.12.2), visible in the observed command. Ranges are those audio.py checks for
  sidechaincompress (0..60 dB, -60..0 dBFS, 0.01..2000 ms, 0.01..9000 ms). Input 0 and the ducked input must be
  unmuted (validation). All duck flags are optional flags (`OPTIONAL_FLAGS_USED`), because a MIX without duck needs
  none and 0.12.2 declares only `--duck` / `--duck-amount`: a flag the request needs and the located contract does
  not declare is refused at planning, dry run included, with `TOOL_ERROR` `ffmpeg_skill_flag_missing` and
  `details.missing_flags` — never a version comparison (ADR-15), never a silently dropped knob. `measurements.duck`
  records the parameters and the flags passed. MIX's `required_capabilities` are deliberately unchanged
  (sidechaincompress is a core filter ffmpeg-skill's doctor does not list, like amix; and that list is a field
  video-production-agent treats as fatal drift). Both changes are additive for the agent: a new operation and a new
  optional MIX parameter (`parameters` is not in its fatal drift set), no change to `errors`, `request`,
  `response`, `provenance` or `execution`; `tests/contract/contract.json` is regenerated and the release stays
  `0.4.x` (no `feature` label), which video-production-agent's range check accepts.
- **ADR-20 The CLI's JSON boundary is UTF-8 in and ASCII out, independent of the console code page.** FILLER_REMOVE
  brought the first non-ASCII text into the contract (`filler_lexicons`) and into requests (えー). Windows consoles
  encode stdio through cp1252, so `skill --json` crashed writing the contract and a request with Japanese words could
  not be read (Windows CI). The request document is read from `sys.stdin.buffer` and decoded as UTF-8 (RFC 8259; a BOM
  is tolerated, anything else is `INVALID_REQUEST`), and every JSON document is written with `ensure_ascii=True`
  (non-ASCII as `\u` escapes), so any consumer parses the same document on any code page; human-readable output
  uses `errors="backslashreplace"`. A caller must send the request as UTF-8 bytes.
- **ADR-21 ffmpeg-skill 3.0.0 is accepted (its `contract_version` 2.0); the Python 3.9 job tests the last 2.x.**
  ffmpeg-skill 3.0.0 (`1dc2f52`) declares `contract_version` 2.0 where every earlier release declared 1.0. The
  registry range `>=1.0 <2.0` excluded it, and `doctor` warned that the number differed. 3.0 also drops Python 3.9
  and FFmpeg 5.x and changes `cut.py`'s defaults.
  - *What changed for `cut.py`, the one tool here it touches.* The edit list is now kept on a stream copy,
    `--vfr-guard` defaults to `sampled`, SDR HEVC is kept as HEVC, and `precision` is the least exact segment's.
    That last change differs from 2.x only for an audio-only `--segments` join of copied and re-encoded parts.
    This skill always passes `--accurate`, so every part is re-encoded: no stream copy, no edit list, no HEVC
    video, and `precision` (copied into `measurements.cut`) means the same on both. No flag in `FLAGS_USED` was
    removed. The full suite (135 tests, real media included) passes against 3.0.0 on Python 3.11 with ffmpeg 6.1.1.
  - *Decision.* `adapter.KNOWN_CONTRACT_VERSIONS = ("1.0", "2.0")`. `dependencies[].version_range` becomes
    `>=1.0 <3.0`, and only a `contract_version` outside the known majors is warned about.
    `ffmpeg_skill.contract_version` stays the oldest (1.0), where the range starts. Still reported, never gated on
    (ADR-15).
  - *Python 3.9* stays supported by this skill (`requires-python >=3.9`). ffmpeg-skill 3.x does not support it, so
    the CI job on Python 3.9 runs the last 2.x, 2.24.1 (`a2c8433`), pinned, instead of main. A new job runs 3.0.0
    (`1dc2f52`, pinned) on Python 3.11.
  - *Re-pin.* `dependencies` changes, so video-production-agent sees the new range when it re-pins (agent side).
- **ADR-22 Releases: a Dependabot pull request cannot raise the release level; v1.0.0 stays.** #30 (a
  Dependabot bump of release-drafter from 6.4.0 to 7.10.0) was merged carrying the label `major`. Dependabot puts
  that label on a pull request whose *dependency* moved a major version, as soon as a label named `major` exists
  in the repository; `.github/release-drafter.yml` maps the same label to a major bump of this product, so the
  release workflow resolved 1.0.0 from 0.4.10 and tagged it, although the only change was a CI pin.
  - *Decision.* Before release-drafter resolves the version, `release.yml` runs
    `.github/scripts/dependabot_release_labels.py`: on every pull request authored by `dependabot[bot]` it removes
    `major`, `breaking`, `minor`, `feature` and `enhancement` unless the newest `labeled` event for that label was
    made by a person. Pull requests by anyone else are not touched, so the rule in `release-drafter.yml` stands: a
    major release happens only when a person applies the label, on a Dependabot pull request too. The job's token
    has `pull-requests: write` for this; a failed API call fails the release instead of resolving from labels that
    were not checked.
  - *Rejected.* A `labels:` list in `dependabot.yml`: it sets Dependabot's default labels, it is not documented to
    stop the semver label added on top, and a later edit of that file would reopen the hole unnoticed. Removing the
    label when it is applied (in `autolabel.yml`): a missed or failed run would go unnoticed until the next
    accidental release.
  - *v1.0.0 stays.* It was not meant as a major release (no breaking change went into it), but its tag and GitHub
    Release are public, so it is kept and the 1.x line continues from it; the version files and the v1.0.0
    CHANGELOG entry are unchanged. From here on a major release happens only when a person applies the label.
  - *Tests.* `tests/test_release_labels.py`.
  - *Release.* A patch release (1.0.1).
- **ADR-23 LOUDNESS_SET: several delivery loudness versions of one master in one run (roadmap step 9).**
  - *Shape.* One operation, one input, `versions` (1..8) and a required `tolerance_lufs`. Each version names a
    profile (`ebu_r128` −23 LUFS / −1 dBTP, `atsc_a85` −24 LKFS / −2 dBTP, regional `arib_tr_b32` −24 LKFS / −1 dBTP)
    or states `target_lufs` + `true_peak_db` (a streaming platform's own value, e.g. −14 / −1). No profile and no
    target is a default; a regional profile is only used when a version names it.
  - *Graph.* The set expands into one implicit node per version, `op:<op_id>.<version_id>` of type
    `LOUDNESS_VERSION`, each a two-pass loudnorm of the same input through `ffmpeg-skill/loudness` (identical argv to
    NORMALIZE). The set itself has no artifact: referencing `op:<op_id>` is refused with the list of its versions, so
    a streaming and a broadcast version cannot be swapped by referencing "the" loudness output. Every version must be
    delivered (an unreferenced version is an unconnected operation, as for any op), and only outputs may reference a
    version (`loudness_version_not_terminal`): an operation after it would change what its measurement vouches for.
  - *Verification.* Each version is measured (the call's own `result`) and refused unless within `tolerance_lufs` of
    its target and at or under its ceiling with no slack (NORMALIZE allows +0.5 dB). Each delivered output of a
    version is measured again with `loudness --measure-only` (a lossy encoder can raise the true peak) against the
    same rules (`loudness --measure-only` is required at planning for a set). The response carries `loudness_sets` (per version: target, ceiling,
    profile, the intermediate's measurement, every output's measurement).
  - *Outputs are committed together (all outputs, not only a set's).* Every output is written to a staging file next
    to its target (`.<name>.staged<ext>`), validated (and measured), and the targets are replaced only once every
    output passed. A failing output therefore leaves no output of the run behind and never replaces a pre-existing
    target set to `overwrite: true`; before, outputs exported ahead of the failing one stayed in place.
  - *Rejected.* A limiter stage before loudnorm through `audio.py --limit`: ffmpeg-skill's alimiter is not
    latency-compensated and shifts the audio by its look-ahead (measured: 239 samples at 48 kHz), which would put a
    delivery version out of sync with picture. A master whose crest factor keeps a target out of reach under the
    ceiling is refused, naming the version; the gap is handed to ffmpeg-skill (docs/ffmpeg-skill.md).
  - *Contract.* An operation added (`LOUDNESS_SET`, capability `audio.loudness_set`), the tools' `verification`
    text, and additive `loudness.profiles`; the agent must re-pin before it can plan it. Measured (FFmpeg 6.1, the
    `programme.wav` fixture, −20.5 LUFS / −8.0 dBTP): −14 / −1 → −14.02 LUFS, −1.45 dBTP; EBU R128 → −23.02, −10.45;
    ATSC A/85 → −24.02, −11.45, the same on the delivered files.
- **ADR-24 STEMS: the inputs of a mix written as stem files that sum to it (roadmap step 8).**
  - *Shape.* The inputs and `levels` of a MIX (2..8 inputs) plus `stems`: 1..8 stems, each `{stem_id, inputs, role?}`
    (`dialogue` / `music` / `effects` / `other`, recorded only), with every input in exactly one stem. So the stems
    always sum to the whole mix. `mute` is refused (an input that is not heard is left out of the inputs), and so is
    `duck`: a ducked bed alone cannot be written through ffmpeg-skill (its sidechain output is already summed with
    the key).
  - *Graph.* One implicit `STEM` node per stem, `op:<op_id>.<stem_id>`, reading every input of the operation: input 0
    is the programme and sets the length, as MIX does (amix `duration=first`). The operation itself has no artifact.
    A reference to `op:<op_id>` is refused and the error lists the stems.
  - *Execution.* A stem with input 0 folds its members onto input 0 with `audio --music --music-volume`, exactly as
    MIX does. A stem without input 0 runs `audio <input 0> --replace <first member> [--gain]` on its own:
    ffmpeg-skill pads or trims the member to input 0's duration. The other members are folded on top of that sidecar
    through `--music`. In one call, amix `duration=first` would end them where the replacement ends.
  - *Checks.* Each stem's sample count must equal input 0's, on the intermediate and on the delivered file
    (`VALIDATION_ERROR` `stem_length_mismatch`). A stem is delivered as wav / flac only (`UNSUPPORTED_FORMAT`
    `stem_needs_lossless`): a lossy encoder changes the sample count and the sum. Every fold writes 16-bit PCM, so a
    stem that reaches full scale is clipped, and where it clips depends on the grouping. A stem whose true peak
    (`loudness --measure-only`, required at planning) reaches 0 dBTP is therefore refused (`stem_clipped`). A MIX
    that clips is the MIX's own concern.
  - *Not provided.* One multitrack WAV / MOV with named tracks: ffmpeg-skill has no multitrack writer, so the gap
    is handed over (docs/ffmpeg-skill.md). Separate files work without it.
  - *Contract.* An operation added (`STEMS`, capability `audio.stems`) and the optional flag `audio.replace`; the
    agent must re-pin. Measured (FFmpeg 6.1, `keyed.wav` 6 s dialogue at −2 dB, `longbed.wav` 8 s music at −6 dB,
    `sfx.wav` 4 s effects at −3 dB): three stems of 288000 samples each, like the mix, whose sum differs from the
    MIX output by at most 1 LSB of 16-bit PCM (−90.3 dBFS), against a limit of −60 dB.

- **ADR-25 Words that are also ordinary words stay out of the filler presets; they are an opt-in list (roadmap step 13).**
  - *The difference.* ffmpeg-skill `silence --filler`'s built-in Japanese list has あの / その / まあ / なんか, which
    the `ja` preset leaves out because each is also a content word (ADR-18, `fillers.py`). That tool marks the same
    four as ambiguous and warns when it removes one. The `ja` preset has あー / うーん / んー, which that list lacks.
    The agent does not call `silence --filler`, so the two lists never meet in one run.
  - *Choice.* Keep both lists as they are and say why; do not ask ffmpeg-skill to change its list (it is treated
    as complete, and its tool also decides silences on its own, which this skill does not use). The four words are
    added here as an opt-in list, `ja-ambiguous` (`fillers.OPT_IN_LISTS`). It is not a preset and has no default.
    The contract publishes it in `filler_lexicons.opt_in` and a caller copies it into `lexicon.words`, so the
    request text itself names the ordinary words it lets the run cut.
  - *Why not a preset name.* A new `lexicon.presets` value would change FILLER_REMOVE's pinned `parameters` (the
    preset enum), and video-production-agent would have to re-pin. `filler_lexicons` sits outside the pinned blocks,
    so this change is additive. A later preset can still be added if a consumer asks for one.
  - *Reporting.* Every matched filler whose text is in an opt-in list, however the caller chose it, is a warning
    (`removed 'あの、' at 0.0s; it is also an ordinary word`) and an entry of `measurements.filler_remove.ambiguous`
    (`text`, `start`, `end`, `list`).
  - *What is cut.* Matching is on tokens, not meaning. A token, or a run of touching tokens, equal to one of the
    words is cut wherever it occurs: as a filler, and as a content word that arrives as its own token
    (`あの` + `人`). A content word inside a longer token (`あの人`, `その日`, `まあまあ`) is kept. The fixture
    `ambiguous.wav` has each word used both ways. With the list, the nine tokens equal to one of the words go, and
    192000 samples (4.0 s) remain at the quiet words' −20 dBFS, with nine warnings. With the `ja` preset alone,
    nothing is cut.
  - *Default.* No lexicon is a default; `en` is now listed first in `filler_lexicons.presets`. Japanese-specific
    words are reachable only by naming them.

- **ADR-26 Every loudness measurement reports the mode loudnorm ran in (`loudnorm_mode`).**
  - *Why.* loudnorm runs its second pass in linear mode (one gain) only while the input's range is within the LRA
    target and a linear gain keeps the true peak under the ceiling. Otherwise it falls back to dynamic mode, which
    compresses the range. A wide-range input therefore comes back compressed, not only louder or quieter.
    `loudness_sets` gave no sign of this. ffmpeg-skill/loudness reports it as `result.loudnorm_mode`.
  - *Shape.* `measurements.loudness.loudnorm_mode` on every NORMALIZE and LOUDNESS_SET version, and
    `loudness_sets[].versions[].loudnorm_mode`. The name and values (`linear`, `dynamic`) are the same as in
    ffmpeg-skill, so a consumer can read either. The value is `null` in a plan and when the located ffmpeg-skill does
    not report it (releases before 3.6.7). Any other value is also read as `null`.
  - *Source.* The value comes from ffmpeg-skill's own response (`executor.LOUDNORM_MODES`). This skill runs no ffmpeg
    and parses no filter output (ADR-1), so it cannot read loudnorm's `normalization_type` itself. ffmpeg-skill
    derives the mode by loudnorm's own rule, and its tests check that against `normalization_type`. This skill
    infers no mode from the measured numbers: on an older ffmpeg-skill the field is `null`, never a guess.
  - *Verification.* `test_loudness_set_reports_the_loudnorm_mode_of_every_version` runs `wide.wav`. That fixture
    is a 24 s tone alternating every 4 s between two levels 18 dB apart (LRA 18.0 LU). The test runs it through two
    versions and compares each reported mode with the `normalization_type` that ffmpeg's loudnorm prints for the
    same second pass (pass 1, then `linear=true:print_format=json`, run by the test). Measured on FFmpeg 6.1 with
    ffmpeg-skill 3.8.7, at −23 LUFS / −1 dBTP:

    | LRA target | mode | result |
    |---|---|---|
    | 11 LU (ffmpeg-skill's default) | `dynamic` | −22.68 LUFS, −17.31 dBTP, LRA 15.0 LU |
    | 20 LU | `linear` | −22.96 LUFS, −19.72 dBTP, LRA 18.0 LU |

    The steady-tone fixtures (`programme.wav`, LRA 0) also come back `dynamic`: loudnorm treats a measured range of
    0 as unusable for linear mode.
  - *Contract.* Additive: a new key, `loudness.loudnorm_mode`, outside the pinned blocks (`contract --check`:
    `additive`), and new response keys. No request field changed and no verification rule changed. A dynamic-mode
    version is still delivered when it measures within `tolerance_lufs` and at or under its ceiling.

- **ADR-27 MIX duck is checked through ffmpeg-skill's `audio.duck` report, not through the filter it builds.**
  - *What broke.* The integration test asserted that a ducked MIX's `tool_commands_observed` contained
    `sidechaincompress`. ffmpeg-skill main (3.8.x on, #516, audit A134) builds the duck with `sidechaingate`, so the
    `ffmpeg-skill main` cells failed although the bed was still lowered as asked. Which filter ffmpeg-skill uses is
    its own implementation; its contract documents the `audio.duck` object (`amount_db`, threshold, ratio, attack,
    release actually used).
  - *Choice.* The executor records that object as `measurements.duck.engine_report` whenever the located
    ffmpeg-skill's `--json` document carries `audio.duck` (capability detection, ADR-15: 0.12.2 has no `audio`
    block and gets no key). The test checks the depth ffmpeg-skill reports against the one asked, and keeps the
    band-level measurement as the evidence on every ffmpeg-skill. Nothing is refused that ran before.
  - *Contract.* Additive: one new key inside `measurements`, outside the pinned blocks; no version bump is required.

- **ADR-28 The release job tests its commit before pushing it; chore / ci / docs / test pull requests release nothing (Velisa ADR-023, D37).**
  - *What broke elsewhere.* The release commit is pushed with the default token, so no workflow runs on it on main.
    On 2026-11-19 two skills' mains broke this way (sound-design-skill, hyperframes-skill). Also, every merged pull
    request released a patch, `ci:` changes included.
  - *Choice.* The release job commits and tags locally, then runs `tests/test_unit.py`, `tests/test_contract_file.py`,
    `tests/test_release_labels.py` and `tests/test_release_scripts.py` on that commit (the tests that need no FFmpeg or
    ffmpeg-skill). Only then does it push. `.github/scripts/release_gate.py` (read by `compute_version.sh` as
    `RELEASABLE`) lets a push release only when a pull request merged since the tag carries a release-level label or
    no label at all. A pull request labelled only chore, ci, documentation, docs, test or maintenance releases nothing.
    This is imagemagick-skill's rule. release-drafter's `default` accepts only major, minor or patch, so the gate runs
    first, and chore / maintenance / ci / docs no longer map to a patch.
  - *Contract.* Unchanged.

- **ADR-29 AUTOMIX: a gain-sharing mix of microphone inputs, computed in this process.**
  - *Need.* A discussion recorded one microphone per person: the microphones that are not carrying the sound add
    their own noise and the room twice over (bleed) unless they are turned down while someone else talks.
  - *Engine check.* ffmpeg-skill (4.8.2, read 2026-11-26) has no time-varying gain: `audio.py --duck` lowers one bed
    keyed by one main track, `--gate` gates one track on its own level, `--music` sums at fixed levels. None shares
    one gain budget across N inputs. The only ways through ffmpeg-skill would be cutting every input into short pieces
    at fixed gains (thousands of `cut` / `join` calls, with steps at every joint), or asking ffmpeg-skill for a new tool.
  - *Choice.* Each input is written as 16-bit mono PCM by `ffmpeg-skill/audio` (`--mono` for a 2-channel input), and
    `pcm.py` computes the mix with the Python standard library (no new dependency, no process, no ffmpeg of its own).
    The rule: an input's gain is its level minus the power sum of every shared input's level, in dB, so the shared
    gains always sum to 0 dB (power). One input carrying the sound is at 0 dB and the others are as far down as their
    level is below it; two equal talkers are at -3 dB each; in a pause N inputs are at -10*log10(N) each and the mix
    keeps the noise of one input. The number-of-open-inputs attenuation is the rule itself. Levels are mean squares
    over 5 ms hops, smoothed with `window_ms`, and slew at most half `max_gain_rate_db_per_s`, so no gain moves faster
    than the stated rate (the power sum moves no faster than the fastest level). `pinned` inputs stay at `gain_db`;
    `weight_db` scales a noisy input's level; `hold_below_dbfs` freezes the levels while everything is quiet, so the
    last open input stays open. Both `window_ms` and `max_gain_rate_db_per_s` are required: no production default.
    The inputs are read and the mix written in blocks, so memory stays bounded on hour-long recordings; a short last
    hop gets its own (shorter) slew budget.
  - *Measured* (tests/test_automix_languages.py, three 12 s microphones, bleed -15.4 dB, self-noise -53 dBFS; gains read
    from each microphone's own marker tone in the mix): the talking microphone -0.2..-0.3 dB, the two others -15.4..-16.0
    dB; shared gains summed -0.06..+0.04 dB; pauses -4.9 dB each (-10*log10 3 = -4.77), the mix's noise that of one
    microphone; measured maximum gain rate 268 dB/s against 400 stated. 12 s of three inputs take 0.5 s.
  - *Contract.* Additive: one operation (`AUTOMIX`, capability `audio.automix`) and the `in_process` key.
    `si contract-diff`: additive, minor.

- **ADR-30 MIX_TRACKS: a pan per input and one language-tagged track per language.**
  - *Need.* Simultaneous interpretation (the floor sound with a Japanese and an English interpreter) or a dub beside
    the original sound, delivered as one file whose tracks a player can choose by language; and placing mono inputs
    in a stereo mix.
  - *Engine check.* ffmpeg-skill 4.x `audio.py --track/--track-name/--track-lang` (#420) writes one audio stream per
    file, named and tagged, into `.mkv` (PCM, as `pcm_s24le`), `.mp4` (AAC) or `.mov`. There is no pan flag, so a pan
    is computed in this process (`pcm.pan_mono`, constant power: 0 is -3.01 dB per side, as ffmpeg-skill's `--stereo`
    of a mono track) on 16-bit PCM that `audio.py -o x.wav` wrote.
  - *Why a new operation and not MIX parameters.* `si contract-diff` compares the `operations` array item by item, and
    its items have no id key, so any change to MIX's entry (a new parameter, even a description) reads as the entry
    removed and a new one added: breaking, which on 1.x needs a major release. MIX_TRACKS is the same fold with the
    same levels and duration, plus `levels[].pan` and `languages`; MIX's entry is byte for byte what it was.
  - *Choice.* `languages: [{language_id, language (ISO 639-2), title?, inputs}]`: the floor is input 0 and every input
    no language names; each language mix is the floor plus that language's inputs (`op:<op_id>.<language_id>`, any
    format). An output of `op:<op_id>` itself writes every language as one track, in order, and only to `mkv` / `mp4`;
    these two formats are refused anywhere else. The track tags ffmpeg-skill reports (`tracks`) are checked against
    the languages asked. Without the three `--track` flags in the located contract the set is refused at planning;
    a language mix alone still runs there. No duck in MIX_TRACKS.
  - *Measured* (tests/test_automix_languages.py): floor 1 kHz at -12 dB, Japanese interpreter 440 Hz, English 220 Hz:
    two tracks tagged `jpn` / `eng` with their names, each with its interpreter 12.0 dB above the floor and the other
    language's interpreter more than 40 dB further down, in `mkv` (pcm_s24le) and `mp4` (AAC). Pan -1 / 1 / 0: the
    left input at 0.0 dB on the left and more than 30 dB down on the right, the centre input -3.0 dB on both sides.
  - *Contract.* Additive: one operation (`MIX_TRACKS`, capability `audio.mix_tracks`), output formats `mkv` / `mp4`,
    three optional `audio` flags, the `language_tracks` key and response key. `si contract-diff`: additive, minor.


- **ADR-31 A track set's --track call: a stream-less input, every language one --track.**
  - *Need.* A MIX_TRACKS with one language must write one named, language-tagged track. 1.5.0 passed language mix 0
    as the input and each other one as `--track`, so one language gave `--track-name` / `--track-lang` with no
    `--track`, which ffmpeg-skill/audio refuses ("--track is off but --track-name / --track-lang was given"): a
    TOOL_ERROR at run time that the dry run did not show.
  - *Engine check* (ffmpeg-skill 4.15.0, `write_tracks`): the tracks are the input's sound when it has one, then each
    `--track` file; an input with no audio stream and no picture adds nothing. An FFmpeg metadata file
    (`;FFMETADATA1`, no stream) is such an input: `audio.py none.ffmeta --track ja.wav --track-name Japanese
    --track-lang jpn -o x.mkv` writes one track tagged `jpn`, named `Japanese`, in `.mkv` and `.mp4`. Its
    `--track-name` / `--track-lang` count has to match the `--track` count only from above; this skill always passes
    one value of each per track.
  - *Choice.* Every track set (one language or several) is written the same way: the input is that stream-less file,
    written in the work directory next to the set's intermediate (`<id>.nostreams.ffmeta`) and removed after the
    call, and every language mix is one `--track`, in order. The argv is checked at planning, dry run included,
    against ffmpeg-skill's two rules (`executor.track_argv_problem`): names / languages only with a `--track`, one of
    each per track. No ffmpeg call of this process; the file holds no media.
  - *Requested from ffmpeg-skill:* `--track-name` / `--track-lang` without `--track` naming and tagging the input's
    own sound (track 0), which would make the stream-less input unnecessary.
  - *Measured* (tests/test_automix_languages.py): one language (floor 1 kHz at -12 dB, interpreter 440 Hz): one track
    tagged `jpn` with its name, the interpreter 12.0 dB above the floor, in `mkv` and `mp4`; the dry run passes and
    writes nothing; two languages as before (ADR-30).
  - *Contract.* Unchanged (same flags, same keys); a patch release.

- **ADR-32 MIX_AT: each input placed at a start time on the programme's timeline.**
  - *Need.* video-production-agent's YouTube editing pass puts the effects of a sound-design `sfx-cues@1` cue sheet
    (whoosh on a cut, pop on an emphasis caption) at the cue times. MIX and MIX_TRACKS begin every input at 0, so a cue
    could not be placed. The cue sheet's `cues[]` already carry what a mix needs: `start` (seconds, clamped at 0, with
    `file_offset` for the part of a file that would come before 0), `gain_db` and `file`.
  - *Engine check* (ffmpeg-skill 4.27.0): `audio.py` has no start offset for `--music` / `--effects` / `--track`
    (`adelay` exists only inside other tools). Requested: ffmpeg-skill #816. Meanwhile the shift is done here, as for
    the pan: the input is written as 16-bit PCM by `audio.py -o x.wav`, `pcm.delay` writes `round(start x rate)`
    samples of silence in front of it (rate = the file's own), and the fold goes on as in MIX.
  - *Why a new operation and not a MIX parameter.* The same reason as ADR-30: any change to MIX's or MIX_TRACKS's
    entry reads as breaking in `si contract-diff`. MIX_AT is the MIX_TRACKS fold (levels with `pan?`, no duck, no
    languages) plus a required `starts: [seconds]`, one per input, `starts[0]` = 0 (input 0 is the programme and sets
    the duration). MIX and MIX_TRACKS are byte for byte what they were: the same request gives the same output bytes
    (measured, sha256 equal against main for a MIX and a MIX_TRACKS).
  - *Choices.* A cue's `file_offset` is not a MIX_AT field: TRIM the effect first (a TRIM is already exact). An input
    is referenced once per operation, so each cue is its own track over the effect's source, and more than 8 cues
    (`MAX_MIX_INPUTS`) are several MIX_ATs folded by a MIX. A start at or after the end of the programme is refused at
    planning (`INVALID_TIME_RANGE`), as is `starts[0]` other than 0; a muted input is not checked.
  - *Measured* (tests/test_mix_starts.py, ffmpeg-skill 4.27.0, FFmpeg 6.1): a silent 6 s programme with a 0.2 s 2 kHz
    effect at starts 0.97 / 2.4 / 4.7 s: the first sample of each effect at round(start x 48000) = 46560 / 115200 /
    225600 exactly (0 samples of error), each at the cue's gain (-12.02 / -18.02 / -6.02 dBFS peak), the output
    digitally silent between and before the effects. With a real `sound-design sfx-cues` sheet (three cuts, one
    emphasis; a peak-aligned whoosh and an onset-aligned pop): the pop's onset sample is 153600 = 3.2 s exactly and
    every cue peaks at -12.0 dBFS as the sheet's level says; the whoosh's envelope peak was not measured to the sample
    (its argmax is within one cycle of an 800 Hz tone, 1.6 ms).
  - *Contract.* Additive: one operation (`MIX_AT`, capability `audio.mix_at`) and `in_process` keys.
    `si contract-diff`: additive, minor.

- **ADR-33 MATCH_REFERENCE: a target mastered to a reference track (roadmap step 7).**
  - *Need.* Bring a programme to the sound of a reference the caller supplies: the same balance across the spectrum and
    the same loudness (or a stated delivery target), under a true-peak limit.
  - *Engine check* (ffmpeg-skill 4.37.3, FFmpeg 6.1). `loudness.py --measure-only --bands octave|third_octave
    --stereo-width` (#805) gives the integrated loudness, LRA, true peak, unweighted band levels over gated blocks and the
    L/R correlation / side-to-mid in one call; `audio.py --eq-file` (#804) takes a curve on the same grid and fits peaking
    bands so that each band's response is the gain asked; `audio.py --limit --limit-mode true-peak` (#806) limits at 4x
    the rate. Every stage runs through these; nothing is measured or filtered in this process (`matching.py` is
    arithmetic on the measured numbers).
  - *Choice.* Input 0 is the target (its timeline is the output's), input 1 the reference (measured only). The curve is
    reference - target per band, the mean over the matched bands removed (the level is a separate stage), third-octave
    smoothed 1-2-1, clamped to `max_band_gain_db`; a band missing in either file, 60 dB under that file's loudest band, or
    above 0.45 x the target's rate gets 0 dB and says why. The level is `--gain` to the reference's loudness or
    `target_lufs` (`loudness_target`), measured after the EQ; the true-peak limiter (ceiling `true_peak_db` - 0.1) runs only
    when that gain would pass the limit, because both 4x round trips (the limiter's and loudnorm's) lower the 20 kHz band by
    0.6..1.2 dB (docs/ffmpeg-skill.md). Every level run is measured: over the limit it runs again with the ceiling lowered by
    the overshoot; with the limiter, one corrected gain if the level is off by more than `tolerance_lufs`; at most 4 runs.
    The output is refused (`VALIDATION_ERROR`) off the level target or over the limit, and every delivered file is measured
    against the limit as well. A reference whose true peak reaches 0 dBTP is reported (`reference.clipped`, a warning);
    its peak is never copied. `--eq-max-gain` is not passed: it also counts the fitted gains, which exceed the curve near
    Nyquist. No defaults: grid, max gain, loudness target, limit and tolerance are required.
  - *Measured* (tests/test_match_reference.py fixture: 8 s stereo pink noise; the target is it with a low shelf -4 dB at
    250 Hz, a high shelf +4 dB at 4 kHz and -6 dB): before, up to 9.96 dB off in a band and 4.25 LU quieter (-31.57 against
    -27.32 LUFS); after, every one of the 30 third-octave bands within 0.20 dB, the integrated loudness -27.32 LUFS (0.00
    LU), true peak -17.19 dBTP (limit -1), no limiter. A clipped reference (+4.27 dBTP, -11.44 LUFS): reported, the output
    -11.44 LUFS at -1.68 dBTP. A stated -10 LUFS: the limiter ran (ceiling -1.1), -10.14 LUFS at -1.05 dBTP; -6 LUFS
    cannot be reached under -1 dBTP and is refused with nothing written.
  - *Requested from ffmpeg-skill* ([#842](https://github.com/kajisho5/ffmpeg-skill/issues/842)): a resampler pass band in the true-peak limiter and loudnorm stages that keeps the
    20 kHz band; a true-peak limiter that holds its ceiling when driven hard (measured 0.4 dB over it).
  - *Contract.* Additive: one operation (`MATCH_REFERENCE`, capability `audio.match_reference`), four optional ffmpeg-skill
    flags, the `match_reference` key. `si contract-diff` (0.7.0): additive, minor.
