"""ffmpeg-skill adapter: the only place that starts a process.

- Locates an ffmpeg-skill checkout (explicit dir > AUDIO_PRODUCTION_FFMPEG_SKILL_DIR > VIDEO_AGENT_FFMPEG_SKILL_DIR >
  ~/.claude/skills/ffmpeg-skill > ./vendor/ffmpeg-skill > ../ffmpeg-skill) and reads its contract (`scripts/_contract.py
  --json --static`). Compatibility is decided by capability detection, never by the version number: every tool in
  TOOLS_USED must be declared `audio_only` and every flag in FLAGS_USED must exist in its input_schema; the flags in
  OPTIONAL_FLAGS_USED are used only when the installed version declares them (ADR-15).
- Runs one named tool as  [sys.executable, <dir>/scripts/<tool>.py, <typed argv...>, --json]  with a minimal
  environment, in its own process group, with a timeout; never a shell, never a request-supplied string as a flag.
- Every argv value is produced here from validated numbers / resolved paths; paths are absolute so they can never be
  parsed as options (ffmpeg-skill places the input as a positional argument).
- Parses the tool's JSON document ({"status": "completed"|"failed", ...}); exit code != 0 or status failed -> TOOL_ERROR.

Which ffmpeg-skill tools are used, and for what (docs/ffmpeg-skill.md):
  probe     input facts and output validation
  audio     GAIN, FADE_IN, FADE_OUT, MONO, STEREO, DOWNMIX, NOISE_REDUCTION, DYNAMICS, VOICE_CLEANUP (each takes --audio-stream N,
            since ffmpeg-skill 0.9.1, to pick which audio stream of their one input to process; default 0; VOICE_CLEANUP's
            level is passed as `--voice <level>` when the contract declares the levels, else as the bare `--voice`), MIX
            (--music, always stream 0 of each already-resolved input; MIX.duck adds --duck --duck-amount [--duck-threshold
            --duck-attack --duck-release] to the call that folds the ducked bed), format conversion / extraction; AUTOMIX's
            and a panned MIX_TRACKS's inputs written as 16-bit PCM (plain `-o x.wav`, --mono for a 2-channel AUTOMIX input) for
            the in-process sample arithmetic of pcm.py; a MIX_TRACKS with languages as one track per language (a stream-less
            input and one --track per language, --track-name, --track-lang; ADR-31)
  cut       TRIM (--start/--end), CUT / SILENCE_REMOVE / FILLER_REMOVE (--segments = kept ranges), always --accurate
            (sample precision); FILLER_REMOVE.declick_ms as --declick-ms
  loudness  NORMALIZE (-I/--tp/--lra/--sample-rate); verification reads the `result` field of that same call's
            --json response (ffmpeg-skill >= 0.12.0); only when a release has no `result` is the output measured by
            a second --measure-only call (detected from the contract, ADR-15)
  join      CONCAT (--transition none | fade --duration, --sample-rate, --channels)
  MATCH_REFERENCE  loudness --measure-only --bands GRID --stereo-width (reference, target, output; the equalised target without
            --bands), audio --eq-file (the curve, a JSON file in the work directory), audio --gain [--limit --limit-mode
            true-peak --limit-ceiling] (ADR-33)

TRIM/CUT/SILENCE_REMOVE (cut.py), NORMALIZE (loudness.py) and CONCAT (join.py) have no --audio-stream flag in
ffmpeg-skill (0.12.0 CHANGELOG: combining separate files is "a different problem shape"); MIX does not get one
either, for the same reason."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .errors import AudioError

# The ffmpeg-skill contract_version values this adapter reads: "1.0" (0.x, 1.x and 2.x) and "2.0" (3.x, whose bump
# changed only cut.py's `precision` / `keyframe_snapped` meaning for copied parts -- this skill always passes --accurate,
# so every part is re-encoded and both meanings agree; ADR-21). Reported, not gated on: what this skill actually needs
# is checked flag by flag below (ADR-15). SUPPORTED_CONTRACT_VERSION is the oldest, where the registry range starts.
KNOWN_CONTRACT_VERSIONS = ("1.0", "2.0")
SUPPORTED_CONTRACT_VERSION = KNOWN_CONTRACT_VERSIONS[0]
ENV_DIR_KEYS = ("AUDIO_PRODUCTION_FFMPEG_SKILL_DIR", "VIDEO_AGENT_FFMPEG_SKILL_DIR")
TOOLS_USED = ("probe", "audio", "cut", "loudness", "join")
# flags of the ffmpeg-skill input_schema this adapter emits; checked against the live contract in doctor
FLAGS_USED: Dict[str, Tuple[str, ...]] = {
    "probe": ("inputs",),
    "audio": ("input", "output", "gain", "fade_in", "fade_out", "mono", "stereo", "downmix", "denoise", "denoise_strength", "voice", "music", "music_volume", "json",
              "compress", "comp_threshold", "comp_ratio", "comp_attack", "comp_release", "comp_makeup", "comp_knee",
              "limit", "limit_ceiling", "limit_attack", "limit_release",
              "gate", "gate_threshold", "gate_ratio", "gate_attack", "gate_release", "gate_range", "gate_knee",
              "audio_stream"),
    "cut": ("input", "output", "start", "end", "segments", "accurate", "json"),
    "loudness": ("input", "output", "lufs", "tp", "lra", "sample_rate", "json"),
    "join": ("inputs", "output", "transition", "duration", "sample_rate", "channels", "json"),
}
# flags emitted only when the located ffmpeg-skill declares them (capability detection, ADR-15):
#   audio.overwrite        ffmpeg-skill >= 1.10 refuses to replace an existing output without --overwrite; older
#                          releases always replaced it and reject the unknown flag. Passed on export when the
#                          request set `overwrite: true`.
#   loudness.measure_only  fallback verification for releases whose NORMALIZE --json has no `result` field
#                          (before 0.12.0): the output is measured with a second, --measure-only call.
#   audio.duck, audio.duck_amount
#                          MIX.duck (sidechain ducking of one bed under input 0); a MIX without duck never needs them.
#                          Absent: a MIX with duck is refused at planning (TOOL_ERROR ffmpeg_skill_flag_missing, ADR-19).
#   audio.duck_threshold, audio.duck_attack, audio.duck_release
#                          MIX.duck.threshold_db / attack_ms / release_ms (ffmpeg-skill >= 2.x; 0.12.2 has a fixed
#                          threshold / attack / release); used only when the request sets them, refused if undeclared.
#   audio.replace          STEMS: a stem without input 0 replaces input 0's audio with its first member, padded /
#                          trimmed to input 0's duration (every release this skill runs declares it; refused if not).
#   audio.track, audio.track_name, audio.track_lang
#                          a MIX_TRACKS with languages written as one track per language (ffmpeg-skill 4.x, #420); a language
#                          mix alone needs nothing. Absent: an output of the track set is refused at planning (ADR-30).
#   audio.eq_file, audio.limit_mode, loudness.bands, loudness.stereo_width
#                          MATCH_REFERENCE (ffmpeg-skill 4.37, #804 / #805 / #806): the bands and stereo width of the reference
#                          and the target, the EQ curve as an --eq-file, and the true-peak limiter. Absent: a MATCH_REFERENCE is
#                          refused at planning with the missing flags (ADR-33); nothing else needs them.
#   cut.declick_ms         FILLER_REMOVE.declick_ms (fade at each --segments join); a value above 0 is refused at
#                          planning when undeclared, 0 or omitted needs nothing (ADR-18).
OPTIONAL_FLAGS_USED: Dict[str, Tuple[str, ...]] = {
    "audio": ("overwrite", "duck", "duck_amount", "duck_threshold", "duck_attack", "duck_release", "replace", "track", "track_name", "track_lang",
              "eq_file", "limit_mode"),
    "cut": ("declick_ms",),
    "loudness": ("measure_only", "bands", "stereo_width"),
}
_ENV_KEEP = ("PATH", "HOME", "TMPDIR", "TEMP", "TMP", "LANG", "LC_ALL", "TERM",
             "SYSTEMROOT", "SYSTEMDRIVE", "PATHEXT", "COMSPEC", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "PROGRAMDATA")


def _clean_env() -> Dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k.upper() in _ENV_KEEP}
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    return env


def _group_kwargs() -> Dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}  # type: ignore[attr-defined]
    return {"start_new_session": True}


def kill_tree(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        proc.kill()
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            proc.kill()
    try:
        proc.communicate(timeout=5)
    except Exception:
        pass


def fmt_seconds(value: float) -> str:
    """Seconds as a plain decimal string with millisecond precision (ffmpeg-skill parse_time accepts it)."""
    if not isinstance(value, (int, float)) or value != value or value in (float("inf"), float("-inf")) or value < 0:
        raise AudioError("INTERNAL_ERROR", f"bad time value {value!r}")
    return f"{float(value):.3f}"


def fmt_db(value: float) -> str:
    if not isinstance(value, (int, float)) or value != value or abs(value) > 120:
        raise AudioError("INTERNAL_ERROR", f"bad dB value {value!r}")
    return f"{float(value):.3f}"


@dataclass
class ToolRun:
    tool: str
    argv: List[str]
    returncode: int
    data: Dict[str, Any]
    stderr_tail: str
    seconds: float
    commands: List[str] = field(default_factory=list)


@dataclass
class SkillInfo:
    directory: Path
    version: str
    contract_version: str
    tools: Dict[str, Dict[str, Any]]
    problems: List[str]
    warnings: List[str] = field(default_factory=list)

    @property
    def supported(self) -> bool:
        return not self.problems

    def takes_flag(self, tool: str, flag: str) -> bool:
        """Whether the located ffmpeg-skill's contract declares `flag` (input_schema property name) for `tool`."""
        spec = self.tools.get(tool) or {}
        props = (spec.get("input_schema") or {}).get("properties") or {}
        return isinstance(props, dict) and flag in props

    def flag_choices(self, tool: str, flag: str) -> Optional[List[str]]:
        """The values `flag` accepts according to the located contract's input_schema `enum`, or None when the flag is
        not declared with an enum (a boolean switch, or not declared at all)."""
        spec = self.tools.get(tool) or {}
        prop = ((spec.get("input_schema") or {}).get("properties") or {}).get(flag)
        enum = prop.get("enum") if isinstance(prop, dict) else None
        return [str(v) for v in enum] if isinstance(enum, list) else None

    def voice_levels(self) -> List[str]:
        """VOICE_CLEANUP levels this checkout can run: the `--voice` enum (ffmpeg-skill >= 1.13), or only `medium` when
        `--voice` is the older boolean switch, whose one chain is the medium chain (ADR-16); [] without the flag."""
        choices = self.flag_choices("audio", "voice")
        if choices is not None:
            return choices
        return ["medium"] if self.takes_flag("audio", "voice") else []

    def optional_flags(self) -> Dict[str, Dict[str, bool]]:
        """OPTIONAL_FLAGS_USED -> detected (True / False) on this checkout; what doctor reports."""
        return {tool: {f: self.takes_flag(tool, f) for f in flags} for tool, flags in OPTIONAL_FLAGS_USED.items()}


