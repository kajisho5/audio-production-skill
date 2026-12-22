"""Executor: request -> validated project -> operation graph -> plan -> ffmpeg-skill calls -> validated artifacts.

Pipeline (docs/architecture.md):
  parse_request (model)  ->  PathPolicy (security)  ->  OperationGraph (graph)  ->  probe + fingerprint sources
  ->  deterministic identities  ->  plan (tool selection, argv templates, expected timeline)  ->  execute in order
  ->  validate every artifact (exists, size, audio stream, duration, channels, sample rate, hash, loudness)
  ->  export outputs  ->  response document (schema audio-production/response@1)

Every intermediate is PCM WAV in <workspace>/.audio-production/<project_id>/<identity16>.wav with a manifest
(<identity16>.json) so a re-run with identical identity reuses it instead of re-processing (idempotency)."""
from __future__ import annotations

import json
import math
import os
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from . import RESPONSE_SCHEMA_VERSION, SKILL_ID, VERSION
from .adapter import FfmpegSkill, ToolRun, fmt_db, fmt_seconds
from .canonical import sha256_file, stable_hash
from .errors import AudioError
from .fillers import effective_lexicon, match_fillers, opt_in_hits, removal_ranges
from .graph import Node, OperationGraph
from .model import CHANNEL_LAYOUTS, INTERMEDIATE_FORMAT, OUTPUT_FORMATS, AudioRequest, TimeRange, parse_request
from . import matching, pcm
from .security import PathPolicy
from .timeline import AudioSegment, apply_silence_rules, base_segments, complement, concat, cut, fade_ranges, heard, mix, total_duration, trim

RESPONSE_SCHEMA_ID = f"{SKILL_ID}/response@{RESPONSE_SCHEMA_VERSION}"
WORK_DIR_NAME = ".audio-production"
DURATION_TOLERANCE = 0.1     # seconds; cuts are sample-accurate (--accurate), join / mix / export may differ by a codec frame
MANIFEST_SCHEMA = f"{SKILL_ID}/manifest@2"   # @1 manifests may lack measurements.filler_remove.ambiguous (ADR-25): not reused
# operator-level policy for <workspace>/.audio-production/<project_id>/ after a fully successful run (CLI --cleanup):
#   keep           intermediates and manifests stay, so an identical re-run reuses them (default)
#   intermediates  the project's work directory is removed once every output is exported and validated
CLEANUP_POLICIES = ("keep", "intermediates")
# seconds a partial output may take to become deletable after its writer was killed (Windows releases a killed
# process's file handles asynchronously; see Executor._remove_partial)
PARTIAL_REMOVE_SETTLE = 10.0

# tool selection per node type (ffmpeg-skill tool, extra capabilities beyond ffmpeg/ffprobe)
LOUDNESS_NODE_TYPES = ("NORMALIZE", "LOUDNESS_VERSION")
LOUDNORM_MODES = ("linear", "dynamic")     # ffmpeg-skill/loudness result.loudnorm_mode, read as reported (ADR-26)

TOOL_FOR: Dict[str, Tuple[str, List[str]]] = {
    "SOURCE_TRACK": ("probe", []),
    "GAIN": ("audio", ["filter:volume"]),
    "TRIM": ("cut", []),
    "CUT": ("cut", []),
    "SILENCE_REMOVE": ("cut", []),
    "FILLER_REMOVE": ("cut", []),
    "FADE_IN": ("audio", ["filter:afade"]),
    "FADE_OUT": ("audio", ["filter:afade"]),
    "NORMALIZE": ("loudness", ["filter:loudnorm"]),
    "LOUDNESS_SET": ("loudness", ["filter:loudnorm"]),
    "LOUDNESS_VERSION": ("loudness", ["filter:loudnorm"]),   # graph node of one LOUDNESS_SET version
    "MIX": ("audio", ["filter:amix"]),
    "MONO": ("audio", ["filter:pan"]),
    "STEREO": ("audio", ["filter:aformat"]),
    "DOWNMIX": ("audio", ["filter:pan"]),
    "NOISE_REDUCTION": ("audio", ["filter:afftdn"]),
    "DYNAMICS": ("audio", ["filter:acompressor", "filter:alimiter", "filter:agate"]),
    "VOICE_CLEANUP": ("audio", ["filter:highpass", "filter:deesser", "filter:afftdn", "filter:acompressor", "filter:alimiter"]),
    "STEMS": ("audio", ["filter:amix"]),
    "STEM": ("audio", ["filter:amix"]),                       # graph node of one STEMS stem
    "CONCAT": ("join", ["filter:acrossfade"]),
    "AUTOMIX": ("audio", []),                                 # inputs written as 16-bit PCM by ffmpeg-skill/audio, then pcm.automix here
    "MIX_TRACKS": ("audio", ["filter:amix"]),
    "MIX_AT": ("audio", ["filter:amix"]),
    "LANGUAGE_MIX": ("audio", ["filter:amix"]),               # graph node of one language mix of a MIX_TRACKS with languages
    "LANGUAGE_TRACKS": ("audio", []),                         # graph node of a MIX_TRACKS with languages: one track per language (--track)
    "MATCH_REFERENCE": ("audio", ["filter:equalizer", "filter:alimiter"]),   # measured by loudness, changed by audio (ADR-33)
    "EXPORT": ("audio", []),
}
# ffmpeg-skill flags a MATCH_REFERENCE needs beyond FLAGS_USED (4.37: #804 EQ, #805 bands / stereo width, #806 true-peak limiter)
MATCH_FLAGS: Tuple[Tuple[str, Tuple[str, ...]], ...] = (("loudness", ("measure_only", "bands", "stereo_width")), ("audio", ("eq_file", "limit_mode")))
TRACK_FLAGS = ("track", "track_name", "track_lang")           # ffmpeg-skill/audio flags a track set needs (4.x, #420)
TRACK_SET_SUFFIX = ".mkv"                                     # intermediate of a track set: Matroska, PCM tracks
# the input of every --track call: an FFmpeg metadata file with no stream, so ffmpeg-skill/audio adds no sound of its
# own and every language mix is one --track (ADR-31); written in the work directory, removed after the call
NO_STREAM_INPUT = ";FFMETADATA1\n"
NO_STREAM_SUFFIX = ".nostreams.ffmeta"
MATCH_LEVEL_ATTEMPTS = 4               # MATCH_REFERENCE level stage: the first run, then a lower limiter ceiling or one corrected gain
MATCH_CURVE_SUFFIX = ".eqcurve.json"   # a MATCH_REFERENCE's EQ curve (--eq-file), in the work directory, removed after the node


def track_argv_problem(args: List[str]) -> Optional[str]:
    """What ffmpeg-skill/audio refuses in a --track argv built here (its check_track_flags / write_tracks rules), or
    None: --track-name / --track-lang need at least one --track, and as many values as tracks. The input carries no
    stream (NO_STREAM_INPUT), so the tracks are exactly the --track files. Checked at planning, dry run included."""
    tracks = sum(1 for a in args if a == "--track")
    for flag in ("--track-name", "--track-lang"):
        given = sum(1 for a in args if a.startswith(flag + "="))
        if given and not tracks:
            return f"{flag} without --track"
        if given != tracks:
            return f"{given} {flag} value(s) for {tracks} track(s)"
    return None if tracks else "no --track"


@dataclass
class Artifact:
    path: Path
    duration: float
    channels: int
    sample_rate: int
    codec: Optional[str]
    size: int
    sha256: str
    channel_layout: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {"path": str(self.path), "duration": self.duration, "channels": self.channels, "channel_layout": self.channel_layout,
                "sample_rate": self.sample_rate, "codec": self.codec, "size": self.size, "sha256": self.sha256}


@dataclass
class NodeState:
    node: Node
    identity: str = ""
    tool: str = ""
    capabilities: List[str] = field(default_factory=list)
    segments: List[AudioSegment] = field(default_factory=list)
    artifact: Optional[Artifact] = None
    status: str = "planned"       # planned | reused | completed | failed | skipped | cancelled
    seconds: float = 0.0
    tool_commands: List[str] = field(default_factory=list)
    measurements: Dict[str, Any] = field(default_factory=dict)
    error: Optional[Dict[str, Any]] = None
    input_hashes: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        d: Dict[str, Any] = {"node_id": self.node.node_id, "operation_id": self.identity, "type": self.node.type, "implicit": self.node.implicit,
                             "tool": f"ffmpeg-skill/{self.tool}" if self.tool else None, "required_capabilities": self.capabilities,
                             "inputs": list(self.node.inputs), "parameters": self.node.parameters, "status": self.status,
                             "segments": [s.to_dict() for s in heard(self.segments)], "expected_duration": round(total_duration(self.segments), 6) if self.segments else None,
                             "input_hashes": self.input_hashes, "seconds": self.seconds}
        d["artifact"] = self.artifact.to_dict() if self.artifact else None
        d["tool_commands_observed"] = list(self.tool_commands)
        d["measurements"] = self.measurements
        if self.error:
            d["error"] = self.error
        return d


