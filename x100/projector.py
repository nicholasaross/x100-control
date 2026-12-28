"""High-level projector client on top of the ViewSonic binary protocol."""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Callable, Optional, Union

from . import protocol as p
from .protocol import Frame, PowerState, Read, Write
from .transport import (
    DEFAULT_BAUD,
    DEFAULT_TCP_PORT,
    ReplyTimeout,
    SerialTransport,
    TcpTransport,
    Transport,
    TransportError,
    UnreadableReply,
)

log = logging.getLogger(__name__)


class ProjectorError(Exception):
    """Base class for projector-side failures."""


class Unreachable(ProjectorError):
    """No connection, or the projector stopped answering."""


class FunctionDisabled(ProjectorError):
    """The projector rejected the command as unavailable right now
    (e.g. mute with no input signal, or anything but power while in standby)."""


class UnexpectedReply(ProjectorError):
    pass


class NotSupported(ProjectorError):
    """The operation needs a reply but the link is configured as one-way."""


@dataclass
class PowerReading:
    """What the projector answered about its power, and what that adds up to."""

    state: PowerState                 # the conclusion
    reported: PowerState              # what the power query itself said
    source: Optional[int] = None      # read on the way, when it answered
    volume: Optional[int] = None
    muted: Optional[bool] = None

    @property
    def quirky(self) -> bool:
        """The power query said "on" but the projector isn't on: the X100-4K in standby or starting up."""
        return self.reported == PowerState.ON and self.state != PowerState.ON

    def describe(self) -> str:
        if not self.quirky:
            return self.state.value
        if self.state == PowerState.OFF:
            return "OFF (standby: its power query says ON, but it doesn't answer about its input)"
        return "WARMING (starting up: it answers only the power query so far)"