class FfmpegSkill:
    """Handle on one ffmpeg-skill checkout."""

    def __init__(self, directory: Path, timeout: float = 600.0):
        self.directory = directory
        self.timeout = timeout
        self._info: Optional[SkillInfo] = None
        self.runs: List[ToolRun] = []
        self._cancelled = False

    # ---- discovery
    @staticmethod
    def candidates(explicit: Optional[str] = None) -> List[Path]:
        out: List[Path] = []
        if explicit:
            return [Path(explicit)]      # an explicit directory is never silently replaced by a fallback
        for key in ENV_DIR_KEYS:
            v = os.environ.get(key)
            if v:
                out.append(Path(v))
        out.append(Path.home() / ".claude" / "skills" / "ffmpeg-skill")
        out.append(Path.cwd() / "vendor" / "ffmpeg-skill")
        out.append(Path.cwd().parent / "ffmpeg-skill")
        return out

    @classmethod
    def locate(cls, explicit: Optional[str] = None, timeout: float = 600.0) -> "FfmpegSkill":
        tried = []
        for c in cls.candidates(explicit):
            tried.append(str(c))
            if (c / "scripts" / "_contract.py").is_file() and all((c / "scripts" / f"{t}.py").is_file() for t in TOOLS_USED):
                return cls(c.resolve(), timeout)
        raise AudioError("TOOL_ERROR", "ffmpeg-skill not found (need scripts/_contract.py and scripts/{probe,audio,cut,loudness}.py)",
                         {"reason": "ffmpeg_skill_missing", "tried": tried}, retryable=False)

    def script(self, tool: str) -> str:
        if tool not in TOOLS_USED:
            raise AudioError("INTERNAL_ERROR", f"tool {tool!r} is not on the adapter allowlist")
        return str(self.directory / "scripts" / f"{tool}.py")

    # ---- contract of the located skill
    def info(self, timeout: float = 60.0) -> SkillInfo:
        if self._info is not None:
            return self._info
        problems: List[str] = []
        version, contract_version, tools = "unknown", "unknown", {}
        argv = [sys.executable, str(self.directory / "scripts" / "_contract.py"), "--json", "--static"]
        try:
            r = self._popen(argv, timeout)
            doc = json.loads(r[1] or "{}")
            version = str(doc.get("skill", {}).get("version", "unknown"))
            contract_version = str(doc.get("contract_version", "unknown"))
            tools = {t["name"]: t for t in doc.get("tools", []) if isinstance(t, dict) and "name" in t}
        except (AudioError, ValueError, OSError) as e:
            problems.append(f"cannot read ffmpeg-skill contract: {getattr(e, 'message', str(e))}")
        warnings: List[str] = []
        # No version window: the version string is reported as found, and compatibility is the flag check below.
        if contract_version != "unknown" and contract_version.split(".")[0] not in {v.split(".")[0] for v in KNOWN_CONTRACT_VERSIONS}:
            warnings.append(f"ffmpeg-skill contract_version {contract_version} is not one of {', '.join(KNOWN_CONTRACT_VERSIONS)}; "
                            "compatibility was decided by the tool / flag check, not by this number")
        for tool, flags in FLAGS_USED.items():
            spec = tools.get(tool)
            if spec is None:
                problems.append(f"ffmpeg-skill tool {tool!r} is missing from its contract")
                continue
            props = spec.get("input_schema", {}).get("properties", {})
            missing = [f for f in flags if f not in props]
            if missing:
                problems.append(f"ffmpeg-skill/{tool} lacks flag(s) {missing}")
            if tool in ("audio", "cut", "loudness", "join") and spec.get("audio_only") is not True:
                problems.append(f"ffmpeg-skill/{tool} does not declare audio_only")
        self._info = SkillInfo(self.directory, version, contract_version, tools, problems, warnings)
        return self._info

    def takes_flag(self, tool: str, flag: str) -> bool:
        return self.info().takes_flag(tool, flag)

    # ---- execution
    def cancel(self) -> None:
        self._cancelled = True

    def _popen(self, argv: Sequence[str], timeout: Optional[float]) -> Tuple[int, str, str, float]:
        for a in argv:
            if not isinstance(a, str) or "\x00" in a:
                raise AudioError("INTERNAL_ERROR", "argv element is not a clean string")
        if self._cancelled:
            raise AudioError("CANCELLED", "cancelled before the tool started")
        t0 = time.monotonic()
        try:
            proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    text=True, errors="replace", env=_clean_env(), cwd=str(self.directory), **_group_kwargs())
        except FileNotFoundError as e:
            raise AudioError("TOOL_ERROR", f"cannot start {os.path.basename(argv[0])}: {e}", {"reason": "executable_missing"}, retryable=False)
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            kill_tree(proc)
            raise AudioError("TOOL_ERROR", f"{os.path.basename(argv[1]) if len(argv) > 1 else argv[0]} exceeded {timeout}s", {"reason": "timeout", "timeout": timeout})
        except KeyboardInterrupt:
            kill_tree(proc)
            self._cancelled = True
            raise AudioError("CANCELLED", "interrupted while a tool was running", {"reason": "signal"})
        return proc.returncode, out or "", err or "", round(time.monotonic() - t0, 3)

    def run_tool(self, tool: str, args: Sequence[str], timeout: Optional[float] = None) -> ToolRun:
        argv = [sys.executable, self.script(tool), *args, "--json"]
        code, out, err, seconds = self._popen(argv, timeout or self.timeout)
        data = _parse_json(out)
        tail = "\n".join(err.strip().splitlines()[-12:])
        run = ToolRun(tool, argv, code, data, tail, seconds, list(data.get("commands", [])) if isinstance(data.get("commands"), list) else [])
        self.runs.append(run)
        if code != 0 or (isinstance(data, dict) and data.get("status") == "failed"):
            msg = (data.get("error") or {}).get("message") if isinstance(data.get("error"), dict) else None
            raise AudioError("TOOL_ERROR", f"ffmpeg-skill/{tool} failed (exit {code}): {msg or tail or 'no message'}",
                             {"reason": "tool_failed", "tool": f"ffmpeg-skill/{tool}", "exit_code": code, "stderr_tail": tail,
                              "error_kind": (data.get("error") or {}).get("kind") if isinstance(data.get("error"), dict) else None})
        return run

    # ---- typed helpers
    def probe(self, path: str, timeout: Optional[float] = None) -> Dict[str, Any]:
        """ffmpeg-skill/probe prints its document directly (no status envelope)."""
        argv = [sys.executable, self.script("probe"), path]
        code, out, err, seconds = self._popen(argv, timeout or min(self.timeout, 120.0))
        data = _parse_json(out)
        self.runs.append(ToolRun("probe", argv, code, data, "\n".join(err.strip().splitlines()[-12:]), seconds))
        if code != 0 or not isinstance(data, dict) or "duration" not in data:
            raise AudioError("INVALID_INPUT", f"ffmpeg-skill/probe could not read {os.path.basename(path)}: {err.strip().splitlines()[-1] if err.strip() else 'no output'}",
                             {"reason": "unreadable_media", "path": path, "exit_code": code})
        return data


def _parse_json(text: str) -> Dict[str, Any]:
    """ffmpeg-skill prints one JSON document on stdout under --json; tolerate a preceding plain line."""
    text = text.strip()
    if not text:
        return {}
    start = text.find("{")
    if start < 0:
        return {}
    try:
        doc = json.loads(text[start:])
    except ValueError:
        try:
            doc = json.loads(text.splitlines()[-1])
        except ValueError:
            return {}
    return doc if isinstance(doc, dict) else {}
