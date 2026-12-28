"""Short tones that tell you what happened, without looking at anything.

    ok       two rising notes      the projector accepted the command
    queued   two level notes       accepted, but it waits until the projector is ready (it has only just
                                   started, say): nothing happens yet
    fail     two falling notes     the bridge or projector said no, or couldn't be reached
    unclear  one low note          heard "Hey Jarvis" but no command after it
    wake     one short blip        heard "Hey Jarvis" (off by default: it would talk over you)

With spoken replies (replies.py), the player is also asked for those by name ("plug_off", say). It
plays the clip, or if there isn't one, the chime it stands in for: "queued" for the "queued_..."
replies and the restarts that are under way or promised (QUEUED_REPLIES), and "fail" for the rest.
A greeting (greetings.py) is asked for by its file's name, and stands in for "ok".

``listener.py`` only needs the ``ChimePlayer`` interface, so a remote speaker
(an ESP32 board, say) can play them instead.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Dict, Optional, Protocol

import numpy as np

log = logging.getLogger("x100.listener.chimes")

NOTES = {"A4": 440.0, "C5": 523.25, "E5": 659.25, "A5": 880.0, "E4": 329.63, "C4": 261.63}
CHIMES = {
    "ok": [("E5", 0.09), ("A5", 0.14)],
    "queued": [("E5", 0.09), ("E5", 0.14)],
    "fail": [("A4", 0.12), ("E4", 0.2)],
    "unclear": [("C4", 0.16)],
    "wake": [("A5", 0.06)],
}
TAIL = 0.15  # keep ignoring the mic this long after a chime ends (room echo)
PLAY_RATE = 48000  # what to play at, if the speaker takes it (play_rate says why)
BUFFERED = 0.1     # seconds of sound to keep ready, so a busy Pi leaves no gaps
RUN_OUT = 0.2      # silence after each sound: a stream drops what's still in its buffer when it stops


QUEUED_REPLIES = ("restart", "restarting", "restart_soon", "restarting_soon")  # accepted: it comes on afterwards


def chime_for(kind: str) -> str:
    """The chime a spoken reply stands in for, when it has no clip."""
    if kind in CHIMES:
        return kind
    if kind.lower().endswith(".wav"):  # a greeting: the command worked, so not the falling notes
        return "ok"
    return "queued" if kind.startswith("queued") or kind in QUEUED_REPLIES else "fail"


def pick_sound(kind: str, clips: Dict[str, np.ndarray], tones: Dict[str, np.ndarray]) -> np.ndarray:
    clip = clips.get(kind)
    return clip if clip is not None else tones[chime_for(kind)]


class ChimePlayer(Protocol):
    def play(self, kind: str) -> None: ...

    def busy(self) -> bool:
        """True while a chime (plus a short echo tail) is playing: the mic is ignored."""
        ...


def tone(kind: str, rate: int, volume: float = 0.3) -> np.ndarray:
    parts = []
    for note, seconds in CHIMES[kind]:
        n = int(rate * seconds)
        t = np.arange(n) / rate
        wave = np.sin(2 * np.pi * NOTES[note] * t) + 0.25 * np.sin(4 * np.pi * NOTES[note] * t)
        fade = min(n // 2, int(rate * 0.012))
        env = np.ones(n)
        env[:fade] = 0.5 - 0.5 * np.cos(np.linspace(0, np.pi, fade))
        env[-fade:] = env[:fade][::-1]
        parts.append(wave * env)
        parts.append(np.zeros(int(rate * 0.025)))
    out = np.concatenate(parts)
    return (out / np.max(np.abs(out)) * volume).astype(np.float32)


def duration(kind: str) -> float:
    return sum(s for _, s in CHIMES[kind]) + 0.025 * len(CHIMES[kind])


class NullChimes:
    def play(self, kind: str) -> None:
        log.debug("chime %s (chimes are off)", kind)

    def sound_for(self, kind: str) -> str:
        return "nothing: chimes are off"

    def busy(self) -> bool:
        return False


def play_rate(sd: Any, device: Optional[int], default: float) -> int:
    """48 kHz if the speaker takes it, or else its default rate.

    A speakerphone's default can be its mic's: PortAudio asks the mic first, and keeps its rate for the speaker if
    that takes it too. For the Jabra Speak 510 that's 16 kHz, where everything played three times too fast. Its
    speaker asks for full USB packets, so Linux sends it 48 samples a millisecond at any rate, which is only right
    at 48 kHz. (Test it as the listener: a program that starts while the mic is in use sees a default of 48 kHz.)
    """
    try:
        sd.check_output_settings(device=device, channels=1, dtype="float32", samplerate=PLAY_RATE)
    except Exception:  # sounddevice raises PortAudioError / ValueError
        return int(default)
    return PLAY_RATE


class SoundDeviceChimes:
    def __init__(self, device: Optional[int] = None, volume: float = 0.3):
        import sounddevice as sd

        self._sd = sd
        self.device = device
        info = sd.query_devices(device, "output")
        self.name = info["name"]
        self.rate = play_rate(sd, device, info["default_samplerate"])
        self._tones: Dict[str, np.ndarray] = {k: tone(k, self.rate, volume) for k in CHIMES}
        self._clips: Dict[str, np.ndarray] = {}
        self._busy_until = 0.0
        self._lock = threading.Lock()
        self._said_too_fast = False
        log.info("chimes on %s, at %d Hz", self.name, self.rate)

    def use_clips(self, clips: Dict[str, np.ndarray]) -> None:
        """Spoken replies, by name, already at this speaker's sample rate (replies.load_clips)."""
        self._clips = dict(clips)

    def sound_for(self, kind: str) -> str:
        """What play(kind) plays, for the log: "spoken", or the chime it falls back to."""
        return "spoken" if kind in self._clips else f"the {chime_for(kind)} chime"

    def play(self, kind: str) -> None:
        sound = pick_sound(kind, self._clips, self._tones)
        with self._lock:
            self._busy_until = time.monotonic() + len(sound) / self.rate + TAIL
        try:
            # Its own short-lived stream, so it never fights the mic's input stream.
            stream = self._sd.OutputStream(device=self.device, samplerate=self.rate, channels=1, dtype="float32",
                                           latency=BUFFERED)
            stream.start()
            threading.Thread(target=self._write, args=(stream, sound), daemon=True).start()
        except Exception as exc:  # a chime must never take the listener down
            log.warning("couldn't play the %s chime: %s", kind, exc)

    def _write(self, stream, sound: np.ndarray) -> None:
        silence = np.zeros(int(RUN_OUT * self.rate), dtype=np.float32)
        started = time.monotonic()
        try:
            stream.write(np.concatenate([sound, silence]).reshape(-1, 1))
            took = time.monotonic() - started
            stream.stop()
        finally:
            stream.close()
        # Speech is long enough to time. Without this, only someone listening would notice.
        seconds = len(sound) / self.rate
        if seconds >= 1 and took < 0.8 * seconds and not self._said_too_fast:
            self._said_too_fast = True
            log.warning("%s plays too fast at %d Hz: %.1f s of speech took %.1f s", self.name, self.rate, seconds,
                        took)

    def busy(self) -> bool:
        with self._lock:
            return time.monotonic() < self._busy_until
