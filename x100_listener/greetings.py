"""Greetings: a hello when the projector goes on, and a goodbye when it goes off, by the time of day. And a thank-you
when its input is switched.

They play where the two rising notes would: the bridge has done what was asked, there and then. A command that
waits, or didn't work, still gets its spoken reply (replies.py). The clips are your own, in models/greetings/, with
a greetings.csv that says when each one plays (README.md):

    filename,english_translation,type,play_from
    morning.wav,Good morning,greeting,05:00
    night.wav,Good night,goodbye,21:00
    thanks.wav,Thank you,either,any

A clip plays from its ``play_from`` until the next of its type starts, past midnight too. One for "any" time takes
the place of those now and then (ANY_TIME_CHANCE). If it's for "either", it's also what a change of input gets, every
time. Without the folder, it's the two rising notes.
"""

from __future__ import annotations

import csv
import datetime as dt
import os
import random
import wave
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

import numpy as np

from .replies import input_asked, power_asked, read_clip

CSV_NAME = "greetings.csv"
COLUMNS = ("filename", "type", "play_from")      # english_translation is only for the log
TYPES = {"ON": "greeting", "OFF": "goodbye"}     # by what was asked
EITHER = "either"
ANY_TIME_CHANCE = 0.33  # how often a clip for any time plays, in place of the one for the time of day


@dataclass(frozen=True)
class Greeting:
    name: str                 # its file, which is also its name as a reply (chimes.py)
    says: str                 # in English, for the log
    type: str                 # greeting, goodbye or either
    start: Optional[dt.time]  # None: for any time


class Greetings:
    """The greetings in a folder, and which one to play. ``problems`` says what's wrong with any that can't be."""

    def __init__(self, folder: str, clock: Callable[[], dt.datetime] = dt.datetime.now,
                 chance: Optional[random.Random] = None):
        self.folder = folder
        self.clock = clock
        self.chance = chance or random.Random()
        self.problems: List[str] = []
        self.all: List[Greeting] = self._read()

    def _read(self) -> List[Greeting]:
        path = os.path.join(self.folder, CSV_NAME)
        found: List[Greeting] = []
        try:
            with open(path, encoding="utf-8-sig", newline="") as fh:  # -sig: a spreadsheet can add a BOM
                rows = csv.DictReader(fh)
                lacking = [c for c in COLUMNS if c not in (rows.fieldnames or [])]
                if lacking:
                    self.problems.append(f"{path} has no column called {' or '.join(lacking)}")
                    return []
                for row in rows:
                    try:
                        found.append(_greeting(row))
                    except ValueError as exc:
                        self.problems.append(f"{CSV_NAME}, line {rows.line_num}: {exc}")
        except FileNotFoundError:
            if os.path.isdir(self.folder):
                self.problems.append(f"there's no {CSV_NAME} in {self.folder}")
        except (OSError, ValueError, csv.Error) as exc:  # not readable by this user, say
            self.problems.append(f"can't read {path}: {exc}")
        return found

    def for_now(self, asked: str) -> Optional[Greeting]:
        """The one for this time of day, for an "ON" or an "OFF"."""
        timed = sorted((g for g in self._of(asked) if g.start is not None), key=lambda g: g.start)
        now = self.clock().time()
        started = [g for g in timed if g.start <= now]
        return (started or timed or [None])[-1]  # before the day's first, it's still last night's last

    def for_any_time(self, asked: str) -> List[Greeting]:
        return [g for g in self._of(asked) if g.start is None]

    def for_an_input(self) -> List[Greeting]:
        """What a change of input gets: a thank-you, say. Not a hello or a goodbye, as it's been on all along."""
        return [g for g in self.all if g.type == EITHER and g.start is None]

    def _of(self, asked: str) -> List[Greeting]:
        return [g for g in self.all if g.type in (TYPES[asked], EITHER)]

    def pick(self, ops: Sequence[Dict[str, Any]]) -> Optional[Greeting]:
        """What to play now that the bridge has done this, or None for the two rising notes."""
        asked = power_asked(ops)
        if asked not in TYPES:
            thanks = self.for_an_input() if input_asked(ops) else []
            return self.chance.choice(thanks) if thanks else None
        any_time = self.for_any_time(asked)
        if any_time and self.chance.random() < ANY_TIME_CHANCE:
            return self.chance.choice(any_time)
        return self.for_now(asked)

    def load(self, rate: int, peak: float) -> Dict[str, np.ndarray]:
        """Their sound, by name, at the speaker's sample rate: all equally loud, and the highest peak among them at
        ``peak``. With every clip at that peak, as the spoken replies are, Nick's differed by up to 5 dB."""
        clips: Dict[str, np.ndarray] = {}
        for g in self.all:
            try:
                audio = read_clip(os.path.join(self.folder, g.name), rate)
                if not np.any(audio):
                    raise ValueError("there's nothing in it")
                clips[g.name] = audio
            except (OSError, wave.Error, ValueError) as exc:
                self.problems.append(f"can't play {g.name}: {exc}")
        loud = {name: float(np.sqrt(np.mean(np.square(audio)))) for name, audio in clips.items()}
        level = peak * min((loud[name] / float(np.max(np.abs(audio))) for name, audio in clips.items()), default=0)
        return {name: (audio * (level / loud[name])).astype(np.float32) for name, audio in clips.items()}


def _greeting(row: Dict[str, Any]) -> Greeting:
    """One row of greetings.csv. A ValueError says what's wrong with it."""
    name, says, kind, start = ((row.get(c) or "").strip() for c in ("filename", "english_translation", "type",
                                                                    "play_from"))
    if not name.lower().endswith(".wav"):
        raise ValueError(f"filename must be a .wav file (got {name!r})")
    if kind.lower() not in (*TYPES.values(), EITHER):
        raise ValueError(f"type must be greeting, goodbye or either (got {kind!r})")
    if start.lower() == "any":
        when = None
    else:
        try:
            when = dt.datetime.strptime(start, "%H:%M").time()
        except ValueError:
            raise ValueError(f"play_from must be a time such as 05:00, or any (got {start!r})") from None
    return Greeting(name, says or name, kind.lower(), when)