class Projector:
    """Talks to one projector. Thread-safe (the transport serialises exchanges).

    ``on_exchange``, if set, hears about every command after it's answered (or not): its name ("power?",
    "'off'"), what came back ("on", "ok", "no reply") and how long that took, from when the command went
    out (not counting the pause the transport keeps between commands), for the bridge's log."""

    def __init__(self, transport: Transport, one_way: bool = False, probe_timeout: float = 0.6):
        self.transport = transport
        self.one_way = one_way
        self.probe_timeout = probe_timeout  # how long a powered-on projector may take to answer a probe
        self.on_exchange: Optional[Callable[[str, str, float], None]] = None

    def _note(self, cmd: Union[Read, Write], answer: str, started: float) -> None:
        if self.on_exchange is None:
            return
        sent = getattr(self.transport, "sent_at", 0.0)
        since = sent if sent >= started else started  # it went out during this call: time it from then
        try:
            self.on_exchange(p.command_name(cmd), answer, time.monotonic() - since)
        except Exception:  # noting it for the log must never get in a command's way
            log.exception("couldn't note an exchange with the projector")

    @staticmethod
    def _failure(exc: Unreachable) -> str:
        if isinstance(exc.__cause__, UnreadableReply):
            return "unreadable reply"
        return "no reply" if isinstance(exc.__cause__, ReplyTimeout) else f"link error ({exc})"

    @property
    def sent_at(self) -> float:
        """When the last command went out (time.monotonic). It hasn't moved if one couldn't be sent at all."""
        return self.transport.sent_at

    # -- low level ------------------------------------------------------------
    def exchange(self, packet: bytes, expect_reply: bool = True, timeout: Optional[float] = None,
                 retry: bool = True, once: bool = False) -> Optional[Frame]:
        try:
            return self.transport.transact(packet, expect_reply=expect_reply, timeout=timeout, retry=retry, once=once)
        except ReplyTimeout as exc:
            raise Unreachable(f"{self.transport.describe()}: {exc}") from exc
        except TransportError as exc:
            raise Unreachable(str(exc)) from exc

    def write(self, cmd: Write, once: bool = False) -> None:
        """``once``: it's never sent a second time for want of an answer (see Transport.transact)."""
        started = time.monotonic()
        try:
            frame = self.exchange(cmd.encode(), expect_reply=not self.one_way, once=once)
        except Unreachable as exc:
            self._note(cmd, self._failure(exc), started)
            raise
        if self.one_way:
            self._note(cmd, "sent", started)
            return
        assert frame is not None
        if frame.is_ack:
            self._note(cmd, "ok", started)
            return
        if frame.is_disabled:
            self._note(cmd, "refused", started)
            raise FunctionDisabled(f"projector refused {cmd}")
        self._note(cmd, f"unexpected reply {frame.raw.hex(' ')}", started)
        raise UnexpectedReply(f"unexpected reply to {cmd}: {frame.raw.hex(' ')}")

    def read(self, cmd: Read, timeout: Optional[float] = None, retry: bool = True) -> int:
        if self.one_way:
            raise NotSupported("status reads need a two-way link")
        started = time.monotonic()
        try:
            frame = self.exchange(cmd.encode(), timeout=timeout, retry=retry)
        except Unreachable as exc:
            self._note(cmd, self._failure(exc), started)
            raise
        assert frame is not None
        if frame.is_reply:
            self._note(cmd, p.answer_text(cmd, frame.value), started)
            return frame.value
        if frame.is_disabled:
            self._note(cmd, "refused", started)
            raise FunctionDisabled(f"projector refused {cmd}")
        self._note(cmd, f"unexpected reply {frame.raw.hex(' ')}", started)
        raise UnexpectedReply(f"unexpected reply to {cmd}: {frame.raw.hex(' ')}")

    def close(self) -> None:
        self.transport.close()

    # -- power ----------------------------------------------------------------
    # Each goes out only once. If its answer is lost, the X100-4K is starting, when a second "on" may hang it, or in
    # standby, where it doesn't answer "off" at all.
    def power_on(self) -> None:
        self.write(p.POWER_ON, once=True)

    def power_off(self) -> None:
        self.write(p.POWER_OFF, once=True)

    def power(self) -> PowerState:
        """The power query's own answer. On the X100-4K that's ON in standby too: see power_reading."""
        value = self.read(p.POWER_STATUS)
        state = p.POWER_FROM_VALUE.get(value)
        if state is None:
            log.warning("unknown power status value %d", value)
            return PowerState.UNKNOWN
        return state

    def power_reading(self, input_wait: Optional[float] = None) -> PowerReading:
        """The power state, allowing for projectors whose power query always says "on".

        The X100-4K answers "on" in standby and while it starts up, as well as when it's on.
        Which other questions it answers tells the three apart. When it's on, it answers about
        its input. In standby it doesn't, but it still answers volume and mute. While it starts
        up (about a minute), it answers only the power query. Projectors that report standby,
        warming up and cooling down themselves cost just the one query. ``input_wait``: how long to
        wait for the answer about its input, when a slow one is likely (it may be busy).
        """
        reported = self.power()
        if reported != PowerState.ON:
            return PowerReading(reported, reported)
        try:
            source = self.read(p.SOURCE_STATUS, timeout=input_wait or self.probe_timeout, retry=False)
            return PowerReading(PowerState.ON, reported, source=source)
        except FunctionDisabled:
            return PowerReading(PowerState.ON, reported)  # it answered: running, just without an input
        except Unreachable:
            pass
        try:
            volume = self.probe(p.VOLUME_STATUS)
            muted = bool(self.probe(p.MUTE_STATUS))
        except (Unreachable, FunctionDisabled):
            return PowerReading(PowerState.WARMING, reported)
        return PowerReading(PowerState.OFF, reported, volume=volume, muted=muted)

    def power_state(self) -> PowerState:
        return self.power_reading().state

    def probe(self, cmd: Read) -> int:
        """A read where silence is an answer: a short wait, no retry."""
        return self.read(cmd, timeout=self.probe_timeout, retry=False)

    def power_probe(self, timeout: Optional[float] = None) -> int:
        """Just the power query, once, with a short wait unless told otherwise. The X100-4K answers it even
        while its main processor boots after a power cut, when any other question can hang it."""
        return self.read(p.POWER_STATUS, timeout=timeout or self.probe_timeout, retry=False)

    def answers_volume(self) -> bool:
        """Whether it answers about its volume at once. The X100-4K does in standby and stops the
        moment it starts up, so straight after "on" this says whether the "on" took."""
        try:
            self.probe(p.VOLUME_STATUS)
            return True
        except Unreachable as exc:
            return isinstance(exc.__cause__, UnreadableReply)  # that's an answer too
        except FunctionDisabled:
            return False

    def answers_input(self) -> bool:
        """Whether it answers about its input at once. The X100-4K does only while it's on."""
        try:
            self.probe(p.SOURCE_STATUS)
            return True
        except Unreachable as exc:
            return isinstance(exc.__cause__, UnreadableReply)
        except FunctionDisabled:
            return True  # running, just without an input: see power_reading

    # -- input ----------------------------------------------------------------
    def select_source(self, code: int) -> None:
        self.write(p.source_select(code))

    def source(self) -> int:
        return self.read(p.SOURCE_STATUS)

    # -- audio ----------------------------------------------------------------
    def set_volume(self, level: int) -> None:
        if not 0 <= level <= p.VOLUME_MAX:
            raise ValueError(f"volume must be 0-{p.VOLUME_MAX}")
        self.write(p.volume_set(level))

    def volume(self) -> int:
        return self.read(p.VOLUME_STATUS)

    def volume_up(self) -> None:
        self.write(p.VOLUME_UP)

    def volume_down(self) -> None:
        self.write(p.VOLUME_DOWN)

    def set_mute(self, muted: bool) -> None:
        self.write(p.MUTE_ON if muted else p.MUTE_OFF)

    def muted(self) -> bool:
        return bool(self.read(p.MUTE_STATUS))

    # -- misc -------------------------------------------------------------------
    def key(self, code: int) -> None:
        self.write(p.remote_key(code))

    def set_blank(self, blank: bool) -> None:
        self.write(p.BLANK_ON if blank else p.BLANK_OFF)

    def light_source_hours(self) -> int:
        return self.read(p.LIGHT_SOURCE_HOURS)


