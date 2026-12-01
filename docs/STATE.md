# Repository state

Maintained by the session that last changed the repository. Labels: CURRENT (in main, tested), EXPERIMENTAL
(in main, not yet exercised by a consumer), PLANNED (agreed, not implemented), VISION (direction only), UNKNOWN.

## CURRENT (main)

- Skill `audio-production` 1.x, contract `audio-production/contract@1`, one tool `audio-production/run`, 18
  operation types (VOICE_CLEANUP added 2026-10-30, ADR-16; FILLER_REMOVE and MIX `duck` 2026-10-31, ADR-18 / ADR-19;
  LOUDNESS_SET 2026-11-12, ADR-23: several delivery loudness versions of one master, each re-measured, response key
  `loudness_sets`, each version with the `loudnorm_mode` (`linear` / `dynamic`) ffmpeg-skill reported (2026-11-13, ADR-26); STEMS 2026-11-12, ADR-24: stem files of a mix's inputs that sum to the mix, response key `stems`;
  video-production-agent must re-pin before it can plan them); AUTOMIX 2026-11-26, ADR-29: gain-sharing mix of 2..8
  microphone inputs computed in this process on 16-bit PCM (`pcm.py`); MIX_TRACKS 2026-11-26, ADR-30: MIX with a pan per
  1-channel input and `languages` (one mix per language, written as language-tagged tracks of one mkv / mp4 through
  ffmpeg-skill 4.x `audio --track`, response key `language_tracks`; one language is one tagged track too, every language one `--track` beside a stream-less input, the argv checked at planning: ADR-31, 1.5.1); MIX_AT 2026-11-28, ADR-32: MIX with each input placed at a start time (a sound-design `sfx-cues@1` cue sheet's effects at their cues), the shift computed in this process on 16-bit PCM (`pcm.delay`); MATCH_REFERENCE 2026-12-01, ADR-33: input 0 mastered to a reference track (input 1): both measured in fixed bands
  (ffmpeg-skill 4.37 `loudness --bands --stereo-width`), a smooth EQ curve limited per band (`audio --eq-file`), a gain to the reference's
  loudness or a stated target and a true-peak limiter only when needed; refused at planning on an ffmpeg-skill without those flags; sources may be audio files or video containers; outputs wav / flac / mp3 / m4a / aac / ogg / opus.
  `GAIN`, `FADE_IN`, `FADE_OUT`, `MONO`, `STEREO`, `DOWNMIX`, `NOISE_REDUCTION`, `DYNAMICS`, `VOICE_CLEANUP` take `audio_stream`
  (0-based, default 0) to pick which audio stream of their one input `ffmpeg-skill/audio` processes.
- Execution through any ffmpeg-skill whose contract declares the required tools and flags — no version window
  (ADR-15) — (`probe`, `audio`, `cut --accurate`, `loudness`, `join`); MIX `duck` (`audio --duck*`) and FILLER_REMOVE
  `declick_ms` (`cut --declick-ms`) are optional flags, refused at planning when the located contract lacks them; NORMALIZE verification reads the `result` field
  of the NORMALIZE call's own `--json` response (ADR-13), falling back to `--measure-only` only on a release without
  it; `--overwrite` is passed on export only when the installed ffmpeg-skill declares it.
- CLI `skill | contract [--check [FILE|-]]`, `doctor`, `validate`, `plan`, `run` (`--cleanup keep|intermediates`) with
  `--json`; one JSON document on stdout; 15 error codes with stable exit codes.
- Tests: unit / security / contract (pinned `tests/contract/contract.json`) / integration with real audio; CI on
  Linux 3.9 + 3.11, Windows, macOS with real FFmpeg, every cell against both ffmpeg-skill commit `336e0c4` (0.12.2)
  and ffmpeg-skill `main` (also daily on a schedule).
- Consumers: video-production-agent (ADR-030 there) pins this contract at `tools/audio_production/contract_0.1.0.json`
  and drives 9 of the 14 operations from its planner; its real-media `AudioProductionRealTests` (5) pass against
  main 2f31d4d (verified 2026-09-05).
- GitHub automation (ADR-14): `.github/workflows/release.yml` (single job on push to `main`: resolve the next
  version from PR labels via `release-drafter` dry run, bump `pyproject.toml` + `__init__.py` + the pinned contract
  snapshot only when the auto-bump condition holds, render `CHANGELOG.md` from `git log`, tag, GitHub Release, PyPI
  publish only if `PYPI_API_TOKEN` is set), `.github/workflows/autolabel.yml` (`release-drafter` autolabeler on
  `pull_request_target`), `.github/workflows/codeql.yml` (Python, PR + push + weekly), `.github/dependabot.yml`
  (github-actions + pip), `.github/pull_request_template.md`, `SECURITY.md`.

## EXPERIMENTAL

- `provides` (cross-repository Capability ids, lifecycle EXPERIMENTAL) for the AI-video-production-OS registry
  design. That design lives on the OS repository's `main` (`docs/SPEC.md`, `docs/CAPABILITY_MATRIX.md`) directly.
  Ids here match `docs/CAPABILITY_MATRIX.md` there.

## PLANNED / candidates (highest value first)

1. The release workflow (above) will cut the first tag/Release the next time it runs on a qualifying push, at
   whatever `pyproject.toml` version is current then -- it does not need a human to trigger it, only for PyPI
   publish to stay skipped until a human adds `PYPI_API_TOKEN` as a repository secret (see SECURITY-conscious
   default in release.yml: no token, no publish, tag/Release still happen). Two things depend on repository
   settings only a human can grant: `contents: write` for the default `GITHUB_TOKEN` (Settings → Actions → General
   → Workflow permissions) and, if `main` has branch protection, an allowance for GitHub Actions to push directly
   to it (or the push step in release.yml needs converting to open a PR instead). Do not claim PyPI availability
   before a human confirms a publish actually ran.
2. Typed CHANNEL_MAP, standalone RESAMPLE: each needs an ffmpeg-skill capability first (per-input pan: MIX_TRACKS, ADR-30).

3. video-production-agent does not plan FILLER_REMOVE or MIX `duck` yet (ECOSYSTEM_ROADMAP step 5, agent side): it
   needs to re-pin the contract and lower transcript words / a ducking decision; its lowering currently refuses
   non-ASCII strings and arrays longer than 32 items, which a filler lexicon (えー) and a transcript's words exceed.

## Known limitations (see README "Current limitations")

`TRIM`/`CUT`/`SILENCE_REMOVE`/`FILLER_REMOVE`/`NORMALIZE`/`MIX`/`CONCAT` always use the first audio stream (their ffmpeg-skill tools
have no `--audio-stream`, or, for `MIX`, combine already-resolved inputs); artifact durations validated within 0.1 s
(cuts sample-accurate on PCM, AAC sources up to one codec frame short on FFmpeg 8 / Windows); 16-bit PCM
intermediates; MIX duration follows the first input and `duck` lowers one bed only; FILLER_REMOVE word times are on its
input's timeline and matched exactly on normalised text; lossy outputs may overshoot the true-peak ceiling; core filters
reported `unknown` by doctor; no eviction.

## OS integration status

- ffmpeg-skill: engine, contract 1.0, capability detection instead of a version window (ADR-9, ADR-15). media-analysis-skill: no code dependency (its
  observations are the intended inputs, chosen by the agent). video-production-agent: integrated (see CURRENT).
- AI-video-production-OS: only `provides` (EXPERIMENTAL); no other OS-specific concept in this repository.

## Change log of state

- 2026-09-11 (#10): added GitHub automation infrastructure -- see the CURRENT bullet above for the file list.
  `.github/scripts/{compute_version,render_changelog,bump_version_files}.sh` back the release workflow and were
  each verified against an isolated git fixture (not this repo) before being wired in, including a deliberately
  hostile commit message (`$(...)`, backticks) to confirm `git log`-sourced text never reaches a shell as code;
  that testing caught and fixed two real bugs (a non-`MULTILINE` regex silently matching nothing, and
  `re.subn(count=1)` making the "ambiguous match" check always read back 1 no matter how many matches existed).
  ADR-14.

- 2026-09-05: #1 skill implemented (0.1.0), #2 sponsorship links, #3 `provides`, #4 contract --check + pinned
  snapshot + CLAUDE.md + this file, #5 `run --cleanup intermediates` (operator-level; the request block stays pinned).
- 2026-09-08 (#6): repointed the OS-spec references (README, decisions.md ADR-10, this file) from the stale
  `claude/ai-video-production-os-arch-fck6fy` branch to `AI-video-production-OS`'s `main`; `_verify_loudness` now
  reads the NORMALIZE call's own `result` instead of a second `--measure-only` process (ADR-13), `adapter.SUPPORTED_MIN`
  raised to `(0, 12, 0)`, `VERSION` bumped to `0.2.0` (breaking for the pinned `ffmpeg_skill` contract block —
  video-production-agent must re-pin); dropped the foreclosed "or an ffmpeg-skill change" branch from the
  audio-stream-selection PLANNED item; fixed README's example `ffmpeg-skill` version; repinned CI's ffmpeg-skill
  checkout from commit `2abd89c` (0.9.1) to `336e0c4` (0.12.2) so CI actually satisfies the new `SUPPORTED_MIN`
  (issue #6 item 5) — the full suite (97 tests) was already run and passed against that same checkout locally.
- 2026-09-08 (#8): `audio_stream` (0-based, default 0) added to `GAIN`, `FADE_IN`, `FADE_OUT`, `MONO`, `STEREO`,
  `DOWNMIX`, `NOISE_REDUCTION`, `DYNAMICS` — the operations whose one input is read directly by `ffmpeg-skill/audio`
  — threaded to `--audio-stream N` in the executor's argv, folded into operation identity like every other
  parameter (no separate change needed there), and added to `adapter.FLAGS_USED["audio"]`; `TRIM`/`CUT`/
  `SILENCE_REMOVE`/`NORMALIZE`/`MIX`/`CONCAT` deliberately excluded (their ffmpeg-skill tools have no
  `--audio-stream`, or, for `MIX`, fold already-resolved inputs). Adding a parameter to a pinned operation's schema
  is breaking per `contract_check.PINNED_OPERATION_FIELDS`, so `VERSION` bumped to `0.3.0` (`pyproject.toml` too)
  and `tests/contract/contract.json` regenerated — video-production-agent must re-pin. Closed the audio-stream-
  selection PLANNED item; corrected README "Future extensions" / docs/ffmpeg-skill.md's compatibility-gap table,
  which had framed it as blocked on a future ffmpeg-skill capability that has existed since 0.9.1.
- 2026-10-17: ffmpeg-skill compatibility by capability detection (ADR-15). `SUPPORTED_MIN` / `SUPPORTED_MAX_EXCLUSIVE`
  removed — the `[0.12.0, 1.0.0)` window refused ffmpeg-skill 1.x / 2.x outright although every tool and flag this
  skill emits is still declared there. Added `OPTIONAL_FLAGS_USED` (`audio.overwrite`, emitted on export only when
  declared: ffmpeg-skill >= 1.10 refuses to replace an existing output without it; `loudness.measure_only`, the
  NORMALIZE verification fallback for a release with no `result`). Contract block `ffmpeg_skill` changed
  (`version_window` → `compatibility` + `optional_flags_used`), so `VERSION` bumped to `0.4.0` and
  `tests/contract/contract.json` regenerated — video-production-agent must re-pin. CI runs every cell against
  `336e0c4` (0.12.2) and ffmpeg-skill `main`, plus a daily schedule.
- 2026-10-30: VOICE_CLEANUP (ECOSYSTEM_ROADMAP step 3, ADR-16): typed wrapper of `ffmpeg-skill/audio --voice`,
  `level` light | medium | strong (required) + `audio_stream`; `voice` added to `adapter.FLAGS_USED["audio"]`; level
  form detected from the contract (`--voice <level>` on >= 1.13, bare `--voice` = medium on 0.12.2 … 1.12, other
  levels refused at planning); `doctor` reports `checks.ffmpeg_skill.voice_levels`; capability id
  `audio.voice_cleanup`. Breaking for pinning agents (an operation added; `tools`, `provides`, `ffmpeg_skill` blocks
  changed); `tests/contract/contract.json` regenerated, version left to the release workflow.
- 2026-11-13: FILLER_REMOVE opt-in list `ja-ambiguous` (ECOSYSTEM_ROADMAP step 13, ADR-25). The four words that
  ffmpeg-skill `silence --filler`'s Japanese list has and the `ja` preset leaves out (あの / その / まあ / なんか) are
  published as `filler_lexicons.opt_in`, outside every preset; a caller copies the list into `lexicon.words`. Each
  removal of one of them is a warning and is listed in `measurements.filler_remove.ambiguous`. Fixture
  `ambiguous.wav`: fillers and content words on their own token are cut alike, content inside a longer token
  (あの人 / その日 / まあまあ) is kept. Presets unchanged (`en` now listed first); contract change additive only
  (`filler_lexicons` is outside the pinned blocks).
- 2026-10-31: NOISE_REDUCTION `strength_db` minimum raised from 10 to 20 (ADR-17; closes the PLANNED item). ffmpeg-skill
  maps it to afftdn `nf=-<strength>`, valid only in [−80, −20], so 10 ≤ strength_db < 20 validated and then failed at run
  time with `TOOL_ERROR`; it is now refused at validation / planning (dry run included) with `INVALID_REQUEST` naming
  afftdn's range. `model.NOISE_REDUCTION_STRENGTH_DB = (20.0, 60.0)`. Change to a pinned operation's `parameters`
  (`tests/contract/contract.json` regenerated; video-production-agent must re-pin — it already refused 10..19.99 on its
  own, ADR-063 there); released as a fix (patch) by the release workflow. VOICE_CLEANUP not affected (fixed `nf=-25`).
- 2026-10-31: FILLER_REMOVE (ECOSYSTEM_ROADMAP step 4, ADR-18) and MIX `duck` (step 2, ADR-19). FILLER_REMOVE takes
  word timings (`words`, or a `transcription-skill/transcript/0.1` document as `transcript`) and a required `lexicon`
  (presets `ja` / `en` + `words` - `keep`), computes padded / merged removal ranges in the new pure module `fillers.py`,
  and runs `cut --segments --accurate` (sample-accurate fixture `fillers.wav`); missing word timestamps are refused
  (`INVALID_REQUEST`, `word_timestamps_missing`); `declick_ms` → `cut --declick-ms`. MIX `duck {input, amount_db,
  threshold_db?, attack_ms?, release_ms?}` folds the ducked bed first under input 0 with `audio --duck --duck-amount
  [...]` (integration: the bed's 440 Hz band drops by more than 6 dB under the key, unchanged before it). New optional
  flags `audio.duck*`, `cut.declick_ms`; capability id `audio.filler_remove`; top-level `filler_lexicons` (additive).
  `tests/contract/contract.json` regenerated; additive for video-production-agent's fatal drift set (new operation, new
  optional MIX parameter, `tools` / `ffmpeg_skill` changed); shipped as 0.4.x.
