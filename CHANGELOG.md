# Changelog

## v1.7.0 - 2026-12-03

- ci(release): push the release commit and tag atomically; count only tags main contains (#55) (bce8704)
- feat: MATCH_REFERENCE (a target mastered to a reference track: band EQ, level, true-peak limiter; roadmap step 7) (#54) (28951b6)
- build(deps): bump release-drafter/release-drafter/autolabeler (#47) (2fd78c1)
- build(deps): bump release-drafter/release-drafter from 7.10.0 to 7.11.0 (#46) (a2c8051)

## v1.6.0 - 2026-11-29

- feat: MIX_AT (each input placed at a start time on the programme's timeline, for a cue sheet's effects) (#53) (ca5d83d)
- docs: MATCH_REFERENCE (roadmap step 7) is blocked on ffmpeg-skill EQ and band measurement (#52) (a6a1a2c)

## v1.5.1 - 2026-11-26

- fix: MIX_TRACKS with one language writes one tagged track instead of failing (#51) (2aca001)

## v1.5.0 - 2026-11-26

- feat: AUTOMIX (gain-sharing mix of microphone tracks) and MIX_TRACKS (pan, language-tagged tracks) (#50) (b10e206)
- ci: a contract:breaking pull request on 1.x needs the major label (Velisa ADR-031 section 5) (#49) (2efe60b)
- ci: release gate leaves contract:* labels out of the count (#48) (276b63e)
- ci: Velisa's reusable changelog-check/release-guard; dependencies PRs release a patch (D36, D37) (#45) (4689acc)

## v1.4.3 - 2026-11-19

- ci(release): test the release commit before pushing; no release for chore/ci/docs-only changes (#44) (6ce8aa8)

## v1.4.2 - 2026-11-19

- ci: run contract-diff on every pull request (#42) (5ccb88f)

## v1.4.1 - 2026-11-19

- ci: call Velisa's contract-diff on contract changes, one run per pull request (#41) (4dbc76e)

## v1.4.0 - 2026-11-19

- feat: report loudnorm_mode (linear / dynamic) per LOUDNESS_SET version (#38) (fdf53d8)

## v1.3.4 - 2026-11-19

- fix(mix): check the duck through ffmpeg-skill audio.duck report (ADR-27) (#40) (f7b279f)

## v1.3.3 - 2026-11-19

- ci: commit the contract as contract/contract.json (#39) (5f47186)

## v1.3.2 - 2026-11-13

- docs: link the loudnorm / ebur128 comparison, tick roadmap step 12 (#37) (73889a6)

## v1.3.1 - 2026-11-13

- docs: write down the loudness owner and engine (roadmap step 12, partly) (#36) (b9715ef)

## v1.3.0 - 2026-11-13

- feat: FILLER_REMOVE opt-in list ja-ambiguous (roadmap step 13) (#35) (b0b6df0)

## v1.2.1 - 2026-11-12

- docs(roadmap): add the ownership decisions of 2026-11-12 (#34) (5c77e1b)

## v1.2.0 - 2026-11-12

- feat: STEMS, stem files that sum to the mix (roadmap step 8) (#33) (4efb06f)

## v1.1.0 - 2026-11-12

- feat: LOUDNESS_SET, several delivery loudness versions in one run (roadmap step 9) (#32) (5694443)

## v1.0.1 - 2026-11-11

- fix(release): Dependabot labels cannot raise the release level (#31) (8fbf60b)

## v1.0.0 - 2026-11-11

- build(deps): bump release-drafter/release-drafter from 6.4.0 to 7.10.0 (#30) (eea24eb)

## v0.4.10 - 2026-11-05

- docs(roadmap): field review steps 8-11 (2026-11-05) (#29) (5dc7c45)

## v0.4.9 - 2026-11-05

- docs(roadmap): step 7 (mastering matched to a reference) and review (#28) (300363e)

## v0.4.8 - 2026-10-31

- fix: accept ffmpeg-skill 3.0.0 (contract_version 2.0); Python 3.9 CI on the last 2.x (#27) (b1ac5cd)

## v0.4.7 - 2026-10-31

- Tick roadmap step 5 (agent side done in video-production-agent #81 / #87) (#26) (78032ae)

## v0.4.6 - 2026-10-31

- FILLER_REMOVE operation and MIX ducking (ECOSYSTEM_ROADMAP steps 4 and 2) (#25) (af4ff4a)

## v0.4.5 - 2026-10-31

- fix: NOISE_REDUCTION strength_db minimum 20 (afftdn nf range) (#24) (2086430)

## v0.4.4 - 2026-10-30

- ci: pin third-party actions by commit SHA (#23) (fe00ce7)

## v0.4.3 - 2026-10-30

- feat: VOICE_CLEANUP operation (typed ffmpeg-skill/audio --voice) (#22) (88526df)

## v0.4.2 - 2026-10-30

- fix: distinct fade capability ids and ffmpeg-skill dependency in the contract (#21) (0159066)

## v0.4.1 - 2026-10-30

- Add ECOSYSTEM_ROADMAP.md: gaps, wiring and PR-sized steps from the 2026-10-30 ecosystem audit (#20) (134ec45)

## v0.4.0 - 2026-10-23

- ci(release): push the tag, read resolved_version, use release-drafter v7 dry-run (#19) (75fb3e1)
- chore(release): v0.4.0 (2d466c9)
- Remove text-pattern major/breaking autolabeler rule (accidental-major-bump risk) (#14) (23256fd)
- chore(release): v0.4.0 (10d7938)
- ci: bump GitHub Actions (checkout v7, setup-python v7, codeql v4 and others) (#18) (3b89f83)
- chore(release): v0.4.0 (fd6e8f8)
- fix: work with any ffmpeg-skill version (capability detection, no version window) (#17) (79970d2)
- chore(release): v0.3.0 (599406b)
- docs(readme): fresnel-style header with a Liquid Glass app icon (#16) (e00dd96)
- chore(release): v0.3.0 (d1185aa)
- Add GitHub automation: release, autolabel, dependabot, CodeQL, SECURITY.md (#10) (707f2ba)
- Add audio_stream (multi-track selection) to GAIN/FADE_IN/FADE_OUT/MONO/STEREO/DOWNMIX/NOISE_REDUCTION/DYNAMICS (#9) (bfd22e6)
- De-duplicate loudness verification; fix stale docs and CI's ffmpeg-skill pin (#7) (f3a9bde)
- Add run --cleanup intermediates (operator-level work-directory cleanup) (#5) (f5e5cc1)
- Add contract --check with a pinned snapshot, and durable repository state (#4) (7d1ca30)
- Add provides: publish Capability ids for cross-repository discovery (#3) (2f31d4d)
- Add GitHub Sponsors funding file and README Support section (#2) (610901e)
- Implement audio-production-skill: typed audio operation graph on ffmpeg-skill (#1) (fab554c)
- Initial commit (73bd220)

## v0.4.0 - 2026-10-23

- Remove text-pattern major/breaking autolabeler rule (accidental-major-bump risk) (#14) (23256fd)
- chore(release): v0.4.0 (10d7938)
- ci: bump GitHub Actions (checkout v7, setup-python v7, codeql v4 and others) (#18) (3b89f83)
- chore(release): v0.4.0 (fd6e8f8)
- fix: work with any ffmpeg-skill version (capability detection, no version window) (#17) (79970d2)
- chore(release): v0.3.0 (599406b)
- docs(readme): fresnel-style header with a Liquid Glass app icon (#16) (e00dd96)
- chore(release): v0.3.0 (d1185aa)
- Add GitHub automation: release, autolabel, dependabot, CodeQL, SECURITY.md (#10) (707f2ba)
- Add audio_stream (multi-track selection) to GAIN/FADE_IN/FADE_OUT/MONO/STEREO/DOWNMIX/NOISE_REDUCTION/DYNAMICS (#9) (bfd22e6)
- De-duplicate loudness verification; fix stale docs and CI's ffmpeg-skill pin (#7) (f3a9bde)
- Add run --cleanup intermediates (operator-level work-directory cleanup) (#5) (f5e5cc1)
- Add contract --check with a pinned snapshot, and durable repository state (#4) (7d1ca30)
- Add provides: publish Capability ids for cross-repository discovery (#3) (2f31d4d)
- Add GitHub Sponsors funding file and README Support section (#2) (610901e)
- Implement audio-production-skill: typed audio operation graph on ffmpeg-skill (#1) (fab554c)
- Initial commit (73bd220)

## v0.4.0 - 2026-10-22

- ci: bump GitHub Actions (checkout v7, setup-python v7, codeql v4 and others) (#18) (3b89f83)
- chore(release): v0.4.0 (fd6e8f8)
- fix: work with any ffmpeg-skill version (capability detection, no version window) (#17) (79970d2)
- chore(release): v0.3.0 (599406b)
- docs(readme): fresnel-style header with a Liquid Glass app icon (#16) (e00dd96)
- chore(release): v0.3.0 (d1185aa)
- Add GitHub automation: release, autolabel, dependabot, CodeQL, SECURITY.md (#10) (707f2ba)
- Add audio_stream (multi-track selection) to GAIN/FADE_IN/FADE_OUT/MONO/STEREO/DOWNMIX/NOISE_REDUCTION/DYNAMICS (#9) (bfd22e6)
- De-duplicate loudness verification; fix stale docs and CI's ffmpeg-skill pin (#7) (f3a9bde)
- Add run --cleanup intermediates (operator-level work-directory cleanup) (#5) (f5e5cc1)
- Add contract --check with a pinned snapshot, and durable repository state (#4) (7d1ca30)
- Add provides: publish Capability ids for cross-repository discovery (#3) (2f31d4d)
- Add GitHub Sponsors funding file and README Support section (#2) (610901e)
- Implement audio-production-skill: typed audio operation graph on ffmpeg-skill (#1) (fab554c)
- Initial commit (73bd220)

## v0.4.0 - 2026-10-17

- fix: work with any ffmpeg-skill version (capability detection, no version window) (#17) (79970d2)
- chore(release): v0.3.0 (599406b)
- docs(readme): fresnel-style header with a Liquid Glass app icon (#16) (e00dd96)
- chore(release): v0.3.0 (d1185aa)
- Add GitHub automation: release, autolabel, dependabot, CodeQL, SECURITY.md (#10) (707f2ba)
- Add audio_stream (multi-track selection) to GAIN/FADE_IN/FADE_OUT/MONO/STEREO/DOWNMIX/NOISE_REDUCTION/DYNAMICS (#9) (bfd22e6)
- De-duplicate loudness verification; fix stale docs and CI's ffmpeg-skill pin (#7) (f3a9bde)
- Add run --cleanup intermediates (operator-level work-directory cleanup) (#5) (f5e5cc1)
- Add contract --check with a pinned snapshot, and durable repository state (#4) (7d1ca30)
- Add provides: publish Capability ids for cross-repository discovery (#3) (2f31d4d)
- Add GitHub Sponsors funding file and README Support section (#2) (610901e)
- Implement audio-production-skill: typed audio operation graph on ffmpeg-skill (#1) (fab554c)
- Initial commit (73bd220)

## v0.3.0 - 2026-10-17

- docs(readme): fresnel-style header with a Liquid Glass app icon (#16) (e00dd96)
- chore(release): v0.3.0 (d1185aa)
- Add GitHub automation: release, autolabel, dependabot, CodeQL, SECURITY.md (#10) (707f2ba)
- Add audio_stream (multi-track selection) to GAIN/FADE_IN/FADE_OUT/MONO/STEREO/DOWNMIX/NOISE_REDUCTION/DYNAMICS (#9) (bfd22e6)
- De-duplicate loudness verification; fix stale docs and CI's ffmpeg-skill pin (#7) (f3a9bde)
- Add run --cleanup intermediates (operator-level work-directory cleanup) (#5) (f5e5cc1)
- Add contract --check with a pinned snapshot, and durable repository state (#4) (7d1ca30)
- Add provides: publish Capability ids for cross-repository discovery (#3) (2f31d4d)
- Add GitHub Sponsors funding file and README Support section (#2) (610901e)
- Implement audio-production-skill: typed audio operation graph on ffmpeg-skill (#1) (fab554c)
- Initial commit (73bd220)

## v0.3.0 - 2026-09-11

- Add GitHub automation: release, autolabel, dependabot, CodeQL, SECURITY.md (#10) (707f2ba)
- Add audio_stream (multi-track selection) to GAIN/FADE_IN/FADE_OUT/MONO/STEREO/DOWNMIX/NOISE_REDUCTION/DYNAMICS (#9) (bfd22e6)
- De-duplicate loudness verification; fix stale docs and CI's ffmpeg-skill pin (#7) (f3a9bde)
- Add run --cleanup intermediates (operator-level work-directory cleanup) (#5) (f5e5cc1)
- Add contract --check with a pinned snapshot, and durable repository state (#4) (7d1ca30)
- Add provides: publish Capability ids for cross-repository discovery (#3) (2f31d4d)
- Add GitHub Sponsors funding file and README Support section (#2) (610901e)
- Implement audio-production-skill: typed audio operation graph on ffmpeg-skill (#1) (fab554c)
- Initial commit (73bd220)