def make_transport(host: Optional[str] = None, port: int = DEFAULT_TCP_PORT, serial: Optional[str] = None,
                   baud: int = DEFAULT_BAUD, timeout: float = 2.0, min_gap: float = 0.1) -> Transport:
    """``min_gap`` is the pause kept between commands (X100_MIN_GAP); 0.1 s is a cautious default."""
    if serial:
        return SerialTransport(serial, baudrate=baud, timeout=timeout, min_gap=min_gap)
    if host:
        return TcpTransport(host, port=port, timeout=timeout, min_gap=min_gap)
    raise ValueError("set a projector host (X100_HOST) or serial device (X100_SERIAL)")


def projector_from_env(one_way: Optional[bool] = None) -> Projector:
    """Build a Projector from X100_* environment variables (shared by CLI and bridge)."""
    serial = os.environ.get("X100_SERIAL") or None
    host = os.environ.get("X100_HOST") or None
    transport = make_transport(
        host=host,
        port=int(os.environ.get("X100_PORT", DEFAULT_TCP_PORT)),
        serial=serial,
        baud=int(os.environ.get("X100_BAUD", DEFAULT_BAUD)),
        timeout=float(os.environ.get("X100_TIMEOUT", "2.0")),
        min_gap=float(os.environ.get("X100_MIN_GAP", "0.1")),
    )
    if one_way is None:
        one_way = os.environ.get("X100_ONE_WAY", "false").lower() in ("1", "true", "yes", "on")
    return Projector(transport, one_way=one_way)