class Executor:
    def __init__(self, policy: PathPolicy, skill: FfmpegSkill, dry_run: bool = False, reuse: bool = True, timeout: Optional[float] = None,
                 tool_versions: Optional[Dict[str, str]] = None, capabilities: Optional[Dict[str, str]] = None, cleanup: str = "keep"):
        if cleanup not in CLEANUP_POLICIES:
            raise AudioError("INVALID_REQUEST", f"cleanup policy must be one of {CLEANUP_POLICIES}", {"cleanup": cleanup})
        self.cleanup = cleanup
        self.policy = policy
        self.skill = skill
        self.dry_run = dry_run
        self.reuse = reuse
        self.timeout = timeout
        self.tool_versions = dict(tool_versions or {})
        self.capabilities = dict(capabilities or {})   # capability -> supported | unsupported | unknown (doctor)
        self.warnings: List[str] = []
        self._states: Dict[str, NodeState] = {}
        self._work_dir: Optional[Path] = None

    # ---- entry points
    def response(self, document: Any, validate_only: bool = False) -> Dict[str, Any]:
        """Always returns one response document; never raises."""
        try:
            req = parse_request(document)
            if validate_only:
                graph = OperationGraph(req.project)
                return self._envelope(True, "ok", {"validation": {"ok": True, "graph": graph.to_dict()}, "dry_run": True})
            return self._run(req)
        except AudioError as e:
            return self._envelope(False, "cancelled" if e.code == "CANCELLED" else "error", {"error": e.to_dict(), "dry_run": self.dry_run})
        except Exception as e:  # a bug in this skill: still one document
            err = AudioError("INTERNAL_ERROR", f"{type(e).__name__}: {e}")
            return self._envelope(False, "error", {"error": err.to_dict(), "dry_run": self.dry_run})

    def _envelope(self, ok: bool, status: str, body: Dict[str, Any]) -> Dict[str, Any]:
        doc: Dict[str, Any] = {"schema": RESPONSE_SCHEMA_ID, "skill": {"id": SKILL_ID, "version": VERSION}, "ok": ok, "status": status}
        doc.update(body)
        doc.setdefault("warnings", list(self.warnings))
        return doc

    # ---- run
    def _run(self, req: AudioRequest) -> Dict[str, Any]:
        project = req.project
        timeout = req.options.get("timeout") or self.timeout
        graph = OperationGraph(project)
        # sources: resolve, probe, fingerprint (read-only, also under dry-run)
        sources: Dict[str, Dict[str, Any]] = {}
        for s in project.sources:
            resolved = self.policy.resolve_input(s.path, f"source {s.source_id!r}")
            meta = self.skill.probe(str(resolved), timeout)
            audio = meta.get("audio")
            if not audio or not audio.get("channels"):
                raise AudioError("INVALID_INPUT", f"source {s.source_id!r} has no audio stream", {"source_id": s.source_id, "reason": "no_audio_stream"})
            duration = float(meta.get("duration") or 0.0)
            if duration <= 0:
                raise AudioError("INVALID_INPUT", f"source {s.source_id!r} has no positive duration", {"source_id": s.source_id, "reason": "no_duration"})
            sources[s.source_id] = {"source_id": s.source_id, "path": str(resolved), "sha256": sha256_file(str(resolved)), "size": os.path.getsize(str(resolved)),
                                    "duration": duration, "channels": int(audio["channels"]), "sample_rate": int(audio.get("sample_rate") or 0),
                                    "codec": audio.get("codec"), "channel_layout": audio.get("channel_layout"), "has_video": bool(meta.get("video"))}
        # outputs: resolve write paths, refuse collisions
        input_paths = {v["path"] for v in sources.values()}
        outputs: Dict[str, Path] = {}
        for o in project.outputs:
            target = self.policy.resolve_write_path(o.path, f"output {o.output_id!r}")
            if str(target) in input_paths:
                raise AudioError("OUTPUT_ERROR", f"output {o.output_id!r} would overwrite an input", {"reason": "input_output_collision", "path": str(target)})
            if target.exists() and not o.overwrite:
                raise AudioError("OUTPUT_ERROR", f"output {o.output_id!r} already exists (set overwrite: true to replace it)", {"reason": "exists", "path": str(target)})
            fmt = OUTPUT_FORMATS[o.format]
            if not self._capability_available(fmt["capability"]):
                raise AudioError("UNSUPPORTED_FORMAT", f"output {o.output_id!r}: encoder for {o.format!r} is not available ({fmt['capability']})",
                                 {"output_id": o.output_id, "capability": fmt["capability"]})
            outputs[o.output_id] = target
        work_dir = self.policy.resolve_work_dir(os.path.join(WORK_DIR_NAME, project.project_id))
        if str(work_dir) in input_paths or any(str(t).startswith(str(work_dir) + os.sep) for t in outputs.values()):
            raise AudioError("OUTPUT_ERROR", "outputs may not live inside the work directory", {"reason": "output_in_work_dir", "work_dir": str(work_dir)})

        identities = graph.identities({k: v["sha256"] for k, v in sources.items()}, self.tool_versions)
        states: Dict[str, NodeState] = {}
        for n in graph.order:
            node = graph.nodes[n]
            st = NodeState(node, identities[n])
            st.tool, st.capabilities = self._select_tool(node)
            states[n] = st
        self._states = states
        self._work_dir = work_dir
        # plan: timeline + tool argv templates (pure; also the dry-run output)
        for n in graph.order:
            self._plan_node(states, states[n], sources)
        plan = self._plan_document(graph, states, sources, outputs, project, work_dir)
        if self.dry_run:
            body0: Dict[str, Any] = {"dry_run": True, "plan": plan, "results": [states[n].to_dict() for n in graph.order], "outputs": plan["outputs"]}
            if any(o.type == "LOUDNESS_SET" for o in project.operations):
                body0["loudness_sets"] = self.loudness_sets(project, [])
            if any(o.type == "STEMS" for o in project.operations):
                body0["stems"] = self.stems_summary(project, [])
            if any(o.type == "MIX_TRACKS" and "languages" in o.parameters for o in project.operations):
                body0["language_tracks"] = self.language_tracks_summary(project, [])
            return self._envelope(True, "ok", body0)

        # execute
        work_dir.mkdir(parents=True, exist_ok=True)
        cancelled = False
        failure: Optional[AudioError] = None
        for n in graph.order:
            st = states[n]
            try:
                self._execute_node(states, st, sources, work_dir, timeout, req.options.get("reuse_intermediates", True) and self.reuse)
            except AudioError as e:
                st.status = "cancelled" if e.code == "CANCELLED" else "failed"
                st.error = e.to_dict()
                failure = e
                cancelled = e.code == "CANCELLED"
                break
        out_results: List[Dict[str, Any]] = []
        staged: List[Tuple[Path, Path, Any]] = []
        if failure is None:
            # every output is written to a staging file next to its target and validated; the targets are replaced
            # only once all of them passed, so a failing output never leaves earlier outputs of the run behind and
            # never replaces a pre-existing target (overwrite: true) with a run that did not succeed
            for o in project.outputs:
                try:
                    out_results.append(self._export(states[graph.output_nodes[o.output_id]], o, outputs[o.output_id], sources, timeout))
                    staged.append((self.staging_path(outputs[o.output_id]), outputs[o.output_id], o))
                except AudioError as e:
                    failure = e
                    cancelled = e.code == "CANCELLED"
                    out_results.append({"output_id": o.output_id, "status": "cancelled" if cancelled else "failed", "path": str(outputs[o.output_id]), "error": e.to_dict()})
                    break
            if failure is None:
                try:
                    self._commit_outputs(staged)
                except AudioError as e:
                    failure = e
                    for r in out_results:
                        r["status"] = "failed"
            if failure is not None:
                for tmp, _, _ in staged:
                    self._remove_partial(tmp)
        for n in graph.order:
            if states[n].status == "planned":
                states[n].status = "skipped"
        body: Dict[str, Any] = {"dry_run": False, "plan": plan, "results": [states[n].to_dict() for n in graph.order], "outputs": out_results,
                                "tool_runs": [self._tool_run_dict(r) for r in self.skill.runs]}
        if any(o.type == "LOUDNESS_SET" for o in project.operations):
            body["loudness_sets"] = self.loudness_sets(project, out_results)
        if any(o.type == "STEMS" for o in project.operations):
            body["stems"] = self.stems_summary(project, out_results)
        if any(o.type == "MIX_TRACKS" and "languages" in o.parameters for o in project.operations):
            body["language_tracks"] = self.language_tracks_summary(project, out_results)
        if failure is not None:
            body["error"] = failure.to_dict()
            body["cleanup"] = {"policy": self.cleanup, "applied": False, "reason": "run did not succeed; intermediates are kept for diagnosis and reuse"}
            return self._envelope(False, "cancelled" if cancelled else "error", body)
        body["cleanup"] = self._cleanup(work_dir, outputs)
        return self._envelope(True, "ok", body)

    def _cleanup(self, work_dir: Path, outputs: Dict[str, Path]) -> Dict[str, Any]:
        """Apply the cleanup policy after a fully successful run. Only regular files directly inside the project's work
        directory are removed (the executor never writes anywhere else there); outputs are never inside it."""
        if self.cleanup != "intermediates":
            return {"policy": self.cleanup, "applied": False, "work_dir": str(work_dir)}
        expected_parent = self.policy.workspace / WORK_DIR_NAME
        if work_dir.parent != expected_parent or any(str(o).startswith(str(work_dir) + os.sep) for o in outputs.values()):
            return {"policy": self.cleanup, "applied": False, "work_dir": str(work_dir), "reason": "work directory is not the project directory under the workspace"}
        removed_files, removed_bytes, errors = 0, 0, []
        for child in sorted(work_dir.iterdir()) if work_dir.is_dir() else []:
            if not child.is_file() or child.is_symlink():
                errors.append(f"left in place (not a regular file): {child.name}")
                continue
            try:
                size = child.stat().st_size
                child.unlink()
                removed_files += 1
                removed_bytes += size
            except OSError as e:
                errors.append(f"{child.name}: {e}")
        if not errors:
            try:
                work_dir.rmdir()
            except OSError:
                pass
        return {"policy": self.cleanup, "applied": True, "work_dir": str(work_dir), "removed_files": removed_files, "removed_bytes": removed_bytes, "errors": errors}

    # ---- planning
    def _select_tool(self, node: Node) -> Tuple[str, List[str]]:
        tool, extra = TOOL_FOR[node.type]
        caps = ["ffmpeg-skill", "ffmpeg", "ffprobe", *extra]
        if node.type != "SOURCE_TRACK":
            caps.append(OUTPUT_FORMATS[INTERMEDIATE_FORMAT]["capability"])
        missing = [c for c in caps if not self._capability_available(c)]
        if missing:
            raise AudioError("TOOL_ERROR", f"{node.type} needs capabilities that are not available: {missing}", {"node_id": node.node_id, "missing": missing}, retryable=False)
        return tool, caps

    def _capability_available(self, cap: str) -> bool:
        """unknown counts as available: the tool run reports the truth; only a detected 'unsupported' blocks planning."""
        return self.capabilities.get(cap, "unknown") != "unsupported"

    def _plan_node(self, states: Dict[str, NodeState], st: NodeState, sources: Dict[str, Dict[str, Any]]) -> None:
        node = st.node
        p = node.parameters
        ins = [states[i] for i in node.inputs]
        if node.type == "SOURCE_TRACK":
            src = sources[node.track.source_id]  # type: ignore[union-attr]
            layout = node.track.channel_layout   # type: ignore[union-attr]
            if layout is not None and CHANNEL_LAYOUTS[layout] != src["channels"]:
                raise AudioError("INVALID_CHANNEL_LAYOUT", f"track {node.track.track_id!r} expects {layout} ({CHANNEL_LAYOUTS[layout]} ch) but the source has {src['channels']} channel(s)",  # type: ignore[union-attr]
                                 {"track_id": node.track.track_id, "expected": layout, "channels": src["channels"]})  # type: ignore[union-attr]
            st.segments = base_segments(src["source_id"], src["duration"])
            st.measurements = {"channels": src["channels"], "sample_rate": src["sample_rate"], "duration": src["duration"], "has_video": src["has_video"]}
            if src["has_video"]:
                # a video container: the audio track is extracted to a PCM WAV intermediate (ffmpeg-skill/audio drops
                # the picture for an audio output extension, >= 0.9.1) so every consumer sees an audio-only artifact
                st.tool, st.capabilities = self._select_tool(Node(node.node_id, "EXPORT", []))
                st.tool = "audio"
            return
        where = f"operation {node.node_id}"
        if node.type == "TRIM":
            st.segments = trim(ins[0].segments, TimeRange(p["start"], p["end"]), where)
        elif node.type == "CUT":
            st.segments = cut(ins[0].segments, [TimeRange(r["start"], r["end"]) for r in p["remove"]], where)
        elif node.type == "SILENCE_REMOVE":
            ranges = apply_silence_rules([TimeRange(r["start"], r["end"]) for r in p["ranges"]], p.get("margin", 0.0), p.get("min_duration", 0.0))
            st.measurements["effective_ranges"] = [r.to_dict() for r in ranges]
            st.segments = cut(ins[0].segments, ranges, where) if ranges else list(ins[0].segments)
        elif node.type == "FILLER_REMOVE":
            self._plan_fillers(st, ins[0], where)
        elif node.type in ("FADE_IN", "FADE_OUT"):
            fade_ranges(ins[0].segments, p["duration"] if node.type == "FADE_IN" else None, p["duration"] if node.type == "FADE_OUT" else None)
            st.segments = list(ins[0].segments)
        elif node.type in ("MIX", "MIX_TRACKS", "MIX_AT", "LANGUAGE_MIX"):
            # a language mix sums only its members (input 0, the floor, is always one: it sets the duration)
            st.segments = mix([ins[k].segments for k in p["members"]] if node.type == "LANGUAGE_MIX" else [i.segments for i in ins])
            if all(lv["mute"] for lv in p["levels"]):
                raise AudioError("INVALID_REQUEST", f"{where}: every MIX input is muted", {"node_id": node.node_id})
            if p["levels"][0]["mute"]:
                # input 0 muted still sets the duration: the first live input is conformed to it (ffmpeg-skill/audio --replace)
                self._require_flags("audio", ("replace",), where, f"{node.type} with input 0 muted")
            if "duck" in p:
                # refused here, at planning (dry run included), when the located ffmpeg-skill cannot duck as asked
                st.measurements["duck"] = {**p["duck"], "key_input": 0, "ffmpeg_skill_flags": " ".join(self._duck_flags(p["duck"], where))}
            members = p["members"] if node.type == "LANGUAGE_MIX" else list(range(len(node.inputs)))
            if any("pan" in lv for lv in p["levels"]):
                for k, lv in zip(members, p["levels"]):
                    ch = self._expected_channels(states, ins[k], sources)
                    if "pan" in lv and ch != 1:
                        raise AudioError("INVALID_CHANNEL_LAYOUT", f"{where}: input {k} has {ch} channels; pan places a 1-channel input (make it MONO first)",
                                         {"input": k, "channels": ch, "reason": "pan_needs_mono"})
                    if ch not in (1, 2) and not lv["mute"]:
                        raise AudioError("INVALID_CHANNEL_LAYOUT", f"{where}: a panned mix is stereo; input {k} has {ch} channels (DOWNMIX it first)",
                                         {"input": k, "channels": ch, "reason": "panned_mix_is_stereo"})
                st.measurements["pan"] = [{"input": k, "pan": lv.get("pan", 0.0) if self._expected_channels(states, ins[k], sources) == 1 else None}
                                          for k, lv in zip(members, p["levels"]) if not lv["mute"]]
            if "starts" in p:
                programme = total_duration(ins[0].segments)
                for k, start, lv in zip(members, p["starts"], p["levels"]):
                    if start > 0 and not lv["mute"] and start >= programme - 1e-9:
                        raise AudioError("INVALID_TIME_RANGE", f"{where}: input {k} starts at {start}s, at or after the end of the programme ({programme:.3f}s, input 0); "
                                         "it would not be heard", {"input": k, "start": start, "duration": programme})
                st.measurements["starts"] = [{"input": k, "start": start} for k, start, lv in zip(members, p["starts"], p["levels"]) if start > 0 and not lv["mute"]]
            if node.type == "LANGUAGE_MIX":
                st.measurements["language"] = {"language_id": p["language_id"], "language": p["language"], "title": p.get("title"),
                                               "members": [node.inputs[k] for k in members]}
        elif node.type == "AUTOMIX":
            st.segments = mix([i.segments for i in ins])
            for k, i in enumerate(ins):
                ch = self._expected_channels(states, i, sources)
                if ch not in (1, 2):
                    raise AudioError("INVALID_CHANNEL_LAYOUT", f"{where}: AUTOMIX input {k} has {ch} channels; it takes one microphone per input (1 or 2 channels)",
                                     {"input": k, "channels": ch})
        elif node.type == "MATCH_REFERENCE":
            # every stage runs through ffmpeg-skill: refused here (dry run included) with the flags the located one lacks
            info = self.skill.info()
            missing = [f"{tool}.{f}" for tool, flags in MATCH_FLAGS for f in flags if not info.takes_flag(tool, f)]
            if missing:
                raise AudioError("TOOL_ERROR", f"{where}: MATCH_REFERENCE needs " + ", ".join(f"ffmpeg-skill/{m.split('.')[0]} --{m.split('.')[1].replace('_', '-')}" for m in missing)
                                 + f", which the located ffmpeg-skill ({info.version}) does not declare",
                                 {"reason": "ffmpeg_skill_flag_missing", "feature": "MATCH_REFERENCE", "missing_flags": missing, "ffmpeg_skill_version": info.version},
                                 retryable=False)
            st.segments = list(ins[0].segments)          # the target's timeline; the reference only lends its numbers
        elif node.type == "LANGUAGE_TRACKS":
            self._require_flags("audio", TRACK_FLAGS, where, "MIX_TRACKS languages (one track per language)")
            st.segments = list(ins[0].segments)
            # the argv the run will pass, with the planned paths: refused here (dry run included) if ffmpeg-skill would
            problem = track_argv_problem(self._track_args(states, sources, node, "planned.mkv", planned=True))
            if problem:
                raise AudioError("INTERNAL_ERROR", f"{where}: the --track call built for {len(node.inputs)} language(s) would be refused by ffmpeg-skill/audio ({problem})",
                                 {"reason": "track_argv_invalid", "problem": problem})
            if "duck" in p:
                # refused here, at planning (dry run included), when the located ffmpeg-skill cannot duck as asked
                st.measurements["duck"] = {**p["duck"], "key_input": 0, "ffmpeg_skill_flags": " ".join(self._duck_flags(p["duck"], where))}
        elif node.type == "LOUDNESS_VERSION":
            # every delivered output of a version is measured again: refused at planning when that cannot happen
            self._require_flags("loudness", ("measure_only",), where, "LOUDNESS_SET (measurement of every delivered version)")
            st.segments = list(ins[0].segments)
        elif node.type == "STEM":
            # the programme: input 0's duration, as MIX; an input outside the stem's members is not heard in it
            st.segments = [s if s.input_index in p["members"] else replace(s, heard=False) for s in mix([i.segments for i in ins])]
            if 0 not in p["members"]:
                # a stem without input 0 is conformed to the programme through ffmpeg-skill/audio --replace (padded / trimmed)
                self._require_flags("audio", ("replace",), where, "STEMS (a stem without input 0)")
            self._require_flags("loudness", ("measure_only",), where, "STEMS (headroom check of every stem)")
            st.measurements["stem"] = {"stem_id": p["stem_id"], "role": p.get("role"), "members": [node.inputs[k] for k in p["members"]]}
        elif node.type == "CONCAT":
            st.segments = concat([i.segments for i in ins], p.get("crossfade", 0.0))
        elif node.type == "VOICE_CLEANUP":
            # refused here, at planning (dry run included), when the located ffmpeg-skill cannot run this level
            st.measurements["voice_cleanup"] = {"level": p["level"], "ffmpeg_skill_flag": " ".join(self._voice_flag(p["level"], where))}
            st.segments = list(ins[0].segments)
        elif node.type in ("MONO", "STEREO", "DOWNMIX"):
            ch = self._expected_channels(states, ins[0], sources)
            if node.type == "MONO" and ch != 2:
                raise AudioError("INVALID_CHANNEL_LAYOUT", f"{where}: MONO needs a 2-channel input (got {ch}); use DOWNMIX for surround, nothing for mono", {"channels": ch})
            if node.type == "STEREO" and ch not in (1, 2):
                raise AudioError("INVALID_CHANNEL_LAYOUT", f"{where}: STEREO needs a 1- or 2-channel input (got {ch}); use DOWNMIX for surround", {"channels": ch})
            if node.type == "DOWNMIX" and ch not in (6, 8):
                raise AudioError("INVALID_CHANNEL_LAYOUT", f"{where}: DOWNMIX needs a 5.1 or 7.1 input (got {ch} channels)", {"channels": ch})
            st.segments = list(ins[0].segments)
        else:
            st.segments = list(ins[0].segments)

    def _plan_fillers(self, st: NodeState, src: NodeState, where: str) -> None:
        """FILLER_REMOVE: the caller's word timings + lexicon -> removal ranges (fillers.py, pure arithmetic), refused
        at planning when the located ffmpeg-skill cannot apply the requested declick (ADR-18)."""
        p = st.node.parameters
        total = total_duration(src.segments)
        words = p["words"]
        late = [w for w in words if w["start"] >= total - 1e-6]
        if late:
            raise AudioError("INVALID_TIME_RANGE", f"{where}: word {late[0]['text']!r} starts at {late[0]['start']}s, at or after the input's end ({total:.3f}s); "
                             "word times must be on the input's timeline", {"start": late[0]["start"], "duration": total})
        lex = p["lexicon"]
        runs = match_fillers(words, effective_lexicon(lex["presets"], lex["words"], lex["keep"]))
        ranges = [TimeRange(a, b) for a, b in removal_ranges(words, runs, p.get("pad", 0.0), p.get("merge_gap", 0.0), total)]
        declick = p.get("declick_ms")
        if declick is not None and declick > 0:
            self._require_flags("cut", ("declick_ms",), where, "FILLER_REMOVE declick_ms")
        matched = [{"text": " ".join(words[j]["text"] for j in range(a, b)), "start": words[a]["start"], "end": words[b - 1]["end"],
                    "lists": opt_in_hits("".join(str(words[j]["text"]) for j in range(a, b)))} for a, b in runs]
        ambiguous = [{"text": m["text"], "start": m["start"], "end": m["end"], "list": m["lists"][0]} for m in matched if m["lists"]]
        for m in ambiguous:
            self.warnings.append(f"{where}: removed {m['text']!r} at {m['start']}s; it is also an ordinary word (opt-in list {m['list']}), "
                                 "check that it was a filler here")
        st.measurements["effective_ranges"] = [r.to_dict() for r in ranges]
        st.measurements["filler_remove"] = {
            "matched": [{k: v for k, v in m.items() if k != "lists"} for m in matched], "ambiguous": ambiguous,
            "matched_count": len(runs), "ranges_count": len(ranges), "removed_seconds": round(sum(r.duration for r in ranges), 6),
            "words_count": len(words), "lexicon": sorted(effective_lexicon(lex["presets"], lex["words"], lex["keep"])),
            "declick_ms": declick if declick is not None and self.skill.takes_flag("cut", "declick_ms") else None}
        st.segments = cut(src.segments, ranges, where) if ranges else list(src.segments)

    def _require_flags(self, tool: str, flags: Tuple[str, ...], where: str, feature: str) -> None:
        """Refuse before any tool runs when the located ffmpeg-skill's contract does not declare `flags` for `tool`
        (capability detection, ADR-15): never a version comparison, never a silent substitute."""
        info = self.skill.info()
        missing = [f for f in flags if not info.takes_flag(tool, f)]
        if missing:
            raise AudioError("TOOL_ERROR", f"{where}: {feature} needs ffmpeg-skill/{tool} " + ", ".join("--" + f.replace("_", "-") for f in missing)
                             + f", which the located ffmpeg-skill ({info.version}) does not declare",
                             {"reason": "ffmpeg_skill_flag_missing", "feature": feature, "tool": f"ffmpeg-skill/{tool}", "missing_flags": missing,
                              "ffmpeg_skill_version": info.version}, retryable=False)

    def _duck_flags(self, duck: Dict[str, Any], where: str) -> List[str]:
        """ffmpeg-skill/audio --duck flags for MIX.duck (ADR-19); every flag used must be declared by the located contract."""
        fields = [("threshold_db", "duck_threshold", fmt_db), ("attack_ms", "duck_attack", fmt_seconds), ("release_ms", "duck_release", fmt_seconds)]
        self._require_flags("audio", ("duck", "duck_amount", *(flag for key, flag, _ in fields if key in duck)), where, "MIX duck")
        out = ["--duck", "--duck-amount", fmt_db(duck["amount_db"])]
        for key, flag, fmt in fields:
            if key in duck:
                out += ["--" + flag.replace("_", "-"), fmt(duck[key])]
        return out

    def _voice_flag(self, level: str, where: str) -> List[str]:
        """ffmpeg-skill/audio's --voice for `level`, detected from the located contract (ADR-16): `--voice <level>` when
        the flag declares its levels (>= 1.13), the bare `--voice` -- the medium chain -- when it is the older boolean
        switch; any other combination is refused before a tool runs instead of silently running a different chain."""
        info = self.skill.info()
        choices = info.flag_choices("audio", "voice")
        if choices is not None and level in choices:
            return ["--voice", level]
        if choices is None and level == "medium":
            return ["--voice"]
        raise AudioError("TOOL_ERROR", f"{where}: VOICE_CLEANUP level {level!r} is not offered by the located ffmpeg-skill ({info.version}); "
                         f"its --voice runs {info.voice_levels() or 'no level'}",
                         {"reason": "voice_level_unsupported", "level": level, "available_levels": info.voice_levels(), "ffmpeg_skill_version": info.version},
                         retryable=False)

    def _expected_channels(self, states: Dict[str, NodeState], st: NodeState, sources: Dict[str, Dict[str, Any]]) -> int:
        """Channel count a node's artifact will have, derived without running anything."""
        node = st.node
        if node.type == "SOURCE_TRACK":
            return int(sources[node.track.source_id]["channels"])  # type: ignore[union-attr]
        if node.type in ("MONO", "AUTOMIX"):
            return 1
        if node.type in ("MIX_TRACKS", "MIX_AT", "LANGUAGE_MIX") and any("pan" in lv for lv in node.parameters["levels"]):
            return 2
        if node.type == "LANGUAGE_TRACKS":
            return self._expected_channels(states, states[node.inputs[0]], sources)
        if node.type in ("STEREO", "DOWNMIX"):
            return 2
        if node.type == "CONCAT":
            if "channels" in node.parameters:
                return int(node.parameters["channels"])
            return max(self._expected_channels(states, states[i], sources) for i in node.inputs)   # ffmpeg-skill/join: widest clip
        if node.type == "STEM":
            return self._expected_channels(states, states[node.inputs[node.parameters["members"][0]]], sources)   # its main track
        return self._expected_channels(states, states[node.inputs[0]], sources)

    def _plan_document(self, graph: OperationGraph, states: Dict[str, NodeState], sources: Dict[str, Dict[str, Any]], outputs: Dict[str, Path],
                       project: Any, work_dir: Path) -> Dict[str, Any]:
        caps = sorted({c for st in states.values() for c in st.capabilities} | {OUTPUT_FORMATS[o.format]["capability"] for o in project.outputs})
        plan_id = stable_hash({"identities": {n: states[n].identity for n in graph.order}, "outputs": [(o.output_id, o.format) for o in project.outputs]})
        return {"plan_id": plan_id, "project_id": project.project_id, "work_dir": str(work_dir), "graph": graph.to_dict(),
                "sources": {k: {kk: vv for kk, vv in v.items()} for k, v in sources.items()},
                "steps": [{"node_id": n, "operation_id": states[n].identity, "type": states[n].node.type, "tool": f"ffmpeg-skill/{states[n].tool}",
                           "inputs": list(states[n].node.inputs), "parameters": states[n].node.parameters, "intermediate": str(self._intermediate_path(work_dir, states[n])),
                           "expected_duration": round(total_duration(states[n].segments), 6)} for n in graph.order if states[n].node.type != "SOURCE_TRACK" or states[n].tool == "audio"],
                "outputs": [{"output_id": o.output_id, "node_id": graph.output_nodes[o.output_id], "path": str(outputs[o.output_id]), "format": o.format,
                             "tool": "ffmpeg-skill/audio", "required_capabilities": [OUTPUT_FORMATS[o.format]["capability"]], "expect": o.expect,
                             "expected_duration": round(total_duration(states[graph.output_nodes[o.output_id]].segments), 6)} for o in project.outputs],
                "required_capabilities": caps, "tool_versions": dict(self.tool_versions),
                "intermediate_format": INTERMEDIATE_FORMAT, "duration_tolerance": DURATION_TOLERANCE}

    def _intermediate_path(self, work_dir: Path, st: NodeState) -> Path:
        if st.node.type == "LANGUAGE_TRACKS":
            return work_dir / f"{st.identity[:16]}{TRACK_SET_SUFFIX}"
        return work_dir / f"{st.identity[:16]}.{INTERMEDIATE_FORMAT}"

    # ---- execution
    @staticmethod
    def sidecars(out_path: Path) -> List[Path]:
        """Temporary files a node may create next to its intermediate (decoded copy, MIX fold steps)."""
        base = str(out_path)[:-4]
        return ([Path(f"{base}.{kind}{k}.wav") for kind in ("mix", "am", "panc", "dly", "pan", "lvl") for k in range(0, 8)] + [Path(base + NO_STREAM_SUFFIX)]
                + [Path(base + ".eq.wav"), Path(base + MATCH_CURVE_SUFFIX)])

    def _argv(self, st: NodeState, states: Dict[str, NodeState], sources: Dict[str, Dict[str, Any]], out_path: Path) -> List[Tuple[str, List[str]]]:
        """One or more ffmpeg-skill invocations (tool, argv without the script and --json) for this node. Every value
        is a formatted number or a resolved absolute path; nothing from the request is passed through verbatim."""
        node, p = st.node, st.node.parameters
        o = str(out_path)
        if node.type == "SOURCE_TRACK":      # extraction of the audio track of a video container
            return [("audio", [sources[node.track.source_id]["path"], "-o", o])]  # type: ignore[union-attr]
        if not node.inputs:
            raise AudioError("INTERNAL_ERROR", f"{node.type} has no inputs")
        src: str = self._artifact_path(states[node.inputs[0]], sources)
        if node.type == "GAIN":
            return [("audio", [src, "--gain", fmt_db(p["gain_db"]), "--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type in ("TRIM", "CUT", "SILENCE_REMOVE", "FILLER_REMOVE"):
            # ffmpeg-skill/cut --accurate: sample-accurate re-encode (atrim) to PCM WAV; a compressed or video-container
            # source is decoded on the way (ffmpeg-skill >= 0.9.1)
            first = states[node.inputs[0]]
            if node.type == "TRIM":
                return [("cut", [src, "--start", fmt_seconds(p["start"]), "--end", fmt_seconds(p["end"]), "--accurate", "-o", o])]
            total = total_duration(first.segments)
            rem = [TimeRange(r["start"], r["end"]) for r in (p["remove"] if node.type == "CUT" else st.measurements.get("effective_ranges", []))]
            keep = complement(rem, total) if rem else [TimeRange(0.0, total)]
            if len(keep) == 1:
                return [("cut", [src, "--start", fmt_seconds(keep[0].start), "--end", fmt_seconds(keep[0].end), "--accurate", "-o", o])]
            declick: List[str] = []
            if node.type == "FILLER_REMOVE" and p.get("declick_ms") is not None and self.skill.takes_flag("cut", "declick_ms"):
                declick = ["--declick-ms", fmt_seconds(p["declick_ms"])]     # 0 = butt joins; > 0 was checked at planning
            return [("cut", [src, "--segments", ",".join(f"{fmt_seconds(k.start)}-{fmt_seconds(k.end)}" for k in keep), "--accurate", *declick, "-o", o])]
        if node.type == "FADE_IN":
            return [("audio", [src, "--fade-in", fmt_seconds(p["duration"]), "--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type == "FADE_OUT":
            return [("audio", [src, "--fade-out", fmt_seconds(p["duration"]), "--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type in LOUDNESS_NODE_TYPES:
            args = [src, "-I", fmt_db(p["target_lufs"]), "--tp", fmt_db(p["true_peak_db"])]
            if "loudness_range_lu" in p:
                args += ["--lra", fmt_db(p["loudness_range_lu"])]
            if "sample_rate" in p:
                args += ["--sample-rate", str(int(p["sample_rate"]))]
            return [("loudness", args + ["-o", o])]
        if node.type == "MONO":
            return [("audio", [src, "--mono", "--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type == "STEREO":
            return [("audio", [src, "--stereo", "--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type == "DOWNMIX":
            return [("audio", [src, "--downmix", "--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type == "NOISE_REDUCTION":
            return [("audio", [src, "--denoise", "--denoise-strength", fmt_db(p["strength_db"]), "--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type == "VOICE_CLEANUP":
            # --voice only: never with --denoise (ffmpeg-skill ignores --denoise / --denoise-strength under --voice)
            return [("audio", [src, *self._voice_flag(p["level"], f"operation {node.node_id}"), "--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type == "DYNAMICS":
            args = [src]
            for stage, flag, prefix in (("gate", "--gate", "gate"), ("compressor", "--compress", "comp"), ("limiter", "--limit", "limit")):
                if stage not in p:
                    continue
                args.append(flag)
                for key, value in sorted(p[stage].items()):
                    args += [f"--{prefix}-{key.replace('_db', '').replace('_ms', '')}", fmt_db(value) if key.endswith("_db") else fmt_seconds(value)]
            return [("audio", args + ["--audio-stream", str(int(p["audio_stream"])), "-o", o])]
        if node.type == "CONCAT":
            args = [self._artifact_path(states[i], sources) for i in node.inputs]
            xf = p.get("crossfade", 0.0)
            args += ["--transition", "fade", "--duration", fmt_seconds(xf)] if xf > 0 else ["--transition", "none"]
            if "sample_rate" in p:
                args += ["--sample-rate", str(int(p["sample_rate"]))]
            if "channels" in p:
                args += ["--channels", str(int(p["channels"]))]
            return [("join", args + ["-o", o])]
        if node.type == "STEM":
            # the stem's inputs at the levels of the mix they sum to; input 0 (the programme) is the main track when it
            # is a member, otherwise the first member replaces input 0's audio (ffmpeg-skill/audio --replace pads /
            # trims it to input 0's duration) and the other members are folded on top through --music
            members = list(p["members"])
            gains = dict(zip(members, p["gains_db"]))
            programme = self._artifact_path(states[node.inputs[0]], sources)
            first = members[0]
            head = [programme] if first == 0 else [programme, "--replace", self._artifact_path(states[node.inputs[first]], sources)]
            if gains[first]:
                head += ["--gain", fmt_db(gains[first])]
            rest = members[1:]
            if not rest:
                return [("audio", head + ["-o", o])]
            calls: List[Tuple[str, List[str]]] = []
            if first != 0:
                # the replacement is conformed to the programme's length on its own first: amix (duration=first) in the
                # same call would end every other member where the replacement ends
                calls.append(("audio", head + ["-o", f"{o[:-4]}.mix1.wav"]))
            main = calls[-1][1][-1] if calls else None
            for j, m in enumerate(rest):
                target = o if j == len(rest) - 1 else f"{o[:-4]}.mix{len(calls) + 1}.wav"
                args = (head if main is None else [main]) + ["--music", self._artifact_path(states[node.inputs[m]], sources), "--music-volume", fmt_db(gains[m])]
                calls.append(("audio", args + ["-o", target]))
                main = target
            return calls
        if node.type in ("MIX", "MIX_TRACKS", "MIX_AT", "LANGUAGE_MIX"):
            members = p["members"] if node.type == "LANGUAGE_MIX" else list(range(len(node.inputs)))
            return self._mix_calls(states, sources, node, members, p["levels"], p.get("duck"), o, p.get("starts"))
        if node.type == "AUTOMIX":
            # every input written as 16-bit PCM WAV, one channel (ffmpeg-skill/audio, --mono for a 2-channel one), then
            # the gain-sharing mix computed here (pcm.automix): ffmpeg-skill has no gain envelope (ADR-29)
            calls = []
            for k, i in enumerate(node.inputs):
                side = f"{o[:-4]}.am{k}.wav"
                ch = self._expected_channels(states, states[i], sources)
                calls.append(("audio", [self._artifact_path(states[i], sources), *(["--mono"] if ch == 2 else []), "-o", side]))
            calls.append(("pcm", ["automix", o, *[f"{o[:-4]}.am{k}.wav" for k in range(len(node.inputs))]]))
            return calls
        if node.type == "LANGUAGE_TRACKS":
            return [("audio", self._track_args(states, sources, node, o))]
        raise AudioError("INTERNAL_ERROR", f"no argv builder for {node.type}")

    def _mix_calls(self, states: Dict[str, NodeState], sources: Dict[str, Dict[str, Any]], node: Node, members: List[int], levels: List[Dict[str, Any]],
                   duck: Optional[Dict[str, Any]], o: str, starts: Optional[List[float]] = None) -> List[Tuple[str, List[str]]]:
        """MIX, MIX_TRACKS, MIX_AT and one language mix: pairwise fold through ffmpeg-skill/audio --music (main + one bed per call);
        intermediates next to the output. With duck, the ducked bed is folded first, keyed by input 0 alone
        (ffmpeg-skill's sidechain duck inside that call); the other inputs are summed afterwards un-ducked (amix
        normalize=0, so the fold order does not change the sum). With a pan, every 1-channel input is first written
        as 16-bit PCM (ffmpeg-skill/audio) and placed in stereo here (pcm.pan_mono, constant power; ADR-30). With `starts`, an
        input that starts after 0 is written as 16-bit PCM and preceded by silence here (pcm.delay, ADR-32) before the pan
        and the fold (MIX_AT only)."""
        calls: List[Tuple[str, List[str]]] = []
        order = list(range(len(members)))
        if duck:
            order.remove(duck["input"])
            order.insert(1, duck["input"])
        panned = any("pan" in lv for lv in levels)
        programme = self._artifact_path(states[node.inputs[0]], sources)
        live: List[Tuple[str, float]] = []
        for j in order:
            lv = levels[j]
            if lv["mute"]:
                continue
            st_in = states[node.inputs[members[j]]]
            path = self._artifact_path(st_in, sources)
            late = starts is not None and starts[j] > 0
            pan_it = panned and self._expected_channels(states, st_in, sources) == 1
            if late:
                conformed, shifted = f"{o[:-4]}.panc{j}.wav", f"{o[:-4]}.dly{j}.wav"
                calls += [("audio", [path, "-o", conformed]), ("pcm", ["delay", shifted, conformed, repr(float(starts[j] if starts else 0.0))])]
                path = shifted
            if pan_it:
                placed = f"{o[:-4]}.pan{j}.wav"
                if not late:
                    conformed = f"{o[:-4]}.panc{j}.wav"
                    calls.append(("audio", [path, "-o", conformed]))
                    path = conformed
                calls.append(("pcm", ["pan", placed, path, repr(float(lv.get("pan", 0.0)))]))
                path = placed
            live.append((path, lv["gain_db"]))
        main_path, main_gain = live[0]
        if levels[0]["mute"]:
            # input 0 is muted but sets the duration (as MIX): the first live input replaces its sound, padded / trimmed
            # to input 0's length (ffmpeg-skill/audio --replace, checked at planning), before anything is folded on it
            head = [programme, "--replace", main_path] + (["--gain", fmt_db(main_gain)] if main_gain else [])
            if len(live) == 1:
                return calls + [("audio", head + ["-o", o])]
            calls.append(("audio", head + ["-o", f"{o[:-4]}.mix0.wav"]))
            main_path, main_gain = f"{o[:-4]}.mix0.wav", 0.0
        if len(live) == 1:
            return calls + [("audio", [main_path, "--gain", fmt_db(main_gain), "-o", o])]
        for k, (bed, bed_gain) in enumerate(live[1:], start=1):
            target = o if k == len(live) - 1 else f"{o[:-4]}.mix{k}.wav"
            args = [main_path, "--music", bed, "--music-volume", fmt_db(bed_gain)]
            if k == 1 and duck:
                args += self._duck_flags(duck, f"operation {node.node_id}")
            if k == 1 and main_gain:
                args += ["--gain", fmt_db(main_gain)]
            calls.append(("audio", args + ["-o", target]))
            main_path = target
        return calls

    def _track_input(self, node: Node) -> Path:
        """The stream-less input of a track set's --track call (NO_STREAM_INPUT), in the work directory."""
        if self._work_dir is None:
            raise AudioError("INTERNAL_ERROR", "a track set is written before the work directory is known")
        return self._work_dir / f"{self._states[node.node_id].identity[:16]}{NO_STREAM_SUFFIX}"

    def _track_args(self, states: Dict[str, NodeState], sources: Dict[str, Dict[str, Any]], node: Node, o: str, planned: bool = False) -> List[str]:
        """ffmpeg-skill/audio --track: the input is a file with no stream (_track_input), so ffmpeg-skill adds no sound
        of its own and every language mix is one --track, in order, each named and tagged (values passed as
        --flag=value, so a name can never be read as an option). One language is one --track too: ffmpeg-skill refuses
        --track-name / --track-lang without a --track. `planned`: the intermediate paths, nothing has to exist yet."""
        paths = [str(self._intermediate_path(self._work_dir or Path("."), states[i])) if planned else self._artifact_path(states[i], sources) for i in node.inputs]
        args = [str(self._track_input(node))]
        for path in paths:
            args += ["--track", path]
        for t in node.parameters["tracks"]:
            args.append(f"--track-name={t.get('title', '')}")
        for t in node.parameters["tracks"]:
            args.append(f"--track-lang={t['language']}")
        args += ["-o", o]
        problem = track_argv_problem(args)
        if problem:
            raise AudioError("INTERNAL_ERROR", f"the --track call for {node.node_id} would be refused by ffmpeg-skill/audio ({problem})",
                             {"reason": "track_argv_invalid", "problem": problem})
        return args

    def _write_track_input(self, node: Node) -> Path:
        path = self._track_input(node)
        path.write_text(NO_STREAM_INPUT, encoding="utf-8")
        return path

    def _run_pcm(self, st: NodeState, args: List[str]) -> None:
        """An in-process step on 16-bit PCM WAV (pcm.py); recorded among the observed commands as `[in-process] ...`."""
        p = st.node.parameters
        t0 = time.monotonic()
        try:
            self._pcm_step(st, p, args)
        except KeyboardInterrupt:
            # as a tool interrupted by a signal (adapter): CANCELLED, so the partial output is removed and nothing raises out
            self.skill.cancel()
            raise AudioError("CANCELLED", "interrupted while an in-process step was running", {"reason": "signal"})
        st.seconds += round(time.monotonic() - t0, 3)
        st.tool_commands.append("[in-process] audio_production.pcm." + {"automix": "automix", "delay": "delay"}.get(args[0], "pan_mono") + " " + " ".join(args[1:]))

    def _pcm_step(self, st: NodeState, p: Dict[str, Any], args: List[str]) -> None:
        if args[0] == "automix":
            m = pcm.automix(args[2:], args[1], p["channels"], p["window_ms"], p["max_gain_rate_db_per_s"], p.get("hold_below_dbfs"))
            st.measurements["automix"] = m
            if m["clipped_samples"]:
                self.warnings.append(f"AUTOMIX {st.node.node_id}: {m['clipped_samples']} samples reached full scale and were clipped (lower gain_db)")
        elif args[0] == "delay":
            m = pcm.delay(args[2], args[1], float(args[3]))
            st.measurements.setdefault("start_applied", []).append(m)
        elif args[0] == "pan":
            m = pcm.pan_mono(args[2], args[1], float(args[3]))
            st.measurements.setdefault("pan_applied", []).append(m)
        else:
            raise AudioError("INTERNAL_ERROR", f"unknown in-process step {args[0]!r}")

    def _artifact_path(self, st: NodeState, sources: Dict[str, Dict[str, Any]]) -> str:
        if st.node.type == "SOURCE_TRACK" and st.artifact is None:
            return sources[st.node.track.source_id]["path"]  # type: ignore[union-attr]
        if st.artifact is None:
            raise AudioError("DEPENDENCY_ERROR", f"input {st.node.node_id!r} has no artifact (status {st.status})", {"node_id": st.node.node_id})
        return str(st.artifact.path)

    def _execute_node(self, states: Dict[str, NodeState], st: NodeState, sources: Dict[str, Dict[str, Any]], work_dir: Path, timeout: Optional[float], reuse: bool) -> None:
        node = st.node
        st.input_hashes = [sources[node.track.source_id]["sha256"]] if node.type == "SOURCE_TRACK" else [states[i].artifact.sha256 if states[i].artifact else sources[states[i].node.track.source_id]["sha256"] for i in node.inputs]  # type: ignore[union-attr]
        if node.type == "SOURCE_TRACK" and not sources[node.track.source_id]["has_video"]:  # type: ignore[union-attr]
            src = sources[node.track.source_id]  # type: ignore[union-attr]
            st.artifact = Artifact(Path(src["path"]), src["duration"], src["channels"], src["sample_rate"], src["codec"], src["size"], src["sha256"], src["channel_layout"])
            st.status = "completed"
            return
        out_path = self._intermediate_path(work_dir, st)
        manifest = out_path.with_suffix(".json")
        if reuse and self._reusable(st, out_path, manifest):
            st.status = "reused"
            return
        for stale in (out_path, manifest):
            if stale.exists():
                stale.unlink()
        try:
            loudness_data: Optional[Dict[str, Any]] = None
            if node.type == "LANGUAGE_TRACKS":
                self._write_track_input(node)
            if node.type == "MATCH_REFERENCE":
                self._execute_match(st, states, sources, out_path, timeout)
            for tool, args in ([] if node.type == "MATCH_REFERENCE" else self._argv(st, states, sources, out_path)):
                if tool == "pcm":
                    self._run_pcm(st, args)
                    continue
                run = self.skill.run_tool(tool, args, timeout)
                if node.type == "LANGUAGE_TRACKS":
                    st.measurements["tracks"] = self._check_tracks(st, run.data)
                st.seconds += run.seconds
                st.tool_commands += run.commands
                if tool == "cut" and isinstance(run.data.get("precision"), str):
                    st.measurements["cut"] = {"precision": run.data["precision"], "duration_error_ms": run.data.get("duration_error_ms"), "reencoded": run.data.get("reencoded")}
                    if node.type == "FILLER_REMOVE" and "declick_ms" in run.data:
                        st.measurements["cut"]["declick_ms"] = run.data["declick_ms"]     # the fade ffmpeg-skill applied at each join
                if tool == "loudness":
                    loudness_data = run.data
                if tool == "audio" and "--duck" in args and isinstance(run.data.get("audio"), dict) and "duck" in run.data["audio"]:
                    # the duck ffmpeg-skill says it applied (its documented `audio.duck` report, 1.13+): which sidechain
                    # filter builds it is ffmpeg-skill's own business (sidechaincompress before A134, sidechaingate since)
                    st.measurements["duck"]["engine_report"] = run.data["audio"]["duck"]
            st.artifact = self._validate_artifact(out_path, st, expected_channels=self._expected_channels(states, st, sources),
                                                  fmt="mkv" if node.type == "LANGUAGE_TRACKS" else None)
            if node.type == "STEM":
                self._check_stem_length(st, states[node.inputs[0]], sources)
                self._check_stem_headroom(st, out_path, timeout)
            if node.type in LOUDNESS_NODE_TYPES:
                if not isinstance((loudness_data or {}).get("result"), dict) and self.skill.takes_flag("loudness", "measure_only"):
                    loudness_data = self._measure_loudness(st, out_path, timeout)
                self._verify_loudness(st, loudness_data)
        except AudioError:
            self._remove_partial(out_path)
            raise
        finally:
            for side in self.sidecars(out_path):
                self._remove_partial(side)
        manifest.write_text(json.dumps({"schema": MANIFEST_SCHEMA, "operation_id": st.identity, "type": node.type, "parameters": node.parameters,
                                        "input_hashes": st.input_hashes, "artifact": st.artifact.to_dict(), "measurements": st.measurements,
                                        "tool": f"ffmpeg-skill/{st.tool}", "tool_versions": dict(self.tool_versions),
                                        "skill": SKILL_ID, "skill_version": VERSION}, indent=2, sort_keys=True), encoding="utf-8")
        st.status = "completed"

    def _match_measure(self, st: NodeState, path: str, grid: Optional[str], timeout: Optional[float], what: str) -> Dict[str, Any]:
        """ffmpeg-skill/loudness --measure-only (with --bands GRID --stereo-width when `grid`): one file's numbers for MATCH_REFERENCE."""
        run = self.skill.run_tool("loudness", [path, "--measure-only", *(["--bands", grid, "--stereo-width"] if grid else [])], timeout)
        st.seconds += run.seconds
        st.tool_commands += run.commands
        doc = run.data if isinstance(run.data, dict) else {}
        if matching.loudness_numbers(doc)["integrated_lufs"] is None or (grid and not matching.band_levels(doc)):
            raise AudioError("INVALID_INPUT" if what in ("reference", "target") else "VALIDATION_ERROR",
                             f"MATCH_REFERENCE {st.node.node_id}: the {what} has no measurable " + ("integrated loudness (silent?)" if grid is None or matching.band_levels(doc)
                                                                                                    else "band levels"),
                             {"reason": "not_measurable", "which": what, "path": path})
        return doc

    def _execute_match(self, st: NodeState, states: Dict[str, NodeState], sources: Dict[str, Dict[str, Any]], out_path: Path, timeout: Optional[float]) -> None:
        """MATCH_REFERENCE (ADR-33): measure the reference (input 1) and the target (input 0) the same way, EQ the target with the
        curve matching.match_curve builds (ffmpeg-skill/audio --eq-file), measure it, set its level with a gain and -- only when
        that gain would pass the limit -- a true-peak limiter (ffmpeg-skill/audio --gain --limit --limit-mode true-peak), and
        measure the result. With the limiter a level still off by more than tolerance_lufs gets one corrected gain. The
        output is refused (VALIDATION_ERROR) off the level target or over the true-peak limit."""
        p, node = st.node.parameters, st.node
        grid, limit = p["grid"], p["true_peak_db"]
        what = f"MATCH_REFERENCE {node.node_id}"
        target_st = states[node.inputs[0]]
        target_path, reference_path = self._artifact_path(target_st, sources), self._artifact_path(states[node.inputs[1]], sources)
        ref_doc = self._match_measure(st, reference_path, grid, timeout, "reference")
        before_doc = self._match_measure(st, target_path, grid, timeout, "target")
        ref, before = matching.loudness_numbers(ref_doc), matching.loudness_numbers(before_doc)
        rate = float(target_st.artifact.sample_rate if target_st.artifact else 0) or 48000.0
        rows = matching.match_curve(matching.band_levels(ref_doc), matching.band_levels(before_doc), grid, p["max_band_gain_db"], rate)
        clipped = ref["true_peak_dbtp"] is not None and ref["true_peak_dbtp"] >= matching.CLIPPED_TRUE_PEAK_DBTP
        if clipped:
            self.warnings.append(f"{what}: the reference is clipped (true peak {ref['true_peak_dbtp']} dBTP); its peak level is not copied, "
                                 f"the output is held at or under {limit} dBTP")
        report: Dict[str, Any] = {
            "grid": grid, "max_band_gain_db": p["max_band_gain_db"], "loudness_target": p["loudness_target"], "true_peak_db": limit, "tolerance_lufs": p["tolerance_lufs"],
            "measured_by": f"ffmpeg-skill/loudness --measure-only --bands {grid} --stereo-width",
            "reference": {**ref, "clipped": clipped, "stereo_width": matching.stereo_width(ref_doc)},
            "target_before": {**before, "stereo_width": matching.stereo_width(before_doc)}}
        st.measurements["match_reference"] = report
        base = str(out_path)[:-4]
        curve = matching.curve_document(rows, grid)
        eq_path = target_path
        report["eq"] = {"applied": bool(curve["gains_db"]), "gains_db": curve["gains_db"]}
        if curve["gains_db"]:
            curve_path = Path(base + MATCH_CURVE_SUFFIX)
            curve_path.write_text(json.dumps(curve, sort_keys=True), encoding="utf-8")
            run = self.skill.run_tool("audio", [target_path, "--eq-file", str(curve_path), "-o", base + ".eq.wav"], timeout)
            st.seconds += run.seconds
            st.tool_commands += run.commands
            report["eq"]["ffmpeg_skill"] = {"bands": run.data.get("eq"), "curve": run.data.get("eq_curve")}
            eq_path = base + ".eq.wav"
        eq = matching.loudness_numbers(self._match_measure(st, eq_path, None, timeout, "equalised target"))
        level_target = float(ref["integrated_lufs"]) if p["loudness_target"] == "reference" else float(p["target_lufs"])  # type: ignore[arg-type]
        gain, limiter, ceiling = matching.level_stage(float(eq["integrated_lufs"]), eq["true_peak_dbtp"], level_target, limit)  # type: ignore[arg-type]
        level: Dict[str, Any] = {"target_lufs": level_target, "equalised": eq, "limiter": limiter, "limiter_ceiling_dbtp": round(ceiling, 3) if limiter else None, "attempts": []}
        report["level"] = level
        after_doc: Dict[str, Any] = {}
        attempt_path = ""
        corrected = False
        for attempt in range(MATCH_LEVEL_ATTEMPTS):
            attempt_path = f"{base}.lvl{attempt}.wav"
            args = [eq_path, "--gain", fmt_db(gain)] + (["--limit", "--limit-mode", "true-peak", "--limit-ceiling", fmt_db(ceiling)] if limiter else [])
            run = self.skill.run_tool("audio", args + ["-o", attempt_path], timeout)
            st.seconds += run.seconds
            st.tool_commands += run.commands
            after_doc = self._match_measure(st, attempt_path, grid, timeout, "output")
            now = matching.loudness_numbers(after_doc)
            level["attempts"].append({"gain_db": round(gain, 3), "limiter_ceiling_dbtp": round(ceiling, 3) if limiter else None,
                                      "integrated_lufs": now["integrated_lufs"], "true_peak_dbtp": now["true_peak_dbtp"]})
            off = level_target - float(now["integrated_lufs"])  # type: ignore[arg-type]
            tp_now = now["true_peak_dbtp"]
            if attempt == MATCH_LEVEL_ATTEMPTS - 1:
                break
            if tp_now is None or tp_now > limit:
                # over the limit (a limiter driven hard overshoots its ceiling): the ceiling goes down by the overshoot and a margin
                ceiling = max(-24.0, (ceiling if limiter else limit - matching.TRUE_PEAK_MARGIN_DB) - ((tp_now if tp_now is not None else limit) - limit)
                              - matching.TRUE_PEAK_MARGIN_DB)
                limiter = True
            elif limiter and abs(off) > p["tolerance_lufs"] and not corrected:
                gain += off          # the limiter took some of the loudness: one corrected gain, never more
                corrected = True
            else:
                break
            self._remove_partial(Path(attempt_path))
        level["limiter"] = limiter
        level["limiter_ceiling_dbtp"] = round(ceiling, 3) if limiter else None
        os.replace(attempt_path, out_path)
        after = matching.loudness_numbers(after_doc)
        after_bands = matching.band_levels(after_doc)
        report["target_after"] = {**after, "stereo_width": matching.stereo_width(after_doc)}
        report["level_offset_lu"] = round(after["integrated_lufs"] - ref["integrated_lufs"], 2) if after["integrated_lufs"] is not None and ref["integrated_lufs"] is not None else None
        report["bands"] = [{"centre_hz": r["centre_hz"], "reference_db": r["reference_db"], "before_db": r["target_db"], "after_db": after_bands.get(r["centre_hz"]),
                            "after_minus_reference_db": round(after_bands[r["centre_hz"]] - r["reference_db"], 2)
                            if after_bands.get(r["centre_hz"]) is not None and r["reference_db"] is not None else None,
                            "gain_db": r["gain_db"], **({"asked_db": r["asked_db"], "limited": r["limited"]} if r["matched"] else {}),
                            "matched": r["matched"], **({"reason": r["reason"]} if "reason" in r else {})} for r in rows]
        got, tp = after["integrated_lufs"], after["true_peak_dbtp"]
        details = {"measured_lufs": got, "target_lufs": level_target, "tolerance_lufs": p["tolerance_lufs"], "measured_true_peak_dbtp": tp, "true_peak_db": limit}
        if got is None or abs(got - level_target) > p["tolerance_lufs"]:
            raise AudioError("VALIDATION_ERROR", f"{what}: measured {got} LUFS is not within {p['tolerance_lufs']} LU of {level_target} LUFS"
                             + (" (the true-peak limiter took the rest: the target cannot be this loud under the limit)" if limiter else ""),
                             {"reason": "loudness_off_target", **details})
        if tp is None or tp > limit:
            raise AudioError("VALIDATION_ERROR", f"{what}: true peak {tp} dBTP is above the limit {limit} dBTP", {"reason": "true_peak_exceeded", **details})

    def _measure_delivered_match(self, st: NodeState, out: Any, target: Path, timeout: Optional[float]) -> Dict[str, Any]:
        """A MATCH_REFERENCE's delivered file is measured again: a lossy encoder can move the true peak over the limit."""
        run = self.skill.run_tool("loudness", [str(target), "--measure-only"], timeout)
        doc = run.data if isinstance(run.data, dict) else {}
        measured = self._loudness_numbers(next((doc[k] for k in ("result", "measured") if isinstance(doc.get(k), dict)), doc))
        limit = st.node.parameters["true_peak_db"]
        tp = measured.get("true_peak_dbtp")
        if tp is None or not math.isfinite(tp) or tp > limit:
            raise AudioError("VALIDATION_ERROR", f"output {out.output_id!r} (MATCH_REFERENCE {st.node.node_id}, {out.format}): true peak {tp} dBTP is above the limit {limit} dBTP",
                             {"reason": "true_peak_exceeded", "measured_true_peak_dbtp": tp, "true_peak_db": limit, "format": out.format})
        return {"measured_by": "ffmpeg-skill/loudness --measure-only (delivered file)", "true_peak_db": limit, **measured, "seconds": run.seconds, "commands": list(run.commands)}

    def _check_tracks(self, st: NodeState, data: Dict[str, Any], where: Optional[str] = None) -> List[Dict[str, Any]]:
        """The tracks ffmpeg-skill/audio --track reports writing (`tracks`: index, title, language, duration), checked
        against the languages asked: one per language, in order, each with its language tag and name."""
        want = st.node.parameters["tracks"]
        got = data.get("tracks") if isinstance(data, dict) else None
        what = where or f"MIX_TRACKS {st.node.parameters['mix_op']} (languages)"
        if not isinstance(got, list) or len(got) != len(want):
            raise AudioError("VALIDATION_ERROR", f"{what}: ffmpeg-skill/audio reported {len(got) if isinstance(got, list) else 'no'} track(s), expected {len(want)}",
                             {"reason": "track_count_mismatch", "expected": len(want), "reported": got})
        out = []
        for t, g in zip(want, got):
            g = g if isinstance(g, dict) else {}
            if g.get("language") != t["language"] or (t.get("title") and g.get("title") != t["title"]):
                raise AudioError("VALIDATION_ERROR", f"{what}: track {g.get('index')} reads language {g.get('language')!r} / name {g.get('title')!r}, "
                                 f"expected {t['language']!r} / {t.get('title')!r}", {"reason": "track_tag_mismatch", "expected": t, "reported": g})
            out.append({"language_id": t["language_id"], "language": g.get("language"), "title": g.get("title"), "index": g.get("index"), "duration": g.get("duration")})
        return out

    def language_tracks_summary(self, project: Any, out_results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Summary of every MIX_TRACKS with languages (response key `language_tracks`): per language its members and status,
        and the outputs that wrote the set (one track per language) or one language alone."""
        by_node: Dict[str, List[Dict[str, Any]]] = {}
        for r in out_results:
            nid = (r.get("provenance") or {}).get("node_id")
            if nid:
                by_node.setdefault(nid, []).append({"output_id": r["output_id"], "path": r["path"], "format": r.get("format"), "status": r["status"],
                                                    "tracks": r.get("tracks")})
        out = []
        for op in project.operations:
            if op.type != "MIX_TRACKS" or "languages" not in op.parameters:
                continue
            langs = []
            for lang in op.parameters["languages"]:
                nid = f"op:{op.op_id}.{lang['language_id']}"
                st = self._states.get(nid)
                langs.append({"language_id": lang["language_id"], "language": lang["language"], "title": lang.get("title"), "node_id": nid,
                              "members": [op.inputs[k] for k in st.node.parameters["members"]] if st else None,
                              "status": st.status if st else "planned", "outputs": by_node.get(nid, [])})
            out.append({"op_id": op.op_id, "languages": langs, "outputs": by_node.get(f"op:{op.op_id}", [])})
        return out

    def _check_stem_length(self, st: NodeState, programme: NodeState, sources: Dict[str, Dict[str, Any]]) -> None:
        """A stem has exactly the programme's sample count (input 0's), else VALIDATION_ERROR: a stem one sample
        longer or shorter no longer lines up with the mix it is delivered beside."""
        art = st.artifact
        ref = programme.artifact
        if art is None or ref is None:
            raise AudioError("INTERNAL_ERROR", f"STEM {st.node.node_id}: no artifact to measure")
        samples, want = round(art.duration * art.sample_rate), round(ref.duration * ref.sample_rate)
        st.measurements["stem"].update(samples=samples, programme_samples=want, sample_rate=art.sample_rate)
        if art.sample_rate != ref.sample_rate or samples != want:
            raise AudioError("VALIDATION_ERROR", f"STEM {st.node.node_id}: {samples} samples at {art.sample_rate} Hz, the programme has {want} at {ref.sample_rate} Hz",
                             {"reason": "stem_length_mismatch", "samples": samples, "programme_samples": want, "sample_rate": art.sample_rate,
                              "programme_sample_rate": ref.sample_rate})

    def _check_stem_headroom(self, st: NodeState, out_path: Path, timeout: Optional[float]) -> None:
        """Every fold writes 16-bit PCM, so a stem (or a mix) that reaches full scale is clipped, and where it clips
        depends on how the inputs are grouped: clipped stems no longer sum to the mix. A stem whose true peak
        (ffmpeg-skill/loudness --measure-only) reaches 0 dBTP is refused; lower the levels."""
        run = self.skill.run_tool("loudness", [str(out_path), "--measure-only"], timeout)
        st.seconds += run.seconds
        st.tool_commands += run.commands
        doc = run.data if isinstance(run.data, dict) else {}
        tp = self._loudness_numbers(next((doc[k] for k in ("result", "measured") if isinstance(doc.get(k), dict)), doc)).get("true_peak_dbtp")
        st.measurements["stem"]["true_peak_dbtp"] = tp
        if tp is not None and (not math.isfinite(tp) or tp >= 0.0):
            raise AudioError("VALIDATION_ERROR", f"STEM {st.node.node_id}: true peak {tp} dBTP reaches full scale; a clipped stem does not sum to the mix (lower the levels)",
                             {"reason": "stem_clipped", "true_peak_dbtp": tp, "stem_id": st.node.parameters["stem_id"]})

    def stems_summary(self, project: Any, out_results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Summary of every STEMS operation (response key `stems`): per stem its role, members, sample count, outputs."""
        by_node: Dict[str, List[Dict[str, Any]]] = {}
        for r in out_results:
            nid = (r.get("provenance") or {}).get("node_id")
            if nid:
                art = r.get("artifact") or {}
                delivered = round(art["duration"] * art["sample_rate"]) if art.get("duration") and art.get("sample_rate") else None
                by_node.setdefault(nid, []).append({"output_id": r["output_id"], "path": r["path"], "format": r.get("format"), "status": r["status"],
                                                    "samples": delivered, "sample_rate": art.get("sample_rate")})
        out = []
        for op in project.operations:
            if op.type != "STEMS":
                continue
            stems = []
            for stem in op.parameters["stems"]:
                nid = f"op:{op.op_id}.{stem['stem_id']}"
                st = self._states.get(nid)
                m = (st.measurements.get("stem") if st else None) or {}
                stems.append({"stem_id": stem["stem_id"], "node_id": nid, "role": stem.get("role"), "inputs": [op.inputs[k] for k in stem["inputs"]],
                              "gains_db": [op.parameters["levels"][k]["gain_db"] for k in stem["inputs"]], "status": st.status if st else "planned",
                              "samples": m.get("samples"), "programme_samples": m.get("programme_samples"), "outputs": by_node.get(nid, [])})
            out.append({"op_id": op.op_id, "stems": stems})
        return out

    def _reusable(self, st: NodeState, out_path: Path, manifest: Path) -> bool:
        if not (out_path.is_file() and manifest.is_file()):
            return False
        try:
            m = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if m.get("schema") != MANIFEST_SCHEMA or m.get("operation_id") != st.identity or m.get("input_hashes") != st.input_hashes:
            return False
        art = m.get("artifact") or {}
        if art.get("path") != str(out_path) or out_path.stat().st_size != art.get("size") or sha256_file(str(out_path)) != art.get("sha256"):
            return False
        st.artifact = Artifact(out_path, float(art["duration"]), int(art["channels"]), int(art["sample_rate"]), art.get("codec"), int(art["size"]), art["sha256"], art.get("channel_layout"))
        st.measurements = dict(m.get("measurements") or {})
        st.tool_commands = []
        return True

    @staticmethod
    def _remove_partial(path: Path, settle: float = PARTIAL_REMOVE_SETTLE) -> None:
        """Remove a partial file, and make sure it is gone. After a timeout / cancellation the killed tool's ffmpeg
        grandchild can still hold its output open for a moment: Windows refuses to delete an open file
        (PermissionError, sharing violation) and TerminateProcess releases the handles asynchronously, after
        `taskkill` and the direct child's exit have already returned. So the unlink is retried until the file is
        gone or `settle` seconds have passed; on the normal path the first attempt removes it and nothing waits."""
        deadline = time.monotonic() + settle
        while True:
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
            if not path.exists() or time.monotonic() >= deadline:
                return
            time.sleep(0.05)

    # ---- validation
    def _validate_artifact(self, path: Path, st: NodeState, expected_channels: Optional[int] = None, expect: Optional[Dict[str, Any]] = None,
                           fmt: Optional[str] = None) -> Artifact:
        what = f"{st.node.type} {st.node.node_id}"
        if not path.is_file():
            raise AudioError("OUTPUT_ERROR", f"{what}: tool reported success but wrote no file", {"reason": "missing_output", "path": str(path)})
        size = path.stat().st_size
        if size <= 0:
            raise AudioError("OUTPUT_ERROR", f"{what}: output is empty", {"reason": "empty_output", "path": str(path)})
        if not os.access(str(path), os.R_OK):
            raise AudioError("OUTPUT_ERROR", f"{what}: output is not readable", {"reason": "unreadable_output", "path": str(path)})
        try:
            meta = self.skill.probe(str(path))
        except AudioError as e:
            if e.code != "INVALID_INPUT":      # timeout / cancellation / tool failure keep their own code
                raise
            raise AudioError("VALIDATION_ERROR", f"{what}: output is not readable media: {e.message}", {"reason": "corrupt_output", "path": str(path)})
        audio = meta.get("audio") or {}
        if not audio.get("channels"):
            raise AudioError("VALIDATION_ERROR", f"{what}: output has no audio stream", {"reason": "no_audio_stream", "path": str(path)})
        duration = float(meta.get("duration") or 0.0)
        expected = total_duration(st.segments)
        tol = DURATION_TOLERANCE
        if expect and "duration" in expect:
            expected, tol = expect["duration"], expect["duration_tolerance"]
        if expected > 0 and abs(duration - expected) > tol:
            raise AudioError("VALIDATION_ERROR", f"{what}: output duration {duration:.3f}s differs from expected {expected:.3f}s by more than {tol}s",
                             {"reason": "duration_mismatch", "duration": duration, "expected": expected, "tolerance": tol, "path": str(path)})
        channels = int(audio["channels"])
        if expected_channels is not None and channels != expected_channels:
            raise AudioError("VALIDATION_ERROR", f"{what}: output has {channels} channel(s), expected {expected_channels}", {"reason": "channel_mismatch", "path": str(path)})
        if expect and "channels" in expect and channels != expect["channels"]:
            raise AudioError("VALIDATION_ERROR", f"{what}: output has {channels} channel(s), expected {expect['channels']}", {"reason": "channel_mismatch", "path": str(path)})
        if expect and "channel_layout" in expect and channels != CHANNEL_LAYOUTS[expect["channel_layout"]]:
            raise AudioError("VALIDATION_ERROR", f"{what}: output has {channels} channel(s), expected layout {expect['channel_layout']}", {"reason": "channel_mismatch", "path": str(path)})
        sr = int(audio.get("sample_rate") or 0)
        if expect and "sample_rate" in expect and sr != expect["sample_rate"]:
            raise AudioError("VALIDATION_ERROR", f"{what}: output sample rate {sr} differs from expected {expect['sample_rate']}", {"reason": "sample_rate_mismatch", "path": str(path)})
        if st.node.type in LOUDNESS_NODE_TYPES and "sample_rate" in st.node.parameters and sr != st.node.parameters["sample_rate"]:
            raise AudioError("VALIDATION_ERROR", f"{what}: output sample rate {sr} differs from requested {st.node.parameters['sample_rate']}", {"reason": "sample_rate_mismatch"})
        codec = audio.get("codec")
        want = OUTPUT_FORMATS[fmt or INTERMEDIATE_FORMAT]["codec"]
        if codec != want:
            raise AudioError("VALIDATION_ERROR", f"{what}: output codec {codec!r} is not {want!r}", {"reason": "codec_mismatch", "path": str(path)})
        return Artifact(path, duration, channels, sr, codec, size, sha256_file(str(path)), audio.get("channel_layout"))

    def _measure_loudness(self, st: NodeState, out_path: Path, timeout: Optional[float]) -> Dict[str, Any]:
        """Fallback for an ffmpeg-skill whose NORMALIZE --json carries no `result` (releases before 0.12.0): measure
        the written output with `loudness.py --measure-only`. Its --json document carries the measurement
        ({input_i, input_tp, input_lra, ...}) at the top level (0.x) or under `measured` (later releases); both are
        read. Used only when the contract declares measure_only (ADR-15)."""
        run = self.skill.run_tool("loudness", [str(out_path), "--measure-only"], timeout)
        st.seconds += run.seconds
        st.tool_commands += run.commands
        doc = run.data if isinstance(run.data, dict) else {}
        measured = next((doc[k] for k in ("result", "measured") if isinstance(doc.get(k), dict)), doc)
        if "input_i" not in measured:
            return {}
        return {"result": dict(measured), "measured_by": "ffmpeg-skill/loudness --measure-only (output re-measured: this release's NORMALIZE response has no result)"}

    @staticmethod
    def _loudnorm_mode(result: Dict[str, Any]) -> Optional[str]:
        """The mode loudnorm ran its second pass in, as ffmpeg-skill/loudness reports it in `result.loudnorm_mode`
        (same name and values): "linear" (one gain) or "dynamic" (loudnorm fell back to range compression: the
        input's range is above the LRA target, or a linear gain would pass the true-peak ceiling). ffmpeg-skill derives
        it by loudnorm's own rule and checks it against loudnorm's print_format=json normalization_type; this skill
        runs no ffmpeg of its own, so it reads that value and never guesses one. None when the located ffmpeg-skill
        does not report it (releases before 3.6.7) or reports a value outside the two (ADR-26)."""
        mode = result.get("loudnorm_mode")
        return mode if mode in LOUDNORM_MODES else None

    @staticmethod
    def _loudness_numbers(result: Dict[str, Any]) -> Dict[str, Any]:
        measured: Dict[str, Any] = {"silent": bool(result.get("silent"))}
        for key, name in (("input_i", "integrated_lufs"), ("input_tp", "true_peak_dbtp"), ("input_lra", "loudness_range_lu")):
            try:
                measured[name] = float(result[key]) if result.get(key) not in (None, "-inf", "inf") else None
            except (TypeError, ValueError, KeyError):
                measured[name] = None
        return measured

    def _verify_loudness(self, st: NodeState, tool_data: Optional[Dict[str, Any]]) -> None:
        # ffmpeg-skill >= 0.12.0's loudness.py --json includes the post-normalization measurement (`result`) in the
        # NORMALIZE call's own response; an older release is measured with --measure-only instead (_measure_loudness).
        p = st.node.parameters
        result = (tool_data or {}).get("result")
        if not isinstance(result, dict):
            raise AudioError("TOOL_ERROR", f"{st.node.type} {st.node.node_id}: ffmpeg-skill/loudness reported no post-normalization measurement "
                             "(its response has no 'result' field and its contract declares no --measure-only)",
                             {"reason": "loudness_result_missing"})
        measured = self._loudness_numbers(result)
        st.measurements["loudness"] = {"measured_by": (tool_data or {}).get("measured_by") or f"ffmpeg-skill/loudness ({st.node.type} result)", "target_lufs": p["target_lufs"], "true_peak_db": p["true_peak_db"],
                                       "tolerance_lufs": p.get("tolerance_lufs"), **measured, "loudnorm_mode": self._loudnorm_mode(result)}
        if st.node.type == "LOUDNESS_VERSION":
            self._check_version(st, measured, f"LOUDNESS_SET {p['loudness_set']} version {p['version_id']!r}")
            return
        tol = p.get("tolerance_lufs")
        if tol is not None:
            got = measured.get("integrated_lufs")
            if got is None or abs(got - p["target_lufs"]) > tol:
                raise AudioError("VALIDATION_ERROR", f"NORMALIZE {st.node.node_id}: measured {got} LUFS is not within {tol} LU of {p['target_lufs']}",
                                 {"reason": "loudness_off_target", "measured": got, "target": p["target_lufs"], "tolerance": tol})
            tp = measured.get("true_peak_dbtp")
            if tp is not None and tp > p["true_peak_db"] + 0.5:
                raise AudioError("VALIDATION_ERROR", f"NORMALIZE {st.node.node_id}: true peak {tp} dBTP exceeds ceiling {p['true_peak_db']}",
                                 {"reason": "true_peak_exceeded", "measured": tp, "ceiling": p["true_peak_db"]})

    @staticmethod
    def _check_version(st: NodeState, measured: Dict[str, Any], what: str) -> None:
        """A LOUDNESS_SET version is delivered only within tolerance_lufs of its target and at or under its true-peak
        ceiling -- no slack on the ceiling (ADR-23). A target the master cannot reach under the ceiling with a linear
        gain (a high crest factor) is refused here, naming the version, instead of being delivered quieter or hotter."""
        p = st.node.parameters
        got, tp, tol = measured.get("integrated_lufs"), measured.get("true_peak_dbtp"), p["tolerance_lufs"]
        got = got if isinstance(got, float) and math.isfinite(got) else None      # NaN / inf never pass a comparison
        tp = tp if isinstance(tp, float) and math.isfinite(tp) else None
        details = {"version_id": p["version_id"], "loudness_set": p["loudness_set"], "measured_lufs": got, "measured_true_peak_dbtp": tp,
                   "target_lufs": p["target_lufs"], "true_peak_db": p["true_peak_db"], "tolerance_lufs": tol}
        if got is None or abs(got - p["target_lufs"]) > tol:
            raise AudioError("VALIDATION_ERROR", f"{what}: measured {got} LUFS is not within {tol} LU of {p['target_lufs']} LUFS "
                             f"(true peak {tp} dBTP, ceiling {p['true_peak_db']} dBTP: a linear gain to the target would pass the ceiling)"
                             if got is not None and tp is not None and got < p["target_lufs"] and tp + (p["target_lufs"] - got) > p["true_peak_db"] else
                             f"{what}: measured {got} LUFS is not within {tol} LU of {p['target_lufs']} LUFS", {"reason": "loudness_off_target", **details})
        if tp is None or tp > p["true_peak_db"]:
            raise AudioError("VALIDATION_ERROR", f"{what}: true peak {tp} dBTP is above the ceiling {p['true_peak_db']} dBTP", {"reason": "true_peak_exceeded", **details})

    # ---- outputs
    @staticmethod
    def staging_path(target: Path) -> Path:
        """Where an output is written and validated before it replaces its target (same directory, same extension)."""
        return target.with_name(f".{target.stem}.staged{target.suffix}")

    def _commit_outputs(self, staged: List[Tuple[Path, Path, Any]]) -> None:
        for _, target, out in staged:
            if target.exists() and not out.overwrite:
                raise AudioError("OUTPUT_ERROR", f"output {out.output_id!r} appeared during execution", {"reason": "exists", "path": str(target)})
        for tmp, target, out in staged:
            try:
                os.replace(str(tmp), str(target))
            except OSError as e:
                raise AudioError("OUTPUT_ERROR", f"output {out.output_id!r} could not be moved into place: {e}", {"reason": "commit_failed", "path": str(target)})

    def _export(self, st: NodeState, out: Any, final: Path, sources: Dict[str, Dict[str, Any]], timeout: Optional[float]) -> Dict[str, Any]:
        src = self._artifact_path(st, sources)
        final.parent.mkdir(parents=True, exist_ok=True)
        if final.exists() and not out.overwrite:
            raise AudioError("OUTPUT_ERROR", f"output {out.output_id!r} appeared during execution", {"reason": "exists", "path": str(final)})
        target = self.staging_path(final)
        self._remove_partial(target)
        seconds, commands = 0.0, []
        tracks = None
        try:
            # a track set is written again from its language mixes, straight to the output's container (mkv: PCM, mp4: AAC)
            args = self._track_args(self._states, sources, st.node, str(target)) if st.node.type == "LANGUAGE_TRACKS" else [src, "-o", str(target)]
            if st.node.type == "LANGUAGE_TRACKS":
                self._write_track_input(st.node)
            try:
                run: ToolRun = self.skill.run_tool("audio", args, timeout)
            finally:
                if st.node.type == "LANGUAGE_TRACKS":
                    self._remove_partial(self._track_input(st.node))
            seconds, commands = run.seconds, run.commands
            if st.node.type == "LANGUAGE_TRACKS":
                tracks = self._check_tracks(st, run.data, f"output {out.output_id!r}")
            export_state = NodeState(Node(f"output:{out.output_id}", "EXPORT", [st.node.node_id]), stable_hash({"export": st.identity, "format": out.format}))
            export_state.segments = st.segments
            art = self._validate_artifact(target, export_state, expected_channels=st.artifact.channels if st.artifact else None, expect=out.expect, fmt=out.format)
            delivered = (self._measure_delivered(st, out, target, timeout) if st.node.type == "LOUDNESS_VERSION" else
                         self._measure_delivered_match(st, out, target, timeout) if st.node.type == "MATCH_REFERENCE" else None)
            if st.node.type == "STEM":
                stem = st.measurements.get("stem") or {}
                samples = round(art.duration * art.sample_rate)
                if art.sample_rate != stem.get("sample_rate") or samples != stem.get("programme_samples"):
                    raise AudioError("VALIDATION_ERROR", f"output {out.output_id!r}: the delivered stem has {samples} samples at {art.sample_rate} Hz, "
                                     f"the programme {stem.get('programme_samples')} at {stem.get('sample_rate')} Hz",
                                     {"reason": "stem_length_mismatch", "samples": samples, "programme_samples": stem.get("programme_samples")})
        except AudioError:
            self._remove_partial(target)
            raise
        if delivered is not None:
            seconds += delivered.pop("seconds")
            commands = commands + delivered.pop("commands")
        chain = self._provenance_chain(st)
        extra: Dict[str, Any] = {"loudness": delivered} if delivered is not None else {}
        if tracks is not None:
            extra["tracks"] = tracks
        art.path = final       # the staged file is moved into place unchanged once every output passed (same sha256)
        return {"output_id": out.output_id, "status": "completed", "path": str(final), "format": out.format, "artifact": art.to_dict(), **extra,
                "segments": [s.to_dict() for s in heard(st.segments)], "seconds": seconds, "tool_commands_observed": commands,
                "provenance": {"skill": SKILL_ID, "skill_version": VERSION, "tool": "ffmpeg-skill/audio",
                               "tool_versions": dict(self.tool_versions),
                               "output_hash": art.sha256, "node_id": st.node.node_id, "operation_id": st.identity, "operations": chain,
                               "sources": {sid: {"path": s["path"], "sha256": s["sha256"], "size": s["size"]} for sid, s in sources.items() if any(seg.source_id == sid for seg in heard(st.segments))}}}

    def _measure_delivered(self, st: NodeState, out: Any, target: Path, timeout: Optional[float]) -> Dict[str, Any]:
        """A LOUDNESS_SET version's delivered file is measured again (ffmpeg-skill/loudness --measure-only, required
        at planning): a lossy encoder can move the true peak above the ceiling the intermediate held. The same checks
        as the version apply."""
        run = self.skill.run_tool("loudness", [str(target), "--measure-only"], timeout)
        doc = run.data if isinstance(run.data, dict) else {}
        result = next((doc[k] for k in ("result", "measured") if isinstance(doc.get(k), dict)), doc)
        measured = self._loudness_numbers(result)
        p = st.node.parameters
        self._check_version(st, measured, f"output {out.output_id!r} (LOUDNESS_SET {p['loudness_set']} version {p['version_id']!r}, {out.format})")
        return {"measured_by": "ffmpeg-skill/loudness --measure-only (delivered file)", "target_lufs": p["target_lufs"], "true_peak_db": p["true_peak_db"],
                "tolerance_lufs": p["tolerance_lufs"], **measured, "seconds": run.seconds, "commands": list(run.commands)}

    def loudness_sets(self, project: Any, out_results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Summary of every LOUDNESS_SET: per version its target, ceiling, the intermediate's measurement and every
        delivered output's own measurement (response key `loudness_sets`)."""
        by_node: Dict[str, List[Dict[str, Any]]] = {}
        for r in out_results:
            prov = r.get("provenance") or {}
            if prov.get("node_id"):
                by_node.setdefault(prov["node_id"], []).append({"output_id": r["output_id"], "path": r["path"], "format": r.get("format"), "status": r["status"],
                                                                "loudness": r.get("loudness")})
        sets = []
        for op in project.operations:
            if op.type != "LOUDNESS_SET":
                continue
            versions = []
            for v in op.parameters["versions"]:
                nid = f"op:{op.op_id}.{v['version_id']}"
                st = self._states.get(nid)
                measured = st.measurements.get("loudness") if st else None
                versions.append({"version_id": v["version_id"], "node_id": nid, "profile": v.get("profile"), "target_lufs": v["target_lufs"], "true_peak_db": v["true_peak_db"],
                                 "status": st.status if st else "planned", "measured": measured, "outputs": by_node.get(nid, []),
                                 "loudnorm_mode": (measured or {}).get("loudnorm_mode")})
            sets.append({"op_id": op.op_id, "tolerance_lufs": op.parameters["tolerance_lufs"], "versions": versions})
        return sets

    def _provenance_chain(self, st: NodeState) -> List[Dict[str, Any]]:
        """output -> operation -> ... -> source, as the executor observed it (status, hashes, tool)."""
        chain: List[Dict[str, Any]] = []
        seen: set = set()
        stack = [st]
        while stack:
            s = stack.pop()
            if s.node.node_id in seen:
                continue
            seen.add(s.node.node_id)
            chain.append({"node_id": s.node.node_id, "operation_id": s.identity, "type": s.node.type, "status": s.status, "tool": f"ffmpeg-skill/{s.tool}",
                          "parameters": s.node.parameters, "input_hashes": s.input_hashes, "output_hash": s.artifact.sha256 if s.artifact else None,
                          "measurements": s.measurements})
            stack.extend(self._states_of(s))
        return chain

    def _states_of(self, st: NodeState) -> List[NodeState]:
        return [self._states[i] for i in st.node.inputs]

    @staticmethod
    def _tool_run_dict(r: ToolRun) -> Dict[str, Any]:
        return {"tool": f"ffmpeg-skill/{r.tool}", "exit_code": r.returncode, "seconds": r.seconds, "commands_observed": r.commands}
