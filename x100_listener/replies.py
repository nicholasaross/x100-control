"""Spoken replies: what happened, said out loud in a gruff voice, instead of a beep.

Each reply is a short clip, made once by ``x100-listener --make-replies`` (install.sh runs it). The voice
(models.py: Piper's semaine voice, as its gloomy "Obadiah") says each line, which is then pitched lower and
roughened up. The clips go in models/replies/, each named after a hash of everything that made it, so a
changed line, voice or effect gets a fresh clip. A reply with no clip falls back to its chime (chimes.py),
as all of them do with REPLIES=chimes.

"ok" keeps its two rising notes, unless there's a greeting to play (greetings.py), and "unclear" its low note:
they're heard most, and films set the low note off now and then.
"""

from __future__ import annotations

import hashlib
import logging
import os
import tempfile
import wave
from dataclasses import dataclass
from fractions import Fraction
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .client import Result
from .models import VOICE_MODEL, VOICE_NAME, ModelPaths, download_voice

log = logging.getLogger("x100.listener.replies")

# What to say, by the bridge's reason (BridgeError in x100_bridge/core.py) or the listener's own.
LINES: Dict[str, str] = {
    "queued_off": "Righto. It'll go off in a minute or two.",       # held after a start: it waits
    "queued_on": "Righto. It'll come on in a few seconds.",          # just switched off: it waits
    # It has been switched on and off again within 2 minutes: an "on" waits until they're up.
    "queued_on_held": "Righto. It's only just been switched, so it'll come on in a minute or two.",
    # An input asked for in standby: it comes on first, and takes no commands for most of a minute.
    "queued_input": "Righto. It'll switch over in about a minute.",
    "plug_off": "The plug's switched off, so it's got no power. Not my fault, mate.",
    "plug_checking": "The plug's just restarted. Try again in a few seconds.",
    "booting": "The power's only just come back. Give it a few minutes.",
    "booting_minute": "The power's only just come back. Give it a minute.",  # 90 s of the wait left, or less
    "not_started": "It didn't start. It might need switching off at the wall.",
    "just_started": "It's only just been started. Give it a minute.",
    "looks_on": "Can't tell if it's on, mate. Use the remote this time.",
    "unreachable": "Can't reach the projector. Is it plugged in?",
    "projector_off": "It's switched off, mate.",
    "refused": "The projector said no.",
    # From the backstop, which restarts a hung projector at the wall, through its plug (x100_bridge/core.py).
    "restarting": "It's hung, so I'm restarting it at the wall. It'll come on in two or three minutes.",
    "restart": "Righto. Restarting it at the wall. It'll come on in two or three minutes.",  # as asked
    # The same, when it went off or started less than 2 minutes ago: the restart waits until they're up.
    "restarting_soon": "It's hung, but it's only just been switched. I'll restart it shortly. Give it a few minutes.",
    "restart_soon": "Righto. It's only just been switched, so I'll restart it shortly. Give it a few minutes.",
    "restart_busy": "It's restarting. Give it a couple of minutes.",
    "restart_on": "It's on, so I won't cut its power. Switch it off first.",
    "restart_wait": "It's only just been switched. Try again in a couple of minutes.",  # probably starting
    "restart_unable": "I can't restart it from here. Switch it off at the wall.",
    "restart_failed": "I restarted it, but it still wouldn't start. It needs switching off at the wall.",
    "hung_again": "It's hung again. Switch it off at the wall this time.",
    "bridge_down": "Can't reach the bridge. Is it running?",
    "fail": "That didn't work. Have a look at the log.",
}
SPEAKER = 2  # the semaine voice's speakers: prudence 0, spike 1, obadiah 2, poppy 3


@dataclass(frozen=True)
class Gruff:
    semitones: float = 3.5  # this much lower, at the same pace: a bigger voice, not a slower one
    tempo: float = 0.95     # and a touch slower
    drive: float = 2.0      # gravel: soft clipping
    growl: float = 0.18     # a rough flutter, at GROWL_HZ


GRUFF = Gruff()
GROWL_HZ = 31.0
PEAK = 0.9

Synth = Callable[[str, float], Tuple[int, np.ndarray]]  # (text, speed) -> (sample rate, audio)


def power_asked(ops: Sequence[Dict[str, Any]]) -> str:
    """"ON" or "OFF", or "" for a command that's neither."""
    return next((str(o.get("value")).upper() for o in ops if o.get("op") == "power"), "")


def input_asked(ops: Sequence[Dict[str, Any]]) -> bool:
    return any(o.get("op") == "input" for o in ops)


def reply_for(result: Result, ops: Sequence[Dict[str, Any]]) -> str:
    """What to play for the bridge's answer: a chime's name ("ok"), or a spoken reply's. The bridge's own word
    for it comes first, whether it's ok or not: "restarting", say, for an "on" that found it hung."""
    if result.reason in LINES:
        return result.reason
    if result.ok:
        if not result.deferred:
            return "ok"
        if input_asked(ops):  # with an "on" too, the input is what waits longest
            return "queued_input"
        return {"OFF": "queued_off", "ON": "queued_on"}.get(power_asked(ops), "queued")
    if result.code == "BRIDGE_UNREACHABLE":
        return "bridge_down"
    if result.code == "ENDPOINT_UNREACHABLE":
        return "unreachable"
    return "fail"


def clip_name(kind: str, line: Optional[str] = None) -> str:
    made_of = f"{VOICE_NAME}|{SPEAKER}|{GRUFF}|{GROWL_HZ}|{line if line is not None else LINES[kind]}"
    return f"{kind}-{hashlib.sha1(made_of.encode()).hexdigest()[:10]}.wav"


def clip_path(paths: ModelPaths, kind: str) -> str:
    return os.path.join(paths.replies_dir, clip_name(kind))


def missing(paths: ModelPaths) -> List[str]:
    return [kind for kind in LINES if not os.path.isfile(clip_path(paths, kind))]


def gruffen(synth: Synth, text: str, g: Gruff = GRUFF) -> Tuple[int, np.ndarray]:
    """Say it, then make it gruff: stretched by k it's k times lower, so it's first said k times faster."""
    from scipy.signal import resample_poly

    k = 2 ** (g.semitones / 12)
    rate, audio = synth(text, k * g.tempo)
    audio = np.asarray(audio, dtype=np.float32)
    if not audio.size or not np.any(audio):
        raise ValueError(f"the voice said nothing for {text!r}")
    f = Fraction(k).limit_denominator(200)
    audio = resample_poly(audio, f.numerator, f.denominator)
    t = np.arange(len(audio)) / rate
    audio = audio * (1 + g.growl * np.sin(2 * np.pi * GROWL_HZ * t))
    audio = np.tanh(g.drive * audio / np.max(np.abs(audio))) / np.tanh(g.drive)
    return rate, (audio / np.max(np.abs(audio)) * PEAK).astype(np.float32)


def sherpa_synth(paths: ModelPaths, threads: int = 2) -> Synth:
    import sherpa_onnx

    cfg = sherpa_onnx.OfflineTtsConfig(model=sherpa_onnx.OfflineTtsModelConfig(
        vits=sherpa_onnx.OfflineTtsVitsModelConfig(model=paths.voice(VOICE_MODEL), tokens=paths.voice("tokens.txt"),
                                                   data_dir=paths.voice("espeak-ng-data")),
        num_threads=threads))
    tts = sherpa_onnx.OfflineTts(cfg)

    def synth(text: str, speed: float) -> Tuple[int, np.ndarray]:
        out = tts.generate(text, sid=SPEAKER, speed=speed)
        return out.sample_rate, np.asarray(out.samples, dtype=np.float32)

    return synth


def make_replies(paths: ModelPaths, synth: Optional[Synth] = None, force: bool = False,
                 report: Optional[Callable[[str], None]] = print) -> int:
    """Make the clips that are missing (all of them with ``force``), and clear out any no longer used.
    Returns how many it made. Without ``synth``, it fetches the voice first if need be."""
    say = report or (lambda _msg: None)
    os.makedirs(paths.replies_dir, exist_ok=True)
    todo = list(LINES) if force else missing(paths)
    if todo and synth is None:
        download_voice(paths, report=report)
        synth = sherpa_synth(paths)
    for kind in todo:
        assert synth is not None
        rate, audio = gruffen(synth, LINES[kind])
        _write_wav(clip_path(paths, kind), rate, audio)
        say(f"  made {kind} ({len(audio) / rate:.1f} s): {LINES[kind]}")
    keep = {clip_name(kind) for kind in LINES}
    for name in os.listdir(paths.replies_dir):
        if name.endswith(".wav") and name not in keep:
            os.unlink(os.path.join(paths.replies_dir, name))
    if not todo:
        say(f"  have the spoken replies ({len(LINES)})")
    return len(todo)


def load_clips(paths: ModelPaths, rate: int, peak: float) -> Dict[str, np.ndarray]:
    """The clips there are, at the speaker's sample rate, peaking at ``peak``."""
    clips: Dict[str, np.ndarray] = {}
    for kind in LINES:
        path = clip_path(paths, kind)
        if not os.path.isfile(path):
            continue
        try:
            audio = read_clip(path, rate)
        except (OSError, wave.Error, ValueError) as exc:
            log.warning("can't read the spoken reply %s: %s", path, exc)
            continue
        top = float(np.max(np.abs(audio))) or 1.0
        clips[kind] = (audio / top * peak).astype(np.float32)
    return clips


def read_clip(path: str, rate: int) -> np.ndarray:
    """A 16-bit mono WAV file, at this sample rate."""
    from math import gcd

    from scipy.signal import resample_poly

    try:
        clip_rate, audio = _read_wav(path)
    except EOFError:  # an empty file: a copy that was cut off, say
        raise ValueError("it's cut short") from None
    if clip_rate != rate:
        g = gcd(rate, clip_rate)
        audio = resample_poly(audio, rate // g, clip_rate // g)
    return audio


def _write_wav(path: str, rate: int, audio: np.ndarray) -> None:
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".part-", suffix=".wav")
    try:
        with os.fdopen(fd, "wb") as fh, wave.open(fh, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(rate)
            w.writeframes((np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes())
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _read_wav(path: str) -> Tuple[int, np.ndarray]:
    with wave.open(path, "rb") as w:
        if w.getnchannels() != 1 or w.getsampwidth() != 2:
            raise ValueError("not 16-bit mono")
        rate = w.getframerate()
        audio = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32767
    return rate, audio
